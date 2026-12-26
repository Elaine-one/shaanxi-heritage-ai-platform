# Django 业务服务。
FROM python:3.11-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential default-libmysqlclient-dev pkg-config fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir uv==0.12.2

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1

COPY backend/pyproject.toml backend/uv.lock /app/backend/
RUN cd /app/backend && uv sync --frozen --no-dev

# 上传目录在运行时挂载，镜像不包含宿主机上的媒体文件。
COPY backend /app/backend
# 应用以 UID 10001 运行。首次挂载空静态卷时，Docker 会复制目录的所有权。
RUN mkdir -p /app/backend/media /app/backend/logs /app/backend/staticfiles \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin appuser \
    && chown -R appuser:appuser /app/backend/media /app/backend/logs /app/backend/staticfiles
USER appuser

WORKDIR /app/backend
# 让应用命令使用项目虚拟环境中的 Python。
ENV PATH="/app/backend/.venv/bin:$PATH"
EXPOSE 8000
# Gunicorn 处理 WSGI 请求，Compose 环境中的静态文件和媒体由 Nginx 提供。
CMD ["gunicorn", "heritage_project.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "2", "--timeout", "120", "--access-logfile", "-", "--error-logfile", "-"]
