# Event & Structural-Flow Alpha Engine — Pre-Registration Mathematical Specification

**Status:** DRAFT pre-registration specification only. **NOT** merged into `docs/HL_EDGE.md`; firm trial count (`apex/trials.py:REGISTRY_TRIALS = 320`) is unchanged; zero runs on live or archival market data; zero live order paths (`order_path == "none"` on all non-Hyperliquid venues per `apex/venue_profiles.py`).

- **Implementation target:** [`apex/strategies/event_structural_alpha.py`](../../apex/strategies/event_structural_alpha.py) (pure causal Python: stdlib + `numpy` + `pandas` only; zero I/O, zero network, zero keys/signing; JSON-safe outputs).
- **Verification suite:** [`tests/test_event_structural_alpha.py`](../../tests/test_event_structural_alpha.py).

---

## 0. Ground-Truth Venue, Clock, Sign, and Risk Contracts

Every constant, timestamp convention, and risk guardrail below is inherited directly from `docs/GROUND_TRUTH.md` (§0, §1.1–§1.2, §2, §4, §5, §6):

| Parameter / Rule | Value in APEX | Source |
|---|---|---|
| Time zone everywhere | Naive UTC | `GROUND_TRUTH.md` preamble |
| Bar timestamp label & closed-bar rule | Open time $t$; usable only after close $t + \Delta t$; executed on bar $t+1$ (`held = w.shift(1)`) | `GROUND_TRUTH.md §2` |
| Funding sign convention | Positive rate $\implies$ **longs pay** `rate * notional`, **shorts receive** | `GROUND_TRUTH.md §1.1` |
| Hyperliquid funding clock & bounds | 1 h every whole UTC hour; floor $0.00125\%/\text{h}$ ($10.95\%/\text{yr}$); emergency rate $1\%/\text{h}$; cap $4\%/\text{h}$ | `GROUND_TRUTH.md §1.1` |
| CEX (Binance / Bybit / OKX) default funding clock | 8 h at `00:00`, `08:00`, `16:00` UTC (Binance dynamically switches capped symbols to 4 h / 1 h; read `/fapi/v1/fundingInfo` before live use) | `GROUND_TRUTH.md §1.2` |
| Cross-venue rate comparison rule | Never compare raw per-interval rates across different clocks; annualise on each venue's own clock: $A_v = r_v \cdot (24/h_v) \cdot 365$ | `GROUND_TRUTH.md §1.2` |
| Hyperliquid perp fees (base tier, unverified) | Taker $4.5\text{ bp}$ / Maker $1.5\text{ bp}$ per side | `GROUND_TRUTH.md §1.1` |
| Hyperliquid backtest slippage | $2.0\text{ bp}$ per side on top-10 liquid coins (BTC); $6.0\text{ bp}$ per side on smaller alts | `GROUND_TRUTH.md §1.1` |
| Delisting exit penalty | $100\text{ bp}$ on causal forced exit when price disappears | `apex/strategies/funding_persistence.py` |
| Mainnet pilot risk caps | Gross $\le 2.0\times$, single coin $\le 5\%$ (`0.05`), max DD $10\%$, day loss $3\%$ | `GROUND_TRUTH.md §4` |

---

## 1. Pillar 1 — Cross-Venue Funding-Clock Settlement Micro-Cycle

**Function:** `score_funding_clock_cycle(funding_8h, funding_1h, minutes_to_8h_settle, expected_snapback_frac=0.65, roundtrip_cost_bp=12.0)`

### 1.1 Structural Mechanism & Counterparty

Major centralized exchanges (Binance, Bybit, OKX) settle discrete 8-hour perpetual funding instantaneously at `00:00`, `08:00`, and `16:00` UTC, whereas Hyperliquid settles funding continuously every whole UTC hour (`interval_h = 1`). When retail directional leverage pushes the 8-hour venue's upcoming print $f_{8h}$ far from zero, two recurring mechanical flows arise around the 8-hour settlement boundary $T_{\text{settle}}$:

1. **Pre-Settlement Capture (`pre_settle`, $0 < m \le 60$ min before $T_{\text{settle}}$):**
   - Direction on the 8h venue that collects the discrete print:
     $$s_{\text{cap}} = \begin{cases} -1 \text{ (SHORT 8h / LONG 1h)}, & f_{8h} > 0, \\ +1 \text{ (LONG 8h / SHORT 1h)}, & f_{8h} < 0, \\ 0, & f_{8h} = 0. \end{cases}$$
   - Entering $m = \text{minutes\_to\_8h\_settle} \in (0, 60]$ before $T_{\text{settle}}$ and exiting shortly after $T_{\text{settle}}$ crosses $n_{1h} = \max(1, \lceil m / 60 \rceil)$ hourly settlements on the 1h hedge venue (per `GROUND_TRUTH.md §2`, the settlement at the entry instant is not paid; settlements in $(t_{\text{entry}}, t_{\text{exit}}]$ are paid).
   - **Expected funding capture (bp):**
     $$F_{\text{cap,bp}} = s_{\text{cap}} \cdot \left(n_{1h} f_{1h} - f_{8h}\right) \times 10^4.$$
     Check signs: if $f_{8h} = +50\text{ bp}$ and $f_{1h} = +5\text{ bp}$ with $n_{1h} = 1$, $s_{\text{cap}} = -1$ (short 8h receives $+50\text{ bp}$, long 1h pays $5\text{ bp}$), yielding $F_{\text{cap,bp}} = +45\text{ bp}$.
   - **Predicted ex-funding price snap-back (bp):**
     Like an equity going ex-dividend, the 8h perp snaps against the funding collector at $T_{\text{settle}}$ while the 1h perp exhibits a smaller 1h ex-funding jump. Letting $\lambda_{\text{snap}} = \text{expected\_snapback\_frac} \ge 0$ (default $0.65$):
     $$S_{\text{bp}} = \lambda_{\text{snap}} \cdot \max\!\Big(0,\; (-s_{\text{cap}}) \cdot (f_{8h} - f_{1h}) \times 10^4\Big).$$
   - **Net expected edge (bp):**
     $$E_{\text{net,bp}}^{\text{pre}} = F_{\text{cap,bp}} - S_{\text{bp}} - C_{\text{rt,bp}},$$
     where $C_{\text{rt,bp}} = \text{roundtrip\_cost\_bp} \ge 0$ (default $12.0\text{ bp}$ representing maker/taker fees + spread across entry and exit).
   - **Strict entry gate:**
     $$\text{take\_trade} = \mathbb{I}\!\left[F_{\text{cap,bp}} > 0 \;\land\; E_{\text{net,bp}}^{\text{pre}} > 0\right].$$
     Whenever snap-back plus round-trip fees + spread exceed funding capture ($E_{\text{net,bp}}^{\text{pre}} \le 0$), the trade is **strictly rejected** (`take_trade = False`, `direction = 0`).

2. **Post-Settlement Snap-Back Reversal (`post_settle`, $m \in [-30, 0]$ or $m \in [450, 480]$):**
   - Let elapsed minutes since the most recent 8h settlement be $e = -m$ (when $m \in [-30, 0]$) or $e = 480 - m$ (when $m \in [450, 480]$), with $e \in [0, 30]$.
   - Because the 8h print has already settled ($F_{\text{cap,bp}} = 0$), crowded funding farmers immediately unwind their 8h positions, pushing the 8h perp back toward the 1h perp/spot in direction $s_{\text{rev}} = -s_{\text{cap}} = \operatorname{sign}(f_{8h})$.
   - With linear snap-back decay $\delta(e) = \max(0, 1 - e / 30)$:
     $$S_{\text{bp}}^{\text{post}} = \delta(e) \cdot \lambda_{\text{snap}} \cdot \max\!\Big(0,\; s_{\text{rev}} \cdot (f_{8h} - f_{1h}) \times 10^4\Big), \qquad E_{\text{net,bp}}^{\text{post}} = S_{\text{bp}}^{\text{post}} - C_{\text{rt,bp}}.$$
   - **Strict entry gate:** `take_trade = True` iff $S_{\text{bp}}^{\text{post}} > 0$ and $E_{\text{net,bp}}^{\text{post}} > 0$.

3. **Inactive Zone ($60 < m < 450$):**
   - Outside both the 60-minute pre-settlement and 30-minute post-settlement micro-cycle windows: strictly flat (`take_trade = False`, `direction = 0`, `reject_reason = "outside_settlement_window"`).

