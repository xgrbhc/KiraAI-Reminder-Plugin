"""Back up an activated store or prepare an independent recovery directory."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from types import ModuleType

if __name__ == "__main__" and not __package__:
    # Support a plugin checkout with any folder name without importing the host.
    __package__ = "_reminder_admin"
    package = ModuleType(__package__)
    package.__path__ = [str(Path(__file__).resolve().parent)]
    sys.modules[__package__] = package

from . import offline_store as offline
from . import sqlite_backup as archive
from . import sqlite_documents as sql
from . import storage_selection as selection
from .state_validation import ReminderStorageError, validate_job_ids


class RecoveryError(ReminderStorageError):
    """An actionable diagnosis that never contains private data."""


def _destination(source, target):
    target = target.absolute()
    if target.resolve().is_relative_to(source.resolve()):
        raise RecoveryError("输出目录必须在来源目录之外")
    if target.exists() or target.is_symlink():
        raise FileExistsError
    return target


def _summary(documents, plans):
    reminders = json.loads(documents[offline.REMINDERS])
    validate_job_ids(reminders)
    sessions = json.loads(documents[offline.AUTONOMY]).get("sessions", {})
    receipts = json.loads(documents[sql.DELIVERIES])
    return {
        "reminders": sum(map(len, reminders.values())),
        "intents": sum(len(s.get("intents", [])) for s in sessions.values()),
        "receipts": sum(map(len, receipts.values())),
        "awaiting_llm": sum(
            item.get("status") == "awaiting_llm"
            for rows in receipts.values()
            for item in rows
        ),
        "plans": len(plans["plans"]),
        "paused_plans": sum(bool(p.get("paused")) for p in plans["plans"]),
        "members": len(plans["members"]),
    }


def backup(source, target):
    """Read a single committed version without acquiring scheduler ownership."""
    target = _destination(source, target)
    if not selection.selected(source):
        raise RecoveryError("来源未启用 SQLite")
    with sql.transaction(
        (source / selection.DATABASE).absolute(), read_only=True
    ) as db:
        selection.verify_source(source, db)
        version, pending = sql.revision(db)
        if pending:
            raise RecoveryError("调度同步未完成，稍后重试或检查插件恢复状态")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise RecoveryError("源数据库完整性检查失败")
        documents, plans = archive.snapshot(db)
    result = _summary(documents, plans)
    archive.write_backup(target, documents, plans)
    if archive.read_backup(target) != (documents, plans):
        raise RecoveryError("备份复读不一致")
    return dict(result, source_revision=version)


def verify(source):
    return _summary(*archive.read_backup(source))


def _write_json(folder, documents):
    for name in offline.FILES:
        archive._write(folder / name, documents[name])
    if dict(offline._read_source(folder)) != documents:
        raise RecoveryError("JSON 副本复读不一致")


def restore(source, target, *, fallback=False):
    """Build a new directory. Never replace an existing installation."""
    target = _destination(source, target)
    documents, plans = archive.read_backup(source)
    result = _summary(documents, plans)
    frozen = archive.json_fallback(documents)
    target.mkdir(mode=0o700)
    if fallback:
        # Block plugin startup on a partial JSON copy, even after an interruption.
        guard = target / selection.MARKER
        archive._write(guard, b"pending")
        _write_json(target, frozen)
        archive._write(target / selection.JSON_ONLY, b"manual JSON fallback\n")
        guard.unlink()
        return dict(result, backend="json", plans_restored=0)

    path = target / selection.DATABASE
    sql.create_from_data(path, documents, plans)
    sql.check(path)
    with sql.transaction(path, read_only=True) as db:
        if sql.revision(db) != (0, 0) or archive.snapshot(db) != (documents, plans):
            raise RecoveryError("恢复库与完整备份不一致")
    # The frozen JSON is safe to use without plan support. The database retains
    # the original document bytes, plan links and independent pause reasons.
    _write_json(target, frozen)
    selection.publish_marker(
        target,
        {
            "version": 1,
            "source": selection._hashes(frozen),
            "import": selection._hashes(documents),
        },
    )
    return dict(result, backend="sqlite", plans_restored=result["plans"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    for name, help_text in (
        ("backup", "Export the selected SQLite store to a new backup directory"),
        ("verify", "Check a complete backup without writing files"),
        ("restore", "Build a new SQLite plugin data directory"),
        ("fallback", "Build new JSON data without plan relationships"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("source", type=Path)
        if name != "verify":
            command.add_argument("target", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.operation == "backup":
            result = backup(args.source, args.target)
        elif args.operation == "verify":
            result = verify(args.source)
        else:
            result = restore(
                args.source, args.target, fallback=args.operation == "fallback"
            )
    except Exception as error:
        # Do not print raw SQLite, JSON or validation exceptions with session data.
        if isinstance(error, RecoveryError):
            reason = str(error)
        elif isinstance(error, FileExistsError):
            reason = "目标已存在，请使用全新目录"
        elif isinstance(error, (OSError, sqlite3.Error)):
            reason = "检查路径、读写权限、可用空间和数据库状态"
        else:
            reason = "检查源文件、清单、归属和任务编号"
        print(
            f"{args.operation} FAILED ({type(error).__name__}) {reason}",
            file=sys.stderr,
        )
        return 1
    print(json.dumps({"operation": args.operation, **result}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
