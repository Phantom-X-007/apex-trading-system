# Wave 31-D — Solana Leader-Schedule / Jito BAM 20ms-Auction Adaptive Tip & Hot-Account CU-Price Controller + Clean EVM/HyperEVM OFA Intent Solver Router

**Status:** Pending Pure Lane A Engineering & Math Specification (offline / read-only / strictly disarmed `*_LIVE_ARMED=0`; NOT merged into `docs/HL_EDGE.md` or `apex/trials.py`).
- **Owned Modules (Pure Lane A, zero external npm dependencies, `node:*` built-ins only):**
  - `sol_jito_bot/leader_tip_controller.mjs` — `LeaderScheduleTipController`
  - `deploy/ofa_intent_solver_router.mjs` — `OfaIntentSolverRouter`
- **Verification Suite:** `deploy/test/w31_leader_tip_and_ofa_solver.test.mjs`
- **Control Center Target Telemetry:** `v21.12.0` (`apex.sol_jito.leader_tip_controller.v1` and `apex.ofa_intent_solver_router.v1`)

---

## 0. Hard Lines, Disarmed Posture & Zero-Trust Invariants

Both Wave 31-D engines obey APEX Hard Lines 1–5 mechanically and fail closed:

1. **Strictly Disarmed (`LIVE_BROADCAST_CAPABLE === false`):**
   - `enforceControllerDisarmed(env)` and `enforceOfaDisarmed(env)` throw `LiveArmViolationError` if `SOL_JITO_LIVE_ARMED`, `OFA_SOLVER_LIVE_ARMED`, `HYPERCORE_ARB_LIVE_ARMED`, `MEV_SHARE_LIVE_ARMED`, or ANY `*_LIVE_ARMED` environment variable is set to any value strictly `!== "0"`.
   - Zero network I/O, zero disk writes, zero wallet/signer imports, zero private key handling.
2. **Hard Line 1 — Clean Order-Flow Only (`enforceCleanBackrunOnly`):**
   - Structurally refuses ANY sandwich, frontrun, pre-swap, JIT sandwich, uncle/time bandit, or user-slippage extraction bundle (`HardLine1ComplianceError`).
   - Permits ONLY `clean_backrun`, `cow_p2p_match`, `dutch_auction_fill`, `atomic_arbitrage`, and `corewriter_delayed_arb`.
   - Enforces strict post-target ordering (`txIndex > targetTxIndex`, zero searcher transactions before or colliding with the user target transaction).
3. **Drift Protocol Hard-Blocklist:**
   - Mainnet program ID `dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH` and any `drift*` identifier are rejected fail-closed across slot leaders, write-locked accounts, programs, venues, CoW tokens, MEV-Share bundles, and HyperEVM arb plans.
4. **Exact `BigInt` Arithmetic & Local Monotonic Timing:**
   - All lamports, micro-lamports/CU, wei, token atoms, basis points (`10_000n`), tenths-of-bps (`100_000n`), WAD (`10n ** 18n`), and PPM (`1_000_000n`) probabilities use exact `BigInt` math with conservative floor/ceil rounding against the solver.
   - Auction timing uses `process.hrtime.bigint()` exclusively (never trusting uncalibrated remote wall clocks; throws `MonotonicClockError` on clock regression).
5. **Secret-Free Telemetry Snapshots:**
   - Every string emitted by `buildTelemetrySnapshot()` passes through lookbehind-anchored redaction scrubbing URLs (`[REDACTED_URL]`), Bearer/Basic credentials, `sk-`/`ghp_`/`AKIA` tokens, 64-hex private keys, key-value secrets, and 64-byte keypair arrays (even across `_` underscore boundaries).

---

## 1. Solana Leader Schedule, Jito BAM 20ms-Auction & Hot-Account CU Controller (`sol_jito_bot/leader_tip_controller.mjs`)

