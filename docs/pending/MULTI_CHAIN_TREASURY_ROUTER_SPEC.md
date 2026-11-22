# Multi-Chain Treasury, Non-Custodial Watch-Only Wallet Aggregator & Cross-Venue Collateral Rebalance Router — Formal Specification

**Status:** DRAFT specification (`docs/pending/`). **NOT** merged into `docs/HL_EDGE.md`; firm trial count (`apex/trials.py`) is unchanged; strictly **OFFLINE / WATCH-ONLY / DRY-RUN PLANNING**; zero private keys, zero signing, zero network calls, zero disk I/O, zero live transfers.

- **Implementation target:** [`apex/desk/treasury_router.py`](../../apex/desk/treasury_router.py) (pure Python standard library only; zero network; zero disk I/O; JSON-safe outputs).
- **Verification suite:** [`tests/test_treasury_router.py`](../../tests/test_treasury_router.py).
- **Governing contracts:** `AGENTS.md` (Approval Boundaries, Quant Engineering Mandates) and `docs/GROUND_TRUTH.md` (§0, §1.1–§1.2, §4, §6).

---

## 0. Security & Authority Constitution (Absolute Mandate)

This subsystem is a **read-only treasury aggregator and dry-run rebalance planner**. Authority is structural:

1. **Zero Custody & Zero Signing:** `apex/desk/treasury_router.py` MUST NEVER import `eth_account`, `solders`, `bip_utils`, `mnemonic`, `web3`, `ccxt`, `requests`, `urllib`, `socket`, or any cryptographic signing, key-derivation, or network library.
2. **Recursive Secret Rejection (`assert_no_secrets`):** Every public entry point (`WalletSnapshot`, `VenueBalance`, `aggregate_treasury`, `plan_collateral_rebalance`, and standalone `assert_no_secrets`) recursively traverses mappings, sequences, sets, and dataclasses and raises `ValueError` immediately if **any** key/field name matches (case-insensitive, separator-normalized):
   - `private_key`, `priv_key`, `signing_key`, `secret_key`, `api_secret`, `secret`, `seed`, `seed_phrase`, `mnemonic`, `passphrase`, `recovery_phrase`, `keystore`, `master_key`, `xprv`, `wif`, `nsec`, `raw_key`.
   - **No secret reflection:** The raised `ValueError` message reports ONLY the offending key path (e.g., `$.wallets[0].metadata.api_secret`) and NEVER includes the field value.
   - **Cycle safety:** Container object IDs along the active recursion stack are tracked to prevent cyclic-reference recursion crashes.
3. **Mandatory Human-Approval Dry-Run Tagging:** Every planned transfer record and the top-level rebalance plan unconditionally carry:
   - `execution_mode = "DRY_RUN_HUMAN_APPROVAL_REQUIRED"`
   - `requires_explicit_owner_approval = True`
   - `signed = False`
   - `broadcast = False`
   Per `AGENTS.md` ("Approval boundaries") and `docs/GROUND_TRUTH.md` (§4, §5), moving funds or executing transfers always requires explicit owner authorization identifying the exact action, amount, rail, and allowlisted destination.
4. **Pure, Deterministic, JSON-Safe:** Identical inputs produce bit-for-bit identical plans and transfer IDs. Every output serializes cleanly via `json.dumps(..., allow_nan=False)` (finite numbers only, no `NaN`/`Infinity`, no non-JSON types).

---

## 1. Supported Wallet & Venue Taxonomy

### 1.1 Non-Custodial Watch-Only On-Chain Wallets (`SUPPORTED_CHAINS`)

