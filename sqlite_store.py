"""Opt-in async storage for isolated plugin instances. No automatic JSON migration."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

from . import sqlite_backup
from . import sqlite_documents as sql
from .offline_store import AUTONOMY, FILES, REMINDERS
from .state_validation import ReminderStorageError, ScheduleRollbackError


class Conflict(ReminderStorageError):
    """The selected snapshot has been superseded or scheduling is unresolved."""


@dataclass
class SessionData:
    reminders: list[dict]
    autonomy: dict
    deliveries: list[dict]


async def _drain(coro):
    """Finish a started worker/commit before cancellation can release the instance lock."""
    task = asyncio.create_task(coro)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


def _version(db, expected=None, *, allow_pending=False):
    version, pending = sql.revision(db)
    if expected is not None and expected != version:
        raise Conflict("数据已变更，请重新读取")
    if pending and not allow_pending:
        raise Conflict("调度同步尚未完成，请先恢复")
    return version


class SQLiteStore:
    """Serialize local operations, using a revision to reject competing instance writes."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = asyncio.Lock()
        self._owner = None
        self._recovering = False
        self._version = None
        self._closed = False
        self.reminders = Document(self, REMINDERS)
        self.autonomy = Document(self, AUTONOMY)
        self.deliveries = Document(self, sql.DELIVERIES)

    @classmethod
    async def create(cls, path, *, snapshot=None, backup=None):
        """Create a new, independent file. Never overwrite the source or another database."""
        path = Path(path).absolute()
        await _drain(asyncio.to_thread(sql.create, path, snapshot, backup))
        return await cls.open(path)

    @classmethod
    async def open(cls, path):
        path = Path(path).absolute()
        await _drain(asyncio.to_thread(sql.check, path))
        return cls(path)

    async def close(self):
        if self._owner is asyncio.current_task():
            raise RuntimeError("不能在当前事务内关闭存储")
        async with self._lock:
            self._closed = True

    @asynccontextmanager
    async def _scope(self):
        # Only nested calls by the same task can share a version. Child tasks wait.
        if self._owner is asyncio.current_task():
            yield
            return
        async with self._lock:
            if self._closed:
                raise ReminderStorageError("SQLite 存储已关闭")
            self._owner = asyncio.current_task()
            try:
                yield
            finally:
                self._owner = self._version = None

    def _snapshot(self, names, sid, edit):
        with sql.transaction(self.path) as db:
            version = _version(
                db, self._version, allow_pending=not edit or self._recovering
            )
            data = {name: sql.read(db, name, sid) for name in names}
        return version, data, deepcopy(data) if edit else None

    def _write(self, version, old, new, sid, sync):
        with sql.transaction(self.path, write=True) as db:
            _version(db, version, allow_pending=self._recovering)
            root = None
            positions = {}
            if sync and sid is not None:
                for name in old:
                    before = (
                        old[name].get("sessions", {}) if name == AUTONOMY else old[name]
                    )
                    after = (
                        new[name].get("sessions", {}) if name == AUTONOMY else new[name]
                    )
                    if sid in before and sid not in after:
                        positions[name] = db.execute(
                            "SELECT position FROM sessions WHERE document=? AND sid=?",
                            (name, sid),
                        ).fetchone()[0]
            if sync and sid is not None and AUTONOMY in old:
                root = db.execute(
                    "SELECT root FROM documents WHERE name=?", (AUTONOMY,)
                ).fetchone()[0]
            changed = {
                name for name in old if sql.replace(db, name, old[name], new[name], sid)
            }
            if not changed:
                return version, False, []
            removed = sql.reconcile_members(db) if REMINDERS in changed else []
            pending = sync and REMINDERS in changed
            db.execute(
                "UPDATE store_state SET version=version+1,pending=?",
                (int(pending or self._recovering),),
            )
            return version + 1, pending, (removed, root, positions)

    def _finish(self, version, undo=None, keep_pending=False):
        with sql.transaction(self.path, write=True) as db:
            if sql.revision(db) != (version, 1):
                raise Conflict("调度期间数据已变更，不能覆盖")
            if undo:
                old, new, sid, (removed, root, positions) = undo
                for name in old:
                    sql.replace(db, name, new[name], old[name], sid)
                db.executemany(
                    "UPDATE sessions SET position=? WHERE document=? AND sid=?",
                    ((position, name, sid) for name, position in positions.items()),
                )
                if root is not None:
                    db.execute(
                        "UPDATE documents SET root=? WHERE name=?", (root, AUTONOMY)
                    )
                sql.restore_members(db, removed)
                version += 1
            db.execute(
                "UPDATE store_state SET version=?,pending=?",
                (version, int(keep_pending)),
            )
        return version

    async def _commit(self, version, old, new, sid, after_save):
        version, pending, metadata = await asyncio.to_thread(
            self._write, version, old, new, sid, after_save is not None
        )
        if not pending:
            return version
        try:
            # APScheduler callbacks are synchronous and belong on the event loop.
            after_save(old[REMINDERS], new[REMINDERS])
        except Exception as failure:
            try:
                await asyncio.to_thread(
                    self._finish,
                    version,
                    (old, new, sid, metadata),
                    isinstance(failure, ScheduleRollbackError),
                )
            except Exception as error:
                raise ReminderStorageError(
                    "调度失败且数据补偿未完成，请停止写入并恢复"
                ) from error
            raise
        return await asyncio.to_thread(self._finish, version)

    @asynccontextmanager
    async def documents(self, *names, edit=False, sid=None, after_save=None):
        async with self._scope():
            if after_save is not None and self._recovering:
                raise Conflict("恢复时不能提交新的调度变更")
            version, data, before = await _drain(
                asyncio.to_thread(self._snapshot, names, sid, edit)
            )
            self._version = version
            yield data
            if edit:
                self._version = await _drain(
                    self._commit(version, before, data, sid, after_save)
                )

    @asynccontextmanager
    async def session(self, sid: str, *, edit=False, after_save=None):
        """Access only one session, including first use in any of the three documents."""
        if not isinstance(sid, str) or not sid:
            raise ValueError("需要会话编号")
        async with self.documents(
            *FILES, sid=sid, edit=edit, after_save=after_save
        ) as docs:
            state = docs[AUTONOMY].get("sessions", {})
            data = SessionData(
                docs[REMINDERS].get(sid, []),
                state.get(sid, {}),
                docs[sql.DELIVERIES].get(sid, []),
            )
            yield data
            if edit:
                for name, rows in (
                    (REMINDERS, data.reminders),
                    (sql.DELIVERIES, data.deliveries),
                ):
                    if rows != [] or sid in docs[name]:
                        docs[name][sid] = rows
                if data.autonomy != {} or sid in state:
                    docs[AUTONOMY].setdefault("sessions", {})[sid] = data.autonomy

    def _export(self, target):
        with sql.transaction(self.path) as db:
            _version(db, self._version)
            sqlite_backup.export_backup(db, target)

    async def export(self, target):
        async with self._scope():
            await _drain(asyncio.to_thread(self._export, Path(target)))

    async def backup_before(self, suffix):
        # A failed or partial backup must not be mistaken for a valid previous backup.
        target = self.path.with_name(f"{self.path.name}.{suffix}.backup")
        async with self._scope():
            if await asyncio.to_thread(target.exists):
                await _drain(asyncio.to_thread(sqlite_backup.read_backup, target))
            else:
                await self.export(target)

    def _begin_restore(self):
        with sql.transaction(self.path, write=True) as db:
            version = _version(db, allow_pending=True)
            db.execute("UPDATE store_state SET version=version+1,pending=1")
            return version + 1

    async def restore(self, rebuild):
        """Rebuild under exclusive startup ownership, retaining the marker on any failure."""
        async with self._scope():
            self._version = await _drain(asyncio.to_thread(self._begin_restore))
            self._recovering = True
            try:
                await rebuild()
                self._version = await _drain(
                    asyncio.to_thread(self._finish, self._version)
                )
            finally:
                self._recovering = False


