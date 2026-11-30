# Multi-venue go-live runbook (14 active venues, Wave 38-D)

APEX does not depend on Hyperliquid alone. Each venue below is a separate module in
`apex/multi_venue_golive_connector.py`. Connect any combination of venues by putting that
venue's credentials in the production server's secret store. No other code changes.

Paper and shadow only. The connector checks tickets, fees, signing pre-images and public
market data. It never sends an order, never reads a secret value and never arms anything.
Live orders stay on the Lane B path (Hyperliquid) or the sealed on-chain kits. Each one is
armed only by the owner's explicit approval.

## 1. What "100.00 % engineering ready" means

`python -X specialize=0 scripts/run_multi_venue_preflight.py` runs six checks per venue.
`engineering_readiness_pct = 100 x passed / 6`, rounded down to two places.

| Check | What it proves |
|---|---|
| `registry_contract_valid` | Fee, leverage and margin fields are exact and well-formed. Env var names and the client-id format are valid. Instructions are viewer-safe. |
| `safety_envelope_verified` | The venue's sample tickets pass, and every refusal works: `live=True` raises, NaN/Inf/bool/float/negative inputs fail closed, lot and tick rounding, the 80 % margin cap, entry pause, leverage cap, cross-venue collateral and minimum size. Reductions (`REDUCE`/`CLOSE`/`HALT`/`FLATTEN`) pass every one of those gates. |
| `fee_model_verified` | Known-answer fees for every instrument class on the venue. |
| `signing_path_verified` | HMAC known-answer test, pre-image known-answer test, presence of the delegated signer files, or the IBKR gateway port table (see 3). |
| `public_probe_contract_verified` | The reply parser accepts the venue's documented reply and rejects a malformed one. With live probes on, a reply the parser rejects (`INVALID_RESPONSE`) fails this check. A network failure does not. |
| `hard_lines_verified` | Drift is refused on every route, lender, protocol, instrument and allocation; foreign account planes and builder fees are refused; and the module imports no `apex.live` code and no Intafaced code. |

It does **not** mean an account works. `account_connected` is `true` when every required env
var name is set and non-empty. Only presence is checked; values are never read into the output.
`account_connection_verified` is always `false`, because the connector never makes an
authenticated call. Who verifies each account: the owner, on the server, before arming.

Measured on this PC, 2026-11-30, with `--probe-public-apis`: 14/14 venues at 100.00 % engineering,
average 100.00. Public probes passed for 13/13 venues and 16/16 endpoints (9 venue HTTP endpoints
and 7 public RPC networks). The IBKR local gateway was not running, which is expected. 0/14 accounts
are connected. Bybit and OKX answered directly over the Ethernet default route. Tailscale was up
with no exit node, and no other VPN adapter was active. On 2026-11-26 these hosts did not connect
from this PC. Re-run the probe on the production server before relying on it there.

## 2. Rules that apply to every venue

1. **One venue, one sub-account, one key.** Never reuse a key across venues or strategies.
2. **Key permissions: trade only.** Withdrawals DISABLED, internal transfers DISABLED, IP
   allow-list ON (production server IPs only). A venue that cannot disable withdrawals on an
   API key is not connected.
3. **Secrets live only in the production server's secret store.** Never in this repository,
   `state/`, chat, screenshots or the app. The connector checks only whether each name is set.
4. **Margin is per venue.** On each venue, `(used_margin + margin_required) / account_equity`
   must stay at or below `0.80`, computed from that venue's own equity. A ticket that names
   another venue's collateral is refused (`CROSS_VENUE_MARGIN_REFUSED`). There is no
   cross-venue netting, so a loss on one venue cannot use up another venue's margin.
5. **Reductions are never blocked.** `reduce_only`, `HALT` and `FLATTEN` skip every margin,
   leverage, size, entry-pause and profit gate.
6. **Client ids are deterministic.** `sha256` of (venue, sub-venue, instrument, side, intent,
   cycle, leg), cut to the venue's format (Hyperliquid `0x`+32 hex, OKX 32 alphanumerics,
   Coinbase/Kalshi UUID, Polymarket salt). Before any resend, look the id up first.
