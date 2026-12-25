# The bot and its tests. Every base image and both command-line programs are pinned, so a build can be repeated.
# To upgrade: change the version or digest here, the Python packages in pyproject.toml (then `uv lock`), and run ./test.sh unit.
ARG PYTHON_IMAGE=python:3.14-slim-bookworm@sha256:4d84f2ac464feeb211ba2fdc3e8766446938404b01ab71b16171404119d20b85
FROM node:24-bookworm-slim@sha256:57701ab7c5e907b8a28c043c4ae5dad66156fc2016bc05602f07d688cf2c0202 AS clis
# The routes 'claude-p' and 'codex-exec'. They sign in at runtime (CLAUDE_CODE_OAUTH_TOKEN); no sign-in is baked in.
RUN npm install -g @anthropic-ai/claude-code@2.1.358 @openai/codex@0.180.0

FROM ${PYTHON_IMAGE}
WORKDIR /app
# git: the release tests. sqlite3: looking into the database by hand. procps: ps.
RUN apt-get update && apt-get install -y --no-install-recommends git sqlite3 procps && rm -rf /var/lib/apt/lists/*
COPY --from=clis /usr/local/lib/node_modules /usr/local/lib/node_modules
COPY --from=clis /usr/local/bin/node /usr/local/bin/node
RUN ln -s ../lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe /usr/local/bin/claude \
    && ln -s ../lib/node_modules/@openai/codex/bin/codex.js /usr/local/bin/codex \
    && claude --version && codex --version

RUN printf 'uv==0.14.0 --hash=sha256:48006965143d897c13ea391911db5611305bddbfb87cd3703ee5ffe72515a471 --hash=sha256:db600d1278ae358b79cad74f956e1e147a9d234303dbf67c2749bb9f0446bb66\n' > /tmp/uv.txt \
    && pip install --no-cache-dir --require-hashes -r /tmp/uv.txt && rm /tmp/uv.txt
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy PATH=/opt/venv/bin:$PATH
# Dependencies first, so a change of the bot's code does not install them again.
COPY pyproject.toml uv.lock ./
COPY packages/ packages/
RUN uv sync --frozen --no-cache

RUN mkdir -p data/db data/logs
COPY . .
CMD ["python", "main.py"]
