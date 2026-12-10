FROM node:20-slim AS ui-build
WORKDIR /src/ui

COPY ui/package.json ui/package-lock.json ./
RUN npm ci

COPY ui/ ./
COPY docs/ ../docs/
RUN npm run build && npm run build:standalone


FROM node:22-slim AS mermaid-build
WORKDIR /opt/mermaid
COPY mermaid-runtime/package.json mermaid-runtime/package-lock.json ./
ENV PUPPETEER_SKIP_DOWNLOAD=true
RUN npm ci --omit=dev --no-audit --no-fund


FROM python:3.12-slim AS common-wheel
WORKDIR /src/packages/common

COPY packages/common/ ./
RUN pip install --no-cache-dir build \
    && python -m build --wheel --outdir /dist \
    && sha256sum /dist/* > /dist.sha256


FROM python:3.12-slim AS controller-wheel
WORKDIR /src

COPY pyproject.toml README.md LICENSE build.py ./
COPY uv.lock ./
COPY packages/common/pyproject.toml ./packages/common/pyproject.toml
COPY packages/executor/pyproject.toml ./packages/executor/pyproject.toml
COPY cognis/ ./cognis/
COPY --from=ui-build /src/ui/build ./ui/build
COPY --from=ui-build /src/ui/standalone-build ./ui/standalone-build

ENV COGNIS_SKIP_UI_BUILD=1
RUN pip install --no-cache-dir build hatchling uv \
    && uv export --locked --no-dev --no-emit-project --no-emit-workspace \
        --package cognis-controller \
        --extra postgres --extra s3 --extra redis --extra knowledgebase \
        --format requirements-txt --no-hashes --output-file /constraints.txt \
    && pyproject-build --wheel --sdist --no-isolation --outdir /dist \
    && sha256sum /dist/* > /dist.sha256


FROM python:3.12-slim AS runtime
WORKDIR /app

COPY scripts/ ./scripts/
COPY --from=controller-wheel /constraints.txt /tmp/constraints.txt

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ffmpeg \
        libcairo2 \
        libffi8 \
        libgdk-pixbuf-2.0-0 \
        libpango-1.0-0 \
        chromium \
        shared-mime-info \
    && rm -rf /var/lib/apt/lists/*

COPY --from=mermaid-build /opt/mermaid /opt/mermaid
COPY --from=mermaid-build /usr/local/bin/node /usr/local/bin/node
ENV COGNIS_MERMAID_CLI=/opt/mermaid/node_modules/.bin/mmdc \
    PUPPETEER_EXECUTABLE_PATH=/usr/bin/chromium

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1

# Bind-mounted stage content is not part of a RUN's layer cache key. Copying the
# wheel digests first makes the install below follow the wheels, so a rebuild
# from cached wheel stages cannot reuse another commit's installed packages.
COPY --from=common-wheel /dist.sha256 /tmp/common-wheels.sha256
COPY --from=controller-wheel /dist.sha256 /tmp/controller-wheels.sha256
RUN --mount=type=bind,from=common-wheel,source=/dist,target=/tmp/common-wheels \
    --mount=type=bind,from=controller-wheel,source=/dist,target=/tmp/controller-wheels \
    controller_wheel="$(find /tmp/controller-wheels -maxdepth 1 -name 'cognis_controller-*.whl' -print -quit)" \
    && test -n "$controller_wheel" \
    && pip install --no-cache-dir --timeout 120 \
        --constraint /tmp/constraints.txt \
        /tmp/common-wheels/cognis_common-*.whl \
        "${controller_wheel}[postgres,s3,redis,knowledgebase]" \
    && python -c "import asyncpg, boto3, redis, qdrant_client" \
    && rm -rf /opt/venv/lib/python3.12/site-packages/pip* \
    && find /opt/venv -type d -name __pycache__ -prune -exec rm -rf '{}' +

# Bundle the signed, version-specific SQLite extension before runtime lockdown.
ENV COGNIS_DUCKDB_EXTENSION_DIRECTORY=/opt/cognis/duckdb-extensions
RUN python -c "import duckdb; c=duckdb.connect(config={'extension_directory':'/opt/cognis/duckdb-extensions'}); c.execute(\"INSTALL sqlite FROM 'https://extensions.duckdb.org'\"); c.execute('LOAD sqlite')"

# The controller must never download runtime assets. Tokenizer data ships in
# the LiteLLM wheel; the LiteLLM cost map uses its bundled copy; the
# Hugging Face Hub is disabled. The build fails if bundled encodings are absent
# or if starting the application tries to reach the network (see the script).
ENV TIKTOKEN_CACHE_DIR=/opt/venv/lib/python3.12/site-packages/litellm/litellm_core_utils/tokenizers \
    CUSTOM_TIKTOKEN_CACHE_DIR=/opt/venv/lib/python3.12/site-packages/litellm/litellm_core_utils/tokenizers \
    LITELLM_LOCAL_MODEL_COST_MAP=True \
    HF_HUB_OFFLINE=1
RUN --network=none \
    --mount=type=bind,source=docker/check-offline-startup.py,target=/tmp/check-offline-startup.py \
    mkdir -p /tmp/offline-check/data \
    && HOME=/tmp/offline-check COGNIS_DATA_DIR=/tmp/offline-check/data PYTHONDONTWRITEBYTECODE=1 \
        timeout -k 10 600 python /tmp/check-offline-startup.py controller \
    && rm -rf /tmp/offline-check \
    && find /opt/venv -type d -name __pycache__ -prune -exec rm -rf '{}' +

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=4)"]

CMD ["cognis-controller", "serve"]
