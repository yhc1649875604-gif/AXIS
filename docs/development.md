# 开发与测试

[返回首页](../README.md) · [安装与配置](installation.md) · [架构](architecture.md)

## 客户端

在 `desktop/` 下安装依赖后运行：

```sh
npm run typecheck
npm test
npm run build
```

测试覆盖历史消息合并、流式事件、附件、任务状态、设备重连与文件回执等。macOS 的文件回执用例在临时目录编译 Swift 助手，模拟部分断线和超时。`npm run build` 包含类型检查与原生构建，不会生成或安装 DMG / EXE。

## 后端

按[安装说明](installation.md)准备独立 Python 环境。只在没有真实服务配置的测试副本里操作，使用 `.env.example` 的示例值，不要把真实服务的 `.env` 带入测试。

```sh
cd backend
python -m pip install pytest==9.1.1 pytest-asyncio==1.4.0
python -m pytest -q -rs tests/test_app_lifespan.py tests/test_deploy_preflight.py tests/test_prepare.py tests/test_axis_ux.py
```

完整测试命令是 `python -m pytest -q -rs`。知识库相关测试可能另外需要 `pymilvus` 等依赖。`requirements-rag.txt` 和 `requirements-rag-parser.txt` 分别描述不同运行环境，不要合并安装到同一个环境。

- 不配置 `ASSET_TEST_PG_BIN` 时，依赖临时 PostgreSQL 16 集群的测试会跳过。该变量表示 PostgreSQL 测试工具目录，不是业务库连接串。
- 真实解析样本、模型目录和特定 Linux 工作区测试需要各自明确提供环境，不能把跳过项计作通过。可选的远程工作区测试使用示例 SSH 别名 `axis-test.invalid`，仅可指向专用的临时测试环境。
- 复查文件操作时，用唯一文件名、空白目录和独立测试数据。分别验证写入前取消、写入后回执不明、同名保护。一次模型回复不是文件存在的证明。

## 调试入口

| 问题 | 先看这里 |
| --- | --- |
| 草稿、队列和断线回填 | [useAgentChat](../desktop/src/composables/useAgentChat.ts) · [恢复用例](../desktop/tests/agent-chat-recovery.test.mjs) |
| 回复标记与工具过程 | [回复通道](../backend/app/harness/runtime/reply_channels.py) · [交互测试](../backend/tests/test_axis_ux.py) |
| 任务领取与暂停、停止 | [Harness Worker](../backend/app/harness/workers/harness_worker.py) · [控制测试](../backend/tests/test_harness_controls.py) |
| 文件变更与回执 | [桌面端回执测试](../desktop/tests/project-recovery.test.mjs) · [服务端恢复测试](../backend/tests/test_recovery.py) |

## 源码预览验证范围

| 路径 | 已检查 | 不代表 |
| --- | --- | --- |
| 桌面 | macOS 开发窗口渲染、隔离数据交互、26 项测试、类型检查及构建 | Windows 真机验收或正式签名安装包 |
| 服务 | Python 3.13，示例配置与禁止外连的测试进程，229 项通过、226 项跳过；匿名接口返回 401 | 已登录真实对话、所有环境均可复现或已跑完数据库测试 |
| 检索 | 已配置的本地模型进程对合成文本生成 1024 维向量并重排；现有集合身份、索引和描述另做只读核查 | 从空集合导入、完整检索链或公开提供托管知识库 |
| 初始化 | 离线生成、PostgreSQL 语法解析、23 张表与 228 列中文描述覆盖、Compose 配置解析 | 真实空库执行、回滚演练或容器联调 |

截图与动图是隔离界面展示，不是模型或文件操作成功的验收证据。
