"""Stress one large session and independent plans across many sessions.

Run in an isolated Python environment with the host on PYTHONPATH. JSON is
the ungrouped baseline. SQLite plans never span owners or sessions. A run
labelled "other" groups only tasks outside the session being edited.
"""

import asyncio
import logging
import os
import tempfile
from copy import deepcopy
from pathlib import Path
from statistics import median

from _loader import load_plugin_module
from benchmark_sqlite_adapter import dataset, timed

SID = "Test:dm:0"
SAMPLES = 5


def tasks(total, dense):
    rows = dataset(total // 100)
    if dense:
        return {
            SID: [dict(row, owner_id="0") for group in rows.values() for row in group]
        }
    return rows


def plans_for(rows, grouping):
    plans, members = [], []
    for sid, records in rows.items():
        if grouping == "none" or (grouping == "other" and sid == SID):
            continue
        plans.append(
            {
                "sid": sid,
                "id": "plan",
                "title": "复盘",
                "revision": 1,
                "owner_type": "user",
                "owner_id": records[0]["owner_id"],
            }
        )
        members.extend(
            {
                "sid": sid,
                "plan_id": "plan",
                "job_id": row["job_id"],
                "document": "reminders.json",
            }
            for row in records
        )
    return {"plans": plans, "members": members}


async def measure(rows, store, view, label):
    expected = deepcopy(rows)
    reads, edits = [], []

    async def edit():
        async with view.modify() as doc:
            doc[SID][0]["content"] = update

    for iteration in range(SAMPLES + 1):
        loaded, read_ms, _ = await timed(view.load)
        assert loaded[SID] == expected[SID]
        if view is not store:
            assert set(loaded) == {SID}
        update = f"复盘进展 {iteration}"
        _, edit_ms, _ = await timed(edit)
        expected[SID][0]["content"] = update
        if iteration:
            reads.append(read_ms)
            edits.append(edit_ms)

    # Check the final write, all unaffected tasks and original session order.
    saved = await store.load()
    assert saved == expected and list(saved) == list(expected)
    print(f"{label:15s} {median(reads):10.3f} {median(edits):10.3f}", flush=True)


async def benchmark():
    adapter = load_plugin_module("sqlite_store")
    storage = load_plugin_module("storage")
    print(f"1 warm-up, {SAMPLES} samples, medians in ms")
    print("backend/group      read_ms    edit_ms")
    for total in (1_000, 10_000):
        for dense in (True, False):
            rows = tasks(total, dense)
            root = Path("data") / f"{total}-{len(rows)}"
            root.mkdir()
            print(f"{total} tasks, {len(rows)} sessions, {len(rows[SID])} in target")
            baseline = storage.ReminderStorage(root / "reminders.json")
            await baseline.save(rows)
            await measure(rows, baseline, baseline, "JSON")
            for grouping in ("none", "all") if dense else ("none", "other", "all"):
                path = (root / f"{grouping}.sqlite3").resolve()
                db = await adapter.SQLiteStore.create(path)
                try:
                    await db.reminders.save(rows)
                finally:
                    await db.close()
                plans = plans_for(rows, grouping)
                with adapter.sql.transaction(path, write=True) as conn:
                    adapter.sqlite_backup.insert_plans(conn, plans)
                db = await adapter.SQLiteStore.open(path)
                try:
                    await measure(
                        rows,
                        db.reminders,
                        db.reminders.for_session(SID),
                        f"SQLite/{grouping}",
                    )
                finally:
                    await db.close()
                with adapter.sql.transaction(path) as conn:
                    assert conn.execute("PRAGMA integrity_check").fetchall() == [
                        ("ok",)
                    ]
                    assert not conn.execute("PRAGMA foreign_key_check").fetchone()
                    assert adapter.sqlite_backup.read_plans(conn) == plans


if __name__ == "__main__":
    previous = Path.cwd()
    with tempfile.TemporaryDirectory(prefix="reminder-sqlite-scale-") as runtime:
        os.chdir(runtime)
        try:
            Path("data").mkdir()
            asyncio.run(benchmark())
        finally:
            logging.shutdown()
            os.chdir(previous)
