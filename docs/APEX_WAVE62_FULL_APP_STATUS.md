# APEX Full-App Status: Stages 1–7 after Wave 62 (`2026-12-04`)

> **Supersedes:** [`docs/APEX_WAVE59_FULL_APP_STATUS.md`](APEX_WAVE59_FULL_APP_STATUS.md) (Stages 1–3, 14 checks). That file stays as history.
> **Code audited:** `feat/agent-desk` at `dc72f793` (after `#582`) plus this PR (Wave 62 A2).
> **Posture:** everything that can send an order ships **DISARMED**. No `ARMED` file exists, no runner was restarted or rewired, and nothing in this PR can arm anything.

## 1. Run the doctor

```bash
python -B -X specialize=0 -m apex.full_app_readiness_doctor               # ASCII report incl. the 7/7 security audit
python -B -X specialize=0 -m apex.full_app_readiness_doctor --json        # viewer-safe JSON (apex.full_app_readiness_doctor.v2)
python -B -X specialize=0 -m apex.full_app_readiness_doctor --skip-audit  # about 1 s, structure + state only
```

It is read-only and viewer-safe: it imports nothing from `apex.live` (all `apex/live/*` files are parsed as text / AST), opens no socket, writes no file, and masks every `0x` address. Exit `0` = `READY_DISARMED` / `READY_ARMED`, `2` = `ATTENTION_NEEDED`, `1` = `BLOCKED`.

**Verdict rule (changed in v2).** **32 checks**: 29 hard and 3 advisory (`hard: false`, shown as `(adv)`). `READY_DISARMED` needs every hard check at PASS and nothing armed. A hard WARN gives `ATTENTION_NEEDED`. Any FAIL, hard or advisory, gives `BLOCKED`. An advisory WARN is listed but never blocks. A check that cannot be verified (missing file, changed AST shape, missing marker) is FAIL, never PASS. A live feed that cannot be read is reported `UNKNOWN`, which is what the Control Center shows, and does not fail the check. Feed ages and free disk space are reported under `volatile` and are left out of `content_sha256`.

### Result on 2026-12-04

| Target | Verdict | Checks |
|---|---|---|
| This branch (`dc72f793` + A2), `--root .` | **`READY_DISARMED`** (exit `0`) | `30/32 PASS`, 2 advisory WARN, 0 FAIL; hard `29/29`; `apex.security_audit` `7/7 PASS, 0 violations` |
| The PC's root checkout (`C:/Users/User/apex-trading-system`, code at `492ed39f`, **45 commits behind**) | `BLOCKED` | 12 FAIL: the Wave 61/62 code is not in that checkout yet (no `/api/live/*` routes, pre-`#574` signer, pre-`#565` reconciler, …) |

What the root checkout's real `state/` shows: 0 HALTs, 0 signer locks, 0 pending journals, `state/mainnet/ARMED` and `state/carry/ARMED` absent, and `arm_signed`, `flatten_keeps_stops` and `info_retry` all **off** in `state/mainnet/config.json` (the doctor reads only those three keys). All 11 file-backed feeds are `UNKNOWN`: no status writer is wired yet (`#548` held). The native N-API binary is older than its Rust sources. **Owner: `git pull` the root checkout** before any runner restart, so the code that runs is the code that was reviewed.

The two advisory WARNs on this branch: (1) `rust_native_build_freshness`: no N-API binary in the worktree, and the PyO3 wheel is older than `rust/apex-core/src`; (2) `owner_mainnet_posture`: `arm_signed` is off.

## 2. Stage by stage

