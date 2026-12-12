"""Disposable, synchronous transaction experiments on verified document copies only.

This is not a live storage adapter. A caller supplies authorized offline changes and
a compensating scheduler callback. Startup reconciliation requires an empty scheduler
and exclusive access. Plan tables and model or platform delivery are out of scope.
"""

import json
import sqlite3
from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from .job_sync import inactive
from .offline_store import (
    AUTONOMY,
    REMINDERS,
    SCHEMA,
    _encode,
    _insert,
    _job_key,
    verify,
)
from .state_validation import (
    ReminderStorageError,
    validate_autonomy_state,
    validate_records,
)
from .time_utils import get_local_now, parse_time_string


class TrialConflict(RuntimeError):
    """The caller must refresh the session or finish startup reconciliation."""


@dataclass(frozen=True)
class Session:
    sid: str
    revision: int
    reminders: list[dict]
    autonomy: dict
    pending: bool = False


@contextmanager
def open_trial(workspace: Path):
    """Import only verified bytes into a private database, never opening the source for writes."""
    documents = verify(workspace)
    with TemporaryDirectory(prefix="reminder-trial-") as folder:
        path = Path(folder) / "trial.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript(SCHEMA)
            for name, raw in documents.items():
                _insert(db, name, raw)
            db.execute(
                "CREATE TABLE revisions (sid TEXT PRIMARY KEY, version INTEGER, pending INTEGER)"
            )
            db.execute(
                """INSERT INTO revisions SELECT sid, 0, 0 FROM sessions
                   WHERE document IN (?, ?) GROUP BY sid HAVING COUNT(*)=2""",
                (REMINDERS, AUTONOMY),
            )
        yield _SQLiteTrial(path)


class _SQLiteTrial:
    """Operate on one existing reminder/autonomy pair per transaction."""

    def __init__(self, path):
        self._uri = path.as_uri() + "?mode=rw"

    @contextmanager
    def _transaction(self, *, write=False):
        with closing(sqlite3.connect(self._uri, uri=True)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    @staticmethod
    def _load(db, sid):
        row = db.execute(
            """SELECT version, pending, attributes FROM revisions JOIN sessions USING (sid)
               WHERE sid=? AND document=?""",
            (sid, AUTONOMY),
        ).fetchone()
        if row is None:
            raise ReminderStorageError("演练要求同一会话已有提醒和自主状态")
        version, pending, attributes = row
        records = db.execute(
            "SELECT payload FROM entries WHERE document=? AND sid=? ORDER BY position",
            (REMINDERS, sid),
        )
        return Session(
            sid,
            version,
            [json.loads(payload) for (payload,) in records],
            json.loads(attributes),
            bool(pending),
        )

    def read(self, sid):
        with self._transaction() as db:
            return self._load(db, sid)

    @staticmethod
    def _replace(db, data):
        sid = data.sid
        validate_records({sid: data.reminders}, REMINDERS)
        validate_autonomy_state({"sessions": {sid: data.autonomy}})
        db.execute("DELETE FROM entries WHERE document=? AND sid=?", (REMINDERS, sid))
        db.executemany(
            "INSERT INTO entries VALUES (?, ?, ?, ?, ?)",
            (
                (REMINDERS, sid, i, _job_key(REMINDERS, r), _encode(r))
                for i, r in enumerate(data.reminders)
            ),
        )
        db.execute(
            "UPDATE sessions SET attributes=? WHERE document=? AND sid=?",
            (_encode(data.autonomy), AUTONOMY, sid),
        )
        db.execute(
            "UPDATE revisions SET version=version+1, pending=1 WHERE sid=?", (sid,)
        )

    def commit(self, session: Session, *, sync):
        """Persist the pair before invoking a reminder_job_commit callback outside the write lock."""
        session = deepcopy(session)
        sid = session.sid
        with self._transaction(write=True) as db:
            previous = self._load(db, sid)
            if previous.revision != session.revision or previous.pending:
                raise TrialConflict("会话版本已变更或等待调度恢复")
            self._replace(db, session)
        version = previous.revision + 1
        try:
            sync({sid: deepcopy(previous.reminders)}, {sid: session.reminders})
        except Exception:
            # The scheduler may itself have failed during compensation. Require a fresh rebuild.
            with self._transaction(write=True) as db:
                self._check_pending(db, sid, version)
                self._replace(db, previous)
            raise
        self._finish(sid, version)
        return version

    @staticmethod
    def _check_pending(db, sid, revision):
        if db.execute(
            "SELECT version, pending FROM revisions WHERE sid=?", (sid,)
        ).fetchone() != (revision, 1):
            raise TrialConflict("调度期间数据已变化，请重新核对")

    def _finish(self, sid, revision):
        with self._transaction(write=True) as db:
            self._check_pending(db, sid, revision)
            db.execute("UPDATE revisions SET pending=0 WHERE sid=?", (sid,))

    def restore(self, sid, *, permit, sync):
        """Rebuild from a fresh connection. The scheduler advances recurring anchors itself."""
        with self._transaction(write=True) as db:
            data = self._load(db, sid)
            db.execute("UPDATE revisions SET pending=1 WHERE sid=?", (sid,))
        now = get_local_now()
        eligible = []
        for record in data.reminders:
            if inactive(record) or not record.get("job_id"):
                continue
            if permit(data, record) is not True:
                continue
            anchor = parse_time_string(record["time"])
            # Unknown repeat values also fall back to a DateTrigger in ReminderScheduler.
            if anchor <= now and record.get("repeat") not in (
                "daily",
                "weekly",
                "monthly",
                "yearly",
                "interval",
            ):
                continue
            eligible.append(record)
        sync({}, {sid: eligible})
        self._finish(sid, data.revision)
