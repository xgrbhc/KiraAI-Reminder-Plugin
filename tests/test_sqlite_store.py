"""Failure, cancellation and recovery tests for the disposable async adapter."""

import asyncio
import json
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from _loader import PLUGIN_DIR, load_plugin_module

store = load_plugin_module("sqlite_store")
offline = load_plugin_module("offline_store")
preview = load_plugin_module("plan_preview")
identity = load_plugin_module("identity")
SQLiteStore = store.SQLiteStore
SID = "Test:dm:alice"
OTHER = "Test:dm:bob"
WHEN = "2099-05-10 11:00"


def record(key="job"):
    return {
        "job_id": key,
        "time": WHEN,
        "owner_type": "user",
        "owner_id": "alice",
        "owner_adapter_name": "Test",
        "custom": {"notes": ["🎓"]},
    }


@pytest.fixture
def snapshot(tmp_path):
    src = tmp_path / "source"
    src.mkdir()
    output = tmp_path / "trial"
    data = {SID: [record(), record("sibling")], OTHER: [], "legacy": [{}]}
    (src / offline.REMINDERS).write_text(json.dumps(data), encoding="utf-8")
    (src / offline.AUTONOMY).write_bytes(b'{"unknown":2,"sessions":{}}')
    offline.rehearse(src, output)
    actor = identity.PrincipalContext(
        identity.PrincipalKind.USER, "alice", session_id=SID
    )
    with preview.open_preview(output, lambda *_: True) as plans:
        plans.create(actor, "毕业", ("job", "sibling"))
    return output


def test_backup_after_edits_retains_links_receipts_and_unknown_fields(
    snapshot, tmp_path
):
    async def run():
        db = await SQLiteStore.create(tmp_path / "a.sqlite3", snapshot=snapshot)
        async with db.session(SID, edit=True) as state:
            state.reminders.reverse()
            state.reminders[0]["content"] = "更新"
            state.autonomy.update(intents=[{"id": "i"}])
            state.deliveries.extend([{"job_id": "job", "reminder": record()}] * 2)
        async with db.session("new:dm:first", edit=True) as state:
            state.reminders.append({"job_id": "new"})
            state.autonomy["enabled"] = False
            state.deliveries.append({"delivery_id": "once"})
        await db.export(tmp_path / "current")
        docs, plans = store.sqlite_backup.read_backup(tmp_path / "current")
        assert len(plans["members"]) == 2 and plans["plans"][0]["revision"] == 1
        assert json.loads(docs[offline.AUTONOMY])["unknown"] == 2
        assert len(json.loads(docs[store.sql.DELIVERIES])[SID]) == 2
        await db.close()
        restored = await SQLiteStore.create(
            tmp_path / "b.sqlite3", backup=tmp_path / "current"
        )
        await restored.export(tmp_path / "again")
        assert store.sqlite_backup.read_backup(tmp_path / "again") == (docs, plans)
        async with restored.reminders.for_session(SID).modify() as data:
            assert set(data) == {SID}
            assert data[SID][0]["content"] == "更新"
            assert data[SID][0]["custom"] == {"notes": ["🎓"]}
            data[SID].pop()
        await restored.export(tmp_path / "removed")
        _, plans = store.sqlite_backup.read_backup(tmp_path / "removed")
        assert plans["plans"][0]["revision"] == 2
        assert [m["job_id"] for m in plans["members"]] == ["sibling"]
        assert (await restored.reminders.load())["legacy"] == [{}]
        await restored.close()
        offline.verify(snapshot)

    asyncio.run(run())


