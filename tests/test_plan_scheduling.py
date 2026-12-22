"""Small live-scheduler examples with synthetic messages and temporary state."""

import asyncio
import json
from datetime import datetime

import pytest
from _events import batch, message
from _loader import load_plugin_module
from test_autonomy_experience import SID, WHEN, bot_event
from test_sqlite_integration import DM, LATER, create_followup
from test_sqlite_integration import sqlite_runtime as sqlite_runtime

plans = load_plugin_module("plan_service")
store = load_plugin_module("sqlite_store")


async def personal(plugin):
    user = batch(message(group=None))
    for content, when in (("交稿", LATER), ("复盘", WHEN), ("买咖啡", WHEN)):
        await plugin.set_reminder(user, content, when)
    keys = tuple(r["job_id"] for r in (await plugin._storage.load())[DM])
    groups = plans.PlanService(plugin)
    pid = await groups.create(user, "答辩", keys[:2])
    return user, groups, pid, keys


def test_live_view_restart_manual_pause_and_old_callback(running):
    async def run():
        async with running(create=True) as plugin:
            user, groups, pid, keys = await personal(plugin)
            old = plugin._scheduler.get_job(keys[1])
            before = await groups.view(user, pid)
            assert before.next_run_time == WHEN
            assert [t.job_id for t in before.tasks] == [keys[1], keys[0]]
            with pytest.raises(plans.PlanConflict):
                await groups.view(batch(message(user="bob", group=None)), pid)
            await plugin.pause_reminder(user, keys[0])
            await groups.pause(user, pid, 1)
            view = await groups.view(user, pid)
            assert view.plan.paused and view.next_run_time is None
            assert view.tasks[0].pause_reasons == ("manual", "plan")
            assert [job.id for job in plugin._scheduler.get_jobs()] == [keys[2]]
            assert "计划" in await plugin.resume_reminder(user, keys[0])
            await plugin.pause_reminder(user, keys[0])
            await plugin.edit_reminder(user, keys[1], time=LATER)
            assert not plugin._scheduler.get_job(keys[1])
        async with running() as plugin:
            groups = plans.PlanService(plugin)
            assert (await groups.view(user, pid)).plan.paused
            await groups.resume(user, pid, 2)
            current = await groups.view(user, pid)
            assert current.next_run_time == LATER and not current.plan.paused
            assert current.tasks[1].pause_reasons == ("manual",)
            assert plugin._scheduler.get_job(keys[0]) is None
            assert plugin._scheduler.get_job(keys[1]).args[1] != old.args[1]
            with pytest.raises(plans.PlanConflict):
                await groups.pause(user, pid, 2)
            plugin.ctx.event_bus.publish.assert_not_awaited()

    asyncio.run(run())


def test_plan_pause_and_intent_suspension_are_independent(running, reminder_main):
    async def run():
        async with running(create=True, autonomous=True) as plugin:
            record = await create_followup(plugin, reminder_main)
            bot = bot_event(plugin, reminder_main)
            key, intent = record["job_id"], record["intent_id"]
            groups = plans.PlanService(plugin)
            pid = await groups.create(bot, "答辩", [key])
            await groups.pause(bot, pid, 1)
            await plugin.update_autonomous_intent(bot, intent, status="paused")
            await groups.resume(bot, pid, 2)
            assert not plugin._scheduler.get_job(key)
            assert (await groups.view(bot, pid)).tasks[0].pause_reasons == ("intent",)
            await groups.pause(bot, pid, 3)
            await plugin.update_autonomous_intent(bot, intent, status="active")
            assert not plugin._scheduler.get_job(key)
            await groups.resume(bot, pid, 4)
            assert plugin._scheduler.get_job(key)
            assert not (await plugin._storage.load())[SID][0].get("_plan_pause_id")

    asyncio.run(run())


