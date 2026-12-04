"""R2 rate-arbitrage paper book over the recorded R1 USD rate map history (Track C, Pure Lane A, paper only).

Why: section 10 R2 says "borrow cheap, lend dear" when `(best carry or lend) - (cheapest borrow) > costs +
RATE_EDGE_MIN`, registered as a trial and run on paper first. `usd_rate_map.evaluate_rate_arbitrage` decides one
snapshot at a time; nothing ran that decision through time. This book does, on the snapshots the hourly R1
recorder already appends (`data/recorders/usd_rate_map.jsonl`), with the stresses and the random-entry control
that `docs/pending/rate_desk_r1_r3.md` section 3 fixes. It places no order, holds no key and reads no clock.

Registration: R2 is pre-registered in `docs/pending/rate_desk_r1_r3.md` but NOT yet merged into
`docs/HL_EDGE.md`. Until the code owner merges it, every report says `registration_status =
"PENDING_NOT_IN_HL_EDGE"` and `verdict = "UNREGISTERED_NO_VERDICT"`: the book may be built and tested on fixtures,
and its numbers on real history are telemetry, never a pass/fail claim.

Math spec (exact Decimal, rates in %/yr, simple ACT/365, times in epoch ms on the recorder's `as_of_ms` clock):
  * Snapshots S_0..S_n, sorted by `as_of_ms`, each verified (`verify_usd_rate_map_snapshot`).
  * Decision at S_i: `evaluate_rate_arbitrage(S_i)`. Target pair P_i = (cheapest borrow id, best carry id) when the
    action is EXECUTE_RATE_ARB, else FLAT. Under cost stress k the decision is re-run with
    `extra_carry_exec_cost_pct = (k - 1) * (borrow cost drag + carry cost drag)` of that pair, so the gate sees
    the same k-times costs the accrual pays.
  * Execution lag L snapshots: the position held over [t_i, t_{i+1}] is P_{i-L} (FLAT for i < L).
  * Accrual over [t_i, t_{i+1}] while holding (b, c): rates are those PUBLISHED IN S_i (known at the interval's
    start, never S_{i+1}):  net_i = (eff_lend_c - (k-1) * drag_c) - (eff_borrow_b + (k-1) * drag_b);
    pnl_i = notional * net_i / 100 * (t_{i+1} - t_i) / (365 * 86_400_000).
    If either leg is missing from S_i, or the gap t_{i+1} - t_i exceeds `max_gap_ms`, the interval accrues ZERO
    and the position is closed (an unobserved interval is never credited).
  * One-off switching cost: every entry and every exit (including a leg change) costs
    `k * switch_cost_bps / 10_000 * notional`, charged at the switch.
  * Metrics: total pnl, annualised return on notional over the observed span, max drawdown of the cumulative pnl
    curve as a fraction of notional, entries, intervals held.
  * Random-entry control (seeded, deterministic): the base run's holding blocks (same count, same lengths, so the
    same entries and switch costs) are re-placed in random order with random flat gaps; held intervals take that
    snapshot's own (cheapest borrow, best carry) pair, so exposure time is identical and only the timing gate
    differs. Reported: the control pnl distribution's 5/50/95th percentiles
    and the base run's percentile rank in it.
  Stresses reported (pending section 3): base (k=1, L=0), double cost (k=2), one-snapshot lag (L=1, one hour at
  the recorder's cadence), and both.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext
from pathlib import Path
from typing import Any

from apex import live_recorders_suite as lrs
from apex.rates import usd_rate_map as urm

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.rates.r2_paper_book.v1"
REGISTRATION_STATUS: str = "PENDING_NOT_IN_HL_EDGE"
PENDING_REGISTRATION_DOC: str = "docs/pending/rate_desk_r1_r3.md"

_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)
_ZERO = Decimal(0)
_ONE = Decimal(1)
_HUNDRED = Decimal(100)
_BP = Decimal(10_000)
_YEAR_MS = Decimal(365 * 86_400_000)
_Q2 = Decimal("0.01")
_Q6 = Decimal("0.000001")


class R2PaperBookError(ValueError):
    """Fail-closed input error."""


@dataclass(frozen=True)
class R2PaperConfig:
    notional_usd: Decimal = Decimal("100000")
    switch_cost_bps: Decimal = Decimal("5")
    max_gap_ms: int = 2 * 3_600_000
    rate_edge_min_pct: Decimal = urm.RATE_EDGE_MIN_PCT
    control_draws: int = 200
    control_seed: int = 20261204

    def __post_init__(self) -> None:
        for name in ("notional_usd", "switch_cost_bps", "rate_edge_min_pct"):
            v = getattr(self, name)
            if isinstance(v, (bool, float)) or not isinstance(v, Decimal) or not v.is_finite() or v < 0:
                raise R2PaperBookError(f"{name} must be a finite non-negative Decimal")
        if self.notional_usd <= 0 or self.max_gap_ms <= 0 or not 0 <= self.control_draws <= 10_000:
            raise R2PaperBookError("notional/max_gap/control_draws out of range")


# --------------------------------------------------------------------------- loading (I/O shell)
def snapshots_from_manifests(records: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Keep OK manifests whose seal and payload both verify; count what was dropped and why."""
    kept: dict[int, dict[str, Any]] = {}
    dropped = {"bad_manifest_seal": 0, "not_ok": 0, "bad_snapshot": 0, "duplicate_as_of": 0}
    for rec in records:
        if not lrs.verify_record_manifest(rec):
            dropped["bad_manifest_seal"] += 1
            continue
        if rec.get("status") != "OK":
            dropped["not_ok"] += 1
            continue
        snap = rec.get("payload")
        if not isinstance(snap, Mapping) or not urm.verify_usd_rate_map_snapshot(snap):
            dropped["bad_snapshot"] += 1
            continue
        as_of = int(snap["as_of_ms"])
        if as_of in kept:
            dropped["duplicate_as_of"] += 1
            continue
        kept[as_of] = dict(snap)
    return [kept[k] for k in sorted(kept)], dropped


