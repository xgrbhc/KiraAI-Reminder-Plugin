"""Voluntary follow-ups, self-check boundaries and random wakeups."""

import asyncio
import datetime as dt

import pytest
from _events import (
    LATER,
    SID,
    WHEN,
    acknowledge_due_job,
    batch,
    message,
    publish_due_job,
)

from core.agent.func_tool_manager import FuncToolManager
from core.provider import LLMRequest
from core.tag import BaseTag, TagSet


def bot_event(plugin, module):
    envelope = plugin._identity.build_envelope(
        origin=module.EventOrigin.AUTONOMY_RANDOM_CHECK,
        principal_kind=module.PrincipalKind.BOT,
        principal_id="bot:QQ:bot-1",
        capabilities={"intent.manage", "reminder.create", "reminder.action"},
    )
    return batch(message(user="bot-1", extra=envelope, is_notice=True))


async def intent_for(plugin):
    (intent,) = (await plugin._autonomy_storage.load())["sessions"][SID]["intents"]
    return intent


async def create_followup(plugin, module):
    bot = bot_event(plugin, module)
    await plugin.create_autonomous_intent(bot, "准备答辩")
    intent_id = (await intent_for(plugin))["id"]
    await plugin.schedule_intent_followup(bot, intent_id, WHEN)
    (record,) = (await plugin._storage.load())[SID]
    assert record["intent_id"] == intent_id and record["owner_type"] == "bot"
    assert (await intent_for(plugin))["next_check_job_id"] == record["job_id"]
    assert plugin._scheduler.get_job(record["job_id"])
    return record


def test_intent_and_followup_survive_pause_reopen_and_cleanup(
    running, reminder_main, monkeypatch
):
    async def run():
        async with running(autonomous=True) as plugin:
            record = await create_followup(plugin, reminder_main)
            job_id, intent_id = record["job_id"], record["intent_id"]
            await plugin.update_autonomous_intent(
                bot_event(plugin, reminder_main), intent_id, status="paused"
            )
            assert not plugin._scheduler.get_job(job_id)

        async with running(autonomous=True) as plugin:
            assert (await intent_for(plugin))["status"] == "paused"
            assert (await plugin._storage.load())[SID][0]["intent_suspended"]
            assert not plugin._scheduler.get_job(job_id)
            await plugin.update_autonomous_intent(
                bot_event(plugin, reminder_main), intent_id, status="active"
            )
            assert plugin._scheduler.get_job(job_id)

        async with running(autonomous=True) as plugin:
            await acknowledge_due_job(plugin, reminder_main, monkeypatch, SID, job_id)

        async with running(autonomous=True) as plugin:
            intent = await intent_for(plugin)
            assert intent["last_followup_job_id"] == job_id
            assert not intent["next_check_job_id"]
            assert not (await plugin._storage.load()).get(SID)
            assert not plugin._scheduler.get_job(job_id)

    asyncio.run(asyncio.wait_for(run(), timeout=15))


class SideEffect(BaseTag):
    name = "operation"
    parent = None

    async def handle(self, value, **kwargs):
        pytest.fail("An unauthorized tag executed")


def test_self_check_nested_reads_and_writes_survive_restart(
    running, reminder_main, monkeypatch
):
    async def run():
        async with running(autonomous=True) as plugin:
            await plugin.schedule_self_check(batch(message()), time=WHEN, note="回看")
            (record,) = (await plugin._storage.load())[SID]
        async with running(autonomous=True) as plugin:
            event = await publish_due_job(plugin, monkeypatch, SID, record["job_id"])
            manager = FuncToolManager()
            manager.register_tool("set_reminder", "offline", {}, plugin.set_reminder)
            request = LLMRequest(messages=[], tool_set=manager.build_tool_set())
            tags = TagSet()
            tags.register(SideEffect)
            await plugin.enforce_autonomy_tool_policy(event, request)
            await plugin.configure_self_check(event, request, tags)
            assert tags.to_prompt() == "<text>some text</text> # 纯文本消息"
            assert not tags.to_root_prompt()
            assert [tool.name for tool in request.tool_set.tools] == [
                "schedule_self_check"
            ]
            await plugin.acknowledge_delivery(event, reminder_main.LLMResponse(""))
            assert not event.is_stopped
            assert not (await plugin._storage.load()).get(SID)
            await request.tool_set.get("schedule_self_check").execute(
                event, time=LATER, note="再看看"
            )
        async with running(autonomous=True) as plugin:
            (next_check,) = (await plugin._storage.load())[SID]
            assert (
                next_check["job_id"] != record["job_id"] and next_check["time"] == LATER
            )
            assert plugin._scheduler.get_job(next_check["job_id"])
            (receipt,) = (await plugin._delivery_storage.load())[SID]
            assert (
                receipt["job_id"] == record["job_id"]
                and receipt["status"] == "llm_received"
            )

    asyncio.run(asyncio.wait_for(run(), timeout=15))


def test_random_checks_use_configured_count_in_remaining_window(
    reminder_main, tmp_path
):
    from types import SimpleNamespace

    plugin = reminder_main.ReminderPlugin(
        SimpleNamespace(get_plugin_data_dir=lambda: tmp_path),
        {
            "random_check_daily_count": 8,
            "random_check_start_hour": 8,
            "random_check_end_hour": 23,
        },
    )
    times = plugin._generate_random_check_times(dt.datetime(2099, 1, 1, 9, 0))
    assert len(times) == 8 and times == sorted(set(times))
    assert "2099-01-01 09:00" < times[0] <= times[-1] < "2099-01-01 23:00"
