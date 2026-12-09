"""Assemble the ranked census from measured results (run on public data) and the prior measurements it cites.

Rank key: what APEX can capture per day at a realistic win rate, at the capital or capacity stated in the row. A pool that scales with
capital is ranked at $1M deployed (or its capacity, if smaller). Every row carries `status` (verified / not verified / could not check)
for the claim as it is used here. A cited row was measured earlier by another study and was not re-run on 2026-12-09.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional


@dataclass
class Row:
    pool: str
    market_usd_day: str          # the whole pool, every participant
    who_takes_it: str            # competition, as measured
    apex_usd_day: float          # rank key: realistic APEX capture per day (see `basis`)
    basis: str                   # capital or capacity the rank key assumes
    our_edge: str
    built: str                   # what exists in APEX today
    status: str                  # verified | not verified | could not check
    source: str
    notes: List[str] = field(default_factory=list)


def rows(m: Dict[str, object]) -> List[Row]:
    """m: the dict `run` writes (measured figures). Missing keys raise: a census row is never filled from memory."""
    hl, hip3, hlp, liq = m["hl_funding"], m["hip3_funding"], m["hlp"], m["hlp_liquidators"]
    r1, r2, r4, r5, r6 = m["r1"], m["r2"], m["r4"], m["r5"], m["r6"]
    carry_per_100k = 30.0  # research D / production re-score (2026-11-26), cited
    out = [
        Row("HL main-dex funding stream to hedged shorts",
            f"${hl['net_usd_day']:,.0f} net / ${hl['gross_usd_day']:,.0f} gross a day (longs to shorts)",
            f"every short; {hl['floor_share']:.0%} of coin-hours sit at the 0.00125 %/h floor, so hedged-short capital "
            "(basis funds, HLP) earns about 11 %/yr", carry_per_100k * 10, "$1M deployed at ~$30/day per $100k (cited carry yield)",
            "none needed: pro rata by capital; the hedge leg (HL spot HYPE/UBTC, Binance spot) is the constraint",
            "carry book CC_HL / CC_BX on paper (PR #142), testnet pair executor apex/carry_exec (Lane B); $0 live",
            "verified (pool); not verified (yield, cited)", "HL fundingHistory 30 d x current OI; research D"),
        Row("HLP: HyperCore backstop liquidations + MM, pro rata",
            f"${hlp['usd_day_12m']:,.0f}/day trailing 12 m (${hlp['usd_day_6m']:,.0f} last 6 m) on ${hlp['tvl_usd']/1e6:,.0f}M TVL",
            "every depositor pro rata; no race; 0 % leader commission", hlp["usd_day_per_100k_12m"] * 10,
            f"$1M deposited ({1e6 / hlp['tvl_usd']:.1%} of TVL) at the trailing-12-month rate",
            "none needed; the 4-day lockup and crash drawdowns are the cost",
            "this PR: apex/pool_census/hlp.py (replay + plan); Lane B disarmed deposit path in its own PR",
            "verified", "vaultDetails HLP parent; 100 largest depositors cross-checked"),
        Row("HyperCore Liquidator vaults (inside HLP)",
            f"${liq['net_usd_30d']:,.0f} in the 30 days to 2026-12-09 (crash month); ${liq['all_time_usd']/1e6:,.1f}M all-time",
            "HLP only: the backstop goes to its Liquidator vaults; third parties cannot bid at any latency", 0.0,
            "reachable only through HLP (row above)", "none", "n/a", "verified", "vaultDetails children"),
        Row("HIP-3 cross-dex crossed books (21 names on xyz + io/para), taker-taker R1",
            f"{r1['episodes']:,} crossing episodes in {r1['days']:.1f} recorded days",
            f"closed within minutes (median replay hold {r1['base']['median_hold_h'] * 60:.1f} min; median size ${r1['base']['median_notional']:,.0f})",
            r1["usd_day"] if r1["passes"] else 0.0,
            f"fails its bar; base read ${r1['usd_day']:,.0f}/day at top-of-book size, 300 ms", "growth-mode 0.9 bp fees; HL-native, reachable from this PC",
            "registered twin rules on the full-rate tape (HL_EDGE 104); R1 not built", "verified (fails bar: 2x fees "
            f"${r1['double_fee_pnl']:,.0f}, 1 s ${r1['late_pnl']:,.0f})", "full-rate recorder BBO tape"),
        Row("HIP-3 funding stream (xyz/io/para)",
            f"${hip3['net_usd_day']:,.0f} net / ${hip3['gross_usd_day']:,.0f} gross a day; OI ${hip3['oi_usd']/1e9:,.2f}B",
            "the receiving side, unhedged or hedged on CEX TradFi perps", max(r4["net_usd_day"], r6["usd_day"], 0.0),
            "R4 (CEX hedge) and R6 (HL spot hedge) both fail", "none found", "none", "verified", "HL fundingHistory 30 d"),
        Row("Cross-venue perp funding spread HL vs Bybit / OKX / Binance (R2)",
            f"${r2['pool_usd_day']:,.0f}/day at 1 % of HL OI (perfect hindsight)",
            "transient: a 72 h persistence rule loses one day late and at double cost", r2["net_usd_day"] if r2["passes"] else 0.0,
            f"fails its bar; base read ${r2['net_usd_day']:,.0f}/day on 1 % of HL OI (~$55M notional)", "none", "paper engine apex/fund/cross_venue_funding_arb_engine.py",
            "verified (fails)", "HL, Bybit, OKX, data.binance.vision"),
        Row("HIP-3 vs CEX TradFi perp funding spread (R4)", f"${r4['pool_usd_day']:,.0f}/day at 1 % of OI (hindsight)",
            "transient", max(r4["net_usd_day"], 0.0), "1 % OI", "none", "none", "verified (fails)", "HL, Bybit, OKX"),
        Row("HL-internal funding spread: xyz:GOLD vs PAXG, twins (R5)", f"${r5['pool_usd_day']:,.0f}/day at 5 % OI (hindsight)",
            "transient", max(r5["net_usd_day"], 0.0), "5 % of the smaller listing's OI", "none", "none", "verified (fails)", "HL"),
        Row("HL-only spot hedge carry: UZEC, HXMR, USOL, UETH, XAUT0, NVDAX (R6)", "funding on ZEC/XMR/gold/NVDA perps",
            "HL spot books are thin (HXMR 168 bp impact at $100k; XAUT0 $8k deep)", max(r6["usd_day"], 0.0), "$100k per pair or 5 % of volume",
            "none", "CC_HL holds HYPE/UBTC only", "verified (fails)", "HL candles, l2Book"),
    ]
    out += CITED
    return sorted(out, key=lambda r: -r.apex_usd_day)


RANK_RULE = ("A rule that fails its registered bar ranks at $0: it has no realistic win rate yet. Its base read stays in the row.")


CITED: List[Row] = [
    Row("HyperEVM atomic DEX-DEX arb", "$1.28k gross / $0.82k net a day, ~70 bots", "top 3 take 79 %", 25.0, "kit v2.1, measured reachable $15-34",
        "none vs incumbents; priority-fee bid policy", "sealed MEV kit v2.1 (disarmed)", "not verified (cited 2026-11-26)",
        "docs/research/mev/C_competitor_census.md"),
    Row("HyperEVM <-> HyperCore hedged arb", "public claim $20-50k/day (2025, self-reported)", "Wintermute and one bot", 5.0, "inventory on Core",
        "none", "none", "not verified (cited: 0 of 1,792 samples profitable)", "docs/research/mev/A_core_evm_dislocations.md"),
    Row("HL vs Binance spot price gaps", "windows < 200 ms net of USDC/USDT", "co-located takers", 0.0, "250 ms+", "none", "none",
        "not verified (cited)", "docs/research/mev/E_cross_venue_dislocations.md"),
    Row("Solana atomic / long-tail arb", "inferred $55-75k/day net (from Jito tips)", "top address ~12 % (2025); stake + shreds win", 75.0,
        "with $2-6k/month infra", "none today", "sol_jito_bot (disarmed)", "could not check (inference, no 2026 measurement)",
        "profit-ceiling report 2026-12-09 (session notes)"),
    Row("Sui DEX arb", "$18k/day (Oct 2024, second-hand)", "8-15 searchers (vendor claim)", 100.0, "full node near validators",
        "fewer competitors, if true", "sui_mev_bot wired W68-T2 (disarmed)", "could not check", "stakin.com via the same report"),
    Row("Base cyclic arb (post-Denim)", "$24.9k/day Jan-Aug 2026 (Bitquery)", "2 searchers > 80 % of spam", 10.0, "node near sequencer",
        "none", "none", "could not check (pre-Denim figure)", "Bitquery via the same report"),
]

EXCLUDED = [
    "Lending liquidations and OEV auctions (Aave, Morpho, Compound v3, Kamino, Chainlink SVR/Atlas): the other orchestrator's lane, PRs #830-#844.",
    "Sandwiching, front-running user orders or public TWAPs, and pushing any oracle or its source markets: hard line 1, never built.",
]


def markdown(rs: List[Row]) -> str:
    head = ("| # | Pool | Whole pool | Who takes it (competition) | APEX $/day | At | Our edge | Built in APEX | Claim |\n"
            "|---|---|---|---|---|---|---|---|---|\n")
    body = "".join(
        f"| {i} | {r.pool} | {r.market_usd_day} | {r.who_takes_it} | {r.apex_usd_day:,.0f} | {r.basis} | {r.our_edge} | {r.built} | {r.status} |\n"
        for i, r in enumerate(rs, 1))
    return head + body + "\n" + RANK_RULE + "\n\nExcluded:\n" + "".join(f"- {e}\n" for e in EXCLUDED)


def as_json(rs: List[Row]) -> List[Dict[str, object]]:
    return [asdict(r) for r in rs]
