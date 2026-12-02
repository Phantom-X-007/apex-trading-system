"""The forward ledger: each hour, what two registered books hold in units, and what that was set from, written down and time-stamped by outsiders before it earns.

python -m apex.fund.ledger write     one hour's line, then its time-stamps (the hourly tick calls run() itself)
python -m apex.fund.ledger board     each book against the band its backtest promised, from the checked ledger only
python apex/fund/ledger_verify.py state/ledger --online     the check anyone can run, with nothing else from APEX

Why: the scored records in hl_shadow are rebuilt from cached prices on each run, so a past day can rest on a position rebuilt today (the outside audit of
2026-11-07, section 4). Here nothing is rebuilt. Each line closes the interval before it at Hyperliquid's mid prices, with
modelled funding and borrow (the venue's published hourly rates on the units held, each settlement priced at the close of its own hour's public
candle, as the oracle price it really uses has no public history; the venue's USDC rate on modelled margin), then sets the next interval's
units, walked through the order books read at that moment. Each line names the hash of the one before, and its own hash is
time-stamped by DigiCert and Sectigo (RFC 3161, seconds after it is written) and by OpenTimestamps calendars (into Bitcoin, hours later). Once a
line is stamped, nobody, its owner included, can change it, or any line before it, without the check failing.

Books: hl_core, registered 2026-11-05, and full_stack_b, the stack fixed before its holdout was opened (docs/HL_EDGE.md section 25). Paper only:
no orders, no keys, no account. Reads the targets the scoring writes and changes nothing about how they are made.

Fills (audit Y11): OFF unless <ledger folder>/fills.json exists (python -m apex.fund.ledger fills-on writes it). Then, after each hour line and
under the same lock, one "fills" line records what the books that trade did since the last one: each runner journal or fills file named there
(the whole lines added, byte for byte) and each account (its fills, funding and transfers as Hyperliquid lists them, by public address, no
key). It is stamped like any line. A source that cannot be read is left for the next hour, which then covers both; nothing here can cost the
hour line, which is written first. Delete fills.json to stop; what was recorded stays.
"""
from __future__ import annotations

import copy
import gzip
import hashlib
import json
import math
import os
import secrets
import sys
import threading
import urllib.request
from decimal import Decimal, Inexact, localcontext
from pathlib import Path
from typing import Callable, Dict, List, Optional

import pandas as pd

from .. import fsutil
from . import ledger_verify as lv

ROOT = Path("state/ledger")
SHADOW = Path("state/fund/hl_shadow")
FADE_LEGS = Path("state/hl_core_exec/stack/fade_legs.json")       # the full_stack runner's weekend legs, fixed at entry
INFO = "https://api.hyperliquid.xyz/info"
MIN_GAP_MIN = 30                       # a second run inside the same hour adds nothing
PAUSE_S = 1.1                          # funding history and candles weigh 20 each of the 1200 a minute the venue allows
TSA = {"digicert": "http://timestamp.digicert.com", "sectigo": "http://timestamp.sectigo.com"}
CALENDARS = {"alice": "https://a.pool.opentimestamps.org", "bob": "https://b.pool.opentimestamps.org",
             "finney": "https://a.pool.eternitywall.com", "catallaxy": "https://ots.btc.catallaxy.com"}
H_MS = 3600_000
FUNDING_GRACE_H = 2                    # a settlement still absent this long after its hour is the venue's record (a halt), not a short answer
UPGRADE_AFTER_H = 3                    # Bitcoin takes a few blocks; asking sooner only gets "pending"
UPGRADES_PER_RUN = 24
FILLS = "fills.json"                   # in the ledger folder: the fills switch and its sources (audit Y11). Absent: the ledger writes as before
FILLS_BUDGET_S = 5 * 60                # reading stops after this, so a slow venue costs one hour's fills, never the ledger task's 15 minutes
VENUE_LAG_S = 60                       # an account's window ends this far before the line: a fill being booked at the venue is taken next hour
TESTNET_RUNNER = Path("state/testnet/runner.txt")         # the runner the testnet copy runs (fund_tick reads it the same way)
MAINNET_CONFIG = Path("state/mainnet/config.json")        # the mainnet account's public address ("address"); never the launcher or a key
INPUT_DIRS = (Path("data/unlocks"),)   # the schedules the unlock books read: kept as they were on each day, which nothing else does
CODE = ("apex/fund/hl_shadow.py", "apex/fund/xyz_shadow.py", "apex/live/stack_exec.py", "apex/live/hl_core_exec.py", "apex/hl_xyz.py", "apex/hl_supply.py",
        "apex/hl_size.py", "apex/hl_pm.py", "apex/hl_edge.py", "apex/hl_search2.py", "apex/hl_onchain.py", "apex/portfolio.py", "apex/data/unlocks.py",
        "apex/fund/estate_shadow.py", "apex/bayes_v2.py",       # added 2026-11-20 (task 34): the legs bayes_band's targets file is made from
        "apex/fund/ledger.py", "apex/fund/ledger_verify.py")

