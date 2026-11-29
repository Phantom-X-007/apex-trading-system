"""Run the Wave 26-B public paper-shadow recorders once.

    python scripts/run_zero_blocker_shadows.py --once
    python scripts/run_zero_blocker_shadows.py --dry-run --audit-dates

Inputs are the existing public wallet/vault records and the stack_core paper
mark. Outputs are isolated under state/zero_blocker_shadows to avoid colliding
with fund_tick. Place curated token migration inputs in that directory as
token_migration_announcements.json. Schedule --once on the desired cadence.
"""
from __future__ import annotations

import argparse
import errno
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd

from apex import copy_book, live_recorders_suite, wallet_book, whale_exit
from apex.compact import _try_lock, _unlock
from apex.data.funding import _get
from apex.liq_desk.cascade_and_radar import (
    MarketMomentumSnapshot, PublicLeveragedPosition, _canonicalize, evaluate_liq_desk_snapshot,
)
from apex.venue_measurement_recorders import (
    HL_INFO, MIGRATION_INPUT, HlStablePegRecorder, KimchiPremiumRecorder, MeasurementError,
    TokenMigrationCatalog, book_edges, positive_decimal, write_atomic,
)

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
DEPOSIT_MILESTONE = date(2026, 12, 9)
ANOMALY_DAY = "2026-11-20"
ROTATION_OWNER_COMMAND = "python -m apex.fund.hl_shadow --restate-rotation-calm"
OUTPUT = Path("state/zero_blocker_shadows")
O2_COIN = "HYPE"
O2_COHORT_LIMIT = 12


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _local(root: Path, relative: Path | str) -> Path:
    path = root / relative
    if path.resolve() != path:
        raise ValueError("Recorder path traverses a symlink or junction")
    return path


@contextmanager
def _cycle_lock(out: Path):
    out.mkdir(parents=True, exist_ok=True)
    path = _local(out, "cycle.lock")
    with path.open("a+b") as lock:
        try:
            _try_lock(lock.fileno())
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            yield False
        else:
            try:
                yield True
            finally:
                _unlock(lock.fileno())


def audit_dates(root: Path, today: date) -> dict:
    """Read the frozen daily record and look for the return documented in S10."""
    remaining = (DEPOSIT_MILESTONE - today).days
    deadline = {"milestone_utc": DEPOSIT_MILESTONE.isoformat(), "days_remaining": remaining,
                "status": "upcoming" if remaining > 0 else "due" if remaining == 0 else "past_due"}
    path = _local(root, "state/fund/hl_shadow/rotation_calm_daily.parquet")
    rotation = {"date_utc": ANOMALY_DAY, "spot_token": "XMR1", "expected_return": "-0.1225",
                "status": "record_missing", "owner_restatement_command": ROTATION_OWNER_COMMAND}
    if path.is_file():
        try:
            net = pd.read_parquet(path, columns=["net"])["net"]
            dates = pd.to_datetime(net.index, utc=True).strftime("%Y-%m-%d")
            values = net[dates == ANOMALY_DAY]
            if len(values) == 1 and (value := Decimal(str(values.iloc[0]))).is_finite():
                rotation["recorded_return"] = str(value)
                rotation["status"] = ("anomaly_present" if abs(value - Decimal("-0.1225")) <= Decimal("0.00005")
                                      else "day_present_different_return")
            else:
                rotation["status"] = "day_missing" if not len(values) else "record_invalid"
        except (OSError, ValueError, ArithmeticError):
            rotation["status"] = "record_invalid"
    return {"deposit_gate_premium": deadline, "rotation_calm": rotation}


def _o2_post(body: dict) -> object:
    raw = _get(HL_INFO, json.dumps(body).encode(), timeout=8, retry=False, priority="research")
    return json.loads(raw, parse_float=Decimal)


def _recent_cohort(wallets: Path, now: datetime) -> list[str]:
    ts = pd.Timestamp(now).tz_convert(None).floor("h")
    paths = [wallet_book.snap_path(wallets, ts - pd.Timedelta(hours=age)) for age in (0, 1, 2)]
    path = next((_local(wallets, p.relative_to(wallets)) for p in paths if p.is_file()), None)
    if path is None:
        return []
    cohort = pd.read_parquet(path, columns=["wallet", "av"])
    ranked = cohort.sort_values(["av", "wallet"], ascending=[False, True])["wallet"].drop_duplicates()
    return [address for address in ranked if re.fullmatch(r"0x[0-9a-f]{40}", str(address))][:O2_COHORT_LIMIT]


