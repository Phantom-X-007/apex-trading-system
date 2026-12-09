"""Bounded, read-only projection of the liquidation shadow ledger."""

from __future__ import annotations

from decimal import Decimal, localcontext
import json
from pathlib import Path
import re
import stat
import time

LEDGER = Path("state/paper/liq_shadow")
TAIL_BYTES = 512 * 1024
MAX_ROWS = 1500
DISPLAY_ROWS = 60
FILES = ("scans", "opportunities", "outcomes")
BOT_CHAINS = {
    "aave": {"1", "8453", "42161"},
    "morpho": {"1", "8453"},
    "compound": {"1", "8453", "42161"},
    "kamino": {"solana"},
    "svr": {"1"},
    "atlas": {"8453", "42161", "unknown"},
}
_ID = re.compile(r"[A-Za-z0-9_-]{1,96}")
_CODE = re.compile(r"[A-Z][A-Z0-9_]{1,63}")
_QUANTITY = re.compile(r"[0-9]{1,22}")
_AMOUNT = re.compile(r"-?[0-9]{1,78}(?:\.[0-9]{1,36})?")
_ADDRESS = re.compile(r"(?:0x[0-9a-fA-F]{40}|[1-9A-HJ-NP-Za-km-z]{32,44})")
_ASSET = re.compile(r"[a-zA-Z0-9._-]{1,44}")
_MAX_DATE = 253402300799999


def _bounded_int(value, cap):
    return type(value) is int and 0 <= value <= cap


def _pattern(regex):
    return lambda value: isinstance(value, str) and regex.fullmatch(value) is not None


def _count(value):
    return _bounded_int(value, 1_000_000_000)


def _stamp(value):
    return _bounded_int(value, _MAX_DATE) and value > 0


def _amount(value):
    return _pattern(_AMOUNT)(value)


def _asset(value):
    return _pattern(_ASSET)(value)


def _codes(value):
    return isinstance(value, list) and len(value) <= 32 and all(_pattern(_CODE)(x) for x in value)


_FIELDS = {
    "scans": {
        "event": lambda x: x in ("scan", "hint", "auction", "refusal"),
        "block": _pattern(_QUANTITY),
        "scanned": _count,
        "unreadable": _count,
        "liquidatable": _count,
        "providers": _count,
        "agreement": lambda x: type(x) is bool,
        "latency_ms": lambda x: _amount(x) and Decimal(x) >= 0,
        "refusals": _codes,
    },
    "opportunities": {
        "block": _pattern(_QUANTITY),
        "borrower": _pattern(_ADDRESS),
        "debt": _asset,
        "collateral": _asset,
        "repay": _amount,
        "repay_unit": lambda x: x in ("raw", "token"),
        "gross_usd": _amount,
        "gas_usd": _amount,
        "gas_units": _pattern(_QUANTITY),
        "bid_usd": _amount,
        "net_usd": _amount,
        "simulation_agreement": lambda x: type(x) is bool,
    },
    "outcomes": {
        "opportunity_id": _pattern(_ID),
        "verdict": lambda x: x in ("would_win", "would_lose", "observed"),
        "liquidator": _pattern(_ADDRESS),
        "block": _pattern(_QUANTITY),
        "window_start_ms": _stamp,
        "window_end_ms": _stamp,
        "actual": _count,
        "detected": _count,
    },
}


def validate(kind: str, row: object) -> bool:
    """Strict schema allowlist. Unknown fields never enter the projection."""
    if not isinstance(row, dict) or type(row.get("v")) is not int or row["v"] != 1:
        return False
    bot, chain = row.get("bot"), row.get("chain")
    if not isinstance(bot, str) or not isinstance(chain, str) or chain not in BOT_CHAINS.get(bot, ()):
        return False
    if not _stamp(row.get("at_ms")) or not _pattern(_ID)(row.get("id")):
        return False
    fields = _FIELDS[kind]
    payload = row.keys() - {"v", "id", "at_ms", "bot", "chain"}
    if not payload or not payload <= fields.keys() or any(not fields[key](row[key]) for key in payload):
        return False
    if kind == "opportunities":
        return "net_usd" in payload and row.get("simulation_agreement") is not False
    if kind == "outcomes":
        coverage = {"window_start_ms", "window_end_ms", "actual", "detected"}
        if payload & coverage:
            return (payload == coverage and row["window_start_ms"] < row["window_end_ms"] <= row["at_ms"]
                    and row["detected"] <= row["actual"])
        return {"opportunity_id", "verdict"} <= payload
    return row.get("event") in ("hint", "auction") or bool(payload - {"event"})


