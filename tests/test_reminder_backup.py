"""Exercise the operator entry point with private, synthetic plugin directories."""

import asyncio
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest
from _loader import PLUGIN_DIR, load_plugin_module
from test_plan_scheduling import personal, plans
from test_sqlite_integration import DM
from test_storage_selection import json_source as json_source
from test_storage_selection import snapshot

admin = load_plugin_module("reminder_backup")
selection = admin.selection
archive = admin.archive
offline = admin.offline


@pytest.fixture
def active(source, tmp_path):
    asyncio.run(
        selection.activate(source, snapshot(source, tmp_path), tmp_path / "initial")
    )
    return source


def test_export_folder_never_loads_as_a_live_json_store(
    active, tmp_path, reminder_main
):
    async def run():
        saved = tmp_path / "initial"
        original = archive.read_backup(saved)
        plugin = reminder_main.ReminderPlugin(
            SimpleNamespace(get_plugin_data_dir=lambda: saved), {}
        )
        try:
            with pytest.raises(admin.ReminderStorageError, match="备份"):
                await plugin.initialize()
            assert not plugin._scheduler
        finally:
            await plugin.terminate()
        assert archive.read_backup(saved) == original

    asyncio.run(run())


def test_paused_plan_round_trip_uses_real_startup_and_keeps_next_run(
    source, tmp_path, reminder_main
):
    (source / offline.REMINDERS).write_bytes(b"{}")
    saved, restored, fallback = (
        tmp_path / name for name in ("saved", "restored", "fallback")
    )

    async def start(folder):
        plugin = reminder_main.ReminderPlugin(
            SimpleNamespace(get_plugin_data_dir=lambda: folder), {}
        )
        await plugin.initialize()
        return plugin

    def jobs(plugin):
        return {j.id: j.next_run_time for j in plugin._scheduler.get_jobs()}

    async def run():
        await selection.activate(
            source, snapshot(source, tmp_path), tmp_path / "initial"
        )
        plugin = await start(source)
        try:
            user, service, pid, keys = await personal(plugin)
            await plugin.pause_reminder(user, keys[0])
            await service.pause(user, pid, 1)
            expected = jobs(plugin)
            assert set(expected) == {keys[2]}
            report = await asyncio.to_thread(admin.backup, source, saved)
            assert report["paused_plans"] == 1 and report["members"] == 2
            assert await service.view(user, pid)
            assert jobs(plugin) == expected
        finally:
            await plugin.terminate()
        assert admin.verify(saved)["reminders"] == 3
        admin.restore(saved, restored)
        admin.restore(saved, fallback, fallback=True)
        assert dict(offline._read_source(restored)) == dict(
            offline._read_source(fallback)
        )
        assert not selection.selected(fallback)
        admin.backup(restored, tmp_path / "second")
        assert archive.read_backup(saved) == archive.read_backup(tmp_path / "second")
        plugin = await start(restored)
        try:
            assert jobs(plugin) == expected
            service = plans.PlanService(plugin)
            view = await service.view(user, pid)
            assert view.plan.paused and view.plan.revision == 2
            assert view.tasks[0].pause_reasons == ("manual", "plan")
            await service.resume(user, pid, 2)
            assert set(jobs(plugin)) == set(keys[1:])
        finally:
            await plugin.terminate()
        plugin = await start(fallback)
        try:
            assert jobs(plugin) == expected
            assert "plans_enabled" not in await plugin.api_get_reminders(DM)
        finally:
            await plugin.terminate()

    asyncio.run(run())


def test_backup_releases_reader_before_disk_writes_and_keeps_one_version(
    active, tmp_path, monkeypatch
):
    original = archive.write_backup

    def write_after_update(*args):
        with admin.sql.transaction(active / selection.DATABASE, write=True) as db:
            db.execute(
                "UPDATE entries SET payload=? WHERE job_id='first'",
                (json.dumps({"job_id": "first", "content": "updated"}),),
            )
            db.execute("UPDATE store_state SET version=version+1")
        original(*args)

    saved = tmp_path / "saved"
    with monkeypatch.context() as patch:
        patch.setattr(archive, "write_backup", write_after_update)
        report = admin.backup(active, saved)
    assert archive.read_backup(saved) == archive.read_backup(tmp_path / "initial")
    assert (
        admin.backup(active, tmp_path / "later")["source_revision"]
        == report["source_revision"] + 1
    )
    assert archive.read_backup(tmp_path / "later") != archive.read_backup(saved)


