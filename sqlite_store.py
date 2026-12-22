"""Async storage and exclusive scheduling for a single plugin instance."""

from __future__ import annotations

import asyncio
import os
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


def _lock_file(path, *, creating=False):
    # Keep a stable sidecar inode. The OS releases the lock even on process exit.
    if not creating and path.stat().st_nlink != 1:
        raise Conflict("数据库存在硬链接，不能保证单实例调度")
    handle = path.with_name(path.name + ".scheduler.lock").open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        handle.close()
        raise Conflict("无法独占 SQLite 调度，请检查其他实例或文件权限") from error
    return handle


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
        self._lease = None
        self._scheduler_owner = None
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
        path = await asyncio.to_thread(Path(path).resolve)
        await _drain(asyncio.to_thread(sql.check, path))
        return cls(path)

    async def close(self):
        if self._owner is asyncio.current_task():
            raise RuntimeError("不能在当前事务内关闭存储")
        async with self._lock:
            if self._scheduler_owner is not None:
                raise Conflict("请先停用当前调度器")
            self._closed = True

    @property
    def closed(self):
        return self._closed

    def _acquire(self):
        self._lease = _lock_file(self.path)

    def _release(self):
        if self._lease is not None:
            self._lease.close()
            self._lease = None

    def adopt_published_path(self, path, lease):
        """Transfer the staging store to the already reserved live scheduler lease."""
        self._release()
        self.path = path
        self._lease = lease

    async def claim_scheduler(self, owner):
        """Acquire before migrations, keeping the lease across health restarts."""
        async with self._scope():
            if owner is None or self._lease is not None:
                raise Conflict("当前实例已持有调度权或正在提交")
            try:
                await _drain(asyncio.to_thread(self._acquire))
            except BaseException:
                self._release()
                raise
            self._scheduler_owner = owner

    async def release_scheduler(self, owner, *, retire=False):
        async with self._lock:
            if owner is not None and self._scheduler_owner is owner:
                self._release()
                self._scheduler_owner = None
                self._closed = retire

    @asynccontextmanager
    async def _writer(self):
        # Offline editors also participate, without reserving during optimistic reads.
        if self._lease is not None:
            yield
            return
        try:
            await _drain(asyncio.to_thread(self._acquire))
            yield
        finally:
            self._release()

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
            removed = (
                sql.reconcile_members(db, old[REMINDERS], new[REMINDERS], sid)
                if REMINDERS in changed
                else []
            )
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
            if callable(undo):
                undo(db)
                version += 1
            elif undo:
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
        return await self._sync_jobs(
            version,
            after_save,
            old[REMINDERS],
            new[REMINDERS],
            (old, new, sid, metadata),
        )

    async def _sync_jobs(self, version, after_save, before, after, undo):
        try:
            # APScheduler callbacks are synchronous and belong on the event loop.
            after_save(before, after)
        except Exception as failure:
            try:
                await asyncio.to_thread(
                    self._finish,
                    version,
                    undo,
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
                async with self._writer():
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

    def _plan_transaction(self, operation, edit, sid):
        with sql.transaction(self.path, write=edit) as db:
            version = _version(db, self._version)
            pending = None
            if edit:
                from .plan_scheduling import PlanEdit

                pending = PlanEdit(db, sid)
            with operation(db, pending) as result:
                if edit:
                    if not pending.apply(db):
                        pending = None
                    db.execute(
                        "UPDATE store_state SET version=version+1,pending=?",
                        (int(pending is not None),),
                    )
                    version += 1
        return version, result, pending

    async def _apply_plan(self, operation, edit, sid, after_save):
        version, result, pending = await asyncio.to_thread(
            self._plan_transaction, operation, edit, sid
        )
        if pending is not None:
            version = await self._sync_jobs(
                version, after_save, pending.before, pending.after, pending.rollback
            )
        return version, result

    async def run_plan(self, owner, operation, *, edit, sid, after_save):
        """Serialize group metadata changes with the scheduler owner's document edits."""
        async with self._scope():
            if self._scheduler_owner is not owner or owner is None or self._recovering:
                raise Conflict("当前插件未接管计划存储")
            self._version, result = await _drain(
                self._apply_plan(operation, edit, sid, after_save)
            )
            return result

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
        async with self._scope(), self._writer():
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
