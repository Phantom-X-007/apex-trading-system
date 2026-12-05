# Tuesday 2026-12-01 Dual-Track Launch Runbook

Operator handbook for launch day. Two independent tracks, one drill verifier. Nothing here arms capital by itself: every arming step is the owner's, typed by the owner, on the trading host.

- Track 1: zero-capital flash-loan MEV on HyperEVM (`mev_bot/`, sealed by `mev_bot/launch_lock.json`), Tokyo VPS.
- Track 2: funded Hyperliquid mainnet account (`apex/live/mainnet.py`), unified account, API (agent) wallet only.
- The two tracks share no keys, no wallets and no state. A problem in one never needs the other stopped.

Sources of truth: `mev_bot/README_DEPLOY.md`, `mev_bot/env.example`, `apex/live/oms_switches.py`, `apex/live/mainnet.py` (`DEFAULTS`, `HARD_CAP_USD`), `docs/GO_LIVE_READINESS_PLAYBOOK.md`, `AGENTS.md` (approval boundaries). If this page disagrees with the code, the code wins; fix this page.

## 0. Gate: drills first (T-24h and T-0h)

```powershell
python -X specialize=0 -m apex.dr_drill_verifier --offline-sample --out state/dr_drill.json   # shape check of the verifier itself
python -X specialize=0 -m apex.dr_drill_verifier --fixtures state/dr_fixtures.json --now-ms <utc ms> --out state/dr_drill.json
python -X specialize=0 -m apex.ops_go_live --json
python -X specialize=0 -m apex.security_audit --root .          # must read 7/7 PASS, 0 violations
```

`state/dr_fixtures.json` is written by the owner from the real configuration (numbers as strings, `observed_ms` inside the last 24 h, no keys, no secrets; addresses are masked in the output). Exit code `0` = all nine drills PASS; `2` = at least one FAIL, listed in `failed_drills`. A missing, stale or malformed fixture FAILS its drill. The sample run only proves the verifier works; it is not launch evidence (`apex.tuesday_golive_preflight` rejects `now_ms == SAMPLE_NOW_MS`).

| Drill | Incident | PASS means |
|---|---|---|
| DR1 | Stolen MEV operator key | owner and treasury are not the operator; `pause()` halts; contract holds no idle profit; blast radius = hot-wallet gas only (<= $100) |
| DR2 | Gas-revert storm (v2.2) | 3 consecutive reverts enter 60 s COOLDOWN (or instant HALT if cooldown=0); rolling 1 h revert gas >= $5.00 USD, operator HYPE < 0.15, timeout/ambiguous send/pending nonce force instant HALT; daily gas <= 0.5 HYPE |
| DR3 | 25 % crash, PC off | `exch_stops` on at 10-50 % (20 % default); worst case <= 10 % drawdown; `DAY_STOP_ACROSS_GAP`, `TRANSFER_ADJUST`, `BAK_TRIP_STICKY` on |
| DR4 | 5 % withdrawal | `TRANSFER_ADJUST` on, so no false 3 % day-stop flatten |
| DR5 | Second machine running | unique `APEX_HOST_ID`; `FOREIGN_WATERMARK` and `FOREIGN_HALT_REDUCE` on; doubled legs reduce to target, nothing opens |
| DR6 | Quotes pulled > 50 bp during FLATTEN | `FRESH_MID`, `EXIT_BAND` (0.5 % -> 2 % -> 5 %), `FLATTEN_WITHOUT_HYPE`, `PARTIAL_ACCOUNT_READ` on; flat inside 2 h |
| DR7 | Funding flip at 3x-5x | `FUNDING_STOP_BY_LEVERAGE`, `CARRY_NET_CAPS`, `CANONICAL_SPOT_ONLY` on; bleed <= 2 % of equity |
| DR8 | Plane isolation | APEX unified address differs from the Intafaced builder-fee address; no customer-order fields; audit 7/7 |
| DR9 | Corrupt MEV breaker state | truncated/invalid JSON or NaN/negative values in `breaker_state.json` force `CORRUPT + HALT`, preserve corrupt evidence, and block all sends until repaired |

Do not launch either track with a FAIL on a drill that covers it (Track 1: DR1, DR2, DR9. Track 2: DR3-DR7. Both: DR8).

## Track 1: zero-capital flash-loan MEV (HyperEVM, Tokyo VPS)

