# 生产级多阶段精简镜像：基于 Python 3.12 + uv，支持一键容器化部署 BoardOps-Agent
FROM python:3.12-slim

ARG PIP_INDEX_URL=https://pypi.org/simple/
ARG UV_DEFAULT_INDEX=https://pypi.org/simple/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_DEFAULT_INDEX=${UV_DEFAULT_INDEX}

WORKDIR /app

# 安装 git（供研发源码回归追溯）、openssh-client（供 SSHCommandDriver 真机只读/受控运维）与固定版本 uv 包管理器
RUN apt-get update && \
    apt-get install -y --no-install-recommends git openssh-client && \
    rm -rf /var/lib/apt/lists/* && \
    pip install --no-cache-dir -i ${PIP_INDEX_URL} "uv==0.11.20"

# 先拷贝依赖声明文件以充分利用 Docker 层缓存
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --extra agent --no-install-project

# 再拷贝源码、标准插件目录、Stitch 前端、内置示例源码仓库与评测报告
COPY src ./src
COPY plugins ./plugins
COPY ui ./ui
COPY eval ./eval
COPY data ./data
COPY examples ./examples
COPY integrations ./integrations

RUN uv sync --frozen --no-dev --extra agent && \
    groupadd --system boardops && \
    useradd --system --gid boardops --create-home boardops && \
    mkdir -p /app/.local_data/staging /app/.local_data/workspaces && \
    chown -R boardops:boardops /app

USER boardops

EXPOSE 8008

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8008/health', timeout=3)"

CMD ["/app/.venv/bin/uvicorn", "boardops.api.main:app", "--host", "0.0.0.0", "--port", "8008"]
