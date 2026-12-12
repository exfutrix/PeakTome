# PeakTome FastAPI 服务镜像（Spec 003）
# 构建：docker build -t peaktome-api .
# 运行见 docker-compose.yml
FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PEAKTOME_API_PORT=8000

# 系统依赖（健康检查用 curl；编译部分 wheel 可能需要）
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
COPY src ./src
COPY api ./api
COPY requirements-api.txt ./

# 核心包 + API 可选依赖
RUN pip install --upgrade pip \
    && pip install -e ".[api]"

EXPOSE 8000

# 不在镜像内硬编码密钥；运行时由 compose/.env 注入 PEAKTOME_API_KEY 等
CMD ["sh", "-c", "uvicorn api.server:app --host 0.0.0.0 --port ${PEAKTOME_API_PORT:-8000}"]
