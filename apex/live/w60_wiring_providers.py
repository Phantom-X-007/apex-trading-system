"""Wave 61 B4 (Lane B): read-only providers the Wave 60 modules fail closed without. DISARMED, UNWIRED, NEVER SENDS AN ORDER.

Each Wave 60 module refuses to act on an unknown (halt + RECONCILE_REQUIRED, FOREIGN_ORDER, filled_qty None, the HYPE leg holds)
until the live wiring hands it a provider. This module holds those providers, so the owner-approved wiring is one line per hook:

  stage5_7_live_executors   PredictionPositionReader -> PredictionArbLiveExecutor(position_reader=)        shares held, Decimal | None
                            HLPerpPositionReader     -> DeribitVolLiveExecutor(hedge_position_reader=)     signed perp size | None
                            deribit_option_position_reader -> DeribitVolLiveExecutor(option_position_reader=)
                            resolve_signer_address   -> DefiClmmYieldLiveExecutor(signer_address=)  (refuse to build on None)
                            with_expected_amounts_out -> RebalancePlan.expected_amounts_out (exact Uniswap V3 burn math)
  fleet_reconciler          CloidOwnership           -> RailAdapter(owns=)          exact prefix / recorded-id membership only
                            exch_stops_intents       -> reconcile_boot(intents=)    this machine's resting protective stops
  live_ws_streams           OkxCtValProvider         -> make_parser("okx", ct_val=provider.ct_val_map(inst_ids))
                            DeribitContractSizeProvider (contract_size per instrument; live_ws_streams has no hook for it yet)
                            BinanceListenKeyUrl      -> MainnetWsStreamRunner(url=)  (USD-M only; spot REST listen keys are gone)
  hl_carry_and_fade_bridge  HypeSpotHeldFracReader   -> BridgeInputs(spot_held_frac=) read every cycle

Rules. Read paths only: venue reads go through the transports' own read paths and gates (block_reason / allow_network), and the
public-endpoint providers make no request unless allow_network is True AND a fetcher was injected (none is ever a default). Unknown is
None, never 0 and never a guess: a raised read, a malformed or ambiguous answer (two rows for one key), a float, NaN or Inf all read
as None. Money and sizes are exact Decimal. No module imports this one (tests/test_live_reachability.py), so LIVE_ORDER_CAPABLE is
False and that is literally true: wiring a provider into a runner is the owner's Lane B step.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from dataclasses import replace
from decimal import ROUND_FLOOR, Decimal, localcontext
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlencode

from . import deribit_mt5_pred_transports as T
from . import exch_stops as xs
from . import live_ws_streams as W
from . import stage5_7_live_executors as S

LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "READ_ONLY_PROVIDERS_UNWIRED"
STRICT_MAINNET_ONLY = True

HttpRequest = Callable[[str, str, Mapping[str, str], Optional[str]], Tuple[int, Any]]   # (method, url, headers, body) -> (status, text)
POLY_BALANCE_PATH = "/balance-allowance"           # CLOB L2 GET; signed over the path WITHOUT its query (py_clob_client does the same)
KALSHI_POSITIONS_PATH = "/trade-api/v2/portfolio/positions"
OKX_INSTRUMENTS_URL = "https://www.okx.com/api/v5/public/instruments"
DERIBIT_INSTRUMENTS_URL = "https://www.deribit.com/api/v2/public/get_instruments"
BINANCE_FAPI_LISTEN_KEY_URL = "https://fapi.binance.com/fapi/v1/listenKey"
MAINNET_ORDER_PREFIX = "0x" + hashlib.sha256(b"apex.live.mainnet.order").hexdigest()[:8]   # == mainnet.ORDER_PREFIX (test-pinned)
HYPE = "HYPE"
_HEX_ID = re.compile(r"0x[0-9a-fA-F]{1,64}")
SHARED_HOST_IDS = ("apex-server",)    # == mainnet.SHARED_HOST_IDS (test-pinned): a host id two machines can share has no own tag
_DIGITS = re.compile(r"[0-9]{1,78}")
_ADDR = re.compile(r"0x[0-9a-fA-F]{40}")


def exact(x: Any) -> Optional[Decimal]:
    """x as a finite Decimal from a Decimal, an int or a numeric str; None for a float, bool, NaN, Inf or anything else."""
    if isinstance(x, (bool, float)) or not isinstance(x, (Decimal, int, str)):
        return None
    try:
        d = Decimal(x.strip() if isinstance(x, str) else x)
    except Exception:
        return None
    return d if d.is_finite() else None


def _one(rows: Iterable[Any], match: Callable[[Mapping[str, Any]], bool]) -> Tuple[int, Optional[Mapping[str, Any]]]:
    hits = [r for r in rows if isinstance(r, Mapping) and match(r)]
    return len(hits), (hits[0] if len(hits) == 1 else None)


# ============================================================================================== Stage 6: prediction share readers
class PredictionPositionReader:
    """position_reader(venue, market_id, outcome) -> outcome shares held (Decimal >= 0), or None when it cannot be known.
    polymarket: the CLOB's own balance of the outcome token (GET /balance-allowance, asset_type CONDITIONAL, 6-decimal base units),
    the token taken from the transport's configured PolymarketMarket. kalshi: GET /portfolio/positions narrowed to the ticker, every
    page until the cursor ends (pages exhausted: None); position > 0 is YES contracts, < 0 NO contracts; no row for the ticker after
    a complete scan is a known 0. Both go through the transport's own client, credentials and block_reason; each request is signed
    under the transport's lock and sent outside it, so a slow read never delays a send (an exit) on that transport."""

    def __init__(self, polymarket: Any = None, kalshi: Any = None) -> None:
        self.venues = {"polymarket": polymarket, "kalshi": kalshi}

    def __call__(self, venue: str, market_id: str, outcome: str) -> Optional[Decimal]:
        t = self.venues.get(venue) if isinstance(venue, str) else None
        if t is None or outcome not in ("YES", "NO") or not isinstance(market_id, str):
            return None
        try:
            if t.block_reason("position"):
                return None
            return self._polymarket(t, market_id, outcome) if venue == "polymarket" else self._kalshi(t, market_id, outcome)
        except Exception:
            return None

    @staticmethod
    def _polymarket(t: Any, market_id: str, outcome: str) -> Optional[Decimal]:
        m = t.markets.get(market_id)
        if not isinstance(m, T.PolymarketMarket):
            return None
        token = m.yes_token_id if outcome == "YES" else m.no_token_id
        query = urlencode([("asset_type", "CONDITIONAL"), ("token_id", token), ("signature_type", str(t.signature_type))])
        with t._lock:                                      # signed under the transport's lock ...
            headers = T.polymarket_l2_headers(address=t.address, api_key=t._api_key.reveal(), secret=t._api_secret.reveal(),
                                              passphrase=t._passphrase.reveal(), timestamp=int(t._clock_s()), method="GET",
                                              request_path=POLY_BALANCE_PATH)
            req = T.HttpRequest("GET", f"{t.base_url}{POLY_BALANCE_PATH}?{query}", POLY_BALANCE_PATH, headers)
            http = t._http
        status, doc = T._http_call(http, req)              # ... sent outside it: a slow read never holds up a send (W62 A-14)
        bal = doc.get("balance") if status == 200 and isinstance(doc, Mapping) else None
        if isinstance(bal, int) and not isinstance(bal, bool):
            bal = str(bal)
        if not isinstance(bal, str) or not _DIGITS.fullmatch(bal):
            return None
        return Decimal(bal).scaleb(-6)                     # POLY_BASE_UNITS: outcome shares carry 6 decimals

    @staticmethod
    def _kalshi_get(t: Any, path: str, query: Mapping[str, Any]) -> Tuple[int, Any]:
        """KalshiRestTransport._request for a GET, split (W62 A-14): the request is signed under the transport's lock (its signer
        and clock), the HTTP is done outside it, so paging a slow positions read never holds up a send. Same bytes, same
        fail-closed statuses (5xx and the ambiguous ones raise); tests pin it against _request."""
        with t._lock:
            headers = T.kalshi_auth_headers(key_id=t._key_id.reveal(), timestamp_ms=int(t._clock_ms()), method="GET", path=path,
                                            signer=t._signer)
            full = path + ("?" + urlencode(list(query.items())) if query else "")
            req = T.HttpRequest("GET", t.base_url + full, full, headers, b"")
            http = t._http
        status, doc = T._http_call(http, req)
        if status >= 500 or status in T.AMBIGUOUS_HTTP_STATUSES:
            raise T.TransportError(f"HTTP_{status}")
        return status, doc

    @staticmethod
    def _kalshi(t: Any, ticker: str, outcome: str) -> Optional[Decimal]:
        hits: List[Mapping[str, Any]] = []
        cursor: Optional[str] = None
        for _ in range(t.max_lookup_pages):
            query: Dict[str, Any] = {"ticker": ticker, "limit": t.page_limit, **({"cursor": cursor} if cursor else {})}
            status, doc = PredictionPositionReader._kalshi_get(t, KALSHI_POSITIONS_PATH, query)
            rows = doc.get("market_positions") if isinstance(doc, Mapping) else None
            if status != 200 or not isinstance(rows, list):
                return None
            hits += [r for r in rows if isinstance(r, Mapping) and r.get("ticker") == ticker]
            cursor = doc.get("cursor")
            if not cursor:
                break
            if not isinstance(cursor, str):
                return None
        else:
            return None                                    # ran out of pages: unresolved, never "not there"
        if len(hits) > 1:
            return None
        if not hits:
            return Decimal(0)
        r = hits[0]
        w, f = r.get("position"), r.get("position_fp")
        whole = exact(w) if type(w) is int else None                # contracts: an int, never a float
        fp = exact(f) if isinstance(f, str) else None               # the fixed-point spelling, when the venue sends it
        if (w is not None and whole is None) or (f is not None and fp is None) or (whole is not None and fp is not None and whole != fp):
            return None                                             # a field present but unreadable, or two that disagree
        pos = fp if fp is not None else whole
        if pos is None:
            return None
        return max(pos, Decimal(0)) if outcome == "YES" else max(-pos, Decimal(0))


