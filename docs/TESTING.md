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
| `reminders`、`delivery` | 提醒与随机时间、调度与回执 |
| `plans`、`storage`、`config` | 计划与工具、[自动迁移](../tests/test_automatic_migration.py)与存储恢复、配置与提示契约 |
| `python` | 全部 `test_*.py` 及单独列入的 `audit_probes.py`，不含浏览器 |
| `web`、`host`、`browser` | Node 测试和资源指纹、宿主生命周期、中英文 Chromium 交互 |

默认成功每步一行。失败会停止并返回非零退出码，仅展示末尾最多 18 行、2,000 字符。用 `python tests/run.py plans --verbose` 查看详细日志和最慢的 5 个测试，用 `--list` 预览命令。新增模块时同步检查 [run.py](../tests/run.py) 的专项范围。完整回归自动发现测试目录顶层的 `test_*.py` 和 `test_*.js`。

## 环境

- Python 3.12、KiraAI 和插件依赖、pytest。支持宿主的 `data/plugins/` 布局或与 `KiraAI/` 并列检出。其他位置将 `PYTHONPATH` 指向宿主源码根目录。
- `web` 使用 Node.js 内置测试框架，无需 npm 安装。本轮用 24.13.0 验证插件测试。若同时开发 KiraAI 宿主前端，按宿主要求选 22.22.2+ 或 24.15+。`browser` 另需 Python Playwright 和 Chromium，已有浏览器可设置 `REMINDER_TEST_CHROMIUM` 指向可执行文件。`full` 需要以上全部依赖。
- 入口将当前源码及测试资源复制到临时目录，包含尚未提交的修改。使用合成数据，不加载运行库，不连接真实模型或消息平台。迁移演练、真实会话验收和大批量基准独立执行。

## 发布归档

在插件 Git 仓库运行 `python tests/check_release.py`。它读取已提交的 HEAD，在内存中分别用 Git 自动换行关闭和开启两种设置生成 ZIP，核对归档完整性、必需文件、常见运行文件名、README 徽章、更新记录、发行说明和管理页资源指纹。文件名筛查无法检查文件内容是否含有私密信息。未提交的更改不会进入归档。

正式定版后加目标版本，例如 `python tests/check_release.py --version 2.6.1`。版本不符时返回非零。归档检查和 `python tests/run.py full` 需针对同一候选提交完成，详见[迁移验收](SQLITE_ADAPTER.md#2026-12-22-隔离验收)。

## 2026-12-13 精简基线

完整回归从 1,178 项减至 1,080 项，含 Python 980 项、历史探针 9 项、Node 89 项和浏览器 2 项。宿主与资源检查另计。快速 34 项约 7 秒，核心 345 项约 19 秒，完整约 49 秒。耗时含本机进程启动，仅供选层参考。

损坏数据和非法输入由共享校验层覆盖各类样本，写入与工具入口抽取代表值。随机时间和过期列表保留边界与各任务类型，投递历史预置旧记录再实际执行新增和裁剪。减少了参数交叉组合，仍保留权限撤销、并发竞争、旧数据和失败回退测试。新增回归优先复现具体故障。