Worst case is gas. Atomic invariants revert any trade that does not profit; the owner and treasury are cold; the contract holds nothing between trades.

1. **Wallets.** Choose cold `owner` and cold `treasury` addresses (keys never touch the server). Create a fresh hot deployer/operator wallet. Fund it with $50-$100 of HYPE on HyperEVM, no more (DR1 limit).
2. **Activate HyperCore for the hot wallet.** Move a small amount of HYPE from HyperEVM to HyperCore. Deployment needs the one-time big-blocks switch, which is a HyperCore action.
3. **Server.** Tokyo Ubuntu VPS plus a private HyperEVM RPC/WS. Then `bash mev_bot/setup_tokyo_vps.sh`. Copy `mev_bot/env.example` to `mev_bot/.env`, `chmod 600`, never commit it. Keep `APEX_DEPLOY_ARMED=0`, `APEX_MEV_LIVE_ARMED=0`, `APEX_EXECUTOR_ADDRESS` empty. Confirm the guardrails: `APEX_MAX_CONSECUTIVE_REVERTS=3`, `APEX_MAX_DAILY_GAS_HYPE=0.5`. The gas cap `APEX_MAX_GAS_GWEI` in `mev_bot/.env` is an owner decision, not a default to copy: unset, the keeper loads 500 gwei (one worst-case attempt costs about 1.25 HYPE); 2 gwei cannot send during liquidation cascades, so it earns about nothing. See `docs/MONDAY_ZERO_CAPITAL_LAUNCH.md` step 5.
4. **Seal check.** `cd mev_bot && npm ci && npm run verify-lock` (launch lock V2, **18 files**, expected bytecode SHA-256 `776128b7...2875642`). Any mismatch: stop. Do not edit or reseal without the owner and evidence.
5. **Dry run.** `pm2 start hyperevm_ws_keeper.mjs --name apex-hyperevm-mev -- --poll-ms 1000`. It prices a virtual copy of the sealed contract and sends nothing; read `state/paper/mev_bot/keeper_status.json` (or `../state/paper/mev_bot/keeper_status.json` when inside `mev_bot/`). Run it clean for as long as the owner chooses, and run DR1, DR2, and DR9 against the real values, before step 6.
6. **Deploy (owner go).** `APEX_DEPLOY_ARMED=1 npm run deploy:live`. This turns big blocks on, deploys (~4.0M gas, does not fit a 3M small block), turns big blocks off, then verifies the runtime bytecode and every role on chain.
7. **Bytecode and roles.** Confirm the script's on-chain bytecode hash equals the sealed one, `owner` and `treasury` are the cold addresses, and `operator` is the hot wallet. If big blocks stayed on after a failed deploy, run `npm run big-blocks:off`.
8. **Arm (owner go).** Add `APEX_EXECUTOR_ADDRESS` and `APEX_MEV_LIVE_ARMED=1` to `.env`, then `pm2 restart apex-hyperevm-mev`. The keeper refuses an executor whose on-chain bytecode differs from the sealed artifact.
9. **Watch.** First hour: `pm2 logs apex-hyperevm-mev`, `keeper_status.json`, hot-wallet HYPE balance every 15 minutes.

**Stop (any time):**
- Instant: from the repo root run `touch state/paper/mev_bot/HALT` (or from inside `mev_bot/` run `touch ../state/paper/mev_bot/HALT`) on the VPS. All sending stops. The breaker writes the same file on 3 reverts, a stuck transaction (30 s), corrupt `breaker_state.json`, or the 0.5 HYPE daily gas budget; deleting it is the owner's resume action. Do not resume after a trip without finding the cause.
- On chain: from the cold owner wallet, `pause()` the executor. Use this on any suspicion that the operator key is exposed, then rotate the operator.
- Stolen operator key: `pause()` first, then rotate. Exposure is the hot wallet's HYPE only.

## Track 2: funded Hyperliquid mainnet account

The first live step is the owner-approved **initial TCA validation pilot at `$5,000`-`$10,000`** (`cap_usd` in `state/mainnet/config.json`; the fresh-install default is `$5,000`; code ceiling `HARD_CAP_USD = $250,000`; stops default `max_dd 10 %`, `max_day 3 %`). It proves live fills, fees and slippage against the paper twin at a size where a mistake is cheap, before the ladder in 2.3 steps to `$30,000`, `$60,000` and `$100,000`.

