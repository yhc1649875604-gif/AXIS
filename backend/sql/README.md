# 数据库脚本边界

这里不是自动迁移目录。**首次部署**见[空库候选审核与恢复](../../docs/self-hosting.md)。[基础表模板](review/AXIS_EMPTY__base_candidate.sql) 和 [生成顺序](../deploy/prepare.py)只用于独立空库，不允许对存量库执行。多数旧 SQL 以已有的 `agent` 业务表为前提，例如 [ASSET_02](migrations/ASSET_02__verification_identity.sql) 直接修改 `agent.assets`，[P1_04](migrations/P1_04__create_agent_runs.sql) 在原会话体系上增加任务表。当前尚未交付从全新实例到完整可运行环境的一条受验收路径。

| 目录 | 用途 |
| --- | --- |
| `migrations/` | 特定基线上的增量脚本、框架检查点初始化与部分历史兼容脚本，不是按字典序执行的清单。 |
| `review/` | 特定功能的审核候选、校验及有条件回退；不表示全部已启用或应该全部执行。 |
| `verification/` | 各版本前置条件、结构和原生中文描述的检查。先阅读文件内容，核实目标与角色。 |
| `rollback/` | 对应版本的有限回退方案，多项要求空表，不能代替备份。 |

本副本对特定实例的脚本保留了身份检查，将实例编号替换成 **`AXIS_TARGET_SYSTEM_ID`**，将专用角色替换成示例名 **`axis_review_role`**。占位实例编号无法转换为有效整数，防止误把这份模板当成已核验的部署文件。`harness_p1_dev` 是当前运行时约束；单凭库名不能确认目标。

数据库变更须逐份确认实例、库、角色、当前结构、备份与影响范围。保持表和字段的原生中文描述。针对实际实例准备的文件须重新计算 SHA-256，人工审核后才能用 DataGrip 或 PostgreSQL 官方 `psql -X -v ON_ERROR_STOP=1` 执行，不应移除身份、空表和在途任务检查。

LangGraph 的检查点脚本使用独立 Schema，含需在事务外运行的语句。Worker 校对版本，不会在运行时自动补齐迁移。详见[检查点加载逻辑](../app/harness/repositories/harness_checkpointer.py)、[检查点 SQL](migrations/P2_09__langgraph_checkpointer_3_2_0.sql)和[第三方许可](../../docs/dependencies.md)。
