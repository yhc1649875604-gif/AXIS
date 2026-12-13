# 用自己的 PostgreSQL 和 DeepSeek 运行 AXIS

[项目首页](../README.md) · [本机开发与知识库](installation.md) · [数据库脚本](../backend/sql/README.md)

这是**单机源码预览**，不是连接作者服务的客户端。推荐先完成一次纯文本对话，再配置文件桥和知识库。下面的流程面向有独立 PostgreSQL 的部署者，不会创建新实例、数据库或角色。

| 阶段 | 实际行为 | 是否写库 |
| --- | --- | --- |
| 准备 | 在本机生成配置、随机登录密钥和一份待审 SQL | 否 |
| 初始化 | 部署者审核实例、角色、文件和 SHA-256 后，用官方客户端手动执行一次 | **是，只限新空库** |
| 启动 | 先只读检查，再启动 API 和一个任务 Worker。正常使用会保存账户、会话和执行记录 | 检查不写，启动后可写 |

> **验收边界**：离线生成、SQL 解析与描述覆盖、Compose 配置解析、应用加载及模拟检查已经验证。尚未做空库实装、容器联调和真实付费对话。请先在独立环境验证，不要把任何一步指向有业务数据的库。

## 1. 核对目标

- 现有独立 **PostgreSQL 16 / UTF-8**，空库名必须是 `harness_p1_dev`。这是 [Harness 的运行限制](../backend/app/harness/services/harness_chat.py)，不是用相同库名就能复用别人的实例。已有数据或之前初始化中断的环境禁止使用本脚本。
- 需要能在该库建立 Schema 的专用普通角色，不能是超级用户、建库或建角色账号。需能读取 `pg_control_system()` 做目标核验；没有权限请联系实例管理员，不能通过关闭检查解决。
- 生成器使用 Python 3.13 标准库。下面的 Compose 方案仅针对 **Linux amd64 本机**，需要支持 `env_file.format: raw` 的 Docker Compose。macOS 也可使用[原生进程](installation.md#3-启动业务服务的前提)。

在自己确认的数据库连接里只读检查，记录实例编号、直连端口和角色。若预期与实际不符，先停止。确认已备份并关闭其他客户端，包括此检查连接。

```sql
SELECT current_database(), current_user, inet_server_port(), system_identifier,
       current_setting('server_version'), current_setting('server_encoding'),
       to_regnamespace('agent'), to_regnamespace('agent_checkpoint')
FROM pg_catalog.pg_control_system();
```

## 2. 离线准备

从仓库根目录开始。`AXIS_PG_HOST`、`AXIS_PG_PORT`、`AXIS_PG_ROLE`、`AXIS_SYSTEM_ID` 代表你刚刚核对的值。请先在终端设置这四个变量，**不要把密钥放进命令或连接串**。生成器不访问网络、不读旧 `.env`，遇到既有输出目录会拒绝覆盖。

```sh
cd backend
python3 deploy/prepare.py --host "$AXIS_PG_HOST" --port "$AXIS_PG_PORT" \
  --role "$AXIS_PG_ROLE" --system-id "$AXIS_SYSTEM_ID"
```

[生成器](../backend/deploy/prepare.py) 只会创建 `backend/deploy/local/`，该目录已被 Git 忽略，且不进入镜像构建上下文。

| 文件 | 用途 |
| --- | --- |
| `bootstrap.sql` | 固定顺序的完整审核候选。含基础表、检查点、约束、触发器、业务增量和中文描述核查。 |
| `target.env` | 启动前独立比对的预期目标。不要根据报错反改它来放行未知实例。 |
| `runtime.env` | 仅补上 `DB_PASSWORD` 与 `DP_LLM_API_KEY`。一行一个原值，不加引号；随机生成的 `JWT_SECRET_KEY` 要保密并保持稳定。 |

```sh
# 仅校验编排，不创建容器；不要公开完整 config 输出。
docker compose config -q
# Linux；macOS 可用 shasum -a 256 deploy/local/bootstrap.sql
sha256sum deploy/local/bootstrap.sql
```

## 3. 人工审核点

未获批准请停在这里。审核目标地址、直连端口、实例编号、数据库、角色、文件、完整哈希和恢复安排。**只有审核通过且执行前再次核对一致**，才可在原目录用同一连接执行整份文件。密钥由客户端安全提示输入，不能拼进命令行。

```sh
psql -X -v ON_ERROR_STOP=1 -h "$AXIS_PG_HOST" -p "$AXIS_PG_PORT" \
  -U "$AXIS_PG_ROLE" -d harness_p1_dev -f deploy/local/bootstrap.sql
```

不要用 `-1` 或包裹外层事务，LangGraph 使用事务外并发索引。文件中有多次提交，**出错不代表所有修改已回滚**。保留输出，停止启动，按审批恢复到执行前的空库快照。不要盲目重跑、删表或按文件名补跑历史脚本。

最后的[只读中文描述核查](../backend/sql/verification/DB_01__catalog_chinese_descriptions_verify.sql)应列出 `agent` 19 张、`agent_checkpoint` 4 张表，缺项为零。核对列语义、版本账本 `0–9` 和关键触发器；保存验收结果。任一条件不满足，不要让服务接管该库。

## 4. 启动与第一条消息

继续在 `backend/` 操作。此配置使用宿主机网络，让 API **仅监听 `127.0.0.1:8000`**，不对外发布端口。要求宿主机端口空闲。API 与 Worker 挂载同一个私有内存卷，便于传递流式预览和设备请求。不要启动第二组服务，也不要把主机网络配置用于不可信镜像。

```sh
docker compose build preflight
docker compose up -d
docker compose ps -a
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/api/models
```

- `preflight` 应正常退出（0），`api` 为健康状态，`worker` 持续运行。未登录返回 `401` 只说明 API 与鉴权入口可用。
- 桌面客户端与 API 在同一台受支持的开发机时可按[桌面开发步骤](installation.md#1-桌面客户端)打开。若后端在独立 Linux 机器，先用已授权的本机端口转发访问其回环端口，不要把开发模式直接暴露到公网。
- 注册测试账户，确认模型是 DeepSeek，发送「只回复 AXIS OK」。**这一步可能产生模型费用**，自动标题也可能使用额外额度。确认只出现一条任务，收到正式答复，重开会话仍可查看。
- 确认没有在途、暂停或待核实任务后，可使用 `docker compose down` 停止。它不负责撤销任务或回滚数据库。预检拒绝接管时先检查原进程与原任务，不能通过清空记录解决。

## 问题定位

| 现象 | 下一步 |
| --- | --- |
| `config -q` 报缺少文件 | 从 `backend/` 运行，确认已生成两个环境文件，Compose 支持 raw 格式。 |
| 启动检查失败 | 看 `docker compose logs preflight`，核对实例、端口、角色、密钥、表版本、旧 Worker 和在途任务。 |
| 能登录但没有回复 | 先看 Worker 状态，再确认自己的 DeepSeek 模型和额度。不要把 `401` 当成模型验收成功。 |
| 提示知识库尚未配置 | 基础镜像不含向量库、模型和解析器。使用[知识库配置说明](installation.md#4-本机知识库)，不要把开关当作已就绪证明。 |

镜像不含客户端安装包、词表、模型文件、私有网络配置和开发者凭据。排查问题时不要粘贴 `.env`、数据库地址、令牌或包含私人内容的日志。