def test_elapsed_once_stays_skipped_until_explicit_reschedule(running, monkeypatch):
    async def run():
        async with running(create=True) as plugin:
            user, groups, pid, keys = await personal(plugin)
            await groups.pause(user, pid, 1)
            with monkeypatch.context() as patch:
                patch.setattr(
                    load_plugin_module("plan_scheduling"),
                    "get_local_now",
                    lambda: datetime(2099, 6, 2),
                )
                await groups.resume(user, pid, 2)
            assert not plugin._scheduler.get_job(keys[1])
            assert plugin._scheduler.get_job(keys[0])
        async with running() as plugin:
            view = await plans.PlanService(plugin).view(user, pid)
            assert view.tasks[1].status == "missed"
            assert not plugin._scheduler.get_job(keys[1])
            assert not (await plugin._delivery_storage.load()).get(DM)
            await plugin.edit_reminder(user, keys[1], content="修改内容")
            assert not plugin._scheduler.get_job(keys[1])
            await plugin.edit_reminder(user, keys[1], time=LATER)
            assert plugin._scheduler.get_job(keys[1])
            plugin.ctx.event_bus.publish.assert_not_awaited()

    asyncio.run(run())


def test_empty_plan_paused_membership_changes_and_dissolve(running):
    async def run():
        async with running(create=True) as plugin:
            user, groups, pid, keys = await personal(plugin)
            await groups.pause(user, pid, 1)
            await groups.change(user, pid, 2, remove=keys[:2])
            assert len(plugin._scheduler.get_jobs()) == 3
            assert (await groups.view(user, pid)).plan.paused
            await groups.change(user, pid, 3, add=keys)
            assert not plugin._scheduler.get_jobs()
            await plugin.pause_reminder(user, keys[0])
            await groups.dissolve(user, pid, 4)
            assert {j.id for j in plugin._scheduler.get_jobs()} == set(keys[1:])
            assert await groups.list_plans(user) == []
            assert len((await plugin._storage.load())[DM]) == 3

    asyncio.run(run())


@pytest.mark.parametrize("via_edit", [False, True])
def test_partial_resume_failure_restores_group_and_all_jobs(
    running, monkeypatch, via_edit
):
    async def run():
        async with running(create=True) as plugin:
            user, groups, pid, keys = await personal(plugin)
            await groups.pause(user, pid, 1)
            before = await plugin._storage.load()
            original_plan = (await groups.view(user, pid)).plan
            scheduler = plugin._scheduler
            original = scheduler.add_job

            def fail_second(*args, **kwargs):
                job = original(*args, **kwargs)
                if job.id == keys[1]:
                    raise RuntimeError("late failure")
                return job

            with monkeypatch.context() as patch:
                patch.setattr(scheduler, "add_job", fail_second)
                with pytest.raises(RuntimeError, match="调度"):
                    if via_edit:
                        await groups.change(user, pid, 2, title="改名", remove=keys[:2])
                    else:
                        await groups.resume(user, pid, 2)
            assert [job.id for job in scheduler.get_jobs()] == [keys[2]]
            assert await plugin._storage.load() == before
            view = await groups.view(user, pid)
            assert view.plan == original_plan
            assert view.plan.paused and view.plan.revision == 2
            await groups.resume(user, pid, 2)
            assert len(scheduler.get_jobs()) == 3

    asyncio.run(run())


def test_bot_cannot_bypass_revoked_tools_via_group_or_dissolve(running, reminder_main):
    async def run():
        async with running(create=True, autonomous=True) as plugin:
            bot = bot_event(plugin, reminder_main)
            await plugin.set_reminder(bot, "回看", WHEN)
            (record,) = (await plugin._storage.load())[SID]
            groups = plans.PlanService(plugin)
            key = record["job_id"]
            pid = await groups.create(bot, "复盘", [key])
            tools = list(plugin.config.autonomy_allowed_tools)
            plugin.config.autonomy_allowed_tools = [
                t for t in tools if t != "pause_reminder"
            ]
            with pytest.raises(PermissionError):
                await groups.pause(bot, pid, 1)
            assert plugin._scheduler.get_job(key)
            plugin.config.autonomy_allowed_tools = tools
            await groups.pause(bot, pid, 1)
            plugin.config.autonomy_allowed_tools = [
                t for t in tools if t != "resume_reminder"
            ]
            with pytest.raises(PermissionError):
                await groups.resume(bot, pid, 2)
            with pytest.raises(PermissionError):
                await groups.change(bot, pid, 2, remove=[key])
            with pytest.raises(PermissionError):
                await groups.dissolve(bot, pid, 2)
            assert (await groups.view(bot, pid)).plan.paused
            assert not plugin._scheduler.get_job(key)

    asyncio.run(run())


