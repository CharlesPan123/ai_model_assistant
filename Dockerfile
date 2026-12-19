# syntax=docker/dockerfile:1

# ---------- 阶段 1：构建前端（Vue 3 + Vite） ----------
FROM node:22-alpine AS frontend-builder

ARG NPM_REGISTRY=https://registry.npmjs.org

WORKDIR /build/frontend

COPY frontend/package.json frontend/package-lock.json ./
RUN npm config set registry "${NPM_REGISTRY}" \
    && npm ci

COPY frontend/ ./
RUN npm run build


# ---------- 阶段 2：Nginx 静态资源镜像（供 deploy/docker-compose.yml 使用 target: nginx） ----------
FROM nginx:1.27-alpine AS nginx

COPY --from=frontend-builder /build/frontend/dist /usr/share/nginx/html


# ---------- 阶段 3：Python 后端运行时（同时托管前端静态页面） ----------
FROM python:3.12-slim AS runtime

ARG PIP_INDEX_URL=https://pypi.org/simple

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    AI_STATIC_DIR=/app/frontend/dist \
    AI_SECRET_KEY_FILE=/app/data/secret.key

WORKDIR /app/backend

# 先安装后端包，利用 Docker 层缓存
COPY backend/pyproject.toml backend/README.md ./
COPY backend/src ./src
RUN pip install --no-cache-dir --index-url "${PIP_INDEX_URL}" .

# 复制前端构建产物
COPY --from=frontend-builder /build/frontend/dist /app/frontend/dist

# 以非 root 用户运行，并创建加密密钥持久化目录
RUN useradd --create-home --shell /usr/sbin/nologin appuser \
    && mkdir -p /app/data \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3)" || exit 1

CMD ["ai-assistant-server", "--host", "0.0.0.0", "--port", "8000"]
