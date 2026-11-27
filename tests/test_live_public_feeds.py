"""Offline tests for the read-only public feed adapters (apex/live_public_feeds.py). Zero sockets:
every network call goes through a fake transport, and the default transport's opener is replaced."""
import ast
import gzip
import hashlib
import json
import urllib.error
import urllib.request
from datetime import datetime, timezone
from decimal import Context, Decimal, localcontext
from pathlib import Path

import pytest

from apex import funding_basis_engine as funding
from apex import liq_squeeze_radar as squeeze
from apex import live_public_feeds as lpf
from apex import mm_quoting_engine as mm
from apex import oev_oracle_engine as oev
from apex import onchain_flow_engine as onchain
from apex import tca_microstructure as tca
from apex import vol_surface_engine as vol
from apex import venue_sla_engine as sla
from apex.execution import sor_planner as sor
from scripts import run_live_intel_feeds as runner

D = Decimal
NOW = 1_795_737_600_000  # 2026-11-27T00:00:00Z
DAY = 86_400_000
H8 = 8 * 3_600_000
SPOT = "100000.5"
FAKE_KEY = "0x" + "ab" * 32  # built at run time: no key-shaped literal sits in the repo
FAKE_BEARER = "Bearer " + "x" * 24
SOURCE = Path(lpf.__file__).read_text(encoding="utf-8")
RUNNER_SOURCE = Path(runner.__file__).read_text(encoding="utf-8")


# --- fakes ------------------------------------------------------------------------------------------------


def route(url, payload=None):
    return url if payload is None else url + "#" + json.dumps(payload, sort_keys=True)


def hl(payload):
    return route(lpf.HL_INFO_URL, payload)


def raw(obj) -> bytes:
    """Encode like a venue would: Python floats become JSON numbers, decoded back as exact Decimals."""
    return json.dumps(obj).encode("utf-8")


class FakeNet:
    """Canned replies by (url, payload). An unknown route raises, so nothing passes silently."""

    def __init__(self, routes):
        self.routes = dict(routes)
        self.calls = []

    def __call__(self, url, method="GET", payload=None, timeout_s=8.0):
        key = route(url, payload)
        self.calls.append(key)
        assert method == ("GET" if payload is None else "POST")
        assert 0 < timeout_s <= 60
        if key not in self.routes:
            raise ConnectionResetError("unrouted")
        reply = self.routes[key]
        if isinstance(reply, BaseException):
            raise reply
        return reply() if callable(reply) else reply


class Clock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t


def by_reason(result):
    return {(row["source"], row["reason"], row.get("ref")) for row in result.errors}


# --- fixtures: Deribit -----------------------------------------------------------------------------------

EXP_DEC = NOW + 28 * DAY + H8  # 25 Dec 2026 08:00 UTC
EXP_JAN = NOW + 63 * DAY + H8  # 29 Jan 2027 08:00 UTC
# (instrument, mark_iv %, bid_iv %, ask_iv %, open interest, mark price in BTC)
BTC_CHAIN = (
    ("BTC-25DEC26-80000-P", 72.5, 70.0, 75.0, 300.0, 0.004),
    ("BTC-25DEC26-90000-P", 62.0, 0, 64.0, 150.0, 0.0123),
    ("BTC-25DEC26-100000-P", 55.0, 54.0, 56.0, 90.0, 0.05),
    ("BTC-25DEC26-100000-C", 55.0, 54.0, 56.0, 400.0, 0.06),
    ("BTC-25DEC26-110000-C", 52.0, 51.0, 53.0, 500.0, 0.02),
    ("BTC-25DEC26-120000-C", 50.0, 49.0, 51.0, 250.0, 0.008),
    ("BTC-29JAN27-100000-P", 58.0, 57.0, 59.0, 60.0, 0.07),
    ("BTC-29JAN27-100000-C", 57.0, 56.0, 58.0, 65.0, 0.08),
)


def deribit_book(rows):
    return {"jsonrpc": "2.0", "result": [
        {"instrument_name": name, "mark_iv": iv, "bid_iv": bid, "ask_iv": ask, "open_interest": oi,
         "mark_price": mark, "creation_timestamp": NOW - 1_000, "underlying_index": "SYN.BTC-25DEC26"}
        for name, iv, bid, ask, oi, mark in rows
    ], "usIn": 1, "usOut": 2, "testnet": False}


def deribit_index(px):
    return {"jsonrpc": "2.0", "result": {"index_price": px, "estimated_delivery_price": px}}


def deribit_routes():
    return {
        lpf.deribit_index_url("BTC"): raw(deribit_index(float(SPOT))),
        lpf.deribit_book_url("BTC"): raw(deribit_book(BTC_CHAIN)),
        lpf.deribit_index_url("ETH"): ConnectionResetError("ISP reset"),
    }


def expected_btc_quotes():
    """The spec, written out: IV % / 100, a 0 IV means no quote, mark USD = mark BTC * index."""
    quotes = []
    for name, iv, bid, ask, oi, mark in BTC_CHAIN:
        _, day, strike, side = name.split("-")
        expiry = EXP_DEC if day == "25DEC26" else EXP_JAN
        quotes.append(vol.OptionQuote(
            "BTC", "deribit", expiry, D(strike), "call" if side == "C" else "put",
            D(str(bid)) / 100 if bid else None, D(str(ask)) / 100 if ask else None, D(str(iv)) / 100, D(str(oi)),
            D(1), D(str(mark)) * D(SPOT), NOW,
        ))
    return quotes


# --- fixtures: DefiLlama ---------------------------------------------------------------------------------


def pegged(symbol, price, circ, prev, peg="peggedUSD", **extra):
    return {"id": "1", "name": symbol, "symbol": symbol, "gecko_id": "x", "pegType": peg, "price": price,
            "circulating": {"peggedUSD": circ}, "circulatingPrevDay": {"peggedUSD": prev},
            "chains": ["Ethereum"], **extra}


STABLE_ROWS = (
    ("USDT", 1.0001, 173547952765.5522, 173709242816.4561),
    ("USDC", 0.9998, 69202235985.79514, 69370839721.04005),
    ("USDe", 0.9965, 4918773535.21817, 5917016747.126636),  # -35 bp and -17 % supply in 24 h
    ("DAI", 1.0, 4523984166.950004, 4530064361.780932),
    ("FDUSD", 0.985, 271937997.4340842, 274425259.8893361),  # -150 bp: depeg CRIT
)
PROTOCOL_ROWS = (
    ("aave-v3", "Multi-Chain", 15386334139.761501, 0.3263270986694806, 1.170223089782894),
    ("morpho-blue", "Multi-Chain", 9325110259.16999, -0.8706310927013021, -3.758414239285372),
    ("hyperlend-pooled", "Hyperliquid L1", 233359341.69777817, -18.25, -31.5),  # liquidity exodus
    ("hyperliquid-hlp", "Hyperliquid L1", 152500988.4677303, 0.0684240601548396, -1.0215148178912443),
)


def llama_stables(extra_rows=()):
    rows = [pegged(*row) for row in STABLE_ROWS]
    rows += [pegged("USDC", 0.5, 1000.0, 1000.0), pegged("EURC", 1.08, 5.0, 5.0, peg="peggedEUR")]
    return {"peggedAssets": rows + list(extra_rows)}


def llama_protocols():
    rows = [{"name": slug, "slug": slug, "chain": chain, "tvl": tvl, "change_1h": 0.0, "change_1d": d1,
             "change_7d": d7, "category": "Lending", "tokenBreakdowns": {}, "parentProtocol": "parent#x"}
            for slug, chain, tvl, d1, d7 in PROTOCOL_ROWS]
    rows.append({"slug": "felix-cdp", "chain": "Hyperliquid L1", "tvl": 18585247.9, "change_1d": None, "change_7d": 2.0})
    rows.append({"slug": "uniswap-v3", "chain": "Multi-Chain", "tvl": 1.0, "change_1d": 0.0, "change_7d": 0.0})
    return rows


def llama_routes():
    return {lpf.DEFILLAMA_STABLECOINS_URL: raw(llama_stables()), lpf.DEFILLAMA_PROTOCOLS_URL: raw(llama_protocols())}


def expected_onchain_records():
    stables = [onchain.StablecoinSnapshot(s, D(str(px)), D(str(c)), D(str(c)) - D(str(p)), D(0), NOW)
               for s, px, c, p in STABLE_ROWS]
    protocols = [onchain.ProtocolTvlSnapshot(slug, chain.lower(), D(str(tvl)), D(str(d1)), D(str(d7)), D(0), NOW)
                 for slug, chain, tvl, d1, d7 in PROTOCOL_ROWS]
    return sorted(stables, key=lambda r: r.symbol), protocols


# --- fixtures: Hyperliquid books and contexts, Coinbase, Kraken, Pyth --------------------------------------

BOOKS = {
    "BTC": ((("99999", "1"), ("99998", "100")), (("100001", "1"), ("100002", "100"))),
    "ETH": ((("3000.0", "50"), ("2999.5", "400")), (("3000.5", "40"), ("3001.0", "500"))),
    "SOL": ((("150.2", "10"),), (("150.1", "10"),)),  # crossed: must be rejected
    "HYPE": ((("40.00", "900"), ("39.99", "5000")), (("40.01", "800"), ("40.02", "6000"))),
    "xyz:XYZ100": ((("26300", "10"),), (("26302", "10"),)),
    "xyz:SP500": ((("6800", "5"),), (("6801", "5"),)),
}