def load_history(path: Path) -> tuple[list[dict[str, Any]], dict[str, int]]:
    records = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                doc = json.loads(line)
            except ValueError:
                continue
            if isinstance(doc, dict):
                records.append(doc)
    return snapshots_from_manifests(records)


# --------------------------------------------------------------------------- pure book
def _rows_by_id(ladder: Any) -> dict[str, Mapping[str, Any]]:
    return {str(r["quote_id"]): r for r in ladder or [] if isinstance(r, Mapping) and "quote_id" in r}


def _pair_drags(snap: Mapping[str, Any], pair: tuple[str, str]) -> tuple[Decimal, Decimal] | None:
    b = _rows_by_id(snap.get("borrow_ladder")).get(pair[0])
    c = _rows_by_id(snap.get("lend_carry_ladder")).get(pair[1])
    if b is None or c is None:
        return None
    return Decimal(str(b["cost_drag_apr_pct"])), Decimal(str(c["cost_drag_apr_pct"]))


def decide(snap: Mapping[str, Any], cfg: R2PaperConfig, cost_mult: int) -> tuple[str, tuple[str, str] | None]:
    """(action, pair) at one snapshot, with the gate seeing `cost_mult` times the pair's cost drags."""
    d = urm.evaluate_rate_arbitrage(rate_map=snap, rate_edge_min_pct=cfg.rate_edge_min_pct)
    if d.borrow_quote_id is None or d.carry_quote_id is None:
        return d.action, None
    pair = (d.borrow_quote_id, d.carry_quote_id)
    if cost_mult > 1:
        drags = _pair_drags(snap, pair)
        if drags is None:
            return "NO_QUOTES", None
        with localcontext(_CTX):
            extra = Decimal(cost_mult - 1) * (drags[0] + drags[1])
        d = urm.evaluate_rate_arbitrage(rate_map=snap, rate_edge_min_pct=cfg.rate_edge_min_pct,
                                        extra_carry_exec_cost_pct=extra)
    return d.action, (pair if d.action == "EXECUTE_RATE_ARB" else None)


def _interval_net_apr(snap: Mapping[str, Any], pair: tuple[str, str], cost_mult: int) -> Decimal | None:
    b = _rows_by_id(snap.get("borrow_ladder")).get(pair[0])
    c = _rows_by_id(snap.get("lend_carry_ladder")).get(pair[1])
    if b is None or c is None:
        return None
    k1 = Decimal(cost_mult - 1)
    with localcontext(_CTX):
        lend = Decimal(str(c["effective_lend_carry_apr_pct"])) - k1 * Decimal(str(c["cost_drag_apr_pct"]))
        borrow = Decimal(str(b["effective_borrow_apr_pct"])) + k1 * Decimal(str(b["cost_drag_apr_pct"]))
        return lend - borrow


