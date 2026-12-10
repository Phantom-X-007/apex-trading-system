"""Project existing shadow captures into the app's bounded JSONL ledger."""

from __future__ import annotations

import argparse
from datetime import datetime
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time

from apex.app import liquidation_shadow_data as ledger


def obj(value):
    return value if isinstance(value, dict) else {}


def rows(value):
    if isinstance(value, dict):
        value = list(value.values())
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def timestamp(value):
    if type(value) is int:
        return value
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is not None:
                return int(parsed.timestamp() * 1000)
        except (ValueError, OverflowError, OSError):
            pass
    return None


def named_codes(*values):
    codes = set()
    for value in values:
        match = re.match(r"^([A-Z][A-Z0-9_]{1,63})(?=:|$)", value) if isinstance(value, str) else None
        if match and match[1] not in {"OK", "DISABLED", "NOT_RUN", "ERROR", "DEGRADED"}:
            codes.add(match[1])
    return sorted(codes)[:32] or None


def duration(*values):
    if all(type(v) is int or isinstance(v, Decimal) and v.is_finite() for v in values):
        total = sum(values)
        if 0 <= total <= 1_000_000:
            return format(total, ".3f")
    return None


def quantity(value):
    if type(value) is int or isinstance(value, str) and value.isascii() and value.isdecimal():
        return str(value)
    return None


def receipt_lag(received_at, reported_at):
    # Both listener formats store report times as Unix seconds and receipt times as milliseconds.
    if ledger._stamp(received_at) and type(reported_at) is int and 0 < reported_at <= ledger._MAX_DATE // 1000:
        return received_at - reported_at * 1000
    return None


def scan(bot, chain, at, *, event="scan", block=None, identity=None, **fields):
    body = {"v": 1, "at_ms": at, "bot": bot, "chain": str(chain), "event": event, "id": "pending"}
    if quantity(block) is not None:
        body["block"] = quantity(block)
    body.update({key: value for key, value in fields.items() if value is not None})
    if body.keys() & ledger.AUCTION_FIELDS.keys():
        body["v"] = 2  # Scan schema v2: hint/auction detail fields. Identity-seeded IDs are unchanged.
    if not ledger.validate("scans", body):
        return None
    seed = [bot, str(chain), identity] if isinstance(identity, str) else body
    body["id"] = hashlib.sha256(json.dumps(seed, sort_keys=True).encode()).hexdigest()
    return body


def evm_scan(bot, chain, at):
    status = chain.get("status")
    indices = obj(chain.get("index"))
    indices = [indices] if "status" in indices else rows(indices)
    markets = rows(chain.get("markets"))
    timing = obj(chain.get("timing"))
    unreadable = chain.get("unreadable")
    if unreadable is None and markets and all(
        mk.get("status") == "OK" and type(mk.get("unreadable")) is int for mk in markets
    ):
        unreadable = sum(mk["unreadable"] for mk in markets)
    providers = chain.get("providers")
    return scan(
        bot, chain.get("chainId"), at, block=chain.get("block"), scanned=chain.get("scanned"),
        unreadable=unreadable, liquidatable=chain.get("liquidatableCount"), providers=providers,
        agreement=True if status == "OK" and type(providers) is int and providers >= 2 else None,
        latency_ms=duration(timing.get("headMs"), timing.get("healthMs")),
        refusals=named_codes(status, chain.get("error"), *(item.get("status") for item in indices + markets)),
    )


def morpho_scan(result, at):
    summary = obj(result.get("summary"))
    discovery = obj(summary.get("discovery"))
    indices = obj(summary.get("index"))
    providers = summary.get("providers")
    markets = rows(summary.get("markets"))
    requested = [market.get("borrowers") for market in markets]
    return scan(
        "morpho", summary.get("chainId"), at, block=summary.get("pinnedBlock"),
        scanned=sum(requested) if "markets" in summary and all(type(n) is int for n in requested) else None,
        liquidatable=summary.get("candidates"),
        providers=providers,
        agreement=True if type(providers) is int and providers >= 2 and summary.get("healthRound") else None,
        latency_ms=duration(obj(summary.get("latencyMs")).get("total")),
        refusals=named_codes(result.get("status"), result.get("error"), discovery.get("status"),
                            *(item.get("status") for item in rows(indices) + markets)),
    )


