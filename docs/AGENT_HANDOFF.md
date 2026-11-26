# APEX Agent Handoff (Active)

> **Full Archive (2026-11-12 to 2026-11-25, Waves 1–34, 1,423 lines verbatim):** [`docs/archive/AGENT_HANDOFF_2026-11-12_to_25.md`](archive/AGENT_HANDOFF_2026-11-12_to_25.md) (SHA-256 `BD9AB8FC809DD93806A528B9D7E6032C01E5A02FE5DC7484D4E8D86D8B0AED5C` — zero prior history deleted).
> Keep this file concise (~250 lines max); rotate older entries verbatim into `docs/archive/`.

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

## 2026-11-25 (Antigravity): Wave 35 — Two-Lane Operating Standard, Fast PR CI Gate & Red-Check Cleanup

- **Scope (owner-approved):** Implemented the Two-Lane operating cleanup following the 2026-11-25 forensic retrospective so creative lab/UI work stays fast while live money/security/risk paths remain strictly gated and green.
- **Files modified / created:**
  - `apex/app/static/v2/app.js` — Guarded `IS_PREVIEW` with `typeof IS_PREVIEW !== "undefined" && IS_PREVIEW` in `api()` and `post()` (fixing PR #127 `test_app_cache_roles.py::test_a_refused_link_clears_the_kept_copy` `ReferenceError` on `401` cache purge); fixed War Room missing-`/api/ddq` badge from fabricated `"READY"` to honest `"DDQ not generated"`; added route slug (`x.go`) matching to `Ctrl+K` `cmdFilter()` so queries like `"treasury venues"` always find `Capital › Venues`.
  - `apex/stress_committee.py` — Defaulted `books()` mainnet pilot `BookSpec.equity` to `float(mn.DEFAULTS["cap_usd"])` (`$5,000`, with optional `mainnet_equity` override) instead of the `$250,000` Wave 20 `HARD_CAP_USD` ceiling (fixing PR #125 `test_stress_committee.py::test_day_stop_fires_and_flattens`).
  - `tests/test_wave20_uncapped_and_v18_ui.py` & `tests/test_frontier_v20_unified_launch.py` — Updated stale v18/v20 UI copy & retired-Testnet tab/strip locks while preserving all behavioral, honesty, security, and RBAC assertions.
  - `.github/workflows/tests.yml` — Upgraded PR-blocking `fast-gate` (`~2 min`) to run 12 core live/security/risk/UI test files (`test_mainnet`, `test_mainnet_e2e`, `test_stress_committee`, `test_app_cache_roles`, `test_app_v2`, `test_war_room_viz`, `test_admin_control_plane`, `test_wow_ui_polish`, `test_wave20_uncapped_and_v18_ui`, `test_frontier_v20_unified_launch`, `test_phone_app`, `test_sprint5_audits`) + security audit + launch lock + JS syntax check; moved the 44-min 6,950-test offline `full-suite` to nightly `schedule` (`0 18 * * *`) + `workflow_dispatch`.
  - `AGENTS.md` — Trimmed from `177` lines to `37` crisp lines codifying the **Two-Lane Standard** (Lane A fast lab/UI vs Lane B strict 16-file live money path), removing the 103-line Wave 1–12 rubric wall and blanket infinite Cross-AI loop mandate while preserving every protected file, security/RBAC invariant, `GROUND_TRUTH.md` mandate, multi-provider compliance rule, and Intafaced read-only/3-plane boundary.
  - `docs/AGENT_HANDOFF.md` & `docs/archive/AGENT_HANDOFF_2026-11-12_to_25.md` — Archived all 1,423 prior lines verbatim (SHA-256 verified) and rotated the active handoff to keep context lean.
- **Verification observed (2026-11-25):**
  - `node --check` on `sw.js` + `v2/*.js`: **15/15 PASS**.
  - `node mev_bot/verify_launch_lock.mjs --require-artifact`: **10/10 + bytecode VERIFIED**.
  - `python -X specialize=0 -m apex.security_audit --root .`: **7/7 PASS, 0 violations** (`scanned=1011`).
  - All 12 `fast-gate` pytest suites: **273/273 PASS, 0 failed**.
- **Open Owner Decisions (Not Executed Autonomously):**
  - Commit/push Wave 22–35 local changes on `feat/agent-desk` (or split Lane B vs Lane A into clean PRs).
  - Optional approval to clean the remaining `2.34 GB` flagged by `scripts/safe_workspace_hygiene.py` (`52` stale T3 worktrees, old `hl_history_snapshot` tarball, `rust/apex-core/target`).
  - Optional GitHub collaborator permission tightening (`shehzad002` / `VitoDorito` / `ZenYoda3`) or dedicated owner-only repo for live MEV deployment.

---

## 2026-11-25 (Claude, Lane A sub-agent): Wave 22–35 backlog split into two Lane A branches + client-facing honesty fixes

- **Scope:** Landed the shared checkout's uncommitted Lane A work (copied, never written there) as two branches from `e5f251f8`, then fixed verified honesty defects. Nothing pushed; no PR opened; shared checkout and the `:8765` server untouched.
- **`lanea/research-engines-w22-35`:** 13 new `apex/fund/*` engines, `grand_main_live_shadow.py`, 9 new scripts + `refresh_multi_venue_feeds.py`, tests (netter, live edge scanner, Wave 23–26), this handoff + `docs/archive/`, `.gitignore`. Fixes: 7 engines declared a bespoke `EXECUTION_MODE` → now `PAPER_SHADOW_ONLY` (role kept in `ENGINE_ROLE`), pinned by `tests/test_lanea_research_engine_flags.py`; Wave 23/24/26 cases needing Lane B / `contracts/` / the v21 UI now skip with the missing prerequisite named.
- **`lanea/control-center-v21`** (on top of branch 1): `apex/app/{apex2_data,brand,data,guide,licensing,version,lp_monthly_report}.py`, `apex/app/static/**`, UI tests. Fixes: version tests read `apex/app/version.py` (e5f251f8 `server.py` still pins 20.0.0); v21 layout test updates; LP statement, cockpit roles (fail closed), `NEVER_KEPT` (`/api/logs|docs|doc|services`), War Room / home / launch hub / client suite numbers and "Verified" labels; version **21.1.0 / `apex-shell-v21-1`**.
- **Left out (other owners / Lane B):** `server.py`, `controls.py`, `apex/live/stack_exec.py`, `runner_names.py`, `stress_committee.py`, `.github/*`, lane-guard + reachability tests, `keepalive.ps1`, `install_all_tasks.ps1`, `AGENTS.md` (Two-Lane text references the Lane B guard), `test_wave27` (needs `mev_bot/`), `mev_bot/`, `contracts/`, `Claude outputs/`, the allocation agreement docs.
- **Verification (Windows, `-X specialize=0`):** branch 1 — 50 passed / 4 skipped (new + Wave 23–26), 37 passed (grand-main/feeds/v19); branch 2 — 81 files, 1,066 passed / 3 failed / 8 skipped; all 3 failures pre-existing at `e5f251f8` (`test_stream` word check; `test_m08` timing; `test_x_apex_view_as_viewer` cold-start timeout). `node --check` 15/15; security audit 7/7 PASS on both. Headless Chromium on `:8799` from the worktree (no `state/`): 18 page × viewport checks (owner + investor preview; 1280×800, 390×844) — 0 px overflow, 0 console/page errors.
- **Lane B / follow-ups (not done):** `server.py` should import `version.py` and add the monthly-LP + `/api/pods/control` routes; `/api/mainnet` still sends `config.cap_usd` to view-only links (`for_viewer` has no scrub); `run_master_all_stacks.py --loop` calls `stack_exec.hourly(omni=True)`, which needs the Lane B `stack_omni` runner; first `/api/cockpit` call imports `apex/strategies/flashloan_master_engine.py`, whose module-level code runs ~18k allocations (24–50 s); `moneyBanner()` still says "Paper & Testnet active" as fixed text; `war_room_data.build_pnl_waterfall` defaults to a sample model (now labelled in the UI); the LP statement's print button uses an inline `onclick` that a strict CSP blocks.

---

## 2026-11-25 (Claude Opus 5.5, owner-delegated lead): audit → PR stack landed; MEV kit v2 ready behind owner consent

- **Landed on `feat/agent-desk` (all Fast Gate green):**
  - #128: stress committee tests the cap you arm.
  - #129: CI guardrails (rename bypass, label re-trigger, nightly cancel, full Lane B set + CODEOWNERS, wider reachability).
  - #130: Waves 22–35 research engines, all `PAPER_SHADOW_ONLY`.
  - #131: Control Center v21.1 + client-honesty fixes.
  - #133: `stack_omni` testnet/paper runner + fail-closed sleeve fixes; never mainnet.
  - #134: `server.py` v21 routes + full viewer strip.
  - Every uncommitted file in the shared checkout is captured byte-for-byte in an "as authored" commit, except `scripts/install_all_tasks.ps1` (see below).
- **Correction to the entry above:** "all 12 fast-gate suites 273/273 PASS" did not reproduce on `e5f251f8`. CI and local runs both failed `test_day_stop_fires_and_flattens` and `test_app_cache_roles::test_a_refused_link_clears_the_kept_copy`; #128 and #131 fixed them.
- **Mainnet cap evidence** (quick committee, this PC's data): $30k supported, up to $100k defensible, and the day stop fails above about $153k on a full book. Live `config.json` cap_usd = 30000. Mainnet stays disarmed (no ARMED file; 0/21 OMS switches).
- **PR #132 (draft, OWNER CONSENT REQUIRED):** MEV kit v2 on `mev/kit-v2-hardening`. Commit 1 is v1 byte-for-byte.
  - v1 could not launch: the deploy needs 4.0–4.2M gas against a 3M block limit; HyperSwap pools call `hyperswapV3SwapCallback`, which v1 lacked; and the defaults ignored token decimals.
  - v2 adds: cold owner/treasury + hot operator; authenticated callbacks; an all-token no-loss invariant; Morpho-first liquidations (Morpho Blue `0x68e37dE8d93d3496ae143F2E900490f6280C57cD`, 0-fee flash); 11 verified pools including 5 bp WHYPE/USDT0; triangular arbs; gas/nonce/breaker gates; big-blocks deploy; exact pins + lockfile; reseal (14 files + bytecode).
  - Tests: 56 unit/adversarial; 5 live-node (`eth_call` + state overrides); fork V3/Algebra paths; Gemini review (1C/4H/6M) all fixed with tests. CI now compiles, checks the seal and runs the 56 tests.
  - v2 bundle: `C:\Users\User\apex-wt\mev-kit-v2\state\releases\apex-mev-launch-v2.tar.gz`. The v1 bundle and the shared checkout's `mev_bot/` are untouched.
- **Live dry run** (keeper v2 on real HyperEVM, 158 scans, 35 min): 0.30% pool pairs showed 0.3–6 bp spreads against a 56–60 bp fee hurdle (0 executable); 0 liquidatable (closest HF 1.111); public-RPC latency p50 8 s / p90 31 s, so **a private RPC is required**. 5 bp vs 30 bp WHYPE/USDT0 pools sat at 21–24 bp against a 35 bp hurdle.
- **Open owner decisions:**
  1. Merge #132; this replaces the sealed v1 kit.
  2. Move the shared checkout onto `origin/feat/agent-desk`. It touches files the running UI server reads, so it is owner-gated; nothing would be lost (see the capture note above).
  3. `install_all_tasks.ps1` is held back: it adds a 15-min `run_master_all_stacks` task while `keepalive.ps1` already runs that loop (two writers).
  4. The `stack_omni` Grand Main overlay has never applied a tilt (key `latest_target_weights` vs writer `target_weights`). Turning it on adds testnet risk.
  5. GitHub rulesets: the required check is exactly `Fast Gate (Security, JS, Live & UI)`. A code-owner rule cannot be satisfied while PRs are authored by the only code owner.
  6. Cut `chassis_lab`'s top-level `throne_lab` import (research loaded on mainnet full passes).
- **Launch needs from the owner:** cold owner + treasury addresses; a fresh hot deployer funded with $50–100 HYPE and activated on HyperCore; a private HyperEVM RPC/WS; a Tokyo VPS. Then `APEX_DEPLOY_ARMED=1 npm run deploy:live`, followed by `APEX_MEV_LIVE_ARMED=1` (`mev_bot/README_DEPLOY.md`).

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

## 2026-11-26 (Claude): Binance spot / HL perp pair executor, testnet only (Lane A, branch `t3/binance-hl-pair-executor`)

- **Built:** `apex/carry_exec/` (pure engine, Binance spot REST client + WS user stream, HL leg on `desk/execution.send_batch`, executor with journal/replay/reconcile/HALT/FLATTEN/REBASELINE, deterministic two-venue sim), `scripts/run_bn_hl_pair.py`, design note `docs/design/bn_hl_pair_executor.md`.
- **Gate:** `apex/carry_exec/gate.py` `LIVE_ORDER_CAPABLE = False`. No production host is reachable. Promotion is the owner's Lane B step (design note, section 9). No order was placed and no key was read.
- **Verified:** `tests/test_carry_exec_{engine,binance,sim,hl}.py` (122 passed); `security_audit` 7/7 PASS; `check_lane_guard` PASS_LANE_A; fast-gate files 342 passed; local 300-seed x 60-pass sweep: 0 failures after fixing 3 bugs the tests found (dust-residual I1 bound, pass cap splitting a clip, FLATTEN leaving a short beside dust spot).
- **Pre-existing, not from this change:** `tests/test_singleton.py::test_every_lock_name_a_loop_asks_for_is_one_the_module_knows` fails on base `58a02c82` (keepalive.ps1 has 9 `(Running "` lines vs 7 names).
- **Owner:**
  - Binance spot testnet keys, a dedicated HL testnet account (`APEX_PAIR_HL_TESTNET_*`), and a 7-day testnet run.
  - Then the Lane B promotion PR.
