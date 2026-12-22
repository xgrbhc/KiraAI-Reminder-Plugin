"""Management-page contracts on disposable plugin instances, without an HTTP server."""

import asyncio
import re
from types import SimpleNamespace

from _events import batch, message
from test_autonomy_experience import SID, WHEN, bot_event
from test_sqlite_integration import DM, LATER
from test_sqlite_integration import sqlite_runtime as sqlite_runtime


async def page(plugin, sid=DM):
    result = await plugin.api_get_plans(sid)
    assert result["status"] == "ok", result
    assert re.fullmatch(r"[0-9a-f]{64}", result["snapshot"])
    return result


def selection(view, sid=DM):
    (plan,) = view["data"]
    return {
        "session_id": sid,
        "snapshot": view["snapshot"],
        "plan_id": plan["plan_id"],
        "revision": plan["revision"],
    }


async def apply(plugin, action, payload):
    result = await plugin.api_action_plans(action, payload)
    assert result["status"] == "ok" and result["plan_id"], result
    if action != "create":
        assert result["plan_id"] == payload["plan_id"]
    return result["plan_id"]


def rejected(result, code):
    assert result["status"] == "error" and result["code"] == code, result


def test_web_plan_lifecycle_preserves_manual_pause_and_independent_jobs(running):
    async def run():
        async with running(create=True) as plugin:
            user = batch(message(group=None))
            await plugin.set_reminder(user, "彩排", WHEN)
            await plugin.set_reminder(user, "复盘", LATER, repeat="weekly")
            rows = (await plugin._storage.load())[DM]
            first, second = (row["job_id"] for row in rows)
            initial = await page(plugin)
            assert not initial["data"]
            assert {r["job_id"] for r in initial["available"]} == {first, second}
            assert all(
                (r["owner_type"], r["owner_id"]) == ("user", "alice")
                for r in initial["available"]
            )
            pid = await apply(
                plugin,
                "create",
                {
                    "session_id": DM,
                    "snapshot": initial["snapshot"],
                    "title": "准备答辩",
                    "job_ids": [first],
                },
            )
            await apply(
                plugin,
                "change",
                {**selection(await page(plugin)), "job_ids": [first, second]},
            )
            view = await page(plugin)
            (plan,) = view["data"]
            assert (plan["plan_id"], plan["title"], plan["revision"]) == (
                pid,
                "准备答辩",
                2,
            )
            assert (plan["owner_type"], plan["owner_id"]) == ("user", "alice")
            assert plan["next_run_time"] == WHEN
            assert [
                (t["content"], t["repeat"], t["status"]) for t in plan["tasks"]
            ] == [
                ("彩排", "none", "scheduled"),
                ("复盘", "weekly", "scheduled"),
            ]
            assert all(not t["is_random"] and "action" not in t for t in plan["tasks"])
            await plugin.pause_reminder(user, first)
            await apply(plugin, "pause", selection(await page(plugin)))
            paused = (await page(plugin))["data"][0]
            assert paused["paused"] and paused["next_run_time"] is None
            assert {t["job_id"]: set(t["pause_reasons"]) for t in paused["tasks"]} == {
                first: {"manual", "plan"},
                second: {"plan"},
            }
            assert not plugin._scheduler.get_jobs()

        async with running() as plugin:
            await apply(plugin, "resume", selection(await page(plugin)))
            resumed = (await page(plugin))["data"][0]
            assert not resumed["paused"] and resumed["next_run_time"] == LATER
            assert [job.id for job in plugin._scheduler.get_jobs()] == [second]
            for remaining in ([second], []):
                await apply(
                    plugin,
                    "change",
                    dict(selection(await page(plugin)), job_ids=remaining),
                )
                tasks = (await page(plugin))["data"][0]["tasks"]
                assert [task["job_id"] for task in tasks] == remaining

        async with running() as plugin:
            empty = await page(plugin)
            (plan,) = empty["data"]
            assert plan["plan_id"] == pid and not plan["tasks"]
            assert plan["next_run_time"] is None
            assert {r["job_id"] for r in empty["available"]} == {first, second}
            await apply(plugin, "dissolve", selection(empty))
            assert not (await page(plugin))["data"]
            assert [row["job_id"] for row in (await plugin._storage.load())[DM]] == [
                first,
                second,
            ]
            assert [job.id for job in plugin._scheduler.get_jobs()] == [second]
            plugin.ctx.event_bus.publish.assert_not_awaited()

    asyncio.run(run())


