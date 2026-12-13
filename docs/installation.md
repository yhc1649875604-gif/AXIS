# 安装与配置

[返回首页](../README.md) · [单机自托管](self-hosting.md) · [独立测试](development.md) · [数据库说明](../backend/sql/README.md)

## 选择要验证的范围

| 目的 | 准备 | 能确认什么 |
| --- | --- | --- |
| 查看桌面源码、构建客户端 | Node.js 24、npm、对应平台编译工具 | TypeScript、Vue、Electron 构建和客户端测试 |
| 检查后端能否加载 | Python 3.13、依赖、示例配置 | 应用生命周期、路由和部分单元测试；不代表数据库或模型可用 |
| 登录、对话、批准实际操作 | 已准备好的 PostgreSQL 16、API、独立 Worker、自己的模型服务 | 完整任务链；本预览版尚未从空库完成此项验收 |

## 1. 桌面客户端

从仓库根目录开始。macOS 需要可用的 `xcrun swiftc`；Windows 原生文件助手使用 .NET Framework 4.8、C# 10 和 x64 目标，需准备能构建[该项目](../desktop/desktop/native/ProjectFiles.Windows.csproj)的 .NET SDK。

```sh
cd desktop
npm ci
npm test
npm run build
```

正常开发时按需将 `.env.example` 复制为 `.env`，设置 `AXIS_BACKEND_URL`，执行 `npm run dev`。开发窗口和打包版本的配置顺序见[主进程](../desktop/desktop/main/backend.ts)。默认值为 `http://127.0.0.1:8000`；非本机地址要求 HTTPS，仅填写源地址，不要附带令牌和路径。`npm run dev:web` 是浏览器界面，不提供本机设备桥。

**如果电脑已装有其他 AXIS 版本**，先检查服务地址是否指向预期环境。macOS 开发时可用独立目录，避免复用日常的登录资料与授权：

```sh
AXIS_USER_DATA="$(mktemp -d)" AXIS_BACKEND_URL=http://127.0.0.1:8000 npm run dev
```

## 2. 后端与模型

以下命令在仓库根目录开始，面向 Linux/macOS 开发环境。建议在独立的 Python 环境中安装，不要混用知识库解析器的依赖。

```sh
cd backend
python3.13 -m venv .venv
. .venv/bin/activate
python -m pip install -r deploy/requirements.in
# 仅在没有本地配置时复制，不覆盖已有配置。
test -f .env || cp .env.example .env
```

Linux amd64 容器采用单独的[哈希锁文件](../backend/deploy/linux-amd64.lock)与[版本覆盖](../backend/deploy/overrides.txt)，并非所有平台的通用锁。构建和离线检查见[部署目录说明](../backend/deploy/README.md)。

| 项目 | 配置要点 |
| --- | --- |
| PostgreSQL | `DB_HOST`、`DB_PORT`、`DB_USER`、`DB_PASSWORD` 必须指向自己的隔离实例。现有 Harness 要求 `HARNESS_ENABLED=true` 且 `DB_NAME=harness_p1_dev`，同名不代表实例已准备好。 |
| 身份校验 | 用独立生成的高强度随机值替换 `JWT_SECRET_KEY` 占位符，不要共享开发和正式环境的值。 |
| DeepSeek | 聊天、会话标题、摘要和记忆只使用 `deepseek`。[注册逻辑](../backend/app/llm/services/model_factory.py)核对 `https://api.deepseek.com` 或其 `/v1` 路径、`deepseek-v4-pro` 和你自己的 `DP_LLM_API_KEY`。旧会话可以手动切换，不会批量改写历史记录。 |
| 词表 | `DEEPSEEK_TOKENIZER_PATH` 对应的文件须通过代码中登记的 SHA-256 核验。仓库不分发该文件；无可信词表时不能据此承诺长期记忆维护可用。 |
| OSS 与其他服务 | 当前配置类要求 OSS、`TAVILY_KEY` 等字段存在。示例仅用于加载，未提供可用凭证。使用上传和验真前，须自行配置存储、角色与独立验真 Worker。 |
| 可选服务 | 默认关闭设备桥和媒体，本机 RAG 默认开启。启用本机文件前，先核对设备相关表，API 和 Worker 都要设置 `DEVICE_BRIDGE_ENABLED=true`。Milvus、模型资源与文档解析器另行提供。 |

