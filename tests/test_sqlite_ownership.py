"""Exclusive scheduling, failed startup and cross-process ownership transfer."""

import asyncio
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from _loader import PLUGIN_DIR, load_plugin_module

store = load_plugin_module("sqlite_store")
SID = "Test:dm:alice"


def make_plugin(module, db):
    plugin = module.ReminderPlugin(
        SimpleNamespace(
            get_plugin_data_dir=lambda: db.path.parent,
            event_bus=SimpleNamespace(publish=AsyncMock()),
        ),
        {},
    )
    plugin._storage = db.reminders
    plugin._autonomy_storage = db.autonomy
    plugin._delivery_storage = db.deliveries
    plugin._delivery = module.DeliveryTracker(db.deliveries, db.reminders)
    return plugin


def test_two_plugins_cannot_restore_the_same_schedule(tmp_path, reminder_main):
    async def run():
        first = await store.SQLiteStore.create(tmp_path / "runtime.db")
        await first.reminders.save(
            {SID: [{"job_id": "one", "time": "2099-01-01 12:00", "identity_schema": 3}]}
        )
        second = await store.SQLiteStore.open(first.path)
        a, b = [make_plugin(reminder_main, db) for db in (first, second)]
        await a.initialize()
        try:
            with pytest.raises(store.Conflict):
                await b.initialize()
            assert b._scheduler is None and b._health_task is None
            with pytest.raises(store.Conflict):
                await second.reminders.save({})
            with pytest.raises(store.Conflict):
                await second.restore(AsyncMock())
            with pytest.raises(store.Conflict):
                await first.close()
            assert [job.id for job in a._scheduler.get_jobs()] == ["one"]
        finally:
            await a.terminate()
            if b._scheduler and b._scheduler.running:
                await b.terminate()
        await b.initialize()
        try:
            assert [job.id for job in b._scheduler.get_jobs()] == ["one"]
            with pytest.raises(store.ReminderStorageError):
                await first.reminders.save({})
            await a.terminate()
            assert b._scheduler.running
        finally:
            await b.terminate()
            await first.close()
            await second.close()

    asyncio.run(asyncio.wait_for(run(), timeout=15))


@pytest.mark.parametrize("cancel", [False, True])
def test_startup_reserves_database_before_migration_and_releases_on_failure(
    tmp_path, reminder_main, monkeypatch, cancel
):
    async def run():
        first = await store.SQLiteStore.create(tmp_path / "runtime.db")
        second = await store.SQLiteStore.open(first.path)
        a, b = [make_plugin(reminder_main, db) for db in (first, second)]
        entered, release = asyncio.Event(), asyncio.Event()

        async def fail():
            entered.set()
            await release.wait()
            raise RuntimeError("migration")

        monkeypatch.setattr(a, "_migrate_identity_schema", fail)
        task = asyncio.create_task(a.initialize())
        await entered.wait()
        try:
            with pytest.raises(store.Conflict):
                await b.initialize()
        finally:
            if cancel:
                task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
                await task
        await b.initialize()
        await b.terminate()
        await first.close()
        await second.close()

    asyncio.run(asyncio.wait_for(run(), timeout=15))


def test_termination_during_startup_cannot_leave_an_unowned_scheduler(
    tmp_path, reminder_main, monkeypatch
):
    async def run():
        first = await store.SQLiteStore.create(tmp_path / "runtime.db")
        plugin = make_plugin(reminder_main, first)
        entered, release = asyncio.Event(), asyncio.Event()

        async def wait():
            entered.set()
            await release.wait()

        monkeypatch.setattr(plugin, "_migrate_identity_schema", wait)
        start = asyncio.create_task(plugin.initialize())
        await entered.wait()
        stop = asyncio.create_task(plugin.terminate())
        await asyncio.sleep(0)
        try:
            assert not stop.done()
        finally:
            release.set()
            await asyncio.gather(start, stop)
        assert not plugin._scheduler.running and plugin._health_task is None
        await first.close()

    asyncio.run(asyncio.wait_for(run(), timeout=15))


def test_process_cannot_take_over_until_holder_exits(tmp_path):
    child = """
import asyncio, os, sys
from _loader import load_plugin_module
async def run():
    store = load_plugin_module('sqlite_store')
    db = await store.SQLiteStore.open(sys.argv[1])
    try:
        await db.claim_scheduler(object())
    except store.Conflict:
        sys.exit(41)
    os._exit(73)
asyncio.run(run())
"""

    async def run():
        db = await store.SQLiteStore.create(tmp_path / "runtime.db")
        owner = object()
        await db.claim_scheduler(owner)

        def compete():
            return subprocess.run(
                [sys.executable, "-S", "-c", child, str(db.path)],
                cwd=PLUGIN_DIR / "tests",
                timeout=15,
            ).returncode

        assert await asyncio.to_thread(compete) == 41
        await db.release_scheduler(owner)
        assert await asyncio.to_thread(compete) == 73
        await db.claim_scheduler(owner)
        await db.release_scheduler(owner)
        await db.close()

    asyncio.run(run())
