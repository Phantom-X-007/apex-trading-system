# G — Flash-Loan & On-Chain Extraction Round 2 (HyperEVM, Chain 999)

*Research sub-agent report, 2026-11-26. Read-only: no keys, no signing, no transactions, no git commits. Every on-chain fact below is verified via `eth_call`, `eth_getCode`, `eth_getStorageAt`, or receipt decoding against `rpc.hyperlend.finance` (archive) and `rpc.hypurrscan.io`, with raw outputs saved in `research_data/G_*.json`. Items not directly checked on chain are marked **UNVERIFIED**.*

---

## 1. RedStone OEV / Oracle-Update Access (Highest Priority)

### 1.1 Verdict: Track F's "80% Morpho operator" and Track C's "90% HyperLend operator" are NOT private bots — they are RedStone Atom OEV Executor proxies

Track F ([F_morpho_liquidation_map.md](F_morpho_liquidation_map.md) §4.2) observed that 80% of Morpho's 30-day liquidation bonus ($252k of $314k) flowed through a 170-byte proxy `0xf2314753fa7f6cdcc4d27cc6755077a68a6e2fe9` (selector `0x9038624a`) that pushed a RedStone `ValueUpdate` and liquidated in the same tx, while replaying the same push from an unrelated address was silently skipped. Track C ([C_competitor_census.md](C_competitor_census.md) §4) similarly found that `0x7a0ea1f770eef7e6e4d1233a76db16f797c872b5` took 90% of HyperLend's 7-day liquidation bonus ($57.4k of $64.1k).

Direct bytecode, EIP-1967 implementation, storage, and calldata verification (`research_data/G_sec1_probe1.json`, `G_sec1_oev_full.json`, `G_sec1_oev_deep.json`, `G_sec1_oev_verified.json`, `G_sec1_oev_bids_final.json`) proves both contracts are **RedStone Atom OEV Executor proxies** owned by RedStone (`0x0aA327aa5404D5D3433d33D1cD0da625090d1c74`), sharing the exact same 170-byte ERC-1967 proxy bytecode (Solidity `0.8.29`) and `execute(...)` ABI (`0x9038624a`):

```solidity
execute(
  address operationCallback,   // winning solver's liquidator contract
  bytes   operationData,       // solver-specific liquidation + swap payload
  bytes   liquidationSig,      // solver's signature committing to bid/nonce/callback
  uint256 bidAmount,           // OEV bid in native HYPE wei
  uint256 nonce,               // solver replay-protection nonce
  uint256 maxTxGasPrice,       // solver max gas price cap
  address priceAdapter,        // RedStone Multi-Feed Adapter
  bytes   priceUpdate          // signed RedStone updateDataFeedsValuesPartial payload
)
```

| Field (On-Chain Verified) | Morpho Atom Executor | HyperLend Atom Executor |
|---|---|---|
| **Proxy address** (`eth_getCode`: 170 B) | `0xf2314753fa7f6cdcc4d27cc6755077a68a6e2fe9` | `0x7a0ea1f770eef7e6e4d1233a76db16f797c872b5` |
| **EIP-1967 implementation** | `0xb7ef55af1fbce2f08820baf7911c0f1825202d56` (7,827 B) | `0x7c50f17b7fdb757e1c5a08ec04d7e29770c42438` (7,912 B) |
| **`owner()`** | `0x0aA327aa5404D5D3433d33D1cD0da625090d1c74` | `0x0aA327aa5404D5D3433d33D1cD0da625090d1c74` |
| **`auctioneer()`** | `0x6C246928F16528b0defD0891573DA0c02CFC14f7` | `0x84D5e280903e639a2886EFc88403c93267916071` |
| **`oevCollector()`** (Gnosis Safe proxy, 171 B) | `0xCf8252E831c6b0adf7332e4EE058432b3b805309` (Safe v1.3.0) | `0xAe7A5BE3C7a6036369F2a90D98d624aDD2e19372` (Safe v1.4.1) |
| **Live `oevCollector` native HYPE balance** | **3,795.96 HYPE** (~$235k @ $61.8) | **1,521.00 HYPE** (~$94k @ $61.8) |
| **Live Executor solver deposits balance** | **56.96 HYPE** (~$3,520) | **43.69 HYPE** (~$2,700) |
| **`MIN_DEPOSIT()`** | **`0.1 HYPE`** (`1e17` wei, ~$6.20) | **`0.1 HYPE`** (`1e17` wei, ~$6.20) |
| **`WITHDRAW_COOLDOWN()`** | **`86,400 s` (24 h)** | **`86,400 s` (24 h)** |
| **`BID_PAY_GAS_LIMIT()` / `GAS_OVERHEAD()` / `MAX_GAS()`** | `100,000` / `35,000` / `3,000,000` | `100,000` / `35,000` / N/A |
| **Underlying RedStone Multi-Feed Adapter** | `0x24c8964338deb5204b096039147b8e8c3aea42cc` | `0xe4aE88743c3834d0c492eabc47384c84bcadc6a6` |
| **Adapter EIP-1967 implementation** | `0x131141e6c88a3389a4ab2368d3bbc65df1bf4a7e` (8,416 B) | `0x354d1e7d9cf90841dfa252547881db96af2aae3e` |

*Note on FastLane Atlas:* Early HyperEVM OEV auctions used FastLane's Atlas framework — see the independent solver postmortem documenting an operator-linked bidder recycling >90% bids (`https://nikitadementev.com/we-beat-an-oev-auction-on-hyperevm-the-operator-was-bidding-in-it/`). The **current** HyperEVM Morpho and HyperLend liquidation executors (`0xf2314753...` and `0x7a0ea1f7...`) are **RedStone's native Atom Executor** contracts (zero Atlas `metacall` selectors; pure RedStone `execute` `0x9038624a`, docs: `https://docs.redstone.finance/`).

### 1.2 On-Chain Proof of the Hardcoded Updater Whitelist in Both RedStone Adapters

Scanning all `PUSH20` constants in both RedStone Multi-Feed Adapter implementations and querying `getAuthorisedSignerIndex(address)` (`getUniqueSignersThreshold() = 3`) proves **both adapters hardcode an explicit caller whitelist directly in runtime bytecode**:

1. **Morpho Adapter (`0x24c89643...` → impl `0x131141e6...`):**
   - **5 RedStone data signers** (`signerIndex 0..4`): `0x8bb8f32d...`, `0xdeb22f54...`, `0x51ce04be...`, `0xdd682dae...`, `0x9c5ae89c...`.
   - **6 authorized updaters** (`signer: false`): the 3 active RedStone relayer EOAs (`0x2327c3cd...`, `0x699dd8ba...`, `0xe08496b4...`), 2 spare EOAs (`0xc4d1ae5e...`, `0xcd6bfda4...`, 0 code / 0 HYPE), and **Morpho Atom Executor `0xf2314753...`**.
2. **HyperLend Adapter (`0xe4aE8874...` → impl `0x354d1e7d...`):**
   - Same **5 RedStone data signers**, plus **11 authorized updaters** including the 3 RedStone relayers and **HyperLend Atom Executor `0x7a0ea1f7...`** (and **not** `0xf2314753...`).
   - HyperLend's Aave Oracle (`0xC9Fb4fbE842d57EAc1dF3e641a281827493A630e`) points each reserve (`WHYPE` → `0xb6022412...`, `UBTC` → `0x89621c11...`, `UETH` → `0x4BAD96DD...`, `USDT0` → `0x61376924...`, etc.) to feed wrappers backed by `0xe4aE8874...` (LST reserves like `wstHYPE` → `0xd2b2bBCe...` use composite `prim:redstone/fundam-sec:chainlink/fundam-emerg:redstone/market`).

**Controlled archive replay proof (`G_sec1_oev_verified.json`):** Replaying real relayer tx `0xc581fa7e...` (HYPE push `56.31628760` → `56.57402219`) at **block `52,219,161` (`b - 1`)** via state-override code at four different `msg.sender` addresses:

