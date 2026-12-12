"""Exercise opt-in SQLite stores through real plugin lifecycles, with no live adapter."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from _events import batch, message
from _loader import load_plugin_module
from test_autonomy_experience import SID, WHEN, bot_event
from test_self_check_dispatch import request_for

DM = "QQ:dm:alice"
LATER = "2099-06-08 10:30"


@pytest.fixture(name="running")
def sqlite_runtime(reminder_main, tmp_path, monkeypatch):
    store = load_plugin_module("sqlite_store").SQLiteStore
    path = tmp_path / "isolated.sqlite3"

    storage = load_plugin_module("storage")
    write = storage.write_json_atomic

    def unexpected_json(target, *_args, **_kwargs):
        if target.parent == tmp_path / "fallback":
            return write(target, *_args, **_kwargs)
        pytest.fail(f"SQLite operation attempted a JSON write to {target}")

    monkeypatch.setattr(
        load_plugin_module("storage"), "write_json_atomic", unexpected_json
    )

    @asynccontextmanager
    async def start(*, create=False, autonomous=False):
        ctx = SimpleNamespace(
            get_plugin_data_dir=lambda: tmp_path,
            event_bus=SimpleNamespace(publish=AsyncMock()),
            adapter_mgr=SimpleNamespace(
                get_adapter=lambda name: SimpleNamespace(
                    config={"self_id": "bot-1"},
                    info=SimpleNamespace(name=name),
                    supported_elements=["text"],
                )
            ),
        )
        cfg = {}
        if autonomous:
            cfg.update(
                autonomy_enabled=True,
                autonomy_mode="plan_only",
                allowed_sessions=[SID],
                daily_reflection_enabled=False,
                followup_due_enabled=False,
                random_check_enabled=False,
            )
        plugin = reminder_main.ReminderPlugin(ctx, cfg)
        db = await store.create(path) if create else await store.open(path)
        try:
            plugin._storage = db.reminders
            plugin._autonomy_storage = db.autonomy
            plugin._delivery_storage = db.deliveries
            plugin._delivery = reminder_main.DeliveryTracker(
                db.deliveries, db.reminders
            )
            await plugin.initialize()
            try:
                assert plugin._scheduler.running
                yield plugin
            finally:
                await plugin.terminate()
            assert not plugin._scheduler.running and plugin._health_task is None
        finally:
            await db.close()
        assert path.is_file()
        assert not list(tmp_path.rglob("*.json"))

    return start


async def publish_due_job(plugin, monkeypatch, sid, job_id):
    # Mirror a date trigger: remove its scheduled job and invoke the registered callback.
    job = plugin._scheduler.get_job(job_id)
    plugin._scheduler.remove_job(job_id)
    with monkeypatch.context() as patch:
        due = job.next_run_time.replace(tzinfo=None)
        patch.setattr(load_plugin_module("scheduler"), "get_local_now", lambda: due)
        await job.func(*job.args, **job.kwargs)
    publish = plugin.ctx.event_bus.publish
    publish.assert_awaited_once()
    (pending,) = (await plugin._delivery_storage.load())[sid]
    assert pending["job_id"] == job_id and pending["status"] == "awaiting_llm"
    assert pending["reminder"] in (await plugin._storage.load())[sid]
    return publish.await_args.args[0]


async def acknowledge_due_job(plugin, module, monkeypatch, sid, job_id):
    notice = await publish_due_job(plugin, monkeypatch, sid, job_id)
    event = batch(notice.message)
    await plugin.acknowledge_delivery(event, module.LLMResponse("ok"))
    assert not (await plugin._storage.load()).get(sid)
    (receipt,) = (await plugin._delivery_storage.load())[sid]
    assert receipt["status"] == "llm_received"
    return receipt


def test_self_check_nested_reads_and_writes_survive_restart(
    running, reminder_main, monkeypatch
):
    async def run():
        async with running(create=True, autonomous=True) as plugin:
            await plugin.schedule_self_check(batch(message()), time=WHEN, note="回看")
            (record,) = (await plugin._storage.load())[SID]
        async with running(autonomous=True) as plugin:
            event = await publish_due_job(plugin, monkeypatch, SID, record["job_id"])
            request, _ = await request_for(plugin, event)
            assert [tool.name for tool in request.tool_set.tools] == [
                "schedule_self_check"
            ]
            await plugin.acknowledge_delivery(event, reminder_main.LLMResponse(""))
            assert not event.is_stopped
            assert not (await plugin._storage.load()).get(SID)
            await request.tool_set.get("schedule_self_check").execute(
                event, time=LATER, note="再看看"
            )
        async with running(autonomous=True) as plugin:
            (next_check,) = (await plugin._storage.load())[SID]
            assert (
                next_check["job_id"] != record["job_id"] and next_check["time"] == LATER
            )
            assert plugin._scheduler.get_job(next_check["job_id"])
            (receipt,) = (await plugin._delivery_storage.load())[SID]
            assert (
                receipt["job_id"] == record["job_id"]
                and receipt["status"] == "llm_received"
            )

    asyncio.run(asyncio.wait_for(run(), timeout=15))


def test_personal_reminder_edit_pause_restart_and_ack(
    running, reminder_main, monkeypatch
):
    async def run():
        event = batch(message(group=None))
        async with running(create=True) as plugin:
            await plugin.set_reminder(event, "初稿", WHEN)
            (record,) = (await plugin._storage.load())[DM]
            job_id = record["job_id"]
            assert (record["owner_type"], record["owner_id"]) == ("user", "alice")
            await plugin.edit_reminder(event, job_id, content="定稿", time=LATER)
            job = plugin._scheduler.get_job(job_id)
            assert job.next_run_time.strftime("%Y-%m-%d %H:%M") == LATER
            await plugin.pause_reminder(event, job_id)
            assert not plugin._scheduler.get_jobs()

        async with running() as plugin:
            (saved,) = (await plugin._storage.load())[DM]
            assert (
                saved["content"] == "定稿"
                and saved["time"] == LATER
                and saved["paused"]
            )
            assert not plugin._scheduler.get_jobs()
            await plugin.resume_reminder(event, job_id)
            assert plugin._scheduler.get_job(job_id)

        async with running() as plugin:
            assert [job.id for job in plugin._scheduler.get_jobs()] == [job_id]
            receipt = await acknowledge_due_job(
                plugin, reminder_main, monkeypatch, DM, job_id
            )
            assert receipt["reminder"]["content"] == "定稿"

        async with running() as plugin:
            assert not plugin._scheduler.get_jobs()
            assert not (await plugin._storage.load()).get(DM)
            assert (await plugin._delivery_storage.load())[DM] == [receipt]
            plugin.ctx.event_bus.publish.assert_not_awaited()

    asyncio.run(asyncio.wait_for(run(), timeout=15))


def test_current_export_reopens_in_json_with_self_check_and_receipts(
    running, reminder_main, monkeypatch, tmp_path
):
    async def run():
        store = load_plugin_module("sqlite_store")
        event = batch(message(group=None))
        async with running(create=True, autonomous=True) as plugin:
            await plugin.set_reminder(event, "初稿", WHEN)
            (original,) = (await plugin._storage.load())[DM]
            key = original["job_id"]
            await plugin.edit_reminder(event, key, content="第二稿", time=LATER)
            await plugin.schedule_self_check(batch(message()), time=WHEN, note="回看")
            (check,) = (await plugin._storage.load())[SID]
            await plugin._autonomy_storage.save({"sessions": {SID: {"extra": "保留"}}})
            ctx, cfg = plugin.ctx, plugin.plugin_cfg

        backup = tmp_path / "latest"
        db = await store.SQLiteStore.open(tmp_path / "isolated.sqlite3")
        try:
            await db.export(backup)
        finally:
            await db.close()
        docs, plans = store.sqlite_backup.read_backup(backup)
        target = tmp_path / "fallback"
        target.mkdir()
        for name, raw in docs.items():
            (target / name).write_bytes(raw)
        ctx.get_plugin_data_dir = lambda: target
        restored = reminder_main.ReminderPlugin(ctx, cfg)
        await restored.initialize()
        try:
            assert {job.id for job in restored._scheduler.get_jobs()} == {
                key,
                check["job_id"],
            }
            (saved,) = (await restored._storage.load())[DM]
            assert (saved["time"], saved["content"]) == (LATER, "第二稿")
            assert (await restored._autonomy_storage.load())["sessions"][SID][
                "extra"
            ] == "保留"
            await restored.edit_reminder(event, key, content="定稿")
            receipt = await acknowledge_due_job(
                restored, reminder_main, monkeypatch, DM, key
            )
            assert receipt["reminder"]["content"] == "定稿"
            ctx.event_bus.publish.reset_mock()
            notice = await publish_due_job(restored, monkeypatch, SID, check["job_id"])
            request, _ = await request_for(restored, notice)
            assert [tool.name for tool in request.tool_set.tools] == [
                "schedule_self_check"
            ]
            await restored.acknowledge_delivery(notice, reminder_main.LLMResponse(""))
        finally:
            await restored.terminate()
        ctx.event_bus.publish.reset_mock()
        reopened = reminder_main.ReminderPlugin(ctx, cfg)
        await reopened.initialize()
        try:
            assert not reopened._scheduler.get_jobs()
            ledger = await reopened._delivery_storage.load()
            assert ledger[DM] == [receipt]
            assert ledger[SID][0]["status"] == "llm_received"
            ctx.event_bus.publish.assert_not_awaited()
            assert store.sqlite_backup.read_backup(backup) == (docs, plans)
        finally:
            await reopened.terminate()

    asyncio.run(asyncio.wait_for(run(), timeout=15))


def test_restart_cleans_acknowledged_job_even_after_clock_rollback(
    running, reminder_main, monkeypatch
):
    async def run():
        async with running(create=True) as plugin:
            await plugin.set_reminder(batch(message(group=None)), "复盘", WHEN)
            (record,) = (await plugin._storage.load())[DM]
            job_id = record["job_id"]
            notice = await publish_due_job(plugin, monkeypatch, DM, job_id)
            # Model the crash window between durable acknowledgement and record cleanup.
            monkeypatch.setattr(plugin._delivery, "_cleanup_confirmed", AsyncMock())
            await plugin.acknowledge_delivery(
                batch(notice.message), reminder_main.LLMResponse("ok")
            )
            (receipt,) = (await plugin._delivery_storage.load())[DM]
            assert receipt["status"] == "llm_received"
            assert (await plugin._storage.load())[DM] == [record]

        # The restored wall clock is earlier than the simulated firing time.
        async with running() as plugin:
            assert not (await plugin._storage.load()).get(DM)
            assert not plugin._scheduler.get_job(job_id)
            plugin.ctx.event_bus.publish.assert_not_awaited()

    asyncio.run(asyncio.wait_for(run(), timeout=15))


async def intent_for(plugin):
    (intent,) = (await plugin._autonomy_storage.load())["sessions"][SID]["intents"]
    return intent


async def create_followup(plugin, module):
    bot = bot_event(plugin, module)
    await plugin.create_autonomous_intent(bot, "准备答辩")
    intent_id = (await intent_for(plugin))["id"]
    await plugin.schedule_intent_followup(bot, intent_id, WHEN)
    (record,) = (await plugin._storage.load())[SID]
    assert record["intent_id"] == intent_id and record["owner_type"] == "bot"
    assert (await intent_for(plugin))["next_check_job_id"] == record["job_id"]
    assert plugin._scheduler.get_job(record["job_id"])
    return record


def test_intent_and_followup_survive_pause_reopen_and_cleanup(
    running, reminder_main, monkeypatch
):
    async def run():
        async with running(create=True, autonomous=True) as plugin:
            record = await create_followup(plugin, reminder_main)
            job_id, intent_id = record["job_id"], record["intent_id"]
            await plugin.update_autonomous_intent(
                bot_event(plugin, reminder_main), intent_id, status="paused"
            )
            assert not plugin._scheduler.get_job(job_id)

        async with running(autonomous=True) as plugin:
            assert (await intent_for(plugin))["status"] == "paused"
            assert (await plugin._storage.load())[SID][0]["intent_suspended"]
            assert not plugin._scheduler.get_job(job_id)
            await plugin.update_autonomous_intent(
                bot_event(plugin, reminder_main), intent_id, status="active"
            )
            assert plugin._scheduler.get_job(job_id)

        async with running(autonomous=True) as plugin:
            await acknowledge_due_job(plugin, reminder_main, monkeypatch, SID, job_id)

        async with running(autonomous=True) as plugin:
            intent = await intent_for(plugin)
            assert intent["last_followup_job_id"] == job_id
            assert not intent["next_check_job_id"]
            assert not (await plugin._storage.load()).get(SID)
            assert not plugin._scheduler.get_job(job_id)

    asyncio.run(asyncio.wait_for(run(), timeout=15))


def test_failed_replacement_restores_both_documents_and_job(
    running, reminder_main, monkeypatch
):
    async def run():
        async with running(create=True, autonomous=True) as plugin:
            record = await create_followup(plugin, reminder_main)
            original = await plugin._autonomy_storage.load()
            scheduler = plugin._scheduler
            add = scheduler.add_job
            attempted = []

            def reject_after_insert(*args, **kwargs):
                attempted.append(add(*args, **kwargs).id)
                raise RuntimeError("simulated scheduler failure")

            with monkeypatch.context() as patch:
                patch.setattr(scheduler, "add_job", reject_after_insert)
                result = await plugin.schedule_intent_followup(
                    bot_event(plugin, reminder_main),
                    record["intent_id"],
                    LATER,
                )
            assert attempted and result.startswith("❌")
            assert [job.id for job in scheduler.get_jobs()] == [record["job_id"]]
            assert await plugin._autonomy_storage.load() == original
            assert (await plugin._storage.load())[SID] == [record]

        async with running(autonomous=True) as plugin:
            assert await plugin._autonomy_storage.load() == original
            assert (await plugin._storage.load())[SID] == [record]
            assert [job.id for job in plugin._scheduler.get_jobs()] == [
                record["job_id"]
            ]

    asyncio.run(asyncio.wait_for(run(), timeout=15))