### 1.1 Leader Schedule & Non-Jito Gate
The controller maintains bounded maps of upcoming slot leaders (`slot -> { leaderPubkey, jitoBamEnabled, landingRateBps, tipFloorLamports, p75TipLamports }`) and adaptive per-validator outcomes (exact `BigInt` EWMA with weight $1/8$: $r_{t+1} = \lfloor (7 r_t + 10{,}000 \cdot \mathbf{1}_{\text{landed}}) / 8 \rfloor$).

- **`jito_bam` / `jito_bundle` routes:** If the target slot leader has `jitoBamEnabled === false`, the controller fails closed with `NON_JITO_LEADER`. Missing slot leaders fail closed with `UNKNOWN_SLOT_LEADER`.
- **`tpu_direct` route:** Permitted on non-Jito leaders with `optimalTipLamports = 0n`, adding `baseFee + cuFee` into the failed-landing cost since failed direct TPU transactions still pay transaction fees.

### 1.2 Local Monotonic Slot-Phase & 20ms Jito BAM Auction Model
Slot elapsed time is derived exclusively from local monotonic `process.hrtime.bigint()` via `markSlotStart(slot)` (or explicit validated `slotElapsedMs`):
$$\text{slotElapsedMs} = \left\lfloor \frac{t_{\text{now}}^{\text{hrtime}} - t_{\text{slot\_start}}^{\text{hrtime}}}{10^6} \right\rfloor$$

For a nominal 400 ms Solana slot (`SOL_SLOT_DURATION_MS = 400n`) partitioned into 20 ms Jito BAM sub-slot auctions (`JITO_BAM_AUCTION_WINDOW_MS = 20n`):
- $0 \le t \le 200\text{ ms}$ (prime first half): $p_{\text{base}}(t)$ decays gently from `10_000` to `9_200` bps.
- $200 < t \le 360\text{ ms}$ (late block packing): $p_{\text{base}}(t)$ decays from `9_200` to `4_000` bps.
- $360 < t \le 400\text{ ms}$ (slot tail): $p_{\text{base}}(t)$ drops from `4_000` to `500` bps.
- $t > 400\text{ ms}$: rejected fail-closed (`SLOT_PHASE_EXPIRED`).
- **Intra-20ms BAM cutoff haircut (`jito_bam`):** Let $o = t \bmod 20\text{ ms}$. Arrivals inside the final 7 ms ($o > 13\text{ ms}$) incur a propagation slippage penalty $\min(350,\ 50 \cdot (o - 13))\text{ bps}$ reflecting elevated risk of missing the active 20 ms BAM auction tick.

### 1.3 Hot-Account Write-Lock Contention Tracker
Solana's banking stage serializes transactions contending on the same writable account lock, rendering global network median priority fees irrelevant for hot AMM/CLMM pool accounts.

For each candidate transaction's writable lock set $\mathcal{W} = \text{writeLockAccounts}$:
1. Exclude samples older than `maxSampleSlotLag` slots (default `32n`).
2. Compute exact `BigInt` per-account `p75` (`mulDivDown((n - 1), 7_500n, 10_000n)`) of recent observed `cuPriceMicroLamports`.
3. Identify the **bottleneck write-locked account**:
   $$c_{\text{hot}} = \max_{a \in \mathcal{W}} \operatorname{p75}(a)$$
4. Compute exact CU priority fee (rounded UP conservatively):
   $$F_{\text{cu}}(\text{cu}, c) = \left\lceil \frac{\text{cu} \cdot c}{1{,}000{,}000} \right\rceil, \qquad 1 \le \text{cu} \le 1{,}400{,}000$$
5. Hot-account CU inclusion factor $p_{\text{cu}}(c; c_{\text{hot}}) \in [2{,}000,\ 10{,}000]\text{ bps}$ rises linearly from `2_000` to `8_000` bps on $c \in [0, c_{\text{hot}}]$ and concavely from `8_000` toward `10_000` bps for $c \ge c_{\text{hot}}$.

