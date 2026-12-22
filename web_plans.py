"""Authenticated dashboard access to session-local plan groups."""

from contextlib import contextmanager
from dataclasses import asdict

from core.plugin import logger

from . import sqlite_documents as sql
from .identity import (
    UNTRUSTED_IDS,
    EventOrigin,
    PrincipalKind,
    adapter_from_session_id,
    build_bot_principal_id,
)
from .offline_store import REMINDERS
from .plan_preview import PlanConflict, PlanPreview
from .plan_view import build_view
from .sqlite_store import Conflict
from .time_utils import get_local_now
from .web_management import error, web_revision


def _owner(sid, item):
    adapter = adapter_from_session_id(sid)
    kind, uid = item.get("owner_type"), item.get("owner_id")
    if (
        not adapter
        or item.get("owner_adapter_name", adapter) != adapter
        or not isinstance(uid, str)
        or uid.strip() in UNTRUSTED_IDS
    ):
        return None
    if kind == "bot":
        bot = uid.split(":", 2)[-1].strip()
        if bot in UNTRUSTED_IDS or uid != build_bot_principal_id(adapter, bot):
            return None
    elif kind != "user":
        return None
    return kind, uid


class _DashboardPlans(PlanPreview):
    """Keep the authenticated web principal separate from the stored plan owner."""

    def __init__(self, db, actor, owner):
        self._db = db
        self.actor = actor
        self.owner = owner

    @contextmanager
    def _transaction(self, actor, operation):
        if actor is not self.actor or not self.owner or not self._db.in_transaction:
            raise PermissionError
        yield (actor.session_id, *self.owner)

    def _check_member(self, actor, job_id, payload, operation):
        import json

        row = json.loads(payload) if payload else {}
        if row.get("job_id") != job_id or _owner(actor.session_id, row) != self.owner:
            raise PermissionError


def _check_admin(plugin, event, sid):
    actor = plugin._get_principal(event)
    if (
        not actor.trusted
        or actor.kind is not PrincipalKind.WEB
        or actor.origin is not EventOrigin.WEB_ADMIN
        or actor.session_id != sid
        or "reminder.manage" not in actor.capabilities
    ):
        raise PermissionError
    return actor


def _snapshot(db, actor):
    sid = actor.session_id
    rows = sql.read(db, REMINDERS, sid).get(sid, [])
    records = {
        r["job_id"]: r
        for r in rows
        if isinstance(r.get("job_id"), str) and r["job_id"].strip()
    }
    owners = db.execute(
        "SELECT DISTINCT owner_type,owner_id FROM plans WHERE sid=? ORDER BY owner_type,owner_id",
        (sid,),
    )
    groups = {}
    for owner in owners:
        for plan in _DashboardPlans(db, actor, owner).list_plans(actor):
            groups[plan.plan_id] = (plan, owner)
    digest = web_revision(
        [sid, rows, [[asdict(plan), owner] for plan, owner in groups.values()]]
    )
    return records, groups, digest


def _present(scheduler, sid, records, groups, digest):
    data, assigned = [], set()
    for plan, (kind, uid) in groups.values():
        view = build_view(plan, sid, [records[key] for key in plan.job_ids], scheduler)
        data.append(
            {
                "plan_id": plan.plan_id,
                "title": plan.title,
                "revision": plan.revision,
                "paused": plan.paused,
                "owner_type": kind,
                "owner_id": uid,
                "tasks": [task.as_payload() for task in view.tasks],
                "next_run_time": view.next_run_time,
            }
        )
        assigned.update(plan.job_ids)
    available = [
        {
            field: row.get(field) if isinstance(row.get(field), str) else ""
            for field in ("job_id", "content", "time", "owner_type", "owner_id")
        }
        for key, row in records.items()
        if key not in assigned and _owner(sid, row)
    ]
    offset = get_local_now().astimezone().strftime("%z")
    return {
        "status": "ok",
        "data": data,
        "available": available,
        "snapshot": digest,
        "server_offset": f"UTC{offset[:3]}:{offset[3:]}",
    }


