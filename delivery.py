"""Durable, conservative receipts for reminder-to-LLM delivery."""

from __future__ import annotations

import asyncio
import datetime as dt
import re
import sqlite3
import uuid
from collections.abc import Collection
from contextlib import nullcontext
from typing import Any

from .action_turns import ActionTurns, report
from .identity import PrincipalContext, PrincipalKind
from .job_sync import inactive
from .permissions import can_view_reminder
from .storage import ReminderStorage, ReminderStorageError, in_session

STORAGE_ERRORS = (ReminderStorageError, OSError, sqlite3.Error)
ISSUE_STATES = frozenset({"failed", "unconfirmed", "legacy_unconfirmed"})
OPEN_STATES = ISSUE_STATES | {"awaiting_llm"}
ACK_TIMEOUT = dt.timedelta(minutes=5)


def _now() -> dt.datetime:
    return dt.datetime.now()


def _stamp(value: dt.datetime | None = None) -> str:
    return (value or _now()).isoformat(timespec="seconds")


def _parse_stamp(value: Any) -> dt.datetime | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    value = value.strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::[0-5]\d(?:\.\d+)?)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)?", value):
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _local_stamp(value: Any) -> dt.datetime | None:
    parsed = _parse_stamp(value)
    return parsed.astimezone().replace(tzinfo=None) if parsed and parsed.tzinfo else parsed


def _expired(entry: dict, now: dt.datetime) -> bool:
    created = _local_stamp(entry.get("created_at"))
    return created is None or now - created >= ACK_TIMEOUT


def _untracked_overdue(records: list[dict], entries: list[dict], cutoff: dt.datetime):
    """Index only this pass. Different snapshots of one job must remain distinct."""
    snapshots: dict[str, list[dict]] = {}
    for entry in entries:
        key = entry.get("job_id")
        if isinstance(key, str) and isinstance(entry.get("reminder"), dict):
            snapshots.setdefault(key, []).append(entry["reminder"])
    for reminder in records:
        if reminder.get("repeat", "none") != "none" or inactive(reminder):
            continue
        job_id = str(reminder.get("job_id") or "")
        if not job_id or reminder in snapshots.get(job_id, ()):
            continue
        try:
            due = dt.datetime.strptime(reminder["time"], "%Y-%m-%d %H:%M")
        except (KeyError, TypeError, ValueError):
            continue
        if due <= cutoff:
            yield job_id, reminder


def delivery_time_fields(entry: dict) -> dict:
    """Describe recorded times without inventing a trigger for legacy issues."""
    def display(value):
        parsed = _parse_stamp(value)
        if parsed is None:
            return None
        offset = parsed.strftime("%z")
        suffix = f" {offset[:3]}:{offset[3:]}" if offset else ""
        return parsed.strftime("%Y-%m-%d %H:%M") + suffix

    attempted = entry.get("status") != "legacy_unconfirmed" and entry.get("attempt_count") not in (0, "0")
    return {
        "scheduled_time": str((entry.get("reminder") or {}).get("time", "?"))[:32],
        "triggered_at": display(entry.get("created_at")) if attempted else None,
        "latest_cycle_at": display(entry.get("latest_due_at")) if entry.get("missed_count") else None,
    }