# ============================================================================================== Stage 5: option / hedge readers
def deribit_option_position_reader(transport: Any) -> Callable[[str], Optional[Decimal]]:
    """option_position_reader from DeribitV2SignedTransport.position (private/get_position, size signed, direction checked there)."""
    def read(instrument_name: str) -> Optional[Decimal]:
        try:
            ans = transport.position(instrument_name)
            return exact(ans.get("size")) if isinstance(ans, Mapping) and ans.get("instrument_name") == instrument_name else None
        except Exception:
            return None
    return read


class HLPerpPositionReader:
    """hedge_position_reader(symbol) -> the account's signed perp size (long > 0) from clearinghouseState of the symbol's dex
    ("BTC" native, "xyz:TSLA" builder). No row for the symbol in a well-formed answer is a known 0; two rows, a missing
    assetPositions list or an unreadable size are None. info is HLUniversalTransport._info (its wire gate applies) or any
    info-endpoint callable."""

    def __init__(self, info: Callable[[Mapping[str, Any]], Any], user_address: str) -> None:
        if not callable(info) or not isinstance(user_address, str) or not _ADDR.fullmatch(user_address):
            raise ValueError("info must be callable and user_address 0x + 40 hex")
        self.info, self.user = info, user_address

    @classmethod
    def from_transport(cls, transport: Any) -> "HLPerpPositionReader":
        return cls(transport._info, transport.user_address)

    def __call__(self, symbol: str) -> Optional[Decimal]:
        try:
            dex, coin = (symbol.split(":", 1) if ":" in symbol else ("", symbol))
            if not coin or "/" in symbol or coin == coin.lower():     # a CCXT-style or lower-cased name is no HL coin: unknown, never a known 0
                return None
            st = self.info({"type": "clearinghouseState", "user": self.user, **({"dex": dex} if dex else {})})
            rows = st.get("assetPositions") if isinstance(st, Mapping) else None
            if not isinstance(rows, list) or not coin:
                return None
            n, row = _one((r.get("position") for r in rows if isinstance(r, Mapping)), lambda p: p.get("coin") == symbol)
            return Decimal(0) if n == 0 else (exact(row.get("szi")) if row is not None else None)
        except Exception:
            return None


