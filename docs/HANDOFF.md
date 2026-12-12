# 本地 Codex 接手指南

## 当前进度（2026-12-13 第四轮）

本轮基于 `298e760`。协作方式已按最新要求更新，参见[需求第 5 节](REQUIREMENTS.md)。已讨论清楚的方案可直接实施并验证。产品运行时的用户确认继续生效。

| 提交 | 交付 |
| --- | --- |
| `db2bfd6` | 简化开发确认规则。记录已确认的回看文案、参数和新轮次的文字标签范围 |
| `62e2e4a` | [独立 SQLite 单会话事务与调度恢复实验](OFFLINE_REHEARSAL.md#单会话事务和调度恢复实验)，未切换运行时 |
| `426e512` | [AI 自有回看](SELF_CHECK.md)。普通对话可按需安排单次回看，受限唤醒可以回应、沉默或继续安排 |

以该代码的干净归档在 KiraAI v3.5.0 上隔离运行。960 项 Python 测试、9 项独立历史探针、83 项前端测试和资源指纹通过。真实插件管理器冒烟覆盖加载、配置、重载、恢复、匿名访问拒绝、离线投递、请求内工具及卸载。19 项全局工具、9 个钩子、6 条 API 和 1 个页面。另有 1 项按请求提供的回看工具。Starlette 测试依赖仍有一条弃用警告。未接生产数据、真实模型或平台，未重启线上服务、推送或发布。

下一阶段按[开发计划](ROADMAP.md)推进独立 SQLite 适配器。先在隔离副本验证异步读写、首次创建会话、回执和计划关系的完整恢复、进程中断与调度补偿，再评审线上切换。并行准备真实模型的隐性需求与自发回看样例。历史记录中的“待确认”以最新需求和交接为准。

## 交接存档（2026-12-13 第三轮）

本机分支 `codex/review-232ce1a`，已通过 `53963a1` 合并远端 `8c006d0`。先看[长期开发计划](ROADMAP.md)、[接口核验](GUIDE_CHECK_V350.md)和[需求](REQUIREMENTS.md)。下方各轮记录按当时版本保留。

| 优先级 | 结论与证据 |
| --- | --- |
| P0、P1 | 本轮隔离范围未发现新的此级缺陷。不得将普通会话的 AI 回看直接升级为可信管理员事件。未改授权、缓存、工具说明或提示词 |
| P2 | `1a2a555` 拒绝无法投递的新动作，保留无动作唤醒和清除操作。`3659f4a` 以实际调度修正多个跟进的摘要，保留防重复指针和默认替换语义。新增用例在修复前已分别复现两类问题 |
| P2 | `0fc3f3b` 抽取状态校验，`cdc4db3` 实现独立 SQLite 备份和反向导出演练，`5df795a` 实现轻量计划分组原型。仅在离线副本验证，见[数据与限制](OFFLINE_REHEARSAL.md) |
| P3 | 测试环境的 Starlette TestClient 对 httpx 有一条弃用警告。本轮未改宿主依赖 |

本轮在干净的插件归档和隔离目录验证 KiraAI v3.5.0，Python 893 项通过，另有历史探针 9 项、前端 83 项、静态资源指纹与真实插件管理器冒烟通过。冒烟包含配置重载、任务恢复、模拟到期投递、匿名请求 401 和终止。未接真实账号、模型或用户数据，未重跑最低宿主版本，未推送或发布。

**下一步**　验证普通聊天发起的低风险 AI 回看如何在多轮跟进中保持原权限上限。优先测试可信模式中无法借普通消息触发高权限工具。新增入口前按需求第 5 节提交工具说明及参数对照。并行评估数据库异步读写、调度补偿和计划元数据恢复。保留无动作自我唤醒、隐性需求识别与沉默选择。

## 优先阅读的开发资料

1. [KiraAI 插件开发 Agent 指南](kiraai-agent-guide-2026-12-10.md) 介绍插件生命周期、事件、工具和模型调用流程。
2. [KiraAI v3.4.2 插件能力清单](kiraai-plugin-capabilities-v3.4.2.md) 按开发场景查找公开接口、可用钩子和对应源码。
3. [12 月 10 日全量审查](AUDIT_REPORT_2026-12-10.md) 记录插件修复前的问题。请对照 [12 月 12 日复查](REVIEW_2026-12-12.md) 和 [修复提交 232ce1a](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/commit/232ce1aff57e0cf37f3b434c13a573a075930344) 查看处理结果。

上述文档中的源码行号指向当时核对的版本。继续开发时，先核对本地宿主版本和插件当前实现。

## 自主性与长期计划（2026-12-12）

1A–12A 均已确认。长期计划允许用户和 AI 创建，AI 可在授权内自主调整，重要操作仍受保护。首版先做轻量分组和计划管理，后续再评估任务依赖。详见 [已确认范围与验收场景](AUTONOMY_AND_PLANS.md#已确认范围与验收场景)。本次仅更新文档，尚未上线计划功能。

以 [需求第 8 节](REQUIREMENTS.md#8-2026-12-12-已确认的产品方向) 和 [自主性专项审查](AUTONOMY_AND_PLANS.md) 接续开发。基于 `2932569` 增加隔离测试，未改运行逻辑或配置。优先确认 AI 自有唤醒的归属、动作保存与触发的一致性，再评审长期计划的关联方式。SQLite 方向已确认，数据迁移和新工具尚未实施。

专项测试在隔离插件副本中运行 `python -m pytest tests/test_autonomy_experience.py -q`。保留此前的完整回归和真实平台验收计划。

## 交接存档（2026-12-12 第二轮）

代码与测试提交为 `2529af2`。可用 `git diff --stat 232ce1a..2529af2` 定位本轮修复。交接文档独立提交，避免将历史审查结论与当前结果混淆。

本轮从 `232ce1a` 开始，开发分支为 `codex/review-232ce1a`。请先阅读 [独立复核与实施计划](REVIEW_2026-12-12_V350.md)、[需求](REQUIREMENTS.md) 和 [更新记录](../CHANGELOG.md)。下方为上一轮历史记录，所列版本和测试数仅代表当时结果。

当前验证宿主为官方 KiraAI v3.5.0（`5971f5c`），在该版的隔离数据目录运行。无需同时启动其他宿主。保留 manifest 的兼容下限，本轮没有在下限重新执行。没有发布、推送或连接真实账号。宿主新版本使用 `mcp>=1.29.1,<2.0.0`。从旧环境升级时按该版依赖文件核对并运行 `python -m pip check`。

沿用下方测试命令，换用 v3.5.0 源码路径，并在隔离插件根目录设置 `PYTHONPATH`。本机嵌套布局在 PowerShell 中用 `$env:PYTHONPATH = (Resolve-Path ../../..).Path`。可单跑 `python -m pytest tests/test_independent_review.py -q` 和 `python tests/benchmark_reconcile.py`。宿主独立测试副本需先建立空的 `data/` 供日志使用。

下一步优先核对测试会话的真实送达、时区和实际数据量。新功能及数据迁移需先确认范围。不要修改已有用户自定义提示词、工具说明或宿主缓存。出现重复编号、恢复冲突时先停止插件并备份全部状态和恢复记录。

## 第一轮交接存档

本轮基于插件 v2.5.0 的 `1725b40` 提交。修改已列在 [未发布变更](../CHANGELOG.md)，未升版本或发布。宿主仅作参考，复查基线为 [KiraAI v3.4.2](https://github.com/xxynet/KiraAI/tree/06545ae5db496d808d5c67d1201e5cace6329455)，兼容下限为 v2.24.2。

## 开始审查

先读 [产品需求和边界](REQUIREMENTS.md) 与 [复查报告](REVIEW_2026-12-12.md)。在插件根目录执行以下命令，检查本地修改和本轮差异。如果 `main` 之后已有新提交，用本轮提交号替换 `HEAD` 可限定审查范围。

```bash
git status --short --branch
git log -5 --oneline
git diff --stat 1725b40..HEAD
git diff 1725b40..HEAD -- scheduler.py delivery.py autonomy.py storage.py main.py
```

建议从同步后的版本创建工作分支，保留已有本地修改。若本地已部署插件，另用独立开发目录跑测试。避免把真实账号、密钥、运行数据或恢复快照放进仓库。

## 搭建离线测试环境

将插件与 `KiraAI` 放在同一父目录。缺少宿主时，可从插件目录执行下面的命令，将指定版本放到空目录。已有其他版本时可使用独立检出目录，并调整后续路径。

```bash
git clone --branch v3.4.2 --depth 1 https://github.com/xxynet/KiraAI.git ../KiraAI
```

本轮在 Python 3.12、Node.js 24 下验证。以下命令都在插件根目录执行。使用独立的 Python 虚拟环境，激活后再安装依赖。Windows PowerShell 可用 `py -3.12 -m venv .venv` 和 `.\.venv\Scripts\Activate.ps1`。macOS 或 Linux 可用 `python3.12 -m venv .venv` 和 `source .venv/bin/activate`。

```bash
python -m pip install -r ../KiraAI/requirements.txt -r requirements.txt pytest
python -m pytest tests/ -q
python -m pytest tests/audit_probes.py -q
node --test --test-isolation=none tests/test_dashboard.js tests/test_local_assets.js
node web/version-assets.cjs --check
```

本轮分别通过 823、9、83 项，最后一条命令检查前端资源指纹。历史审查用例需单独运行。测试失败时记录宿主提交和依赖版本，先确认能复现再改动。依赖文件允许部分版本浮动。

启动验证使用真实插件管理器和内存消息队列，不需要平台账号。PowerShell 可在当前终端设置 `$env:PYTHONPATH = (Resolve-Path ../KiraAI).Path` 后运行 `python tests/host_smoke.py`。macOS 或 Linux 可执行 `PYTHONPATH=../KiraAI python tests/host_smoke.py`。v2.24.2 需单独匹配宿主源码和依赖，仅验证启动脚本。真实适配器送达仍待验证。

## 下一轮审查顺序

| 顺序 | 入口 | 要验证的行为 |
| --- | --- | --- |
| 1 | [调度](../scheduler.py)、[投递](../delivery.py)、[回执](../main.py) | 让任务到期后立即改期、暂停或撤销权限，检查排队事件和重试。模型报错应保留单次任务，结果未知时避免重复执行动作。 |
| 2 | [自主意图](../autonomy.py)、[存储](../storage.py)、[回归用例](../tests/test_reliability.py) | 模拟第二份文件写入中断、并发替换和独立修改。恢复后应只有一条有效跟进，冲突时保留原始文件。重点复核旧记录的兜底行为。 |
| 3 | [快捷命令](../quick_commands.py)、[Web 管理](../web_management.py)、[看板](../web/app.js) | 交错两个操作者的列表和删除操作。过期序号、错误口令和跨会话确认应全部拒绝。核对前后端同时更新后的行为。 |
| 4 | [时间处理](../time_utils.py)、[投递设计](DELIVERY_RECOVERY_PLAN.md) | 在隔离环境构造宿主和系统时区不一致的跨日用例。评估如何分开记录模型正常响应、平台发送结果和动作完成，先确认宿主公开接口能提供哪些证据。 |

对照 [需求第 5 节](REQUIREMENTS.md) 保持宿主核心和缓存边界。说明方案、差异与影响，讨论清楚后直接实施，无须重复确认。发现缺陷时先补失败用例，再做小范围修复。功能升级先明确用户场景、兼容性和验收条件。

## 可直接交给本地 Codex 的任务

> 请读 docs/HANDOFF.md、docs/REQUIREMENTS.md 和 docs/REVIEW_2026-12-12.md，先检查当前分支和本地未提交修改。独立审查从 1725b40 开始的插件改动，优先追踪调度到模型回执全链路、权限撤销、跟进崩溃恢复和旧数据兼容。用隔离测试复现问题，按严重程度给出文件位置、证据和影响。对确认的缺陷补回归测试并小步修复。将需要产品决策的功能升级单列，说明方案、风险与验收用例。保持宿主和真实运行数据不变。
