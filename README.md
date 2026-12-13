![AXIS · 桌面 AI Agent 工作台](docs/images/axis.png)

**AXIS 是一个能在你授权的项目里读写文件的桌面 AI 助手。** 在会话中交代任务，运行中可以补充要求或停止，结束后可以展开操作记录、逐行查看修改。模型提出操作，桌面端核对权限并执行，服务端保存过程和回执。

[自托管](docs/self-hosting.md) · [本机开发](docs/installation.md) · [执行时序](docs/architecture.md) · [测试](docs/development.md) · [已知限制](#已知限制) · [MIT](LICENSE)

## 一次代码修改，如何核对结果？

> 帮我检查 `stats.py`。空列表不要报错，有效的平均值为 0 时要保留。

![从项目会话展开三次操作，查看 stats.py 两行差异，再打开运行详情](docs/images/workflow.gif)

*Electron 开发窗口 · 隔离示例数据。动图展示如何查看结果，不代表实际调用了付费模型、写入了用户文件或运行了测试。*

| [项目会话](docs/images/workspace-dark.png) | [逐行差异](docs/images/file-diff.png) | [运行详情](docs/images/inspection-light.png) |
| --- | --- | --- |
| [![深色工作台与代码回复](docs/images/workspace-dark.png)](docs/images/workspace-dark.png) | [![展开本机变更并查看新增的两行](docs/images/file-diff.png)](docs/images/file-diff.png) | [![浅色工作台与执行详情面板](docs/images/inspection-light.png)](docs/images/inspection-light.png) |

这里有两个容易混淆的结果：`[]` 没有平均值，`[-2, 2]` 的平均值却是 `0`。在差异里可以看到新增的判断针对空列表，而不是把所有零值都改成 `None`。**读回文件不等于测试通过**，这也是为什么界面同时保留答复、操作记录和文件差异。

## 任务中途发生变化怎么办？

| 场景 | AXIS 的处理方式 | 从源码看 |
| --- | --- | --- |
| 想追加要求 | 排队创建后续任务，或在当前任务可接收时引导它。暂停、继续和停止针对当前运行。 | [输入与恢复](desktop/src/composables/useAgentChat.ts) · [调度](backend/app/harness/services/harness_scheduling.py) |
| 文件操作需要确认 | 项目目录、操作审批和执行回执分别核对。模型不直接获得整个磁盘的访问权。 | [设备桥](backend/app/workspace/services/device_bridge.py) · [原生助手](desktop/desktop/native/) |
| 写入时掉线 | 先核查原操作的回执。结果未知时不能因断线自动再写一次，停止也不会撤销已有更改。 | [停止与核对时序](docs/architecture.md#停止和核对是两件事) · [回执测试](desktop/tests/project-recovery.test.mjs) |
| 问题涉及私人资料 | 从有权访问的知识库检索候选，重排后提供证据。普通问答不要求每次都查库。 | [范围校验](backend/app/rag/runtime/rag_tools.py) · [证据处理](backend/app/rag/services/retrieval.py) |

**技术栈**　Electron / Vue 3 / TypeScript · FastAPI / Python · PostgreSQL / LangGraph · DeepSeek · Milvus / BGE

## 运行方式

**只看桌面端**：使用 Node.js 24 在 `desktop/` 下构建，不需要模型密钥或数据库。macOS 需要 Swift 编译器；Windows 需要能构建 .NET Framework 4.8 助手的工具链。

```sh
cd desktop
npm ci
npm test
npm run build
```

**自己部署**：先读[使用自己的 PostgreSQL 和 DeepSeek](docs/self-hosting.md)。仓库提供离线 SQL 候选生成器、只读部署检查和单机 Compose 配置。不会自动建库，不含作者的服务器、账户、模型额度或安装包。使用远程模型可能产生费用。

**开发知识库**：本机默认启用 RAG，授权范围默认自动选择。聊天、标题、摘要和记忆只使用 DeepSeek；向量检索和重排使用与索引匹配的 BGE 模型。[配置检索资源与 Worker](docs/installation.md#4-本机知识库) 后再验证，缺少资源时不冒充检索成功。

## 已知限制

- 桌面端 1.0.4 源码预览。空库脚本经过静态检查，尚未在全新 PostgreSQL 上做端到端验收。Windows 原生助手尚未完成真机验收。
- 曾出现模型未调用文件工具，却在答复中声称已创建并检查文件的情况。请以操作记录、文件变更和实际文件为准。结果不明时先核对原件，不要连续重发。
- 本机知识库模式只接受回环 HTTP 连接。附件验真、远程工作区、扩展和产物交付有独立前提。已授权读取的内容可能送入远程模型，请勿使用含敏感信息的目录做演示。

[贡献说明](CONTRIBUTING.md) · [安全与隐私](SECURITY.md) · [第三方依赖](docs/dependencies.md)

AXIS 自有代码采用 [MIT 许可证](LICENSE)。Copyright (c) 2026 yhc1649875604-gif