def _run_path(snaps: Sequence[Mapping[str, Any]], held: Sequence[tuple[str, str] | None], cfg: R2PaperConfig,
              cost_mult: int) -> dict[str, Any]:
    """Accrue a given per-interval holding path. held[i] is the pair held over [t_i, t_{i+1}]."""
    pnl = _ZERO
    peak = _ZERO
    max_dd = _ZERO
    entries = 0
    intervals_held = 0
    forced_exits = {"leg_missing": 0, "gap": 0}
    current: tuple[str, str] | None = None
    switch_cost = cfg.notional_usd * Decimal(cost_mult) * cfg.switch_cost_bps / _BP
    curve: list[str] = []
    with localcontext(_CTX):
        for i in range(len(snaps) - 1):
            want = held[i]
            dt = int(snaps[i + 1]["as_of_ms"]) - int(snaps[i]["as_of_ms"])
            if want is not None and dt > cfg.max_gap_ms:
                forced_exits["gap"] += 1
                want = None
            net = _interval_net_apr(snaps[i], want, cost_mult) if want is not None else None
            if want is not None and net is None:
                forced_exits["leg_missing"] += 1
                want = None
            if want != current:
                if current is not None:
                    pnl -= switch_cost
                if want is not None:
                    pnl -= switch_cost
                    entries += 1
                current = want
            if current is not None and net is not None:
                pnl += cfg.notional_usd * net / _HUNDRED * Decimal(dt) / _YEAR_MS
                intervals_held += 1
            peak = max(peak, pnl)
            max_dd = max(max_dd, peak - pnl)
            curve.append(str(pnl.quantize(_Q2)))
        if current is not None:
            pnl -= switch_cost  # close at the end of the record: an open book is marked as if exited
        span_ms = int(snaps[-1]["as_of_ms"]) - int(snaps[0]["as_of_ms"]) if len(snaps) > 1 else 0
        ann = (pnl / cfg.notional_usd * _YEAR_MS / Decimal(span_ms) * _HUNDRED) if span_ms > 0 else _ZERO
    return {
        "total_pnl_usd": str(pnl.quantize(_Q2)),
        "annualized_return_pct": str(ann.quantize(_Q6)),
        "max_drawdown_frac": str((max_dd / cfg.notional_usd).quantize(_Q6)),
        "entries": entries,
        "intervals_held": intervals_held,
        "intervals_total": max(0, len(snaps) - 1),
        "forced_exits": forced_exits,
        "pnl_curve_tail": curve[-48:],
    }


def run_variant(snaps: Sequence[Mapping[str, Any]], cfg: R2PaperConfig, *, cost_mult: int = 1,
                lag: int = 0) -> tuple[dict[str, Any], list[tuple[str, str] | None]]:
    decisions = [decide(s, cfg, cost_mult) for s in snaps]
    held: list[tuple[str, str] | None] = [decisions[i - lag][1] if i - lag >= 0 else None for i in range(len(snaps))]
    out = _run_path(snaps, held, cfg, cost_mult)
    out["cost_mult"] = cost_mult
    out["lag_snapshots"] = lag
    out["decisions"] = {a: sum(1 for d in decisions if d[0] == a) for a in sorted({d[0] for d in decisions})}
    return out, held


