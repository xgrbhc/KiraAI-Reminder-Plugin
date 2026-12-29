"""Offline action dispatch with real plugin receipts and a stub host tool."""

import asyncio
import datetime as dt
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from _events import LATER, batch, message, publish_due_job
from _loader import load_plugin_module

from core.agent.config import ToolExecutionConfig
from core.agent.func_tool_manager import FuncToolManager
from core.agent.hook_context import ToolCallContext
from core.agent.im_tool_executor import IMToolExecutor
from core.provider import LLMRequest, LLMResponse

delivery = load_plugin_module("delivery")


async def prepare(plugin, monkeypatch, repeat="daily"):
    user = batch(message())
    plugin.config.action_policy = "all"
    result = await plugin.set_reminder(
        user, "test", LATER, repeat=repeat, action="private payload"
    )
    assert "已添加" in result
    (item,) = (await plugin._storage.load())[user.sid]
    notice = await publish_due_job(plugin, monkeypatch, user.sid, item["job_id"])
    event = batch(notice.message)
    principal = plugin._get_principal(event)
    assert principal.action_included and principal.trusted
    return user, event, principal.delivery_id, item["job_id"]


async def guard(plugin, event):
    tool = SimpleNamespace(name="session_send")
    ctx = ToolCallContext("test", tool, {}, agent_context=SimpleNamespace(event=event))
    await plugin.guard_autonomy_call(ctx)
    return ctx.result


def test_multiple_tools_one_receipt_no_ledger_reread_or_replay(running, monkeypatch):
    async def run():
        async with running() as plugin:
            user, event, did, _ = await prepare(plugin, monkeypatch, "none")
            sent = []

            async def stub(current, **kwargs):
                sent.append(current is event)
                return "offline"

            manager = FuncToolManager()
            manager.register_tool("session_send", "offline", {}, stub)
            request = LLMRequest(tool_set=manager.build_tool_set())
            await plugin.enforce_autonomy_tool_policy(event, request)
            assert not event.is_stopped
            assert await guard(plugin, event)
            duplicate = batch(*event.messages)
            await plugin.enforce_autonomy_tool_policy(duplicate, LLMRequest())
            assert duplicate.is_stopped
            # A post-commit housekeeping failure cannot undo a persisted receipt.
            with monkeypatch.context() as patch:
                prune = AsyncMock(side_effect=sqlite3.OperationalError("busy"))
                patch.setattr(plugin._delivery, "_prune_closed", prune)
                await plugin.acknowledge_delivery(event, LLMResponse("ok"))
                prune.assert_awaited_once_with(user.sid)
            entry = await plugin._delivery.find_entry(user.sid, did)
            assert entry["status"] == "llm_received"
            assert not (await plugin._storage.load()).get(user.sid)
            assert await guard(plugin, event) is None

            async def hook(ctx):
                ctx.agent_context = SimpleNamespace(event=event)
                await plugin.guard_autonomy_call(ctx)

            with monkeypatch.context() as patch:
                forbidden = AsyncMock(
                    side_effect=AssertionError("no additional database access")
                )
                patch.setattr(plugin._delivery, "find_entry", forbidden)
                patch.setattr(plugin._delivery, "mark", forbidden)
                patch.setattr(
                    plugin._storage.backend,
                    "_snapshot",
                    Mock(side_effect=AssertionError()),
                )
                for i in range(2):
                    response = LLMResponse(
                        "",
                        tool_calls=[
                            {
                                "id": str(i),
                                "type": "function",
                                "function": {"name": "session_send", "arguments": "{}"},
                            }
                        ],
                    )
                    await plugin.acknowledge_delivery(event, response)
                    await IMToolExecutor(event).execute_tools(
                        response,
                        tool_set=request.tool_set,
                        config=ToolExecutionConfig(),
                        on_tool_call=hook,
                    )
                assert sent == [True, True]
                assert await guard(plugin, batch(*event.messages))
                plugin.config.action_policy = "admin_only"
                plugin.config.admin_users = []
                assert await guard(plugin, event)
                forbidden.assert_not_awaited()
            await plugin.finish_action_turn(event, None)
            assert not plugin._actions().events and not plugin._actions().deliveries
            plugin.config.action_policy = "all"
            assert await guard(plugin, event)

    asyncio.run(run())


def test_parallel_turns_are_scoped_to_each_job_and_unload(running, monkeypatch):
    async def run():
        async with running() as plugin:
            user, first, _, job = await prepare(plugin, monkeypatch)
            await plugin.set_reminder(
                user, "second", LATER, repeat="daily", action="other"
            )
            records = (await plugin._storage.load())[user.sid]
            other = next(r for r in records if r["job_id"] != job)
            plugin.ctx.event_bus.publish.reset_mock()
            with monkeypatch.context() as patch:
                patch.setattr(
                    load_plugin_module("scheduler"),
                    "get_local_now",
                    lambda: dt.datetime(2099, 6, 9),
                )
                await plugin._fire_reminder(user.sid, other)
            second = batch(plugin.ctx.event_bus.publish.await_args.args[0].message)
            await asyncio.gather(
                *(
                    plugin.enforce_autonomy_tool_policy(ev, LLMRequest())
                    for ev in (first, second)
                )
            )
            await asyncio.gather(
                *(
                    plugin.acknowledge_delivery(ev, LLMResponse("ok"))
                    for ev in (first, second)
                )
            )
            assert await guard(plugin, first) is None
            assert await guard(plugin, second) is None
            await plugin.pause_reminder(user, job)
            assert await guard(plugin, first)
            assert await guard(plugin, second) is None
        assert second.is_stopped
        assert not plugin._actions().events
        async with running() as reloaded:
            assert await guard(reloaded, second)

    asyncio.run(run())


def test_slow_model_keeps_its_active_delivery(running, monkeypatch):
    async def run():
        async with running() as plugin:
            user, event, did, _ = await prepare(plugin, monkeypatch)
            await plugin.enforce_autonomy_tool_policy(event, LLMRequest())
            later = delivery._now() + dt.timedelta(minutes=8)
            monkeypatch.setattr(delivery, "_now", lambda: later)
            await plugin._delivery.reconcile()
            entry = await plugin._delivery.find_entry(user.sid, did)
            assert entry["status"] == "awaiting_llm"
            assert not await plugin._delivery.begin(user.sid, entry["reminder"])
            await plugin.acknowledge_delivery(event, LLMResponse("ok"))
            assert await guard(plugin, event) is None

    asyncio.run(run())


def test_failed_receipt_denies_tools_without_replaying_or_leaking_payload(
    running, monkeypatch
):
    async def run():
        async with running() as plugin:
            user, event, did, _ = await prepare(plugin, monkeypatch)
            await plugin.enforce_autonomy_tool_policy(event, LLMRequest())
            warnings = []
            actions = load_plugin_module("action_turns")
            monkeypatch.setattr(
                actions.logger,
                "warning",
                lambda fmt, *args: warnings.append(fmt % args),
            )
            fail = AsyncMock(side_effect=sqlite3.OperationalError("private payload"))
            monkeypatch.setattr(plugin._delivery, "mark", fail)
            await plugin.acknowledge_delivery(event, LLMResponse("ok"))
            await plugin.acknowledge_delivery(event, LLMResponse("ok"))
            assert await guard(plugin, event)
            fail.assert_awaited_once()
            logs = " ".join(warnings)
            assert did in logs and "receipt_error" in logs
            assert "private payload" not in logs and user.sid not in logs

    asyncio.run(run())
