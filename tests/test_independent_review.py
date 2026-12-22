"""Regression checks for the independent review of 232ce1a."""

import asyncio
import datetime as dt
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from core.agent.hook_context import ToolCallContext
from core.plugin.handlers import EventHandler, EventType, Priority

from _events import batch, message
from test_reliability import FUTURE, PAST, SID, new_followup, plugin, quick
from test_tool_policy_audit import manager


def task(**changes):
    return dict({"job_id": "job", "content": "before", "time": PAST,
                 "owner_type": "user", "owner_id": "alice"}, **changes)


async def queued(plugin, record):
    plugin.ctx.adapter_mgr = SimpleNamespace(get_adapter=lambda _: SimpleNamespace(
        info=SimpleNamespace(name="QQ"), config={"self_id": "bot"}, supported_elements=[],
    ))
    plugin.ctx.event_bus = SimpleNamespace(publish=AsyncMock())
    del plugin._publish_immediate_notice
    await plugin._storage.save({SID: [record]})
    await plugin._fire_reminder(SID, record)
    event = plugin.ctx.event_bus.publish.await_args.args[0]
    return batch(event.message)


@pytest.mark.parametrize("stage", ["queue", "tool", "omitted", "allowed"])
def test_action_permission_at_dispatch_boundaries(plugin, reminder_main, stage):
    async def run():
        plugin.config.action_policy = "admin_only"
        plugin.config.admin_users = [] if stage == "omitted" else ["QQ:author"]
        event = await queued(plugin, task(action="test action", action_author={
            "type": "user", "adapter": "QQ", "id": "author",
        }))
        req = reminder_main.LLMRequest(tool_set=manager().build_tool_set())
        if stage == "queue":
            plugin.config.admin_users = []
        await plugin.enforce_autonomy_tool_policy(event, req)
        if stage == "queue":
            assert event.is_stopped and not req.tool_set.tools
            return
        assert not event.is_stopped
        await plugin.acknowledge_delivery(event, reminder_main.LLMResponse("ok"))
        assert not (await plugin._storage.load())[SID]
        if stage == "tool":
            plugin.config.admin_users = []
        ctx = ToolCallContext("call", req.tool_set.get("poke"), {}, agent_context=SimpleNamespace(event=event))
        await plugin.guard_autonomy_call(ctx)
        assert (ctx.result is not None) == (stage == "tool")
    asyncio.run(run())


def test_malformed_nonce_is_rejected_through_host_dispatch(plugin, reminder_main):
    async def run():
        event = batch(message(group=None, is_notice=True, extra={
            "reminder_plugin": {"nonce": "无效", "origin": "reminder_fire", "principal_kind": "user"},
        }))
        req = reminder_main.LLMRequest(tool_set=manager().build_tool_set())
        handler = EventHandler(EventType.ON_LLM_REQUEST, Priority.HIGH, plugin.enforce_autonomy_tool_policy)
        await handler.exec_handler(event, req)
        assert event.is_stopped and not req.tool_set.tools
    asyncio.run(run())


@pytest.mark.parametrize("stage", ["queue", "response"])
def test_timeout_does_not_depend_on_another_user_request(plugin, reminder_main, stage):
    async def run():
        event = await queued(plugin, task())
        async with plugin._delivery_storage.modify() as data:
            data[SID][0]["created_at"] = PAST
        if stage == "queue":
            await plugin.enforce_autonomy_tool_policy(event, reminder_main.LLMRequest())
            assert event.is_stopped
        else:
            await plugin.acknowledge_delivery(event, reminder_main.LLMResponse("late"))
        assert (await plugin._delivery_storage.load())[SID][0]["status"] == "unconfirmed"
        assert (await plugin._storage.load())[SID] == [task()]
    asyncio.run(run())


@pytest.mark.parametrize("cause", ["deleted", "received", "unknown"])
def test_legacy_followup_recovery_uses_surviving_evidence(plugin, cause):
    async def run():
        _, _, _, record = await new_followup(plugin)
        async with plugin._autonomy_storage.modify() as state:
            intent = state["sessions"][SID]["intents"][0]
            intent.pop("managed_followup_id")
            intent["next_check_at"] = PAST
        if cause == "received":
            receipt = await plugin._delivery.begin(SID, record)
            await plugin._delivery.mark(SID, receipt, "llm_received")
        elif cause == "unknown":
            await plugin._storage.save({SID: []})
        await plugin.initialize()
        try:
            if cause == "deleted":
                result = await plugin.api_action_reminders("delete", {"session_id": SID, "job_id": record["job_id"]})
                assert result["status"] == "ok"
            await plugin._autonomy_coordinator().followup_due_job()
            assert plugin._publish_immediate_notice.await_count == int(cause == "unknown")
        finally:
            await plugin.terminate()
    asyncio.run(run())


def test_suspended_followup_is_not_an_overdue_delivery(plugin):
    async def run():
        coordinator, _, intent_id, _ = await new_followup(plugin)
        await coordinator.update_intent(SID, intent_id, status="paused")
        async with plugin._storage.modify() as state:
            state[SID][0]["time"] = PAST
        await plugin._delivery.reconcile(startup=True)
        assert not (await plugin._delivery_storage.load()).get(SID)
    asyncio.run(run())


