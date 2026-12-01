# Tomorrow Go-Live Master Launchbook (Wave 46-A)

Operator playbook for the first real-money day across the zero-collateral bot fleet, the live-marked execution book and the core Hyperliquid mainnet account. Everything ships **disarmed**. Every arming step below is typed by the owner on the trading host; nothing in this repo arms itself.

**Source of truth, regenerated on demand (read-only, never arms, never sends):**

```bash
python -m apex.tomorrow_launch_orchestrator --json            # sealed manifest (snapshot_sha256)
node deploy/tomorrow_golive_launch.mjs --dry-run-manifest      # per-host preflight (env names only, never values)
```

If this document and the manifest disagree, the manifest wins; if the manifest and the code disagree, the code wins.

---

## 0. What can really go live tomorrow (read this first)

| Rail | Live path in this build | What tomorrow means |
|---|---|---|
| `mev_bot/` (sealed kit v2.5, 18/18 locked) | **Owner-armable** after a 24 h clean dry-run soak | Deploy + soak on Day 1, `APEX_MEV_LIVE_ARMED=1` once the soak is clean |
| 10 Lane A bots (`sol_jito_bot`, `meme_jito_bot`, `hypercore_evm_arb`, `sui_mev_bot`, `keepers_evm`, `evm_hidden_edges_bot`, `univ4_fluid_bot`, `oracle_rebase_bot`, `stablecoin_depeg_bot`, `pga_gas_optimizer`) | **None.** Each refuses any non-`0` arm flag (exit 2) | Run as dry-run telemetry; going live needs a Lane B promotion PR per bot |
| `apex/carry_exec/` (cross-venue funding arb) | **Testnet-only build** (`gate.LIVE_ORDER_CAPABLE = False`) | Production is an owner-approved Lane B promotion |
| `apex/live/` core HL mainnet (`stack_core`) | Owner-armable after the DR gates (`ARM MAINNET $30,000`) | The live-edge book families are **not** in `stack_core`; they reach a venue only via `stack_omni` (testnet/paper, not in `MAINNET_RUNNERS`) |

"Launch-ready" in the manifest means the family's live paper evidence passed the promotion gate. It never means armed: check each family's `rail_status` and `required_owner_unblocks`.

---

## 1. Promotion gate (`classify_family_for_live_launch`)

A family is `LAUNCH_READY_*` only with a fresh (≤ 6 h), sha256-verified, Decimal-conserving book, net P&L > 0, bandit ≥ 1.00x, and realized evidence (≥ 2 closed trades or ≥ 50 USD funding). Otherwise:

| Verdict | When |
|---|---|
| `AUTO_BLOCKED_BLEEDER` | Sticky blocklist (`LIQUIDATION_REBOUND`), bandit 0.00x, or net ≤ -200 USD |
| `INCUBATING_SHADOW_ONLY` | Pinned (`POLYMARKET_EVENT_ALPHA`, `HL_EXTREME_FUNDING_CARRY`), negative or throttled, idle, flat, unrealized-only, or no fresh book |
| `LAUNCH_READY_ZERO_COLLATERAL` | Passed, collateral model `ZERO_COLLATERAL_FLASHLOAN` / `MICRO_GAS_AND_CAP` |
| `LAUNCH_READY_ON_ACCOUNT` | Passed, collateral model `SPLIT_VENUE_MARGIN` / `HL_UNIFIED_MARGIN` |

Family count: the book is labelled "20-Family", but `live_edge_paper_trader.py` + `multi_venue_router.py` define **22** tradable families (the Shizu D1 pair came later). All 22 are listed, active and idle. `MACRO_GOLD_SUPERATR` is router-only (venue `mt5`, never marked by the book) and sits with the MT5 demo in section 6.

Snapshot from the real local book, 2026-12-01 ~10:00 UTC (regenerate before acting):

