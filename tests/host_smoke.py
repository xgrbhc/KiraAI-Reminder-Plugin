"""Load, reconfigure, reload and stop the real KiraAI manager in a temporary runtime."""

import asyncio
import logging
import os
import shutil
import tempfile
from dataclasses import fields
from pathlib import Path
from types import SimpleNamespace

import httpx
from _loader import PLUGIN_DIR, load_plugin_module
from fastapi import FastAPI


async def deliver_one(plugin, sid):
    """Drive the real scheduler and notice creation without sending to any platform."""
    from core.provider import LLMRequest, LLMResponse

    events = asyncio.Queue()
    adapter = SimpleNamespace(
        info=SimpleNamespace(name="Test"),
        config={"self_id": "bot"},
        supported_elements=[],
        message_types=[],
    )
    plugin.ctx.adapter_mgr = SimpleNamespace(
        get_adapter=lambda name: adapter if name == "Test" else None
    )
    plugin.ctx.event_bus = SimpleNamespace(publish=events.put)
    async with plugin._storage.modify() as data:
        record = data[sid][0]
        record["time"] = "2000-01-01 10:00"
    plugin._scheduler.add_job(
        plugin._fire_reminder,
        "date",
        args=[sid, record],
        id=record["job_id"],
        replace_existing=True,
    )
    event = await asyncio.wait_for(events.get(), timeout=5)
    assert event.session.sid == sid and event.message.is_notice
    await plugin.enforce_autonomy_tool_policy(event, LLMRequest())
    assert not event.is_stopped
    await plugin.acknowledge_delivery(event, LLMResponse(""))
    assert (await plugin._storage.load())[sid] == []
    receipts = (await plugin._delivery_storage.load())[sid]
    assert any(
        r["job_id"] == record["job_id"] and r["status"] == "llm_received"
        for r in receipts
    )
    if record.get("action"):
        assert plugin._actions().get(event).acknowledged
        if hasattr(plugin, "guard_autonomy_call"):
            blocked = []
            ctx = SimpleNamespace(
                event=event,
                tool=SimpleNamespace(name="session_send"),
                set_result=blocked.append,
            )
            await plugin.guard_autonomy_call(ctx)
            assert not blocked
        if hasattr(plugin, "finish_action_turn"):
            await plugin.finish_action_turn(event, None)
            assert not plugin._actions().get(event)
    assert events.empty()


async def exercise():
    from core.plugin import PluginContext, PluginManager
    from core.utils.path_utils import get_data_path

    ctx = PluginContext(**{f.name: None for f in fields(PluginContext) if f.init})
    ctx.config = {}
    if hasattr(ctx, "tool_mgr"):
        from core.agent.func_tool_manager import FuncToolManager

        ctx.tool_mgr = FuncToolManager()

        def registered_names():
            return {tool.name for tool in ctx.tool_mgr.tool_set.tools}
    else:
        registered = {}
        ctx.llm_api = SimpleNamespace(
            register_tool=lambda name, func, **kw: registered.update({name: func}),
            unregister_tool=lambda name: registered.pop(name, None),
        )
        registered_names = registered.keys
    manager = ctx.plugin_mgr = PluginManager(ctx)
    app = FastAPI()
    manager.set_web_app(app)
    pid = "reminder_plugin"
    root = get_data_path() / "plugins" / pid
    shutil.copytree(
        PLUGIN_DIR,
        root,
        ignore=shutil.ignore_patterns(
            ".git", ".venv", "venv", "node_modules", ".npm-cache", "__pycache__"
        ),
    )
    assert await manager.load_plugin_from_dir(root, auto_install=False) == pid
    try:
        await exercise_loaded(manager, pid, app, registered_names)
    finally:
        # Release the SQLite lease even when a failed assertion aborts the test.
        if manager.get_plugin_inst(pid):
            await manager.terminate(pid)


