"""Exercise the session transaction boundary using disposable data and paused jobs."""

import datetime as dt
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock

import pytest
from _loader import load_plugin_module
from apscheduler.schedulers.background import BackgroundScheduler
from test_autonomy import make_autonomy_plugin

store = load_plugin_module("offline_store")
trial_module = load_plugin_module("sqlite_trial")
SID = "qq:dm:10001"
EARLY = "2099-01-01 11:00"
LATE = "2099-01-02 11:00"
PAST = "2000-01-01 11:00"


@pytest.fixture
def workspace(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    states = {
        store.REMINDERS: {
            SID: [{"job_id": "a", "time": EARLY, "extra": ["🍀"]}],
            "other": [],
        },
        store.AUTONOMY: {
            "sessions": {
                SID: {"intents": [{"id": "i", "next_check_at": EARLY}]},
                "other": {},
            }
        },
        "delivery_state.json": {SID: [{"job_id": "old", "status": "unknown"}]},
    }
    for name, data in states.items():
        (source / name).write_text(json.dumps(data), encoding="utf-8")
    output = tmp_path / "snapshot"
    store.rehearse(source, output, require_all=True)
    return output


@pytest.fixture
def trial(workspace):
    snapshot = workspace / "snapshot.sqlite3"
    original = snapshot.read_bytes()
    documents = store.verify(workspace)
    with trial_module.open_trial(workspace) as db:
        yield db
    assert snapshot.read_bytes() == original
    assert documents == store.verify(workspace)


@pytest.fixture
def plugin(reminder_main, tmp_path):
    subject = make_autonomy_plugin(reminder_main, tmp_path)
    scheduler = subject._scheduler = BackgroundScheduler()
    scheduler.start(paused=True)
    try:
        yield subject
    finally:
        scheduler.shutdown(wait=False)


def change(db):
    session = db.read(SID)
    session.reminders[0]["time"] = LATE
    session.autonomy["intents"][0]["next_check_at"] = LATE
    return session


def test_reject_damaged_source(workspace):
    (workspace / "restored" / store.AUTONOMY).write_bytes(b"{}")
    with pytest.raises(store.ReminderStorageError), trial_module.open_trial(workspace):
        pytest.fail("Unverified copy was accepted")


def test_pair_committed_before_sync_and_other_session_unchanged(trial):
    other = trial.read("other")
    update = change(trial)

    def sync(previous, current):
        assert previous[SID][0]["time"] == EARLY
        pending = trial.read(SID)
        assert pending.pending and pending.revision == 1
        assert pending.reminders == current[SID] == update.reminders
        assert pending.autonomy == update.autonomy
        with pytest.raises(trial_module.TrialConflict):
            trial.commit(pending, sync=Mock())

    assert trial.commit(update, sync=sync) == 1
    assert not trial.read(SID).pending
    assert trial.read("other") == other


@pytest.mark.parametrize("fault", ["duplicate", "invalid", "late-write"])
def test_rejected_pair_never_reaches_scheduler(trial, fault):
    original = trial.read(SID)
    update = change(trial)
    if fault == "duplicate":
        update.reminders.extend(update.reminders)
    elif fault == "invalid":
        update.autonomy["intents"] = None
    else:
        # Encoding fails after the reminder entries have already been replaced.
        update.autonomy["unexpected"] = float("nan")
    sync = Mock()
    with pytest.raises((store.ReminderStorageError, ValueError)):
        trial.commit(update, sync=sync)
    assert trial.read(SID) == original
    sync.assert_not_called()


def test_two_connections_cannot_claim_the_same_revision(trial):
    barrier = Barrier(2)

    def submit(name):
        update = change(trial)
        update.reminders[0]["content"] = name
        update.autonomy["name"] = name
        barrier.wait(timeout=5)
        try:
            trial.commit(update, sync=Mock())
        except trial_module.TrialConflict:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(submit, ("left", "right"))) == [False, True]
    final = trial.read(SID)
    assert final.revision == 1 and not final.pending
    assert final.reminders[0]["content"] == final.autonomy["name"]


def test_scheduler_failure_compensates_both_documents_and_existing_job(
    trial, plugin, monkeypatch
):
    scheduler = plugin._scheduler
    original = trial.read(SID)
    plugin._add_job(SID, original.reminders[0])
    old_time = scheduler.get_job("a").next_run_time
    update = change(trial)
    update.reminders.append({"job_id": "b", "time": LATE})
    register = scheduler.add_job

    def reject_after_registration(*args, **kwargs):
        result = register(*args, **kwargs)
        if kwargs["id"] == "b":
            raise RuntimeError("injected failure")
        return result

    monkeypatch.setattr(scheduler, "add_job", reject_after_registration)
    with pytest.raises(RuntimeError, match="调度任务登记失败"):
        trial.commit(update, sync=plugin._autonomy_coordinator()._job_commit(SID))
    reverted = trial.read(SID)
    assert (reverted.reminders, reverted.autonomy) == (
        original.reminders,
        original.autonomy,
    )
    assert reverted.revision == 2 and reverted.pending
    assert scheduler.get_job("a").next_run_time == old_time
    assert scheduler.get_job("b") is None
    scheduler.remove_all_jobs()
    trial.restore(
        SID,
        permit=lambda *_: True,
        sync=plugin._autonomy_coordinator()._job_commit(SID),
    )
    assert not trial.read(SID).pending
    assert scheduler.get_job("a").next_run_time == old_time
    with pytest.raises(trial_module.TrialConflict):
        trial.commit(update, sync=Mock())


def test_interruption_after_commit_rebuilds_only_eligible_future_jobs(trial, plugin):
    update = change(trial)
    update.reminders.extend(
        [
            {"job_id": "old", "time": PAST, "action": "placeholder"},
            {"job_id": "unknown", "time": PAST, "repeat": "legacy"},
            {"job_id": "daily", "time": PAST, "repeat": "daily"},
            {"job_id": "paused", "time": LATE, "paused": True},
            {"job_id": "suspended", "time": LATE, "intent_suspended": True},
            {"job_id": "revoked", "time": LATE, "intent_id": "revoked"},
        ]
    )
    with pytest.raises(SystemExit):
        trial.commit(update, sync=Mock(side_effect=SystemExit))
    assert trial.read(SID).pending

    def permit(data, item):
        return plugin._autonomy_coordinator().permits(
            {"sessions": {data.sid: data.autonomy}},
            data.sid,
            followup=True,
            intent_id=item.get("intent_id", ""),
        )

    with pytest.raises(RuntimeError):
        trial.restore(SID, permit=permit, sync=Mock(side_effect=RuntimeError))
    assert trial.read(SID).pending
    before = dt.datetime.now().astimezone()
    trial.restore(
        SID, permit=permit, sync=plugin._autonomy_coordinator()._job_commit(SID)
    )
    rebuilt = trial.read(SID)
    assert not rebuilt.pending
    assert (rebuilt.reminders, rebuilt.autonomy) == (update.reminders, update.autonomy)
    scheduler = plugin._scheduler
    assert {job.id for job in scheduler.get_jobs()} == {"a", "daily"}
    assert (
        scheduler.get_job("a").next_run_time.astimezone().strftime("%Y-%m-%d %H:%M")
        == LATE
    )
    assert scheduler.get_job("daily").next_run_time > before
