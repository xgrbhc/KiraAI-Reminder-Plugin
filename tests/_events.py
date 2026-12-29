"""Synthetic messages with real KiraAI event types and offline delivery."""

import time
import uuid
from types import SimpleNamespace

from _loader import load_plugin_module

from core.chat.message_elements import Text
from core.chat.message_utils import (
    KiraIMMessage,
    KiraMessageBatchEvent,
    KiraMessageEvent,
    MessageChain,
)
from core.chat.session import Group, Session, User

DM = "QQ:dm:alice"
SID = "QQ:gm:group-1"
WHEN = "2099-06-01 08:00"
LATER = "2099-06-08 10:30"


def message(
    user="alice",
    text="请处理提醒",
    *,
    mentioned=True,
    group="group-1",
    bot="bot-1",
    **kwargs,
):
    return KiraIMMessage(
        message_id=uuid.uuid4().hex,
        self_id=bot,
        timestamp=int(time.time()),
        sender=User(user, user.title()),
        group=Group(group, group) if group else None,
        chain=MessageChain([Text(text)]),
        is_mentioned=mentioned,
        **kwargs,
    )


def batch(*messages, adapter="QQ"):
    first = messages[0]
    return KiraMessageBatchEvent(
        supported_elements=[],
        timestamp=int(time.time()),
        adapter=SimpleNamespace(name=adapter),
        session=Session(
            adapter,
            "gm" if first.group else "dm",
            first.group.group_id if first.group else first.sender.user_id,
        ),
        messages=list(messages),
    )


async def observe(plugin, msg, adapter="QQ"):
    raw = KiraMessageEvent(
        [], int(time.time()), msg, adapter=SimpleNamespace(name=adapter)
    )
    await plugin.observe_reminder_confirmation(raw)
    return batch(msg, adapter=adapter)


async def publish_due_job(plugin, monkeypatch, sid, job_id):
    # Mirror a date trigger: remove its scheduled job and invoke the registered callback.
    job = plugin._scheduler.get_job(job_id)
    plugin._scheduler.remove_job(job_id)
    with monkeypatch.context() as patch:
        due = job.next_run_time.replace(tzinfo=None)
        patch.setattr(load_plugin_module("scheduler"), "get_local_now", lambda: due)
        await job.func(*job.args, **job.kwargs)
    publish = plugin.ctx.event_bus.publish
    publish.assert_awaited_once()
    (pending,) = (await plugin._delivery_storage.load())[sid]
    assert pending["job_id"] == job_id and pending["status"] == "awaiting_llm"
    assert pending["reminder"] in (await plugin._storage.load())[sid]
    return publish.await_args.args[0]


async def acknowledge_due_job(plugin, module, monkeypatch, sid, job_id):
    notice = await publish_due_job(plugin, monkeypatch, sid, job_id)
    event = batch(notice.message)
    await plugin.acknowledge_delivery(event, module.LLMResponse("ok"))
    assert not (await plugin._storage.load()).get(sid)
    (receipt,) = (await plugin._delivery_storage.load())[sid]
    assert receipt["status"] == "llm_received"
    return receipt


async def personal(plugin):
    user = batch(message(group=None))
    for content, when in (("交稿", LATER), ("复盘", WHEN), ("买咖啡", WHEN)):
        await plugin.set_reminder(user, content, when)
    keys = tuple(r["job_id"] for r in (await plugin._storage.load())[DM])
    groups = load_plugin_module("plan_service").PlanService(plugin)
    pid = await groups.create(user, "答辩", keys[:2])
    return user, groups, pid, keys
