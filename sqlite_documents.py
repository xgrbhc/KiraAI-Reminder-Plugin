"""Synchronous, transaction-scoped operations for the isolated SQLite adapter."""

import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from . import offline_store, plan_preview, sqlite_backup
from .offline_store import (
    AUTONOMY,
    FILES,
    REMINDERS,
    _encode,
    _export,
    _job_key,
    _parse,
)
from .state_validation import ReminderStorageError

VERSION = 3
DELIVERIES = "delivery_state.json"


@contextmanager
def transaction(path: Path, *, write=False, read_only=False):
    """Open only existing databases. Each connection belongs to one worker call."""
    mode = "ro" if read_only else "rw"
    with (
        closing(
            sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=2)
        ) as db,
        db,
    ):
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        if db.execute("PRAGMA user_version").fetchone() not in ((2,), (VERSION,)):
            raise ReminderStorageError("不支持的数据库版本或初始化未完成")
        yield db


def revision(db):
    row = db.execute("SELECT version, pending FROM store_state WHERE id=1").fetchone()
    if not row or type(row[0]) is not int or row[0] < 0 or row[1] not in (0, 1):
        raise ReminderStorageError("数据库版本记录损坏")
    return row


def _snapshot(source):
    documents = offline_store.verify(source)
    uri = (source / "snapshot.sqlite3").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        roots = dict(db.execute("SELECT name, root FROM documents"))
        if {
            name: _encode(_export(db, name, root)).encode()
            for name, root in roots.items()
        } != documents:
            raise ReminderStorageError("演练快照在导入时发生变化")
        tables = db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('plans','members')"
        )
        names = {row[0] for row in tables}
        if names and names != {"plans", "members"}:
            raise ReminderStorageError("计划表不完整")
        return documents, sqlite_backup.read_plans(db) if names else None


def create(path, snapshot, backup):
    if snapshot is not None and backup is not None:
        raise ValueError("只能选择一种导入来源")
    documents, plans = {}, None
    if snapshot is not None:
        documents, plans = _snapshot(snapshot)
    if backup is not None:
        documents, plans = sqlite_backup.read_backup(backup)
    create_from_data(path, documents, plans)


