# Agent 服务使用 FastAPI 和 LangGraph。
FROM python:3.11-slim

# 本地检索使用 BGE 和 Chroma，并引入 PyTorch 依赖。无需检索时可设 INSTALL_KNOWLEDGE=0。
ARG INSTALL_KNOWLEDGE=1

# 从 PyPI 安装 uv，避免构建时依赖额外的镜像仓库。
RUN pip install --no-cache-dir uv==0.12.2

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1

# 先安装锁定的依赖，以便源码变化时复用依赖层。
COPY Agent/pyproject.toml Agent/uv.lock /app/Agent/
RUN cd /app/Agent && \
    if [ "$INSTALL_KNOWLEDGE" = "1" ]; then \
        uv sync --frozen --no-dev --extra knowledge; \
    else \
        uv sync --frozen --no-dev; \
    fi

# Compose 通过 env_file 注入运行配置，数据与日志从宿主机挂载。
COPY Agent /app/Agent
# 镜像内的默认目录归 UID 10001 所有。挂载宿主目录时，由 init-permissions 设置写权限。
RUN mkdir -p /app/Agent/logs /app/Agent/data/runtime \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin appuser \
    && chown -R appuser:appuser /app/Agent/logs /app/Agent/data
USER appuser

# 从仓库根目录解析 Agent 包。
WORKDIR /app
ENV PATH="/app/Agent/.venv/bin:$PATH"
EXPOSE 8010
CMD ["Agent/.venv/bin/python", "-m", "Agent.bootstrap.dev_server"]
