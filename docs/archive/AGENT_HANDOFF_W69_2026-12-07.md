# APEX Agent Handoff: archived W68–W69 live-data section (verbatim, rotated 2026-12-08)

## W68–W69 Live Data & Deploy Pass - Live State (`2026-12-07`)

- **CI is running again:** the owner made the repo **public** on 2026-12-07, which cleared the Actions billing block. Every push now publishes, so never commit keys, `.env*` or `state/`. W68's merge queue (`#731`–`#770`) has landed. The verbatim W68 section is in [`docs/archive/AGENT_HANDOFF_W68_LIVE_2026-12-07.md`](archive/AGENT_HANDOFF_W68_LIVE_2026-12-07.md) (SHA-256 `4A07D80CA7A9333EF788FC6E680B7494F6E260713473CC3E35536464DDB0C785`).
- **W69 merged (`#771`–`#795`):** every Stage 1 bot reads real on-chain inputs. There are no fixture or invented feeds in the armed path, and everything still ships DISARMED.
  - Status truth: `#775`, `#787`.
  - Scan-price trust: `#774` (≥2-provider canonical head, per-chain native USD).
  - On-chain-verified target files:
    - depeg pools and PegKeeperV2: `#776`, with routes and allowlist in `#784`;
    - Morpho: `#792`;
    - Sui registry: `#790`, with an exact-ID reviewed-list secret scan, a pinned package allowlist and an armed-start lineage proof;
    - Sky: `#791`, with an armed-start ChainLog proof, plus chain-1-only bark/redo/take in `#795`.
  - Live feeds:
    - pump.fun candidate source: `#778`;
    - LaserStream relay and snapshot sidecars: `#779`, `#786`;
    - multi-hop planner chain inputs: `#788`.
  - Push triggers by default: `#769`.
  - The filled host template reaches every bot through `env_file`: `#793`.
- **Env-template parity:** `deploy/test/env_template_parity.test.mjs` (`#777`) fails on any bot env read that no template documents. A Lane A template PR may land first using the `PENDING` map (`#782`). Clean `PENDING` entries once the reader merges.
- **Measured latency (offline):**

  | Path | Time |
  |---|---|
  | push wake → cycle | p50 0.043 ms |
  | EVM sign | ~0.6 ms |
  | Solana tx build | 0.44–1.5 ms |
  | sizer | 0.36 ms |
  | Solana push relay → bot | p50 ~0.25 ms / p99 ~0.64 ms |
  | `held()` lock gate | ~0.3 ms |
  | Sui armed-start proof (one-off) | ~1 s |

- **In flight (verify live):**
  - `#796`: Lane A deploy docs, plus Sky doc after `#795`.
  - Open Lane B work:
    - Morpho ids moving onto reviewed-ID lists (dropping the global `KNOWN_PUBLIC_EVM_BYTES32` entries);
    - the meme shield evidence enricher;
    - the univ4/Fluid/OEV live opportunity feed.
- **Follow-ups (no PR yet):**
  - Oracle-lag evidence supplier.
  - Sol Jito liquidation input and encoder.
  - Rust N-API / PyO3 rebuild.
  - Head-trust redesign for the `#731` residuals: parked after two failed rounds; the shared bad assumption was a "safe evidence exemption".
  - `#755` signer nits:
    - NTP backstep clamp;
    - `signedAtMs`;
    - persist `charged` before late-landing settle.
  - `runScanOnce` should use `observedChainHead` (`#787`).
  - `isDirectRun` case-insensitive (univ4, sol).
  - Realized profit from `ProfitSwept`.
  - Remove the unused `everywhere` helper and wrong test selector constants (`#795` nits).
  - Two pending specs: `docs/pending/meme_bus_default.md` and `docs/pending/geyser_ingest.md`.
  - `mev_bot` `morpho.test.mjs:315` flake: sealed, so fixing it needs an owner OK. Rerun meanwhile.
- **Gate practice:** a `pull_request` gate tests a merge ref that goes stale when the base moves. Close and reopen the PR, wait until the merge ref's parent equals the base, cancel the stale runs, then close and reopen again. Merge with the full head SHA. A Lane B PR needs a green gate plus a cross-vendor review at that exact SHA.
- **Review practice:** Opus authors and Gemini reviews; a reviewer-written patch is reviewed by the other vendor. GPT reviews of Lane B signer code get cut off by its cyber filter. Everything ships DISARMED; arming, funds and deploys still need an explicit owner yes.