@pytest.mark.parametrize("keep", [0, 1])
def test_full_rollback_restores_plan_and_both_documents(snapshot, tmp_path, keep):
    async def run():
        db = await SQLiteStore.create(tmp_path / "copy.db", snapshot=snapshot)
        await db.export(tmp_path / "before")

        def fail(*_):
            raise RuntimeError("schedule rejected")

        with pytest.raises(RuntimeError, match="schedule rejected"):
            async with db.session(SID, edit=True, after_save=fail) as state:
                del state.reminders[: 2 - keep]
                state.autonomy.update(intents=[{"id": "wrong"}])
                state.deliveries.append({"job_id": "wrong"})
        await db.export(tmp_path / "after")
        assert store.sqlite_backup.read_backup(
            tmp_path / "before"
        ) == store.sqlite_backup.read_backup(tmp_path / "after")
        await db.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "issue", ["ownership", "scope", "duplicate", "late", "nonfinite"]
)
def test_unsafe_writes_do_not_change_any_document(snapshot, tmp_path, issue):
    async def run():
        db = await SQLiteStore.create(tmp_path / "copy.db", snapshot=snapshot)
        initial = await db.reminders.load()
        with pytest.raises((store.ReminderStorageError, ValueError)):
            if issue == "scope":
                await db.reminders.for_session(SID).save({OTHER: []})
            else:
                async with db.session(SID, edit=True) as data:
                    data.reminders[0]["content"] = "uncommitted"
                    if issue == "ownership":
                        data.reminders[0]["owner_id"] = "bob"
                    elif issue == "duplicate":
                        data.reminders.append(record())
                    elif issue == "late":
                        data.deliveries.append({"reminder": None})
                    else:
                        data.autonomy["number"] = float("nan")
        assert await db.reminders.load() == initial
        assert await db.deliveries.load() == {}
        await db.close()

    asyncio.run(run())


def test_read_only_nested_reads_and_competing_connection(tmp_path):
    async def run():
        path = tmp_path / "sample.db"
        first = await SQLiteStore.create(path)
        second = await SQLiteStore.open(path)
        async with first.autonomy.read() as transient:
            transient["sessions"] = {SID: {}}
            async with first.reminders.modify() as records:
                records[SID] = [record()]
        assert await first.autonomy.load() == {}
        with pytest.raises(store.Conflict):
            async with first.reminders.modify() as data:
                data[SID].clear()
                async with second.reminders.for_session(SID).modify() as other:
                    other[SID][0]["content"] = "concurrent"
        assert (await first.reminders.load())[SID][0]["content"] == "concurrent"
        with pytest.raises(store.ReminderStorageError):
            async with first.autonomy.paired(second.reminders):
                pytest.fail("mixed databases")
        await first.close()
        await second.close()
        with pytest.raises(store.ReminderStorageError, match="关闭"):
            await first.reminders.load()
        with pytest.raises(FileExistsError):
            await SQLiteStore.create(path)
        assert not (tmp_path / "missing").exists()
        with pytest.raises(sqlite3.OperationalError):
            await SQLiteStore.open(tmp_path / "missing")
        assert not (tmp_path / "missing").exists()

    asyncio.run(asyncio.wait_for(run(), timeout=10))


def test_cancellation_waits_for_worker_and_main_loop_callback(tmp_path, monkeypatch):
    async def run():
        db = await SQLiteStore.create(tmp_path / "cancel.db")
        started = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        owner = threading.get_ident()
        original = db._write
        callbacks = []

        def slow_commit(*args):
            assert threading.get_ident() != owner
            loop.call_soon_threadsafe(started.set)
            assert release.wait(timeout=5)
            return original(*args)

        def sync(*args):
            callbacks.append(threading.get_ident())

        monkeypatch.setattr(db, "_write", slow_commit)

        async def save():
            async with db.reminders.modify(after_save=sync) as data:
                data[SID] = [record()]

        writing = asyncio.create_task(save())
        await started.wait()
        writing.cancel()
        closing_db = asyncio.create_task(db.close())
        await asyncio.sleep(0)
        assert not writing.done() and not closing_db.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await writing
        await closing_db
        assert callbacks == [owner]
        other = await SQLiteStore.open(db.path)
        assert await other.reminders.load() == {SID: [record()]}
        await other.export(tmp_path / "safe")
        await other.close()

    asyncio.run(asyncio.wait_for(run(), timeout=10))


