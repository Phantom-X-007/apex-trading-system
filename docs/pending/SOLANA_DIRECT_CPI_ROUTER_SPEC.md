# DRAFT Design Specification: Solana Direct-CPI Atomic Arbitrage Router (`apex_sol_atomic_router`)

> **Status:** DESIGN ONLY, `docs/pending/`. Lane A documentation. **Not registered** in `docs/HL_EDGE.md` / `apex/trials.py`. This document contains **no code to deploy, no keys, no signer and no RPC credentials**, and it does **not** authorize any signing, broadcast, program deployment, program-upgrade-authority change, mainnet arming or capital movement (`AGENTS.md` approval boundaries). Every build step below that touches the live money path is **Lane B** (dedicated `lane-b` PR, green `Fast Gate`, at most one focused external review, owner sign-off) and a program deployment needs explicit owner approval naming the exact action and target.
>
> **Companion artifacts:** `sol_jito_bot/unsigned_tx_verifier.mjs` (PR 4, Lane A — the off-chain, read-only, unsigned verifier this spec's on-chain guards mirror), `sol_jito_bot/{sol_rpc_safety,jito_tip_engine,lending_liq_scanner,lst_clmm_scanner}.mjs` (Wave 19-A), `contracts/ApexAtomicFlashExecutor.sol` (EVM reference design, **read only here**), `docs/pending/SOLANA_ATOMIC_ARB_SPEC.md` (research-side math), `docs/pending/FLASHLOAN_SAFETY_VERIFIER_SPEC.md` (EVM/SVM pre-flight gates).

**Evidence tags used throughout.** Every external fact carries one tag so nothing unverified reads as verified:

| Tag | Meaning |
|---|---|
| `[repo]` | Present in this repository (file named in the text). |
| `[sdk]` | Read from the SDK/codegen installed in the read-only reference checkout `arbitrage-bot-by-ATH` (`klend-sdk 7.3.21`, `@orca-so/whirlpools-client`, `@meteora-ag/dlmm`, `@raydium-io/raydium-sdk-v2`) on 2026-11-29. |
| `[pin]` | External fact **not** verified here. It MUST be pinned from the on-chain program IDL / source at a recorded commit and slot, and re-verified, before any code depends on it. Section 12 lists every `[pin]`. |

---

## 1. Purpose, Scope and Non-Goals

**Problem.** The current Solana flash-arb path assembles swap instructions through Jupiter's HTTP API: one `/quote` and one `/swap-instructions` round trip per leg (`arbitrage-bot-by-ATH/src/engine/simulate.ts` builds each leg via `jupiter('swap-instructions', …)` `[sdk]`). The owner-supplied figure for that HTTP stage is **3–15 s per candidate**; it has **not** been re-measured here and must be re-measured in shadow before it is used in any EV claim (the reference engine's own README reports a 24.15 s p95 end-to-end decision latency alongside a route-queue backlog that it names as the current focus, so Jupiter is not necessarily the dominant term). An opportunity that survives 3–15 s on a 400 ms-slot chain is mostly stale or already taken.

**Goal.** A custom on-chain Solana program that performs the *entire* atomic route — multi-hop DEX swaps by **direct CPI** into the venue programs, using quotes computed locally from streamed account state — so the off-chain path is: local quote → local instruction build (no HTTP) → `unsigned_tx_verifier.mjs` read-only simulation → (future, owner-approved) sign → Jito bundle.

**Non-goals (this spec / this PR).** No program code. No change to `sol_jito_runner.mjs`, `contracts/`, `mev_bot/` or `rust/`. No Drift exposure of any kind (Hard Line, Section 8 S5). No MEV strategy that harms third parties is specified; this router is atomic arbitrage / liquidation only, consistent with the repo's Hard Lines in `docs/APEX_MASTER_STRATEGY.md`.

