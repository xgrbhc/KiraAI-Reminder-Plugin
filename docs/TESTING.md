# 20 项核心回归

在插件根目录用隔离环境运行 `python tests/run.py`。默认执行全部 20 项，`core`、`full` 是同一入口的别名。`--list` 列出实际收集的用例，`--verbose` 显示逐项结果和完整错误。调试单个领域时可选子集，例如 `python tests/run.py plans`。

| 范围 | 项数 | 核心场景 | 子集 |
| --- | ---: | --- | --- |
| [提醒与归属](../tests/test_reminders.py) | 4 | 私聊编辑与暂停恢复、回执后中断防重发、群聊隐性来源、多人确认仅本人可用一次 | `delivery` |
| [自动动作](../tests/test_action_turns.py) | 4 | 一次回执连续调用、并发隔离与撤权、慢响应、回执写入失败 | `delivery` |
| [自主行为](../tests/test_autonomy.py) | 3 | 意图暂停及跟进、纯文本回看与再次预约、每天 8 次随机自检 | `autonomy` |
| [长期计划](../tests/test_plans.py) | 3 | Issue #3 间隔节奏、部分调度失败回滚、并发版本冲突 | `plans` |
| [存储](../tests/test_storage.py) | 4 | 旧数据迁移备份、失败回退后重试、已启用库丢失时禁止重播、恢复计划与手动暂停 | `storage` |
| [集成](../tests/test_integration.py) | 2 | KiraAI 插件管理器加载到停用、中文窄屏管理页建组和暂停后改名 | `host`、`browser` 各 1 项 |

## 环境与边界

- 使用 Python 3.12、KiraAI 和插件依赖、pytest。支持宿主的 `data/plugins/` 布局或与 `KiraAI/` 并列检出。其他位置将 `PYTHONPATH` 指向宿主源码根目录。
- 浏览器用例需要 Python Playwright 和 Chromium。可用 `REMINDER_TEST_CHROMIUM` 指定浏览器路径。Windows 也会查找默认安装的 Chrome。无浏览器时用 `python tests/run.py quick` 运行 18 项后端测试，`host` 可单独运行。`python` 子集与 `quick` 相同。
- [入口](../tests/run.py)复制当前源码和测试资源到临时目录，用合成事件、临时数据库和离线工具验证。模型响应与平台发送仍需现场验收。
- 2026-12-29 从 1,148 项缩至 20 项。历史用例、Node 测试、探针和规模基准可从精简前提交 `ce155f3` 追溯。日常不再遍历配置、参数组合及多语言布局。后续按明确需求或实际故障补充最小用例，按 pytest 实际收集数统计。

## 自动动作诊断

v2.6.3 起先核对同一个 `delivery_id`。正常回执表示模型已响应，无法证明工具已进入或平台已送达。跨会话发送还需核对相应插件的执行结果。请勿将带有原始会话、动作正文或工具参数的日志原样公开。

| 日志 `reason` | 含义与核对方向 |
| --- | --- |
| `delivery_read_error` | 模型请求阶段读取异常。首次出错后等待 50 毫秒重读一次，单条此日志可能已经恢复。持续失败时检查文件可用性、数据库锁和异常类型 |
| `delivery_not_found`、`delivery_not_pending`、`queue_timeout` | 记录缺失、状态不匹配或出队时已过期。比对投递编号、时间与记录状态 |
| `request_storage_error`、`receipt_error`、`pending` | 请求校验存储异常、无法确认已写入正常回执，或工具在回执前发起。核对回执与工具调用顺序 |
| `cleanup_deferred` | 模型回执已写入，清理单次提醒或裁剪历史时遇到存储异常。本轮仍核对来源与权限。检查存储状态和后续清理结果，勿据此重发 |
| `binding_conflict`、`unsupported_event`、`source_changed`、`not_bound` | 事件不能绑定、来源被替换、同一投递重复进入或本轮已结束。核对宿主版本和消息批次，不要复用旧回执放行 |
| `task_changed`、`provider_failed`、`revoked` | 任务变更、模型请求失败或当前动作作者已无权限。确认实际原因后处理，不自动重放动作 |

专项执行 `python tests/run.py delivery`。覆盖临时 SQLite、宿主工具执行器、离线 `session_send`、慢响应、同会话并发、撤权及回执写入异常。宿主测试另覆盖正常提醒和 WebUI 作者授权的自动动作。两者都不会向真实平台发送消息。

## 发布归档

在插件 Git 仓库运行 `python tests/check_release.py`。它读取已提交的 HEAD，在内存中分别用 Git 自动换行关闭和开启两种设置生成 ZIP，核对归档完整性、必需文件、常见运行文件名、README 徽章、更新记录、发行说明和管理页资源指纹。文件名筛查无法检查文件内容是否含有私密信息。未提交的更改不会进入归档。

正式定版后加目标版本，例如 `python tests/check_release.py --version 2.6.3`。版本不符时返回非零。归档检查和 `python tests/run.py full` 需针对同一候选提交完成，候选包还需复验[跨版本升级](HANDOFF.md#v263-发布前审查)。