class Document:
    """Match the reminder service's load, save, read and modify contracts."""

    def __init__(self, backend, name, sid=None):
        self.backend = backend
        self.name = name
        self.sid = sid

    def for_session(self, sid):
        if self.name == AUTONOMY or not isinstance(sid, str) or not sid:
            raise ValueError("按会话读取仅适用于指定会话的提醒和投递记录")
        return Document(self.backend, self.name, sid)

    async def load(self):
        async with self.read() as data:
            return data

    async def save(self, data):
        async with self.backend.documents(self.name, sid=self.sid, edit=True) as docs:
            docs[self.name] = data

    @asynccontextmanager
    async def read(self):
        async with self.backend.documents(self.name, sid=self.sid) as docs:
            yield docs[self.name]

    @asynccontextmanager
    async def modify(self, *, after_save=None):
        async with self.backend.documents(
            self.name, sid=self.sid, edit=True, after_save=after_save
        ) as docs:
            yield docs[self.name]

    @asynccontextmanager
    async def paired(self, other, after_save=None):
        if (
            self.backend is not getattr(other, "backend", None)
            or self.name == other.name
            or self.sid is not None
            or other.sid is not None
        ):
            raise ReminderStorageError("关联文档必须属于同一个 SQLite 实例")
        async with self.backend.documents(
            self.name, other.name, edit=True, after_save=after_save
        ) as docs:
            yield docs[self.name], docs[other.name]
