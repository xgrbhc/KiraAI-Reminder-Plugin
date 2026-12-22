"""Event-bound grouping for the isolated KiraAI SQLite adapter."""

import hashlib
import json
from contextlib import contextmanager

from . import sqlite_documents as sql
from .identity import PrincipalKind
from .offline_store import AUTONOMY, REMINDERS
from .permissions import ReminderOperation
from .plan_preview import PlanConflict, PlanPreview
from .self_check import CAPABILITY
from .state_validation import ReminderStorageError


class PlanService:
    """Apply event-bound operations without granting additional tool privileges."""

    def __init__(self, plugin, *, guard=None, expected=None, schedule_tools=None):
        self.plugin = plugin
        self.guard = guard
        self.expected = expected
        self.schedule_tools = schedule_tools
        self.backend = getattr(plugin._storage, "backend", None)
        if self.backend is None:
            raise ReminderStorageError("计划管理需要启用 SQLite")

    def _allowed(self, db, event, actor, operation):
        # Synchronous checks only. No host I/O while a transaction is open.
        plugin = self.plugin
        if self.guard is not None and not self.guard():
            return False
        if actor != plugin._get_principal(event) or CAPABILITY in actor.capabilities:
            return False
        if actor.kind is PrincipalKind.USER:
            return not plugin._marked_internal(event) and (
                operation is ReminderOperation.VIEW
                or plugin._check_create_permission(event)[0]
            )
        if (
            actor.kind is not PrincipalKind.BOT
            or not actor.trusted
            or not actor.is_autonomy_event
        ):
            return False
        if not plugin._check_create_permission(event)[0]:
            return False
        tool = (
            "list_reminders" if operation is ReminderOperation.VIEW else "set_reminder"
        )
        if tool not in plugin._autonomy_tools(actor):
            return False
        state = plugin._ensure_autonomy_root(sql.read(db, AUTONOMY, actor.session_id))
        return plugin._autonomy_coordinator().permits(
            state, actor.session_id, followup=True, intent_id=actor.intent_id
        )

    async def _run(self, event, operation, query):
        actor = self.plugin._get_principal(event)

        @contextmanager
        def execute(db, change):
            def allowed(principal, action):
                return (
                    principal == actor
                    and action is operation
                    and self._allowed(db, event, actor, action)
                )

            plans = PlanPreview(db, allowed)
            if self.expected is not None and (
                not allowed(actor, operation)
                or self.expected != _targets(plans, actor, **self.expected["selection"])
            ):
                raise PlanConflict("确认期间任务已变化")
            yield query(plans, actor)
            if not allowed(actor, operation):
                raise PermissionError("计划权限已变更")
            if (
                change is not None
                and self.schedule_tools is not None
                and not change.required_tools.issubset(self.schedule_tools)
            ):
                raise PermissionError("本轮工具范围不允许变更子任务的暂停状态")
            if (
                change is not None
                and actor.kind is PrincipalKind.BOT
                and not change.required_tools.issubset(
                    self.plugin._autonomy_tools(actor)
                )
            ):
                raise PermissionError("当前自主工具范围不允许变更这些子任务的暂停状态")

        edit = operation is ReminderOperation.EDIT
        return await self.backend.run_plan(
            self.plugin,
            execute,
            edit=edit,
            sid=actor.session_id,
            after_save=self.plugin._reminder_service()._job_commit(actor.session_id)
            if edit
            else None,
        )

    async def confirmation_targets(self, event, params):
        def select(plans, actor):
            if (
                actor.kind is not PrincipalKind.USER
                or not self.plugin._check_create_permission(event)[0]
            ):
                raise PermissionError
            return _targets(
                plans,
                actor,
                params.get("plan_id"),
                params.get("revision"),
                params.get("add", []),
                params.get("remove", []),
            )

        return await self._run(event, ReminderOperation.VIEW, select)

    async def view(self, event, plan_id):
        from .plan_view import build_view

        def select(plans, actor):
            plan = next(
                (p for p in plans.list_plans(actor) if p.plan_id == plan_id), None
            )
            if plan is None:
                raise PlanConflict("计划不可用或已更新")
            keys = set(plan.job_ids)
            sid = actor.session_id
            rows = sql.read(plans._db, REMINDERS, sid).get(sid, [])
            return (
                plan,
                sid,
                [
                    row
                    for row in rows
                    if isinstance(row.get("job_id"), str) and row["job_id"] in keys
                ],
            )

        # Read APScheduler on the event loop immediately after the authorized snapshot.
        plan, sid, records = await self._run(event, ReminderOperation.VIEW, select)
        return build_view(plan, sid, records, self.plugin._scheduler)

    async def pause(self, event, plan_id, revision):
        return await self._run(
            event,
            ReminderOperation.EDIT,
            lambda plans, actor: plans.set_paused(actor, plan_id, revision, True),
        )

    async def resume(self, event, plan_id, revision):
        return await self._run(
            event,
            ReminderOperation.EDIT,
            lambda plans, actor: plans.set_paused(actor, plan_id, revision, False),
        )

    async def list_plans(self, event):
        return await self._run(
            event, ReminderOperation.VIEW, lambda plans, actor: plans.list_plans(actor)
        )

    async def create(self, event, title, job_ids=()):
        jobs = _job_ids(job_ids)
        return await self._run(
            event,
            ReminderOperation.EDIT,
            lambda plans, actor: plans.create(actor, title, jobs),
        )

    async def change(self, event, plan_id, revision, *, title=None, add=(), remove=()):
        added, removed = _job_ids(add), _job_ids(remove)
        return await self._run(
            event,
            ReminderOperation.EDIT,
            lambda plans, actor: plans.change(
                actor, plan_id, revision, title=title, add=added, remove=removed
            ),
        )

    async def dissolve(self, event, plan_id, revision):
        return await self._run(
            event,
            ReminderOperation.EDIT,
            lambda plans, actor: plans.dissolve(actor, plan_id, revision),
        )


