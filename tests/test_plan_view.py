"""Plan summaries use the active schedule without exposing raw reminder payloads."""

import asyncio
from dataclasses import FrozenInstanceError, asdict
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from _loader import load_plugin_module
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.schedulers.base import STATE_PAUSED

view = load_plugin_module("plan_view")
SID = "Test:dm:alice"
NOW = datetime(2030, 4, 20, 8, 0)
WHEN = "2030-04-20 09:00"


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(view, "get_local_now", lambda: NOW)


def item(key, **changes):
    return {"job_id": key, "content": key, "time": WHEN, "repeat": "none", **changes}


def scheduler_for(*records):
    jobs = {
        record["job_id"]: SimpleNamespace(
            id=record["job_id"],
            args=(SID, record.copy()),
            pending=False,
            next_run_time=NOW + timedelta(hours=1),
        )
        for record in records
    }
    return SimpleNamespace(running=True, get_job=jobs.get)


def project(records, scheduler, paused=False):
    plan = view.Plan(
        "p", "准备答辩", 1, tuple(row["job_id"] for row in records), paused
    )
    return view.build_view(plan, SID, records[::-1], scheduler)


def test_summary_uses_earliest_actual_job_preserving_local_time_and_privacy():
    recurring = item("daily", repeat="daily", time="2020-01-01 15:00")
    chosen = item("random", is_random=True, action="private", owner_id="alice")
    records = [item("missing"), recurring, item("later"), chosen]
    scheduler = scheduler_for(*records[1:])
    scheduler.get_job("daily").next_run_time = NOW + timedelta(hours=7)
    scheduler.get_job("later").next_run_time = NOW + timedelta(hours=3)
    zone = timezone(timedelta(hours=-3))
    scheduler.get_job("random").next_run_time = (NOW + timedelta(hours=1)).astimezone(
        zone
    )
    chosen["content"] = "edited"
    summary = project(records, scheduler)
    assert [task.job_id for task in summary.tasks] == [
        "random",
        "later",
        "daily",
        "missing",
    ]
    first = summary.tasks[0]
    assert first.is_random and first.content == "edited"
    assert first.status == "scheduled"
    assert first.next_run_time == summary.next_run_time == WHEN
    assert summary.tasks[2].next_run_time == "2030-04-20 15:00"
    assert summary.tasks[3].status == "missing"
    assert "action" not in asdict(first) and "owner_id" not in asdict(first)
    with pytest.raises(FrozenInstanceError):
        first.content = "new"
    assert chosen["content"] == "edited"


@pytest.mark.parametrize(
    "change", ["id", "sid", "payload_id", "revision", "time", "past", "early"]
)
def test_stale_callback_cannot_set_next_run(change):
    record = item("task")
    scheduler = scheduler_for(record)
    job = scheduler.get_job("task")
    if change == "id":
        job.id = "other"
    elif change == "sid":
        job.args = ("Test:dm:bob", record)
    elif change == "payload_id":
        job.args[1]["job_id"] = "other"
    elif change == "revision":
        job.args[1]["schedule_revision"] = "old"
    elif change == "time":
        job.args[1]["time"] = "2030-04-21 09:00"
    elif change == "past":
        job.next_run_time = NOW
    else:
        job.next_run_time = NOW + timedelta(minutes=30)
    summary = project([record], scheduler)
    assert summary.next_run_time is None and summary.tasks[0].status == "stale"


def test_task_pause_sources_and_missed_once_are_independent():
    records = [
        item("all", paused=True, intent_suspended=True, _plan_pause_id="p"),
        item("plan", _plan_pause_id="p"),
        item("missed", time="2020-01-01 08:00", _plan_missed_at="2020-01-01 08:00"),
        item("overdue", time="2020-01-01 08:00"),
    ]
    summary = project(records, scheduler_for(*records))
    assert summary.next_run_time is None
    assert [task.status for task in summary.tasks] == [
        "paused",
        "paused",
        "missed",
        "overdue",
    ]
    assert summary.tasks[0].pause_reasons == ("manual", "intent", "plan")
    assert summary.tasks[1].pause_reasons == ("plan",)
    record = item("active")
    assert project([record], scheduler_for(record), paused=True).tasks[
        0
    ].pause_reasons == ("plan",)


def test_scheduler_unavailability_and_pending_do_not_fall_back_to_stored_time():
    record = item("task")
    assert project([], None).tasks == ()
    scheduler = scheduler_for(record)
    scheduler.running = False
    for unavailable in (None, scheduler):
        summary = project([record], unavailable)
        assert (
            summary.next_run_time is None and summary.tasks[0].status == "unavailable"
        )
    scheduler.running = True
    scheduler.get_job("task").pending = True
    assert project([record], scheduler).tasks[0].status == "pending"
    scheduler.state = STATE_PAUSED
    assert project([record], scheduler).tasks[0].pause_reasons == ("scheduler",)


def test_lookup_failure_does_not_hide_other_schedules():
    records = [item("broken"), item("active")]
    scheduler = scheduler_for(*records)
    lookup = scheduler.get_job

    def get_job(key):
        if key == "broken":
            raise RuntimeError("scheduler unavailable")
        return lookup(key)

    scheduler.get_job = get_job
    summary = project(records, scheduler)
    assert summary.next_run_time == WHEN and summary.tasks[-1].status == "unavailable"


def test_malformed_time_and_mutable_legacy_fields_are_not_projected():
    legacy = item("legacy", time=None, content={"private": "data"}, repeat=[])
    summary = project([legacy], scheduler_for(legacy))
    (task,) = summary.tasks
    assert task.status == "unavailable" and summary.next_run_time is None
    assert task.time == task.content == task.repeat == ""


def test_paused_apscheduler_job_and_scheduler_report_distinct_causes():
    async def run():
        scheduler = AsyncIOScheduler()
        scheduler.start(paused=True)
        try:
            record = item("real", time="2099-01-01 09:00")
            job = scheduler.add_job(
                lambda *_: None,
                "date",
                id="real",
                args=[SID, record],
                run_date=datetime(2099, 1, 1, 9),
            )
            assert project([record], scheduler).tasks[0].pause_reasons == ("scheduler",)
            scheduler.resume()
            assert project([record], scheduler).next_run_time == record["time"]
            job.pause()
            assert project([record], scheduler).tasks[0].pause_reasons == ("job",)
        finally:
            scheduler.shutdown(wait=False)
            await asyncio.sleep(0)

    asyncio.run(run())


@pytest.mark.parametrize("ids", [[], ["task", "task"], ["other"]])
def test_mismatched_membership_fails_closed(ids):
    plan = view.Plan("p", "答辩", 1, ("task",))
    with pytest.raises(view.ReminderStorageError):
        view.build_view(plan, SID, [item(key) for key in ids], None)