def test_pending_or_unverified_database_cannot_publish_backup(active, tmp_path):
    for pending in (1, 0):
        with admin.sql.transaction(active / selection.DATABASE, write=True) as db:
            db.execute("UPDATE store_state SET pending=?", (pending,))
        if not pending:
            (active / selection.MARKER).write_bytes(b"{}")
        with pytest.raises(admin.ReminderStorageError):
            admin.backup(active, tmp_path / "saved")
        assert not (tmp_path / "saved").exists()


@pytest.mark.parametrize("fallback", [False, True])
def test_partial_recovery_never_boots_as_json(active, tmp_path, monkeypatch, fallback):
    saved = tmp_path / "initial"
    target = tmp_path / "interrupted"
    write = archive._write

    def interrupt(path, raw):
        if path.name == offline.AUTONOMY:
            raise OSError("simulated interruption")
        write(path, raw)

    monkeypatch.setattr(archive, "_write", interrupt)
    with pytest.raises(OSError):
        admin.restore(saved, target, fallback=fallback)
    with pytest.raises(admin.ReminderStorageError):
        selection.selected(target)
    with pytest.raises(FileExistsError):
        admin.restore(saved, target)
    with pytest.raises(FileExistsError):
        admin.restore(saved, active)
    with pytest.raises(admin.RecoveryError):
        admin.restore(saved, saved / "nested")
    assert selection.selected(active) and admin.verify(saved)


def test_checksum_valid_but_conflicting_ids_cannot_be_activated(active, tmp_path):
    docs, links = archive.read_backup(tmp_path / "initial")
    rows = json.loads(docs[offline.REMINDERS])
    rows["QQ:dm:another"] = rows[DM]
    docs[offline.REMINDERS] = offline._encode(rows).encode()
    saved = tmp_path / "conflict"
    archive.write_backup(saved, docs, links)
    with pytest.raises(admin.ReminderStorageError):
        admin.restore(saved, tmp_path / "target")
    assert not (tmp_path / "target").exists()


def test_cli_reports_only_counts_and_rejects_tampered_input(active, tmp_path):
    def invoke(*args):
        return subprocess.run(
            [sys.executable, "-B", PLUGIN_DIR / "reminder_backup.py", *args],
            capture_output=True,
            encoding="utf8",
            cwd=tmp_path,
        )

    async def seed():
        store = await selection.open_selected(active)
        try:
            await store.autonomy.save({"sessions": {DM: {"intents": [{"id": "test"}]}}})
            await store.deliveries.save(
                {DM: [{"status": "awaiting_llm", "job_id": "first"}]}
            )
        finally:
            await store.close()

    asyncio.run(seed())
    saved = tmp_path / "完整备份"
    result = invoke("backup", active, saved)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["reminders"] == report["intents"] == report["awaiting_llm"] == 1
    assert DM not in result.stdout
    assert invoke("verify", saved).returncode == 0
    for command in ("restore", "fallback"):
        target = tmp_path / command
        assert invoke(command, saved, target).returncode == 0
        assert selection.selected(target) == (command == "restore")
        assert dict(offline._read_source(target)) == archive.read_json_fallback(saved)
    assert admin.backup(tmp_path / "restore", tmp_path / "again")["awaiting_llm"] == 1
    assert archive.read_backup(tmp_path / "again") == archive.read_backup(saved)
    (saved / offline.REMINDERS).write_bytes(b"{}")
    result = invoke("restore", saved, tmp_path / "target")
    assert result.returncode and "FAILED" in result.stderr
    assert DM not in result.stderr and not (tmp_path / "target").exists()