| Canonical Chain | Family | Chain ID | Native Gas Asset | Address Standard | Custody Model |
|---|---|---:|---|---|---|
| `ethereum` | `evm` | 1 | `ETH` | 20-byte `0x` + 40 hex (EIP-55) | Non-custodial watch-only |
| `arbitrum` | `evm` | 42161 | `ETH` | 20-byte `0x` + 40 hex (EIP-55) | Non-custodial watch-only |
| `base` | `evm` | 8453 | `ETH` | 20-byte `0x` + 40 hex (EIP-55) | Non-custodial watch-only |
| `optimism` | `evm` | 10 | `ETH` | 20-byte `0x` + 40 hex (EIP-55) | Non-custodial watch-only |
| `hyperevm` | `evm` | 999 | `HYPE` | 20-byte `0x` + 40 hex (EIP-55) | Non-custodial watch-only |
| `polygon` | `evm` | 137 | `POL` | 20-byte `0x` + 40 hex (EIP-55) | Non-custodial watch-only |
| `bsc` | `evm` | 56 | `BNB` | 20-byte `0x` + 40 hex (EIP-55) | Non-custodial watch-only |
| `solana` | `solana` | `null` | `SOL` | 32-byte Ed25519 Base58 (32–44 chars) | Non-custodial watch-only |
| `bitcoin` | `bitcoin` | `null` | `BTC` | Bech32/Bech32m (`bc1...`), P2PKH (`1...`), P2SH (`3...`) | Non-custodial watch-only |

Common aliases (`eth`, `arb`, `op`, `matic`, `bnb`, `sol`, `btc`, `hyper_evm`, `arb1`, `mainnet`) resolve deterministically to the canonical chain key via `normalize_chain`.

### 1.2 Trading Venues & Perp Accounts (`SUPPORTED_VENUES`)

Aligned with `docs/GROUND_TRUTH.md` (§0.1, §1.1–§1.2) and `apex/venue_profiles.py`:

| Canonical Venue | Category | Default Margin Asset | Accepted Collateral Stables/Majors | Preferred Settlement Chain | Custody / Accounting Notes |
|---|---|---|---|---|---|
| `hyperliquid` | `perp_dex` | `USDC` | `USDC` | `arbitrum` | Self-custodial L1; under `unifiedAccount`, equity = spot USDC, NEVER spot + perp added (`GROUND_TRUTH.md` §1.1). Mainnet hard margin wall `MARGIN_MAX = 0.80` (§4). |
| `intafaced` | `perp_exchange` | `USDC` | `USDC`, `USDT` | `arbitrum` | Separate exchange repository (`GROUND_TRUTH.md` §0.1); watch-only balance slot for future venue adapter. |
| `binance` | `cex` | `USDT` | `USDT`, `USDC` | `arbitrum` | USD-M & spot account (`order_path == "none"`). |
| `bybit` | `cex` | `USDT` | `USDT`, `USDC` | `arbitrum` | Unified Trading Account (`order_path == "none"`). |
| `okx` | `cex` | `USDT` | `USDT`, `USDC` | `arbitrum` | Unified Account (`order_path == "none"`). |
| `deribit` | `cex` | `USDC` | `USDC`, `BTC`, `ETH` | `arbitrum` | Coin-margined BTC/ETH + USDC linear (`order_path == "none"`). |
| `ccxt` | `cex` | `USDC` | `USDC`, `USDT` | `arbitrum` | Generic CCXT-compatible venue class; prefixed names (`ccxt:<exchange>`) inherit `ccxt` profile and rails. |

---

## 2. Strict Address Format Validation Rules

`validate_wallet_address(chain, address, *, verify_eip55=True) -> (valid: bool, normalized_or_error: str)`

1. **Common Pre-Checks:**
   - `chain` must normalize to a key in `SUPPORTED_CHAINS`; otherwise `(False, "unsupported_chain:<chain>")`.
   - `address` must be a non-empty `str` with no leading/trailing whitespace (`address == address.strip()`); silent stripping is forbidden because accidental whitespace often signals malformed input.