7. **Three-plane isolation.** APEX trading accounts, gas wallets and yield wallets stay
   separate from Intafaced's standard-mode builder-fee address. APEX never reads customer
   orders, never holds customer funds and never pays a builder fee. A ticket with any
   `account_plane` other than `APEX_PROPRIETARY`, or carrying a builder fee or builder address,
   is refused.
8. **Hard lines.** Drift is permanently hard-blocked, including Drift-routed legs. IC Markets
   MT5 is tester/demo only, and a live MT5 ticket or allocation is refused. Never tunnel, proxy
   or mirror around a network filter: the venue HTTP probe table has no mirrors or alternate
   hosts. The on-chain RPC probe is Wave 38-A's, unchanged. It tries one fixed public fallback
   RPC per network, which was added for User-Agent 403s and Sui's JSON-RPC removal.
9. **Arming is the owner's.** Connecting credentials never arms a runner. Arming, the first
   live order and any risk-limit change need the owner's explicit approval, naming the exact
   action and target.

## 3. How each venue's signing is checked

| Mode | Venues | Check |
|---|---|---|
| `HMAC_KAT` | Binance, Bybit, OKX, Deribit, Upbit | Pre-image built from structured params and HMAC'd with a fixed dry-run secret. Binance matches the venue's own published example; the others match pinned values that the tests rebuild from hand-written pre-images. |
| `HMAC_AND_PREIMAGE_KAT` | Polymarket (L2 HMAC) + Kalshi (RSA-PSS message) | As above; Kalshi's signing input only. |
| `PREIMAGE_KAT` | Coinbase (CDP ES256 JWT) | JWT header/claims signing input only; the EC signature is made on the server. |
| `DELEGATED_SIGNER` | Hyperliquid, the four Tier 1 chains, DeFi yield | Signing lives in the Lane B live path or the sealed bots; their own tests verify it. The check confirms the files exist. |
| `SESSION_GATEWAY` | IBKR | No per-request signature; the gateway holds a browser-authenticated session. |

## 4. Fees used (base tier) and where they come from

Every fee row in the snapshot names its source. Only Deribit and IC Markets are verified
against a venue page in the repo. VIP or tiered schedules are not in the repo, so
`fee_tier` other than `base` is refused. A `limit` order is charged the taker rate. Only
`post_only` is charged the maker rate.

| Venue / class | Maker / taker | Source |
|---|---|---|
| Hyperliquid perp / spot | 1.5 / 4.5 bp, 4 / 7 bp | `venue_profiles.py`, GROUND_TRUTH 1.1 (unverified) |
| Hyperliquid HIP-3 | 2 x perp: 3 / 9 bp standard; growth mode -90 %: 0.3 / 0.9 bp | GROUND_TRUTH 1.1; each ticket must state `growth_mode` |
| Bybit / OKX / Binance perps | 2 / 5.5, 2 / 5, 2 / 5 bp | `venue_profiles.py` (unverified) |
| Coinbase spot / Intl perp | 40 / 60 bp, 0 / 4 bp | `cross_exchange_edge_loophole_matrix.py` (unverified) |
| Deribit perps / options | 1.5 / 3.5 bp; options 3 bp of underlying capped at 12.5 % of premium | `venue_profiles.py` (verified, Deribit KB) |
| Kalshi | `ceil_cent(0.07 x C x P x (1-P))` taker, 0.0175 maker | `prediction_outcome_super_engine.py` (unverified) |
| Polymarket | 0 / 10 bp | `prediction_outcome_super_engine.py` (unverified) |
| Flash lenders | Aave V3 5 bp, HyperLend 4 bp, Balancer / Morpho / Euler / marginfi / DeepBook 0, Kamino observed (0, 1] bp | `atomic_flash_loan_engine.py` (tests pin the match) |
| IBKR, Upbit, Pendle | from the account's own schedule on every ticket | `ACCOUNT_SCHEDULE_REQUIRED`: refused without it |
| IC Markets MT5 (demo) | 3.5 per lot per side | `venue_profiles.py` (verified) |

Before arming each venue, read the account's real fee tier on the venue and write it back
to `apex/venue_profiles.py` with the page it was checked against (GROUND_TRUTH section 8).

## 5. Run the preflight