def create_from_data(path, documents, plans):
    """Build from the same in-memory snapshot that passed validation."""
    # Reserve the name exclusively. Interrupted initialization stays at schema v0/v1.
    with path.open("xb"):
        pass
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(offline_store.SCHEMA)
        db.commit()
        db.executescript(plan_preview.SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        for name in FILES:
            offline_store._insert(db, name, documents.get(name, b"{}"))
        if plans is not None:
            sqlite_backup.insert_plans(db, plans)
        sqlite_backup.validate_plans(db)
        db.execute("""CREATE TABLE store_state(
            id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL,
            pending INTEGER NOT NULL CHECK(pending IN (0,1)))""")
        db.execute("INSERT INTO store_state VALUES(1,0,0)")
        db.execute(f"PRAGMA user_version={VERSION}")


def check(path):
    with transaction(path) as db:
        revision(db)
        if (
            db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
            or db.execute("PRAGMA foreign_key_check").fetchone()
            or {row[0] for row in db.execute("SELECT name FROM documents")}
            != set(FILES)
        ):
            raise ReminderStorageError("SQLite 状态库完整性校验失败")
        for name in FILES:
            read(db, name)
        sqlite_backup.validate_plans(db)


def read(db, name, sid=None):
    if sid is None:
        row = db.execute("SELECT root FROM documents WHERE name=?", (name,)).fetchone()
        if row is None:
            raise ReminderStorageError(f"缺少数据文档 {name}")
        data = _export(db, name, row[0])
    else:
        session = db.execute(
            "SELECT attributes FROM sessions WHERE document=? AND sid=?", (name, sid)
        ).fetchone()
        if session is None:
            return {}
        if name == AUTONOMY:
            data = {"sessions": {sid: json.loads(session[0])}}
        else:
            records = []
            for key, raw in db.execute(
                "SELECT job_id, payload FROM entries WHERE document=? AND sid=? ORDER BY position",
                (name, sid),
            ):
                item = json.loads(raw)
                if not isinstance(item, dict) or _job_key(name, item) != key:
                    raise ReminderStorageError("任务索引不一致")
                records.append(item)
            data = {sid: records}
    _parse(name, _encode(data).encode())
    return data


def _write_session(db, name, sid, value, position):
    db.execute(
        """
        INSERT INTO sessions VALUES (?, ?, ?, ?)
        ON CONFLICT(document,sid) DO UPDATE SET position=excluded.position, attributes=excluded.attributes
    """,
        (name, sid, position, _encode(value) if name == AUTONOMY else None),
    )
    if name != AUTONOMY:
        db.execute("DELETE FROM entries WHERE document=? AND sid=?", (name, sid))
        db.executemany(
            "INSERT INTO entries VALUES (?, ?, ?, ?, ?)",
            (
                (name, sid, i, _job_key(name, item), _encode(item))
                for i, item in enumerate(value)
            ),
        )


def replace(db, name, before, after, sid=None):
    """Touch changed sessions only. Defer references until their final job keys exist."""
    if (
        name == REMINDERS
        and sid is not None
        and before.keys() == {sid}
        and isinstance(after, dict)
        and after.keys() == {sid}
    ):
        result = _update_in_place(db, sid, before[sid], after[sid])
        if result is not None:
            return result
    raw = _encode(after)
    if raw == _encode(before):
        return False
    if _parse(name, raw.encode()) != after:
        raise ReminderStorageError("状态含无法无损保存的字段")
    db.execute("PRAGMA defer_foreign_keys=ON")
    if name == AUTONOMY:
        root = dict(after)
        if "sessions" in root:
            root["sessions"] = {}
        before, after = before.get("sessions", {}), after.get("sessions", {})
        if sid is None:
            db.execute(
                "UPDATE documents SET root=? WHERE name=?", (_encode(root), name)
            )
        elif after:
            saved = json.loads(
                db.execute(
                    "SELECT root FROM documents WHERE name=?", (name,)
                ).fetchone()[0]
            )
            if "sessions" not in saved:
                saved["sessions"] = {}
                db.execute(
                    "UPDATE documents SET root=? WHERE name=?", (_encode(saved), name)
                )
    if sid is not None:
        if set(after) - {sid}:
            raise ReminderStorageError("单会话事务不能修改其他会话")
        row = db.execute(
            "SELECT position FROM sessions WHERE document=? AND sid=?", (name, sid)
        ).fetchone()
        offset = (
            row[0]
            if row
            else db.execute(
                "SELECT COALESCE(MAX(position),-1)+1 FROM sessions WHERE document=?",
                (name,),
            ).fetchone()[0]
        )
    else:
        offset = 0
    reordered = sid is None and list(before) != list(after)
    if reordered:
        db.execute("UPDATE sessions SET position=-position-1 WHERE document=?", (name,))
    for removed in before.keys() - after.keys():
        db.execute("DELETE FROM entries WHERE document=? AND sid=?", (name, removed))
        db.execute("DELETE FROM sessions WHERE document=? AND sid=?", (name, removed))
    for pos, (key, value) in enumerate(after.items(), start=offset):
        if key not in before or _encode(before[key]) != _encode(value):
            _write_session(db, name, key, value, pos)
        elif reordered:
            db.execute(
                "UPDATE sessions SET position=? WHERE document=? AND sid=?",
                (pos, name, key),
            )
    return True


def _update_in_place(db, sid, before, after):
    """Keep position and keys stable. Structural changes use full document validation."""
    if (
        not isinstance(after, list)
        or len(before) != len(after)
        or any(
            not isinstance(new, dict)
            or not isinstance(old.get("job_id"), str)
            or not old["job_id"]
            or old["job_id"] != new.get("job_id")
            for old, new in zip(before, after, strict=True)
        )
    ):
        return None
    changed, records = [], []
    # Compare canonical JSON, preserving key order and distinctions such as 1 vs true.
    for old, new in zip(before, after, strict=True):
        raw = _encode(new)
        if raw != _encode(old):
            changed.append((raw, REMINDERS, sid, old["job_id"]))
            records.append(new)
    if not changed:
        return False
    if _parse(REMINDERS, _encode({sid: records}).encode()) != {sid: records}:
        raise ReminderStorageError("状态含无法无损保存的字段")
    cursor = db.executemany(
        "UPDATE entries SET payload=? WHERE document=? AND sid=? AND job_id=?", changed
    )
    if cursor.rowcount != len(changed):
        raise ReminderStorageError("任务索引不一致")
    return True


def reconcile_members(db, before, after, sid):
    """Unlink deleted jobs. A surviving job cannot silently change its plan owner."""
    if sid is not None:
        old, new = before.get(sid, []), after.get(sid, [])
        # Content-only edits cannot affect previously verified links.
        if len(old) == len(new) and all(
            a.get("job_id") == b.get("job_id")
            and a.get("owner_type") == b.get("owner_type")
            and a.get("owner_id") == b.get("owner_id")
            and a.get("owner_adapter_name") == b.get("owner_adapter_name")
            and a.get("_plan_pause_id") == b.get("_plan_pause_id")
            and ("owner_adapter_name" in a) == ("owner_adapter_name" in b)
            for a, b in zip(old, new, strict=True)
        ):
            return []
    where = "" if sid is None else " AND m.sid=?"
    removed = db.execute(
        """
        SELECT m.rowid,m.sid,m.plan_id,m.job_id FROM members m
        LEFT JOIN entries e ON (m.document,m.sid,m.job_id)=(e.document,e.sid,e.job_id)
        WHERE e.job_id IS NULL
    """
        + where,
        () if sid is None else (sid,),
    ).fetchall()
    db.executemany("DELETE FROM members WHERE rowid=?", ((row[0],) for row in removed))
    db.executemany(
        "UPDATE plans SET revision=revision+1 WHERE sid=? AND id=?",
        {(sid, pid) for _, sid, pid, _ in removed},
    )
    sqlite_backup.validate_plans(db, sid)
    return removed


def restore_members(db, removed):
    db.executemany(
        "INSERT INTO members(rowid,sid,plan_id,job_id) VALUES(?,?,?,?)", removed
    )
    db.executemany(
        "UPDATE plans SET revision=revision-1 WHERE sid=? AND id=?",
        {(sid, pid) for _, sid, pid, _ in removed},
    )
    sqlite_backup.validate_plans(db)