# Fixed in the first line and stamped with it. Bands are each backtest's own return and volatility, on dates already seen
REGISTRY = {
    "equity": 10_000.0,
    "band": 0.003,                     # hl_core_exec.BAND: no trade for a target that moves less than this share of equity
    "perp_leverage": 5.0,              # stack_exec.PERP_LEV: margin each perp ties up, for what is borrowed when cash runs out
    "fees_bp": {"perp": 4.5, "spot": 7.0, "builder": 9.0, "builder_growth": 0.9},          # hl_edge and hl_xyz taker fees
    "flat_slip_bp": {"perp": 6.0, "spot": 2.0},          # only where a book could not be read: hl_edge's small-coin slippage
    "modelled": {"funding": "the venue's published rate on the units held, each settlement priced at the close of the public 1h candle ending at it; "
                            "the oracle price it really uses has no public history. Where no candle exists, the line's mid, marked mid",
                 "borrow": "the venue's USDC borrow rate at the previous line, on cash short of spot plus each perp's value over perp_leverage"},
    "spot_pairs": {},                  # filled at registration: the venue's name for each spot market
    "books": {
        "hl_core": {"kind": "core", "targets": str(SHADOW / "hl_core_targets.json"), "registered": "2026-11-05",
                    "band": {"annual": 0.129, "vol": 0.052, "source": "docs/HL_EDGE.md, clusters 51 to 53: 12.9 % CAGR, 5.2 % vol, 2024-12 to 2026-09"},
                    "rule": {"weeks": 12, "min_ann": 0.04, "max_dd": 0.10, "worst_day": -0.03,
                             "text": "12 weeks, at least 4 % a year, drawdown under 10 %, no day under -3 %"},
                    "audit_range": [0.03, 0.08]},
        "full_stack_b": {"kind": "stack", "targets": str(SHADOW / "stack_b_targets.json"), "fade": str(FADE_LEGS), "registered": "2026-11-07",
                         "band": {"annual": 0.912, "vol": 0.165, "source": "docs/HL_EDGE.md section 25: 91.2 % a year over ten months, no impact. Volatility from the "
                                  "netted stack's Sharpe of 4.13 at 97.4 % (cluster 160), the nearest one published"},
                         "rule": {"weeks": 26, "min_sharpe": 0.5, "max_dd": 0.25, "text": "26 weeks, a gain with Sharpe above 0.5, drawdown under 25 %"},
                         "audit_range": [0.05, 0.25]},
    },
}


# The book a registry line adds (ESTATE_LEDGER task 34). NOT in REGISTRY: line 0 of the running chain is fixed, and a book joins it only by registry_change().
# The band is bayes_band at unit weight, as estate_shadow scores it (BAYES_BAND_WEIGHT 1.0). annual and vol are None on purpose: they must be copied from the
# registered backtest record (cluster 231, 20 coins, 2020-23 and 2026) by whoever appends the line, and registry_change refuses a spec that still has None.
BAYES_BAND_TARGETS = SHADOW.parent / "estate" / "bayes_band_ledger_targets.json"
BAYES_BAND_BOOK = {
    "kind": "band", "targets": str(BAYES_BAND_TARGETS), "registered": "2026-11-09",
    "band": {"annual": 0.289, "vol": 0.271, "source": "reports/bayes_band_231.json, the registered test period 2020-23: 28.9 % a year at Sharpe 1.067, so 27.1 % vol "
             "(2026: 28.0 % at Sharpe 1.015); unit weight, 20 coins, 40 % vol target per coin"},
    "rule": {"weeks": 26, "min_sharpe": 0.5, "max_dd": 0.25, "text": "26 weeks, a gain with Sharpe above 0.5, drawdown under 25 %"},
    "audit_range": [None, None],
}

PILOT_CORE_TARGETS = SHADOW / "pilot_core_targets.json"
PILOT_CORE_BOOK = {
    "kind": "band", "targets": str(PILOT_CORE_TARGETS), "registered": "2026-11-22",
    "band": {"annual": 0.129, "vol": 0.080, "source": "Mainnet pilot envelope: 3x carry, 2x gross, 5% coin cap, no HYPE hedge (audit S01 / Reality Check 2026-11-22; conservative hl_core band)"},
    "rule": {"weeks": 26, "min_sharpe": 0.5, "max_dd": 0.10, "worst_day": -0.03,
             "text": "26 weeks (A5), Sharpe above 0.5, drawdown under 10 %, no day under -3 %"},
    "audit_range": [0.04, 0.15],
}


def register_pilot(folder: Path = ROOT, now: Optional[pd.Timestamp] = None, send: Optional[Callable] = None,
                   source_targets: Path = SHADOW / "hl_core_targets.json") -> dict:
    """Write fresh pilot_core_targets.json and append the stamped registry line adding `pilot_core` (3x carry, 2x gross, 5% coin cap) to the ledger."""
    from . import pilot_twin as pt
    pt.write_pilot_targets(out_path=PILOT_CORE_TARGETS, source_targets=source_targets, now=now.tz_localize(None) if now is not None and now.tzinfo else now)
    spec = copy.deepcopy(PILOT_CORE_BOOK)
    if now is not None:
        spec["registered"] = str(now.date())
    return registry_change(folder, {"pilot_core": spec}, "Register mainnet pilot book (3x carry, 2x gross, 5% coin cap, no hedge) for 26-week A5 forward evidence", now=now, send=send or _send)


def write_band_targets(path: Path = BAYES_BAND_TARGETS, now: Optional[pd.Timestamp] = None, legs: Optional[Dict[str, float]] = None) -> dict:
    """bayes_band's legs at unit weight, as the file the ledger's band book reads: {"as_of", "weight", "legs", "notes"}. Whole or not at all. legs is for tests."""
    now = pd.Timestamp.now(tz="UTC").tz_localize(None) if now is None else now
    notes: List[str] = []
    if legs is None:
        from .estate_shadow import BAYES_BAND_WEIGHT, bayes_band_extras
        legs, notes = bayes_band_extras(now, weight=BAYES_BAND_WEIGHT)
    body = {"as_of": str(now), "weight": 1.0, "legs": {c: float(w) for c, w in legs.items()}, "notes": notes}
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    write_whole(Path(path), json.dumps(body, indent=1).encode("utf-8"))
    return body


def post(body: dict, pause: float = PAUSE_S):
    from ..hl_data import post as hl_post
    return hl_post(body, pause=pause)


def sha_file(p: Path) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def code_hash(root: Path = Path(".")) -> Dict[str, str]:
    return {c: sha_file(root / c) for c in CODE if (root / c).exists()}


def archive(dirs, folder: Path) -> Dict[str, str]:
    """Each input folder as one hash. A folder not seen before is kept, gzipped and named by its hash, so its content on that day can be shown later."""
    out = {}
    for d in dirs:
        d = Path(d)
        if not d.exists():
            continue
        files = {str(f.relative_to(d)).replace("\\", "/"): sha_file(f) for f in sorted(d.rglob("*")) if f.is_file()}
        manifest = lv.dumps(files)
        h = hashlib.sha256(manifest).hexdigest()
        blobs = Path(folder) / "inputs"
        if not (blobs / f"{h}.json.gz").exists():
            blobs.mkdir(parents=True, exist_ok=True)
            for name, fh in files.items():
                b = blobs / f"{fh}.gz"
                if not b.exists():
                    write_whole(b, gzip.compress((d / name).read_bytes()))
            write_whole(blobs / f"{h}.json.gz", gzip.compress(manifest))
        out[str(d).replace("\\", "/")] = h
    return out