def test_abrupt_child_exit_then_strict_plugin_recovery(tmp_path, reminder_main):
    path = tmp_path / "crash.sqlite3"
    child = """
import asyncio, os, sys
from pathlib import Path
from _loader import load_plugin_module

async def run():
    db = await load_plugin_module("sqlite_store").SQLiteStore.create(Path(sys.argv[1]))
    async with db.session("Test:dm:alice", edit=True, after_save=lambda *_: os._exit(73)) as data:
        data.autonomy["enabled"] = True
        for key, when in [("next","2099-01-01 12:00"), ("expired","2000-01-01 10:00")]:
            data.reminders.append({"job_id":key,"time":when,"content":"sample","identity_schema":3})

asyncio.run(run())
"""
    proc = subprocess.run(
        [sys.executable, "-S", "-c", child, str(path)],
        cwd=PLUGIN_DIR / "tests",
        timeout=20,
    )
    assert proc.returncode == 73

    async def run():
        db = await SQLiteStore.open(path)
        with pytest.raises(store.Conflict):
            await db.reminders.save({})
        with pytest.raises(store.Conflict):
            await db.export(tmp_path / "partial")
        assert (await db.autonomy.load())["sessions"][SID]["enabled"]
        plugin = reminder_main.ReminderPlugin(
            SimpleNamespace(
                get_plugin_data_dir=lambda: tmp_path,
                event_bus=SimpleNamespace(publish=AsyncMock()),
            ),
            {},
        )
        plugin._storage, plugin._autonomy_storage, plugin._delivery_storage = (
            db.reminders,
            db.autonomy,
            db.deliveries,
        )
        plugin._delivery = reminder_main.DeliveryTracker(db.deliveries, db.reminders)
        await plugin.initialize()
        try:
            assert [j.id for j in plugin._scheduler.get_jobs()] == ["next"]
            assert (await db.deliveries.load())[SID][0][
                "status"
            ] == "legacy_unconfirmed"
            plugin.ctx.event_bus.publish.assert_not_awaited()
            await db.export(tmp_path / "recovered")
        finally:
            await plugin.terminate()
            await db.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "other_id",
    [
        "job",
        "reminder_autonomous_daily_cycle",
        "reminder_autonomous_random_check_test_123",
        "reminder_autonomous_random_plan",
        "reminder_autonomous_followup_due",
    ],
)
def test_unsafe_scheduler_ids_keep_recovery_pending(tmp_path, reminder_main, other_id):
    async def run():
        db = await SQLiteStore.create(tmp_path / "duplicates.db")
        await db.reminders.save({SID: [record()], OTHER: [record(other_id)]})
        plugin = reminder_main.ReminderPlugin(
            SimpleNamespace(get_plugin_data_dir=lambda: tmp_path), {}
        )
        plugin._storage, plugin._autonomy_storage, plugin._delivery_storage = (
            db.reminders,
            db.autonomy,
            db.deliveries,
        )
        plugin._delivery = reminder_main.DeliveryTracker(db.deliveries, db.reminders)
        with pytest.raises(store.ReminderStorageError, match="任务编号"):
            await plugin.initialize()
        await asyncio.sleep(0)
        assert not plugin._scheduler.running
        assert set(await db.reminders.load()) == {SID, OTHER}
        with pytest.raises(store.Conflict):
            await db.reminders.save({})
        await db.close()

    asyncio.run(run())


def test_scoped_delete_rollback_retains_session_order(snapshot, tmp_path):
    async def run():
        db = await SQLiteStore.create(tmp_path / "copy.db", snapshot=snapshot)
        await db.export(tmp_path / "before")

        def reject(*_):
            raise RuntimeError("rejected")

        with pytest.raises(RuntimeError, match="rejected"):
            async with db.reminders.for_session(SID).modify(after_save=reject) as doc:
                del doc[SID]
        await db.export(tmp_path / "after")
        assert store.sqlite_backup.read_backup(
            tmp_path / "before"
        ) == store.sqlite_backup.read_backup(tmp_path / "after")
        await db.close()

    asyncio.run(run())


def test_legacy_identity_and_receipt_migrate_once_with_original_backup(tmp_path):
    async def run():
        migration = load_plugin_module("migration")
        db = await SQLiteStore.create(tmp_path / "copy.db")
        old = dict(record(), identity_schema=2)
        del old["owner_adapter_name"]
        async with db.session(SID, edit=True) as state:
            state.reminders.append(old)
            state.deliveries.append({"job_id": "job", "reminder": dict(old)})
        assert await migration.migrate_identity_stores(db.reminders, db.deliveries) == 2
        assert await migration.migrate_identity_stores(db.reminders, db.deliveries) == 0
        async with db.session(SID) as state:
            assert state.reminders[0] == state.deliveries[0]["reminder"]
            assert state.reminders[0]["owner_adapter_name"] == "Test"
        (backup,) = tmp_path.glob("copy.db.pre-identity-*.backup")
        docs, _ = store.sqlite_backup.read_backup(backup)
        assert json.loads(docs[offline.REMINDERS])[SID] == [old]
        assert json.loads(docs[store.sql.DELIVERIES])[SID][0]["reminder"] == old
        await db.close()

    asyncio.run(run())