def l2(coin):
    bids, asks = BOOKS[coin]
    return {"coin": coin, "time": NOW - 5_000, "levels": [[{"px": p, "sz": s, "n": 3} for p, s in bids],
                                                          [{"px": p, "sz": s, "n": 2} for p, s in asks]]}


CORE_CTX = {
    "BTC": ("100000", "100010"), "ETH": ("3000.0", "3000.5"), "SOL": ("100.00", "100.02"), "HYPE": ("40.00", "40.01"),
    "DOGE": ("0.1", "0.1"),
}


def hl_meta_core():
    names = list(CORE_CTX)
    return [{"universe": [{"name": n, "szDecimals": 2, "maxLeverage": 10} for n in names]},
            [{"oraclePx": CORE_CTX[n][0], "markPx": CORE_CTX[n][1], "openInterest": "5", "funding": "0.00001"}
             for n in names]]


def hl_meta_xyz():
    return [{"universe": [{"name": "xyz:XYZ100"}, {"name": "xyz:SP500"}, {"name": "xyz:OLD", "isDelisted": True},
                          {"name": "xyz:IDLE"}]},
            [{"oraclePx": "26304.0", "markPx": "26314.0", "openInterest": "14348.2"},
             {"oraclePx": "6800.0", "markPx": "6801.0", "openInterest": "0"},
             {"oraclePx": "1", "markPx": "1", "openInterest": "9"}, {"oraclePx": "2", "markPx": "2", "openInterest": "0"}]]


def hl_routes(*, xyz_listing=None):
    meta_xyz = hl_meta_xyz() if xyz_listing is None else xyz_listing
    routes = {hl({"type": "metaAndAssetCtxs"}): raw(hl_meta_core()),
              hl({"type": "metaAndAssetCtxs", "dex": "xyz"}): raw(meta_xyz)}
    routes.update({hl({"type": "l2Book", "coin": coin}): raw(l2(coin)) for coin in BOOKS})
    return routes


PYTH_ROWS = {"BTC": ("10000000000000", "1000000000"), "ETH": ("300010000000", "150000000"),
             "SOL": ("9999000000", "5000000"), "HYPE": ("4000500000", "0")}


def oracle_routes():
    routes = {
        lpf.coinbase_ticker_url("BTC-USD"): raw({"bid": "100004", "ask": "100006", "price": "100005",
                                                "time": "2026-11-27T00:00:00Z"}),
        lpf.coinbase_ticker_url("ETH-USD"): raw({"bid": "3000.2", "ask": "3000.4"}),
        lpf.coinbase_ticker_url("SOL-USD"): raw({"bid": "100.00", "ask": "100.02"}),
        lpf.coinbase_ticker_url("HYPE-USD"): ConnectionResetError("ISP reset"),
        lpf.kraken_ticker_url(["XBTUSD", "ETHUSD", "SOLUSD", "HYPEUSD"]): raw({"error": [], "result": {
            "XXBTZUSD": {"a": ["100003.0", "1", "1.000"], "b": ["100001.0", "1", "1.000"], "c": ["100002.0", "0.1"]},
            "XETHZUSD": {"a": ["3000.40", "3", "3.000"], "b": ["3000.20", "19", "19.000"]},
            "SOLUSD": {"a": ["100.51", "1", "1.000"], "b": ["100.49", "210", "210.000"]},  # 49 bp rich: outlier
            "HYPEUSD": {"a": ["40.02", "9", "9.000"], "b": ["40.00", "33", "33.000"]},
        }}),
        lpf.pyth_latest_url([lpf.PYTH_FEED_IDS[a] for a in ("BTC", "ETH", "SOL", "HYPE")]): raw({
            "binary": {"encoding": "hex", "data": ["00"]},
            "parsed": [{"id": lpf.PYTH_FEED_IDS[a], "price": {"price": p, "conf": c, "expo": -8, "publish_time": 1},
                        "ema_price": {"price": p, "conf": c, "expo": -8, "publish_time": 1}}
                       for a, (p, c) in PYTH_ROWS.items()],
        }),
    }
    routes.update(hl_routes())
    return routes


def full_routes():
    return {**deribit_routes(), **llama_routes(), **oracle_routes(), **institutional_routes()}


INSTITUTIONAL = ("funding_basis", "liq_squeeze", "mm_quoting", "sor", "venue_sla")
COINS = ("BTC", "ETH", "SOL", "HYPE")
PRICES = {"BTC": 100_000, "ETH": 3_000, "SOL": 100, "HYPE": 40}
COINBASE_ROOT = "https://api.exchange.coinbase.com/products"
KRAKEN_ROOT = "https://api.kraken.com/0/public"
LLAMA_BTC = "https://coins.llama.fi/prices/current/coingecko:bitcoin"


