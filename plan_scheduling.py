"""Apply a plan change and its member schedule transitions as one database write."""

from copy import deepcopy
from uuid import uuid4

from . import sqlite_backup, sqlite_documents
from .offline_store import REMINDERS
from .plan_preview import insert_pauses, paused_plans
from .time_utils import get_local_now, parse_time_string


class PlanEdit:
    """Keep the original per-session metadata until the scheduler accepts the change."""

    def __init__(self, db, sid):
        self.sid = sid
        sqlite_backup.validate_plans(db, sid)
        self.plans = db.execute(
            "SELECT rowid,sid,id,owner_type,owner_id,title,revision FROM plans WHERE sid=?",
            (sid,),
        ).fetchall()
        self.members = db.execute(
            "SELECT rowid,sid,plan_id,job_id FROM members WHERE sid=?", (sid,)
        ).fetchall()
        self.pauses = paused_plans(db, sid)
        self.before = sqlite_documents.read(db, REMINDERS, sid)
        self.after = deepcopy(self.before)
        self.required_tools = set()

    def apply(self, db):
        sid = self.sid
        paused = paused_plans(db, sid)
        if paused - self.pauses:
            self.required_tools.add("pause_reminder")
        if self.pauses - paused:
            self.required_tools.add("resume_reminder")
        if paused:
            # Older adapters must not open a database containing suspended plans.
            db.execute(f"PRAGMA user_version={sqlite_documents.VERSION}")
        expected = {
            job: plan
            for job, plan in db.execute(
                "SELECT job_id,plan_id FROM members WHERE sid=?", (sid,)
            )
            if (sid, plan) in paused
        }
        now = get_local_now()
        for item in self.after.get(sid, []):
            job = item.get("job_id")
            previous = item.get("_plan_pause_id")
            current = expected.get(job) if isinstance(job, str) else None
            if previous == current:
                continue
            if current:
                self.required_tools.add("pause_reminder")
                item["_plan_pause_id"] = current
            else:
                self.required_tools.add("resume_reminder")
                item.pop("_plan_pause_id", None)
                if (
                    item.get("repeat", "none") == "none"
                    and parse_time_string(item["time"]) <= now
                ):
                    item["_plan_missed_at"] = item["time"]
            item["schedule_revision"] = uuid4().hex
        changed = sqlite_documents.replace(db, REMINDERS, self.before, self.after, sid)
        sqlite_backup.validate_plans(db, sid)
        return changed

    def rollback(self, db):
        sqlite_documents.replace(db, REMINDERS, self.after, self.before, self.sid)
        db.execute("DELETE FROM plans WHERE sid=?", (self.sid,))
        db.executemany(
            "INSERT INTO plans(rowid,sid,id,owner_type,owner_id,title,revision) VALUES(?,?,?,?,?,?,?)",
            self.plans,
        )
        db.executemany(
            "INSERT INTO members(rowid,sid,plan_id,job_id) VALUES(?,?,?,?)",
            self.members,
        )
        insert_pauses(db, self.pauses)
        sqlite_backup.validate_plans(db, self.sid)