2. **EVM Chains (`ethereum`, `arbitrum`, `base`, `optimism`, `hyperevm`, `polygon`, `bsc`):**
   - Must start with lowercase `"0x"`.
   - **Private-key length trap:** If `len(address) == 66` and the body is 64 hex characters (32 bytes), reject immediately with `(False, "invalid_evm_address_length_64_possible_private_key")`.
   - Must match `^0x[0-9a-fA-F]{40}$` strictly (20 bytes).
   - **Zero/burn address rejection:** `0x0000000000000000000000000000000000000000` is rejected with `(False, "zero_burn_address_rejected")`.
   - **EIP-55 Checksum Verification (pure-stdlib, zero external libs):**
     - When `verify_eip55=True` (default): uses an embedded pure-Python Keccak-256 sponge (original Keccak domain byte `0x01`, distinct from NIST SHA3 `0x06`, zero third-party packages). All-lowercase and all-uppercase 40-hex strings are valid un-checksummed EVM addresses and normalize to canonical EIP-55 mixed case; mixed-case inputs MUST match their exact EIP-55 checksum or fail with `(False, "invalid_eip55_checksum")`.
     - When `verify_eip55=False`: keccak-free pure format validation, returning normalized lowercase `"0x" + body.lower()`.
3. **Solana (`solana`):**
   - Length strictly $32 \le \text{len}(\text{address}) \le 44$.
   - Every character must belong to the Bitcoin/Solana Base58 alphabet (`123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz`; excludes `0`, `O`, `I`, `l`).
   - Exact Base58 decoding (preserving leading `'1'` $\to$ `0x00` bytes) MUST yield **exactly 32 bytes** (256-bit Ed25519 public key). Rejects 44-char overflow strings (33 bytes) and short-decoded payloads (<32 bytes).
   - Returns `(True, address)` (Base58 is case-sensitive).
4. **Bitcoin (`bitcoin` — mainnet only):**
   - **Bech32 / Bech32m (`bc1...`):**
     - Reject mixed case (BIP-173); normalize to lowercase.
     - Reject testnet/regtest prefixes (`tb1`, `bcrt1`) with `(False, "bitcoin_testnet_address_not_allowed")`.
     - Validate Bech32 charset (`qpzry9x8gf2tvdw0s3jn54khce6mua7l`), witness version $v \in [0, 16]$, 5-to-8-bit conversion without nonzero padding, and BIP-173/BIP-350 polymod checksum:
       - $v = 0$ (`bc1q...`): Bech32 constant `1`, witness program length $\in \{20, 32\}$ (P2WPKH / P2WSH).
       - $v = 1$ (`bc1p...`): Bech32m constant `0x2BC830A3`, witness program length $= 32$ (BIP-341 Taproot P2TR).
       - $2 \le v \le 16$: Bech32m constant `0x2BC830A3`, witness program length $\in [2, 40]$.
   - **Legacy P2PKH (`1...`) and P2SH (`3...`):**
     - Length $25 \le \text{len}(\text{address}) \le 35$, strict Base58 alphabet.
     - Exact 25-byte decode: 1-byte version (`0x00` for `'1'`, `0x05` for `'3'`) + 20-byte hash160 + 4-byte double-SHA256 checksum (`sha256(sha256(payload[:21]))[:4]`).
     - Returns `(True, address)` (Base58 is case-sensitive).

---

## 3. Unified Multi-Currency NAV & Collateral Haircut Schedule

### 3.1 Collateral Factor (Haircut) Schedule

Let $h_a \in [0, 1]$ denote the **collateral valuation multiplier** for asset $a$ (haircut $= 1 - h_a$). Unknown or illiquid tokens default conservatively to $h_a = 0.00$.

| Tier | Assets | Collateral Factor $h_a$ | Effective Haircut $1 - h_a$ |
|---|---|---:|---:|
| Tier 1 — Primary Stablecoins | `USDC`, `USDT`, `USD` | `1.00` | `0%` |
| Tier 1b — Secondary Stablecoins | `DAI`, `FDUSD` (`0.98`), `USDE` (`0.95`) | `0.95–0.98` | `2%–5%` |
| Tier 1 — Crypto Majors | `BTC`, `WBTC`, `CBBTC`, `UBTC` (`0.95`); `ETH`, `WETH` (`0.92`); `STETH`, `WSTETH`, `UETH` (`0.90`) | `0.90–0.95` | `5%–10%` |
| Tier 2 — Liquid Altcoins | `SOL` (`0.85`), `BNB` (`0.82`), `AVAX`/`LINK`/`AAVE` (`0.78`), `HYPE`/`ARB`/`OP`/`UNI`/`SUI`/`LTC`/`XRP` (`0.75`), `POL`/`MATIC`/`TON`/`DOGE` (`0.70–0.72`) | `0.70–0.85` | `15%–30%` |
| Tier 3 — Illiquid / Unlisted | Any unlisted or explicitly illiquid token | `0.00` | `100%` |

