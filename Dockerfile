# 生产级多阶段精简镜像：基于 Python 3.12 + uv，支持一键容器化部署 BoardOps-Agent
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy

WORKDIR /app

# 安装 uv 包管理器（国内使用阿里云 PyPI 源加速）
RUN pip install --no-cache-dir -i https://mirrors.aliyun.com/pypi/simple/ uv

# 先拷贝依赖声明文件以充分利用 Docker 层缓存
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --extra agent --no-install-project

# 再拷贝源码、标准插件目录、Stitch 前端与评测报告
COPY src ./src
COPY plugins ./plugins
COPY ui ./ui
COPY eval ./eval
COPY data ./data

RUN uv sync --frozen --no-dev --extra agent && \
    groupadd --system boardops && \
    useradd --system --gid boardops --create-home boardops && \
    mkdir -p /app/.local_data && \
    chown -R boardops:boardops /app

USER boardops

EXPOSE 8008

CMD ["uv", "run", "--no-sync", "uvicorn", "boardops.api.main:app", "--host", "0.0.0.0", "--port", "8008"]