class DeliveryTracker:
    def __init__(self, ledger: ReminderStorage, reminders: ReminderStorage):
        self.ledger = ledger
        self.reminders = reminders
        self.actions = ActionTurns()

    def _timed_out(self, sid, entry, now):
        return _expired(entry, now) and not self.actions.pending(sid, entry.get("delivery_id"))

    async def begin(self, sid: str, reminder: dict[str, Any]) -> str | None:
        """Start a new cycle despite historical issues; guard duplicate live work."""
        job_id = str(reminder.get("job_id") or "")
        if not job_id:
            raise ValueError("A scheduled reminder must have a job_id")
        now = _now()
        cycle_key = now.strftime("%Y-%m-%d %H:%M")
        repeating = reminder.get("repeat", "none") != "none"
        merged = False
        delivery_id = None
        async with in_session(self.ledger, sid).modify() as state:
            entries = state.setdefault(sid, [])
            duplicate = False
            for entry in entries:
                if (
                    entry.get("job_id") == job_id
                    and entry.get("reminder") == reminder
                ):
                    created = _local_stamp(entry.get("created_at"))
                    if entry.get("status") == "awaiting_llm" and self._timed_out(sid, entry, now):
                        entry["status"] = "unconfirmed"
                        entry["updated_at"] = _stamp(now)
                    last_due = _local_stamp(entry.get("latest_due_at"))
                    same_cycle = (entry.get("cycle_key") == cycle_key
                                  or (created is not None and created.strftime("%Y-%m-%d %H:%M") == cycle_key)
                                  or (last_due is not None and last_due.strftime("%Y-%m-%d %H:%M") == cycle_key))
                    if not repeating or same_cycle or entry.get("status") == "awaiting_llm":
                        duplicate = True
                        if repeating and entry.get("status") == "awaiting_llm" and not same_cycle:
                            entry["missed_count"] = int(entry.get("missed_count") or 0) + 1
                            entry["latest_due_at"] = _stamp(now)
            merged = self._merge_repeat_issues(entries)
            if not duplicate:
                delivery_id = uuid.uuid4().hex
                entry = {
                    "delivery_id": delivery_id, "job_id": job_id,
                    "status": "awaiting_llm", "created_at": _stamp(now),
                    "updated_at": _stamp(now), "attempt_count": 1,
                    "missed_count": 0, "reminder": dict(reminder),
                }
                if repeating:
                    entry["cycle_key"] = cycle_key
                entries.append(entry)
        if merged:
            await self._prune_closed(sid)
        return delivery_id

    @staticmethod
    def _merge_repeat_issues(entries: list[dict]) -> bool:
        """Summarize issues, not dispatch: each new cycle keeps its own receipt."""
        groups: dict[str, list[dict]] = {}
        merged = False
        for entry in entries:
            reminder = entry.get("reminder") or {}
            if entry.get("status") not in ISSUE_STATES or reminder.get("repeat", "none") == "none":
                continue
            candidates = groups.setdefault(str(entry.get("job_id") or ""), [])
            previous = next((item for item in candidates if item.get("reminder") == reminder), None)
            if previous is None:
                candidates.append(entry)
                continue
            previous["status"] = "failed" if previous["status"] == entry["status"] == "failed" else "unconfirmed"
            previous["missed_count"] = int(previous.get("missed_count") or 0) + int(entry.get("missed_count") or 0) + 1
            old_time = _local_stamp(previous.get("latest_due_at") or previous.get("created_at"))
            new_value = entry.get("latest_due_at") or entry.get("created_at")
            new_time = _local_stamp(new_value)
            if new_time is not None and (old_time is None or new_time >= old_time):
                previous["latest_due_at"] = new_value
                if entry.get("last_error"):
                    previous["last_error"] = entry["last_error"]
            previous["updated_at"] = _stamp()
            entry["status"] = "resolved"
            entry["resolution"] = "merged"
            entry["merged_into"] = previous["delivery_id"]
            merged = True
        return merged

    async def mark(self, sid: str, delivery_id: str, status: str, error: str = "",
                   *, require_current: bool = False) -> dict | None:
        if status not in {"failed", "unconfirmed", "llm_received"}:
            raise ValueError("Invalid delivery state")
        found = None
        merged = False
        # Hold reminders before the ledger as in review. Release both before cleanup.
        reading = in_session(self.reminders, sid).read() if require_current else nullcontext()
        async with reading as records, in_session(self.ledger, sid).modify() as state:
            for entry in state.get(sid, []):
                if entry.get("delivery_id") != delivery_id:
                    continue
                if entry.get("status") not in OPEN_STATES or (
                    status == "llm_received" and entry.get("status") != "awaiting_llm"
                ):
                    if self.actions.pending(sid, delivery_id):
                        report(delivery_id, "delivery_not_pending", status=entry.get("status"))
                    return None
                if status == "llm_received" and self._timed_out(sid, entry, _now()):
                    status = "unconfirmed"
                    error = "response after acknowledgement timeout"
                if require_current and entry.get("reminder") not in records.get(sid, []):
                    status = "unconfirmed"
                    error = "reminder changed while awaiting response"
                entry["status"] = status
                entry["updated_at"] = _stamp()
                if error:
                    entry["last_error"] = str(error)[:300]
                merged = self._merge_repeat_issues(state[sid])
                found = dict(entry)
                break
        if found and status == "llm_received":
            # The ledger commit has completed. Reconciliation can finish cleanup
            # without replaying the action or treating its receipt as a failed write.
            try:
                await self._cleanup_confirmed(sid, found)
                await self._prune_closed(sid)
            except STORAGE_ERRORS as error:
                if not self.actions.pending(sid, delivery_id):
                    raise
                report(delivery_id, "cleanup_deferred", error, status=status)
        elif merged:
            await self._prune_closed(sid)
        return found

    async def _prune_closed(self, sid: str) -> None:
        current = await in_session(self.reminders, sid).load()
        current_by_job = {
            str(item.get("job_id") or ""): item for item in current.get(sid, [])
        }
        snapshot = await in_session(self.ledger, sid).load()
        entries = snapshot.get(sid, [])
        eligible = [
            entry for entry in entries
            if entry.get("status") in {"llm_received", "resolved"}
            and (
                entry.get("resolution") in {"retry", "reminder_deleted"}
                or (entry.get("reminder") or {}).get("repeat", "none") != "none"
                or entry.get("reminder") != current_by_job.get(entry.get("job_id"))
            )
        ]
        if len(eligible) <= 100:
            return
        remove_ids = {
            entry.get("delivery_id")
            for entry in sorted(eligible, key=lambda item: item.get("updated_at", ""))[:-100]
        }
        async with in_session(self.ledger, sid).modify() as state:
            state[sid] = [
                entry for entry in state.get(sid, [])
                if entry.get("delivery_id") not in remove_ids
            ]

    async def _cleanup_confirmed(self, sid: str, entry: dict) -> None:
        reminder = entry.get("reminder") or {}
        if reminder.get("repeat", "none") != "none":
            return
        job_id = entry.get("job_id")
        async with in_session(self.reminders, sid).modify() as data:
            if sid in data:
                data[sid] = [
                    r for r in data[sid]
                    if r.get("job_id") != job_id or r != reminder
                ]

    async def find_entry(self, sid: str, delivery_id: str) -> dict | None:
        ledger = await in_session(self.ledger, sid).load()
        return next((item for item in ledger.get(sid, []) if item.get("delivery_id") == delivery_id), None)

    async def pending_snapshot(self, sid: str, delivery_id: str, *, action=False) -> dict | None:
        """Reject stale notices. Only action reads are retried, never writes or dispatch."""
        for attempt in range(2):
            try:
                entry = await self.find_entry(sid, delivery_id)
                if not entry:
                    if action:
                        report(delivery_id, "delivery_not_found")
                    return None
                if entry.get("status") != "awaiting_llm":
                    if action:
                        report(delivery_id, "delivery_not_pending", status=entry.get("status"))
                    return None
                records = await in_session(self.reminders, sid).load()
                break
            except STORAGE_ERRORS as error:
                if not action:
                    raise
                report(delivery_id, "delivery_read_error", error)
                if attempt:
                    return None
                await asyncio.sleep(0.05)
        if self._timed_out(sid, entry, _now()):
            if action:
                report(delivery_id, "queue_timeout")
            await self.mark(sid, delivery_id, "unconfirmed", "queue timeout")
            return None
        snapshot = entry.get("reminder")
        if not snapshot or snapshot not in records.get(sid, []):
            if action:
                report(delivery_id, "task_changed")
            return None
        return snapshot

    async def reconcile(self, *, startup: bool = False, session_id: str | None = None) -> None:
        """Keep old overdue reminders visible; never replay ambiguous events."""
        reminders = await in_session(self.reminders, session_id).load()
        ledger_snapshot = await in_session(self.ledger, session_id).load()
        if session_id is not None:
            reminders = {session_id: reminders.get(session_id, [])}
            ledger_snapshot = {session_id: ledger_snapshot.get(session_id, [])}
        now = _now()
        overdue_cutoff = now if startup else now - ACK_TIMEOUT
        needs_update = any(self._merge_repeat_issues(entries) for entries in ledger_snapshot.values())
        for sid, entries in ledger_snapshot.items():
            current_by_job = {
                str(item.get("job_id") or ""): item for item in reminders.get(sid, [])
            }
            for entry in entries:
                status = entry.get("status")
                if status == "llm_received" and (entry.get("reminder") or {}).get("repeat", "none") == "none" and entry.get("reminder") == current_by_job.get(entry.get("job_id")):
                    needs_update = True
                if status in ISSUE_STATES and entry.get("job_id") not in current_by_job:
                    needs_update = True
                if status == "awaiting_llm" and self._timed_out(sid, entry, now):
                    needs_update = True
        if not needs_update and not any(
            any(_untracked_overdue(records, ledger_snapshot.get(sid, []), overdue_cutoff))
            for sid, records in reminders.items()
        ):
            return
        confirmed: list[tuple[str, dict]] = []
        async with in_session(self.ledger, session_id).modify() as state:
            for sid, entries in state.items():
                if session_id is not None and sid != session_id:
                    continue
                current_by_job = {
                    str(item.get("job_id") or ""): item for item in reminders.get(sid, [])
                }
                for entry in entries:
                    if entry.get("status") == "llm_received" and (entry.get("reminder") or {}).get("repeat", "none") == "none" and entry.get("reminder") == current_by_job.get(entry.get("job_id")):
                        confirmed.append((sid, dict(entry)))
                    if entry.get("status") in ISSUE_STATES and entry.get("job_id") not in current_by_job:
                        entry["status"] = "resolved"
                        entry["resolution"] = "reminder_deleted"
                        entry["updated_at"] = _stamp(now)
                    if entry.get("status") == "awaiting_llm" and self._timed_out(sid, entry, now):
                        entry["status"] = "unconfirmed"
                        entry["updated_at"] = _stamp(now)
                self._merge_repeat_issues(entries)
            for sid, records in reminders.items():
                entries = state.setdefault(sid, [])
                for job_id, reminder in _untracked_overdue(records, entries, overdue_cutoff):
                    entries.append({
                        "delivery_id": uuid.uuid4().hex,
                        "job_id": job_id,
                        "status": "legacy_unconfirmed",
                        "created_at": _stamp(now),
                        "updated_at": _stamp(now),
                        "attempt_count": 0,
                        "missed_count": 0,
                        "reminder": dict(reminder),
                    })
        for sid, entry in confirmed:
            await self._cleanup_confirmed(sid, entry)
        for sid, entries in ledger_snapshot.items():
            if len(entries) > 100:
                await self._prune_closed(sid)

    @staticmethod
    def may_review(
        principal: PrincipalContext,
        reminder: dict,
        sid: str,
        admin_users: Collection[str],
        autonomy_sessions: Collection[str],
    ) -> bool:
        if can_view_reminder(principal, reminder, sid=sid, admin_users=admin_users):
            return True
        return (
            principal.trusted
            and principal.kind is PrincipalKind.BOT
            and principal.is_autonomy_event
            and "intent.manage" in principal.capabilities
            and ":dm:" in sid
            and sid in autonomy_sessions
            and principal.session_id == sid
        )

    async def list_issues(
        self,
        sid: str,
        principal: PrincipalContext,
        admin_users: Collection[str],
        autonomy_sessions: Collection[str],
        include_awaiting: bool = False,
    ) -> list[dict]:
        state = await in_session(self.ledger, sid).load()
        visible_states = OPEN_STATES if include_awaiting else ISSUE_STATES
        return [
            dict(entry)
            for entry in state.get(sid, [])
            if entry.get("status") in visible_states
            and self.may_review(
                principal, entry.get("reminder") or {}, sid, admin_users, autonomy_sessions
            )
        ]

    async def resolve(
        self,
        sid: str,
        delivery_id: str,
        principal: PrincipalContext,
        admin_users: Collection[str],
        autonomy_sessions: Collection[str],
        decision: str = "dismiss",
        expected: dict | None = None,
    ) -> tuple[str, dict | None]:
        message, entry_copy = await self._resolve_locked(
            sid, delivery_id, principal, admin_users, autonomy_sessions, decision, expected,
        )
        if entry_copy:
            await self._prune_closed(sid)
        return message, entry_copy

    async def _resolve_locked(self, sid, delivery_id, principal, admin_users,
                              autonomy_sessions, decision, expected):
        if decision != "dismiss":
            return "无效处理方式", None
        entry_copy = None
        async with in_session(self.ledger, sid).modify() as state:
            entry = next(
                (item for item in state.get(sid, []) if item.get("delivery_id") == delivery_id),
                None,
            )
            if entry is None:
                return "找不到投递记录", None
            if expected is not None and entry != expected["entry"]:
                return "投递记录已变化，请重新查询并确认", None
            if not self.may_review(
                principal, entry.get("reminder") or {}, sid, admin_users, autonomy_sessions
            ):
                return "权限拒绝", None
            if entry.get("status") not in ISSUE_STATES:
                return "该记录已经处理或仍在等待模型", None
            entry["status"] = "resolved"
            entry["resolution"] = decision
            entry["resolved_by"] = principal.actor_key
            entry["updated_at"] = _stamp()
            entry_copy = dict(entry)
        return "已记录处理决定", entry_copy