### 3.2 Valuation, Margin Utilization & Idle Deployable USDC

Let $\mathcal{W}$ be the set of watch-only wallets and $\mathcal{V}$ be the set of trading venue accounts, with USD spot prices $p_a \ge 0$ (`USDC`/`USDT`/`USD` default to `1.0` if omitted from `prices_usd` only when explicitly provided or `1.0` fallback? No: caller supplies `prices_usd`, with `USD` implicitly `1.0` and explicit warning for any unpriced nonzero asset).

1. **Wallet $w \in \mathcal{W}$:**
   $$\text{NAV}_w = \sum_a q_{w,a} \cdot p_a, \qquad E^{\text{eff}}_w = \sum_a q_{w,a} \cdot p_a \cdot h_a, \qquad q^{\text{free}}_{w,a} = q_{w,a} - q^{\text{locked}}_{w,a} \ge 0.$$
   $$\text{IdleUSDC}_w = q^{\text{free}}_{w,\text{USDC}} \cdot p_{\text{USDC}}.$$
2. **Venue $v \in \mathcal{V}$ (no cross-venue margin netting per `apex/desk/venue_spine.py` and `GROUND_TRUTH.md` §4):**
   - For standard accounts:
     $$\text{NAV}_v = \sum_a q_{v,a} \cdot p_a + \text{uPnL}_v, \qquad E^{\text{eff}}_v = \max\!\left(0,\; \sum_a q_{v,a} \cdot p_a \cdot h_a + \text{uPnL}_v\right).$$
   - For Hyperliquid `account_mode == "unifiedAccount"`: `balances` holds the unified spot balances (`equity = spot USDC`, never spot + perp double-counted). If `spot_usdc_override` is provided and `< margin_used_usd`, a `CRITICAL` alert (`UNIFIED_ACCOUNT_SPOT_BELOW_MARGIN`) is raised.
   - **Margin utilization:**
     $$u_v = \begin{cases} \dfrac{M_v}{E^{\text{eff}}_v}, & E^{\text{eff}}_v > 0, \\[8pt] 1.0, & E^{\text{eff}}_v \le 0 \land M_v > 0, \\[4pt] 0.0, & M_v = 0. \end{cases}$$
   - **Venue surplus & idle deployable USDC** (given safe operating target $u_{\text{idle}} = 0.45$):
     $$S_v = \max\!\left(0,\; E^{\text{eff}}_v - \frac{M_v}{u_{\text{idle}}}\right), \qquad \text{IdleUSDC}_v = \begin{cases} \min(q_{v,\text{USDC}} \cdot p_{\text{USDC}},\; S_v), & \text{health}_v = \texttt{"up"} \land \text{withdrawals\_enabled}_v, \\ 0, & \text{otherwise.} \end{cases}$$
3. **Unified Treasury Totals & Concentrations:**
   $$\text{NAV}_{\text{total}} = \sum_{w \in \mathcal{W}} \text{NAV}_w + \sum_{v \in \mathcal{V}} \text{NAV}_v, \qquad E^{\text{eff}}_{\text{total}} = \sum_{w \in \mathcal{W}} E^{\text{eff}}_w + \sum_{v \in \mathcal{V}} E^{\text{eff}}_v.$$
   $$\text{IdleUSDC}_{\text{total}} = \sum_{w \in \mathcal{W}} \text{IdleUSDC}_w + \sum_{v \in \mathcal{V}} \text{IdleUSDC}_v.$$
   Concentrations (in percent $[0, 100]$, computed against $\text{NAV}_{\text{total}}$ when $> 0$):
   - Per-chain concentration: $c_{\text{chain}}(k) = 100 \cdot \text{NAV}_{\text{chain}}(k) / \text{NAV}_{\text{total}}$.
   - Per-venue counterparty concentration: $c_{\text{venue}}(v) = 100 \cdot \text{NAV}_{\text{venue}}(v) / \text{NAV}_{\text{total}}$.
   - Per-asset concentration: $c_{\text{asset}}(a) = 100 \cdot \text{NAV}_{\text{asset}}(a) / \text{NAV}_{\text{total}}$.

