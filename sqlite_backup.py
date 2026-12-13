"""Point-in-time JSON backups with a versioned plan sidecar and completion manifest."""

import hashlib
import json
import os
import sqlite3
import stat
from pathlib import Path

from .identity import UNTRUSTED_IDS, adapter_from_session_id, build_bot_principal_id
from .offline_store import FILES, REMINDERS, _encode, _export, _parse, _unique_object
from .plan_preview import insert_pauses, paused_plans
from .state_validation import ReminderStorageError

PLAN_FILE = "plans.json"
MANIFEST = "manifest.json"
_COLUMNS = {
    "plans": ("sid", "id", "owner_type", "owner_id", "title", "revision"),
    "members": ("sid", "plan_id", "job_id", "document"),
}


def _plan_rows(db, sid=None):
    where = "" if sid is None else " WHERE sid=?"
    args = () if sid is None else (sid,)
    rows = {
        table: [
            dict(zip(columns, row, strict=True))
            for row in db.execute(
                f"SELECT {','.join(columns)} FROM {table}{where} ORDER BY rowid", args
            )
        ]
        for table, columns in _COLUMNS.items()
    }
    paused = paused_plans(db, sid)
    for plan in rows["plans"]:
        if (plan["sid"], plan["id"]) in paused:
            plan["paused"] = True
    return rows


def _check_plans(data, lookup):
    if not isinstance(data, dict) or data.keys() != _COLUMNS.keys():
        raise ReminderStorageError("计划备份缺少表或包含未知表")
    for table, columns in _COLUMNS.items():
        if not isinstance(data[table], list):
            raise ReminderStorageError("计划表必须为列表")
        for row in data[table]:
            if (
                not isinstance(row, dict)
                or row.keys()
                != set(columns)
                | (
                    {"paused"}
                    if table == "plans" and row.get("paused") is True
                    else set()
                )
                or any(
                    not isinstance(row[k], str) or not row[k].strip()
                    for k in columns
                    if k != "revision"
                )
            ):
                raise ReminderStorageError("计划记录字段不合法")

    owners = {}
    for plan in data["plans"]:
        sid, key = plan["sid"], plan["id"]
        kind, owner = plan["owner_type"], plan["owner_id"]
        version = plan["revision"]
        adapter = adapter_from_session_id(sid)
        if (
            not adapter
            or (sid, key) in owners
            or type(version) is not int
            or not 0 < version < 2**63
            or kind not in ("user", "bot")
            or owner.strip() in UNTRUSTED_IDS
        ):
            raise ReminderStorageError("计划标识、版本或归属不合法")
        if kind == "bot":
            bot_id = owner.split(":", 2)[-1].strip()
            if bot_id in UNTRUSTED_IDS or owner != build_bot_principal_id(
                adapter, bot_id
            ):
                raise ReminderStorageError("计划机器人身份与会话不符")
        owners[sid, key] = (kind, owner, adapter)

    paused = {(p["sid"], p["id"]) for p in data["plans"] if p.get("paused")}
    assigned = set()
    for member in data["members"]:
        sid, job = member["sid"], member["job_id"]
        owner = owners.get((sid, member["plan_id"]))
        if not owner or member["document"] != REMINDERS or (sid, job) in assigned:
            raise ReminderStorageError("计划成员重复或缺少关联计划")
        item = lookup(sid, job)
        if (
            not isinstance(item, dict)
            or item.get("job_id") != job
            or item.get("_plan_pause_id")
            != (member["plan_id"] if (sid, member["plan_id"]) in paused else None)
            or (
                item.get("owner_type"),
                item.get("owner_id"),
                item.get("owner_adapter_name", owner[2]),
            )
            != owner
        ):
            raise ReminderStorageError("计划成员不存在或归属不一致")
        assigned.add((sid, job))
    return assigned


def _check_against_db(db, plans, sid=None, *, restoring=False):
    def lookup(sid, job):
        row = db.execute(
            "SELECT payload FROM entries WHERE document=? AND sid=? AND job_id=?",
            (REMINDERS, sid, job),
        ).fetchone()
        return json.loads(row[0]) if row else None

    assigned = _check_plans(plans, lookup)
    if restoring:
        return
    where = "" if sid is None else " AND sid=?"
    args = (REMINDERS,) if sid is None else (REMINDERS, sid)
    for session, key, raw in db.execute(
        "SELECT sid,job_id,payload FROM entries WHERE document=?" + where, args
    ):
        if (session, key) not in assigned and json.loads(raw).get(
            "_plan_pause_id"
        ) is not None:
            raise ReminderStorageError("暂停的子任务缺少计划关联")


def read_plans(db: sqlite3.Connection) -> dict:
    """Read links in creation order and verify their owner and session boundaries."""
    plans = _plan_rows(db)
    _check_against_db(db, plans)
    return plans


def validate_plans(db: sqlite3.Connection, sid=None) -> None:
    """Check stored links, including owner constraints not covered by SQLite foreign keys."""
    _check_against_db(db, _plan_rows(db, sid), sid)