def kamino_scan(result, at, error=None):
    stats = obj(result.get("stats"))
    fetched, decoded = stats.get("fetched"), stats.get("decoded")
    return scan(
        "kamino", "solana", at, block=result.get("observedSlot"), scanned=fetched,
        unreadable=fetched - decoded if type(fetched) is type(decoded) is int and decoded <= fetched else None,
        liquidatable=stats.get("liquidatable"),
        latency_ms=duration(stats.get("fetchDecodeMs"), stats.get("evaluateMs")),
        refusals=named_codes(result.get("reason"), error, *obj(stats.get("refused"))),
    )


def status_scans(doc):
    # Accept only explicit shadow/disarmed status. There is never an armed fallback.
    if (doc.get("armed") is True or doc.get("liveArmedFlag") is True or doc.get("liveArmed") is True
            or doc.get("sampleMode") is True
            or doc.get("mode") not in ("DRY_RUN_SIMULATION_ONLY", "DISARMED_DRY_RUN_ONLY", "shadow")):
        return
    at = timestamp(doc.get("updatedUtc") or doc.get("ts") or doc.get("asOfMs") or doc.get("updatedAtMs"))
    for bot, key in (("aave", "aaveV3Discovery"), ("compound", "compoundV3Discovery")):
        discovery = obj(doc.get(key))
        if discovery.get("liveBroadcastCapable") is False:
            for chain in rows(discovery.get("chains")):
                yield evm_scan(bot, chain, at)
    scanners = obj(doc.get("scanners"))
    morpho = obj(scanners.get("morpho_blue_liq"))
    if morpho and obj(morpho.get("summary")).get("liveBroadcastCapable") is False:
        yield morpho_scan(morpho, at)
    for scanner in rows(scanners) + rows(doc.get("engines")):
        kamino = obj(scanner.get("kaminoLiveFeed"))
        if kamino:
            yield kamino_scan(kamino, at)


def capture_scans(doc, source):
    at = timestamp(doc.get("completed") or doc.get("at") or doc.get("started"))
    result = obj(doc.get("result"))
    schema = result.get("schema")
    if result.get("liveBroadcastCapable") is False:
        for bot, protocol in (("aave", "aave"), ("compound", "compound")):
            if schema == f"apex.keepers_evm.{protocol}_v3_borrower_scan.v1":
                for chain in rows(result.get("chains")):
                    yield evm_scan(bot, chain, at)
        if schema == "apex.keepers_evm.oev_opportunity_eval.v1":
            affected = obj(result.get("affected"))
            yield scan(
                "svr", "1", at, block=obj(result.get("pin")).get("number"),
                scanned=affected.get("scanned"), unreadable=affected.get("unreadable"),
                latency_ms=duration(obj(result.get("timing")).get("totalMs")),
                refusals=named_codes(result.get("status"), result.get("error"),
                                     *(item.get("status") for item in rows(result.get("borrowers"))
                                       if item.get("error"))),
            )
    if result.get("scanner") == "morpho_blue_liq" and obj(result.get("summary")).get("liveBroadcastCapable") is False:
        yield morpho_scan(result, at)
    if source == "kamino-discovery.jsonl":
        yield kamino_scan(result, at, obj(doc.get("error")).get("error"))


def auction_scan(doc, source):
    if source == "triggers.jsonl" and doc.get("kind") == "svr_oracle_update":
        received_at = timestamp(doc.get("receivedAtMs"))
        target = obj(doc.get("blockTarget"))
        hint_id = doc.get("hintHash")
        return scan(
            "svr", doc.get("chainId"), received_at, event="hint", block=doc.get("stateBlock"), identity=hint_id,
            latency_ms=duration(doc.get("decodeMs")), **auction_fields(
                feed=doc.get("feed"), pair=doc.get("pair"), aggregator=doc.get("aggregator"),
                source_id=hint_id, parsed=True,
                target_block=quantity(target.get("block")), max_target_block=quantity(target.get("maxBlock")),
                receipt_lag_ms=receipt_lag(received_at, doc.get("observationsTimestamp")),
            ),
        )
    if source == "atlas_svr_shadow.jsonl" and doc.get("ev") == "auction" and doc.get("ok") is True:
        received_at = timestamp(doc.get("recvMs"))
        auction_id = doc.get("auctionId")
        return scan(
            "atlas", doc.get("chainId"), received_at, event="auction", identity=auction_id,
            **auction_fields(
                feed=doc.get("feed"), pair=doc.get("pair"), dapp_control=doc.get("control"),
                aggregator=doc.get("aggregator"),
                source_id=auction_id, deadline_block=quantity(doc.get("deadline")), parsed=doc["ok"],
                receipt_lag_ms=receipt_lag(received_at, doc.get("reportTimestamp")),
            ),
        )
    if source == "atlas_svr_shadow.jsonl" and doc.get("ev") == "refusal":
        return scan("atlas", doc.get("chainId", "unknown"), timestamp(doc.get("t")), event="refusal",
                    refusals=named_codes(doc.get("code")))
    return None


