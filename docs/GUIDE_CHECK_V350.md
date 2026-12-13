# KiraAI v3.5.0 插件接口核验

2026-12-12 · 本机 KiraAI `28c5832`（`core/config/default.py`）· 插件 `53963a1` · 静态源码核对。下文 `core/` 路径相对宿主根目录。未启动宿主、读取运行数据或验证真实平台送达。

核对了 [开发指南](kiraai-agent-guide-2026-12-10.md) 第 17 节、[v3.4.2 能力清单](kiraai-plugin-capabilities-v3.4.2.md) 与 [12 月 10 日审查](archive/AUDIT_REPORT_2026-12-10.md)。后者记录修复前状态，缺陷处理见 [12 月 12 日复查](REVIEW_2026-12-12.md) 和 [v3.5.0 复核](REVIEW_2026-12-12_V350.md)。产品取舍以 [需求第 8 节](REQUIREMENTS.md#8-2026-12-12-已确认的产品方向) 为准。

## 到期事件与权限

- **保留单独触发。** `core/plugin/context_mixins/messaging.py` 的 `ctx.publish_notice` 可携带 `extra`，默认标记提及，但没有锁定触发策略。`core/chat/message_utils.py` 定义策略，`core/workflow/src/im/stages/receive.py` 的 `RouteStage` 仅在 `trigger` 路径直接构造单消息批次。保留 [main.py](../main.py) 的 `_publish_immediate_notice` 和 `event.trigger(force=True)`，避免内部通知混入用户缓冲。该标记不强制模型发言，也不保证后续处理成功。
- **分别核对来源与授权。** [identity.py](../identity.py) 校验实例凭据，[main.py](../main.py) 的 `_get_principal` 先排除待选来源的合批。继续在 [scheduler.py](../scheduler.py) 触发、模型请求和工具调用时复核当前权限。普通聊天产生的 AI 自有回看建议只允许当前已开放会话、无动作、有限工具，并将此限制带到唤醒轮次。[config.py](../config.py) 的 `trusted_admin` 会把 `exec` 等纳入可用范围，不能仅靠清空 `action` 限权。计划分组不授予跨用户操作权。

## 被动回执能证明什么

仅关联可信的 `REMINDER_FIRE` 或 `AUTONOMY_FOLLOWUP_DUE`，用会话与 `delivery_id` 查 [投递账本](../delivery.py)。[autonomy.py](../autonomy.py) 的 `publish_notice` 用于每日自检、随机检查和旧兜底，未传投递编号。缺编号、凭据失效或来源混杂时跳过关联，不能按会话、时间或最近任务猜配。

| 证据 | 可记录 | 局限与宿主源码 |
| --- | --- | --- |
| `on.llm_response` | 沿用 [acknowledge_delivery](../main.py) 对正常响应、异常与超时的判断 | `core/agent/base_agent_executor.py` 在后续工具执行前调用响应钩子。一次模型返回无法证明整轮结束、动作完成或用户收到。 |
| `on.tool_call` 与 `on.tool_result` | 前者可见工具名、调用编号及可选事件，后者只能确认该轮观察到一个结果 | `core/agent/hook_context.py`、`tool_executor.py`、`tool.py` 显示 `set_result` 拦截、超时、未知工具也可出现结果，超过调用上限可跳过结果钩子。`ToolResult` 无标准调用编号、工具名和成功字段，不能按顺序硬配。子 Agent 的 `subagent_executor.py` 只覆盖调用前插件钩子，不能假定有主 IM 同等回执。 |
| `on.message_sent` | 按每条消息链分别累计 `result.ok` 成功和失败数，保留部分成功 | `core/workflow/src/im/stages/execute.py` 也会对空链报告失败，根标签和插件直发不经此分支。`core/chat/message_utils.py` 中 `message_id`、`history_id` 可空。结果仅反映本轮发送路径，无法证明消息内容履约或用户已读。 |

建议把这些观察作为附加字段，保留当前单次任务清理条件。只存必要的计数和时间，避免保存工具参数、结果正文及会话内容。`core/workflow/src/im/stages/finalize.py` 的整轮结果包含分步结果，不应与逐条发送重复计数。缺少观察时保持未知，允许沉默，不自动补发、重放动作或增加日常配额。历史审查提到的直发原文模式留待单独评审。

## 生命周期与存储

- 指南第 17 节的两处适配已落实。[main.py](../main.py) 优先调用 `ctx.get_plugin_data_dir()`，解析不到时兼容旧数据目录。[quick_commands.py](../quick_commands.py) 发送前选择公开接口或旧接口，只发送一次。
- `core/plugin/manager.py` 重建实例前调用终止逻辑，初始化失败时会移除实例和组件，不能依赖再次调用插件 `terminate`。SQLite 运行时接入前，须验证初始化中断能自行关闭连接，停用时先停调度并收尾在途写入，再释放存储。按 `core/plugin/plugin_context.py` 核验目录归属，只在插件专属目录使用独立库。迁移前先处理挂起的跟进事务，备份并核对任务、意图与回执，调度重建失败须可回退。

**下一轮隔离验收**覆盖同会话两条到期与聊天并发、撤权后工具被拦、工具超时、模型沉默、多条发送部分失败、热重载后迟到回执和初始化中断。按 [manifest.json](../manifest.json) 的最低版本另验可选钩子缺失时仍能加载，保留原模型回执。本文未验证最低版本。
