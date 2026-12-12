"""Rehearse a JSON round trip in a new, standalone SQLite workspace."""

import argparse
import hashlib
import json
import sqlite3
import stat
from contextlib import closing
from decimal import Decimal
from pathlib import Path

if __package__:
    from .state_validation import (
        ReminderStorageError,
        validate_autonomy_state,
        validate_records,
    )
else:
    from state_validation import (
        ReminderStorageError,
        validate_autonomy_state,
        validate_records,
    )


REMINDERS = "reminders.json"
AUTONOMY = "autonomous_state.json"
FILES = (REMINDERS, AUTONOMY, "delivery_state.json")
SCHEMA = """
BEGIN IMMEDIATE;
PRAGMA user_version = 1;
CREATE TABLE documents (
    name TEXT PRIMARY KEY NOT NULL, sha256 TEXT NOT NULL, root TEXT NOT NULL
);
CREATE TABLE sessions (
    document TEXT NOT NULL REFERENCES documents(name),
    sid TEXT NOT NULL, position INTEGER NOT NULL, attributes TEXT,
    PRIMARY KEY (document, sid), UNIQUE (document, position)
);
CREATE TABLE entries (
    document TEXT NOT NULL, sid TEXT NOT NULL, position INTEGER NOT NULL,
    job_id TEXT, payload TEXT NOT NULL,
    PRIMARY KEY (document, sid, position),
    UNIQUE (document, sid, job_id),
    FOREIGN KEY (document, sid) REFERENCES sessions(document, sid)
);
"""


def _encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ReminderStorageError("JSON 存在重复字段")
    return obj


def _checked_float(literal):
    value = float(literal)
    if Decimal(literal) != Decimal(str(value)):
        raise ReminderStorageError("数值精度无法保留")
    return value


def _parse(name, raw):
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object, parse_float=_checked_float)
    if not isinstance(data, dict):
        raise ReminderStorageError(f"{name} 顶层必须是对象")
    if name == AUTONOMY:
        validate_autonomy_state(data)
    else:
        validate_records(data, name)
    return data


def _read_source(folder):
    for name in ("followup_pending.json", *FILES):
        path = folder / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if name == "followup_pending.json":
            raise ReminderStorageError("请先由原插件恢复未完成的跟进事务")
        if not stat.S_ISREG(info.st_mode) or path.is_symlink():
            raise ReminderStorageError(f"{name} 必须是常规文件")
        yield name, path.read_bytes()


def _job_key(name, item):
    # Receipt snapshots may repeat the same job. Only reminders have a unique key.
    if name == REMINDERS and item.get("job_id"):
        return str(item["job_id"])
    return None


def _insert(db, name, raw):
    data = _parse(name, raw)
    sessions = data.get("sessions", {}) if name == AUTONOMY else data
    root = dict(data) if name == AUTONOMY else {}
    if "sessions" in root:
        root["sessions"] = {}
    db.execute("INSERT INTO documents VALUES (?, ?, ?)",
               (name, hashlib.sha256(raw).hexdigest(), _encode(root)))
    for pos, (sid, value) in enumerate(sessions.items()):
        attributes = _encode(value) if name == AUTONOMY else None
        db.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)", (name, sid, pos, attributes))
        if name != AUTONOMY:
            db.executemany("INSERT INTO entries VALUES (?, ?, ?, ?, ?)", (
                (name, sid, i, _job_key(name, item), _encode(item)) for i, item in enumerate(value)
            ))


def _export(db, name, root):
    data = json.loads(root)
    if not isinstance(data, dict) or (data.get("sessions", {}) if name == AUTONOMY else data) != {}:
        raise ReminderStorageError("文档根字段不一致")
    for sid, attributes in db.execute(
        "SELECT sid, attributes FROM sessions WHERE document=? ORDER BY position", (name,)
    ):
        if name == AUTONOMY:
            data["sessions"][sid] = json.loads(attributes)
        else:
            if attributes is not None:
                raise ReminderStorageError("会话属性不一致")
            data[sid] = []
    for sid, job_id, payload in db.execute(
        "SELECT sid, job_id, payload FROM entries WHERE document=? ORDER BY sid, position", (name,)
    ):
        item = json.loads(payload)
        if name == AUTONOMY or job_id != _job_key(name, item):
            raise ReminderStorageError("任务索引不一致")
        data[sid].append(item)
    return data


