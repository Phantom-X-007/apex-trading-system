"""Paper-only perp liquidation heatmaps and directional squeeze scores.

Each venue's quoted USD open interest is a modeled notional pool split by long
share and leverage weight. With maintenance margin max(1/(2L), 0.005), the
shock from mark is 1/L minus that margin. Buckets are cumulative and include
their boundary. A magnet is the largest cluster within 5%, with ties going to
the closer price. Prices and exposures are estimates from mark, with no fills
or venue-specific margin, fees or execution modeled.

The 0–100 heuristic gives each direction up to 30 points for signed funding
(10 bp/h), 25 for signed velocity (5 bp/h between hourly prints), 25 for OI
over 24-hour volume (0.5), and 20 for its excess share of the near-mark pool.
Crowding is weighted by the strongest directional input. Negative gamma
multiplies scores by 1.15 before the cap. The scores are uncalibrated.
Times are UTC epoch milliseconds for data availability. An undated fusion
entry and the previous hourly funding print are caller-supplied as-of inputs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import time
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Context, Decimal, InvalidOperation, localcontext
from pathlib import Path

from .fsutil import write_durable

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.liq_squeeze_radar.v1"

_CONTEXT = Context(prec=40)
_ZERO = Decimal(0)
_ONE = Decimal(1)
_HUNDRED = Decimal(100)
_MMR_FLOOR = Decimal("0.005")
_ASYMMETRY_CAP = Decimal(100)
_SHOCKS = (2, 5, 10, 15, 25)
_DEFAULT_TIERS = ((3, 10), (5, 15), (10, 25), (20, 20), (25, 15), (50, 15))


@dataclass(frozen=True)
class PerpMarketState:
    coin: str
    venue: str
    mark_px: Decimal
    oi_usd: Decimal
    volume_24h_usd: Decimal | None
    funding_1h: Decimal | None
    prev_funding_1h: Decimal | None
    long_share_pct: Decimal | None = None
    ts_ms: int | None = None
    max_leverage: Decimal = Decimal(50)


@dataclass(frozen=True)
class RadarConfig:
    tier_weights: tuple[tuple[int | Decimal | str, int | Decimal | str], ...] = _DEFAULT_TIERS
    max_age_ms: int = 300_000


def _decimal(value, field: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ValueError(f"{field} must be a finite decimal")
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"{field} must be a finite decimal") from exc
    # Leave ample headroom for products and ratios within the calculation context.
    if not number.is_finite() or (number and abs(number.adjusted()) > 999):
        raise ValueError(f"{field} must be a finite decimal within calculation range")
    return number if number else _ZERO


def _positive(value, field: str) -> Decimal:
    number = _decimal(value, field)
    if number <= 0:
        raise ValueError(f"{field} must be positive")
    return number


def _clock(value, field: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{field} must be a nonnegative integer")
    return value


def _fresh(ts_ms, now_ms: int, max_age_ms: int, source: str) -> int:
    timestamp = _clock(ts_ms, f"{source} timestamp")
    if timestamp > now_ms:
        raise ValueError(f"future {source} timestamp")
    if now_ms - timestamp > max_age_ms:
        raise ValueError(f"stale {source} timestamp")
    return timestamp


def _tiers(cfg: RadarConfig) -> list[tuple[Decimal, Decimal]]:
    _clock(cfg.max_age_ms, "max_age_ms")
    if not isinstance(cfg.tier_weights, (tuple, list)) or not cfg.tier_weights:
        raise ValueError("at least one leverage tier is required")
    tiers = {}
    for pair in cfg.tier_weights:
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            raise ValueError("leverage tier must be a (leverage, weight) pair")
        leverage = _decimal(pair[0], "tier leverage")
        if not 1 <= leverage < 200 or leverage in tiers:
            raise ValueError("tier leverage must be unique and in [1, 200)")
        tiers[leverage] = _positive(pair[1], "tier weight")
    return sorted(tiers.items())


def _market(market, now_ms: int, cfg: RadarConfig) -> PerpMarketState:
    if isinstance(market, Mapping):
        try:
            market = PerpMarketState(**market)
        except TypeError as exc:
            raise ValueError("invalid market fields") from exc
    if not isinstance(market, PerpMarketState):
        raise ValueError("market must be a PerpMarketState or mapping")
    if not all(isinstance(value, str) and value.strip() for value in (market.coin, market.venue)):
        raise ValueError("coin and venue must be nonempty strings")
    timestamp = _fresh(market.ts_ms, now_ms, cfg.max_age_ms, "market")
    share = None if market.long_share_pct is None else _decimal(market.long_share_pct, "long_share_pct")
    if share is not None and not 0 <= share <= 100:
        raise ValueError("long_share_pct must be in [0, 100]")
    cap = _decimal(market.max_leverage, "max_leverage")
    if cap < 1:
        raise ValueError("max_leverage must be at least 1")
    return PerpMarketState(
        market.coin.strip(), market.venue.strip(), _positive(market.mark_px, "mark_px"),
        _positive(market.oi_usd, "oi_usd"),
        None if market.volume_24h_usd is None else _positive(market.volume_24h_usd, "volume_24h_usd"),
        None if market.funding_1h is None else _decimal(market.funding_1h, "funding_1h"),
        None if market.prev_funding_1h is None else _decimal(market.prev_funding_1h, "prev_funding_1h"),
        share, timestamp, cap,
    )


def _clusters(market: PerpMarketState, tiers: list[tuple[Decimal, Decimal]]) -> dict:
    available = [(leverage, weight) for leverage, weight in tiers if leverage <= market.max_leverage]
    if not available:
        raise ValueError("no leverage tiers at or below max_leverage")
    share = market.long_share_pct
    if share is None:
        funding = market.funding_1h or _ZERO
        share = Decimal(50 + 10 * ((funding > 0) - (funding < 0)))
    longs = market.oi_usd * (share / 100)
    shorts = market.oi_usd - longs
    total_weight = sum(weight for _, weight in available)
    assigned_weight = assigned_long = assigned_short = _ZERO
    clusters = []
    for index, (leverage, raw_weight) in enumerate(available):
        weight = raw_weight / total_weight
        long_usd, short_usd = longs * weight, shorts * weight
        if index == len(available) - 1:
            weight = _ONE - assigned_weight
            long_usd, short_usd = longs - assigned_long, shorts - assigned_short
        if weight <= 0 or min(long_usd, short_usd) < 0:
            raise ValueError("leverage tier weights exceed calculation precision")
        assigned_weight += weight
        assigned_long += long_usd
        assigned_short += short_usd
        mmr = max(_ONE / (2 * leverage), _MMR_FLOOR)
        if mmr == _MMR_FLOOR:
            move_px = market.mark_px / leverage - market.mark_px * mmr
            move = _ONE / leverage - mmr
        else:
            move_px = market.mark_px / (2 * leverage)
            move = mmr
        long_px = min(market.mark_px - move_px, market.mark_px.next_minus())
        short_px = max(market.mark_px + move_px, market.mark_px.next_plus())
        clusters.append({
            "leverage": leverage, "weight": weight, "mmr": mmr, "shock_pct": move * 100,
            "long_liq_px": long_px, "short_liq_px": short_px,
            "long_liq_usd": long_usd, "short_liq_usd": short_usd,
        })

    def within(shock_pct):
        return [row for row in clusters if row["shock_pct"] <= shock_pct]

    buckets = [{
        "shock_pct": shock,
        "long_liq_usd": sum((row["long_liq_usd"] for row in within(shock)), _ZERO),
        "short_liq_usd": sum((row["short_liq_usd"] for row in within(shock)), _ZERO),
    } for shock in _SHOCKS]
    long_5, short_5 = buckets[1]["long_liq_usd"], buckets[1]["short_liq_usd"]
    # Both sides use the same positional weights. Compare the original weights
    # so rounding the final tier's remainder cannot break a tie.
    nearest_first = reversed(list(zip(available, clusters, strict=True)))
    leader = max(((weight, row) for (_, weight), row in nearest_first if row["shock_pct"] <= 5),
                 key=lambda pair: pair[0], default=None)

    def magnet(side):
        if leader is None:
            return None
        _, row = leader
        return row[f"{side}_liq_px"] if row[f"{side}_liq_usd"] else None

    ratio = short_5 / long_5 if long_5 else (_ASYMMETRY_CAP if short_5 else _ONE)
    return {
        "clusters": clusters, "shock_buckets": buckets,
        "long_share_pct": share, "long_share_estimated": market.long_share_pct is None,
        "long_liq_within_5pct_usd": long_5, "short_liq_within_5pct_usd": short_5,
        "top_long_cascade_magnet_px": magnet("long"), "top_short_squeeze_magnet_px": magnet("short"),
        "asymmetry_ratio_5pct": min(ratio, _ASYMMETRY_CAP),
    }


def estimate_liq_clusters(market: PerpMarketState | Mapping, now_ms: int, cfg: RadarConfig | None = None) -> dict:
    """Estimate prices and USD exposures with Decimal values."""
    cfg = cfg or RadarConfig()
    with localcontext(_CONTEXT):
        return _clusters(_market(market, _clock(now_ms, "now_ms"), cfg), _tiers(cfg))


def _fusion(gex_regime, oev_cliff_usd, zero_gamma_flip_px=None) -> dict:
    if gex_regime is not None and (not isinstance(gex_regime, str) or not gex_regime.strip()):
        raise ValueError("gex_regime must be a nonempty string")
    cliff = None if oev_cliff_usd is None else _decimal(oev_cliff_usd, "oev_cliff_usd")
    if cliff is not None and cliff < 0:
        raise ValueError("oev_cliff_usd must be nonnegative")
    return {
        "gex_regime": gex_regime, "gamma_amplified": gex_regime == "NEGATIVE_GAMMA_ACCEL",
        "oev_cliff_usd": cliff,
        "zero_gamma_flip_px": (None if zero_gamma_flip_px is None
                               else _positive(zero_gamma_flip_px, "zero_gamma_flip_px")),
    }


def _score(market: PerpMarketState, heatmap: dict, fusion: dict) -> dict:
    missing = [field for field in ("funding_1h", "prev_funding_1h", "volume_24h_usd")
               if getattr(market, field) is None]
    velocity = None if market.funding_1h is None or market.prev_funding_1h is None else (
        market.funding_1h - market.prev_funding_1h
    ) * 10_000
    ratio = None if market.volume_24h_usd is None else market.oi_usd / market.volume_24h_usd
    short = long = None
    regime = "INSUFFICIENT_DATA"
    if not missing:
        up = heatmap["short_liq_within_5pct_usd"]
        down = heatmap["long_liq_within_5pct_usd"]
        imbalance = (up - down) / (up + down) if up + down else _ZERO
        crowding = min(_ONE, 2 * ratio)
        amplifier = Decimal("1.15") if fusion["gamma_amplified"] else _ONE

        def direction(funding, acceleration, excess):
            funding = min(_ONE, max(_ZERO, funding * 1000))
            acceleration = min(_ONE, max(_ZERO, acceleration / 5))
            excess = max(_ZERO, excess)
            points = 30 * funding + 25 * acceleration + 20 * excess
            points += 25 * crowding * max(funding, acceleration, excess)
            return min(_HUNDRED, points * amplifier)

        short = direction(-market.funding_1h, -velocity, imbalance)
        long = direction(market.funding_1h, velocity, -imbalance)
        regime = "BALANCED"
        if max(short, long) >= 75:
            regime = "SHORT_SQUEEZE_IMMINENT" if short >= long else "LONG_CASCADE_RISK"
        elif max(short, long) >= 55:
            regime = "CROWDED_SHORT" if short >= long else "CROWDED_LONG"
    return {
        "funding_velocity_bp_h": velocity, "oi_to_vol_ratio": ratio,
        "short_squeeze_score": short, "long_cascade_score": long,
        "regime": regime, "missing_score_inputs": missing, **fusion,
    }


def score_squeeze_risk(
    market: PerpMarketState | Mapping, now_ms: int, cfg: RadarConfig | None = None, *,
    gex_regime: str | None = None, oev_cliff_usd: Decimal | None = None,
    zero_gamma_flip_px: Decimal | None = None,
) -> dict:
    """Return directional scores and contextual gamma and OEV readings."""
    cfg = cfg or RadarConfig()
    with localcontext(_CONTEXT):
        state = _market(market, _clock(now_ms, "now_ms"), cfg)
        return _score(state, _clusters(state, _tiers(cfg)), _fusion(gex_regime, oev_cliff_usd, zero_gamma_flip_px))


def _canonical(doc) -> str:
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _json_ready(value):
    if isinstance(value, Decimal):
        number = format(value, "f") if value else "0"
        return number.rstrip("0").rstrip(".") if "." in number else number
    if isinstance(value, dict):
        return {key: _json_ready(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_ready(item) for item in value]
    return value


def _digest(body: dict) -> str:
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


def _identity(raw) -> tuple[str, str]:
    values = (raw.get("coin"), raw.get("venue")) if isinstance(raw, Mapping) else (
        getattr(raw, "coin", None), getattr(raw, "venue", None),
    )
    coin, venue = (value.strip() if isinstance(value, str) else "" for value in values)
    return coin, venue


def build_liq_squeeze_snapshot(
    markets: Iterable[PerpMarketState | Mapping], now_ms: int, gex_by_asset: Mapping | None = None,
    cfg: RadarConfig | None = None,
) -> dict:
    """Build JSON-ready ranked venue rows with exact decimal strings and a content digest.

    Fusion rows by coin accept ``gex_regime`` (or ``regime``), ``oev_cliff_usd``,
    ``zero_gamma_flip_px`` and optional availability ``ts_ms``.
    """
    cfg = cfg or RadarConfig()
    now_ms = _clock(now_ms, "now_ms")
    tiers = _tiers(cfg)
    if gex_by_asset is None:
        gex_by_asset = {}
    if not isinstance(gex_by_asset, Mapping):
        raise ValueError("gex_by_asset must be a mapping")
    rows, rejections = [], []
    raw_markets = list(markets)
    counts = Counter(_identity(raw) for raw in raw_markets)
    with localcontext(_CONTEXT):
        for raw in raw_markets:
            coin, venue = _identity(raw)
            try:
                market = _market(raw, now_ms, cfg)
                if counts[coin, venue] > 1:
                    raise ValueError("duplicate coin and venue")
                heatmap = _clusters(market, tiers)
            except ValueError as exc:
                rejections.append({"coin": coin, "venue": venue, "reason": str(exc)})
                continue
            try:
                context = gex_by_asset.get(coin, {})
                if not isinstance(context, Mapping):
                    raise ValueError("fusion entry must be a mapping")
                if "ts_ms" in context:
                    _fresh(context["ts_ms"], now_ms, cfg.max_age_ms, "fusion")
                fusion = _fusion(context.get("gex_regime", context.get("regime")),
                                 context.get("oev_cliff_usd"), context.get("zero_gamma_flip_px"))
            except ValueError as exc:
                rejections.append({"coin": coin, "venue": venue, "reason": str(exc)})
                fusion = _fusion(None, None)
            rows.append({**vars(market), **heatmap, **_score(market, heatmap, fusion)})

        def rank(row):
            short, long = row["short_squeeze_score"], row["long_cascade_score"]
            return (Decimal(1) if short is None else -max(short, long), row["coin"], row["venue"])

        rows.sort(key=rank)
        rejections.sort(key=lambda row: (row["coin"], row["venue"], row["reason"]))
        scored = [row for row in rows if row["short_squeeze_score"] is not None]

        def top_coin(field):
            top = min(scored, key=lambda row: (-row[field], row["coin"], row["venue"]), default=None)
            return top["coin"] if top is not None else None

        summary = {
            "status": "NO_DATA" if not rows else "PARTIAL" if rejections or len(scored) < len(rows) else "OK",
            "markets_monitored": len(rows), "markets_scored": len(scored),
            "imminent_squeeze_count": sum(row["regime"] == "SHORT_SQUEEZE_IMMINENT" for row in rows),
            "long_cascade_count": sum(row["regime"] == "LONG_CASCADE_RISK" for row in rows),
            "top_short_squeeze_coin": top_coin("short_squeeze_score"),
            "top_long_cascade_coin": top_coin("long_cascade_score"),
            "total_liq_within_5pct_usd": sum(
                (row["short_liq_within_5pct_usd"] + row["long_liq_within_5pct_usd"] for row in rows), _ZERO,
            ),
            "rejections": len(rejections),
        }
        body = _json_ready({
            "schema": SCHEMA, "generated_ms": now_ms, "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE, "markets": rows, "summary": summary,
            "rejections": rejections,
        })
    return {**body, "snapshot_sha256": _digest(body)}


def verify_liq_squeeze_snapshot(snapshot: Mapping) -> bool:
    """Verify the schema and content digest of a JSON-ready snapshot."""
    if not isinstance(snapshot, Mapping) or snapshot.get("schema") != SCHEMA:
        return False
    body = dict(snapshot)
    expected = body.pop("snapshot_sha256", None)
    if not isinstance(expected, str):
        return False
    try:
        return _digest(body) == expected
    except (TypeError, ValueError, RecursionError):
        return False


def _telemetry_rows(value) -> list[Mapping]:
    return [row for row in value if isinstance(row, Mapping)] if isinstance(value, list) else []


def markets_from_telemetry_spine(telemetry_doc: Mapping, now_ms: int) -> list[PerpMarketState]:
    """Read fresh v1 Hyperliquid and HIP-3 rows that supply mark and USD OI.

    In v1, HIP-3 dislocation rows expose both. HL funding and basis rows need
    OI enrichment. Absent volume or funding history leaves a heatmap only.
    """
    now_ms = _clock(now_ms, "now_ms")
    cfg = RadarConfig()
    if not isinstance(telemetry_doc, Mapping) or telemetry_doc.get("schema") != "apex.telemetry_spine.v1":
        return []
    try:
        generated = _fresh(telemetry_doc.get("generated_ms"), now_ms, cfg.max_age_ms, "telemetry")
    except ValueError:
        return []

    def timestamp(row):
        return _fresh(row.get("ts_ms", generated), generated, cfg.max_age_ms, "telemetry row")

    funding = {}
    for row in _telemetry_rows(telemetry_doc.get("funding_spreads")):
        coin = row.get("coin")
        if isinstance(coin, str):
            funding.setdefault(coin, []).append(row)

    hip3 = telemetry_doc.get("hip3_dislocations")
    basis = _telemetry_rows(telemetry_doc.get("basis_adjusted_spreads"))
    basis_coins = {row["coin"] for row in basis if isinstance(row.get("coin"), str)}
    hl_rows = basis + [rows[0] for coin, rows in funding.items() if len(rows) == 1 and coin not in basis_coins]
    hip3_rows = _telemetry_rows(hip3.get("markets")) if isinstance(hip3, Mapping) else []
    states = []
    for rows, is_hip3 in ((hl_rows, False), (hip3_rows, True)):
        for row in rows:
            coin, dex = row.get("coin"), row.get("dex")
            if not isinstance(coin, str) or (is_hip3 and (not isinstance(dex, str) or not dex.strip())):
                continue
            try:
                ts_ms = timestamp(row)
                related = funding.get(coin, []) if not is_hip3 else []
                data = row
                if len(related) == 1 and related[0] is not row:
                    try:
                        funding_ts = _fresh(timestamp(related[0]), now_ms, cfg.max_age_ms, "funding row")
                    except ValueError:
                        pass
                    else:
                        ts_ms = min(ts_ms, funding_ts)
                        data = {**related[0], **row}
                raw = PerpMarketState(
                    coin, f"hip3:{dex.strip()}" if is_hip3 else "hyperliquid",
                    data.get("mark_px", data.get("hl_mark_usdc")), data.get("oi_usd"),
                    data.get("volume_24h_usd"), data.get("funding_1h", data.get("hl_rate_1h")),
                    data.get("prev_funding_1h"), data.get("long_share_pct"), ts_ms,
                    data.get("max_leverage", Decimal(50)),
                )
                states.append(_market(raw, now_ms, cfg))
            except ValueError:
                continue
    return sorted(states, key=lambda market: (market.coin, market.venue))


def squeeze_digest_series(frames: Iterable[Mapping], cfg: RadarConfig | None = None) -> list[int]:
    """Hash each independent ``now_ms``, ``markets``, optional ``gex_by_asset`` frame."""
    digests = []
    for frame in frames:
        try:
            snapshot = build_liq_squeeze_snapshot(frame["markets"], frame["now_ms"], frame.get("gex_by_asset"), cfg)
        except (KeyError, TypeError, ValueError):
            # The replay harness deliberately perturbs future frames, including timestamps.
            digests.append(-1)
        else:
            digests.append(int(snapshot["snapshot_sha256"], 16))
    return digests


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--offline-sample", action="store_true", help="use synthetic market data")
    source.add_argument("--telemetry", type=Path, help="read an existing local telemetry spine JSON file")
    parser.add_argument("--out", type=Path, help="write the snapshot atomically")
    args = parser.parse_args(argv)
    if args.offline_sample:
        now_ms = 1_795_651_200_000
        markets = [
            PerpMarketState("BTC", "hyperliquid", Decimal(96_000), Decimal(500_000_000), Decimal(800_000_000),
                            Decimal("-0.0011"), Decimal("-0.0006"), ts_ms=now_ms),
            PerpMarketState("ETH", "binance", Decimal(3500), Decimal(200_000_000), Decimal(300_000_000),
                            Decimal("0.001"), Decimal("0.0004"), ts_ms=now_ms),
        ]
    else:
        try:
            with args.telemetry.open(encoding="utf-8") as stream:
                telemetry = json.load(stream, parse_float=Decimal, parse_constant=Decimal)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        now_ms = time.time_ns() // 1_000_000
        markets = markets_from_telemetry_spine(telemetry, now_ms)
    body = _canonical(build_liq_squeeze_snapshot(markets, now_ms))
    if args.out is not None:
        write_durable(args.out, body + "\n", backup=False)
    print(body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
