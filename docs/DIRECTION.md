# Where APEX can earn beyond out-trading the market (written 2026-11-19 for the owner)

Read with docs/HL_EDGE.md sections 97 to 102. Figures checked on the web on 2026-11-19; recheck before acting.

## 1. Fees decide whether speed and scalping can pay
- Hyperliquid perps, base tier: 4.5 bp taker, 1.5 bp maker. Volume tiers lower both (maker 0 bp from $500M of 14-day volume); maker
  rebates (-0.1 to -0.3 bp) need 0.5 % to 3 % of all maker volume on the venue. HYPE staking takes 5 % (10 HYPE) to 40 % (500,000 HYPE)
  off every rate; a referral 4 %.
- Builder (HIP-3) markets in growth mode charge a tenth: about 0.3 bp maker and 0.9 bp taker (apex/hl_xyz.py). This is the cheapest
  place APEX can trade today, which is why cluster 274 (xyz_mm) and cluster 272 (venue_twins) are aimed there.
- Every minute-level rule tested here lost to the base-tier cost wall; the twin arbitrage on builder markets is the one family that has
  paid each time (section 75).

## 2. Speed
- Hyperliquid's and Binance's engines are near Tokyo. From the Bali PC an order's round trip is 126 ms at best and the connection
  dropped four or five times on 2026-11-19; a Tokyo server fixes both. The Indonesian ISP also blocks Binance's live feeds (certificate
  hostname mismatch on fstream.binance.com): that is a legal question for counsel, not a speed problem, and the server is not the answer
  to it. A server abroad is for latency on venues the owner may legally use, never for reaching a venue the owner is not eligible for. Cluster 273 (leadlag_mm) reads at 130 ms and at 10 ms so the value of the server is measured, not
  assumed.

## 3. Routes that do not depend on out-trading anyone
- **Intafaced's own exchange (CEX/DEX):** the house market maker sets its own fees, earns the spread and is first in the queue. The
  quoting (Avellaneda-Stoikov), inventory, informed-flow gate and limit code in apex/flow_mm.py, apex/micro/mm.py and the live risk layer
  are the core of that desk.
- **Own Hyperliquid markets (HIP-3):** a deployer must keep 500,000 HYPE staked (slashable; held 30 days after markets halt), sets the
  oracle, leverage and fees, and can keep up to half of the trading fees on its markets. Capital-heavy; pooled-stake products exist.
- **Builder codes:** a fee on order flow sent through a front-end APEX or Intafaced controls.
- **A public Hyperliquid vault:** 100 USDC minimum to create, the leader keeps at least 5 % of it and takes 10 % of profits above the high
  water mark. A user vault cannot trade spot or builder markets, so only the perp parts of the stack could run in one.

## 4. What APEX needs for any of this
1. A Tokyo server (deploy/compose.yml exists; Docker is installed on the PC to build the image).
2. Results: clusters 265 to 274 decide which of the above has an edge worth the infrastructure.
3. The owner's decisions on capital (HYPE stake, vault seed) and on Intafaced's venue.
