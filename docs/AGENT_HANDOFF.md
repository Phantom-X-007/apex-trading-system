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

## W68 Fable Bot Pass - Live State (`2026-12-06`, orchestrator near Fable usage limit)

- **What ran:** one Claude Fable 5.2 (high) pass per Stage 1 bot + deploy kit; every PR gets a different-vendor review (Gemini/GPT) and merges only on APPROVE + green `Fast Gate` at the same SHA. All bots ship **DISARMED**. Do not start new Fable agents until the owner confirms quota; reviews run on Gemini.
- **Merged today:** `#726` HyperLend fast lane, `#727` Sui PTB compiler, `#732` mev_bot v3 planner ids + README, `#736` SOLJITO-4 test deflake, `#739` Sui balance-change guard on the real transport, `#742` **signer-level rollup L1 data fee** (`keepers_evm/evm_live_signer.mjs`: OP-Stack oracle upper bound, Arbitrum in-gas, unknown chains refuse).
- **Open, in fix round or re-review (do not merge on a green gate alone; check the review of that exact SHA):** `#728` keepers_evm multihop (round 4 review), `#729` Solana 3-hop, `#731` keepers_evm RPC (round 3 fix: per-scan chain check, block-hash pin), `#733` univ4_fluid hooks/floors, `#734` meme_jito flatten, `#735` sol_jito dSOL block, `#737` oracle_rebase, `#738` hidden_edges, `#740` deploy-kit gas-telemetry grace, `#741` depeg (round 3: mandatory token allowlist, structured steps only), `#743` signer late-revert fee accounting, plus a sui_mev_bot follow-up (stranded dry-run leases, flaky 140 ms benchmark at `sui_streaming_transport_signer.test.mjs:472`).
- **Design rule adopted across bots:** no bot charges the L1 fee itself. `#728`/`#733`/`#738` are scan-only on rollups when armed (chains 1, 999, 43114 stay live-capable). **Next step after they merge:** one follow-up per bot to unlock rollups via the `#742` signer and drop the duplicate fee read in `#737`/`#741`; `univ4_fluid_bot` must stop narrowing its session cap to `gasUnits x feeCapWei`.
- **CI noise (not code defects):** `Fast Gate` runs 19-25 min against a 25 min cap, so runs are often cancelled: `#730` (timeout 25 -> 50, Gemini-approved) is **HOLD: owner sign-off**. `test_wave58_deploy_hardening::test_null_gas_telemetry...` is a harness race fixed in `#740`. A cancelled duplicate run appears when a label is added after opening: `gh run rerun <id>`.
- **Owner decisions pending:** (1) merge `#730`; (2) mev_bot sealed fixes need a reseal: both keepers price gas on a big block's base fee (patch in the `#732` agent report), fold with `#684`/`#701`; `#698` is stale (seal must cover 32 files; v3 seal is not hash-pinned); (3) confirm dSOL falls under the Drift ban (`docs/APEX_COMPLETE_TRADE_PLAN.md` Hard Line 5 names Drift Protocol only); (4) depeg: Noble `USDN` / Noon `USN` are blocked by symbol, IRON/ESD/Aurora USN addresses unverified; (5) JSON-RPC-only Sui deployments do not trade.
- **Known gaps, no PR yet:** no bot folder runs standalone (each imports `keepers_evm/` and/or `deploy/` files; per-bot table in the `#740` agent report); all Stage 1 bots share one account and env file (R-013); cascade/backrun planners and the meme relay have no production candidate source; whale backruns stay shadow-only until the signer can submit `[targetRawTx, ourTx]` bundles.

## Open PRs & Owner Decisions (`2026-12-06`)

- **Known owner-held draft PRs (verify live via `gh pr list` / PR tools):** `#548` (W62 B14 disarmed provider wiring), `#551` (W62 B17 recorder schedule), `#684` / `#687` / `#698` / `#701` (v2.5 MEV keeper reseal candidates).
- **Go-Live Blockers (Owner Action Required Before Arming):**
  1. **Sync main PC checkout & native wheel:** `git pull` root checkout before restarting any runner; run `python -m apex.rust_build` to refresh PyO3 wheel.
  2. **Stage 1 Zero-Cap Hosts & Reseal:** Provision Tokyo/EU-US role accounts (`deploy/systemd/README.md`) + `chmod 600` per-bot key envs (`docs/pending/W62_SIGNING_FOLLOWUPS.md`), fund gas floats, complete 24h dry-run soak, decide on `#684`/`#687`/`#698`/`#701` reseal, then arm explicitly per bot.
  3. **Stage 2 Funded Mainnet:** Set `forbidden_addresses` (Intafaced builder address first) in `state/mainnet/config.json`, run live DR drills + `--dry-run` + preflight, then explicitly create `state/mainnet/ARMED`.
  4. **Venue Counsel:** Confirm legal eligibility for Binance/Bybit/OKX, Polymarket (ID block), Kalshi, IC Markets CFDs, and PMK 50/2025.
- **Deferred Owner Backlog (Non-Blocking; Specs in `docs/pending/`):**
  - Approve or keep holding `#548` (wiring) and `#551` (recorder schedule); decide on 7-rail canary wiring & `ZenYoda3/intafaced-phantom` PRs.
  - Quant registry & holdout rulings: trial catch-up (`W62_TRIAL_REGISTRY_CATCHUP.md`), DSR effective-N family correlations (`#584`), holdout guard remaining 44 files (`W62_HOLDOUT_GUARD_REMAINING.md`), stalled forward books spot rule (`W62_FORWARD_BOOKS_FIX.md`), wide-window desk books (`W62_DESK_BOOKS_WIDE_WINDOW.md`).
  - Ops tuning: Lane B over-caution follow-ups (`W62_OPS_LANE_B_FOLLOWUPS.md`), O4 alert writer arming, `FANOUT_RECORD_STALE_S = 600`, Pyth Hermes key, optional `powercfg /h off`.
