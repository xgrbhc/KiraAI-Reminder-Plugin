"""Plan tools must bind mixed-chat approvals to the originating user and task state."""

import asyncio
import json

import pytest
from _events import batch, message, observe
from test_autonomy_experience import SID, WHEN
from test_sqlite_integration import LATER
from test_sqlite_integration import sqlite_runtime as sqlite_runtime

from core.agent.func_tool_manager import FuncToolManager
from core.agent.im_tool_executor import IMToolExecutor
from core.provider import LLMRequest
from core.tag import TagSet

LIST = "list_reminder_plans"
MANAGE = "manage_reminder_plan"
TITLE = "答辩安排"
CONTENT = "检查实验数据"


async def tools_for(plugin, event):
    manager = FuncToolManager()
    for name in (
        "list_reminders",
        "set_reminder",
        "pause_reminder",
        "resume_reminder",
        "list_message_sources",
        "confirm_reminder_request",
    ):
        manager.register_tool(
            name, name, {"type": "object", "properties": {}}, getattr(plugin, name)
        )
    req = LLMRequest(messages=[], tool_set=manager.build_tool_set())
    await plugin.configure_self_check(event, req, TagSet())
    executor = IMToolExecutor(event)

    async def invoke(name, **args):
        assert name in req.tool_set
        return await executor.invoke_tool(req.tool_set.get(name), args)

    return invoke


async def seed(plugin):
    plugin.config.group_create_policy = "all"
    event = batch(message(mentioned=False))
    invoke = await tools_for(plugin, event)
    await invoke("set_reminder", content=CONTENT, time=WHEN)
    (record,) = (await plugin._storage.load())[SID]
    return event, invoke, record["job_id"]


async def mixed_request(plugin, name, **args):
    event = batch(message(mentioned=False), message("bob"))
    invoke = await tools_for(plugin, event)
    sources = json.loads(await invoke("list_message_sources"))["sources"]
    result = await invoke(name, source_ref=sources[0]["source_ref"], **args)
    (pending,) = json.loads(await plugin.list_pending_reminder_requests(event))
    assert not pending["confirmed"] and pending["request_id"] in result
    assert CONTENT not in result
    if name == LIST:
        assert TITLE not in result
    return pending["request_id"]


async def confirm(plugin, key, user="alice"):
    event = await observe(plugin, message(user, text="确认"))
    invoke = await tools_for(plugin, event)
    return await invoke("confirm_reminder_request", request_id=key)


def test_single_unmentioned_group_sender_needs_no_extra_confirmation(running):
    async def run():
        async with running(create=True) as plugin:
            event, invoke, job = await seed(plugin)
            created = await invoke(MANAGE, action="create", title=TITLE, add=[job])
            plan_id = json.loads(created)["plan_id"]
            assert json.loads(await invoke(LIST))["plans"]
            await invoke(MANAGE, action="pause", plan_id=plan_id, revision=1)
            assert plugin._scheduler.get_job(job) is None
            assert not json.loads(await plugin.list_pending_reminder_requests(event))
            other = await tools_for(plugin, batch(message("bob")))
            assert not json.loads(await other(LIST))["plans"]

    asyncio.run(run())


def test_mixed_batch_requires_current_source_even_for_listing(running):
    async def run():
        async with running(create=True) as plugin:
            _, single, job = await seed(plugin)
            previous = await tools_for(plugin, batch(message(), message("bob")))
            ref = json.loads(await previous("list_message_sources"))["sources"][0][
                "source_ref"
            ]
            current = batch(message(), message("bob"))
            invoke = await tools_for(plugin, current)
            for args in ({}, {"source_ref": ref}):
                assert (await invoke(LIST, **args)).startswith("❌")
                result = await invoke(
                    MANAGE, action="create", title=TITLE, add=[job], **args
                )
                assert result.startswith("❌")
            assert not json.loads(await plugin.list_pending_reminder_requests(current))
            assert not json.loads(await single(LIST))["plans"]

    asyncio.run(run())


def test_mixed_creation_and_queries_require_the_selected_users_approval(running):
    async def run():
        async with running(create=True) as plugin:
            _, single, job = await seed(plugin)
            key = await mixed_request(
                plugin, MANAGE, action="create", title=TITLE, add=[job]
            )
            assert (await confirm(plugin, key, "bob")).startswith("❌")
            assert not json.loads(await single(LIST))["plans"]
            plan_id = json.loads(await confirm(plugin, key))["plan_id"]
            assert (await confirm(plugin, key)).startswith("❌")
            for query in ({}, {"plan_id": plan_id}):
                key = await mixed_request(plugin, LIST, **query)
                denied = await confirm(plugin, key, "bob")
                assert (
                    denied.startswith("❌")
                    and TITLE not in denied
                    and CONTENT not in denied
                )
                result = await confirm(plugin, key)
                assert json.loads(result)["plans"] and plan_id in result
            key = await mixed_request(
                plugin, MANAGE, action="pause", plan_id=plan_id, revision=1
            )
            assert plugin._scheduler.get_job(job)
            assert (await confirm(plugin, key, "bob")).startswith("❌")
            assert plugin._scheduler.get_job(job)
            assert not (await confirm(plugin, key)).startswith("❌")
            assert plugin._scheduler.get_job(job) is None

    asyncio.run(run())


@pytest.mark.parametrize("change", ["edit", "revoke"])
def test_pending_group_write_rechecks_task_and_permission(running, change):
    async def run():
        async with running(create=True) as plugin:
            event, single, job = await seed(plugin)
            created = await single(MANAGE, action="create", title=TITLE, add=[job])
            plan_id = json.loads(created)["plan_id"]
            key = await mixed_request(
                plugin, MANAGE, action="pause", plan_id=plan_id, revision=1
            )
            approval = await observe(plugin, message(text="确认"))
            invoke = await tools_for(plugin, approval)
            if change == "edit":
                await plugin.edit_reminder(event, job, content="新任务", time=LATER)
                assert (await plugin._storage.load())[SID][0]["time"] == LATER
            else:
                plugin.config.group_create_policy = "admin_only"
            before = await plugin._storage.load()
            result = await invoke("confirm_reminder_request", request_id=key)
            assert result.startswith("❌")
            assert await plugin._storage.load() == before
            assert plugin._scheduler.get_job(job)
            plugin.config.group_create_policy = "all"
            assert (await confirm(plugin, key)).startswith("❌")

    asyncio.run(run())


def test_mixed_rename_masks_title_and_checks_revision(running):
    async def run():
        async with running(create=True) as plugin:
            _, invoke, job = await seed(plugin)
            pid = json.loads(
                await invoke(MANAGE, action="create", title="旧", add=[job])
            )["plan_id"]
            key = await mixed_request(
                plugin, MANAGE, action="change", plan_id=pid, revision=1, title=TITLE
            )
            await invoke(
                MANAGE, action="change", plan_id=pid, revision=1, title="他处修改"
            )
            assert (await confirm(plugin, key)).startswith("❌")
            assert json.loads(await invoke(LIST))["plans"][0]["title"] == "他处修改"
            key = await mixed_request(
                plugin, MANAGE, action="change", plan_id=pid, revision=2, title=TITLE
            )
            assert json.loads(await confirm(plugin, key))["renamed"]
            assert json.loads(await invoke(LIST))["plans"][0]["title"] == TITLE

    asyncio.run(run())
