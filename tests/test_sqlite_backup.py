"""Check rollback data and plan ownership using only in-memory databases."""

import hashlib
import json
import sqlite3
from contextlib import closing

import pytest
from _loader import load_plugin_module

backup = load_plugin_module("sqlite_backup")
store = load_plugin_module("offline_store")
preview = load_plugin_module("plan_preview")
SID = "QQ:gm:one"
OTHER = "QQ:gm:two"
RECEIPTS = "delivery_state.json"


def initialize(db, documents):
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript(store.SCHEMA + "COMMIT;" + preview.SCHEMA)
    db.execute("BEGIN IMMEDIATE")
    for name, raw in documents.items():
        store._insert(db, name, raw)


@pytest.fixture
def database():
    user = {
        "job_id": "a",
        "owner_id": "alice",
        "owner_type": "user",
        "owner_adapter_name": "QQ",
    }
    bot = dict(user, job_id="b", owner_type="bot", owner_id="bot:QQ:42")
    documents = {
        store.REMINDERS: {SID: [user, bot, {}], OTHER: [dict(user, owner_id="bob")]},
        store.AUTONOMY: {"v": 2, "sessions": {SID: {"intents": []}}},
        RECEIPTS: {SID: [{"job_id": "a", "reminder": user, "status": "pending"}]},
    }
    with closing(sqlite3.connect(":memory:")) as db:
        initialize(
            db, {name: json.dumps(data).encode() for name, data in documents.items()}
        )
        db.executemany(
            "INSERT INTO plans VALUES (?,?,?,?,?,?)",
            [
                (SID, "p", "user", "alice", "准备答辩", 3),
                (SID, "q", "bot", "bot:QQ:42", "回顾", 7),
                (OTHER, "p", "user", "bob", "空计划", 1),
            ],
        )
        db.executemany(
            "INSERT INTO members(sid,plan_id,job_id) VALUES (?,?,?)",
            [
                (SID, "p", "a"),
                (SID, "q", "b"),
            ],
        )
        db.commit()
        db.execute("BEGIN")
        yield db


def test_latest_observed_state_and_plan_relationships_survive_two_exports(
    database, tmp_path
):
    row = database.execute(
        "SELECT payload FROM entries WHERE sid=? AND job_id='a'", (SID,)
    ).fetchone()
    latest = dict(json.loads(row[0]), content="🌱", extra=[None, 1.0, True])
    database.execute(
        "UPDATE entries SET payload=? WHERE sid=? AND job_id='a'",
        (store._encode(latest), SID),
    )
    database.execute(
        "UPDATE sessions SET attributes=? WHERE document=?",
        ('{"intents":[{"id":"new"}]}', store.AUTONOMY),
    )
    database.execute(
        "UPDATE entries SET payload=? WHERE document=?",
        ('{"status":"failed"}', RECEIPTS),
    )
    database.execute("UPDATE plans SET revision=revision+1 WHERE id='q'")
    database.commit()
    database.execute("PRAGMA query_only=ON")
    database.execute("BEGIN")
    first, second = tmp_path / "before", tmp_path / "after"
    backup.export_backup(database, first)
    assert database.in_transaction
    docs, plans = backup.read_backup(first)
    assert set(docs) == set(store.FILES)
    assert json.loads(docs[store.REMINDERS])[SID][0] == latest
    assert json.loads(docs[store.AUTONOMY]) == {
        "v": 2,
        "sessions": {SID: {"intents": [{"id": "new"}]}},
    }
    assert json.loads(docs[RECEIPTS])[SID] == [{"status": "failed"}]
    assert plans == backup.read_plans(database)
    assert [p["revision"] for p in plans["plans"]] == [3, 8, 1]
    with closing(sqlite3.connect(":memory:")) as restored:
        initialize(restored, docs)
        backup.insert_plans(restored, plans)
        assert restored.in_transaction
        restored.commit()
        restored.execute("BEGIN")
        backup.export_backup(restored, second)
        assert backup.read_backup(second) == (docs, plans)
    with pytest.raises(FileExistsError):
        backup.export_backup(database, first)
    assert backup.read_backup(first) == (docs, plans)


