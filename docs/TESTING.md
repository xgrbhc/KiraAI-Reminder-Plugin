# 分层回归

在插件根目录用隔离 Python 环境执行。日常按改动选一层，范围有重叠，无需逐层重复运行。

| 范围 | 命令 | 适用场景 |
| --- | --- | --- |
| L1 快速 | `python tests/run.py` | 入口契约、提醒、意图、回看、计划、投递与存储选择的基本路径 |
| L2 专项 | `python tests/run.py plans` | 单模块修改，按下表换用对应名称 |
| L3 核心 | `python tests/run.py core` | 跨模块修改，含快速检查及归属、撤权、确认、并发与故障恢复 |
| L4 完整 | `python tests/run.py full` | 发布、宿主升级或大范围变更前，依次运行 Python、前端、资源指纹、宿主和浏览器 |

| 专项 | 覆盖范围 |
| --- | --- |
| `access`、`autonomy` | 群聊来源与权限、自主意图与回看 |
| `reminders`、`delivery` | 提醒与随机时间、调度、回执与[本轮动作授权](../tests/test_action_turns.py) |
| `plans`、`storage`、`config` | 计划与工具、[自动迁移](../tests/test_automatic_migration.py)与存储恢复、配置与提示契约 |
| `python` | 全部 `test_*.py` 及单独列入的 `audit_probes.py`，不含浏览器 |
| `web`、`host`、`browser` | Node 测试和资源指纹、宿主生命周期、中英文 Chromium 交互 |

默认成功每步一行。失败会停止并返回非零退出码，仅展示末尾最多 18 行、2,000 字符。用 `python tests/run.py plans --verbose` 查看详细日志和最慢的 5 个测试，用 `--list` 预览命令。新增模块时同步检查 [run.py](../tests/run.py) 的专项范围。完整回归自动发现测试目录顶层的 `test_*.py` 和 `test_*.js`。

## 环境

- Python 3.12、KiraAI 和插件依赖、pytest。支持宿主的 `data/plugins/` 布局或与 `KiraAI/` 并列检出。其他位置将 `PYTHONPATH` 指向宿主源码根目录。
- `web` 使用 Node.js 内置测试框架，无需 npm 安装。本轮用 24.13.0 验证插件测试。若同时开发 KiraAI 宿主前端，按宿主要求选 22.22.2+ 或 24.15+。`browser` 另需 Python Playwright 和 Chromium，已有浏览器可设置 `REMINDER_TEST_CHROMIUM` 指向可执行文件。`full` 需要以上全部依赖。
- 入口将当前源码及测试资源复制到临时目录，包含尚未提交的修改。使用合成数据，不加载运行库，不连接真实模型或消息平台。迁移演练、真实会话验收和大批量基准独立执行。

## 自动动作诊断

v2.6.3 起先核对同一个 `delivery_id`。正常回执表示模型已响应，无法证明工具已进入或平台已送达。跨会话发送还需核对相应插件的执行结果。请勿将带有原始会话、动作正文或工具参数的日志原样公开。

| 日志 `reason` | 含义与核对方向 |
| --- | --- |
| `delivery_read_error` | 模型请求阶段读取异常。首次出错后等待 50 毫秒重读一次，单条此日志可能已经恢复。持续失败时检查文件可用性、数据库锁和异常类型 |
| `delivery_not_found`、`delivery_not_pending`、`queue_timeout` | 记录缺失、状态不匹配或出队时已过期。比对投递编号、时间与记录状态 |
| `request_storage_error`、`receipt_error`、`pending` | 请求校验存储异常、无法确认已写入正常回执，或工具在回执前发起。核对回执与工具调用顺序 |
| `binding_conflict`、`unsupported_event`、`source_changed`、`not_bound` | 事件不能绑定、来源被替换、同一投递重复进入或本轮已结束。核对宿主版本和消息批次，不要复用旧回执放行 |
| `task_changed`、`provider_failed`、`revoked` | 任务变更、模型请求失败或当前动作作者已无权限。确认实际原因后处理，不自动重放动作 |

专项执行 `python tests/run.py delivery`。覆盖临时 SQLite、宿主工具执行器、离线 `session_send`、慢响应、同会话并发、身份替换、撤权及存储异常。宿主测试另覆盖正常提醒和 WebUI 作者授权的自动动作。两者都不会向真实平台发送消息。

## 发布归档

在插件 Git 仓库运行 `python tests/check_release.py`。它读取已提交的 HEAD，在内存中分别用 Git 自动换行关闭和开启两种设置生成 ZIP，核对归档完整性、必需文件、常见运行文件名、README 徽章、更新记录、发行说明和管理页资源指纹。文件名筛查无法检查文件内容是否含有私密信息。未提交的更改不会进入归档。

正式定版后加目标版本，例如 `python tests/check_release.py --version 2.6.2`。版本不符时返回非零。归档检查和 `python tests/run.py full` 需针对同一候选提交完成，候选包还需复验[跨版本升级](HANDOFF.md#v262-发布前审查)。

## 2026-12-13 精简基线

完整回归从 1,178 项减至 1,080 项，含 Python 980 项、历史探针 9 项、Node 89 项和浏览器 2 项。宿主与资源检查另计。快速 34 项约 7 秒，核心 345 项约 19 秒，完整约 49 秒。耗时含本机进程启动，仅供选层参考。

损坏数据和非法输入由共享校验层覆盖各类样本，写入与工具入口抽取代表值。随机时间和过期列表保留边界与各任务类型，投递历史预置旧记录再实际执行新增和裁剪。减少了参数交叉组合，仍保留权限撤销、并发竞争、旧数据和失败回退测试。新增回归优先复现具体故障。
