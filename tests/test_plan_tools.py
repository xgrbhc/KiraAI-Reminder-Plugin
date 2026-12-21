"""Request-local tools with the real KiraAI executor and a temporary scheduler."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from _events import batch, message
from _loader import load_plugin_module
from test_autonomy_experience import SID, WHEN, bot_event
from test_plan_tool_sources import LIST, MANAGE, confirm, mixed_request, seed, tools_for
from test_sqlite_integration import LATER, publish_due_job
from test_sqlite_integration import sqlite_runtime as sqlite_runtime
from test_web_plans import apply, page, rejected, selection

from core.agent.func_tool_manager import FuncToolManager
from core.agent.hook_context import ToolCallContext
from core.agent.im_tool_executor import IMToolExecutor
from core.provider import LLMRequest
from core.tag import TagSet

tools = load_plugin_module("plan_tools")


async def request_for(plugin, event, *base):
    manager = FuncToolManager()
    for name in base or (
        "list_reminders",
        "set_reminder",
        "pause_reminder",
        "resume_reminder",
    ):
        manager.register_tool(name, name, {}, getattr(plugin, name))
    parent = manager.build_tool_set()
    req = LLMRequest(messages=[], tool_set=parent)
    await plugin.enforce_autonomy_tool_policy(event, req)
    before = parent.to_list()
    await plugin.configure_self_check(event, req, TagSet())
    assert parent.to_list() == before
    assert LIST not in manager.tool_set and MANAGE not in manager.tool_set
    return req.tool_set


@pytest.mark.parametrize("adapter", ["QQ", "Telegram"])
def test_plan_lifecycle_detail_and_preserved_reminders(running, adapter):
    async def run():
        async with running(create=True) as plugin:
            user = batch(message(group=None), adapter=adapter)
            invoke = await tools_for(plugin, user)
            plugin.config.admin_users = [f"{adapter}:alice"]
            await invoke(
                "set_reminder", content="彩排", time=LATER, action="PRIVATE_ACTION"
            )
            await invoke("set_reminder", content="复盘", time=WHEN, repeat="weekly")
            records = (await plugin._storage.load())[user.sid]
            assert records[0]["action"] == "PRIVATE_ACTION"
            first, second = [r["job_id"] for r in records]
            result = json.loads(
                await invoke(MANAGE, action="create", title="答辩", add=[first])
            )
            pid = result["plan_id"]
            assert result["revision"] == 1
            summary = await invoke(LIST)
            assert first not in summary and "彩排" not in summary
            assert json.loads(summary)["plans"][0]["task_count"] == 1
            change = {
                "action": "change",
                "plan_id": pid,
                "revision": 1,
                "add": [second],
            }
            results = await asyncio.gather(
                invoke(MANAGE, **change), invoke(MANAGE, **change)
            )
            assert sum(result.startswith("❌") for result in results) == 1
            detail = await invoke(LIST, plan_id=pid)
            assert all(
                x not in detail for x in ("PRIVATE_ACTION", "owner_id", "delivery_id")
            )
            plan = json.loads(detail)["plans"][0]
            assert plan["next_run_time"] == WHEN
            assert [r["job_id"] for r in plan["tasks"]] == [second, first]
            for revision, action in enumerate(
                ("pause", "resume", "pause", "change", "dissolve"), 2
            ):
                args = {"remove": [first]} if action == "change" else {}
                result = await invoke(
                    MANAGE, action=action, plan_id=pid, revision=revision, **args
                )
                assert json.loads(result)["status"] == "ok"
                if action == "change":
                    assert plugin._scheduler.get_job(
                        first
                    ) and not plugin._scheduler.get_job(second)
            assert not json.loads(await invoke(LIST))["plans"]
            assert {job.id for job in plugin._scheduler.get_jobs()} == {first, second}
            assert (await plugin._storage.load())[user.sid][0][
                "action"
            ] == "PRIVATE_ACTION"

    asyncio.run(run())


def test_invalid_input_cannot_overwrite_or_borrow_an_owner(running):
    async def run():
        async with running(create=True) as plugin:
            _, invoke, job = await seed(plugin)
            args = {"action": "create", "title": "答辩", "add": [job]}
            for patch in (
                {"owner_id": "alice"},
                {"session_id": SID},
                {"remove": []},
                {"action": "delete"},
                {"title": " "},
                {"add": job},
                {"add": []},
                {"add": [job, job]},
                {"add": [{}]},
                {"source_ref": False},
            ):
                assert (await invoke(MANAGE, **(args | patch))).startswith("❌")
            assert not json.loads(await invoke(LIST))["plans"]
            plugin.config.admin_users = ["QQ:bob"]
            admin = await tools_for(plugin, batch(message("bob")))
            assert (await admin(MANAGE, **args)).startswith("❌")
            pid = json.loads(await invoke(MANAGE, **args))["plan_id"]
            assert (await admin(LIST, plan_id=pid)).startswith("❌")
            assert (
                await admin(MANAGE, action="dissolve", plan_id=pid, revision=1)
            ).startswith("❌")
            for revision in (True, 0, -1, 2**63, "1", 1.5):
                assert (
                    await invoke(MANAGE, action="pause", plan_id=pid, revision=revision)
                ).startswith("❌")
            assert plugin._scheduler.get_job(job)

    asyncio.run(run())


def test_tool_lifetime_json_and_filtered_requests(running, reminder_main, tmp_path):
    async def run():
        event = batch(message(group=None))
        plugin = reminder_main.ReminderPlugin(
            SimpleNamespace(get_plugin_data_dir=lambda: tmp_path), {}
        )
        default = await request_for(plugin, event)
        assert LIST not in default and MANAGE not in default
        async with running(create=True) as plugin:
            req = await request_for(plugin, event, "list_reminders")
            old = req.get(LIST)
            assert old and MANAGE not in req
            assert (await old.execute(batch(message(group=None)))).startswith("❌")
            assert (await old.execute(plugin._build_web_event(event.sid))).startswith(
                "❌"
            )
            group = await request_for(plugin, batch(message(mentioned=False)))
            assert LIST in group and MANAGE in group
            plugin.config.group_create_policy = "admin_only"
            group = await request_for(plugin, batch(message(mentioned=False)))
            assert LIST in group and MANAGE not in group
            assert json.loads(await old.execute(event))["plans"] == []
        assert (await old.execute(event)).startswith("❌")
        async with running() as plugin:
            assert (await old.execute(event)).startswith("❌")

    asyncio.run(run())


def test_bot_permissions_and_restricted_wakeup(running, reminder_main, monkeypatch):
    async def run():
        async with running(create=True, autonomous=True) as plugin:
            bot = bot_event(plugin, reminder_main)
            initial = await request_for(plugin, bot)
            assert LIST not in initial and MANAGE not in initial
            allowed = plugin.config.autonomy_allowed_tools
            allowed.extend([LIST, MANAGE])
            req = await request_for(plugin, bot)
            executor = IMToolExecutor(bot)
            for name in (LIST, MANAGE):
                ctx = ToolCallContext(
                    "1", req.get(name), {}, SimpleNamespace(event=bot)
                )
                await plugin.guard_autonomy_call(ctx)
                assert ctx.result is None
            await plugin.set_reminder(bot, "回顾", WHEN)
            key = (await plugin._storage.load())[SID][0]["job_id"]
            result = await executor.invoke_tool(
                req.get(MANAGE), {"action": "create", "title": "陪跑", "add": [key]}
            )
            pid = json.loads(result)["plan_id"]
            user = batch(message())
            assert (
                json.loads(
                    await (await request_for(plugin, user)).get(LIST).execute(user)
                )["plans"]
                == []
            )
            allowed.remove("pause_reminder")
            args = {"action": "pause", "plan_id": pid, "revision": 1}
            assert (await executor.invoke_tool(req.get(MANAGE), args)).startswith("❌")
            assert plugin._scheduler.get_job(key)
            allowed.append("pause_reminder")
            allowed.remove(MANAGE)
            ctx = ToolCallContext(
                "2", req.get(MANAGE), args, SimpleNamespace(event=bot)
            )
            await plugin.guard_autonomy_call(ctx)
            assert ctx.result is not None
            assert (await executor.invoke_tool(req.get(MANAGE), args)).startswith("❌")
            allowed.append(MANAGE)
            await plugin.schedule_self_check(user, time=LATER, note="回看")
            check = (await plugin._storage.load())[SID][-1]
            notice = await publish_due_job(plugin, monkeypatch, SID, check["job_id"])
            restricted = await request_for(plugin, notice)
            assert [tool.name for tool in restricted.tools] == ["schedule_self_check"]
            async with plugin._autonomy_storage.modify() as state:
                state["sessions"] = {SID: {"enabled": False}}
            assert (await executor.invoke_tool(req.get(LIST), {})).startswith("❌")
            assert (await executor.invoke_tool(req.get(MANAGE), args)).startswith("❌")
            assert plugin._scheduler.get_job(key)

    asyncio.run(run())


def test_filtered_schedule_tools_cannot_be_restored_by_group_operations(running):
    async def run():
        async with running(create=True) as plugin:
            event, invoke, job = await seed(plugin)
            pid = json.loads(
                await invoke(MANAGE, action="create", title="准备", add=[job])
            )["plan_id"]
            request = await request_for(plugin, event, "list_reminders", "set_reminder")
            tool = request.get(MANAGE)
            for extra in ({}, {"_schedule_tools": ["pause_reminder"]}):
                assert (
                    await tool.execute(
                        event, action="pause", plan_id=pid, revision=1, **extra
                    )
                ).startswith("❌")
            assert plugin._scheduler.get_job(job)
            await invoke(MANAGE, action="pause", plan_id=pid, revision=1)
            for action, args in (
                ("resume", {}),
                ("dissolve", {}),
                ("change", {"remove": [job]}),
            ):
                assert (
                    await tool.execute(
                        event, action=action, plan_id=pid, revision=2, **args
                    )
                ).startswith("❌")
            assert not plugin._scheduler.get_job(job)
            assert json.loads(await invoke(LIST))["plans"][0]["revision"] == 2

    asyncio.run(run())


def test_mixed_confirmation_retains_original_schedule_scope(running):
    async def run():
        async with running(create=True) as plugin:
            _, invoke, job = await seed(plugin)
            pid = json.loads(
                await invoke(MANAGE, action="create", title="准备", add=[job])
            )["plan_id"]
            await invoke(MANAGE, action="pause", plan_id=pid, revision=1)
            mixed = batch(message(), message("bob"))
            ref = json.loads(await plugin.list_message_sources(mixed))["sources"][0][
                "source_ref"
            ]
            request = await request_for(
                plugin,
                mixed,
                "list_reminders",
                "set_reminder",
                "list_message_sources",
                "confirm_reminder_request",
            )
            result = await request.get(MANAGE).execute(
                mixed, action="dissolve", plan_id=pid, revision=2, source_ref=ref
            )
            assert "恢复调度" in result and pid in result
            (pending,) = json.loads(await plugin.list_pending_reminder_requests(mixed))
            assert (await confirm(plugin, pending["request_id"])).startswith("❌")
            assert not plugin._scheduler.get_job(job)
            assert json.loads(await invoke(LIST))["plans"][0]["paused"]

    asyncio.run(run())


def test_trusted_name_collision_and_adapter_switch(running, reminder_main):
    async def run():
        async with running(create=True, autonomous=True) as plugin:
            bot = bot_event(plugin, reminder_main)
            plugin.config.autonomy_mode = "trusted_admin"
            plugin.config.autonomy_allowed_tools.extend([LIST, MANAGE])
            request = await request_for(plugin, bot)
            for name in (LIST, MANAGE):
                ctx = ToolCallContext(
                    "1", SimpleNamespace(name=name), {}, SimpleNamespace(event=bot)
                )
                await plugin.guard_autonomy_call(ctx)
                assert ctx.result is not None
                assert request.get(name)
            plugin.ctx.adapter_mgr.get_adapter = lambda name: SimpleNamespace(
                config={"self_id": "replacement"}
            )
            assert (await request.get(LIST).execute(bot)).startswith("❌")
            assert MANAGE not in await request_for(plugin, bot)

    asyncio.run(run())


def test_unrelated_edits_do_not_void_approval(running):
    async def run():
        async with running(create=True) as plugin:
            event, invoke, job = await seed(plugin)
            key = await mixed_request(
                plugin, MANAGE, action="create", title="准备", add=[job]
            )
            await plugin.set_reminder(event, "独立提醒", LATER)
            result = json.loads(await confirm(plugin, key))
            assert (
                json.loads(await invoke(LIST))["plans"][0]["plan_id"]
                == result["plan_id"]
            )

    asyncio.run(run())


def test_chat_and_dashboard_share_one_version_and_schedule(running, tmp_path_factory):
    backup = tmp_path_factory.mktemp("exports") / "paused"

    async def run():
        user = batch(message(group=None))
        sid = user.sid
        async with running(create=True) as plugin:
            invoke = await tools_for(plugin, user)
            await plugin.set_reminder(user, "彩排", WHEN)
            await plugin.set_reminder(user, "复盘", LATER, repeat="weekly")
            first, second = [r["job_id"] for r in (await page(plugin))["available"]]
            pid = json.loads(
                await invoke(MANAGE, action="create", title="答辩", add=[first])
            )["plan_id"]
            old = selection(await page(plugin))
            await invoke(MANAGE, action="change", plan_id=pid, revision=1, add=[second])
            rejected(await plugin.api_action_plans("dissolve", old), "conflict")
            await apply(plugin, "pause", selection(await page(plugin)))
            stale = await invoke(MANAGE, action="dissolve", plan_id=pid, revision=2)
            assert stale.startswith("❌") and not plugin._scheduler.get_jobs()
            await plugin._storage.backend.export(backup)

        store = load_plugin_module("sqlite_store")
        fallback = store.sqlite_backup.read_json_fallback(backup)
        records = json.loads(fallback[store.REMINDERS])[sid]
        assert [r["job_id"] for r in records] == [first, second]
        assert all(r["paused"] and "_plan_pause_id" not in r for r in records)
        async with running() as plugin:
            invoke = await tools_for(plugin, user)
            detail = json.loads(await invoke(LIST, plan_id=pid))["plans"][0]
            view = await page(plugin)
            assert detail["revision"] == view["data"][0]["revision"] == 3
            assert detail["paused"] and not plugin._scheduler.get_jobs()
            chat, web = await asyncio.gather(
                invoke(MANAGE, action="resume", plan_id=pid, revision=3),
                plugin.api_action_plans("resume", selection(view)),
            )
            assert (not chat.startswith("❌")) + (web["status"] == "ok") == 1
            detail = json.loads(await invoke(LIST, plan_id=pid))["plans"][0]
            current = (await page(plugin))["data"][0]
            assert detail["revision"] == current["revision"] == 4
            assert detail["next_run_time"] == current["next_run_time"] == WHEN
            assert {j.id for j in plugin._scheduler.get_jobs()} == {first, second}
            plugin.ctx.event_bus.publish.assert_not_awaited()

    asyncio.run(run())


def test_limited_result_and_scheduler_failure(running, monkeypatch):
    async def run():
        async with running(create=True) as plugin:
            event, invoke, job = await seed(plugin)
            await plugin.edit_reminder(event, job, content="内容" * 100)
            pid = json.loads(
                await invoke(MANAGE, action="create", title="计划" * 120, add=[job])
            )["plan_id"]
            data = json.loads(await invoke(LIST, plan_id=pid))["plans"][0]
            assert len(data["title"]) == 120 and len(data["tasks"][0]["content"]) == 160
            with monkeypatch.context() as patch:
                patch.setattr(tools, "LIMIT", 450)
                text = await invoke(LIST, plan_id=pid)
                assert len(text) <= 450 and json.loads(text)["truncated"]
            await invoke(MANAGE, action="pause", plan_id=pid, revision=1)

            def fail(*args, **kwargs):
                raise RuntimeError("private storage path")

            monkeypatch.setattr(plugin._scheduler, "add_job", fail)
            result = await invoke(MANAGE, action="resume", plan_id=pid, revision=2)
            assert result.startswith("❌") and "private" not in result
            assert json.loads(await invoke(LIST))["plans"][0]["paused"]
            assert not plugin._scheduler.get_job(job)

    asyncio.run(run())