# ============================================================================================== Stage 7: signer + CLMM amounts
def resolve_signer_address(tx_signer: Any, relay: Any, configured: Optional[str] = None) -> Tuple[Optional[str], str]:
    """(lowercase 0x address, "") when every source that states one (configured, tx_signer.address, relay.sender_address) states the
    SAME non-zero address; (None, why) otherwise. The executor falls back to tx_signer.address on None, so the wiring must refuse
    to build the executor on None rather than pass it through."""
    seen = [(name, v) for name, v in (("configured", configured), ("tx_signer.address", getattr(tx_signer, "address", None)),
                                      ("relay.sender_address", getattr(relay, "sender_address", None))) if v is not None]
    if not seen:
        return None, "SIGNER_ADDRESS_UNKNOWN"
    bad = [n for n, v in seen if not (isinstance(v, str) and _ADDR.fullmatch(v) and int(v, 16) != 0)]
    if bad:
        return None, "SIGNER_ADDRESS_INVALID:" + ",".join(bad)
    if len({v.lower() for _, v in seen}) != 1:
        return None, "SIGNER_ADDRESS_MISMATCH"
    return seen[0][1].lower(), ""


def clmm_expected_amounts_out(tick_lower: int, tick_upper: int, liquidity: int, *, current_tick: int,
                              sqrt_price_x96: Optional[int] = None) -> Optional[Tuple[int, int]]:
    """(amount0, amount1) base units that burning `liquidity` from [tick_lower, tick_upper) frees, exactly as Uniswap V3 Pool.burn
    computes it (SqrtPriceMath getAmount0Delta / getAmount1Delta, rounded down; fees not included: collect takes those on top),
    via apex.core_bridge's CLMM twin (getSqrtRatioAtTick, |tick| <= 443636). Branching follows Pool._modifyPosition on slot0.tick:
    below the range all token0, at or above it all token1 (the range edges alone fix those), inside it the slot0 sqrt_price_x96 is
    required. None when unknown (in range without slot0, ticks outside the twin's range, an amount above uint128, nothing freed)."""
    from .. import core_bridge as cb
    try:
        ints = (tick_lower, tick_upper, liquidity, current_tick) + (() if sqrt_price_x96 is None else (sqrt_price_x96,))
        if any(type(v) is not int for v in ints) or not tick_lower < tick_upper or not 0 < liquidity <= S.MAX_UINT128:
            return None
        a, b = cb._sk_sqrt_at_tick(tick_lower), cb._sk_sqrt_at_tick(tick_upper)
        if current_tick < tick_lower:
            sp = a
        elif current_tick >= tick_upper:
            sp = b
        elif sqrt_price_x96 is not None and a <= sqrt_price_x96 < b:
            sp = sqrt_price_x96
        else:
            return None
        out = cb._sk_amounts_for_liq(sp, a, b, liquidity)
        return (int(out[0]), int(out[1])) if any(out) else None
    except Exception:
        return None


def with_expected_amounts_out(pos: S.ClmmPosition, plan: S.RebalancePlan, *,
                              sqrt_price_x96: Optional[int] = None) -> Optional[S.RebalancePlan]:
    """The plan with expected_amounts_out computed from the liquidity its own decreaseLiquidity calldata burns (the executor then
    binds amount0Min / amount1Min to it within max_slippage_bp); None when the calldata or the amounts cannot be read."""
    txs = plan.txs if isinstance(plan, S.RebalancePlan) and isinstance(pos, S.ClmmPosition) else None
    if not isinstance(txs, (list, tuple)) or len(txs) != 3 or not isinstance(txs[0], S.EvmTx):
        return None
    data = txs[0].data if isinstance(txs[0].data, str) else ""
    words = S.abi_words(data, 5) if data[:10].lower() == S.SEL_DECREASE_LIQUIDITY else None
    if words is None or words[0] != pos.token_id:
        return None
    exp = clmm_expected_amounts_out(pos.tick_lower, pos.tick_upper, words[1], current_tick=pos.current_tick,
                                    sqrt_price_x96=sqrt_price_x96)
    return None if exp is None else replace(plan, expected_amounts_out=exp)


