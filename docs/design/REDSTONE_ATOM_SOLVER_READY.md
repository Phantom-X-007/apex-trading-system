# RedStone Atom OEV Solver-Ready Architecture Blueprint (`AtomOevAdapter` v2.2)

*Status: Engineering blueprint only — **Lane A design artifact** (Wave 12-T6, 2026-11-27). Nothing in this document modifies sealed `contracts/`, `mev_bot/`, `mev_bot/launch_lock.json`, or authorizes deploying contracts, funding bonds, requesting API keys, or arming live execution. Every on-chain or external-onboarding action requires explicit owner approval and a dedicated small `lane-b` PR.*

---

## 1. Why This Matters & Scope Separation

On-chain forensics in Track 1 (`docs/research/mev/F_morpho_liquidation_map.md` §5, `G_flashloan_round2.md` §1.1–1.3) verified that **80–90% of HyperEVM liquidation bonus** flows exclusively through RedStone Atom OEV Executor proxies rather than public mempool keepers:

| Protocol (HyperEVM, Chain 999) | Verified Atom Proxy | Share of Liq Bonus | Flash Loan Fee | Measured Competitor Gross Bid Share |
|---|---|---:|---:|---:|
| **Morpho Blue** | `0xf2314753…` (`execute` `0x9038624a`) | **80%** ($252k / $314k, 30d) | **0 bps** (Path E `onMorphoLiquidate`) | 58%–95% (vw 75.1%, median 82.5%) |
| **HyperLend (Aave v3)** | `0x7a0ea1f7…` (`execute` `0x9038624a`) | **90%** ($57.4k / $64.1k, 7d) | **4 bps** (or 0 bps via Morpho flash, Path C) | 66%–94% (vw ~77–84%, median ~87%) |

Both underlying RedStone Multi-Feed Adapters (`0x24c89643…`, `0xe4aE8874…`) hardcode their authorized updater whitelist in runtime bytecode: a public searcher cannot push a signed RedStone price update on its own.

