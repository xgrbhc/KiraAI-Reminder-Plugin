"""Group real plugin-created jobs inside disposable SQLite snapshots."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from types import SimpleNamespace

import pytest
from _events import batch, message
from _loader import load_plugin_module
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from test_autonomy_experience import SID, WHEN, bot_event

preview = load_plugin_module("plan_preview")
store = load_plugin_module("offline_store")


@pytest.fixture
def case(tmp_path, reminder_main):
    source = tmp_path / "input"
    output = tmp_path / "offline"
    plugin = reminder_main.ReminderPlugin(
        SimpleNamespace(get_plugin_data_dir=lambda: source),
        {"group_create_policy": "all", "autonomy_enabled": True,
         "autonomy_mode": "plan_only", "allowed_sessions": [SID]},
    )
    plugin._scheduler = AsyncIOScheduler()
    user, bot = batch(message(mentioned=False)), bot_event(plugin, reminder_main)

    async def populate():
        await plugin.set_reminder(user, "图表", WHEN)
        await plugin.set_reminder(user, "复盘", WHEN, repeat="daily")
        await plugin.set_reminder(user, "彩排", WHEN, time_range_end="2099-06-09 15:00", random_count=2)
        await plugin.set_reminder(bot, "回看", WHEN)
        await plugin.set_reminder(bot, "再看", "2099-06-08 15:00")
        async with plugin._storage.modify() as data:
            items = data[SID]
            items[0]["important"] = True
            data["QQ:gm:other"] = [dict(items[0], job_id="foreign")]
            return tuple(item["job_id"] for item in items)

    jobs = asyncio.run(populate())
    assert len(jobs) == 6
    store.rehearse(source, output)
    actors = {plugin._get_principal(event): event for event in (user, bot)}

    def authorize(actor, operation):
        return actor in actors and plugin._check_create_permission(actors[actor])[0]

    return SimpleNamespace(
        workspace=output, plugin=plugin, user=plugin._get_principal(user),
        bot=plugin._get_principal(bot), jobs=jobs, authorize=authorize,
    )


def test_independent_jobs_survive_group_changes_reload_and_dissolution(case):
    before = store.verify(case.workspace)
    with preview.open_preview(case.workspace, case.authorize) as plans:
        pid = plans.create(case.user, "答辩", case.jobs[:2])
        plans.change(case.user, pid, 1, add=case.jobs[2:4])
        assert plans.list_plans(case.user) == [preview.Plan(pid, "答辩", 2, case.jobs[:4])]
        assert not plans.list_plans(case.bot)
        bot_id = plans.create(case.bot, "自主回看", case.jobs[4:5])
        plans.change(case.bot, bot_id, 1, remove=case.jobs[4:5], add=case.jobs[5:])
    with preview.open_preview(case.workspace, case.authorize) as plans:
        assert plans.list_plans(case.bot) == [preview.Plan(bot_id, "自主回看", 2, case.jobs[5:])]
        plans.dissolve(case.user, pid, 2)
        assert plans.list_plans(case.user) == []
        plans.create(case.user, "重新归组", case.jobs[:4])
    assert store.verify(case.workspace) == before
    assert {job.id for job in case.plugin._scheduler.get_jobs()} == set(case.jobs)


def test_revocation_blocks_access_on_open_connection(case):
    with preview.open_preview(case.workspace, case.authorize) as plans:
        pid = plans.create(case.bot, "答辩", case.jobs[4:5])
        case.plugin.config.allowed_sessions = []
        with pytest.raises(PermissionError):
            plans.list_plans(case.bot)
        with pytest.raises(PermissionError):
            plans.change(case.bot, pid, 1, add=case.jobs[5:])
        with pytest.raises(PermissionError):
            plans.dissolve(case.bot, pid, 1)
        case.plugin.config.allowed_sessions = [SID]
        assert plans.list_plans(case.bot)[0].job_ids == case.jobs[4:5]
        case.plugin.config.autonomy_mode = "observe"
        with pytest.raises(PermissionError):
            plans.create(case.bot, "另一个计划")


def test_wrong_owner_session_and_untrusted_actor_are_never_in_scope(case):
    with preview.open_preview(case.workspace, lambda *_: True) as plans:
        pid = plans.create(case.user, "私有", case.jobs[:1])
        for other in (replace(case.user, principal_id="bob"),
                      replace(case.user, session_id="QQ:gm:other"),
                      replace(case.bot, capabilities=frozenset({"reminder.manage_all"}))):
            assert plans.list_plans(other) == []
            with pytest.raises(preview.PlanConflict):
                plans.dissolve(other, pid, 1)
            with pytest.raises(PermissionError):
                plans.create(other, "不可见", case.jobs[:1])
        for invalid in (replace(case.bot, trusted=False), replace(case.bot, bot_id="wrong"),
                        replace(case.user, adapter_name="other"), replace(case.user, principal_id="unknown")):
            with pytest.raises(PermissionError):
                plans.create(invalid, "无效")
        with pytest.raises(PermissionError):
            plans.create(case.user, "跨会话", ("foreign",))
        assert plans.list_plans(case.user) == [preview.Plan(pid, "私有", 1, case.jobs[:1])]


def test_rollback_keeps_old_version_and_members_on_late_error(case):
    with preview.open_preview(case.workspace, case.authorize) as plans:
        pid = plans.create(case.user, "答辩", case.jobs[:2])
        with pytest.raises(PermissionError):
            plans.change(case.user, pid, 1, title='回滚', remove=case.jobs[:1], add=case.jobs[2:5])
        with pytest.raises(preview.PlanConflict):
            plans.create(case.user, "冲突", case.jobs[2:4] + case.jobs[:1])
        assert plans.list_plans(case.user) == [preview.Plan(pid, "答辩", 1, case.jobs[:2])]
        plans.change(case.user, pid, 1, add=case.jobs[2:4])
        with pytest.raises(preview.PlanConflict):
            plans.dissolve(case.user, pid, 1)
        assert plans.list_plans(case.user)[0].job_ids == case.jobs[:4]


def test_concurrent_writers_cannot_replace_a_sibling(case):
    with preview.open_preview(case.workspace, case.authorize) as plans:
        pid = plans.create(case.user, "答辩")
    ready = Barrier(2, timeout=10)

    def append(job_id):
        with preview.open_preview(case.workspace, case.authorize) as plans:
            revision = plans.list_plans(case.user)[0].revision
            ready.wait()
            try:
                plans.change(case.user, pid, revision, add=(job_id,))
                return job_id
            except preview.PlanConflict:
                return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(append, case.jobs[:2]))
    assert results.count(None) == 1
    with preview.open_preview(case.workspace, case.authorize) as plans:
        assert plans.list_plans(case.user)[0].job_ids == tuple(filter(None, results))
