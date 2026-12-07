# APEX Agent Handoff (Active Live Snapshot)

> **Full Archives (zero prior history deleted):**
> - **2026-11-12 to 2026-11-25 (Waves 1–34, 1,423 lines verbatim):** [`docs/archive/AGENT_HANDOFF_2026-11-12_to_25.md`](archive/AGENT_HANDOFF_2026-11-12_to_25.md) (SHA-256 `BD9AB8FC809DD93806A528B9D7E6032C01E5A02FE5DC7484D4E8D86D8B0AED5C`).
> - **2026-11-25 (Wave 35, Lane A split, audit PR stack):** [`docs/archive/AGENT_HANDOFF_2026-11-25.md`](archive/AGENT_HANDOFF_2026-11-25.md) (SHA-256 `AF9E8B4503128B3ECCDEE25F081B6B779AB39AE279373B329A02CC6EFFF82DA9`).
> - **2026-11-26 Morning (MEV v2/v2.1, carry book, stop-grid/gold-SAR/funding/cascade/HL-MM studies, HYPE spot leg):** [`docs/archive/AGENT_HANDOFF_2026-11-26_morning.md`](archive/AGENT_HANDOFF_2026-11-26_morning.md) (SHA-256 `2A00C7CFE9069D2F3DC9F66B7E71273B54C77DC7DC4C58E52E20E7E801963A06`).
> - **2026-11-26 to 2026-11-29 (Waves 1–16 and Wave 23-C):** [Archived entries](archive/AGENT_HANDOFF_ARCHIVE_2026-11-30.md).
> - **2026-11-30 (Waves 38-C, 39-C, 40-D):** [`docs/archive/AGENT_HANDOFF_WAVES38_39_2026-11-30.md`](archive/AGENT_HANDOFF_WAVES38_39_2026-11-30.md) (SHA-256 `C0B9B64225D2DCB9F639A561B0533A804F6F711B5731C3D9AF17D550005D2F41`).
> - **2026-11-25 to 2026-11-30 (Waves 33-A/E, 35-D, 40–41):** [`docs/archive/AGENT_HANDOFF_WAVES40_41_2026-12-01.md`](archive/AGENT_HANDOFF_WAVES40_41_2026-12-01.md) (SHA-256 `6C0C17F52CA178E86D1F269431DEF628DBBF6DB41A18227742F777E40668C7A5`).
> - **2026-11-29 to 2026-12-01 (Waves 17–32, W32-C, Waves 40–42 & 42-F):** [`docs/archive/AGENT_HANDOFF_WAVES17_42_2026-12-01.md`](archive/AGENT_HANDOFF_WAVES17_42_2026-12-01.md) (SHA-256 `D17CAE2C17D0E94B7E23DD118CE80A27399322A1F4DADB82EA6E00C5BB149FF0`).
> - **2026-12-01 (Waves 42–46 `#397`–`#416`, Wave 46-C `v22.3.0` & Wave 47 `v22.3.1`):** [`docs/archive/AGENT_HANDOFF_WAVES46_48_2026-12-02.md`](archive/AGENT_HANDOFF_WAVES46_48_2026-12-02.md) (SHA-256 `4797E95ADA57A25AF7100BDC0DCED6040487CE081C1261DC8609DC106F7F5BD9`).
> - **2026-12-02 to 2026-12-03 Pre-W59 (Waves 51–58 detail verbatim, 111 lines):** [`docs/archive/AGENT_HANDOFF_2026-12-03_PRE_W59.md`](archive/AGENT_HANDOFF_2026-12-03_PRE_W59.md) (SHA-256 `20C7A0541BB4F71BA4F332F3F9957DCF1281C4315EA334A1D2707871B3D0156D`).
> - **2026-12-03 to 2026-12-05 Pre-W62 (Wave 46–60 ledger, Wave 60 record, W59 PR-A3, W61 A10 / W62 A2, A17, A18, catalog notes):** [`docs/archive/AGENT_HANDOFF_2026-12-05_PRE_W62.md`](archive/AGENT_HANDOFF_2026-12-05_PRE_W62.md) (SHA-256 `C2DA3D0D74DE7BB507348E367303ED35D25D761E4A2580D5517A515A93552115`).
> - **2026-12-04 to 2026-12-06 (Waves 61–63 full detail, operator behaviour notes, Wave 62 owner backlog, W66–W67 initial notes):** [`docs/archive/AGENT_HANDOFF_WAVES61_63_2026-12-06.md`](archive/AGENT_HANDOFF_WAVES61_63_2026-12-06.md) (SHA-256 `9055B597FFC38B3FE67C00025CEA09CFAECA14ED1DE9910938DDE07490AA731D`).
> - **2026-12-06 (W68 Fable bot pass notes):** [`docs/archive/AGENT_HANDOFF_W68_2026-12-06.md`](archive/AGENT_HANDOFF_W68_2026-12-06.md) (SHA-256 `E5F9A2F18C3FCB8CEC463834DF444C504660213161C7E402A2A5F3BF9F719779`).
>
> Keep this file concise (`<= 16 KiB` and `<= 125` lines; enforced by `tests/test_w68_agent_context_budget.py`). Update current state in place and rotate completed wave diaries verbatim into `docs/archive/`.