**What is reused unchanged.** Atomic zero-revert-burn Jito model (tip inside the bundle's transaction; a failed simulation or on-chain revert drops the whole bundle: `revertTipBurnLamports = 0n`) `[repo: jito_tip_engine.mjs]`. Exact `BigInt`/`u128` integer math only, `mulDivUp` for every cost, `mulDivDown` for every revenue `[repo: sol_rpc_safety.mjs]`. HALT file + persisted breaker + `SOL_JITO_LIVE_ARMED=0` posture `[repo]`.

---

## 2. Mapping from `ApexAtomicFlashExecutor` (EVM) to Solana

Solana has no callbacks and no `msg.sender` re-entry; a transaction is a flat list of instructions that may *introspect* each other through the instructions sysvar. The EVM invariants therefore translate into **transaction-shape introspection** plus **balance inequalities**.

| EVM (`ApexAtomicFlashExecutor.sol`) `[repo]` | Solana router |
|---|---|
| `owner` (cold) | `RouterConfig.admin`: cold multisig. Only key that can change the allow-lists, unpause, rotate `operator`/`treasury`. |
| `operator` (hot, `execute*` + `pause()` only) | `RouterConfig.operator`: the only signer accepted by `execute_atomic`/`settle`/`pause`. Cannot change config, cannot move funds except through the profit-checked path. |
| `treasury` (cold; receives every profit in the same tx; contract holds nothing between trades) | `RouterConfig.treasury`: cold wallet. **`settle` sweeps net profit to the treasury ATA in the same transaction** (Section 6), so a stolen operator key exposes at most the working float. |
| `whitelistedTarget` mapping | Compile-time `VENUE_PROGRAMS[]` + compile-time `FLASH_PROGRAMS[]` (code constants, not storage) plus an optional admin-managed `PoolAllowlist` PDA. Drift is in a compile-time **deny** list that no admin call can override. |
| I1 `profit >= before + minProfit`, `minProfit > 0` (`ZeroMinProfit`) | Profit inequality **(P1)**, `min_profit >= 1` else `ZeroMinProfit`. |
| I2 no other touched token ends below its start (`BalanceDecreased`) | Token snapshot of every declared touched token account; `post >= pre` for all but the profit leg **(P2)**. |
| I3 callbacks only from the exact lender, expected kind, byte-identical data, at most once; approvals reset | No callbacks. Replaced by **exact-sequence introspection (S4)**: the lender's `flash_borrow` precedes and its `flash_repay` follows the single router instruction, both top-level, both naming the same reserve/market/amount; exactly one router `execute_atomic` per transaction. |
| I4 swap callback pays only the step's own input token, never more than the step input | Router signs token transfers only for token accounts owned by the operator float account; each hop's `amount_in` is explicit (never "whole balance") **(S6/S7)**. |
| I5 swap steps form a chain (first tokenIn = start asset, tokenIn = previous tokenOut, last tokenOut = end asset) | Mint chain check on every hop, first mint = last mint = borrowed mint **(S8)**. |
| `STEP_ROUTER_CALL` (whitelisted router, arbitrary `callData`) | **Deliberately dropped.** The router never forwards caller-supplied instruction bytes; it builds each venue instruction from typed hop fields **(S6)**. |
| `nonReentrant` + `_ctx*` context | Solana forbids re-entering a program already on the CPI stack (except self-recursion); additionally a `lock` byte in `TxScratch` and `get_stack_height()` guard. |
| `pause()` / `unpause()` | `paused` flag in `RouterConfig`; operator may pause, only admin may unpause. |
| Simulation trick: `minProfit = type(uint256).max` always reverts with `InsufficientProfit(actual, min)` | `min_profit = u64::MAX` reverts with `InsufficientProfit` after `sol_log_data(actual_profit, min_profit)`; the profit is read from the simulation **logs** (return data is dropped on error). Free exact-profit probe. |
| Paths A–E (Morpho, Aave, liquidation, V3 flash swap, Morpho liquidation) | One path in v1: **klend flash → N-hop swap → repay** (MarginFi as the second lender). Lending liquidations (`lending_liq_scanner.mjs`) are a v2 path; V3-style flash *swap* has no Solana analogue. |

---

## 3. Transaction Topology (exact)

```
ix0  ComputeBudget.SetComputeUnitLimit(CU_LIMIT)          CU_LIMIT <= 1_400_000
ix1  ComputeBudget.SetComputeUnitPrice(PRICE_uL_PER_CU)   (optional; 0 = omitted)
ix2  klend.flash_borrow_reserve_liquidity(B)               TOP-LEVEL (klend rejects CPI)
ix3  router.execute_atomic(ArbPlanV1)                      CPI hop_0 .. hop_{n-1}  (n in 1..=3 in v1)
ix4  klend.flash_repay_reserve_liquidity(B, borrow_ix=2)   TOP-LEVEL
ix5  router.settle()                                       sweeps net profit to the treasury ATA
ix6  System.transfer(payer -> JITO_TIP_ACCOUNT[k], T)      LAST, static account key
```

Signers: exactly one (`numRequiredSignatures == 1`, the operator). All programs appear as **static** keys (a v0 message cannot take a program id from an Address Lookup Table). Tip account is static, never an ALT entry (verifier code `TIP_ACCOUNT_IN_ALT`).

**Why the router sits between the lender instructions rather than wrapping them.** klend's flash instructions must be top-level: the program defines `FlashBorrowCpi` (error 6031 *"No cpi flash borrows allowed"*), `FlashRepayCpi` (6034), `NoFlashRepayFound` (6032), `MultipleFlashBorrows` (6035) and `FlashLoansDisabled` (6036) `[sdk: klend-sdk @codegen/klend/errors/custom.js]`. The repay instruction takes `borrow_instruction_index: u8`, the **absolute index of the borrow instruction in the transaction**, and `liquidity_amount: u64` `[sdk: flashRepayReserveLiquidity layout]`. The reference engine passes `borrowIxIndex = ixs.length` evaluated after the compute-budget instructions are pushed `[sdk: kamino-flash.ts / simulate.ts]`, i.e. the index counts ComputeBudget instructions. The verifier enforces exactly this (`FLASH_BORROW_INDEX_MISMATCH`).

**MarginFi V2 variant** `[pin]`: `lending_account_start_flashloan(end_index: u64)` first, then `lending_account_borrow`, router, `lending_account_repay`, `lending_account_end_flashloan`, then `settle` and the tip. Anchor discriminators are derived `sha256("global:<snake_name>")[0..8]` and computed identically in `unsigned_tx_verifier.mjs` (`DISCRIMINATORS`); the klend pair is cross-checked against the SDK constants in the unit tests `[sdk]`. MarginFi's account layout, top-level restriction and health-check semantics are `[pin]`; its flash fee is modelled as 0 bps `[repo: lending_liq_scanner.mjs defaultFlashFeeBp = 0n]`.

---

## 4. Exact Math

All quantities are unsigned integers; intermediates are `u128` with checked arithmetic; any overflow reverts (`MathOverflow`). `mul_div_up(a,b,d) = (a*b + d - 1) / d` (revert when `d == 0`), `mul_div_down` as usual. Constants match `sol_rpc_safety.mjs`: `BPS = 10_000`, `LAMPORTS_PER_SOL = 10^9`, `SOL_BASE_SIGNATURE_FEE_LAMPORTS = 5_000`, `SOL_MAX_TX_COMPUTE_UNITS = 1_400_000` `[repo]`.

**Notation.** `B` borrowed amount (WSOL base units = lamports); `S` / `E` profit-ATA balance at router entry / exit; `P0 = S - B` the pre-existing WSOL float before the borrow; `F` flash fee; `T` Jito tip; `X` transaction fee; `m` minimum profit.

1. **Flash fee (real reserve fee).** klend stores the reserve flash fee as `flash_loan_fee_sf`, a 60-bit scaled fraction; `u64::MAX` means flash loans disabled `[sdk: reference rejects reserves where flashLoanFeeSf == 18446744073709551615; Reserve.calculateFlashLoanFees]`. With no referrer:
   `F = mul_div_up(B, flash_loan_fee_sf, 2^60)`. `B < 2^64` and `flash_loan_fee_sf < 2^64`, so the product is `< 2^128` and exact in `u128`. The router reads `flash_loan_fee_sf` from the **reserve account passed to it**, checking `reserve.owner == KLEND`, the reserve key equals the one in the introspected borrow instruction, and the byte offset of `config.fees.flash_loan_fee_sf` `[pin]`. Referrer accounts must be the klend program id placeholder (`FLASH_REFERRER_FORBIDDEN`) so there is no referrer-fee split to model. This mirrors `computeKaminoFlashFeeLamports` in the verifier; the reference engine's SDK path is `ceil(protocolFees) + ceil(referrerFees)` `[sdk]` and equals `ceil(B·f)` when `referrerFees = 0`. **The exact klend rounding (including any one-lamport minimum) is `[pin]`**, and the router's on-chain fee must be differential-tested against the real reserve at the pinned commit.
2. **Transaction fee.** `X = 5_000·n_sig + mul_div_up(CU_LIMIT, PRICE_uL_PER_CU, 1_000_000)` with `n_sig = 1`, `CU_LIMIT` and `PRICE` read by introspecting the ComputeBudget instructions (same formula as `computeSolanaTxFeeLamports`) `[repo]`.
3. **Router profit inequality (P1), checked at the end of `execute_atomic`:**
   ```
   E - S  >=  F + T + X + m          with m >= 1
   ```
   where `T` is read from the introspected tip instruction (recipient and amount validated, S10). Because repay moves `B + F` out of the profit ATA and the tip/fees are paid from native SOL:
   `Δ(WSOL) = E - B - F - P0 = E - S - F`, `Δ(SOL) = -(T + X)`, hence `Δ(SOL + WSOL) = (E - S) - F - T - X >= m`. This is exactly the quantity `unsigned_tx_verifier.mjs` computes from simulated balances (`netProfitLamports`), with the same boundary (`netProfit == m` passes, `m-1` fails).
4. **Tip bound.** `T <= mul_div_down(Surplus, max_tip_share_bp, BPS)` and `T <= Surplus - m`, with `Surplus = (E - S) - F - X` (pre-tip surplus) and `max_tip_share_bp <= 9_500` (default 7_500) `[repo: jito_tip_engine.mjs]`; `T >= JITO_MIN_TIP_LAMPORTS = 1_000`. The tip recipient is `JITO_TIP_ACCOUNTS[k]` for a rotation index `k = seed mod 8` supplied in the plan and validated against the compile-time list `[repo: selectJitoTipAccount]`.
5. **Hop amounts.** Hop `i` consumes `a_i` of mint `M_i` and produces `o_i` of `M_{i+1}`, with `a_0 = B`, `a_{i+1} = o_i` **measured as the balance delta of the hop's output token account** (never a return value, never `amount_out` from the venue event). Per-hop `min_out_i` (off-chain from the local quote with slippage `s_i` bps, `min_out_i = mul_div_down(quote_i, BPS - s_i, BPS)`) is defence in depth; P1 is the binding invariant.
6. **Staleness guard.** `Clock.slot <= plan.max_slot` else `StalePlan`. Jito bundles are atomic but may land several slots after construction; this bounds quote age on-chain.

**Overflow budget.** Worst case product in step 1 is `(2^64-1)^2 < 2^128`; step 2 `CU_LIMIT * PRICE <= 1.4e6 * 2^64 < 2^85`. All fit `u128`.

---

## 5. Account Packing, Address Lookup Tables and Size Budget

### 5.1 `ArbPlanV1` instruction data (little-endian, zero-copy, no padding)

```
off  size  field
0    1     version                = 1
1    1     n_hops                 1..=3 (v1), hard cap MAX_HOPS
2    1     flash_kind             1 = klend, 2 = marginfi
3    1     tip_rotation_index     0..=7  -> JITO_TIP_ACCOUNTS[k]
4    8     min_profit (m)         u64, >= 1
12   8     borrow (B)             u64, == introspected borrow amount
20   8     max_slot               u64
28   2     max_tip_share_bp       u16, <= 9_500
30   2     reserved               must be 0
32   32    plan_id                sha256 over the canonical plan, emitted via sol_log_data
64   n*24  hops[]:
         0    1  venue_id          1 orca, 2 raydium_clmm, 3 meteora_dlmm, 4 pumpswap, 5 sanctum_infinity
         1    1  a_to_b            direction flag (venue-specific meaning, Section 7)
         2    1  acct_start        index into remaining accounts
         3    1  acct_len          must equal the venue's fixed length + declared extras
         4    8  amount_in         explicit; 0 only for hops i>0 meaning "exactly the previous measured out"
        12    8  min_out
        20    4  venue_param       venue-specific u32 (e.g. Orca sqrt-price-limit selector, Meteora active-id hint)
```
Total for 3 hops: `64 + 72 = 136` bytes. There is **no** `ix_data` blob: the router constructs each venue instruction's data itself from typed fields (S6).

### 5.2 Account order

`[0] operator (signer, w)`, `[1] RouterConfig PDA`, `[2] TxScratch PDA (w)`, `[3] Sysvar Instructions`, `[4] klend reserve (ro, fee read)`, `[5] profit ATA (w)`, `[6] SPL Token program`, `[7] System program`, `[8] tip account (static)`, then the per-hop slices `[acct_start, acct_start+acct_len)`. The router validates **ownership and cross-references, not just addresses** (S9): each pool account owner equals the venue program; vault/mint keys equal the pool state's stored vault/mint keys; token accounts are owned by the operator and hold the expected mint.

### 5.3 ALT policy

* One curated table per venue-set, **created by us, validated, then frozen** (`freeze_lookup_table`) so no entry can be added later `[pin]`. A third-party or unfrozen table may contain a Drift entry or gain one; the verifier therefore scans **every entry of every supplied table, referenced or not** (`BLOCKED_PROTOCOL_DRIFT`), and the table key itself.
* Tables hold pool states, vaults, mints, ATAs, event authorities, bitmap extensions and tick/bin arrays. They **never** hold program ids (must be static) or the Jito tip account (policy `TIP_ACCOUNT_IN_ALT`).
* A table holds at most 256 addresses; entries become usable one slot after extension `[pin]`; deactivated/closed tables fail the transaction, so the builder re-reads the table from the same RPC context as the blockhash.

### 5.4 Size budget (`<= 1232` bytes)

`size = 1 + 64·n_sig + 4 + (1 + 32·S) + 32 + 1 + Σ ix + (1 + Σ(32 + 1 + W + 1 + R))` with `S` static keys, `W`/`R` ALT writable/readonly index counts. Each instruction costs `1 + (1|3) + #accounts + (1|2) + data`.

Worked example (illustrative; **the verifier measures the exact serialized bytes**, `SOLANA_MAX_TX_BYTES = 1232` and base64 `<= 1644` chars): 3 hops Orca→Raydium CLMM→Meteora DLMM, `S = 14`, one ALT with 45 entries.

| Component | Bytes |
|---|---|
| signature array (`1 + 64`) | 65 |
| message prefix + header | 4 |
| static keys (`1 + 14·32`) | 449 |
| blockhash + ix count | 33 |
| CU limit (8) + CU price (12) | 20 |
| klend borrow (`1+1+12+1+16`) + repay (`1+1+12+1+17`) | 63 |
| router `execute_atomic` (8 fixed + 16 + 18 + 20 account bytes, 136 data) | ~200 |
| router `settle` + tip transfer | ~35 |
| ALT lookup (`1 + 32 + 1 + 45 + 1`) | 80 |
| **Total** | **≈ 949** |

Headroom ≈ 283 bytes. The same route built from Jupiter instructions is larger because each Jupiter route instruction carries its own long data blob and account list; the reference engine already hard-fails above 1232 `[sdk: run.ts, simulate.ts]`. Account locks: `S + ALT ≈ 59`; the per-transaction account-lock limit (64, or 128 where the relevant feature is active) is `[pin]` per cluster.

### 5.5 Compute budget (`<= 1_400_000`)

Planning ceilings from the repo (`defaultCu`: Orca 380k, Raydium CLMM 410k, Meteora DLMM 430k; klend liquidation estimate 420k) `[repo: lst_clmm_scanner.mjs, lending_liq_scanner.mjs]` are **estimates, not measurements**. Three such hops alone sum to 1.22M, leaving < 180k for borrow, repay, router overhead and settle: too tight to promise. v1 therefore **caps at 2 CLMM-class hops or 3 hops including at least one cheap venue (PumpSwap/Sanctum)**, and the cap is raised only from measured `unitsConsumed` in `simulateTransaction` (the verifier rejects `unitsConsumed > 1_400_000n` and `> declared limit`). **Pinocchio vs Anchor:** the router core is written against Pinocchio (no_std, zero-copy account/instruction parsing) because every wasted CU on the hot path is borrowed from the hop budget; Anchor is kept only for off-chain IDL/discriminator tooling. The overhead gap (Anchor's per-instruction deserialization/validation on the order of thousands of CU vs hundreds for zero-copy) `[pin]` must be benchmarked before the framework choice is final.

---

## 6. Custody Model, State Transitions and Failure Modes

**Custody decision D1 (recommended).** Mirror the EVM "treasury sweeps profit in the same transaction":

* The operator keypair owns a **working float** WSOL ATA (cap `max_float` in `RouterConfig`) and a native-SOL gas float.
* `execute_atomic` records `{P0, S, B, F, T, X, m, treasury_ata}` in `TxScratch` and verifies the sequence (S4).
* After klend repay, `settle` verifies `balance_now - P0 == (E - S) - F`, sweeps `net = (E - S) - F - T - X` (>= m) to the treasury ATA, leaves `T + X` of WSOL in the float (later unwrapped to refill native SOL spent on tip/fee), and zeroes `TxScratch`. Result: `Δ(operator SOL+WSOL) = 0`, `Δ(treasury) = net >= m`.
* A stolen operator key can therefore lose at most `max_float`, never accumulated profit, and cannot redirect profit (the treasury ATA is read from `RouterConfig`).

**Verifier compatibility (follow-up, Lane A).** Today's verifier measures `Δ(payer SOL + payer WSOL)`; with D1 profit lands in the treasury ATA, so the next verifier PR must (a) add the router program id and `settle` to the allowed sequence `[borrow, router.execute_atomic, repay, router.settle, tip]`, and (b) sum `Δ(treasury WSOL ATA)` into `netProfitLamports` (new plan field `profitSinkAccounts`). Until then the router must not be wired to the verifier.

**State machine (off-chain, per candidate).**

```
PLANNED -> VERIFIED_UNSIGNED -> [owner-approved signing: OUT OF SCOPE] -> SUBMITTED -> {LANDED | DROPPED | REVERTED_ATOMIC}
   |              |
   +-> REJECTED   +-> REJECTED (any pre-sim or post-sim violation; broadcastsAttempted == 0)
```
`PLANNED -> VERIFIED_UNSIGNED` is exactly `verifyUnsignedAtomicBundle`; no state past `VERIFIED_UNSIGNED` exists in Lane A code.

| Failure mode | Containment |
|---|---|
| Quote stale / pool moved | P1 reverts the transaction; Jito drops the bundle: tip and fees not charged (`revertTipBurnLamports = 0n`). Never submit outside Jito (a public-mempool revert burns fees). |
| `max_slot` exceeded | `StalePlan` revert. |
| ALT deactivated/extended/closed | Transaction fails at load; builder re-reads ALT + blockhash from one RPC context; frozen ALTs remove the mutation case. |
| Tick/bin array rotation, bitmap extension needed | Builder precomputes directional arrays from local state (Section 7); wrong set ⇒ venue error ⇒ atomic revert. |
| Reserve drained / `FlashLoansDisabled` (6036) / `MultipleFlashBorrows` (6035) | Revert; builder re-checks reserve status and `flash_loan_fee_sf != u64::MAX` each build. |
| CU overrun | `ComputationalBudgetExceeded` revert; verifier pre-rejects any declared limit `> 1_400_000n` and any `unitsConsumed` above it. |
| Packet > 1232 bytes | Cannot be sent; verifier rejects `TX_TOO_LARGE` before any RPC. |
| Tip auction lost | Bundle not included; no state change. |
| Duplicate submission | Same signed transaction ⇒ same signature (idempotent); bundle UUID / `plan_id` logged to the ledger. |
| Hot key theft | Bounded by `max_float`; `pause()` by operator or admin; admin rotates operator. |
| Operator tries a Drift CPI | Router compile-time deny list reverts `BlockedProtocol` on any passed account equal to the Drift program id; verifier also rejects offline. |
| Sim/exec divergence (state changed between simulation and landing) | P1 is evaluated again on-chain at landing; the simulation is advisory, the on-chain inequality is binding. |

---

## 7. Direct CPI Layouts per Venue

General rules for every venue: (1) CPI target equals the compile-time program id; (2) the router passes **only** the accounts listed for that instruction, in that order; (3) instruction data is built by the router from typed fields; (4) the operator is the only signer and is passed through as the token authority; (5) after the CPI the router re-reads the output token account and uses the **balance delta** as the hop output.

### 7.1 Orca Whirlpool, program `whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc` `[repo]`

Instruction `swap_v2`, discriminator `[43, 4, 237, 11, 26, 201, 30, 98]` `[sdk: whirlpools-client SWAP_V2_DISCRIMINATOR]`.
Data: `disc(8) | amount u64 | other_amount_threshold u64 | sqrt_price_limit u128 | amount_specified_is_input bool | a_to_b bool | remaining_accounts_info Option<…>` (tag `0` when none) → 43 bytes `[sdk]`.

| # | Account | Mut | Signer |
|---|---|---|---|
| 0 | token_program_a | | |
| 1 | token_program_b | | |
| 2 | memo_program | | |
| 3 | token_authority (operator) | | ✔ |
| 4 | whirlpool | ✔ | |
| 5 | token_mint_a | | |
| 6 | token_mint_b | | |
| 7 | token_owner_account_a | ✔ | |
| 8 | token_vault_a | ✔ | |
| 9 | token_owner_account_b | ✔ | |
| 10 | token_vault_b | ✔ | |
| 11–13 | tick_array_0 / 1 / 2 | ✔ | |
| 14 | oracle | ✔ | |

Order and mutability verified against the installed client `[sdk]`. Notes:
* **DynamicTickArray.** Orca has introduced a variable-size tick array account type that stores only initialized ticks; the installed client contains no such symbol, so the tick-array account layout, PDA seeds, the "next array" traversal and how many arrays a swap may touch are `[pin]`. The router never decodes tick arrays; the **builder** selects the arrays from local state and the program validates that each is owned by the Whirlpool program and PDA-derives from the pool (`["tick_array", whirlpool, start_tick_index]` `[pin]`).
* **Adaptive-Fee Oracle.** `oracle` is passed **writable** `[sdk]`. For pools with an adaptive fee tier the fee rate varies with a volatility accumulator held in the oracle account, so the local quote must replay that accumulator at the same slot or it will systematically overestimate output (the fee-variance model and account layout are `[pin]`). Static-fee pools ignore it.
* Router validation: pool `whirlpool_mint_a/b`, `vault_a/b` in pool state equal accounts 5–10; `a_to_b` selects which owner account is the input; threshold `= min_out`.

### 7.2 Raydium CLMM, program `CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK` `[repo]`

Instruction `swap_v2` `[pin]`. Data (`[pin]`): `disc(8) | amount u64 | other_amount_threshold u64 | sqrt_price_limit_x64 u128 | is_base_input bool` = 41 bytes (`sqrt_price_limit_x64 = 0` selects the program default).
Accounts `[pin]`: `payer (signer)`, `amm_config`, `pool_state (w)`, `input_token_account (w)`, `output_token_account (w)`, `input_vault (w)`, `output_vault (w)`, `observation_state (w)`, `token_program`, `token_program_2022`, `memo_program`, `input_vault_mint`, `output_vault_mint`, then **remaining accounts**: the **tick-array bitmap extension** (PDA seeds `["pool_tick_array_bitmap_extension", pool_state]` `[pin]`; the reference engine derives it with `getPdaExBitmapAccount` and treats a missing extension as unhydrated `[sdk: src/engine/raydium-clmm.ts]`) followed by the tick arrays the swap crosses, in traversal order (writable).
* The bitmap extension is **required** whenever the swap's tick range leaves the pool's inline bitmap window; passing it always is correct and costs one account. The builder derives the exact tick arrays with the SDK's `TickArrayBitmapUtil.findTickArrayAddress` logic `[sdk]` mirrored locally.
* The reference repo carries a dedicated regression test for Raydium dynamic-fee handling (`tests/raydium-dynamic-fee-immutability.test.cjs`; its contents were not reviewed for this spec). The local quote must use the program's actual fee source (`amm_config` + pool dynamic-fee state `[pin]`).

### 7.3 Meteora DLMM, program `LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo` `[repo]`

Instruction `swap2` `[sdk]`. Data: `disc(8) | amount_in u64 | min_amount_out u64 | remaining_accounts_info` (Borsh vector of slices; empty when no Token-2022 transfer-hook accounts) `[sdk]`/`[pin]` for the exact encoding.
Accounts in order `[sdk]`: `lb_pair (w)`, `bin_array_bitmap_extension (optional)`, `reserve_x (w)`, `reserve_y (w)`, `user_token_in (w)`, `user_token_out (w)`, `token_x_mint`, `token_y_mint`, `oracle (w)`, `host_fee_in (optional, w)`, `user (signer)`, `token_x_program`, `token_y_program`, `memo_program`, `event_authority`, `program`, then **remaining accounts = bin arrays (w)**.
* **Optional accounts** are encoded by passing the program id in that slot (Anchor convention; the same convention the klend codegen uses for absent referrer accounts `[sdk]`). `[pin]`.
* **Directional bin arrays.** Bin arrays must be supplied in swap-traversal order starting at the active bin's array, and arrays on the opposite side are omitted. The reference engine's test fixes the rule: with the direction flag `true` the result is the active array then arrays at **lower** indices, with `false` the active array then **higher** indices (`orderDirectionalBinArrays`, `[sdk: tests/meteora-directional-bins.test.cjs]`). Selling X for Y moves the price (and bin id) down, so `swap_for_y` should correspond to the lower-index order; that flag mapping is `[pin]`. Missing a needed array fails the swap, atomically.
* The DLMM fee has a base and a volatility-dependent variable component; the local quote replays `volatility_accumulator` at landing slot `[pin]`.

### 7.4 PumpSwap AMM, program `pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA`

Program id is pinned in `unsigned_tx_verifier.mjs` (`PUMPSWAP_PROGRAM_ID`) from the PR-4 brief and decodes to a valid 32-byte key; its correctness is `[pin]`. Constant-product AMM with `buy` / `sell` instructions `[pin]`. Accounts `[pin]` include: pool, user (signer), global_config, base mint, quote mint, user base/quote token accounts, pool base/quote vaults, protocol-fee recipient and its token account, the two token programs, system/associated-token programs, event authority, program, and creator-fee vault accounts; the exact list has changed across releases, so the builder must be generated from the pinned IDL, never hand-written. Fee = LP fee + protocol fee + creator fee, all `[pin]` from `GlobalConfig`/pool; quote math is the exact-integer constant-product form of `docs/pending/SOLANA_ATOMIC_ARB_SPEC.md` §2.1 with fees applied to the input side as the program does. Token-2022 mints and creator-fee mints are rejected in v1 unless explicitly allow-listed.

### 7.5 Sanctum Infinity, program `5ocnV1qiCgaQR8Jb8xWnVbApfaygJ8tNoZfgPwsgx9kx` `[repo: lst_clmm_scanner.mjs SANCTUM_INFINITY_PROGRAM_ID]`

Used for the LST legs (JitoSOL, mSOL, bSOL, INF, dSOL — mints `[repo]`): SOL↔LST mint/instant-unstake against the pool, i.e. the two `ARB_DIRECTIONS` of `lst_clmm_scanner.mjs` `[repo]`. Instructions `[pin]`: `SwapExactIn` / `SwapExactOut`; the account list contains the signer, source/destination LST accounts and mints, the pool state, the LST-state list, source/destination reserve accounts, the protocol-fee accumulator, the pricing program and **per-LST SOL-value-calculator program accounts**, with data fields for the source/destination calculator account counts, source/destination LST indexes (positions in the LST-state list), `min_amount_out` and `amount` `[pin]`. The calculator programs and the pricing program are *additional CPI targets* and must each be compile-time allow-listed. Quote = pool exchange-rate × pricing-program fee `[pin]`.

### 7.6 Venues deliberately out of v1

Phoenix (`phoenix`, allowed in `lst_clmm_scanner.mjs`) and Jupiter v6 as an on-chain CPI target are not part of the direct router. (The off-chain verifier still permits Jupiter v6 as a *top-level* swap program for the current non-router path.)

---

## 8. Security Invariants (normative)

| ID | Invariant | Off-chain mirror in `unsigned_tx_verifier.mjs` |
|---|---|---|
| S1 / P1 | `E - S >= F + T + X + m`, `m >= 1`, evaluated on-chain in `execute_atomic` and re-checked in `settle`. | `NET_PROFIT_BELOW_MINIMUM` (exact `BigInt`, boundary `==` passes) |
| S2 / P2 | Every declared touched token account (other than the profit leg) ends `>=` its start. | `TOKEN_BALANCE_DECREASED` |
| S3 | `operator`-only entry points; `paused` blocks execution; `admin != operator`; config is a PDA; `ZeroAddress` on any zero key. | n/a (on-chain only) |
| S4 | Exact sequence by introspection: ComputeBudget first, lender borrow first, **exactly one** `execute_atomic`, lender repay naming the same reserve/market/amount and `borrow_instruction_index == actual index`, then `settle`, then the tip **last**; no other program in the transaction. | `FLASH_BORROW_NOT_FIRST`, `FLASH_REPAY_NOT_BEFORE_TIP`, `FLASH_BORROW_INDEX_MISMATCH`, `FLASH_AMOUNT_MISMATCH`, `FLASH_RESERVE_MISMATCH`, `TIP_NOT_LAST`, `UNALLOWLISTED_PROGRAM`, `COMPUTE_BUDGET_NOT_LEADING` |
| S5 | **Drift hard blocklist**: the Drift program id `dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH` and any drift-tagged venue are denied at compile time; the router reverts `BlockedProtocol` if **any** account passed to it, any CPI target, or any introspected instruction program equals the Drift id. No admin call can remove it. | `BLOCKED_PROTOCOL_DRIFT` over plan tags, instructions, static+ALT-resolved keys, **every ALT entry**, raw bytes; `BLOCKED_PROTOCOL_DRIFT_IN_SIMULATION` over simulation logs (catches a CPI the static scan cannot see) |
| S6 | No caller-supplied CPI bytes; venue instruction data is constructed from typed fields. | (design property; no arbitrary instruction data accepted by the router) |
| S7 | Hop amounts chain by measured token-account balance deltas; `amount_in` is explicit, never "whole balance". | — |
| S8 | Mint chain: `mint_in(0) == mint_out(n-1) == borrowed mint`; `mint_in(i+1) == mint_out(i)`. | `FLASH_ASSET_NOT_WSOL` (+ `HOP_PROGRAM_MISMATCH` when hops are declared) |
| S9 | Account integrity: owner program checks on every pool/vault/token account; pool-state mint/vault cross-references; token accounts owned by the operator float; classic SPL or allow-listed Token-2022 mints only (no transfer fee/hook unless allow-listed `[pin]`). | `WSOL_ACCOUNT_INVALID`, `TOKEN_ACCOUNT_REASSIGNED` |
| S10 | Tip: recipient in the 8 compile-time Jito accounts, rotation index validated, **static** key, `T >= 1_000`, `T <=` share cap and `T <= Surplus - m`. | `TIP_RECIPIENT_NOT_ALLOWLISTED`, `TIP_ROTATION_MISMATCH`, `TIP_ACCOUNT_IN_ALT`, `TIP_AMOUNT_MISMATCH`, `TIP_DELTA_MISMATCH`, `TIP_SHARE_EXCEEDS_CAP`, `MULTIPLE_TIP_TRANSFERS` |
| S11 | CU limit read from introspection `<= 1_400_000`; transaction `<= 1232` bytes; `numRequiredSignatures == 1`. | `COMPUTE_UNITS_EXCEED_LIMIT`, `COMPUTE_UNITS_MISMATCH`, `UNITS_CONSUMED_EXCEED_LIMIT`, `TX_TOO_LARGE`, `NUM_REQUIRED_SIGNATURES_NOT_ONE`, `SIGNATURE_PRESENT` |
| S12 | `Clock.slot <= max_slot`. | `PRE_STATE_STALE_SLOT` (pre-state vs simulation slot) |
| S13 | The program contains no `Close`, `Assign`, `Allocate` or arbitrary-lamport-transfer path; lamports leave the operator only through the validated tip and fee. | `UNEXPECTED_SYSTEM_PROGRAM_INSTRUCTION` |
| S14 | Idempotency/audit: `plan_id` (sha256) is emitted with `sol_log_data` and recorded in the ledger; the signed transaction signature is the natural idempotency key. | — |
| S15 | Upgrade authority: cold multisig during rollout, **made immutable after audit** (owner decision); no admin path can add a CPI target without a program upgrade. | — |

Unit-level proof obligations for the verifier are in `sol_jito_bot/test/unit/unsigned_tx_verifier.test.mjs`, including mutation checks of the boundary conditions (`<` vs `<=` on profit, `>` vs `>=` on size and compute units, ALT scan, signer count, tip allow-list, signature zero check, strict `sim.err === null`).

---

## 9. Verification Plan (before any Lane B code)

1. **Differential math**: every integer formula in Section 4 implemented twice (JS `BigInt` in `sol_rpc_safety.mjs`/`unsigned_tx_verifier.mjs`, Rust `u128` in the program) and property-tested for bit equality over boundary and random inputs, including `flash_loan_fee_sf` near `2^64-1` and `B` near `2^64-1`.
2. **Deterministic simulation**: a program-test harness (LiteSVM/Mollusk-class or a mainnet-fork runner `[pin: choose and pin version]`) running the router against **frozen mainnet account snapshots** of klend, Orca, Raydium CLMM, Meteora DLMM, PumpSwap and Sanctum at recorded slots. Required cases: success; stale `max_slot`; missing bitmap extension; missing/wrong-direction bin array; wrong tick array; pool with a fake vault; fee-on-transfer Token-2022 mint; second `execute_atomic`; borrow index off by one; repay amount off by one; tip to a non-allow-listed account; Drift id in every account position; `min_profit == 0`; `min_profit == u64::MAX` (simulation probe returns exact profit in logs); operator not signer; paused.
3. **Tx-level parity**: every transaction the harness accepts must pass `verifyPreSimInvariants`; every transaction the verifier rejects must also fail (or be unreachable) in the harness. Disagreement is a defect in one of the two.
4. **Fuzzing**: instruction-data and account-order fuzzing of the introspection parser (truncated data, wrong discriminator, extra instructions, CPI-depth > 1).
5. **Shadow**: run the local quote → build → `verifyUnsignedAtomicBundle` loop read-only for the shadow period required by `docs/GROUND_TRUTH.md` §5/§6 and `apex/fund/benchmark_certifier.py` (DSR/PBO/purged walk-forward as applicable; "high Sharpe is a bug until proven"). Record measured: build latency (replacing the unverified 3–15 s figure), landing rate, tip paid / surplus, `unitsConsumed`, serialized bytes.
6. **External review**: at most one focused review (Claude or Codex) of the program before owner sign-off (`AGENTS.md` Lane B).

---

## 10. Rollout Gates and Approval Boundaries

| Gate | Content | Lane | Needs |
|---|---|---|---|
| G0 | This spec reviewed and merged. | A | green `Fast Gate`, lane guard `PASS_LANE_A` |
| G1 | Verifier follow-up: router program id, `settle`, `profitSinkAccounts`, per-venue instruction decoders. | A | same as G0 |
| G2 | Program crate + harness + differential tests (no deploy, no keys). | B (new live-path code) | dedicated `lane-b` PR, rejection/idempotency tests, ≤ 1 external review |
| G3 | Devnet deployment of an **unfunded** build; `SOL_JITO_LIVE_ARMED` stays `0`. | B | explicit owner approval naming the cluster and program id |
| G4 | Mainnet deployment and any signing/broadcast path: key custody, upgrade authority, `max_float`, capital cap, HALT/breaker wiring. | B | explicit owner approval; arming mainnet is the owner's act (`state/mainnet/ARMED` is protected) |

`docs/HL_EDGE.md`, `apex/trials.py`, `apex/live/*` and `mev_bot/` are not touched by this document or by G0/G1. New trial proposals go to `docs/pending/<name>.md` and are registered only by the owner.

---

## 11. Honest Open Risks

* **Latency claim unverified.** The 3–15 s Jupiter figure is not measured here; direct CPI removes HTTP but not the need for *fresh local state* — a stale local quote loses just as surely, and the reference engine's quote queue (24 s p95) shows the dominant cost may be local state/quote throughput, not HTTP.
* **CU headroom.** Three CLMM-class hops are near the 1.4M ceiling on repo planning constants; the 2-hop cap in v1 may exclude profitable triangles.
* **Competition.** Public Solana atomic arbitrage is a crowded searcher market; tip floors (`P50/P75/P95` in `jito_tip_engine.mjs`) can consume the surplus. Nothing here establishes positive expected value; EV requires the shadow evidence in Section 9.
* **Venue program upgrades.** Every venue program is upgradeable by its authority; an instruction/account-list change breaks the builder (atomic revert, no loss) or, worse, changes semantics. Pinned IDL hashes + canary simulation each slot-window are required.
* **Single point of trust: upgrade authority** until made immutable.

---

## 12. `[pin]` Checklist (resolve before G2)

1. klend `Reserve` byte offset of `config.fees.flash_loan_fee_sf`; exact flash-fee rounding / minimum; fee-receiver semantics on repay (`F` charged on top of `liquidity_amount`).
2. MarginFi V2 flash instruction account layouts, top-level restriction, health-check flags, fee (assumed 0 bps).
3. Orca: current `swap_v2` argument struct incl. `remaining_accounts_info`; DynamicTickArray layout/seeds/traversal; adaptive-fee oracle layout and fee formula; tick-array count per swap.
4. Raydium CLMM `swap_v2` discriminator, argument struct, remaining-account ordering, bitmap-extension seeds, dynamic-fee source.
5. Meteora DLMM `swap2` argument encoding incl. `remaining_accounts_info`; optional-account placeholder convention; variable-fee model.
6. PumpSwap program id, `buy`/`sell` discriminators, account list, fee components.
7. Sanctum Infinity instruction discriminants/arguments, pricing + calculator program ids, LST-state-list layout.
8. Address Lookup Table: `freeze_lookup_table` availability, warm-up slots, 256-entry cap, deactivation cooldown.
9. Per-transaction account-lock limit on the target cluster.
10. Anchor-vs-Pinocchio CU overhead benchmark.
11. Token-2022 extension policy (transfer fee, transfer hook, confidential transfer) for each allow-listed mint.
12. Jito: tip-detection semantics for a CPI-originated transfer (v1 uses a top-level static transfer, so not relied on), bundle size limit, and tip-account list currency (the eight accounts are `[repo]` constants and must be re-read from the Block Engine before any live use).

---

## Appendix A: Constants (single source of truth is the code)

| Name | Value | Source |
|---|---|---|
| `SOLANA_MAX_TX_BYTES` | `1232` | verifier |
| `SOLANA_MAX_BASE64_TX_CHARS` | `1644` | verifier |
| `SOL_MAX_TX_COMPUTE_UNITS` | `1_400_000n` | `sol_rpc_safety.mjs` `[repo]` |
| `DRIFT_PROGRAM_ID` | `dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH` | `sol_rpc_safety.mjs` `[repo]` |
| Kamino Main Market | `7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF` | verifier `KAMINO_MAIN_MARKET`; reference engine `[sdk]` |
| klend program | `KLend2g3cP87fffoy8q1mQqGKjrxjC8boSyAYavgmjD` | `[repo]`, `[sdk]` |
| MarginFi V2 program | `MFv2hWf31Z9kbCa1snEPYctwafyhdvnV7FZnsebVacA` | `[repo]` |
| klend `flash_borrow_reserve_liquidity` disc. | `[135,231,52,167,7,52,212,193]` | `[sdk]` |
| klend `flash_repay_reserve_liquidity` disc. | `[185,117,0,203,96,245,180,186]` | `[sdk]` |
| WSOL mint | `So11111111111111111111111111111111111111112` | `[sdk]` |
| Jito tip accounts (8) | `JITO_MAINNET_TIP_ACCOUNTS` | `jito_tip_engine.mjs` `[repo]` |
| `JITO_MIN_TIP_LAMPORTS` / default max tip share | `1_000n` / `7_500n` bp | `jito_tip_engine.mjs` `[repo]` |

## Appendix B: Failure-code index of the off-chain verifier

`TX_TOO_LARGE`, `INVALID_COMPUTE_UNITS`, `COMPUTE_UNITS_EXCEED_LIMIT`, `COMPUTE_UNITS_MISMATCH`, `COMPUTE_UNIT_LIMIT_MISSING`, `COMPUTE_UNIT_PRICE_MISMATCH`, `NUM_REQUIRED_SIGNATURES_NOT_ONE`, `SIGNATURE_PRESENT`, `SIGNATURE_COUNT_MISMATCH`, `NOT_V0_MESSAGE`, `PAYER_MISMATCH`, `BLOCKED_PROTOCOL_DRIFT`, `BLOCKED_PROTOCOL_DRIFT_IN_SIMULATION`, `TIP_RECIPIENT_NOT_ALLOWLISTED`, `TIP_RECIPIENT_MISMATCH`, `TIP_ROTATION_MISMATCH`, `TIP_NOT_LAST`, `TIP_ACCOUNT_IN_ALT`, `TIP_AMOUNT_MISMATCH`, `TIP_DELTA_MISMATCH`, `TIP_SHARE_EXCEEDS_CAP`, `MULTIPLE_TIP_TRANSFERS`, `UNALLOWLISTED_PROGRAM`, `PROGRAM_ID_FROM_ALT`, `ALT_UNRESOLVED`, `ALT_INDEX_OUT_OF_RANGE`, `DUPLICATE_ACCOUNT_KEY`, `FLASH_*`, `HOP_PROGRAM_MISMATCH`, `SIMULATION_ERROR`, `UNITS_CONSUMED_EXCEED_LIMIT`, `UNITS_CONSUMED_EXCEED_DECLARED`, `NET_PROFIT_BELOW_MINIMUM`, `TOKEN_BALANCE_DECREASED`, `PRE_STATE_STALE_SLOT`. Every failure sets `broadcastsAttempted = 0`, `signaturesCreated = 0`, `privateKeysLoaded = 0`.