# ============================================================================================== fleet reconciler: owns / intents
def _norm_id(c: str) -> str:
    return c.lower() if _HEX_ID.fullmatch(c) else c        # HL / EVM hex ids are case-free; CEX ids (OKX clOrdId) are case-sensitive


# The reader contract for every journal a known_ids provider reads (W62 A-9): a row MAY carry the machine that wrote it under
# HOST_FIELD (exch_stops.host_id(), the name in ARMED and in the order / stop tags) and that machine's boot under BOOT_FIELD, at
# the row's top level or in its "body" (hl_universal_router envelope) or "data" (mt5 / prediction / deribit records). Writers that do
# not stamp them yet: docs/pending/W62_HOST_TAG_JOURNAL_FOLLOWUP.md.
HOST_FIELD, BOOT_FIELD = "host", "boot_id"
_UNREADABLE_HOST = ("unreadable host stamp",)          # a stamp that is not a name: some other machine's, never this one's


def _stamp(row: Mapping[str, Any], field: str) -> Any:
    for r in (row, row.get("body"), row.get("data")):
        if isinstance(r, Mapping) and r.get(field) not in (None, ""):
            return r[field]
    return None


def host_owned_ids(rows: Iterable[Tuple[Optional[str], Any, Any]], host: Optional[str] = None, *,
                   legacy_unstamped_owned: bool = False) -> FrozenSet[str]:
    """The ids, out of (id, recorded host, recorded boot) rows of ONE journal, that THIS machine (host, default exch_stops.host_id())
    may treat as its own for cancel purposes. Fails toward not-owned, so a state/ folder copied to a second machine never lets that
    machine's boot reconcile cancel the first machine's resting orders (the reconciler then halts the rail with FOREIGN_ORDER):
      a row stamped with another host (or with a stamp that is not a name) is not owned;
      a row stamped with this host is owned, unless this host's name is one machines share (SHARED_HOST_IDS): then it proves nothing
        and the row counts as unstamped;
      an UNSTAMPED row is NOT owned by default (W62 A-9 review): no writer stamps its host yet, so an unstamped row is as likely a
        copied journal's as this machine's. A caller whose ids are safe without a stamp opts in with legacy_unstamped_owned=True
        (e.g. mainnet SENT, whose ids carry the host tag CloidOwnership checks anyway); even then an unstamped row is owned only
        while no row of the journal (of any kind, with an id or not) names another host;
      a boot id recorded under two hosts makes every row of that boot unreadable (one boot runs on one machine);
      an id with any not-owned row is not owned, whatever its other rows say.
    Rows with no id still count as evidence of which hosts wrote the journal."""
    me = str(host if host is not None else xs.host_id()).strip()
    shared = not me or me.lower() in SHARED_HOST_IDS
    legacy = legacy_unstamped_owned is True
    norm: List[Tuple[Optional[str], Any, Any]] = []
    for i, h, b in rows:
        if h is not None and not isinstance(h, str):
            h = _UNREADABLE_HOST
        elif isinstance(h, str):
            h = h.strip() or None
            if h is not None and shared and h == me:
                h = None
        norm.append((i, h, b if isinstance(b, str) and b.strip() else None))
    boots: Dict[str, set] = {}
    for _, h, b in norm:
        if b is not None and h is not None:
            boots.setdefault(b, set()).add(h)
    split = {b for b, hs in boots.items() if len(hs) > 1}
    norm = [(i, _UNREADABLE_HOST if b in split else h, b) for i, h, b in norm]
    elsewhere = any(h is not None and h != me for _, h, _ in norm)
    mine, not_mine = set(), set()
    for i, h, _ in norm:
        if isinstance(i, str) and i:
            (mine if (h == me and not shared) or (h is None and legacy and not elsewhere) else not_mine).add(_norm_id(i))
    return frozenset(mine - not_mine)


# Per-reader result cache (W62 A-9 review): the boot reconcile calls owns() per order and each call re-read (and, for the router,
# re-verified) the whole journal: ~170 ms / ~0.7 s per call on a 50k-row journal. A result is reused only while the file's
# (st_size, st_mtime_ns, st_ino) is unchanged across the read, for the same reader parameters and resolved host; an append, a
# rewrite or a replace changes the signature and forces a fresh read. Errors are never cached (they raise again next call).
_READ_CACHE: Dict[Tuple[Any, ...], Tuple[Tuple[int, int, int], FrozenSet[str]]] = {}
_READ_CACHE_LOCK = threading.Lock()
_READ_CACHE_MAX = 64


def _file_sig(st: Any) -> Tuple[int, int, int]:
    return (int(st.st_size), int(st.st_mtime_ns), int(getattr(st, "st_ino", 0) or 0))


