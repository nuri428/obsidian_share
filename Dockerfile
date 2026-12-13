# syntax=docker/dockerfile:1
# --- build: resolve the locked dependencies and install the project into a virtualenv -----------------
FROM python:3.12-slim-bookworm AS build
COPY --from=ghcr.io/astral-sh/uv:0.9.18 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE THIRD_PARTY_NOTICES.md ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

# --- runtime ---------------------------------------------------------------------------------------------
FROM python:3.12-slim-bookworm
# bookworm ships git 2.39 (the minimum the server warns about); gosu drops root after fixing ownership
RUN apt-get update \
 && apt-get install -y --no-install-recommends git openssh-client gosu ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --gid 1000 app && useradd --uid 1000 --gid 1000 --home-dir /data --no-create-home --shell /usr/sbin/nologin app \
 && mkdir -p /data /vaults && chown app:app /data
COPY --from=build /app/.venv /app/.venv
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 DATA_DIR=/data VAULTS_ROOT=/vaults
VOLUME ["/data"]
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"
ENTRYPOINT ["docker-entrypoint.sh"]
# One worker on purpose: the index, the sync loops and the push debounce live in this process.
CMD ["obsidian-share", "run", "--host", "0.0.0.0", "--port", "8000"]
