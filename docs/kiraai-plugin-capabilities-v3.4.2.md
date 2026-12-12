# KiraAI 插件能力清单

适用宿主 **KiraAI v3.4.2**（本地提交 `06545ae`）。核对日期 2026-12-10。本页按插件能调用或注册的能力查找入口，覆盖宿主公开导出、插件上下文、事件调用点、WebUI 接口，以及已核对的内置插件和测试。源码链接假定 `KiraAI/` 和 `KiraAI-Reminder-Plugin/` 是同级目录。另见[固定版本源码](https://github.com/KiraAI-Dev/KiraAI/tree/v3.4.2)和[开发及迁移指南](kiraai-agent-guide-2026-12-10.md)。

| 想做的事 | 从哪里开始 |
| --- | --- |
| 让模型创建提醒、查询状态、读业务数据 | [工具、标签与请求注入](#tools) |
| 对消息、LLM 输出、工具调用或发送结果作响应 | [事件 Hook](#hooks) |
| 到点让 KiraAI 处理提醒，或直接发一条固定消息 | [投递、路由与调度](#delivery) |
| 查消息、会话上下文、模型或人设 | [会话与历史](#sessions) · [模型、服务与媒体](#models) |
| 加管理页、HTTP API、WebSocket 或仪表盘卡片 | [WebUI](#webui) |
| 加一种模型、聊天平台或给现有平台扩展能力 | [Provider 和 Adapter 扩展](#extensions) |
| 单独让模型处理一件事，或委派有后续上下文的任务 | [独立 Agent、子 Agent、MCP 和 Skills](#agents) |
| 核对旧指南覆盖范围、官网缺项和源码验证入口 | [文档核对](#docs) · [源码示例与验证](#verification) |

<a id="lifecycle"></a>

## 1. 载入入口、配置与持久化

- 宿主扫描 `data/plugins/`，依次尝试 `main.py`、`plugin.py`、`__init__.py`。插件类从 `core.plugin` 导入 `BasePlugin`，实现异步 `initialize()`、`terminate()`。宿主传入 `ctx` 与 `cfg`，基类挂为 `self.ctx`、`self.plugin_cfg`。官网要求提供 `manifest.json`；宿主加载器对缺失插件 ID 可回退到目录名。首次发布尤其要固定 ID，因为它参与配置和数据路径。
- `manifest.json` 承载 ID、展示名、版本、兼容约束、作者、仓库、图标和本地化信息等。`core_version` 在导入前匹配宿主版本。按实际验证范围声明，跨大版本不兼容时可以设上界。宿主 WebUI 支持 GitHub 来源和 ZIP 安装、启停、配置更新、重新加载、卸载及安装更新任务。
- `schema.json` 生成 WebUI 配置表单，宿主持久化到 `data/config/plugins/<plugin_id>.json`。已有普通值优先于默认值，section 按对象递归补缺失项。配置写入按顶层键合并，提交 section 应保留仍需使用的其他子键；启用中的实例会重新初始化。表单类型包括 `string`、`integer`、`float`、`sensitive`、`switch`、`list`、`json`、`yaml`、`editor`、`textarea`、`markdown`、`model_select`、`multi_select`、`persona_select`、`session_select`、`section`、`info`，旧 `enum` 保留兼容。表单展示与业务输入验证是两件事，尤其是权限、日期和兼容迁移。
- `ctx.get_plugin_data_dir()` 从已加载插件的调用模块解析归属，返回专属 `data/plugin_data/<plugin_id>/` 时会确保它存在，模块归属不可解析时可返回 `None`。业务文件和插件自己的 SQLite 放在这里，不依赖源码目录或宿主数据库内部表。`ctx.config.get_config(...)` 可读宿主配置，写入宿主全局配置会影响其他组件。`sensitive` 控制表单显示，凭据仍须按敏感数据处理。
- 初始化成功后才绑定声明式 Tool、Hook、Tag 和 WebUI 组件。宿主清理通过其生命周期登记的路由、钩子、工具、预设、Adapter、Provider、能力和主题。插件负责取消并等待自建任务、关连接、撤销手动订阅、清理手工注册项和处理初始化中途失败。模块重载与配置重新初始化是不同路径，二者都应验证。插件 Python 与宿主同进程执行，沙箱与安装来源的可信性应按宿主执行环境理解。
- 常用包级导出为 `BasePlugin`、`PluginContext`、`register`、`register_tool`、`on`、`Priority`、`EventType`、`PluginPage`、`PageMenu`、`SubAgentPreset`、`PluginAgentExecutor`、`ToolCallContext`、`logger`。`PluginManager` 和 `PluginInfo` 也有导出，实例管理和安装流程由宿主控制。日志用 `from core.plugin import logger`。

[插件导出](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/plugin/__init__.py) · [管理器](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/plugin/manager.py) · [配置字段定义](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/config/config_field.py) · [安装路由](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/webui/routes/plugins.py) · [官网 manifest](https://docs.kira-ai.top/zh/development/plugins/manifest.html) · [官网 schema](https://docs.kira-ai.top/zh/development/plugins/config-system.html)

<a id="hooks"></a>

## 2. 事件 Hook

当前宿主的 **16 个** `@on` 装饰器如下。参数栏不含 `self`；通用事件用实际参数类型，必要时接收额外位置或关键字参数。优先级从高到低执行，普通插件使用 `HIGH / MEDIUM / LOW` 或适当数值，系统优先级留给宿主。

| Hook | 宿主传入 | 能做什么 |
| --- | --- | --- |
| `im_message` | `event: KiraMessageEvent` | 最早收到单条 IM 消息；用 `trigger`、`buffer`、`flush` 或 `discard` 设置策略。 |
| `message_buffered` | `sid: str` | 收到缓冲通知，按 SID 查询。这里没有整条消息对象。 |
| `im_batch_message` | `event: KiraMessageBatchEvent` | 在模型请求前处理合并批次；群聊要保留每条消息的真实发言人与来源。 |
| `llm_request` | `event, request, tag_set` | 改本次请求的提示词、`ToolSet` 或 XML 标签表。 |
| `llm_response` | `event, response` | 观察主 Agent 每步模型输出，包括只返回工具调用的中间步。 |
| `tool_call` | `ctx: ToolCallContext` | 目标已解析但还未执行。可改 `ctx.arguments`，或用 `ctx.set_result(ToolResult / str)` 跳过该工具。独立调用的 `ctx.event` 可能为空。 |
| `tool_result` | `event, result: ToolResult` | 处理工具结果。主 Agent 与子 Agent 的执行路径和停止行为需分别核对。 |
| `after_xml_parse` | `event, actions` | 在发送前检查或调整解析后的 `MessageChain / RootTagAction` 列表。 |
| `message_sent` | `event, chain, result: KiraIMSentResult` | 处理主 IM 工作流的逐条发送结果。直接调用所有底层发送方法并不会保证触发该 Hook。 |
| `step_result` | `event, step_result` | 取得这一步的输出与发送结果。 |
| `final_result` | `event, final_result` | 整轮聚合，读取 `step_results`，发生在该轮上下文写回前。消息发出后不能通过此 Hook 撤回。 |
| `comment` | `event: KiraCommentEvent` | 处理适配器提供的评论；确认能力和接管条件后再 `stop()`。 |
| `custom_event` | `event: KiraCustomEvent` | 按可选 `event_name=` 处理插件自定义事件。发送侧用 `await ctx.emit_custom_event(...)`。 |
| `loaded` | 无业务参数 | 所有插件初次加载后的生命周期通知。单插件热重载逻辑仍放到 `initialize()`。 |
| `shutdown` | 无业务参数 | 宿主退出前通知。插件被单独禁用时的清理仍在 `terminate()`。 |
| `exception` | `event_or_none, exc_event` | 处理宿主转交的事件相关异常。错误上下文可能没有 IM 源事件。 |

`event.stop()` 的影响取决于当前阶段。用 `ToolCallContext.set_result` 短路单次工具，和停止消息链或整个轮次是不同操作。`ctx.event_bus` 可用，但 IM 单条、IM 批次、评论及自定义事件已有宿主固定处理器，应通过 Hook 接入。手动订阅会话更新等系统事件时，注册与注销使用同一函数引用；`publish` 返回只说明放入队列。合成事件 payload 仍需要校验，尤其不能当作真实用户授权。

[装饰器与 Hook 参数](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/plugin/decorators.py) · [事件类型和异常处理](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/plugin/handlers.py) · [事件总线](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/event_bus.py) · [主 Agent 触发点](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/agent/agent_executor.py) · [子 Agent 触发点](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/agent/subagent_executor.py) · [IM 分阶段实现](https://github.com/xxynet/KiraAI/tree/06545ae5db496d808d5c67d1201e5cace6329455/core/workflow/src/im/stages) · [官网 Hook 及 Tool](https://docs.kira-ai.top/zh/development/plugins/hooks.html)

<a id="tools"></a>

## 3. 工具、标签与请求注入

- `@register.tool(name, description, params)` 或包级别名 `@register_tool` 注册 LLM 工具。类方法首个业务参数是触发事件，其余按 JSON schema 名称接收。模型传参、来源主体、会话范围和动作授权都在工具边界检查。结果可返回文本或 `ToolResult`。
- 复杂工具可继承 `BaseTool`；在 `llm_request` 中通过 `request.tool_set.add(...)` 和 `remove(...)` 只调整本次请求。`ToolSet.tools` 是工具对象列表，`get()` 按名称取对象，`to_list()` 生成模型传输层的 schema。`ctx.tool_mgr` 允许全局注册与注销，手工注册时应占用独立名称并主动解绑。普通插件优先用声明式插件归属管理。
- `ToolResult.text` 是普通结果。`attachments` 供后续附件发送流程使用，`media_refs` 传给模型看图；图片引用可用 `await store_session_media(...)` 生成。授权落点在插件，模型传来的文件名不能替代会话内文件映射。
- `@register.tag(name, description, parent="msg")` 处理 XML 标签。消息内标签产出消息元素，`parent=None` 可生成独立的根动作。动态标签与权限随本次请求的 `tag_set` 变化。发送图像标签名与存档媒体元素类型不同，分别查询当前 TagSet 和消息类型。
- `LLMRequest` 有结构化消息、`system_prompt`、`user_prompt`、`tool_set`、模型输出约束等；`Prompt` 可加独立具名段。已有时间、会话与记忆段可能移到 user 消息且标为 `persist=False`。提取真实用户内容时同时检查参与者和事件来源，保留原模型请求需要的临时提示。主 Agent 仍从旧配置键 `max_tool_calls_per_turn` 读值，在 v3.4.2 按步限制工具数；还可设置超时和结果截断。

[Tool 管理器](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/agent/func_tool_manager.py) · [ToolSet / ToolResult](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/agent/tool.py) · [ToolCallContext](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/agent/hook_context.py) · [Tag 注册](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/tag/tag_registry.py) · [Prompt](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/prompt_manager.py) · [工具设置映射](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/config/tool_execution.py) · [媒体引用](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/utils/media_refs.py)

<a id="delivery"></a>

## 4. 投递、路由与调度

| 入口 | 适用场景与边界 |
| --- | --- |
| `await ctx.publish_notice(session, chain, is_mentioned=True, extra=...)` | 构造系统通知并经 IM 事件总线进入管线，适合需要 KiraAI 理解到期事项并决定如何回应的场景。入队成功不代表 LLM 已处理或消息已送达，系统事件也不是用户确认。`extra` 是版本相关参数。 |
| `await ctx.send_message_chain(session, chain, bot=...)` | 通过宿主统一路由直接发送，检查 `KiraIMSentResult.ok / err / message_id / history_id`。返回语义还受实际 Adapter 约束。参数 `bot` 是出站身份，可省略。 |
| `ctx.get_buffer(sid)`、`await ctx.flush_session_messages(sid, filter_fn=...)` | 查询缓冲或触发处理已有输入。同步谓词决定匹配范围，返回值指是否发布了批次。缓冲器的内部列表和锁不适合当作业务队列。 |
| `Session`、路由 SID、历史 ID | IM 会话通常是 `adapter_name:dm\|gm:session_id`。公开路由可解析某些内部会话 ID，但字段语义不同。平台消息 ID 应限定会话，必要时限定 bot 实例。内置网页聊天为 `webchat:dm:admin`。 |
| `MessageChain`、消息元素和能力元数据 | 复用 `Text`、`Image`、`At`、`Reply`、`Forward`、`Record`、`File`、`Video`、`Sticker` 等。是否支持由适配器能力与消息元数据决定。 |
| 插件自带的时间驱动任务 | 扫描的注册面没有通用 cron、持久化调度注册或自动重试接口。宿主提供生命周期、数据位置和消息投递。业务层负责时间计算、恢复、并发去重和失败落盘；Reminder Plugin 在自己的依赖和调度层实现。 |

路线选择：需要送达回执的固定消息走直接投递；想让模型在已有 IM 轮次接收新增上下文，可用 `steer_main_agent`，没有活跃轮次时由业务决定是否另发通知。跨会话发送时，调用侧必须先核对目标真实性与权限。`ctx.message_processor` 是旧兼容面，`ctx.message_delivery`、`ctx.message_router`、`ctx.session_buffer_mgr` 是当前宿主工作流装配层，优先调用上表公开接口。

[PluginContext 投递实现](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/plugin/plugin_context.py#L519) · [消息路由](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/chat/message_router.py) · [消息对象](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/chat/message_utils.py) · [网页聊天 Adapter](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/adapter/builtin/webchat/webchat.py)

<a id="sessions"></a>

## 5. 会话、历史和跨插件协作

- `ctx.session_mgr` 管 LLM 上下文和会话元数据。用异步 `get_session`、`get_sessions(include_content=False)`、`resolve_session`、`get_session_message_counts` 查询；用 `update_session` 改元数据或显式替换内容，用 `update_memory` 追加。`get_session(..., ensure_session=False)` 避免只读路径意外建会话。改返回的快照不会写回。清空上下文用 `update_session(sid, content=[])`，不要用删除会话替代。`ctx.get_session_capabilities(sid)` 取得全局和会话覆盖后的能力；需要修改覆盖时通过 SessionManager 接口。
- `ctx.message_history` 管平台实际收发的结构化存档。列表、搜索、批量筛选与按 LLM 上下文引用查找返回 `MessageHistoryPage`。常用 `list_messages`、`get_messages`、`search_messages`、`get_messages_by_llm_message_id`。按内部历史 ID 或会话和平台 ID 查单条用 `get_message`。`get_linked_memory` 查仍保留的模型上下文；`read_messages` 按历史内部 ID 取前后文，返回带 `anchor_id` 与两侧分页标记的字典。历史服务本身不替插件判断跨会话权限，也不回平台拉历史。
- `ctx.get_plugin_inst(plugin_id)` 可查现有插件实例，适合双方约定的公共方法；处理未启用、未安装或重载回收，不跨生命周期长期缓存实例引用。松耦合通知用 `ctx.emit_custom_event(event_name, payload=...)` 与 `@on.custom_event(event_name=...)`。payload 是业务约定，重要动作要走各自的授权和结果检查。
- `ctx.get_lang()` 和 `ctx.get_timezone()` 读取宿主语言与时区配置。时间语义、重复计划和升级迁移仍由插件定义。不要用会话标题反推权限或用户时区。

[会话管理器](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/chat/session_manager.py) · [结构化历史服务](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/chat/message_history.py) · [官方 PluginContext](https://docs.kira-ai.top/zh/development/plugins/context.html)

<a id="models"></a>

## 6. 模型、媒体及提供给插件的宿主服务

| 能力 | 可查入口 |
| --- | --- |
| LLM 客户端 | `ctx.get_default_llm_client(session=...)`、`ctx.get_default_fast_llm_client()`、`ctx.get_llm_client(model_uuid=... / llm_type=...)`。会话级选择应传存储的 Session，缺模型或不可用要检查 `None`，并处理使用期间的 Provider 异常。 |
| Embedding | `ctx.get_default_embedding_client()`、`ctx.get_embedding_client(model_uuid, default=...)`。 |
| 其他模型 | `ctx.provider_mgr` 可读取模型和 Provider。宿主支持 LLM、TTS、STT、Embedding、Rerank、Image、Video、Decision；VLM 是一项默认 LLM 客户端选择。含 `get_default_vlm`、`get_default_tts`、`get_default_stt`、`get_default_image`、`get_default_video`、`get_default_rerank`、`get_default_decision`。DECISION 客户端提供异步 `noul`（是非概率）、`choice`（选项）和 `score`（按分级评分）。没有对应 Provider 或模型配置时按所用 getter 的返回和异常契约处理。 |
| 模型身份 | 引用为 `provider_id:model_id`。`model_id` 是宿主内部标识，`model_name` 是上游 API 用的名字。用 `get_model_info` / `get_model_infos` 核对，不按展示名猜引用。 |
| 人设与贴纸 | `ctx.persona_mgr` 提供读取和更新人设、活动人设、参考图接口；`ctx.sticker_mgr` 提供贴纸注册、描述更新、查询缓存和回调。`ctx.sticker_manager` 是旧名字只读别名。`ctx.image_desc_cache` 为宿主图片描述缓存。 |
| 媒体辅助 | `core.utils.common_utils` 的 `text_to_speech`、`speech_to_text`、`desc_img`、`generate_image`、`image_to_image`；消息元素的 `to_path() / to_base64() / to_data_url()`；图片压缩和私有媒体引用另见源码。 |
| 网络与路径 | `core.utils.network` 有异步 JSON、下载和取文件字节；工具输入是 URL 时先验证允许的目标和大小。`get_data_path`、`get_config_path` 用于核对宿主布局，插件私有状态用上下文数据目录。 |
| 日志、DB 与 Prompt | 包级 `logger`，宿主 `ctx.config`，业务表服务 `ctx.db`，提示管理器 `ctx.prompt_mgr`。DB 与 PromptManager 的具体方法按目标版本核对。插件数据和私有 schema 留在插件，查询会话及历史走已有服务。 |

[Provider 管理器](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/provider/provider_manager.py) · [模型类型与客户端](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/provider/provider.py) · [Decision 返回模型](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/provider/decision_model.py) · [人设](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/persona/persona_manager.py) · [贴纸](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/sticker_manager.py) · [媒体辅助](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/utils/common_utils.py) · [网络](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/utils/network.py) · [官网 Provider](https://docs.kira-ai.top/zh/development/providers.html)

<a id="agents"></a>

## 7. 独立 Agent、子 Agent、MCP 和 Skills

| 功能 | 调用方式与边界 |
| --- | --- |
| 独立、等一次结果 | `await ctx.run_agent(prompt, tools=..., model_group=..., max_steps=...)` 在新上下文执行，返回最终 `LLMResponse`。省略模型时取全局默认。显式传入该次允许的工具。v3.4.2 签名接收 `**kwargs`，但当前方法体不向执行器转发这些额外值，使用具名支持参数。 |
| 自定义独立执行器 | `ctx.create_agent_executor(...)` 返回 `PluginAgentExecutor`，可传 request、工具、Hook、执行配置、结果回调。这个方法只构造；用执行器的 `queue` 等接口启动并管理停止。它不自动套入某个 IM 会话。 |
| 补充当前 IM 轮次 | `ctx.steer_main_agent(target, message)` 是同步调用，应在工作流事件循环内用。接受后进入唯一活跃轮次的下一次模型请求。返回 `True` 是入队结果。 |
| 注册可委派的子 Agent | `await ctx.register_subagent(SubAgentPreset(...))`，返回预设标识和设置；`await ctx.unregister_subagent(preset_id)` 可提前撤回自己的预设。预设支持模型、persona/custom/mixed 指令、步骤、工具与 Skills、会话范围以及私有工具实例。停用会清理运行时定义并保留已有子会话。`ctx.subagent_mgr` 是底层管理服务，普通插件优先用上下文入口。 |
| MCP | `ctx.mcp_mgr` 可选。宿主维护服务器连接、工具启停、服务器会话范围，并合入对应工作流的工具集。插件新增自己的业务工具可直接使用 Tool。已注册 MCP 工具的可见性取决于会话和执行器配置。 |
| Skills | `ctx.skills_mgr` 负责技能扫描、启用、作用域及提示构建。主工作流按宿主选择注入，子 Agent 可在预设中限制技能。普通插件通过公开请求 Hook 或工具扩展能力，无需假定插件清单会自动注册一个 Skill。 |

[PluginContext 实现](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/plugin/plugin_context.py) · [独立执行器](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/plugin/plugin_agent_executor.py) · [子 Agent 预设](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/plugin/subagent.py) · [MCP](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/agent/mcp_mgr.py) · [Skills](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/agent/skills_mgr.py) · [官网相关章节](https://docs.kira-ai.top/zh/development/plugins/context.html)

<a id="extensions"></a>

## 8. Provider 与 Adapter 扩展

- `await ctx.register_provider(relative_path)` 给宿主新增一种 Provider 类型，组件目录内按 Provider 约定提供 `provider.py`、manifest、schema 与客户端类。返回的类型标识用于 `unregister_provider(provider_format)`。可复用包级客户端基类，再按需要实现对应模型方法。注册类型与为某个账号/模型填配置是两步。
- `await ctx.register_adapter(relative_path)` 给宿主新增 Adapter 类型。组件目录提供适配器入口、清单、配置结构；实际账号由宿主管理。`unregister_adapter(platform)` 用于显式提前撤回自己的类型。读取已有账号用 `ctx.adapter_mgr.get_adapter(name)`，用 `get_adapters_info()` 发现实例；`name` 是配置实例名，`platform` 是平台类型。
- 消费已有能力时，从 `core.adapter` 导入 `IMCapability` 或 `FeedCapability`，用 `adapter.get_capability(...)` 获取，处理实例缺失或匹配不唯一。IM 提供私聊、群聊和 `get_message_metadata()`；Feed 提供读取、搜索、发帖、评论和相应元数据。平台专有事件、权限和 action 按每个实现核对，不能从一个 QQ 客户端推导所有 Adapter。
- 增强既有适配器用 `await ctx.register_adapter_capability(platform=..., capability_type=..., factory=...)`。同步工厂接收该平台每个账号的 `BaseAdapter` 并创建新能力实例，可实现异步初始化和清理。宿主兼顾当前和以后出现的账号，拒绝抢占现有同类能力，并在停用时按归属清理。要提前撤回时用 `await ctx.unregister_adapter_capability(...)`。能力生命周期回调里避免嵌套改注册表。
- 在本地版本里，`BaseCapability`、`BaseAdapter`、`AdapterContext`、`IMCapability`、`FeedCapability` 及 Feed 数据类型有包级导出。平台原生的 `get_client()`、群管理和消息检索等不构成统一跨平台契约。对通过适配器底层直发的结果，单独核对权限、历史记录和发送 Hook。

[组件注册](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/plugin/plugin_context.py#L378) · [能力实现与生命周期](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/adapter/capability_registry.py) · [适配器导出](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/adapter/__init__.py) · [能力接口](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/adapter/capabilities.py) · [官网适配器](https://docs.kira-ai.top/zh/development/adapters.html) · [官网 Provider](https://docs.kira-ai.top/zh/development/providers.html)

<a id="webui"></a>

## 9. WebUI 接入

| 注册点 | 能做什么 |
| --- | --- |
| `@register.api(method, path, auth=True, **kwargs)` | 宿主挂载 `/api/plugin/{plugin_id}/...`。函数可用 FastAPI 参数、请求体和响应模型。默认要求 WebUI 认证；业务操作仍要检查主体、资源与动作权限。 |
| `@register.ws(path, auth=True)` | 挂载 `/ws/plugin/{plugin_id}/...`。适合实时状态流，按目标版本验证握手、连接关闭、插件停用和消息权限。 |
| `@register.page(route, auth=True, menu=PageMenu(...))` | 挂载 `/page/plugin/{plugin_id}/...`，支持 `PluginPage.from_html / from_folder / from_url`。目录页受对应页面鉴权；外部 URL 页由宿主重定向，外部站点负责自己的访问控制。 |
| `@register.static(path, directory, html=False)` | 挂载 `/static/plugin/{plugin_id}/...`，跟随启用状态。该装饰器没有 `auth=`，当前静态绑定只检查插件启用，目录只放可公开的资源。 |
| `@register.widget(label, icon=..., color=..., order=..., size=...)` | 给总览页提供卡片。UI 请求取值时才计算该组件，并随插件启停。宽卡可按文档用 HTML；用户数据仍须转义。 |
| `ctx.set_webui_theme(tokens=..., light=..., dark=...)` | 设置宿主 WebUI 的 CSS 自定义变量；基础 token 加明暗覆盖。覆盖仅在插件运行期间存在，清空或停用会撤销。本地插件页消费主题时仍应提供自己的明暗样式。 |

`PluginPageContext` bridge 提供 `ready()`、`getContext()`、`onContext()`、`onThemeChange()`、API 的 `get/post/delete/upload/download` 和 `createWebSocket()`。同源目录页和 HTML 页按宿主 bridge 流程接入。REST 按同源凭据请求，WebSocket helper 按宿主约定处理登录凭据；不自行在日志或页面参数里传播凭据。依赖登录、缓存、主题切换和请求原点的情况，应以实际安装方式在浏览器验证。

[后台绑定](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/webui/plugin_bindings.py) · [浏览器 Bridge](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/webui/frontend/public/plugin-bridge.js) · [主题验证](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/plugin/webui_theme.py) · [官网页面、API、WS 与 Widget](https://docs.kira-ai.top/zh/development/plugins/fast-api.html)

<a id="docs"></a>

## 10. 文档覆盖与待维护项

官网页面没有按本地 checkout 锁版本。以下是本轮实际阅读的页面与本地源码的对照。已有公开说明的内容保留官网入口，版本细节在本页固定。

| 主题 | 官网覆盖 | 现有 Agent 指南如何处理 |
| --- | --- | --- |
| 生命周期、manifest、schema、常用 Tool/Tag、Hook | 有。中英文 Hook 页面均已包含 `ToolCallContext` | 原有章节可保留。补上包级导出位置，并链接本页完整 Hook 表和调用点。 |
| 会话、消息历史、独立执行、子 Agent | 有。Context 已说明类型化历史、锚点查询、会话级 LLM、独立与子 Agent | 指南已有重点示例。精确返回边界、完整 Context 入口与 `run_agent` 参数观察记录在本页。 |
| Provider 与 Adapter 注册 | 有。Context 说明注册类型，Adapter 页说明能力消费与生命周期 | 查到的 Context 和 Adapter 页面未列出插件给已有平台注册能力的 `register_adapter_capability`；本页补齐作用域、注册签名与清理。Provider 开发页类型枚举未列 `decision`，源码已包含。 |
| WebUI | API 注册页有页面、静态目录、WS、Widget 和 Bridge | 本轮查到的 Context/API 注册页面没有列 `set_webui_theme`。本页补主题生命周期、各路由权限和 Bridge 源码。 |
| 定时触发、跨会话数据与插件状态 | 官网分散在消息、会话和后台任务文档 | 在本页集中记录业务层责任。Reminder 特有的恢复、确认与权限细节留在 [Reminder 需求](REQUIREMENTS.md)和指南专项。 |
| 内部路由、管理器、数据库 | 有部分上下文属性及公开能力说明，很多细节来自源码 | 本页标明哪些是直接注入的底层服务、哪些是插件推荐入口。常用开发示例无需复制管理器内部实现。 |

### PluginContext 源码覆盖核对

按本地类定义核对所有公开方法、兼容属性和注入服务。下列底层服务可见于 context，跨版本调用应以目标标签源码为准。

| 注入属性 | 用途 |
| --- | --- |
| `config`、`db`、`event_bus`、`plugin_mgr` | 宿主设置、业务数据库、事件队列、插件管理。`plugin_mgr` 类型允许为空。 |
| `tool_mgr`、`prompt_mgr`、`skills_mgr`、`mcp_mgr`、`subagent_mgr` | 工具、提示、Skills、MCP、子 Agent 服务。`mcp_mgr` 类型允许为空。 |
| `adapter_mgr`、`provider_mgr` | 平台账号与能力、模型 Provider 与客户端。 |
| `session_mgr`、`message_history`、`persona_mgr`、`sticker_mgr` | 会话、结构化历史、人设和贴纸。`sticker_manager` 是兼容属性。 |
| `image_desc_cache`、`session_buffer_mgr`、`message_delivery`、`message_router`、`message_processor` | 媒体描述缓存、缓冲与消息工作流服务。普通插件消费公开上下文、历史、事件和发送入口；`message_processor` 保留旧兼容转发。 |

[Context 类定义](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/plugin/plugin_context.py) · [宿主实际装配](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/lifecycle.py#L389)

<a id="verification"></a>

## 11. 内置参考与验证入口

| 要看什么 | 可读源码 | 可读宿主测试 |
| --- | --- | --- |
| 收消息、唤醒词、缓冲及优先级 | [默认聊天](https://github.com/xxynet/KiraAI/tree/06545ae5db496d808d5c67d1201e5cace6329455/core/plugin/builtin_plugins/chat) · [默认评论](https://github.com/xxynet/KiraAI/tree/06545ae5db496d808d5c67d1201e5cace6329455/core/plugin/builtin_plugins/comment) | [聊天插件测试](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/tests/test_chat_plugin.py) · [IM 工作流](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/tests/test_im_workflow.py) |
| 工具、XML、附件和图片 | [内置 XML/媒体插件](https://github.com/xxynet/KiraAI/tree/06545ae5db496d808d5c67d1201e5cace6329455/core/plugin/builtin_plugins/kira-ai) · [搜索](https://github.com/xxynet/KiraAI/tree/06545ae5db496d808d5c67d1201e5cace6329455/core/plugin/builtin_plugins/search) | [工具 Hook](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/tests/test_tool_call_hooks.py) · [媒体引用](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/tests/test_media_refs.py) · [图像工具](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/tests/test_image_generation_tools.py) |
| 会话查询、跨会话交接、记忆与贴纸 | [会话工具](https://github.com/xxynet/KiraAI/tree/06545ae5db496d808d5c67d1201e5cace6329455/core/plugin/builtin_plugins/session_tools) · [默认记忆](https://github.com/xxynet/KiraAI/tree/06545ae5db496d808d5c67d1201e5cace6329455/core/plugin/builtin_plugins/memory) · [贴纸](https://github.com/xxynet/KiraAI/tree/06545ae5db496d808d5c67d1201e5cace6329455/core/plugin/builtin_plugins/sticker) | [消息历史](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/tests/test_message_history.py) · [跨会话交接](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/tests/test_session_handoff.py) · [记忆插件](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/tests/test_builtin_memory.py) |
| 独立 Agent、子 Agent 和权限范围 | [文件与命令 Agent](https://github.com/xxynet/KiraAI/tree/06545ae5db496d808d5c67d1201e5cace6329455/core/plugin/builtin_plugins/agent) · [子 Agent](https://github.com/xxynet/KiraAI/tree/06545ae5db496d808d5c67d1201e5cace6329455/core/plugin/builtin_plugins/subagents) | [独立执行器](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/tests/test_base_agent_executor.py) · [插件预设](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/tests/test_plugin_subagents.py) |
| 加载、卸载、热重载和能力归属 | [管理器](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/plugin/manager.py) | [热重载](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/tests/test_plugin_reload.py) · [Adapter 能力扩展](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/tests/test_adapter_capability_extensions.py) |
| 插件页、Bridge、鉴权和主题 | [带 WebUI 的记忆插件](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/plugin/builtin_plugins/memory/webui.py) | [插件页面鉴权](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/tests/test_plugin_page_auth.py) · [上下文 Bridge](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/tests/test_plugin_page_context.py) · [WebUI 主题](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/tests/test_plugin_webui_theme.py) |
| 插件计划、恢复、投递与身份 | [Reminder Plugin](../main.py) · [需求与权限](REQUIREMENTS.md) | [插件测试入口](../README.md#-参与贡献) |

边界核对：本页做了静态源码和官方页面对照。宿主测试文件用于定位约定与后续验证。本轮未安装依赖、启动宿主、运行测试或实测第三方平台投递。