```powershell
$env:PYTHONMALLOC = "malloc"
python -X specialize=0 scripts/run_multi_venue_preflight.py                       # offline self-checks
python -X specialize=0 scripts/run_multi_venue_preflight.py --probe-public-apis   # + public read-only probes
python -X specialize=0 scripts/run_multi_venue_preflight.py --probe-public-apis --write-state --json
```

`--write-state` writes `state/multi_venue_golive_connector.json` atomically. The snapshot is
sealed with `snapshot_sha256` (schema `apex.multi_venue_golive_connector.v1`) and holds no URL,
OS path, wallet address or secret value. Exit code 0: only account connections remain.
2: an engineering check failed. 1: the snapshot could not be built or written.

## 6. Rollout order

### Tier 1: zero-collateral on-chain atomic (no directional capital, launch first)

Every route is one transaction: the flash loan is repaid inside it, or the transaction
reverts. Gas wallets hold gas only and are separate from every trading account.

1. **`evm_flash_mev`** (Arbitrum, Base, Optimism, Ethereum). Verify the sealed `mev_bot/` launch
   lock (18 files) and the pinned executor bytecode. Provision one private RPC per chain, then
   deploy or verify the executor. Env: `EVM_RPC_ARB`, `EVM_RPC_BASE`, `EVM_RPC_OP`,
   `EVM_RPC_ETH`, `EVM_GAS_WALLET_CONFIGURED`, `EVM_FLASH_EXECUTOR_ADDR`. Lenders: Aave V3,
   Balancer V2, Morpho Blue (Ethereum/Base), Euler EVC (Ethereum/Base).
2. **`solana_jito_kamino`** (Raydium, Orca, Meteora, PumpSwap, Phoenix via Jito bundles). Env:
   `SOLANA_PRIVATE_RPC_CONFIGURED`, `JITO_BLOCK_ENGINE_CONFIGURED`,
   `SOLANA_GAS_WALLET_CONFIGURED`. Read each Kamino reserve's flash fee per route: 0 bp is
   refused as unverified, and anything above 1 bp is refused. A hot Solana keypair is full
   custody, so fund it with fees and tips only.
3. **`sui_atomic_ptb`** (DeepBook V3, Cetus, Bucket USDB). No contract deploy. Split the gas
   wallet into the 16-coin gas pool. Env: `SUI_PRIVATE_RPC_CONFIGURED`,
   `SUI_GAS_WALLET_CONFIGURED`.
4. **`hyperevm_atomic`** (HyperLend, Felix, Firepit). Atomic only inside HyperEVM. A route
   through CoreWriter reaches HyperCore asynchronously and is refused as non-atomic. Env:
   `HYPEREVM_RPC_CONFIGURED`, `HYPEREVM_GAS_WALLET_CONFIGURED`.

### Tier 2: CEX perps, spot and portfolio margin

5. **`bybit_v5`**. Open a dedicated sub-account on a Unified Trading Account. Turn on
   Portfolio Margin only after reading the venue's current PM eligibility and rules. Key: trade
   only, no withdrawal or transfer, IP allow-list. Env: `BYBIT_API_KEY`, `BYBIT_API_SECRET`.
6. **`okx_v5`**. Dedicated sub-account. Set the account mode (multi-currency or portfolio
   margin) in the venue's account settings. Key: trade only, no withdrawal, IP allow-list (an
   unpinned key expires after 14 days idle). Env: `OKX_API_KEY`, `OKX_API_SECRET`,
   `OKX_API_PASSPHRASE`. Perp tickets carry `contract_multiplier` (the instrument's ctVal).
7. **`hyperliquid`**. Unified account mode (builder markets trade only under it, cross margin).
   Approve an API wallet that cannot withdraw, and never load the account's own key. Env (mainnet
   launcher): `HL_MAINNET_ADDRESS`, `HL_MAINNET_AGENT_KEY`. Before arming, set
   `state/mainnet/config.json` `runner` to the active testnet runner. Orders go only through the
   Lane B live path (order gate, Center Book netting, never-tighten ATR stops).
8. **`binance_usdm`**. Dedicated sub-account with USD-M futures enabled. Key: reading + futures
   trading only, withdrawals OFF, trusted-IP restriction ON. Env: `BINANCE_API_KEY`,
   `BINANCE_API_SECRET`. The probe reads the spot host. `fapi.binance.com` did not connect from
   this PC on 2026-11-26 and is never routed around, so confirm it from the server. Read each
   symbol's funding interval from `GET /fapi/v1/fundingInfo`.