def insert_plans(db: sqlite3.Connection, plans: dict) -> None:
    """Import into an initialized database without committing the caller's transaction."""
    if not db.in_transaction:
        raise RuntimeError("导入计划需要写事务")
    _check_against_db(db, plans, restoring=True)
    db.execute("SAVEPOINT restore_plans")
    try:
        for table, columns in _COLUMNS.items():
            db.executemany(
                f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join(':' + k for k in columns)})",
                plans[table],
            )
        insert_pauses(
            db, [(p["sid"], p["id"]) for p in plans["plans"] if p.get("paused")]
        )
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK TO restore_plans")
            db.execute("RELEASE restore_plans")
        raise
    db.execute("RELEASE restore_plans")


def _write(path, raw):
    with path.open("xb") as file:
        file.write(raw)
        file.flush()
        os.fsync(file.fileno())
    if path.read_bytes() != raw:
        raise ReminderStorageError("备份写入核验失败")


def export_backup(db: sqlite3.Connection, target: Path) -> None:
    """Write current rows, never comparing them to the original import hashes."""
    write_backup(target, *snapshot(db))


def snapshot(db: sqlite3.Connection) -> tuple[dict[str, bytes], dict]:
    """Materialize one generation before releasing an online reader's lock."""
    if not db.in_transaction:
        raise RuntimeError("导出需要一致的读取事务")
    roots = dict(db.execute("SELECT name, root FROM documents"))
    if set(roots) != set(FILES) or db.execute("PRAGMA foreign_key_check").fetchone():
        raise ReminderStorageError("备份文档缺失或数据库存在孤立记录")
    plans = read_plans(db)
    documents = {}
    for name in FILES:
        raw = _encode(_export(db, name, roots[name])).encode()
        _parse(name, raw)
        documents[name] = raw
    return documents, plans


def write_backup(target: Path, documents: dict[str, bytes], plans: dict) -> None:
    target.mkdir(mode=0o700)
    hashes = {}
    for name in (*FILES, PLAN_FILE):
        raw = _encode(plans).encode() if name == PLAN_FILE else documents[name]
        _write(target / name, raw)
        hashes[name] = hashlib.sha256(raw).hexdigest()
    # Publish the completion marker only after its bytes have been flushed and checked.
    pending = target / "manifest.tmp"
    _write(pending, _encode({"version": 1, "sha256": hashes}).encode())
    pending.rename(target / MANIFEST)


def read_backup(target: Path) -> tuple[dict[str, bytes], dict]:
    """Check the complete file set, hashes, JSON shapes and plan links before restoring."""
    try:
        return _read_backup(target)
    except (ValueError, TypeError) as error:
        raise ReminderStorageError("备份包含不合法的 JSON 数据") from error


def _read_backup(target):
    names = {*FILES, PLAN_FILE, MANIFEST}
    if target.is_symlink() or {p.name for p in target.iterdir()} != names:
        raise ReminderStorageError("备份目录不完整或包含未知文件")
    raw = {}
    for name in names:
        path = target / name
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ReminderStorageError("备份只接受常规文件")
        raw[name] = path.read_bytes()
    manifest = json.loads(raw.pop(MANIFEST).decode(), object_pairs_hook=_unique_object)
    hashes = {
        name: hashlib.sha256(content).hexdigest() for name, content in raw.items()
    }
    if (
        manifest != {"version": 1, "sha256": hashes}
        or type(manifest["version"]) is not int
    ):
        raise ReminderStorageError("备份版本或文件校验失败")
    plans = json.loads(raw.pop(PLAN_FILE).decode(), object_pairs_hook=_unique_object)
    index = {}
    for name, content in raw.items():
        data = _parse(name, content)
        if _encode(data).encode() != content:
            raise ReminderStorageError("备份文档与导出格式不符")
        if name == REMINDERS:
            index = {
                (sid, item["job_id"]): item
                for sid, rows in data.items()
                for item in rows
                if isinstance(item.get("job_id"), str)
            }
    assigned = _check_plans(plans, lambda sid, job: index.get((sid, job)))
    if any(
        item.get("_plan_pause_id") is not None and key not in assigned
        for key, item in index.items()
    ):
        raise ReminderStorageError("暂停的子任务缺少计划关联")
    return raw, plans


def read_json_fallback(target: Path) -> dict[str, bytes]:
    """Preserve suspensions as reversible manual pauses in the group-free JSON copy."""
    documents, _ = read_backup(target)
    return json_fallback(documents)


def json_fallback(documents: dict[str, bytes]) -> dict[str, bytes]:
    """Derive a separate rollback copy from already verified document bytes."""
    documents = documents.copy()
    data = _parse(REMINDERS, documents[REMINDERS])
    for rows in data.values():
        for item in rows:
            paused = item.pop("_plan_pause_id", None)
            missed = item.pop("_plan_missed_at", None)
            if paused or missed:
                item["paused"] = True
    documents[REMINDERS] = _encode(data).encode()
    return documents