### 1.4 Exact `BigInt` Expected-Value Tip Optimization
Let $f_0 = \text{tipFloorLamports}$, $f_{75} = \text{p75TipLamports} \ge f_0$, and scale parameter $K = \max\!\left(1,\ \lfloor 12(f_{75} - f_0) / 25 \rfloor\right)$ (or $\max(1, \lfloor f_0 / 2 \rfloor)$ when $f_{75} = f_0$). The exact `BigInt` tip competitiveness curve is:
$$p_{\text{tip}}(\tau) = \begin{cases}
\left\lfloor \dfrac{2{,}500 \cdot \tau^2}{f_0^2} \right\rfloor & 0 \le \tau < f_0 \\[8pt]
2{,}500 + \left\lfloor \dfrac{7{,}400 \cdot (\tau - f_0)}{(\tau - f_0) + K} \right\rfloor & \tau \ge f_0
\end{cases}$$
satisfying $p_{\text{tip}}(f_0) = 2{,}500\text{ bps}$ and $p_{\text{tip}}(f_{75}) = 7{,}500\text{ bps}$.

Combined exact `BigInt` landing probability and Expected Value:
$$P_{\text{land}}(\tau, c) = \left\lfloor \frac{p_{\text{leader}} \cdot p_{\text{phase}} \cdot p_{\text{tip}}(\tau) \cdot p_{\text{cu}}(c)}{10{,}000^3} \right\rfloor$$
$$\text{NetIfLanded}(\tau, c) = G - \tau - F_{\text{base}} - F_{\text{cu}}(\text{cu}, c)$$
$$\text{EV}(\tau, c) = \left\lfloor \frac{P_{\text{land}} \cdot \text{NetIfLanded} - (10{,}000 - P_{\text{land}}) \cdot C_{\text{fail}}}{10{,}000} \right\rfloor$$
subject to hard safety constraints:
- $\text{cu} \le 1{,}400{,}000\text{n}$
- $\tau \le \lfloor (G - F_{\text{base}} - F_{\text{cu}}) \cdot \text{maxTipShareBps} / 10{,}000 \rfloor$
- $\text{NetIfLanded} \ge \text{minNetProfitLamports}$ and $\text{EV} > 0\text{n}$

**Exact Discrete Staircase Solution (`solveOptimalTipForSurplus`):**
On $\tau \ge f_0$, the continuous optimum has the closed-form solution:
$$u^* = \sqrt{\frac{7{,}400 \cdot K \cdot (M + K)}{9{,}900}}, \qquad x^* = u^* - K, \qquad M = (G - F_{\text{base}} - F_{\text{cu}}) - f_0 + C_{\text{fail}}$$
Because integer floor division makes $p_{\text{tip}}(\tau)$ a staircase function with flat plateaus, paying even 1 lamport above the **left edge** of a discrete bps step strictly reduces $\text{NetIfLanded}$ without increasing $P_{\text{land}}$. The solver therefore parameterizes directly over the discrete step index $d = p_{\text{tip}} - 2{,}500 \in [0, 7{,}399]$ using the exact minimal left-edge tip:
$$x_{\min}(d) = \left\lceil \frac{d \cdot K}{7{,}400 - d} \right\rceil$$
(and $\tau_{\min}(P) = \lceil \sqrt{\lceil P f_0^2 / 2{,}500 \rceil} \rceil$ on the sub-floor region), running local integer scan around $d^*$ plus ternary search over $d$ to obtain the **provably globally optimal** discrete `BigInt` tip.

---

## 2. Clean EVM / HyperEVM OFA Intent Solver Router (`deploy/ofa_intent_solver_router.mjs`)

### 2.1 CoW Protocol 2-Way & 3-Way Peer-to-Peer Ring Matcher (`matchCowIntentBatch`)
Clears peer-to-peer Coincidence-of-Wants overlaps with **zero AMM swap fee** (`ammFeePaid === 0n`), exact uniform clearing prices, and exact single-wei token conservation:

