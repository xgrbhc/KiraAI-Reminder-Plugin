"""JSON-backed reminder storage with atomic file replacement."""

import asyncio
import copy
import hashlib
import json
import os
import tempfile
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncGenerator, Dict, List

from core.plugin import logger


class ReminderStorageError(RuntimeError):
    """Raised when persisted data cannot be read or validated safely."""


def write_json_atomic(path: Path, data: dict, *, indent: int = 2) -> None:
    """Replace JSON after a complete write; callers own validation and locking."""
    content = json.dumps(data, ensure_ascii=False, indent=indent)
    fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        temp_file = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
        fd = None
        with temp_file:
            temp_file.write(content)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        os.replace(tmp_path, path)
    finally:
        if fd is not None:
            os.close(fd)
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


def validate_records(data: dict, filename: str) -> None:
    """Keep legacy fields optional while protecting the session containers."""
    for sid, records in data.items():
        if not isinstance(records, list):
            raise ReminderStorageError(f"{filename} 会话 {sid!r} 必须为列表")
        seen = set()
        for index, record in enumerate(records):
            if not isinstance(record, dict):
                raise ReminderStorageError(f"{filename} 会话 {sid!r} 第 {index + 1} 项必须为对象")
            if filename == "reminders.json" and record.get("job_id"):
                job_id = str(record["job_id"])
                if job_id in seen:
                    raise ReminderStorageError(f"{filename} 会话 {sid!r} 第 {index + 1} 项 job_id 重复")
                seen.add(job_id)
            if (filename == "delivery_state.json" and "reminder" in record
                    and not isinstance(record["reminder"], dict)):
                raise ReminderStorageError(f"{filename} 会话 {sid!r} 第 {index + 1} 项提醒快照必须为对象")


class ReminderStorage:
    """Serialize reminder data with an asyncio lock and atomic writes."""

    def __init__(self, path: Path, *, validator: Callable[[dict], None] | None = None):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self._validator = validator
        if validator is None and path.name in {"reminders.json", "delivery_state.json"}:
            self._validator = lambda data: validate_records(data, path.name)

    def _unsafe_load(self) -> Dict[str, List[Dict]]:
        try:
            self.path.lstat()
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeError) as e:
            logger.error(f"[Reminder] 加载数据失败: {e}")
            raise ReminderStorageError(f"Cannot read {self.path.name}") from e

        try:
            content = self.path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as e:
            logger.error(f"[Reminder] 加载数据失败: {e}")
            raise ReminderStorageError(f"Cannot read {self.path.name}") from e

        try:
            data = json.loads(content)
        except json.JSONDecodeError as e:
            logger.error(f"[Reminder] 加载数据失败: {e}")
            raise ReminderStorageError(f"Invalid JSON in {self.path.name}") from e
        if not isinstance(data, dict):
            logger.error(f"[Reminder] 数据文件顶层必须是 JSON 对象: {self.path.name}")
            raise ReminderStorageError(f"Invalid data shape in {self.path.name}")
        if self._validator is not None:
            try:
                self._validator(data)
            except ReminderStorageError as e:
                logger.error(f"[Reminder] 数据结构校验失败 {self.path.name}: {e}")
                raise
        return data

    def _unsafe_save(self, data: Dict[str, List[Dict]]):
        try:
            if self._validator is not None:
                self._validator(data)
            write_json_atomic(self.path, data)
        except Exception as e:
            logger.error(f"[Reminder] 保存数据失败: {e}")
            raise

    async def load(self) -> Dict[str, List[Dict]]:
        async with self._lock:
            return self._unsafe_load()

    async def save(self, data: Dict[str, List[Dict]]):
        async with self._lock:
            self._unsafe_load()
            self._unsafe_save(data)

    @asynccontextmanager
    async def read(self) -> AsyncGenerator[Dict[str, List[Dict]], None]:
        """Hold a read lock while validating a related ledger transaction."""
        async with self._lock:
            yield self._unsafe_load()

    @asynccontextmanager
    async def modify(
        self, *, after_save: Callable[[dict, dict], None] | None = None,
    ) -> AsyncGenerator[Dict[str, List[Dict]], None]:
        """Commit data before synchronous effects, compensating a rejected commit."""
        async with self._lock:
            data = self._unsafe_load()
            original = copy.deepcopy(data) if after_save is not None else None
            yield data
            self._unsafe_save(data)
            if after_save is not None:
                try:
                    after_save(original, data)
                except Exception as error:
                    try:
                        self._unsafe_save(original)
                    except Exception as rollback_error:
                        logger.error(f"[Reminder] Data compensation failed: {rollback_error}")
                        raise ReminderStorageError(
                            "调度更新失败，数据回滚也失败，请检查数据和日志后重载插件"
                        ) from error
                    raise


def _digest(data: dict) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


async def recover_followup_commit(autonomy: ReminderStorage, reminders: ReminderStorage) -> None:
    """Resolve an interrupted pair before migration or scheduler startup."""
    journal = ReminderStorage(reminders.path.with_name("followup_pending.json"))
    if not journal.path.exists():
        return
    async with autonomy.read() as state, reminders.read() as records:
        pending = await journal.load()
        old = pending.get("previous")
        if not isinstance(old, dict) or _digest(old) != pending.get("before_records"):
            raise ReminderStorageError("跟进恢复记录损坏，请核对 followup_pending.json")
        state_hash, records_hash = _digest(state), _digest(records)
        if state_hash == pending.get("before_state") and records_hash == pending.get("after_records"):
            # The first replacement reached disk but the intent did not.
            reminders._unsafe_save(old)
        elif (state_hash, records_hash) not in {
            (pending.get("before_state"), pending.get("before_records")),
            (pending.get("after_state"), pending.get("after_records")),
        }:
            raise ReminderStorageError("跟进数据与恢复记录冲突，已保留原文件，请人工核对")
        journal.path.unlink()


@asynccontextmanager
async def modify_followups(autonomy: ReminderStorage, reminders: ReminderStorage, after_save):
    """Commit both documents under one lock order, then apply synchronous job changes."""
    async with autonomy.read() as state, reminders.read() as records:
        journal = reminders.path.with_name("followup_pending.json")
        if journal.exists():
            raise ReminderStorageError("上次跟进写入尚未恢复，请重载插件")
        old_state, old_records = copy.deepcopy(state), copy.deepcopy(records)
        yield state, records
        if records == old_records:
            if state != old_state:
                autonomy._unsafe_save(state)
            return

        paired = state != old_state
        if paired:
            write_json_atomic(journal, {
                "previous": old_records,
                "before_records": _digest(old_records), "after_records": _digest(records),
                "before_state": _digest(old_state), "after_state": _digest(state),
            })
        records_saved = state_saved = False
        try:
            reminders._unsafe_save(records)
            records_saved = True
            if paired:
                autonomy._unsafe_save(state)
                state_saved = True
            after_save(old_records, records)
        except Exception as error:
            try:
                if state_saved:
                    autonomy._unsafe_save(old_state)
                if records_saved:
                    reminders._unsafe_save(old_records)
                if paired:
                    journal.unlink()
            except Exception as rollback_error:
                logger.error(f"[Reminder] Follow-up rollback failed: {rollback_error}")
                raise ReminderStorageError("跟进数据回滚未完成，请检查日志后重载插件") from error
            raise
        if paired:
            try:
                journal.unlink()
            except OSError as error:
                logger.error(f"[Reminder] 跟进已提交，恢复记录未清理，请重载插件: {error}")
