"""Exercise a private, disposable JSON -> SQLite -> JSON copy. Never switch storage."""

import argparse
import asyncio
import json
import logging
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

from _loader import load_plugin_module

offline = load_plugin_module("offline_store")
store = load_plugin_module("sqlite_store")


def _read(source):
    data = dict(offline._read_source(source))
    if data.keys() != set(offline.FILES):
        raise ValueError("incomplete source")
    return data


def _write(folder, data):
    folder.mkdir(mode=0o700)
    for name in offline.FILES:
        with (folder / name).open("xb") as stream:
            stream.write(data[name])


def _policy(path):
    if path is None:
        return {}
    config = load_plugin_module("config")
    raw = json.loads(path.read_bytes(), object_pairs_hook=offline._unique_object)
    if not isinstance(raw, dict):
        raise ValueError("invalid config")
    values = config.flatten_config(raw)
    fields = (
        "autonomy_enabled",
        "autonomy_mode",
        "allowed_sessions",
        "autonomy_allowed_tools",
    )
    return {key: values[key] for key in fields if key in values}


async def _paused_jobs(folder, policy, db=None):
    # No adapters, event bus, autonomous loop or live scheduler are attached.
    module = load_plugin_module("main")
    plugin = module.ReminderPlugin(
        SimpleNamespace(get_plugin_data_dir=lambda: folder), policy
    )
    if db:
        plugin._storage = db.reminders
        plugin._autonomy_storage = db.autonomy
        plugin._delivery_storage = db.deliveries
        plugin._delivery = module.DeliveryTracker(db.deliveries, db.reminders)
        await db.claim_scheduler(plugin)
    try:
        await plugin._migrate_identity_schema()
        await module.link_legacy_followups(
            plugin._autonomy_storage, plugin._storage, plugin._delivery_storage
        )
        plugin._scheduler = module.AsyncIOScheduler()
        plugin._scheduler.start(paused=True)
        await plugin._restore_jobs()
        jobs = {}
        for job in plugin._scheduler.get_jobs():
            sid, reminder = job.args
            when = job.next_run_time.timestamp()
            if reminder.get("repeat") == "interval":
                # A tick may pass between restores. Compare the duration and phase.
                seconds = job.trigger.interval.total_seconds()
                when = (seconds, when % seconds)
            jobs[job.id] = (sid, reminder, when)
        return jobs
    finally:
        if plugin._scheduler and plugin._scheduler.running:
            plugin._scheduler.shutdown(wait=False)
            await asyncio.sleep(0)
        if db:
            await db.release_scheduler(plugin)


async def check(source, root, config=None):
    original = _read(source)
    policy = _policy(config)
    if root.resolve().is_relative_to(source.resolve()):
        raise ValueError("unsafe workspace")
    _write(root / "source", original)
    if _read(source) != original:
        raise RuntimeError("source changed")
    snapshot = root / "snapshot"
    offline.rehearse(root / "source", snapshot, require_all=True)
    docs = offline.verify(snapshot)
    records = json.loads(docs[offline.REMINDERS])
    sessions = json.loads(docs[offline.AUTONOMY]).get("sessions", {})
    receipts = json.loads(docs["delivery_state.json"])
    checks = load_plugin_module("self_check")
    items = [item for rows in records.values() for item in rows]
    _write(root / "baseline", docs)
    baseline = await _paused_jobs(root / "baseline", policy)
    db = await store.SQLiteStore.create(root / "runtime.db", snapshot=snapshot)
    try:
        await db.export(root / "initial")
        if store.sqlite_backup.read_json_fallback(root / "initial") != docs:
            raise RuntimeError("initial import mismatch")
        current = await _paused_jobs(root / "sqlite", policy, db)
        if current != baseline:
            raise RuntimeError("scheduler mismatch")
        await db.export(root / "latest")
    finally:
        await db.close()
    clone = await store.SQLiteStore.create(root / "clone.db", backup=root / "latest")
    try:
        await clone.export(root / "roundtrip")
        if store.sqlite_backup.read_backup(
            root / "latest"
        ) != store.sqlite_backup.read_backup(root / "roundtrip"):
            raise RuntimeError("backup restore mismatch")
    finally:
        await clone.close()
    fallback = store.sqlite_backup.read_json_fallback(root / "latest")
    _write(root / "fallback", fallback)
    if await _paused_jobs(root / "fallback", policy) != baseline:
        raise RuntimeError("fallback scheduler mismatch")
    if _read(source) != original or _policy(config) != policy:
        raise RuntimeError("source or policy changed")
    return {
        "reminders": len(items),
        "intents": sum(len(s.get("intents", [])) for s in sessions.values()),
        "receipts": sum(map(len, receipts.values())),
        "scheduled": len(current),
        "adapter_dependent_checks": sum(checks.is_self_check(r) for r in items),
        "changed_after_startup": [
            name for name in docs if docs[name] != fallback[name]
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--config", type=Path)
    args = parser.parse_args()
    cwd = Path.cwd()
    source = args.source.absolute()
    config = args.config.absolute() if args.config else None
    logging.disable(logging.CRITICAL)
    try:
        with tempfile.TemporaryDirectory(prefix="reminder-check-") as temp:
            root = Path(temp)
            try:
                os.chdir(root)
                (root / "data").mkdir()
                result = asyncio.run(check(source, root, config))
            finally:
                logging.shutdown()
                os.chdir(cwd)
    except Exception as exc:
        # Validation exceptions may include private session identifiers or text.
        print(f"Rehearsal failed ({type(exc).__name__}). No cutover.", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