@pytest.mark.parametrize(
    "name", [*store.FILES, "plans.json", "manifest.json", "followup_pending.json"]
)
def test_modified_or_unexpected_file_rejected(database, tmp_path, name):
    target = tmp_path / "export"
    backup.export_backup(database, target)
    (target / name).write_bytes(b"{}")
    with pytest.raises(store.ReminderStorageError):
        backup.read_backup(target)


def test_interrupted_export_is_not_ready_or_reused(database, tmp_path, monkeypatch):
    target = tmp_path / "partial"
    original = backup._write

    def interrupt(path, raw):
        original(path, raw)
        if path.name == "manifest.tmp":
            raise OSError("disk full")

    monkeypatch.setattr(backup, "_write", interrupt)
    with pytest.raises(OSError):
        backup.export_backup(database, target)
    assert not (target / "manifest.json").exists()
    with pytest.raises(store.ReminderStorageError):
        backup.read_backup(target)
    with pytest.raises(FileExistsError):
        backup.export_backup(database, target)


def test_malformed_manifest_is_a_storage_failure(database, tmp_path):
    target = tmp_path / "broken"
    backup.export_backup(database, target)
    (target / "manifest.json").write_bytes(b"{")
    with pytest.raises(store.ReminderStorageError):
        backup.read_backup(target)


def test_backup_requires_callers_transaction_and_new_directory(database, tmp_path):
    plans = backup.read_plans(database)
    database.commit()
    with pytest.raises(RuntimeError):
        backup.export_backup(database, tmp_path / "data")
    with pytest.raises(RuntimeError):
        backup.insert_plans(database, plans)
    database.execute("BEGIN")
    with pytest.raises(FileExistsError):
        backup.export_backup(database, tmp_path)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("table", "i", "change"),
    [
        ("plans", 0, {"owner_id": "bob"}),
        ("plans", 0, {"owner_type": "web"}),
        ("plans", 0, {"revision": True}),
        ("plans", 2, {"revision": 0}),
        ("plans", 2, {"sid": "invalid"}),
        ("plans", 2, {"owner_type": "bot", "owner_id": "bot:Other:123"}),
        ("members", 1, {"document": RECEIPTS}),
        ("members", 0, {"plan_id": "missing"}),
        ("members", 0, {"job_id": "missing"}),
        ("members", 1, {"job_id": "a", "plan_id": "p"}),
        ("members", 1, {"sid": OTHER}),
    ],
)
def test_reject_bad_sidecar_even_with_updated_checksum(
    database, tmp_path, table, i, change
):
    target = tmp_path / "export"
    backup.export_backup(database, target)
    docs, plans = backup.read_backup(target)
    plans[table][i].update(change)
    raw = store._encode(plans).encode()
    (target / "plans.json").write_bytes(raw)
    path = target / "manifest.json"
    manifest = json.loads(path.read_bytes())
    manifest["sha256"]["plans.json"] = hashlib.sha256(raw).hexdigest()
    path.write_bytes(store._encode(manifest).encode())
    with pytest.raises(store.ReminderStorageError):
        backup.read_backup(target)
    with closing(sqlite3.connect(":memory:")) as restored:
        initialize(restored, docs)
        with pytest.raises(store.ReminderStorageError):
            backup.insert_plans(restored, plans)
        assert restored.in_transaction
        assert backup.read_plans(restored) == {"plans": [], "members": []}


def test_late_insert_conflict_does_not_partially_restore(database):
    plans = backup.read_plans(database)
    database.execute("DELETE FROM plans WHERE sid=?", (SID,))
    original = backup.read_plans(database)
    with pytest.raises(sqlite3.IntegrityError):
        backup.insert_plans(database, plans)
    assert database.in_transaction
    assert backup.read_plans(database) == original


def test_owner_drift_in_database_blocks_export(database, tmp_path):
    database.execute(
        "UPDATE entries SET payload=? WHERE sid=? AND job_id='a'",
        (
            '{"job_id":"a","owner_type":"user","owner_id":"alice","owner_adapter_name":"Other"}',
            SID,
        ),
    )
    with pytest.raises(store.ReminderStorageError):
        backup.validate_plans(database)
    with pytest.raises(store.ReminderStorageError):
        backup.export_backup(database, tmp_path / "blocked")
    assert not (tmp_path / "blocked" / "manifest.json").exists()