def test_external_writer_timeout_leaves_no_partial_state_and_allows_retry(tmp_path):
    async def run():
        db = await SQLiteStore.create(tmp_path / "copy.db")
        with closing(sqlite3.connect(db.path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                async with db.session(SID, edit=True) as state:
                    state.reminders.append(record())
                    state.autonomy["enabled"] = True
            writer.rollback()
        assert await db.reminders.load() == await db.autonomy.load() == {}
        await db.reminders.save({SID: [record()]})
        assert await db.reminders.load() == {SID: [record()]}
        await db.close()

    asyncio.run(run())


def test_failed_scheduler_rollback_blocks_more_writes(tmp_path):
    async def run():
        db = await SQLiteStore.create(tmp_path / "broken.db")
        previous = {SID: [record()]}
        await db.reminders.save(previous)

        def reject(_sid, item):
            if item["job_id"] == "b" or item["time"] == WHEN:
                raise RuntimeError("scheduler unavailable")

        sync = load_plugin_module("job_sync").reminder_job_commit(
            SID, add_job=reject, remove_job=reject
        )
        with pytest.raises(RuntimeError, match="恢复未完成"):
            async with db.reminders.modify(after_save=sync) as data:
                data[SID][0]["time"] = "2099-06-12 09:00"
                data[SID].append(record("b"))
        assert await db.reminders.load() == previous
        with pytest.raises(store.Conflict):
            await db.reminders.save({})
        await db.close()

    asyncio.run(run())


def test_first_session_failure_preserves_empty_root(tmp_path):
    async def run():
        db = await SQLiteStore.create(tmp_path / "empty.db")

        def reject(*_):
            raise RuntimeError

        with pytest.raises(RuntimeError):
            async with db.session(SID, edit=True, after_save=reject) as session:
                session.reminders.append(record())
                session.autonomy.update(enabled=True)
        assert await db.autonomy.load() == {}
        assert await db.reminders.load() == {}

    asyncio.run(run())


def test_single_edit_preserves_sibling_and_skips_unrelated_plans(
    snapshot, tmp_path, monkeypatch
):
    async def run():
        db = await SQLiteStore.create(tmp_path / "edit.db", snapshot=snapshot)
        with store.sql.transaction(db.path, write=True) as conn:
            conn.execute("""CREATE TRIGGER keep_rows BEFORE DELETE ON entries
                    BEGIN SELECT RAISE(ABORT, 'unexpected row removal'); END""")
            conn.execute("""CREATE TRIGGER keep_sibling BEFORE UPDATE ON entries
                    WHEN OLD.job_id='sibling' BEGIN SELECT RAISE(ABORT, 'sibling modified'); END""")
        with monkeypatch.context() as patch:

            def no_scan(*args):
                pytest.fail("content edit scanned plans")

            patch.setattr(store.sqlite_backup, "validate_plans", no_scan)
            async with db.reminders.for_session(SID).modify() as doc:
                doc[SID][0]["extra"] = 1
            async with db.reminders.for_session(SID).modify() as doc:
                doc[SID][0]["extra"] = True
        first, sibling = (await db.reminders.load())[SID]
        assert first["extra"] is True and sibling == record("sibling")
        with pytest.raises(store.ReminderStorageError):
            async with db.reminders.for_session(SID).modify() as doc:
                doc[SID][0]["owner_adapter_name"] = "Other"
        assert (await db.reminders.load())[SID] == [first, sibling]
        await db.close()

    asyncio.run(run())


def test_version_and_shape_validation_on_reopen(tmp_path):
    async def run():
        db = await SQLiteStore.create(tmp_path / "wrong.db")
        await db.close()
        with closing(sqlite3.connect(db.path)) as conn, conn:
            conn.execute("PRAGMA user_version=77")
        with pytest.raises(store.ReminderStorageError, match="版本"):
            await SQLiteStore.open(db.path)

    asyncio.run(run())