def test_paused_plan_backup_and_restore(running, tmp_path, reminder_main):
    async def run():
        async with running(create=True) as plugin:
            user, groups, pid, keys = await personal(plugin)
            ctx, cfg = plugin.ctx, plugin.plugin_cfg
            await groups.pause(user, pid, 1)
        backend = await store.SQLiteStore.open(tmp_path / "isolated.sqlite3")
        await backend.export(tmp_path / "export")
        await backend.close()
        fallback = store.sqlite_backup.read_json_fallback(tmp_path / "export")
        tasks = json.loads(fallback[store.REMINDERS])[DM]
        assert [item.get("paused", False) for item in tasks] == [True, True, False]
        assert all("_plan_pause_id" not in item for item in tasks)
        restored = await store.SQLiteStore.create(
            tmp_path / "copy.db", backup=tmp_path / "export"
        )
        with store.sql.transaction(restored.path) as conn:
            assert store.sqlite_backup.read_plans(conn)["plans"][0]["paused"] is True
        assert (await restored.reminders.load())[DM][0]["_plan_pause_id"] == pid
        await restored.close()
        target = tmp_path / "fallback"
        target.mkdir()
        for name, raw in fallback.items():
            (target / name).write_bytes(raw)
        ctx.get_plugin_data_dir = lambda: target
        plugin = reminder_main.ReminderPlugin(ctx, cfg)
        await plugin.initialize()
        try:
            assert [j.id for j in plugin._scheduler.get_jobs()] == [keys[2]]
            await plugin.resume_reminder(user, keys[1])
            assert {j.id for j in plugin._scheduler.get_jobs()} == set(keys[1:])
        finally:
            await plugin.terminate()

    asyncio.run(run())


def test_old_callback_after_same_time_resume_is_ignored(running, monkeypatch):
    async def run():
        async with running(create=True) as plugin:
            user, groups, pid, keys = await personal(plugin)
            job = plugin._scheduler.get_job(keys[1])
            await groups.pause(user, pid, 1)
            await groups.resume(user, pid, 2)
            current = plugin._scheduler.get_job(keys[1])
            assert current.next_run_time == job.next_run_time
            with monkeypatch.context() as patch:
                patch.setattr(
                    load_plugin_module("scheduler"),
                    "get_local_now",
                    lambda: datetime(2099, 6, 1, 8),
                )
                await job.func(*job.args)
                plugin.ctx.event_bus.publish.assert_not_awaited()
                assert not await plugin._delivery_storage.load()
                await current.func(*current.args)
                plugin.ctx.event_bus.publish.assert_awaited_once()

    asyncio.run(run())


def test_v2_store_rejects_lost_pause_and_recovers_pending_change(
    running, tmp_path, monkeypatch
):
    async def run():
        async with running(create=True) as plugin:
            user, groups, pid, keys = await personal(plugin)
        path = tmp_path / "isolated.sqlite3"
        with store.sql.transaction(path, write=True) as db:
            db.execute("PRAGMA user_version=2")
        async with running() as plugin:
            groups = plans.PlanService(plugin)

            def interrupted(*args):
                raise OSError("interrupt finalization")

            with monkeypatch.context() as patch:
                patch.setattr(groups.backend, "_finish", interrupted)
                with pytest.raises(OSError, match="interrupt"):
                    await groups.pause(user, pid, 1)
            with pytest.raises(store.Conflict):
                await groups.resume(user, pid, 2)
        async with running() as plugin:
            with store.sql.transaction(path) as db:
                assert db.execute("PRAGMA user_version").fetchone() == (3,)
            groups = plans.PlanService(plugin)
            assert (await groups.view(user, pid)).plan.paused
            assert [j.id for j in plugin._scheduler.get_jobs()] == [keys[2]]
            with pytest.raises(store.ReminderStorageError):
                async with plugin._storage.for_session(DM).modify() as doc:
                    del doc[DM][0]["_plan_pause_id"]
            with pytest.raises(store.ReminderStorageError):
                async with plugin._storage.for_session(DM).modify() as doc:
                    doc[DM][2]["_plan_pause_id"] = pid
            await groups.resume(user, pid, 2)
            assert len(plugin._scheduler.get_jobs()) == 3

    asyncio.run(run())
