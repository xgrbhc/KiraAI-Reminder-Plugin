"""Scheduling and conflict handling through plan tools and the service."""

import asyncio
import json

import pytest
from _events import LATER, batch, message, personal
from _loader import load_plugin_module

from core.agent.func_tool_manager import FuncToolManager
from core.agent.im_tool_executor import IMToolExecutor
from core.provider import LLMRequest
from core.tag import TagSet

LIST = "list_reminder_plans"
MANAGE = "manage_reminder_plan"


async def tools_for(plugin, event):
    manager = FuncToolManager()
    for name in (
        "list_reminders",
        "set_reminder",
        "pause_reminder",
        "resume_reminder",
        "list_message_sources",
        "confirm_reminder_request",
    ):
        manager.register_tool(
            name, name, {"type": "object", "properties": {}}, getattr(plugin, name)
        )
    req = LLMRequest(messages=[], tool_set=manager.build_tool_set())
    await plugin.configure_self_check(event, req, TagSet())
    executor = IMToolExecutor(event)

    async def invoke(name, **args):
        assert name in req.tool_set
        return await executor.invoke_tool(req.tool_set.get(name), args)

    return invoke


def test_issue_3_interval_resume_summary_and_restart(running, monkeypatch):
    from datetime import datetime

    scheduler = load_plugin_module("scheduler")
    now = datetime(2099, 1, 1, 17, 41)
    monkeypatch.setattr(
        load_plugin_module("plan_scheduling"), "get_local_now", lambda: now
    )
    monkeypatch.setattr(scheduler, "get_local_now", lambda: now)
    user = batch(message(group=None))

    async def run():
        nonlocal now
        async with running() as plugin:
            invoke = await tools_for(plugin, user)
            await invoke(
                "set_reminder",
                content="续期",
                time="2099-01-01 15:39",
                repeat="interval",
                interval_minutes=120,
            )
            await invoke("set_reminder", content="单次", time="2099-01-01 18:30")
            await invoke("set_reminder", content="另行暂停", time=LATER)
            keys = [r["job_id"] for r in (await plugin._storage.load())[user.sid]]
            await plugin.pause_reminder(user, keys[2])
            plan = json.loads(
                await invoke(MANAGE, action="create", title="例行", add=keys)
            )
            pid = plan["plan_id"]

            async def details():
                group = json.loads(await invoke(LIST, plan_id=pid))["plans"][0]
                return {t["job_id"]: t for t in group["tasks"]}

            before = await details()
            assert before[keys[0]]["next_run_time"] == "2099-01-01 19:39"
            assert before[keys[0]]["interval_minutes"] == 120
            assert "interval_minutes" not in before[keys[1]]
            await invoke(MANAGE, action="pause", plan_id=pid, revision=1)
            assert all(t["next_run_time"] is None for t in (await details()).values())
            now = datetime(2099, 1, 1, 18, 7)
            result = json.loads(
                await invoke(MANAGE, action="resume", plan_id=pid, revision=2)
            )
            assert result["resumed_count"] == 2 and result["still_paused_count"] == 1
            assert result["next_run_time"] == "2099-01-01 18:30"
            assert result["missed_count"] == result["other_count"] == 0
            assert await details() == before
            await plugin.pause_reminder(user, keys[0])
            now = datetime(2099, 1, 1, 18, 22)
            await plugin.resume_reminder(user, keys[0])
            assert await details() == before
            await invoke(MANAGE, action="pause", plan_id=pid, revision=3)
            now = datetime(2099, 1, 1, 18, 31)
            result = json.loads(
                await invoke(MANAGE, action="resume", plan_id=pid, revision=4)
            )
            assert result["resumed_count"] == result["still_paused_count"] == 1
            assert result["missed_count"] == 1 and result["other_count"] == 0
            assert result["next_run_time"] == "2099-01-01 19:39"
            plugin.ctx.event_bus.publish.assert_not_awaited()
        now = datetime(2099, 1, 1, 19, 50)
        async with running() as plugin:
            invoke = await tools_for(plugin, user)
            row = (await details())[keys[0]]
            assert row["next_run_time"] == "2099-01-01 21:39"
            assert row["time"] == "2099-01-01 15:39"
            plugin.ctx.event_bus.publish.assert_not_awaited()

    asyncio.run(run())


def test_partial_resume_failure_restores_group_and_all_jobs(running, monkeypatch):
    async def run():
        async with running() as plugin:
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
                    await groups.resume(user, pid, 2)
            assert [job.id for job in scheduler.get_jobs()] == [keys[2]]
            assert await plugin._storage.load() == before
            view = await groups.view(user, pid)
            assert view.plan == original_plan
            assert view.plan.paused and view.plan.revision == 2
            await groups.resume(user, pid, 2)
            assert len(scheduler.get_jobs()) == 3

    asyncio.run(run())


def test_concurrent_edits_accept_one_revision(running):
    async def run():
        async with running() as plugin:
            user, groups, pid, _ = await personal(plugin)
            invoke = await tools_for(plugin, user)
            changes = await asyncio.gather(
                *(
                    invoke(MANAGE, action="change", plan_id=pid, revision=1, title=name)
                    for name in ("新标题甲", "新标题乙")
                )
            )
            assert sum(result.startswith("❌") for result in changes) == 1
            view = await groups.view(user, pid)
            assert view.plan.revision == 2
            assert view.plan.title in ("新标题甲", "新标题乙")
            assert len(view.tasks) == 2

    asyncio.run(run())