### 2.1 Twenty-one switch sign-off (Owner Launch Posture: 19/21 ON, 2 OFF)

`apex/live/oms_switches.py` ships the owner-signed launch posture (2026-12-01, PR `#424`, defined once in `apex/tuesday_golive_preflight.LAUNCH_POSTURE_ON`): **19 of 21 switches ON** (all 18 critical switches + `FOREIGN_HALT_REDUCE` ON) and **2 switches OFF** (`STAGGER_FULL_PASS` and `TESTNET_HALT_PER_ORDER` OFF). `oms_switches.py` is a protected Lane B file: changing any switch requires explicit owner approval. A switch arms nothing — mainnet trades only with the owner's `state/mainnet/ARMED`.

| # | Switch | Guards against | Drill | Launch posture |
|---|---|---|---|---|
| 1 | `FRESH_MID` | order priced from a ~2 min old mid | DR6 | ON |
| 2 | `EXIT_BAND` | FLATTEN fills nothing when MMs pull quotes | DR6 | ON |
| 3 | `FUNDING_STOP_BY_LEVERAGE` | funding bleed at 3x-5x carry | DR7 | ON |
| 4 | `TRANSFER_ADJUST` | withdrawal read as loss; deposit masking loss | DR3, DR4 | ON |
| 5 | `FOREIGN_WATERMARK` | foreign fills unseen after >6 h PC outage | DR5 | ON |
| 6 | `MARGIN_INCLUDE_ORDER` | margin ceiling ignoring the order's own margin | n/a | ON |
| 7 | `SUBMIN_VENUE_SKIP` | sub-$10 rounded order counted as failure | n/a | ON |
| 8 | `FOREIGN_HALT_REDUCE` | HALT freezing a doubled book | DR5 | ON |
| 9 | `STAGGER_FULL_PASS` | two hosts passing in the same minute | n/a | OFF |
| 10 | `OWNED_RETRY` | late fills marking a pass unsnapshotted | n/a | ON |
| 11 | `PRUNE_ACCOUNTED_FILLS` | `owned.json` growth | n/a | ON |
| 12 | `TESTNET_HALT_PER_ORDER` | legacy testnet HALT check (testnet retired) | n/a | OFF |
| 13 | `CYCLE_ID_SUFFIX` | second pass in an hour reusing cloids | n/a | ON |
| 14 | `TURNOVER_ALLOW_EXITS` | turnover hold blocking due exits | n/a | ON |
| 15 | `FLATTEN_WITHOUT_HYPE` | FLATTEN blocked when HYPE is missing from mids | DR6 | ON |
| 16 | `BAK_TRIP_STICKY` | a trip surviving only in `risk.json.bak` lost | DR3 | ON |
| 17 | `DAY_STOP_ACROSS_GAP` | overnight PC-off loss never judged (needs #4) | DR3 | ON |
| 18 | `CARRY_NET_CAPS` | uncapped carry net dollar / alt exposure | DR7 | ON |
| 19 | `STEPPED_REENTRY` | flat book stuck under turnover cap | n/a | ON |
| 20 | `CANONICAL_SPOT_ONLY` | depegged non-canonical spot pairs | DR7 | ON |
| 21 | `PARTIAL_ACCOUNT_READ` | one failed side read blocking FLATTEN | DR6 | ON |

Any drift from this 19/21 posture raises `OWNER_ACTION_REQUIRED` in `apex/tuesday_golive_preflight.py`. `exch_stops` (config.json, JSON `true`; 20 % reduce-only stops resting on the exchange) is also required for DR3 and is set by the owner in Go live.

### 2.2 Pre-arm checklist

1. **Paper forward evidence (Zero-Testnet policy).** Testnet soak is retired under the strict `PAPER ($0) -> LIVE MAINNET` policy (no mandatory `mainnet_testnet_soak` blocker). Verify fresh paper forward books, ledger verification (`ledger_verify`), and clean mainnet dry-run checks before arming.
2. **Windows clock sync.** Settings, Time and language, Sync now (or `w32tm /resync`). The `clock` readiness item must agree with Hyperliquid's; skew corrupts the foreign-fill watermark and the day stop.
3. **Wallet and agent.** On `app.hyperliquid.xyz`: unified account, then More, API, generate an API wallet and approve it. The API wallet can place and cancel only; never put the main wallet key anywhere. Exactly one approved agent.
4. **Launcher.** Copy `scripts/mainnet_run.ps1.template` to `state/mainnet/run.ps1`; set `HL_MAINNET_ADDRESS` and `HL_MAINNET_AGENT_KEY` (agent key only). On a Linux/Docker server, `deploy/mainnet_start.py` writes the host- and agent-bound `state/mainnet/server_key.json` receipt instead of `run.ps1`. The key stays on this host, never in git. Keep the window open: closing it stops the loop (positions stay; exchange stops keep resting).
5. **Config.** In Control Center, Go live: both addresses, `cap_usd` between `5000` and `10000` (the TCA pilot), `exch_stops` on. Never raise past the owner-approved cap. Leave `mainnet_batch_orders`, `carry_sameday` and `pilot_renorm` off unless the owner has decided them (2.5).
6. **Fresh dry run (< 24 h).** `python -m apex.live.mainnet --dry-run`, or Dry run in Go live. It simulates and sends nothing. The `dry_run` item goes red after 24 h; repeat it.
7. **Readiness all green.** `python -m apex.live.mainnet --check` and `python -m apex.ops_go_live --json`: gate 10 stays `WARN` until the owner signs.
8. **DR gate.** Section 0, all nine drills (DR1–DR9) PASS on live non-sample fixtures (`< 24 h`).
9. **Arm (owner types it).** In the app: `ARM MAINNET $<cap>`, for example `ARM MAINNET $5,000`. `state/mainnet/ARMED` records host, timestamp, cap, and 64-hex MAC. Then `APEX Mainnet.bat` (`python -m apex.live.mainnet --loop`).
10. **First 24 h.** Watch the first full pass, confirm exchange stops are resting for every position, confirm `HALT` and `FLATTEN` are clear and `risk.json` is untripped.

### 2.3 Capital scaling (owner approves each step)

Each step needs the owner's explicit approval naming the new `cap_usd`. Nothing above `$250,000`. A cap change disarms; the owner arms again at the new figure.

| Step | `cap_usd` | Earn it with |
|---|---|---|
| TCA pilot | $5,000-$10,000 | everything above. Run it for at least 7 days and 2 full weekends of the fade |
| Pilot | $30,000 | TCA pilot clean: no HALT/FLATTEN trip, ledger verifies, every order reconciled (no open SENT record older than a pass), live slippage and fees within the TCA tolerance of `pilot_twin`, exchange stops resting and reconciled, S01 decided (2.5) |
| Tier 2 | $60,000 | 7 clean days at $30,000 on the same terms |
| Tier 3 | $100,000 | 14 more clean days, DR1-DR9 re-run and PASS on the new numbers, a rehearsed FLATTEN |
| Tier 4 | up to $250,000 | owner decision with the multi-venue and counterparty plan (`docs/GO_LIVE_READINESS_PLAYBOOK.md`) |

Before each step: re-run the drills with the new equity, take a fresh dry run, and type the new arm phrase (`ARM MAINNET $<new cap>`). Do not raise the cap during a trip, a HALT or a stale clock. The book's shape does not change with the cap (`MAX_COIN 5 %`, `MAX_GROSS 2x` are shares of equity), so the S01 reading at `$5,000` is the reading at `$100,000`.

### 2.4 Emergency procedures

| Situation | Action | Effect |
|---|---|---|
| Anything looks wrong | Control Center HALT, or create `state/mainnet/HALT` | No new openings. Reductions and exchange stops are never blocked; resting stops stay as they are |
| Get flat now | Control Center FLATTEN, or create `state/mainnet/book/FLATTEN` | Closes everything reduce-only and holds it flat. With `EXIT_BAND` on, the close band widens 0.5 % -> 2 % -> 5 % when less than half fills in 15 minutes |
| Loop window closed or PC off | Nothing to do for safety: resting stops cap the loss. Restart `APEX Mainnet.bat` | On reconnect the gap loss is judged against the 3 % day stop |
| Suspected second host | HALT on both; keep only one `APEX_HOST_ID`; foreign-fill reduce brings the book to target | Doubled legs reduced, nothing opened |
| Withdrawal made | Do it normally; with `TRANSFER_ADJUST` on it is not a loss | No false day-stop flatten |
| Suspected API-wallet leak | HALT, then FLATTEN, then revoke the agent on `app.hyperliquid.xyz` and approve a new one | The agent could only trade; funds cannot be moved by it |
| Tripped stop | Do not clear it to resume. Find the cause, then the owner decides | Trips are sticky, including a trip found only in `risk.json.bak` |

HALT and FLATTEN are file flags the owner can create by hand even if the app is down. Never delete `HALT` or a trip to "see if it works".

### 2.5 Owner switches for latency, S01 and carry_sameday (all OFF by default)

Each is a JSON `true` in `state/mainnet/config.json` (anything else, the string `"true"` included, is off). Settable through `set_config` (true/false only) like the other config switches. None of them changes `MAX_COIN`, `MAX_GROSS`, `MARGIN_MAX`, `max_dd`, `max_day` or `HARD_CAP_USD`.

Always on, no switch (behaviour unchanged, only faster): the loop keeps one guarded exchange object for its process (markets read once an hour instead of every 5 minutes; rebuilt for another key, after a failed pass, and checked against the key and ccxt at every pass); the account read makes its five `/info` reads at once; `lookup_first` keeps the parse of `sent_cloids.jsonl` and reads only the lines appended since (the file is still fsync'd before every order).

| Switch | Off (default) | On |
|---|---|---|
| `mainnet_batch_orders` | every order is its own signed action | a pass's orders go in signed actions of up to 40 (one order a market each). Every per-order check still runs first; reductions go first in actions of their own; HALT and the arm record are checked again just before signing; a lost answer is looked up by client id, never resent blind; an opening whose batch provably never landed waits for the next pass, a reduction goes again on its own |
| `pilot_renorm` | S01: each carry leg over 5 % is clipped to 5 % (the book turns equal weight) | the carry multiplier is lowered until the largest carry leg sits at 5 %, so the signal keeps its shape; every leg is at or under its clipped size, gross is lower |
| `carry_sameday` | the day-late carry signal (`hl_core_targets.json`) | the `stack` and `stack_core` runners read `state/fund/hl_shadow/hl_core_sameday_targets.json` (same format) while it holds finite weights no older than 48 h; otherwise the day-late file stays in use. `stack_combo` has no same-day file and is unchanged |

**S01: why 27 of 32 carry legs clip.** `stack_core` carries 3x and `stack_exec.stack_targets` doubles the file's weights (the file holds half the capital in carry), so a leg of about 1.6 % in the file is about 9.4 % of equity against the 5 % per-coin cap (`MAX_COIN`). The risk officer clips each such leg to 5 % before the 2x gross scale, so 27 of 32 legs end at the same size: an equal-weight book, not the carry signal's shape, and not what `pilot_twin` was shaped on. The cap itself is not the problem and stays: at the 20 % exchange stop one coin costs at most 1 % of equity. The owner picks one, before the $30,000 step:

1. Keep the clip (default). The book is equal weight at about 1.6x gross. Accept the shape divergence and verify `pilot_twin` parity at the TCA pilot.
2. Turn on `pilot_renorm`. The book keeps the signal's shape at lower gross (the largest leg at 5 %, the rest in proportion). `--check` then shows `pilot_clipping_audit` with `clip_mode: "renorm"`, `clipped_count: 0` and the scale it uses.

Either way `python -m apex.live.mainnet --check` shows the reading (`pilot_clipping_audit`: status, clipped count, `clip_mode`, scale, targets file) and the carry signal in use (`carry_signal`). Neither line blocks arming.

**carry_sameday on the Tokyo VPS.** Switch it on only after the Phase-A coverage gate reads `READY_FOR_OWNER_LIVE_SWITCH` (`apex/carry_sameday_and_glide_study.py`) and the same-day targets file is being written there. Check `carry_signal.sameday` is `true` in `--check` after the next hourly write; if the file goes stale or missing, the book falls back to the day-late signal by itself and `carry_signal.detail` says why. Take a fresh dry run after switching it.

## After the launch

- T+24h: ledger verifies (`state/ledger`), exec meter and TCA read, drills re-run against the live configuration.
- Record the day in `docs/AGENT_HANDOFF.md`: switches signed, cap, dry-run time, DR result, any trips. No keys, no full logs.
- Anything this page got wrong: fix the page in the same PR as the fix.