def record_o2(wallets: Path, out: Path, *, post=_o2_post, clock=_now) -> dict:
    """Refresh a bounded public cohort before computing the O2 map and momentum shadow."""
    started = clock()
    cohort = _recent_cohort(wallets, started)
    if not cohort:
        return {"status": "waiting", "missing": "recent public wallet_book snapshot"}
    end = int(started.timestamp()) // 3600 * 3_600_000
    start = end - 3_600_000

    with ThreadPoolExecutor(max_workers=6) as executor:
        candles_request = executor.submit(post, {"type": "candleSnapshot", "req": {
            "coin": O2_COIN, "interval": "1h", "startTime": start, "endTime": end - 1,
        }})
        requests = [executor.submit(post, {"type": "clearinghouseState", "user": wallet}) for wallet in cohort]
        meta_request = executor.submit(post, {"type": "metaAndAssetCtxs"})
        book_request = executor.submit(post, {"type": "l2Book", "coin": O2_COIN, "nSigFigs": 3})
        states = [request.result() for request in requests]
        candle_rows = candles_request.result()
        meta, contexts = meta_request.result()
        book = book_request.result()

    observed_ms = int(clock().timestamp() * 1000)
    book_ts, _, _ = book_edges(book, O2_COIN, observed_ms)
    positions = []
    for i, state in enumerate(states):
        ts = state["time"]
        if type(ts) is not int or not 0 <= observed_ms - ts <= 30_000:
            raise MeasurementError("Stale public O2 position snapshot")
        rows = state["assetPositions"]
        if not isinstance(rows, list):
            raise MeasurementError("Invalid public O2 position snapshot")
        for row in rows:
            position = row["position"]
            if position["coin"] != O2_COIN or position["liquidationPx"] is None:
                continue
            size = str(position["szi"])
            positive_decimal(size.lstrip("-"))
            positions.append(PublicLeveragedPosition(
                position_id=str(i), wallet=str(i), coin=O2_COIN, side="SHORT" if size.startswith("-") else "LONG",
                notional_usd=positive_decimal(position["positionValue"]), entry_px=positive_decimal(position["entryPx"]),
                liq_px=positive_decimal(position["liquidationPx"]),
                leverage=positive_decimal(position["leverage"]["value"]), ts_ms=ts,
            ))

    context, = [row for asset, row in zip(meta["universe"], contexts, strict=True) if asset["name"] == O2_COIN]
    mark = positive_decimal(context["markPx"])
    candle, = [row for row in candle_rows if row["s"] == O2_COIN and row["i"] == "1h"
               and row["t"] == start and row["T"] == end - 1]
    previous = positive_decimal(candle["c"])
    depths = []
    for levels, boundary, direction in (
        (book["levels"][0], mark * Decimal("0.99"), 1),
        (book["levels"][1], mark * Decimal("1.01"), -1),
    ):
        depth = [(positive_decimal(row["px"]), positive_decimal(row["sz"])) for row in levels]
        if len(depth) == 20 and all(direction * (price - boundary) > 0 for price, _ in depth):
            raise MeasurementError("O2 book does not cover the full 1% depth band")
        depths.append(sum(price * size for price, size in depth if direction * (price - boundary) >= 0))
    market = MarketMomentumSnapshot(
        coin=O2_COIN, mark_px=mark, prev_mark_px=previous,
        oi_usd=positive_decimal(context["openInterest"]) * mark,
        volume_1h_usd=positive_decimal(candle["v"]) * previous,
        bid_depth_1pct_usd=depths[0], ask_depth_1pct_usd=depths[1], ts_ms=book_ts,
    )
    snapshot = evaluate_liq_desk_snapshot(positions, market, observed_ms)
    payload = {"cohort_wallets": len(cohort), "coverage": "bounded_wallet_book_cohort",
               "ride_chain_input": "verified liquidation prints unavailable", "snapshot": _canonicalize(snapshot)}
    write_atomic(out / "o2" / f"{book_ts}.json", json.dumps(payload, sort_keys=True, allow_nan=False).encode("utf-8"))
    return {"status": "ok", "cohort_wallets": len(cohort), "positions": len(positions),
            "book_time_ms": book_ts, "snapshot_sha256": snapshot["snapshot_sha256"]}


def _migration(out: Path, today: date, *, dry_run: bool) -> dict:
    path = _local(out, MIGRATION_INPUT)
    if not path.is_file():
        return {"status": "waiting", "missing": str(path), "required_events": 10}
    events = json.loads(path.read_bytes())
    if not isinstance(events, list):
        raise MeasurementError("Migration input must be a JSON array of announcements")
    result = TokenMigrationCatalog(out / "venue").record(events, today, dry_run=dry_run)
    return {"status": "ok" if result["ready"] else "collecting", "events": result["event_count"],
            "required_events": result["required_events"], "catalog_sha256": result["catalog_sha256"]}


