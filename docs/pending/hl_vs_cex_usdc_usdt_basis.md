# Proposed GROUND_TRUTH rule: USDC/USDT basis in any Hyperliquid vs CEX price comparison

Status: pending owner review, not yet in `docs/GROUND_TRUTH.md`. Source: `docs/research/mev/E_cross_venue_dislocations.md` (2026-11-26, 60-minute sample, 28 HL/Binance pairs).

**Rule.** Never compare a Hyperliquid price with a CEX price without converting both into one quote currency at the live USDC/USDT rate. Hyperliquid perps settle in USDC, but their oracles track USDT-quoted CEX prices as plain numbers. HL spot and the HYPE perp track USDC value. Most Binance and OKX pairs quote USDT.

**Why.** On 2026-11-26, USDC traded 12.2 bp above USDT (Binance USDCUSDT 1.00122; HL's USDT0/USDC pair agreed). A naive monitor reported HL perps 4–19 bp "rich" against Binance, about $62k/day of phantom one-directional edge. Net of the basis, 3 positive events occurred in an hour, each lasting under 200 ms.

**How to apply.**
- Any cross-venue spread, funding-basis or dislocation check takes the USDC/USDT rate as an explicit input, read at the same time as the books.
- It fails closed when the rate is stale or missing.
- The day-to-day swing in USDC/USDT can exceed the edge being measured.
