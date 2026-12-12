FROM python:3.13-slim AS dependencies
COPY --from=ghcr.io/astral-sh/uv:0.10.9 /uv /bin/uv
ENV UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-cache

FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN groupadd --gid 10001 hls-proxy \
    && useradd --uid 10001 --gid hls-proxy --no-create-home --no-log-init --shell /usr/sbin/nologin hls-proxy
COPY --from=dependencies /app/.venv /app/.venv
COPY proxy.py upstream.py playlists.py ./
USER hls-proxy:hls-proxy
CMD ["/app/.venv/bin/python", "proxy.py", "/config/channels.yaml"]
