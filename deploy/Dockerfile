# APEX Production Multi-Stage Linux x86_64 Image (Wave 49 / S7-A; Wave 58 S1-D self-contained fleet target).
# One file, two runtime targets sharing the Rust and Node stages:
#   runtime (the default, last stage): Python 3.13 + Node 22 + the Release `rust/apex-napi` Node-API v8 native addon (13 exact
#           BigInt/string kernels) for the APEX services (deploy/compose.yml, x-apex).
#   fleet   (`--target fleet`, compose service fleet-supervisor): Node 22 + deploy/fleet_supervisor.mjs and the eleven zero-capital bots
#           baked into the image (no repository bind mount), mev_bot's lockfile production dependencies, its pinned-solc contract
#           artifacts verified against mev_bot/launch_lock.json, and the same Linux addon.
# Both embed zero secrets/keys/tests (.dockerignore is an allowlist with deny rules for env files, keys and wallets) and drop to
# non-root `USER apex` (uid 1000).
# Note: Keys never live in the image. Testnet keys reach `tick`/`watch` via runtime env; the mainnet agent key reaches only `mainnet`
# from an external root-owned mode-600 env file (`deploy/compose.yml`, profile "mainnet"); the fleet's bot secrets reach only
# `fleet-supervisor` from the external root-owned mode-600 /etc/apex/mev-fleet.env (profile "fleet").

# Stage 1: Reproducible Release build of `rust/apex-napi` on Linux x86_64
FROM --platform=linux/amd64 rust:1.88-slim-bookworm@sha256:38bc5a86d998772d4aec2348656ed21438d20fcdce2795b56ca434cf21430d89 AS rust-builder

WORKDIR /build
COPY rust/apex-core ./rust/apex-core
COPY rust/apex-napi ./rust/apex-napi
RUN cargo build --release --locked --manifest-path rust/apex-napi/Cargo.toml \
    && cp rust/apex-napi/target/release/libapex_napi.so rust/apex-napi/apex_napi.linux-x64.node \
    && cp rust/apex-napi/target/release/libapex_napi.so rust/apex-napi/apex_napi.node

# Stage 2: Node.js 22 LTS, the official nodejs.org x64 tarball checked against the SHA-256 that the launch-lock-sealed
# mev_bot/setup_tokyo_vps.sh pins for the bare-metal VPS. Version and hash are read from that script, never typed here: the images and
# the VPS run byte-identical Node, and a bump goes through the owner's reseal of the script.
FROM --platform=linux/amd64 debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e AS node-runtime