- **2-Way Overlap** (`A -> B` with $(S_1, B_1)$, `B -> A` with $(S_2, B_2)$):
  - Exact crossability: $B_1 B_2 \le S_1 S_2$.
  - Fair uniform midpoint ratio: $r_{B/A} = \dfrac{B_1 B_2 + S_1 S_2}{2 S_1 B_2}$, satisfying $\dfrac{B_1}{S_1} \le r_{B/A} \le \dfrac{S_2}{B_2}$.
  - Bottleneck snapping prevents 1-wei rounding dust fragmentation when $S_2$ is the binding capacity and both exact limit checks hold.
- **3-Way Ring** (`A -> B`, `B -> C`, `C -> A`):
  - Exact ring feasibility: $B_1 B_2 B_3 \le S_1 S_2 S_3$.
  - Exact `BigInt` integer cube root `icbrt` splits ring surplus fairly across all 3 legs:
    $$m = \operatorname{icbrt}\!\left(\left\lfloor \frac{S_1 S_2 S_3 \cdot \text{WAD}^3}{B_1 B_2 B_3} \right\rfloor\right) \ge \text{WAD}$$
  - Clearing amounts $(a, b, c)$ enforce all three original limit inequalities ($b S_1 \ge a B_1$, $c S_2 \ge b B_2$, $a S_3 \ge c B_3$), fill-or-kill flags, and uniform token clearing price vector $(P_A, P_B, P_C) = (\text{WAD},\ \lfloor \text{WAD}\cdot a/b \rfloor,\ \lfloor \text{WAD}\cdot a/c \rfloor)$.
- **Surplus-Only Solver Fee & Exact Conservation Audit:**
  - Optional `solverSurplusShareBps <= maxSolverSurplusShareBps` applies strictly to positive user surplus above `requiredMinBuy = mulDivUp(sellFilled, origMinBuy, origSell)`.
  - Global invariant verified per token $T$: $\sum \text{sellFilled}_T = \sum \text{buyReceived}_T + \sum \text{solverFee}_T$ (`residual === 0n`).

### 2.2 UniswapX Dutch-Auction Optimal Fill-Block Solver (`solveDutchAuctionFillTiming`)
Given linear decay across `[startBlock, endBlock]` with conservative solver-adverse rounding:
- `user_sell` ($P_{\text{start}} \ge P_{\text{end}}$): $P(t) = P_{\text{start}} - \lfloor (P_{\text{start}} - P_{\text{end}})(t - t_s)/(t_e - t_s) \rfloor$, $\text{NetSurplus}(t) = V_{\text{fair}} - \text{val}(P(t)) - C_{\text{hedge}} - C_{\text{gas}}$.
- `user_buy` ($P_{\text{start}} \le P_{\text{end}}$): $P(t) = P_{\text{start}} + \lfloor (P_{\text{end}} - P_{\text{start}})(t - t_s)/(t_e - t_s) \rfloor$, $\text{NetSurplus}(t) = \text{val}(P(t)) - C_{\text{hedge}} - C_{\text{gas}}$.
- Binary search locates `firstFeasibleBlock` and `firstRivalBlock` in $O(\log(t_e - t_s))$.
- With competing-solver hazard $h(t) \in [0, 9{,}999]\text{ bps/block}$, survival probability in exact `BigInt` PPM decays via $S_{t+1} = \lfloor S_t (10{,}000 - h(t)) / 10{,}000 \rfloor$, solving:
  $$t^* = \arg\max_{t \in [\max(t_s, t_{\text{cur}}),\, t_e],\ \text{NetSurplus}(t) \ge \Pi_{\min}} \left\lfloor \frac{S_t \cdot \text{NetSurplus}(t)}{1{,}000{,}000} \right\rfloor$$
  with unimodal early exit so even 100,000-block spans resolve instantaneously.

