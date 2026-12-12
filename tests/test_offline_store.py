"""Exercise migration and recovery on disposable files only."""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest
from _loader import PLUGIN_DIR, load_plugin_module

store = load_plugin_module("offline_store")
SID = "Adapter:dm:alice"


@pytest.fixture
def paths(tmp_path):
    source = tmp_path / "input"
    source.mkdir()
    reminder = {"job_id": "one", "time": "2099-02-03 13:24", "paused": True,
                "owner_id": "alice", "unknown": ["🍀", None, 3.0, True]}
    receipt = {"job_id": "one", "reminder": reminder, "status": "unknown"}
    data = {
        store.REMINDERS: {SID: [reminder, {}, {"job_id": ""}], "empty": [], "another": [reminder]},
        store.AUTONOMY: {"v": 5, "sessions": {SID: {"intents": [{"name": "复习"}]}}, "more": {}},
        "delivery_state.json": {SID: [receipt, receipt]},
    }
    for name, value in data.items():
        (source / name).write_bytes(json.dumps(value, ensure_ascii=False, indent=4).encode())
    return source, tmp_path / "output"


def snapshot(folder):
    return {path.name: path.read_bytes() for path in folder.iterdir()}


def test_round_trip_preserves_order_backups_and_duplicate_receipts(paths):
    source, output = paths
    original = snapshot(source)
    store.rehearse(source, output)
    store.verify(output)
    assert original == snapshot(source) == snapshot(output / "backup")
    assert snapshot(output / "restored") == {
        name: json.dumps(json.loads(raw), ensure_ascii=False, separators=(",", ":")).encode()
        for name, raw in original.items()
    }
    with pytest.raises(FileExistsError):
        store.rehearse(source, output)
    with pytest.raises(ValueError):
        store.rehearse(source, source / "nested")
    store.verify(output)


def test_standalone_cli_needs_no_host_or_live_paths(tmp_path):
    source = tmp_path / "旧 状态"
    source.mkdir()
    (source / store.AUTONOMY).write_bytes(b'{"v":1}')
    output = tmp_path / "含 # % 的路径"
    cmd = [sys.executable, "-S", str(PLUGIN_DIR / "offline_store.py"), str(output)]
    subprocess.run([*cmd, "--source", str(source)], cwd=tmp_path, check=True)
    result = subprocess.run(cmd, cwd=tmp_path, check=True, capture_output=True)
    assert b"reminders.json: absent" in result.stdout
    assert subprocess.run([*cmd, "--require-all"], cwd=tmp_path).returncode != 0
    with pytest.raises(store.ReminderStorageError):
        store.rehearse(source, tmp_path / "strict", require_all=True)
    assert snapshot(output / "restored") == snapshot(source)
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize(("name", "content"), [
    ("followup_pending.json", b"{}"),
    (store.REMINDERS, b'{"sid": [{"job_id":"a"}, {"job_id":"a"}]}'),
    (store.REMINDERS, b'{"sid": [], "sid": []}'),
    (store.REMINDERS, b'{"sid": [{"value":NaN}]}'),
    (store.REMINDERS, b'{"sid": [{"value":1e-400}]}'),
    (store.REMINDERS, b'{"sid": [{"value":0.123456789012345678901}]}'),
    (store.REMINDERS, b"[]"),
    (store.REMINDERS, b"{"),
    (store.AUTONOMY, b'{"sessions":{"sid":{"intents":{}}}}'),
    ("delivery_state.json", b'{"sid":[{"reminder":false}]}'),
])
def test_bad_or_pending_input_never_publishes(paths, name, content):
    source, output = paths
    (source / name).write_bytes(content)
    original = snapshot(source)
    with pytest.raises((store.ReminderStorageError, ValueError)):
        store.rehearse(source, output)
    assert original == snapshot(source)
    assert not (output / "READY").exists()
    with pytest.raises(store.ReminderStorageError):
        store.verify(output)


@pytest.mark.parametrize("target", ["backup", "restored", "index", "record", "version", "attrs", "root"])
def test_drift_is_detected_after_reopening(paths, target):
    source, output = paths
    store.rehearse(source, output)
    if target in {"backup", "restored"}:
        (output / target / store.AUTONOMY).write_bytes(b"{}")
    else:
        with closing(sqlite3.connect(output / "snapshot.sqlite3")) as db, db:
            db.execute({
                "index": "UPDATE entries SET job_id='changed' WHERE job_id IS NOT NULL",
                "record": "UPDATE entries SET payload='{}' WHERE job_id IS NULL",
                "version": "PRAGMA user_version=2",
                "attrs": "UPDATE sessions SET attributes='{}' WHERE document='reminders.json'",
                "root": """UPDATE documents SET root='{"empty":[]}' WHERE name='reminders.json'""",
            }[target])
    with pytest.raises(store.ReminderStorageError):
        store.verify(output)


def test_interrupted_import_rolls_back_schema_and_records(paths, monkeypatch):
    source, output = paths
    original = snapshot(source)
    insert = store._insert

    def fail(db, name, raw):
        insert(db, name, raw)
        if name == store.AUTONOMY:
            raise OSError("disk full")

    monkeypatch.setattr(store, "_insert", fail)
    with pytest.raises(OSError):
        store.rehearse(source, output)
    with closing(sqlite3.connect(output / "snapshot.sqlite3")) as db:
        assert db.execute("SELECT name FROM sqlite_master").fetchall() == []
    assert not (output / "READY").exists()
    assert original == snapshot(source) == snapshot(output / "backup")


def test_incomplete_export_is_never_ready(paths, monkeypatch):
    source, output = paths
    original = snapshot(source)
    write = type(output).write_bytes

    def fail(path, raw):
        if path == output / "restored" / store.AUTONOMY:
            raise OSError("disk full")
        return write(path, raw)

    monkeypatch.setattr(type(output), "write_bytes", fail)
    with pytest.raises(OSError):
        store.rehearse(source, output)
    with pytest.raises(store.ReminderStorageError):
        store.verify(output)
    assert original == snapshot(source) == snapshot(output / "backup")


def test_source_changed_during_round_trip(paths, monkeypatch):
    source, output = paths
    export = store._verified_export

    def change(workspace):
        (source / store.REMINDERS).write_bytes(b'{"updated":[]}')
        return export(workspace)

    monkeypatch.setattr(store, "_verified_export", change)
    with pytest.raises(store.ReminderStorageError, match="变化"):
        store.rehearse(source, output)
    assert not (output / "READY").exists()
    assert (source / store.REMINDERS).read_bytes() == b'{"updated":[]}'
    assert (source / store.REMINDERS).read_bytes() != (output / "backup" / store.REMINDERS).read_bytes()
