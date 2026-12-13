![AXIS · 桌面 AI Agent 工作台](docs/images/axis.png)

# AXIS

AXIS 把聊天、任务控制和本机文件操作放进同一个桌面工作台。你可以在项目里发起任务，查看模型实际调用了哪些工具，在需要时补充信息、暂停或停止，再回到原会话检查结果。

**[安装与配置](docs/installation.md) · [系统架构](docs/architecture.md) · [开发与测试](docs/development.md) · [已知限制](#已知限制) · [MIT 许可证](LICENSE)**

> **源码预览版 · 桌面端 1.0.4**　仓库不含托管服务、模型额度或用户数据。可独立构建桌面端、运行离线测试；完整对话需要自行部署服务端。当前 SQL 是增量脚本，不是一键建库包。

## 从一次文件任务看 AXIS

假设你让助手「在项目里创建一个 Python 示例，如果同名文件已经存在就保留原件」。模型负责提出操作，服务端跟踪任务，桌面端在已授权的目录内实际读写。**能访问文件夹、获准执行操作、已经写入文件，是三个不同的判断。**

- **有新想法时**，可以把下一条消息排队，或选择引导当前任务。前者等待本次结束，后者在可处理的节点进入当前任务。
- **等待确认时**，在原任务的卡片上回复。选择目录本身不等于批准覆盖文件。
- **连接中断时**，聊天事件可以按游标继续读取。写入结果不明时，先核对原操作回执，不把断线当作重新写入的理由。
- **任务结束时**，可以展开执行记录，查看有记录的本机变更与差异。停止任务不会自动撤销已产生的修改。

[查看桌面端「核对中 → 已停止」界面与执行时序](docs/architecture.md#停止和核对是两件事)

## 仓库导航

| 关注点 | 实现入口 |
| --- | --- |
| 会话、项目、输入框和任务控制 | [Vue 工作台](desktop/src/components/Workspace.vue) · [聊天状态](desktop/src/composables/useAgentChat.ts) |
| 运行图、工具调用和持久化 | [HarnessGraph](backend/app/harness/runtime/harness_graph.py) · [独立 Worker](backend/app/harness/workers/harness_worker.py) · [执行记录](backend/app/harness/services/run_execution_service.py) |
| 设备与本机文件 | [服务端设备桥](backend/app/workspace/services/device_bridge.py) · [桌面连接](desktop/desktop/main/deviceConnection.ts) · [原生助手](desktop/desktop/native/) |
| 聊天记忆和知识检索 | [对话上下文](backend/app/conversation/services/chat_context_service.py) · [知识库](backend/app/rag/) |
| 扩展与交付 | [Skills、MCP 与 Python 工具](backend/app/extensions/) · [文件与产物](backend/app/assets/) |

## 先看桌面端

开发环境使用 Node.js 24。macOS 的本机文件助手需要 Swift 工具链，Windows 需要支持该项目的 .NET SDK。以下命令只构建和测试，不会启动聊天或提交任务。

```sh
cd desktop
npm ci
npm test
npm run build
```

想从自己的服务发起第一次对话，请先阅读[服务启动条件](docs/installation.md)。客户端默认连接本机 `127.0.0.1:8000`，不要把模型密钥填进客户端。

## 已知限制

- 曾在真实文件任务中出现模型没有调用工具、正式答复却称已创建并核对文件的情况。**请以工具记录、文件变更和实际文件为准。** 怀疑结果不明时，先检查原件，不要连续重发。
- 知识库、附件、扩展、设备桥和产物交付需要各自的资源与授权。检出源码不代表这些服务已启用。
- 当前不附带经过空库验收的初始化流程。Windows 有原生助手源码，但本候选版没有完成 Windows 真机验收。

[贡献说明](CONTRIBUTING.md) · [安全与隐私](SECURITY.md) · [第三方依赖](docs/dependencies.md)

## 许可证

AXIS 自有代码采用 [MIT 许可证](LICENSE)。第三方代码、依赖和资源保留各自的许可，详见[第三方声明](docs/dependencies.md)。

Copyright (c) 2026 yhc1649875604-gif