def random_entry_control(snaps: Sequence[Mapping[str, Any]], held: Sequence[tuple[str, str] | None],
                         cfg: R2PaperConfig) -> dict[str, Any]:
    """Re-place the base run's holding blocks at random: same block lengths and count (so the same number of
    entries and switch costs), random order and random flat gaps. Held intervals take that snapshot's own
    top-of-ladder pair (what the base gate would pick), so only the timing gate differs."""
    n = max(0, len(snaps) - 1)
    runs: list[int] = []
    i = 0
    while i < n:
        if held[i] is not None:
            j = i
            while j < n and held[j] is not None:
                j += 1
            runs.append(j - i)
            i = j
        else:
            i += 1
    top: list[tuple[str, str] | None] = []
    for s in snaps[:n]:
        b, c = s.get("borrow_ladder") or [], s.get("lend_carry_ladder") or []
        top.append((str(b[0]["quote_id"]), str(c[0]["quote_id"])) if b and c else None)
    rng = random.Random(cfg.control_seed)
    pnls: list[Decimal] = []
    k = len(runs)
    spare = n - sum(runs) - max(0, k - 1)  # flat intervals free to distribute after one separator between blocks
    for _ in range(cfg.control_draws if k and spare >= 0 else 0):
        order = runs[:]
        rng.shuffle(order)
        cuts = sorted(rng.sample(range(spare + k), k))   # stars and bars: k+1 non-negative gaps summing to `spare`
        gaps = [cuts[0]] + [cuts[m] - cuts[m - 1] - 1 for m in range(1, k)] + [spare + k - 1 - cuts[-1]]
        mask = [False] * n
        pos = gaps[0]
        for m, length in enumerate(order):
            for t in range(pos, pos + length):
                mask[t] = True
            pos += length + (1 + gaps[m + 1] if m + 1 < k else 0)
        path = [top[t] if mask[t] else None for t in range(n)] + [None]
        pnls.append(Decimal(_run_path(snaps, path, cfg, 1)["total_pnl_usd"]))
    pnls.sort()

    def pct(p: int) -> str:
        if not pnls:
            return "0.00"
        idx = min(len(pnls) - 1, int(Decimal(p) / _HUNDRED * Decimal(len(pnls) - 1)))
        return str(pnls[idx].quantize(_Q2))

    return {"draws": len(pnls), "held_intervals": sum(runs), "blocks": k, "p05": pct(5), "p50": pct(50), "p95": pct(95), "_sorted": pnls}


def run_book(snaps: Sequence[Mapping[str, Any]], cfg: R2PaperConfig | None = None, *,
             dropped_records: Mapping[str, int] | None = None) -> dict[str, Any]:
    """All registered stresses + the random-entry control, sealed. Fails closed on an unverified snapshot."""
    cfg = cfg or R2PaperConfig()
    for s in snaps:
        if not urm.verify_usd_rate_map_snapshot(s):
            raise R2PaperBookError("unverified usd_rate_map snapshot in input")
    ordered = sorted(snaps, key=lambda s: int(s["as_of_ms"]))
    if len(ordered) < 2:
        variants: dict[str, Any] = {}
        control: dict[str, Any] = {"draws": 0}
        rank = None
    else:
        base, base_held = run_variant(ordered, cfg)
        cost2, _ = run_variant(ordered, cfg, cost_mult=2)
        lag1, _ = run_variant(ordered, cfg, lag=1)
        both, _ = run_variant(ordered, cfg, cost_mult=2, lag=1)
        variants = {"base": base, "double_cost": cost2, "lag_1_snapshot": lag1, "double_cost_and_lag": both}
        control = random_entry_control(ordered, base_held, cfg)
        sorted_pnls = control.pop("_sorted")
        base_pnl = Decimal(base["total_pnl_usd"])
        rank = (str((Decimal(sum(1 for p in sorted_pnls if p < base_pnl)) / Decimal(len(sorted_pnls))).quantize(Decimal("0.0001")))
                if sorted_pnls else None)
    report: dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "registration_status": REGISTRATION_STATUS,
        "registration_doc": PENDING_REGISTRATION_DOC,
        "verdict": "UNREGISTERED_NO_VERDICT",
        "snapshots": len(ordered),
        "first_as_of_ms": int(ordered[0]["as_of_ms"]) if ordered else None,
        "last_as_of_ms": int(ordered[-1]["as_of_ms"]) if ordered else None,
        "config": {"notional_usd": str(cfg.notional_usd), "switch_cost_bps": str(cfg.switch_cost_bps),
                   "max_gap_ms": cfg.max_gap_ms, "rate_edge_min_pct": str(cfg.rate_edge_min_pct),
                   "control_draws": cfg.control_draws, "control_seed": cfg.control_seed},
        "variants": variants,
        "random_entry_control": control,
        "base_pnl_percentile_vs_control": rank,
        "dropped_records": dict(dropped_records or {}),
    }
    report["report_sha256"] = hashlib.sha256(lrs.canonical_json_str(report).encode("utf-8")).hexdigest()
    return report


