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

COPY backend /app/backend

WORKDIR /app/backend
# Make ``python`` resolve to the project venv (compose overrides CMD).
ENV PATH="/app/backend/.venv/bin:$PATH"
EXPOSE 8000
# Production WSGI server; static/media are served by nginx in the compose stack.
CMD ["gunicorn", "heritage_project.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "2", "--timeout", "120", "--access-logfile", "-", "--error-logfile", "-"]