## Current Safety, Governance & Runtime Posture (`2026-12-06`)

- **Readiness Doctor (Wave 62 A2):** [`docs/APEX_WAVE62_FULL_APP_STATUS.md`](APEX_WAVE62_FULL_APP_STATUS.md) supersedes the Wave 59 status doc. Run `python -B -X specialize=0 -m apex.full_app_readiness_doctor [--json] [--skip-audit]` for viewer-safe Stage 1–7 verification (read live check counts from doctor output).
- **Stage 1 MEV / Liquidation / Arb Fleet:** Sealed v2.5 `mev_bot/launch_lock.json` (`18/18` intact) + additive V3 / RedStone Atom contracts (`#486`, `#490`) and live signers (`#494`, `#496`, `#497`) ship **DISARMED** (`*_ARMED=0`, Compose/Systemd `APEX_FLEET_LIVE_ARMED=0`); Hard Line 5 Drift blocklist (`dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH`) and `meme_jito_bot` `M2` preserved; all 8 live-signing bot folders + supervisor enforced in Lane B.
- **Stage 2 Funded Mainnet:** Strictly **DISARMED** (`state/mainnet/ARMED` & `state/carry/ARMED` absent; `19/21` owner-signed OMS switches ON in `apex/live/oms_switches.py`; `arm_signed` and `flatten_keeps_stops` default ON since `#640`; `GLOBAL_HALT` honoured on mainnet & lift-HALT refused while active `#665`/`#670`).
- **Stage 3 7-Rail Fleet & Control Center:** Version & cache shell live in `apex/app/version.py` (never duplicate here). All 7 rails ship **MAINNET-ONLY & DISARMED**; **51-stage** refresh; `scripts/check_lane_guard.py` ↔ `.github/CODEOWNERS` **100% parity** (`tests/test_lane_guard.py`); `apex.security_audit` **7/7 PASS, 0 violations**; GitHub Ruleset `#28159516` active on `feat/agent-desk`.
- **Protected / Untouched:** `contracts/ApexAtomicFlashExecutor.sol`, `docs/HL_EDGE.md`, `apex/trials.py` (`REGISTRY_TRIALS = 320`), `tests/test_evidence_laneD.py`, `state/mainnet/ARMED`, `apex/live/oms_switches.py`, active launchers/runners, `Claude outputs/`.

## Locked 5-Pillar Architecture (One-Home Pointers)

1. **Multi-Strategy Execution Core:** HL directional/carry (`apex/live/`, `apex/carry_exec/`), house MM (`intafaced_mm_engine`), Stage 1 zero-cap MEV/OEV/arb (14 sleeves, Rust kernels), exact-`Decimal` fail-closed OMS.
2. **Intafaced Three-Plane Isolation:** Plane 1 = `INTAFACED/intafaced` (read-only); Plane 2 = Intafaced standard builder-fee address; Plane 3 = APEX unified proprietary engine (zero customer-order/fund access; static isolation ban `#650`).
3. **Control Center (`apex/app/version.py`):** Self-hosted, zero-CDN, CSP `'self'`, 3 editions (`PRIME`/`INTAFACED`/`TERMINAL`), 8 workspaces, SSE `/api/stream`, owner investor preview (`#620`/`#625`), Telegram kill-switch, `OWNER_ONLY 403` isolation.
4. **Licensable SaaS & White-Label (`tenant_entitlements.py`):** 14 modules across 4 tiers, verifiable SHA-256 Audit/DDQ/LP packs, SSE SDKs + OpenAPI 3.1.
5. **Quant Causality & Data Lake:** DuckDB lake (`data_catalog.py`), exact-`Decimal` no-mid-fill replay + `prefix_sha256` + `benchmark_certifier.py` (`#656` R-197 refusal of sub-registry `n_trials`) + `apex/holdout_guard.py`.