4. **Annualised Diagnostics (Clock-Consistent):**
   - Always reports $A_{8h} = f_{8h} \cdot 3 \cdot 365$, $A_{1h} = f_{1h} \cdot 24 \cdot 365$, and $A_{8h} - A_{1h}$ per `GROUND_TRUTH.md §1.2`.

---

## 2. Pillar 2 — New-Listing Perpetual Basis & Funding Convergence (`T+0h` to `T+72h`)

**Function:** `score_new_listing_convergence(perp_px, spot_px, funding_1h, hours_since_listing, book_depth_usd, spread_bp, config=None)`

### 2.1 Structural Mechanism & Counterparty

On newly listed Hyperliquid native, HIP-3 builder, or CEX perpetual contracts during $h \in [0, 72]$ hours post-launch, spot inventory is fragmented across bridges/exchanges while speculative leverage (or airdrop hedging) pushes the perpetual far away from spot and drives funding spikes toward venue caps. As market makers bridge spot inventory over the first 72 hours, the basis compresses toward zero and hourly funding decays.

### 2.2 Mandatory Anti-Manipulation & Liquidity Gates (Hard Reject)

Micro-cap launches are vulnerable to illiquid short squeezes and thin-book oracle manipulation. A listing is **hard-rejected** (`weight = 0.0`, `direction = 0`, `take_trade = False`) if **any** of the following fail:

1. **Listing window:** $h_{\text{elapsed}} \notin [H_{\text{start}}, H_{\text{max}}]$ (default $[0.0, 72.0]$ hours).
2. **Minimum L2 book depth:** $\text{book\_depth\_usd} < D_{\min}$ (default $\$250{,}000$).
3. **Maximum bid-ask spread:** $\text{spread\_bp} > \text{spread}_{\max}$ (default $35.0\text{ bp}$).
4. **Squeeze / manipulation cap:** $|f_{1h}| > f_{\max}$ (default $0.01 = 100\text{ bp/h}$, matching `EMERGENCY_RATE` in `GROUND_TRUTH.md §1.1`) OR $|b| > b_{\max}$ (default $0.15 = 15\%$).

### 2.3 Convergence Edge, Squeeze Risk & Bounded Sizing

Let basis dislocation be $b = (\text{perp\_px} - \text{spot\_px}) / \text{spot\_px}$, $b_{\text{bp}} = 10^4 b$, and $f_{1h,\text{bp}} = 10^4 f_{1h}$.

1. **Remaining convergence horizon & decaying funding integral:**
   $$H_{\text{rem}} = \max\!\big(H_{\min},\; H_{\max} - \max(0, h_{\text{elapsed}})\big) \quad (H_{\min} = 4.0\text{ h},\; H_{\max} = 72.0\text{ h}),$$
   $$H_{\text{eff}} = \tau_f \left(1 - e^{-H_{\text{rem}} / \tau_f}\right) \quad (\tau_f = 12.0\text{ h exponential decay half-life}).$$
   Using $H_{\text{eff}}$ prevents the naive bug of extrapolating peak launch-hour funding linearly across all 72 hours.

2. **Gross expected convergence + funding return (bp):**
   $$U_{\text{bp}} = \kappa \cdot b_{\text{bp}} + H_{\text{eff}} \cdot f_{1h,\text{bp}} \quad (\kappa = 0.70),$$
   $$d = -\operatorname{sign}(U_{\text{bp}}) \in \{-1, 0, +1\}, \qquad G_{\text{bp}} = |U_{\text{bp}}|.$$

3. **Execution cost model (no mid fills):**
   $$I_{\text{bp}} = k_{\text{imp}} \cdot \frac{Q_{\text{ref}}}{\text{book\_depth\_usd}} \quad (k_{\text{imp}} = 5.0\text{ bp},\; Q_{\text{ref}} = \$25{,}000),$$
   $$C_{\text{rt,bp}} = 2 \cdot \tau_{\text{taker,bp}} + \text{spread\_bp} + 2 \cdot (\sigma_{\text{base,bp}} + I_{\text{bp}}),$$
   with $\tau_{\text{taker,bp}} = 4.5\text{ bp}$ (Hyperliquid perp taker) and $\sigma_{\text{base,bp}} = 2.0\text{ bp}$.