def test_changed_task_snapshot_and_stale_plan_revision_each_block_writes(running):
    async def run():
        async with running(create=True) as plugin:
            user = batch(message(group=None))
            await plugin.set_reminder(user, "初稿", WHEN)
            initial = await page(plugin)
            key = initial["available"][0]["job_id"]
            await apply(
                plugin,
                "create",
                {
                    "session_id": DM,
                    "snapshot": initial["snapshot"],
                    "title": "报告",
                    "job_ids": [key],
                },
            )
            earlier = selection(await page(plugin))
            await plugin.edit_reminder(user, key, content="定稿", time=LATER)
            current = selection(await page(plugin))
            assert current["snapshot"] != earlier["snapshot"]
            rejected(await plugin.api_action_plans("pause", earlier), "conflict")
            assert plugin._scheduler.get_job(key)
            await apply(plugin, "pause", current)
            stale = dict(selection(await page(plugin)), revision=current["revision"])
            rejected(await plugin.api_action_plans("dissolve", stale), "conflict")
            saved = (await page(plugin))["data"][0]
            assert saved["paused"] and saved["tasks"][0]["content"] == "定稿"

    asyncio.run(run())


def test_admin_can_manage_bot_group_without_crossing_owners_or_sessions(
    running, reminder_main
):
    async def run():
        async with running(create=True, autonomous=True) as plugin:
            plugin.config.group_create_policy = "all"
            await plugin.set_reminder(batch(message()), "甲", WHEN)
            await plugin.set_reminder(batch(message(user="bob")), "乙", WHEN)
            await plugin.set_reminder(bot_event(plugin, reminder_main), "回看", LATER)
            await plugin.set_reminder(batch(message(group=None)), "其他会话", WHEN)
            records = await plugin._storage.load()
            alice, bob, bot = (r["job_id"] for r in records[SID])
            foreign = records[DM][0]["job_id"]
            initial = await page(plugin, SID)
            assert {r["job_id"] for r in initial["available"]} == {alice, bob, bot}
            base = {
                "session_id": SID,
                "snapshot": initial["snapshot"],
                "title": "回看计划",
            }
            for ids in ([alice, bob], [alice, bot], [foreign]):
                rejected(
                    await plugin.api_action_plans("create", dict(base, job_ids=ids)),
                    "forbidden",
                )
            assert not (await page(plugin, SID))["data"]
            await apply(plugin, "create", dict(base, job_ids=[bot]))
            target = selection(await page(plugin, SID), SID)
            rejected(
                await plugin.api_action_plans("change", dict(target, job_ids=[alice])),
                "forbidden",
            )
            await apply(plugin, "pause", target)
            (paused,) = (await page(plugin, SID))["data"]
            assert (paused["owner_type"], paused["owner_id"]) == (
                "bot",
                records[SID][2]["owner_id"],
            )
            assert [item["job_id"] for item in paused["tasks"]] == [bot]
            assert {job.id for job in plugin._scheduler.get_jobs()} == {
                alice,
                bob,
                foreign,
            }
            await apply(plugin, "resume", selection(await page(plugin, SID), SID))
            assert plugin._scheduler.get_job(bot)
            assert (await plugin._storage.load())[SID][2]["owner_type"] == "bot"

    asyncio.run(run())