def _cached_file_ids(p: Path, params: Tuple[Any, ...], compute: Callable[[bytes], FrozenSet[str]]) -> FrozenSet[str]:
    try:
        sig = _file_sig(p.stat())
    except FileNotFoundError:
        return frozenset()
    key = (str(p.absolute()), params)
    with _READ_CACHE_LOCK:
        hit = _READ_CACHE.get(key)
    if hit is not None and hit[0] == sig:
        return hit[1]
    try:
        raw = p.read_bytes()
    except FileNotFoundError:
        return frozenset()
    out = compute(raw)
    try:
        after = _file_sig(p.stat())
    except OSError:
        return out
    if after == sig and len(raw) == sig[0]:                  # the bytes read are the bytes the signature describes
        with _READ_CACHE_LOCK:
            _READ_CACHE.pop(key, None)
            while len(_READ_CACHE) >= _READ_CACHE_MAX:
                _READ_CACHE.pop(next(iter(_READ_CACHE)))
            _READ_CACHE[key] = (sig, out)
    return out


def clear_read_cache() -> None:
    """Drop every cached reader result (tests; a caller that wants a guaranteed fresh read)."""
    with _READ_CACHE_LOCK:
        _READ_CACHE.clear()


def _me(host: Optional[str]) -> str:
    return str(host if host is not None else xs.host_id()).strip()


