"""Offline checks for implicit reminders and voluntary follow-ups."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from _events import batch, message

SID = "QQ:gm:group-1"
WHEN = "2099-06-01 08:00"


@pytest.fixture
def subject(reminder_main, tmp_path):
    plugin = reminder_main.ReminderPlugin(
        SimpleNamespace(get_plugin_data_dir=lambda: tmp_path),
        {"group_create_policy": "all", "autonomy_enabled": True,
         "autonomy_mode": "plan_only", "allowed_sessions": [SID]},
    )
    plugin._scheduler = AsyncIOScheduler()
    plugin._publish_immediate_notice = AsyncMock()
    return plugin


def bot_event(plugin, module):
    envelope = plugin._identity.build_envelope(
        origin=module.EventOrigin.AUTONOMY_RANDOM_CHECK, principal_kind=module.PrincipalKind.BOT,
        principal_id="bot:QQ:bot-1", capabilities={"intent.manage", "reminder.create", "reminder.action"},
    )
    return batch(message(user="bot-1", extra=envelope, is_notice=True))


@pytest.mark.parametrize("mixed", [False, True])
def test_implicit_group_reminder_preserves_source_without_mention(subject, mixed):
    async def run():
        first = message(text="明天上午八点考试，怕睡过头。", mentioned=False)
        event = batch(first, message(user="bob", text="加油", mentioned=False)) if mixed else batch(first)
        ref = None
        if mixed:
            sources = json.loads(await subject.list_message_sources(event))["sources"]
            ref = sources[0]["source_ref"]
        await subject.set_reminder(event, "考试前起床", "2099-06-01 07:00", source_ref=ref)
        record, = (await subject._storage.load())[SID]
        assert (record["owner_type"], record["owner_id"]) == ("user", "alice")
        assert not record.get("action")
        assert len(subject._scheduler.get_jobs()) == 1

    asyncio.run(run())


def test_trusted_wakeup_can_schedule_itself_without_creating_an_intent(subject, reminder_main):
    async def run():
        event = bot_event(subject, reminder_main)
        await subject.set_reminder(event, "稍后再看进展", WHEN)
        record, = (await subject._storage.load())[SID]
        assert record["owner_type"] == "bot" and not record.get("intent_id")
        assert not (await subject._autonomy_storage.load()).get("sessions")
        assert subject._scheduler.get_job(record["job_id"]) is not None
        assert not subject._publish_immediate_notice.await_count

    asyncio.run(run())


def test_explicit_append_preserves_independent_followups_across_intent_pause(subject, reminder_main):
    async def run():
        event = bot_event(subject, reminder_main)
        created = await subject.create_autonomous_intent(event, "准备答辩")
        intent_id = created.rsplit("id: ", 1)[-1]
        for when in (WHEN, "2099-06-07 14:00"):
            await subject.schedule_intent_followup(event, intent_id, when, replace_existing=False)
        records = (await subject._storage.load())[SID]
        ids = {record["job_id"] for record in records}
        assert len(ids) == 2
        await subject.update_autonomous_intent(event, intent_id, status="paused")
        assert not subject._scheduler.get_jobs()
        await subject.update_autonomous_intent(event, intent_id, status="active")
        assert {job.id for job in subject._scheduler.get_jobs()} == ids

    asyncio.run(run())