def _run_step(function) -> dict:
    try:
        return function()
    except Exception as exc:
        # Some provider exceptions include request details. Print the class only.
        return {"status": "degraded", "error": type(exc).__name__,
                **({"detail": str(exc)} if isinstance(exc, MeasurementError) else {})}


def readiness(root: Path, out: Path, now: datetime) -> dict:
    wallets, vaults = (_local(root, path) for path in (copy_book.WALLETS, copy_book.VAULTS))
    core = _local(root, whale_exit.CORE)
    wallet_hours = wallet_book.snap_hours(wallets)
    copies = bool(wallet_hours or wallet_book.snap_hours(vaults))
    whale_ready = bool(wallet_hours and (core / "last_watch.json").is_file() and (core / "paper_venue.json").is_file())
    cohort = _run_step(lambda: {"status": "ready" if _recent_cohort(wallets, now) else "waiting"})
    return {
        "copy_book": {"status": "ready" if copies else "waiting", "input": "wallet/vault snapshots"},
        "whale_exit": {"status": "ready" if whale_ready else "waiting", "input": "wallet snapshots and stack_core paper mark"},
        "o2": cohort,
        "master_recorders": {"status": "configured", "recorders": ["r1", "i2", "g2"]},
        "kimchi_arb_upbit": {"status": "configured"},
        "stable_peg": {"status": "configured"},
        "token_migration": _run_step(lambda: _migration(out, now.date(), dry_run=True)),
    }


def run_cycle(root: Path, out: Path, now: datetime) -> dict:
    wallets, vaults = (_local(root, path) for path in (copy_book.WALLETS, copy_book.VAULTS))
    core = _local(root, whale_exit.CORE)
    stamp = pd.Timestamp(now).tz_convert(None)

    def copy():
        state = out / "copy_book"
        vet = copy_book.vet(stamp, state, wallets, vaults) if copy_book.vet_due(state, stamp) else {"status": "not due"}
        return {**copy_book.run(stamp, state, wallets, vaults, out / "copy_ledger"), "vet": vet.get("status")}

    def whale():
        result = whale_exit.tick(stamp, out / "whale_exit", wallets, core)
        return {"status": "ok" if result["legs"] in {"ok", "already recorded"} else "waiting", **result}

    def master():
        result = live_recorders_suite.run_master_recorders(out_dir=out / "master", data_dir=out / "master_history")
        return {"status": "ok" if result["all_ok"] else "degraded", "succeeded": result["succeeded"],
                "degraded": result["degraded"], "suite_sha256": result["suite_sha256"]}

    def kimchi():
        row = KimchiPremiumRecorder(out / "venue").record()
        return {"status": "ok", "hour_utc": row["hour_utc"], "premium_bp": row["premium_bp"]}

    def peg():
        row = HlStablePegRecorder(out / "venue").record()
        return {"status": "ok", "mid": row["mid"], "episodes": len(row["episodes"])}

    steps = {"copy_book": copy, "whale_exit": whale, "o2": lambda: record_o2(wallets, out),
             "master_recorders": master, "kimchi_arb_upbit": kimchi, "stable_peg": peg,
             "token_migration": lambda: _migration(out, now.date(), dry_run=False)}
    return {name: _run_step(step) for name, step in steps.items()}


def main(argv=None, *, root: Path = ROOT, now: datetime | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--once", action="store_true", help="Run one recorder cycle.")
    parser.add_argument("--dry-run", action="store_true", help="Check local readiness without network or writes.")
    parser.add_argument("--audit-dates", action="store_true", help="Check milestones and the frozen rotation ledger, read-only.")
    parser.add_argument("--root", type=Path, default=root, help="Checkout containing the existing observation inputs.")
    args = parser.parse_args(argv)
    if not (args.once or args.dry_run or args.audit_dates):
        parser.error("choose --once, --dry-run or --audit-dates")
    root = args.root.resolve()
    out = _local(root, OUTPUT)
    now = _now() if now is None else now.astimezone(timezone.utc)
    result = {"paper_shadow_only": True, "live_order_capable": False, "output": str(out)}
    if args.audit_dates:
        result["dates"] = audit_dates(root, now.date())
    if args.dry_run:
        result["recorders"] = readiness(root, out, now)
    elif args.once and not args.audit_dates:
        with _cycle_lock(out) as locked:
            if not locked:
                print(json.dumps({**result, "status": "cycle_already_running"}))
                return 3
            for path in out.rglob("*"):
                _local(out, path.relative_to(out))
            result["recorders"] = run_cycle(root, out, now)
    print(json.dumps(result, sort_keys=True))
    return int(any(r["status"] == "degraded" for r in result.get("recorders", {}).values()))


if __name__ == "__main__":
    raise SystemExit(main())
