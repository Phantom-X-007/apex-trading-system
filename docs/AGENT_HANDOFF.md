# APEX Agent Handoff (Active)

> **Full Archives (zero prior history deleted):**
> - **2026-11-12 to 2026-11-25 (Waves 1–34, 1,423 lines verbatim):** [`docs/archive/AGENT_HANDOFF_2026-11-12_to_25.md`](archive/AGENT_HANDOFF_2026-11-12_to_25.md) (SHA-256 `BD9AB8FC809DD93806A528B9D7E6032C01E5A02FE5DC7484D4E8D86D8B0AED5C`).
> - **2026-11-25 (Wave 35, Lane A split, audit PR stack):** [`docs/archive/AGENT_HANDOFF_2026-11-25.md`](archive/AGENT_HANDOFF_2026-11-25.md) (SHA-256 `AF9E8B4503128B3ECCDEE25F081B6B779AB39AE279373B329A02CC6EFFF82DA9`).
> - **2026-11-26 Morning (MEV v2/v2.1, carry book, stop-grid/gold-SAR/funding/cascade/HL-MM studies, HYPE spot leg, 228 lines verbatim):** [`docs/archive/AGENT_HANDOFF_2026-11-26_morning.md`](archive/AGENT_HANDOFF_2026-11-26_morning.md) (SHA-256 `2A00C7CFE9069D2F3DC9F66B7E71273B54C77DC7DC4C58E52E20E7E801963A06`).
> Keep this file concise (~250 lines max); rotate older entries verbatim into `docs/archive/`.

## Current Safety, Governance & Runtime Posture (2026-11-26)

- **Mainnet:** Strictly **DISARMED** (`state/mainnet/ARMED` absent), `0/21` live OMS switches enabled (`apex/live/oms_switches.py`), zero live orders submitted.
- **GitHub Ruleset Active:** Ruleset `#28159516` (`https://github.com/Phantom-X-007/apex-trading-system/rules/28159516`) is enforced on `feat/agent-desk` — requires PR + green **`Fast Gate (Security, JS, Live & UI)`**, blocks force-push and branch deletion (`0` approvals so single-owner workflow is never deadlocked).
- **Sealed Launch Kit (`mev_bot/` v2.1):** Lock `15/15`, bytecode `776128b7…` verified, `87/87` tests; dry-run keeper processes (`mev_bot_run3` / `mev_bot_run5`) run detached on host — do not disturb.
- **Control Center v2 (`v21.4.0` / `apex-shell-v21-4`):** Live read-only HUD snapshots refreshed on disk (`state/ops_sentinel.json`, `state/telemetry_spine.json`, `state/catalog.duckdb` + `state/catalog_manifest.json` indexing `1,984` views / `28,025` files / `15,927.6 MiB`).
- **Protected / Untouched:** `docs/HL_EDGE.md`, `apex/trials.py` (`REGISTRY_TRIALS = 320`), `tests/test_evidence_laneD.py`, `state/mainnet/ARMED`, `apex/live/oms_switches.py`, `mev_bot/launch_lock.json`, `Claude outputs/`.

## Locked Architecture — APEX Multi-Execution Layer above Intafaced Hybrid DEX & Exchange

APEX is the proprietary **Market Making (MM) + Arbitrage (Arb) + Multi-Strategy Hedge Fund execution layer** sitting above the **Intafaced Hybrid DEX & Exchange**, Hyperliquid Core + HIP-3, CEX venues (Binance/OKX/Bybit), and HyperEVM MEV — with non-negotiable **Three-Plane Isolation**:
1. **Plane 1 (Intafaced Hybrid DEX & Exchange):** Owned by Nino's factory (`INTAFACED/intafaced` is read-only; proposals go only via `ZenYoda3/intafaced-phantom` `from-phantom/`).
2. **Plane 2 (Intafaced Builder-Fee Address):** Standard-mode HL address collecting builder/referral/copy fees — strictly disjoint from APEX's trading account.
3. **Plane 3 (APEX Proprietary Engine):** Unified-mode HL + multi-venue proprietary account running all house MM (`intafaced_mm_engine`, `hl_mm`), cross-venue funding/basis/HIP-3 arb (`carry_exec`, `telemetry_spine`, `arb_router`), HyperEVM MEV (`mev_bot`), and hedge-fund portfolio sleeves (`hl_core_exec`, `stack_exec`, `portfolio_router`) strictly against public order books with our own proprietary capital (zero customer-order access, zero customer funds — enforced programmatically in `apex/fund/portfolio_router.py`).

---

## 2026-11-26 (3-Model Tandem: Claude Opus 5.5 High + GPT 6.2 Sol High + Gemini 4 Neon xhigh): Waves 1–4 Engineering Sprint (`#159`–`#191` Merged)

All PRs were built in isolated git worktrees (`1 task = 1 worktree = 1 small PR`), strictly separated into Pure Lane A vs Pure Lane B (`lane-b`), verified with `check_lane_guard.py`, `apex.security_audit` (`7/7 PASS`), and green Linux **`Fast Gate`**. All investor/allocation docs were removed from the repo (`"ONLY BUILDING CODE"`).

