"""Shared grouping queries for offline previews and isolated runtime transactions."""

import json
import sqlite3
import uuid
from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .identity import (
    UNTRUSTED_IDS,
    EventOrigin,
    PrincipalContext,
    PrincipalKind,
    adapter_from_session_id,
    build_bot_principal_id,
)
from .offline_store import REMINDERS, verify
from .permissions import ReminderOperation, can_manage_reminder

SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS plans (
    sid TEXT NOT NULL, id TEXT NOT NULL, owner_type TEXT NOT NULL, owner_id TEXT NOT NULL,
    title TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (sid, id)
);
CREATE INDEX IF NOT EXISTS plan_owner ON plans(sid, owner_type, owner_id);
CREATE TABLE IF NOT EXISTS members (
    sid TEXT NOT NULL, plan_id TEXT NOT NULL, job_id TEXT NOT NULL,
    document TEXT NOT NULL DEFAULT 'reminders.json' CHECK(document='reminders.json'),
    PRIMARY KEY (sid, job_id),
    FOREIGN KEY (sid, plan_id) REFERENCES plans(sid, id) ON DELETE CASCADE,
    FOREIGN KEY (document, sid, job_id) REFERENCES entries(document, sid, job_id)
);
CREATE INDEX IF NOT EXISTS by_plan ON members(sid, plan_id);
COMMIT;
"""


@dataclass(frozen=True)
class Plan:
    plan_id: str
    title: str
    revision: int
    job_ids: tuple[str, ...]
    paused: bool = False


def paused_plans(db, sid=None):
    # Older snapshots and runtime databases have no suspension table.
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='plan_pauses'").fetchone():
        return set()
    if sid is None:
        return set(db.execute("SELECT sid,plan_id FROM plan_pauses"))
    return set(db.execute("SELECT sid,plan_id FROM plan_pauses WHERE sid=?", (sid,)))


def insert_pauses(db, rows):
    if not rows:
        return
    db.execute("""CREATE TABLE IF NOT EXISTS plan_pauses (
        sid TEXT NOT NULL, plan_id TEXT NOT NULL, PRIMARY KEY(sid, plan_id),
        FOREIGN KEY(sid, plan_id) REFERENCES plans(sid,id) ON DELETE CASCADE
    )""")
    db.executemany("INSERT INTO plan_pauses VALUES (?,?)", rows)


class UnchangedTitle(ValueError):
    """A title-only change must actually rename the plan."""


class PlanConflict(ValueError):
    """A stale version or an existing membership requires a fresh selection."""


@contextmanager
def open_preview(workspace: Path, authorize: Callable[[PrincipalContext, ReminderOperation], bool]):
    """Require a verified offline database and a caller-supplied live policy."""
    verify(workspace)
    uri = (workspace / "snapshot.sqlite3").resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(SCHEMA)
        yield PlanPreview(db, authorize)


class PlanPreview:
    def __init__(self, db, authorize):
        self._db = db
        self._authorize = authorize

    @contextmanager
    def _boundary(self, operation):
        # The runtime adapter owns the outer transaction and version check.
        if self._db.in_transaction:
            yield
            return
        with self._db:
            self._db.execute("BEGIN" if operation is ReminderOperation.VIEW else "BEGIN IMMEDIATE")
            yield

    @contextmanager
    def _transaction(self, actor, operation):
        with self._boundary(operation):
            sid = actor.session_id
            if not actor.adapter_scope or actor.adapter_scope != adapter_from_session_id(sid):
                raise PermissionError
            if actor.kind is PrincipalKind.BOT:
                if (not actor.trusted or not actor.is_autonomy_event or actor.bot_id in UNTRUSTED_IDS
                        or actor.principal_id != build_bot_principal_id(actor.adapter_scope, actor.bot_id)):
                    raise PermissionError
            elif (actor.kind is not PrincipalKind.USER or actor.principal_id in UNTRUSTED_IDS
                  or actor.origin not in (EventOrigin.USER_MESSAGE, EventOrigin.GROUP_PROACTIVE_CHAT)):
                raise PermissionError
            if self._authorize(actor, operation) is not True:
                raise PermissionError
            yield (sid, actor.kind.value, actor.principal_id)

    @staticmethod
    def _check_member(actor, job_id, payload, operation):
        item = json.loads(payload) if payload else {}
        if (item.get("owner_type") != actor.kind.value or item.get("owner_id") != actor.principal_id
                or item.get("job_id") != job_id or not can_manage_reminder(
                    actor, item, operation=operation, sid=actor.session_id, admin_users=(),
                )):
            raise PermissionError("子任务不可用")

    def list_plans(self, actor: PrincipalContext) -> list[Plan]:
        with self._transaction(actor, ReminderOperation.VIEW) as owner:
            rows = self._db.execute("""
                SELECT p.id, p.title, p.revision, m.job_id, e.payload FROM plans p
                LEFT JOIN members m ON m.sid=p.sid AND m.plan_id=p.id
                LEFT JOIN entries e ON e.document=m.document AND e.sid=m.sid AND e.job_id=m.job_id
                WHERE p.sid=? AND p.owner_type=? AND p.owner_id=?
                ORDER BY p.rowid, e.position
            """, owner)
            groups = {}
            for plan_id, title, revision, job_id, payload in rows:
                jobs = groups.setdefault((plan_id, title, revision), [])
                if job_id is not None:
                    self._check_member(actor, job_id, payload, ReminderOperation.VIEW)
                    jobs.append(job_id)
            paused = paused_plans(self._db, actor.session_id)
            return [Plan(*key, tuple(jobs), (actor.session_id, key[0]) in paused)
                    for key, jobs in groups.items()]

    def set_paused(self, actor, plan_id, revision, paused):
        if not self._db.in_transaction or type(paused) is not bool:
            raise PlanConflict("计划暂停需要运行时调度事务")
        with self._transaction(actor, ReminderOperation.EDIT) as owner:
            self._claim(owner, plan_id, revision)
            key = (actor.session_id, plan_id)
            if (key in paused_plans(self._db, actor.session_id)) == paused:
                raise PlanConflict("计划状态未改变")
            if paused:
                insert_pauses(self._db, [key])
            else:
                self._db.execute("DELETE FROM plan_pauses WHERE sid=? AND plan_id=?", key)

    def _attach(self, actor, plan_id, job_ids):
        if isinstance(job_ids, str):
            raise ValueError("需要任务编号列表")
        for job_id in job_ids:
            if not isinstance(job_id, str) or not job_id.strip():
                raise ValueError("需要明确的任务编号")
            row = self._db.execute(
                "SELECT payload FROM entries WHERE document=? AND sid=? AND job_id=?",
                (REMINDERS, actor.session_id, job_id),
            ).fetchone()
            self._check_member(actor, job_id, row[0] if row else None, ReminderOperation.EDIT)
            try:
                self._db.execute("INSERT INTO members(sid, plan_id, job_id) VALUES (?, ?, ?)",
                                 (actor.session_id, plan_id, job_id))
            except sqlite3.IntegrityError as error:
                raise PlanConflict("任务已有归属，请先移出原计划") from error

    def create(self, actor: PrincipalContext, title: str, job_ids: tuple[str, ...] = ()) -> str:
        if not isinstance(title, str) or not title.strip():
            raise ValueError("计划标题不能为空")
        with self._transaction(actor, ReminderOperation.EDIT) as owner:
            plan_id = uuid.uuid4().hex
            self._db.execute(
                "INSERT INTO plans(sid, owner_type, owner_id, id, title) VALUES (?, ?, ?, ?, ?)",
                (*owner, plan_id, title.strip()),
            )
            self._attach(actor, plan_id, job_ids)
            return plan_id

    def _claim(self, owner, plan_id, revision):
        if (not isinstance(plan_id, str) or not plan_id.strip() or type(revision) is not int
                or not 0 < revision < 2**63 - 1):
            raise PlanConflict("计划编号或版本无效")
        changed = self._db.execute("""
            UPDATE plans SET revision=revision+1
            WHERE sid=? AND owner_type=? AND owner_id=? AND id=? AND revision=?
        """, (*owner, plan_id, revision))
        if changed.rowcount != 1:
            raise PlanConflict("计划不可用或已更新")

    def change(
        self,
        actor: PrincipalContext,
        plan_id: str,
        revision: int,
        *,
        title: str | None = None,
        add: tuple[str, ...] = (),
        remove: tuple[str, ...] = (),
    ) -> bool | None:
        """Return rename status only when a title was submitted."""
        if title is not None and (not isinstance(title, str) or not title.strip()):
            raise ValueError("计划标题不能为空")
        if (
            isinstance(remove, str)
            or not (title or add or remove)
            or set(add).intersection(remove)
        ):
            raise ValueError("请选择要加入或移出的不同任务")
        with self._transaction(actor, ReminderOperation.EDIT) as owner:
            self._claim(owner, plan_id, revision)
            renamed = None
            if title is not None:
                name = title.strip()
                renamed = (
                    self._db.execute(
                        "UPDATE plans SET title=? WHERE sid=? AND id=? AND title<>?",
                        (name, actor.session_id, plan_id, name),
                    ).rowcount
                    == 1
                )
                if not (renamed or add or remove):
                    raise UnchangedTitle("标题未改变")
            for job_id in remove:
                changed = self._db.execute(
                    "DELETE FROM members WHERE sid=? AND plan_id=? AND job_id=?",
                    (actor.session_id, plan_id, job_id),
                )
                if changed.rowcount != 1:
                    raise PlanConflict("子任务不可用或已移出")
            self._attach(actor, plan_id, add)
            return renamed

    def dissolve(self, actor: PrincipalContext, plan_id: str, revision: int) -> None:
        with self._transaction(actor, ReminderOperation.EDIT) as owner:
            self._claim(owner, plan_id, revision)
            self._db.execute("DELETE FROM plans WHERE sid=? AND id=?", (actor.session_id, plan_id))
