"""Hourly runner for the carry forward book (paper-shadow only; see apex/fund/carry_forward_book.py for the math spec).

    python scripts/run_carry_book.py --if-due     # the scheduled form: skips when this PC hour already ran cleanly
    python scripts/run_carry_book.py              # one pass now; a second pass inside the same exchange hour changes nothing
    python scripts/run_carry_book.py --verify     # check the daily hash chain (no network)
    python scripts/run_carry_book.py --summary    # print state/paper/carry_book/summary.json (no network)

Exit codes: 0 ticked, not due or already done; 2 held fail-closed (bad or missing data: nothing was written for the held sleeve);
1 anything else. It installs nothing and registers no task: scheduling is wired separately.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex.fund import carry_forward_book as cb  # noqa: E402


def _print_report(rep: dict) -> None:
    print(f"[carry book | {rep.get('t_utc')}] status={rep.get('status')} fresh={rep.get('fresh')} ledger={rep.get('ledger_line')}")
    for name, s in (rep.get("sleeves") or {}).items():
        if s.get("status") == "HELD_FAIL_CLOSED":
            print(f"  {name}: HELD (fail closed): {s.get('why')}")
        else:
            print(f"  {name}: {s.get('status')} nav={s.get('nav_usdc')} liq_nav={s.get('liq_nav_usdc')} positions={s.get('positions')}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="APEX carry forward book (paper-shadow)")
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--if-due", action="store_true", help="skip when this PC hour already ran cleanly")
    ap.add_argument("--verify", action="store_true", help="check the daily hash chain and exit")
    ap.add_argument("--summary", action="store_true", help="print the last summary and exit")
    ap.add_argument("--json", action="store_true", help="print the full report as JSON")
    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    folder = root / cb.DEFAULT_SUBDIR
    if args.verify:
        led, st_p = folder / "ledger.jsonl", folder / "book_state.json"
        head = cb.load_state(st_p.read_bytes())["ledger_head"]["hash"] if st_p.exists() else None
        res = cb.verify_ledger(led.read_bytes() if led.exists() else b"", expect_head=head)
        print(json.dumps(res, indent=1))
        return 0 if res["ok"] else 2
    if args.summary:
        p = folder / "summary.json"
        print(p.read_text(encoding="utf-8") if p.exists() else "no summary yet")
        return 0
    from apex import singleton
    _tick_lock = singleton.hold("carry_book", root=root)
    if _tick_lock is None:
        print("[carry book] another tick holds state/locks/carry_book.lock; skipping")
        return 0
    try:
        rep = cb.run_tick(root, if_due=args.if_due)
    finally:
        _tick_lock.release()
    if args.json:
        print(json.dumps(cb._plain(rep), indent=1, sort_keys=True))
    elif rep.get("status") == "NOT_DUE":
        print(f"[carry book] not due (PC hour {rep.get('pc_hour')} already ran)")
    else:
        _print_report(rep)
    if rep.get("status") in ("OK", "NOT_DUE"):
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
