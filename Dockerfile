# AwaazDesk production image (used by Render; runs anywhere Docker does).
# Stage 1 resolves the locked dependencies with uv; stage 2 ships only the virtualenv and the app.
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.12.18 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PATH="/app/.venv/bin:$PATH" LOG_FORMAT=json
COPY --from=build /app/.venv ./.venv
COPY app ./app
COPY static ./static
COPY sample_business.json ./

RUN useradd --create-home --uid 10001 awaaz && mkdir -p data && chown awaaz data
USER awaaz

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.getenv(\"PORT\", \"8000\")}/api/ready', timeout=4)" || exit 1
# --proxy-headers: behind Render's TLS proxy, trust X-Forwarded-Proto/For so the
# same-origin check sees https and rate limits see the real visitor IP.
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*' --ws-max-size 1048576 --no-access-log"]