def verify_report(report: Any) -> bool:
    if not isinstance(report, Mapping) or report.get("schema") != SCHEMA or report.get("live_order_capable") is not False:
        return False
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    try:
        return report.get("report_sha256") == hashlib.sha256(lrs.canonical_json_str(body).encode("utf-8")).hexdigest()
    except Exception:  # noqa: BLE001
        return False


# --------------------------------------------------------------------------- fixture & CLI
FIXTURE_START_MS = 1_796_342_400_000  # 2026-12-04T00:00:00Z


def _fixture_box(now: int) -> urm.BoxSpreadQuote:
    """The rate map's own offline-sample Deribit linear USDC box, re-stamped at `now` (the stress gate needs a box)."""
    def leg(strike: str, kind: str, bid: str, ask: str) -> urm.OptionLegQuote:
        return urm.OptionLegQuote(strike=Decimal(strike), option_type=kind, bid=Decimal(bid), ask=Decimal(ask), ts_ms=now - 4_000)

    return urm.BoxSpreadQuote(
        quote_id="deribit_btc_usdc_box_3m", venue="deribit", underlying="BTC_USDC", tenor_label="3m", dte_days=Decimal("90"),
        k1=Decimal("85000"), k2=Decimal("95000"),
        call_k1=leg("85000", "CALL", "9820", "9850"), put_k1=leg("85000", "PUT", "3110", "3140"),
        call_k2=leg("95000", "CALL", "4110", "4140"), put_k2=leg("95000", "PUT", "7255", "7285"),
        exercise_style="EUROPEAN", settlement_type="CASH", settlement_currency="USDC", is_linear=True, is_offshore=True,
        contract_multiplier=Decimal("1"), underlying_index_price=Decimal("91500"), available_notional_usd=Decimal("500000"),
        ts_ms=now - 4_000,
    )


def build_fixture_snapshots(hours: int = 48, start_ms: int = FIXTURE_START_MS) -> list[dict[str, Any]]:
    """Deterministic hourly rate maps: a cheap borrow leg and a carry leg whose spread drifts through the edge gate."""
    out = []
    for h in range(hours):
        now = start_ms + h * 3_600_000
        carry = Decimal("8") + Decimal(h % 24) / Decimal(2)          # 8.0 .. 19.5 %/yr
        quotes = [
            urm.RateQuote(quote_id="aave_usdc", category="DEFI_LENDING", venue="aave_v3", instrument="USDC",
                          lend_apr_pct=Decimal("4.0"), borrow_apr_pct=Decimal("5.5"), exec_cost_apr_pct=Decimal("0.2"),
                          available_liquidity_usd=Decimal("1000000"), ts_ms=now - 1000),
            urm.RateQuote(quote_id="tbill_3m", category="TRADFI_BENCHMARK", venue="us_treasury", instrument="TBILL_3M",
                          tenor_label="3m", lend_apr_pct=Decimal("5.6"), is_tbill_benchmark=True, ts_ms=now - 1000),
            urm.RateQuote(quote_id="hl_btc_funding", category="PERP_CARRY", venue="hyperliquid", instrument="BTC-PERP",
                          tenor_label="1h", funding_rate_per_period=carry / Decimal(100) / Decimal(8760),
                          funding_interval_h=1, exec_cost_apr_pct=Decimal("0.6"), ts_ms=now - 1000),
        ]
        out.append(urm.build_usd_rate_map(now_ms=now, box_quotes=[_fixture_box(now)], rate_quotes=quotes))
    return out


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="R2 rate-arb paper book over recorded R1 history (paper only)")
    ap.add_argument("--fixture", action="store_true", help="run on deterministic fixture snapshots")
    ap.add_argument("--history", type=Path, default=Path("data/recorders/usd_rate_map.jsonl"))
    ap.add_argument("--out", type=Path, default=None, help="atomic JSON output (e.g. state/paper/r2_paper_book.json)")
    args = ap.parse_args(argv)
    if args.fixture:
        snaps, dropped = build_fixture_snapshots(), {}
    else:
        snaps, dropped = load_history(args.history)
    report_out = run_book(snaps, dropped_records=dropped)
    if args.out is not None:
        lrs.write_json_atomic(args.out, report_out)
    print(json.dumps({k: report_out[k] for k in ("registration_status", "verdict", "snapshots", "base_pnl_percentile_vs_control",
                                                 "dropped_records")}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
