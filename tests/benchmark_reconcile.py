"""Offline median time for session reconciliation with matching one-shot receipts."""

import asyncio
import logging
import os
import statistics
import tempfile
import time
from pathlib import Path

from _loader import load_plugin_module


async def benchmark():
    delivery = load_plugin_module("delivery")
    reminders = delivery.ReminderStorage(Path("data/reminders.json"))
    ledger = delivery.ReminderStorage(Path("data/delivery_state.json"))
    tracker = delivery.DeliveryTracker(ledger, reminders)
    sid = "Test:dm:actor"
    for count in (100, 1000, 3000):
        records = [
            dict(job_id=str(i), content="task", time="2000-05-01 07:00", repeat="none")
            for i in range(count)
        ]
        await reminders.save({sid: records})
        await ledger.save({sid: [
            dict(reminder=item, job_id=item["job_id"], delivery_id="d" + item["job_id"], status="unconfirmed")
            for item in records
        ]})
        samples = []
        for _ in range(6):
            start = time.perf_counter()
            await tracker.reconcile(session_id=sid)
            samples.append(1000 * (time.perf_counter() - start))
        assert len((await ledger.load())[sid]) == count
        print(f"{count} records: {statistics.median(samples[1:]):.2f} ms")


if __name__ == "__main__":
    previous = Path.cwd()
    with tempfile.TemporaryDirectory(prefix="reminder-bench-") as runtime:
        os.chdir(runtime)
        try:
            Path("data").mkdir()
            asyncio.run(benchmark())
        finally:
            logging.shutdown()
            os.chdir(previous)
