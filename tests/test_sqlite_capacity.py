"""Bounded capacity failures in disposable SQLite and JSON backups."""

import asyncio
import errno
import sqlite3
from unittest.mock import Mock

import pytest
from _loader import load_plugin_module

store = load_plugin_module("sqlite_store")
SID = "Test:dm:alice"


async def seed(path):
    db = await store.SQLiteStore.create(path)
    async with db.session(SID, edit=True) as state:
        state.reminders.append({"job_id": "a", "content": "old"})
        state.autonomy["intents"] = [{"id": "old"}]
        state.deliveries.append({"job_id": "a", "status": "unknown"})
    return db, state


def test_sqlite_full_in_third_document_rolls_back_and_retries(tmp_path, monkeypatch):
    replace = store.sql.replace
    sync = Mock()

    def cap_final_write(conn, name, before, after, sid):
        if name == store.sql.DELIVERIES:
            # Confirm both earlier writes reached SQLite before capping this connection.
            assert store.sql.read(conn, store.REMINDERS)[sid][0]["content"] == "new"
            state = store.sql.read(conn, store.AUTONOMY)["sessions"][sid]
            assert state["intents"] == [{"id": "new"}]
            pages = conn.execute("PRAGMA page_count").fetchone()[0]
            assert conn.execute(f"PRAGMA max_page_count={pages}").fetchone() == (pages,)
        return replace(conn, name, before, after, sid)

    async def update(db):
        async with db.session(SID, edit=True, after_save=sync) as state:
            state.reminders[0]["content"] = "new"
            state.autonomy["intents"] = [{"id": "new"}]
            state.deliveries[0]["detail"] = "x" * (256 * 1024)
        return state

    async def run():
        db, original = await seed(tmp_path / "limited.db")
        with store.sql.transaction(db.path) as conn:
            initial = store.sql.revision(conn)
        with monkeypatch.context() as patch:
            patch.setattr(store.sql, "replace", cap_final_write)
            with pytest.raises(sqlite3.OperationalError) as failure:
                await update(db)
        if hasattr(failure.value, "sqlite_errorcode"):
            assert failure.value.sqlite_errorcode == sqlite3.SQLITE_FULL
        else:
            assert "database or disk is full" in str(failure.value)
        sync.assert_not_called()
        with store.sql.transaction(db.path) as conn:
            assert store.sql.revision(conn) == initial
            assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        async with db.session(SID) as state:
            assert state == original
        saved = await update(db)
        sync.assert_called_once()
        await db.close()
        reopened = await store.SQLiteStore.open(db.path)
        async with reopened.session(SID) as state:
            assert state == saved
        await reopened.close()

    asyncio.run(run())


def test_enospc_partial_backup_cannot_restore_and_new_target_succeeds(
    tmp_path, monkeypatch
):
    write = store.sqlite_backup._write

    def out_of_space(path, raw):
        if path.name == store.sql.DELIVERIES:
            with path.open("xb") as file:
                file.write(raw[: len(raw) // 2])
            raise OSError(errno.ENOSPC, "simulated backup capacity limit")
        write(path, raw)

    async def run():
        db, original = await seed(tmp_path / "source.db")
        partial = tmp_path / "partial"
        with monkeypatch.context() as patch:
            patch.setattr(store.sqlite_backup, "_write", out_of_space)
            with pytest.raises(OSError) as failure:
                await db.export(partial)
        assert failure.value.errno == errno.ENOSPC
        assert {path.name for path in partial.iterdir()} == set(store.FILES)
        destination = tmp_path / "restored.db"
        with pytest.raises(store.ReminderStorageError):
            await store.SQLiteStore.create(destination, backup=partial)
        assert not destination.exists()
        with pytest.raises(FileExistsError):
            await db.export(partial)
        complete = tmp_path / "complete"
        await db.export(complete)
        await db.close()
        restored = await store.SQLiteStore.create(destination, backup=complete)
        async with restored.session(SID) as state:
            assert state == original
        await restored.close()

    asyncio.run(run())