| Wave | PRs (Merged) | Lane | Key Engineering Deliverables |
|---|---|---|---|
| **W1 Core Safety, NAV, Margin Defense & Catalog** | `#159`–`#166` | A / B | Pure-`Decimal` unified NAV (`apex/fund/nav.py`), safe replace-before-cancel `CCXTBroker.modify_sl`, 4-state `GREEN/AMBER/RED/BLACK` pre-liquidation margin defense (`apex/carry_exec/`), read-only `apex/ops_sentinel.py`, zero-copy DuckDB `apex/data_catalog.py`, `check_lane_guard.py` + `CODEOWNERS` coverage for `carry_exec/`/`rust/`/`singleton.py`/`core_bridge.py`, `EMERGENCY_RATE` lowered to `0.004` (`0.40%/h`). |
| **W2 Live OMS Fail-Closed, Rust Precision, Singleton Locks & CI** | `#168`–`#175`, `#177`, `#179`, `#181`–`#187` | B / A | Fixed critical `FLATTEN`-on-`NaN` equity bug in `apex/desk/execution.py` + `order_gate.py`/`risk_guardrails.py` fail-closed guards (`#169`); exact string-`Decimal` Rust `apex-core` & `core_bridge.py` (`#175`); fail-closed `NaN`/`Inf`/`bool`/`1e400` in `mainnet.account_read` (`#173`), `controls.py` (`#177`), and exact-`Decimal` mainnet sizing + signed transfer direction (`#185`); weekend funding `WARN` notes (`#182`); machine-wide cross-worktree shared singleton locks (`singleton.shared_root()` in `#181`, `restart_on_boot.py` & `quiet_alert.py` in `#186`, runner lock names in `#171`/`#179`/`#183`); `.bat` CRLF renormalize (`#172`); `test_e08_ratelimit_metering` (`#174`) & `test_quiet_alert` (`#187`) fixes; Lane B core suites wired into `Fast Gate` (`#168`, `#184`, `#189`). |
| **W3 Replay Causality, Multi-Venue Telemetry & HUD `v21.4.0`** | `#176`, `#178`, `#180`, `#188` | A | Causal `prefix_sha256` tick-to-fill replay & DSR/CSCV PBO harness (`apex/replay_harness.py`, `#176`); multi-venue funding spreads, HL `±0.50%/h` cap-pin detector, USDC/USDT basis neutralization & HIP-3 dislocation scanner (`apex/telemetry_spine.py`, `#178`); Control Center v2 **Ops Sentinel + Carry Margin Defense + Data Lake + Multi-Venue Funding/HIP-3 Spreads HUD** (`v21.4.0` / `apex-shell-v21-4`, `#180`, `#188`; Playwright desktop `1440x900` + mobile `390x844` `0px` overflow / `0` console errors). |
| **W4 Multi-Execution Portfolio & Arb Layer** | `#190`, `#191` | A | **`apex/fund/portfolio_router.py` (`#190`, GPT 6.2 Sol):** Pure-`Decimal` multi-sleeve budgets (`prop_mm`, `cross_venue_arb`, `hip3_arb`, `hedge_fund_core`, `mev_evm`), reduction-first deterministic internal crossing/netting with exact conservation, per-venue independent margin gates, and executable Three-Plane Isolation guard (`58` router tests). **`apex/arb_router.py` (`#191`, Opus 5.5 High):** Pure-`Decimal` causal `telemetry_spine`-to-paired-intent router for funding carry/cap-pins, USDC/USDT-neutralized basis arb (fail-closed when peg missing), and HIP-3 dislocations with `leg_conflict` guard and `prove_causality` lookahead proof (`74` router tests). |

### Live Read-Only Telemetry Observations (2026-11-26)
- `ops_sentinel` + `telemetry_spine` detected live HL `-50.00 bp/h` cap-pins (`ME`, `MOVE`) and active HIP-3 mark-vs-oracle dislocations (`xyz:SOXS` `-76.0 bp`, `xyz:SOXL` `+72.3 bp` on `$82.3M` OI, `xyz:KORU` `+68.0 bp`).
- Binance futures and Bybit public endpoints fail with `URLError` from this residential ISP (expected; never bypass); `telemetry_spine` cleanly isolates source errors into partial snapshots.
- Windows Python 3.13 intermittent access violation on `tests/test_live_reachability.py`: run with `-X specialize=0`, `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`, `--assert=plain`, and isolated `--basetemp`; Linux `Fast Gate` is authoritative.

## Open Owner Decisions & Approvals
1. **Draft PR `#167` (`laneb/schedule-cancel-deadmans-switch`, worktree `C:\Users\User\apex-wt\laneb-schedule-cancel`):** Held as **DO NOT MERGE** after Opus 5.5 High review found 6 blockers (unsigned `privatePostExchange`, unchecked HTTP 200 `$1M` volume error, IOC-only mainnet book). Recommend closing `#167` and building a clean, signed `scheduleCancel` dead-man's switch once resting MM quotes are promoted to live.
2. **Trial Registry (`apex/trials.py` & `docs/HL_EDGE.md`, protected):** Explicit owner approval required to merge pending research trial clusters (`docs/pending/`).
3. **Live Deployment Inputs (all remain DISARMED / OFF):** Mainnet pilot cap & arming; MEV v2.1 deploy addresses, private HyperEVM RPC & Tokyo VPS; RedStone Atom OEV onboarding; Binance/HL testnet credentials for 7-day `carry_exec` soak before Lane B promotion.
4. **Open Intafaced PR (separate repo):** `ZenYoda3/intafaced-phantom#39` (`from-phantom/2026-11-26-competitor-revenue-playbook.md`) awaits owner/Nino review.