---

## 4. Cross-Venue Margin Utilization & Concentration Risk Limits

| Alert Code | Scope | Default Threshold | Severity | Rationale |
|---|---|---:|---|---|
| `VENUE_CONCENTRATION_WARNING` | Venue | $> 35.0\%$ of NAV | `warning` | Single-venue counterparty / custody risk early warning. |
| `VENUE_CONCENTRATION_CRITICAL` | Venue | $> 50.0\%$ of NAV | `critical` | Excessive single-venue counterparty exposure. |
| `CHAIN_CONCENTRATION_WARNING` | Chain | $> 50.0\%$ of NAV | `warning` | Single-chain bridge/sequencer outage concentration. |
| `ASSET_CONCENTRATION_WARNING` | Non-stable asset | $> 40.0\%$ of NAV | `warning` | Directional volatile collateral concentration. |
| `VENUE_MARGIN_WARNING` | Venue | $u_v > 0.60$ | `warning` | Elevated margin utilization; begin rebalance planning. |
| `VENUE_MARGIN_CRITICAL` | Venue | $u_v > 0.75$ | `critical` | Critical margin stress ahead of venue `0.80` refusal wall (`GROUND_TRUTH.md` §4). |
| `VENUE_HEALTH_DEGRADED` | Venue | `health != "up"` | `warning` / `critical` | Degraded or halted venue (`halted` is `critical`). |
| `VENUE_WITHDRAWALS_PAUSED` | Venue | `withdrawals_enabled == False` | `warning` | Capital trapped on venue; excluded from surplus supply. |
| `UNIFIED_ACCOUNT_SPOT_BELOW_MARGIN` | Hyperliquid | `spot_usdc < margin_used` | `critical` | Matches `GROUND_TRUTH.md` §1.1 unified account invariant. |
| `UNPRICED_ASSET` | Asset | nonzero qty, missing price | `warning` | Valuation incomplete; treated as $0 until priced. |
| `ILLIQUID_COLLATERAL_ZERO_HAIRCUT` | Asset | nonzero qty, $h_a = 0.00$ | `warning` | Counts in NAV (if priced) but provides zero margin backing. |

---

## 5. Minimum-Cost & Latency-Penalized Cross-Venue Collateral Rebalance Planner

### 5.1 Transfer Rail Cost & Risk Model (`TRANSFER_RAILS`)

Every rail $r$ is directional (`source -> destination`), declares `supported_assets`, `fee_usd` (flat gas/bridge/withdrawal fee), `fee_bps` (variable protocol/relayer fee), `settlement_s` (expected finality latency in seconds), `bridge_risk_tier`, and `unverified = True` (live gas and CEX withdrawal fees must be re-verified before any owner-approved execution per `GROUND_TRUTH.md` §1.2).