| Stage | What exists (merged) | How it is disarmed | Owner steps to arm |
|---|---|---|---|
| **Stage 1: Zero-collateral MEV / liquidation / arb** (14 sleeves, 3 contracts) | Sealed v2.5 `launch_lock.json` 18/18; V3 + RedStone Atom contracts; live signers (`#494`–`#497`); relay gas floor never blocks a reduction (`#516`, I10); soak counters (`#534`, `#536`); meme LB1/2/4/9/11 (`#546`, `#553`, `#556`, `#558`); Dockerfile bases pinned by digest (`#564`) | every `env.example` `*_ARMED=0`; Compose and systemd pin `APEX_FLEET_LIVE_ARMED=0` | Hosts + read-only RPC, the **24 h soak (not run yet: `#547` stopped on the disk guard)**, gas floats, contract deploy, then `allowLive: true` + per-bot `*_LIVE_ARMED=1` |
| **Stage 2: Funded HL mainnet, carry, weekend fade** | 16/16 core files; 19/21 OMS posture (`#424`); carry live runner (`#511`); a pending pair freezes only itself (`#567`); O4 seal checked by the order gate (`#550`); Telegram `/halt` and `/flatten` create `state/mainnet/HALT` and `state/mainnet/book/FLATTEN` create-only (`#575`) | `state/mainnet/ARMED` and `state/carry/ARMED` absent; `arm_signed` off | Turn on `arm_signed`, `flatten_keeps_stops` and `info_retry` (set each to JSON `true`); fund; run DR1–DR9, a fresh `apex.live.mainnet --dry-run` and `apex.tuesday_golive_preflight`; then create `ARMED` from the Control Center |
| **Stage 3: 7-rail universal fleet + Control Center** | `universal_fleet_launcher` / `mainnet_fleet_wiring` / `top_profit_live_dispatcher`; boot reconciler (`#509`); RAIL_HOLD for read errors vs sticky RAIL_HALT (`#565`); Control Center `v26.4.0` / `apex-shell-v26-4` Live stack cards (`#559`); 7 `/api/live/*` (`#530`, `#531`) + 5 `/api/desk/*` (`#543`) viewer-safe feeds | `LIVE_ORDER_CAPABLE=False`, `TESTNET_ALLOWED=False`, unwired | Approve Lane B wiring **`#548` (held)**, then each rail at `LIVE_MAINNET_CANARY` ($15–$50 per order) |
| **Stage 4: MT5 gold / FX (IC Markets)** | Bridge server (`#504`), MQL5 EA (`#508`), transport hot spots (`#533`) | EA `InpLiveArmed=false`; bridge `APEX_MT5_LIVE_BRIDGE_ARMED` and transport `APEX_MT5_BRIDGE_ARMED` arm only on exactly `"1"` (unset by default); IC Markets `LIVE_AUTHORIZED_DISARMED` | REAL account, EA with `InpLiveArmed=true`, `APEX_MT5_BRIDGE_HMAC_SECRET` (32+ chars) and both flags `=1` in the bridge process, plus the rail wiring (`#548`) |
| **Stage 5: Deribit vol + delta hedge** | `DeribitVolLiveExecutor` (`#513`) | `APEX_STAGE5_DERIBIT_VOL_ARMED` unset; `APEX_DERIBIT_TRANSPORT_ARMED` unset; unwired | Wiring with real `hedge_position_reader` / `option_position_reader` (without them an unknown fill halts with `RECONCILE_REQUIRED`) |
| **Stage 6: Prediction Dutch-book (Polymarket / Kalshi)** | `PredictionArbLiveExecutor`; Polymarket v2 cloid journal + per-path OS lock (`#526`, `#562`); share reads under the lock (`#563`); rail journal append-only (`#570`) | `APEX_STAGE6_PREDICTION_ARB_ARMED` and the transport flags unset | Counsel's eligibility record + live geoblock (**`#569`, `#566` open**), then wiring with a `position_reader` |
| **Stage 7: DeFi yield / CLMM** | `DefiClmmYieldLiveExecutor`; `chain_probe` + one caller intent key per deleverage; an expired bundle is retried with the same nonces (`#568`); EVM signer signs nothing unless the call is in `allowed_calls`, and `allow_any_call` is opt-in (`#574`); HL vault bound into the signature (`#574` B6) | `APEX_DEFI_YIELD_LIVE_ARMED` unset; `increaseLiquidity` refused; cross-strategy netting hard-off (`#511`) | Wiring that passes `chain_probe`, `expected_amounts_out` and a signer built with `allowed_calls` / `approval_spenders` / `max_approval_amount`; relay bundle rule I11 (**`#561` open**) |

Every one of those properties is checked mechanically by the doctor (section 3). If one regresses, the doctor reports FAIL and the verdict is `BLOCKED`.

## 3. The 18 new checks (Wave 62 A2)

