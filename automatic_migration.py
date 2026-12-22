"""Stage the first SQLite runtime while the JSON scheduler is stopped."""

import asyncio
import hashlib
import json
import os
import tempfile
from pathlib import Path

from core.plugin import logger

from . import offline_store as offline
from . import sqlite_backup as archive
from . import sqlite_documents as sql
from . import storage_selection as selection
from .sqlite_store import SQLiteStore, _drain, _lock_file
from .state_validation import ReminderStorageError
from .storage import recover_followup_commit


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


def _sync_folder(folder):
    # Order directory changes on POSIX. Windows uses same-volume renames.
    if os.name != "nt":
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _backup(folder, stage, raw, hashes):
    """Keep byte-exact originals. A retry may reuse only an identical snapshot."""
    if not raw:
        return
    root = folder / "migration-backups"
    root.mkdir(mode=0o700, exist_ok=True)
    if root.resolve() != root:
        raise ReminderStorageError("迁移备份目录不能是链接")
    manifest = offline._encode({"version": 1, "source": hashes}).encode()
    target = root / ("auto-" + _hash(manifest))
    if not target.exists():
        draft = stage / "source"
        draft.mkdir(mode=0o700)
        for name, data in raw.items():
            archive._write(draft / name, data)
        archive._write(draft / selection.SOURCE_MANIFEST, manifest)
        _sync_folder(draft)
        draft.rename(target)
        _sync_folder(root)
    if (
        target.resolve() != target
        or (target / selection.SOURCE_MANIFEST).read_bytes() != manifest
        or dict(offline._read_source(target)) != raw
    ):
        raise ReminderStorageError("迁移备份与原件不一致")


def _prepare(folder, stage):
    raw = dict(offline._read_source(folder))
    hashes = selection._hashes(raw, partial=True)
    _backup(folder, stage, raw, hashes)
    docs = {name: raw.get(name, b"{}") for name in offline.FILES}
    expected = {
        name: offline._encode(offline._parse(name, data)).encode()
        for name, data in docs.items()
    }
    path = stage / selection.DATABASE
    sql.create_from_data(path, docs, None)
    sql.check(path)
    with sql.transaction(path, read_only=True) as db:
        if sql.revision(db) != (0, 0) or archive.snapshot(db) != (
            expected,
            {"plans": [], "members": []},
        ):
            raise ReminderStorageError("迁移前后文档或计划不一致")
    return raw


def _check_sidecars(folder):
    if any(
        selection._present(folder / (selection.DATABASE + suffix))
        for suffix in ("-wal", "-shm", "-journal")
    ):
        raise ReminderStorageError("发现未处理的 SQLite 辅助文件，已停止切换")


def _recover(folder):
    """Only unwind an unpublished, byte-identical database under the scheduler lock."""
    pending = folder / selection.PENDING
    if not selection._present(pending):
        return
    path = folder / selection.DATABASE
    if selection._present(folder / selection.MARKER):
        raise ReminderStorageError("迁移状态与已启用的 SQLite 冲突")
    _check_sidecars(folder)
    try:
        fields = json.loads(
            pending.read_bytes(), object_pairs_hook=offline._unique_object
        )
    except ValueError as error:
        raise ReminderStorageError("迁移记录损坏，已保留现场") from error
    raw = dict(offline._read_source(folder))
    source = selection._hashes(raw, partial=True)
    imports = selection._hashes({name: raw.get(name, b"{}") for name in offline.FILES})
    # A crash may precede the database move. Never turn a lost source into an empty store.
    if not selection.matches_marker(fields, source, imports) or fields["version"] != 2:
        raise ReminderStorageError("中断后迁移来源已变化，已保留现场")
    if selection._present(path):
        if fields["initial_sha256"] != _hash(path.read_bytes()):
            raise ReminderStorageError("未完成的迁移库与记录不符，已保留现场")
        with sql.transaction(path, read_only=True) as db:
            imported = dict(db.execute("SELECT name,sha256 FROM documents"))
            if imported != imports:
                raise ReminderStorageError("未完成的迁移库来源不符，已保留现场")
        path.unlink()
        _sync_folder(folder)
    pending.unlink()