| Rail Family | Representative Routes | Flat Fee (USD) | Variable Fee (bps) | Settlement $T_r$ (s) | Bridge Risk Tier | Annual Transit Risk $r_{\text{risk}}(\text{tier})$ |
|---|---|---:|---:|---:|---|---:|
| Hyperliquid Arbitrum Bridge | `arbitrum <-> hyperliquid` | $0.50 / $1.00 | 0.0 | 60 / 240 | `tier_1_native` | 50%/yr |
| HyperEVM Core Bridge | `hyperevm <-> hyperliquid` | $0.10 | 0.0 | 15 | `tier_1_native` | 50%/yr |
| Circle CCTP | `ethereum`/`arbitrum`/`base`/`optimism`/`polygon`/`solana` (USDC) | $0.40–$3.00 | 0.0 | 900 | `tier_1_issuer` | 60%/yr |
| Canonical L2 Native Bridge | `ethereum -> L2` / `L2 -> ethereum` | $15.00–$25.00 | 0.0 | 900 / 604,800 (7d) | `tier_2_canonical_l2` | 100%/yr |
| CEX Deposit / Withdrawal (L2 vs ERC-20) | `binance`/`bybit`/`okx`/`deribit`/`intafaced`/`ccxt` | $0.05–$1.00 (L2/SOL), $12.00 (ERC-20) | 0.0 | 120–600 | `tier_2_cex` | 125%/yr |
| Wormhole (Multi-asset / Non-CCTP) | `solana`/`bsc`/`hyperevm` <-> EVM | $2.00–$18.00 | 3.0–5.0 | 600–1,200 | `tier_3_third_party_bridge` | 250%/yr |

For a transfer of gross notional $X > 0$ over rail $r$:
1. **Direct cash fee (deducted from transferred notional):**
   $$F_{\text{direct}}(r, X) = \text{fee\_usd}_r + X \cdot \frac{\text{fee\_bps}_r}{10{,}000}, \qquad X_{\text{net}} = X - F_{\text{direct}}(r, X).$$
2. **Capital-in-transit risk & opportunity penalty (planning objective only; NOT burned from cash equity):**
   $$P_{\text{transit}}(r, X) = X \cdot \frac{T_r}{365 \cdot 86{,}400} \cdot \left(r_{\text{opp,ann}} + r_{\text{risk,ann}}(\text{tier}_r)\right),$$
   with default $r_{\text{opp,ann}} = 0.15$ (15%/yr funding opportunity cost). Notice that a 7-day Arbitrum$\to$Ethereum native exit ($T_r = 604{,}800\,\text{s}$) incurs a large transit penalty ($\approx 2.21\%$ of notional), causing CCTP ($T_r = 900\,\text{s}$, $\approx 0.002\%$) to dominate strictly.
3. **Total planning cost:**
   $$C_{\text{total}}(r, X) = F_{\text{direct}}(r, X) + P_{\text{transit}}(r, X).$$
4. **Multi-hop composition** (up to `max_hops = 2`, e.g., `ethereum --[CCTP]--> arbitrum --[HL Bridge]--> hyperliquid` or `binance --[Arb Withdraw]--> arbitrum --[HL Bridge]--> hyperliquid`):
   Fees cascade strictly sequentially ($X_1 = X - F_1$, $X_{\text{net}} = X_1 - F_2$), total direct fee is $F_1 + F_2$, total settlement latency is $T_1 + T_2$, and total transit penalty is $P_{\text{transit}}(r_1, X) + P_{\text{transit}}(r_2, X_1)$.

### 5.2 Deterministic Rebalance Algorithm & Invariants

Given `treasury_snapshot`, `target_margin_util` ($u_{\text{tgt}} = 0.45$), `max_margin_util` ($u_{\max} = 0.70$), `allowlisted_destinations`, `max_single_transfer_usd` ($25{,}000$), `max_daily_transfer_usd` ($100{,}000$), and `min_transfer_usd` ($500$):

1. **Stressed destinations:** Every venue $d$ with $M_d > 0$ and $u_d > u_{\max}$ has collateral deficit:
   $$D_d = \max\!\left(0,\; \frac{M_d}{u_{\text{tgt}}} - E^{\text{eff}}_d\right).$$
   Ordered deterministically by `(-u_d, -D_d, d)`.
2. **Destination allowlist & health gate:**
   - If `deposits_enabled == False` or `health == "halted"`, refuse transfer and record in `blocked_transfers`.
   - If explicit `allowlisted_destinations` is supplied, destination $d$ MUST match an entry in `allowlisted_destinations` (by venue key, account ID, deposit address, or `chain:address`); otherwise refuse and record `reason = "destination_not_allowlisted"`.
   - If `allowlisted_destinations is None`, restrict strictly to internal accounts declared inside `treasury_snapshot` and emit an explicit warning recommending an explicit allowlist.
