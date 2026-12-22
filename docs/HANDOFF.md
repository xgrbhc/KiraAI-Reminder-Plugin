# KiraAI Reminder Plugin 开发交接

2026-12-22 · 本机 KiraAI v3.5.0 · 插件清单 2.6.1，已接入 [SQLite 自动迁移](SQLITE_ADAPTER.md#自动迁移)。公开发行状态以 [GitHub Releases](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/releases) 为准。

[v2.6.1 发行说明](RELEASE_NOTES_v2.6.1.md)列出升级与回退方式。原权限和调用频次见 [v2.6.0 发行说明](RELEASE_NOTES_v2.6.0.md)。下一步见[当前待办](ROADMAP.md#当前待办)。

## v2.6.2 开发中

- [Issue #3](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/issues/3) 的[计划改名和间隔恢复](AUTONOMY_AND_PLANS.md)已实现。采用策略 B，保留原节奏，跳过错过的时刻。未新增配置或数据库版本。清单和发行标记仍为 v2.6.1。
- 2026-12-22 Windows 隔离验证通过 Python 1,032 项、Node 90 项、浏览器 2 项及资源指纹检查。KiraAI v3.5.0、v3.4.2、v2.24.2 均通过宿主基础验证。未连接真实模型和适配器。
- 在三个独立进程中使用同一份临时 SQLite 数据。v2.6.1 标签代码在 18:07 恢复后排到 20:07，开发版在 18:12 读到相同计划，按 15:39 开始、每隔 120 分钟恢复到 19:39，单次 18:30 保持不变。暂停并改名后再用 v2.6.1 打开，标题、版本、成员编号和暂停状态保留。该演练仅供兼容性验证。
- 下一步按[待办](ROADMAP.md#当前待办)复验定版包。Linux 迁移成功是用户对 v2.6.1 的反馈，尚未在 Linux 上验证本开发版。

## 接手顺序

1. 在插件目录查看 `git status --short` 和近期提交。先看[定位与职责](REQUIREMENTS.md#1-定位与范围)，工程边界见第 5 节，产品选择见第 8–13 节。按需查专题，改宿主接入时查[v3.5.0 接口核对](GUIDE_CHECK_V350.md)。
2. 日常运行 `python tests/run.py`，再选[对应模块](TESTING.md)。跨模块用 `core`，发布前用 `full`。默认只输出摘要。
3. [开发计划](ROADMAP.md)区分当前待办和长期候选方向。更新本页时替换过期状态，历史过程留在 Git 和[归档](archive/README.md)。

## 运行边界

- [新安装默认值](REQUIREMENTS.md#4-主动性可靠性与用户控制)为群聊创建和动作均 `all`，自主开启且模式为 `trusted_admin`。允许会话初始为空。升级时留意缺失配置项会由宿主补齐。

- 本机已用 `6773a5d` [切换 SQLite](SQLITE_ADAPTER.md#正式切换)，已核对完整导出、管理接口和调度。该次授权已执行。v2.6.0 的手动切换仍兼容。v2.6.1 新装默认 SQLite，升级自动备份并迁移 JSON。
- 插件数据目录由 `ctx.get_plugin_data_dir()` 提供。当前写入 `reminders.sqlite3`。保留 `sqlite-active.json` 和迁移时实际存在的原 JSON，启动会校验。勿在运行目录做演练或直接降级。
- `migration-backups/20261213-232121/` 只记录切换时的快照。[独立管理工具](SQLITE_ADAPTER.md#备份和回退)可在线只读导出，恢复只写新目录。实际替换前需停写并取得最新备份。日常测试不操作运行实例，不改 KiraAI 核心。
- [AI 自有回看](SELF_CHECK.md)允许文字、沉默和再约。保留隐性需求识别，不增加机械确认。提示词、工具说明及缓存变动按需求第 5 节处理。
- [单层计划](AUTONOMY_AND_PLANS.md)在 SQLite 实例可用。普通聊天只管理自己的计划，受信自主事件须另有工具授权。[现场私聊](MODEL_EVALUATION.md)已覆盖计划管理与意图跟进，自有回看及自然送达仍待观察。
