# Django API gateway image.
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

# 精确边界由仓库根 .dockerignore 控制：.env*/.venv/media 不进镜像；
# media 由 nginx 只读挂载宿主机目录对外服务，此处仅保留空目录供上传落盘。
COPY shared /app/shared
COPY backend /app/backend
# 非 root 运行(uid 10001): 只有可写目录归 appuser(media/logs 挂载宿主机目录,
# staticfiles 为命名卷——镜像内先建目录并属主化,空卷首挂时复制属主)。
RUN mkdir -p /app/backend/media /app/backend/logs /app/backend/staticfiles \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin appuser \
    && chown -R appuser:appuser /app/backend/media /app/backend/logs /app/backend/staticfiles
USER appuser

WORKDIR /app/backend
# Make ``python`` resolve to the project venv (compose overrides CMD).
ENV PATH="/app/backend/.venv/bin:$PATH"
EXPOSE 8000
# Production WSGI server; static/media are served by nginx in the compose stack.
CMD ["gunicorn", "heritage_project.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "2", "--timeout", "120", "--access-logfile", "-", "--error-logfile", "-"]
