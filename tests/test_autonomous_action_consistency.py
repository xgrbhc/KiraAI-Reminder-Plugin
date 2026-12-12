"""Ensure saved actions can reach the dispatcher without expanding its permissions."""

import asyncio
from types import SimpleNamespace

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from _events import batch, message
from _loader import load_plugin_module

SID = "QQ:gm:group-1"
WHEN = "2099-06-01 08:00"
RANDOM = {"time_range_end": "2099-06-02 08:00", "random_count": 2}


@pytest.fixture
def actors(reminder_main, tmp_path):
    plugin = reminder_main.ReminderPlugin(
        SimpleNamespace(get_plugin_data_dir=lambda: tmp_path),
        {"group_create_policy": "all", "admin_users": ["QQ:alice"],
         "autonomy_enabled": True, "autonomy_mode": "trusted_admin",
         "allowed_sessions": [SID], "action_policy": "admin_and_trusted_bot"},
    )
    plugin._scheduler = AsyncIOScheduler()
    envelope = plugin._identity.build_envelope(
        origin=reminder_main.EventOrigin.AUTONOMY_RANDOM_CHECK,
        principal_kind=reminder_main.PrincipalKind.BOT,
        principal_id="bot:QQ:bot-1",
        capabilities={"reminder.create", "reminder.action", "reminder.manage_all"},
    )
    return plugin, batch(message(user="bot-1", extra=envelope, is_notice=True)), batch(message())


@pytest.mark.parametrize("options", [{}, {"repeat": "daily"}, RANDOM])
def test_reject_action_before_creating_autonomous_jobs(actors, options):
    plugin, bot, _ = actors

    async def run():
        assert plugin._check_action_permission(bot, "test")[0]
        result = await plugin.set_reminder(bot, "复盘", WHEN, action="test", **options)
        assert "不支持" in result and "自动动作" in result
        assert not (await plugin._storage.load()).get(SID)
        assert not plugin._scheduler.get_jobs()
        await plugin.set_reminder(bot, "复盘", WHEN, **options)
        assert len(plugin._scheduler.get_jobs()) == options.get("random_count", 1)

    asyncio.run(run())


def test_existing_autonomous_action_can_be_preserved_or_cleared(actors):
    plugin, bot, admin = actors

    async def run():
        await plugin.set_reminder(bot, "复盘", WHEN)
        async with plugin._storage.modify() as data:
            record, = data[SID]
            record.update(action="legacy", action_author={"type": "bot", "id": "bot:QQ:bot-1"})
        job_id = record["job_id"]
        old = await plugin._storage.load()
        for event in (bot, admin):
            result = await plugin.edit_reminder(event, job_id, content="替换", action="test")
            assert "不支持" in result
            assert await plugin._storage.load() == old
        await plugin.edit_reminder(admin, job_id, content="跟进进展")
        edited, = (await plugin._storage.load())[SID]
        assert edited == dict(record, content="跟进进展")
        await plugin.edit_reminder(bot, job_id, action="")
        cleared, = (await plugin._storage.load())[SID]
        assert not cleared["action"] and "action_author" not in cleared

    asyncio.run(run())


def test_bot_cannot_replace_dispatchable_user_action(actors):
    plugin, bot, admin = actors

    async def run():
        await plugin.set_reminder(admin, "复盘", WHEN, action="original")
        record, = (await plugin._storage.load())[SID]
        assert plugin._can_publish_action(SID, record)
        result = await plugin.edit_reminder(bot, record["job_id"], action="bot action")
        assert "不支持" in result
        assert (await plugin._storage.load())[SID] == [record]
        await plugin.edit_reminder(admin, record["job_id"], action="new action")
        edited, = (await plugin._storage.load())[SID]
        assert edited["action"] == "new action" and plugin._can_publish_action(SID, edited)

    asyncio.run(run())


def test_web_batch_checks_autonomous_siblings_before_mutating_any_job(actors):
    plugin, _, admin = actors
    web = load_plugin_module("web_management")

    async def run():
        await plugin.set_reminder(admin, "复盘", WHEN, **RANDOM)
        async with plugin._storage.modify() as data:
            first, second = data[SID]
            second["source"] = "autonomous_intent_loop"
        old = await plugin._storage.load()
        result = await plugin.api_action_reminders("edit", {
            "session_id": SID, "job_id": first["job_id"], "edit_batch": True,
            "revision": web.web_revision(web.batch_records(old[SID], first)),
            "changes": {"action": "test", "content": "替换"},
        })
        assert result["status"] == "error" and "不支持" in result["msg"]
        assert await plugin._storage.load() == old

    asyncio.run(run())