### 2.3 MEV-Share Clean Backrun Rebate Pricer (`priceMevShareCleanBackrun`)
1. Runs `enforceCleanBackrunOnly` (refusing any frontrun, sandwich, index collision, or toxic role).
2. Enforces mandatory user rebate `rebateShareBps >= 5_000n` (`>= 50%`), rounded UP in the user's favor:
   $$\text{preRebateSurplus} = \Pi_{\text{gross}} - (G_{\text{L2}} + G_{\text{L1}}), \qquad R_{\text{user}} = \left\lceil \frac{\text{preRebateSurplus} \cdot \text{rebateShareBps}}{10{,}000} \right\rceil$$
3. Verifies `effectiveRebateBps >= 5_000n`, `searcherNetProfitWei >= minSearcherProfitWei`, and strictly positive `searcherExpectedEvWei` after any failed-landing gas risk.

### 2.4 HyperEVM Read-Precompile + CoreWriter Delayed-Execution Arb Pricer (`priceCoreWriterDelayedArb`)
Anchors verified HyperEVM (`chainId = 999n`) system contracts:
- **Read Precompile Base:** `0x0000000000000000000000000000000000000800` (allowlist `0800..080e` including `markPx`/`oraclePx`/`spotPx`/`bbo`)
- **CoreWriter System Contract:** `0x3333333333333333333333333333333333333333`

Because `CoreWriter` queues EVM->HyperCore actions asynchronously, the pricer rejects zero-delay claims (`delayMs < 100n`) and stale read-precompile quotes (`quoteAgeMs > maxQuoteAgeMs`), and deducts an exact conservative `BigInt` volatility buffer using ceiling integer square root `isqrtUp`:
$$\text{sqrtDelayMicro} = \operatorname{isqrtUp}(\text{delayMs} \cdot 10^9) = \lceil \sqrt{\tau_{\text{sec}}} \cdot 10^6 \rceil$$
$$\text{delayRiskBufferQuote} = \left\lceil \frac{N \cdot z \cdot \sigma \cdot \text{sqrtDelayMicro}}{10{,}000 \cdot z_{\text{scale}} \cdot \sigma_{\text{scale}} \cdot 10^6} \right\rceil$$
Dislocations that clear swap fees + gas (`preDelayNetProfitQuote > 0n`) but vanish inside the CoreWriter delay-option risk window are rejected fail-closed with `THIN_ARB_ABSORBED_BY_COREWRITER_DELAY`.

---

## 3. Honest Failure Modes & Research Boundaries

1. **Empirical Calibration Required Before Live Sizing:** The Solana tip saturation curve ($p_{\text{tip}}$), slot-phase decay ($p_{\text{phase}}$), and UniswapX rival hazard rate (`competitorHazardBpsPerBlock`) are structural parametric models whose coefficients must be calibrated against recorded mainnet shadow telemetry before any future live promotion.
2. **CoW Batch Greedy Ordering vs. Global LP/MILP:** Phase 1 (2-way) + Phase 2 (3-way) greedy overlap clearing guarantees exact `BigInt` conservation and uniform prices per match in microseconds, but may find slightly smaller total surplus than a global convex solver on dense multi-token graphs with >50 overlapping orders.
3. **HyperEVM CoreWriter Congestion Tails:** Real-world CoreWriter queueing latency can exhibit heavy-tailed bursts beyond nominal `delaySeconds` during extreme volatility; operators should scale `safetyZ` and `sigmaBpsPerSqrtSec` dynamically from causal realized volatility rather than static constants.
4. **No Live Execution Authority:** Both modules are Pure Lane A offline planners (`LIVE_BROADCAST_CAPABLE === false`). Any future wiring into a live signing or submission path requires a separate owner-approved Lane B PR and full `GROUND_TRUTH.md` gate clearance.
