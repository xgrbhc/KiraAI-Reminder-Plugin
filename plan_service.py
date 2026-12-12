"""Event-bound grouping for the isolated KiraAI SQLite adapter."""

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

    def __init__(self, plugin):
        self.plugin = plugin
        self.backend = getattr(plugin._storage, "backend", None)
        if self.backend is None:
            raise ReminderStorageError("计划管理仅在隔离 SQLite 实例中可用")

    def _allowed(self, db, event, actor, operation):
        # Synchronous checks only. No host I/O while a transaction is open.
        plugin = self.plugin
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

            yield query(PlanPreview(db, allowed), actor)
            if not allowed(actor, operation):
                raise PermissionError("计划权限已变更")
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

    async def change(self, event, plan_id, revision, *, add=(), remove=()):
        added, removed = _job_ids(add), _job_ids(remove)
        return await self._run(
            event,
            ReminderOperation.EDIT,
            lambda plans, actor: plans.change(
                actor, plan_id, revision, add=added, remove=removed
            ),
        )

    async def dissolve(self, event, plan_id, revision):
        return await self._run(
            event,
            ReminderOperation.EDIT,
            lambda plans, actor: plans.dissolve(actor, plan_id, revision),
        )


def _job_ids(ids):
    if not isinstance(ids, (list, tuple)) or any(
        not isinstance(job, str) or not job.strip() for job in ids
    ):
        raise ValueError("需要任务编号列表")
    return tuple(ids)
