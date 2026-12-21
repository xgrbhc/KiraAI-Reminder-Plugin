"""Select an explicitly migrated local store. Never import or repair during startup."""

import asyncio
import hashlib
import json
import stat
from pathlib import Path

from . import offline_store as offline
from .sqlite_backup import MANIFEST, PLAN_FILE
from .state_validation import ReminderStorageError

DATABASE = "reminders.sqlite3"
MARKER = "sqlite-active.json"


def _present(path):
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(mode):
        raise ReminderStorageError("存储标记或数据库必须是常规文件")
    return True


def selected(folder):
    marker = _present(folder / MARKER)
    database = _present(folder / DATABASE)
    if marker != database:
        raise ReminderStorageError(
            "SQLite 切换不完整，已停止加载，请核对数据库和启用标记"
        )
    if (
        not marker
        and (folder / PLAN_FILE).is_file()
        and ((folder / MANIFEST).is_file() or (folder / "manifest.tmp").is_file())
    ):
        raise ReminderStorageError(
            "不能直接加载 SQLite 备份目录，请先用 restore 或 fallback 恢复到新目录"
        )
    return marker


def _hashes(documents):
    if documents.keys() != set(offline.FILES):
        raise ReminderStorageError("切换要求完整的三份 JSON 原件")
    return {key: hashlib.sha256(raw).hexdigest() for key, raw in documents.items()}


def _verify(folder):
    from . import sqlite_documents as sql

    with sql.transaction((folder / DATABASE).absolute()) as db:
        verify_source(folder, db)


def verify_source(folder, db):
    """Check selection and import hashes against one open snapshot."""
    fields = json.loads(
        (folder / MARKER).read_bytes(), object_pairs_hook=offline._unique_object
    )
    current = _hashes(dict(offline._read_source(folder)))
    imported = dict(db.execute("SELECT name,sha256 FROM documents"))
    if (
        not isinstance(fields, dict)
        or type(fields.get("version")) is not int
        or fields != {"version": 1, "source": current, "import": imported}
    ):
        raise ReminderStorageError(
            "SQLite 启用标记、导入来源或保留的 JSON 已变化，请核对备份"
        )


def publish_marker(folder, marker):
    """Publish only after the restored database and frozen source have been checked."""
    from .sqlite_backup import _write

    _write(folder / MARKER, offline._encode(marker).encode())
    _verify(folder)


async def open_selected(folder):
    if not selected(folder):
        return None
    from .sqlite_store import SQLiteStore

    await asyncio.to_thread(_verify, folder)
    return await SQLiteStore.open(folder / DATABASE)


async def activate(folder: Path, snapshot: Path, backup: Path):
    """Offline only. The caller must stop the plugin and retain the verified snapshot."""
    from .sqlite_backup import read_backup
    from .sqlite_store import SQLiteStore

    if selected(folder):
        raise ReminderStorageError("已启用 SQLite，禁止覆盖")
    expected = offline.verify(snapshot)
    raw = dict(offline._read_source(snapshot / "backup"))
    marker = {"version": 1, "source": _hashes(raw), "import": _hashes(expected)}
    if raw != dict(offline._read_source(folder)):
        raise ReminderStorageError("停写副本与当前 JSON 不符，请重新演练")
    db = await SQLiteStore.create(folder / DATABASE, snapshot=snapshot)
    try:
        await db.export(backup)
        docs, plans = read_backup(backup)
        if docs != expected or plans != {"plans": [], "members": []}:
            raise ReminderStorageError("首次切换只接受原始 JSON 快照，请核对导出结果")
        if raw != dict(offline._read_source(folder)):
            raise ReminderStorageError("切换期间 JSON 发生变化")
        publish_marker(folder, marker)
    finally:
        await db.close()
