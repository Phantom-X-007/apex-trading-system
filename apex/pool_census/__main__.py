"""CLI: python -m apex.pool_census {fetch,run,table} (see the package docstring)."""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from . import census, run as R


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m apex.pool_census")
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch", help="download a fresh 30-day snapshot of public data")
    f.add_argument("--out", type=Path, required=True)
    f.add_argument("--end-ms", type=int, default=None, help="pin the window end (default: now)")
    for name in ("run", "table"):
        p = sub.add_parser(name)
        p.add_argument("--data", type=Path, default=Path("docs/research/extraction/data_2026-12-09"))
        p.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "fetch":
        from . import fetch
        print(json.dumps(fetch.snapshot(a.out, a.end_ms or int(time.time() * 1000)), indent=1))
        return 0
    measured = R.run(a.data)
    if a.cmd == "run":
        json.dump(measured, sys.stdout, indent=1, default=float)
        print()
        return 0
    rows = census.rows(measured)
    print(json.dumps(census.as_json(rows), indent=1) if a.json else census.markdown(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
