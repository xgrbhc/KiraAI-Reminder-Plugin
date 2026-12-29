# KiraAI Reminder Plugin

KiraAI 是事件驱动的 LLM 智能体。插件让 AI 能安排未来、按时再看并持续跟进。插件负责可靠调度和权限校验，AI 根据上下文决定是否行动、如何行动、何时结束。

- 改行为前对照[定位与职责](docs/REQUIREMENTS.md#1-定位与范围)。新增限制要说明具体风险，并检查是否妨碍隐性需求识别、自主唤醒或合理沉默。
- 日常接手先读 [docs/HANDOFF.md](docs/HANDOFF.md)，再按任务查对应需求和专题。历史审查与归档用于追溯。
- 在插件目录运行 `python tests/run.py` 执行 [20 项核心回归](docs/TESTING.md)。按需选子集或加 `--verbose`。有明确新需求或缺陷时再补用例，避免重复组合。
- 测试使用临时副本。不要改 KiraAI 宿主核心或用真实会话、运行库做回归。
