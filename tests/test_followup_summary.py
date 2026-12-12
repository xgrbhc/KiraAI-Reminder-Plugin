"""Live follow-up summaries must not rewrite fallback or replacement state."""

import asyncio
import datetime as dt

import pytest
from apscheduler.schedulers.background import BackgroundScheduler
from test_autonomy import make_autonomy_plugin

SID = "qq:dm:10001"
EARLY = "2099-06-01 09:00"
LATE = "2099-06-07 14:00"


@pytest.fixture
def subject(reminder_main, tmp_path):
    plugin = make_autonomy_plugin(reminder_main, tmp_path)
    scheduler = plugin._scheduler = BackgroundScheduler()
    scheduler.start(paused=True)
    try:
        yield (
            plugin,
            plugin._autonomy_coordinator(),
            reminder_main.PrincipalContext(
                kind=reminder_main.PrincipalKind.BOT,
                principal_id="bot:qq:123",
                origin=reminder_main.EventOrigin.AUTONOMY_DAILY_REFLECTION,
                session_id=SID,
                bot_id="123",
            ),
        )
    finally:
        scheduler.shutdown(wait=False)


async def append_two(subject, times=(EARLY, LATE)):
    plugin, coordinator, principal = subject
    created = await coordinator.create_intent(SID, "准备答辩")
    intent_id = created.rsplit("id: ", 1)[1]
    for when in times:
        result = await coordinator.schedule_intent_followup(
            SID,
            principal,
            intent_id,
            when,
            replace_existing=False,
        )
        assert result.startswith("已安排")
    first, second = (await plugin._storage.load())[SID]
    return intent_id, first, second


def test_earliest_live_job_and_default_replacement_keep_separate_semantics(subject):
    async def run():
        plugin, coordinator, principal = subject
        intent_id, first, second = await append_two(subject)
        original = await plugin._autonomy_storage.load()
        assert (
            original["sessions"][SID]["intents"][0]["managed_followup_id"]
            == second["job_id"]
        )
        assert f"next_check_at: {EARLY}" in await coordinator.list_intents(SID)
        assert await plugin._autonomy_storage.load() == original

        scheduler = plugin._scheduler
        scheduler.modify_job(first["job_id"], next_run_time=dt.datetime(2099, 6, 9, 12))
        assert f"next_check_at: {LATE}" in await coordinator.list_intents(SID)
        scheduler.remove_job(second["job_id"])
        assert "next_check_at: 2099-06-09 12:00" in await coordinator.list_intents(SID)
        scheduler.pause_job(first["job_id"])
        assert "next_check_at: 未安排" in await coordinator.list_intents(SID)

        await coordinator.schedule_intent_followup(
            SID, principal, intent_id, "2099-06-11 11:00"
        )
        (only,) = (await plugin._storage.load())[SID]
        assert only["time"] == "2099-06-11 11:00"
        assert [job.id for job in scheduler.get_jobs()] == [only["job_id"]]

    asyncio.run(run())


def test_remaining_sibling_visible_after_pointer_cleared_pause_and_revocation(subject):
    async def run():
        plugin, coordinator, _ = subject
        intent_id, first, second = await append_two(subject, (LATE, EARLY))
        plugin._scheduler.remove_job(second["job_id"])
        await coordinator.mark_followup_fired(SID, second)
        assert f"next_check_at: {LATE}" in await coordinator.list_intents(SID)
        await coordinator.update_intent(SID, intent_id, status="paused")
        assert "next_check_at: 未安排" in await coordinator.list_intents(SID)
        await coordinator.update_intent(SID, intent_id, status="waiting_confirmation")
        await coordinator.remove_autonomous_reminders(SID, job_id=second["job_id"])
        assert f"next_check_at: {LATE}" in await coordinator.list_intents(SID)
        plugin.config.autonomy_mode = "observe"
        assert "next_check_at: 未安排" in await coordinator.list_intents(SID)
        assert plugin._scheduler.get_job(first["job_id"]) is not None

    asyncio.run(run())


def test_deleted_managed_job_is_not_a_legacy_fallback(subject):
    async def run():
        plugin, coordinator, _ = subject
        _, first, second = await append_two(subject)
        await coordinator.start_jobs()
        await coordinator.remove_autonomous_reminders(SID, job_id=second["job_id"])
        plugin._scheduler.modify_job(
            first["job_id"], next_run_time=dt.datetime(2000, 1, 1)
        )
        assert "next_check_at: 未安排" in await coordinator.list_intents(SID)

        async with plugin._autonomy_storage.modify() as state:
            intent = state["sessions"][SID]["intents"][0]
            intent.pop("managed_followup_id")
            intent["next_check_job_id"] = "legacy-only"
        assert f"next_check_at: {LATE}" in await coordinator.list_intents(SID)
        plugin.config.followup_due_enabled = False
        assert "next_check_at: 未安排" in await coordinator.list_intents(SID)

    asyncio.run(run())


def test_legacy_pointer_to_unscheduled_record_cannot_use_fallback(subject):
    async def run():
        plugin, coordinator, _ = subject
        _, first, second = await append_two(subject)
        await coordinator.start_jobs()
        async with plugin._autonomy_storage.modify() as state:
            state["sessions"][SID]["intents"][0].pop("managed_followup_id")
        plugin._scheduler.remove_job(first["job_id"])
        plugin._scheduler.remove_job(second["job_id"])
        assert "next_check_at: 未安排" in await coordinator.list_intents(SID)

    asyncio.run(run())


def test_foreign_and_stale_jobs_ignored_and_lookup_failure_is_reported(
    subject, monkeypatch
):
    async def run():
        plugin, coordinator, _ = subject
        _, first, second = await append_two(subject)
        scheduler = plugin._scheduler
        scheduler.modify_job(first["job_id"], args=["another:dm:session", first])
        scheduler.modify_job(
            second["job_id"], args=[SID, dict(second, schedule_revision="stale")]
        )
        assert "next_check_at: 未安排" in await coordinator.list_intents(SID)

        def unavailable(job_id):
            raise OSError("unavailable")

        monkeypatch.setattr(scheduler, "get_job", unavailable)
        result = await plugin._run_autonomy_tool(coordinator.list_intents, SID)
        assert result.startswith("❌") and "未安排" not in result

    asyncio.run(run())
