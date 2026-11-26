# Extraction research, 2026-11-26: what is real

The owner asked for every possible MEV, arbitrage, flash-loan and direction-neutral route across the four launch venues (Hyperliquid, Binance, OKX, Bybit). Six parallel tracks, each read-only on live data:

| Track | Report | Author | Verdict |
|---|---|---|---|
| A | [HyperCore vs HyperEVM pool dislocations](A_core_evm_dislocations.md) | Claude | **Skip.** 0% of 1,792 samples were profitable; $2.88/day best case. The 5 bp pools stay within ~7 bp of Core and clear in 2–4 s. CoreWriter is async, so the route can't be atomic. |
| B | [HyperEVM protocol and route catalog](B_protocol_catalog.md) | Gemini 4 Neon | **Found the missing pools:** native USDC, ProjectX WHYPE/USDC 5 bp (~$13.8M, 60% of EVM volume), 0.2 bp USDC/USDT0 bridges and 1 bp kHYPE/WHYPE. See its errata for the corrected liquidation figures. |
| C | [HyperEVM searcher census](C_competitor_census.md) | Claude | **The pie is small:** all atomic arbitrage was ~$1.28k gross / $0.82k net per day across 70 bots, with the top 3 taking 79%. Liquidations paid $98.5k in 7 days, 98% of it on one crash day. Blocks are ordered by burned priority fee, there's no visible mempool, and bots land at N+1. |
| D | [Direction-neutral carry, 4 venues](D_core_neutral_strategies.md) | Gemini 4 Neon | **Steady and scalable:**<br>• HYPE cash-and-carry on HL: 11.2% (~$31/day per $100k).<br>• Long Binance spot + short HL perp: 8–10% (~$22–28/day per $100k), executable from this PC.<br>• HL–Binance funding arb, persistence-filtered: est. $33–60/day per $100k (needs a remote host).<br>• OKX is unmeasured from this connection. |
| E | [HL vs Binance price dislocations](E_cross_venue_dislocations.md) | Claude | **Skip.** The visible gap is the USDC/USDT rate (+12.2 bp). Net of it, positive windows last under 200 ms; $0 at ≥250 ms latency. See `docs/pending/hl_vs_cex_usdc_usdt_basis.md`. |
| F | [Morpho Blue liquidation map](F_morpho_liquidation_map.md) | Claude | **Build the scanner, but expect lumpy value.**<br>• ~$33M of Morpho debt is usable by the kit. Nothing is liquidatable today: −20% HYPE opens $185k of bonus, −25% opens $885k.<br>• `executeMorphoLiquidation` was proven on real state ($230k repay → $15.3k profit).<br>• The 80% leader's in-tx RedStone push can't be copied.<br>• About $45–90/day on average. |
| G | [Flash-loan round 2: OEV, LST loops, refinancing, vaults, Felix, Pendle](G_flashloan_round2.md) | Gemini 4 Neon | **Who wins liquidations:** the 80–90% liquidators are RedStone Atom OEV executors, hardcoded in the feed adapters. Access goes through an off-chain auction with an API key, and solvers already bid away 75–88% of profit, so the estimated EV is ~$25–60/day.<br>**Most scalable new route:** USD-neutral leveraged LST carry, a 5× HyperLend wstHYPE/kHYPE loop plus an HL perp short, at 11–14%/yr. Its capacity is ~$0.75–1.25M, limited by the 80% WHYPE utilization kink.<br>**Dead:** Pendle, vault-NAV arbitrage and third-party refinancing.<br>**Small:** Felix kHYPE Stability Pool at 12.6%/yr (≤$50k). |

## Ranked by measured value

1. **Direction-neutral carry** (D): ~8–11%/yr on deployed capital; it scales with capital. Paper-shadow forward first, then promote under the GROUND_TRUTH §6 bar.
2. **Morpho liquidation scanner** (F): lumpy; a 20% drawdown day is worth $5–30k once. It needs a keeper change, about 15 whitelisted pools and an owner-set priority-fee bid rule.
3. **Missing USDC, bridge and kHYPE pools** (B, C): tens of dollars a day of arbitrage, but they are also the collateral swap-back routes that liquidations need.
4. Latency (event-driven scans plus a private RPC): required to win any contested N+1 race. Today's dry-run scans take 9–47 s over public RPCs.

Round 2 adds: **USD-neutral leveraged LST carry** (G) as a paper sleeve next to D's carry, and **RedStone Atom OEV onboarding** (G) as an owner decision. Onboarding means contacting RedStone for a solver key and building an Atom callback adapter.

## Parked

- CEX-DEX against HyperCore (A).
- HL vs Binance dislocation (E).
- LST mint-and-sell (−9 bp today).
- feUSD redemption (dormant until feUSD < $0.994).
- Bybit and OKX books (unmeasured from this connection; trading them from elsewhere is the owner's legal call).

Raw data and scripts live in the research worktree's `research_data/` (524 MB, not committed).