| Verdict | Families |
|---|---|
| `LAUNCH_READY_ZERO_COLLATERAL` (2) | `HYPEREVM_ATOMIC_FLASH_ARB` (+5.52, 1.00x, **only owner-armable rail**), `SOLANA_DEX_ATOMIC_ARB` (+682, 1.75x, rail refuses arming) |
| `LAUNCH_READY_ON_ACCOUNT` (4) | `CROSS_VENUE_FUNDING_ARB` (+49.9k paper), `HL_ORACLE_MARK_MEANREV`, `FACTOR_RV_DISPERSION`, `OI_CROWDING_SQUEEZE` |
| `AUTO_BLOCKED_BLEEDER` (1) | `LIQUIDATION_REBOUND` (-222.78, 0.00x) |
| `INCUBATING_SHADOW_ONLY` (15) | `POLYMARKET_EVENT_ALPHA` (-21.60), `HL_EXTREME_FUNDING_CARRY` (-157.19, 0.40x), `BUBBLEMAP_CLUSTER_ALPHA` and `HL_SPOT_PERP_BASIS` (unrealized only), 11 idle families |

**Paper vs live, cross-venue funding arb:** the paper book runs 45 open legs / 802,200 USD gross on 200,000 USD paper capital (book gross 3.55x). Real Day 1 enforces an independent per-venue margin cap ≤ 80 % (`MAX_VENUE_MARGIN_PCT`), a 5,000 USD pilot (ceiling 30,000 USD), the 4-state `GREEN/AMBER/RED/BLACK` margin defense (`apex/carry_exec/engine.py`) and the 0.40 %/h HL funding emergency stop.

---

## 2. Tier 0 — Zero-collateral Tokyo (T+0 h)

**Budget: `$171–$211` all-in, `$0` trading collateral** (`docs/MONDAY_ZERO_CAPITAL_LAUNCH.md`): Tokyo VPS `$20–$24/mo`, private HyperEVM RPC `$49/mo`, hot deployer `0.05–0.10 HYPE`, hot operator `1.5–2.0 HYPE` (keep ≤ `$100` active on Day 1, DR1). Owner and treasury are cold addresses with zero keys on the server.

| Bot | Phase | Required RPC env (names) | Gas floor | Live path |
|---|---|---|---|---|
| `mev_bot` | `DAY_1_IMMEDIATE` | `APEX_HYPEREVM_RPC_URLS`, `APEX_HYPEREVM_WS_URL`, `APEX_HYPEREVM_INDEX_RPC_URL` (keep separate) | 0.15 HYPE | Sealed, owner-armable after soak |
| `pga_gas_optimizer` | `DAY_1_IMMEDIATE` | `PGA_RPC_URLS_999` | none (advisory) | Read-only, never signs |
| `hypercore_evm_arb` | `DAY_1_IMMEDIATE` | `HYPERCORE_ARB_RPC_URLS` | 0.15 HYPE | Refuses arming |
| `sui_mev_bot` | `WEEK_2_EXPANSION` | `APEX_SUI_RPC_URLS` | 1.00 SUI | Refuses arming |
| `keepers_evm` | `WEEK_2_EXPANSION` | `KEEPER_ETH_RPC_URLS`, `KEEPER_BASE_RPC_URLS` | owner-set | Refuses arming |
| `evm_hidden_edges_bot` | `WEEK_2_EXPANSION` | `HIDDEN_EDGES_RPC_URLS` | owner-set | Refuses arming |
| `univ4_fluid_bot` | `WEEK_2_EXPANSION` | `UNIV4_FLUID_RPC_URLS` | owner-set | Refuses arming |
| `oracle_rebase_bot` | `WEEK_2_EXPANSION` | `ORACLE_REBASE_RPC_URLS` | owner-set | Refuses arming |
| `stablecoin_depeg_bot` | `PASSIVE_WATCHDOG` | `STABLE_DEPEG_RPC_URLS` | per chain | Refuses arming |

Signer secrets (names only, `mev_bot/.env`, `chmod 600`): `APEX_OPERATOR_KEY` (stays), `APEX_DEPLOYER_KEY` (removed right after deploy).

```bash
node deploy/tomorrow_golive_launch.mjs --dry-run-manifest --host tokyo
APEX_FLEET_ONLY=mev_bot,pga_gas_optimizer,hypercore_evm_arb node deploy/fleet_supervisor.mjs --dry-run-plan
APEX_FLEET_ONLY=mev_bot,pga_gas_optimizer,hypercore_evm_arb node deploy/fleet_supervisor.mjs --run
# optional: all 9 Tokyo bots as dry-run telemetry
APEX_FLEET_ONLY=mev_bot,pga_gas_optimizer,hypercore_evm_arb,sui_mev_bot,keepers_evm,evm_hidden_edges_bot,univ4_fluid_bot,oracle_rebase_bot,stablecoin_depeg_bot node deploy/fleet_supervisor.mjs --run
```

