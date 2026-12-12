"""Event-bound grouping for the isolated KiraAI SQLite adapter."""

from . import sqlite_documents as sql
from .identity import PrincipalKind
from .offline_store import AUTONOMY
from .permissions import ReminderOperation
from .plan_preview import PlanPreview
from .self_check import CAPABILITY
from .state_validation import ReminderStorageError


class PlanService:
    """Manage associations only. Never create or remove scheduler jobs."""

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

        def execute(db):
            def allowed(principal, action):
                return (
                    principal == actor
                    and action is operation
                    and self._allowed(db, event, actor, action)
                )

            result = query(PlanPreview(db, allowed), actor)
            if not allowed(actor, operation):
                raise PermissionError("计划权限已变更")
            return result

        return await self.backend.run_plan(
            self.plugin, execute, edit=operation is ReminderOperation.EDIT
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
