# One image for the baseline service, scenario tasks, seed and reset (different commands).
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app

# Dependencies first (cached layer), then the project itself.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --extra ui --no-install-project
COPY loadsim ./loadsim
COPY sql ./sql
COPY config ./config
COPY ui ./ui
RUN uv sync --locked --no-dev --extra ui && useradd --uid 10001 --no-create-home loadsim
USER loadsim

ENV PATH="/app/.venv/bin:$PATH" LOADSIM_CONFIG=/app/config/loadsim.yaml
# ECS overrides the command: ["loadsim","run","--run-id","<uuid>"] for scenarios,
# ["loadsim","baseline"] for the always-on service.
ENTRYPOINT []
CMD ["loadsim", "baseline"]
