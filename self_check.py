"""Request-local self checks. Never delegate a user's identity to an AI wake-up."""

import re
import uuid
import weakref
from dataclasses import dataclass

from core.chat.message_elements import Text
from core.plugin import logger, on

from .config import AUTONOMOUS_MANAGER
from .identity import (
    IDENTITY_SCHEMA_VERSION,
    UNTRUSTED_IDS,
    EventOrigin,
    PrincipalKind,
    build_bot_principal_id,
    event_messages,
    event_session_id,
)
from .job_sync import reminder_job_commit
from .message_sources import inspect_user_message
from .storage import in_session
from .time_utils import get_local_now, parse_time_string

try:
    from core.agent.tool import ToolSet
    from core.tag import BaseTag, TagSet, tag_registry
    from core.utils.tool_utils import BaseTool
except ImportError:
    BaseTag = BaseTool = object
    ToolSet = TagSet = tag_registry = None


CAPABILITY = "reminder.self_check"
PREFIX = "self_check_"


class CheckRejected(Exception):
    """A rejected request must leave the reminder transaction without writing."""


def is_self_check(item):
    return (
        "self_check_session" in item
        or re.fullmatch(PREFIX + "[0-9a-f]{32}", str(item.get("job_id", "")))
        is not None
    )


def adapter_self_id(adapter):
    config = getattr(adapter, "config", {}) or {}
    return str(
        config.get("self_id")
        or config.get("bot_pid")
        or getattr(adapter, "self_id", "")
        or "unknown"
    )


def supported():
    # The host installs persistent tags *after* request hooks. They can run during parsing.
    return (
        tag_registry is not None
        and hasattr(on, "tool_call")
        and hasattr(tag_registry, "get_all_root")
        and not tag_registry.get_all()
        and not tag_registry.get_all_root()
    )


class CheckTool(BaseTool):
    name = "schedule_self_check"
    description = (
        "为自己安排一次回看。在当前已开放的会话中，你可以根据上下文主动决定何时再关注这件事。"
        "到时可结合最新情况回应、保持沉默或另约时间。为用户设置提醒请用 set_reminder。"
    )
    parameters = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "time": {
                "type": "string",
                "description": "回看时间，按服务器本地时间填写 YYYY-MM-DD HH:MM",
            },
            "note": {"type": "string", "description": "留给自己的简短回看缘由"},
        },
        "required": ["time", "note"],
    }

    def __init__(self, checks, event):
        super().__init__()
        self.checks = checks
        self.event = event
        self.sid = event_session_id(event)

    async def execute(self, event, **args):
        if (
            event is not self.event
            or self.sid != event_session_id(event)
            or self.checks.closed
            or self.checks.plugin._checks() is not self.checks
        ):
            return "❌ 回看工具仅限原会话本轮使用。"
        return await self.checks.plugin.schedule_self_check(event, **args)


class CheckText(BaseTag):
    name = "text"
    description = "<text>some text</text> # 纯文本消息"

    def __init__(self, checks, event):
        super().__init__()
        self.checks = checks
        self.event = event

    async def handle(self, value, **kwargs):
        if value and await self.checks.can_renew(self.event):
            return [Text(value)]
        return []


@dataclass
class CheckTurn:
    event: weakref.ReferenceType
    sid: str
    delivery_id: str
    claimed: bool = False
    acknowledged: bool = False