def jsonl_ids(path: Path, key: str, *, kind: Optional[str] = None, host: Optional[str] = None,
              legacy_unstamped_owned: bool = False) -> FrozenSet[str]:
    """The ids under `key` in a JSONL record file (rows with k == kind only, when given) that THIS machine owns (host_owned_ids:
    every row's HOST_FIELD / BOOT_FIELD stamps are read; unstamped rows only with legacy_unstamped_owned=True): mainnet SENT ("c"),
    the carry_exec journal (kind "intent", "cloid"). A missing file is no ids; any other read error raises (owns then raises:
    FOREIGN_ORDER, no cancel). A torn LAST line is skipped: its intent was fsync'd before any send, so a line that never landed was
    never sent. An undecodable line anywhere else raises: a corrupt middle line could be the only row naming another host."""
    me = _me(host)
    legacy = legacy_unstamped_owned is True

    def compute(raw: bytes) -> FrozenSet[str]:
        lines = raw.split(b"\n")
        last = max((n for n, ln in enumerate(lines) if ln.strip()), default=-1)
        rows: List[Tuple[Optional[str], Any, Any]] = []
        for n, ln in enumerate(lines):
            if not ln.strip():
                continue
            try:
                j = json.loads(ln.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                if n == last:
                    continue
                raise ValueError(f"journal line {n + 1} does not decode (only a torn last line is skipped)") from None
            if isinstance(j, dict):
                v = j.get(key) if kind is None or j.get("k") == kind else None
                rows.append((v if isinstance(v, str) and v else None, _stamp(j, HOST_FIELD), _stamp(j, BOOT_FIELD)))
        return host_owned_ids(rows, me, legacy_unstamped_owned=legacy)

    return _cached_file_ids(Path(path), ("jsonl", key, kind, me, legacy), compute)


def record_ids(records: Iterable[Any], *, events: Optional[Iterable[str]] = None, host: Optional[str] = None,
               legacy_unstamped_owned: bool = False) -> FrozenSet[str]:
    """The same over a rail journal's verified records (mt5 / prediction / deribit HashChainJournal.records(): "event", "cloid",
    "data"; hl_universal_router envelopes: "kind", "body" with its "cloid"): the cloids of rows whose event / kind is in `events`
    (all rows when None) that THIS machine owns (unstamped rows only with legacy_unstamped_owned=True). Pass only verified records:
    an unreadable journal must raise in the caller. Not cached here (no file to sign); the caller owns records()' cost."""
    want = None if events is None else frozenset(events)
    rows: List[Tuple[Optional[str], Any, Any]] = []
    for r in records:
        if not isinstance(r, Mapping):
            continue
        body = r.get("body") if isinstance(r.get("body"), Mapping) else {}
        c = r.get("cloid") if "cloid" in r else body.get("cloid")
        ev = r.get("event", r.get("kind"))
        rows.append((c if isinstance(c, str) and c and (want is None or ev in want) else None,
                     _stamp(r, HOST_FIELD), _stamp(r, BOOT_FIELD)))
    return host_owned_ids(rows, host, legacy_unstamped_owned=legacy_unstamped_owned)


def router_journal_ids(path: Path, *, host: Optional[str] = None, legacy_unstamped_owned: bool = False) -> FrozenSet[str]:
    """HLUniversalRouter's (and every DualGateRail's) journal: the cloids its verified "submit" / "stop_submit" lines record that THIS
    machine owns (unstamped rows only with legacy_unstamped_owned=True). A missing file is no ids; a journal that does not verify
    (cut, torn, rewritten, a symlink) raises, so owns raises and nothing is cancelled. The verified result is cached per file
    signature (_cached_file_ids); the symlink check runs on every call."""
    from . import hl_universal_router as R
    p = Path(path)
    if p.is_symlink() or p.parent.is_symlink():
        raise ValueError("router journal path is a symlink")
    me = _me(host)
    legacy = legacy_unstamped_owned is True

    def compute(raw: bytes) -> FrozenSet[str]:
        problems, lines, _ = R._scan(raw)
        if problems:
            raise ValueError(f"router journal does not verify: {problems[0]}")
        return record_ids((json.loads(ln) for ln in lines), events=R._SENT_KINDS, host=me, legacy_unstamped_owned=legacy)

    return _cached_file_ids(p, ("router", me, legacy), compute)


class CloidOwnership:
    """RailAdapter.owns for one rail: True ONLY when an order's client id (cloid or MT5 comment) is provably this rail runner's.
    Two exact proofs, nothing else (no "looks like ours" patterns):
      prefixes (opt in, Hyperliquid core loop only): mainnet.order_cloid ids (ORDER_PREFIX + this machine's host_tag) and
        exch_stops v2 stops of this machine (is_own_stop, not legacy); a legacy stop only when it is in legacy_stop_ids;
      known_ids: exact membership in the ids the runner recorded before sending (mainnet SENT, carry_exec journal intents, a rail's
        journal, HLUniversalRouter's ledger), re-read on every call so a fresh send is seen. Feed it through the host-aware readers
        (jsonl_ids, record_ids, router_journal_ids with this adapter's host): an untagged id another machine recorded in a copied
        journal is then not ours either (host_owned_ids).
    Another machine's prefix is never ours. Opt into prefixes only for the adapter whose runner IS the core loop: the reconciler
    cancels owned untracked orders at boot, so claiming another runner's orders would cancel them."""

    def __init__(self, rail: str, *, known_ids: Optional[Callable[[], Iterable[str]]] = None, hl_core_prefixes: bool = False,
                 host: Optional[str] = None, legacy_stop_ids: Optional[Callable[[], Iterable[str]]] = None) -> None:
        if not isinstance(rail, str) or not rail:
            raise ValueError("rail must be a rail id")
        for f in (known_ids, legacy_stop_ids):
            if f is not None and not callable(f):
                raise ValueError("known_ids and legacy_stop_ids must be callables")
        if hl_core_prefixes is True and str(host if host is not None else xs.host_id()) in SHARED_HOST_IDS:
            raise ValueError("hl_core_prefixes needs a host id unique to this machine (set APEX_HOST_ID): a shared id tags every machine alike")
        self.rail, self.known_ids, self.legacy_stop_ids = rail, known_ids, legacy_stop_ids
        self.hl_core_prefixes, self.host = hl_core_prefixes is True, host

    def _foreign(self, c: str) -> bool:
        """An order or stop id this system makes under ANOTHER machine's tag (mainnet.foreign_cloid, inlined): never ours, whatever a
        copied state/ file says, so the reconciler can never cancel a sibling machine's resting order."""
        if len(c) != 34:
            return False
        for pre in (MAINNET_ORDER_PREFIX, xs.STOP_PREFIX_V2):
            if c.startswith(pre):
                return c[len(pre):len(pre) + 8] != xs.host_tag(self.host)
        return False

    def __call__(self, order: Any) -> bool:
        if getattr(order, "rail", None) != self.rail:
            return False
        ids = {_norm_id(i) for i in (getattr(order, "cloid", None), getattr(order, "comment", None)) if isinstance(i, str) and i}
        if not ids or any(self._foreign(c) for c in ids):
            return False
        if self.hl_core_prefixes:
            own = MAINNET_ORDER_PREFIX + xs.host_tag(self.host)
            if any(len(c) == 34 and _HEX_ID.fullmatch(c) and c.startswith(own) for c in ids):
                return True
            if any(xs.is_own_stop(c, self.host) and not xs.is_legacy_stop(c) for c in ids):
                return True
            legacy = [c for c in ids if xs.is_legacy_stop(c)]
            if legacy and self.legacy_stop_ids is not None and set(legacy) & {_norm_id(str(c)) for c in self.legacy_stop_ids()}:
                return True
        return self.known_ids is not None and bool(ids & {_norm_id(str(c)) for c in self.known_ids()})


def exch_stops_intents(state_dir: Optional[Path], host: Optional[str] = None) -> Tuple[str, ...]:
    """reconcile_boot(intents=): the client ids of THIS machine's protective stops exch_stops last recorded resting (status()),
    lowercase; another machine's stops are not this machine's intents. An unreadable status is no intents: such a stop is then
    ORPHAN_PROTECTIVE_KEPT (kept, rail halted), never cancelled."""
    resting = xs.status(state_dir).get("resting") if state_dir is not None else None
    rows = resting.values() if isinstance(resting, Mapping) else ()
    ids = {str(r.get("cloid") or "").lower() for r in rows if isinstance(r, Mapping)}
    return tuple(sorted(c for c in ids if c and xs.is_own_stop(c, host)))


# ============================================================================================== live_ws_streams: public specs
class _PublicSpecCache:
    """A TTL cache over one venue's public instrument list. Nothing is fetched unless allow_network is True and a fetcher was
    injected; a failed refresh leaves the last good map until its TTL ends, then everything is unknown (None)."""

    def __init__(self, *, fetcher: Optional[HttpRequest], allow_network: bool, ttl_ms: int, miss_refresh_ms: int,
                 clock_ms: Optional[Callable[[], int]]) -> None:
        if allow_network is not True and allow_network is not False:
            raise ValueError("allow_network must be True or False")
        if fetcher is not None and not callable(fetcher):
            raise ValueError("fetcher must be callable")
        if any(type(v) is not int or v <= 0 for v in (ttl_ms, miss_refresh_ms)):
            raise ValueError("ttl_ms and miss_refresh_ms must be positive ints")
        self.fetcher, self.allow_network, self.ttl_ms, self.miss_refresh_ms = fetcher, allow_network, ttl_ms, miss_refresh_ms
        self.clock_ms = clock_ms or (lambda: time.monotonic_ns() // 1_000_000)
        self._map: Dict[str, Decimal] = {}
        self._at: Optional[int] = None
        self._tried: Optional[int] = None
        self._lock = threading.Lock()

    def _urls(self) -> Sequence[str]:
        raise NotImplementedError

    def _rows(self, doc: Any) -> Optional[Dict[str, Decimal]]:
        raise NotImplementedError

    def _refresh(self, now: int) -> None:
        self._tried = now
        if not self.allow_network or self.fetcher is None:
            return
        fresh: Dict[str, Decimal] = {}
        try:
            for url in self._urls():
                status, text = self.fetcher("GET", url, {"Accept": "application/json"}, None)
                rows = self._rows(T.parse_json_exact(text)) if status == 200 else None
                if rows is None:
                    return
                for k, v in rows.items():
                    if k in fresh and fresh[k] != v:
                        return                                 # one instrument, two sizes: the whole read is not trusted
                    fresh[k] = v
        except Exception:
            return
        self._map, self._at = fresh, now

    def get(self, key: str) -> Optional[Decimal]:
        with self._lock:
            now = int(self.clock_ms())
            expired = self._at is None or now - self._at >= self.ttl_ms
            missing = key not in self._map and (self._tried is None or now - self._tried >= self.miss_refresh_ms)
            if expired or missing:
                self._refresh(now)
            if self._at is None or now - self._at >= self.ttl_ms:
                return None
            return self._map.get(key)


class OkxCtValProvider(_PublicSpecCache):
    """OKX ctVal (base units per contract) of LINEAR SWAP / FUTURES instruments from GET /api/v5/public/instruments. Inverse
    (-USD-) contracts are left out: OkxParser keeps them in contracts by rule. ct_val_map(inst_ids) feeds make_parser("okx")."""

    def __init__(self, *, fetcher: Optional[HttpRequest] = None, allow_network: bool = False, inst_types: Sequence[str] = ("SWAP", "FUTURES"),
                 ttl_ms: int = 3_600_000, miss_refresh_ms: int = 60_000, clock_ms: Optional[Callable[[], int]] = None) -> None:
        if isinstance(inst_types, str) or not inst_types or any(t not in ("SWAP", "FUTURES") for t in inst_types):
            raise ValueError("inst_types must be SWAP and/or FUTURES")
        self.inst_types = tuple(inst_types)
        super().__init__(fetcher=fetcher, allow_network=allow_network, ttl_ms=ttl_ms, miss_refresh_ms=miss_refresh_ms, clock_ms=clock_ms)

    def _urls(self) -> Sequence[str]:
        return [f"{OKX_INSTRUMENTS_URL}?{urlencode([('instType', t)])}" for t in self.inst_types]

    def _rows(self, doc: Any) -> Optional[Dict[str, Decimal]]:
        data = doc.get("data") if isinstance(doc, Mapping) and doc.get("code") == "0" else None
        if not isinstance(data, list):
            return None
        out: Dict[str, Decimal] = {}
        for r in data:
            inst = r.get("instId") if isinstance(r, Mapping) else None
            cv = exact(r.get("ctVal")) if isinstance(inst, str) and isinstance(r.get("ctVal"), str) else None
            mult = r.get("ctMult")
            if mult not in (None, "", "1"):                 # ctVal x ctMult is the real size; only a unit multiplier is mapped
                continue
            if inst and r.get("ctType") == "linear" and cv is not None and cv > 0:
                if inst in out:
                    return None
                out[inst] = cv
        return out

    def ct_val(self, inst_id: str) -> Optional[Decimal]:
        return self.get(inst_id)

    def ct_val_map(self, inst_ids: Iterable[str]) -> Dict[str, Decimal]:
        """{instId: ctVal} for the ids known now; an unknown id is left out (OkxParser then reports its fills in contracts, None)."""
        return {i: v for i in inst_ids for v in (self.get(i),) if v is not None}


class DeribitContractSizeProvider(_PublicSpecCache):
    """Deribit contract_size per instrument_name from public/get_instruments (currency x kind, expired=false): 10 USD for a BTC
    inverse perp, 1 BTC for a BTC option, as the venue states it. Unknown -> None."""

    def __init__(self, *, fetcher: Optional[HttpRequest] = None, allow_network: bool = False, currencies: Sequence[str] = ("BTC", "ETH"),
                 kinds: Sequence[str] = ("future", "option"), ttl_ms: int = 3_600_000, miss_refresh_ms: int = 60_000,
                 clock_ms: Optional[Callable[[], int]] = None) -> None:
        if isinstance(currencies, str) or not currencies or any(not isinstance(c, str) or not re.fullmatch(r"[A-Z]{2,8}", c) for c in currencies):
            raise ValueError("currencies must be Deribit currency codes")
        if isinstance(kinds, str) or not kinds or any(k not in ("future", "option", "spot", "future_combo", "option_combo") for k in kinds):
            raise ValueError("kinds must be Deribit instrument kinds")
        self.currencies, self.kinds = tuple(currencies), tuple(kinds)
        super().__init__(fetcher=fetcher, allow_network=allow_network, ttl_ms=ttl_ms, miss_refresh_ms=miss_refresh_ms, clock_ms=clock_ms)

    def _urls(self) -> Sequence[str]:
        return [f"{DERIBIT_INSTRUMENTS_URL}?{urlencode([('currency', c), ('kind', k), ('expired', 'false')])}"
                for c in self.currencies for k in self.kinds]

    def _rows(self, doc: Any) -> Optional[Dict[str, Decimal]]:
        res = doc.get("result") if isinstance(doc, Mapping) and "error" not in doc else None
        if not isinstance(res, list):
            return None
        out: Dict[str, Decimal] = {}
        for r in res:
            name = r.get("instrument_name") if isinstance(r, Mapping) else None
            cs = exact(r.get("contract_size")) if isinstance(name, str) else None
            if name and cs is not None and cs > 0:
                if name in out:
                    return None
                out[name] = cs
        return out

    def contract_size(self, instrument_name: str) -> Optional[Decimal]:
        return self.get(instrument_name)


class BinanceListenKeyUrl:
    """MainnetWsStreamRunner(url=) for the Binance USD-M user stream: each call (the runner resolves its URL at every connect) POSTs
    /fapi/v1/listenKey, which returns the account's active key with its validity extended 60 minutes (or a new one), and builds
    the stream URL from it; keepalive() PUTs it (every ~30 min while connected). The key is a bearer token: it is never stored,
    logged or put in repr. Spot is refused: Binance removed the spot REST listen-key endpoints on 2026-02-20 (carry_exec notes)."""

    def __init__(self, http: Optional[HttpRequest], api_key: Optional[str], *, allow_network: bool = False, market: str = W.PERP) -> None:
        if market != W.PERP:
            raise ValueError("only the USD-M perp user stream has REST listen keys (spot: WS API userDataStream.subscribe)")
        if allow_network is not True and allow_network is not False:
            raise ValueError("allow_network must be True or False")
        self._http, self._key, self.allow_network = http, T._Secret(api_key, "API_KEY"), allow_network

    def __repr__(self) -> str:
        return f"BinanceListenKeyUrl(allow_network={self.allow_network}, api_key={T.REDACTED})"

    __str__ = __repr__

    def _call(self, method: str) -> str:
        if not self.allow_network:
            raise W.WsNetworkDisabled("NETWORK_NOT_ALLOWED")
        if not callable(self._http) or not self._key.present:
            raise W.WsNetworkDisabled("NO_CLIENT_OR_API_KEY")
        failed = None
        try:
            status, text = self._http(method, BINANCE_FAPI_LISTEN_KEY_URL, {"X-MBX-APIKEY": self._key.reveal()}, None)
        except Exception as exc:                            # never let the client's exception (and its request detail) escape:
            failed = type(exc).__name__                     # raise outside the handler so nothing rides on __context__ either
        if failed is not None:
            raise W.MalformedFrame(f"binance listenKey {method}: {failed}")
        doc = T.parse_json_exact(text) if status == 200 else None
        key = doc.get("listenKey") if isinstance(doc, Mapping) else None
        if not isinstance(key, str):
            raise W.MalformedFrame(f"binance listenKey {method}: HTTP {int(status)}, no key")
        return key

    def __call__(self) -> str:
        return W.binance_user_stream_url(self._call("POST"), market=W.PERP)

    def keepalive(self) -> None:
        self._call("PUT")


# ============================================================================================== HL carry bridge: HYPE spot held
class HypeSpotHeldFracReader:
    """BridgeInputs.spot_held_frac, read every cycle: HYPE spot held (spotClearinghouseState balances, coin HYPE, total) x mid /
    carry capital, rounded DOWN so the hedge short it caps is never larger than the spot. A well-formed balances list without HYPE is
    a known 0 (the hedge then shrinks); anything unread, duplicated, non-positive mid / capital or not exact is None (HYPE holds)."""

    def __init__(self, info: Callable[[Mapping[str, Any]], Any], user_address: str) -> None:
        if not callable(info) or not isinstance(user_address, str) or not _ADDR.fullmatch(user_address):
            raise ValueError("info must be callable and user_address 0x + 40 hex")
        self.info, self.user = info, user_address

    @classmethod
    def from_transport(cls, transport: Any) -> "HypeSpotHeldFracReader":
        return cls(transport._info, transport.user_address)

    def held_qty(self) -> Optional[Decimal]:
        try:
            st = self.info({"type": "spotClearinghouseState", "user": self.user})
            bal = st.get("balances") if isinstance(st, Mapping) else None
            if not isinstance(bal, list):
                return None
            n, row = _one(bal, lambda b: b.get("coin") == HYPE)
            qty = Decimal(0) if n == 0 else (exact(row.get("total")) if row is not None else None)
            return qty if qty is not None and qty >= 0 else None
        except Exception:
            return None

    def __call__(self, mid: Any, capital_usd: Any) -> Optional[Decimal]:
        m, cap = exact(mid), exact(capital_usd)
        if m is None or cap is None or m <= 0 or cap <= 0:
            return None
        qty = self.held_qty()
        if qty is None:
            return None
        with localcontext() as ctx:
            ctx.prec, ctx.rounding = 50, ROUND_FLOOR
            return qty * m / cap


__all__ = [
    "BinanceListenKeyUrl", "CloidOwnership", "DeribitContractSizeProvider", "EXECUTION_MODE", "HLPerpPositionReader",
    "HypeSpotHeldFracReader", "LIVE_ORDER_CAPABLE", "MAINNET_ORDER_PREFIX", "OkxCtValProvider", "PredictionPositionReader",
    "BOOT_FIELD", "HOST_FIELD", "STRICT_MAINNET_ONLY", "clmm_expected_amounts_out", "deribit_option_position_reader",
    "exch_stops_intents", "exact", "host_owned_ids", "jsonl_ids", "record_ids", "resolve_signer_address", "router_journal_ids",
    "with_expected_amounts_out",
]