- **Today (Lane A, this PR):** `apex/redstone_atom_oev_sim.py` (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`) implements the exact 60-digit `Decimal` sealed-bid valuation & winner's-curse-proof shading optimizer (`price_oev_liquidation_bid`), multi-regime revenue forecaster (`simulate_oev_session` across normal / `-10%` / `-20%` HYPE crashes), tamper-evident snapshot verification, and `prove_causality` replay proof.
- **Future (Lane B, owner-approved):** Deploy `AtomOevAdapter` wrapping the sealed v2.1 `ApexAtomicFlashExecutor` bytecode (without altering v2.1 source or resealing `mev_bot/launch_lock.json`) and connect a sub-50 ms off-chain solver runner. See `docs/design/REDSTONE_OEV_COMPETITOR_SPEC.md` for complementary oracle-quorum and cliff-ladder design.

---

## 2. `AtomOevAdapter` Wrapper Around `ApexAtomicFlashExecutor`

### 2.1 Why a Thin Wrapper (and Not Direct Callback Into v2.1)

Inspecting sealed `contracts/ApexAtomicFlashExecutor.sol` (bytecode SHA-256 pinned in `mev_bot/launch_lock.json`) shows three structural reasons it cannot act directly as RedStone Atom's `operationCallback`:

1. `executeMorphoLiquidation` (Path E) and `executeAaveLiquidation` (Path C) enforce `onlyExecutor` (`msg.sender == operator || msg.sender == owner`).
2. `_settle(...)` sweeps 100% of captured ERC-20 `profitToken` straight to `treasury`, leaving zero balance inside the executor to convert into native HYPE.
3. The executor has no `payBid{value: bidAmount}(bidAmount)` settlement call (which RedStone Atom requires within `BID_PAY_GAS_LIMIT = 100,000` gas).

### 2.2 Zero-Bytecode-Change Wrapper Topology (Recommended v2.2 Pattern)

Deploy a **dedicated second instance** of the identical sealed `ApexAtomicFlashExecutor` bytecode (verified against `mev_bot/launch_lock.json`) configured with:
- `owner = ColdOwnerMultisig`
- `operator = AtomOevAdapter`
- `treasury = ColdTreasury` (retaining the v2.1 invariant that all liquidation ERC-20 profit lands straight in cold treasury!)

Keep the existing public keeper's v2.1 executor completely untouched.

```text
RedStone Atom Executor (0xf2314753... / 0x7a0ea1f7...)
  │
  │ 1. Push signed RedStone priceUpdate to Multi-Feed Adapter
  │ 2. Callback: AtomOevAdapter.onAtomOperation(operationData)
  ▼
AtomOevAdapter (dedicated Lane B wrapper, holds capped native-HYPE bid float)
  │
  │ 3. Authenticate caller == ATOM_EXECUTOR, deadlineBlock, !usedBidId[bidId],
  │    per-tx & UTC-day bid caps, !paused, nonReentrant
  │ 4. Forward verified calldata to sealed ApexAtomicFlashExecutor
  │    (Path E executeMorphoLiquidation or Path C executeAaveLiquidation)
  ▼
ApexAtomicFlashExecutor (identical sealed v2.1 bytecode)
  │
  │ 5. Liquidate + swap seized collateral -> loan/debt token
  │ 6. Enforce profit >= minProfit (covering bidUsd + minNetProfitUsd) OR REVERT
  │ 7. Sweep 100% profit to ColdTreasury; reset all ERC-20 approvals to 0
  ▼
AtomOevAdapter
  │
  │ 8. Mark usedBidId[bidId] = true; update dailySpentWei[utcDay]
  │ 9. ATOM_EXECUTOR.payBid{value: bidAmountWei}(bidAmountWei)  (<= 100,000 gas)
  │ 10. Emit AtomBidSettled(bidId, path, bidAmountWei, minProfit)
  ▼
Entire transaction commits atomically (or reverts wholly with 0 bid paid).
```

### 2.3 Design Interface Sketch (Uncompiled, Non-Normative Until Lane B Audit)

```solidity
// Design sketch only — NOT compiled, NOT deployed, NOT part of sealed contracts/.
interface IAtomOevAdapter {
    struct AtomPayload {
        bytes32 bidId;            // deterministic sha256(chainId, adapter, path, borrower, roundId, nonce)
        uint8   path;             // 5 = Morpho Path E, 3 = HyperLend Path C
        uint64  deadlineBlock;    // strictly >= block.number
        uint256 bidAmountWei;     // native HYPE wei; must equal auction bid
        uint256 minProfitRaw;     // loan-token units >= ceil((bidUsd + minProfitUsd) / loanTokenUsd)
        bytes   executorCalldata; // ABI-encoded call to executeMorphoLiquidation / executeAaveLiquidation
    }

    /// Invoked exclusively by the immutable RedStone Atom Executor inside execute(...).
    function onAtomOperation(bytes calldata operationData) external;

    /// Owner-controlled native-HYPE bid float management (capped <= dailyBidCapWei).
    function fundBidFloat() external payable;
    function withdrawBidFloat(uint256 amountWei) external; // transfers strictly to cold treasury
    function pause() external;                             // owner or hot guardian
    function unpause() external;                           // owner only
}
```

### 2.4 Small-Block Gas Budget (HyperEVM 3,000,000 Gas Cap)

HyperEVM small blocks (~1 s cadence) cap at `3,000,000` gas (`mev_bot/hl_big_blocks.mjs`):

| Execution Component | Budgeted Gas | Notes |
|---|---:|---|
| RedStone `priceUpdate` verification + adapter write | ~180,000 | Executed by Atom proxy before callback |
| `AtomOevAdapter` auth, replay check, cap accounting | ~45,000 | Cold SLOAD/SSTORE for `usedBidId` + daily counter |
| `ApexAtomicFlashExecutor` liquidation + V3/Algebra swap | ~850,000–1,400,000 | Median measured liquidation ~806k gas (Track C §4) |
| `ATOM_EXECUTOR.payBid{value: bidAmountWei}` | ≤ 100,000 | Hard on-chain `BID_PAY_GAS_LIMIT = 100,000` |
| RedStone `GAS_OVERHEAD` accounting | 35,000 | Verified on-chain constant |
| **Total worst-case tx gas** | **≤ 1,760,000** | Fits comfortably inside `2,500,000` (`APEX_MAX_TX_GAS`) & 3M small block |

*Float replenishment note:* Using a pre-funded native-HYPE bid float (capped at `dailyBidCapWei`) keeps `payBid` to a single ~30k-gas native call well inside the `100,000`-gas `BID_PAY_GAS_LIMIT` and avoids extra WHYPE-unwrap/DEX-hop risk inside the callback. Cold treasury periodically rebalances stablecoin profits back into HYPE float under owner policy.

---

## 3. Callback Authentication & Replay Defense

Every callback execution enforces **six layered authentication checks** before calling the executor:

1. **Immutable Caller Pinning:** `if (msg.sender != ATOM_EXECUTOR) revert UnauthorizedCaller();` — separate adapter deployments (or immutable per-protocol executor addresses) ensure Morpho's Atom proxy cannot invoke HyperLend paths or vice versa.
2. **Selector Allowlisting:** `AtomOevAdapter` inspects the first 4 bytes of `executorCalldata` and accepts **only** `executeMorphoLiquidation.selector` (path 5) or `executeAaveLiquidation.selector` (path 3). Governance, rescue, and arbitrary-call selectors are unconditionally rejected.
3. **Solver Signature Binding:** Off-chain, RedStone's `execute(...)` verifies `liquidationSig` against our dedicated hot solver EOA committing to `(operationCallback, keccak256(operationData), bidAmount, nonce, maxTxGasPrice)`. Thus neither a rogue auctioneer nor a mempool observer can alter `minProfitRaw`, `bidAmountWei`, or `executorCalldata` without invalidating `liquidationSig`.
4. **Single-Use Deterministic `bidId`:** `if (usedBidId[payload.bidId]) revert ReplayBidId();` is checked before execution and persisted before `payBid` (CEI pattern). Mirrors APEX's deterministic `cloid` ("lookup first, never blindly resend") invariant.
5. **Tight Block Deadline:** `if (block.number > payload.deadlineBlock) revert ExpiredAuction();` prevents delayed bundle inclusion after adverse price moves.
6. **Reentrancy & Pause Guard:** `nonReentrant` and `whenNotPaused` wrap `onAtomOperation`; `pause()` is callable by owner or hot guardian to halt new bids immediately while never blocking owner withdrawals to cold treasury.

---

## 4. Atomic Profit-or-Revert Guarantee

`AtomOevAdapter` enforces a strict **zero-loss atomic execution invariant** aligned directly with `apex/redstone_atom_oev_sim.py`:

1. **Off-Chain Valuation Invariant (`price_oev_liquidation_bid`):**
   - Computes exact 60-digit `Decimal` `net_ev_before_bid_usd = (seize - repay) - (swap_cost + flash_fee + gas + adverse_move_buffer)`.
   - Shades via game-theoretic `(N - 1) / N` clamped to `[protocol_oev_share_floor_pct, max_bid_share_cap]`.
   - Enforces **`bid_usd + min_profit_usd <= net_ev_before_bid_usd`** ALWAYS (never bidding when thin, stale, or unprofitable).
   - Emits `on_chain_min_profit_usd = bid_usd + min_profit_usd`.
2. **On-Chain Enforcement (`ApexAtomicFlashExecutor._settle`):**
   - `AtomOevAdapter` decodes and asserts `minProfitRaw >= payload.minProfitRaw` in `executorCalldata`, where `minProfitRaw = ceil(on_chain_min_profit_usd / loanTokenUsd)` (cost rounded UP so profit is never overstated).
   - Inside `ApexAtomicFlashExecutor._settle`, if actual post-swap loan-token profit is `< minProfitRaw` (e.g., pool liquidity moved, oracle price differed, or unexpected fee occurred), the executor reverts with `InsufficientProfit(actualProfit, minProfitRaw)`.
3. **Whole-Bundle Atomicity:**
   - Because `ApexAtomicFlashExecutor` reverts before `payBid` executes, the entire Atom transaction reverts cleanly:
     - **0 ERC-20 debt borrowed/lost** (flash loan reverts atomically),
     - **0 `bidAmountWei` transferred** to `oevCollector`,
     - **0 residual approvals** left on any pool or lender.
   - Losing off-chain bids incur **0 on-chain gas** (`total_revert_gas_burned_usd == 0`), eliminating the public PGA revert-gas drawdown measured in `simulate_oev_session`.

---

## 5. Solver-Key Cold/Hot & Three-Plane Isolation

APEX's three-plane boundary is strictly preserved across on-chain and off-chain components:

| Security Plane | Keys & Assets | Authority | Explicitly Forbidden |
|---|---|---|---|
| **Plane A — APEX Trading** | HyperCore unified-mode trading account & agent key | Perps/spot strategies | Never imported by solver; never signs EVM Atom bids; never shares host secrets |
| **Plane B — Cold Owner / Treasury** | Hardware/multisig `owner` + `ColdTreasury` | Deploy, `unpause`, `setWhitelisted`, `fundBidFloat`, `withdrawBidFloat`, `requestWithdraw` on Atom bond | Never resides on hot VPS |
| **Plane B — Hot OEV Solver EOA** | Dedicated EOA on Tokyo VPS | Signs off-chain `liquidationSig` bids; holds minimal native HYPE bond (`0.1–5 HYPE`) + gas; can call `pause()` | **Cannot** withdraw bid float, change treasury, modify whitelists, or touch Plane A / Plane C |
| **Plane C — Intafaced Builder** | Standard-mode builder-fee address | Intafaced routed fee collection | APEX never reads individual customer orders, customer PII, or customer funds (`ThreePlaneIsolationError`) |

**Hard Capital Caps (Enforced Both Off-Chain & On-Chain):**
- Per-transaction bid ceiling (`perTxBidCapWei` — owner-configured; starts conservative and scales only on forward shadow evidence).
- UTC-day bid ceiling (`dailyBidCapWei` — keyed by `block.timestamp / 1 days`; adapter native HYPE balance capped at `<= dailyBidCapWei`).
- Off-chain circuit breaker: 3 consecutive on-chain reverts or persistent feed/clock skew transitions solver to `HALTED` (owner-only reset).

---

## 6. Off-Chain Solver Pipeline & Latency Budget

RedStone Atom WebSocket auction rounds complete in **~300–400 ms**. Target end-to-end solver latency is **≤ 50 ms p99** on Tokyo VPS (leaving ~250–350 ms network/auctioneer margin):

1. **WebSocket Intake (≤ 15 ms):** Maintain persistent TLS connections to HyperEVM private RPC (`newHeads`), Hyperliquid/Pyth/CEX fast feeds, and RedStone Atom auction stream.
2. **State & Route Quote (≤ 10 ms):** Evaluate cached pool reserves (≤ 1 block old; fail closed if older) and precomputed multi-hop swap routes per `(collateral, debt)`.
3. **Exact Valuation & Shading (≤ 2 ms):** Run the exact `price_oev_liquidation_bid` math (60-digit `Decimal` reference parity with `apex/redstone_atom_oev_sim.py`), rejecting stale/corrupt telemetry or `net_ev <= min_profit_usd`.
4. **Local `eth_call` Profit Simulation (≤ 18 ms):** Verify via `minProfit = type(uint256).max` against `ApexAtomicFlashExecutor` state override (`InsufficientProfit(actualProfit, max)`) that real on-chain swap output covers `bid_usd + min_profit_usd`.
5. **Durable Journal + Sign & Submit (≤ 5 ms):** Write deterministic `bidId` atomically (`fsync` + `os.replace`) before sending `liquidationSig` over persistent WebSocket; on crash/restart, reconcile `bidId` on chain before resuming.

---

## 7. RedStone Atom Onboarding & Lane B Promotion Checklist

Every box below must be completed in order before any live capital or solver key is activated:

- [ ] **O1. Owner Commercial & Risk Approval:** Explicit owner sign-off on RedStone onboarding contact, solver API key terms/SLA, bond deposit cap (`>= 0.1 HYPE`, 24 h withdraw cooldown), initial `perTxBidCapWei`, `dailyBidCapWei`, and `max_bid_share_cap` (default simulation cap `0.88` vs v2.1 public keeper `0.30` / `$250`).
- [ ] **O2. Registered Paper/Shadow Trial:** Log a forward shadow trial in `docs/pending/redstone_atom_oev_shadow.md` comparing simulated `price_oev_liquidation_bid` recommendations against revealed on-chain Atom winning bids over real HyperEVM market regimes (including at least one high-volatility event).
- [ ] **O3. Lane B Contract Implementation & Audit (`AtomOevAdapter`):** Dedicated `< 300 LOC` PR labeled `lane-b` with zero mixed Lane A files. Zero edits to `contracts/ApexAtomicFlashExecutor.sol` or `mev_bot/launch_lock.json` (`verify_launch_lock.mjs` green).
- [ ] **O4. HyperEVM Archive Fork Replay Tests:** Pin blocks containing real Morpho (`0xf2314753…`) and HyperLend (`0x7a0ea1f7…`) Atom liquidations; replay full `execute(...)` through `AtomOevAdapter` -> sealed `ApexAtomicFlashExecutor`, asserting:
  - profit swept to `ColdTreasury` >= `minProfitRaw`,
  - `payBid` succeeds within `100,000` gas,
  - zero residual approvals and zero stranded ERC-20 tokens.
- [ ] **O5. Security & Invariant Property Tests:** Verify non-Atom caller revert, disallowed selector revert, expired `deadlineBlock` revert, duplicate `bidId` replay revert, `bidAmountWei > perTxBidCapWei` revert, daily cap rollover, `InsufficientProfit` full-bundle revert (0 bid paid), and `pause()` / `withdrawBidFloat()` cold-only enforcement.
- [ ] **O6. Off-Chain Parity & Chaos Tests:** Reproduce `content_sha256` from `apex/redstone_atom_oev_sim.py` across ≥ 1,000 recorded frames (`prove_causality` green), verify crash-recovery `bidId` idempotency, stale-feed fail-closed `NO_BID`, and 3-revert circuit breaker.
- [ ] **O7. CI & Security Gate:** Green `Fast Gate (Security, JS, Live & UI)`, `python -m apex.security_audit --root .` at `7/7 PASS` (0 violations), 1 focused external security review, and explicit owner deployment sign-off.
