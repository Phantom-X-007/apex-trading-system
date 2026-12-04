"""CLI for the offline hot-path latency benchmark (apex/latency_bench.py, Wave 61 track A4).

    python scripts/latency_bench.py                 # fast mode, every path, text table + top bottlenecks
    python scripts/latency_bench.py --full          # n=600 per stage (about a minute)
    python scripts/latency_bench.py --paths hl_l1_order,binance --json out.json --markdown out.md
    python scripts/latency_bench.py --list

Offline only: every venue is a fake at the network edge (or a TLS server on 127.0.0.1). Nothing is sent, armed or wired.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex import latency_bench as LB  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--full", action="store_true", help="large samples (n=600 per stage) instead of the fast mode")
    ap.add_argument("--paths", default="", help="comma-separated path names (default: all; see --list)")
    ap.add_argument("--no-profile", action="store_true", help="skip the cProfile hot-spot pass")
    ap.add_argument("--json", dest="json_out", default="", help="write the full report as JSON here")
    ap.add_argument("--markdown", dest="md_out", default="", help="write the stage table + bottlenecks as Markdown here")
    ap.add_argument("--list", action="store_true", help="list the path names and exit")
    args = ap.parse_args(argv)
    if args.list:
        print("\n".join(LB.PATH_NAMES))
        return 0
    paths = [p.strip() for p in args.paths.split(",") if p.strip()] or None
    report = LB.run(paths, fast=not args.full, profile=not args.no_profile)
    print(LB.format_table(report))
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(report, indent=1, sort_keys=True), encoding="utf-8", newline="\n")
    if args.md_out:
        Path(args.md_out).write_text(LB.format_markdown(report) + "\n", encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
