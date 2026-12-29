"""Storage transitions through normal plugin startup."""

import asyncio
import json

import pytest
from _events import DM, LATER, personal
from _loader import load_plugin_module

auto = load_plugin_module("automatic_migration")
admin = load_plugin_module("reminder_backup")
selection = auto.selection


@pytest.fixture
def source(tmp_path):
    folder = tmp_path / "legacy"
    folder.mkdir()
    record = {
        "job_id": "first",
        "creator_id": "alice",
        "content": "答辩",
        "time": LATER,
        "repeat": "interval",
        "interval_minutes": 2.5,
        "extension": {"preserved": True},
    }
    (folder / auto.offline.REMINDERS).write_text(
        json.dumps({DM: [record]}), encoding="utf8"
    )
    return folder


def test_legacy_migration_keeps_original_backup_and_schedule(running, source):
    async def run():
        path = source / auto.offline.REMINDERS
        raw = path.read_bytes()
        async with running(folder=source) as plugin:
            assert selection.selected(source)
            (backup,) = (source / "migration-backups").iterdir()
            assert (backup / path.name).read_bytes() == raw == path.read_bytes()
            assert (await plugin._storage.load())[DM][0]["extension"]["preserved"]
        async with running(folder=source) as reopened:
            assert (
                reopened._scheduler.get_job("first").trigger.interval.total_seconds()
                == 150
            )
            assert path.read_bytes() == raw

    asyncio.run(run())


def test_backup_failure_falls_back_and_retry_reads_latest_json(
    running, source, monkeypatch
):
    def fail(*args, **kwargs):
        raise OSError("backup unavailable")

    async def run():
        with monkeypatch.context() as patch:
            patch.setattr(auto, "_backup", fail)
            async with running(folder=source) as plugin:
                assert not selection.selected(source)
                assert plugin._scheduler.get_job("first")
                async with plugin._storage.modify() as data:
                    data[DM][0]["content"] = "回退后新内容"
        async with running(folder=source) as retry:
            assert selection.selected(source)
            assert (await retry._storage.load())[DM][0]["content"] == "回退后新内容"

    asyncio.run(run())


def test_missing_active_database_never_replays_legacy_json(running, source):
    async def run():
        async with running(folder=source):
            assert selection.selected(source)
        path = source / selection.DATABASE
        path.rename(source / "detached")
        with pytest.raises(auto.ReminderStorageError):
            async with running(folder=source):
                pytest.fail("Stale JSON must never be scheduled")
        assert not path.exists()

    asyncio.run(run())


def test_restore_preserves_plan_and_manual_pause(running, tmp_path):
    source, saved, restored = (
        tmp_path / name for name in ("active", "backup", "restored")
    )
    source.mkdir()

    async def run():
        async with running(folder=source) as plugin:
            user, groups, pid, keys = await personal(plugin)
            await plugin.pause_reminder(user, keys[0])
            await groups.pause(user, pid, 1)
            expected = plugin._scheduler.get_job(keys[2]).next_run_time
            report = await asyncio.to_thread(admin.backup, source, saved)
            assert report["paused_plans"] == 1 and report["members"] == 2
        assert admin.verify(saved)["reminders"] == 3
        admin.restore(saved, restored)
        async with running(folder=restored) as plugin:
            (only,) = plugin._scheduler.get_jobs()
            assert only.id == keys[2] and only.next_run_time == expected
            groups = load_plugin_module("plan_service").PlanService(plugin)
            view = await groups.view(user, pid)
            assert view.plan.paused and view.plan.revision == 2
            assert view.tasks[0].pause_reasons == ("manual", "plan")
            await groups.resume(user, pid, 2)
            assert {job.id for job in plugin._scheduler.get_jobs()} == set(keys[1:])

    asyncio.run(run())
