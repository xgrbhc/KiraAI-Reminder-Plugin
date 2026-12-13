"""Check the full cutover from a stopped JSON directory without touching live data."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from _events import batch, message
from _loader import load_plugin_module
from rehearse_migration import check
from test_sqlite_integration import DM, LATER

selection = load_plugin_module("storage_selection")
store = load_plugin_module("sqlite_store")
offline = selection.offline


@pytest.fixture(name="source")
def json_source(tmp_path):
    folder = tmp_path / "plugin_data"
    folder.mkdir()
    for name, data in zip(
        offline.FILES,
        (
            {
                DM: [
                    {
                        "time": LATER,
                        "content": "答辩",
                        "job_id": "first",
                        "creator_id": "alice",
                        "extension": {"preserved": True},
                    }
                ]
            },
            {"sessions": {}},
            {DM: []},
        ),
        strict=True,
    ):
        (folder / name).write_text(json.dumps(data, indent=2), encoding="utf8")
    return folder


def snapshot(source, tmp_path):
    target = tmp_path / "trial"
    offline.rehearse(source, target, require_all=True)
    return target


def test_rehearsal_does_not_modify_source(source, tmp_path):
    before = dict(offline._read_source(source))
    result = asyncio.run(check(source, tmp_path))
    assert result["reminders"] == result["scheduled"] == 1
    assert dict(offline._read_source(source)) == before
    assert not selection.selected(source)


def test_real_constructor_uses_one_backend_across_reloads(
    source, tmp_path, reminder_main
):
    async def run():
        ctx = SimpleNamespace(get_plugin_data_dir=lambda: source)
        stale = reminder_main.ReminderPlugin(ctx, {})
        original = dict(offline._read_source(source))
        trial = snapshot(source, tmp_path)
        await selection.activate(source, trial, tmp_path / "initial")
        with pytest.raises(store.ReminderStorageError):
            await selection.activate(source, trial, tmp_path / "duplicate")
        with pytest.raises(store.ReminderStorageError):
            await stale._storage.save({})
        for count in (1, 2):
            plugin = reminder_main.ReminderPlugin(ctx, {})
            await plugin.initialize()
            try:
                db = plugin._storage.backend
                assert (
                    db
                    is plugin._autonomy_storage.backend
                    is plugin._delivery_storage.backend
                )
                assert (await plugin.api_get_reminders(DM))["plans_enabled"]
                assert len(plugin._scheduler.get_jobs()) == count
                if count == 1:
                    await plugin.set_reminder(batch(message(group=None)), "复盘", LATER)
                else:
                    await db.export(tmp_path / "latest")
            finally:
                await plugin.terminate()
        fallback = store.sqlite_backup.read_json_fallback(tmp_path / "latest")
        reminders = json.loads(fallback[offline.REMINDERS])[DM]
        assert (
            reminders[0]["extension"]["preserved"] and reminders[1]["content"] == "复盘"
        )
        assert original == dict(offline._read_source(source))

    asyncio.run(run())


@pytest.mark.parametrize(
    "fault", ["missing_db", "missing_marker", "corrupt_marker", "json_edit", "pending"]
)
def test_ambiguous_selection_never_silently_falls_back(
    source, tmp_path, reminder_main, fault
):
    async def run():
        await selection.activate(
            source, snapshot(source, tmp_path), tmp_path / "initial"
        )
        marker = source / selection.MARKER
        if fault == "missing_db":
            (source / selection.DATABASE).rename(tmp_path / "moved.db")
        elif fault == "missing_marker":
            marker.rename(tmp_path / "old-marker")
        elif fault == "corrupt_marker":
            marker.write_bytes(b"{}")
        elif fault == "pending":
            (source / "followup_pending.json").write_bytes(b"{}")
        else:
            (source / offline.AUTONOMY).write_bytes(b"{}")
        plugin = reminder_main.ReminderPlugin(
            SimpleNamespace(get_plugin_data_dir=lambda: source), {}
        )
        with pytest.raises(store.ReminderStorageError):
            await plugin.initialize()
        assert not plugin._scheduler

    asyncio.run(run())


def test_stale_snapshot_rejected_before_database_creation(source, tmp_path):
    trial = snapshot(source, tmp_path)
    (source / offline.REMINDERS).write_bytes(b"{}")
    with pytest.raises(store.ReminderStorageError):
        asyncio.run(selection.activate(source, trial, tmp_path / "initial"))
    assert not selection.selected(source)
