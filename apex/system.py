"""One view of the whole system.  python -m apex.system"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from .registry import FUNDED, INFRA, NO_VENUE, REGISTRY, RETIRED, SHADOW, allocation

ROOT = Path(__file__).resolve().parents[1]
ORDER = [(FUNDED, "FUNDED (paper capital)"), (NO_VENUE, "PASSED, NO ALLOWED VENUE"), (SHADOW, "SHADOW (no capital, scored forward)"),
         (RETIRED, "RETIRED"), (INFRA, "INFRASTRUCTURE")]


def main() -> int:
    print("APEX system inventory. Hyperliquid desk: paper/testnet only. Legacy MT5/CCXT adapters exist separately; this view does not verify their runtime state.\n")
    print("capital      " + ", ".join(f"{k} {v:.0%}" for k, v in allocation().items()) + "\n")
    for status, title in ORDER:
        print(title)
        for p in (x for x in REGISTRY if x.status == status):
            print(f"  {p.name:28s} {p.evidence}")
        print()
    summary = ROOT / "state" / "desk" / "shadow" / "summary.json"
    print("SHADOW RECORD")
    if summary.exists():
        s = json.loads(summary.read_text(encoding="utf-8"))
        print(f"  since {s['start']}, as of {s['as_of']}")
        for name, v in s["strategies"].items():
            print(f"  {name:28s} {v['trades']:5d} trades  mean net R {v['mean_r']:+.3f}  t {v['t']:+.2f}  {v['verdict']}")
    else:
        print("  no run yet: python -m apex.desk.shadow")
    for title, script in (("PAPER BOOK", "paper_status.py"), ("FUND", "fund_status.py")):
        print(f"\n{title}")
        r = subprocess.run([sys.executable, str(ROOT / "scripts" / script)], capture_output=True, text=True, encoding="utf-8", cwd=ROOT)
        print(r.stdout.rstrip() or r.stderr.rstrip()[-400:])
    return 0


if __name__ == "__main__":
    sys.exit(main())
