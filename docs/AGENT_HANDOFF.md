# APEX Agent Handoff (Active)

> **Full Archive (2026-11-12 to 2026-11-25, Waves 1–34, 1,423 lines verbatim):** [`docs/archive/AGENT_HANDOFF_2026-11-12_to_25.md`](archive/AGENT_HANDOFF_2026-11-12_to_25.md) (SHA-256 `BD9AB8FC809DD93806A528B9D7E6032C01E5A02FE5DC7484D4E8D86D8B0AED5C` — zero prior history deleted).
> Keep this file concise (~250 lines max); rotate older entries verbatim into `docs/archive/`.
> **2026-11-25 entries (Wave 35, the Lane A backlog split, the audit PR stack):** rotated verbatim to [`docs/archive/AGENT_HANDOFF_2026-11-25.md`](archive/AGENT_HANDOFF_2026-11-25.md) on 2026-11-26 (SHA-256 of the moved text `AF9E8B4503128B3ECCDEE25F081B6B779AB39AE279373B329A02CC6EFFF82DA9`).

## Current Safety & Runtime Posture (2026-11-25)

- **Mainnet:** Strictly **DISARMED** (`state/mainnet/ARMED` absent), `0/21` live OMS switches enabled (`apex/live/oms_switches.py`), zero live orders submitted.
- **Sealed Launch Kit (`mev_bot/`):** `ApexAtomicFlashExecutor.sol` compiled (`13,481` bytes), `mev_bot/launch_lock.json` **10/10 + bytecode VERIFIED**, frozen zero-git Tokyo release bundle at `state/releases/apex-mev-launch-v1.tar.gz`, `.github/CODEOWNERS` locked to `@Phantom-X-007`.
- **Hyperliquid Testnet:** Retired from dashboard UI and flattened (`state/hl_core_exec/stack_omni/testnet/FLATTEN`) per owner authorization; code integration preserved for optional sandbox checks.
- **Local Processes:** APEX Control Center UI (`http://127.0.0.1:8765/v2/`) and `scripts/run_master_all_stacks.py --loop --interval-min 15` (`PAPER_SHADOW_ONLY`, `live_order_capable = False`).
- **Untouched / Protected:** `docs/HL_EDGE.md`, `apex/trials.py` (`REGISTRY_TRIALS = 320`), `tests/test_evidence_laneD.py`, `state/mainnet/ARMED`, `apex/live/oms_switches.py`, `Claude outputs/`.

---

## Recent Waves (31–34 Summary)

- **Wave 31 — Disk Hygiene & `$15k/mo` Institutional Client Licensing Suite:** Added `scripts/safe_workspace_hygiene.py` (`295.4 MB` freed reversibly into `state/cold_archive/`; `2.34 GB` more flagged for owner approval) and 5-tab boardroom Client Suite (`#/treasury/licensing`: ROI calculator, 7-crisis simulator, white-label studio, audit/data room, 2/20 modeler; strictly isolated from internal prop/MEV keys for `viewer`).
- **Wave 32 — Testnet UI Retirement & Flatten (Owner-Authorized):** Flattened Testnet positions and simplified `#money` switcher to `Live | Paper` (owner defaults to `live`, `Launch live` tracks `Real Mainnet Account`).
- **Wave 33 — APEX Ember War Room Tactical Command Bunker & Full-App Polish:** Mapped `"apex-ember"` in `war_room_viz.js` (preserving 4-key `THEME_PRESETS` export) and `admin_console.js`; upgraded `#/risk/warroom` to a 3-tab DEFCON Tactical Command Bunker (`Tactical Radar & Attribution`, `AI Safety Council`, `10-Gate Launch Control` with filter pills); polished disconnected Live Account CTA, `Risk › Limits` War Room banner, `Capital › Venues` collapsible legacy tables, and `Strategies › Pipeline` copy.
- **Wave 34 — Bespoke APEX Ember Wallpapers & Liquid Obsidian Glass Cards:** Added 4 self-hosted PNG artworks in `apex/app/static/bg/` (`apex-ember-trading.png`, `apex-ember-research.png`, `apex-ember-system.png`, `apex-ember-mobile.png`), wired via `--bg-img` in `app.css` (keeping `wow_skin.css` free of `url(...)`), and upgraded cards/rail/tabbar to frosted liquid-obsidian glass (`backdrop-filter: blur(20px) saturate(185%)` desktop / `blur(16px)` mobile, reduced-transparency fallback intact).