COPY mev_bot/setup_tokyo_vps.sh /tmp/node-pin.sh
RUN set -eu; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl xz-utils; \
    rm -rf /var/lib/apt/lists/*; \
    v="$(sed -n 's/^NODE_VERSION="\(v22\.[0-9]*\.[0-9]*\)"$/\1/p' /tmp/node-pin.sh)"; \
    sha="$(sed -n 's/^NODE_SHA256_X64="\([0-9a-f]\{64\}\)"$/\1/p' /tmp/node-pin.sh)"; \
    test -n "$v"; \
    test -n "$sha"; \
    curl -fsSL --proto '=https' --tlsv1.2 -o /tmp/node.tar.xz "https://nodejs.org/dist/$v/node-$v-linux-x64.tar.xz"; \
    echo "$sha  /tmp/node.tar.xz" | sha256sum -c -; \
    mkdir -p /opt/node; \
    tar -xJf /tmp/node.tar.xz -C /opt/node --strip-components=1 --no-same-owner; \
    rm -f /tmp/node.tar.xz /tmp/node-pin.sh; \
    test "$(/opt/node/bin/node --version)" = "$v"
ENV PATH=/opt/node/bin:$PATH

# Stage 3: fleet build. mev_bot's exact lockfile production dependencies (no dev tools; install scripts off, none of its production
# packages has one), then the pinned-solc compile of ApexAtomicFlashExecutor (the sealed artifact the keeper loads),
# ApexAtomicFlashExecutorV3 and ApexRedStoneAtomAdapter. The build stops unless mev_bot/launch_lock.json verifies 18/18 sealed files
# plus the compiled bytecode; the lock is only read, never resealed.
FROM node-runtime AS fleet-build

WORKDIR /build/mev_bot
COPY mev_bot/package.json mev_bot/package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts --no-audit --no-fund
COPY contracts /build/contracts
COPY mev_bot /build/mev_bot
RUN node compile_contract.mjs \
    && node --input-type=module -e 'import fs from "node:fs"; import crypto from "node:crypto"; import solc from "solc"; \
import { keccak256 } from "ethers"; import { compileSources, COMPILER_SETTINGS } from "./compile_contract.mjs"; \
const sha = (s) => crypto.createHash("sha256").update(s).digest("hex"); \
for (const name of ["ApexAtomicFlashExecutorV3", "ApexRedStoneAtomAdapter"]) { \
const source = fs.readFileSync(`../contracts/${name}.sol`, "utf8"); \
const c = compileSources({ [`${name}.sol`]: source }).contracts[`${name}.sol`]?.[name]; \
if (!c || c.bytecode.length <= 2) throw new Error(`no bytecode for ${name}`); \
fs.writeFileSync(`artifacts/${name}.json`, JSON.stringify({ contractName: name, sourcePath: `contracts/${name}.sol`, \
compilerVersion: solc.version(), compilerSettings: COMPILER_SETTINGS, sourceSha256: sha(source), bytecodeSha256: sha(c.bytecode), \
deployedBytecodeKeccak: keccak256(c.deployedBytecode), abi: c.abi, bytecode: c.bytecode, deployedBytecode: c.deployedBytecode }, null, 2)); }' \
    && node verify_launch_lock.mjs --require-artifact

# Stage 4: the self-contained fleet runtime (`docker build --target fleet -f deploy/Dockerfile .`). The supervisor, its two shared
# modules and the eleven bots as committed (tests, env files and keys never enter the build context), mev_bot's production node_modules
# and artifacts from fleet-build, the Linux addon from rust-builder. No compiler, npm, curl or secret. Made for a read-only root
# filesystem: at run time only the state/paper mount and the /tmp tmpfs are writable (deploy/compose.yml).
FROM --platform=linux/amd64 debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e AS fleet

ENV NODE_ENV=production \
    APEX_FLEET_LIVE_ARMED=0
WORKDIR /app

COPY --from=node-runtime /opt/node/bin/node /usr/local/bin/node
COPY deploy/fleet_supervisor.mjs deploy/multichain_route_cache_engine.mjs deploy/multiregion_vps_orchestrator.mjs ./deploy/
# W69: the read-only Solana relay sidecar (APEX_FLEET_PROFILE=eu-solana-push) and the probe module it imports
COPY deploy/solana_laserstream_relay.mjs deploy/shield_calibration_probe.mjs ./deploy/
COPY --from=fleet-build /build/contracts ./contracts
COPY --from=fleet-build /build/mev_bot ./mev_bot
COPY sui_mev_bot ./sui_mev_bot
COPY keepers_evm ./keepers_evm
COPY evm_hidden_edges_bot ./evm_hidden_edges_bot
COPY univ4_fluid_bot ./univ4_fluid_bot
COPY oracle_rebase_bot ./oracle_rebase_bot
COPY pga_gas_optimizer ./pga_gas_optimizer
COPY sol_jito_bot ./sol_jito_bot
COPY stablecoin_depeg_bot ./stablecoin_depeg_bot
COPY hypercore_evm_arb ./hypercore_evm_arb
COPY meme_jito_bot ./meme_jito_bot
COPY --from=rust-builder /build/rust/apex-napi/index.mjs ./rust/apex-napi/index.mjs
COPY --from=rust-builder /build/rust/apex-napi/fleet_twins.mjs ./rust/apex-napi/fleet_twins.mjs
COPY --from=rust-builder /build/rust/apex-napi/apex_napi.linux-x64.node ./rust/apex-napi/apex_napi.linux-x64.node

# The code stays root-owned and read-only to the runtime user. COPY keeps the checkout's modes, so a checkout made under umask 077
# (0600 files, 0700 directories) would pass root-run gates and then fail with EACCES as `apex`: `a+rX` makes it readable, and
# traversable / executable where it already was.
RUN useradd --uid 1000 --create-home --shell /usr/sbin/nologin apex \
    && mkdir -p state/paper \
    && chown apex:apex state state/paper \
    && chmod -R a+rX /app /usr/local/bin/node

USER apex
# Build gates run as `apex`, the runtime user, in this very image: the 18 sealed launch files and the compiled bytecode verify (an armed
# keeper re-checks them at start), the native addon loads (no silent fallback to the JS twins), the supervisor finds all eleven entry
# points, none armed, and (Wave 59) the opt-in tokyo-v3 preset resolves its three v3 entry points in place of the sealed mev_bot, none armed.
RUN node mev_bot/verify_launch_lock.mjs --require-artifact \
    && node --input-type=module -e 'const m = await import("./rust/apex-napi/index.mjs"); if (m.nativeLoaded !== true) throw new Error(`apex_napi did not load: ${m.loadReason}`);' \
    && node deploy/fleet_supervisor.mjs --dry-run-plan --profile all | node -e 'const p = JSON.parse(require("fs").readFileSync(0, "utf8")); process.exit(p.summary.bots === 11 && p.summary.supervised === 11 && p.summary.live_armed_effective === 0 ? 0 : 1);' \
    && node deploy/fleet_supervisor.mjs --dry-run-plan --profile tokyo-v3 | node -e 'const p = JSON.parse(require("fs").readFileSync(0, "utf8")); const s = p.bots.filter((b) => b.plan === "SUPERVISE").map((b) => b.id); process.exit(p.summary.supervised === 11 && p.summary.live_armed_effective === 0 && ["mev_bot_v3", "mev_bot_felix_v3", "mev_bot_atom"].every((id) => s.includes(id)) && !s.includes("mev_bot") ? 0 : 1);'

CMD ["node", "deploy/fleet_supervisor.mjs", "--run"]

# Stage 5: Minimal non-root Python 3.13 + Node 22 production runtime (the default target)
FROM --platform=linux/amd64 python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    NODE_ENV=production \
    APEX_FLEET_LIVE_ARMED=0
WORKDIR /app

COPY --from=node-runtime /opt/node/bin/node /usr/local/bin/node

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

# Wave 59: the same umask-077 fix as the `fleet` stage. COPY keeps the checkout's modes, so a checkout made under umask 077 (0600
# files, 0700 directories) would build as root and then fail with EACCES as `apex` (the Control Center, mainnet_start, hl_tick, ...):
# `a+rX` makes the code readable, and traversable / executable where it already was; it stays root-owned and read-only to `apex`.
RUN useradd --create-home --uid 1000 apex \
    && mkdir -p data state logs reports \
    && chown -R apex:apex data state logs reports \
    && chmod -R a+rX /app /usr/local/bin/node

HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 \
    CMD python -c "import apex, sys; sys.exit(0)" && node -e "process.exit(0)"

USER apex
