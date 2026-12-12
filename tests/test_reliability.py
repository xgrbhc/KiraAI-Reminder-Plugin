"""Reproduce scheduler races, revoked authorization and interrupted changes offline."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from core.agent.hook_context import ToolCallContext
from core.chat.message_utils import KiraMessageEvent

from _events import batch, message
from test_tool_policy_audit import manager

SID = "QQ:dm:alice"
FUTURE = "2099-01-01 10:00"
PAST = "2000-01-01 10:00"


@pytest.fixture
def plugin(reminder_main, tmp_path):
    instance = reminder_main.ReminderPlugin(
        SimpleNamespace(get_plugin_data_dir=lambda: tmp_path),
        {"autonomy_enabled": True, "allowed_sessions": [SID], "autonomy_mode": "plan_only"},
    )
    instance._scheduler = AsyncIOScheduler()
    instance._publish_immediate_notice = AsyncMock()
    return instance


async def new_followup(plugin):
    coordinator = plugin._autonomy_coordinator()
    intent_id = (await coordinator.create_intent(SID, "plan")).split("id: ")[-1]
    principal = plugin._get_principal(batch(message(group=None)))
    result = await coordinator.schedule_intent_followup(SID, principal, intent_id, FUTURE)
    assert result.startswith("已安排")
    return coordinator, principal, intent_id, (await plugin._storage.load())[SID][0]


@pytest.mark.parametrize("change", ["off", "observe", "disabled", "unlisted", "session", "paused", "closed", "missing"])
def test_revocation_stops_restore_fire_request_and_tool(plugin, reminder_main, change):
    async def run():
        _, _, intent_id, record = await new_followup(plugin)
        plugin._scheduler.remove_job(record["job_id"])
        if change in ("off", "observe"):
            plugin.config.autonomy_mode = change
        elif change == "disabled":
            plugin.config.autonomy_enabled = False
        elif change == "unlisted":
            plugin.config.allowed_sessions = []
        else:
            async with plugin._autonomy_storage.modify() as state:
                session = state["sessions"][SID]
                if change == "session":
                    session["enabled"] = False
                elif change == "missing":
                    session["intents"].clear()
                else:
                    session["intents"][0]["status"] = change

        await plugin._restore_jobs()
        assert not plugin._scheduler.get_jobs()
        record["time"] = PAST
        await plugin._storage.save({SID: [record]})
        await plugin._fire_reminder(SID, record)
        plugin._publish_immediate_notice.assert_not_awaited()
        assert await plugin._delivery_storage.load() == {}

        extra = plugin._identity.build_envelope(
            origin=reminder_main.EventOrigin.AUTONOMY_FOLLOWUP_DUE,
            principal_kind=reminder_main.PrincipalKind.BOT,
            principal_id="bot:QQ:bot-1", intent_id=intent_id, capabilities={"reminder.create"},
        )
        event = batch(message(group=None, extra=extra, is_notice=True))
        req = reminder_main.LLMRequest(tool_set=manager().build_tool_set())
        tool = req.tool_set.get("schedule_intent_followup")
        await plugin.enforce_autonomy_tool_policy(event, req)
        assert event.is_stopped and not req.tool_set.tools
        ctx = ToolCallContext("call", tool, {}, agent_context=SimpleNamespace(event=event))
        await plugin.guard_autonomy_call(ctx)
        assert ctx.result is not None
    asyncio.run(run())


def test_pause_resume_close_and_keep_followup(plugin):
    async def run():
        coordinator, principal, intent_id, record = await new_followup(plugin)
        job = record["job_id"]
        assert plugin._scheduler.get_job(job)
        await coordinator.update_intent(SID, intent_id, status="paused")
        assert not plugin._scheduler.get_job(job)
        assert "❌" in await coordinator.schedule_intent_followup(SID, principal, intent_id, FUTURE)
        await coordinator.update_intent(SID, intent_id, status="active")
        assert plugin._scheduler.get_job(job)
        await coordinator.close_intent(SID, intent_id, cancel_followup=False)
        assert not plugin._scheduler.get_job(job)
        assert (await plugin._storage.load())[SID][0]["job_id"] == job
    asyncio.run(run())


@pytest.mark.parametrize("operation", ["replace", "close", "pause"])
@pytest.mark.parametrize("crash", [False, True])
def test_second_file_failure_reverts_pair(plugin, reminder_main, tmp_path, monkeypatch, operation, crash):
    async def run():
        coordinator, principal, intent_id, record = await new_followup(plugin)
        old = await plugin._autonomy_storage.load()

        def interrupt(_state):
            if crash:
                raise SystemExit("simulated process interruption")
            raise OSError("state write failed")

        with monkeypatch.context() as patch:
            patch.setattr(plugin._autonomy_storage, "_unsafe_save", interrupt)
            if operation == "replace":
                action = coordinator.schedule_intent_followup(SID, principal, intent_id, FUTURE)
            elif operation == "close":
                action = coordinator.close_intent(SID, intent_id)
            else:
                action = coordinator.update_intent(SID, intent_id, status="paused")
            if crash:
                with pytest.raises(SystemExit):
                    await action
                assert (tmp_path / "followup_pending.json").exists()
            elif operation == "replace":
                assert "失败" in await action
            else:
                with pytest.raises(OSError):
                    await action
        if crash:
            await reminder_main.recover_followup_commit(plugin._autonomy_storage, plugin._storage)
        assert not (tmp_path / "followup_pending.json").exists()
        assert await plugin._autonomy_storage.load() == old
        assert await plugin._storage.load() == {SID: [record]}
        assert [job.id for job in plugin._scheduler.get_jobs()] == [record["job_id"]]
    asyncio.run(run())


@pytest.mark.parametrize("filename,bad", [
    ("reminders.json", {"task": {"field": "retain"}}),
    ("reminders.json", ["not an object"]),
    ("delivery_state.json", {}),
    ("delivery_state.json", [None]),
    ("delivery_state.json", [{"reminder": []}]),
])
def test_corrupt_session_is_never_rewritten(plugin, reminder_main, tmp_path, filename, bad):
    async def run():
        path = tmp_path / filename
        original = json.dumps({SID: bad}).encode()
        path.write_bytes(original)
        with pytest.raises(reminder_main.ReminderStorageError, match=SID):
            await plugin._restore_jobs()
        with pytest.raises(reminder_main.ReminderStorageError, match=SID):
            await plugin.initialize()
        assert path.read_bytes() == original
    asyncio.run(run())


def test_stale_jobs_and_retry_cannot_publish_rescheduled_task(plugin, monkeypatch):
    async def run():
        event = batch(message(group=None))
        original = {"job_id": "test", "time": PAST, "content": "original", "repeat": "daily",
                    "owner_type": "user", "owner_id": "alice"}
        await plugin._storage.save({SID: [original]})
        await plugin.edit_reminder(event, "test", time=FUTURE)
        await plugin._fire_reminder(SID, original)
        await plugin._fire_reminder(SID, (await plugin._storage.load())[SID][0])
        await plugin.edit_reminder(event, "test", time=PAST)
        await plugin._fire_reminder(SID, original)
        plugin._publish_immediate_notice.assert_not_awaited()
        assert await plugin._delivery_storage.load() == {}

        async def pause(_seconds):
            await plugin.pause_reminder(event, "test")
        monkeypatch.setattr(asyncio, "sleep", pause)
        plugin._publish_immediate_notice.side_effect = RuntimeError("offline")
        await plugin._fire_reminder(SID, (await plugin._storage.load())[SID][0])
        assert plugin._publish_immediate_notice.await_count == 1
        assert (await plugin._delivery_storage.load())[SID][0]["status"] == "failed"
    asyncio.run(run())


def test_metadata_edit_preserves_interval_and_does_not_revive_overdue_once(plugin):
    async def run():
        plugin._scheduler.start(paused=True)
        try:
            event = batch(message(group=None))
            record = {"job_id": "once", "time": PAST, "content": "old", "owner_type": "user", "owner_id": "alice"}
            interval = dict(record, job_id="interval", repeat="interval", interval_minutes=30)
            await plugin._storage.save({SID: [record, interval]})
            await plugin._restore_jobs()
            job = plugin._scheduler.get_job("interval")
            when = job.next_run_time
            for key in ("once", "interval"):
                assert "已更新" in await plugin.edit_reminder(event, key, content="new")
            assert not plugin._scheduler.get_job("once")
            assert plugin._scheduler.get_job("interval") is job and job.next_run_time == when
            await plugin._fire_reminder(SID, interval)
            assert "new" in plugin._publish_immediate_notice.await_args.kwargs["chain"][0].text
        finally:
            plugin._scheduler.shutdown(wait=False)
    asyncio.run(run())


def test_web_results_are_independent_of_task_text(plugin):
    async def run():
        payload = {"session_id": SID, "job_id": "id"}
        assert (await plugin.api_action_reminders("delete", payload))["code"] == "not_found"
        record = {"job_id": "id", "content": "重要提醒 找不到 ❌ 请确认删除令牌: wrong", "time": FUTURE,
                  "important": True}
        await plugin._storage.save({SID: [record]})
        for action in ("pause", "pause", "resume"):
            assert (await plugin.api_action_reminders(action, payload))["status"] == "ok"
        result = await plugin.api_action_reminders("delete", payload)
        assert result["code"] == "confirmation_required"
        token = result["confirm_token"]
        assert token in plugin._pending
        args = {"session_id": "QQ:dm:bob", "confirm_token": token}
        assert (await plugin.api_confirm_delete_reminder(args))["status"] == "error"
        args["session_id"] = SID
        assert (await plugin.api_confirm_delete_reminder(args))["status"] == "ok"
        assert (await plugin.api_confirm_delete_reminder(args))["status"] == "error"
    asyncio.run(run())


async def quick(plugin, text, user="alice", group=None):
    raw = KiraMessageEvent([], 1, message(user=user, text=text, group=group),
                           adapter=SimpleNamespace(name="QQ"))
    await plugin.handle_quick_command(raw)
    return plugin.ctx.send_message_chain.await_args.kwargs["chain"][0].text


def test_quick_numbers_cannot_drift_to_another_task(plugin):
    async def run():
        plugin.ctx.send_message_chain = AsyncMock()
        records = [{"job_id": key, "content": "same", "time": FUTURE,
                    "owner_type": "user", "owner_id": "alice"} for key in "abc"]
        await plugin._storage.save({SID: records})
        assert "/r" in await quick(plugin, "/r rm 2")
        listing = await quick(plugin, "/r")
        short_id = next(line.split()[-1] for line in listing.splitlines() if line.startswith("3."))
        assert short_id.startswith("#")
        await plugin._storage.save({SID: records[1:]})
        assert "已删除" in await quick(plugin, "/r rm 2")
        assert (await plugin._storage.load())[SID] == records[2:]
        assert "/r" in await quick(plugin, "/r rm 2")
        assert "已暂停" in await quick(plugin, "/r pause " + short_id)
        assert "/r" in await quick(plugin, "/r resume 3")
        assert "已恢复" in await quick(plugin, "/r resume c")
    asyncio.run(run())


def test_quick_selection_scoped_to_actor_and_session(plugin, monkeypatch):
    async def run():
        plugin.ctx.send_message_chain = AsyncMock()
        plugin.config.admin_users = ["QQ:alice", "QQ:bob"]
        record = {"job_id": "id", "content": "task", "creator_name": "Chris", "time": FUTURE}
        await plugin._storage.save({"QQ:gm:g": [record], SID: [record]})
        assert "task" in await quick(plugin, "/r view @Chris", group="g")
        assert "/r" in await quick(plugin, "/r rm 1", "bob", group="g")
        assert "/r" in await quick(plugin, "/r rm 1")
        import sys
        module = sys.modules[type(plugin._quick_commands).__module__]
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: float("inf")))
        assert "/r" in await quick(plugin, "/r rm 1", group="g")
        assert (await plugin._storage.load())["QQ:gm:g"] == [record]
    asyncio.run(run())


def test_quick_reply_never_falls_back_after_ambiguous_send(plugin):
    async def run():
        plugin.ctx.send_message_chain = AsyncMock(side_effect=TimeoutError)
        plugin.ctx.message_processor = SimpleNamespace(send_message_chain=AsyncMock())
        with pytest.raises(TimeoutError):
            await quick(plugin, "/r help")
        plugin.ctx.send_message_chain.assert_awaited_once()
        plugin.ctx.message_processor.send_message_chain.assert_not_awaited()
    asyncio.run(run())


def test_revoked_action_is_omitted_but_the_reminder_is_preserved(plugin):
    async def run():
        event = batch(message(group=None))
        plugin.config.action_policy = "all"
        assert "已添加" in await plugin.set_reminder(event, "hello", FUTURE, action="previous action")
        async with plugin._storage.modify() as data:
            record = data[SID][0]
            record["time"] = PAST
        plugin.config.action_policy = "admin_only"
        await plugin._fire_reminder(SID, record)
        notice = plugin._publish_immediate_notice.await_args.kwargs["chain"][0].text
        assert "hello" in notice and "previous action" not in notice
        assert (await plugin._storage.load())[SID] == [record]
    asyncio.run(run())


def test_queued_delivery_rechecks_snapshot(plugin, reminder_main):
    async def run():
        record = {"content": "original", "job_id": "id", "time": PAST}
        await plugin._storage.save({SID: [record]})
        delivery_id = await plugin._delivery.begin(SID, record)
        extra = plugin._identity.build_envelope(
            origin=reminder_main.EventOrigin.REMINDER_FIRE, principal_kind=reminder_main.PrincipalKind.USER,
            principal_id="alice", delivery_id=delivery_id,
        )
        for changed in (False, True):
            if changed:
                await plugin._storage.save({SID: [dict(record, time=FUTURE)]})
            event = batch(message(group=None, extra=extra, is_notice=True))
            request = reminder_main.LLMRequest(tool_set=manager().build_tool_set())
            await plugin.enforce_autonomy_tool_policy(event, request)
            assert event.is_stopped is changed
    asyncio.run(run())


def test_session_reconciliation_never_updates_another_session(plugin):
    async def run():
        other = "QQ:dm:bob"
        await plugin._storage.save({sid: [{"job_id": sid, "time": PAST}] for sid in [SID, other]})
        await plugin._delivery.reconcile(session_id=SID)
        assert set(await plugin._delivery_storage.load()) == {SID}
        await plugin._delivery.reconcile(startup=True)
        assert set(await plugin._delivery_storage.load()) == {SID, other}
    asyncio.run(run())


def test_deleted_followup_is_not_replayed_by_fallback(plugin):
    async def run():
        coordinator, _, _, record = await new_followup(plugin)
        async with plugin._autonomy_storage.modify() as state:
            state["sessions"][SID]["intents"][0]["next_check_at"] = PAST
        assert (await plugin.api_action_reminders(
            "delete", {"session_id": SID, "job_id": record["job_id"]},
        ))["status"] == "ok"
        await coordinator.followup_due_job()
        plugin._publish_immediate_notice.assert_not_awaited()
        state = await plugin._autonomy_storage.load()
        assert not state["sessions"][SID]["intents"][0]["next_check_job_id"]
    asyncio.run(run())


def test_concurrent_followup_replacements_have_one_live_pointer(plugin):
    async def run():
        coordinator, principal, intent_id, _ = await new_followup(plugin)
        results = await asyncio.gather(*(
            coordinator.schedule_intent_followup(SID, principal, intent_id, FUTURE, content=f"task {n}")
            for n in range(3)
        ))
        assert all(result.startswith("已安排") for result in results)
        intent = (await plugin._autonomy_storage.load())["sessions"][SID]["intents"][0]
        records = (await plugin._storage.load())[SID]
        assert [r["job_id"] for r in records] == [intent["next_check_job_id"]]
        assert [job.id for job in plugin._scheduler.get_jobs()] == [intent["next_check_job_id"]]
        plugin.config.autonomy_enabled = False
        assert (await plugin.api_get_reminders(SID))["data"][0]["autonomy_blocked"]
    asyncio.run(run())


def test_tool_check_revalidates_permission_during_a_model_turn(plugin, reminder_main):
    async def run():
        extra = plugin._identity.build_envelope(
            origin=reminder_main.EventOrigin.AUTONOMY_DAILY_REFLECTION,
            principal_kind=reminder_main.PrincipalKind.BOT,
            principal_id="bot:QQ:bot-1", capabilities={"intent.manage"},
        )
        event = batch(message(group=None, extra=extra, is_notice=True))
        request = reminder_main.LLMRequest(tool_set=manager().build_tool_set())
        await plugin.enforce_autonomy_tool_policy(event, request)
        assert not event.is_stopped
        tool = request.tool_set.get("schedule_intent_followup")
        for mode in ("plan_only", "observe", "off"):
            plugin.config.autonomy_mode = mode
            ctx = ToolCallContext("call", tool, {}, agent_context=SimpleNamespace(event=event))
            await plugin.guard_autonomy_call(ctx)
            assert (ctx.result is None) == (mode == "plan_only")
    asyncio.run(run())


def test_interrupted_pair_does_not_clobber_independent_changes(plugin, reminder_main, monkeypatch, tmp_path):
    async def run():
        coordinator, principal, intent_id, _ = await new_followup(plugin)

        def interrupt(_state):
            raise SystemExit

        with monkeypatch.context() as patch:
            patch.setattr(plugin._autonomy_storage, "_unsafe_save", interrupt)
            with pytest.raises(SystemExit):
                await coordinator.schedule_intent_followup(SID, principal, intent_id, FUTURE)
        async with plugin._storage.modify() as data:
            data["QQ:dm:other"] = [{"content": "preserve me"}]
        original = plugin._storage.path.read_bytes()
        with pytest.raises(reminder_main.ReminderStorageError, match="冲突"):
            await reminder_main.recover_followup_commit(plugin._autonomy_storage, plugin._storage)
        assert plugin._storage.path.read_bytes() == original
        assert (tmp_path / "followup_pending.json").exists()
    asyncio.run(run())


def test_web_action_is_scoped_to_its_author(plugin):
    async def run():
        event = batch(message(group=None))
        await plugin.set_reminder(event, "hello", FUTURE)
        row = (await plugin.api_get_reminders(SID))["data"][0]
        payload = {"session_id": SID, "job_id": row["job_id"], "revision": row["web_revision"],
                   "changes": {"action": "authorized by web"}}
        result = await plugin.api_action_reminders("edit", payload)
        assert result["status"] == "ok"
        async with plugin._storage.modify() as data:
            record = data[SID][0]
            record["time"] = PAST
        await plugin._fire_reminder(SID, record)
        assert "authorized by web" in plugin._publish_immediate_notice.await_args.kwargs["chain"][0].text
    asyncio.run(run())