def _mutate(db, actor, action, payload, records, groups, digest):
    common = {"session_id", "snapshot"}
    expected = common | (
        {"title", "job_ids"} if action == "create" else {"plan_id", "revision"}
    )
    if action == "change":
        fields = {"job_ids", "title"}.intersection(payload)
        if not fields or ("title" in fields and not isinstance(payload["title"], str)):
            raise ValueError
        expected.update(fields)
    if (
        action not in ("create", "change", "pause", "resume", "dissolve")
        or set(payload) != expected
    ):
        raise ValueError
    if not isinstance(payload["snapshot"], str) or not payload["snapshot"]:
        raise ValueError
    if digest != payload["snapshot"]:
        raise PlanConflict
    ids = payload.get("job_ids", [])
    if (
        not isinstance(ids, list)
        or any(not isinstance(k, str) or not k.strip() for k in ids)
        or len(set(ids)) != len(ids)
    ):
        raise ValueError
    if action == "create":
        if (
            not ids
            or not isinstance(payload["title"], str)
            or not payload["title"].strip()
        ):
            raise ValueError
        owner = _owner(actor.session_id, records.get(ids[0], {}))
        return _DashboardPlans(db, actor, owner).create(actor, payload["title"], ids)
    pid, revision = payload["plan_id"], payload["revision"]
    if (
        not isinstance(pid, str)
        or not pid.strip()
        or type(revision) is not int
        or revision < 1
    ):
        raise ValueError
    if pid not in groups:
        raise PlanConflict
    plan, owner = groups[pid]
    manager = _DashboardPlans(db, actor, owner)
    if action == "change":
        old = set(plan.job_ids)
        new = set(ids) if "job_ids" in payload else old
        manager.change(
            actor,
            pid,
            revision,
            title=payload.get("title"),
            add=tuple(new - old),
            remove=tuple(old - new),
        )
    elif action == "dissolve":
        manager.dissolve(actor, pid, revision)
    else:
        manager.set_paused(actor, pid, revision, action == "pause")
    return pid


async def plan_sessions(plugin):
    @contextmanager
    def sessions(db, change):
        yield [
            sid for (sid,) in db.execute("SELECT DISTINCT sid FROM plans ORDER BY sid")
        ]

    return await plugin._storage.backend.run_plan(
        plugin, sessions, edit=False, sid=None, after_save=None
    )


async def dashboard_plans(plugin, sid, *, action=None, payload=None):
    backend = getattr(plugin._storage, "backend", None)
    if backend is None:
        return error("disabled", "当前存储未启用计划管理")
    if not isinstance(sid, str) or not adapter_from_session_id(sid):
        return error("validation", "会话编号无效")
    event = plugin._build_web_event(sid)
    edit = action is not None

    @contextmanager
    def execute(db, change):
        actor = _check_admin(plugin, event, sid)
        snapshot = _snapshot(db, actor)
        yield _mutate(db, actor, action, payload, *snapshot) if edit else snapshot
        _check_admin(plugin, event, sid)

    try:
        result = await backend.run_plan(
            plugin,
            execute,
            edit=edit,
            sid=sid,
            after_save=plugin._reminder_service()._job_commit(sid) if edit else None,
        )
        if edit:
            return {"status": "ok", "plan_id": result}
        return _present(plugin._scheduler, sid, *result)
    except (PlanConflict, Conflict):
        return error("conflict", "计划或任务已变化，请刷新后重试")
    except PermissionError:
        return error("forbidden", "仅可关联当前会话中同一所有者的任务")
    except ValueError:
        return error("validation", "计划参数无效")
    except Exception:
        logger.exception("[Reminder] Dashboard plan operation failed")
        return error("unavailable", "无法完成计划操作，请刷新核对")
