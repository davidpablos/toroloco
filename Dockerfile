# syntax=docker/dockerfile:1.7

FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0

WORKDIR /app

# Install dependencies first for optimal Docker layer caching
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable


FROM python:3.12-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

# Create dedicated unprivileged user
RUN groupadd --gid 10001 toroloco \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin toroloco \
    && mkdir -p /app /data \
    && chown -R toroloco:toroloco /app /data

WORKDIR /app

COPY --from=builder --chown=toroloco:toroloco /app/.venv /app/.venv
COPY --chown=toroloco:toroloco examples ./examples

USER toroloco

VOLUME ["/data"]

ENTRYPOINT ["toroloco"]
CMD ["--help"]