9. **`coinbase_adv`**. A CDP API key with view + trade only (no transfer) and an IP allow-list.
   Env: `COINBASE_CDP_API_KEY_NAME`, `COINBASE_CDP_API_SECRET`. The ES256 signature is made
   on the server.

### Tier 3: options, TradFi, regional, prediction and yield

10. **`deribit`**. A dedicated sub-account. Apply for Portfolio Margin on it after reading the
    venue's PM rules. Key scopes: trade read/write, wallet read only, no withdrawal scope, IP
    allow-list. Env: `DERIBIT_CLIENT_ID`, `DERIBIT_CLIENT_SECRET`. Options are European only.
    Inverse perp tickets carry USD face size and USD-denominated equity.
11. **`ibkr`**. Trading permissions for US ETFs and CME micro futures only. Run IB Gateway or
    the Client Portal Gateway on the server, paper account first (paper ports 4002 / 7497,
    Client Portal 5000). Put the account's commission schedule on every ticket. Env flags:
    `IBKR_GATEWAY_CONFIGURED`, `IBKR_ACCOUNT_CONFIGURED`. There is no API secret.
12. **`upbit`**. Confirm eligibility first: a KRW account needs Korean real-name verification and
    a linked Korean bank account. This is the owner's and counsel's call, and nothing here works
    around it. Compliant rails: licensed KRW on-ramp, documented FX conversion, no structuring, a
    tax record per transfer. Key: view and order only, withdrawals OFF, server IP registered.
    Env: `UPBIT_ACCESS_KEY`, `UPBIT_SECRET_KEY`. Premium monitoring is the only enabled use
    until the rails are confirmed.
13. **`polymarket_kalshi`**. Counsel confirms eligibility for each venue (entity, residence),
    and geoblocks are never worked around. Polymarket: a dedicated signer wallet holding only
    the allotted capital, with CLOB L2 credentials derived from it. Env: `POLYMARKET_CLOB_API_KEY`,
    `POLYMARKET_CLOB_SECRET`, `POLYMARKET_CLOB_PASSPHRASE`, `POLYMARKET_SIGNER_CONFIGURED`.
    Kalshi: an RSA API key kept on the server. Env: `KALSHI_API_KEY_ID`,
    `KALSHI_RSA_KEY_CONFIGURED`. Either venue connects on its own.
14. **`defi_yield_rails`** (Pendle PT, Ethena sUSDe, Aave V3, Morpho Blue, HLP). A dedicated
    yield wallet. Check each protocol's exit terms before entry (sUSDe unstake cooldown, HLP
    deposit lockup, Pendle maturity). Pendle tickets carry the quoted swap fee. Env:
    `DEFI_YIELD_RPC_CONFIGURED`, `DEFI_YIELD_WALLET_CONFIGURED`. FL03/FL04 rotations and unwinds
    run as one atomic transaction through Aave V3, Balancer V2 or Morpho Blue.

### Guard rows (always present, never connectable)

- **`drift`**: `HARD_BLOCKED`. Orders, probes, routes, lenders, instruments and allocations that
  name Drift are refused for every intent, including reductions (APEX never holds a Drift
  position).
- **`icmarkets_mt5`**: `DEMO_ONLY`. Demo tickets are checked in shadow. A live ticket or a live
  allocation is refused (`MT5_DEMO_ONLY_REFUSED`).

## 7. What stays the owner's

- Opening each account and sub-account, KYC, and eligibility (counsel for Upbit, Polymarket,
  Kalshi).
- Creating trade-only keys and placing them in the server's secret store.
- Reading each account's real fee tier and writing it back with its source.
- Portfolio-margin applications.
- Funding gas and yield wallets.
- Arming each runner and approving the first live order.

## 8. Tests

```powershell
$env:PYTHONMALLOC = "malloc"; $env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = "1"
python -X specialize=0 -m pytest --assert=plain -q tests/test_wave38d_multi_venue_golive_connector.py
```

The tests run without a network: probes use fake transports, and env checks use fake
mappings. Several tests break one thing on purpose and confirm the score drops: a signing
pin, a fee constant, a missing signer file, a widened margin cap or a reply the parser
rejects.
