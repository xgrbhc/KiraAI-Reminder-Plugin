"""Reminder ownership and one-time delivery."""

import asyncio
import json
from unittest.mock import AsyncMock

from _events import (
    DM,
    LATER,
    SID,
    WHEN,
    acknowledge_due_job,
    batch,
    message,
    observe,
    publish_due_job,
)


def test_personal_reminder_edit_pause_restart_and_ack(
    running, reminder_main, monkeypatch
):
    async def run():
        event = batch(message(group=None))
        async with running() as plugin:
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


def test_restart_cleans_acknowledged_job_even_after_clock_rollback(
    running, reminder_main, monkeypatch
):
    async def run():
        async with running() as plugin:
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


def test_implicit_group_reminder_belongs_to_the_source(running):
    async def run():
        async with running() as plugin:
            event = batch(
                message(text="明早八点考试，怕睡过头。", mentioned=False),
                message("bob", "加油", mentioned=False),
            )
            sources = json.loads(await plugin.list_message_sources(event))["sources"]
            await plugin.set_reminder(
                event, "考试前起床", WHEN, source_ref=sources[0]["source_ref"]
            )
            (record,) = (await plugin._storage.load())[SID]
            assert (record["owner_type"], record["owner_id"]) == ("user", "alice")
            assert not record.get("action")
            await plugin.delete_reminder(batch(message("bob")), record["job_id"])
            assert (await plugin._storage.load())[SID] == [record]
            assert plugin._scheduler.get_job(record["job_id"])

    asyncio.run(run())


def test_mixed_group_confirmation_is_personal_and_single_use(running):
    async def run():
        async with running() as plugin:
            await plugin.set_reminder(batch(message()), "私密内容", WHEN)
            event = batch(message(), message("bob"))
            ref = json.loads(await plugin.list_message_sources(event))["sources"][0][
                "source_ref"
            ]
            result = await plugin.list_reminders(event, source_ref=ref)
            assert "待确认请求" in result and "私密内容" not in result
            (pending,) = json.loads(await plugin.list_pending_reminder_requests(event))
            key = pending["request_id"]
            other = await observe(plugin, message("alice", "确认"), adapter="Telegram")
            assert "私密内容" not in await plugin.confirm_reminder_request(other, key)
            wrong = await observe(plugin, message("bob", "确认"))
            assert "私密内容" not in await plugin.confirm_reminder_request(wrong, key)
            approved = await observe(plugin, message(text="确认"))
            assert "私密内容" in await plugin.confirm_reminder_request(approved, key)
            assert "确认未完成" in await plugin.confirm_reminder_request(approved, key)

    asyncio.run(run())
