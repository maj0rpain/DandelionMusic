FROM python:3.13-slim

WORKDIR /app

RUN apt-get update \
    && apt-get install --no-install-recommends -y ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.13.8 /uv /uvx /usr/local/bin/
COPY --from=denoland/deno:bin-2.9.8 /deno /usr/local/bin/deno

# The base image ships no stdlib bytecode; here, its layer stays cached.
RUN stdlib="$(python -c 'import sysconfig; print(sysconfig.get_path("stdlib"))')" \
    && python -m compileall -q -x /site-packages/ "$stdlib"

COPY pyproject.toml uv.lock ./

# --compile-bytecode: the runtime user cannot write bytecode, so ship it.
RUN uv sync --locked --no-cache --no-dev --compile-bytecode \
        --extra postgres --extra mysql

COPY . .

ENV PATH="/app/.venv/bin:${PATH}"

# Compiled as root, with the venv's python: the runtime user only reads it.
RUN python -m compileall -q musicbot config

RUN groupadd --gid 1000 app \
    && useradd --uid 1000 --gid 1000 --create-home --home-dir /home/app app \
    && mkdir -p /app/backup \
    && chown app:app /app /app/backup

USER app

# The bot is the container's first process (PID 1), and SIGTERM, Docker's
# default stop signal, is never delivered to it: it has no handler for it.
# SIGINT is the signal whose handling runs the bot's shutdown, as Ctrl+C
# does in a terminal.
STOPSIGNAL SIGINT

CMD ["python", "run.py"]
