# KiraAI Reminder Plugin 开发交接

2026-12-22 · 本机 KiraAI v3.5.0 · 插件清单 2.6.1，已接入 [SQLite 自动迁移](SQLITE_ADAPTER.md#自动迁移)。公开发行状态以 [GitHub Releases](https://github.com/xgrbhc/KiraAI-Reminder-Plugin/releases) 为准。

[v2.6.1 发行说明](RELEASE_NOTES_v2.6.1.md)列出升级与回退方式。原权限和调用频次见 [v2.6.0 发行说明](RELEASE_NOTES_v2.6.0.md)。下一步见[当前待办](ROADMAP.md#当前待办)。

## 接手顺序

1. 在插件目录查看 `git status --short` 和近期提交。先看[定位与职责](REQUIREMENTS.md#1-定位与范围)，工程边界见第 5 节，产品选择见第 8–12 节。按需查专题，改宿主接入时查[v3.5.0 接口核对](GUIDE_CHECK_V350.md)。
2. 日常运行 `python tests/run.py`，再选[对应模块](TESTING.md)。跨模块用 `core`，发布前用 `full`。默认只输出摘要。
3. [开发计划](ROADMAP.md)区分当前待办和长期候选方向。更新本页时替换过期状态，历史过程留在 Git 和[归档](archive/README.md)。

## 运行边界

- [新安装默认值](REQUIREMENTS.md#4-主动性可靠性与用户控制)为群聊创建和动作均 `all`，自主开启且模式为 `trusted_admin`。允许会话初始为空。升级时留意缺失配置项会由宿主补齐。

- 本机已用 `6773a5d` [切换 SQLite](SQLITE_ADAPTER.md#正式切换)，已核对完整导出、管理接口和调度。该次授权已执行。v2.6.0 的手动切换仍兼容。v2.6.1 新装默认 SQLite，升级自动备份并迁移 JSON。
- 插件数据目录由 `ctx.get_plugin_data_dir()` 提供。当前写入 `reminders.sqlite3`。保留 `sqlite-active.json` 和迁移时实际存在的原 JSON，启动会校验。勿在运行目录做演练或直接降级。
- `migration-backups/20261213-232121/` 只记录切换时的快照。[独立管理工具](SQLITE_ADAPTER.md#备份和回退)可在线只读导出，恢复只写新目录。实际替换前需停写并取得最新备份。日常测试不操作运行实例，不改 KiraAI 核心。
- [AI 自有回看](SELF_CHECK.md)允许文字、沉默和再约。保留隐性需求识别，不增加机械确认。提示词、工具说明及缓存变动按需求第 5 节处理。
- [单层计划](AUTONOMY_AND_PLANS.md)在 SQLite 实例可用。普通聊天只管理自己的计划，受信自主事件须另有工具授权。[现场私聊](MODEL_EVALUATION.md)已覆盖计划管理与意图跟进，自有回看及自然送达仍待观察。
