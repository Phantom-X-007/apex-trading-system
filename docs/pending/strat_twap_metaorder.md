# DRAFT registration: `twap_metaorder` — Hyperliquid Declared-TWAP Flow & Post-Completion Reversion

Status: **DRAFT registration only. Not merged into `docs/HL_EDGE.md`, trial count unchanged (310), not run on real data.**

## Mechanism & Counterparty
- Hyperliquid publicly broadcasts on-chain TWAP declarations (`twap_lifecycle`, recorded by APEX's `fwd_desk`).
- Forced counterparty: protocol TWAP slicers execute mechanical fixed-size slices every 30 s regardless of temporary price impact.
- Leg A (Active Flow): when remaining active TWAP notional >= 0.5% of 24h ADV with >= 30 min remaining, align until completion.
- Leg B (Post-Completion Grossman-Miller Reversion): when a completed TWAP >= 1.0% of 24h ADV pushed price >= 1.0 sigma (4h vol) in the TWAP's direction during execution, fade for 4 hours post-completion.
- Strict causality: every declaration visible only after `recv_ms + 5 s`; completion visible only after `end_ms + 5 s`.

## Rules, Controls & Pass Bar
- Engine: `apex/strategies/twap_metaorder.py`.
- Data: forward-only on `twap_lifecycle` + `data/live_hl` once `fwd_desk` starvation (`E13`/`Y05`) is fixed and >= 60 distinct TWAP events accrue (no peeking before count >= 60).
- Controls: 200 random-side draws on the same event timestamps + 200 non-TWAP calm hours from the same months.
- Costs: 4.5 bp taker + 6.0 bp slippage + hourly funding; double-cost check (`cost_mult=2.0`) and 1-bar-late check must stay > 0.
- Pass bar: >= 60 events, mean net/event > 0 with t >= 2.0, above both controls + 2 sd, max DD < 10%.
- One cluster, one trial when registered.