def tail(path: Path, limit: int | None = None) -> tuple[list[bytes], bool, bool]:
    """Read a fixed byte budget and only complete newline-terminated records."""
    budget = TAIL_BYTES if limit is None else limit
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return [], False, True
        with path.open("rb") as file:
            size = file.seek(0, 2)
            start = max(size - budget, 0)
            file.seek(max(start - 1, 0))
            boundary = file.read(1) if start else b"\n"
            raw = file.read(min(size, budget))
    except FileNotFoundError:
        return [], False, False
    except OSError:
        return [], False, True
    lines = raw.split(b"\n")[:-1]
    if boundary != b"\n":
        lines = lines[1:]
    return lines, bool(start), False


def read_rows(folder: Path, kind: str) -> tuple[list[dict], int, bool, bool]:
    lines, truncated, error = tail(folder / f"{kind}.jsonl")
    rows = {}
    invalid = 0
    for line in lines:
        try:
            row = json.loads(line)
            valid = validate(kind, row)
        except (ValueError, RecursionError):
            valid = False
        if valid:
            rows[row["id"]] = row
        else:
            invalid += 1
    ordered = sorted(rows.values(), key=lambda row: (row["at_ms"], row["id"]))
    return ordered[-MAX_ROWS:], invalid, truncated or len(ordered) > MAX_ROWS, error


def _mask_row(row):
    masked = {}
    for key, value in row.items():
        if key in {"id", "opportunity_id"}:
            continue
        if key in {"borrower", "liquidator", "debt", "collateral"} and _pattern(_ADDRESS)(value):
            value = ("0x" if value.startswith("0x") else value[:4]) + "\u2026" + value[-4:]
        masked[key] = value
    return masked


def snapshot(root: Path, *, viewer: bool = False) -> dict:
    now_ms = time.time_ns() // 1_000_000
    scans, scan_bad, scan_cut, scan_err = read_rows(root / LEDGER, "scans")
    opportunities, opp_bad, opp_cut, opp_err = read_rows(root / LEDGER, "opportunities")
    outcomes, out_bad, out_cut, out_err = read_rows(root / LEDGER, "outcomes")
    # Exclude future evidence from the live view and all aggregates.
    future = sum(row["at_ms"] > now_ms for row in [*scans, *opportunities, *outcomes])
    scans = [row for row in scans if row["at_ms"] <= now_ms]
    opportunities = [row for row in opportunities if row["at_ms"] <= now_ms]
    outcomes = [row for row in outcomes if row["at_ms"] <= now_ms]
    observed = {(row["bot"], row["chain"], row["opportunity_id"]): row
                for row in outcomes if "opportunity_id" in row}
    coverage = next((row for row in reversed(outcomes) if "actual" in row), None)
    pnl, totals = [], {}
    with localcontext() as ctx:
        ctx.prec = 124
        running = Decimal(0)
        for row in opportunities:
            delta = Decimal(row["net_usd"])
            bot = row["bot"]
            totals[bot] = totals.get(bot, Decimal(0)) + delta
            running += delta
            pnl.append({"at_ms": row["at_ms"], "bot": bot,
                        "bot_usd": format(totals[bot], "f"), "total_usd": format(running, "f")})
        if pnl:
            totals["total"] = running
    # Borrower and liquidator identities are always masked in the presentation.
    items = []
    for row in reversed(opportunities[-DISPLAY_ROWS:]):
        outcome = observed.get((row["bot"], row["chain"], row["id"]))
        public_row = _mask_row(row)
        public_row["outcome"] = _mask_row(outcome) if outcome else None
        items.append(public_row)
    return {
        "v": 1, "as_of_ms": now_ms,
        "scans": [_mask_row(row) if viewer else row for row in reversed(scans[-DISPLAY_ROWS:])],
        "opportunities": items, "pnl": pnl,
        "totals": {bot: format(value, "f") for bot, value in totals.items()},
        "capture": _mask_row(coverage) if coverage else None,
        "invalid_rows": scan_bad + opp_bad + out_bad + future,
        "truncated": scan_cut or opp_cut or out_cut,
        "read_error": scan_err or opp_err or out_err,
    }
