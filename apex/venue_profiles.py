"""One profile per venue: how carry is charged, when, what trading costs, and what APEX can do there today (APEX 2.0 phase 1).

Why (audit 2026-11-20, findings 9 and 10): APEX's Venue interface knew only Hyperliquid, and research treated funding as hourly everywhere.
Binance settles at 00:00, 08:00 and 16:00 UTC by default, some symbols every 4 h, and every 1 h after a rate hits its cap; IC Markets
charges an overnight swap per lot, three nights on one weekday. A cross-venue book costed on one clock is wrong, so every venue's own
clock lives here, and every study and adapter reads it from here.

Facts are marked: `verified` names the published page a field was checked against; anything else is the venue's public base tier as known
on 2026-11-20 and must be confirmed in the account before money moves (`unverified()` lists them). Nothing here sends an order.

    python -m apex.venue_profiles          the table, and what is unverified
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Mapping, Optional, Tuple

FUNDING, SWAP, NONE = "funding", "swap", "none"
ORDER_LIVE, ORDER_TESTNET, ORDER_PAPER, ORDER_NONE = "live", "testnet", "paper", "none"


@dataclass(frozen=True)
class VenueProfile:
    name: str
    label: str
    kinds: Tuple[str, ...]                 # perp, spot, future, option, cfd, dex
    carry: str                             # FUNDING, SWAP or NONE
    interval_h: Optional[int]              # default carry interval in hours (FUNDING); None for SWAP and NONE
    anchor_h: int = 0                      # UTC hour the funding clock is anchored to (settlements at anchor + k * interval)
    taker_bp: float = 0.0                  # base tier, per side
    maker_bp: float = 0.0
    hours: str = "24/7"                    # "24/7" or "market"
    order_path: str = ORDER_NONE           # what APEX can do there today
    triple_swap_weekday: Optional[int] = None    # SWAP: the weekday (Mon=0) charged three nights
    swap_hour_utc: Optional[int] = None    # SWAP: the UTC hour of the daily rollover (broker server midnight), in northern winter
    swap_local: Optional[Tuple[str, int]] = None   # SWAP: (time zone, hour) of the rollover when it follows a clock that changes for summer
    commission_per_lot_side: Optional[float] = None   # CFD: account-currency commission per standard lot per side
    lot_units: Optional[float] = None      # CFD: base-currency units in one standard lot
    # Audit V12: multi-venue adapter & OMS spine metadata (venues_blindspots.md §3.3)
    contract_unit: str = "coin"            # coin, contract_ctVal, inverse_usd, share_usd, lot
    margin_currency: str = "USDC"          # USDC, USDT, BTC/ETH, USD, SOL
    carry_kind: str = ""                   # discrete, continuous, swap, expiry, none
    cloid_alphabet: str = ""               # regex pattern for valid client order IDs (empty = server-assigned / unsupported)
    cloid_max_len: Optional[int] = None    # maximum client order ID length
    cloid_uniqueness: str = "unknown"      # open_only, account, unverified, none, tx_sig
    rate_limit_model: str = ""             # brief description of venue throttling model
    testnet_url: Optional[str] = None      # public testnet/demo endpoint when documented
    key_policy: str = ""                   # custody/withdrawal/IP-allowlist requirement
    verified: Mapping[str, str] = field(default_factory=dict)    # field -> URL it was checked against
    notes: str = ""


BINANCE_FAQ = "https://www.binance.com/en/support/faq/introduction-to-binance-futures-funding-rates-360033525031"
BINANCE_2025 = "https://www.binance.com/en/support/announcement/3243c81a35bd4f0c86a37315c3dc96cc"
ICM_COSTS = "https://www.icmarkets.eu/en/trading-pricing/trading-costs"
ICM_FX = "https://www.icmarkets.com/global/en/start-forex-trading"

DERIBIT_FEES = "https://www.deribit.com/kb/fees"
DERIBIT_FUNDING = "https://www.deribit.com/kb/perpetual"

PROFILES: Dict[str, VenueProfile] = {p.name: p for p in (
    VenueProfile("hyperliquid", "Hyperliquid", ("perp", "spot"), FUNDING, 1, taker_bp=4.5, maker_bp=1.5, order_path=ORDER_LIVE,
                 contract_unit="coin", margin_currency="USDC", carry_kind="discrete",
                 cloid_alphabet=r"^0x[0-9a-f]{32}$", cloid_max_len=34, cloid_uniqueness="unverified",
                 rate_limit_model="1200 info weight/min per IP + address action limit",
                 testnet_url="https://api.hyperliquid-testnet.xyz",
                 key_policy="API wallet (no withdraw; note agentSendAsset/cDeposit2 can move collateral across own dex/staking)",
                 notes="Funding every hour. Builder (HIP-3) markets carry their own fees and growth modes. Mainnet pilot armed by the owner only."),
    VenueProfile("binance", "Binance USD-M", ("perp", "spot", "future", "option"), FUNDING, 8, taker_bp=5.0, maker_bp=2.0, order_path=ORDER_NONE,
                 contract_unit="coin", margin_currency="USDT", carry_kind="discrete",
                 cloid_alphabet=r"^[\.A-Z:/a-z0-9_-]{1,36}$", cloid_max_len=36, cloid_uniqueness="open_only",
                 rate_limit_model="per-IP request weight + per-account order count (429 -> 418 IP ban)",
                 testnet_url="https://testnet.binancefuture.com",
                 key_policy="trading-only API key, withdrawals OFF, IP allow-list required",
                 verified={"interval_h": BINANCE_FAQ, "anchor_h": BINANCE_FAQ},
                 notes="Settles 00:00, 08:00, 16:00 UTC by default; some symbols every 4 h; every 1 h after a settlement at the cap or floor "
                       f"({BINANCE_2025}). Read the symbol's interval from GET /fapi/v1/fundingInfo before trusting the default."),
    VenueProfile("okx", "OKX", ("perp", "spot", "future", "option"), FUNDING, 8, taker_bp=5.0, maker_bp=2.0, order_path=ORDER_NONE,
                 contract_unit="contract_ctVal", margin_currency="USDT", carry_kind="discrete",
                 cloid_alphabet=r"^[A-Za-z0-9]{1,32}$", cloid_max_len=32, cloid_uniqueness="open_only",
                 rate_limit_model="per-endpoint & per-instrument scope (read headers per endpoint)",
                 testnet_url="https://www.okx.com",
                 key_policy="sub-account trade key, withdrawals OFF, IP allow-list (unpinned keys expire after 14d idle)",
                 notes="Default 8 h; confirm per instrument. Swaps size in contracts of ctVal. Never read from this PC yet (DNS failures, 2026-11-19)."),
    VenueProfile("bybit", "Bybit", ("perp", "spot", "option"), FUNDING, 8, taker_bp=5.5, maker_bp=2.0, order_path=ORDER_NONE,
                 contract_unit="coin", margin_currency="USDT", carry_kind="discrete",
                 cloid_alphabet=r"^[A-Za-z0-9_-]{1,36}$", cloid_max_len=36, cloid_uniqueness="account",
                 rate_limit_model="600 req/5s per IP + 10 create-order/s per UID (X-Bapi-Limit-*)",
                 testnet_url="https://api-testnet.bybit.com",
                 key_policy="Unified Trading Account key, withdrawals OFF, IP allow-list",
                 notes="Default 8 h; some symbols shorter. Confirm per instrument."),
    VenueProfile("deribit", "Deribit", ("perp", "future", "option"), FUNDING, 8, taker_bp=3.5, maker_bp=1.5, order_path=ORDER_NONE,
                 contract_unit="inverse_usd", margin_currency="BTC/ETH", carry_kind="continuous",
                 cloid_alphabet=r"^[A-Za-z0-9_-]{1,64}$", cloid_max_len=64, cloid_uniqueness="none",
                 rate_limit_model="credit pool per sub-account (10028 terminates session)",
                 testnet_url="https://test.deribit.com",
                 key_policy="sub-account scoped API key, withdrawals OFF, IP allow-list",
                 verified={"taker_bp": DERIBIT_FEES, "maker_bp": DERIBIT_FEES, "carry": DERIBIT_FUNDING},
                 notes="Audit V09: BTC/ETH perp base tier is 1.5 bp maker / 3.5 bp taker (0% maker / 5 bp taker is outdated). "
                       "Perp funding accrues continuously every second (8 h reference rate, 08:00 UTC daily settlement; inverse coin-margined). "
                       "Options fee is 3 bp of underlying capped at 12.5% of option premium."),
    VenueProfile("icmarkets", "IC Markets (MT5, Raw Spread)", ("cfd",), SWAP, None, hours="market", order_path=ORDER_NONE,
                 triple_swap_weekday=2, swap_hour_utc=22, swap_local=("America/New_York", 17), commission_per_lot_side=3.5, lot_units=100_000.0,
                 contract_unit="lot", margin_currency="USD", carry_kind="swap",
                 cloid_alphabet="", cloid_max_len=None, cloid_uniqueness="none",
                 rate_limit_model="local MT5 terminal IPC (single session)",
                 key_policy="MT5 investor/read-only password; trading remains disabled by owner rule",
                 verified={"commission_per_lot_side": ICM_FX, "carry": ICM_COSTS},
                 notes="FX and metals pay commission plus the raw spread; swaps are per lot, long and short differ, read from the terminal. "
                       "Triple-swap weekday and rollover hour are the usual FX convention; confirm per symbol in MT5 (indices and energies differ). "
                       "MT5 access is read-only today."),
    VenueProfile("polymarket", "Polymarket (CLOB)", ("outcome",), NONE, None, taker_bp=0.0, maker_bp=0.0, order_path=ORDER_NONE,
                 contract_unit="share_usd", margin_currency="USDC", carry_kind="expiry",
                 cloid_alphabet="", cloid_max_len=None, cloid_uniqueness="none",
                 rate_limit_model="L2 API key + 5s heartbeat dead-man (10s cancels open orders)",
                 key_policy="dedicated hot Polygon signer wallet holding allotted capital only; geoblock NOT worked around (HL_EDGE 17)",
                 notes="Outcome shares settle to $0/$1 at expiry. Orders carry server-assigned IDs (lookup by signed salt before resend). Eligibility requires counsel (V11)."),
    VenueProfile("kalshi", "Kalshi", ("outcome",), NONE, None, hours="24/7", taker_bp=0.0, maker_bp=0.0, order_path=ORDER_NONE,
                 contract_unit="share_usd", margin_currency="USD", carry_kind="expiry",
                 cloid_alphabet=r"^[A-Za-z0-9_-]{1,64}$", cloid_max_len=64, cloid_uniqueness="unverified",
                 rate_limit_model="RSA-PSS signed REST (confirm tier limits)",
                 testnet_url="https://demo-api.kalshi.co",
                 key_policy="RSA-PSS API key; entity/residence eligibility requires counsel (V11)",
                 notes="Event contracts priced in integer cents (1-99c). Fees are schedule-based per contract; confirm eligibility before any live use."),
    VenueProfile("solana_dex", "Solana DEXs (Jupiter routing)", ("dex",), NONE, None, order_path=ORDER_NONE,
                 contract_unit="coin", margin_currency="SOL", carry_kind="none",
                 cloid_alphabet="", cloid_max_len=None, cloid_uniqueness="tx_sig",
                 rate_limit_model="RPC + priority fee / Jito tip",
                 key_policy="hot Solana keypair IS full custody (no withdraw-off); paper only",
                 notes="Pool fees vary by pool; priority fees and slippage dominate small trades. Paper only until the meme book is registered."),
)}


def profile(name: str) -> VenueProfile:
    try:
        return PROFILES[name]
    except KeyError:
        raise KeyError(f"unknown venue {name!r}; known: {', '.join(sorted(PROFILES))}") from None


def _utc(t: datetime) -> datetime:
    return t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t.astimezone(timezone.utc)


def settlements(name: str, start: datetime, end: datetime, interval_h: Optional[int] = None) -> List[datetime]:
    """Every UTC time in [start, end) at which the venue charges carry on a held position.
    interval_h: the symbol's own funding interval when it differs from the venue default (Binance: 4 h or 1 h symbols).
    SWAP venues: one rollover a calendar day at swap_hour_utc, Saturday and Sunday rollovers skipped (the triple-swap weekday carries them)."""
    p = profile(name)
    s, e = _utc(start), _utc(end)
    out: List[datetime] = []
    if p.carry == FUNDING:
        k = int(interval_h or p.interval_h or 0)
        if k <= 0 or 24 % k:
            raise ValueError(f"{name}: a funding interval must divide 24 hours, got {k}")
        t = s.replace(minute=0, second=0, microsecond=0)
        while (t.hour - p.anchor_h) % k or t < s:
            t += timedelta(hours=1)
        while t < e:
            out.append(t)
            t += timedelta(hours=k)
    elif p.carry == SWAP and p.swap_local:
        # Server midnight is 17:00 in New York (GMT+2 in winter, GMT+3 in summer): 22:00 UTC in winter, 21:00 UTC from March to November.
        import pandas as pd
        tz, hour = p.swap_local
        d = (pd.Timestamp(s).tz_convert(tz) - pd.Timedelta(days=1)).normalize()
        while True:
            local = pd.Timestamp(d.year, d.month, d.day, hour).tz_localize(tz)
            t = local.tz_convert("UTC").to_pydatetime()
            if t >= e:
                break
            if t >= s and local.weekday() < 5:
                out.append(t)
            d += pd.Timedelta(days=1)
    elif p.carry == SWAP:
        t = s.replace(hour=p.swap_hour_utc or 0, minute=0, second=0, microsecond=0)
        if t < s:
            t += timedelta(days=1)
        while t < e:
            if t.weekday() < 5:
                out.append(t)
            t += timedelta(days=1)
    return out


def swap_nights(name: str, at: datetime) -> int:
    """Nights charged at one SWAP rollover: 3 on the triple-swap weekday, else 1, 0 at a weekend rollover."""
    p = profile(name)
    if p.carry != SWAP:
        raise ValueError(f"{name} charges no swap")
    if p.swap_local:
        import pandas as pd
        d = pd.Timestamp(_utc(at)).tz_convert(p.swap_local[0]).weekday()     # the rollover's own day, in the clock it follows
    else:
        d = _utc(at).weekday()
    return 0 if d >= 5 else 3 if d == p.triple_swap_weekday else 1


def annualised(rate: float, interval_h: float) -> float:
    """A rate paid every interval_h hours, as a simple yearly rate (365 days)."""
    return float(rate) * (24.0 / float(interval_h)) * 365.0


def funding_gap(rate_a: float, interval_a_h: float, rate_b: float, interval_b_h: float) -> float:
    """Yearly carry of short A / long B, with each venue's rate on its own clock: what the hedged pair earns before costs.
    Positive: shorting A and buying B is paid. Comparing raw rates across venues with different intervals is the mistake this prevents."""
    return annualised(rate_a, interval_a_h) - annualised(rate_b, interval_b_h)


def round_trip_bp(name: str, maker: bool = False) -> float:
    p = profile(name)
    return 2.0 * (p.maker_bp if maker else p.taker_bp)


def cfd_commission_bp(name: str, price_usd_per_base: float) -> float:
    """CFD commission per side in basis points of notional: commission per lot / (lot units x price) x 10,000.
    EURUSD at 1.10 on IC Markets Raw Spread: 3.50 / 110,000 x 10,000 = 0.32 bp a side, before the spread."""
    p = profile(name)
    if p.commission_per_lot_side is None or not p.lot_units:
        raise ValueError(f"{name} has no per-lot commission")
    return p.commission_per_lot_side / (p.lot_units * float(price_usd_per_base)) * 1e4


def unverified(name: str) -> List[str]:
    """Fields of a profile not checked against a published page: confirm them in the account before money moves."""
    p = profile(name)
    keys = ["interval_h", "anchor_h", "taker_bp", "maker_bp"] if p.carry == FUNDING else ["taker_bp", "maker_bp"]
    if p.carry == SWAP:
        keys = ["triple_swap_weekday", "swap_hour_utc", "swap_local", "commission_per_lot_side", "carry"]
    return [k for k in keys if k not in p.verified]


def main() -> int:
    for p in PROFILES.values():
        clock = f"every {p.interval_h} h" if p.carry == FUNDING else "daily swap" if p.carry == SWAP else "none"
        print(f"{p.label:32s} {p.carry:8s} {clock:12s} taker {p.taker_bp:4.1f} bp  orders: {p.order_path:8s} unverified: {', '.join(unverified(p.name)) or '-'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
