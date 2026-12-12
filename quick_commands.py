"""Resolve quick commands against the last list delivered to this actor."""

from __future__ import annotations

import hashlib
import time
from collections import OrderedDict
from itertools import groupby

from core.chat.message_elements import Text
from core.chat.message_utils import MessageChain
from core.plugin import logger

from .permissions import ReminderOperation
from .job_sync import inactive
from .storage import ReminderStorageError
from .web_management import web_revision

_LIST = {"/r", "/remind", "/提", "/待办", "-r"}
_HELP = {"/r help", "/remind help", "-r help", "/待办 帮助", "/提醒 帮助", "/r h"}
_ALIASES = {
    "delete": {"rm", "d", "-", "删除"},
    "pause": {"pause", "p", "暂停"},
    "resume": {"resume", "re", "恢复"},
    "view": {"view", "v", "i", "info", "查看"},
    "add": {"add", "a", "+", "添加"},
}
_STANDALONE = {
    "/rm": "delete", "-rm": "delete", "/删除": "delete",
    "/pause": "pause", "-pause": "pause", "/暂停": "pause",
    "/resume": "resume", "-resume": "resume", "/恢复": "resume",
    "/view": "view", "-view": "view", "/查看": "view", "/v": "view", "-v": "view",
    "/i": "view", "/添加待办": "add", "/待办查": "member",
}
_REFRESH = "找不到对应任务或列表已变化，请重新发送 /r 核对后再操作。"
_HELP_TEXT = """[ 待办控制台 ]
/r 查看列表，序号在本会话内有效 5 分钟
/r add YYYY-MM-DD HH:MM 内容
/r rm <序号> 删除
/r pause <序号> 暂停
/r resume <序号> 恢复
/r view <序号> 详情
也可以使用 #短编号 或完整 job_id
管理员可用 /r all 或 /r view @昵称 查看当前会话的任务"""


def _parse(text: str):
    if text in _HELP:
        return "help", ""
    if text in _LIST or text == "-r list":
        return "list", ""
    if text in {"/r all", "/待办全部"}:
        return "all", ""
    parts = text.split(maxsplit=2)
    if len(parts) >= 2 and parts[0] in _STANDALONE:
        return _STANDALONE[parts[0]], text.split(maxsplit=1)[1]
    if len(parts) == 3 and parts[0] in _LIST:
        if parts[1] == "view" and parts[2].startswith("@"):
            return "member", parts[2]
        for action, aliases in _ALIASES.items():
            if parts[1] in aliases:
                return action, parts[2]
    return None


def _short_id(record):
    return "#" + hashlib.sha256(str(record.get("job_id", "")).encode()).hexdigest()[:10]


def _frequency(record):
    return {"daily": "每天", "weekly": "每周", "monthly": "每月", "yearly": "每年",
            "interval": f"每{record.get('interval_minutes', 30)}分"}.get(record.get("repeat"), "单次")


def _details(record):
    return "\n".join([
        "[ 任务详情 ]", f"job_id: {record['job_id']}", f"时间: {record.get('time', '未知')}",
        f"频率: {_frequency(record)}", f"状态: {'已暂停' if inactive(record) else '活动中'}",
        f"分类: {record.get('category', '无分类')}", f"重要: {'是' if record.get('important') else '否'}",
        f"创建: {record.get('created_at', '未知')}", f"创建人: {record.get('creator_name', '未知')}",
        f"内容:\n{record.get('content', '')}",
    ])


