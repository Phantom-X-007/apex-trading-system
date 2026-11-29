# APEX Global 15-Venue Exchange Reference Matrix & 12 Legal Cross-Exchange Structural Edges, Gaps & Loopholes Blueprint (Wave 32-B)

**Status:** Pure Lane A Research, Reference & Shadow Pricing Blueprint (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`). **NOT** merged into `docs/HL_EDGE.md`; authoritative trial count (`apex/trials.py:REGISTRY_TRIALS = 320`) remains unchanged until the code owner merges individual strategy registrations.

- **Implementation module:** `apex/cross_exchange_edge_loophole_matrix.py` (`schema = "apex.cross_exchange_edge_matrix.v1"`, ready for Control Center `v21.12.0`).
- **Verification suite:** `tests/test_wave32b_cross_exchange_edge_loophole_matrix.py`.
- **Constitutional & Zero-Trust Boundaries:**
  - **Hard Line 1 (Non-Negotiable):** Every edge in this manual is **100% legal and clean** — ZERO spoofing, ZERO wash trading, ZERO self-matching, ZERO oracle manipulation / Mango-style price pushing, ZERO bundled rug launches, ZERO non-public/leaked/insider feeds.
  - **Hard Line 2 (Owner Sovereignty):** Only **Haki** opens accounts, holds keys, funds wallets, approves builder fees, and arms live/mainnet execution. Every setup step below requires explicit owner execution.
  - **Permanent Protocol Hard-Blocks:**
    - **`Drift` is permanently hard-blocked** (`HARD_BLOCKED_VENUES = {"drift", "drift_v2", "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"}`) across all Solana DeFi routes, flash-loan providers, and yield rails.
    - **`IC Markets MT5 Live` is permanently hard-blocked** (`MT5_LIVE_FORBIDDEN = True`; owner decision 2026-11-28 permits **MT5 Demo ONLY**).
  - **Three-Plane Isolation:** Keep APEX's unified-mode trading accounts strictly isolated from Intafaced's standard-mode builder-fee address; APEX never reads individual customer orders or holds customer funds.
  - **Exact `decimal.Decimal` Arithmetic:** All fee, slippage, delay-buffer, funding, and financing spread calculations use isolated 50-digit `Decimal` math and fail closed on `float`, `bool`, `NaN`, `Inf`, stale quotes, or future timestamps.

---

## Part 1 — 15-Venue Global Exchange Reference Matrix

### 1.1 Institutional Summary Table

| # | Venue (`venue_id`) | Asset Classes | Base Maker / Taker (Best Rebate) | Funding / Carry Clock & Cap | Margin / PM | Co-Location Region | Status | Phase |
|---:|---|---|---|---|---|---|---|---|
| 1 | **Hyperliquid (HyperCore + HIP-3)** (`hyperliquid`) | Crypto perps, spot, `xyz:`/`io:` stock/commodity perps | `1.5 / 4.5 bp` (`-0.3 bp`); HIP-3 Growth `0.3 / 0.9 bp`; Spot `4.0 / 7.0 bp` (`2x` tier weight) | **1h continuous**; native cap `±0.50%/h` (`50 bp/h`, measured 2026-11-26), floor `0.00125%/h` | Unified Account Cross-Margin | **Tokyo** | `LIVE_PUBLIC_READY` | 1 |
| 2 | **Binance (USD-M + Spot + PM)** (`binance`) | USD-M perps, spot, delivery futures, options | `2.0 / 5.0 bp` (`-0.5 bp` VIP/MM; BNB 10% disc) | **8h** (`00/08/16 UTC`) default; dynamic shift to `4h`/`1h` after hitting cap (`GET /fapi/v1/fundingInfo`) | Portfolio Margin | **Tokyo** | `LIVE_PUBLIC_READY` | 1 |
| 3 | **Bybit (UTA)** (`bybit`) | Linear perps, spot, USDC options, inverse | `2.0 / 5.5 bp` (`-0.5 bp` Pro/MM) | **8h** default (`4h`/`2h`/`1h` overrides); extreme caps (`-2.00%/h` measured vs HL `-0.50%/h`) | UTA Unified Trading Account | **Singapore/Tokyo** | `ACCOUNT_SETUP_NEEDED` | 1 |
| 4 | **OKX (PM + Perps + Options)** (`okx`) | Linear perps (`ctVal`), spot, options, futures | `2.0 / 5.0 bp` (`-0.5 bp` VIP/MM) | **8h** default + per-instrument interval/cap overrides | Portfolio Margin | **Hong Kong/Tokyo** | `ACCOUNT_SETUP_NEEDED` | 1 |
| 5 | **Coinbase Advanced / Intl** (`coinbase`) | USD/USDC spot, Intl perps | `0.0 / 4.0 bp` Intl perp (`-0.3 bp`); Adv spot tiered | **1h** Intl perp; spot zero funding (institutional ETF Coinbase Premium) | Cross-Collateral Intl Perp | **US-East** | `ACCOUNT_SETUP_NEEDED` | 3 |
| 6 | **Upbit (KRW Spot)** (`upbit`) | KRW spot, BTC/USDT spot | `5.0 / 5.0 bp` (`0.0 bp`) | Spot-only; KRW capital controls create structural Kimchi Premium | Spot Fully Funded | **Seoul/Tokyo** | `ACCOUNT_SETUP_NEEDED` | 3 |
| 7 | **Deribit** (`deribit`) | European BTC/ETH/USDC options, perps, futures | Perp `1.5 / 3.5 bp` (`-0.5 bp`); Options `min(3.0 bp underlying, 12.5% premium)` | Perp **continuous accrual** (8h ref, `08:00 UTC` settle); Options Friday `08:00 UTC` expiry | Portfolio Margin (Offshore cap `<= 25%`) | **Amsterdam/London** | `ACCOUNT_SETUP_NEEDED` | 2 |
| 8 | **Interactive Brokers (IBKR)** (`ibkr`) | European SPX options, US equities, SGOV T-Bills, FX, futures | `~0.2 / 0.5 bp` eff. SPX box (`$0.65-$1.30/contract`) | European SPX Box implied USD rate `T-bill + 10–55 bp` (NY Fed avg `35 bp`); **American options forbidden** | Portfolio Margin (OCC-cleared) | **NY/NJ** | `ACCOUNT_SETUP_NEEDED` | 2 |
| 9 | **IC Markets MT5 (Demo Only!)** (`icmarkets_mt5_demo`) | FX, index, metals, energy CFDs (**DEMO ONLY**) | `$3.50/lot/side` (`~0.32 bp` EURUSD) + raw spread | Daily swap at `17:00 NY` (`22:00 UTC` winter / `21:00 UTC` summer); **Wednesday `cfd_triple_swap`** (`3x`) | Demo Isolated CFD (**Live Hard-Blocked**) | **London/NY** | `DEMO_READY` | 3 |
| 10 | **Polymarket & Kalshi** (`polymarket_kalshi`) | Weather buckets, macro/event binary contracts | Polymarket `0 bp` std CLOB; Kalshi `~5–20 bp` eff. per-contract | `$0/$1` fully collateralized expiry; Polymarket 5s dead-man heartbeat | Fully Collateralized Outcome | **US/EU** | `ACCOUNT_SETUP_NEEDED` | 2 |
| 11 | **Solana DeFi / Jito BAM** (`solana_defi_jito`) | Raydium, Orca, Meteora DLMM, PumpSwap, Kamino, MarginFi V2 | Pool `1–30 bp` + Jito BAM tip; MarginFi V2 `0 bp` flash; Kamino ceiling reserve fee | **200ms slots / 20ms Jito BAM auctions**; atomic 0-funding; **Drift permanently blocked!** | Zero-Cap Atomic Flash Loan | **Frankfurt/Amsterdam/NY** | `ZERO_CAP_WALLET_ONLY` | 1 |
| 12 | **Ethereum / Arbitrum / Base EVM** (`ethereum_l2_evm`) | UniV3/V4, Fluid, Curve, Aave V3, Morpho Blue, Euler V2 EVC, CoW, UniswapX, MEV-Share | Pool `1–30 bp`; Morpho Blue `0 bp` / Aave V3 `5 bp` flash | Single-tx atomic backruns & protocol liquidations (zero frontrun/sandwich) | Zero-Cap Atomic Flash Loan | **Frankfurt/US-East** | `ZERO_CAP_WALLET_ONLY` | 3 |
| 13 | **HyperEVM** (`hyperevm`) | ProjectX, HyperSwap V3, Nest, Ramses, Kitten, Hybra, Upheaval, WOOFi PMM | Pool `5–30 bp`; Morpho Blue `0 bp` / HyperLend `4 bp` flash | Synchronous `0x0000...0800` Precompile read + async `0x3333...3333` CoreWriter delay buffer; gas `<= 2.7M` | Zero-Cap Atomic Flash Loan | **Tokyo** | `ZERO_CAP_WALLET_ONLY` | 1 |
| 14 | **Sui DeFi** (`sui_defi`) | Cetus, Turbos, DeepBook V3, Navi, Scallop | Pool/CLOB `1–25 bp`; Navi/Scallop PTB flash `~3 bp` | Sub-second Mysticeti finality; zero-contract atomic PTB hot-potato flash loans | Zero-Cap Atomic Flash Loan | **Singapore/Tokyo** | `ZERO_CAP_WALLET_ONLY` | 3 |
| 15 | **Collateral / Yield Rails** (`collateral_yield_rails`) | SGOV T-Bills, sUSDe, wstETH, JitoSOL, HyperLend, Morpho, Kamino | SGOV `9 bp/yr` ER; `0–4 bp` mint/swap friction | Continuous T-Bill / LST / lending accrual backing margin sleeves; **Drift permanently blocked!** | Stacked Yield Collateral | **Global** | `ACCOUNT_SETUP_NEEDED` | 3 |

### 1.2 Exact Account Types, API Tiers & Security Hygiene to Open (Owner Checklist)

Every CEX / broker API key created by Haki MUST enforce **zero-trust API hygiene**:
1. **Withdrawals OFF** (hard disabled at exchange level; never grant transfer/withdrawal scope).
2. **Static VPS IP Allowlist** pinned to the regional server (also prevents OKX 14-day idle key expiry).
3. **Dedicated Sub-Accounts / Capped Hot Wallets** per desk (strict blast-radius isolation; never share APEX unified accounts with Intafaced builder-fee addresses).
4. **Never store keys in git, docs, logs, or snapshots** (local encrypted/0600 env outside repo only).

| Venue | Exact Account Type to Open | Target API Tier / Key Policy | Co-Location Node |
|---|---|---|---|
| **Hyperliquid** | Unified Account (`userAbstraction == "unifiedAccount"`) | Dedicated API Wallet (withdrawals impossible; mainnet remains disarmed until owner go) | Tokyo VPS (`<15 ms` RTT) |
| **Binance** | Portfolio Margin + USD-M Futures Sub-Account | Trade-only HMAC/Ed25519 API key, withdrawals OFF, Tokyo static IP; enable BNB fee discount | Tokyo VPS |
| **Bybit** | Unified Trading Account (UTA) Sub-Account | Trade-only API v5 key, withdrawals OFF, Singapore/Tokyo IP | Singapore / Tokyo VPS |
| **OKX** | Portfolio Margin Sub-Account | Trade-only v5 API key + passphrase, withdrawals OFF, static Tokyo/HK IP (unblocks local PC DNS issue) | Tokyo / Hong Kong VPS |
| **Deribit** | Portfolio Margin Sub-Account (USDC linear + coin options) | Sub-account scoped trade-only key, withdrawals OFF, Amsterdam/London IP; **cap offshore equity `<= 25%`** | Amsterdam / London VPS |
| **IBKR** | Portfolio Margin + Level 4 **European SPX** Options | Client Portal / TWS read-only data + strictly European SPX cash-settled options only (`AMERICAN` hard-blocked) | NY / NJ VPS |
| **Polymarket & Kalshi** | Dedicated Polygon hot wallet (Polymarket) + eligible entity RSA-PSS account (Kalshi) | Capped hot wallet + 5s heartbeat dead-man (Polymarket); RSA-PSS key (Kalshi); **never bypass geoblocks** | US / EU VPS |
| **Coinbase** | Coinbase Advanced + eligible International perp entity | Trade-only ECDSA API key, withdrawals OFF, US-East IP | US-East VPS |
| **Upbit** | Public KRW quote & official listing watcher first | Direct KRW spot requires Korean residency/KYC (flagged once); HL perp M8 leg requires **zero** Upbit account | Seoul / Tokyo VPS |
| **IC Markets MT5** | **IC Markets Demo Server ONLY** (`ICMarkets*-Demo*`) | Demo credentials only; `MT5_LIVE_FORBIDDEN = True` permanently enforced in code | London / NY VPS |
| **Solana / EVM / HyperEVM / Sui** | Gas-only dedicated hot wallets per chain | Helius LaserStream gRPC (Solana), private MEV-Share/backrun relays (EVM), dry-run simulation gates; **Drift blocked** | Frankfurt (Sol/EVM), Tokyo (HyperEVM), Singapore (Sui) |

---

## Part 2 — 12 Legal Cross-Exchange Structural Edges, Gaps & Loopholes (With Exact Breakeven Formulas)

All 12 evaluators are implemented in `CrossExchangeLoopholeScanner` (`apex/cross_exchange_edge_loophole_matrix.py`) with exact 50-digit `Decimal` accounting where `net_edge_bps == gross_edge_bps - all_in_cost_bps` and `sum(cost_breakdown_bps.values()) == all_in_cost_bps`.

### Edge 1 — `HL_1H_VS_CEX_8H_FUNDING_SCHEDULE_MISMATCH` (`H5 + H6`)
- **Venues:** `hyperliquid` × (`binance` | `bybit` | `okx`) | **Capital Tier:** `CROSS_MARGIN`
- **Structural Mechanism:** Hyperliquid averages and settles funding continuously every **1 hour**, whereas Binance/Bybit/OKX settle discretely on fixed **8h** (`00:00/08:00/16:00 UTC`) or dynamically shortened **4h/1h** schedules. Holding Leg A across the CEX discrete settlement stamp while hedging Leg B on HL off-schedule captures schedule-mismatch carry plus predictable settlement-hour hedge flow drift (`H5`).
- **Exact Breakeven Formula:**
  $$\left| F_{\text{CEX}} \cdot N_{\text{settle}} - F_{\text{HL,1h}} \cdot H_{\text{HL}} \right| + \text{drift}_{\text{H5}} \;>\; 2\,(f_{\text{HL}} + f_{\text{CEX}}) + 4\,\text{slip}_{\text{leg}} + \text{basis\_haircut} + \text{hurdle}_{5\text{bp}}$$
- **Hard Gates:** `cex_interval_hours in {1, 4, 8}`; `hl_hours_exposed > 0` (vetoes unhedged leg exposure).

### Edge 2 — `MAKER_ONLY_FUNDING_CAP_SNAPBACK` (`H7` — **ALO Maker-Only!**)
- **Venues:** `hyperliquid` × (`binance` | `bybit` | `okx`) | **Capital Tier:** `CROSS_MARGIN`
- **Structural Mechanism:** When extreme perp demand pins Hyperliquid at its measured native `±0.50%/h` (`50 bp/h`) funding cap while Binance/Bybit move higher, the HL perp stays dislocated from spot/CEX until cap pressure releases.
- **W28-C Empirical Ablation Lock:** Wave 28-C proved on 973 days of real HL/Binance data that **daily taker H7 bled `-2.8909` Sharpe** (`714.32 bp` of 4-leg taker+slippage drag across 506 entries). Therefore **taker/IOC execution is permanently vetoed (`H7_TAKER_FORBIDDEN_W28C_ABLATION`)**; ONLY post-only `ALO_MAKER` orders pass!
- **Exact Breakeven Formula:**
  $$0.60 \cdot \left|\text{premium}_{\text{res}}\right| + \text{carry} + 2\,(\text{rebate}_{\text{HL}} + \text{rebate}_{\text{CEX}}) \;>\; 2\,(f_{\text{HL,maker}} + f_{\text{CEX,maker}}) + \text{adverse\_sel} + \text{reprice\_lat} + 5\text{ bp}$$
- **Hard Gates:** `execution_mode == "ALO_MAKER"` and `is_maker_only is True`; NOT pinned/accelerating (`not (|F_last| >= 45 bp/h and |F_last| >= |F_prev|)` else `H7_WAIT_FOR_CAP_RELEASE`); `|residual_premium_bps| >= 25 bp`.

### Edge 3 — `HL_CANCEL_PRIORITY_VS_BINANCE_LEAD_LAG` (`C243 + H3`)
- **Venues:** `hyperliquid` × `binance` | **Capital Tier:** `CROSS_MARGIN`
- **Structural Mechanism:** Hyperliquid's L1 executes **cancels ahead of new taker orders in the same block** (absolute Cancel-Priority). Pairing a Tokyo-co-located (`<= 40 ms` RTT) two-sided ALO market maker on HL with Binance USD-M lead-lag ticks (`C243`) grants a free cancel option against toxic flow while capturing spread + rebates (`H3`).
- **Exact Breakeven Formula:**
  $$\text{half\_spread} + \alpha_{\text{lead\_lag}} + \max(0, -f_{\text{maker}}) \;>\; \max(0, f_{\text{maker}}) + \text{toxic}_{\text{raw}}\,(1 - s_{\text{cancel}}) + c_{\text{inv\_hedge}} + 0.5\text{ bp}$$
- **Hard Gates:** `tokyo_rtt_ms <= 40 ms` (else `LATENCY_EXCEEDS_CANCEL_PRIORITY_WINDOW`); `is_two_sided_post_only is True`; `no_wash_self_match is True` (Hard Line 1).

### Edge 4 — `HIP3_GROWTH_MODE_AND_SPOT_2X_FEE_TIER_FARM`
- **Venues:** `hyperliquid` | **Capital Tier:** `STACKED_COLLATERAL`
- **Structural Mechanism:** Combines (1) HIP-3 Growth Mode's **90% fee reduction** (`0.3 bp` maker / `0.9 bp` taker vs `3.0 / 9.0 bp` standard) with (2) HyperCore Spot's **2x volume multiplier** (`V_eff = V_perp + 2 * V_spot`) to climb fee tiers toward `0.0 bp` and **negative maker rebates (`-0.2` to `-0.3 bp`)** using **strictly genuine economic spot/perp basis flow** (ZERO wash trading!).
- **Exact Breakeven Formula:**
  $$\Delta f_{\text{HIP3\_90\%}} + \left(1.5\text{ bp} - f_{\text{tier\_maker}}(V_{\text{perp}} + 2\,V_{\text{spot}})\right) \;>\; f_{\text{HIP3\_eff}} + c_{\text{spot\_basis\_amortized}} + 0.5\text{ bp}$$
- **Hard Gates:** `genuine_economic_flow is True` (any fake/wash volume farming raises `HardLine1ViolationError`).

### Edge 5 — `SPX_DERIBIT_BOX_TO_CARRY_FINANCING_SPREAD` (`R1 + R2 + R3`)
- **Venues:** (`ibkr` | `deribit`) × (`hyperliquid` | `binance` | `collateral_yield_rails`) | **Capital Tier:** `STACKED_COLLATERAL`
- **Structural Mechanism:** Sell a 4-leg **European-only** SPX Box Spread on IBKR (`T-bill + 10–55 bp`) or linear USDC Deribit Box Spread to lock fixed-rate USD financing and deploy into proven positive-carry sleeves.
- **Exact Breakeven Formula (Annualized `bp/yr`):**
  $$\left(Y_{\text{carry}} - R_{\text{box}}\right) - \left(c_{\text{4leg\_cross}} + c_{\text{opt\_comm}} + c_{\text{haircut}}\right) \;>\; \mathbf{200\text{ bp/yr}}$$
- **Hard Gates:**
  1. `exercise_style == "EUROPEAN"` (American options rejected: `AMERICAN_OPTION_ASSIGNMENT_RISK`).
  2. Strict `net_edge_bps > 200 bp/yr` (`<= 200 bp` vetoed: `R2_NET_SPREAD_AT_OR_BELOW_200BP_GATE`).
  3. Box-stress regime gate: `box_rate - tbill < 100 bp` (else `BOX_STRESS_DELEVERAGE_ACTIVE`).
  4. `borrowed_to_equity_ratio <= 0.50` (`R3_BORROW_EXCEEDS_50PCT_EQUITY_CAP`).
  5. If `box_venue == "deribit"`: `offshore_equity_frac <= 0.25` (`DERIBIT_OFFSHORE_EQUITY_CAP_EXCEEDED`).

### Edge 6 — `DERIBIT_FRIDAY_GAMMA_PIN_AND_WING_VRP_VS_HL_PERP` (`H12 + vol_premium`)
- **Venues:** `deribit` × `hyperliquid` | **Capital Tier:** `CROSS_MARGIN`
- **Structural Mechanism:** Harvests Deribit's Friday `08:00 UTC` dealer gamma-pin pull (`H12`) and implied-minus-realized Variance Risk Premium (`vol_premium`) **strictly with a protective long OTM wing hedge** and calm BTC-MA200 / box-stress regime gate (curing study #118's unhedged 22.3% tail drawdown).
- **Exact Breakeven Formula:**
  $$\text{VRP}_{\text{bps}} + \text{gamma\_pin}_{\text{bps}} \;>\; c_{\text{wing\_hedge}} + \min(3.0\text{ bp},\; 0.125 \cdot \text{prem}_{\text{bps}}) + f_{\text{HL\_hedge}} + \text{slip} + 5\text{ bp}$$
- **Hard Gates:** `wing_hedge_attached is True` (`UNHEDGED_SHORT_VOL_FORBIDDEN`); `btc_above_ma200 is True` and `box_stress_bps < 100 bp` (`VOL_REGIME_GATE_BLOCKED`).

### Edge 7 — `HL_XYZ_24_7_OVERNIGHT_WEEKEND_VS_CLOSED_US_CASH` (`S1 + unfiltered weekend_fade`)
- **Venues:** `hyperliquid` (+ `ibkr` / `icmarkets_mt5_demo` benchmark) | **Capital Tier:** `DIRECTIONAL`
- **Structural Mechanism:** Trades Hyperliquid's 24/7 `xyz:` US stock & index builder perps while NYSE/NASDAQ cash is shut (`S1` overnight tug-of-war 16:00–09:30 ET + **unfiltered `weekend_fade`** Friday 20:00 UTC → Monday 04:00 UTC). Honors **W28-C Study 2's honest result** (`+2.38` Full / `+3.30` OOS Sharpe, `4.05%` MaxDD unfiltered): NO discretionary pre-entry stress filter that weakened OOS performance!
- **Exact Breakeven Formula:**
  $$\begin{cases} |\text{wknd\_move}| \cdot \text{rev\_frac} & \text{(Weekend Fade, }|\text{move}|\ge 100\text{ bp)} \\ \text{overnight\_drift} & \text{(S1 Overnight)} \end{cases} + \max(0, -F) \;>\; 2\,f_{\text{xyz}} + m_{\text{slip}}\,\text{slip}_{\text{tier}} + \max(0, F) + 5\text{ bp}$$
  where `m_slip = 3` for weekend fade (`2x` thin Sunday entry + `1x` Monday exit) and `2` for regular overnight, `f_xyz = 0.9/0.3 bp` in Growth Mode (`9.0/3.0 bp` standard), and `slip_tier in {1.0, 3.0, 8.0} bp`.
- **Hard Gates:** Any `mt5_account_mode != "DEMO"` raises `MT5LiveBlockedError`.

### Edge 8 — `UPBIT_KIMCHI_AND_CEX_LISTING_POP_BRIDGE` (`H13 + M8`)
- **Venues:** (`upbit` | `binance` | `coinbase`) × (`hyperliquid` | `binance`) | **Capital Tier:** `DIRECTIONAL` (`M8`) / `CROSS_MARGIN` (`H13`)
- **Structural Mechanism:** Captures KRW Kimchi Premium dislocations (`H13`) and immediate opening inflow pops after **public official** Upbit/Binance/Coinbase listing announcements (`M8`), pricing realistic reaction-latency alpha decay.
- **Exact Breakeven Formula:**
  $$\text{gross\_dislocation} \;>\; f_{\text{exec}} + \text{slip} + \left(\text{decay}_{\text{bp/s}} \cdot \frac{\text{delay}_{\text{ms}}}{1000}\right) + c_{\text{FX\_KRW}} + 15\text{ bp}$$
- **Hard Gates:** `source_visibility == "PUBLIC_OFFICIAL"` & `is_publicly_verifiable is True` (Hard Line 1); `reaction_delay_ms <= max_reaction_delay_ms` (`LISTING_REACTION_TOO_SLOW`).

### Edge 9 — `CEX_SPOT_DELIST_FORCED_SELL_VS_HL_PERP` (`H10`)
- **Venues:** (`binance` | `okx` | `bybit` | `coinbase`) × `hyperliquid` | **Capital Tier:** `DIRECTIONAL`
- **Structural Mechanism:** Distinct from the closed futures-delist study (`HL_EDGE 140`, which earned nothing): shorts an active Hyperliquid perp against forced retail spot liquidation following an official CEX **spot** delisting notice.
- **Exact Breakeven Formula:**
  $$\text{forced\_sell\_drop} + \max(0, F_{\text{hr}})\cdot H \;>\; 2\,(4.5\text{ bp}) + \text{slip} + \max(0, -F_{\text{hr}})\cdot H + \text{squeeze\_buf} + 15\text{ bp}$$
- **Hard Gates:** `delist_market_type == "SPOT"` (futures delists vetoed: `H10_FUTURES_DELIST_CLOSED_HL_EDGE_140`); `hl_perp_still_active is True`; `hl_short_funding_rate_bps_hr > -25 bp/h` (`H10_CROWDED_SHORT_SQUEEZE_RISK`).

### Edge 10 — `HYPEREVM_COREWRITER_DELAY_BUFFERED_ARB`
- **Venues:** `hyperevm` × `hyperliquid` | **Capital Tier:** `ZERO_CAP_FLASH`
- **Structural Mechanism:** Pairs synchronous HyperCore L1 reads via **Precompile `0x0000...0800`** with asynchronous **CoreWriter `0x3333...3333`** settlement and `0 bp` Morpho Blue (`4 bp` HyperLend) flash loans, strictly deducting the exact volatility-scaled async delay-option adverse-drift buffer.
- **Exact Breakeven Formula:**
  $$\text{gross\_spread} \;>\; f_{\text{AMM}} + f_{\text{Core}} + \text{slip}_{\text{L2}} + f_{\text{flash}} + c_{\text{gas}} + \underbrace{z_{\text{adv}}\,\sigma_{\text{ann}}\,\sqrt{\frac{\text{delay}_{\text{s}}}{31{,}536{,}000}}\cdot 10{,}000}_{\text{CoreWriter delay-option buffer (bp)}} + 3\text{ bp}$$
- **Hard Gates:** `corewriter_delay_ms <= 10,000 ms` (`COREWRITER_DELAY_EXCEEDS_CAP`); `tx_gas_units <= 2,700,000` (`HYPEREVM_SMALL_BLOCK_GAS_EXCEEDED`); `gross_spread > delay_buffer_bps` (`COREWRITER_DELAY_BUFFER_EXCEEDS_GROSS_SPREAD`).

### Edge 11 — `CROSS_CHAIN_BRIDGE_CONGESTION_INVENTORY_GAP` (`H15`)
- **Venues:** `solana_defi_jito` × `ethereum_l2_evm` × `hyperevm` × `sui_defi` × `hyperliquid` | **Capital Tier:** `ZERO_CAP_FLASH` / `STACKED_COLLATERAL`
- **Structural Mechanism:** Captures cross-chain canonical token & stablecoin price decoupling during bridge congestion via pre-positioned dual inventory or atomic flash loans (`MarginFi V2` `0 bp`, `Morpho Blue` `0 bp`, `Kamino` decoded reserve ceiling, `Sui PTB` `3 bp`), zeroing bridge-in-flight directional risk.
- **Exact Breakeven Formula:**
  $$\text{gross\_gap} \;>\; f_{\text{A}} + f_{\text{B}} + \text{slip} + f_{\text{flash}} + f_{\text{bridge}} + c_{\text{gas+Jito}} + R_{\text{cap}}\cdot\frac{\text{delay}_{\text{min}}}{525{,}600} + 5\text{ bp}$$
- **Hard Gates:**
  1. **Drift permanently hard-blocked** (`HardBlockedVenueError` on any Drift identifier).
  2. **Kamino `0 bp` unverified refusal:** explicit `flash_fee_bps == 0` on `kamino` without a decoded on-chain reserve is vetoed (`KAMINO_ZERO_FLASH_FEE_UNVERIFIED`); `0 bp` on Solana is reserved for verified `marginfi_v2` (or decoded Kamino `flash_loan_fee_sf == 0`).
  3. **Paused bridge fail-closed:** `bridge_paused is True` vetoed (`BRIDGE_PAUSED_FAIL_CLOSED`).

### Edge 12 — `GROUND_TRUTH_PUBLIC_FEED_VS_PREDICTION_AND_UNLOCK_PERP` (`I2 + H16 + G2/M10`)
- **Venues:** `polymarket_kalshi` (I2/H16) or `hyperliquid` × `binance` (G2/M10) | **Capital Tier:** `DIRECTIONAL`
- **Structural Mechanism:** Trades strictly **public, verifiable** ground-truth feeds faster/more accurately than retail: free NOAA GFS/NBM & ECMWF weather ensembles (`I2`), official weather/macro/results pages (`H16`), and public on-chain team/VC unlock transfers to CEXs (`G2/M10`).
- **Exact Breakeven Formula:**
  - Prediction/Weather: $(p_{\text{model}} - p_{\text{ask}})\cdot 10{,}000 \;>\; f_{\text{venue}} + \text{slip} + \text{calibration\_haircut} + c_{\text{capital\_lock}} + 50\text{ bp}$
  - Unlock Short: $\text{expected\_unlock\_drop} \;>\; 2\,f_{\text{HL}} + \text{slip} + \text{stop\_haircut} + \text{funding\_drag} + 50\text{ bp}$
- **Hard Gates:** `source_visibility == "PUBLIC_OFFICIAL"` and `is_publicly_verifiable is True` (Hard Line 1; any non-public/leaked source raises `HardLine1ViolationError`).

---

## Part 3 — Prioritized 3-Phase Exchange Setup & Co-Location Blueprint (For Haki)

Computed deterministically by `build_exchange_setup_blueprint()` over the offline reference benchmark (`total_unlockable_net_bps_yr = 20,765.98 bp/yr` across all 12 edges):

### Phase 1: Immediate Tokyo HL + Binance/Bybit/OKX + Solana Frankfurt VPS (`14,163.98 bp/yr` phase subtotal)
1. **`P1_TOKYO_HL_HYPEREVM_VPS` (Global ROI Rank #1 — `8,291.70 bp/yr` | `4h` effort | `2,072.92 bp/yr/hr` | Region: `Tokyo`)**
   - Unlocks `hyperliquid`, `hyperevm` -> Edges: `C243+H3`, `HIP-3 Growth + Spot 2x`, `S1 + Unfiltered Weekend Fade`, `HyperEVM CoreWriter Delay-Buffered Arb`.
   - Action: Provision Tokyo VPS (`<15 ms` RTT), verify HL Unified Account, attach gas-only HyperEVM wallet (mainnet remains disarmed until owner go).
   - *Risk flag (once):* Mainnet arming & key custody are owner-only (Hard Line 2); CoreWriter carries async settlement drift.
2. **`P1_CEX_TRIAD_BINANCE_BYBIT_OKX` (Global ROI Rank #2 — `4,194.00 bp/yr` | `6h` effort | `699.00 bp/yr/hr` | Region: `Tokyo/Singapore/Hong Kong`)**
   - Unlocks `binance`, `bybit`, `okx` -> Edges: `H5+H6` schedule mismatch, `H7` ALO maker-only snapback, `H10` CEX spot delistings.
   - Action: Open trade-only API keys (withdrawals OFF, Tokyo static IP allowlist) on Binance PM, Bybit UTA, and OKX PM; run OKX/Bybit funding recorders from Tokyo VPS (bypasses PC DNS block).
   - *Risk flag (once):* Offshore CEX custody & KYC apply; enforce per-venue equity caps and withdrawals OFF.
3. **`P1_SOLANA_FRANKFURT_JITO_VPS` (Global ROI Rank #8 — `1,678.28 bp/yr` | `5h` effort | `335.66 bp/yr/hr` | Region: `Frankfurt/Amsterdam/NY`)**
   - Unlocks `solana_defi_jito` -> Edge: `H15` cross-chain bridge congestion + zero-cap Solana speed stack.
   - Action: Provision Frankfurt/Amsterdam VPS (**NOT Tokyo**), connect Helius LaserStream gRPC + Jito BAM, fund capped gas-only SOL hot wallet; verify MarginFi V2 `0 bp` & Kamino ceiling fees; keep **Drift permanently blocked**.
   - *Risk flag (once):* Hot Solana keypair carries custody risk; tightly cap balance and never touch Drift.

### Phase 2: Deribit + IBKR Box + Polymarket (`4,370.00 bp/yr` phase subtotal)
4. **`P2_DERIBIT_OPTIONS_GAMMA_VRP` (Global ROI Rank #6 — `2,210.00 bp/yr` | `5h` effort | `442.00 bp/yr/hr` | Region: `Amsterdam/London`)**
   - Unlocks `deribit` -> Edges: `H12` Friday `08:00 UTC` gamma pin + wing-hedged `vol_premium`, Deribit crypto box spreads.
   - Action: Open Deribit Portfolio Margin sub-account (trade-only, withdrawals OFF, IP allowlist); enforce mandatory OTM tail wing hedge + BTC-MA200/box-stress gate + `<= 25%` offshore equity cap.
   - *Risk flag (once):* Deribit is offshore and not OCC-cleared; cap allocation `<= 25%` and require wing hedges.
5. **`P2_POLYMARKET_KALSHI_WEATHER` (Global ROI Rank #7 — `2,160.00 bp/yr` | `6h` effort | `360.00 bp/yr/hr` | Region: `US/EU`)**
   - Unlocks `polymarket_kalshi` -> Edges: `I2` Weather Markets (NOAA/ECMWF) + `H16` slow public prediction markets.
   - Action: Dedicated capped Polygon hot wallet (5s heartbeat dead-man) + entity-eligible Kalshi RSA-PSS credentials; run free NOAA GFS/NBM + ECMWF archivers.
   - *Risk flag (once):* Jurisdiction/geoblock limits apply (Kalshi US entity / Polymarket restricted countries); never circumvent geoblocks; `PUBLIC_OFFICIAL` data only.
6. **`P2_IBKR_EUROPEAN_SPX_BOX` (Global ROI Rank #9 — `910.00 bp/yr` net financing spread | `8h` effort | `113.75 bp/yr/hr` | Region: `NY/NJ`)**
   - Unlocks `ibkr` -> Edge: `R1+R2+R3` European SPX Box Spread financing (`T-bill + 10–55 bp`, `> 200 bp` net gate) + SGOV T-Bill collateral + US cash open/close prints.
   - Action: Approve IBKR Portfolio Margin + Level 4 European SPX options (**American options hard-blocked**); run R1 rate map 2 weeks before R2/R3; cap borrow `<= 50%` sleeve equity.
   - *Risk flag (once):* Margin call risk if collateral falls; strictly European cash-settled SPX boxes only.

### Phase 3: Upbit/Coinbase + IC Markets MT5 Demo + Sui/EVM Expansion (`7,442.28 bp/yr` phase subtotal)
7. **`P3_ICMARKETS_MT5_DEMO_DESKS` (Global ROI Rank #3 — `2,622.00 bp/yr` benchmarked | `3h` effort | `874.00 bp/yr/hr` | Region: `London/NY`)**
   - Unlocks `icmarkets_mt5_demo` -> Companion TradFi demo forward record for `S1/S2`, `V1` ROC-reset, and Wednesday `cfd_triple_swap`.
   - Action: Attach verified IC Markets Demo server ONLY (`MT5_LIVE_FORBIDDEN = True`).
   - *Risk flag (once):* Live MT5 remains hard-blocked unless owner grants separate explicit approval.
8. **`P3_EVM_SUI_YIELD_STACKING` (Global ROI Rank #4 — `2,588.28 bp/yr` | `8h` effort | `323.54 bp/yr/hr` | Region: `Frankfurt/Singapore/Global`)**
   - Unlocks `ethereum_l2_evm`, `sui_defi`, `collateral_yield_rails` -> Zero-cap EVM/Sui PTB arbs + SGOV/sUSDe/wstETH/JitoSOL/HyperLend/Morpho/Kamino collateral yield stacking.
   - Action: Deploy gas-only wallets on Eth/Arb/Base & Sui; activate yield-bearing collateral whitelist with **Drift permanently excluded**.
   - *Risk flag (once):* Smart-contract & LST depeg risk; enforce verified redemption paths and permanent Drift exclusion.
9. **`P3_UPBIT_COINBASE_CATALYST_BRIDGE` (Global ROI Rank #5 — `2,232.00 bp/yr` | `6h` effort | `372.00 bp/yr/hr` | Region: `Seoul/US-East`)**
   - Unlocks `upbit`, `coinbase` -> `H13` Kimchi Premium + `M8` official listing pops + Coinbase Premium gauge.
   - Action: Wire public Upbit KRW quote & official announcement feeds immediately (zero residency needed for HL perp M8 leg); open Coinbase Advanced / eligible International ECDSA trade-only key.
   - *Risk flag (once):* Direct Upbit KRW spot trading requires Korean residency/KYC; M8 HL-perp leg trades public announcements only.

---

## Part 4 — Viewer-Safe Telemetry Contract (`apex.cross_exchange_edge_matrix.v1`)

`build_cross_exchange_edge_matrix_snapshot(market_quotes=None)` emits a deterministic, RFC-8259 strict JSON payload ready for **Control Center `v21.12.0`**:
- **Schema:** `"apex.cross_exchange_edge_matrix.v1"`
- **Tamper-Evident Seal:** Canonical sorted-key SHA-256 in `"snapshot_sha256"`, verified via constant-time `hmac.compare_digest` (`verify_snapshot_integrity`).
- **Zero-Trust Guarantees:**
  - Zero raw Python `float`s (exact decimal strings + exact `int`s only).
  - Zero secrets, API keys, passwords, mnemonics, or customer-order keys (`find_viewer_safety_violations` == `[]` and `apex.onchain_flow_engine.viewer_safe_violations` == `[]`).
  - Zero external URLs (`http://`, `https://`, `ws://`, `wss://`).
  - Zero unmasked `0x` 40-hex EVM addresses or raw Solana base58 program/wallet addresses (HyperEVM markers stay `0x0000...0800` / `0x3333...3333` and blocked Drift program displays as `dRif...33UH`).