`s4_mt5_bridge` · `s57_executors_disarmed` · `s57_fail_closed_hooks` · `w62_relay_gas_floor_i10` · `w62_pooled_http_deadline` (20 s whole-request deadline, 3 s DNS, network off by default, keep-warm GET/HEAD only) · `w62_polymarket_journal` · `w62_evm_signer_fail_closed` · `w62_hl_vault_bound` · `w62_fleet_rail_hold_split` · `w62_carry_pending_isolation` · `w62_telegram_mainnet_kill` · `w62_netfix_no_override` (Binance / Bybit / OKX never get a DNS fallback; the only env key read is `APEX_NETFIX`) · `w62_o4_gate_seal` · `live_status_feeds` (12/12 routes registered, listed in `VIEWER_SAFE_API_ROUTES`, `owner_detail` dropped for viewers; each feed's file read the way its reader reads it: schema, seal, clock, stale limit) · `rust_stage_kernels_contract` (`stage_kernels/2` in `apex/core_bridge.py` = `rust/apex-core/src/stage_kernels.rs` = `rust/apex-napi/fleet_twins.mjs`) · `rust_native_build_freshness` (adv; rebuild with `python -m apex.rust_build` and `cargo build --release --manifest-path rust/apex-napi/Cargo.toml`) · `owner_mainnet_posture` (adv) · `owner_disk_space` (adv; WARN under 20 GB because the tape recorder stops, FAIL under 5 GB).

## 4. What is NOT done (honest list)

- **Nothing is wired.** Lane B wiring of the Wave 60 hooks to the Wave 61 providers and status writers is **`#548`, held for owner approval**. Until it merges, Stages 3–7 cannot trade even when armed, and every `/api/live/*` file-backed feed reads `UNKNOWN`.
- **The shadow recorders are not scheduled.** **`#551` (held)** installs the Wave 60–61 recorder tasks.
- **CI coverage is not extended.** The CI coverage PR is blocked: the agent token lacks the GitHub **`workflow` scope**, so `.github/workflows/*` cannot be pushed. The CI Lock #3 patch is still in `docs/pending/CI_LOCK_3_WORKFLOW_PATCH.md`.
- **Forward books are stalled.** About 40 books stopped on 2026-11-30: `CANONICAL_SPOT_ONLY` refuses every HL spot token. `#557` lets the other books keep scoring, but the spot-token policy is a Lane B owner decision (`docs/pending/W62_FORWARD_BOOKS_FIX.md` §3). The HL tape recorder has written nothing since 2026-11-29, because C: is below `MIN_FREE_GB = 20`.
- **Research verdicts are mostly FAIL.** S3 session study failed on all 3 books (`#524`). In the F7b maker re-read, volume_jam, higher_moments, aftershock_decay and cme_settlement all fail at the maker queue. G2 protocol-reality failed in development, so its holdout stays locked (`#544`). No strategy is promoted.
- **The Stage 1 24 h dry-run soak has not run** (`#547`: NOT RUN, disk guard). The Felix profit model is still rank-only. The PyO3 wheel and the N-API binary are stale (rebuild command above).
- **The PC's root checkout is 45 commits behind** `feat/agent-desk` (section 1).

## 5. Open owner decisions (Waves 61–62)

1. Approve or decline the held Lane B PRs: **`#548`** (wiring) and **`#551`** (recorder schedule); review the open Lane B PRs `#561` (I11), `#569` (counsel gate), `#578` / `#583` (HL signing / keep-alive), `#545`, `#552`, `#555`.
2. Run `python -m apex.rust_build` and rebuild `apex-napi` on the production host.
3. Mainnet kill-path switches: set `arm_signed`, `flatten_keeps_stops` and `info_retry` to JSON `true` in `state/mainnet/config.json`. Only the owner edits that file.
4. Spot-token policy for the forward books, and free C: to more than 20 GB so the recorder runs (21:00–23:59 UTC).
5. Grant a token with the `workflow` scope (or apply the CI patch by hand) so the CI coverage PR can land.
6. Confirm `FANOUT_RECORD_STALE_S = 600`. Decide on O4 writer arming (`APEX_O4_ALERT_WRITER_ARM`: shadow first). Register H6 / O2 / R2 in `docs/HL_EDGE.md` if wanted (protected file).
7. Provision the Stage 1 hosts + read-only RPC for the 24 h soak (`docs/STAGE1_DRY_RUN_SOAK_RUNBOOK.md`). Pyth Hermes now needs an API key.
8. Counsel's written eligibility record before any prediction-market opening (`COUNSEL_ELIGIBILITY_REQUIRED`).
