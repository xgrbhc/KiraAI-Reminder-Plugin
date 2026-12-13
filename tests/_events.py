"""Real KiraAI event shapes for isolated confirmation tests."""

import time
import uuid
from types import SimpleNamespace

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from core.chat.message_elements import Text
from core.chat.message_utils import KiraIMMessage, KiraMessageBatchEvent, KiraMessageEvent, MessageChain
from core.chat.session import User, Group, Session


@pytest.fixture(name="plugin")
def group_plugin(reminder_main, tmp_path):
    ctx = SimpleNamespace(get_plugin_data_dir=lambda: tmp_path)
    instance = reminder_main.ReminderPlugin(ctx, {
        "group_create_policy": "all", "admin_users": ["QQ:alice"],
    })
    instance._scheduler = AsyncIOScheduler()
    return instance


def message(user="alice", text="请处理提醒", *, mentioned=True, group="group-1", bot="bot-1", **kwargs):
    return KiraIMMessage(
        message_id=uuid.uuid4().hex, self_id=bot, timestamp=int(time.time()),
        sender=User(user, user.title()), group=Group(group, group) if group else None,
        chain=MessageChain([Text(text)]), is_mentioned=mentioned, **kwargs,
    )


def batch(*messages, adapter="QQ"):
    first = messages[0]
    return KiraMessageBatchEvent(
        supported_elements=[], timestamp=int(time.time()), adapter=SimpleNamespace(name=adapter),
        session=Session(adapter, "gm" if first.group else "dm",
                        first.group.group_id if first.group else first.sender.user_id),
        messages=list(messages),
    )


async def observe(plugin, msg, adapter="QQ"):
    raw = KiraMessageEvent([], int(time.time()), msg, adapter=SimpleNamespace(name=adapter))
    await plugin.observe_reminder_confirmation(raw)
    return batch(msg, adapter=adapter)
