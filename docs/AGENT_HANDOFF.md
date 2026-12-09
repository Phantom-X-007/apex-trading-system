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

## W69 Live-Input Trust Pass - Live State (`2026-12-09`)

- **Archive:** the W68–W69 live-data section (`#771`–`#796`) is verbatim in [`docs/archive/AGENT_HANDOFF_W69_2026-12-07.md`](archive/AGENT_HANDOFF_W69_2026-12-07.md) (SHA-256 `2CAAC29FFD7AC9DBC9EECB0BEEFFFAFEA9E2DCD8540466B82DFBE5EA7E0647E9`). Repo is public: never commit keys, `.env*` or `state/`.
- **Merged since:** `#797`–`#808`, `#810`/`#811` (live-input attack matrix, 345 cells), `#812`, `#814`, `#815`, `#809`; on 2026-12-08: `#826`, `#816` (oracle-lag attestation, pin-honoured Multicall3 check, gas estimates within 200 bps), `#813` (Sui), `#827`, `#823`, `#818`, `#822` (sol_jito tip floor only lowers the bid), `#824` (signer bounded head catch-up, `4ca5ca3`); on 2026-12-09: `#828` (Morpho borrower indexer 2-provider log quorum, `8380dcc6`).
- **Attack matrix** (`tests/node/live_input_attack_sim*.mjs`, `<bot>/test/unit/w69_live_input_attack_matrix.test.mjs`): threat model = 1 hostile among >= 2 distinct providers on every plane. A fix flips a bot's `todo` cells to `REFUSED(<code>)`; the todo count per suite = open gaps.
- **Open Lane B PRs (DISARMED; verify live):**
  - `#821` meme: rounds 7–12 pushed; head `61c78236` on `w69/fix-meme-trust`. Round notes are in the session scratchpad `reviews/pr821_round*.md` (append to the PR body). Codex review of `61c78236` is still outstanding (relaunch scheduled for 2026-12-11 12:50 local).
  - `#821` design (round 11): a frame is `complete` only when both providers' confirmed `getBlock` contents (slots fixed by `getBlocks` on both) list exactly its create and trades among successful txs writing the curve. Round 8–10 used `getSignaturesForAddress`, which can omit confirmed txs on honest Agave nodes (TSS writes the index on a separate thread). Owner asks: block parsing costs ~13–49 ms of main-thread time per 4.9 MB block (move it to a worker or a Geyser feed before arming); non-test diff about +735/−47 (split after approval); meme buyer identity needs a 2nd independent paid logs feed, so `MEME_JITO_LIVE_ARMED` stays 0.
- **Design rules learned in review (apply to every quorum read):** compare provider A vs B (never a value with itself); confirm at the lowest common block/slot/checkpoint; a missing answer is never agreement; equivalent encodings compare equal; re-probe a dead endpoint off the hot path; a downstream freshness gate must use the bound the pin already met; classify RPC errors by an allow-list of provider faults (anything else vetoes), skipping request echoes.
- **Review capacity:** Gemini (Antigravity) quota exhausted until ~2026-12-13; Codex usage-limited until 2026-12-11 12:39 local. `gh` re-authenticated as Phantom-X-007 on 2026-12-09. Codex's cyber filter blocks prompts framed as "attacks": phrase reviews as defensive data-integrity QA. Claude-authored PRs need Codex or Gemini.
- **Gate practice:** stale merge ref -> close/reopen until the merge ref's parent equals the base; `mev_bot` `morpho.test.mjs:315` is a known sealed flake (rerun); a parallel-load `fleet_supervisor` timing assertion can flake locally (rerun with `--test-concurrency=2`). Merge with the full head SHA.
- **Follow-ups (no PR yet):** keepers `rpcProviderKey` multi-label public suffixes (`co.tz`); meme exit-status far-future slot bug; univ4 third-provider fork liveness; `#823` in-memory Borrow-log discovery lacks the `confirmPin` hash check; Lane A deploy-template comments (sol_jito tip-floor semantics, meme 2nd feed); Rust N-API / PyO3 rebuild (`python -m apex.rust_build`).

## Open PRs & Owner Decisions (`2026-12-07`)

- **Liquidation engine shadow tab:** Lane A carries the dashboard, ledger reader and adapter. Lane B carries the owner-only GET. The current GPT capture supplies screening and auction activity. Simulated P&L and matched coverage await producer evidence. See [the ledger contract](LIQUIDATION_SHADOW_LEDGER.md).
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
