"""Compare warm session reads and check the complete offline round trip."""

import json
import sqlite3
import statistics
import tempfile
import time
from contextlib import closing
from pathlib import Path

from _loader import load_plugin_module

store = load_plugin_module("offline_store")


def median_ms(read, expected):
    samples = []
    for _ in range(11):
        start = time.perf_counter()
        actual = read()
        samples.append(1000 * (time.perf_counter() - start))
        assert actual == expected
    return statistics.median(samples[1:])


def run(sessions):
    with tempfile.TemporaryDirectory(prefix="reminder-snapshot-") as temp:
        source = Path(temp, "input")
        source.mkdir()
        output = Path(temp, "offline")
        data = {f"Test:dm:{sid}": [
            {"job_id": f"{sid}-{i}", "content": "整理答辩图表", "time": "2099-06-01 13:50",
             "owner_type": "user", "owner_id": str(sid), "repeat": "none", "paused": False}
            for i in range(100)
        ] for sid in range(sessions)}
        path = source / store.REMINDERS
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        start = time.perf_counter()
        store.rehearse(source, output)
        elapsed = 1000 * (time.perf_counter() - start)
        store.verify(output)
        sid = "Test:dm:0"
        json_ms = median_ms(lambda: json.loads(path.read_text(encoding="utf-8"))[sid], data[sid])
        with closing(sqlite3.connect(output / "snapshot.sqlite3")) as db:
            def query():
                rows = db.execute(
                    "SELECT payload FROM entries WHERE document=? AND sid=? ORDER BY position",
                    (store.REMINDERS, sid),
                )
                return [json.loads(row[0]) for row in rows]

            sqlite_ms = median_ms(query, data[sid])
        print(f"{sessions} sessions x 100 | json {json_ms:.3f} ms | sqlite {sqlite_ms:.3f} ms"
              f" | rehearsal {elapsed:.1f} ms")


if __name__ == "__main__":
    for size in (1, 10, 100):
        run(size)
