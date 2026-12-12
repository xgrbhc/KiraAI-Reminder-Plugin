"""Run the plugin's self-check path with the host's real event, XML and tool types."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from _events import batch, message
from _loader import load_plugin_module
from test_autonomy_experience import SID, WHEN, bot_event
from test_self_check_creation import check_plugin as check_plugin
from test_tool_policy_audit import manager

from core.agent.agent_executor import AgentExecutionContext, AgentExecutor
from core.agent.config import AgentExecutionConfig
from core.agent.hook_context import ToolCallContext
from core.agent.im_tool_executor import IMToolExecutor
from core.plugin.handlers import EventHandler, EventType, Priority, event_handler_reg
from core.provider import LLMRequest, LLMResponse
from core.tag import BaseTag, TagSet
from core.workflow.src.im.message_delivery import MessageDeliveryService

checks = load_plugin_module("self_check")
NAME = "schedule_self_check"


class SideEffect(BaseTag):
    name = "operation"
    parent = None

    async def handle(self, value, **kwargs):
        pytest.fail("An unauthorized tag executed")


async def request_for(plugin, event):
    tags = TagSet()
    tags.register(SideEffect)
    request = LLMRequest(messages=[], tool_set=manager().build_tool_set())
    await plugin.enforce_autonomy_tool_policy(event, request)
    if not event.is_stopped:
        # Simulate tools added by the host's subagent hook after the regular filter.
        late = manager()
        late.register_tool("spawn_agent", "", {}, AsyncMock())
        request.tool_set.add(*late.tool_set.tools)
        await plugin.configure_self_check(event, request, tags)
    return request, tags


async def deliver(plugin, *, create=True, sid=SID):
    if create:
        del plugin._publish_immediate_notice
        plugin.ctx.event_bus = SimpleNamespace(publish=AsyncMock())
        plugin.config.autonomy_mode = "trusted_admin"
        event = batch(message(group=None if ":dm:" in sid else "group-1"))
        request, tags = await request_for(plugin, event)
        assert "operation" in tags and "exec" in request.tool_set
        tool = request.tool_set.get(NAME)
        assert tool.get_schema()["parameters"]["required"] == ["time", "note"]
        result = await IMToolExecutor(event).invoke_tool(
            tool, {"time": WHEN, "note": "答辩"}
        )
        assert "已安排" in result
    async with plugin._storage.modify() as data:
        (record,) = data[sid]
        record["time"] = "2001-01-01 00:00"
    publish = plugin.ctx.event_bus.publish
    publish.reset_mock()
    await plugin._fire_reminder(sid, record)
    publish.assert_awaited_once()
    event = publish.await_args.args[0]
    assert event.sid == sid and event.supported_elements == ["text"]
    assert plugin._get_principal(event).capabilities == {checks.CAPABILITY}
    return event


@pytest.mark.parametrize("sid", [SID, "QQ:dm:alice"])
def test_two_rounds_bind_the_same_bot_and_only_allow_plain_text(plugin, sid):
    async def run():
        for index in range(2):
            event = await deliver(plugin, create=not index, sid=sid)
            request, tags = await request_for(plugin, event)
            assert not event.is_stopped
            assert [tool.name for tool in request.tool_set.tools] == [NAME]
            assert tags.to_prompt() == "<text>some text</text> # 纯文本消息"
            assert not tags.to_root_prompt()
            text = (
                "<operation/><msg><operation/><text>进展如何</text><file>x</file></msg>"
            )
            await plugin.acknowledge_delivery(
                event, LLMResponse(text if not index else "")
            )
            if not index:
                (chain,) = await MessageDeliveryService.parse_xml(text, tags)
                assert [element.text for element in chain] == ["进展如何"]
                tool = request.tool_set.get(NAME)
                assert "已安排" in await tool.execute(event, time=WHEN, note="再看一次")
            else:
                assert not (await plugin._storage.load()).get(sid)
        entries = (await plugin._delivery_storage.load())[sid]
        assert len(entries) == 2 and all(e["status"] == "llm_received" for e in entries)

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["queue", "request", "tool", "terminate", "replaced"])
def test_revocation_never_promotes_a_self_check(plugin, stage):
    async def run():
        event = await deliver(plugin)
        if stage == "queue":
            plugin.config.allowed_sessions = []
        if stage == "replaced":
            plugin.ctx.adapter_mgr.get_adapter = lambda name: SimpleNamespace(
                config={"self_id": "replacement"}, info=SimpleNamespace(name=name)
            )
        request, tags = await request_for(plugin, event)
        if stage in {"queue", "replaced"}:
            assert event.is_stopped and not request.tool_set.tools
            return
        tool = request.tool_set.get(NAME)
        if stage == "terminate":
            await plugin.terminate()
            assert event.is_stopped
        if stage == "request":
            plugin.config.autonomy_mode = "observe"
        response = LLMResponse("<msg><text>test</text></msg>")
        await plugin.acknowledge_delivery(event, response)
        if stage == "request":
            assert event.is_stopped and not response.text_response
        plugin.config.allowed_sessions = []
        assert not await MessageDeliveryService.parse_xml(
            "<msg><text>test</text></msg>", tags
        )
        context = ToolCallContext("1", tool, {}, SimpleNamespace(event=event))
        await plugin.guard_autonomy_call(context)
        assert context.result is not None
        assert (await tool.execute(event, time=WHEN, note="另约")).startswith("❌")

    asyncio.run(run())


@pytest.mark.parametrize("change", ["pause", "delete", "edit", "timeout"])
def test_inflight_changes_suppress_stale_text_and_continuation(plugin, change):
    async def run():
        event = await deliver(plugin)
        request, tags = await request_for(plugin, event)
        if change == "timeout":
            async with plugin._delivery_storage.modify() as data:
                data[SID][0]["created_at"] = "2000-01-01 00:00"
        else:
            async with plugin._storage.modify() as data:
                if change == "delete":
                    data[SID].clear()
                elif change == "pause":
                    data[SID][0]["paused"] = True
                else:
                    data[SID][0]["content"] = "新的内容"
        before = await plugin._storage.load()
        output = "<msg><text>old</text></msg>"
        response = LLMResponse(output)
        await plugin.acknowledge_delivery(event, response)
        assert not await MessageDeliveryService.parse_xml(output, tags)
        assert event.is_stopped and not response.text_response
        assert (
            await request.tool_set.get(NAME).execute(event, time=WHEN, note="x")
        ).startswith("❌")
        assert await plugin._storage.load() == before
        assert (await plugin._delivery_storage.load())[SID][0][
            "status"
        ] != "llm_received"

    asyncio.run(run())


@pytest.mark.parametrize("change", ["removed", "other", "switched_session"])
def test_live_event_cannot_be_promoted_by_changes_to_its_envelope(
    plugin, reminder_main, change
):
    async def run():
        event = await deliver(plugin)
        if change == "removed":
            event.messages[0].extra = {}
        elif change == "other":
            event.messages[0].extra = bot_event(plugin, reminder_main).messages[0].extra
        else:
            event.session = batch(message(group=None)).session
        request, _ = await request_for(plugin, event)
        assert event.is_stopped and not request.tool_set.tools

    asyncio.run(run())


def test_reloading_invalidates_queued_events_and_preserves_future_checks(plugin):
    async def run():
        source = batch(message())
        original_request, _ = await request_for(plugin, source)
        event = await deliver(plugin)
        await plugin.schedule_self_check(batch(message()), time=WHEN, note="未来回看")
        upcoming = (await plugin._storage.load())[SID][-1]
        await plugin.terminate()
        assert event.is_stopped
        await plugin.initialize()
        try:
            result = await original_request.tool_set.get(NAME).execute(
                source, time=WHEN, note="stale"
            )
            assert result.startswith("❌")
            assert plugin._scheduler.get_job(upcoming["job_id"]) is not None
            late = batch(*event.messages)
            request, _ = await request_for(plugin, late)
            assert late.is_stopped and not request.tool_set.tools
        finally:
            await plugin.terminate()

    asyncio.run(run())


def test_resolves_session_metadata_and_retains_the_original_session(plugin):
    async def run():
        session = batch(message()).session
        session.internal_id = "original"
        resolve = AsyncMock(return_value=session)
        plugin.ctx.session_mgr = SimpleNamespace(resolve_session=resolve)
        event = await deliver(plugin)
        resolve.assert_awaited_once_with(SID, include_content=False)
        assert event.session.internal_id == "original"
        request, tags = await request_for(plugin, event)
        assert not await MessageDeliveryService.parse_xml(
            "<msg><text>early</text></msg>", tags
        )
        assert (
            await request.tool_set.get(NAME).execute(event, time=WHEN, note="early")
        ).startswith("❌")
        await plugin.acknowledge_delivery(event, LLMResponse(""))
        await plugin.acknowledge_delivery(
            event, LLMResponse("<msg><text>ok</text></msg>")
        )
        assert await MessageDeliveryService.parse_xml(
            "<msg><text>ok</text></msg>", tags
        )

    asyncio.run(run())


def test_bot_identity_revocation_and_missing_host_features_on_restore(
    plugin, monkeypatch
):
    async def run():
        await plugin.schedule_self_check(batch(message()), time=WHEN, note="回看")
        (item,) = (await plugin._storage.load())[SID]
        plugin._scheduler.remove_job(item["job_id"])
        with monkeypatch.context() as patch:
            patch.setattr(checks, "tag_registry", None)
            request, _ = await request_for(plugin, batch(message()))
            assert NAME not in request.tool_set
            await plugin._restore_jobs()
            assert not plugin._scheduler.get_jobs()
        plugin.ctx.adapter_mgr.get_adapter = lambda _: None
        await plugin._restore_jobs()
        assert not plugin._scheduler.get_jobs()
        assert (await plugin._storage.load())[SID] == [item]
        assert not checks.is_self_check({"job_id": "self_check_legacy"})

    asyncio.run(run())


def test_late_tool_and_replayed_or_foreign_event(plugin):
    async def run():
        event = await deliver(plugin)
        request, _ = await request_for(plugin, event)
        tool = request.tool_set.get(NAME)
        for name in ("exec", "spawn_agent", "set_reminder", NAME):
            context = ToolCallContext(
                "1", SimpleNamespace(name=name), {}, SimpleNamespace(event=event)
            )
            await plugin.guard_autonomy_call(context)
            assert context.result is not None
        assert (
            await tool.execute(batch(message()), time=WHEN, note="错配")
        ).startswith("❌")
        duplicate = batch(*event.messages)
        req, _ = await request_for(plugin, duplicate)
        assert duplicate.is_stopped and not req.tool_set.tools
        await plugin.acknowledge_delivery(event, LLMResponse(""))
        await plugin.acknowledge_delivery(event, LLMResponse(""))
        assert not (await plugin._storage.load()).get(SID)

    asyncio.run(run())


def test_real_executor_can_renew_after_receipt(plugin, monkeypatch):
    async def run():
        event = await deliver(plugin)
        request, _ = await request_for(plugin, event)
        handlers = {
            kind: [EventHandler(kind, Priority.HIGH, callback)]
            for kind, callback in (
                (EventType.ON_LLM_RESPONSE, plugin.acknowledge_delivery),
                (EventType.ON_TOOL_CALL, plugin.guard_autonomy_call),
            )
        }
        monkeypatch.setattr(
            event_handler_reg,
            "get_handlers",
            lambda event_type: handlers.get(event_type, []),
        )

        async def chat(req):
            assert [tool.name for tool in req.tool_set.tools] == [NAME]
            response = LLMResponse("")
            response.tool_calls = [
                {
                    "id": "offline",
                    "function": {
                        "name": NAME,
                        "arguments": json.dumps({"time": WHEN, "note": "复盘"}),
                    },
                }
            ]
            return response

        model = SimpleNamespace(
            model=SimpleNamespace(
                provider_name="test", model_id="test", model_name="test"
            ),
            chat=chat,
        )
        executor = AgentExecutor(
            [model],
            context=AgentExecutionContext(event=event),
            request=request,
            config=AgentExecutionConfig(max_steps=1),
        )
        steps = [step async for step in executor.run()]
        assert "已安排" in steps[0].llm_response.tool_results[0]["content"]
        (item,) = (await plugin._storage.load())[SID]
        assert item["content"] == "复盘" and checks.is_self_check(item)

    asyncio.run(run())


def test_existing_autonomy_and_ordinary_requests_keep_their_own_tools(
    plugin, reminder_main, monkeypatch
):
    async def run():
        plugin.config.autonomy_mode = "trusted_admin"
        event = bot_event(plugin, reminder_main)
        request = LLMRequest(tool_set=manager().build_tool_set())
        await plugin.enforce_autonomy_tool_policy(event, request)
        await plugin.configure_self_check(event, request, TagSet())
        assert "exec" in request.tool_set and NAME not in request.tool_set
        monkeypatch.setattr(checks, "tag_registry", TagSet())
        checks.tag_registry.register(SideEffect)
        ordinary, _ = await request_for(plugin, batch(message()))
        assert NAME not in ordinary.tool_set and "exec" in ordinary.tool_set
        assert (
            await plugin.schedule_self_check(batch(message()), time=WHEN, note="x")
        ).startswith("❌")

    asyncio.run(run())
