"""Route selected user operations through shared services and bounded approvals."""

from __future__ import annotations

from .confirmation import CheckedReminderStorage, PendingRequests, reminder_targets
from .identity import EventOrigin, PrincipalKind, event_messages
from .message_sources import (
    CONFIRMATION_REQUIRED,
    inspect_user_message,
    requires_source_selection,
)
from .permissions import ReminderOperation
from .reminder_service import MutationResult
from .time_utils import validate_random_count_params

OPERATIONS = {
    "edit_reminder": ReminderOperation.EDIT,
    "pause_reminder": ReminderOperation.PAUSE,
    "resume_reminder": ReminderOperation.RESUME,
    "delete_reminder": ReminderOperation.DELETE,
    "mark_reminder_important": ReminderOperation.MARK_IMPORTANT,
    "unmark_reminder_important": ReminderOperation.MARK_IMPORTANT,
}


class ConfirmationRoutes:
    def __init__(self, plugin):
        self.plugin = plugin
        self.pending = PendingRequests()

    @staticmethod
    def describe(item):
        reply = "确认删除" if item.delete_confirmation else "确认"
        visibility = ("确认后将在本群查询，内容可能展示给群成员。"
                      if item.context.is_group_message()
                      and item.operation in {"list_reminders", "list_delivery_issues", "list_reminder_plans"} else "")
        if item.operation == "manage_reminder_plan":
            action = item.params["action"]
            visibility = f"操作 {action}。"
            if action == "change" and "title" in item.params:
                visibility += "包含标题修改。"
            if action == "create" or item.params.get("add") or item.params.get("remove"):
                visibility += f"加入 {len(item.params.get('add', []))} 项，移出 {len(item.params.get('remove', []))} 项。"
            if action == "dissolve" or item.params.get("remove"):
                visibility += "移出或解散不删除提醒，解除计划暂停可能恢复调度。"
        target = str(item.params.get("job_id") or item.params.get("delivery_id") or "")[:160]
        if item.operation == "manage_reminder_plan":
            target = str(item.params.get("plan_id", ""))[:64]
        return (f"⏳ 待确认请求 {item.request_id}：{item.operation}。"
                f"{'目标编号：' + target + '。' if target else ''}{visibility}"
                f"请自然询问对应用户，回复“{reply}”；同类请求有多项时附编号。"
                "群聊需 @ 或回复当前机器人；5 分钟内有效。"
                "收到确认后调用 confirm_reminder_request；不需要再次询问。")

    async def route(self, event, operation, params, source_ref=None, *, needs_confirmation=False,
                    expected_record=None):
        plugin = self.plugin
        mixed = requires_source_selection(event)
        if mixed or source_ref:
            if not source_ref:
                return CONFIRMATION_REQUIRED
            try:
                event, _ = plugin._source_resolver().select(event, source_ref)
            except ValueError as error:
                return f"❌ {error}"
        if expected_record is None and not mixed and not needs_confirmation and operation not in {
            "delete_reminder", "unmark_reminder_important",
        }:
            return await self.execute(event, operation, params)
        principal = plugin._get_principal(event)
        if principal.kind is not PrincipalKind.USER:
            if mixed:
                return "❌ 此来源不是可确认的用户"
            return await self.execute(event, operation, params)
        try:
            sid = plugin._get_sid(event)
            targets = None
            important_delete = False
            critical = False
            if operation == "manage_reminder_plan":
                from .plan_service import PlanService
                from .plan_tools import safe_call

                targets = await safe_call(PlanService(plugin).confirmation_targets(event, params))
                if isinstance(targets, str):
                    return targets
            elif operation in OPERATIONS:
                targets = reminder_targets(await plugin._storage.load(), sid, params)
                if expected_record is not None and targets["records"] != [expected_record]:
                    return "❌ 目标提醒已变化，请重新发送 /r 核对后再操作。"
                if any(not plugin._check_permission(event, record, OPERATIONS[operation])
                       for record in targets["records"]):
                    return "❌ 权限拒绝：当前用户无权操作目标提醒"
                critical = operation in {"delete_reminder", "unmark_reminder_important"} and any(
                    record.get("important") for record in targets["records"])
                important_delete = critical and operation == "delete_reminder"
                if critical and not mixed and not needs_confirmation:
                    messages = event_messages(event)
                    contexts = [inspect_user_message(event, message) for message in messages]
                    parts = sid.split(":", 2)
                    if (len(parts) == 3 and parts[1] == "dm"
                            and principal.origin is EventOrigin.USER_MESSAGE
                            and contexts and all(context is not None
                                and context.sid == sid
                                and context.message.sender.user_id == parts[2]
                                for context in contexts)):
                        # Delegate conversational consent to the model, retaining ACL and snapshot checks.
                        return await self.execute(event, operation, params, targets, approved=True)
                if operation == "edit_reminder":
                    allowed, reason = plugin._check_action_permission(event, params.get("action"))
                    if not allowed:
                        return reason
            elif operation == "set_reminder":
                for allowed, reason in (plugin._check_create_permission(event),
                                        plugin._check_action_permission(event, params.get("action"))):
                    if not allowed:
                        return reason
                if params.get("time_range_end"):
                    validate_random_count_params(
                        params.get("random_count"), params.get("random_count_min"),
                        params.get("random_count_max"),
                    )
            elif operation == "review_delivery_issue":
                ledger = await plugin._delivery_storage.load()
                entry = next((item for item in ledger.get(sid, [])
                              if item.get("delivery_id") == params["delivery_id"]), None)
                if entry is None or not plugin._delivery.may_review(
                    principal, entry.get("reminder") or {}, sid, plugin._admin_acl(),
                    plugin._allowed_autonomy_sessions(),
                ):
                    return "❌ 投递记录不可访问，请重新查询"
                if params["decision"] != "dismiss":
                    return "无效处理方式"
                targets = {"kind": "delivery", "entry": entry}
            if mixed or needs_confirmation or critical:
                messages = event_messages(event)
                context = inspect_user_message(event, messages[-1]) if messages else None
                if context is None:
                    return "❌ 缺少可核验的原始用户消息，请重新提出需求"
                item = await self.pending.create(context, operation, params, targets,
                                                 delete_confirmation=important_delete)
                return self.describe(item)
            return await self.execute(event, operation, params, targets)
        except (ValueError, OSError, RuntimeError) as error:
            return f"❌ {error}"

    async def execute(self, event, operation, params, targets=None, *, approved=False):
        plugin = self.plugin
        if operation in {"list_reminder_plans", "manage_reminder_plan"}:
            from .plan_tools import execute, safe_call

            return await safe_call(execute(plugin, event, operation, params, targets))
        if operation == "review_delivery_issue":
            sid = plugin._get_sid(event)
            message, entry = await plugin._delivery.resolve(
                sid, params["delivery_id"], plugin._get_principal(event), plugin._admin_acl(),
                plugin._allowed_autonomy_sessions(), params["decision"],
                expected=targets,
            )
            return message
        if operation == "list_delivery_issues":
            return await plugin._list_delivery_issues(event)
        storage = CheckedReminderStorage(plugin._storage, targets) if targets else plugin._storage
        service = plugin._reminder_service(storage=storage, confirmed_delete=approved)
        result = await getattr(service, operation)(event, **params)
        if isinstance(result, MutationResult):
            return result.message
        if operation == "list_reminders":
            result = await plugin._append_delivery_status(event, result)
        return result

    async def confirm(self, event, request_id):
        try:
            item = await self.pending.consume(event, request_id)
            return await self.execute(item.context, item.operation, item.params, item.targets, approved=True)
        except Exception as error:
            return f"❌ 确认未完成：{error}。请核对结果后重新提出需求，勿重复提交。"