def auction_fields(**fields):
    return {key: value for key, value in fields.items() if ledger.AUCTION_FIELDS[key](value)}


def parse(raw):
    try:
        return obj(json.loads(raw, parse_float=Decimal))
    except (ValueError, RecursionError):
        return {}


def document(path):
    try:
        with path.open("rb") as file:
            raw = file.read(2 * 1024 * 1024 + 1)
    except OSError:
        return {}
    return parse(raw) if len(raw) <= 2 * 1024 * 1024 else {}


def incoming(state, capture):
    for name in ("keepers_evm", "evm_hidden_edges_bot", "sol_jito_bot"):
        yield from status_scans(document(state / name / "keeper_status.json"))
    roots = [state / "keepers_evm"]
    if capture is not None:
        roots.append(capture)
        folders = [capture, *sorted(p for p in capture.glob("*") if p.is_dir())]
        for folder in folders:
            for name in ("scans.jsonl", "aave-discovery.jsonl", "compound-discovery.jsonl",
                         "kamino-discovery.jsonl", "morpho-1.jsonl", "morpho-8453.jsonl", "svr-evaluation.jsonl"):
                for raw in ledger.tail(folder / name)[0]:
                    yield from capture_scans(parse(raw), name)
            verified = document(folder / "verified-scan.json")
            if verified.get("block") is not None:
                chain = verified.get("chainId", 8453 if folder.name == "base-paged" else None)
                yield evm_scan("aave", {**verified, "chainId": chain, "status": "OK"}, timestamp(verified.get("at")))
    for root in roots:
        for path in (root / "atlas_svr_shadow.jsonl", root / "svr_shadow/triggers.jsonl"):
            for sequence in (path.with_name(path.name + ".1"), path):
                for raw in ledger.tail(sequence)[0]:
                    yield auction_scan(parse(raw), path.name)


def write_snapshot(path, entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    lines, size = [], 0
    for entry in reversed(entries):
        line = (json.dumps(entry, separators=(",", ":")) + "\n").encode()
        size += len(line)
        if size > ledger.TAIL_BYTES:
            break
        lines.append(line)
    content = b"".join(reversed(lines))
    try:
        with path.open("rb") as prior:
            if prior.read(ledger.TAIL_BYTES + 1) == content:
                return
    except FileNotFoundError:
        pass
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            temporary = Path(tmp.name)
            tmp.write(content)
        for attempt in range(3):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                # Windows can briefly hold the destination open during an API read.
                if os.name != "nt" or attempt == 2:
                    raise
                time.sleep(0.025)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def convert(state, capture, out):
    # An adapter owns its output directory. Producers may provide already verified v1
    # opportunity and outcome files in the capture root, separate from the output.
    scans = [entry for entry in incoming(state, capture) if entry is not None]
    source = {"scans": scans}
    if capture is not None:
        for kind in ("opportunities", "outcomes"):
            source[kind] = ledger.read_rows(capture, kind)[0]
    for kind in ledger.FILES:
        previous = ledger.read_rows(out, kind)[0]
        incoming_rows = source.get(kind, [])
        unique = {row["id"]: row for row in [*previous, *incoming_rows]}
        if unique:
            ordered = sorted(unique.values(), key=lambda row: (row["at_ms"], row["id"]))
            write_snapshot(out / f"{kind}.jsonl", ordered[-ledger.MAX_ROWS:])


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--paper-state", type=Path, default=Path("state/paper"))
    cli.add_argument("--capture-dir", type=Path, help="Optional GPT gpt-shadow directory")
    cli.add_argument("--out", type=Path, default=ledger.LEDGER)
    cli.add_argument("--interval", type=int, default=0, help="Seconds between imports. Default runs once.")
    args = cli.parse_args()
    if args.interval < 0 or args.capture_dir and args.capture_dir.resolve() == args.out.resolve():
        cli.error("interval must be nonnegative and capture and output directories must differ")
    while True:
        convert(args.paper_state, args.capture_dir, args.out)
        if not args.interval:
            return
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