| `msg.sender` calling `0x24c89643...` | `callOk` | HYPE before | HYPE after | Updated? |
|---|---:|---:|---:|---|
| `0x0000...bEEF` (unrelated public address) | `true` | `56.31628760` | `56.31628760` | **NO (silently skipped)** |
| `0x2327c3cd...` (RedStone Relayer #1) | `true` | `56.31628760` | `56.57402219` | **YES** |
| `0xf2314753...` (Morpho Atom Executor) | `true` | `56.31628760` | `56.57402219` | **YES** |
| `0x7a0ea1f7...` (HyperLend Atom Executor) | `true` | `56.31628760` | `56.31628760` | **NO (wrong protocol adapter)** |

**Conclusion:** A public searcher **cannot** push a signed RedStone price update to either Morpho's or HyperLend's adapter on its own. The **only** path to same-tx oracle-update + liquidation is participating as a solver in the **RedStone Atom auction** through `0xf2314753...` (Morpho) and `0x7a0ea1f7...` (HyperLend).

### 1.3 Active Solvers & Measured Auction Bid Share (`bidAmount / gross_bonus`)

Decoding the 13 largest 30-day Morpho Atom txs and 14 largest 7-day HyperLend Atom txs (`G_sec1_oev_bids_final.json`) proves **multiple independent solvers already compete in both auctions**:
- **8 active solver signers** hold live HYPE deposits on Morpho Atom (`0xf2314753...`): `0x9650630d...` (17.15 HYPE, nonce 506), `0x5708aa87...` (15.83 HYPE, nonce 124), `0x1ec3a3df...` (3.18 HYPE), `0xbe074277...` (3.00 HYPE, nonce 33), `0x271381c4...` (0.99 HYPE), `0xc8117e4e...` (0.97 HYPE), `0x89192a4b...` (0.93 HYPE), `0xd9fffdf0...` (0.66 HYPE).
- **6 active solver signers** hold live HYPE deposits on HyperLend Atom (`0x7a0ea1f7...`), including 5 of the same Morpho solvers plus `0xa8880ba9...` (8.56 HYPE, nonce 142).
- Different `operationCallback` contracts win across auctions (Morpho: `0x0a9657cB...`, `0x9bE3E318...`, `0xc53422bf...`, `0x45D6286e...`, `0x3eB046f2...`, `0x421a13BA...`; HyperLend: `0x0d0Ae44D...`, `0x9a102ac7...`, `0xa1Eb5bb0...`, `0xA2C71F78...`).

**Measured share of gross liquidation bonus paid as OEV `bidAmount` (`G_sec1_oev_bids_final.json`):**

| Protocol (sample) | Total `bidAmount` (USD) | Total gross bonus (USD) | Value-weighted bid share | Median per-tx bid share | Range (min–max) | Notes on pricing |
|---|---:|---:|---:|---:|---|---|
| **Morpho Atom** (`0xf2314753...`, top 13 txs, Oct–Nov) | **$168,986** | **$224,927** | **75.1%** | **82.5%** | 57.9% – 95%+ | Priced at daily candle close; huge $300k–$433k liquidations have 1–2% DEX exit slippage so gross-bonus share is 58–77%, i.e. **~75–88% of net profit**. |
| **HyperLend Atom** (`0x7a0ea1f7...`, top 14 txs, Nov 21 cascade) | **$46,691** (at $61.28 close) / **~$42.7k** (at $56 cascade bottom) | **$55,542** | **84.1%** (close) / **~77%** (intraday) | **~87%** (intraday) | ~66% – 94% | Nov 21 HYPE dipped to $55.7 intraday vs $61.28 daily close. On $500–$4k liquidations with tiny slippage, solvers bid **85–94% of gross bonus**, leaving **~6–15% net**. |

### 1.4 How a New Searcher Participates & Strategic Verdict for APEX

- **On-chain registration & bond (verified in bytecode):** No on-chain solver whitelist selector exists on `0xf2314753...` or `0x7a0ea1f7...`. Any EOA can call `deposit()` payable with **`>= 0.1 HYPE`** (~$6.20; active solvers park 1–17 HYPE = $60–$1,050) to cover auctioneer gas reimbursement (`GAS_OVERHEAD = 35,000`, `BID_PAY_GAS_LIMIT = 100,000`). Withdrawal requires `requestWithdraw(amount, recipient)` + **`24 h` (`86,400 s`) cooldown** → `executeWithdraw()`.
- **Off-chain auction access (**UNVERIFIED** terms — gated off-chain):** Solvers connect to RedStone's ~300–400 ms WebSocket auction stream (`oev/liquidations`, e.g. `*.oev.a.redstone.finance`) authenticated by an **`OEV_REDSTONE_API_KEY`** obtained by onboarding through RedStone (`https://docs.redstone.finance/`). Exact commercial eligibility / KYC / minimum latency SLA for receiving an API key is **UNVERIFIED** (not public on chain).
- **Exact OEV revenue split between protocol and RedStone:** Both `oevCollector` addresses are Gnosis Safe multisigs (`0xCf8252...` holds 3,796 HYPE; `0xAe7A5B...` holds 1,521 HYPE). Off-chain distribution ratios between RedStone and Morpho curators / HyperLend are **UNVERIFIED** on chain (RedStone docs state RedStone retains an undisclosed ecosystem share and returns the remainder to the lending protocol).
- **Executor changes required for APEX:** `ApexAtomicFlashExecutor.sol` **cannot** serve directly as `operationCallback`. Participating requires: (1) obtaining a RedStone Atom solver API key; (2) depositing ≥1–5 HYPE into `0xf2314753...` and `0x7a0ea1f7...`; (3) deploying a thin **Atom Callback Adapter** (Lane B) that receives `operationData`, calls our Morpho Path E / HyperLend Path C liquidation, unwraps `bidAmount` WHYPE → native HYPE, and invokes `executor.payBid{value: bidAmount}(bidAmount)` within `BID_PAY_GAS_LIMIT = 100,000` gas; and (4) running a sub-200 ms Go/Rust/Node WebSocket bidder.
- **Net economics for APEX:** Joining Atom unlocks the **80–90% of liquidations** unreachable by public keepers — **but competitive sealed bidding already transfers 75–90% of liquidation surplus to `oevCollector`**. On Morpho's $314k/30d gross bonus ($252k via Atom) + HyperLend's cascade volume, the **entire solver-retained pool across all 8+ competing solvers** is only **~12–20% of Atom bonus** (~$30k–$50k/month on Morpho during a major crash month like Nov; ~$1–3k/month in quiet months). Winning a 20–30% share of Atom auctions yields an estimated **~$25–$60/day** long-run average (still **lumpy**: $0 on quiet days, $1k–$5k net on a 20% crash day — far less than uncontested bonus, yet with zero reverted PGA gas waste and ~10× higher hit rate than public-only chasing).

---

## 2. Leveraged LST Carry Loops (Single Flash Loan)

All exchange-rate growth measurements below use archive `eth_call` on `rpc.hyperlend.finance` at block `52,259,930` (now), block `51,644,930` (`7.00` days prior), and block `49,629,930` (`29.94` days prior). Lending rates, caps, and IRM curves are read live on chain (`research_data/G_sec2_3_carry_and_rates.json`, `G_pendle_and_hc.json`).

### 2.1 On-Chain Measured LST Staking APRs (7-Day and 30-Day Exchange-Rate Growth)

| LST | Rate Contract & Call (Verified) | Rate Now (`B = 52,259,930`) | Rate 7.00d Ago | Rate 29.94d Ago | **Measured 7d APR** | **Measured 30d APR** | Instant Mint / Redeem |
|---|---|---:|---:|---:|---:|---:|---|
| **kHYPE** (Kinetiq) | `StakingAccountant` (`0x9209648E...`).`kHYPEToHYPE(1e18)` | `1.028762` | `1.028355` | `1.027160` | **2.06%** | **1.90%** | Mint: instant (native HYPE); Redeem: **7–8d queue** |
| **wstHYPE / stHYPE** (Valantis) | `stHYPE` (`0xfFaa4a3D...`).`balancePerShare()` | `1.037967` | `1.037573` | `1.036289` | **1.98%** | **1.97%** | Mint: instant; Redeem: **instant up to 19,996 HYPE ($1.24M)** via Overseer |
| **beHYPE** (Hyperbeat × Ether.fi) | `StakingCore` (`0xCeaD893b...`).`exchangeRatio()` | `1.025072` | `1.024675` | `1.023346` | **2.02%** | **2.06%** | Mint: instant; Redeem: $118k buffer (instant fee UNVERIFIED), else 3–7d |
| **LHYPE** (Looped HYPE) | `Accountant` (`0xcE621a3C...`).`getRate()` | `1.032419` | `1.032020` | `1.030940` | **2.02%** | **1.75%** | Mint: WHYPE deposit (check share lock); Redeem: 3–7d async |

### 2.2 WHYPE Borrow Rates, Capacity Caps, and Utilization Kinks

| Venue / Market | Collateral / eMode | Max LTV / LT (Max Lev) | Live WHYPE Borrow APR | 7d / 30d Hist Borrow APR | Utilization | Available WHYPE | Cap Headroom (Supply / Borrow) |
|---|---|---:|---:|---:|---:|---:|---|
| **HyperLend Pooled** (`0x00A89d...`) | `kHYPE` via `eMode[5]` ("kHYPE / HYPE") | **87.13% / 90.00%** (**7.77×** max LTV; 10× liq) | **0.93%** | 0.91% (7d) / 1.00% (30d) | **74.63%** | **428,476 WHYPE** (**$26.5M**) | `kHYPE` supply cap room: **458,422 kHYPE ($29.1M)**; `WHYPE` borrow cap room: **534,907 WHYPE ($33.0M)** |
| **HyperLend Pooled** | `wstHYPE` via `eMode[1]` ("HYPE correlated") | **82.70% / 90.00%** (**5.78×** max LTV; 10× liq) | **0.93%** | 0.91% / 1.00% | **74.63%** | **428,476 WHYPE** (**$26.5M**) | `wstHYPE` supply cap room: **308,040 wstHYPE ($19.8M)** |
| **Morpho Blue** (`kHYPE/WHYPE@0.86`) | `kHYPE` isolated | **86.00% / 86.00%** (**7.14×** — zero LTV/LT buffer!) | **0.80%** (`rTarget=0.81%`) | — | **87.10%** | **8,271 WHYPE** (**$511k**) | No explicit cap, but **> ~1,800 WHYPE ($111k)** borrow breaches 90% AdaptiveIRM target! |
| **Morpho Blue** (`beHYPE/WHYPE@0.86` / `wstHYPE/WHYPE@0.86`) | `beHYPE` / `wstHYPE` | **86.00% / 86.00%** | **0.40%** | — | 89% / 78% | ~$23k / ~$30k | Tiny ($20k–$30k); unusable at scale |

**Critical IRM Kink & Liquidation Trigger Analysis:**
- Because HyperLend `kHYPE`/`wstHYPE` eMode and Morpho `kHYPE/WHYPE@0.86` both use **fundamental exchange-rate oracles** (`kHYPE_FUNDAMENTAL` rose monotonically over 30 days with zero down ticks), **HYPE/USD spot drops and kHYPE DEX depegs cannot trigger liquidation.** The liquidation trigger is purely **WHYPE borrow-rate spikes causing debt to outgrow collateral faster than the LTV→LT buffer** (e.g., Track F's `$1.83M` whale on Morpho `kHYPE/WHYPE@0.86` sits at `HF = 1.0004`, vulnerable solely to an AdaptiveIRM spike).
- **HyperLend WHYPE IRM (`0xD01E9AA0ba6a4a06E756BC8C79579E6cef070822`, verified via `getInterestRateDataBps`):**
  - `optimalUsageRatio = 80.00%`, `baseRate = 0.00%`, `slope1 = 1.00%`, **`slope2 = 30.00%`**.
  - At current `74.63%` utilization, only **`90,685 WHYPE` (~$5.6M)** of additional WHYPE borrowing (or WHYPE withdrawals) hits the `80.00%` kink (`1.00%` APR). Above `80%`, every `+1%` utilization adds **`+1.50%` borrow APR**:
    - **`80.7%` util** → `2.05%` borrow APR (**carry turns negative!**)
    - **`85.0%` util** → `8.50%` borrow APR (**-6.6% spread** → at 7.77×, HF drops from `1.033` to `< 1.0` in **~8.5 weeks** if unmanaged!)
    - **`95.0%` util** → `23.50%` borrow APR (at 7.77×, liquidatable in **~2.5 weeks**!)
    - **`100%` util** → `31.00%` borrow APR.
  - Practical non-market-moving capacity on HyperLend before tripping the `80%` kink is **~$3M–$5M of borrowed WHYPE** (i.e., **~$750k–$1.25M equity at 5×**).

### 2.3 Net HYPE-Denominated APR by Leverage (Flash-Looped in 1 Tx)

Formula: `Net_APR = L × r_LST − (L − 1) × r_borrow`. Entry uses a single 0 bp Morpho WHYPE flash loan → buy `kHYPE` on DEX (Ramses 0.1 bp / Nest 1 bp) or mint `wstHYPE` → supply to HyperLend/Morpho → borrow WHYPE → repay flash loan.

| Leverage `L` | Implied LTV | Buffer to LT (HyperLend 90% / Morpho 86%) | **HyperLend `kHYPE` eMode[5]** (`1.90%` 30d / `2.06%` 7d vs `0.93%`) | **HyperLend `wstHYPE` eMode[1]** (`1.97%` 30d vs `0.93%`) | **Morpho `kHYPE/WHYPE@0.86`** (`1.90%` 30d / `2.06%` 7d vs `0.80%`) |
|---:|---:|---|---:|---:|---:|
| **1×** (spot LST) | 0.0% | ∞ | 1.90% / 2.06% | 1.97% | 1.90% / 2.06% |
| **2×** | 50.0% | 40.0 pp / 36.0 pp | **2.87%** / **3.19%** | **3.01%** | **3.00%** / **3.32%** |
| **3×** | 66.7% | 23.3 pp / 19.3 pp | **3.84%** / **4.32%** | **4.05%** | **4.10%** / **4.58%** |
| **5×** | 80.0% | 10.0 pp / 6.0 pp | **5.78%** / **6.58%** | **6.13%** | **6.30%** / **7.10%** |
| **Max LTV** | `87.13%` (HL kHYPE, **7.77×**) / `82.70%` (HL wstHYPE, **5.78×**) / `86.0%` (Morpho, **7.14×**) | 2.87 pp / 7.30 pp / **0.00 pp** | **8.47%** / **9.71%** (7.77×) | **6.94%** (5.78×) | **8.66%** / **9.80%** *(unsafe: HF = 1.000)* |

### 2.4 Entry Edge, Unwind Cost, and USD-Neutral Hedge with HyperCore HYPE Perp Short

- **DEX Entry Discount vs Instant Unwind Cost:**
  - Because `kHYPE` trades at **-8.6 bp discount to NAV** on Ramses 0.1 bp (`1.02789` vs `1.02876` NAV) and Nest 1 bp (`$4.27M` TVL), entering a `kHYPE` loop by **buying `kHYPE` on DEX instead of minting** earns **`+8 bp × L`** upfront (`+40 bp` on equity at 5×!).
  - Conversely, **instant atomic unwind** (0 bp Morpho WHYPE flash → repay HyperLend → withdraw `kHYPE` → sell `kHYPE` on Nest/Ramses → repay flash) pays **`~9.5–11 bp` per notional dollar** (`47–55 bp` on equity at 5×; `74–85 bp` at 7.77× ≈ **30–35 days of carry**). Unwinding via Kinetiq's 7-day queue avoids the DEX discount but requires separate unencumbered WHYPE to repay first.
  - **`wstHYPE` advantage:** Valantis STEX/Overseer (`0–1 bp` fee, `$1.24M` instant redemption float) reduces round-trip entry + instant unwind cost to **~1–2 bp notional** (~5–10 bp on equity at 5×), making `HyperLend wstHYPE eMode[1]` (`6.13%` at 5×, `6.94%` at 5.78×) cleaner to exit quickly during a WHYPE rate spike.
- **USD-Neutral Hedged Carry (Loop + HyperCore HYPE-PERP Short):**
  - Measured from `POST https://api.hyperliquid.xyz/info` (`G_pendle_and_hc.json`, `HYPE` mid `$61.795`, OI `$1.15B`): live HYPE perp funding = **`+0.00125%/h` (`+10.95%/yr` APR)**; 500-hour rolling average = **`+13.76%/yr` APR** (range `-40.6%` to `+190.5%`).
  - **Delta math:** A `5×` `kHYPE/WHYPE` loop on `$E` equity holds `$5E` of `kHYPE` and `$4E` of `WHYPE` debt → **net HYPE exposure is strictly `+$1E` (1× equity)**! So hedging to USD-neutral requires shorting only **`$1E` notional of HYPE-PERP** on HyperCore (NOT `$5E`!).
  - **Blended USD-Neutral Yield on `$100k` Total Capital:**
    - **Conservative (`1×` perp margin: `$50k` EVM 5× loop + `$50k` HyperCore USDC short `$50k` HYPE-PERP):** `0.5 × (5.78% + 10.95%)` = **`8.37%/yr`** at live funding (`$22.9/day`) or **`10.17%/yr`** at 30d avg funding (`$27.9/day`).
    - **Standard (`2×` perp margin: `$66.7k` EVM 5× loop + `$33.3k` HyperCore USDC short `$66.7k` HYPE-PERP):** `0.667 × (5.78% + 10.95%)` = **`11.15%/yr`** live (`$30.6/day`) to **`13.56%/yr`** at 30d avg (`$37.1/day`) — adding **`+2.6% to +3.1%/yr` net alpha** over Track D's plain HYPE Spot + Short Perp carry (`~8.5%–11.2%/yr`), at the cost of EVM smart-contract risk, WHYPE utilization-spike monitoring, and active HyperCore margin management on HYPE rallies.

---

## 3. Cross-Venue Rate Arbitrage and Flash-Loan Refinancing

### 3.1 Measured Same-Asset Borrow & Supply Rate Matrix (Block `52,259,930`)

| Asset | HyperLend Pooled (Supply / Borrow / Avail) | Morpho Blue Main Markets (Supply / Borrow / Avail) | HypurrFi Pooled (Supply / Borrow) | Max Measured Borrow Differential |
|---|---|---|---|---|
| **WHYPE** | `0.56%` / **`0.93%`** (`$26.5M`) | `kHYPE/WHYPE@0.86`: `0.69%` / **`0.80%`** (`$511k`); `lstHYPE/WHYPE@0.915`: `3.05%` / `3.41%` (`$94k`) | `0.89%` / `1.57%` *(frozen, $1.75M debt)* | **13 bp** (HL vs Morpho kHYPE); **64 bp** (HypurrFi vs HL) |
| **USDC** | `3.88%` / **`4.80%`** (`$4.83M`) | `WHYPE`/`kHYPE`@0.77 & 0.625: `4.42%–4.45%` / **`5.25%`** (`$3.86M`); `UBTC`/`WHYPE`@0.625: `2.16%` / **`3.04%–3.05%`** (`$386k`); `limUSD@0.86`: `6.67%` / `7.48%` | `0.23%` / `1.20%` *(frozen)* | **45 bp** (HL cheaper than main Morpho); **176 bp** (Morpho @0.625 cheaper than HL, `$183k` cap) |
| **USDT0** | `5.66%` / **`8.32%`** (`$859k`) | `WHYPE@0.625`: `5.55%` / **`6.69%`** (`$831k`); `kHYPE@0.625`: `5.18%` / **`6.43%`** (`$583k`); `kHYPE@0.77`: `4.93%` / **`6.26%`** (`$92k`); `UBTC@0.77`: `5.26%` / **`6.56%`** (`$172k`) | `1.21%` / `4.75%` *(frozen)* | **163–206 bp** (Morpho cheaper than HyperLend!); **352 bp** (`HyperLend USDC 4.80%` vs `HyperLend USDT0 8.32%`!) |
| **UBTC** | `1.04%` / **`2.73%`** (`$3.3M`) | Collateral only (no UBTC loan markets >$10k) | `1.16%` / `2.69%` *(frozen)* | 4 bp (negligible) |
| **UETH** | `2.50%` / **`3.96%`** (`$1.2M`) | `cmETH/UETH@0.915`: `4.5%` borrow (`$24k` market) | `0.11%` / `0.85%` *(frozen)* | N/A (frozen / tiny) |

### 3.2 Verdict: Pure Rate Arb vs Atomic Flash Refinancing

1. **Pure Supply-A / Borrow-B Rate Arbitrage:** **Not viable at scale.** Across every deep same-asset market, the best supply APR is *below* the cheapest borrow APR (`WHYPE`: `0.69% < 0.80%`; `USDC`: `4.45% < 4.80%`; `USDT0`: `5.66% < 6.26%`). The only positive same-asset supply-minus-borrow pockets are tiny or illiquid (`Morpho lstHYPE/WHYPE` supply `3.05%` vs `HyperLend WHYPE` borrow `0.93%`, `+212 bp` gross, but adding just `$100k` collapses `lstHYPE/WHYPE` utilization from 89.6% and crushes its AdaptiveIRM; `Morpho limUSD/USDC` supply `6.67%` vs `HyperLend USDC` borrow `4.80%`, `+187 bp`, but requires overcollateralized volatile collateral on HyperLend and exposes supplier to `limUSD` bad-debt/zero-DEX-exit risk).
2. **Flash-Loan Position Refinancing (`0 bp Morpho flash → repay A → withdraw → deposit B → borrow B → repay flash`):**
   - **Execution cost:** Effectively **`$0.01`** (0 bp Morpho flash loan + ~600k gas at ~0.14 gwei).
   - **For APEX's own carry positions:** **Worth keeping as an internal operational tool** (e.g., migrating a WHYPE loop out of HyperLend into Morpho or closing atomically if HyperLend WHYPE util crosses 80%, or refinancing USDT0 → USDC debt to save **352 bp/yr**).
   - **As a third-party refinancing service:** **Skip.** Total mispriced active debt across all HyperEVM users is small: `$2.66M` USDT0 on HyperLend (~`$48k–$93k/yr` total user savings across the entire pool) plus `$1.75M` WHYPE on frozen HypurrFi Pooled (`64 bp` = `$11k/yr` total user savings). Even capturing 20% market share at a 15% performance fee equals **< $3k/yr ($8/day)** — far below the smart-contract audit, UI, and third-party `approveDelegation`/`setAuthorization` liability cost.

---

## 4. ERC-4626 and Vault Share Mispricing

Every vault below was queried live on chain (`eth_call` via Multicall3) for ERC-4626 getters (`asset`, `totalAssets`, `totalSupply`, `convertToAssets`), BoringVault `Teller` lock settings, RedStone fundamental NAV feeds, and cross-checked against **all 798 active HyperEVM swap pools** (`C_census/out/C_pools.json` + `F_pools.json`; raw outputs in `research_data/G_sec4_5_vaults_felix.json`, `G_sec4_5_6_7_complete.json`, `G_sec4_7_final.json`, `G_sec4_mm_hb_detail.json`).

### 4.1 Vault vs DEX Mispricing Matrix (Live On-Chain Snapshot)

| Vault / Token | Address (Verified) | ERC-4626? | Verified TVL / Supply | Live Protocol / Oracle NAV | Instant Mint / Instant Redeem? | Deepest DEX Pool & TVL | DEX Price vs NAV (bp) | Atomic Arb Edge Net of Fees |
|---|---|:-:|---:|---|---|---|---|---|
| **MetaMorpho Vaults (7):** `feUSDC`, `feUSDC2`, `feUSDT0`, `feHYPE`, `gtUSDCc`, `mcHYPE`, `feUSDe` | `0x8A86...`, `0x808F...`, `0xFc51...`, `0x2900...`, `0x08C0...`, `0xd19e...`, `0x835F...` | **Yes** (all 7) | **~$9.2M** combined (`feUSDC` $2.49M, `feUSDC2` $2.34M, `feUSDT0` $1.69M, `gtUSDCc` $1.23M, etc.) | `1.0275` – `1.1141` underlying/share | **Yes** (instant ERC-4626 mint & redeem up to idle liquidity) | **0 DEX pools** across all 798 active pools | N/A | **None** (no secondary DEX market) |
| **HypurrFi EVK Vaults** (e.g., `eUSDC-3`) | `0xC200AaB6...` | **Yes** | `$167k` (`eUSDC-3`) | `1.062135` USDC/share | **Yes** (up to vault cash) | **0 DEX pools** | N/A | **None** |
| **LHYPE** (Looped HYPE BoringVault) | `0x5748ae79...` (Teller `0xFd83C1ca...`, Acc `0xcE621a3C...`) | No (BoringVault) | `68,607 LHYPE` (~$4.37M) | **`1.032419`** WHYPE/LHYPE | **Mint: YES** (`shareLockPeriod = 0`, `isPaused = false`!); **Redeem: NO** (3–7d BoringQueue, `docs.loopingcollective.org`) | HyperSwap 1 bp (`$47k`), KittenSwap 2 bp (`$59k`), PrjX 1 bp (`$11k`), Hybra 2 bp (`$11k`) | **`-8.24 bp`** (Hybra) to **`-17.79 bp`** (KittenSwap); `-9.24 bp` on HyperSwap | **-10.2 to -19.8 bp** (Mint→Sell negative; Buy→Redeem non-atomic 3–7d) |
| **hbHYPE** (Hyperbeat Ultra HYPE) | `0x96C6cBB6...` | **Yes** | `19,848 WHYPE` (~$1.22M) | **`1.032214`** WHYPE/hbHYPE (matches RedStone `1.032214`) | Mint: instant; **Instant Redeem: `50 bp` (`0.5%`) fee** (classic queue 2–3 business days @ 0%, `docs.hyperbeat.org`) | `0x2094a000...` (~$3.0k), `0x696ca993...` 5 bp (~$1.5k), `0x9cd55f02...` 1.5 bp (~$0.7k) | **`-5.6 bp` to `-13.3 bp`** (`1.03084`–`1.03164`) | **-37 to -44 bp** vs instant redeem; tiny `$0.7k–$3k` pools |
| **hbUSDT** (Hyperbeat USDT) | `0x5e105266...` | No (Midas / vault) | `1.77M hbUSDT` (~$2.01M) | **`1.137292`** USDT0/hbUSDT (RedStone `hbUSDT_FUNDAMENTAL`) | Mint: instant; **Instant Redeem: `50 bp` fee** (2–3d classic @ 0%, `docs.hyperbeat.org`) | `0x4f24ab1d...` 30 bp (`$31.7k`, only `278 hbUSDT` left!), `0x0f5ae634...` 1 bp (`$4.3k`, only **`46 hbUSDT` = $52**!) | **`-53.4 bp`** (30 bp pool) / **`-55.1 bp`** (1 bp pool) | **+4.1 bp** gross on **only $52** of `hbUSDT` inventory = **<$0.02**! Pinned right at the `-50 bp` instant-redeem floor |
| **hbBTC** (Hyperbeat Ultra uBTC) | `0xc061d389...` | **Yes** | `7.75 UBTC` (~$471k) | **`1.029429`** UBTC/hbBTC | Same Hyperbeat 50 bp instant / 2–3d classic | **0 active DEX pools** | N/A | **None** |
| **vkHYPE** | `0x9ba2edc4...` | No | `409,246 vkHYPE` (~$25.9M) | `~1.00866` kHYPE/vkHYPE (via Pendle SY `1.03767 / 1.02876`) | Delayed withdraw (exact instant fee **UNVERIFIED**) | `0x975842...` 3 bp (~$46k), `0xf9959a...` 1 bp (~$37k) | **`-2.2 bp` to `-4.8 bp`** (`1.00818`–`1.00844`) | **Negative** (inside swap fees + no 0-fee instant redeem) |
| **kmHYPE** (Kinetiq Markets) | `0x360c140e...` | No | `477,529 kmHYPE` (~$29.6M) | **UNVERIFIED** (private ABI) | **UNVERIFIED** | ProjectX 100 bp (`$415k`, `0.9641 kHYPE`), HyperSwap 5 bp (`$22k`, `0.9553`) | `-359 bp` vs 1:1 kHYPE (NAV unverified) | **Not actionable** (100 bp fee & unverified mint/redeem) |

### 4.2 Verdict on Vault Share Mispricing
- **Not a standalone profit engine today ($0/day steady state).** Every true zero-fee instant-mint/redeem ERC-4626 vault (`MetaMorpho`, `HypurrFi EVK`) has **zero secondary DEX pools**. Every vault token with DEX pools (`LHYPE`, `hbHYPE`, `hbUSDT`, `vkHYPE`) either has a 3–7 day redemption queue or a **50 bp instant-redeem fee** — and on `hbUSDT`, arbitrageurs already pin the DEX discount to `-53 to -55 bp`, leaving `< $0.02` of inventory on the 1 bp pool.
- **One narrow opportunistic trigger:** `LHYPE` (`Teller.shareLockPeriod() = 0`, instant WHYPE mint confirmed on chain) becomes atomically mint-and-sellable via a 0 bp Morpho WHYPE flash loan whenever whale buys push `LHYPE/WHYPE` > `+1.5 bp` above `Accountant.getRate()` (`1.032419`). Worth monitoring passively only if building an LST mint/redeem adapter anyway; negligible standalone EV (< `$5/day`).

---

## 5. Felix Stability Pool and CDP Mechanics

All four Felix CDP (`feUSD`, Liquity v2 fork, docs: `https://usefelix.gitbook.io`) branches were read live on chain (`TroveManager`, `StabilityPool`, `ActivePool`, `feUSD.balanceOf(sp)`), and all `Liquidation` events across all four `TroveManager` contracts were indexed over the past **29 days** (blocks `49,759,930 → 52,259,930`, covering the full Nov −43% HYPE drawdown; raw data: `research_data/G_sec4_5_vaults_felix.json`, `G_sec4_5_6_7_complete.json`).

### 5.1 Stability Pool Yield vs Risk: "Liquidation Yield Without Racing"?

In Felix / Liquity v2, **75%** of ongoing borrower interest streams to Stability Pool (SP) `feUSD` depositors (remaining 25% funds DEX LP incentives), and when Troves are liquidated (`ICR < MCR`), the SP burns `feUSD` at `$1.00` to absorb collateral at a **exact 5.00% discount** (verified across all 7 real liquidations: `spGainUsd / debtOffset = 5.000%` on every event!).

| Branch | Active Debt (`feUSD`) | SP Deposits (`feUSD`, `balanceOf`) | SP Backing % | Avg Borrower APR (`aggWeightedDebtSum / aggRecordedDebt`) | **SP Interest APR (75% split)** | 29d Realized Debt Offset (`n` liqs) | 29d Realized 5% SP Gain | **Annualized 29d Liq Gain APR** | **Combined Realized APR (Crash Month)** | 29d `SP.P` Drop (% of `feUSD` converted to spot coll!) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **WHYPE** (`0x576c...`) | `$6.86M` | `$4.48M` | 65.4% | `3.34%` | **3.84%** | `$118.4k` (3) | `$5,918` | **+1.66%** | **5.50%** | `-2.5%` (`0.290 → 0.283`) |
| **feUBTC** (`0xabF0...`) | `$0.36M` | `$1.43M` | 402.5% | `11.33%` | **2.11%** | `$3.7k` (2) | `$183` | **+0.16%** | **2.27%** | `-0.2%` (`0.789 → 0.788`) |
| **kHYPE** (`0x56a3...`) | `$0.50M` | **`$296k`** | 59.0% | `9.88%` | **12.56%** | `$305.8k` (1) | `$15,289` | **+65.0%** *(1 whale)* | **~77.6%** *(outlier)* | **`-35.2%`** (`0.518 → 0.336`!) |
| **wstHYPE** (`0xADfB...`) | `$0.016M` | `$22.5k` | 139.0% | `3.85%` | **2.08%** | `$20.9k` (1) | `$1,047` | **+58.5%** *(tiny cap)* | ~60.6% *(tiny)* | `-39.4%` (`0.416 → 0.252`) |
| **Total / Weighted** | **`$7.73M`** | **`$6.23M`** | **80.6%** | `4.14%` | **3.86%** | **`$448.7k` (7)** | **`$22,437`** | **+4.53%** | **8.39%** | — |

**Honest Assessment — Is Felix SP "Liquidation Yield Without Racing"?**
- **Yes mechanically, WITH two major caveats:**
  1. **Unhedged crash inventory risk (`SP.P` conversion):** You do **not** receive 5% cash profit — your `$1.00` `feUSD` is converted into `$1.05` of **falling spot HYPE/kHYPE** right in the middle of a crash (e.g. `35.2%` of the `kHYPE` SP converted in a single Nov 14 liquidation!). Unless an automated keeper immediately calls `claimAndSell` (or shorts HYPE-PERP on HyperCore on the `Liquidation` event) before HYPE drops another 5%, mark-to-market loss wipes out the 5% discount.
  2. **Tiny capacity on the high-yield branch & modest steady yield on the deep branch:** The **`kHYPE` SP** currently yields an attractive **`12.56%/yr` pure interest APR** (plus lumpy 5% liquidation gains), **but capacity is tiny** — the entire pool is only `$296k`, so depositing `$100k` dilutes the interest APR immediately from `12.56%` down to `9.4%` (and borrowers can adjust rates downward at any time). The only multi-million-dollar branch (**`WHYPE` SP, `$4.48M`**) yields only **`3.84%` interest + `1.66%` crash-month liq gain = `5.50%/yr`** — worse than Track D's `8–11%/yr` delta-neutral carry (and exposed to `feUSD` peg risk: `feUSD` trades on thin `$5k–$19k` DEX pools!).
  - **Best tactical use:** Parking `$25k–$50k` of `feUSD` in the **`kHYPE` SP** paired with an **auto-claim-and-sell bot** (that sells seized `kHYPE → WHYPE → USDC/feUSD` within 1–2 blocks of any `Liquidation` log) captures **`~10–11%/yr` base interest + ~5% liquidation bonus** without gas wars — **capacity-capped around `$50k` (`~$15–$20/day`)**.

### 5.2 Felix Liquidation Caller Compensation (Zero-Capital Keeper): Measured 29-Day Reality

In Felix's Liquity v2 deployment, `boldGasCompensation = 0` on all 7 observed liquidations, and the caller receives **`0.50%` of the liquidated Trove's collateral** (`~0.67%` of liquidated debt at `MCR = 135%`) with **zero capital and zero flash loan** required (`TroveManager.liquidate(troveId)`).

| Date / Block | Branch | Debt Offset | Caller Comp (`0.5%` coll) | Winner EOA (`txIdx`) | Priority Fee | Actual Gas Cost (HYPE @ $60) | Net Keeper Profit |
|---|---|---:|---:|---|---:|---:|---:|
| blk `50,898,723` | WHYPE | `$3,668` | `$24.73` | `0x9cae352d...` (idx 0) | 75.4 gwei | `$3.04` | `$21.69` |
| blk `51,273,226` (Nov 14) | **kHYPE** | **`$305,784`** | **`$2,058.64`** | `0xd81217f8...` (idx 0) | **3,461.6 gwei** | **`$154.58`** | **`$1,904.06`** |
| blk `51,274,476` (Nov 14) | **WHYPE** | **`$112,469`** | **`$757.03`** | `0xd9fffdf0...` *(Atom solver!)* (idx 0) | **4,321.9 gwei** | **`$180.26`** | **`$576.77`** |
| blk `51,274,511` | WHYPE | `$2,220` | `$14.96` | `0x3e8a805d...` (idx 6) | 279.1 gwei | `$9.15` | `$5.81` |
| blk `51,781,283` | feUBTC | `$2,394` | `$14.92` | `0x6c3881ff...` (idx 0) | 215.5 gwei | `~$7.21` | `~$7.71` |
| blk `51,824,597` | feUBTC | `$1,273` | `$7.95` | `0xac8f3481...` (idx 7) | 153.6 gwei | `~$4.80` | `~$3.15` |
| blk `51,824,958` | wstHYPE | `$20,931` | `$140.97` | `0x59bd0316...` (idx 8) | 30.6 gwei | `$1.37` | `$139.60` |
| **29-Day Total (7 liqs)** | **All 4** | **`$448,739`** | **`$3,019.20`** (`$104/d`) | **7 distinct winners** | 31–4,322 gwei | **`~$360.41`** (11.9%) | **`~$2,658.79`** (`$91.7/d` total market) |

- **Verdict on Felix Zero-Capital Keeper:** **Trivial to add alongside our Morpho/HyperLend watcher, but small ($15–$30/day mean EV for APEX).** Notice two crucial facts: (1) it is **already contested** by priority-gas auction bots (including RedStone Atom solver `0xd9fffdf0...` bidding `4,322 gwei` to take idx 0!); (2) 93% of the entire crash month's keeper revenue (`$2,816` of `$3,019`) came from **just 2 troves on Nov 14** — on quiet months, Felix keeper revenue is near `$0`. Still, because it requires **zero capital**, **zero executor changes** (direct EOA call to `TroveManager.liquidate(troveId)`), and minimal code (~50 lines reusing our HYPE price watcher), it is an easy free add-on to the liquidation daemon.

---

## 6. Pendle and PT/YT Markets on HyperEVM

Pendle RouterV4 (`0x888888888889758F76e7103c6CbF23ABbF58F946`, verified `eth_getCode = 287 B` Diamond proxy; docs: `https://docs.pendle.finance`) has 50 historical markets on Chain 999 (`https://api-v2.pendle.finance/core/v1/999/markets?limit=100`, `research_data/G_pendle_and_hc.json`). **Only 4 markets are currently active** (`$2.99M` combined liquidity, `$1,646` total 24h volume); 46 have matured (including `PT-limUSD-26NOV2026`, which expired today `2026-11-26 00:00 UTC` with `$527k` liquidity remaining). All active markets were verified on chain via `readState(router)`, `isExpired()`, `SY.exchangeRate()`, and `PT.totalSupply()` (`research_data/G_sec4_5_6_7_complete.json`).

### 6.1 Active Pendle Markets (Verified On Chain)

| Market (Expiry) | Market / PT Address | Days Left | API Liquidity | 24h Volume | **On-Chain Implied Fixed APY** | Underlying APY (API) | Spread (Fixed − Und.) | SY Exchange Rate | PT Supply |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **PT-kHYPE** (`2027-03-25`) | `0x697dd29e...` / `0x9ccac956...` | 118.9 d | **`$2.03M`** | `$19` | **1.86%** | 2.08% | **−22 bp** *(PT expensive)* | `1.02876` | `22,404.5` |
| **PT-stHYPE** (`2027-01-28`) | `0x350f5889...` / `0xdb2921f8...` | 62.9 d | **`$748k`** | `$407` | **2.10%** | 2.00% | **+10 bp** | `1.03797` | `4,495.9` |
| **PT-vkHYPE** (`2027-03-25`) | `0xa9ca6d00...` / `0x6d2809f9...` | 118.9 d | `$149k` | `$1,220` | **2.16%** | 2.30% | **−14 bp** | `1.03767` | `1,746.4` |
| **PT-haHYPE** (`2027-01-28`) | `0x5fae3ef8...` / `0x5f9b523a...` | 62.9 d | `$65k` | `$0` | **3.94%** | 2.86% | **+108 bp** *(illiquid)* | `1.05026` | `624.8` |

### 6.2 Verdict on Pendle Flash-Loan Arbitrage, Fixed-Yield Looping & Maturity Plays

1. **Atomic PT ↔ Secondary DEX Arbitrage:** **Zero opportunity (`$0/day`).** Cross-checking all 50 Pendle `PT` and `YT` token addresses against **all 798 active HyperEVM swap pools** (`C_pools.json`) found **`0` secondary DEX pools** trading any PT or YT token. Without a second AMM venue, there is no atomic flash-loan arb against Pendle's AMM.
2. **Implied Fixed Yields & Leveraged PT Looping:** **Strictly inferior to plain LST carry (Section 2).** The only multi-million-dollar market (`PT-kHYPE-25MAR2027`, `$2.03M`) pays **`1.86%` fixed**, which is **22 bp BELOW** `kHYPE`'s underlying staking yield (`1.90%–2.08%`). Moreover, the active `PT-kHYPE-25MAR2027` (`0x9ccac956...`) is **not** listed on HyperLend or Morpho (all listed `PT-kHYPE` reserves — `13NOV2025` and `19MAR2026` — are expired!). The sole positive-spread active pool (`PT-haHYPE` at `3.94%`, +108 bp) has only `$65k` TVL and `$0` volume.
3. **Maturity Redemption Plays:** Matured PTs (`PT-limUSD-26NOV2026` `$527k`, `PT-beHYPE-19MAR2026` `$51k`, etc.) redeem 1:1 for underlying SY at parity via `PendleRouter.redeemPyToToken(...)`, but with zero secondary DEX pools discounting matured PTs below par, there is no atomic buy-and-redeem arb. **Skip Pendle on HyperEVM until new high-yield PT markets (e.g., `PT-USDe` / `PT-feUSD` / new `PT-kHYPE` with >8% fixed APY) launch and get HyperLend/Morpho collateral listings.**

---

## 7. Other On-Chain Opportunities & Diagnostics (With Evidence)

### 7.1 Stale Pull Oracles: Permissionless `0 wei` Pyth Push Proven on HypurrFi Pooled

Track B flagged that HypurrFi Pooled (`0xceCcE0EB9DD2Ef7996e01e25DD70e461F918A14b`, Aave v3 fork, Oracle `0x9BE2ac1ff80950DCeb816842834930887249d9A8`) uses Pyth-backed Chainlink ports (`PythAggregatorV3`) that were days stale. Direct on-chain verification (`research_data/G_sec4_5_6_7_complete.json`, `G_sec4_7_final.json`) proves:

- **Live staleness verified on chain:** `WHYPE` (`0x1d0E4EA6...`) = **`$65.26`** (`56.0 h` stale vs `$61.58` live = **+6.0% overpriced**); `USOL` (`0xD79b9976...`) = **`$104.33`** (**`971.3 h` = 40.5 days stale** vs `$71.24` live = **+46.5% overpriced**); `UETH` (`0x44Bbb85E...`) = `$1,738.57` (56 h stale); `UBTC` (`0xfD5c5633...`) = `$61,351` (56 h stale).
- **Pyth Core Contract (`0xe9d69CdD6Fe41e7B621B4A688C5D1a68cB5c8ADc`, impl `0x212797bf...`, Wormhole `0x6b81963B...`):**
  - `singleUpdateFeeInWei() = 0` (**completely free — `0 wei` update fee!**), `validTimePeriodSeconds() = 60`.
  - **Archive replay proof (`pythReplayProof`):** Replaying real update tx `0xb6a79cfd...` (from `0x6d1666c0...`) at block `52,240,706` (`b − 1`) with `from = 0x0000...bEEF` and `value = 0` returned `0x` (**`permissionless: true`**).
- **Why immediate EV is tiny (`~$5–$15/day`) despite being permissionless:** HypurrFi Pooled is **frozen and winding down** (`$2.05M` total borrows, 85% WHYPE; protocol skims **50%** of liquidation bonus leaving only 4%–6% net). Scanning all 62 active accounts from the last 500k blocks found only 9 accounts with > `$100` debt (lowest HF = `1.00017` on `$1,106` debt), matching Track C's 7-day measurement of only `$238` total HypurrFi bonus across 49 liquidations even during the Nov 21 crash.
- **Forward value:** Keep the permissionless Pyth-push pattern in mind for **any new Pyth-backed Morpho/Euler market** (for example, Morpho `limUSD/USDC@0.86` with `$2.73M` borrows already reads `PythAggregatorV3` `0x2bbcda55...` on the same free Pyth contract — currently blocked solely because `limUSD` has no DEX exit pool).

### 7.2 HyperCore ↔ HyperEVM Linked Assets & Unit Bridge (`UBTC`/`UETH`/`USOL`)

- `B_hypercore_meta.json` (`spotMeta`) confirms **195 of 521** HyperCore spot tokens are EVM-linked via system addresses `0x2000...{tokenIndex}` (`USDC` idx 0, `PURR` idx 1, `STHYPE`/`wstHYPE` idx 119, `HPL` idx 120, `KHYPE` idx 121, `KNTQ` idx 124, plus `UBTC`, `UETH`, `USOL`, `USDT0`, `USDe`, `USDHL`).
- **Live Core vs EVM DEX snapshot (`G_sec4_7_final.json`):** `WHYPE` (ProjectX 5 bp) vs HyperCore `HYPE` mid = **`+2.2 bp`** (`$61.60` vs `$61.58`); `UBTC` (ProjectX 30 bp) vs HyperCore `BTC` = **`−37.5 bp`** (`$60,665` vs `$60,894`); `UETH` (ProjectX 30 bp) vs HyperCore `ETH` = **`−31.2 bp`** (`$1,696.25` vs `$1,701.55`).
- **No atomic flash-loan bridge arb is possible:** HyperCore ↔ HyperEVM transfers via `CoreWriter` (`0x3333...`) are explicitly delayed on chain by a few seconds (Hyperliquid docs: `https://hyperliquid.gitbook.io/hyperliquid-docs`), and Unit external L1 bridge mint/redeem (`uBTC`/`uETH`/`uSOL`) requires `1–10+ min` source-chain finality plus ~$1 bridge fees. The `−31 to −38 bp` `UBTC`/`UETH` gap sits directly inside the 30 bp HyperEVM pool fee band.

### 7.3 Points & Airdrop Farming via Flash-Loan Loops

- HyperLend (`$HPL` live, `0xbd6dab50...`) and Kinetiq (`$KNTQ` live, `0x0000...c2d6`) already have liquid tokens; Felix, Hyperbeat, and secondary seasons continue point incentives (`https://usefelix.gitbook.io`, `https://docs.hyperbeat.org`).
- **Discipline rule:** Because a `5×` `kHYPE` or `wstHYPE` loop on HyperLend already yields **`+5.8% to +6.6%/yr`** pure organic HYPE carry (or **`11.2%–13.6%/yr`** USD-neutral hedged with HL HYPE-PERP short), treat any protocol points as **free bonus upside** on positive-carry positions — never enter negative-carry loops solely for unpriced points.

### 7.4 Uncontested Non-Standard DEX Venues & Emerging Lending (HypurrFi EVK)

- **Non-callback DEX adapters (highest incremental atomic-arb gap from Track C):** In Track C's 24h census, **WOOFi PMM (`0x5520385b...`, `$436/d` gross)** and the **bin AMM (`0x76abc66e...`, `$334/d` gross)** accounted for the uncontested `$100–$300` wins taken at 1–4 gwei (vs 760–4,429 gwei on plain UniV3 pools). Supporting them requires new `STEP_ROUTER_CALL` / adapter integration (Lane B review + owner approval), and the entire ecosystem's uncontested pie is still modest (`~$200–$500/day` total across competitors).
- **HypurrFi Euler V2 EVK (`0xcF555258...`, 60 vaults):** Reverse-Dutch-auction liquidations up to `15%` max discount (`0 bp` native flash loans), **but** total borrows are currently only **`~$0.18M`** (`eUSDC-3` `$167k` total assets). Defer EVC liquidation adapter work until total EVK borrows cross `$5M+`.

### 7.5 ERC-4626 Donation / Inflation-Attack Safety Check (Read-Only Diagnostic)

- Audited (read-only) all 7 MetaMorpho vaults (`feUSDC`, `feUSDC2`, `feUSDT0`, `gtUSDCc`, `feHYPE`, `mcHYPE`, `feUSDe`), Hyperbeat ERC-4626 vaults (`hbHYPE`, `hbBTC`), and HypurrFi EVK `eUSDC-3` (`G_sec4_mm_hb_detail.json`, `G_sec4_7_final.json`).
- All 6-decimal MetaMorpho vaults enforce `DECIMALS_OFFSET = 12` (18-dec shares vs 6-dec underlying; `convertToShares(1) ≈ 9.0–9.5×10^11`), and all checked 18-dec / 8-dec vaults hold active deep supply (`7.52 hbBTC`, `19,229 hbHYPE`, `157k eUSDC-3`, `11k–247k` MetaMorpho) with virtual-share protection. **No live inflation vulnerability found** (report only).

---

## 8. Ranked Opportunity Table (All Round-2 Flash-Loan & On-Chain Mechanics)

*Status tags: **Measured** = directly observed from live/archive on-chain state or historical logs; **Estimated** = projected APEX capture/run-rate derived from measured market totals.*

| Rank | Strategy / Route | Expected $/day or APR | Capacity | Capital Required | Atomic? | Executor Changes Needed | Key Risks | Verdict |
|---:|---|---|---|---|---|---|---|---|
| **1** | **USD-Neutral Hedged LST Loop** (`5× HyperLend kHYPE/wstHYPE` + `1× HL HYPE-PERP Short`) | **11.2%–13.6% APR** (`$31–$37/d` per `$100k` @ 2× perp margin) *(Measured rates/funding)*; **+2.6–3.1%/yr alpha** over plain spot carry | **`$750k–$1.25M` equity** (`$3M–$5M` WHYPE borrow before 80% HL kink) | Scales `$10k–$1.25M` (0 bp Morpho flash builds 5× leg) | Entry/unwind: **Atomic**; Carry/hedge: **Non-atomic** | Stateless loop/unwind helper (Morpho flash + HyperLend supply/borrow); keep separate from sealed kit or Lane B review | HL WHYPE util >80.7% triggers 30% `slope2` (negative carry); negative perp funding regimes; perp margin call on HYPE rally | **BUILD / PAPER-SHADOW** (best scalable risk-adjusted yield) |
| **2** | **RedStone Atom OEV Liquidation Solver** (Morpho `0xf23147...` + HyperLend `0x7a0ea1...`) | **`~$25–$60/d` mean** *(Estimated from Measured `$252k`/30d Morpho + `$57k`/7d HL Atom bonus & 75–88% bid share)*; **$0 quiet days, `$1k–$5k` on −20% crash day** | High (`$500k+`/tx DEX swap cap) | **`$60–$1k` bond** (`MIN_DEPOSIT = 0.1 HYPE`, 24h cooldown) + 0 bp flash | **Atomic** (RedStone auctioneer submits `priceUpdate` + liq + `payBid`) | **Lane B** Atom Callback Adapter + `payBid` + `<200ms` WS bidder + **`OEV_REDSTONE_API_KEY`** onboarding | Off-chain API key gate (**UNVERIFIED**); 8 active solvers bid away 75–94% of gross bonus; lumpy crash-only revenue | **PURSUE API KEY** (only path into the 80–90% liquidation share) |
| **3** | **Unhedged 5× LST Carry Loop** (`HyperLend wstHYPE eMode[1]` / `kHYPE eMode[5]`) | **5.78%–6.58% HYPE APR** (`$16–$18/d` per `$100k` HYPE) *(Measured)* | `$750k–$1.25M` equity (HL); `$110k` max borrow on Morpho | Scales (long HYPE inventory only) | Entry/unwind: **Atomic**; Carry: **Non-atomic** | Same loop/unwind helper as #1 (`wstHYPE` has ~1–2 bp instant Valantis unwind vs ~10 bp `kHYPE` DEX discount) | Full directional HYPE/USD exposure; HL WHYPE util >80.7% kink spike | **OPTIONAL** (only for existing long-HYPE inventory) |
| **4** | **Felix `kHYPE` Stability Pool + Auto-Claim/Sell Bot** | **`12.56%` base interest** *(Measured)* + lumpy 5% liq gains → **`~12–16%` normal / `~$16–$22/d` on `$50k`** *(Estimated normal liqs)* | **Tiny (`~$50k–$100k` max)** (`$296k` total pool) | `$25k–$50k` in `feUSD` | **Non-atomic** (deposit + reactive `Liquidation` claim/sell bot) | **None** (standard wallet deposit + sell keeper) | `35%` converted into falling `kHYPE` in 1 crash tx; thin `feUSD` DEX exit (`$5k–$19k` pools); borrowers can lower rates | **SMALL TACTICAL** (cap at ≤`$50k`, skip `WHYPE` SP at 5.5%) |
| **5** | **Felix Zero-Capital Liquidation Keeper** (`0.5%` coll gas comp) | **`~$15–$30/d` mean** *(Estimated from Measured `$2,659`/29d net market total across 7 liqs; `$0` on >80% of days)* | `$7.73M` CDP debt | **`$0`** (gas only) | **Atomic** (direct EOA call) | **None** (~50-line add-on to liquidation watcher) | PGA competition (`3,500–4,300 gwei` bids by Atom solvers like `0xd9fffdf0...`); 93% came from 2 crash troves | **EASY ADD-ON** (bundle free into liq daemon) |
| **6** | **Non-Callback DEX Arb Adapters** (`WOOFi PMM` + `Bin AMM 0x76ab...` from Track C) | **`~$30–$100/d`** *(Estimated from Track C Measured `$436/d` WOOFi + `$334/d` bin AMM uncontested gross)* | Small (`$816/d` total EVM arb net) | `$0` (Morpho flash) or `$10k–$50k` inventory | **Atomic** | **Lane B** custom venue adapters + owner approval | Incumbent 127-EOA spray bots; reverse-engineering closed bin AMM; small total ecosystem pie | **DEFER** (behind #1 and #2) |
| **7** | **Permissionless Pyth Push + Liquidation** (`HypurrFi Pooled` now; future Pyth markets) | **`~$5–$15/d`** *(Estimated from Measured `$238`/7d crash-week bonus; `0 wei` Pyth push proven permissionless)* | `$2.05M` frozen book (50% protocol bonus cut) | `$0` (0 bp flash + `0 wei` Pyth) | **Atomic** (`updatePriceFeeds` + `liquidationCall`) | **Lane B** whitelist HypurrFi Pool + Pyth `STEP_ROUTER_CALL` | Book is frozen/shrinking; high protocol fee skim; real value waits for `limUSD` DEX liquidity or new Pyth markets | **WATCH ONLY** (revisit when Pyth-backed debt scales) |
| **8** | **Flash-Loan Position Refinancing** (Own Positions vs 3rd-Party Service) | **Saves `163–352 bp/yr`** on own USDT0/USDC debt *(Measured)*; **`< $8/d`** as 3rd-party service *(Estimated)* | `$2.66M` HL USDT0 + `$1.75M` frozen HypurrFi WHYPE | `$0` (`$0.01` gas + 0 bp flash) | **Atomic** | Internal helper only; skip 3rd-party service | Tiny addressable fee pool vs audit & third-party delegation liability | **INTERNAL ONLY / SKIP SERVICE** |
| **9** | **ERC-4626 & Vault Share Mispricing** (`MetaMorpho`, `Hyperbeat`, `LHYPE`, `vkHYPE`) | **`~$0/d`** *(Measured)* (`hbUSDT` pinned at `-54 bp` on 50 bp instant fee, `$52` left; `LHYPE` at `-8 to -18 bp`; `0` MM DEX pools) | Near zero | `$0` (Morpho flash) | Mint-only for `LHYPE` (`shareLockPeriod = 0`); 50 bp fee on Hyperbeat | Adapter needed for Teller/Midas calls | 3–7d withdraw queues or 50 bp instant-redeem fee erase all observed discounts | **SKIP** |
| **10** | **Pendle PT/YT Markets** (`PT-kHYPE`, `PT-stHYPE`, `PT-vkHYPE`, `PT-haHYPE`) | **`$0/d` atomic arb** *(Measured: 0 secondary DEX pools)*; `PT-kHYPE` `1.86%` fixed is **−22 bp below** spot `kHYPE` | `$2.99M` total active TVL (`$1.6k`/d vol) | N/A | N/A | N/A | Zero secondary DEX pools; active PTs unlisted on HyperLend/Morpho; implied APY < underlying | **SKIP** |
| **11** | **HyperCore ↔ HyperEVM Bridge / Unit (`UBTC`/`UETH`/`USOL`) Atomic Arb** | **`$0/d` atomic** *(Measured: `-31 to -38 bp` sits inside 30 bp pool fee)* | N/A | Inventory only (non-atomic) | **Non-atomic** (`CoreWriter` few-sec delay; Unit 1–10 min L1 finality) | Cannot execute atomically in flash loan | Multi-second/minute leg risk; already covered by Track A | **SKIP** |

---

## Executive Summary (10 Lines)

1. **RedStone OEV mystery solved on chain:** Track F's 80% Morpho liquidator (`0xf2314753...`) and Track C's 90% HyperLend liquidator (`0x7a0ea1f7...`) are **RedStone Atom OEV Executor proxies** owned by RedStone (`0x0aA327...`), hardcoded directly into the runtime bytecode of each protocol's RedStone Multi-Feed Adapter (`0x24c89643...` and `0xe4aE8874...`); archive replay at `b − 1` proves public callers are silently skipped while Atom Executors apply updates.
2. **Atom economics are real but fiercely competed:** On-chain bonds are permissionless (`MIN_DEPOSIT = 0.1 HYPE`, 24h cooldown) while auction access is gated off-chain by a RedStone WebSocket API key; 8+ active solvers already bid away **75%–88% of net liquidation profit** (5,317 HYPE ≈ `$329k` sitting in the two Gnosis Safe `oevCollector`s), leaving an estimated **`~$25–$60/day`** lumpy mean EV for APEX if onboarded (requiring a Lane B Atom Callback Adapter).
3. **Top scalable round-2 strategy is USD-neutral leveraged LST carry:** On-chain 7d/30d staking APRs (`kHYPE` `1.90%–2.06%`, `wstHYPE` `1.97%–1.98%`, `beHYPE` `2.02%–2.06%`) beat HyperLend's `0.93%` WHYPE borrow rate (`+1.0%` spread), producing **`5.8%–6.6%` HYPE APR at 5×** (`8.5%–9.7%` at 7.77× eMode[5]); hedging the 1× net HYPE delta with a HyperCore HYPE-PERP short (`10.95%` live / `13.76%` 30d avg funding) yields **`11.2%–13.6%/yr` (`$31–$37/d` per `$100k`)** at 2× perp margin.
4. **Watch the HyperLend 80% WHYPE utilization kink:** HyperLend's WHYPE IRM (`optimal = 80%`, `slope1 = 1%`, **`slope2 = 30%`**) sits at `74.6%` util — only `$5.6M` of new WHYPE borrowing hits 80%, and `80.7%` util flips carry negative; practical non-market-moving loop capacity is **`$750k–$1.25M` equity** (`wstHYPE` eMode[1] is cleaner to unwind at ~1–2 bp via Valantis Overseer vs ~10 bp DEX discount on `kHYPE`; Morpho `kHYPE/WHYPE@0.86` caps out after ~$110k).
5. **Cross-venue rate arb is dead; refinancing is internal-only:** Same-asset borrow rates exceed supply rates across all deep markets; HyperLend `USDT0` (`8.32%`) vs Morpho `USDT0` (`6.26%–6.69%`) and HyperLend `USDC` (`4.80%`) offers a `163–352 bp` refinancing saving worth keeping for APEX's own positions (`$0.01` flash cost), but total market savings (`< $8/day` fee potential) do not justify a 3rd-party service.
6. **ERC-4626 & vault mispricing yields `$0/day` today:** All 7 MetaMorpho vaults (`$9.2M`) and HypurrFi EVK vaults have **0 DEX pools** across all 798 HyperEVM swap venues; `hbUSDT` trades at `−54 bp` right on Hyperbeat's `50 bp` instant-redeem fee (`$52` left); `LHYPE` (`shareLockPeriod = 0`) trades at `−8 to −18 bp` (delayed redeem, mint-and-sell dormant).
7. **Felix CDP offers two small tactical plays, not a core engine:** The `$296k` `kHYPE` Stability Pool pays **`12.56%/yr` base interest** + 5% crash liquidation gains (cap ≤`$50k`, requires auto-claim-and-sell bot because `35%` converted to spot `kHYPE` on Nov 14), while the `WHYPE` SP pays only `5.5%`; Felix's zero-capital `0.5%` liquidation keeper paid `$2,659` net market-wide across 7 liquidations in 29 days (`~$15–$30/d` EV, already contested at `3,500–4,300 gwei` PGA).
8. **Pendle HyperEVM is dead for flash loans and looping:** Only 4 markets are active (`$2.99M` TVL, `$1.6k`/d volume) with **0 secondary DEX pools** for any PT/YT; `PT-kHYPE-25MAR2027` (`$2.03M`) trades at `1.86%` fixed APY (`−22 bp` *below* spot `kHYPE` yield) and is unlisted on HyperLend/Morpho.
9. **Permissionless `0 wei` Pyth oracle pushes work, but HypurrFi Pooled is too small:** Archive replay proved anyone can permissionlessly update Pyth (`0xe9d69CdD...`) for `0 wei` to un-stale HypurrFi Pooled's `56h–971h` stale feeds, yet HypurrFi's frozen `$2.05M` book with a 50% protocol fee cut yields only `~$5–$15/day` (revisit if larger Pyth markets like `limUSD` gain DEX exits).
10. **Bottom-line build order for Claude:** (1) Pair Track D's spot-perp carry with a **5× HyperLend `wstHYPE`/`kHYPE` flash-loop** for `11–13.6%` scalable USD-neutral APR; (2) apply for a **RedStone Atom solver API key** + build the Lane B Atom Callback Adapter + bundle the zero-capital Felix keeper; (3) skip Pendle, vault-NAV arb, bridge flash-arbs, and 3rd-party refinancing completely.
