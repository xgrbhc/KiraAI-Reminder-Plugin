"""Small, event-driven plan scenarios on an isolated KiraAI plugin."""

import asyncio

import pytest
from _events import batch, message
from _loader import load_plugin_module
from test_autonomy_experience import SID, WHEN, bot_event
from test_sqlite_integration import DM, LATER, acknowledge_due_job
from test_sqlite_integration import sqlite_runtime as sqlite_runtime

plans = load_plugin_module("plan_service")
preview = load_plugin_module("plan_preview")
store = load_plugin_module("sqlite_store")


def test_personal_plan_mixed_jobs_restart_reschedule_and_dissolve(running):
    async def run():
        user = batch(message(group=None))
        async with running(create=True) as plugin:
            await plugin.set_reminder(user, "图表", WHEN)
            await plugin.set_reminder(user, "每周复盘", WHEN, repeat="weekly")
            await plugin.set_reminder(
                user, "彩排", WHEN, time_range_end="2099-06-09 15:00", random_count=2
            )
            records = (await plugin._storage.load())[DM]
            assert len(records) == 4
            ids = tuple(item["job_id"] for item in records)
            groups = plans.PlanService(plugin)
            pid = await groups.create(user, "准备答辩", ids[:2])
            await groups.change(user, pid, 1, add=ids[2:])
            assert (await plugin._storage.load())[DM] == records
            await plugin.edit_reminder(user, ids[0], time=LATER)
            await plugin.pause_reminder(user, ids[1])
            edited = (await plugin._storage.load())[DM]
            assert edited[0]["time"] == LATER and edited[1]["paused"]
            assert edited[2:] == records[2:]

        async with running() as plugin:
            groups = plans.PlanService(plugin)
            assert await groups.list_plans(user) == [
                preview.Plan(pid, "准备答辩", 2, ids)
            ]
            await groups.change(user, pid, 2, remove=ids[2:3])
            assert (await groups.list_plans(user))[0].job_ids == (*ids[:2], ids[3])
            await groups.dissolve(user, pid, 3)
            assert await groups.list_plans(user) == []
            assert (await plugin._storage.load())[DM] == edited
            assert {job.id for job in plugin._scheduler.get_jobs()} == {
                ids[0],
                *ids[2:],
            }
        with pytest.raises(store.ReminderStorageError):
            await groups.list_plans(user)

    asyncio.run(run())


def test_group_visibility_conflict_and_late_revocation(running, monkeypatch):
    async def run():
        alice, bob = batch(message(mentioned=False)), batch(message(user="bob"))
        mixed = batch(message(), message(user="bob"))
        async with running(create=True) as plugin:
            plugin.config.group_create_policy = "all"
            groups = plans.PlanService(plugin)
            for event in (alice, alice, alice, bob):
                await plugin.set_reminder(event, "任务", WHEN)
            keys = [item["job_id"] for item in (await plugin._storage.load())[SID]]
            pid = await groups.create(alice, "个人目标", keys[:1])
            assert await groups.list_plans(bob) == []
            with pytest.raises(PermissionError):
                await groups.list_plans(mixed)
            with pytest.raises(PermissionError):
                await groups.change(alice, pid, 1, remove=keys[:1], add=keys[3:])
            with pytest.raises(preview.PlanConflict):
                await groups.dissolve(bob, pid, 1)
            with pytest.raises(preview.PlanConflict):
                await groups.dissolve(alice, pid, True)
            original = preview.PlanPreview.change

            def revoke(*args, **kwargs):
                original(*args, **kwargs)
                plugin.config.group_create_policy = "admin_only"

            with monkeypatch.context() as patch:
                patch.setattr(preview.PlanPreview, "change", revoke)
                with pytest.raises(PermissionError):
                    await groups.change(alice, pid, 1, add=keys[1:2])
            assert await groups.list_plans(alice) == [
                preview.Plan(pid, "个人目标", 1, tuple(keys[:1]))
            ]
            plugin.config.group_create_policy = "all"
            outcomes = await asyncio.gather(
                *(groups.change(alice, pid, 1, add=[key]) for key in keys[1:3]),
                return_exceptions=True,
            )
            assert outcomes.count(None) == 1
            assert sum(isinstance(x, preview.PlanConflict) for x in outcomes) == 1
            (saved,) = await groups.list_plans(alice)
            assert saved.revision == 2 and len(saved.job_ids) == 2

    asyncio.run(run())


def test_bot_plan_does_not_expand_self_check_and_respects_pause(running, reminder_main):
    async def run():
        async with running(create=True, autonomous=True) as plugin:
            groups = plans.PlanService(plugin)
            bot = bot_event(plugin, reminder_main)
            await plugin.set_reminder(bot, "回看图表", WHEN)
            (record,) = (await plugin._storage.load())[SID]
            pid = await groups.create(bot, "准备答辩", [record["job_id"]])
            assert await groups.list_plans(batch(message())) == []
            restricted = plugin._identity.build_envelope(
                origin=reminder_main.EventOrigin.AUTONOMY_FOLLOWUP_DUE,
                principal_kind=reminder_main.PrincipalKind.BOT,
                principal_id="bot:QQ:bot-1",
                capabilities={plans.CAPABILITY, "reminder.create"},
            )
            with pytest.raises(PermissionError):
                await groups.list_plans(
                    batch(message(user="bot-1", extra=restricted, is_notice=True))
                )
            async with plugin._autonomy_storage.modify() as state:
                state["sessions"] = {SID: {"enabled": False}}
            with pytest.raises(PermissionError):
                await groups.dissolve(bot, pid, 1)
            async with plugin._autonomy_storage.modify() as state:
                state["sessions"][SID]["enabled"] = True
            plugin.config.allowed_sessions = []
            with pytest.raises(PermissionError):
                await groups.list_plans(bot)
        async with running(autonomous=True) as plugin:
            groups = plans.PlanService(plugin)
            with pytest.raises(PermissionError):
                await groups.list_plans(bot)
            assert (await groups.list_plans(bot_event(plugin, reminder_main)))[
                0
            ].plan_id == pid

    asyncio.run(run())


def test_acknowledged_single_job_unlinks_without_erasing_plan(
    running, reminder_main, monkeypatch
):
    async def run():
        user = batch(message(group=None))
        async with running(create=True) as plugin:
            await plugin.set_reminder(user, "交稿", WHEN)
            key = (await plugin._storage.load())[DM][0]["job_id"]
            groups = plans.PlanService(plugin)
            pid = await groups.create(user, "答辩", [key])
            await acknowledge_due_job(plugin, reminder_main, monkeypatch, DM, key)
            assert await groups.list_plans(user) == [preview.Plan(pid, "答辩", 2, ())]
            with pytest.raises(preview.PlanConflict):
                await groups.dissolve(user, pid, 1)
            assert (await plugin._delivery_storage.load())[DM][0]["job_id"] == key

    asyncio.run(run())
