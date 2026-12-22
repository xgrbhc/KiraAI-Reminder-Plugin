"""Read-only plan projections from authorized records and the current scheduler."""

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from apscheduler.schedulers.base import STATE_PAUSED, STATE_RUNNING

from .job_sync import schedule_key
from .plan_preview import Plan
from .state_validation import ReminderStorageError
from .time_utils import get_local_now, is_stored_interval, parse_time_string


@dataclass(frozen=True)
class TaskView:
    job_id: str
    content: str
    time: str
    repeat: str
    status: str
    next_run_time: str | None
    pause_reasons: tuple[str, ...]
    is_random: bool
    interval_minutes: int | float | None = None

    def as_payload(self):
        row = asdict(self)
        if self.interval_minutes is None:
            del row["interval_minutes"]
        return row


@dataclass(frozen=True)
class PlanView:
    plan: Plan
    tasks: tuple[TaskView, ...]
    next_run_time: str | None


def _live_schedule(scheduler, sid, record, now):
    try:
        anchor = parse_time_string(record["time"]).timestamp()
        if record.get("repeat", "none") == "none" and anchor <= now:
            return "overdue", None, ()
        if not getattr(scheduler, "running", False):
            return "unavailable", None, ()
        state = getattr(scheduler, "state", STATE_RUNNING)
        if state == STATE_PAUSED:
            return "paused", None, ("scheduler",)
        if state != STATE_RUNNING:
            return "unavailable", None, ()
        key = record["job_id"]
        job = scheduler.get_job(key)
        if job is None:
            return "missing", None, ()
        if getattr(job, "pending", False):
            return "pending", None, ()
        args = job.args
        if (
            job.id != key
            or len(args) != 2
            or args[0] != sid
            or not isinstance(args[1], dict)
            or args[1].get("job_id") != key
            or schedule_key(args[1]) != schedule_key(record)
        ):
            return "stale", None, ()
        when = job.next_run_time
        if when is None:
            return "paused", None, ("job",)
        if not isinstance(when, datetime):
            return "unavailable", None, ()
        stamp = when.timestamp()
        if stamp <= now or stamp < anchor:
            return "stale", None, ()
        return "scheduled", when.astimezone(), ()
    except Exception:
        # One broken scheduler lookup must not hide other runnable jobs.
        return "unavailable", None, ()


def _schedule(plan, sid, record, scheduler, now):
    reasons = tuple(
        name
        for name, active in (
            ("manual", record.get("paused")),
            ("intent", record.get("intent_suspended")),
            ("plan", plan.paused or record.get("_plan_pause_id")),
        )
        if active
    )
    if missed := record.get("_plan_missed_at"):
        return ("missed" if missed == record.get("time") else "stale"), None, reasons
    if reasons:
        return "paused", None, reasons
    return _live_schedule(scheduler, sid, record, now)


def build_view(plan: Plan, sid: str, records: list[dict], scheduler: Any) -> PlanView:
    """Sort live tasks by absolute time, keeping other tasks in membership order."""
    by_id = {record.get("job_id"): record for record in records}
    if (
        len(by_id) != len(records)
        or len(records) != len(plan.job_ids)
        or set(plan.job_ids) != by_id.keys()
    ):
        raise ReminderStorageError("计划成员与任务记录不一致")
    now = get_local_now().timestamp()
    rows = []
    for key in plan.job_ids:
        record = by_id[key]
        status, when, reasons = _schedule(plan, sid, record, scheduler, now)
        # Never return mutable legacy payloads in place of display strings.
        content, anchor, repeat = (
            record.get("content"),
            record.get("time"),
            record.get("repeat", "none"),
        )
        interval = record.get("interval_minutes", 30) if repeat == "interval" else None
        task = TaskView(
            key,
            content if isinstance(content, str) else "",
            anchor if isinstance(anchor, str) else "",
            repeat if isinstance(repeat, str) else "",
            status,
            when.strftime("%Y-%m-%d %H:%M") if when is not None else None,
            reasons,
            bool(record.get("is_random")),
            interval if is_stored_interval(interval) else None,
        )
        rows.append((when.timestamp() if when is not None else float("inf"), task))
    tasks = tuple(task for _, task in sorted(rows, key=lambda row: row[0]))
    return PlanView(plan, tasks, tasks[0].next_run_time if tasks else None)