def fade_now(path: Path, now: pd.Timestamp) -> Dict[str, float]:
    """The weekend legs, while they are held: the runner fixes them at entry and drops a leg only on a funding emergency."""
    from ..live.stack_exec import weekend_of
    s, _, hold = weekend_of(now)
    p = Path(path)
    if not hold or not p.exists():
        return {}
    saved = json.loads(p.read_text(encoding="utf-8"))
    return {c: float(w) for c, w in saved.get("targets", {}).items()} if saved.get("sunday") == str(s.date()) else {}


def read_targets(spec: dict, now: pd.Timestamp) -> dict:
    p = Path(spec["targets"])
    if not p.exists():
        return {"file": spec["targets"], "body": None}
    raw = p.read_bytes()
    out = {"file": spec["targets"], "sha": hashlib.sha256(raw).hexdigest(), "body": json.loads(raw)}
    if spec.get("fade"):
        out["fade"] = fade_now(Path(spec["fade"]), now)
    return out


def last_line(folder: Path, recover: bool = False) -> Optional[bytes]:
    """Read the newest whole line. Only the explicit writer may recover a torn tail."""
    p = Path(folder) / "ledger.jsonl"
    if not p.exists() or not p.stat().st_size:
        return None
    raw = p.read_bytes()
    if not raw.endswith(b"\n"):
        cut = raw.rfind(b"\n") + 1
        if recover:
            torn = Path(folder) / "torn"
            torn.mkdir(exist_ok=True)
            (torn / f"{hashlib.sha256(raw[cut:]).hexdigest()}.bin").write_bytes(raw[cut:])
            with open(p, "r+b") as f:
                f.truncate(cut)
        raw = raw[:cut]
    lines = [x for x in raw.split(b"\n") if x]
    return lines[-1] if lines else None


def write_whole(path: Path, data: bytes) -> None:
    """A blob or anchor appears whole or not at all: archive() skips a blob that exists, so a half-written one would stay and fail the checks
    if the ledger step were killed mid-write."""
    p = Path(path)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        fsutil.replace_retry(tmp, p)
        fsutil._fsync_dir(p.parent)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def append(folder: Path, entry: dict) -> bytes:
    raw = lv.dumps(entry)
    with open(Path(folder) / "ledger.jsonl", "ab") as f:
        f.write(raw + b"\n")
        f.flush()
        os.fsync(f.fileno())
    return raw


# ------------------------------------------------------------------------------------------------ outside time-stamps
def tsa_request(digest: bytes, nonce: bytes) -> bytes:
    """An RFC 3161 request for a sha256 digest, asking for the signer's certificate."""
    def der(tag: int, body: bytes) -> bytes:
        n = len(body)
        return bytes([tag]) + (bytes([n]) if n < 128 else bytes([0x81, n])) + body
    alg = der(0x30, der(0x06, bytes.fromhex("608648016503040201")) + b"\x05\x00")
    return der(0x30, der(0x02, b"\x01") + der(0x30, alg + der(0x04, digest)) + der(0x02, b"\x01" + nonce) + b"\x01\x01\xff")


def _send(url: str, data: Optional[bytes], headers: dict, timeout: float = 20) -> bytes:
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "apex-ledger", **headers})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def stamp(folder: Path, seq: int, h: str, send: Callable = _send) -> Dict[str, str]:
    """Every service, each on its own: one being down still leaves the others."""
    root = Path(folder) / "anchors"
    root.mkdir(parents=True, exist_ok=True)
    digest, out = bytes.fromhex(h), {}
    for name, url in TSA.items():
        try:
            token = send(url, tsa_request(digest, os.urandom(8)), {"Content-Type": "application/timestamp-query"})
            if lv.tsa_time(token, digest) is None:
                raise ValueError("not granted for this digest")
            write_whole(root / f"{seq:06d}.{name}.tsr", token)
            out[name] = "ok"
        except (OSError, ValueError, IndexError) as e:
            out[name] = f"failed: {type(e).__name__}"
    for name, url in CALENDARS.items():
        try:
            reply = send(url + "/digest", digest, {"Accept": "application/vnd.opentimestamps.v1"})
            proof = lv.ots_proof(digest, reply)
            lv.ots_attestations(proof, digest)                 # it must parse before it is kept
            write_whole(root / f"{seq:06d}.{name}.ots", proof)
            out[name] = "ok"
        except (OSError, ValueError, IndexError) as e:
            out[name] = f"failed: {type(e).__name__}"
    return out


def upgrade(folder: Path, hashes: Dict[int, str], now_s: float, send: Callable = _send, limit: int = UPGRADES_PER_RUN) -> int:
    """Swaps a calendar's promise for its Bitcoin proof once the block exists. The proof grows; what it proves does not change."""
    done = 0
    for f in sorted((Path(folder) / "anchors").glob("*.ots")):
        if done >= limit:
            break
        seq = int(f.name.split(".")[0])
        if seq not in hashes or now_s - f.stat().st_mtime < UPGRADE_AFTER_H * 3600:
            continue
        proof, digest = f.read_bytes(), bytes.fromhex(hashes[seq])
        atts = lv.ots_attestations(proof, digest)
        waiting = [a for a in atts if a["kind"] == lv.OTS_PENDING]
        if not waiting or any(a["kind"] == lv.OTS_BITCOIN for a in atts):
            continue
        a = waiting[0]
        uri = a["payload"][lv._varuint(a["payload"], 0)[1]:].decode()
        try:
            more = send(f"{uri.rstrip('/')}/timestamp/{a['msg'].hex()}", None, {"Accept": "application/vnd.opentimestamps.v1"})
        except OSError:                                        # 404 while still pending, or the calendar is down: try again later
            os.utime(f)
            continue
        new = proof[:a["start"]] + more + proof[a["end"]:]
        if proof[a["start"] - 1:a["start"]] == b"\xff" or not any(x["kind"] == lv.OTS_BITCOIN for x in lv.ots_attestations(new, digest)):
            continue                                           # only a promise that ends its branch is replaced, and only by a Bitcoin proof
        write_whole(f, new)
        done += 1
    return done


