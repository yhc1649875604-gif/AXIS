# Docker 官方 python:3.13-slim-bookworm，固定 linux/amd64 清单，镜像源只可换仓库。
ARG PYTHON_REPOSITORY=docker.io/library/python
FROM ${PYTHON_REPOSITORY}@sha256:1284ed9f6807edb3fb05db99bce501971395b964ea445bc6d19d4eb5712ffeb6

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /opt/axis
COPY deploy/linux-amd64.lock ./deploy/
# 虚拟机到 PyPI 不稳定时，使用临时只读挂载的离线包；缺包或哈希错误直接失败。
RUN --mount=type=bind,source=deploy,target=/build \
    set -eu; \
    if [ -d /build/wheels ]; then export PIP_NO_INDEX=1 PIP_FIND_LINKS=/build/wheels; fi; \
    python -m pip install --no-cache-dir --no-compile --only-binary=:all: \
        --require-hashes -r deploy/linux-amd64.lock && python -m pip check

# 不复制 .env、密钥、模型、数据库脚本或本机虚拟环境。
COPY app/ ./app/
COPY deploy/verify.py deploy/preflight.py ./deploy/
USER 10001:10001
ENV HOME=/tmp TMPDIR=/tmp
CMD ["python", "-m", "deploy.verify"]