**Go / no-go:** launch lock `VERIFIED` 18/18 with the pinned bytecode, every default `*_ARMED = 0`, no arm flag non-`0` in the shell, `GLOBAL_HALT` absent, Telegram `/halt all` tested end to end. Arm `mev_bot` only after the 24 h soak is clean; the supervisor still forces every `*_LIVE_ARMED` to `0` unless `APEX_FLEET_LIVE_ARMED=1`, the bot has `allowLive: true` in `--config`, and the owner's shell sets that bot's key to `1`.

---

## 3. Tier 0b — Zero-collateral Solana, EU/US VPS #2 (T+2 h)

Host: Frankfurt / Amsterdam / New York, **not Tokyo** (measure RTT to the RPC and Jito block engine first). Budget is not pinned in the repo: owner quote for VPS + private Solana RPC, plus ~0.5 SOL searcher float and the 0.2 SOL meme stake cap (1 SOL daily loss cap).

| Bot | Phase | Required RPC env (names) | Live path |
|---|---|---|---|
| `sol_jito_bot` | `WEEK_1_SOLANA` | `SOL_RPC_PRIMARY_URL`, `SOL_RPC_FALLBACK_URL`, `JITO_BLOCK_ENGINE_URL` | Refuses arming (dry-run scanner) |
| `meme_jito_bot` | `WEEK_1_SOLANA` | `MEME_JITO_RPC_URLS` | Shadow only, refuses arming |

```bash
node deploy/tomorrow_golive_launch.mjs --dry-run-manifest --host eu-us
APEX_FLEET_ONLY=sol_jito_bot,meme_jito_bot node deploy/fleet_supervisor.mjs --dry-run-plan
APEX_FLEET_ONLY=sol_jito_bot,meme_jito_bot node deploy/fleet_supervisor.mjs --run
```

---

## 4. Tier 1 — Cross-venue funding arb + profitable book families (T+4 h)

`CROSS_VENUE_FUNDING_ARB` on HL + Binance (or Bybit) through `apex/carry_exec/`:

| Item | Value |
|---|---|
| Day-1 pilot / ceiling | 5,000 USD / 30,000 USD total, split 50/50 across venues |
| Per-venue margin | ≤ 80 %, independent, no cross-venue netting |
| Margin defense | `GREEN` open · `AMBER` block openings · `RED` proportional two-leg trim · `BLACK` emergency reduce-only, HL short first |
| Funding stop | 0.40 %/h HL emergency stop |
| Production hard cap | 100,000 USD (`PRODUCTION_HARD_CAP_USDC`) |
| Env names (never values) | `APEX_BN_API_KEY`, `APEX_BN_API_SECRET` (withdrawals disabled), `APEX_PAIR_HL_AGENT_KEY` |
| Unblocks | Lane B PR promoting `carry_exec` to production, owner `ARMED` record (`cap_usdc`, `pair_cap_usdc`), Tokyo host |

HL-native launch-ready families (`HL_ORACLE_MARK_MEANREV`, `FACTOR_RV_DISPERSION`, `OI_CROWDING_SQUEEZE` today) wait for a Lane B PR that routes book families into a `MAINNET_RUNNERS` runner. Their Day-1 caps are per-ticket sub-limits inside the 30,000 USD core pilot (`30,000 × book size fraction`: 900–1,050 USD), not extra capital.

Profit extraction on every directional family: 50 % partial harvest at +220 bp, Chandelier trail (peak ≥ +150 bp, exit on a 45 bp giveback), breakeven lock (peak ≥ +75 bp, exit ≤ +15 bp), 30 % of net profit swept to the cash vault. Hedged legs skip partial harvest and the trail.

---

## 5. Tier 2 — Core HL mainnet + kill switch (T+6 h)

Track 2 ladder (`docs/TUESDAY_GO_LIVE_RUNBOOK.md` 2.3), each step approved by the owner naming the new `cap_usd`:

| Step | `cap_usd` | Earn it with |
|---|---|---|
| Pilot | 30,000 | All gates below + `ARM MAINNET $30,000` |
| Tier 2 | 60,000 | 7 clean days: no HALT/FLATTEN trip, ledger verifies, fills within paper TCA tolerance, stops reconciled |
| Tier 3 | 100,000 | 14 more clean days, DR1–DR8 re-run PASS, a rehearsed FLATTEN |

Hard ceiling 250,000 USD. **Step-down rules:** never raise the cap during a trip, a HALT or a stale clock; the 3 % day stop and 10 % max drawdown are sticky (HALT / FLATTEN; reductions and exchange stops are never blocked); never clear a tripped stop to resume.

ARM MAINNET checklist: fund the APEX unified-mode account (never the Intafaced builder address) → approve an HL agent wallet → owner signs off the **12 DR-required switches** (`FRESH_MID`, `EXIT_BAND`, `FUNDING_STOP_BY_LEVERAGE`, `TRANSFER_ADJUST`, `FOREIGN_WATERMARK`, `FOREIGN_HALT_REDUCE`, `FLATTEN_WITHOUT_HYPE`, `BAK_TRIP_STICKY`, `DAY_STOP_ACROSS_GAP`, `CARRY_NET_CAPS`, `CANONICAL_SPOT_ONLY`, `PARTIAL_ACCOUNT_READ`; all 21 ship `False`, Lane B PR) → `exch_stops=true` → align runner (mainnet config `stack_core` vs active testnet `stack_omni` today) → 24 h clean testnet soak → `python -m apex.live.mainnet --dry-run` (< 24 h) → `python -m apex.live.mainnet --check` → DR1–DR8 PASS → owner types `ARM MAINNET $30,000`.

Pending owner switches: weekend fade Step 1 (7 % → 25 %, then 50 % at 6 weeks and 100 % at 12 weeks; automatic step-down on two weeks below -2 % or drawdown above 10 %) and `carry_sameday`, both dedicated Lane B config PRs.

**Kill switch (test it before arming anything):**

| Scope | Action |
|---|---|
| Whole zero-collateral fleet, per VPS | Create `state/paper/GLOBAL_HALT`, or Telegram `/halt all` (`apex/telegram_killswitch_bot.py`, owner chat id only; env names `APEX_TELEGRAM_BOT_TOKEN`, `APEX_TELEGRAM_OWNER_CHAT_ID`) |
| One bot | `state/paper/<bot_id>/HALT` |
| Mainnet, no new openings | Control Center HALT or `state/mainnet/HALT` |
| Mainnet, get flat | Control Center FLATTEN or `state/mainnet/book/FLATTEN` |

---

## 6. T+24 h — MT5 demo and multi-chain expansion

- **MT5:** `mt5/APEX_Demo_ROC_Session_TripleSwap.mq5` on IC Markets / MetaQuotes **demo and tester only, never live** (`docs/MT5_DEMO_GOLIVE_RUNBOOK.md`). `MACRO_GOLD_SUPERATR` stays here.
- **Deribit:** R1 USD rate map recorder first (2 weeks, `apex/rates/usd_rate_map.py`), then R2 box-rate trial with a 4-leg cost model (`apex/strategies/synthetic_parity_arb.py`) and the wing-hedged cat-bond re-registration (`apex/vol_premium_catbond.py`). Offshore venue: cap counterparty exposure.
- **Weather:** Polymarket / Kalshi calibration (`apex/weather_markets.py`, `apex/prediction_weather_live_edge.py`) stays shadow; Kalshi needs a US entity and Polymarket has country limits.
- **Week-2 bots:** start the Sui / EVM keepers in dry-run with per-chain private RPCs once Day-1 telemetry is clean.

---

## 7. Launch sequence

| T | Step | Host | Requires owner |
|---|---|---|---|
| +0 h | Zero-collateral Tokyo: preflight, Day-1 trio, mev_bot soak starts | `TOKYO_VPS_1` | Yes |
| +2 h | Zero-collateral Solana (dry-run shadow) | `EU_US_VPS_2` | Yes |
| +4 h | Cross-venue funding arb pilot (after the carry_exec Lane B promotion) | `TOKYO_VPS_1` | Yes |
| +6 h | Core HL mainnet 30,000 USD pilot (`stack_core`) after DR gates | `TOKYO_VPS_1` | Yes |
| +24 h | MT5 demo, Week-2 bots dry-run, Deribit R1 recorder | both | Yes |
