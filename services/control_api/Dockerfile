# syntax=docker/dockerfile:1
# Pinned base image and uv. Bump both deliberately and re-lock.
#
# The build context is the repository root, not this directory: the service
# depends on packages/adaptive_router by path. Dockerfile.dockerignore (next to
# this file) lists the little that is sent. The same image serves the API and,
# with a different command, the one-shot `migrate` and `seed` jobs.

FROM python:3.13.16-slim-trixie AS build
COPY --from=ghcr.io/astral-sh/uv:0.12.18 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
# The repository's relative layout, so `../../packages/adaptive_router` in
# pyproject.toml resolves here exactly as it does on a developer machine.
WORKDIR /services/control_api
COPY packages/adaptive_router /packages/adaptive_router
COPY packages/tenax_security /packages/tenax_security
COPY services/control_api/pyproject.toml services/control_api/uv.lock ./
# --no-editable installs the path dependencies as ordinary packages, so the
# runtime image needs the virtualenv and nothing from /packages.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project --no-editable

FROM python:3.13.16-slim-trixie AS runtime
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --no-create-home app
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY services/control_api/alembic.ini ./
COPY services/control_api/migrations ./migrations
COPY services/control_api/app ./app
COPY services/control_api/seed_data ./seed_data
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER app
EXPOSE 8081
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8081", "--no-server-header"]