3. **Surplus supply:**
   - Non-custodial wallets supply unlocked `USDC`/`USDT` balances.
   - Healthy venues with `withdrawals_enabled == True` and $u_s \le u_{\text{tgt}}$ supply at most $\min(\text{balance}_{s,a},\; E^{\text{eff}}_s - M_s / u_{\text{tgt}})$ so no source venue is ever pushed above $u_{\text{tgt}}$.
4. **Min-cost greedy allocation with hard caps:**
   - At each step while $D_d \ge \text{min\_transfer\_usd}$ and remaining daily cap $\ge \text{min\_transfer\_usd}$:
     - Solve required gross notional $X_{\text{need}}$ for each feasible `(source, asset, route)` delivering into an asset accepted by destination $d$.
     - Clamp $X = \min(X_{\text{need}}, \text{avail\_source}, \text{max\_single\_transfer\_usd}, \text{remaining\_daily\_cap})$ quantized to exact USD cents (`0.01`).
     - Select the feasible transfer minimizing `(effective_cost_bps, total_cost_usd, settlement_s, hop_count, source_id, route_id)`.
     - Record top alternative rails in `alternatives_evaluated` for owner auditability.
     - Tag with `execution_mode = "DRY_RUN_HUMAN_APPROVAL_REQUIRED"` and `requires_explicit_owner_approval = True`.
5. **Hard Conservation Invariants:**
   - **Per-transfer cap:** $\text{min\_transfer\_usd} \le X_k \le \text{max\_single\_transfer\_usd}$ for every transfer $k$.
   - **Daily cap:** $\sum_k X_k + \text{daily\_transferred\_so\_far\_usd} \le \text{max\_daily\_transfer\_usd}$.
   - **Exact equity conservation (cent-exact):**
     $$\text{NAV}_{\text{post}} = \text{NAV}_{\text{pre}} - \sum_k F_{\text{direct}, k}, \qquad \left|(\text{NAV}_{\text{pre}} - \text{NAV}_{\text{post}}) - \sum_k F_{\text{direct}, k}\right| = 0.$$
   - **No source over-stress:** No surplus venue's projected margin utilization exceeds $u_{\text{tgt}}$.

---

## 6. Operational Failure Modes & Live-Integration Guardrails (`GROUND_TRUTH.md` §0.3)

Before any future human-in-the-loop execution bridge consumes plans from this module:

1. **Capital-in-transit liquidation gap:** Funds debited from Source A do not count as margin on Destination B until finality. During volatility spikes, reducing positions (`FLATTEN` / reduce-only trims, which are never blocked per `order_gate.py`) is strictly faster than waiting 1–15 minutes for cross-chain settlement.
2. **Stale snapshot / clock skew:** Watch-only RPC and CEX balance polls carry different latencies. A rebalance plan MUST check snapshot freshness (`as_of_utc`) before human approval to avoid acting on stale balances or double-sending after a recent transfer.
3. **Bridge halt / CEX withdrawal freeze:** CEX hot-wallet maintenance, compliance holds, or L2 sequencer downtime can trap in-flight capital indefinitely; therefore `daily_cap` and `max_single_transfer_usd` bound worst-case in-transit exposure.
4. **Address poisoning & allowlist drift:** Only pre-verified owner addresses in an immutable out-of-band allowlist should ever be approved; checksum validation (`EIP-55`, `Bech32`/`Bech32m`, `Base58Check`, 32-byte Ed25519) prevents copy-paste truncation or character corruption.
5. **Stablecoin basis / quote mismatch:** Hyperliquid settles strictly in `USDC` while Binance/OKX/Bybit USD-M primarily settle in `USDT`. Routing `USDT` to a `USDC`-only venue is structurally blocked by `accepted_collateral_assets`.
6. **Idempotent human sign-off:** Every transfer carries a deterministic `transfer_id` derived from canonical inputs; any future approval workflow must persist a durable intent record before signing and verify on-chain/exchange receipt before retrying (`GROUND_TRUTH.md` §0.2).