## Pinned History (Detail Archived)

- Wave 46-C `v22.3.0` → `v23.0.0` Capstone (`#445`) → `v23.1.0` / `apex-shell-v23-1` Capstone (`#463`). Waves 50–52 merged `#446`, `#447`, `#449`, `#451`, `#452`, `#456`, `#458`–`#460`, `#464` and Lane B `#434`, `#435`, `#438`, `#448`, `#450`, `#453`, `#454`, `#455`, `#457`, `#461`, `#462`. Waves 53–60 (`#465`–`#514`) live in `AGENT_HANDOFF_2026-12-05_PRE_W62.md`; Waves 61–63 (`#516`–`#625`, including operator wiring/behaviour notes for signers, journals, reduction proofs, cookies, and investor preview) live in `AGENT_HANDOFF_WAVES61_63_2026-12-06.md`.

## Recent Landed Waves (`2026-12-05` to `2026-12-06`)

- **W64–W67 Hardening & Nightly Repair:** Fast Gate expanded to live signers, kill switch, bot node suites & readiness doctor (`#637`); `security_audit` git-ls-files & pinned HTML sinks (`#630`, `#662`); `GLOBAL_HALT` end-to-end across mainnet/UI/phone (`#665`, `#669`, `#670`, `#680`); R-197 certifier fix (`#656`); R-043 behaviour-exercised DR drills (`#671`); nightly full-suite 150m `-n logical -rfE` + `conftest.py` Decimal reset (`#681`, `#683`); `hl_core_exec.py` `flatten_incomplete` (`#690`); deploy role accounts & close-only stale-arm guard (`#688`).
- **W67-MAX Extraction Upgrades (`#692`–`#712`, disarmed):** Multi-lender flashloan sizing, split-route exits, Morpho/Fluid/UniV4/Sui/Solana Jito/depeg/oracle-rebase/MEV v3 upgrades + confirmed-block competitor radar (`#711`).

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

## Open PRs & Owner Decisions (`2026-12-07`)

- **Known owner-held PRs (verify live via `gh pr list` / PR tools):** `#720` (PR template), `#725` (local Fast Gate mirror), `#548` (W62 B14 disarmed provider wiring), `#551` (W62 B17 recorder schedule), `#684` / `#687` / `#698` / `#701` (v2.5 MEV keeper reseal candidates).
- **Go-Live Blockers (Owner Action Required Before Arming):**
  1. **Sync main PC checkout & native wheel:** `git pull` root checkout before restarting any runner; run `python -m apex.rust_build` to refresh PyO3 wheel.
  2. **Stage 1 Zero-Cap Hosts & Reseal:** Provision Tokyo/EU-US role accounts (`deploy/systemd/README.md`) + `chmod 600` per-bot key envs (`docs/pending/W62_SIGNING_FOLLOWUPS.md`), fund gas floats, complete 24h dry-run soak, decide on `#684`/`#687`/`#698`/`#701` reseal, then arm explicitly per bot.
  3. **Stage 2 Funded Mainnet:** Set `forbidden_addresses` (Intafaced builder address first) in `state/mainnet/config.json`, run live DR drills + `--dry-run` + preflight, then explicitly create `state/mainnet/ARMED`.
  4. **Venue Counsel:** Confirm legal eligibility for Binance/Bybit/OKX, Polymarket (ID block), Kalshi, IC Markets CFDs, and PMK 50/2025.
- **Deferred Owner Backlog (Non-Blocking; Specs in `docs/pending/`):**
  - Approve or keep holding `#548` (wiring) and `#551` (recorder schedule); decide on 7-rail canary wiring & `ZenYoda3/intafaced-phantom` PRs.
  - Quant registry & holdout rulings: trial catch-up (`W62_TRIAL_REGISTRY_CATCHUP.md`), DSR effective-N family correlations (`#584`), holdout guard remaining 44 files (`W62_HOLDOUT_GUARD_REMAINING.md`), stalled forward books spot rule (`W62_FORWARD_BOOKS_FIX.md`), wide-window desk books (`W62_DESK_BOOKS_WIDE_WINDOW.md`).
  - Ops tuning: Lane B over-caution follow-ups (`W62_OPS_LANE_B_FOLLOWUPS.md`), O4 alert writer arming, `FANOUT_RECORD_STALE_S = 600`, Pyth Hermes key, optional `powercfg /h off`.
