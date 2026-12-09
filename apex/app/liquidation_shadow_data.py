"""Bounded, read-only projection of the liquidation shadow ledger."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal, localcontext
import json
from pathlib import Path
import re
import stat
import time

from apex.app import liquidation_status_codes as status_codes

LEDGER = Path("state/paper/liq_shadow")
TAIL_BYTES = 512 * 1024
MAX_ROWS = 1500
DISPLAY_ROWS = 60
BOT_GROUPS = 24  # Per-bot group floor so a filter chip still has rows when another bot bursts.
GROUP_ROWS = 12  # Newest member rows carried inside one grouped feed entry.
LENDERS = ("aave", "morpho", "compound", "kamino")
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
_EVM_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
_ADDRESS = re.compile(r"(?:0x[0-9a-fA-F]{40}|[1-9A-HJ-NP-Za-km-z]{32,44})")
_ASSET = re.compile(r"[a-zA-Z0-9._-]{1,44}")
_FEED = re.compile(r"[A-Za-z0-9._-]{1,44}(?:/[A-Za-z0-9._-]{1,44})?")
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


# Scan schema v2 adds observed auction and hint detail. Only v2 hint/auction rows may carry it.
AUCTION_FIELDS = {
    "feed": _pattern(_FEED),
    "pair": _pattern(_FEED),
    "dapp_control": _pattern(_EVM_ADDRESS),
    "aggregator": _pattern(_EVM_ADDRESS),
    "source_id": _pattern(_ID),
    "deadline_block": _pattern(_QUANTITY),
    "target_block": _pattern(_QUANTITY),
    "max_target_block": _pattern(_QUANTITY),
    "receipt_lag_ms": lambda x: type(x) is int and abs(x) <= _MAX_DATE,
    "parsed": lambda x: type(x) is bool,
}
SCHEMA = {"scans": (1, 2), "opportunities": (1,), "outcomes": (1,)}
_FIELDS = {
    "scans": {
        **AUCTION_FIELDS,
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
    if not isinstance(row, dict) or type(row.get("v")) is not int or row["v"] not in SCHEMA[kind]:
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
    if payload & AUCTION_FIELDS.keys() and (row["v"] < 2 or row.get("event") not in ("hint", "auction")):
        return False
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


def _mask_row(row, *, keep_id=False):
    masked = {}
    for key, value in row.items():
        if key == "opportunity_id" or key == "id" and not keep_id:
            continue
        if key in {"borrower", "liquidator", "debt", "collateral"} and _pattern(_ADDRESS)(value):
            value = ("0x" if value.startswith("0x") else value[:4]) + "…" + value[-4:]
        masked[key] = value
    return masked


def _group_key(row):
    """Consecutive rows with the same key collapse into one feed entry.

    Auction and hint bursts collapse per bot across chains. Scans and refusals
    collapse only per bot and chain, so every lender keeps its own entries.
    """
    event = row.get("event", "scan")
    if event in ("hint", "auction"):
        return row["bot"], event
    return row["bot"], event, row["chain"], tuple(row.get("refusals", ())) if event == "refusal" else ()


def _screening_groups(scans, *, viewer):
    """Group newest-first before applying the display limit.

    The newest DISPLAY_ROWS groups are kept, plus up to BOT_GROUPS per bot, so
    a burst from one bot cannot push every other bot out of the payload.
    """
    groups, previous = [], None
    for row in reversed(scans):
        key = _group_key(row)
        if key != previous:
            groups.append({"bot": row["bot"], "event": row.get("event", "scan"), "chains": [],
                           "count": 0, "last_ms": row["at_ms"], "rows": []})
            previous = key
        group = groups[-1]
        group["count"] += 1
        group["first_ms"] = row["at_ms"]
        group["key"] = row["id"]  # Oldest member keeps the entry stable while newer rows join it.
        if row["chain"] not in group["chains"]:
            group["chains"].append(row["chain"])
        if len(group["rows"]) < GROUP_ROWS:
            group["rows"].append(_mask_row(row))
    kept, per_bot = [], {}
    for index, group in enumerate(groups):
        per_bot[group["bot"]] = per_bot.get(group["bot"], 0) + 1
        if index < DISPLAY_ROWS or per_bot[group["bot"]] <= BOT_GROUPS:
            if viewer:
                group["key"] = str(index)
            kept.append(group)
    return kept


def _screening_totals(scans, opportunities):
    latest = {}
    counts = {"scans": 0, "auctions": 0, "hints": 0, "would_take": len(opportunities),
              "liquidatable_scans": 0,
              "window_start_ms": scans[0]["at_ms"] if scans else None,
              "window_end_ms": scans[-1]["at_ms"] if scans else None}
    for row in scans:
        event = row.get("event", "scan")
        if event == "scan":
            counts["scans"] += 1
            if row["bot"] in LENDERS:
                counts["liquidatable_scans"] += row.get("liquidatable", 0) > 0
                for metric in ("scanned", "liquidatable"):
                    if metric in row:
                        latest[row["bot"], row["chain"], metric] = row[metric]
        elif event in ("auction", "hint"):
            counts[event + "s"] += 1
    # Latest measured value per lender and chain. Absent everywhere stays None, never zero.
    for metric in ("scanned", "liquidatable"):
        values = [value for (_, _, name), value in latest.items() if name == metric]
        counts[metric] = sum(values) if values else None
    counts["lender_chains"] = len({(bot, chain) for bot, chain, _ in latest})
    # Where the latest scan found liquidatable borrowers, so an empty P&L can say why.
    counts["liquidatable_by"] = [{"bot": bot, "chain": chain, "count": value}
                                 for (bot, chain, name), value in sorted(latest.items())
                                 if name == "liquidatable" and value > 0]
    return counts


# Fleet health. One row per bot and chain, derived only from retained ledger rows.
STALE_MULTIPLE = 5            # Red when the newest heartbeat is this many normal intervals old ...
STALE_FLOOR_MS = {"scan": 180_000, "event": 1_800_000}  # ... and older than this floor (hint feeds are bursty).
RECENT_MULTIPLE = 3           # Codes and coverage are read across this many intervals back from the newest row,
RECENT_FLOOR_MS = 120_000     # so two scanners writing one bot-chain cannot flip the state on every refresh.
DEFAULT_INTERVAL_MS = 60_000  # Used until a bot-chain has two heartbeats in the window.
EVENT_FEEDS = {"svr": "hint", "atlas": "auction"}
_RANK = {"error": 0, "warn": 1, "info": 2}


def _lower(sentence):
    return sentence[0].lower() + sentence[1:] if sentence[1:2].islower() else sentence


def _interval(stamps):
    gaps = sorted(b - a for a, b in zip(stamps, stamps[1:]) if b > a)
    return gaps[len(gaps) // 2] if gaps else None


def _entries(rows):
    """Dictionary entries for the codes on these rows, most severe first, first appearance kept."""
    seen = {}
    for row in reversed(rows):
        for code in row.get("refusals", ()):
            seen.setdefault(code, status_codes.describe(code))
    return sorted(seen.values(), key=lambda entry: _RANK[entry["severity"]])


def _verdict(base, state, entry, reason):
    """A state explained by one dictionary entry: its code follows the reason, other codes are listed apart."""
    return {**base, "state": state, "cause": entry["category"], "reason": reason, "fix": entry["fix"],
            "code": entry["code"], "codes": [code for code in base["codes"] if code != entry["code"]]}


def _health_row(bot, chain, rows, now_ms):
    event_feed = bot in EVENT_FEEDS
    beat = EVENT_FEEDS.get(bot, "scan")
    beats = [row for row in rows if row.get("event", "scan") == beat]
    base = {"bot": bot, "chain": chain, "code": None, "codes": [], "last_ms": None, "interval_ms": None, "events": len(beats),
            "scanned": None, "liquidatable": None, "providers": None}
    noun = {"hint": "oracle hints", "auction": "auctions", "scan": "scans"}[beat]
    if not beats:
        return {**base, "state": "red", "cause": "stale",
                "reason": f"No {noun} in the retained ledger window",
                "fix": "Check that this shadow bot and the ledger adapter are running"}
    stamps = sorted({row["at_ms"] for row in beats})
    measured = _interval(stamps)
    interval = measured or DEFAULT_INTERVAL_MS
    latest = beats[-1]
    base.update(last_ms=latest["at_ms"], interval_ms=measured)
    stale_after = max(STALE_MULTIPLE * interval, STALE_FLOOR_MS["event" if event_feed else "scan"])
    if now_ms - latest["at_ms"] > stale_after:
        return {**base, "state": "red", "cause": "stale",
                "reason": f"No new {noun} — the last one is more than {STALE_MULTIPLE}× its normal interval old",
                "fix": "Check that this shadow bot and the ledger adapter are still running"}
    since = latest["at_ms"] - max(RECENT_MULTIPLE * interval, RECENT_FLOOR_MS)
    if event_feed:
        # Evaluations and refusals ride beside the feed; the feed itself is the heartbeat.
        checks = [row for row in rows if row.get("event") in ("scan", "refusal")]
        if checks:
            span = max(RECENT_MULTIPLE * (_interval(sorted({row["at_ms"] for row in checks})) or interval), RECENT_FLOOR_MS)
            checks = [row for row in checks if row["at_ms"] >= max(checks[-1]["at_ms"] - span, now_ms - stale_after)]
        entries = _entries(checks)
        base["codes"] = [entry["code"] for entry in entries]
        trouble = [entry for entry in entries if entry["severity"] != "info" or not entry["known"]]
        if trouble:
            return _verdict(base, "amber", trouble[0], f"Receiving {noun}, but " + _lower(trouble[0]["sentence"]))
        window = sum(row["at_ms"] >= since for row in beats)
        return {**base, "state": "green", "cause": None,
                "reason": f"Receiving {noun} · {window} in the last {round((latest['at_ms'] - since) / 60000) or 1} min",
                "fix": "Nothing to fix"}
    recent = [row for row in beats if row["at_ms"] >= since]
    entries = _entries(recent)
    base["codes"] = [entry["code"] for entry in entries]
    counted = [row for row in recent if "scanned" in row]
    best = max(counted, key=lambda row: (row["scanned"], row["at_ms"])) if counted else latest
    scanned = best.get("scanned")
    base.update(scanned=scanned, liquidatable=best.get("liquidatable"), providers=best.get("providers"))
    # Quorum and provider errors are read from the newest scan only: a recovered scan is not held red.
    errors = [entry for entry in _entries([latest]) if entry["severity"] == "error"]
    warns = [entry for entry in entries if entry["severity"] != "info"]
    if errors:
        return _verdict(base, "red", errors[0], errors[0]["sentence"])
    if scanned and warns and warns[0]["severity"] == "error":
        # The newest scan recovered, but an earlier one in the recent window was skipped.
        skipped = sum(any(status_codes.describe(code)["severity"] == "error" for code in row.get("refusals", ()))
                      for row in recent)
        return _verdict(base, "amber", warns[0], f"{scanned:,} borrowers checked · {skipped} of the last {len(recent)} "
                        "scans skipped because " + _lower(warns[0]["sentence"].split(" — ")[0]))
    if scanned == 0:
        if warns:
            return _verdict(base, "red", warns[0], "No borrowers checked — " + _lower(warns[0]["sentence"]))
        return {**base, "state": "red", "cause": "scanner", "reason": "No borrowers checked",
                "fix": "Check the bot's borrower discovery settings"}
    if warns:
        return _verdict(base, "amber", warns[0], f"{scanned:,} borrowers checked, coverage incomplete — "
                        + _lower(warns[0]["sentence"]) if scanned else warns[0]["sentence"])
    if scanned is None:
        return {**base, "state": "amber", "cause": "scanner",
                "reason": "Scan ran but did not report how many borrowers it checked",
                "fix": "Check the bot's status output includes its borrower count"}
    if best.get("agreement") is False or type(best.get("providers")) is int and best["providers"] < 2:
        return {**base, "state": "amber", "cause": "provider",
                "reason": f"{scanned:,} borrowers checked, but only one data provider answered",
                "fix": status_codes.CODES["RPC_PROVIDERS_INSUFFICIENT"]["fix"]}
    agreed = f" · {best['providers']} providers agreed" if best.get("agreement") is True else ""
    return {**base, "state": "green", "cause": None,
            "reason": f"{scanned:,} borrowers checked" + agreed, "fix": "Nothing to fix"}


def fleet_health(scans, now_ms):
    """Green, amber or red per bot and chain, with the reason, the fix and a provider-refusal summary."""
    by_pair = {}
    for row in scans:
        by_pair.setdefault((row["bot"], row["chain"]), []).append(row)
    rows = [_health_row(bot, chain, by_pair.get((bot, chain), []), now_ms)
            for bot in BOT_CHAINS for chain in sorted(BOT_CHAINS[bot], key=lambda c: (c != "1", c))
            if chain != "unknown"]
    states = Counter(row["state"] for row in rows)
    causes = Counter(row["cause"] for row in rows if row["state"] == "red")
    dominant = max(causes.items(), key=lambda item: (item[1], item[0] == "provider"))[0] if causes else None
    seen = Counter(code for row in scans for code in row.get("refusals", ()))
    unknown = {code: count for code, count in seen.items() if code not in status_codes.CODES}
    return {"rows": rows, "states": {state: states.get(state, 0) for state in ("green", "amber", "red")},
            "red_causes": dict(causes), "dominant_red_cause": dominant,
            "codes_seen": len(seen), "unknown_codes": dict(sorted(unknown.items()))}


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
        "v": 2, "as_of_ms": now_ms,
        "scans": [_mask_row(row) if viewer else row for row in reversed(scans[-DISPLAY_ROWS:])],
        "screening_groups": _screening_groups(scans, viewer=viewer),
        "screening_totals": _screening_totals(scans, opportunities),
        "fleet": fleet_health(scans, now_ms),
        # Plain-English entries for every code in the retained window; the feed never shows a bare code.
        "code_book": status_codes.book(code for row in scans for code in row.get("refusals", ())),
        "opportunities": items, "pnl": pnl,
        "totals": {bot: format(value, "f") for bot, value in totals.items()},
        "capture": _mask_row(coverage) if coverage else None,
        "invalid_rows": scan_bad + opp_bad + out_bad + future,
        "truncated": scan_cut or opp_cut or out_cut,
        "read_error": scan_err or opp_err or out_err,
    }
