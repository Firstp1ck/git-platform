FROM oven/bun:1.4.5 AS bun
FROM node:24-bookworm-slim AS web
COPY --from=bun /usr/local/bin/bun /usr/local/bin/bun
WORKDIR /build
COPY frontend/package.json frontend/bun.lock ./
RUN bun install --frozen-lockfile
COPY frontend/index.html frontend/tsconfig.json ./
COPY frontend/src ./src
RUN bun run build

FROM node:24-bookworm-slim AS actions-validator
WORKDIR /actions-validator
COPY tests/actions/validation/package.json tests/actions/validation/package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts
COPY tests/actions/validation/preview.mjs \
     tests/actions/validation/validate.mjs \
     tests/actions/validation/graph.mjs \
     tests/actions/validation/document.mjs \
     tests/actions/validation/profile.mjs \
     tests/actions/validation/yaml.mjs \
     tests/actions/validation/evaluate.mjs ./

FROM ghcr.io/astral-sh/uv:0.13.15 AS uv
FROM python:3.13-slim-trixie AS python
WORKDIR /app/backend
COPY --from=uv /uv /usr/local/bin/uv
COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --locked --no-dev --no-python-downloads

FROM python:3.13-slim-trixie
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates libstdc++6 libatomic1 \
    && rm -rf /var/lib/apt/lists/* && test -x "$(git --exec-path)/git-http-backend"
WORKDIR /app/backend
COPY --from=python /app/backend/.venv ./.venv
COPY --from=web /build/dist /app/frontend/dist
COPY --from=actions-validator /usr/local/bin/node /usr/local/bin/node
COPY --from=actions-validator /actions-validator /app/tests/actions/validation
COPY tests/actions/spike/harness/admission.mjs /app/tests/actions/spike/harness/admission.mjs
COPY backend/manage.py ./
COPY backend/hosting ./hosting
COPY workers/actions/expressions.py /app/workers/actions/expressions.py
COPY deploy/run deploy/health.py /app/deploy/
RUN test -x hosting/receive_hooks/update && test -f hosting/spaces/logging.py \
    && test -x /usr/local/bin/node \
    && /usr/local/bin/node --check /app/tests/actions/validation/preview.mjs \
    && /usr/local/bin/node --check /app/tests/actions/validation/evaluate.mjs \
    && .venv/bin/python -c "import runpy; runpy.run_path('/app/workers/actions/expressions.py')" \
    && /usr/local/bin/node -e "import('/app/tests/actions/validation/validate.mjs').then(m => m.loadChecker())" \
    && chmod -R a+rX hosting manage.py /app/deploy /app/frontend/dist /app/tests/actions /app/workers
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 GIT_PLATFORM_DATA=/data
USER 10001:10001
ENTRYPOINT ["/bin/sh", "../deploy/run"]
CMD ["web"]