class SelfChecks:
    def __init__(self, plugin):
        self.plugin = plugin
        self.turns: dict[int, CheckTurn] = {}
        self.closed = False

    def track(self, event, delivery_id):
        key = id(event)
        ref = weakref.ref(event, lambda _: self.turns.pop(key, None))
        self.turns[key] = CheckTurn(ref, event_session_id(event), delivery_id)

    def close(self):
        self.closed = True
        for turn in list(self.turns.values()):
            if event := turn.event():
                event.stop()
        self.turns.clear()

    def _bot(self, sid):
        cfg = self.plugin.config
        if (
            self.closed
            or not cfg.autonomy_enabled
            or sid not in cfg.allowed_sessions
            or cfg.autonomy_mode
            not in {"plan_only", "act_with_confirm", "trusted_admin"}
            or "set_reminder" not in cfg.effective_autonomy_tools()
            or not supported()
        ):
            return None
        parts = sid.split(":", 2)
        if len(parts) != 3:
            return None
        adapter_name, kind, target = parts
        if kind not in {"dm", "gm"} or not target:
            return None
        lookup = getattr(
            getattr(self.plugin.ctx, "adapter_mgr", None), "get_adapter", None
        )
        adapter = lookup(adapter_name) if callable(lookup) else None
        bot_id = adapter_self_id(adapter)
        if (
            bot_id in UNTRUSTED_IDS
            or getattr(getattr(adapter, "info", None), "name", "") != adapter_name
        ):
            return None
        return bot_id

    def permits_record(self, sid, item):
        bot = self._bot(sid)
        adapter = sid.split(":", 1)[0]
        return bool(
            bot
            and item.get("self_check_session") == sid
            and str(item.get("job_id", "")).startswith(PREFIX)
            and item.get("owner_type") == "bot"
            and item.get("owner_adapter_name") == adapter
            and item.get("owner_id") == build_bot_principal_id(adapter, bot)
            and item.get("managed_by") == AUTONOMOUS_MANAGER
            and item.get("repeat") == "none"
            and not item.get("action")
            and not item.get("intent_id")
        )

    def _source_bot(self, event, *, before_ack=False):
        sid = event_session_id(event)
        bot = self._bot(sid)
        messages = event_messages(event)
        if not bot or not messages or getattr(event, "is_stopped", False):
            return None
        turn = self.turns.get(id(event))
        if turn or self.plugin._marked_internal(event):
            principal = self.plugin._get_principal(event)
            if (
                turn
                and turn.sid == sid
                and turn.claimed
                and (before_ack or turn.acknowledged)
                and principal.trusted
                and principal.kind is PrincipalKind.BOT
                and principal.origin is EventOrigin.AUTONOMY_FOLLOWUP_DUE
                and principal.capabilities == {CAPABILITY}
                and len(messages) == 1
                and principal.bot_id == bot
                and not principal.action_included
                and principal.principal_id
                == build_bot_principal_id(principal.adapter_scope, bot)
                and principal.delegated_owner_id == principal.principal_id
                and turn.delivery_id == principal.delivery_id
            ):
                return bot
            return None
        _, kind, target = sid.split(":", 2)
        for message in messages:
            source = inspect_user_message(event, message)
            if (
                not source
                or source.message.self_id != bot
                or source.message.sender.user_id == bot
                or (kind == "gm") != (getattr(message, "group", None) is not None)
                or (kind == "dm" and source.message.sender.user_id != target)
            ):
                return None
        return bot

    async def can_renew(self, event, *, before_ack=False):
        sid = event_session_id(event)
        return (
            id(event) in self.turns
            and await self.plugin._autonomy_coordinator().permits_event(
                sid, followup=True
            )
            and bool(self._source_bot(event, before_ack=before_ack))
        )

    async def configure(self, event, request, tags):
        """Run after host tools, before the host renders the request's tag descriptions."""
        p = self.plugin
        sid = event_session_id(event)
        turn = self.turns.get(id(event))
        if not turn and not p._marked_internal(event):
            if (
                self._source_bot(event)
                and isinstance(tags, TagSet)
                and isinstance(request.tool_set, ToolSet)
                and CheckTool.name not in request.tool_set
                and await p._autonomy_coordinator().permits_event(sid, followup=True)
            ):
                # Do not mutate the parent tool pool captured by subagents.
                request.tool_set = ToolSet(
                    [*request.tool_set.tools, CheckTool(self, event)]
                )
            return

        principal = p._get_principal(event)
        if not turn and CAPABILITY not in principal.capabilities:
            return
        ready = False
        try:
            delivery_id = principal.delivery_id
            if (
                not turn
                or not ToolSet
                or not isinstance(tags, TagSet)
                or turn.claimed
                or turn.delivery_id != delivery_id
                or turn.sid != sid
            ):
                return
            turn.claimed = True
            item = await p._delivery.pending_snapshot(sid, delivery_id)
            if (
                not item
                or not await self.can_renew(event, before_ack=True)
                or not self.permits_record(sid, item)
            ):
                return
            tags.unregister(
                *(tag.name for tag in [*tags.get_all(), *tags.get_all_root()])
            )
            tags.register(CheckText(self, event))
            request.tool_set = ToolSet([CheckTool(self, event)])
            ready = True
        finally:
            if not ready:
                event.stop()
                request.tool_set = ToolSet() if ToolSet else None

    async def schedule(self, event, time, note):
        try:
            when = parse_time_string(time)
        except (TypeError, ValueError):
            return "❌ 请使用 YYYY-MM-DD HH:MM 格式的回看时间。"
        if not isinstance(note, str) or not note.strip():
            return "❌ 请提供回看缘由。"
        p = self.plugin
        sid = event_session_id(event)
        try:
            sync = reminder_job_commit(
                sid,
                add_job=p._add_job,
                remove_job=lambda key: p._scheduler.remove_job(key),
                get_scheduler=lambda: p._scheduler,
            )
            # Use the same lock order as paired follow-ups and recheck at the write boundary.
            async with (
                p._autonomy_storage.read() as state,
                in_session(p._storage, sid).modify(after_save=sync) as data,
            ):
                state.setdefault("sessions", {})
                bot = self._source_bot(event)
                if (
                    not bot
                    or sid != event_session_id(event)
                    or not p._autonomy_coordinator().permits(state, sid, followup=True)
                ):
                    raise CheckRejected("当前会话或来源未获自主回看授权。")
                now = get_local_now()
                if when <= now:
                    raise CheckRejected("请提供未来的回看时间。")
                adapter, kind, _ = sid.split(":", 2)
                owner = build_bot_principal_id(adapter, bot)
                record = {
                    "job_id": PREFIX + uuid.uuid4().hex,
                    "self_check_session": sid,
                    "identity_schema": IDENTITY_SCHEMA_VERSION,
                    "managed_by": AUTONOMOUS_MANAGER,
                    "owner_type": "bot",
                    "owner_id": owner,
                    "owner_adapter_name": adapter,
                    "creator_name": "KiraAI",
                    "owner_name": "KiraAI",
                    "creator_id": owner,
                    "created_by_type": "bot",
                    "created_by_id": owner,
                    "created_by_adapter_name": adapter,
                    "visibility": "session_readonly",
                    "session_type": kind,
                    "repeat": "none",
                    "content": note.strip(),
                    "time": when.strftime("%Y-%m-%d %H:%M"),
                    "created_at": now.strftime("%Y-%m-%d %H:%M"),
                }
                data.setdefault(sid, []).append(record)
            return f"已安排自主回看 {record['time']}，job_id: {record['job_id']}"
        except CheckRejected as error:
            return f"❌ {error}"
        except Exception as error:
            logger.error(f"[Reminder] Self check scheduling failed: {error}")
            return "❌ 自主回看未能完成登记，请核对列表。"