# ------------------------------------------------------------------------------------------------ one hour
def spot_pairs(fetch: Callable) -> Dict[str, str]:
    from .hl_shadow import spot_markets
    return {lv.SPOT_PREFIX + "HYPE": spot_markets(fetch)["HYPE"]}


def funding_rows(coin: str, t0: int, t1: int, fetch: Callable, complete: bool = True) -> List[dict]:
    """Read every settlement before stamping; an incomplete API answer is unknown. Only recent hours can refuse the line: an hour the venue
    still has no settlement for FUNDING_GRACE_H after it never had one, and refusing on it would stop the ledger for good. complete=False
    (a held coin with no mid, delisted or halted) takes what the venue has."""
    rows, cursor = {}, t0 + 1
    while cursor <= t1:
        page = fetch({"type": "fundingHistory", "coin": coin, "startTime": cursor, "endTime": t1})
        if not isinstance(page, list):
            raise ValueError(f"invalid funding response for {coin}")
        if not page:
            break
        times = [int(r["time"]) for r in page]
        if times != sorted(times) or max(times) < cursor:
            raise ValueError(f"non-progressing funding response for {coin}")
        for r, t in zip(page, times):
            if t0 < t <= t1:
                if not math.isfinite(float(r["fundingRate"])):
                    raise ValueError(f"invalid funding rate for {coin}")
                rows[t] = r
        if len(page) < 500:
            break
        cursor = max(times) + 1
    expected = set(range((t0 // H_MS + 1) * H_MS, t1 // H_MS * H_MS + 1, H_MS))
    actual = {t // H_MS * H_MS for t in rows}
    expected = {h for h in expected if complete and t1 - h < FUNDING_GRACE_H * H_MS}
    if expected - actual:
        raise ValueError(f"incomplete funding for {coin}: {len(expected - actual)} hourly settlement(s) missing")
    if len(rows) != len(actual):
        raise ValueError(f"duplicate hourly funding settlements for {coin}")
    return [rows[t] for t in sorted(rows)]


def gather(prev_entry: dict, reg: dict, targets: Dict[str, dict], now: pd.Timestamp, fetch: Callable, books: Dict[str, dict]) -> dict:
    """What this hour's line is computed from, read from the public API once and written down whole."""
    names = reg["spot_pairs"]
    fr = {b: lv.fractions(reg["books"][b]["kind"], t.get("body"), t.get("fade")) if t.get("body") is not None else dict(books[b]["applied"]) for b, t in targets.items()}
    held = {c for b in books.values() for c in b["units"]}
    trading = {c for b, t in fr.items() for c in lv.to_trade(t, books[b]["applied"], reg["band"])}
    wanted = held | trading
    mids = {k: v for k, v in fetch({"type": "allMids"}).items()}
    if any(lv.is_builder(c) for c in wanted):
        mids.update(fetch({"type": "allMids", "dex": "xyz"}))
    inp: dict = {"mids": {c: str(mids[names.get(c, c)]) for c in sorted(wanted) if names.get(c, c) in mids}}
    t0 = int(lv.ts(prev_entry["t"]) * 1000)
    t1 = int(now.timestamp() * 1000)
    inp["funding"] = {}
    for c in sorted(c for c in held if not c.startswith(lv.SPOT_PREFIX)):
        listed = c in inp["mids"]                              # a held coin with no mid is already marked stale by the step; it must not stall the line
        rows = funding_rows(c, t0, t1, fetch, complete=listed)
        close = {}
        if rows:
            try:                                               # the close of the hour ending at each settlement, which anyone can fetch again
                bars = fetch({"type": "candleSnapshot", "req": {"coin": c, "interval": "1h", "startTime": int(rows[0]["time"]) - H_MS, "endTime": int(rows[-1]["time"])}}) or []
                close = {int(b["t"]) + H_MS: str(b["c"]) for b in bars}
            except (OSError, ValueError, KeyError, RuntimeError):
                close = {}
        end = inp["mids"].get(c)
        hour = {int(r["time"]): int(r["time"]) // H_MS * H_MS for r in rows}       # settlements land a few ms past the hour
        inp["funding"][c] = [[int(r["time"]), str(r["fundingRate"]), close[hour[int(r["time"])]], "candle"] if hour[int(r["time"])] in close else
                             [int(r["time"]), str(r["fundingRate"]), end, "mid"] for r in rows if hour[int(r["time"])] in close or end is not None]
        if listed and len(inp["funding"][c]) != len(rows):
            raise ValueError(f"missing funding settlement price for {c}")
    inp["borrow_apr"] = float(fetch({"type": "borrowLendReserveState", "token": 0})["borrowYearlyRate"])
    inp["l2"] = {}
    for c in sorted(trading):
        book = fetch({"type": "l2Book", "coin": names.get(c, c)})
        if book and book.get("levels"):
            inp["l2"][c] = [[[str(x["px"]), str(x["sz"])] for x in side] for side in book["levels"]]
    builders = sorted(c for c in trading if lv.is_builder(c))
    if builders:
        meta, _ = fetch({"type": "metaAndAssetCtxs", "dex": "xyz"})
        inp["growth"] = {u["name"]: u.get("growthMode") == "enabled" for u in meta["universe"] if u["name"] in builders}
    inp["targets"] = targets
    return inp


def last_hour_t(folder: Path) -> Optional[str]:
    """Time of the newest registration or hour line. A registry or fills line is not an hour: it must not push the next hour line back."""
    p = Path(folder) / "ledger.jsonl"
    if not p.exists():
        return None
    raw = p.read_bytes()
    raw = raw[:raw.rfind(b"\n") + 1]
    for x in reversed([x for x in raw.split(b"\n") if x]):
        e = json.loads(x)
        if e.get("kind") not in ("registry", "fills"):
            return e["t"]
    return None


def due(folder: Path = ROOT, now: Optional[pd.Timestamp] = None) -> bool:
    last = last_hour_t(folder)
    if last is None:
        return True
    now = now or pd.Timestamp.now(tz="UTC")
    return (now - pd.Timestamp(last)) >= pd.Timedelta(minutes=MIN_GAP_MIN)


LOCK_WAIT_S = 900.0


def run(folder: Path = ROOT, now: Optional[pd.Timestamp] = None, fetch: Callable = post, send: Callable = _send, wait: float = LOCK_WAIT_S,
        account: Optional[Callable] = None) -> dict:
    """One writer at a time. On 2026-11-13 a run by hand and the hourly tick both wrote seq 114, and the second's time-stamps
    replaced the first's (the hand-made line was removed, see state/ledger_removed). A second writer now waits, then finds
    the hour done."""
    return _locked(folder, wait, lambda: _run(Path(folder), now, fetch, send, account or account_post))


def _locked(folder: Path, wait: float, work: Callable, lock: str = ".writer.lock") -> dict:
    from ..compact import _try_lock, _unlock
    import time as _time
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    fd = os.open(folder / lock, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        stop = _time.monotonic() + wait
        while True:
            try:
                _try_lock(fd)
                break
            except OSError:
                if _time.monotonic() >= stop:
                    return {"status": "busy: another ledger writer holds the lock"}
                _time.sleep(0.2)
        try:
            return work()
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


def registry_change(folder: Path, add_books: Dict[str, dict], reason: str, now: Optional[pd.Timestamp] = None, send: Callable = _send,
                    wait: float = LOCK_WAIT_S) -> dict:
    """Adds books to the running ledger with one "registry" line, stamped like any other. Run by hand once per change (the hourly tick never calls it).
    The line carries the code hashes of that moment: the code that makes the new book's targets, and the two ledger files, changed with it, and a later
    reader compares them with the line before (ledger_verify prints every line where they differ). It refuses a book already registered, a spec with no
    band numbers, and a ledger that does not verify. Nothing is rewritten: the new book starts at this line at the registered equity, with no positions,
    and the next hour line sets its first targets."""
    now = pd.Timestamp.now(tz="UTC") if now is None else (now.tz_convert("UTC") if now.tzinfo else now.tz_localize("UTC"))
    now = now.floor("s")

    def work() -> dict:
        last = last_line(folder, recover=True)
        if last is None:
            return {"status": "refused", "problems": ["no ledger to add a book to"]}
        r = lv.replay(folder)
        if r["problems"]:
            return {"status": "refused", "problems": r["problems"][:5]}
        prev = r["entries"][-1]
        if lv.ts(prev["t"]) >= now.timestamp():
            return {"status": "refused", "problems": ["its time is not after the newest line"]}
        for name, spec in add_books.items():
            if any(spec.get("band", {}).get(k) is None for k in ("annual", "vol")):
                return {"status": "refused", "problems": [f"{name}: band annual and vol are not filled in"]}
        entry = {"seq": prev["seq"] + 1, "t": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "prev": r["hashes"][-1], "kind": "registry",
                 "change": {"add_books": add_books}, "reason": reason, "code": code_hash()}
        bad = lv.registry_problems(entry, r["registry"])
        if bad:
            return {"status": "refused", "problems": bad}
        raw = append(folder, entry)
        return {"seq": entry["seq"], "status": "registered", "anchors": stamp(folder, entry["seq"], lv.line_hash(raw), send)}
    return _locked(folder, wait, work)


WATERFALL_LOCK_WAIT_S = 30.0


def append_waterfall(folder: Path, kind: str, event_id: str, fields: Dict[str, object], now: Optional[pd.Timestamp] = None,
                     wait: float = WATERFALL_LOCK_WAIT_S) -> dict:
    """One profit-waterfall event onto <folder>/waterfall.jsonl (Wave 49 S1-1; ledger_verify.verify_waterfall_reconciliation checks it):
    bot_mev_realized {bot, realized_usd, gas_usd} (net_usd is worked out here), gas_refill_alert {bot, asset, balance, threshold} or
    treasury_sweep {amount_usd, to}. Amounts are Decimal or decimal strings, never floats. Idempotent: an event_id already in the chain adds
    nothing and answers its seq. Refused, with nothing written, when the waterfall does not verify, the time is before its newest line, or the
    event is bad (a float, NaN or Inf amount, a sweep larger than the pool). Its own lock, so the hourly writer never waits on it. A record
    only: it moves no funds."""
    now = pd.Timestamp.now(tz="UTC") if now is None else (now.tz_convert("UTC") if now.tzinfo else now.tz_localize("UTC"))
    t = now.floor("s").strftime("%Y-%m-%dT%H:%M:%SZ")

    def work() -> dict:
        if not isinstance(event_id, str) or not event_id.strip() or len(event_id) > 128:
            return {"status": "refused", "problems": ["no event id"]}
        r = lv.verify_waterfall_reconciliation(folder)
        if r["problems"]:
            return {"status": "refused", "problems": r["problems"][:5]}
        if event_id in r["ids"]:
            return {"status": "duplicate", "seq": r["ids"][event_id]}
        if r["entries"] and lv.ts(t) < lv.ts(r["entries"][-1]["t"]):
            return {"status": "refused", "problems": ["its time is before the newest waterfall line"]}
        entry = {"seq": len(r["entries"]), "t": t, "prev": r["hashes"][-1] if r["hashes"] else lv.FIRST_PREV, "kind": kind, "id": event_id}
        try:
            for k, v in fields.items():
                if k in {"seq", "t", "prev", "kind", "id", "balances"}:
                    raise ValueError(f"{k!r} is a reserved waterfall envelope field")
                if isinstance(v, (float, bool)):
                    raise ValueError(f"{k} is a {type(v).__name__}, not an exact amount")
                entry[k] = lv.wf_str(v) if isinstance(v, Decimal) else v
            if kind == "bot_mev_realized" and "net_usd" not in entry:
                with localcontext() as ctx:
                    ctx.prec, ctx.traps[Inexact] = 60, True
                    entry["net_usd"] = lv.wf_str(lv.wf_dec(entry.get("realized_usd"), "realized_usd") - lv.wf_dec(entry.get("gas_usd"), "gas_usd"))
            bal = lv.waterfall_apply(r["balances"], entry)
        except (ValueError, ArithmeticError) as e:
            return {"status": "refused", "problems": [str(e)[:200]]}
        entry["balances"] = {k: lv.wf_str(v) for k, v in bal.items()}
        raw = lv.dumps(entry)
        with open(Path(folder) / lv.WATERFALL, "ab") as f:
            f.write(raw + b"\n")
            f.flush()
            os.fsync(f.fileno())
        return {"status": "appended", "seq": entry["seq"], "hash": lv.line_hash(raw), "balances": entry["balances"]}
    return _locked(folder, wait, work, lock=".waterfall.lock")


def _run(folder: Path, now: Optional[pd.Timestamp], fetch: Callable, send: Callable, account: Callable = None) -> dict:
    import time as _time
    began = _time.monotonic()
    now = pd.Timestamp.now(tz="UTC") if now is None else (now.tz_convert("UTC") if now.tzinfo else now.tz_localize("UTC"))
    now = now.floor("s")
    iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    torn_before = set((folder / "torn").glob("*.bin")) if (folder / "torn").exists() else set()
    last = last_line(folder, recover=True)
    torn = sorted(p.stem for p in (set((folder / "torn").glob("*.bin")) - torn_before)) if (folder / "torn").exists() else []
    if last is None:
        reg = json.loads(json.dumps(REGISTRY))
        reg["spot_pairs"] = spot_pairs(fetch)
        raw = append(folder, {"seq": 0, "t": iso, "prev": lv.FIRST_PREV, "kind": "genesis", "registry": reg, "code": code_hash()})
        return {"seq": 0, "status": "registered", "anchors": stamp(folder, 0, lv.line_hash(raw), send)}
    if not due(folder, now):
        return {"status": "not_due"}
    r = lv.replay(folder)
    if r["problems"]:                                          # never build on a record that does not check: someone must look
        return {"status": "refused", "problems": r["problems"][:5]}
    reg, prev = r["registry"], r["entries"][-1]
    if lv.ts(prev["t"]) >= now.timestamp():                   # a fills or registry line already holds this second or later: a line here would break the order
        return {"status": "not_due"}
    prev_hour = lv.hours_only(r["entries"])[-1]            # a registry or fills line holds no prices: funding and borrow run from the hour line before it
    books = {b: (p[-1][2] if p[-1][2] is not None else lv.start_book(reg)) for b, p in r["paths"].items()}
    targets = {b: read_targets(spec, now.tz_localize(None)) for b, spec in reg["books"].items()}
    inp = gather(prev_hour, reg, targets, now, fetch, books)
    inp["inputs"] = archive(INPUT_DIRS, folder)
    apr0 = float(prev_hour.get("inputs", {}).get("borrow_apr", 0.0))
    starts = {b: e["t"] for e in r["entries"] if e.get("kind") == "registry" and e["seq"] > prev_hour["seq"] for b in e["change"]["add_books"]}   # a book added since the last hour line steps from its registry line
    out_books = {}
    for b, spec in reg["books"].items():
        t = targets[b]
        fr = lv.fractions(spec["kind"], t.get("body"), t.get("fade")) if t.get("body") is not None else dict(books[b]["applied"])
        s = lv.step(books[b], starts.get(b, prev_hour["t"]), iso, inp, fr, reg, apr0)
        out_books[b] = {**{k: v for k, v in s.items() if k != "marks"}, "fracs": fr}
    entry = {"seq": prev["seq"] + 1, "t": iso, "prev": r["hashes"][-1], "kind": "hour", "code": code_hash(), "inputs": inp, "books": out_books}
    if torn:
        entry["torn"] = torn
    raw = append(folder, entry)
    seq = entry["seq"]
    anchors = stamp(folder, seq, lv.line_hash(raw), send)
    hashes = dict(enumerate(r["hashes"]))
    hashes[seq] = lv.line_hash(raw)
    try:
        upgraded = upgrade(folder, hashes, now.timestamp(), send)
    except (OSError, ValueError, IndexError) as e:             # a late proof is fetched next hour; it must not cost this line
        upgraded = f"failed: {type(e).__name__}"
    out = {"seq": seq, "status": "written", "equity": {b: round(x["equity"], 2) for b, x in out_books.items()}, "anchors": anchors, "upgraded": upgraded}
    cfg = fills_config(folder)
    if cfg is not None:                                        # the switch: without fills.json nothing below runs and the ledger is as before
        t = now + pd.Timedelta(seconds=max(1, math.ceil(_time.monotonic() - began)))     # after the hour line, by the time it took
        try:
            out["fills"] = fills_line(folder, r["sources"], cfg, seq, lv.line_hash(raw), t, account, send)
        except Exception as e:                                 # the hour line is written and stamped: a fills failure must not undo or block it
            out["fills"] = {"status": f"failed: {type(e).__name__}: {str(e)[:160]}"}
    return out


# ------------------------------------------------------------------------------------------------ fills (audit Y11)
def fills_config(folder: Path) -> Optional[Dict[str, dict]]:
    """The sources fills.json names, or None when the switch is off (no file). A file that does not parse is off too, and says so."""
    p = Path(folder) / FILLS
    if not p.exists():
        return None
    try:
        src = json.loads(p.read_text(encoding="utf-8")).get("sources")
    except (OSError, ValueError, AttributeError):
        return {}
    return {str(k): v for k, v in src.items() if isinstance(v, dict) and "@" not in str(k)} if isinstance(src, dict) else {}   # "@" is the per-runner suffix


def account_post(venue: str, body: dict):
    """One read of a venue's public info endpoint. Mainnet through the shared rate-limited reader, the testnet on its own host."""
    if venue == "mainnet":
        return post(body)
    import requests
    r = requests.post(lv.VENUE_INFO[venue], json=body, timeout=20)
    r.raise_for_status()
    return r.json()


def address_of(spec: dict) -> str:
    """An account's public address: the one fills.json gives, else the testnet's from HL_TESTNET_ADDRESS (as ledger_recon reads it) or the mainnet's
    from state/mainnet/config.json. Never anything derived from a key."""
    a = str(spec.get("address") or "").strip()
    if not a and spec.get("venue") == "testnet":
        a = os.environ.get("HL_TESTNET_ADDRESS", "").strip()
    if not a and spec.get("venue") == "mainnet" and MAINNET_CONFIG.exists():
        a = str(json.loads(MAINNET_CONFIG.read_text(encoding="utf-8")).get("address") or "").strip()
    return a


def testnet_runner() -> str:
    """The runner the testnet copy runs, from state/testnet/runner.txt as fund_tick reads it; checked against the known names before it names a path."""
    from .. import runner_names as rn
    rt = TESTNET_RUNNER
    runner = rt.read_text(encoding="utf-8").strip() if rt.exists() else "stack_core"
    if runner not in rn.STACK_RUNNERS:
        raise ValueError(f"state/testnet/runner.txt names no known runner ({runner[:40]!r})")
    return runner


def file_record(spec: dict, old: Optional[dict]) -> Optional[dict]:
    """The whole lines a file gained since its last record. First seen, changed by its writer since (it no longer starts with what the ledger
    holds), or another file under the same name, it starts again: a pin, the sha256 of its bytes so far, and nothing copied; what follows is.
    The newest line waits for the one after it: the testnet runner amends the line it just wrote in place (stack_testnet.amend_journal),
    and a torn line has no newline yet. {testnet_runner} in the path is the runner state/testnet/runner.txt names now."""
    path = spec["file"].replace("{testnet_runner}", testnet_runner()) if "{testnet_runner}" in spec["file"] else spec["file"]
    p = Path(path)
    if not p.exists():
        return None
    raw = p.read_bytes()
    whole = raw[:raw.rfind(b"\n") + 1]
    final = whole[:whole.rfind(b"\n", 0, len(whole) - 1) + 1] if whole else b""
    if old is None or old.get("file") != path or not lv.file_matches(old, raw):
        rec = {"file": path, "from": len(final), "to": len(final), "text": "", "pin": hashlib.sha256(final).hexdigest()}
        if old is not None:
            rec["changed"] = ("another file under this name" if old.get("file") != path else
                              "the file no longer starts with what the ledger holds of it") + ", so it starts again with a new pin"
        return rec
    if len(final) <= old["to"]:
        return None
    return {"file": path, "from": old["to"], "to": len(final), "text": final[old["to"]:].decode("utf-8", "surrogateescape")}


def venue_record(spec: dict, old: Optional[dict], t_ms: int, account: Callable) -> Optional[dict]:
    """An account's fills, funding and transfers in (the last record's end, t_ms - VENUE_LAG_S], and its positions and value as read now."""
    venue, address = spec.get("venue"), address_of(spec)
    if venue not in lv.VENUE_INFO or not address:
        raise ValueError(f"no {venue} address: set it in {FILLS}" + (" or HL_TESTNET_ADDRESS" if venue == "testnet" else ""))
    if old is not None and old["address"].lower() != address.lower():
        raise ValueError("the account changed since its last record: give the new one its own source name")
    t1 = t_ms - VENUE_LAG_S * 1000
    t0 = old["to_ms"] if old is not None else int(spec.get("since_ms") or t1 - H_MS)
    if t1 <= t0:
        return None
    rows = {k: lv.account_rows(account, venue, k, address, t0, t1) for k in lv.ACCOUNT_TYPES}
    st = account(venue, {"type": "clearinghouseState", "user": address}) or {}
    spot = account(venue, {"type": "spotClearinghouseState", "user": address}) or {}
    state = {"accountValue": (st.get("marginSummary") or {}).get("accountValue"),
             "positions": {p["position"]["coin"]: p["position"]["szi"] for p in st.get("assetPositions") or [] if p.get("position")},
             "spot": {b["coin"]: b["total"] for b in spot.get("balances") or [] if b.get("coin")}}
    return {"venue": venue, "address": address, "from_ms": t0, "to_ms": t1, **rows, "state": state}


def fills_line(folder: Path, recorded: Dict[str, dict], cfg: Dict[str, dict], seq: int, prev_hash: str, t: pd.Timestamp,
               account: Callable, send: Callable) -> dict:
    """One fills line after the hour line seq, every source on its own: one that cannot be read is named and taken next hour."""
    import time as _time
    t_ms = int(t.timestamp() * 1000)
    stop = _time.monotonic() + FILLS_BUDGET_S
    got, status = {}, {}
    for name, spec in sorted(cfg.items()):
        if _time.monotonic() > stop:
            status[name] = f"not read: the fills step's {FILLS_BUDGET_S} s were used up; next hour's window covers it"
            continue
        try:
            if "{testnet_runner}" in str(spec.get("file", "")):     # each runner's journal is its own source: a switch never cuts one short or joins two
                runner = testnet_runner()
                name, spec = f"{name}@{runner}", {**spec, "file": spec["file"].replace("{testnet_runner}", runner)}
            rec = file_record(spec, recorded.get(name)) if "file" in spec else venue_record(spec, recorded.get(name), t_ms, account)
        except Exception as e:                                 # requests, json and the venue raise many types: this source waits for next hour
            status[name] = f"failed: {type(e).__name__}: {str(e)[:120]}"
            continue
        if rec is not None:                                    # never append what replay would refuse: the ledger would stop for every book
            bad = lv.fills_problems({"seq": seq + 1, "t": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "code": {"check": "-"}, "sources": {name: rec}},
                                    {name: copy.deepcopy(recorded[name])} if name in recorded else {})
            if bad:
                status[name] = "refused: " + bad[0][:160] + " (give it a new source name in fills.json)"
                continue
        status[name] = "recorded" if rec is not None else "nothing new"
        if rec is not None:
            got[name] = rec
    if not got:
        return {"status": "nothing to record" if cfg else f"{FILLS} names no sources or does not parse", "sources": status}
    entry = {"seq": seq + 1, "t": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "prev": prev_hash, "kind": "fills", "code": code_hash(), "sources": got}
    bad = lv.fills_problems(entry, {n: copy.deepcopy(recorded[n]) for n in got if n in recorded})
    if bad:                                                    # the whole line, as replay will read it: one it would refuse is never written
        return {"status": "refused: " + bad[0][:200], "sources": status}
    raw = append(folder, entry)
    return {"seq": seq + 1, "status": "written", "sources": status, "anchors": stamp(folder, seq + 1, lv.line_hash(raw), send)}


def fills_on(folder: Path = ROOT, now: Optional[pd.Timestamp] = None, testnet_address: str = "") -> dict:
    """Switches fills on with the books that trade: the carry book's paper runner, the testnet runner (state/testnet/runner.txt) and the mainnet
    pilot, each by its journal, the testnet's fills file, and both accounts. The testnet's public address is written in when given (or found in
    HL_TESTNET_ADDRESS), as the hourly tick runs without it; the mainnet's is read each hour from state/mainnet/config.json.
    Each account's record starts at this moment (since_ms), even if its address is only set later: nothing traded after the switch is left out."""
    addr = (testnet_address or os.environ.get("HL_TESTNET_ADDRESS", "")).strip()
    if addr and not (addr.startswith("0x") and len(addr) == 42 and all(c in "0123456789abcdefABCDEF" for c in addr[2:])):
        raise SystemExit("the testnet address is not a 0x address")
    since = int((pd.Timestamp.now(tz="UTC") if now is None else now).timestamp() * 1000)
    cfg = {"sources": {"carry_paper": {"file": "state/hl_core_exec/stack_core/journal.jsonl"},
                       "testnet_journal": {"file": "state/hl_core_exec/{testnet_runner}/testnet/journal.jsonl"},
                       "testnet_fills": {"file": "state/hl_core_exec/{testnet_runner}/testnet_fills.jsonl"},
                       "testnet_account": {"venue": "testnet", "since_ms": since, **({"address": addr} if addr else {})},
                       "mainnet_journal": {"file": "state/mainnet/book/journal.jsonl"},
                       "mainnet_account": {"venue": "mainnet", "since_ms": since}}}
    Path(folder).mkdir(parents=True, exist_ok=True)
    write_whole(Path(folder) / FILLS, json.dumps(cfg, indent=1).encode("utf-8"))
    return cfg


# ------------------------------------------------------------------------------------------------ views
def board_lines(folder: Path = ROOT, shadow: Path = SHADOW) -> List[str]:
    """The checked ledger's scoreboard, with each book's own scored record over the same days beside it: the two should agree, give or take costs."""
    if not (Path(folder) / "ledger.jsonl").exists():
        return ["Ledger: not started"]
    r = lv.replay(Path(folder))
    a = lv.anchors(Path(folder), r["hashes"])
    r["problems"] = r["problems"] + lv.check_inputs(Path(folder), r["entries"])
    ok = not (r["problems"] or a["problems"] or lv.coverage_problems(a))
    lines = ["Forward ledger (units, real mids, modelled funding and borrow, verified outside time-stamps): " + ("verifies offline; ledger_verify --online checks it against the venue" if ok else "DOES NOT VERIFY, run ledger_verify")]
    lines += lv.board(r, a)
    for b, path in r["paths"].items():
        p = Path(shadow) / f"{b}_daily.parquet"
        if len(path) < 2 or not p.exists():
            continue
        rec = pd.read_parquet(p)["net"]
        rec = rec[rec.index >= pd.Timestamp(path[0][0][:10])]
        if len(rec):
            lines.append(f"  {b}'s scored record over the same days: {float((1 + rec).prod() - 1):+.2%}")
    return lines


def health(folder: Path = ROOT, now: Optional[pd.Timestamp] = None) -> List[str]:
    """Problems for hl_status: a ledger that stopped, does not check, or lost its outside time-stamps cannot vouch for those hours later."""
    p = Path(folder) / "ledger.jsonl"
    if not p.exists():
        return []
    now = now or pd.Timestamp.now(tz="UTC")
    last = last_line(folder)
    if last is None:
        return ["the forward ledger is part-written and has no complete line"] if p.stat().st_size else []
    e = json.loads(last)
    out = []
    age = (now - pd.Timestamp(e["t"])) / pd.Timedelta(hours=1)
    if age > 2:
        out.append(f"the forward ledger has not written for {age:.0f} hours. Those hours cannot be recorded afterwards")
    r = lv.replay(Path(folder))
    bad = r["problems"]
    for name, spec in sorted((fills_config(folder) or {}).items()):     # fills on: an account is recorded every hour, so one that is not has stopped
        src = r.get("sources", {}).get(name)
        if "venue" not in spec or (src is not None and "venue" not in src) or not address_of(spec):
            continue                                           # a file, a name refused for changing kind, or no address yet (mainnet not set up)
        since = src["to_ms"] if src is not None else int(spec.get("since_ms") or 0)
        if now.timestamp() * 1000 - since > 3 * H_MS:
            out.append(f"the forward ledger has not recorded the {name} account for over 3 hours: the run's output names why (an address missing from {FILLS}?)")
    if bad:
        out.append(f"the forward ledger does not check, so it has stopped adding lines: {bad[0]}")
    if not list((Path(folder) / "anchors").glob(f"{e['seq']:06d}.*.tsr")):
        out.append("the forward ledger's newest line has no outside time-stamp: check the server reaches timestamp.digicert.com")
    return out


if __name__ == "__main__":
    if sys.argv[1:] == ["board"]:
        print("\n".join(board_lines()))
    elif sys.argv[1:2] == ["verify"]:
        sys.exit(lv.main(sys.argv[2:] or [str(ROOT)]))
    elif sys.argv[1:] == ["write"]:                           # the hourly tick calls run(); by hand it must be asked for
        print(json.dumps(run(), indent=1, default=str))
    elif sys.argv[1:] == ["head"]:                            # the newest line, for whoever keeps heads outside (audit Y10): ledger_verify --held checks them
        r = lv.replay(ROOT, pin=False)
        print(f"{len(r['hashes']) - 1} {r['hashes'][-1]} {r['entries'][-1]['t']}" if r["hashes"] else "no ledger")
    elif sys.argv[1:2] == ["fills-on"] and len(sys.argv) <= 3:   # the owner's switch for fills lines (audit Y11); delete state/ledger/fills.json to stop
        print(json.dumps(fills_on(testnet_address=(sys.argv[2:] or [""])[0]), indent=1))
    elif sys.argv[1:] == ["register-pilot"]:
        print(json.dumps(register_pilot(), indent=1, default=str))
    else:
        print("usage: python -m apex.fund.ledger board | verify [folder] | write | head | fills-on [testnet address] | register-pilot   (write appends this hour's line)", file=sys.stderr)
        sys.exit(2)