def test_web_rejects_malformed_selections_and_forged_ownership(running):
    async def run():
        async with running(create=True) as plugin:
            await plugin.set_reminder(batch(message(group=None)), "甲", WHEN)
            initial = await page(plugin)
            key = initial["available"][0]["job_id"]
            base = {
                "session_id": DM,
                "snapshot": initial["snapshot"],
                "title": "个人",
                "job_ids": [key],
            }
            for changes in (
                {"owner_id": "bob"},
                {"owner_type": "bot"},
                {"title": " "},
                {"job_ids": []},
                {"job_ids": key},
                {"job_ids": [key, key]},
                {"job_ids": [{}]},
                {"session_id": []},
                {"snapshot": None},
            ):
                rejected(
                    await plugin.api_action_plans("create", {**base, **changes}),
                    "validation",
                )
            rejected(await plugin.api_action_plans("delete", base), "validation")
            for required in ("snapshot", "session_id"):
                incomplete = base.copy()
                del incomplete[required]
                rejected(
                    await plugin.api_action_plans("create", incomplete), "validation"
                )
            assert not (await page(plugin))["data"]
            await apply(plugin, "create", base)
            target = selection(await page(plugin))
            rejected(
                await plugin.api_action_plans("pause", dict(target, revision=True)),
                "validation",
            )
            rejected(await plugin.api_action_plans("change", target), "validation")
            assert (await page(plugin))["data"][0]["revision"] == 1
            assert plugin._scheduler.get_job(key)

    asyncio.run(run())


def test_web_requires_trusted_administrator_and_available_storage(running, monkeypatch):
    async def run():
        async with running(create=True) as plugin:
            user = batch(message(group=None))
            await plugin.set_reminder(user, "甲", WHEN)
            initial = await page(plugin)
            payload = {
                "session_id": DM,
                "snapshot": initial["snapshot"],
                "title": "个人",
                "job_ids": [initial["available"][0]["job_id"]],
            }
            with monkeypatch.context() as patch:
                patch.setattr(plugin, "_build_web_event", lambda sid: user)
                rejected(await plugin.api_get_plans(DM), "forbidden")
                rejected(await plugin.api_action_plans("create", payload), "forbidden")
            assert not (await page(plugin))["data"]
        rejected(await plugin.api_get_plans(DM), "unavailable")
        rejected(await plugin.api_action_plans("create", payload), "unavailable")

    asyncio.run(run())


def test_json_default_disables_web_plans_without_creating_database(
    reminder_main, tmp_path
):
    async def run():
        plugin = reminder_main.ReminderPlugin(
            SimpleNamespace(get_plugin_data_dir=lambda: tmp_path), {}
        )
        rejected(await plugin.api_get_plans(DM), "disabled")
        payload = {
            "session_id": DM,
            "snapshot": "0" * 64,
            "title": "个人",
            "job_ids": ["a"],
        }
        rejected(await plugin.api_action_plans("create", payload), "disabled")
        assert not list(tmp_path.iterdir())

    asyncio.run(run())


def test_title_only_edit_preserves_paused_members_and_combined_edit(running):
    async def run():
        async with running(create=True) as plugin:
            user = batch(message(group=None))
            await plugin.set_reminder(
                user, "测试", WHEN, repeat="interval", interval_minutes=120
            )
            await plugin.set_reminder(user, "另一项", LATER)
            first, second = [r["job_id"] for r in (await plugin._storage.load())[DM]]
            base = {"snapshot": (await page(plugin))["snapshot"], "session_id": DM}
            pid = await apply(
                plugin, "create", dict(base, job_ids=[first], title="原计划")
            )
            await apply(plugin, "pause", selection(await page(plugin)))
            target = selection(await page(plugin))
            for invalid in (None, " ", 123, "原计划"):
                rejected(
                    await plugin.api_action_plans(
                        "change", dict(target, title=invalid)
                    ),
                    "validation",
                )
            await apply(plugin, "change", dict(target, title=" 改名 "))
            rejected(
                await plugin.api_action_plans("change", dict(target, title="过时")),
                "conflict",
            )
            current = await page(plugin)
            (plan,) = current["data"]
            assert plan["title"] == "改名" and plan["paused"] and plan["revision"] == 3
            assert (
                plan["plan_id"] == pid and plan["tasks"][0]["interval_minutes"] == 120
            )
            assert plan["tasks"][0][
                "job_id"
            ] == first and not plugin._scheduler.get_job(first)
            await apply(
                plugin,
                "change",
                dict(selection(current), title="新计划", job_ids=[second]),
            )
            (plan,) = (await page(plugin))["data"]
            assert plan["title"] == "新计划" and plan["revision"] == 4
            assert plan["tasks"][0]["job_id"] == second
            assert plugin._scheduler.get_job(first) and not plugin._scheduler.get_job(
                second
            )

    asyncio.run(run())
