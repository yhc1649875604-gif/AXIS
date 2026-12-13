# 后端构建材料

`requirements.in` 汇总 API、Harness 和附件验真依赖，`linux-amd64.lock` 对应 CPython 3.13 / Debian 12 / amd64。`Dockerfile` 使用受限构建上下文，不包含示例以外的部署配置。私有网络转发、主机凭证与实际服务编排不在本目录。

在 `backend/` 目录可以构建镜像，并在不接入数据库或模型服务的条件下运行镜像自检：

```sh
docker build --platform linux/amd64 -f deploy/Dockerfile -t axis-check:local .
docker run --rm --platform linux/amd64 --network none --read-only \
  --tmpfs /tmp:rw,nosuid,nodev,mode=0700,uid=10001,gid=10001 axis-check:local
```

构建阶段需要可以获取对应镜像和锁定的依赖。**镜像默认命令是断网自检，不会启动 API 或领取任务。** `verify.py` 只验证进程启动、未登录请求、通信和部分格式；它不是面向公网的部署脚本。

`preflight.py` 是针对已有实例的只读检查示例。地址使用文档保留地址，实例编号为无效占位值，故默认不用于接管任何真实环境。目标审核和启动条件见[数据库说明](../sql/README.md)与[安装指南](../../docs/installation.md)。
