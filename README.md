

<div align="center">

# 🌟 KiraAI Reminder Plugin

**为 KiraAI 提供时间管理、自主唤醒与未来行动编排能力**

你可以请 AI 准时提醒，也可以让它在已开放的会话中自行安排回看。到时，即使没有新消息，AI 也能结合最新进展决定回应、保持沉默或改天再看。

![Version](https://img.shields.io/badge/version-v2.6.2-blue.svg)

查看 [v2.6.2 发行说明](docs/RELEASE_NOTES_v2.6.2.md)和[更新记录](CHANGELOG.md)。继续开发请从[开发交接](docs/HANDOFF.md)开始。

**从 v2.6.1 起**　新安装默认使用 SQLite。旧版 JSON 实例首次启动时会[自动备份、迁移和校验](docs/SQLITE_ADAPTER.md#自动迁移)。切换前失败且旧数据可用时，插件继续使用 JSON，下次启动重试。升级前请另存插件配置和数据目录。

切换成功后，管理页可在时间列表和[长期计划](docs/AUTONOMY_AND_PLANS.md#管理页隔离验证)之间切换，符合权限的会话可使用[计划对话工具](docs/AUTONOMY_AND_PLANS.md#对话工具隔离验证)。原有提醒不会自动归组。

**从 v2.6.2 起**　支持在聊天或管理页直接修改计划标题，可同时增减成员。间隔提醒恢复或重启时沿用保存的开始时间，错过的次数不补发。例如 15:39 开始、每隔 120 分钟，18:07 恢复后仍在 19:39 触发。v2.6.1 可能从恢复时间重新计时，升级后请以重新登记的下次时间为准。[查看规则及示例](docs/AUTONOMY_AND_PLANS.md)

**已切换的实例**以 `reminders.sqlite3` 为准。迁移时已有的 JSON 留作切换基线，勿修改、删除或交给旧版插件继续调度。[备份与恢复指南](docs/SQLITE_ADAPTER.md#备份和回退)提供只读导出、校验、恢复到新目录和 JSON 回退命令。不要直接更新到不支持这套存储的旧代码。

[![License](https://img.shields.io/badge/license-AGPL--3.0-green.svg)](LICENSE)
![KiraAI](https://img.shields.io/badge/KiraAI-Plugin-orange.svg)

[特性](#-核心特性) • [安装](#-安装与配置) • [指令](#-人类直连快捷指令-无需-ai-思考) • [AI 工具](#-大模型-llm-自动接管-function-calling) • [开发](#-参与贡献)

</div>

---

## 📸 界面预览 (Web UI & 聊天交互)
<img width="2104" height="1326" alt="image" src="https://github.com/user-attachments/assets/ca5d2863-6e03-4a2a-8846-42b3e64d2472" />

---

## ✨ 核心特性

- 📅 **多维时间引擎**：支持 `精准定时`、`周期循环` (每天/周/月/年)、`间隔触发` (每N分钟)。
- 🎲 **拟真随机延时**：指定时间段内触发 N 次随机提醒，单次新建最多 100 条；超限整批拒绝，不自动缩成 100 条，已有任务不受该新建限制影响。
- 🧭 **自主意图循环**：支持白名单会话中的每日复盘、低频随机检查、意图状态维护和到期跟进兜底。
- 📬 **提醒投递回执**：只有包含提醒的模型调用正常返回后，才清理一次性提醒；失败或结果不明时保留状态，供后续 LLM 或 WebUI 审慎补救。
- 🔐 **可信身份与统一 ACL**：区分用户、机器人、系统、Web 管理端和遗留记录；内部事件使用进程级可信信封，不再依赖 `system/unknown` 放行。
- 🌐 **主 WebUI 侧边栏看板**：基于 KiraAI `v2.23.0` 插件页面注册能力，入口为主 WebUI 左侧 `提醒 / Reminders`，统一走主 WebUI 认证与插件 API。
- ⚡ **无延迟极速指令**：内置类 CLI 命令解析器（如 `/r add`），绕过 LLM 思考过程，毫秒级响应您的增删改查。
- 🛡️ **防误删与越权保护**：
  - 聊天管理员按适配器授权，可通过 `/r all` 查看当前会话中其他用户的提醒；已认证 WebUI 保留部署管理权限。
  - 重要提醒（⭐）在真实用户私聊中由 LLM 判断是否追问；群聊和其他来源保留确认保护，WebUI 删除保留令牌确认。
- 💾 **数据与调度保护**：SQLite 使用事务和独占调度锁，JSON 回退模式使用异步锁与原子替换；保存失败不改动原运行任务，调度失败返回错误并尝试回滚本次变更，补偿失败会明确提示。调度器健康检查会尝试重启。事件发布失败最多尝试 3 次，间隔固定为 5 秒。模型响应失败、超时或进程中断不会被误报为确认成功；仍需留意平台消息发送属于独立链路。

---

## 📦 安装与配置

### v2.6.3 开发版的自动动作

支持工具执行前钩子的 KiraAI 宿主上，含自动动作的用户提醒在本轮取得正常模型回执后，可继续调用获准工具，无需每次读取投递库。暂停或删除该任务、撤销动作权限、来源发生变化时，后续调用会被拦截。单次提醒因正常回执自动清理时，本轮仍可继续。未扩大 AI 自主工具范围。

五分钟等待期继续约束排队中的通知。通过请求校验后，仍在等待模型响应的自动动作不会仅因超过五分钟而失效。未能核实回执时不自动重发，排查请参考[投递诊断](docs/TESTING.md#自动动作诊断)。

### v2.6.2 升级注意事项

- 更新后重载插件并重新打开管理页。请核对间隔任务的“下次”时间，尤其是曾暂停过的任务。恢复时恰好到达某个触发点也会跳过这一轮。单次、日历和随机提醒的调度规则不变。
- 从 v2.6.1 升级不需要重新迁移数据库或调整配置。计划工具说明已更新，首次使用时缓存命中可能变化。

### v2.6.1 升级注意事项

- 更新前确保同一数据目录只有一个写入实例。已启用 SQLite 的实例继续使用原库。若中断后发现原件变化，插件会保留现场并停止加载，请先核对文件和备份。
- 本版 `fallback` 生成的副本含 `json-only` 标记，重载后继续使用 JSON。需要将旧版 JSON 回退副本保留为 JSON 时，请在该副本首次启用前创建同名空文件。

### v2.6.0 升级注意事项

- 新装时群聊创建和自动动作默认均为 `all`，自主循环默认开启，模式为 `trusted_admin`，允许会话初始为空。升级保留已保存的值，缺失项按新默认值补齐。请核对允许会话、脚本权限和随机自检次数。若原配置仍保存 8 次，升级后会按 8 次安排。

- 升级前请备份整个插件数据目录。首次启动时，若能用同会话、同意图、同任务的提醒或回执证明旧跟进已登记，插件先备份为 `autonomous_state.pre-managed-followups.backup.json`，再补齐关联标记。删除或已处理的跟进不会因此再次发送。没有匹配证据的旧指针保留原有兜底行为。
- 新任务和随机批次的编号增加随机后缀。旧编号不变，请按完整字符串保存。若同会话内有重复的非空任务编号，插件会拒绝加载并保留文件。请停止插件并备份，核对重复任务的所有者、回执和关联意图，勿直接删除其中一条。
- v2.6.0 至 v2.6.2 的五分钟等待期从创建投递记录起算。通知出队或回执到达时若已超时，保留单次提醒并记录未确认。触发前撤销动作权限仍会发送纯提醒。含动作的通知若在排队中失去授权，整条拦截并保留记录。支持工具钩子的宿主还会在执行工具前复核，已开始的工具无法撤回。
- 插件继续按服务器进程本地时间解析和调度。请核对服务器时区与 KiraAI 的 `locale.TZ`，尤其是在容器中运行时。停机期间已过期的单次任务保留供核对，修改内容不会补发。需要再提醒时请显式改到未来时间。
- 只改内容、分类、动作或星标会保留当前调度。改期、改变重复规则、暂停或恢复时更新调度版本。旧回调、发布重试和排队中的通知会重新核对记录。已发给模型或平台的消息无法撤回。
- 关闭自主、移出白名单、停用会话或切到 `observe` 会阻止已有自主跟进。暂停意图会保留跟进记录，重新激活只恢复仍未过期且未单独暂停的任务。`close_intent(cancel_followup=False)` 保留记录，关闭期间不会触发。KiraAI 支持 `on.tool_call` 时，插件还会在工具执行前复核自主权限。
- 普通提醒触发时重新校验动作权限。编辑动作后按设置者校验，缺少该字段的历史动作按任务所有者校验。权限已撤销时仍发送提醒内容，省略动作指令并记录警告。模型正常接收、平台发送和动作完成是不同状态。
- 跟进写入期间可能出现 `followup_pending.json`。该文件包含恢复用的提醒快照，需与其他状态文件同等保护。异常退出后重载插件会核对状态。若报告冲突，请停止插件、一起备份插件数据目录中的状态文件和恢复文件，再核对原始数据，避免手工清空。
- WebUI 操作返回 `status`、`code` 和 `msg`。重要删除需要 `code=confirmation_required` 返回的 `confirm_token`，确认时须提交原会话的 `session_id`。前后端应一起升级。

### WebUI 任务管理

普通任务卡片的“编辑任务”可修改内容、分类、开始时间和重复规则；选择间隔重复时填写 1–1440 分钟的整数。“高级设置”可修改自动动作，留空可清除。时间按页面显示的服务器时区填写，保存会更新后续调度，不会立即执行自动动作；已过期的一次性任务需要先设置未来时间。

星标按钮可直接设置或取消重要标记，成功后刷新显示。随机任务支持编辑内容、分类和动作，可选择“仅本条”或“本批次尚未触发的任务”，已抽取的时间保持不变；暂停但尚未到期的任务也纳入批次范围，暂停状态保留。已到期随机任务、自主跟进不开放表单编辑，但仍可调整星标。任务 ID、归属、来源和创建时间只读；已有投递记录不被编辑表单改写。随机时间范围和次数的重新排程留待后续版本。

若聊天中的 LLM 或其他管理页面同时修改任务，保存会提示冲突并保留输入。复制需要的内容，关闭编辑、刷新，再重新打开任务核对保存。请求中断时同样先刷新核对结果，避免重复操作。

开发者修改 `web/app.js`、`web/plans.js`、`web/i18n.js` 或 `web/style.css` 后运行 `node web/version-assets.cjs` 更新资源内容标识。修改模板涉及 Tailwind 类名时运行 `npm --prefix web run build`。使用 `node web/version-assets.cjs --check` 核验资源。

### 1. 结构部署
将此项目放入您的主程序 `data/plugins/` 目录下，层级树应为：
```text
KiraAI/
 └── data/
      └── plugins/
           └── reminder_plugin/
                ├── main.py
                ├── config.py
                ├── models.py
                ├── storage.py
                ├── migration.py
                ├── time_utils.py
                ├── reminder_service.py
                ├── scheduler.py
                ├── job_sync.py
                ├── delivery.py
                ├── autonomy.py
                ├── identity.py
                ├── message_sources.py
                ├── confirmation.py
                ├── confirmation_routes.py
                ├── quick_commands.py
                ├── web_management.py
                ├── prompt_settings.py
                ├── permissions.py
                ├── schema.json
                ├── manifest.json
                ├── requirements.txt
                ├── web/
                │    ├── index.html
                │    ├── app.js
                │    ├── plans.js
                │    ├── i18n.js
                │    ├── style.css
                │    └── vendor/       # Bundled JS, CSS, fonts and licenses
                └── tests/
                     ├── test_contracts.py
                     ├── test_reminder_service.py
                     ├── test_scheduler.py
                     ├── test_delivery.py
                     ├── test_autonomy.py
                     ├── test_identity_permissions.py
                     ├── test_adapter_identity.py
                     ├── test_message_sources.py
                     ├── test_confirmation.py
                     └── test_storage_migration.py
```

### 2. 参数选配 (schema.json)
**新安装默认值（2026-12-21）**　群聊创建和自动动作权限均为 `all`。所有群成员均可创建自己的提醒，获准创建提醒的用户可填写自动动作。两项策略独立，修改其中一项不会联动另一项。任务归属、重要操作确认和宿主执行权限仍生效。

自主循环、每日定时检查、到期跟进补查和随机检查默认开启。**会话白名单初始为空，未添加会话时不会调度自主检查。** 默认模式 `trusted_admin` 允许受信自主事件使用宿主授权的脚本工具。仅需日程管理时可在添加会话前改用 `plan_only`。

每个允许的会话按服务器本地时间每天 09:00 定时检查，另在 08:00 至 23:00 前随机安排 4 次检查。到期跟进每 5 分钟补查一次。检查时可以保持沉默。升级会保留已保存的设置，缺失字段由宿主按新默认值补齐，旧配置缺项时请核对权限和会话范围。

可在插件管理页调整以下设置。
- `random_check_daily_count` 每个允许会话每天可安排 0～24 次随机自检，默认 4 次。填 0 仅关闭随机自检。若旧配置保存的是 8，升级并重载后会按 8 次排程。当天剩余时间不足时，仅在可用分钟内安排。
- `admin_users`：聊天管理员列表，一行一个 `适配器名称:用户ID`，例如 `QQ:123456`；仅在对应适配器内具有管理员权限。
- `authorized_users`：额外允许在群聊中创建提醒的用户列表，同样使用 `适配器名称:用户ID`。
- `legacy_acl_adapter`：旧裸 ID 权限的归属适配器，例如 `QQ`。仅配置一个适配器时首次加载会备份并固定归属；配置多个适配器（包括停用的）时须手动指定，或把旧列表改成带适配器的格式。空值不授予裸 ID 全局权限。
- `group_create_policy`：群聊提醒创建策略，可选 `admin_only`、`mentioned_user` 或 `all`（all 表示群聊所有成员均可创建，是否合理交由 LLM 行为准则把控）。
- `action_policy`：独立的自动动作权限策略，可选 `admin_only`、`admin_and_trusted_bot` 或 `all`。
  - 该策略决定谁有资格设置动作。当前调度器无法投递机器人编写的动作，自主管理的提醒也会移除动作。创建或编辑时，此类新动作会被拒绝并说明原因。可省略动作正常安排自主唤醒。已有动作不会被批量清除。
- `autonomy_enabled` / `allowed_sessions`：自主意图循环总开关与会话白名单。
  - 已开放会话内，AI 可以在普通对话中自行安排一次回看。例如听到群友要参加答辩后，决定过两天再关心进展。到时可在原会话用文字回应、保持沉默或再次预约。回看归 AI 所有，无须先建意图。用户个人提醒仍走原有权限和工具。
  - `schedule_self_check(time, note)` 按请求提供。需要支持隔离的宿主、可核对的机器人账号、允许写入的自主模式及有效工具列表中的 `set_reminder`。只在本机 KiraAI v3.5.0 上完成隔离验证。兼容限制和降级注意事项见[自有回看说明](docs/SELF_CHECK.md)。
- `advanced_config.autonomy_mode`：可选 `off`、`observe`、`plan_only`、`act_with_confirm`、`trusted_admin`；权限在工具执行层硬校验。
- `advanced_config.autonomy_allowed_tools`：保存的自主工具选择。实际可用集合按模式计算；`trusted_admin` 自动补充 `exec`、`manage_background_exec`，其他模式收回这两项并限制在插件安全工具内。自动加入的工具不会追加显示到自定义列表，且仍须核心注册工具并允许执行。切换模式不会擦除自定义列表；若要撤销可信模式内置的执行能力，请切换模式。

保存配置会重新加载正在运行的插件，并按新模式重新建立自主调度。`off` 停止自主循环且拒绝已排队的自主请求；`observe` 仅保留查询工具并停止到期意图兜底检查；`plan_only` / `act_with_confirm` 支持提醒和意图管理，不开放 shell；`trusted_admin` 自动提供 shell 和后台执行管理。`act_with_confirm` 不包含外部 shell 的确认执行协议。总开关 `autonomy_enabled`、`allowed_sessions`、群聊策略、`action_policy` 与核心 `exec_access` 仍独立生效，切换模式不会替用户扩大这些范围。每日时间、随机频率和自定义提示词保留，切回原模式可以继续使用。

插件推送使用简短的事件类型标记，例如“[定时任务｜系统触发]”或“[自主跟进｜系统触发]”，随后是任务内容。来源标记不附带行为指导或工具使用提示词。推送独立处理，任务所有者身份用于代码层权限校验；过期或混合的内部信封会拒绝处理。

Mode changes preserve saved tool selections and schedules. `trusted_admin` automatically includes `exec` and `manage_background_exec`; switching to another mode revokes them. The master switch, session scope and core permissions remain independent. Scheduled messages carry a short event-type label and are processed separately from pending user messages. No behavioral or tool-use instructions are added by the source-labeling mechanism. Owner identity remains an authorization attribute.
- `advanced_config.usage_prompt`：注入 LLM 请求的插件使用提示词，用于指导模型何时调用提醒工具。

两项提示词分别通过 `advanced_config.usage_prompt_source` 和 `advanced_config.autonomous_usage_prompt_source` 选择来源：

- `auto`（自动兼容，初始值）：识别已知发布版本的默认文案，使用当前默认；未知或修改过的文案继续使用原文。识别只忽略首尾空白和换行格式，不使用模糊匹配。
- `default`（跟随默认）：始终使用当前插件默认。恢复默认只需选择此项并保存，不清空原自定义文本，也不影响其他配置。
- `custom`（自定义）：使用保存的文本；留空明确关闭这一项提示词。编辑文本后请同时选择 `custom`。

`auto` 保留旧空值语义：提醒功能提示词为空表示关闭，自主检查提示词为空表示使用默认。新选择 `custom` 后，两项都遵循“空值关闭”。兼容识别在读取时完成，不重写提示词，不额外迁移整份配置。跟随默认时，下方文本框保留旧内容，不代表当前注入的默认文案。两项来源相互独立，不改变工具权限或自主调度。

默认使用说明见 [已确认改稿第 2.4 节](docs/PROMPT_CHANGE_PROPOSAL.md)，v2.5.0 补充真实用户私聊下的确认方式。维护者更新默认文案时须保留 `prompt_settings.py` 中的旧默认摘要，并登记新版本摘要，以便后续升级仍可识别。

新建随机提醒的有效次数须为 1~100 的整数，随机区间须同时提供两端；省略次数仍默认 1 次，有效固定次数优先于区间。无效或超限请求整批拒绝，普通提醒及既有任务恢复不受影响。本限制是单次批量保护，不是用户／会话总配额；边界见 [随机提醒数量保护方案](docs/archive/RANDOM_REMINDER_LIMIT_PLAN.md)。

随机时间按分钟分段生成，同一新建批次不重复占用同一分钟；包含开始时间、不包含结束时间。窗口不足时仍自动减少实际次数，过去时间仍会过滤；已有记录和不同批次不强制去重。

每日／每周／每月／每年的 `time` 是开始时间与周期锚点，不会提前触发，也不在执行后改写。查询和页面对重复提醒区分“开始”和实际登记的“下次”；暂停、未调度或调度不可用时显示状态，不用旧日期代替下次计划。下次时间不代表投递成功，需查询／扫描刷新；不新增自动轮询。每月 31 日与闰日保持日历跳过规则。旧记录填写的未来开始日期也会生效；见 [重复日期方案](docs/archive/RECURRING_TIME_PLAN.md)。

自主状态缺少旧字段时仍使用默认值，但已存在的会话、意图列表或随机时间列表结构损坏时，会保留原文件并报错，不自动清空。启动时仅跳过自主循环调度，普通提醒仍可运行；修正文件后重载恢复。适用范围及测试记录见 [随机时间与自主数据修复方案](docs/archive/RANDOM_AND_AUTONOMY_DATA_PLAN.md)。

插件自身的旧高级配置迁移会先校验原配置，在 `data/config/plugins/` 保留首次 `reminder_plugin.pre-advanced-config.backup.json`，再用原子替换落盘；不可读或损坏时不覆盖，保存失败保留原文件并警告。已有自定义提示词、字段优先级不改；无迁移不生成备份。此保护不覆盖主项目默认项填充及 WebUI 保存路径，详见 [配置迁移保护方案](docs/archive/CONFIG_MIGRATION_SAFETY_PLAN.md)。

未确认投递摘要只在本轮最新用户输入末尾提供，不进入静态系统提示词或保存的用户消息历史；最多 5 条，内容使用有界 JSON 数据表示。正常 Tool 结果仍会进入会话历史，不承诺零 Token 成本或固定缓存命中率。实施及验证边界见 [缓存与提示词检查](docs/archive/CACHE_PROMPT_REVIEW.md)。

升级到 v2.2.0 时，旧提醒会幂等迁移到 identity schema v2。首次迁移前会在插件数据目录生成 `reminders.pre-v2.2.backup.json`；无法恢复所有者的群聊旧记录仅管理员可见和管理。

当前身份隔离改进使用 identity schema v3：用户身份按“适配器名称＋用户 ID”区分，同号不自动合并，适配器名称区分大小写且须与会话 ID 前缀一致。旧提醒和投递记录中的提醒快照会在加载时同步迁移，保留原有所有者、内容和调度信息。首次迁移前分别生成 `reminders.pre-identity-v3.backup.json` 和 `delivery_state.pre-identity-v3.backup.json`（对应文件有待迁移记录时）；旧备份不覆盖。自动绑定旧权限时，配置目录会生成 `reminder_plugin.pre-adapter-acl.backup.json`。

迁移任一文件失败会停止插件初始化，不启动调度器；修复读取或写入问题后重新加载可幂等完成迁移。本轮不修改主项目或运行时 LLM 缓存；按需来源 Tool 与轻量待确认请求已实现。历史设计见[群聊来源](docs/archive/GROUP_IDENTITY_PLAN.md)和[轻量确认](docs/archive/CONFIRMATION_PLAN.md)。

多人或不同来源上下文合批时，LLM 可按需调用 `list_message_sources` 获取临时来源标记，再通过 `set_reminder(source_ref=...)` 为对应用户创建无 `action` 的普通个人提醒。标记只对当前批次有效，不授予权限；查询只读当前消息，不改写历史。单一用户且相同来源上下文仍可直接创建。

批次中的潜在用户来源须全部通过当前创建策略才自动创建；混有无权限用户时，所选用户本身获准可建立待确认请求，缺失身份或内部事件混入时仍不自动创建。多人查看、修改、删除和 `action` 使用 `source_ref` 建立待确认请求，由 LLM 自然询问一次；唯一普通请求回复“确认”或“同意”即可，多项时附请求编号。群聊确认需 @ 或回复当前机器人。群聊查询内容可能被展示给群成员，需要私密管理时使用认证 WebUI。

真实用户私聊中的删除（含重要提醒）和取消重要标记，由 LLM 根据上下文判断是否追问，不要求固定确认口令；代码仍检查任务归属、权限和执行前的目标快照。该规则不适用于定时推送、自主事件或混合来源批次。群聊重要删除仍回复“确认删除”，只有一项匹配该确认用语的请求时无需编号；取消重要标记仍需确认。WebUI 保留页面确认和重要删除令牌。重要跟进不能被自主关闭／替换顺带清理，正常到期回执清理语义不变。

待确认请求保存固定参数，5 分钟有效；确认执行时重新校验身份、权限和目标变化，模型不能替用户确认或替换参数。同一请求仅消费一次；停用、重载或重启失效。执行仅限真实确认消息所在批次，模型未在本轮完成时可在有效期内重新确认；失败／结果不明不自动重复提交。多人自主意图工具仍保守拒绝；投递问题忽略可按原来源确认与权限流程处理，但不重新执行动作，也不修改原待办。

如果 `reminders.json`、`autonomous_state.json` 或新增的 `delivery_state.json` 已存在但无法读取、JSON 不完整或顶层不是对象，插件会报错并保留原文件，不再把它当作空数据写回。遇到此错误时，先关闭 KiraAI，备份异常文件，再检查权限或从可信备份恢复；不要直接删除或清空原文件。首次迁移时，尚未生成的文档按空对象导入。迁移成功后请保留原件，不要手动补齐缺失文件。

### 3. WebUI 入口

本插件从 `v2.0.0` 起使用 KiraAI `v2.23.0` 新增的插件 WebUI 页面注册能力；当前投递回执还依赖 `v2.24.2` 起在所有模型失败时触发的 provider 异常事件，因此 `manifest.json` 现设为：

```json
"core_version": ">=2.24.2"
```

投递回执使用主项目已有的 `on.exception` 与 `on.llm_response` 钩子。模型显式返回错误时保留待办并记为未确认。旧版响应没有 `status` 时继续依据异常钩子和回执记录判断。全部模型调用失败时，插件根据 `source=provider`、`stage=agent_loop` 的异常事件将该次投递标为“未确认”；随后收到的合成响应不能再将它标为成功。若进程中断或未收到回调，等待超时后同样保留为“未确认”。该状态不代表 QQ 已发送，也不代表用户已看到提醒。

安装并重启 KiraAI 后，可在主 WebUI 左侧侧边栏进入：`提醒 / Reminders`。

`web/index.html` 从同目录加载 `i18n.js`、`plans.js`、`app.js` 和 `style.css`。页面使用 KiraAI WebUI 注入的 `window.PluginPageContext` 调用插件 API，无需额外注册静态路由。

Vue、Tailwind 样式、Font Awesome 图标和 Outfit 字体已固定版本并随插件放在 `web/vendor/`，浏览器不再从外部 CDN 获取这些资源。新增资源约 1.1 MiB，界面操作和认证方式保持不变；普通用户不需要 Node/npm。这仅消除插件页面资源的外网依赖，不代表 Kira 的模型服务可以离线运行。

忽略此次投递问题和删除提醒使用页面内确认框，兼容主 WebUI 的 iframe 沙箱。投递区不再提供重试入口。删除重要提醒仍须完成后端令牌确认；忽略投递记录不删除原重要提醒。提交时禁用重复操作；切换会话后清空旧列表，须重新加载后才能操作。读取失败不会被当作“没有提醒”；提交结果不明时需先刷新核对，不自动重复提交。

前端检查记录与剩余改进项见 [前端检查记录](docs/archive/FRONTEND_REVIEW.md)。新增提示文案的中英文在插件内维护，不修改主项目翻译文件。

前端维护须保留“通用面板样式在前、Tailwind 工具类在后”的加载顺序；修改后检查彩色侧边线、圆形按钮、悬停、阴影和键盘焦点，不能只确认资源存在。简明规则及隔离样式检查页见 [前端维护注意事项](docs/FRONTEND_MAINTENANCE.md)。

同会话操作后的后台刷新会保留当前列表，避免加载占位导致页面跳到顶部；刷新期间仍暂停写操作。切换会话或读取失败时清空旧数据，确认框焦点恢复不会主动滚动页面。

点击“扫描网络”或在会话输入框按 Enter，会同时更新会话列表、当前会话的用户筛选名单、提醒和投递状态，保留当前会话与用户筛选。名单来自插件提醒记录，不查询平台联系人、全部群成员或实时昵称；名单读取失败保留旧名单并提示，不影响已成功读取的提醒。扫描过程中合并重复触发，不增加周期自动刷新；普通操作后的刷新仍只读取当前会话数据。

操作通知最多同时显示 3 条，约 4 秒后自动消失，也可点击右侧 × 关闭。标题、正文和类型完全相同的通知合并并重新计时；成功提示不会挤掉错误提示。关闭通知只隐藏消息，不撤销操作或删除提醒。

对应页面与接口路径：

- 页面入口：`/plugin-page/reminder_plugin/dashboard`
- 插件页面服务：`/page/plugin/reminder_plugin/dashboard`
- 插件 API：`/api/plugin/reminder_plugin/...`

旧版独立入口 `http://127.0.0.1:18080/web`、独立 `uvicorn` 服务和 `web_port` 配置已移除。

### 4. 依赖
插件分发或在干净环境安装时，请一并安装 `requirements.txt` 中的依赖：

- `APScheduler>=3.10,<4`

---

## 💻 人类直连快捷指令 (无需 AI 思考)

> 支持多种唤醒前缀：`/r`, `/待办`，或 `-r`
>
> 群聊快捷命令始终要求艾特或回复当前机器人，以避免同群多个机器人同时响应；此规则不受 `group_create_policy=all` 影响。

| 操作类型 | 指令示例 | 说明 / 功能 |
| :--- | :--- | :--- |
| **可用帮助** | `/r help` | 打印可用控制流及别名清单 |
| **我的待办** | `/r` | 查阅当前账户名下的待办序列及序号 |
| **快速添加** | `/r add 2030-03-25 14:00 开会` | 极简格式注册单次/定点任务 |
| **任务删除** | `/r rm 1` | 删除列表内序号为 `1` 的提醒 |
| **冻结/唤醒** | `/r pause 1` 或 `/r resume 1` | 冻结不触发 / 重新激活倒计时 |
| **查阅元信息** | `/r view 1` | 穿透查看任务的包含调度、分类等高级隐藏属性 |

使用序号前先发送 `/r`。序号只对应同一会话、同一操作者最近一次成功返回的列表，有效期 5 分钟。若任务已变更、列表失效或插件重载，请重新查询。也可用列表中的 `#短编号` 或完整 `job_id` 代替序号，例如 `/r view #a1b2c3d4e5`。短编号重复时拒绝操作。

管理员可用 `/r all` 按创建人查看当前会话的提醒，用 `/r view @昵称` 在当前会话按创建人昵称筛选。

---

## 🤖 大模型 (LLM) 自动接管 (Function Calling)

作为智能体的“海马体”，AI 可通过以下 `Function Calling` 自主操纵系统：

- 🛠 `list_message_sources`：按需读取当前批次的昵称、消息片段及临时来源标记；无提醒需求时不必调用，返回量有界。
- 🛠 `list_pending_reminder_requests` / `confirm_reminder_request`：按需查询最小请求标记，并在真实用户确认后执行保存的操作；无确认需求时不必查询，不每轮附加身份表。
- 🛠 `set_reminder`：注册含有 `action` 联想、`category` 等高级元标记的复合提醒；多人普通创建需有效 `source_ref` 并通过批次权限检查。
- 🛠 `list_reminders`：探查时间环境以支撑模型作出决策。
- 🛠 `delete_reminder` / `confirm_delete_reminder`：处理带 `令牌二次认证` 的关键节点删除流。
- 🛠 `mark_reminder_important` / `unmark_reminder_important`：感知到高价值日程自动加注⭐。
- 🛠 `edit_reminder`：无缝重构现存提醒。
- 🛠 `list_autonomous_intents` / `create_autonomous_intent`：读取或创建当前会话的自主意图。
  - 同一意图有多个跟进时，列表显示最早的有效调度时间。旧版由兜底轮询处理的安排显示目标时间，实际检查可能稍晚。暂停、删除或失效的任务不计入下一次安排。
- 🛠 `update_autonomous_intent` / `close_autonomous_intent`：维护、暂停或关闭自主意图。
- 🛠 `schedule_intent_followup`：以 bot-owned reminder 安排下一次低频自主跟进。
- 🛠 `list_delivery_issues` / `review_delivery_issue`：查看当前会话中有权限访问的失败／未确认投递，并以 `dismiss`（默认，可省略）忽略本次投递问题。包含动作或旧补建的记录也可按权限忽略；不删除或修改原待办，不改变重要标记、暂停状态和后续周期计划，不重新执行动作。原有群聊来源确认、权限与自主运行模式限制不变。

投递记录是信息保留，不再提供重试或延后操作。未确认不等于未执行；用户或 LLM 可结合上下文决定是否另设新的单次任务，避免复制周期计划。历史问题不阻止后续真实周期投递，同一任务相同快照的连续周期问题会合并展示；原始触发时间与最近周期触发分别列出，旧补建且无法确认的实际触发时间显示未知。被忽略的过期单次待办仍保留并标记过期，不计入活动数量；模型正常接收成功后的单次清理流程不变。自主事件仍受运行模式、白名单和主体权限限制，例如 `observe` 仅可查询。工具可用不代表每次问题都必定被模型主动处理。

---

## 🤝 参与贡献

在插件目录运行 `python tests/run.py` 做快速检查，修改计划可选 `python tests/run.py plans`，发布前用 `python tests/run.py full`。依赖、专项范围和故障排查见[分层回归](docs/TESTING.md)。

管理页调试可用 `python tests/dashboard_server.py --port 0`。它只在本机监听，使用内存测试数据和模拟接口，不连接 KiraAI 或 LLM。按 Ctrl+C 停止测试服务器。

仅开发者在修改 Tailwind 样式类或前端依赖时，需要 Node.js 18+，在 `web/` 目录执行：

```bash
npm ci --ignore-scripts --cache ./.npm-cache
npm run build
```

生成的 `web/vendor/` 须与源码、`package-lock.json` 一起提交，不提交 `node_modules/` 或 npm 缓存。安装、重载和使用插件不需要执行构建；不要手改生成文件。固定版本、第三方许可和构建说明见 [本地资源说明](web/THIRD_PARTY_NOTICES.md)。

隔离页面可附加 `?sid=Test%3Adm%3Aalice&list_size=30&read_delay=600`，生成长列表并模拟读取延迟，以检查后台刷新时的滚动位置；这些参数仅用于测试服务器。

该生态插件属于不断演进中的版本，欢迎提出 Issue 或者提交 Pull Request (PR) 来增加新的特性！

<div align="center">Made with ❤️ by xgrbhc & Community</div>
