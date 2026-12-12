"""Shared shape checks for the plugin and offline migration rehearsal."""

from typing import Any


class ReminderStorageError(RuntimeError):
    """Raised when persisted data cannot be read or validated safely."""


class ScheduleRollbackError(RuntimeError):
    """The old data can be restored but live jobs still require a rebuild."""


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


def validate_autonomy_state(state: dict[str, Any]) -> None:
    """Reject malformed containers without interpreting them as legacy defaults."""
    if not isinstance(state, dict):
        raise ReminderStorageError("autonomous_state.json 必须是 JSON 对象")
    sessions = state.get("sessions", {})
    if not isinstance(sessions, dict):
        raise ReminderStorageError("autonomous_state.json 的 sessions 必须是对象")
    for session_state in sessions.values():
        if not isinstance(session_state, dict):
            raise ReminderStorageError("autonomous_state.json 的会话状态必须是对象")
        intents = session_state.get("intents", [])
        if not isinstance(intents, list) or any(not isinstance(intent, dict) for intent in intents):
            raise ReminderStorageError("autonomous_state.json 的 intents 必须是对象列表")
        times = session_state.get("random_check_times", [])
        if not isinstance(times, list) or any(not isinstance(value, str) for value in times):
            raise ReminderStorageError("autonomous_state.json 的 random_check_times 必须是字符串列表")