def _verified_export(workspace):
    backup = dict(_read_source(workspace / "backup"))
    uri = (workspace / "snapshot.sqlite3").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        if (db.execute("PRAGMA user_version").fetchone() != (1,)
                or db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                or db.execute("PRAGMA foreign_key_check").fetchone()):
            raise ReminderStorageError("数据库版本或完整性检查失败")
        rows = db.execute("SELECT name, sha256, root FROM documents").fetchall()
        if not backup or set(backup) != {row[0] for row in rows}:
            raise ReminderStorageError("备份文件清单不一致")
        exported = {}
        for name, digest, root in rows:
            raw = backup[name]
            if hashlib.sha256(raw).hexdigest() != digest:
                raise ReminderStorageError(f"{name} 备份校验失败")
            data = _export(db, name, root)
            if _encode(data) != _encode(_parse(name, raw)):
                raise ReminderStorageError(f"{name} 往返内容不一致")
            exported[name] = _encode(data).encode("utf-8")
        return exported


def verify(workspace):
    """Reopen the artifacts and reject incomplete or changed rehearsals."""
    if not (workspace / "READY").is_file():
        raise ReminderStorageError("演练未完成")
    exported = _verified_export(workspace)
    if exported != dict(_read_source(workspace / "restored")):
        raise ReminderStorageError("回退文件与数据库不一致")
    return exported


def rehearse(source, workspace, *, require_all=False):
    """Only write to a new sibling or external directory. Never switch live storage."""
    source = source.resolve(strict=True)
    if workspace.resolve().is_relative_to(source):
        raise ValueError("输出必须位于源目录之外")
    files = dict(_read_source(source))
    if not files:
        raise ReminderStorageError("没有可演练的状态文件")
    if require_all and set(files) != set(FILES):
        raise ReminderStorageError("未提供全部三份状态文件")
    workspace.mkdir(mode=0o700)
    backup = workspace / "backup"
    backup.mkdir()
    for name, raw in files.items():
        (backup / name).write_bytes(raw)
    with closing(sqlite3.connect(workspace / "snapshot.sqlite3")) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(SCHEMA)
        for name, raw in files.items():
            _insert(db, name, raw)
    exported = _verified_export(workspace)
    restored = workspace / "restored"
    restored.mkdir()
    for name, raw in exported.items():
        (restored / name).write_bytes(raw)
    if dict(_read_source(restored)) != exported or dict(_read_source(source)) != files:
        raise ReminderStorageError("演练期间文件发生变化")
    (workspace / "READY").touch(exist_ok=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", type=Path)
    parser.add_argument("--source", type=Path, help="Offline copy. Omit to verify an existing rehearsal.")
    parser.add_argument("--require-all", action="store_true", help="Require all three state files.")
    args = parser.parse_args()
    if args.source is not None:
        rehearse(args.source, args.workspace, require_all=args.require_all)
    documents = verify(args.workspace)
    for filename in FILES:
        if filename not in documents:
            print(f"{filename}: absent")
            continue
        state = json.loads(documents[filename])
        if filename == AUTONOMY:
            sessions = state.get("sessions", {})
            count = sum(len(s.get("intents", [])) for s in sessions.values())
        else:
            sessions = state
            count = sum(map(len, sessions.values()))
        print(f"{filename}: {len(sessions)} sessions, {count} records")
    if args.require_all and set(documents) != set(FILES):
        parser.error("Missing required state files")
    print("SQLite round trip verified. Live storage unchanged.")