def _targets(plans, actor, plan_id, revision, add, remove):
    """Bind a mixed-batch approval to the affected records, including single-task edits."""
    db = plans._db
    sid = actor.session_id
    keys = set(add)
    if plan_id:
        row = db.execute(
            "SELECT revision FROM plans WHERE sid=? AND id=? AND owner_type=? AND owner_id=?",
            (sid, plan_id, actor.kind.value, actor.principal_id),
        ).fetchone()
        if row != (revision,):
            raise PlanConflict("计划不可用或已更新")
        members = {
            r[0]
            for r in db.execute(
                "SELECT job_id FROM members WHERE sid=? AND plan_id=?", (sid, plan_id)
            )
        }
        if not members.issuperset(remove):
            raise PlanConflict("子任务已移出")
        keys.update(members)
    payloads = []
    for key in sorted(keys):
        row = db.execute(
            "SELECT e.payload,m.plan_id FROM entries e LEFT JOIN members m "
            "ON e.sid=m.sid AND e.job_id=m.job_id WHERE e.document=? AND e.sid=? AND e.job_id=?",
            (REMINDERS, sid, key),
        ).fetchone()
        if not row:
            raise PlanConflict("任务不可用")
        plans._check_member(actor, key, row[0], ReminderOperation.EDIT)
        if key in add and row[1] is not None:
            raise PlanConflict("任务已有归属")
        payloads.append(row)
    return {
        "selection": {
            "plan_id": plan_id,
            "revision": revision,
            "add": add,
            "remove": remove,
        },
        "digest": hashlib.sha256(json.dumps(payloads).encode()).hexdigest(),
    }


def _job_ids(ids):
    if not isinstance(ids, (list, tuple)) or any(
        not isinstance(job, str) or not job.strip() for job in ids
    ):
        raise ValueError("需要任务编号列表")
    return tuple(ids)
