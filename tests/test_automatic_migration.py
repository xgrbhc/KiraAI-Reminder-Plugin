"""Cold start, rollback and interruption boundaries with real SQLite and APScheduler."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from _loader import load_plugin_module
from test_sqlite_integration import DM, LATER
from test_storage_selection import json_source as json_source

auto = load_plugin_module("automatic_migration")
selection = auto.selection
admin = load_plugin_module("reminder_backup")
store = load_plugin_module("sqlite_store")
offline = auto.offline
storage = load_plugin_module("storage")


def instance(module, folder):
    return module.ReminderPlugin(
        SimpleNamespace(get_plugin_data_dir=lambda: folder), {}
    )


def jobs(plugin):
    return [job.id for job in plugin._scheduler.get_jobs()]


@pytest.mark.parametrize("layout", ["empty", "partial", "full"])
def test_default_conversion_and_reopen(source, reminder_main, tmp_path, layout):
    async def run():
        if layout != "full":
            for name in offline.FILES:
                if layout == "empty" or name != offline.REMINDERS:
                    (source / name).unlink()
        else:
            (source / offline.AUTONOMY).write_bytes(b'{"sessions":{},"extra":42}')
            (source / offline.FILES[2]).write_bytes(
                b'{"QQ:dm:alice":[{"status":"llm_received","job_id":"old"}]}'
            )
        raw = dict(offline._read_source(source))
        plugin = instance(reminder_main, source)
        stale = plugin._storage
        await plugin.initialize()
        try:
            assert selection.selected(source)
            assert (await plugin.api_get_reminders(DM))["plans_enabled"]
            assert jobs(plugin) == (["first"] if raw else [])
            if raw:
                (backup,) = (source / "migration-backups").iterdir()
                assert dict(offline._read_source(backup)) == raw
                assert (await plugin._storage.load())[DM][0]["extension"]["preserved"]
                with pytest.raises(auto.ReminderStorageError):
                    await instance(reminder_main, backup).initialize()
            else:
                assert not (source / "migration-backups").exists()
            if layout == "full":
                assert (await plugin._autonomy_storage.load())["extra"] == 42
                assert (await plugin._delivery_storage.load())[DM][0]["job_id"] == "old"
            with pytest.raises(auto.ReminderStorageError):
                await stale.save({})
            with pytest.raises(store.Conflict):
                await instance(reminder_main, source).initialize()
            await plugin._storage.save({DM: []})
            admin.backup(source, tmp_path / "export")
            assert admin.verify(tmp_path / "export")["reminders"] == 0
            marker = (source / selection.MARKER).read_bytes()
        finally:
            await plugin.terminate()
        again = instance(reminder_main, source)
        await again.initialize()
        try:
            assert not jobs(again)
            assert (await again._storage.load())[DM] == []
            assert dict(offline._read_source(source)) == raw
            assert (source / selection.MARKER).read_bytes() == marker
        finally:
            await again.terminate()

    asyncio.run(run())


@pytest.mark.parametrize(
    "fault", ["backup", "create", "compare", "schedule", "publish", "source_change"]
)
def test_fallback_preserves_writable_json_and_retry_uses_latest(
    source, reminder_main, monkeypatch, fault
):
    async def run():
        plugin = instance(reminder_main, source)
        original = plugin._storage

        def fail(*_args, **_kwargs):
            raise OSError("simulated write failure")

        with monkeypatch.context() as patch:
            if fault == "backup":
                patch.setattr(auto, "_backup", fail)
            elif fault == "create":
                patch.setattr(auto.sql, "create_from_data", fail)
            elif fault == "compare":
                patch.setattr(auto.archive, "snapshot", lambda _db: ({}, {}))
            elif fault == "schedule":
                restore = plugin._restore_jobs

                async def reject_sqlite():
                    if plugin._storage is not original:
                        assert plugin._scheduler.state == 2
                        fail()
                    await restore()

                patch.setattr(plugin, "_restore_jobs", reject_sqlite)
            elif fault == "publish":
                rename = Path.rename

                def deny_marker(path, target):
                    if target == source / selection.MARKER:
                        fail()
                    return rename(path, target)

                patch.setattr(Path, "rename", deny_marker)
            else:
                publish = auto._publish

                def change(folder, stage, raw):
                    path = source / offline.REMINDERS
                    path.write_bytes(path.read_bytes().replace(b"first", b"late"))
                    publish(folder, stage, raw)

                patch.setattr(auto, "_publish", change)
            await plugin.initialize()
        try:
            assert plugin._storage is original and not selection.selected(source)
            assert jobs(plugin) == (["late"] if fault == "source_change" else ["first"])
            with pytest.raises(store.Conflict):
                await instance(reminder_main, source).initialize()
            async with original.modify() as data:
                data[DM][0]["job_id"] = "after-failure"
        finally:
            await plugin.terminate()
        retry = instance(reminder_main, source)
        await retry.initialize()
        try:
            assert selection.selected(source)
            assert jobs(retry) == ["after-failure"]
        finally:
            await retry.terminate()

    asyncio.run(run())


@pytest.mark.parametrize("damage", [None, "database", "source", "source_before_move"])
def test_restart_between_database_and_marker_publication(
    source, reminder_main, monkeypatch, damage
):
    class StopNow(BaseException):
        pass

    async def run():
        rename = Path.rename

        def crash(path, target):
            if target == source / selection.MARKER:
                raise StopNow
            result = rename(path, target)
            if damage == "source_before_move" and target == source / selection.PENDING:
                raise StopNow
            return result

        original = dict(offline._read_source(source))
        with monkeypatch.context() as patch:
            patch.setattr(Path, "rename", crash)
            with pytest.raises(StopNow):
                await instance(reminder_main, source).initialize()
        assert (source / selection.PENDING).is_file()
        path = source / selection.DATABASE
        assert path.is_file() == (damage != "source_before_move")
        assert not (source / selection.MARKER).exists()
        plugin = instance(reminder_main, source)
        if damage:
            if damage == "database":
                path.write_bytes(b"unknown")
            else:
                (source / offline.REMINDERS).rename(source / "displaced")
                original.pop(offline.REMINDERS)
            before = {p: p.read_bytes() for p in source.iterdir() if p.is_file()}
            with pytest.raises(auto.ReminderStorageError):
                await plugin.initialize()
            assert plugin._scheduler is None
            assert before == {
                p: p.read_bytes() for p in source.iterdir() if p.is_file()
            }
        else:
            await plugin.initialize()
            try:
                assert jobs(plugin) == ["first"] and selection.selected(source)
                assert len(list((source / "migration-backups").iterdir())) == 1
            finally:
                await plugin.terminate()
        assert dict(offline._read_source(source)) == original

    asyncio.run(run())


def test_migration_lease_and_cancellation(source, reminder_main, monkeypatch):
    async def run():
        plugin = instance(reminder_main, source)
        entered = asyncio.Event()

        async def wait_for_cancel():
            entered.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(plugin, "_restore_jobs", wait_for_cancel)
        task = asyncio.create_task(plugin.initialize())
        await entered.wait()
        try:
            with pytest.raises(store.Conflict):
                await instance(reminder_main, source).initialize()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not plugin._scheduler.running and not selection.selected(source)
        retry = instance(reminder_main, source)
        await retry.initialize()
        try:
            assert jobs(retry) == ["first"]
        finally:
            await retry.terminate()

    asyncio.run(asyncio.wait_for(run(), timeout=12))


def test_interrupted_json_followup_recovered_before_import(source, reminder_main):
    async def run():
        before = json.loads((source / offline.REMINDERS).read_bytes())
        state = json.loads((source / offline.AUTONOMY).read_bytes())
        after = {DM: [{"job_id": "incomplete", "time": LATER}]}
        (source / offline.REMINDERS).write_text(json.dumps(after))
        pending = source / "followup_pending.json"
        pending.write_text(
            json.dumps(
                {
                    "previous": before,
                    "before_state": storage._digest(state),
                    "before_records": storage._digest(before),
                    "after_records": storage._digest(after),
                }
            )
        )
        plugin = instance(reminder_main, source)
        await plugin.initialize()
        try:
            assert not pending.exists() and jobs(plugin) == ["first"]
            assert selection.selected(source)
            (backup,) = (source / "migration-backups").iterdir()
            assert json.loads((backup / offline.REMINDERS).read_bytes()) == before
        finally:
            await plugin.terminate()

    asyncio.run(run())


def test_committed_database_failure_cannot_fall_back(source, reminder_main):
    async def run():
        plugin = instance(reminder_main, source)
        await plugin.initialize()
        await plugin.terminate()
        path = source / selection.DATABASE
        path.rename(source / "detached")
        other = instance(reminder_main, source)
        with pytest.raises(auto.ReminderStorageError):
            await other.initialize()
        assert other._scheduler is None and not path.exists()

    asyncio.run(run())


@pytest.mark.parametrize("minutes", [120.0, 2.5])
def test_legacy_numeric_interval_survives_migration_and_restart(
    source, reminder_main, minutes
):
    from _events import batch, message

    async def run():
        path = source / offline.REMINDERS
        data = json.loads(path.read_bytes())
        data[DM][0].update(repeat="interval", interval_minutes=minutes)
        path.write_text(json.dumps(data), encoding="utf8")
        original = path.read_bytes()
        service = load_plugin_module("plan_service").PlanService
        event = batch(message(group=None))
        pid = None
        for _ in range(2):
            plugin = instance(reminder_main, source)
            await plugin.initialize()
            try:
                assert selection.selected(source)
                job = plugin._scheduler.get_job("first")
                assert job.trigger.interval.total_seconds() == minutes * 60
                plans = service(plugin)
                if pid is None:
                    pid = await plans.create(event, "旧计划", ["first"])
                task = (await plans.view(event, pid)).tasks[0]
                assert task.as_payload()["interval_minutes"] == minutes
                assert task.status == "scheduled"
                assert path.read_bytes() == original
            finally:
                await plugin.terminate()

    asyncio.run(run())