def _publish(folder, stage, raw):
    """The pending-to-active rename is the commit point. No scheduler runs before it."""
    path = stage / selection.DATABASE
    final = folder / selection.DATABASE
    pending = folder / selection.PENDING
    marker = folder / selection.MARKER
    _check_sidecars(stage)
    _check_sidecars(folder)
    sql.check(path)
    source = selection._hashes(raw, partial=True)
    imports = selection._hashes({name: raw.get(name, b"{}") for name in offline.FILES})
    fields = {
        "version": 2,
        "source": source,
        "import": imports,
        "initial_sha256": _hash(path.read_bytes()),
    }
    with sql.transaction(path, read_only=True) as db:
        if (
            sql.revision(db)[1]
            or dict(db.execute("SELECT name,sha256 FROM documents")) != imports
        ):
            raise ReminderStorageError("调度恢复未完成或导入记录不一致")
    draft = stage / selection.PENDING
    archive._write(draft, offline._encode(fields).encode())
    if selection.selected(folder) or selection._present(folder / selection.JSON_ONLY):
        raise ReminderStorageError("迁移期间存储选择发生变化")
    if dict(offline._read_source(folder)) != raw:
        raise ReminderStorageError("提交前 JSON 已变化，请使用最新数据")
    draft.rename(pending)
    _sync_folder(folder)
    if os.name == "nt":
        path.rename(final)
    else:
        # POSIX rename would replace an unexpected database.
        os.link(path, final)
        path.unlink()
    _sync_folder(folder)
    if (
        _hash(final.read_bytes()) != fields["initial_sha256"]
        or dict(offline._read_source(folder)) != raw
        or selection._present(marker)
    ):
        raise ReminderStorageError("切换期间源文件或数据库发生变化")
    pending.rename(marker)
    try:
        _sync_folder(folder)
    except OSError:
        logger.warning("[Reminder] SQLite 已提交，目录同步失败，请检查存储设备并备份")


async def _migrate(plugin, folder, lease):
    original = (
        plugin._storage,
        plugin._autonomy_storage,
        plugin._delivery_storage,
        plugin._delivery,
    )
    try:
        with tempfile.TemporaryDirectory(
            dir=folder, prefix=".sqlite-stage-", ignore_cleanup_errors=True
        ) as name:
            stage = Path(name)
            raw = await _drain(asyncio.to_thread(_prepare, folder, stage))
            backend = SQLiteStore(stage / selection.DATABASE)

            async def publish():
                await _drain(asyncio.to_thread(_publish, folder, stage, raw))
                backend.adopt_published_path(folder / selection.DATABASE, lease)

            await plugin._initialize_sqlite(backend, publish)
        return True
    except BaseException as error:
        if plugin._scheduler and plugin._scheduler.running:
            raise
        (
            plugin._storage,
            plugin._autonomy_storage,
            plugin._delivery_storage,
            plugin._delivery,
        ) = original
        if not isinstance(error, Exception) or selection._present(
            folder / selection.MARKER
        ):
            raise
        await _drain(asyncio.to_thread(_recover, folder))
        if selection.selected(folder):
            raise
        logger.warning(
            f"[Reminder] SQLite 自动迁移失败 ({type(error).__name__})，本次继续使用 JSON，"
            "下次启动重试。请检查数据、磁盘空间及写入权限。"
        )
        return False


async def start(plugin, folder):
    """Never fall back from an already committed database to stale JSON."""
    if not selection._present(folder / selection.PENDING):
        backend = await selection.open_selected(folder)
        if backend is not None:
            return await plugin._initialize_sqlite(backend)

    lease = _lock_file(folder / selection.DATABASE, creating=True)
    try:
        await _drain(asyncio.to_thread(_recover, folder))
        if selection.selected(folder):
            raise ReminderStorageError("存储已由另一实例切换，请重载插件")
        _check_sidecars(folder)
        await recover_followup_commit(plugin._autonomy_storage, plugin._storage)
        if not selection._present(folder / selection.JSON_ONLY) and await _migrate(
            plugin, folder, lease
        ):
            lease = None
            return
        await plugin._initialize_services()
        plugin._json_lease = lease
        lease = None
    finally:
        if lease is not None:
            lease.close()
