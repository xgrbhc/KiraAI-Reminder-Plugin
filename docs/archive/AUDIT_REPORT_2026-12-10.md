# Reminder Plugin v2.5.0 全量审查（2026-12-10）

> 本文记录 2026-12-10 修复前的情况。后续处理和回归结果见 [12 月 12 日复查报告](../REVIEW_2026-12-12.md)。

## 结论

Reminder 已经能作为 KiraAI 的会话待办、定时唤醒和自主跟进工具。设定时间和规则、停机恢复、群聊归属、漏报处理和 WebUI 管理形成了完整的基本流程。用户真正收到通知、自动动作完成，以及撤销自主权限后已有任务确实停止，是当前需要补齐的三条保障。

建议下一版优先处理调度和投递正确性。重要提醒可以先增加「直接发原文」模式，保留现有 LLM 提醒用于需要上下文、自然表达或后续处理的任务。先把自主模式的撤销、暂停和状态一致性补齐，再扩展自主操作范围。

审查基线为 Reminder `v2.5.0`（`1725b40`）、KiraAI `v3.4.2`（`06545ae`），并在最低声明版本 `v2.24.2`（`7764b55`）做了加载冒烟。需求以当前 README、v2.5.0 发布说明和仍有效的需求条目为准。[README](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/README.md#L26) [发布说明](RELEASE_NOTES_v2.5.0.md) [需求记录](../REQUIREMENTS.md) [兼容声明](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/manifest.json#L9)

## 现有功能与效果

| 场景 | 交付判断 | 证据与边界 |
| --- | --- | --- |
| 单次、日周月年、间隔提醒 | 基本可用 | 定时规则和首次日期有回归覆盖。停机后过期单次保留供盘点。改期竞态、过期记录重新入队和时区问题见下文。 [调度器](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/scheduler.py#L111) [重复规则测试](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/v2.6.2/tests/test_recurring_time.py) |
| 随机提醒与批次编辑 | 基本可用 | 分段抽样保证同一批次的分钟不重复。新建次数上限为 100，修改批次内容保留原抽样时间。月末 31 日和闰日沿用现有日历边界。 [随机时间](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/time_utils.py#L21) [批次修改](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/reminder_service.py#L452) [随机上限测试](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/v2.6.2/tests/test_random_limits.py) |
| 私聊、群聊快捷指令与 LLM 工具 | 基本可用 | 快捷管理绕过模型。普通消息按适配器和用户归属鉴权，多人批次支持来源选择及后续确认。序号命令存在目标漂移。用户口语能否稳定创建正确时间及操作，仍需用实际模型验收。 [快捷指令](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/main.py#L983) [权限](../../permissions.py) [确认入口](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/confirmation_routes.py#L39) |
| 提醒投递与恢复 | 支持模型接收级回执 | 首选模型异常、备用模型成功及保留未确认记录均有证据。平台发送结果、实际用户可见性、自动动作结果目前缺少对应回执。 [投递回执](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/main.py#L267) [恢复说明](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/README.md#L233) |
| 每日复盘、随机检查、意图跟进 | 有可运行入口，控制链路存在缺口 | 定时注册、状态校验及若干并发恢复行为有测试。自主关停、已有意图暂停和跨文件排程提交有问题。可见输出策略当前通过提示词引导，实际静默频率依赖模型。 [自主调度](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/autonomy.py#L181) [提示词](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/autonomy.py#L249) [并发测试](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/v2.6.2/tests/test_autonomy_consistency.py) |
| WebUI 看板 | 主体可用 | 两个宿主版本都注册了后台页面和认证 API。已有编辑冲突和随机批次验证，部分操作的返回状态与实际结果可能不一致。 [Web 页面与 API](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/main.py#L547) [编辑接口](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/web_management.py#L65) [前端回归](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/v2.6.2/tests/test_dashboard.js) |
| KiraAI 生命周期与兼容 | 已通过两版加载冒烟 | 真实宿主加载器注册 19 个工具、7 个钩子、6 条 API 和 1 个看板，两版匿名会话列表请求均返回 401，终止后调度停止。当前版本的三个测试仍需更新宿主接口。 [兼容声明](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/manifest.json#L9) [测试入口](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/tests/conftest.py#L12) |

## 已复现的问题

### P1 · 关闭自主或移除白名单后，已有跟进仍能触发

已持久化的跟进走普通提醒恢复和触发路径。将总开关关闭、白名单清空、关联意图设为暂停，仍能恢复那条任务并向内存事件出口发起一次 BOT 通知。独立自主循环会检查开关和白名单，请求工具过滤和普通跟进触发没有使用同一套完整条件。单独的意图工具会再校验权限，但普通创建工具使用 BOT 能力和模式判断。暂停意图也只更新状态，跟进排程入口仅拒绝已关闭意图。

建议统一已有跟进的授权规则，在恢复、触发和已排队请求进入工具阶段时检查当前开关、会话白名单、会话状态及意图状态。明确 `observe` 对旧跟进的处理和 `close_intent(cancel_followup=False)` 保留项的语义。验收时分别撤销总开关、会话授权及单个意图，再验证尚未执行的跟进不产生越过配置的动作。 [恢复和触发](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/scheduler.py#L111) [工具过滤](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/main.py#L353) [意图工具入口](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/main.py#L439) [普通创建权限](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/permissions.py#L51) [暂停与关闭](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/autonomy.py#L588) [README 权限承诺](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/README.md#L106)

### P1 · 旧调度回调可能提前触发改期后的提醒

旧回调只凭 `job_id` 查找当前记录。一次性提醒改到一小时后，执行已进入队列的旧回调时仍立即发布了改期后的内容。后续收到正常模型回执时，回执快照可以匹配新记录并清理它。一个相关问题是调度提交按整条记录比较。只修改内容或分类也可能重新登记调度。隔离复现中，已过期一分钟、启动恢复时保留且未登记的单次提醒，只编辑内容便重新登记了一个处于误触发宽限窗口内的历史时间。间隔任务在重新登记时也会按当前时间重新确定下一次触发。

建议为调度变更维护可持久化的调度版本，并在执行及发布重试前校验版本、暂停状态和应触发时间。把内容、分类等元数据编辑从重新排程中分离。验收覆盖旧回调已排队、内容编辑、显式改期、间隔节奏保持，以及过期任务只在显式设置新时间后重新激活。 [回调读取当前记录](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/scheduler.py#L193) [触发器与宽限时间](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/scheduler.py#L155) [调度提交](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/job_sync.py#L37) [时间校验](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/reminder_service.py#L496) [单次清理](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/delivery.py#L200)

### P1 · 宿主返回明确的错误状态时可能删除单次提醒

在 KiraAI `v3.4.2` 的真实 Agent 执行器上，模拟 Provider 直接返回 `LLMResponse(status="error")`。Agent 报错，插件却把记录写为 `llm_received` 并删除单次提醒。宿主允许错误响应进入 `on.llm_response`，插件只依赖 provider 异常钩子及账本状态，没有读取响应的状态字段。另两条当前接口探针表现正常。Provider 抛出异常且全部模型失败时保留单次，备用模型正常返回时确认并清理单次。

建议对宿主提供的显式错误状态保留待核对记录，并保留旧版响应缺省行为及真正的模型回退能力。验收覆盖异常、错误响应、回退成功、空的正常响应和只调用工具的正常响应。旧宿主的响应对象没有 `status` 字段，需要兼容读取。 [插件确认钩子](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/main.py#L287) [账本转换](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/delivery.py#L145) [当前宿主执行器](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/agent/base_agent_executor.py#L598) [最低版响应类型](https://github.com/xxynet/KiraAI/blob/7764b55b9d2c0f2f2dbc99a4da74a0f03e212af9/core/provider/llm_model.py#L63)

### P1 · 安排自主跟进可能报告失败并留下任务

跟进先写提醒文件并登记调度，再单独更新意图的跟进指针。对第二次保存注入失败后，工具报告错误，提醒文件和调度器各留下一条任务，原意图没有这条任务的 ID。第二次写入也没有重新核对意图是否在期间暂停或关闭。

建议定义一个可恢复的跟进提交，先核对意图版本，再以稳定的排程标识完成更新和补偿。可先为现有 JSON 实现明确的失败补偿与启动对账，后续如需多记录事务再迁移。验收覆盖第二个文件写失败、进程中途退出、并发替换和取消后立即安排。 [跟进提交](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/autonomy.py#L657) [跨文件更新](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/autonomy.py#L702) [工具错误边界](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/main.py#L542)

### P2 · 快捷命令可能对列表中的另一条任务执行操作

列表展示 A、B、C，B 的序号为 2。模拟 A 消失后发送 `/r rm 2`，真实插件权限检查通过并删掉 C，B 留在原处。暂停、恢复和详情共享这个目标解析。实测均是同一会话、同一所有者的普通提醒。

建议列表显示稳定的短 ID，兼容完整 ID。保留数字操作时按会话和操作者绑定最近一次列表快照，遇到过期映射返回明确的刷新提示。验收覆盖任务触发清理、其他入口并发编辑和同名提醒。 [列表序号](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/main.py#L1037) [目标解析](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/main.py#L1133)

### P2 · 部分 WebUI 操作按提示语猜测执行结果

内容为「重要提醒」的任务已暂停并写盘，API 却返回 `status=error`。对空会话请求删除不存在的任务返回了 `status=ok`。旧操作的接口在整段提示语中匹配词语，前端也用文案判断是否需要删除令牌。页面收到普通错误时不会自动刷新。

建议服务层统一返回结果码、确认令牌和任务状态，聊天层再渲染原文案。当前编辑接口已有版本冲突码，可以统一命名和契约。验收用带错误关键词的内容、空会话、任务不存在、已暂停、并发冲突和二次确认。 [Web 操作](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/main.py#L625) [字符串判定](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/main.py#L685) [删除服务](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/reminder_service.py#L256) [前端处理](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/web/app.js#L287)

### P2 · 结构损坏的提醒数据可能阻断启动或在恢复时被改写

提醒和投递文件只强制 JSON 顶层为对象。普通初始化先跑账本对账，结构异常时可能在此中断加载。单独运行调度恢复路径时，临时文件中的会话值 `{"task":{"field":"retain"}}` 被改写成 `["task"]`，原字段丢失。这一路径也用于健康检查恢复。现有自主状态校验已经能保护嵌套结构，可以沿用其设计。

建议在修改任何状态前校验提醒会话、账本会话和内层记录。结构错误保留原文件并给出路径与会话线索。继续保留对旧版本可补字段、单条时间无效等情况的区别处理。验收覆盖合法旧数据、非列表会话、非对象记录，以及异常文件在启动和健康恢复后的字节一致性。 [数据构造](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/main.py#L98) [存储校验](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/storage.py#L63) [对账读取](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/delivery.py#L212) [恢复写入](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/scheduler.py#L111)

## 代码确认的功能缺口和维护项

| 优先级 | 观察 | 建议 |
| --- | --- | --- |
| P2 | 常规提醒在模型正常响应后即可清理单次。模型可能只调用工具、静默结束，或随后发送失败。回执无法表示用户已收到，也无法表示动作已完成。 [回执](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/main.py#L287) | 保留模型接收状态，用 `delivery_id` 关联回合最终结果和适配器发送结果。区分适配器报告成功、发送失败及结果未知。动作完成采用单独的结果，依赖具体工具反馈。 [宿主发送结果](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/workflow/src/im/stages/execute.py#L86) [宿主最终结果](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/workflow/src/im/stages/finalize.py#L14) |
| P2 | 自主到期兜底在事件发布后清除跟进指针，走独立的通知路径。后续模型或适配器失败时，可能失去这次跟进的待核对线索。 [兜底派发和状态更新](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/autonomy.py#L375) | 让正式跟进和兜底共享投递账本与稳定的跟进标识。未确认时保留恢复线索，沿用现有人工核对流程，避免重复执行可能已经完成的动作。 |
| P2 | KiraAI 模型时间提示使用 `locale.TZ`，插件解析和调度使用进程本地时区。两者不一致时，「明天九点」等口语时间可能先按宿主时间推导，再按另一时区调度。当前 WebUI 已明确展示服务器时区。 [插件时间函数](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/time_utils.py#L13) [看板时区](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/main.py#L589) [宿主提示时间](https://github.com/xxynet/KiraAI/blob/06545ae5db496d808d5c67d1201e5cace6329455/core/prompt_manager.py#L61) | 设置、显示和执行采用同一明确时区。新记录保留时区信息，旧记录按原语义迁移。验收服务器与宿主时区不同、跨日及夏令时边界。 |
| P2 | 定时任务的自动动作权限在创建或编辑时检查，普通定时事件提交给模型时仍会携带 action 文本。该路径未按当时的 `action_policy` 重新授权，普通提醒与动作也没有独立工具策略。 [动作检查](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/main.py#L854) [动作注入](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/scheduler.py#L239) [内部工具过滤](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/main.py#L353) | 触发时复核授权和动作范围，按任务明确允许调用的能力。普通直接提醒只发送内容。对自主通知，如需落实严格静默或每日触达上限，应通过实际输出控制实现。 |
| P3 | 回执钩子在普通单来源回合中会执行全局对账，存储在事件循环内同步读写 JSON 和 `fsync`。定时触发日志还包含完整任务内容。尚无实际负载测量。 [请求钩子](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/main.py#L209) [全局对账](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/delivery.py#L212) [文件写入](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/storage.py#L20) [触发日志](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/scheduler.py#L224) | 先测有大量历史记录和多会话时的延迟，优先将热路径缩到当前会话，按需做全量整理。默认只记录任务标识和状态。若读写规模或事务需求增加，再评估 SQLite。 |
| P3 | 事件构造仍传入宿主已弃用的 `message_types`，快捷发送依赖旧的 `message_processor` 门面。测试入口也假设插件安装在宿主的数据目录。 [事件构造](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/main.py#L951) [快捷发送](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/main.py#L1021) [测试入口](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/tests/conftest.py#L12) | 补充最低版与当前版的加载和前台投递 CI，整理少量宿主适配代码，优先用双方都支持的 API。为并列 checkout 提供明确的测试入口。 |
| P3 | README 的快捷命令表说 `/r view @` 跨会话查询，实际从当前会话的提醒列表筛选。全量切换说明也应在修复后同步已有跟进的行为。 [命令说明](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/README.md#L198) [当前会话读取](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/main.py#L997) [筛选实现](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/main.py#L1088) | 修正文档，并补充回执状态、时间来源、停机期间单次的处理和测试过的宿主版本。 |

## 建议实施顺序

1. **先保住现有核心功能。** 在下一补丁版本修复自主撤销、旧回调、错误响应确认及跟进半提交。随后补稳定快捷 ID、API 结果码和嵌套数据校验。优先把这些复现转成回归用例，再整理宿主版本测试。发布验收至少覆盖改期、重启、授权撤销、模型回退和写盘失败。
2. **让用户知道提醒到了哪一步。** 看板展示已排程、已发起、模型已接收、适配器报告发送成功、失败或待核对。新增可选的直接消息提醒，给固定文本和时间敏感事项一条不依赖模型选择的路径，同时保留现有 LLM 提醒。用一个私聊、一个群聊完成真实平台和模型演练，包含失败与恢复。
3. **深化提醒和跟进能力。** 在可靠投递之后再增加随机批次重新排程、明确时区、间隔与日历规则预览。自主侧优先展示下次检查、触发原因、上次处理结果及暂停状态，可再按实际需要增加安静时段和通知频率上限。需要自动动作的用户可以通过单独状态看到动作是否执行及结果。

## 验证记录

- Python 功能回归在 `v3.4.2` 上为 **785 通过、3 失败、325 条警告**。失败是两个交付测试使用旧 `AgentExecutionContext / AgentExecutor`，以及一个工具策略测试使用旧 `FuncToolManager` 配置和执行方法。用当前宿主接口单独复核，确认全部模型抛异常时保留、正常回退时确认、屏蔽的无害模拟工具持续拦截并且允许的模拟工具可执行。原始套件仍保留 3 个失败。 [交付用例](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/tests/test_delivery.py#L92) [工具用例](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/1725b4082f796da6e25d4813ff52d6a02edba901/tests/test_tool_policy_audit.py#L110)
- 仓库中独立于默认发现规则的 `tests/audit_probes.py` 为 **9 通过**。此前关于普通任务写失败回滚、并发新增意图、无效意图更新、随机分钟碰撞、起始时间和自主状态损坏的检查仍通过。 [既有审查回归](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/blob/v2.6.2/tests/audit_probes.py) [既有报告](AUDIT_REPORT_2026-10-04.md)
- Node.js 的 `tests/test_dashboard.js` 和 `tests/test_local_assets.js` 两个测试文件通过，`node web/version-assets.cjs --check` 通过。
- 两个宿主版本分别以各自声明依赖装入隔离环境，通过真实插件管理器的启动、工具和页面注册、匿名认证及终止检查。工具注册出口为测试桩。主要版本使用 Python 3.12.16、APScheduler 3.11.3、pytest 9.2.0、Node.js 24.22.2。
- 本报告的新增行为复核使用临时文件、真实 APScheduler 或宿主 Agent 加模拟出口。改期、撤权、错误响应、过期调度注册、跨文件失败、快捷误删和部分 Web 返回值均有隔离证据。实际 QQ、Telegram、其他平台账号、真实模型自然语言效果以及手机端浏览器均未联调。最低宿主版本做了冒烟，完整 Python 套件运行在 `v3.4.2`。

两个仓库并列检出时，先在测试环境安装宿主和插件依赖及 pytest。以下命令从插件根目录运行，在临时目录中执行测试。

```bash
plugin_dir="$PWD"
export PYTHONPATH="$(cd ../KiraAI && pwd)"
work_dir="$(mktemp -d)" || exit 1
cd "$work_dir" || exit 1
mkdir -p data
export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
export PYTHONDONTWRITEBYTECODE=1
python -B -m pytest "$plugin_dir"/tests -q -p no:cacheprovider
python -B -m pytest "$plugin_dir"/tests/audit_probes.py -q -p no:cacheprovider
cd "$plugin_dir"
```

前端命令从插件仓库根目录运行。

```bash
node --test tests/test_dashboard.js tests/test_local_assets.js
node web/version-assets.cjs --check
```
