# Agent service image (FastAPI + LangGraph).
FROM python:3.11-slim

# Knowledge retrieval (local BGE + Chroma) is part of the product; it pulls a
# large CPU torch stack. Set INSTALL_KNOWLEDGE=0 only for a slim, retrieval-off
# image.
ARG INSTALL_KNOWLEDGE=1

# uv from PyPI (avoids a second registry dependency during builds).
RUN pip install --no-cache-dir uv==0.12.2

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1

# Dependencies first for layer caching; frozen lock keeps rebuilds reproducible.
COPY Agent/pyproject.toml Agent/uv.lock /app/Agent/
RUN cd /app/Agent && \
    if [ "$INSTALL_KNOWLEDGE" = "1" ]; then \
        uv sync --frozen --no-dev --extra knowledge; \
    else \
        uv sync --frozen --no-dev; \
    fi

# 精确边界由仓库根 .dockerignore 控制：.env*/.venv/data/logs 不进镜像，
# 运行配置由 compose env_file 注入，data/logs 由 bind mount 提供。
COPY Agent /app/Agent

# The service imports ``Agent.*`` from the repository root.
WORKDIR /app
ENV PATH="/app/Agent/.venv/bin:$PATH"
EXPOSE 8010
CMD ["Agent/.venv/bin/python", "-m", "Agent.bootstrap.dev_server"]
