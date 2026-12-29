"""Ephemeral, event-bound grants for user-authored action deliveries."""

from __future__ import annotations

import re
import weakref
from copy import deepcopy
from dataclasses import dataclass

from core.plugin import logger

from .identity import (
    ENVELOPE_NAMESPACE,
    EventOrigin,
    PrincipalContext,
    PrincipalKind,
    event_adapter_name,
    event_messages,
    event_session_id,
)

ERRORS = {
    "not_bound": "自动动作没有有效的本轮授权。",
    "source_changed": "自动动作的会话或消息来源已变化。",
    "pending": "自动动作尚未收到有效的模型回执。",
    "receipt_error": "无法确认自动动作的投递状态，请先核对记录。",
    "provider_failed": "本轮模型请求失败，自动动作已停止。",
    "task_changed": "提醒已变更或取消，本轮自动动作已停止。",
    "revoked": "当前权限不允许此自动动作，授权已撤销。",
}


def report(delivery_id, reason, error=None, *, status=None):
    # Neither exception text, tool arguments nor the session ID belong in this log.
    token = delivery_id if re.fullmatch("[0-9a-f]{32}", delivery_id) else "unknown"
    state = (
        status
        if status
        in ("llm_received", "awaiting_llm", "resolved", "failed", "unconfirmed")
        else "-"
    )
    logger.warning(
        "[Reminder] action delivery_id=%s reason=%s status=%s error=%s",
        token,
        reason,
        state,
        type(error).__name__ if error else "-",
    )


def _scope(event, principal):
    """Check the original source without deriving a new actor from a later message."""
    messages = event_messages(event)
    if len(messages) != 1:
        return None
    message = messages[0]
    extra = getattr(message, "extra", None) or {}
    outer = getattr(event, "extra", None) or {}
    if not isinstance(extra, dict) or not isinstance(outer, dict):
        return None
    envelope = extra.get(ENVELOPE_NAMESPACE)
    if (
        not envelope
        or outer.get(ENVELOPE_NAMESPACE, envelope) != envelope
        or event_session_id(event) != principal.session_id
        or event_adapter_name(event) != principal.adapter_scope
        or getattr(getattr(message, "sender", None), "user_id", None)
        != principal.principal_id
    ):
        return None
    return (
        getattr(event, "event_id", None),
        id(message),
        getattr(message, "message_id", None),
        getattr(getattr(message, "group", None), "group_id", None),
        getattr(message, "self_id", None),
        envelope,
    )


@dataclass(repr=False)
class ActionTurn:
    event: weakref.ReferenceType
    principal: PrincipalContext
    scope: tuple
    job_id: str
    author: dict
    acknowledged: bool = False
    failure: str = ""

    def reject(self, reason, error=None):
        if not self.failure:
            self.failure = reason
            report(self.principal.delivery_id, reason, error)

    def valid(self, event):
        if not self.failure and (
            self.event() is not event
            or getattr(event, "is_stopped", False)
            or _scope(event, self.principal) != self.scope
        ):
            self.reject("source_changed")
        return not self.failure

    def guard(self, ctx, can_publish):
        if self.valid(ctx.event) and not can_publish(
            self.principal.session_id, self.author
        ):
            self.reject("revoked")
        if self.failure or not self.acknowledged:
            if not self.failure:
                report(self.principal.delivery_id, "pending")
            ctx.set_result("❌ " + ERRORS[self.failure or "pending"])


class ActionTurns:
    """All access is synchronous on the event loop, including post-save invalidation."""

    def __init__(self):
        self.events = {}
        self.deliveries = {}

    def get(self, event):
        turn = self.events.get(id(event))
        return turn if turn and turn.event() is event else None

    def bind(self, event, principal, item):
        key = (principal.session_id, principal.delivery_id)
        scope = _scope(event, principal)
        if (
            not principal.trusted
            or principal.kind is not PrincipalKind.USER
            or principal.origin is not EventOrigin.REMINDER_FIRE
            or not principal.action_included
            or not principal.adapter_scope
            or not principal.delivery_id
            or not item.get("action")
            or not item.get("job_id")
            or item.get("owner_type") != "user"
            or item.get("owner_id") != principal.principal_id
            or not scope
            or key in self.deliveries
            or id(event) in self.events
        ):
            report(principal.delivery_id, "binding_conflict")
            return False
        eid = id(event)
        try:
            ref = weakref.ref(event, lambda _: self._remove(eid))
        except TypeError:
            report(principal.delivery_id, "unsupported_event")
            return False
        author = {
            k: deepcopy(item[k])
            for k in ("action_author", "owner_type", "owner_id", "owner_adapter_name")
            if k in item
        }
        turn = ActionTurn(ref, principal, deepcopy(scope), item["job_id"], author)
        self.events[eid] = self.deliveries[key] = turn
        return True

    def pending(self, sid, delivery_id):
        turn = self.deliveries.get((sid, delivery_id))
        if not turn or turn.failure or turn.acknowledged:
            return False
        event = turn.event()
        return event is not None and not getattr(event, "is_stopped", False)

    def _remove(self, eid):
        turn = self.events.pop(eid, None)
        if turn:
            self.deliveries.pop(
                (turn.principal.session_id, turn.principal.delivery_id), None
            )

    def finish(self, event):
        self._remove(id(event))

    def close(self):
        for turn in list(self.events.values()):
            event = turn.event()
            if event is not None:
                event.stop()
        self.events.clear()
        self.deliveries.clear()

    def changed(self, sid, before, after):
        if not self.events:
            return
        # Receipt cleanup bypasses the scheduler commit. Explicit edits do not.
        old = {item.get("job_id"): item for item in before.get(sid, [])}
        new = {item.get("job_id"): item for item in after.get(sid, [])}
        for turn in list(self.events.values()):
            if turn.principal.session_id == sid and old.get(turn.job_id) != new.get(
                turn.job_id
            ):
                turn.reject("task_changed")