---

## 2026-11-26 (Claude Opus 5.5, owner-delegated lead): owner said "yes do it all": MEV v2 merged, checkout updated, measured MEV panel

- **Merged (Fast Gate green on each):**
  - #132: MEV kit v2. It replaces sealed v1, on the owner's yes.
  - #136: `install_all_tasks.ps1` adds the read-only edge-scanner task. There is no second `run_master_all_stacks` scheduler, since keepalive owns it.
  - #137: the `stack_omni` Grand Main overlay now reads `hl_only_snapshot.target_weights`, the producer's key, falling back to `latest_target_weights`. **Weights don't change today:** the real snapshot's 4 sleeves name no PAXG/BTC/ETH/SOL token; only the note became truthful.
- **#138 (Lane A, merged):** the launch hub's hard-coded 12-month chart (`CURVE_DATA`/`stageMeta`: 1,070%/yr, $147k) is replaced by **measured MEV capture**.
  - The data comes from `scripts/mev_measured_capture.py`, which reads keeper dry runs into `state/paper/mev_measured/sessions.json`.
  - `apex2_data._load_measured_mev` gives no yearly figure under 24 h of coverage; after that it is $/day × 365 × 0.5.
  - The dead `projected_stages` constants are removed. UI 21.2.0.
- **Shared checkout fast-forwarded** to `origin/feat/agent-desk` (`e1a06695` plus later merges).
  - Every prior uncommitted file was first verified present in git history, then copied to `C:\Users\User\apex-checkout-backup\2026-11-26\`. That folder holds the files, `git_diff_HEAD.patch` and the v1 `mev_bot/` and `contracts/` dirs.
  - Left untouched: `Claude outputs/`, the allocation-agreement docs, and `tests/test_wave27_ws_mev_deploy_kit.py`. The last is Gemini-era, untracked and not in CI; it is **stale against v2** (expects `executeMorphoArb` and the old chart). Delete it with the owner's OK.
- **Kit in the shared checkout:** `npm ci`, the pinned compile, lock 14/14 + bytecode `776128b7…` verified, 56/56 tests pass. The v2 bundle is exported at `state/releases/apex-mev-launch-v2.tar.gz` (SHA `29a730b5…`); v1 is kept.
- **Measured MEV so far** (2 sessions, 0.87 h, public RPC):
  - **$0 would-capture; 0 opportunities priced profitable** by the contract simulation.
  - Run 2: 3 scans where the WHYPE/USDT0 5 bp vs 30 bp mid-gap beat fees by up to +32.9 bp; no size simulated profitable.
  - The public RPC failed 81% of run 2's scans (p50 9.3 s, p90 42 s).
- **Run 3 (running, detached):** 24 h keeper v2 dry run, `state/paper/mev_bot_run3/driver.mjs` (PID in `PID.txt`), started 2026-11-26 00:26 UTC. It uses 11 pools over 3 public RPCs (official, hyperlend, hypurrscan).
  - drpc's free plan rejects batches over 3. The official RPC drops items inside batches; the driver fails those over, and init retries until all pools pass.
  - It refreshes the ledger every 30 min; this needs #138 merged for `scripts/mev_measured_capture.py`.
- **Verification on this PC:**
  - Fast Gate files pass in batches: 21 + 136 + 100 + 42 + 72.
  - Python 3.13 segfaulted twice in long single pytest processes, at different tests; each passes alone and CI is green. Use batches and `--basetemp`.
  - Security audit 7/7.
- **Still the owner's:**
  - the mainnet cap number (evidence: $30k supported, ≤ $100k defensible, the day stop fails above ~$153k; `config.json` cap_usd = 30000);
  - cold owner + treasury addresses; a hot deployer with $50–100 HYPE activated on HyperCore; a **private** HyperEVM RPC; a Tokyo VPS;
  - GitHub rulesets (the required check is exactly `Fast Gate (Security, JS, Live & UI)`).
  - Not done, by choice: lazy-loading `throne_lab` in `chassis_lab`. `ENTRIES`/`SEEN_2026` read `tl.NAMES` at import on a chain `meta_alloc` loads; it's a refactor with no tested benefit.
  - MEV diagnostics gap: the keeper doesn't log a rejected candidate's `tried` sizes. That's a sealed file, so it needs owner consent.

---

## 2026-11-26 (Claude, sub-agent): stop-grid EA study (thenovaquant USTEC clip), Lane A research PR

- **Scope:** reverse-engineered the owner's 56 s MT5 clip and built a pure tick-level simulator plus a study across HL core, HL HIP-3 XYZ100/SP500, Binance UM and a CFD model. Research/paper only; zero Lane B files.
- **Files:**
  - `apex/strategies/stopgrid{,_data,_study,_report}.py`
  - `scripts/stopgrid_run.py`, `scripts/stopgrid_fetch_binance.py`, `scripts/record_hip3_tape.py`
  - `tests/test_stopgrid_{sim,causality,data}.py`
  - `docs/research/stopgrid/{SPEC,REPORT,RESULTS}.md`, `docs/pending/stopgrid_trial.md`
- **Verdict: no edge, no sleeve.**
  - The clip's EA loses on every stream; on HL it loses before fees too.
  - 314 of 7,938 tick runs were net-positive, and walk-forward lost out of sample everywhere.
  - Bar and 1-second fallbacks overstate breakout pyramids. Documented with a same-window calibration.
- **Data:** under the git-ignored `data/stopgrid/` and `reports/stopgrid/`.
  - Binance aggTrades: 52 day-files, about 0.6 GB.
  - HL tape extract: from the main checkout's `data/hl/tape`.
- **Commands and results:**
  - `pytest tests/test_stopgrid_*.py` 40 passed; `test_live_reachability` 12 passed; `test_lane_guard` 9 passed; `test_trial_count_lockstep` 3 passed (run file by file; one combined run hit the known Windows access violation).
  - `check_lane_guard --files …` PASS_LANE_A.
  - `security_audit` 7/7.
- **Open for the main agent:**
  - Merge the `docs/pending/stopgrid_trial.md` cluster (+1 → 321).
  - Optionally run the frozen zero-capital XYZ100 forward replay at day 28/56.
  - `scripts/record_hip3_tape.py` was not run or scheduled. The WebSocket recorder already captures XYZ100/SP500.

---

## 2026-11-26 (Claude Opus 5.5, lead): extraction research, kit v2.1, carry book, two video EAs, MT5 guard

**Merged (each with a green Fast Gate):**

| PR | What |
|---|---|
| #141, #143 | Research `docs/research/mev/` A–G plus its index; a `docs/pending` note on the USDC/USDT basis rule |
| #142 | Paper carry forward book (`apex/fund/carry_forward_book.py`) |
| #144 (lane-b) | keepalive ticks the carry book with `--if-due` |
| #145, #146 (lane-b) | **MEV kit v2.1** |
| #147 | Stop-grid video EA study |
| #148 | Gold SAR video EA study |
| #149 | MT5 guard |

**Kit v2.1:**
- 13 verified pools: native USDC, the USDC/USDT0 bridges, kHYPE, and Ramses/KittenSwap through fail-closed lookups.
- The owner's priority-bid rule: up to 30% of net, $250 per tx, a daily cap, and reverts charged.
- `morpho_scanner.mjs`, sealed.
- Lock 15/15; bytecode `776128b7…` unchanged; 87/87 tests.

**Measured findings (research A–G):**
- **HyperEVM arbitrage:** the whole market is about $0.8k/day net across 70 bots, and the top 3 take 79%.
- **Morpho liquidations:**
  - nothing liquidatable now; −20% HYPE opens $185k of bonus;
  - the 80–90% liquidators are RedStone Atom OEV executors, and joining means contacting RedStone (owner's call).
- **Dead:**
  - CEX-DEX against HyperCore: $3/day at best;
  - HL vs Binance dislocations: it's the USDC/USDT basis.
- **Neutral carry:**
  - HL HYPE carry: ~11%/yr;
  - Binance spot vs HL perp: 8–10%;
  - leveraged LST carry: 11–14%, ~$1M capacity.

**Video EAs:**
- **Stop grid:** no edge anywhere (HL majors −45 to −79%).
- **Gold SAR:** no cell passes.
  - Its apparent edge is the MT5 tester filling stops at the trigger tick: +$280k at 0 ms, −$73k at 50 ms.
  - Before believing any tick-scale MT5 result, rerun it at a 10–50 ms fill delay.

**#149:**
- The `apex/cli.py` mt5 path could open orders on any logged-in account; `MT5Broker.market_order` now refuses unless the account is a demo.
- The check is fail-closed, re-runs on every order, and only `APEX_MT5_ALLOW_LIVE=1` unlocks it.
- Close and SL are never blocked.

**Running (PC):**
- Dry run 3 (v2 kit, 24 h): `state/paper/mev_bot_run3/driver.mjs`.
- Dry run 5 (sealed v2.1 with the Morpho scanner, 24 h, from 03:38 UTC): `state/paper/mev_bot_run5/driver.mjs`.
- Both feed `state/paper/mev_measured/sessions.json` (5 sessions, $0 would-capture so far).
- Carry book: hourly through keepalive.

**Open for the owner:**
1. Trial registration (+2: stop grid and gold SAR, 320 → 322) touches the protected `apex/trials.py` and `docs/HL_EDGE.md`, so it needs an explicit yes.
2. Kit deploy inputs:
   - cold owner and treasury;
   - a hot wallet funded with HYPE;
   - a private RPC;
   - a Tokyo VPS;
   - raise `APEX_MAX_DAILY_GAS_HYPE` (0.5 binds before the bid cap; suggested 5);
   - `setWhitelistedBatch` for the new pools.
3. RedStone Atom onboarding (contacting a third party).
4. The mainnet pilot cap and arming. The `hl_core` 12-week verdict is about 2027-01-28.

## 2026-11-26 (Claude, research sub-agent): funding-settlement and liquidation-cascade inefficiency studies (Lane A)

**Branch:** `research/inefficiency-funding-cascades`, base `feat/agent-desk`. Lane A only.
- Both registrations (`docs/pending/inefficiency_{funding_mechanics,liquidation_cascades}.md`) were committed before any run, in `dc89bb4a`.
- Reports: `docs/research/inefficiency/{FUNDING,CASCADES}.md`.

**Study 1 (funding):** no sleeve.
- Settlements are predictable on both venues, which makes the forecast public, not an edge.
- The Binance basis compresses 0.3–3 bp into settlement (replicated). That is below one round trip.
- The settlement capture made 0 holdout captures.
- Cap events: 3 in the holdout, and there is no predictable spread after them.

**Study 2 (cascades):** no sleeve.
- HL cascades continue over 10–60 s (holdout t 2.7–3.9).
- Resting limits into cascades lose: Binance −48.5 bp per fill, HL 0 fills.
- The liquidation map (`scripts/hl_liq_map.py`) is built, but its forward window was 0.5 h, so it is undecided.

**Data and state (main checkout, gitignored):**
- `data/inefficiency/` (about 3 GB: Binance archives, HL funding and candles, the tape split per coin and day).
- `state/liq_map/*.json.gz` (hourly snapshots; no addresses).
- `reports/inefficiency/*.json`.
- Both holdout openings are recorded in `reports/inefficiency_holdouts_opened.txt` and `holdout_openings.jsonl`.

**Verified:**
- `tests/test_inefficiency_studies.py`: 22 passed.
- `test_live_reachability` and `test_lane_guard`: 21 passed.
- `security_audit`: 7/7 PASS.
- `check_lane_guard`: PASS_LANE_A.

**Open (owner and main agent):**
- Merge the two pending clusters into `HL_EDGE` (+29 and +36 judged variants). This is protected, so the main agent does it.
- Optionally run the map loop on an always-on host for 14 days or more, then run `evaluate`.

## 2026-11-26 (Claude, sub-agent): HL market-making engine with a Binance lead (`hl_mm_engine`, Lane A)

**Branch and code.**
- Branch `t3/hl-market-making-engine`, base `feat/agent-desk`.
- Registration `docs/pending/hl_mm_engine.md`, committed in `40c481c6` before any result.
- Code: `apex/strategies/hl_mm/` (policy, risk, queue-aware sim, lead, data, study, paper) and `scripts/run_hl_mm_paper.py`.
- Report: `docs/research/mm/REPORT.md`.

**Result: FAIL on all 4 families (development); holdout NOT opened.**
- Growth-mode HIP-3: −0.72 bp a fill, break-even maker −0.42 bp.
- Majors: −2.34 bp, break-even −0.84 bp.
- The Binance lead is real (200–250 ms; paired t ≈ 4 on HIP-3) but does not cover adverse selection at any published tier.

**Verified.**
- `tests/test_hl_mm.py`: 34 passed.
- live_reachability + lane_guard + venue_tape + production_rescore: 44 passed.
- `security_audit`: 7/7.
- `check_lane_guard`: PASS_LANE_A.

**Data (gitignored, main checkout).** `data/hl_mm/` (Binance aggTrades and HL caches) and `reports/hl_mm/`.

**Open.**
- The main agent merges the cluster (+1).
- Run the paper shadow on the Tokyo server only as a measurement (REPORT §7).

## 2026-11-26 (Claude): Binance spot / HL perp pair executor, testnet only (Lane A, branch `t3/binance-hl-pair-executor`)

- **Built:** `apex/carry_exec/` (pure engine, Binance spot REST client + WS user stream, HL leg on `desk/execution.send_batch`, executor with journal/replay/reconcile/HALT/FLATTEN/REBASELINE, deterministic two-venue sim), `scripts/run_bn_hl_pair.py`, design note `docs/design/bn_hl_pair_executor.md`.
- **Gate:** `apex/carry_exec/gate.py` `LIVE_ORDER_CAPABLE = False`. No production host is reachable. Promotion is the owner's Lane B step (design note, section 9). No order was placed and no key was read.
- **Verified:** `tests/test_carry_exec_{engine,binance,sim,hl}.py` (122 passed); `security_audit` 7/7 PASS; `check_lane_guard` PASS_LANE_A; fast-gate files 342 passed; local 300-seed x 60-pass sweep: 0 failures after fixing 3 bugs the tests found (dust-residual I1 bound, pass cap splitting a clip, FLATTEN leaving a short beside dust spot).
- **Pre-existing, not from this change:** `tests/test_singleton.py::test_every_lock_name_a_loop_asks_for_is_one_the_module_knows` fails on base `58a02c82` (keepalive.ps1 has 9 `(Running "` lines vs 7 names).
- **Owner:**
  - Binance spot testnet keys, a dedicated HL testnet account (`APEX_PAIR_HL_TESTNET_*`), and a 7-day testnet run.
  - Then the Lane B promotion PR.


---

## 2026-11-26 (Claude, Lane B sub-agent): mainnet HYPE spot leg, off by default

**Branch:** `t3/mainnet-hype-spot-hedge`, base `feat/agent-desk`. Lane B only. Not merged, nothing armed, `state/mainnet/*` untouched.
- Design note: `docs/design/mainnet_spot_leg.md`. Unified account; spot HYPE is not collateral there, so buys are sized from spot USDC to at most 50 % margin use after the short.
- Code: `mainnet.MainnetSpot` through `hl_core_exec.cycle`'s hedge order; HYPE net-of-spot coin cap (cycle and gate); hedge short first (`Executioner`); naked-short backstop in `MainnetVenue.submit`; `stack_exec.hedge_due`; `NoSpot` hardened.
- Switch: the owner adds `MAINNET_SPOT_HEDGE = True` to `apex/live/oms_switches.py` (read with `getattr`, absent means off) and sets `hedge_share` by hand in `state/mainnet/config.json`.

**Verified (Windows, `-X specialize=0`, `--basetemp`, ten batches on the commit):** `tests/test_mainnet_spot_leg.py` 40 passed. Existing mainnet, OMS, testnet, stack and Fast Gate suites (51 files): 968 passed, 8 xfailed (pre-existing markers in `test_oms_review.py`). `security_audit` 7/7 PASS. `check_lane_guard` PASS_LANE_B.

**Open:** owner review and merge; the switch and the share; equity readers outside the loop (ledger_recon, app) still read spot USDC only.