class QuickCommands:
    def __init__(self):
        self._lists = OrderedDict()
        self._sending = {}

    def reset(self):
        self._lists.clear()
        self._sending.clear()

    async def handle(self, plugin, event):
        if (event.is_stopped or not event.message.chain or getattr(event.message, "is_notice", False)
                or plugin._marked_internal(event)):
            return
        text = " ".join(m.text.strip() for m in event.message.chain if isinstance(m, Text)).strip()
        command = _parse(text)
        if not command or (plugin._is_group_event(event) and not plugin._is_event_mentioned(event)):
            return
        sid = plugin._get_sid(event)
        key = (sid, plugin._get_principal(event).actor_key)
        action, arg = command
        try:
            reply, snapshot = await self._execute(plugin, event, key, action, arg)
        except ReminderStorageError:
            reply, snapshot = "❌ 无法读取提醒数据，请联系管理员检查。", None
        event.discard(force=True)
        event.stop()
        # Pick one backend before sending. Uncertain outcomes must never be retried.
        send = getattr(plugin.ctx, "send_message_chain", None)
        if not callable(send):
            send = plugin.ctx.message_processor.send_message_chain
        ticket = object()
        if snapshot is not None:
            self._lists.pop(key, None)
            self._sending[key] = ticket
        try:
            result = await send(session=sid, chain=MessageChain([Text(reply)]))
            if getattr(result, "ok", True) is False:
                logger.warning(f"[Reminder] 快捷命令回复发送失败 sid={sid}")
            elif snapshot is not None:
                if self._sending.get(key) is not ticket:
                    # Two different lists may now be visible in either order.
                    self._lists.pop(key, None)
                elif snapshot:
                    self._lists[key] = (time.monotonic() + 300, snapshot)
                    if len(self._lists) > 256:
                        self._lists.popitem(last=False)
        finally:
            if self._sending.get(key) is ticket:
                self._sending.pop(key)

    async def _execute(self, plugin, event, key, action, arg):
        if action == "help":
            return _HELP_TEXT, None
        if action == "add":
            parts = arg.split(maxsplit=2)
            if len(parts) != 3:
                return "格式: /r add YYYY-MM-DD HH:MM 内容", None
            return await plugin.set_reminder(event, content=parts[2], time=" ".join(parts[:2])), None
        if action in {"all", "member"} and not plugin._is_admin_user(event):
            return "❌ 权限拒绝：此查询仅限管理员。", None
        records = (await plugin._storage.load()).get(key[0], [])
        if action in {"list", "all", "member"}:
            visible = [r for r in records if plugin._check_permission(event, r, ReminderOperation.VIEW)]
            if action == "member":
                name = arg.lstrip("@").strip().casefold()
                visible = [r for r in visible if name and name in r.get("creator_name", "").casefold()]
            return self._list(visible, grouped=action == "all")

        target = self._resolve(key, arg, records)
        if not target or not target.get("job_id"):
            return _REFRESH, None
        if action == "view":
            if not plugin._check_permission(event, target, ReminderOperation.VIEW):
                return "❌ 权限拒绝：您无权查看该任务。", None
            return _details(target), None
        reply = await plugin._confirmation_routes().route(
            event, f"{action}_reminder", {"job_id": target["job_id"]}, expected_record=target,
        )
        return reply, None

    @staticmethod
    def _list(records, grouped):
        if not records:
            return "[ 待办列表 ]\n空空如也", {}
        lines = ["[ 当前会话待办 ]" if grouped else "[ 可访问待办列表 ]"]
        snapshot = {}

        def creator(record):
            return record.get("creator_name", "未知") if grouped else ""

        for name, group in groupby(sorted(records, key=creator) if grouped else records, key=creator):
            if grouped:
                lines.append(f"\n👥 {name}")
            for record in group:
                index = str(len(snapshot) + 1)
                snapshot[index] = (record.get("job_id"), web_revision(record))
                lines.append(f"\n{index}. {record.get('time', '未知')} · {_frequency(record)} {_short_id(record)}")
                content = record.get("content", "")
                category = f"[{record['category']}] " if record.get("category") else ""
                status = (" ⭐" if record.get("important") else "") + (" (已暂停)" if inactive(record) else "")
                lines.append(f"   {category}{content[:40]}{'...' if len(content) > 40 else ''}{status}")
        return "\n".join(lines), snapshot

    def _resolve(self, key, arg, records):
        revision = None
        if arg.isdigit():
            expires, snapshot = self._lists.get(key, (0, {}))
            if expires <= time.monotonic() or arg not in snapshot:
                return None
            arg, revision = snapshot[arg]
        if not isinstance(arg, str) or not arg:
            return None
        if arg.startswith("#"):
            matches = [r for r in records if _short_id(r) == arg.lower()]
        else:
            matches = [r for r in records if r.get("job_id") == arg]
        if len(matches) != 1 or (revision and revision != web_revision(matches[0])):
            return None
        return matches[0]
