# syntax=docker/dockerfile:1
# Pinned base image and uv. Bump both deliberately and re-lock.
#
# The build context is the repository root, not this directory: the service
# depends on packages/adaptive_router by path. Dockerfile.dockerignore (next to
# this file) lists the little that is sent.

FROM python:3.13.16-slim-trixie AS build
COPY --from=ghcr.io/astral-sh/uv:0.12.18 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
# The repository's relative layout, so `../../packages/adaptive_router` in
# pyproject.toml resolves here exactly as it does on a developer machine.
WORKDIR /services/gateway
COPY packages/adaptive_router /packages/adaptive_router
COPY packages/tenax_security /packages/tenax_security
COPY services/gateway/pyproject.toml services/gateway/uv.lock ./
# --no-editable installs the path dependencies as ordinary packages, so the
# runtime image needs the virtualenv and nothing from /packages.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project --no-editable

FROM python:3.13.16-slim-trixie AS runtime
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --no-create-home app
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY services/gateway/app ./app
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER app
# 8080: applications. 9090 (when INTERNAL_PORT is set): the control plane and /metrics,
# never published (ADR 0033).
EXPOSE 8080 9090
STOPSIGNAL SIGTERM
CMD ["python", "-m", "app.serve"]
