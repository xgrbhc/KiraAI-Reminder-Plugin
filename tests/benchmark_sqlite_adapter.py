"""Single-session read/edit medians using synthetic data and isolated storage."""

import asyncio
import logging
import os
import tempfile
from pathlib import Path
from statistics import median
from time import perf_counter

from _loader import load_plugin_module

SAMPLES = 7


def dataset(count):
    return {
        f"Test:dm:{user}": [
            {
                "job_id": f"job-{user}-{index}",
                "content": f"复盘第 {index} 项进展",
                "time": "2099-06-01 08:00",
                "repeat": "none",
                "owner_type": "user",
                "owner_id": str(user),
                "owner_adapter_name": "Test",
            }
            for index in range(100)
        ]
        for user in range(count)
    }


async def timed(operation):
    # Measure delay to the first ready callback, not the longest stall in the operation.
    loop = asyncio.get_running_loop()
    tick = loop.create_future()
    loop.call_soon(lambda: tick.set_result(perf_counter()))
    start = perf_counter()
    result = await operation()
    elapsed = perf_counter() - start
    return result, 1000 * elapsed, 1000 * ((await tick) - start)


async def measure(count, name, store, select):
    sid = f"Test:dm:{count // 2}"
    expected = dataset(count)
    await store.save(dataset(count))
    samples = []

    async def read():
        return (await select(sid).load())[sid]

    async def edit():
        async with select(sid).modify() as doc:
            doc[sid][0]["content"] = updated

    for iteration in range(SAMPLES + 1):
        rows, read_ms, read_lag = await timed(read)
        assert rows == expected[sid]
        updated = f"进展更新 {iteration}"
        _, edit_ms, edit_lag = await timed(edit)
        expected[sid][0]["content"] = updated
        # Verify the complete state outside both timed intervals.
        assert await store.load() == expected
        if iteration:
            samples.append((read_ms, edit_ms, read_lag, edit_lag))
    medians = " ".join(
        f"{median(column):10.3f}" for column in zip(*samples, strict=True)
    )
    print(f"{count:8d} {name:7s} {medians}")


async def benchmark():
    json_store = load_plugin_module("storage").ReminderStorage
    sqlite_store = load_plugin_module("sqlite_store").SQLiteStore
    print(f"100 tasks/session, 1 warm-up, {SAMPLES} samples, medians in ms")
    print("sessions backend    read_ms    edit_ms   read_lag   edit_lag")
    for count in (1, 10, 100):
        root = Path("data") / str(count)
        root.mkdir()
        reminders = json_store(root / "reminders.json")
        await measure(count, "JSON", reminders, lambda _, store=reminders: store)
        db = await sqlite_store.create(root / "isolated.sqlite3")
        try:
            await measure(count, "SQLite", db.reminders, db.reminders.for_session)
        finally:
            await db.close()


if __name__ == "__main__":
    previous = Path.cwd()
    with tempfile.TemporaryDirectory(prefix="reminder-adapter-bench-") as runtime:
        os.chdir(runtime)
        try:
            Path("data").mkdir()
            asyncio.run(benchmark())
        finally:
            logging.shutdown()
            os.chdir(previous)
