# 安装与配置

[返回首页](../README.md) · [独立测试](development.md) · [数据库说明](../backend/sql/README.md)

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
| DeepSeek | 示例将聊天、摘要及长期记忆设为 `deepseek`。自行填写 `DP_LLM_API_KEY`；当前[注册逻辑](../backend/app/llm/services/model_factory.py)只为已识别的端点与 `deepseek-v4-pro` 组合开放对应工具能力。能填写其他地址不等于兼容。 |
| 词表 | `DEEPSEEK_TOKENIZER_PATH` 对应的文件须通过代码中登记的 SHA-256 核验。仓库不分发该文件；无可信词表时不能据此承诺长期记忆维护可用。 |
| OSS 与其他服务 | 当前配置类要求 OSS、`QW_LLM_*`、`TAVILY_KEY` 等字段存在。示例仅用于加载，未提供可用凭证。使用上传和验真前，须自行配置存储、角色与独立验真 Worker。 |
| 可选服务 | 默认关闭设备桥、媒体和 RAG。启用本机文件前，先核对设备相关表，API 和 Worker 都要设置 `DEVICE_BRIDGE_ENABLED=true`。Milvus、模型资源与文档解析器另行提供。 |

## 3. 启动业务服务的前提

**空数据库请停在这里。** 当前仓库保留了开发过程中的增量 SQL 与校验脚本，缺少经空库验收的通用初始化基线。不要按文件名批量执行 SQL，不要用线上数据库跑演示或测试。先阅读[数据库说明](../backend/sql/README.md)。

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

## 4. 验收顺序

1. 确认客户端连的是自己的 API；未登录访问 `/api/models` 预期返回 401，这只证明 HTTP 与鉴权入口在工作。
2. 单独检查 Worker 的启动状态、数据库版本和模型配置。用自己的测试账号问一个不需要工具的问题。真实调用可能产生费用。
3. 如果启用了本机文件，先在「设置 → 设备与文件授权」连接原设备，再通过「＋ → 授权文件夹」选择空白测试目录，避免授权整个个人目录。
4. 只创建一个唯一命名的示例文件。核对运行详情、磁盘内容与变更记录。出现「结果待核查」时，先核对原记录，不要再次发起创建。
