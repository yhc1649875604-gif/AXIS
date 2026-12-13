# 第三方代码与依赖

## 随源码分发的第三方内容

[Checkpoint 迁移脚本](../backend/sql/migrations/P2_09__langgraph_checkpointer_3_2_0.sql)以 `langgraph-checkpoint-postgres` 3.2.0 的迁移定义为来源，项目加入了独立 Schema、版本检查与中文数据库描述。[上游随包许可原文](third-party/langgraph-checkpoint-postgres-3.2.0.txt)一并保留。该文件保留上游的版权声明。AXIS 自有代码的许可见仓库根目录的 [LICENSE](../LICENSE)。

## 桌面端直接运行依赖

下表来自 [npm 锁文件](../desktop/package-lock.json)的直接运行依赖元数据，不包含构建工具和所有传递依赖。

| 组件 | 锁定版本 | 声明的许可 |
| --- | --- | --- |
| `ali-oss` | 6.23.0 | MIT |
| `diff` | 9.0.0 | BSD-3-Clause |
| `dompurify` | 3.5.1 | (MPL-2.0 OR Apache-2.0) |
| `jwt-decode` | 4.0.0 | MIT |
| `lucide-vue-next` | 0.468.0 | ISC |
| `marked` | 16.4.2 | MIT |
| `vue` | 3.5.44 | MIT |

## 其他组件

- 服务端依赖从 [requirements.in](../backend/deploy/requirements.in) 引用，Linux 镜像有[单独的哈希锁文件](../backend/deploy/linux-amd64.lock)。知识库和文档解析是独立环境。
- 这份源码不包含 Electron 运行时、Python wheel、模型权重、词表、Windows 引用包或作者的安装包。自行打包时需要核对实际交付内容、第三方声明和所需许可文件，不能仅依据本表。
- 模型、存储、网络及其他外部服务由部署者自行配置。这份清单不是对全部传递依赖、素材或商业使用条件的完整审核。