4. **Net edge, annualised convergence edge, squeeze risk, and hard stop-loss:**
   $$E_{\text{net,bp}} = G_{\text{bp}} - C_{\text{rt,bp}}, \qquad E_{\text{net,ann}} = (E_{\text{net,bp}} \times 10^{-4}) \cdot \frac{8760}{H_{\text{rem}}},$$
   $$R_{\text{squeeze,bp}} = \min\!\left(L_{\text{stop,bp}},\; \max\!\Big(R_{\min},\; \alpha_b |b_{\text{bp}}| + \alpha_f |f_{1h,\text{bp}}|\sqrt{H_{\text{rem}}} + \text{spread\_bp}\Big)\right),$$
   with hard squeeze stop-loss $L_{\text{stop,bp}} = 300.0\text{ bp}$ ($3.0\%$), $R_{\min} = 50.0\text{ bp}$, $\alpha_b = 0.50$, $\alpha_f = 1.50$, and reward-to-squeeze ratio $\rho = E_{\text{net,bp}} / R_{\text{squeeze,bp}}$.

5. **Acceptance gate & bounded weight:**
   Accepted iff all hard filters pass AND $E_{\text{net,bp}} > E_{\min}$ ($10.0\text{ bp}$) AND $\rho \ge \rho_{\min}$ ($0.25$). When accepted:
   $$w = d \cdot \min\!\left(w_{\max},\; w_{\max} \cdot \tanh\!\left(\frac{\rho}{\rho_{\text{scale}}}\right) \cdot \min\!\left(1.0,\; \frac{\text{book\_depth\_usd}}{D_{\text{full}}}\right)\right),$$
   with $w_{\max} = 0.05$ (exact mainnet pilot 5% cap), $\rho_{\text{scale}} = 1.50$, $D_{\text{full}} = \$1{,}000{,}000$, and explicit hard stop-loss trigger price:
   $$P_{\text{stop}} = \text{perp\_px} \cdot \left(1 - d \cdot L_{\text{stop,bp}} \times 10^{-4}\right).$$

---

## 3. Pillar 3 — Token-Unlock Cliff Supply-Overhang & Post-Unlock Rebound

**Function:** `generate_unlock_flow_weights_causal(prices_df, unlock_events, funding_df=None, btc_col="BTC", max_coin=0.05, max_gross=2.0, config=None)`

### 3.1 Structural Mechanism & Strict Point-in-Time Event Causality

Scheduled token-vesting cliffs create two asymmetric, beta-neutral structural flows:

1. **Strict Announcement Causality (`announced_at <= t`):**
   - Every event record MUST carry a public UTC timestamp `announced_at` and cliff timestamp `unlock_time`.
   - At bar $t$, the engine uses **ONLY** events satisfying `announced_at <= t` (events with missing `announced_at` or `announced_at > t` are strictly invisible at bar $t$, even if `unlock_time <= t`).
   - Materiality filter: `unlock_pct_float >= 2.0` (at least $2.0\%$ of circulating float) AND `circulating_liquidity_ratio >= 0.50` (unlocked USD divided by trailing average daily volume $\ge 0.50$ days of volume; when `unlock_usd` and `adv_usd` are provided, ratio $= \text{unlock\_usd} / \text{adv\_usd}$; if liquidity metadata is omitted, defaults neutrally to $1.0$).

2. **Pre-Unlock Supply Overhang (`T-14d` to `T-1d`, SHORT):**
   - Active when $-14.0 \le (t - \text{unlock\_time}) / 1\text{d} \le -1.0$.
   - Economic driver: insider/VC pre-hedging and buyer withdrawal ahead of known supply expansion. Exits at $T-1\text{d}$ before cliff-day gap risk.
   - Conviction weight (short):
     $$c_{\text{size}} = \min\!\left(1.0,\; \frac{\text{unlock\_pct\_float}}{5.0}\right) \cdot \min\!\left(1.0,\; \sqrt{\frac{\text{liquidity\_ratio}}{2.0}}\right),$$
     $$w_{i,t}^{\text{pre}} = -\text{max\_coin} \cdot c_{\text{size}}.$$

