# Production re-score and architecture, 2026-11-26

The owner asked: what are the measured routes worth if APEX stops running on the PC and runs in production instead (co-located servers, a private Hyperliquid node, all four venues reachable)?

| Document | Contents |
|---|---|
| [ARCHITECTURE.md](ARCHITECTURE.md) | Where each venue is hosted (all four are now in AWS Tokyo), RTTs, the private HL node, order paths, rate limits, key custody, failover, kill switches, cost (≈ $1.7–1.9k/month) and the mapping to existing APEX pieces |
| [RESCORE.md](RESCORE.md) | Every measured route, PC vs production, on a 1–100 ms latency grid with reachable fee tiers. Track E is re-aligned on venue clocks; track D is re-measured on settled funding, out of sample. |
| [COLLECTORS.md](COLLECTORS.md) | The server-side tape collector: what it records, the site guard, how to run it |

## What changes

- **Liquidations (F)** move from $0 to about **$46–92/day** on normal days, with lumpy crash upside.
- **HyperEVM atomic arbitrage (C)** moves from $0 to about **$15–34/day** with pool expansion.
- In both cases a private node buys admission to block N+1. Within it, burned priority fees decide who wins, not milliseconds.
- **The persistence-filtered HL–Binance funding switch (D)** is **dropped**: it lost money out of sample (Oct 2026: −1.6 % / −0.2 % APR).
- A **static short-HL / long-Binance perp premium** is new: +3.4–3.9 % APR out of sample, ≈ $10–15/day per $100k. It belongs as a paper sleeve next to the carry book.

## What does not change

- **HL vs Binance dislocations (E)** stay a skip. Re-aligned on venue clocks, half the PC-visible dislocations disappear (338 → 170 runs/h over 4 bp). Under strict fills the rest is about $0, and HL's 0.2 s order round trip is a floor.
- **CEX-DEX against HyperCore pools (A)** stays a skip: ≤ $5/day at reachable fee tiers.
- **The carry book (D)** is unchanged. It is the largest steady route ($17–29/day per $100k) and the PC already executes it. The server's value there is uptime and exchange-side safety.

## Code, tests, data

| What | Where |
|---|---|
| Code | `apex/strategies/production_rescore/`: `fill_model`, `e_realign`, `funding`, `rescore`, `venue_tape` |
| Scripts | `scripts/production_rescore_funding.py`, `scripts/collect_venue_tape.py` |
| Tests | `tests/test_production_rescore.py`, `tests/test_venue_tape.py`: offline, no network |

**Reproduce:**

```bash
python -m apex.strategies.production_rescore.e_realign <research_data>/E_cross_venue/raw   # ~3 min
python scripts/production_rescore_funding.py                                              # HL + data.binance.vision, cached
```

Outputs go to `reports/production/` and the caches to `data/production/`. Both are gitignored. The PC research data in `research_data/` was only read.