async def exercise_loaded(manager, pid, app, registered_names):
    from core.config.default import VERSION
    from core.plugin import on
    from core.utils.path_utils import get_data_path

    sid = "Test:dm:alice"
    job_id = "smoke-once"
    for phase in ("load", "config", "reload"):
        plugin = manager.get_plugin_inst(pid)
        assert plugin and plugin._scheduler.running
        folder = get_data_path() / "plugin_data" / pid
        assert plugin._storage.backend.path == (folder / "reminders.sqlite3").resolve()
        assert (folder / "sqlite-active.json").is_file()
        assert not (folder / "reminders.json").exists()
        comp = manager.get_plugin_components()[pid]
        assert len(registered_names()) == len(comp.tools) == 19
        assert set(registered_names()) == set(comp.tools)
        assert len(comp.hooks) == 8 + int(hasattr(on, "tool_call")) + int(
            hasattr(on, "final_result")
        )
        assert len(comp.pages) == 1 and len(comp.api_routes) == 8
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(f"/api/plugin/{pid}/sessions")
            assert response.status_code == 401, response
            assert (
                await client.get(f"/api/plugin/{pid}/plans/{sid}")
            ).status_code == 401
            assert (
                await client.post(f"/api/plugin/{pid}/plans/create", json={})
            ).status_code == 401
        old_scheduler = plugin._scheduler
        old_task = plugin._health_task
        if phase == "load":
            assert (
                plugin.config.group_create_policy
                == plugin.config.action_policy
                == "all"
            )
            assert (
                plugin.config.autonomy_enabled
                and plugin.config.autonomy_mode == "trusted_admin"
            )
            assert (
                plugin.config.random_check_enabled
                and plugin.config.random_check_daily_count == 4
            )
            assert (
                not plugin.config.allowed_sessions and not plugin._scheduler.get_jobs()
            )
            await plugin._storage.save(
                {
                    sid: [
                        {
                            "time": "2099-01-01 10:00",
                            "creator_id": "alice",
                            "repeat": "none",
                            "content": "check",
                            "job_id": job_id,
                        }
                    ]
                }
            )
            await manager.update_plugin_config(
                pid,
                {
                    "autonomy_enabled": False,
                    "group_create_policy": "admin_only",
                    "action_policy": "admin_and_trusted_bot",
                    "random_check_enabled": False,
                    "random_check_daily_count": 1,
                    "advanced_config": {
                        "autonomy_mode": "plan_only",
                        "daily_reflection_hour": 10,
                        "random_check_start_hour": 10,
                    },
                },
            )
        else:
            assert (
                not plugin.config.autonomy_enabled
                and not plugin.config.random_check_enabled
            )
            assert plugin.config.group_create_policy == "admin_only"
            assert plugin.config.action_policy == "admin_and_trusted_bot"
            assert plugin.config.autonomy_mode == "plan_only"
            assert plugin.config.random_check_daily_count == 1
            assert (
                plugin.config.daily_reflection_hour
                == plugin.config.random_check_start_hour
                == 10
            )
            assert [job.id for job in plugin._scheduler.get_jobs()] == [job_id]
            if phase == "config":
                await manager.reload(pid)
            else:
                await deliver_one(plugin, sid)
                await plugin._storage.save(
                    {
                        sid: [
                            {
                                "time": "2099-01-01 10:00",
                                "job_id": "smoke-action",
                                "repeat": "none",
                                "content": "check",
                                "action": "offline",
                                "owner_type": "user",
                                "owner_id": "alice",
                                "owner_adapter_name": "Test",
                                "action_author": {
                                    "type": "web",
                                    "id": "web:authenticated-admin",
                                },
                            }
                        ]
                    }
                )
                await deliver_one(plugin, sid)
                if VERSION == "v3.5.0":
                    await exercise_local_tool(plugin, sid)
                    await exercise_sqlite_reload(manager, pid, plugin, sid)
                await manager.terminate(pid)
        assert old_task.done() and not old_scheduler.running
    assert not registered_names()
    print(
        f"{VERSION} load/config/reload/terminate, job recovery, offline delivery and anonymous HTTP 401 passed"
    )


