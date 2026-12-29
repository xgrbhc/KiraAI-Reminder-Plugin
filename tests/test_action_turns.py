"""Offline action dispatch with real plugin receipts and a stub host tool."""

import asyncio
import datetime as dt
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from _events import batch, message
from _loader import load_plugin_module
from test_sqlite_integration import LATER, publish_due_job
from test_sqlite_integration import sqlite_runtime as sqlite_runtime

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


@pytest.mark.parametrize("repeat", ["daily", "none"])
def test_multiple_tools_one_receipt_no_ledger_reread_or_replay(
    running, monkeypatch, repeat
):
    async def run():
        async with running(create=True) as plugin:
            user, event, did, _ = await prepare(plugin, monkeypatch, repeat)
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
            await plugin.acknowledge_delivery(event, LLMResponse("ok"))
            entry = await plugin._delivery.find_entry(user.sid, did)
            assert entry["status"] == "llm_received"
            assert bool((await plugin._storage.load())[user.sid]) == (repeat == "daily")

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


@pytest.mark.parametrize(
    "case",
    [
        "pause",
        "delete",
        "edit",
        "mixed",
        "provider",
        "change_sid",
        "change_id",
        "finish",
    ],
)
def test_invalidation_does_not_transfer_authority(running, monkeypatch, case):
    async def run():
        async with running(create=True) as plugin:
            user, event, _, job = await prepare(plugin, monkeypatch)
            await plugin.enforce_autonomy_tool_policy(event, LLMRequest())
            await plugin.acknowledge_delivery(event, LLMResponse("ok"))
            assert await guard(plugin, event) is None
            if case == "pause":
                await plugin.pause_reminder(user, job)
            elif case == "delete":
                await plugin.delete_reminder(user, job)
            elif case == "edit":
                await plugin.edit_reminder(user, job, action="replacement")
            elif case == "mixed":
                event.messages.append(message("bob"))
            elif case == "provider":
                await plugin.observe_provider_failure(
                    event, SimpleNamespace(source="provider", stage="agent_loop")
                )
            elif case == "change_sid":
                event.session = batch(message(group="other")).session
            elif case == "change_id":
                namespace = load_plugin_module("identity").ENVELOPE_NAMESPACE
                event.messages[0].extra[namespace]["delivery_id"] = "a" * 32
            elif case == "finish":
                await plugin.finish_action_turn(event, None)
            assert await guard(plugin, event)
        assert not plugin._actions().events

    asyncio.run(run())


@pytest.mark.parametrize(
    "stage",
    ["transient", "missing", "read", "write", "failed", "unconfirmed", "resolved"],
)
def test_denial_diagnostics_and_limited_read_retry(running, monkeypatch, stage):
    async def run():
        async with running(create=True) as plugin:
            user, event, did, _ = await prepare(plugin, monkeypatch)
            actions = load_plugin_module("action_turns")
            warnings = []
            monkeypatch.setattr(
                actions.logger,
                "warning",
                lambda fmt, *args: warnings.append(fmt % args),
            )
            tracker = plugin._delivery
            entry = await tracker.find_entry(user.sid, did)
            if stage == "write":
                await plugin.enforce_autonomy_tool_policy(event, LLMRequest())
                fail = AsyncMock(
                    side_effect=sqlite3.OperationalError("private payload")
                )
                monkeypatch.setattr(tracker, "mark", fail)
                await plugin.acknowledge_delivery(event, LLMResponse("ok"))
                await plugin.acknowledge_delivery(event, LLMResponse("ok"))
                assert await guard(plugin, event)
                fail.assert_awaited_once()
                reason = "receipt_error"
            else:
                error = delivery.ReminderStorageError("private payload")
                effects = {
                    "transient": [sqlite3.OperationalError("busy"), entry],
                    "read": [error, error],
                    "missing": [None],
                }
                read = AsyncMock(
                    side_effect=effects.get(stage, [dict(entry, status=stage)])
                )
                monkeypatch.setattr(tracker, "find_entry", read)
                await plugin.enforce_autonomy_tool_policy(event, LLMRequest())
                assert event.is_stopped == (stage != "transient")
                assert read.await_count == (2 if stage in ("read", "transient") else 1)
                if stage == "transient":
                    await plugin.acknowledge_delivery(event, LLMResponse("ok"))
                    assert await guard(plugin, event) is None
                reason = {
                    "transient": "delivery_read_error",
                    "read": "delivery_read_error",
                    "missing": "delivery_not_found",
                }.get(stage, "delivery_not_pending")
            logs = " ".join(warnings)
            assert did in logs and reason in logs
            assert "private payload" not in logs and user.sid not in logs

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["queued", "working", "abandoned"])
def test_queue_timeout_and_live_model_turn_are_distinct(running, monkeypatch, stage):
    async def run():
        async with running(create=True) as plugin:
            user, event, did, _ = await prepare(plugin, monkeypatch)
            tracker = plugin._delivery
            if stage != "queued":
                await plugin.enforce_autonomy_tool_policy(event, LLMRequest())
            if stage == "abandoned":
                await plugin.finish_action_turn(event, None)
            later = delivery._now() + dt.timedelta(minutes=8)
            monkeypatch.setattr(delivery, "_now", lambda: later)
            if stage == "queued":
                await plugin.enforce_autonomy_tool_policy(event, LLMRequest())
                assert event.is_stopped
            await tracker.reconcile()
            if stage == "working":
                first = await tracker.find_entry(user.sid, did)
                assert first["status"] == "awaiting_llm"
                assert not await tracker.begin(user.sid, first["reminder"])
                await plugin.acknowledge_delivery(event, LLMResponse("ok"))
                assert await guard(plugin, event) is None
            entry = await tracker.find_entry(user.sid, did)
            assert entry["status"] == (
                "llm_received" if stage == "working" else "unconfirmed"
            )

    asyncio.run(run())


def test_parallel_turns_are_scoped_to_each_job_and_unload(running, monkeypatch):
    async def run():
        async with running(create=True) as plugin:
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


def test_task_cancelled_while_waiting_for_model_cannot_be_acknowledged(
    running, monkeypatch
):
    async def run():
        async with running(create=True) as plugin:
            user, event, did, job = await prepare(plugin, monkeypatch)
            await plugin.enforce_autonomy_tool_policy(event, LLMRequest())
            await plugin.pause_reminder(user, job)
            await plugin.acknowledge_delivery(event, LLMResponse("ok"))
            assert await guard(plugin, event)
            entry = await plugin._delivery.find_entry(user.sid, did)
            assert entry["status"] != "llm_received"

    asyncio.run(run())