3. **Cliff Buffer (`-1d < Δ < +1d`, FLAT):**
   - Zero weight across the unlock cliff itself to avoid binary settlement whipsaws.

4. **Conditional Post-Unlock Short-Covering Rebound (`T+1d` to `T+7d`, LONG):**
   - Active when $+1.0 \le (t - \text{unlock\_time}) / 1\text{d} \le +7.0$ AND `funding_df` is supplied.
   - Strictly causal pre-unlock funding measure using ONLY bars $s \le t$ with $s \in [\text{unlock\_time} - 7\text{d},\; \text{unlock\_time}]$:
     $$\bar{f}_{i,\text{daily}}^{\text{pre}} = \text{mean}\!\left(F_{i, s}\right) \cdot \text{bars\_per\_day}.$$
   - Trigger condition: $\bar{f}_{i,\text{daily}}^{\text{pre}} \le \theta_{\text{reb}}$ (default $-0.0005 = -5\text{ bp/day} = -18.25\%/\text{yr}$, indicating crowded pre-unlock shorts paying deeply negative funding).
   - Conviction weight (long):
     $$c_{\text{fund}} = \min\!\left(1.0,\; \frac{|\bar{f}_{i,\text{daily}}^{\text{pre}}|}{|\theta_{\text{full}}|}\right) \quad (\theta_{\text{full}} = -0.0020 = -20\text{ bp/day}),$$
     $$w_{i,t}^{\text{post}} = +\text{max\_coin} \cdot c_{\text{size}} \cdot c_{\text{fund}}.$$

### 3.2 Strictly Causal Rolling BTC Beta & Exact Simultaneous Neutrality + Cap Enforcement

For each coin $i$ at bar $t$, log-returns $r_{i,t} = \ln(P_{i,t} / P_{i,t-1})$ feed a strictly causal trailing rolling beta against `btc_col`:
$$\beta_{i,t} = \operatorname{clip}\!\left(\frac{\operatorname{Cov}(r_{i, t-W+1..t},\; r_{\text{BTC}, t-W+1..t})}{\operatorname{Var}(r_{\text{BTC}, t-W+1..t})},\; -3.0,\; +3.0\right), \qquad \beta_{\text{BTC}, t} \equiv 1.0,$$
with default $W = 30\text{ days}$, $\text{min\_periods} = 10$, falling back to $1.0$ when history is insufficient or $\operatorname{Var}(r_{\text{BTC}}) = 0$.

At bar $t$, given clipped altcoin weights $w_{i,t} \in [-\text{max\_coin}, +\text{max\_coin}]$ on alive coins ($P_{i,t} > 0$, finite):
1. If `btc_col` is absent or non-positive/missing at bar $t$, the bar is fail-closed to all zeros (never emit an unhedged book).
2. Set the exact beta-neutralizing BTC hedge:
   $$w_{\text{BTC}, t} = -\sum_{i \neq \text{BTC}} w_{i,t} \beta_{i,t}.$$
3. Compute uniform positive scalar $\alpha_t \in (0, 1]$ enforcing BOTH per-coin cap (including BTC hedge cap $c_{\text{hedge}} = \text{max\_coin}$ by default) AND gross cap `max_gross`:
   $$\alpha_t = \min\!\left(1.0,\; \frac{c_{\text{hedge}}}{|w_{\text{BTC}, t}|},\; \frac{\text{max\_gross}}{\sum_j |w_{j,t}|}\right),$$
   and scale every leg uniformly: $\tilde{w}_{j,t} = \alpha_t w_{j,t}$.
4. Because portfolio beta is linear in weights, uniform scaling guarantees all three invariants simultaneously at every bar $t$:
   $$\sum_j \tilde{w}_{j,t} \beta_{j,t} = 0, \qquad \max_j |\tilde{w}_{j,t}| \le \text{max\_coin}, \qquad \sum_j |\tilde{w}_{j,t}| \le \text{max\_gross}.$$

---

## 4. Lagged Backtester, Cost Model & Pre-Registered Research Gates

**Function:** `simulate_event_structural_portfolio(prices_df, unlock_events, funding_df=None, config=None)`

### 4.1 Closed-Bar Execution & Accounting

