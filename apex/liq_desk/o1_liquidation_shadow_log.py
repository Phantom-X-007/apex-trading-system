"""O1 realized-liquidation shadow log: real on-chain liquidations vs "would our transaction have landed first" (Track C, Pure Lane A).

Why: section 11 O1 says "verify by shadow-logging every liquidation we would have won (did our tx land first, and what was
the bonus after gas and the swap?) for a week, then micro-live". `o1_liquidator_shadow.py` scores candidates, but only
fixtures and with ASSUMED latencies; nothing recorded the outcome side. This module reads the liquidations that actually
happened (public chain logs), reconstructs when each became possible, and asks whether a transaction from us, with the
latencies we can measure from this machine, would have landed before the winner's. Read-only, no key, no signing, no
transaction, no wallet. Network OFF by default; every call goes through an injectable `transport`.

Scope today: Aave V3 on Ethereum (`LiquidationCall`, the same event Spark and HyperLend emit; further pools are a
`PoolSpec` away). Solana (Kamino / MarginFi / Save) and Morpho need the Lane B bots' own shadow output
(docs/pending/W61_LIQ_LANE_B_GAPS.md B1) or a Morpho health reader; listed, not faked.

Per liquidation event (pool log in block B, tx index i) - all chain reads at or before block B (causal; `max_block_read`
is stored per row and a test pins it):
  1. When did it become liquidatable? `getUserAccountData(user)` health factor at the END of blocks B-1, B-2, ... B-K
     (`eth_call` at that block). `open_since_block` = the earliest block b in that run with HF < 1 at the end of b..B-1.
       - HF >= 1 at the end of B-1  -> the trigger (an oracle update) was inside block B and the winner back-ran it in the
         same block: `LOST_SAME_BLOCK_BACKRUN` (only an oracle-update backrun / OEV auction wins that, never latency).
       - HF < 1 for all K blocks     -> `open_since_lower_bound = True` (it was open even earlier; we would have been even
         earlier, so the verdict below stays valid).
       - state not served (public nodes keep ~128 blocks of state) -> `UNDETERMINED_STATE_UNAVAILABLE`.
  2. Our landing block. Block timestamps are chain seconds (chain clock only). We see block b at ts(b) + head_lag, need
     detect + submit to have the transaction at a builder, and a block n includes it if ts(n) - builder_cutoff >= that:
       ready_ms = ts(open)*1000 + head_lag_ms + detect_ms + submit_ms
       land_block = first n in (open, B] with ts(n)*1000 - builder_cutoff_ms >= ready_ms
       n < B  -> `WOULD_LAND_FIRST_EARLIER_BLOCK` (would_land_first = True)
       n == B -> `SAME_BLOCK_PRIORITY_RACE`        (None: ordering inside B is the builder's; the winner's priority fee is
                                                     recorded, a direct coinbase tip is not visible in the receipt)
       none   -> `LOST_TOO_SLOW`                     (False)
  3. Economics at the oracle prices at the END of block B (`price_state = "end_of_block_B"`), Aave oracle USD (8 dp):
       gross_bonus_usd = collateral_amount x P_coll - debt_to_cover x P_debt
       flash_fee_usd   = debt_usd x flash_fee_bps (protocol constant from o1_liquidator_shadow SUPPORTED_PROTOCOLS)
       swap_cost_usd   = collateral_usd x (dex_fee_bps + impact_bps)   ASSUMED (O1 scorer defaults 25 + 35 bp)
       gas_usd         = winner gasUsed x effectiveGasPrice x P_WETH    MEASURED (the winner's receipt, a proxy for ours)
       net_bonus_usd   = gross - flash - swap - gas
Latency inputs and their provenance (every row says which, never silently assumed):
  head_lag_ms   MEASURED_UPPER_BOUND: this run's receipt time of the latest header minus its chain timestamp (cross-clock,
                includes the poll phase, so it overstates our lag - the conservative side). ASSUMED 1000 ms if unmeasured.
  submit_ms     MEASURED_RPC_RTT: this run's median public-RPC round trip (a lower bound for a builder submission).
                Overridden by `latency_overrides` (e.g. Lane B's measured submit-to-land, docs/pending/W61_LIQ_LANE_B_GAPS B2)
                with source MEASURED_EXTERNAL.
  detect_ms     ASSUMED 200 ms (health check + bundle build) until a measured figure is supplied.
  builder_cutoff_ms  ASSUMED 1000 ms before the next block's timestamp.

Outputs
  * `data/recorders/o1_liquidation_shadow.jsonl`: one sealed row per liquidation (event id = tx hash : log index; the tx
    hash is stored without its 0x prefix, borrower / liquidator only as sha256 tags).
  * `state/paper/o1_liquidation_shadow_cursor.json`: last fully scanned block (resume; a crash between append and cursor
    re-logs a few rows, and the summary dedupes by event id).
  * `state/paper/o1_liquidation_shadow_daily.json`: sealed per-UTC-day summary (chain clock) plus the trailing 7-day
    "week" block with `week_complete` once seven full days are logged.

CLI
  python -m apex.liq_desk.o1_liquidation_shadow_log --fixture
  python -m apex.liq_desk.o1_liquidation_shadow_log --allow-network --loop --interval-s 300   # keep running for the week
  The public node (publicnode, no key) serves eth_call state only for recent blocks (~128; older reads answer 403,
  measured 2026-12-04), so the log must run continuously: an event older than `state_window_blocks` is logged with
  `UNDETERMINED_STATE_UNAVAILABLE` rather than guessed. An archive RPC (owner's key, Lane B review) would lift that.
  python -m apex.liq_desk.o1_liquidation_shadow_log --summary-only
"""
from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from apex import live_public_feeds as lpf
from apex import live_recorders_suite as lrs
from apex.liq_desk.o1_liquidator_shadow import SUPPORTED_PROTOCOLS

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PROHIBITS_PRICE_PUSHING: bool = True
READ_ONLY_PUBLIC_DATA: bool = True
SCHEMA: str = "apex.liq_desk.o1_liquidation_shadow.v1"
ROW_SCHEMA: str = "apex.liq_desk.o1_liquidation_shadow_row.v1"

