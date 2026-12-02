# APEX Production Multi-Stage Linux x86_64 Image (Wave 49 / S7-A).
# Compiles the Release `rust/apex-napi` Node-API v8 native addon (13 exact BigInt/string kernels),
# bundles Node 22 + locked Python 3.13 wheels, embeds zero secrets/keys/tests, and drops to non-root `USER apex`.
# Note: Keys never live in the image. Testnet keys reach `tick`/`watch` via runtime env; the mainnet agent key
# reaches only `mainnet` from an external root-owned mode-600 env file (`deploy/compose.yml`, profile "mainnet").

# Stage 1: Reproducible Release build of `rust/apex-napi` on Linux x86_64
FROM --platform=linux/amd64 rust:1.88-slim-bookworm AS rust-builder

WORKDIR /build
COPY rust/apex-core ./rust/apex-core
COPY rust/apex-napi ./rust/apex-napi
RUN cargo build --release --locked --manifest-path rust/apex-napi/Cargo.toml \
    && cp rust/apex-napi/target/release/libapex_napi.so rust/apex-napi/apex_napi.linux-x64.node \
    && cp rust/apex-napi/target/release/libapex_napi.so rust/apex-napi/apex_napi.node

# Stage 2: Official Node 22 runtime binary for the dependency-free fleet supervisor and N-API bridge
FROM --platform=linux/amd64 node:22-slim AS node-runtime

# Stage 3: Minimal non-root Python 3.13 + Node 22 production runtime
FROM --platform=linux/amd64 python:3.13-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    NODE_ENV=production \
    APEX_FLEET_LIVE_ARMED=0
WORKDIR /app

COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node

COPY deploy/requirements.txt requirements.lock ./
# wheels only: a source build is slow and can hang on a small server, and fails here instead of half-way. Every version, the transitive
# ones included, is the one the test suite passed with (requirements.lock, scripts/make_lock.py); until 2026-11-18 only the top level was
# pinned, and to older versions than the tests ran on.
RUN pip install --no-cache-dir --only-binary :all: -r requirements.txt -c requirements.lock

COPY pyproject.toml ./
COPY apex ./apex
COPY configs ./configs
COPY scripts/hl_tick.py ./scripts/hl_tick.py
COPY scripts/prune_data.py ./scripts/prune_data.py
COPY --from=rust-builder /build/rust/apex-napi/index.mjs ./rust/apex-napi/index.mjs
COPY --from=rust-builder /build/rust/apex-napi/fleet_twins.mjs ./rust/apex-napi/fleet_twins.mjs
COPY --from=rust-builder /build/rust/apex-napi/apex_napi.linux-x64.node ./rust/apex-napi/apex_napi.linux-x64.node
COPY --from=rust-builder /build/rust/apex-napi/apex_napi.node ./rust/apex-napi/apex_napi.node

RUN useradd --create-home --uid 1000 apex \
    && mkdir -p data state logs reports \
    && chown -R apex:apex data state logs reports

HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 \
    CMD python -c "import apex, sys; sys.exit(0)" && node -e "process.exit(0)"

USER apex
