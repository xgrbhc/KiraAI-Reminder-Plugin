"""Offline creation contract for a bot's own one-shot check from ordinary chat."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from _events import batch, message
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from test_autonomy_experience import SID, WHEN, bot_event

DM = "QQ:dm:alice"


@pytest.fixture(name="plugin")
def check_plugin(reminder_main, tmp_path):
    adapters = SimpleNamespace(
        get_adapter=lambda name: SimpleNamespace(
            config={"self_id": "bot-1"},
            info=SimpleNamespace(name=name),
            supported_elements=["text"],
        ),
    )
    subject = reminder_main.ReminderPlugin(
        SimpleNamespace(get_plugin_data_dir=lambda: tmp_path, adapter_mgr=adapters),
        {
            "autonomy_enabled": True,
            "autonomy_mode": "plan_only",
            "allowed_sessions": [SID, DM],
            "group_create_policy": "all",
        },
    )
    subject._scheduler = AsyncIOScheduler()
    subject._publish_immediate_notice = AsyncMock()
    return subject


async def assert_rejected(plugin, event, **overrides):
    records = await plugin._storage.load()
    jobs = {job.id for job in plugin._scheduler.get_jobs()}
    params = {"time": WHEN, "note": "复盘", **overrides}
    result = await plugin.schedule_self_check(event, **params)
    assert result.startswith("❌"), result
    assert await plugin._storage.load() == records
    assert {job.id for job in plugin._scheduler.get_jobs()} == jobs
    plugin._publish_immediate_notice.assert_not_awaited()


@pytest.mark.parametrize("mode", ["plan_only", "act_with_confirm", "trusted_admin"])
@pytest.mark.parametrize("context", ["private", "group", "mixed"])
def test_ordinary_chat_can_schedule_a_bot_owned_check(plugin, mode, context):
    plugin.config.autonomy_mode = mode
    sid = DM if context == "private" else SID
    messages = [message(group=None if sid == DM else "group-1", mentioned=False)]
    if context == "mixed":
        messages.append(message("bob", mentioned=False))

    async def run():
        result = await plugin.schedule_self_check(
            batch(*messages), time=WHEN, note="复盘"
        )
        assert result and not result.startswith("❌"), result
        records = await plugin._storage.load()
        assert set(records) == {sid}
        (record,) = records[sid]
        assert (record["owner_type"], record["owner_id"]) == ("bot", "bot:QQ:bot-1")
        assert record["time"] == WHEN and record["repeat"] == "none"
        assert "复盘" in record["content"]
        assert not record.get("action") and not record.get("intent_id")
        session = (
            (await plugin._autonomy_storage.load()).get("sessions", {}).get(sid, {})
        )
        assert not session.get("intents")
        assert [job.id for job in plugin._scheduler.get_jobs()] == [record["job_id"]]
        plugin._publish_immediate_notice.assert_not_awaited()

    asyncio.run(run())


def test_check_does_not_change_requester_or_personal_reminder_policy(plugin):
    async def run():
        event = batch(message(mentioned=False))
        await plugin.schedule_self_check(event, time=WHEN, note="复盘")
        plugin.config.group_create_policy = "admin_only"
        denied = await plugin.set_reminder(event, "用户提醒", WHEN)
        assert denied.startswith("❌")
        plugin.config.group_create_policy = "all"
        await plugin.set_reminder(event, "用户提醒", WHEN)
        own, personal = (await plugin._storage.load())[SID]
        assert own["owner_type"] == "bot"
        assert (personal["owner_type"], personal["owner_id"]) == ("user", "alice")

    asyncio.run(run())


@pytest.mark.parametrize(
    "change", ["disabled", "off", "observe", "unlisted", "session", "read_only_tools"]
)
def test_self_check_requires_active_authorization(plugin, change):
    async def run():
        if change == "disabled":
            plugin.config.autonomy_enabled = False
        elif change in ("off", "observe"):
            plugin.config.autonomy_mode = change
        elif change == "unlisted":
            plugin.config.allowed_sessions = [DM]
        elif change == "read_only_tools":
            plugin.config.autonomy_allowed_tools = ["list_reminders"]
        else:
            await plugin._autonomy_storage.save({"sessions": {SID: {"enabled": False}}})
        await assert_rejected(plugin, batch(message()))

    asyncio.run(run())


def test_revocation_while_waiting_for_storage_prevents_creation(plugin):
    async def run():
        async with plugin._storage.modify():
            pending = asyncio.create_task(
                plugin.schedule_self_check(batch(message()), time=WHEN, note="复盘")
            )
            await asyncio.sleep(0)
            plugin.config.allowed_sessions = [DM]
        assert (await pending).startswith("❌")
        assert not (await plugin._storage.load()).get(SID)
        assert not plugin._scheduler.get_jobs()

    asyncio.run(run())


@pytest.mark.parametrize(
    "other",
    [
        {"user": "unknown"},
        {"user": "bot-1"},
        {"is_notice": True},
        {"extra": {"reminder_plugin": {}}},
        {"bot": "bot-2"},
        {"group": "other"},
        {"group": None},
    ],
)
def test_batch_rejects_unknown_internal_or_cross_context_source(plugin, other):
    asyncio.run(assert_rejected(plugin, batch(message(), message(**other))))


def test_valid_internal_event_cannot_mix_with_users(plugin, reminder_main):
    (internal,) = bot_event(plugin, reminder_main).messages
    asyncio.run(assert_rejected(plugin, batch(internal, message())))


def test_different_dm_senders_cannot_share_one_check(plugin):
    event = batch(message(group=None), message("bob", group=None))
    asyncio.run(assert_rejected(plugin, event))


@pytest.mark.parametrize("bot", ["bot-2", ""])
def test_check_requires_bot_matched_to_active_adapter(plugin, bot):
    asyncio.run(assert_rejected(plugin, batch(message(bot=bot))))


@pytest.mark.parametrize(
    "overrides",
    [
        {"time": "not a time"},
        {"time": "2000-01-01 12:00"},
        {"time": None},
        {"note": " \n "},
        {"note": 1},
        {"action": "test"},
        {"repeat": "daily"},
        {"session_id": DM},
        {"owner_id": "alice"},
        {"intent_id": "test"},
    ],
)
def test_bad_arguments_never_create_a_partial_or_user_task(plugin, overrides):
    asyncio.run(assert_rejected(plugin, batch(message()), **overrides))


def test_scheduler_failure_rolls_back_only_the_new_check(plugin, monkeypatch):
    async def run():
        event = batch(message())
        await plugin.set_reminder(event, "原有提醒", WHEN)
        assert len(plugin._scheduler.get_jobs()) == 1
        original = plugin._scheduler.add_job

        attempted = False

        def fail_after_adding(*args, **kwargs):
            nonlocal attempted
            original(*args, **kwargs)
            attempted = True
            raise RuntimeError("simulated failure after scheduler insert")

        monkeypatch.setattr(plugin._scheduler, "add_job", fail_after_adding)
        await assert_rejected(plugin, event)
        assert attempted

    asyncio.run(run())