## 3. 启动业务服务的前提

**空库先读[自托管步骤](self-hosting.md)。** 仓库提供离线候选生成器，不会在启动时自动迁移。审核执行并验收完成后再继续。原生进程读取 `backend/.env`，不会自动读取 Compose 的 `deploy/local/runtime.env`；请使用同一套核验过的连接、登录密钥与模型配置，切勿把 `target.env` 当成业务配置。

如果你已有经过核验的兼容环境，可以在 `backend/` 目录用相同的 Python 环境和配置，分别启动一个 API 进程与一个执行进程。设备及临时预览要求这两个进程共享同一私有通信空间。不要把第二套服务接到已经运行的业务库。

```sh
# 终端一：HTTP 和设备接入
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
```

```sh
# 终端二：任务执行与恢复
python -m app.harness.workers.harness_worker
```

附件需要另行配置后，在独立终端运行 `python -m app.assets.workers.asset_verification`。只做文本问答时不要为了消除提示而打开全部可选功能。

## 4. 本机知识库

已启用和已就绪是两件事。`RAG__MODE=development` 为本机默认值，HTTP 的服务端和客户端地址都必须是回环地址，**不要改成监听公网的开发服务器**。`RAG__MODE=disabled` 为显式关闭。未配置完成时，普通聊天仍可独立使用。任务默认按问题自动判断是否需要检索，不会对每一句问候都查库。

基础 Compose 只提供文本任务所需进程。接入已有知识库时，建议先用原生进程逐项核对：

1. 参考[配置样例](../backend/.env.example)和[环境条件](../backend/app/rag/runtime/deployment.py)，配置私网数据库 IP、Milvus HTTPS 地址、可信 CA、数据库名、令牌及与普通上传不同的原件上传角色。原件读取身份、解析器与模型分别配置。缺少所需凭据时不要复用普通上传身份。
2. 准备匹配现有集合的 BGE-M3、重排模型及各自的 [Manifest 和指纹](../backend/app/rag/runtime/identity.py)。模型进程依赖见 [requirements-rag.txt](../backend/requirements-rag.txt)；API 与任务 Worker 也需可导入对应 Milvus 客户端和本地分词器。解析器使用[独立环境](../backend/requirements-rag-parser.txt)。模型文件和向量数据不随仓库分发。已有集合可在核准环境运行 `python -m scripts.rag.milvus_setup --inspect-collection --require-descriptions` 做只读核对。
3. 检索证据使用 `deepseek` 分词模式，`DEEPSEEK_TOKENIZER_PATH` 指向本地词表，`RAG__RETRIEVAL_PROFILE__CONSUMER_TOKENIZER_SHA256` 要与[登记的文件摘要](../backend/app/llm/services/deepseek_tokenizer.py)一致。对象存储是文件服务，不是模型提供商。
4. 设置 `RAG__MODEL_SOCKET` 为服务账号专用目录中的短绝对路径（父目录权限 `0700`）。在独立终端运行 `python -m app.rag.workers.model_worker`；API、Harness 与检索模型进程要能访问同一通信入口。导入还需要 `python -m app.assets.workers.asset_verification --rag-originals` 和 `python -m app.rag.workers.import_worker`，不要启动重复进程。
5. 登录后查看知识库页面或 `/api/rag/capabilities`。管理、导入受理、检索和 Agent 问答分别报告能力。若模型服务未连接，启动后刷新；若改了配置，重启 API 和相关 Worker。用一份非敏感的测试资料核对引用与原文，不能只看状态灯。

## 5. 验收顺序

1. 确认客户端连的是自己的 API；未登录访问 `/api/models` 预期返回 401，这只证明 HTTP 与鉴权入口在工作。
2. 单独检查 Worker 的启动状态、数据库版本和模型配置。用自己的测试账号问一个不需要工具的问题。真实调用可能产生费用。
3. 如果启用了本机文件，先在「设置 → 设备与文件授权」连接原设备，再通过「＋ → 授权文件夹」选择空白测试目录，避免授权整个个人目录。
4. 只创建一个唯一命名的示例文件。核对运行详情、磁盘内容与变更记录。出现「结果待核查」时，先核对原记录，不要再次发起创建。