DEFAULT_ROWS_PATH = Path("data/recorders/o1_liquidation_shadow.jsonl")
DEFAULT_CURSOR_PATH = Path("state/paper/o1_liquidation_shadow_cursor.json")
DEFAULT_SUMMARY_PATH = Path("state/paper/o1_liquidation_shadow_daily.json")
USER_AGENT = "apex-public-feeds/1"
MAX_RESPONSE_BYTES = 8 * 1024 * 1024

# keccak256("LiquidationCall(address,address,address,uint256,uint256,address,bool)"), split for the hex64 secret lint
TOPIC_LIQUIDATION_CALL = "0x" + "e413a321e8681d831f4dbccbca790d29" + "52b56f977908e45be37335533e005286"
SEL_GET_USER_ACCOUNT_DATA = "0xbf92857c"
SEL_GET_ASSET_PRICE = "0xb3596f07"
SEL_DECIMALS = "0x313ce567"

_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)
_ZERO = Decimal(0)
_BPS = Decimal(10_000)
_E18 = Decimal(10) ** 18
_E8 = Decimal(10) ** 8

TransportFn = Callable[[str, Any, float], Any]          # (url, json-rpc payload, timeout_s) -> decoded JSON
ClockFn = Callable[[], int]


class O1LogError(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code


@dataclass(frozen=True)
class PoolSpec:
    key: str
    protocol: str            # key into o1_liquidator_shadow.SUPPORTED_PROTOCOLS
    chain: str
    rpc_url: str
    pool: str
    oracle: str
    weth: str
    note: str = ""


DEFAULT_POOLS: tuple[PoolSpec, ...] = (
    PoolSpec(key="aave_v3_ethereum", protocol="aave", chain="ethereum", rpc_url="https://ethereum-rpc.publicnode.com",
             pool="0x87870bca3f3fd6335c3f4ce8392d69350b4fa4e2", oracle="0x54586be62e3c3580375ae3723c145253060ca0c2",
             weth="0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",
             note="Aave V3 Ethereum core market; oracle prices in USD with 8 decimals."),
)


@dataclass(frozen=True)
class O1LogConfig:
    lookback_blocks: int = 5
    confirmations: int = 6
    max_blocks_per_run: int = 100
    state_window_blocks: int = 120      # the public node answers eth_call at older blocks with 403 (no archive state)
    rpc_min_interval_s: float = 0.6     # pacing between real calls
    logs_chunk_blocks: int = 100
    detect_ms_assumed: int = 200
    builder_cutoff_ms_assumed: int = 1000
    head_lag_ms_assumed: int = 1000
    submit_ms_assumed: int = 300
    dex_fee_bps_assumed: Decimal = Decimal("25")
    impact_bps_assumed: Decimal = Decimal("35")
    timeout_s: float = 10.0
    chunk_pause_s: float = 3.0          # public nodes answer back-to-back eth_getLogs with 403 (seen 2026-12-04)


# --------------------------------------------------------------------------- transport & guard
_ALLOWED_METHODS = frozenset({"eth_blockNumber", "eth_getLogs", "eth_getBlockByNumber", "eth_getTransactionReceipt", "eth_call"})
_HEX = frozenset("0123456789abcdef")


def _is_hex(s: Any, *, min_len: int = 1) -> bool:
    return isinstance(s, str) and s.startswith("0x") and len(s) >= 2 + min_len and set(s[2:].lower()) <= _HEX


def check_request(url: str, payload: Any, pools: Sequence[PoolSpec] = DEFAULT_POOLS) -> None:
    """Only read-only JSON-RPC to an allowlisted public node: logs of the pool's LiquidationCall, headers, receipts, and
    eth_call of three view selectors (health, oracle price, token decimals)."""
    parts = urlsplit(url) if isinstance(url, str) else None
    if parts is None or parts.scheme != "https" or parts.username or parts.password or parts.port or parts.query:
        raise O1LogError("REFUSED_REQUEST", "url")
    pool = next((p for p in pools if urlsplit(p.rpc_url).hostname == parts.hostname), None)
    if pool is None or not isinstance(payload, Mapping) or set(payload) != {"jsonrpc", "id", "method", "params"}:
        raise O1LogError("REFUSED_REQUEST", "host/payload")
    method, params = payload["method"], payload["params"]
    if method not in _ALLOWED_METHODS or not isinstance(params, list):
        raise O1LogError("REFUSED_REQUEST", "method")
    if method == "eth_getLogs":
        flt = params[0] if len(params) == 1 and isinstance(params[0], Mapping) else None
        if (flt is None or set(flt) != {"address", "topics", "fromBlock", "toBlock"} or str(flt["address"]).lower() != pool.pool
                or flt["topics"] != [TOPIC_LIQUIDATION_CALL]):
            raise O1LogError("REFUSED_REQUEST", "logs filter")
    elif method == "eth_call":
        call = params[0] if len(params) == 2 and isinstance(params[0], Mapping) else None
        if call is None or set(call) != {"to", "data"} or not _is_hex(call["data"], min_len=8):
            raise O1LogError("REFUSED_REQUEST", "call shape")
        to, sel = str(call["to"]).lower(), call["data"][:10]
        ok = ((to == pool.pool and sel == SEL_GET_USER_ACCOUNT_DATA) or (to == pool.oracle and sel == SEL_GET_ASSET_PRICE)
              or (sel == SEL_DECIMALS and len(call["data"]) == 10))
        if not ok:
            raise O1LogError("REFUSED_REQUEST", "call target")


def refusing_transport(url: str, payload: Any, timeout_s: float) -> Any:
    raise O1LogError("NETWORK_DISABLED", "allow_network is False")


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        raise O1LogError("REFUSED_REDIRECT", "redirect")


def urllib_transport(url: str, payload: Any, timeout_s: float) -> Any:
    check_request(url, payload)
    data = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Accept": "application/json", "Content-Type": "application/json", "User-Agent": USER_AGENT})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _RefuseRedirect())
    try:
        with opener.open(req, timeout=float(timeout_s)) as resp:
            body = resp.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        raise O1LogError("AUTH_REQUIRED_BLOCKED" if code in (401, 403) else "HTTP_ERROR", f"status {code}") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise O1LogError("UNREACHABLE", "network") from None
    if len(body) > MAX_RESPONSE_BYTES:
        raise O1LogError("RESPONSE_TOO_LARGE", "body")
    try:
        return lpf.decode_json(body)
    except lpf.FeedError as exc:
        raise O1LogError("MALFORMED_JSON", exc.reason) from None


def wall_clock_ms() -> int:
    return time.time_ns() // 1_000_000


class Rpc:
    """Counts calls, measures round trips (PC monotonic durations, never timestamps) and records the highest block read."""

    def __init__(self, pool: PoolSpec, transport: TransportFn, timeout_s: float) -> None:
        self.pool, self.transport, self.timeout_s = pool, transport, timeout_s
        self.rtts_ms: list[int] = []
        self.calls = 0

    def call(self, method: str, params: list) -> Any:
        self.calls += 1
        payload = {"jsonrpc": "2.0", "id": self.calls, "method": method, "params": params}
        t0 = time.perf_counter_ns()
        doc = self.transport(self.pool.rpc_url, payload, self.timeout_s)
        self.rtts_ms.append(max(0, (time.perf_counter_ns() - t0) // 1_000_000))
        if not isinstance(doc, Mapping) or "error" in doc or "result" not in doc:
            raise O1LogError("RPC_ERROR", method)
        return doc["result"]


# --------------------------------------------------------------------------- decoding (pure)
def _word(data: str, i: int) -> int:
    body = data[2:]
    chunk = body[64 * i: 64 * (i + 1)]
    if len(chunk) != 64:
        raise O1LogError("BAD_ABI", f"word {i}")
    return int(chunk, 16)


def _addr_from_topic(topic: str) -> str:
    if not _is_hex(topic, min_len=64):
        raise O1LogError("BAD_LOG", "topic")
    return "0x" + topic[-40:].lower()


def _tag(addr: str) -> str:
    return hashlib.sha256(addr.lower().encode("ascii")).hexdigest()[:16]


def decode_liquidation_log(log: Mapping[str, Any]) -> dict[str, Any]:
    topics = log.get("topics")
    if not isinstance(topics, list) or len(topics) != 4 or str(topics[0]).lower() != TOPIC_LIQUIDATION_CALL:
        raise O1LogError("BAD_LOG", "topics")
    data = log.get("data")
    if not _is_hex(data, min_len=64 * 4):
        raise O1LogError("BAD_LOG", "data")
    txh = str(log.get("transactionHash", "")).lower()
    if not _is_hex(txh, min_len=64) or len(txh) != 66:
        raise O1LogError("BAD_LOG", "tx hash")
    return {
        "block": int(log["blockNumber"], 16), "tx_index": int(log["transactionIndex"], 16), "log_index": int(log["logIndex"], 16),
        "tx_hash": txh[2:],                                         # stored without 0x (it is public, not a secret)
        "collateral_asset": _addr_from_topic(topics[1]), "debt_asset": _addr_from_topic(topics[2]),
        "user": _addr_from_topic(topics[3]),
        "debt_to_cover_raw": _word(data, 0), "collateral_amount_raw": _word(data, 1),
        "liquidator": "0x" + data[2 + 64 * 2:2 + 64 * 3][-40:].lower(), "receive_a_token": _word(data, 3) != 0,
    }


def decode_health_factor(result: Any) -> Decimal:
    if not _is_hex(result, min_len=64 * 6):
        raise O1LogError("BAD_ABI", "getUserAccountData")
    return Decimal(_word(result, 5)) / _E18


# --------------------------------------------------------------------------- the landing model (pure)
def landing_verdict(block: int, open_since_block: int | None, block_ts_s: Mapping[int, int], latency: Mapping[str, Mapping[str, Any]],
                    *, state_known: bool = True) -> dict[str, Any]:
    """Would our transaction have landed before the winner's in `block`? Uses only blocks <= `block` (chain clock)."""
    if any(n > block for n in block_ts_s):
        raise O1LogError("LOOKAHEAD", "a block after the event was supplied")
    if not state_known:
        return {"verdict": "UNDETERMINED_STATE_UNAVAILABLE", "would_land_first": None}
    if open_since_block is None:
        return {"verdict": "LOST_SAME_BLOCK_BACKRUN", "would_land_first": False,
                "note": "trigger inside the winner's block; only an oracle-update backrun/OEV auction wins it, not latency"}
    lat = {k: int(v["ms"]) for k, v in latency.items()}
    ready_ms = block_ts_s[open_since_block] * 1000 + lat["head_lag_ms"] + lat["detect_ms"] + lat["submit_ms"]
    land = next((n for n in range(open_since_block + 1, block + 1)
                 if n in block_ts_s and block_ts_s[n] * 1000 - lat["builder_cutoff_ms"] >= ready_ms), None)
    out = {"ready_chain_ms": ready_ms, "our_land_block": land, "open_blocks_before_winner": block - open_since_block}
    if land is None:
        out.update(verdict="LOST_TOO_SLOW", would_land_first=False)
    elif land < block:
        out.update(verdict="WOULD_LAND_FIRST_EARLIER_BLOCK", would_land_first=True)
    else:
        out.update(verdict="SAME_BLOCK_PRIORITY_RACE", would_land_first=None)
    return out


def liquidation_economics(ev: Mapping[str, Any], *, p_coll: Decimal, p_debt: Decimal, p_weth: Decimal, dec_coll: int,
                          dec_debt: int, gas_used: int, effective_gas_price_wei: int, protocol: str,
                          cfg: O1LogConfig) -> dict[str, Any]:
    spec = SUPPORTED_PROTOCOLS[protocol]
    with localcontext(_CTX):
        coll_usd = Decimal(ev["collateral_amount_raw"]) / (Decimal(10) ** dec_coll) * p_coll
        debt_usd = Decimal(ev["debt_to_cover_raw"]) / (Decimal(10) ** dec_debt) * p_debt
        gross = coll_usd - debt_usd
        flash = debt_usd * spec.flash_loan_fee_bps / _BPS
        swap = coll_usd * (cfg.dex_fee_bps_assumed + cfg.impact_bps_assumed) / _BPS
        gas = Decimal(gas_used) * Decimal(effective_gas_price_wei) / _E18 * p_weth
        net = gross - flash - swap - gas
        q = Decimal("0.01")
        return {
            "collateral_usd": coll_usd.quantize(q), "debt_usd": debt_usd.quantize(q), "gross_bonus_usd": gross.quantize(q),
            "gross_bonus_bps_of_debt": (gross / debt_usd * _BPS).quantize(q) if debt_usd > 0 else None,
            "flash_fee_usd": flash.quantize(q), "swap_cost_usd": swap.quantize(q), "gas_usd": gas.quantize(q),
            "net_bonus_usd": net.quantize(q), "price_state": "end_of_block_B",
            "cost_provenance": {"flash_fee": "PROTOCOL_CONSTANT", "swap": "ASSUMED", "gas": "MEASURED_WINNER_RECEIPT"},
        }


def _seal_row(row: dict[str, Any]) -> dict[str, Any]:
    row = lrs._canonicalize(row)
    row["row_sha256"] = lrs.sha256_canonical(row)
    return row


def verify_row(row: Any) -> bool:
    if not isinstance(row, Mapping) or row.get("schema") != ROW_SCHEMA:
        return False
    body = {k: v for k, v in row.items() if k != "row_sha256"}
    try:
        return row.get("row_sha256") == lrs.sha256_canonical(body)
    except Exception:  # noqa: BLE001
        return False


# --------------------------------------------------------------------------- one event (I/O over the Rpc)
def _block_ts(rpc: Rpc, n: int, cache: dict[int, int]) -> int:
    if n not in cache:
        hdr = rpc.call("eth_getBlockByNumber", [hex(n), False])
        if not isinstance(hdr, Mapping) or not _is_hex(hdr.get("timestamp")):
            raise O1LogError("BAD_HEADER", str(n))
        cache[n] = int(hdr["timestamp"], 16)
    return cache[n]


def _call(rpc: Rpc, to: str, data: str, block: int) -> Any:
    return rpc.call("eth_call", [{"to": to, "data": data}, hex(block)])


def _pad_addr(addr: str) -> str:
    return "0" * 24 + addr[2:].lower()


def build_event_row(rpc: Rpc, log: Mapping[str, Any], *, latency: Mapping[str, Mapping[str, Any]], cfg: O1LogConfig,
                    ts_cache: dict[int, int], dec_cache: dict[str, int], scan_id: str, head_block: int | None = None) -> dict[str, Any]:
    pool = rpc.pool
    ev = decode_liquidation_log(log)
    b = ev["block"]
    max_read = b
    ts = {b: _block_ts(rpc, b, ts_cache)}
    hfs: list[dict[str, Any]] = []
    open_since: int | None = None
    state_known = True
    in_window = head_block is None or head_block - (b - cfg.lookback_blocks) <= cfg.state_window_blocks
    if not in_window:
        state_known = False
        hfs.append({"block": b - 1, "error": "OUTSIDE_PUBLIC_STATE_WINDOW"})
    for k in range(1, (cfg.lookback_blocks if in_window else 0) + 1):
        n = b - k
        try:
            hf = decode_health_factor(_call(rpc, pool.pool, SEL_GET_USER_ACCOUNT_DATA + _pad_addr(ev["user"]), n))
        except O1LogError as exc:
            if k == 1:
                state_known = False
            hfs.append({"block": n, "error": exc.code})
            break
        hfs.append({"block": n, "health_factor": hf})
        if hf >= 1:
            break
        open_since = n
        ts[n] = _block_ts(rpc, n, ts_cache)
    if open_since is not None:
        for n in range(open_since, b + 1):
            ts[n] = _block_ts(rpc, n, ts_cache)
    lower_bound = open_since is not None and open_since == b - cfg.lookback_blocks
    verdict = landing_verdict(b, open_since, ts, latency, state_known=state_known)
    econ: dict[str, Any] | None = None
    econ_error = None
    try:
        if not in_window:
            raise O1LogError("OUTSIDE_PUBLIC_STATE_WINDOW", "prices at block B not served")
        receipt = rpc.call("eth_getTransactionReceipt", ["0x" + ev["tx_hash"]])
        gas_used = int(receipt["gasUsed"], 16)
        egp = int(receipt["effectiveGasPrice"], 16)
        for asset in (ev["collateral_asset"], ev["debt_asset"], pool.weth):
            if asset not in dec_cache:
                # decimals() is an immutable token constant, so reading it at "latest" leaks no future information
                dec_cache[asset] = int(rpc.call("eth_call", [{"to": asset, "data": SEL_DECIMALS}, "latest"]), 16)

        def price(asset: str) -> Decimal:
            return Decimal(int(_call(rpc, pool.oracle, SEL_GET_ASSET_PRICE + _pad_addr(asset), b), 16)) / _E8

        econ = liquidation_economics(ev, p_coll=price(ev["collateral_asset"]), p_debt=price(ev["debt_asset"]),
                                     p_weth=price(pool.weth), dec_coll=dec_cache[ev["collateral_asset"]],
                                     dec_debt=dec_cache[ev["debt_asset"]], gas_used=gas_used, effective_gas_price_wei=egp,
                                     protocol=pool.protocol, cfg=cfg)
        econ["winner_effective_gas_price_gwei"] = (Decimal(egp) / Decimal(10 ** 9)).quantize(Decimal("0.001"))
        econ["coinbase_tip_measured"] = False
    except (O1LogError, KeyError, TypeError, ValueError) as exc:
        econ_error = exc.code if isinstance(exc, O1LogError) else type(exc).__name__
    return _seal_row({
        "schema": ROW_SCHEMA, "scan_id": scan_id, "pool": pool.key, "protocol": pool.protocol, "chain": pool.chain,
        "event_id": f"{ev['tx_hash']}:{ev['log_index']}", "block": b, "block_ts_s": ts[b],
        "utc_day": datetime.fromtimestamp(ts[b], tz=timezone.utc).strftime("%Y-%m-%d"),
        "tx_hash": ev["tx_hash"], "tx_index": ev["tx_index"], "log_index": ev["log_index"],
        "collateral_asset": ev["collateral_asset"], "debt_asset": ev["debt_asset"],
        "borrower_tag": _tag(ev["user"]), "liquidator_tag": _tag(ev["liquidator"]), "receive_a_token": ev["receive_a_token"],
        "health_factor_before": hfs, "open_since_block": open_since, "open_since_lower_bound": lower_bound,
        "landing": verdict, "latency_inputs": latency, "economics": econ, "economics_error": econ_error,
        "max_block_read": max(max(ts), max_read), "clock": "chain_seconds",
    })


# --------------------------------------------------------------------------- one scan (I/O shell)
def measure_latency(rpc: Rpc, latest_hdr: Mapping[str, Any], receipt_ms: int, cfg: O1LogConfig,
                    overrides: Mapping[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    head_lag = receipt_ms - int(latest_hdr["timestamp"], 16) * 1000
    lat: dict[str, dict[str, Any]] = {
        "head_lag_ms": ({"ms": head_lag, "source": "MEASURED_UPPER_BOUND_CROSS_CLOCK"} if 0 <= head_lag <= 60_000
                        else {"ms": cfg.head_lag_ms_assumed, "source": "ASSUMED"}),
        "submit_ms": ({"ms": int(statistics.median(rpc.rtts_ms)), "source": "MEASURED_RPC_RTT_LOWER_BOUND"} if rpc.rtts_ms
                      else {"ms": cfg.submit_ms_assumed, "source": "ASSUMED"}),
        "detect_ms": {"ms": cfg.detect_ms_assumed, "source": "ASSUMED"},
        "builder_cutoff_ms": {"ms": cfg.builder_cutoff_ms_assumed, "source": "ASSUMED"},
    }
    for key, value in (overrides or {}).items():
        if key in lat and type(value) is int and 0 <= value <= 600_000:
            lat[key] = {"ms": value, "source": "MEASURED_EXTERNAL"}
    return lat


def run_scan(*, pool: PoolSpec = DEFAULT_POOLS[0], allow_network: bool = False, transport: TransportFn | None = None,
             clock: ClockFn = wall_clock_ms, cfg: O1LogConfig | None = None, rows_path: Path | None = DEFAULT_ROWS_PATH,
             cursor_path: Path | None = DEFAULT_CURSOR_PATH, summary_path: Path | None = DEFAULT_SUMMARY_PATH,
             latency_overrides: Mapping[str, Any] | None = None,
             sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    c = cfg or O1LogConfig()
    tx = transport if transport is not None else (urllib_transport if allow_network else refusing_transport)
    if transport is None and allow_network:
        last = [0.0]

        def paced(url: str, payload: Any, timeout_s: float) -> Any:
            wait = c.rpc_min_interval_s - (time.monotonic() - last[0])
            if wait > 0:
                sleep(wait)
            try:
                return urllib_transport(url, payload, timeout_s)
            finally:
                last[0] = time.monotonic()
        tx = paced
    rpc = Rpc(pool, tx, c.timeout_s)
    errors: list[dict[str, str]] = []
    rows: list[dict[str, Any]] = []
    try:
        latest = int(rpc.call("eth_blockNumber", []), 16)
        hdr = rpc.call("eth_getBlockByNumber", ["latest", False])
        hdr_receipt = int(clock())
    except O1LogError as exc:
        return {"status": "NO_CHAIN_ACCESS", "errors": [{"source": "head", "code": exc.code}], "rows": []}
    cursor = None
    if cursor_path is not None and cursor_path.is_file():
        try:
            cursor = json.loads(cursor_path.read_text(encoding="utf-8")).get(pool.key)
        except (OSError, ValueError, AttributeError):
            errors.append({"source": "cursor", "code": "CORRUPT_CURSOR_RESTART"})
    safe_to = latest - c.confirmations
    start = (cursor + 1) if type(cursor) is int else safe_to - c.max_blocks_per_run + 1
    if safe_to - start + 1 > c.max_blocks_per_run:
        errors.append({"source": "cursor", "code": "BACKLOG_SKIPPED_OLD_STATE_UNSERVED"})
        start = safe_to - c.max_blocks_per_run + 1
    latency = measure_latency(rpc, hdr, hdr_receipt, c, latency_overrides)
    scan_id = f"o1scan-{hdr_receipt}"
    ts_cache: dict[int, int] = {}
    dec_cache: dict[str, int] = {}
    scanned_to = start - 1
    for lo in range(start, safe_to + 1, c.logs_chunk_blocks):
        hi = min(lo + c.logs_chunk_blocks - 1, safe_to)
        if lo > start and transport is None:
            sleep(c.chunk_pause_s)
        try:
            logs = rpc.call("eth_getLogs", [{"address": pool.pool, "topics": [TOPIC_LIQUIDATION_CALL],
                                             "fromBlock": hex(lo), "toBlock": hex(hi)}])
        except O1LogError as exc:
            errors.append({"source": f"logs:{lo}-{hi}", "code": exc.code})
            break
        for log in sorted(logs or [], key=lambda x: (int(x["blockNumber"], 16), int(x["logIndex"], 16))):
            try:
                rows.append(build_event_row(rpc, log, latency=latency, cfg=c, ts_cache=ts_cache, dec_cache=dec_cache,
                                            scan_id=scan_id, head_block=latest))
            except (O1LogError, KeyError, ValueError, TypeError) as exc:
                errors.append({"source": "event", "code": exc.code if isinstance(exc, O1LogError) else type(exc).__name__})
        scanned_to = hi
    if rows_path is not None:
        for r in rows:
            lrs.append_jsonl_record(rows_path, r)
    if cursor_path is not None and scanned_to >= start:
        prev = {}
        if cursor_path.is_file():
            try:
                prev = json.loads(cursor_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                prev = {}
        prev = prev if isinstance(prev, dict) else {}
        prev[pool.key] = scanned_to
        lrs.write_json_atomic(cursor_path, prev)
    summary = None
    if summary_path is not None and rows_path is not None:
        summary = write_summary(rows_path, summary_path, now_ms=int(clock()))
    return {"status": "OK" if not errors else "DEGRADED", "scanned": [start, scanned_to], "rows": rows, "errors": errors,
            "latency": latency, "rpc_calls": rpc.calls, "summary": summary}


# --------------------------------------------------------------------------- daily summary (pure over the log)
def read_rows(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            doc = json.loads(line, parse_float=Decimal)
        except ValueError:
            continue
        if isinstance(doc, dict):
            out.append(doc)
    return out


def summarize(rows: Sequence[Mapping[str, Any]], now_ms: int) -> dict[str, Any]:
    """Per UTC day (chain clock): counts per verdict and the net bonus we would have taken. Dedupes by event id; a row
    whose seal fails is counted as tampered and left out."""
    seen: dict[str, Mapping[str, Any]] = {}
    tampered = 0
    for r in rows:
        if not verify_row(r):
            tampered += 1
            continue
        seen.setdefault(str(r["event_id"]), r)
    days: dict[str, dict[str, Any]] = {}
    for r in seen.values():
        d = days.setdefault(r["utc_day"], {"events": 0, "verdicts": {}, "gross_bonus_usd": _ZERO, "net_bonus_usd": _ZERO,
                                           "won_net_bonus_usd": _ZERO, "won_events": 0, "latency_sources": {}})
        d["events"] += 1
        v = r["landing"]["verdict"]
        d["verdicts"][v] = d["verdicts"].get(v, 0) + 1
        econ = r.get("economics") or {}
        if econ:
            d["gross_bonus_usd"] += Decimal(str(econ["gross_bonus_usd"]))
            d["net_bonus_usd"] += Decimal(str(econ["net_bonus_usd"]))
            if r["landing"].get("would_land_first") is True:
                d["won_events"] += 1
                d["won_net_bonus_usd"] += Decimal(str(econ["net_bonus_usd"]))
        for k, v2 in (r.get("latency_inputs") or {}).items():
            src = f"{k}:{v2.get('source')}"
            d["latency_sources"][src] = d["latency_sources"].get(src, 0) + 1
    today = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    complete = sorted(k for k in days if k < today)
    week_days = complete[-7:]
    week = {"days": week_days, "week_complete": len(week_days) == 7, "events": sum(days[k]["events"] for k in week_days),
            "won_events": sum(days[k]["won_events"] for k in week_days),
            "won_net_bonus_usd": sum((days[k]["won_net_bonus_usd"] for k in week_days), _ZERO),
            "note": "a full UTC day only counts once it has ended (chain clock); days with no scan are not filled in"}
    doc = lrs._canonicalize({"schema": SCHEMA + ".daily", "paper_shadow_only": PAPER_SHADOW_ONLY,
                             "live_order_capable": LIVE_ORDER_CAPABLE, "generated_ms": now_ms, "events_logged": len(seen),
                             "tampered_rows_ignored": tampered, "days": days, "week": week})
    doc["summary_sha256"] = lrs.sha256_canonical(doc)
    return doc


def write_summary(rows_path: Path, summary_path: Path, *, now_ms: int) -> dict[str, Any]:
    doc = summarize(read_rows(rows_path), now_ms)
    lrs.write_json_atomic(summary_path, doc)
    return doc


# --------------------------------------------------------------------------- deterministic fixture chain
FIXTURE_LATEST = 21_000_120
FIXTURE_T0_S = 1_796_380_800


def fixture_transport(*, liquidations: Sequence[tuple[int, str, int]] = ((21_000_100, "slow", 0), (21_000_105, "backrun", 0)),
                      pool: PoolSpec = DEFAULT_POOLS[0]) -> TransportFn:
    """A fake chain: 12 s blocks; a 'slow' liquidation open for 4 blocks before the winner, a 'backrun' one triggered in
    the winner's block. WETH 3000, debt USDC 1.00 (6 dp), collateral WETH (18 dp)."""
    usdc = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
    users = {kind: "0x" + f"{i + 1:040x}" for i, (_, kind, _) in enumerate(liquidations)}
    by_block = {b: (kind, users[kind]) for b, kind, _ in liquidations}

    def hf_at(user: str, n: int) -> int:
        for b, (kind, u) in by_block.items():
            if u == user:
                if kind == "backrun":
                    return 1_010_000_000_000_000_000 if n < b else 990_000_000_000_000_000
                return 1_050_000_000_000_000_000 if n < b - 4 else 970_000_000_000_000_000
        return 2 * 10 ** 18

    def word(v: int) -> str:
        return f"{v:064x}"

    def tx(url: str, payload: Any, timeout_s: float) -> Any:
        check_request(url, payload, (pool,))
        m, p = payload["method"], payload["params"]
        if m == "eth_blockNumber":
            res: Any = hex(FIXTURE_LATEST)
        elif m == "eth_getBlockByNumber":
            n = FIXTURE_LATEST if p[0] == "latest" else int(p[0], 16)
            res = {"number": hex(n), "timestamp": hex(FIXTURE_T0_S + (n - 21_000_000) * 12)}
        elif m == "eth_getLogs":
            lo, hi = int(p[0]["fromBlock"], 16), int(p[0]["toBlock"], 16)
            res = []
            for i, (b, (kind, user)) in enumerate(sorted(by_block.items())):
                if lo <= b <= hi:
                    data = "0x" + word(1_500 * 10 ** 6) + word(525 * 10 ** 15) + word(int("beef", 16)) + word(0)
                    res.append({"blockNumber": hex(b), "transactionIndex": hex(3), "logIndex": hex(7),
                                "transactionHash": "0x" + f"{b:064x}", "data": data,
                                "topics": [TOPIC_LIQUIDATION_CALL, "0x" + "0" * 24 + pool.weth[2:], "0x" + "0" * 24 + usdc[2:],
                                           "0x" + "0" * 24 + user[2:]]})
        elif m == "eth_getTransactionReceipt":
            res = {"gasUsed": hex(400_000), "effectiveGasPrice": hex(20 * 10 ** 9)}
        else:
            call, block = p
            data = call["data"]
            if data.startswith(SEL_GET_USER_ACCOUNT_DATA):
                res = "0x" + word(0) * 5 + word(hf_at("0x" + data[-40:], int(block, 16)))
            elif data.startswith(SEL_GET_ASSET_PRICE):
                res = "0x" + word(3000 * 10 ** 8 if data[-40:] == pool.weth[2:] else 10 ** 8)
            else:
                res = "0x" + word(6 if call["to"] == usdc else 18)
        return {"jsonrpc": "2.0", "id": payload["id"], "result": res}
    return tx


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="O1 realized-liquidation shadow log (read-only)")
    ap.add_argument("--allow-network", action="store_true")
    ap.add_argument("--fixture", action="store_true")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loop", action="store_true", help="scan every --interval-s (keeps events inside the public state window)")
    ap.add_argument("--interval-s", type=float, default=300.0)
    ap.add_argument("--max-runs", type=int, default=0)
    ap.add_argument("--summary-only", action="store_true")
    ap.add_argument("--rows", default=str(DEFAULT_ROWS_PATH))
    ap.add_argument("--cursor", default=str(DEFAULT_CURSOR_PATH))
    ap.add_argument("--summary", default=str(DEFAULT_SUMMARY_PATH))
    ap.add_argument("--latency-overrides", default=None, help="JSON file {head_lag_ms|submit_ms|detect_ms|builder_cutoff_ms: int}")
    a = ap.parse_args(argv)
    rows, cursor, summary = Path(a.rows), Path(a.cursor), Path(a.summary)
    if a.summary_only:
        print(json.dumps(write_summary(rows, summary, now_ms=wall_clock_ms())["week"], indent=1))
        return 0
    overrides = json.loads(Path(a.latency_overrides).read_text(encoding="utf-8")) if a.latency_overrides else None
    transport = fixture_transport() if a.fixture else None
    clock = (lambda: (FIXTURE_T0_S + 120 * 12) * 1000 + 800) if a.fixture else wall_clock_ms
    if a.loop and not 60.0 <= a.interval_s <= 1200.0:
        ap.error("--interval-s must be 60..1200 s: the public node serves state for about 128 blocks (~25 min)")
    n = 0
    while True:
        res = run_scan(allow_network=a.allow_network, transport=transport, clock=clock, rows_path=rows, cursor_path=cursor,
                       summary_path=summary, latency_overrides=overrides)
        print(json.dumps({"status": res["status"], "scanned": res.get("scanned"), "events": len(res["rows"]),
                          "verdicts": [r["landing"]["verdict"] for r in res["rows"]], "errors": res["errors"][:5],
                          "latency": res.get("latency")}, indent=1, default=str), flush=True)
        n += 1
        if not a.loop or a.fixture or (a.max_runs and n >= a.max_runs):
            return 0 if res["status"] != "NO_CHAIN_ACCESS" else 2
        time.sleep(a.interval_s)


if __name__ == "__main__":
    raise SystemExit(main())