- **Lagged execution:** $h_t = w_{t-1-\text{signal\_lag}}$ (`weights(t)` executed at `t+1`, default `signal_lag = 0`; `signal_lag = 1` tests 1-bar-late robustness).
- **One-way turnover:** $\tau_t = \sum_c |h_{t,c} - h_{t-1,c}|$.
- **Price PnL:** $\Pi^{\text{px}}_t = \sum_c h_{t,c} \cdot (P_{t,c}/P_{t-1,c} - 1)$ on alive coins.
- **Funding settlement PnL:** $\Pi^{\text{fund}}_t = \sum_c (-h_{t,c} \cdot F_{t,c})$ (longs pay positive funding, shorts receive).
- **Execution costs:**
  - Hyperliquid perp taker: $4.5\text{ bp}$ per side (`taker_fee_bp = 4.5`).
  - Spread + slippage: $2.0\text{ bp}$ per side on BTC (`spread_slippage_bp = 2.0`), plus $4.0\text{ bp}$ extra slippage on smaller altcoins (`alt_extra_slippage_bp = 4.0`, total $6.0\text{ bp}$ slippage + $4.5\text{ bp}$ taker $= 10.5\text{ bp/side}$ on alts).
  - Delisting forced exit penalty: $100\text{ bp}$ on $|h_{t,c}|$ if a held coin's price disappears at bar $t$.
  - Stress multiplier `cost_mult` ($2.0$ for double-cost check).
- **Net bar return:** $r^{\text{net}}_t = \Pi^{\text{px}}_t + \Pi^{\text{fund}}_t - C^{\text{trade}}_t - C^{\text{delist}}_t$.

### 4.2 Pre-Registered Controls, Validation & Promotion Bar (`GROUND_TRUTH.md §5–§6`)

Before any real archival or holdout data are touched:
- **Mandatory causal tests (verified offline in `tests/test_event_structural_alpha.py`):**
  1. Lookahead shuffling invariance (`GROUND_TRUTH.md §6.5`): scrambling prices and funding strictly after $t_0$ leaves every target weight for $t \le t_0$ bit-for-bit unchanged.
  2. Point-in-time announcement gate: events with `announced_at > t` produce strictly zero weight before `announced_at`.
  3. Fee/slippage monotonicity: increasing fees or spread slippage monotonically lowers net portfolio return and net edge.
  4. Exact beta-neutrality, per-coin cap, and gross cap invariants.
- **Empirical study protocol (when registered in `docs/HL_EDGE.md` by the main agent):**
  - **Development / Holdout split:** Frozen development window (e.g. `2024-01-01..2025-06-30`) and single-open holdout (`2025-07-01..2026-09-30`) guarded by `apex/validation/holdout.open_once`.
  - **Controls:** (a) 200 draws of matched non-unlock control coins over identical calendar windows; (b) cross-sectional shuffled event dates / labels yielding mean Sharpe $\le 0$.
  - **Pass bars (`GROUND_TRUTH.md §5`):** Development net Sharpe $\ge 0.75$, positive at `cost_mult = 2.0` and `signal_lag = 1`, outperforming random-control mean by $\ge 2\text{ sd}$; holdout net Sharpe $\ge 0.50$, max DD $< 10\%$; portfolio promotion gates `PORTFOLIO_GATES` (profit factor $> 1.2$, PSR $> 0.95$, DSR $> 0.90$ deflated at firm `REGISTRY_TRIALS`, bootstrap 95th-pct max DD $< 25\%$, $\ge 100$ trades).
  - **Known weaknesses stated up front:** (1) Historical third-party unlock calendars suffer survivorship and revision bias unless announcement timestamps are captured prospectively; (2) Binance/Bybit dynamically shorten funding intervals from 8 h to 4 h or 1 h on extreme-rate coins, requiring live `/fapi/v1/fundingInfo` confirmation before live deployment; (3) New-listing basis trades remain exposed to cross-exchange transfer delays and ADL on the winning leg; (4) Hyperliquid base-tier fees ($4.5 / 1.5\text{ bp}$) are marked unverified in `venue_profiles.py`.
  - **Registration unit:** One cluster, one trial when merged into `docs/HL_EDGE.md` by the main agent.