async def exercise_sqlite_reload(manager, pid, plugin, sid):
    """Disabled reload must not rebuild a migrated store from frozen JSON."""
    from _events import batch, message

    from core.plugin.handlers import EventType, event_handler_reg
    from core.provider import LLMRequest
    from core.tag import TagSet

    selection = load_plugin_module("storage_selection")
    folder = plugin._storage.backend.path.parent
    marker = (folder / selection.MARKER).read_bytes()
    await plugin._autonomy_storage.save(await plugin._autonomy_storage.load())
    await manager.set_plugin_enabled(pid, False)
    assert not manager.get_plugin_inst(pid) and not plugin._scheduler.running
    await manager.reload(pid)
    assert not manager.get_plugin_inst(pid) and not manager.is_plugin_enabled(pid)
    await manager.set_plugin_enabled(pid, True)
    for phase in ("enable", "reload"):
        active = manager.get_plugin_inst(pid)
        assert active and active._scheduler.running
        assert active._storage.backend.path == (folder / selection.DATABASE).resolve()
        assert (folder / selection.MARKER).read_bytes() == marker
        assert (await active._storage.load())[sid][0]["owner_id"] == "bot:Test:bot"
        assert (await active.api_get_reminders(sid))["plans_enabled"]
        assert (await active.api_get_plans(sid))["status"] == "ok"
        request = LLMRequest(tool_set=active.ctx.tool_mgr.build_tool_set())
        event = batch(message(group=None, bot="bot"), adapter="Test")
        for handler in event_handler_reg.get_handlers(EventType.ON_LLM_REQUEST):
            await handler.exec_handler(event, request, TagSet())
        assert "list_reminder_plans" in request.tool_set
        assert "manage_reminder_plan" in request.tool_set
        assert "manage_reminder_plan" not in active.ctx.tool_mgr.tool_set
        if phase == "enable":
            await manager.reload(pid)
            assert not active._scheduler.running
    print(
        "Disabled reload, automatic SQLite activation, request-local tools and SQLite reload passed"
    )


async def exercise_local_tool(plugin, sid):
    """Dispatch real registered hooks and verify that the shared tool pool stays unchanged."""
    from _events import batch, message

    from core.plugin.handlers import EventType, event_handler_reg
    from core.provider import LLMRequest
    from core.tag import TagSet

    plugin.config.autonomy_enabled = True
    plugin.config.autonomy_mode = "plan_only"
    plugin.config.allowed_sessions = [sid]
    event = batch(message(group=None, bot="bot"), adapter="Test")
    request = LLMRequest(tool_set=plugin.ctx.tool_mgr.build_tool_set())
    tags = TagSet()
    for handler in event_handler_reg.get_handlers(EventType.ON_LLM_REQUEST):
        await handler.exec_handler(event, request, tags)
    tool = request.tool_set.get("schedule_self_check")
    assert tool and not event.is_stopped
    for name in ("list_reminder_plans", "manage_reminder_plan"):
        assert name in request.tool_set and name not in plugin.ctx.tool_mgr.tool_set
    assert "schedule_self_check" not in plugin.ctx.tool_mgr.tool_set
    assert "已安排" in await tool.execute(
        event, time="2099-01-01 08:00", note="offline"
    )
    (item,) = (await plugin._storage.load())[sid]
    assert item["owner_id"] == "bot:Test:bot"


if __name__ == "__main__":
    previous = Path.cwd()
    with tempfile.TemporaryDirectory(prefix="reminder-smoke-") as runtime:
        os.chdir(runtime)
        try:
            Path("data").mkdir()
            asyncio.run(exercise())
        finally:
            logging.shutdown()
            os.chdir(previous)