def institutional_routes(at=NOW):
    meta = [{"universe": [{"name": c, "szDecimals": 4 if c == "BTC" else 2, "maxLeverage": 10}
                          for c in COINS]},
            [{"oraclePx": str(p), "markPx": str(p), "funding": "0.0001", "openInterest": "50000",
              "dayNtlVlm": "123000000"} for p in PRICES.values()]]
    routes = {
        hl({"type": "metaAndAssetCtxs"}): raw(meta),
        LLAMA_BTC: raw({"coins": {"coingecko:bitcoin": {"price": 100_000, "timestamp": at // 1000 - 2}}}),
    }
    for coin, price in PRICES.items():
        step = D("1") if coin == "BTC" else D("0.01")
        bids, asks = [[(str(price + sign * step * n), "500") for n in (1, 2)] for sign in (-1, 1)]
        routes[hl({"type": "l2Book", "coin": coin})] = raw({
            "coin": coin, "time": at - 100,
            "levels": [[{"px": p, "sz": q, "n": 2} for p, q in side] for side in (bids, asks)],
        })
        routes[hl({"type": "fundingHistory", "coin": coin, "startTime": at - 2 * 3_600_000})] = raw([
            {"coin": coin, "time": at - 3_599_950, "fundingRate": "0.00003", "premium": "0.00004"},
        ])
        routes[hl({"type": "recentTrades", "coin": coin})] = raw([
            {"coin": coin, "px": str(price + (i % 2) * step), "sz": "500", "side": side,
             "time": at - 2_000 + i, "tid": 100 + i, "users": [FAKE_KEY, "0x" + "ab" * 20]}
            for i, side in enumerate("BABABA")
        ])
        pair = lpf.KRAKEN_PAIRS[coin]
        routes[f"{KRAKEN_ROOT}/Depth?pair={pair}&count=20"] = raw({"error": [], "result": {
            pair: {k: [[p, q, at // 1000 - 1] for p, q in rows]
                   for k, rows in (("bids", bids), ("asks", asks))}}})
        cb = f"{COINBASE_ROOT}/{coin}-USD"
        routes[f"{cb}/book?level=2"] = raw({
            "time": datetime.fromtimestamp((at - 200) / 1000, tz=timezone.utc).isoformat(),
            "bids": [[str(D(p) + step * 3), q, 2] for p, q in bids],
            "asks": [[str(D(p) + step * 3), q, 2] for p, q in asks],
        })
        routes[cb] = raw({"id": f"{coin}-USD", "status": "online", "quote_increment": "0.01",
                          "base_increment": "0.00000001", "min_market_funds": "10"})
    pairs = [lpf.KRAKEN_PAIRS[c] for c in COINS[:3]]
    routes[f"{KRAKEN_ROOT}/AssetPairs?pair={','.join(pairs)}"] = raw({"error": [], "result": {
        pair: {"altname": pair, "status": "online", "tick_size": "0.01", "lot_decimals": 8,
               "lot_multiplier": 1, "costmin": "0.5", "ordermin": "0.0001", "fees": [[0, 0.4]],
               "fees_maker": [[0, 0.25]]} for pair in pairs}})
    return routes


def test_institutional_engines_receive_live_values_and_verify():
    net = FakeNet(institutional_routes())
    kw = {"transport": net, "clock": Clock()}
    carry = lpf.fetch_funding_basis_snapshot(**kw)
    assert carry.valid and funding.verify_funding_basis_snapshot(carry.snapshot)
    quotes = {row["quote"]["symbol"]: row["quote"] for row in carry.snapshot["surfaces"]}
    assert set(quotes) == set(COINS)
    assert D(quotes["BTC"]["funding_rate_per_period"]) == D("0.0001")
    assert D(quotes["BTC"]["spot_price"]) != D(quotes["BTC"]["index_price"])
    assert D(quotes["BTC"]["open_interest_usd"]) == D(5_000_000_000)
    assert D(quotes["BTC"]["l2_depth_10bps_usd"]) == D(99_998_500)

    radar = lpf.fetch_liq_squeeze_snapshot(**kw)
    assert radar.valid and squeeze.verify_liq_squeeze_snapshot(radar.snapshot)
    assert radar.snapshot["summary"]["markets_scored"] == 4
    assert all(D(row["funding_velocity_bp_h"]) == D("0.7") for row in radar.snapshot["markets"])
    assert radar.extra["public_books"]["BTC"]["bid_wall"]["price"] == "99999"

    quoting = lpf.fetch_mm_quoting_snapshot(**kw)
    assert quoting.valid and mm.verify_mm_quoting_snapshot(quoting.snapshot)
    assert quoting.snapshot["summary"]["quoted_markets"] == 4
    assert all(row["oracle_drift_bps"] is not None for row in quoting.snapshot["toxicity"])
    assert all(quote["post_only"] for row in quoting.snapshot["ladders"] for quote in row["bids"] + row["asks"])
    assert all(D(row["inventory_usd"]) == 0 for row in quoting.snapshot["ladders"])
    assert all(FAKE_KEY not in json.dumps(doc) for doc in (quoting.snapshot, quoting.status()))

    routing = lpf.fetch_sor_plan_snapshot(**kw)
    assert routing.valid and sor.verify_sor_plan(routing.snapshot)
    assert routing.snapshot["summary"]["orders_planned"] == 3
    assert all(len(plan["split"]["routes"]) >= 2 for plan in routing.snapshot["plans"])
    assert all("/private/" not in url and "clearinghouseState" not in url and "/exchange#" not in url
               for url in net.calls)


def test_sor_single_venue_recovers_after_breaker_cooldown():
    routes = institutional_routes()
    cb_eth = f"{COINBASE_ROOT}/ETH-USD/book?level=2"
    routes = {url: (ConnectionResetError("reset at C:/private/secret") if url.startswith(COINBASE_ROOT)
                    or url.startswith(lpf.HL_INFO_URL) else reply) for url, reply in routes.items()}
    net, clock = FakeNet(routes), Clock()
    breaker = lpf.FeedCircuitBreaker(max_failures=1, cooldown_ms=1_000)
    kw = {"transport": net, "clock": clock, "breaker": breaker}
    first = lpf.fetch_sor_plan_snapshot(**kw)
    assert first.valid and sor.verify_sor_plan(first.snapshot)
    assert first.extra["healthy_venues"] == ["kraken-spot"]
    assert any(row["reason"] == "connection_reset" for row in first.errors)
    assert "C:/private/secret" not in json.dumps(first.status())
    second = lpf.fetch_sor_plan_snapshot(**kw)
    assert second.valid and any(row["reason"] == "circuit_open" for row in second.errors)
    assert cb_eth not in net.calls
    clock.t += 1_000
    net.routes.update(institutional_routes(clock.t))
    third = lpf.fetch_sor_plan_snapshot(**kw)
    assert third.valid and len(third.extra["healthy_venues"]) == 3
    assert cb_eth in net.calls


def test_sla_measures_real_outcomes_and_marks_unknown_freshness():
    routes = institutional_routes()
    coinbase = f"{COINBASE_ROOT}/BTC-USD/book?level=2"
    kraken = f"{KRAKEN_ROOT}/Depth?pair=XBTUSD&count=20"
    routes[coinbase] = TimeoutError("blocked")
    routes[kraken] = urllib.error.HTTPError(kraken, 503, "unavailable", None, None)
    clock = Clock()
    net = FakeNet(routes)

    def measured(*args, **kwargs):
        clock.t += 37
        return net(*args, **kwargs)

    result = lpf.fetch_venue_sla_snapshot(transport=measured, clock=clock)
    assert result.valid and sla.verify_venue_sla_snapshot(result.snapshot)
    assert result.snapshot["summary"]["venue_count"] == 4
    probes = result.extra["rest_probes"]
    for venue in ("hyperliquid", "kraken", "coinbase", "defillama"):
        assert probes[venue]["rest_rtt_ms"] == 37
    assert probes["hyperliquid"]["success_rate_pct"] == 100
    assert probes["defillama"]["quote_age_ms"] >= 2_000
    assert probes["coinbase"]["quote_age_ms"] is None and probes["coinbase"]["error_rate_pct"] == 100
    assert probes["kraken"]["reason"] == "http_503"
    reports = {row["venue"]: row for row in result.snapshot["venues"]}
    assert D(reports["hyperliquid"]["rest_rtt_p95_ms"]) == 37
    assert reports["coinbase"]["sample_count"] == reports["kraken"]["sample_count"] == 0
    assert all(route["state"] == sla.CIRCUIT_OPEN for route in result.snapshot["failover_plan"]["venues"])


@pytest.mark.parametrize("bad_book,reason", [
    (b'{"time":NaN}', "non_finite_json"), (b'{"time":Infinity}', "non_finite_json"),
    (None, "stale_quote"),
])
def test_v2_rejects_nonfinite_or_stale_books(bad_book, reason):
    routes = institutional_routes()
    for coin in COINS:
        key = hl({"type": "l2Book", "coin": coin})
        doc = json.loads(routes[key])
        doc["time"] = NOW - 60_000
        routes[key] = raw(doc) if bad_book is None else bad_book
    for fetch in (lpf.fetch_funding_basis_snapshot, lpf.fetch_liq_squeeze_snapshot, lpf.fetch_mm_quoting_snapshot):
        result = fetch(transport=FakeNet(routes), clock=Clock())
        assert not result.valid and ("hyperliquid_l2", reason, "BTC") in by_reason(result)


def test_cli_runs_institutional_sources_and_refuses_tampered_snapshot(tmp_path, capsys, monkeypatch):
    argv = ["--sources", ",".join(INSTITUTIONAL), "--state-dir", str(tmp_path)]
    kw = {"transport": FakeNet(institutional_routes()), "clock": Clock()}
    assert runner.parse_sources("all") == ("vol", "onchain", "tca", "oev", *INSTITUTIONAL)
    assert runner.main([*argv, "--dry-run"], **kw) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["succeeded"] == list(INSTITUTIONAL) and not list(tmp_path.iterdir())
    assert all(status["feeds"][key]["sha12"] for key in INSTITUTIONAL)
    assert runner.main(argv, **kw) == 0
    capsys.readouterr()
    verifiers = (funding.verify_funding_basis_snapshot, squeeze.verify_liq_squeeze_snapshot,
                 mm.verify_mm_quoting_snapshot, sor.verify_sor_plan, sla.verify_venue_sla_snapshot)
    filenames = ("funding_basis.json", "liq_squeeze_radar.json", "mm_quoting.json", "sor_plan.json", "venue_sla.json")
    for name, verify in zip(filenames, verifiers):
        assert verify(json.loads((tmp_path / name).read_bytes()))
    path = tmp_path / filenames[0]
    previous = path.read_bytes()
    tampered = lpf.fetch_funding_basis_snapshot(**kw)
    tampered.snapshot["summary"]["surface_count"] = 42
    monkeypatch.setitem(lpf.ADAPTERS, "funding_basis", lambda **_kwargs: tampered)
    assert runner.main(argv, **kw) == 1
    assert path.read_bytes() == previous
    assert runner.main([*argv, "--write-on-error"], **kw) == 1
    assert json.loads(path.read_bytes())["schema"] == lpf.ERROR_SCHEMA


# --- module safety ---------------------------------------------------------------------------------------


def _imports(source):
    tree = ast.parse(source)
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names if node.module == "apex")
    return tree, names


def _no_env_or_live_code(tree, names):
    assert not any(name == "apex.live" or name.startswith("apex.live.") for name in names), names
    attrs = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    used = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    assert not attrs & {"environ", "getenv", "putenv", "environb"} and not used & {"getenv", "environ", "eval", "exec"}
    return attrs


def test_module_is_paper_only_stdlib_plus_engines_and_never_touches_live_code_env_or_wall_clock():
    assert lpf.PAPER_SHADOW_ONLY is True and lpf.LIVE_ORDER_CAPABLE is False
    assert lpf.SCHEMA == "apex.live_public_feeds.v1"
    tree, names = _imports(SOURCE)
    engines = {"apex.oev_oracle_engine", "apex.onchain_flow_engine", "apex.tca_microstructure", "apex.vol_surface_engine",
               "apex.funding_basis_engine", "apex.liq_squeeze_radar", "apex.mm_quoting_engine", "apex.venue_sla_engine",
               "apex.execution"}
    allowed = {"__future__", "json", "os", "re", "tempfile", "urllib.error", "urllib.request", "urllib.parse", "zlib",
               "collections.abc", "dataclasses", "datetime", "decimal", "hashlib", "pathlib", "apex"} | engines
    assert names <= allowed, names - allowed
    assert {name for name in names if name.startswith("apex.")} == engines
    attrs = _no_env_or_live_code(tree, names)
    assert not attrs & {"now", "utcnow", "today", "time_ns", "monotonic", "perf_counter"}  # no wall clock in core
    assert "time" not in names


def test_runner_is_a_thin_read_only_cli():
    tree, names = _imports(RUNNER_SOURCE)
    assert names <= {"__future__", "argparse", "json", "sys", "time", "pathlib", "apex", "apex.live_public_feeds"}
    _no_env_or_live_code(tree, names)


# --- strict values ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(("value", "reason"), [
    (True, "bool_not_number"), (False, "bool_not_number"), (1.5, "inexact_float"), (float("nan"), "inexact_float"),
    ("NaN", "non_finite_number"), ("Infinity", "non_finite_number"), ("-inf", "non_finite_number"),
    ("sNaN", "non_finite_number"), ("1e400", "number_out_of_range"), ("abc", "malformed_number"),
    (None, "missing_number"), ("1" * 65, "malformed_number"), ([], "malformed_number"),
])
def test_numbers_fail_closed(value, reason):
    with pytest.raises(lpf.FeedError) as exc:
        lpf._dec(value)
    assert exc.value.reason == reason


def test_numbers_stay_exact_and_signs_are_enforced():
    assert lpf._dec(" 1.10 ") == D("1.10") and str(lpf._dec(D("0.0001"))) == "0.0001"
    assert lpf._dec(-0) == 0 and lpf._dec(7) == D(7)
    for value, kwargs, reason in (("0", {"positive": True}, "non_positive_number"),
                                  ("-1", {"nonnegative": True}, "negative_number")):
        with pytest.raises(lpf.FeedError) as exc:
            lpf._dec(value, **kwargs)
        assert exc.value.reason == reason


@pytest.mark.parametrize(("body", "reason"), [
    (b'{"a": NaN}', "non_finite_json"), (b'[Infinity]', "non_finite_json"), (b'{"a": 1, "a": 2}', "duplicate_json_key"),
    (b"\xff\xfe", "malformed_json"), (b"[", "malformed_json"), (b"", "malformed_json"), (123, "malformed_json"),
])
def test_decode_json_is_strict(body, reason):
    with pytest.raises(lpf.FeedError) as exc:
        lpf.decode_json(body)
    assert exc.value.reason == reason


def test_decode_json_reads_floats_as_exact_decimals_and_caps_size(monkeypatch):
    assert lpf.decode_json(b'{"px": 0.1, "n": 3}') == {"px": D("0.1"), "n": 3}
    monkeypatch.setattr(lpf, "MAX_RESPONSE_BYTES", 8)
    with pytest.raises(lpf.FeedError, match="response_too_large"):
        lpf.decode_json(b'{"a": "123456789"}')


def test_labels_refuse_markup_spaces_and_key_shaped_hex():
    assert lpf._label("xyz:XYZ100") == "xyz:XYZ100" and lpf._label("BTC-25DEC26-80000-P")
    for bad in ("<script>alert(1)</script>", "a b", "", FAKE_KEY, "x" * 65, None, 5):
        assert lpf._label(bad) is None


# --- adapter 1: Deribit ----------------------------------------------------------------------------------


def test_parse_deribit_instrument_names():
    assert lpf.parse_deribit_instrument("BTC-28NOV26-100000-C") == ("BTC", NOW + DAY + H8, D(100000), "call")
    assert lpf.parse_deribit_instrument("ETH-5DEC26-2500d5-P") == ("ETH", NOW + 8 * DAY + H8, D("2500.5"), "put")
    expiry = datetime(2026, 12, 25, 8, tzinfo=timezone.utc)
    assert lpf.parse_deribit_instrument("BTC-25DEC26-1-C")[1] == int(expiry.timestamp()) * 1000 == EXP_DEC
    for bad, reason in (("BTC-31FEB27-100000-C", "malformed_instrument"), ("BTC-28XXX26-1-C", "malformed_instrument"),
                        ("BTC-28NOV26-100000-X", "malformed_instrument"), ("<img src=x onerror=alert(1)>",
                                                                            "malformed_instrument"),
                        (123, "malformed_instrument"), ("BTC-28NOV26-0-C", "non_positive_number")):
        with pytest.raises(lpf.FeedError) as exc:
            lpf.parse_deribit_instrument(bad)
        assert exc.value.reason == reason


def test_deribit_chain_roundtrips_into_the_real_vol_surface_engine():
    net = FakeNet(deribit_routes())
    result = lpf.fetch_deribit_vol_surface(transport=net, clock=Clock(), timeout_s=5)
    direct = vol.build_vol_surface_snapshot({"BTC": D(SPOT)}, expected_btc_quotes(), NOW)
    assert result.valid and result.feed == "vol" and result.engine_schema == "apex.vol_surface.v1"
    assert result.snapshot["snapshot_sha256"] == direct["snapshot_sha256"]
    assert vol.snapshot_json(result.snapshot) == vol.snapshot_json(direct)
    assert by_reason(result) == {("deribit_options", "connection_reset", "ETH")}  # ETH dead, BTC still published
    assert net.calls == [lpf.deribit_index_url("BTC"), lpf.deribit_book_url("BTC"), lpf.deribit_index_url("ETH")]

    btc = result.snapshot["assets"]["BTC"]
    front = btc["expiries"][0]
    assert [e["expiry_ms"] for e in btc["expiries"]] == [EXP_DEC, EXP_JAN]
    assert front["atm_strike"] == D(100000) and front["atm_iv"] == D("0.55")
    put_90k = next(c for c in front["contracts"] if c["strike"] == D(90000))
    assert put_90k["bid_iv"] is None and put_90k["ask_iv"] == D("0.64") and put_90k["mark_iv"] == D("0.62")
    assert put_90k["mark_px_usd"] == D("0.0123") * D(SPOT) and put_90k["ts_ms"] == NOW
    assert front["rr25_vol_pts"] < 0 and result.snapshot["summary"]["steepest_put_skew_asset"] == "BTC"
    assert btc["term_structure"]["shape"] == "CONTANGO"
    gex = btc["gex"]
    with localcontext(Context(prec=50)):  # the engine's own context
        assert gex["total_net_gex_usd"] == sum(row["net_gex_usd"] for row in gex["strikes"])
    assert gex["regime"] == ("POSITIVE_GAMMA_PIN" if gex["total_net_gex_usd"] > 0 else "NEGATIVE_GAMMA_ACCEL")
    assert gex["call_wall_strike"] == D(110000) and gex["put_wall_strike"] == D(80000)

    front_rows = [(D(n.split("-")[2]), "call" if n.endswith("C") else "put", D(str(oi)))
                  for n, _, _, _, oi, _ in BTC_CHAIN if "25DEC26" in n]

    def payout(settle):
        return sum(oi * max(settle - k, 0) if side == "call" else oi * max(k - settle, 0) for k, side, oi in front_rows)

    strikes = sorted({k for k, _, _ in front_rows})
    best = min(payout(s) for s in strikes)
    assert gex["max_pain_strike"] == min(s for s in strikes if payout(s) == best)
    assert result.unmeasured == ("realized_vol_by_asset", "portfolio_equity_usd")
    assert result.snapshot["paper_shadow_only"] is True and result.snapshot["live_order_capable"] is False


def test_deribit_bad_rows_are_rejected_one_by_one_and_never_echoed():
    bad = [
        {"instrument_name": "BTC-25DEC26-95000-P", "mark_iv": "NaN", "open_interest": 1, "mark_price": 0.01},
        {"instrument_name": "BTC-25DEC26-96000-P", "mark_iv": True, "open_interest": 1, "mark_price": 0.01},
        {"instrument_name": "BTC-25DEC26-97000-P", "mark_iv": "Infinity", "open_interest": 1, "mark_price": 0.01},
        {"instrument_name": "BTC-25DEC26-98000-P", "mark_iv": 50.0, "open_interest": -5, "mark_price": 0.01},
        {"instrument_name": "<img src=x onerror=alert(1)>", "mark_iv": 50.0, "open_interest": 1, "mark_price": 0.01},
        {"instrument_name": "ETH-25DEC26-3000-C", "mark_iv": 50.0, "open_interest": 1, "mark_price": 0.01},
        "not a row",
    ]
    book = deribit_book(BTC_CHAIN)
    book["result"].extend(bad)
    routes = {**deribit_routes(), lpf.deribit_book_url("BTC"): raw(book)}
    result = lpf.fetch_deribit_vol_surface(transport=FakeNet(routes), clock=Clock(), currencies=("BTC",))
    assert result.valid
    assert result.snapshot["snapshot_sha256"] == vol.build_vol_surface_snapshot(
        {"BTC": D(SPOT)}, expected_btc_quotes(), NOW)["snapshot_sha256"]
    assert by_reason(result) == {
        ("deribit_options", "non_finite_number", "BTC-25DEC26-95000-P"),
        ("deribit_options", "bool_not_number", "BTC-25DEC26-96000-P"),
        ("deribit_options", "non_finite_number", "BTC-25DEC26-97000-P"),
        ("deribit_options", "negative_number", "BTC-25DEC26-98000-P"),
        ("deribit_options", "malformed_instrument", None),
        ("deribit_options", "currency_mismatch", "ETH-25DEC26-3000-C"),
        ("deribit_options", "malformed_record", None),
    }
    text = json.dumps(result.status()) + lpf.snapshot_text("vol", result.snapshot)
    assert "<img" not in text and "onerror" not in text


def test_a_nan_anywhere_in_a_reply_fails_the_whole_reply_and_counts_against_the_breaker():
    nan_book = json.dumps(deribit_book(BTC_CHAIN)).replace('"mark_iv": 72.5', '"mark_iv": NaN').encode()
    floats = deribit_book(BTC_CHAIN)  # an injected transport that hands back raw floats is refused, not coerced
    routes = {**deribit_routes(), lpf.deribit_book_url("BTC"): nan_book}
    breaker = lpf.FeedCircuitBreaker()
    result = lpf.fetch_deribit_vol_surface(transport=FakeNet(routes), clock=Clock(), breaker=breaker,
                                           currencies=("BTC",))
    assert not result.valid and by_reason(result) == {("deribit_options", "non_finite_json", "BTC")}
    assert breaker.snapshot(NOW)["deribit_options"]["consecutive_failures"] == 1
    result = lpf.fetch_deribit_vol_surface(transport=FakeNet({**routes, lpf.deribit_book_url("BTC"): lambda: floats}),
                                           clock=Clock(), currencies=("BTC",))
    assert not result.valid and ("deribit_options", "inexact_float", "BTC-25DEC26-80000-P") in by_reason(result)


# --- adapter 2: DefiLlama --------------------------------------------------------------------------------


def test_defillama_roundtrips_into_the_real_onchain_flow_engine_with_depeg_and_exodus_alerts():
    result = lpf.fetch_defillama_onchain_flow(transport=FakeNet(llama_routes()), clock=Clock())
    stables, protocols = expected_onchain_records()
    cfg = onchain.OnchainFlowConfig(required_stablecoins=("USDC", "USDT"))
    direct = onchain.build_onchain_flow_snapshot(stables, [], [], protocols, NOW, cfg)
    assert result.valid and result.snapshot["snapshot_sha256"] == direct["snapshot_sha256"]
    assert onchain.canonical_json(result.snapshot) == onchain.canonical_json(direct)
    assert by_reason(result) == {
        ("defillama_stablecoins", "symbol_not_listed", "USDT0"),
        ("defillama_tvl", "missing_number", "felix-cdp"),
        ("defillama_tvl", "protocol_not_listed", "felix-vaults"),
    }
    rows = {row["symbol"]: row for row in result.snapshot["stablecoins"]}
    assert rows["USDC"]["price_usd"] == "0.99980000" and rows["USDC"]["telemetry"] == "ok"  # largest supply wins
    assert rows["USDT"]["status"] == "OK" and rows["DAI"]["status"] == "OK"
    alerts = {row["symbol"]: row for row in result.snapshot["summary"]["depeg_alerts"]}
    assert alerts["FDUSD"]["status"] == "CRIT" and alerts["FDUSD"]["reasons"] == ["DEPEG_CRIT"]
    assert alerts["FDUSD"]["peg_dev_bp"] == "-150.0000" and alerts["FDUSD"]["recommended_haircut_pct"] == "3.00"
    assert alerts["USDe"]["status"] == "WARN" and alerts["USDe"]["reasons"] == ["DEPEG_WARN", "MASS_REDEMPTION_WARN"]
    assert result.snapshot["summary"]["status"] == "CRIT"
    assert [row["protocol"] for row in result.snapshot["summary"]["tvl_exodus_alerts"]] == ["hyperlend-pooled"]
    assert {row["protocol"]: row["chain"] for row in result.snapshot["protocols"]}["hyperlend-pooled"] == "hyperliquid l1"
    assert result.snapshot["venue_reserves"] == [] and result.snapshot["smart_money_by_asset"] == []
    assert "stablecoins.dex_pool_share_pct" in result.unmeasured and "protocols.utilization_pct" in result.unmeasured


def test_a_required_stablecoin_with_a_bad_price_fails_closed_in_the_engine():
    doc = llama_stables()
    for row in doc["peggedAssets"]:
        if row["symbol"] == "USDC":
            row["price"] = None
    routes = {**llama_routes(), lpf.DEFILLAMA_STABLECOINS_URL: raw(doc)}
    result = lpf.fetch_defillama_onchain_flow(transport=FakeNet(routes), clock=Clock())
    usdc = next(row for row in result.snapshot["stablecoins"] if row["symbol"] == "USDC")
    assert usdc["status"] == "CRIT" and usdc["reasons"] == ["STALE_FAIL_CLOSED"]
    assert usdc["recommended_haircut_pct"] == "100.00" and usdc["telemetry"] == "missing"
    assert ("defillama_stablecoins", "missing_number", "USDC") in by_reason(result)


def test_onchain_is_not_published_when_either_defillama_source_is_down():
    for dead in (lpf.DEFILLAMA_STABLECOINS_URL, lpf.DEFILLAMA_PROTOCOLS_URL):
        routes = {**llama_routes(), dead: urllib.error.HTTPError(dead, 503, "down", None, None)}
        result = lpf.fetch_defillama_onchain_flow(transport=FakeNet(routes), clock=Clock())
        assert not result.valid  # a missing section would read as "no alert"
        assert any(row["reason"] == "http_503" for row in result.errors)


def test_injected_secret_fields_in_upstream_replies_are_never_echoed():
    extra = {"private_key": FAKE_KEY, "api_key": "sk-" + "z" * 24, "Authorization": FAKE_BEARER}
    doc = llama_stables()
    doc["peggedAssets"][0].update(extra)
    doc.update(extra)
    protocols = llama_protocols()
    protocols[0].update(extra)
    routes = {lpf.DEFILLAMA_STABLECOINS_URL: raw(doc), lpf.DEFILLAMA_PROTOCOLS_URL: raw(protocols)}
    result = lpf.fetch_defillama_onchain_flow(transport=FakeNet(routes), clock=Clock())
    clean = lpf.fetch_defillama_onchain_flow(transport=FakeNet(llama_routes()), clock=Clock())
    assert result.valid and result.snapshot["snapshot_sha256"] == clean.snapshot["snapshot_sha256"]
    text = lpf.snapshot_text("onchain", result.snapshot) + json.dumps(result.status())
    for needle in (FAKE_KEY, "private_key", "api_key", "sk-zzz", "Bearer"):
        assert needle not in text
    assert not lpf.secret_like(text) and lpf.secret_like(FAKE_KEY) and lpf.secret_like(FAKE_BEARER)


# --- adapter 3: Hyperliquid L2 -> TCA ladders -------------------------------------------------------------


def _book(coin):
    bids, asks = BOOKS[coin]
    return tca.L2Book("hyperliquid", coin, [(D(p), D(s)) for p, s in bids], [(D(p), D(s)) for p, s in asks], NOW)


def _ladder(snapshot, coin, clip, side):
    row = next(r for r in snapshot["pre_trade_ladders"][coin] if r["clip_usd"] == clip and r["side"] == side)
    return row["venues"][0]


def test_hl_l2_books_roundtrip_into_real_tca_slippage_ladders():
    net = FakeNet(hl_routes())
    result = lpf.fetch_hl_l2_tca(transport=net, clock=Clock())
    direct = tca.build_tca_report([], [_book(c) for c in ("BTC", "ETH", "HYPE", "xyz:XYZ100", "xyz:SP500")], NOW)
    assert result.valid and result.snapshot["snapshot_sha256"] == direct["snapshot_sha256"]
    assert sorted(result.snapshot["pre_trade_ladders"]) == ["BTC", "ETH", "HYPE", "xyz:SP500", "xyz:XYZ100"]
    assert by_reason(result) == {("hyperliquid_l2", "crossed_book", "SOL")}  # one crossed book, the rest publish
    assert hl({"type": "l2Book", "coin": "xyz:SP500"}) in net.calls  # listed (even with zero OI): polled
    # mid = 100000; $10k fills inside the 1 BTC touch at 100001 -> 0.1 bp
    assert _ladder(result.snapshot, "BTC", "10000", "buy")["slippage_vs_mid_bp"] == "0.1"
    # $250k: $100k at 100001 + $150k at 100002 -> VWAP 100001.6 -> 0.16 bp
    row = _ladder(result.snapshot, "BTC", "250000", "buy")
    assert row["vwap_px"] == "100001.6" and row["slippage_vs_mid_bp"] == "0.16" and row["depth_sufficient"] is True
    clips = {r["clip_usd"] for r in result.snapshot["pre_trade_ladders"]["BTC"]}
    assert clips == {"10000", "50000", "250000", "1000000"}
    thin = _ladder(result.snapshot, "xyz:XYZ100", "1000000", "sell")
    assert thin["depth_sufficient"] is False and D(thin["shortfall_usd"]) > 0


def test_unlisted_hip3_coins_are_never_polled_and_a_dead_listing_skips_them():
    listing = [{"universe": [{"name": "xyz:XYZ100"}]}, [{"openInterest": "1"}]]
    net = FakeNet(hl_routes(xyz_listing=listing))
    result = lpf.fetch_hl_l2_tca(transport=net, clock=Clock(), coins=("BTC",))
    assert ("hyperliquid_meta", "coin_not_listed", "xyz:SP500") in by_reason(result)
    assert hl({"type": "l2Book", "coin": "xyz:SP500"}) not in net.calls
    routes = {**hl_routes(), hl({"type": "metaAndAssetCtxs", "dex": "xyz"}): TimeoutError()}
    result = lpf.fetch_hl_l2_tca(transport=FakeNet(routes), clock=Clock(), coins=("BTC",))
    assert by_reason(result) == {("hyperliquid_meta", "timeout", "xyz"),
                                 ("hyperliquid_meta", "hip3_listing_unavailable", "xyz:XYZ100"),
                                 ("hyperliquid_meta", "hip3_listing_unavailable", "xyz:SP500")}
    assert result.valid and sorted(result.snapshot["pre_trade_ladders"]) == ["BTC"]


@pytest.mark.parametrize(("mutate", "reason"), [
    (lambda doc: doc["levels"][1].reverse(), "unsorted_levels"),
    (lambda doc: doc["levels"][0][0].update(sz="0"), "non_positive_number"),
    (lambda doc: doc["levels"][0][0].update(px="NaN"), "non_finite_number"),
    (lambda doc: doc["levels"][0][0].update(px=True), "bool_not_number"),
    (lambda doc: doc.update(levels=[[], doc["levels"][1]]), "empty_book_side"),
    (lambda doc: doc.update(coin="ETH"), "coin_mismatch"),
    (lambda doc: doc.update(levels=[doc["levels"][0]]), "unexpected_payload_shape"),
])
def test_malformed_books_are_rejected(mutate, reason):
    doc = l2("BTC")
    mutate(doc)
    with pytest.raises(lpf.FeedError) as exc:
        lpf.parse_hl_l2_book(lpf.decode_json(raw(doc)), "BTC", NOW)
    assert exc.value.reason == reason


# --- adapter 4: multi-oracle quorum -> OEV -----------------------------------------------------------------


def expected_oracle_quotes():
    q = oev.OracleQuote
    rows = []
    for asset in ("BTC", "ETH", "SOL", "HYPE"):
        rows += [q(asset, "hyperliquid_oracle", D(CORE_CTX[asset][0]), NOW),
                 q(asset, "hyperliquid_mark", D(CORE_CTX[asset][1]), NOW)]
    # only the live HIP-3 market: SP500 and IDLE have zero open interest, OLD is delisted
    rows += [q("xyz:XYZ100", "hip3_oracle", D("26304.0"), NOW), q("xyz:XYZ100", "hip3_mark", D("26314.0"), NOW)]
    # CEX mid = (bid + ask) / 2 at the venue's own decimals
    rows += [q("BTC", "cex_coinbase", D("100005"), NOW), q("ETH", "cex_coinbase", D("3000.3"), NOW),
             q("SOL", "cex_coinbase", D("100.01"), NOW)]
    rows += [q("BTC", "cex_kraken", D("100002.0"), NOW), q("ETH", "cex_kraken", D("3000.30"), NOW),
             q("SOL", "cex_kraken", D("100.50"), NOW), q("HYPE", "cex_kraken", D("40.01"), NOW)]
    # Pyth: price_int * 10^expo (expo -8 keeps 8 places); confidence bp = conf / price * 1e4, rounded up to 0.0001 bp
    rows += [q("BTC", "pyth_hermes", D("100000.00000000"), NOW, D("1.0000")),
             q("ETH", "pyth_hermes", D("3000.10000000"), NOW, D("4.9999")),
             q("SOL", "pyth_hermes", D("99.99000000"), NOW, D("5.0006")),
             q("HYPE", "pyth_hermes", D("40.00500000"), NOW, D(0))]
    return rows


def test_multi_source_quorum_roundtrips_into_the_real_oev_engine_with_outlier_rejection():
    result = lpf.fetch_multi_oracle_oev(transport=FakeNet(oracle_routes()), clock=Clock())
    errors = [{"source": "coinbase_spot", "reason": "connection_reset", "ref": "HYPE"}]
    direct = oev.build_oev_snapshot(expected_oracle_quotes(), [], NOW, errors=errors)
    assert result.valid and result.snapshot["snapshot_sha256"] == direct["snapshot_sha256"]
    assert oev.verify_snapshot(result.snapshot)
    assert by_reason(result) == {("coinbase_spot", "connection_reset", "HYPE")}  # one dead ticker, quorum holds
    rows = {row["asset"]: row for row in result.snapshot["oracle_quorum"]}
    assert set(rows) == {"BTC", "ETH", "SOL", "HYPE", "xyz:XYZ100"}  # DOGE unwanted, idle/delisted HIP-3 skipped
    sol = rows["SOL"]
    assert sol["status"] == "QUORUM" and sol["outliers"] == ["cex_kraken"] and sol["trimmed"] is True
    assert sol["quorum_mid_px"] == "100.01" and sol["consensus_px"] == "100.005" and sol["severity"] == "WARN"
    btc = rows["BTC"]
    assert btc["severity"] == "OK" and btc["fresh_quotes"] == 5 and btc["outliers"] == []
    pyth = next(src for src in rows["ETH"]["sources"] if src["source"] == "pyth_hermes")
    assert pyth["price"] == "3000.10000000" and pyth["confidence_bp"] == "4.9999"
    coverage = result.extra["quorum_coverage"]
    assert coverage["BTC"] == {"independent_providers": 4, "providers": ["coinbase", "hyperliquid", "kraken", "pyth"]}
    assert coverage["SOL"]["providers"] == ["coinbase", "hyperliquid", "pyth"]  # the outlier does not count
    assert all(coverage[a]["independent_providers"] >= 3 for a in ("BTC", "ETH", "SOL", "HYPE"))
    assert result.snapshot["liquidation_cliffs"]["positions"] == [] and result.unmeasured == ("lending_positions",)


def test_venue_payload_errors_are_isolated_per_source():
    routes = {**oracle_routes(),
              lpf.kraken_ticker_url(["XBTUSD", "ETHUSD", "SOLUSD", "HYPEUSD"]): raw({"error": ["EGeneral:Too many"]}),
              lpf.coinbase_ticker_url("BTC-USD"): raw({"message": "NotFound"}),
              lpf.coinbase_ticker_url("ETH-USD"): raw({"bid": "3000.4", "ask": "3000.2"})}
    pyth_url = lpf.pyth_latest_url([lpf.PYTH_FEED_IDS[a] for a in ("BTC", "ETH", "SOL", "HYPE")])
    routes[pyth_url] = urllib.error.HTTPError(pyth_url, 401, "Unauthorized", None, None)
    result = lpf.fetch_multi_oracle_oev(transport=FakeNet(routes), clock=Clock())
    assert {("kraken_spot", "venue_error", None), ("coinbase_spot", "venue_error", "BTC"),
            ("coinbase_spot", "crossed_quote", "ETH"), ("pyth_hermes", "http_401", None)} <= by_reason(result)
    assert result.valid  # Hyperliquid oracle + mark still reach quorum: degraded, not dead
    assert {e["reason"] for e in result.snapshot["errors"]} >= {"venue_error", "crossed_quote", "http_401"}


# --- circuit breaker ----------------------------------------------------------------------------------------


def test_breaker_opens_after_max_failures_refuses_during_cooldown_then_half_opens_once():
    b = lpf.FeedCircuitBreaker(max_failures=3, cooldown_ms=120_000)
    for t in (NOW, NOW + 1):
        assert b.allow("pyth_hermes", t)
        b.record_failure("pyth_hermes", t, "http_401")
        assert b.state("pyth_hermes", t) == lpf.CLOSED
    assert b.allow("pyth_hermes", NOW + 2)
    b.record_failure("pyth_hermes", NOW + 2, "http_401")
    assert b.state("pyth_hermes", NOW + 2) == lpf.OPEN
    assert not b.allow("pyth_hermes", NOW + 2 + 119_999)
    assert b.allow("kraken_spot", NOW + 3) and b.state("kraken_spot", NOW + 3) == lpf.CLOSED  # per source
    view = b.snapshot(NOW + 10)["pyth_hermes"]
    assert view == {"state": "OPEN", "consecutive_failures": 3, "opened_ms": NOW + 2, "retry_at_ms": NOW + 120_002,
                    "last_reason": "http_401"}
    assert b.state("pyth_hermes", NOW + 120_002) == lpf.HALF_OPEN
    assert b.allow("pyth_hermes", NOW + 120_002)  # the single trial
    assert not b.allow("pyth_hermes", NOW + 120_003)  # trial in flight
    b.record_failure("pyth_hermes", NOW + 130_000, "timeout")  # failed trial: reopen for a fresh cooldown
    assert b.state("pyth_hermes", NOW + 130_000) == lpf.OPEN
    assert not b.allow("pyth_hermes", NOW + 249_999)
    assert b.allow("pyth_hermes", NOW + 250_000)
    b.record_success("pyth_hermes", NOW + 250_001)  # recovery
    assert b.snapshot(NOW + 250_001)["pyth_hermes"] == {
        "state": "CLOSED", "consecutive_failures": 0, "opened_ms": None, "retry_at_ms": None, "last_reason": None}
    b.record_failure("pyth_hermes", NOW + 250_002)
    b.record_success("pyth_hermes", NOW + 250_003)  # a success resets the consecutive count
    b.record_failure("pyth_hermes", NOW + 250_004)
    assert b.state("pyth_hermes", NOW + 250_004) == lpf.CLOSED


def test_breaker_requires_explicit_integer_clocks_and_known_sources():
    b = lpf.FeedCircuitBreaker()
    for bad in (True, -1, 1.5, None, "1", 2**63):
        with pytest.raises(ValueError):
            b.allow("pyth_hermes", bad)
    with pytest.raises(ValueError):
        b.allow("binance_futures", NOW)
    for kwargs in ({"max_failures": 0}, {"max_failures": True}, {"cooldown_ms": -1}, {"cooldown_ms": 1.0},
                   {"sources": ()}, {"sources": ("<x>",)}):
        with pytest.raises(ValueError):
            lpf.FeedCircuitBreaker(**kwargs)
    assert set(b.snapshot(NOW)) == set(lpf.SOURCES) == set(lpf.SOURCE_HOSTS)


def test_breaker_survives_a_clock_step_back_without_blocking_forever():
    b = lpf.FeedCircuitBreaker(max_failures=1, cooldown_ms=1_000)
    b.record_failure("kraken_spot", NOW)
    assert not b.allow("kraken_spot", NOW - 50_000)  # back in time: still open, cooldown restarts here
    assert not b.allow("kraken_spot", NOW - 49_001)
    assert b.allow("kraken_spot", NOW - 49_000)


def test_breaker_state_persists_and_malformed_rows_reset_closed():
    b = lpf.FeedCircuitBreaker(max_failures=2, cooldown_ms=60_000)
    b.record_failure("coinbase_spot", NOW)
    b.record_failure("coinbase_spot", NOW, "connection_reset")
    b.record_failure("hyperliquid_l2", NOW, "timeout")
    assert b.allow("coinbase_spot", NOW + 60_000)  # trial in flight while saved
    data = json.loads(json.dumps(b.to_dict()))
    assert data["sources"]["coinbase_spot"]["state"] == "OPEN"
    restored, notes = lpf.FeedCircuitBreaker.from_dict(data, max_failures=2, cooldown_ms=60_000)
    assert notes == [] and restored.to_dict() == b.to_dict()
    assert restored.state("coinbase_spot", NOW + 1) == lpf.OPEN and restored.allow("coinbase_spot", NOW + 60_000)
    data["sources"]["coinbase_spot"]["failures"] = True
    data["sources"]["kraken_spot"] = {"state": "HALF_OPEN", "failures": 1, "opened_ms": NOW}
    data["sources"]["pyth_hermes"] = {"state": "OPEN", "failures": 3, "opened_ms": None}
    restored, notes = lpf.FeedCircuitBreaker.from_dict(data)
    assert sorted(notes) == ["breaker_row_reset:coinbase_spot", "breaker_row_reset:kraken_spot",
                             "breaker_row_reset:pyth_hermes"]
    assert restored.state("coinbase_spot", NOW) == lpf.CLOSED
    assert restored.snapshot(NOW)["hyperliquid_l2"]["consecutive_failures"] == 1
    assert lpf.FeedCircuitBreaker.from_dict(["junk"])[1] == ["breaker_state_reset"]


def test_an_open_circuit_stops_hammering_a_dead_host_and_recovers_after_cooldown():
    dead = {hl({"type": "l2Book", "coin": c}): ConnectionResetError("down") for c in ("BTC", "ETH", "SOL", "HYPE")}
    net, clock, breaker = FakeNet(dead), Clock(), lpf.FeedCircuitBreaker()
    result = lpf.fetch_hl_l2_tca(transport=net, clock=clock, breaker=breaker, hip3_coins=())
    assert len(net.calls) == 3 and not result.valid
    assert [(r["reason"], r["ref"]) for r in result.errors] == [
        ("connection_reset", "BTC"), ("connection_reset", "ETH"), ("connection_reset", "SOL"), ("circuit_open", "HYPE")]
    assert result.sources["hyperliquid_l2"] == {"attempted": 3, "ok": 0, "failed": 3, "skipped": 1, "refused": 0}
    clock.t += 60_000
    result = lpf.fetch_hl_l2_tca(transport=net, clock=clock, breaker=breaker, hip3_coins=())
    assert len(net.calls) == 3 and {r["reason"] for r in result.errors} == {"circuit_open"}
    clock.t += 60_000
    net.routes.update(hl_routes())
    result = lpf.fetch_hl_l2_tca(transport=net, clock=clock, breaker=breaker, hip3_coins=())
    assert result.valid and breaker.state("hyperliquid_l2", clock.t) == lpf.CLOSED
    assert sorted(result.snapshot["pre_trade_ladders"]) == ["BTC", "ETH", "HYPE"]


# --- request guard and default transport -------------------------------------------------------------------


@pytest.mark.parametrize(("url", "method", "payload", "reason"), [
    ("http://api.kraken.com/0/public/Ticker?pair=XBTUSD", "GET", None, "refused_url"),
    ("https://user:pw@api.kraken.com/0/public/Ticker", "GET", None, "refused_url"),
    ("https://api.kraken.com:8443/0/public/Ticker", "GET", None, "refused_url"),
    ("https://evil.example/0/public/Ticker", "GET", None, "refused_url"),
    ("https://api.kraken.com.evil.example/x", "GET", None, "refused_url"),
    ("https://api.hyperliquid.xyz/info#x", "GET", None, "refused_url"),
    ("https://api.kraken.com/0/public/Ticker pair", "GET", None, "refused_url"),
    ("https://api.kraken.com/0/private/Balance", "GET", None, "refused_secret_like_request"),
    ("https://api.kraken.com/0/public/Ticker?api_key=abc", "GET", None, "refused_secret_like_request"),
    ("https://api.kraken.com/0/public/Ticker?x=%74oken", "GET", None, "refused_secret_like_request"),
    ("https://api.hyperliquid.xyz/info", "POST", {"type": "order", "signature": {"r": "1"}},
     "refused_secret_like_request"),
    ("https://api.hyperliquid.xyz/info", "POST", {"type": "clearinghouseState", "user": FAKE_KEY},
     "refused_secret_like_request"),
    ("https://api.hyperliquid.xyz/info", "POST", {"type": "openOrders", "user": "alice"}, "refused_public_route"),
    ("https://api.hyperliquid.xyz/exchange", "POST", {"type": "l2Book", "coin": "BTC"}, "refused_public_route"),
    ("https://api.exchange.coinbase.com/products/BTC-USD/book?level=3", "GET", None, "refused_public_route"),
    ("https://api.hyperliquid.xyz/info", "DELETE", None, "refused_method"),
    ("https://api.hyperliquid.xyz/info", "GET", {"type": "l2Book"}, "refused_payload"),
])
def test_only_plain_public_reads_leave_the_process(url, method, payload, reason):
    with pytest.raises(lpf.FeedError) as exc:
        lpf.check_public_request(url, method, payload)
    assert exc.value.reason == reason


def test_a_request_bound_to_the_wrong_host_is_refused_before_the_transport_runs(monkeypatch):
    with pytest.raises(lpf.FeedError, match="refused_url"):
        lpf.check_public_request(lpf.HL_INFO_URL, "GET", host=lpf.SOURCE_HOSTS["kraken_spot"])
    monkeypatch.setattr(lpf, "_build_opener", lambda: pytest.fail("opener built for a refused request"))
    with pytest.raises(lpf.FeedError, match="refused_secret_like_request"):
        lpf.urllib_transport("https://api.kraken.com/0/private/Balance")


class _FakeResponse:
    def __init__(self, body, encoding=None):
        self.body = body
        self.headers = {"Content-Encoding": encoding} if encoding else {}

    def read(self, limit):
        return self.body[:limit]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_default_transport_sends_no_credentials_and_reads_gzip_strictly(monkeypatch):
    seen = []

    class Opener:
        def open(self, request, timeout):
            seen.append((request, timeout))
            return _FakeResponse(gzip.compress(b'{"coin": "BTC", "px": 1.25}'), "gzip")

    monkeypatch.setattr(lpf, "_build_opener", Opener)
    doc = lpf.urllib_transport(lpf.HL_INFO_URL, "POST", {"type": "l2Book", "coin": "BTC"}, 3)
    assert doc == {"coin": "BTC", "px": D("1.25")}
    request, timeout = seen[0]
    assert timeout == 3.0 and request.get_method() == "POST" and request.full_url == lpf.HL_INFO_URL
    headers = {name.lower(): value for name, value in request.header_items()}
    assert set(headers) == {"accept", "accept-encoding", "user-agent", "content-type"}
    assert headers["user-agent"] == "apex-public-feeds/1"
    assert json.loads(request.data) == {"coin": "BTC", "type": "l2Book"}


def test_default_transport_refuses_redirects_env_proxies_bombs_and_odd_encodings(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://user:pw@127.0.0.1:9")  # a proxy (with credentials) the module must ignore
    stock = urllib.request.build_opener()
    assert any(isinstance(h, urllib.request.ProxyHandler) and "https" in h.proxies for h in stock.handlers)
    opener = lpf._build_opener()
    assert any(isinstance(h, lpf._RefuseRedirect) for h in opener.handlers)
    assert not any(isinstance(h, urllib.request.ProxyHandler) for h in opener.handlers)
    assert not any(type(h) is urllib.request.HTTPRedirectHandler for h in opener.handlers)
    with pytest.raises(lpf.FeedError, match="refused_redirect"):
        lpf._RefuseRedirect().redirect_request(None, None, 302, "Found", {}, "https://evil.example/")
    monkeypatch.setattr(lpf, "MAX_RESPONSE_BYTES", 64)
    with pytest.raises(lpf.FeedError, match="response_too_large"):
        lpf._read_body(_FakeResponse(gzip.compress(b"[" + b"0," * 200 + b"0]"), "gzip"))
    with pytest.raises(lpf.FeedError, match="response_too_large"):
        lpf._read_body(_FakeResponse(b"x" * 65))
    with pytest.raises(lpf.FeedError, match="unsupported_encoding"):
        lpf._read_body(_FakeResponse(b"{}", "br"))
    with pytest.raises(lpf.FeedError, match="malformed_gzip"):
        lpf._read_body(_FakeResponse(b"not gzip", "gzip"))


def test_failure_reasons_are_short_codes_never_upstream_text():
    url = "https://hermes.pyth.network/v2/updates/price/latest"
    assert lpf.failure_reason(urllib.error.HTTPError(url, 401, "Unauthorized secret text", None, None)) == "http_401"
    assert lpf.failure_reason(urllib.error.URLError(ConnectionResetError(10054, "forcibly closed"))) == "connection_reset"
    assert lpf.failure_reason(urllib.error.URLError(TimeoutError())) == "timeout"
    assert lpf.failure_reason(urllib.error.URLError("host down")) == "network_error"
    assert lpf.failure_reason(ConnectionRefusedError()) == "connection_refused"
    assert lpf.failure_reason(lpf.FeedError("<script>")) == "feed_error"
    assert lpf.failure_reason(KeyError("api_key=abc")) == "KeyError"


def test_core_functions_have_no_wall_clock_default():
    with pytest.raises(TypeError):
        lpf.fetch_hl_l2_tca(transport=FakeNet({}))  # clock is required
    with pytest.raises(ValueError):
        lpf.fetch_hl_l2_tca(transport=FakeNet({}), clock=None)
    with pytest.raises(ValueError):
        lpf.fetch_hl_l2_tca(transport=FakeNet(hl_routes()), clock=lambda: 1.5, hip3_coins=())
    with pytest.raises(ValueError):
        lpf.fetch_hl_l2_tca(transport=FakeNet({}), clock=Clock(), coins=("<script>",))


# --- one-shot run, write rules and CLI ----------------------------------------------------------------------


def test_one_dead_source_never_breaks_the_other_three(tmp_path):
    routes = full_routes()
    routes[lpf.deribit_index_url("BTC")] = ConnectionResetError("ISP reset")
    previous = tmp_path / "vol_surface.json"
    previous.write_text("PREVIOUS GOOD SNAPSHOT\n", encoding="utf-8")
    status = lpf.run_live_feeds(state_dir=tmp_path, feeds=("vol", "onchain", "tca", "oev"),
                                transport=FakeNet(routes), clock=Clock())
    assert status["succeeded"] == ["onchain", "tca", "oev"] and status["failed"] == ["vol"]
    assert status["feeds"]["vol"]["action"] == "kept_previous"
    assert previous.read_text(encoding="utf-8") == "PREVIOUS GOOD SNAPSHOT\n"
    for feed in ("onchain", "tca", "oev"):
        doc = json.loads((tmp_path / lpf.STATE_FILES[feed]).read_text(encoding="utf-8"))
        assert status["feeds"][feed]["action"] == "written"
        assert doc["schema"] == lpf.ENGINE_SCHEMAS[feed] and doc["snapshot_sha256"] == status["feeds"][feed][
            "snapshot_sha256"]
        assert doc["paper_shadow_only"] is True and doc["live_order_capable"] is False
    saved = json.loads((tmp_path / lpf.STATUS_FILE).read_text(encoding="utf-8"))
    assert saved == json.loads(json.dumps(status))
    assert json.loads((tmp_path / lpf.BREAKER_FILE).read_text(encoding="utf-8"))["sources"]["deribit_options"][
        "failures"] == 2
    assert not list(tmp_path.glob(".*.tmp"))


def test_published_files_load_in_the_app_viewer_safe_loaders(tmp_path):
    from apex.app import data

    status = lpf.run_live_feeds(state_dir=tmp_path, transport=FakeNet(full_routes()), clock=Clock())
    assert status["failed"] == []
    for loader, name in ((data.vol_surface_snapshot, "vol_surface.json"), (data.tca_report_snapshot, "tca_report.json"),
                         (data.onchain_flow_snapshot, "onchain_flow.json"),
                         (data.oev_oracle_snapshot, "oev_oracle.json")):
        view = loader(tmp_path / name)
        assert view["error"] is None and view["present"] is True, (name, view)


def test_an_adapter_crash_or_a_failed_write_is_isolated(tmp_path, monkeypatch):
    def crash(**_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setitem(lpf.ADAPTERS, "tca", crash)
    real_write = lpf.write_json_atomic

    def flaky_write(path, text):
        if Path(path).name == "oev_oracle.json":
            raise PermissionError("locked")
        real_write(path, text)

    monkeypatch.setattr(lpf, "write_json_atomic", flaky_write)
    status = lpf.run_live_feeds(state_dir=tmp_path, transport=FakeNet(full_routes()), clock=Clock())
    assert status["feeds"]["tca"]["errors"] == [{"source": "tca", "reason": "adapter_crash", "ref": "RuntimeError"}]
    assert status["feeds"]["tca"]["action"] == "not_written" and status["failed"] == ["tca"]
    assert status["feeds"]["oev"]["action"] == "write_failed"
    assert {"source": "state", "reason": "write_failed", "ref": "PermissionError"} in status["feeds"]["oev"]["errors"]
    assert (tmp_path / "vol_surface.json").exists() and (tmp_path / "onchain_flow.json").exists()


def test_write_on_error_publishes_fail_closed_snapshots_and_error_envelopes(tmp_path, monkeypatch):
    from apex.app import data

    monkeypatch.setitem(lpf.ADAPTERS, "tca", lambda **_kw: (_ for _ in ()).throw(RuntimeError("boom")))
    routes = {key: ConnectionResetError("ISP reset") for key in full_routes()}
    status = lpf.run_live_feeds(state_dir=tmp_path, transport=FakeNet(routes), clock=Clock(), write_on_error=True)
    assert status["succeeded"] == [] and status["feeds"]["vol"]["action"] == "written_fail_closed"
    vol_doc = json.loads((tmp_path / "vol_surface.json").read_text(encoding="utf-8"))
    assert vol_doc["schema"] == vol.SCHEMA and vol_doc["assets"] == {} and vol_doc["summary"]["regime"] == "NO_DATA"
    oev_doc = json.loads((tmp_path / "oev_oracle.json").read_text(encoding="utf-8"))
    assert oev_doc["summary"]["status"] == "CRIT" and oev.verify_snapshot(oev_doc)
    assert status["feeds"]["tca"]["action"] == "written_error_envelope"
    envelope = json.loads((tmp_path / "tca_report.json").read_text(encoding="utf-8"))
    assert envelope["schema"] == lpf.ERROR_SCHEMA and envelope["valid"] is False
    body = {k: v for k, v in envelope.items() if k != "snapshot_sha256"}
    assert envelope["snapshot_sha256"] == hashlib.sha256(lpf._plain_json(body).encode()).hexdigest()
    assert data.tca_report_snapshot(tmp_path / "tca_report.json")["error"] is not None  # loaders see an error


def test_secret_like_output_is_never_written(tmp_path, monkeypatch):
    leaked = lpf.FeedResult("tca", tca.SCHEMA, NOW, True, {"schema": tca.SCHEMA, "note": FAKE_KEY}, (), {})
    monkeypatch.setitem(lpf.ADAPTERS, "tca", lambda **_kw: leaked)
    status = lpf.run_live_feeds(state_dir=tmp_path, feeds=("tca",), transport=FakeNet({}), clock=Clock())
    assert status["feeds"]["tca"]["action"] == "refused_secret_like_output"
    assert not (tmp_path / "tca_report.json").exists()


def test_atomic_write_leaves_the_old_file_and_no_temp_on_failure(tmp_path, monkeypatch):
    target = tmp_path / "oev_oracle.json"
    lpf.write_json_atomic(target, '{"v": 1}\n')
    monkeypatch.setattr(lpf.os, "replace", lambda *_a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        lpf.write_json_atomic(target, '{"v": 2}\n')
    assert target.read_text(encoding="utf-8") == '{"v": 1}\n' and sorted(p.name for p in tmp_path.iterdir()) == [
        "oev_oracle.json"]


def test_cli_writes_atomically_prints_a_summary_and_dry_run_writes_nothing(tmp_path, capsys):
    state = tmp_path / "state"
    code = runner.main(["--state-dir", str(state), "--dry-run"], transport=FakeNet(full_routes()), clock=Clock())
    summary = json.loads(capsys.readouterr().out)
    assert code == 0 and summary["dry_run"] is True and not state.exists()
    assert {row["action"] for row in summary["feeds"].values()} == {"dry_run"}
    routes = full_routes()
    routes[lpf.deribit_index_url("BTC")] = ConnectionResetError("ISP reset")
    code = runner.main(["--state-dir", str(state), "--sources", "vol,oev", "--timeout-s", "5"],
                       transport=FakeNet(routes), clock=Clock())
    summary = json.loads(capsys.readouterr().out)
    assert code == 1 and summary["succeeded"] == ["oev"] and summary["failed"] == ["vol"]
    assert summary["feeds"]["oev"]["quorum_coverage"] == {"BTC": 4, "ETH": 4, "HYPE": 3, "SOL": 3}
    assert summary["paper_shadow_only"] is True and summary["live_order_capable"] is False
    assert sorted(p.name for p in state.iterdir()) == [lpf.BREAKER_FILE, lpf.STATUS_FILE, "oev_oracle.json"]
    for argv in (["--sources", "vol,perps"], ["--sources", ""], ["--timeout-s", "0"], ["--timeout-s", "nan"]):
        with pytest.raises(SystemExit) as exc:
            runner.main(["--state-dir", str(state), *argv], transport=FakeNet({}), clock=Clock())
        assert exc.value.code == 2
    capsys.readouterr()


def test_the_breaker_persists_across_scheduled_runs(tmp_path, capsys):
    pyth_url = lpf.pyth_latest_url([lpf.PYTH_FEED_IDS[a] for a in ("BTC", "ETH", "SOL", "HYPE")])
    routes = full_routes()
    routes[pyth_url] = urllib.error.HTTPError(pyth_url, 401, "Unauthorized", None, None)
    net, clock = FakeNet(routes), Clock()
    pyth_calls = []
    for _ in range(5):
        runner.main(["--state-dir", str(tmp_path), "--sources", "oev"], transport=net, clock=clock)
        pyth_calls.append(net.calls.count(pyth_url))
        clock.t += 60_000
    capsys.readouterr()
    # runs 1-3 fail and trip the circuit at run 3; run 4 is inside the 120 s cooldown; run 5 is the half-open trial
    assert pyth_calls == [1, 2, 3, 3, 4]
    saved = json.loads((tmp_path / lpf.STATUS_FILE).read_text(encoding="utf-8"))
    assert saved["breaker"]["pyth_hermes"]["state"] == "OPEN" and saved["succeeded"] == ["oev"]