@pytest.mark.parametrize("command", ["rm", "pause", "resume"])
def test_quick_mutation_revalidates_inside_write_lock(plugin, monkeypatch, command):
    async def run():
        plugin.ctx.send_message_chain = AsyncMock()
        original = task(time=FUTURE, paused=command == "resume")
        changed = dict(original, content="new value")
        await plugin._storage.save({SID: [original]})
        await quick(plugin, "/r")
        load = plugin._storage.load

        async def read_then_edit():
            snapshot = await load()
            await plugin._storage.save({SID: [changed]})
            return snapshot

        monkeypatch.setattr(plugin._storage, "load", read_then_edit)
        await quick(plugin, "/r " + command + " 1")
        assert (await load())[SID] == [changed]
    asyncio.run(run())


def test_overlapping_lists_cannot_restore_an_old_number(plugin):
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def send(**kwargs):
            if not entered.is_set():
                entered.set()
                await release.wait()

        plugin.ctx.send_message_chain = AsyncMock(side_effect=send)
        first, second = task(time=FUTURE), task(job_id="second", time=FUTURE)
        await plugin._storage.save({SID: [first, second]})
        earlier = asyncio.create_task(quick(plugin, "/r"))
        await asyncio.wait_for(entered.wait(), timeout=2)
        await plugin._storage.save({SID: [second, first]})
        await quick(plugin, "/r")
        release.set()
        await earlier
        await quick(plugin, "/r rm 1")
        assert first in (await plugin._storage.load())[SID]
    asyncio.run(run())


def test_frozen_clock_creates_distinct_jobs(plugin, monkeypatch):
    async def run():
        module = sys.modules[type(plugin._reminder_service()).__module__]
        monkeypatch.setattr(module, "get_local_now", lambda: dt.datetime(2026, 1, 1))
        for name in ("alice", "bob"):
            result = await plugin.set_reminder(batch(message(user=name, group="g")), name, FUTURE)
            assert "已添加" in result
        records = (await plugin._storage.load())["QQ:gm:g"]
        assert len({r["job_id"] for r in records}) == 2
        assert len(plugin._scheduler.get_jobs()) == 2
    plugin.config.group_create_policy = "all"
    asyncio.run(run())


def test_duplicate_job_ids_cannot_delete_another_owners_data(plugin):
    async def run():
        records = [task(), task(owner_id="bob", important=True)]
        original = json.dumps({"QQ:gm:g": records}).encode()
        plugin._storage.path.write_bytes(original)
        await plugin.delete_reminder(batch(message(group="g")), "job")
        assert plugin._storage.path.read_bytes() == original
    asyncio.run(run())


@pytest.mark.parametrize("revoked", [False, True])
def test_real_agent_checks_action_after_first_model_receipt(plugin, reminder_main, monkeypatch, revoked):
    from core.agent.agent_executor import AgentExecutionContext, AgentExecutor
    from core.agent.config import AgentExecutionConfig
    from core.plugin.handlers import event_handler_reg

    async def run():
        plugin.config.action_policy = "all"
        event = await queued(plugin, task(action="offline test"))
        request = reminder_main.LLMRequest(messages=[], tool_set=manager().build_tool_set())
        await plugin.enforce_autonomy_tool_policy(event, request)
        assert not event.is_stopped
        handlers = {
            event_type: [EventHandler(event_type, Priority.HIGH, callback)]
            for event_type, callback in (
                (EventType.ON_LLM_RESPONSE, plugin.acknowledge_delivery),
                (EventType.ON_TOOL_CALL, plugin.guard_autonomy_call),
            )
        }
        monkeypatch.setattr(event_handler_reg, "get_handlers", lambda event_type: handlers.get(event_type, []))

        async def chat(_request):
            if revoked:
                plugin.config.action_policy = "admin_only"
            response = reminder_main.LLMResponse("")
            response.tool_calls = [{"id": "offline", "function": {"name": "poke", "arguments": "{}"}}]
            return response

        model = SimpleNamespace(
            model=SimpleNamespace(provider_name="test", model_id="test", model_name="test"), chat=chat,
        )
        executor = AgentExecutor([model], context=AgentExecutionContext(event=event), request=request,
                                 config=AgentExecutionConfig(max_steps=1))
        steps = [step async for step in executor.run()]
        assert (await plugin._delivery_storage.load())[SID][0]["status"] == "llm_received"
        output = steps[0].llm_response.tool_results[0]["content"]
        if revoked:
            assert "当前权限不允许" in output
        else:
            assert output == "audit tool executed"
    asyncio.run(run())


@pytest.mark.parametrize("change", [{"content": "  "}, {"content": []}, {"category": 9}, {"action": {}}])
def test_invalid_tool_fields_never_reach_storage(plugin, change):
    async def run():
        event = batch(message(group=None))
        plugin.config.action_policy = "all"
        original = task(time=FUTURE)
        await plugin._storage.save({SID: [original]})
        await plugin.edit_reminder(event, "job", **change)
        assert (await plugin._storage.load())[SID] == [original]
        await plugin.set_reminder(event, **{"content": "task", "time": FUTURE, **change})
        assert (await plugin._storage.load())[SID] == [original]
    asyncio.run(run())


@pytest.mark.parametrize("keep_json", [False, True])
def test_legacy_link_requires_matching_intent_and_preserves_backup(plugin, keep_json):
    async def run():
        _, _, _, record = await new_followup(plugin)
        async with plugin._autonomy_storage.modify() as state:
            intents = state["sessions"][SID]["intents"]
            intents[0].pop("managed_followup_id")
            intents.append(dict(intents[0], id="unrelated"))
        path = plugin._autonomy_storage.path
        original = path.read_bytes()
        if keep_json:
            path.with_name("json-only").touch()
        for _ in range(2):
            await plugin.initialize()
            try:
                linked, unrelated = (await plugin._autonomy_storage.load())["sessions"][SID]["intents"]
                assert linked["managed_followup_id"] == record["job_id"]
                assert "managed_followup_id" not in unrelated
            finally:
                await plugin.terminate()
        if keep_json:
            backup = path.with_name("autonomous_state.pre-managed-followups.backup.json")
        else:
            backup, = path.parent.glob("migration-backups/auto-*/autonomous_state.json")
        assert backup.read_bytes() == original
    asyncio.run(run())


def test_reconciliation_matches_any_snapshot_of_same_job(plugin):
    async def run():
        old, current = task(), task(content="updated")
        await plugin._storage.save({SID: [current, task(job_id="another")]})
        for record in [current, old]:
            identifier = await plugin._delivery.begin(SID, record)
            await plugin._delivery.mark(SID, identifier, "unconfirmed")
        await plugin._delivery.reconcile(session_id=SID)
        snapshot = plugin._delivery_storage.path.read_bytes()
        await plugin._delivery.reconcile(session_id=SID)
        assert plugin._delivery_storage.path.read_bytes() == snapshot
        entries = (await plugin._delivery_storage.load())[SID]
        assert [item["job_id"] for item in entries] == ["job", "job", "another"]
    asyncio.run(run())


def test_v35_message_metadata_without_legacy_property(plugin, reminder_main):
    from core.adapter import IMCapability, MessageFormatMetadata

    async def run():
        metadata = AsyncMock(return_value=MessageFormatMetadata(["text"]))
        im = SimpleNamespace(get_message_metadata=metadata)
        adapter = SimpleNamespace(info=SimpleNamespace(name="QQ"), config={"self_id": "bot"},
                                  get_capability=lambda kind: im if kind is IMCapability else None)
        plugin.ctx.adapter_mgr = SimpleNamespace(get_adapter=lambda _: adapter)
        plugin.ctx.event_bus = SimpleNamespace(publish=AsyncMock())
        del plugin._publish_immediate_notice
        await plugin._publish_immediate_notice(SID, reminder_main.MessageChain([reminder_main.Text("check")]))
        event = plugin.ctx.event_bus.publish.await_args.args[0]
        assert event.supported_elements == ["text"]
        metadata.assert_awaited_once()
    asyncio.run(run())


def test_resume_reports_remaining_intent_suspension(plugin):
    async def run():
        coordinator, _, intent_id, record = await new_followup(plugin)
        payload = {"session_id": SID, "job_id": record["job_id"]}
        await plugin.api_action_reminders("pause", payload)
        await coordinator.update_intent(SID, intent_id, status="paused")
        for _ in range(2):
            result = await plugin.api_action_reminders("resume", payload)
            assert result["status"] == "ok" and "仍受意图状态限制" in result["msg"]
            assert plugin._scheduler.get_job(record["job_id"]) is None
        await coordinator.update_intent(SID, intent_id, status="active")
        assert plugin._scheduler.get_job(record["job_id"]) is not None
    asyncio.run(run())


def test_midnight_boundary_keeps_server_wall_clock_contract(plugin, monkeypatch):
    from zoneinfo import ZoneInfo

    async def run():
        instant = dt.datetime(2026, 12, 31, 16, 5, tzinfo=dt.timezone.utc)
        plugin.ctx.get_timezone = lambda: ZoneInfo("UTC")
        local = instant.astimezone(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
        assert instant.astimezone(plugin.ctx.get_timezone()).date() < local.date()
        module = sys.modules[type(plugin._reminder_service()).__module__]
        monkeypatch.setattr(module, "get_local_now", lambda: local)
        scheduler = sys.modules[type(plugin._scheduler_service()).__module__]
        monkeypatch.setattr(scheduler, "get_local_now", lambda: local)
        event = batch(message(group=None))
        assert "过去" in await plugin.set_reminder(event, "expired", "2026-12-31 23:59")
        assert "已添加" in await plugin.set_reminder(event, "next", "2027-01-01 00:06")
        assert [r["time"] for r in (await plugin._storage.load())[SID]] == ["2027-01-01 00:06"]
        assert len(plugin._scheduler.get_jobs()) == 1
    asyncio.run(run())
