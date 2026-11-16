"""Offline fill-based diagnostics; no strategy selection, network or runner writes.

python -m apex.live.testnet_profitability --out reports/testnet_profitability.json
All named runners must belong to the same account. Quantities are actual account
units from testnet_fills.jsonl, not geared runner units or shadow journals.
"""
from __future__ import annotations

import argparse
import json
import math
from datetime import datetime, timezone
from pathlib import Path


def summary(closes):
    known = [x["net"] for x in closes if x["net"] is not None]
    wins = sum(x > 1e-9 for x in known)
    losses = sum(x < -1e-9 for x in known)
    gain = sum(x for x in known if x > 0)
    loss = -sum(x for x in known if x < 0)
    complete = len(known) == len(closes)
    return dict(closing_fills=len(closes), wins=wins, losses=losses,
                breakeven=len(known)-wins-losses, unknown_fee_closes=len(closes)-len(known),
                win_rate=wins / len(known) if known and complete else None,
                known_fee_closes=len(known),
                known_fee_subset_net=sum(known) if known else None,
                known_fee_subset_win_rate=wins / len(known) if known else None,
                gross=sum(x["gross"] for x in closes),
                net_known_fees=sum(known) if closes and complete else None,
                profit_factor=gain / loss if loss and complete else None,
                average_win=gain / wins if wins else None,
                average_loss=-loss / losses if losses else None)


def analyse(records):
    rows, seen, invalid, duplicates, bad_coins = [], {}, 0, 0, set()
    for r in records:
        try:
            if r.get("kind") != "perp" or r.get("ok") is not True:
                continue
            coin = r["coin"]
            q, px = float(r["filled"]), float(r["avg_px"])
            side = r["side"]
            fee = None if r.get("fee") is None else float(r["fee"])
            t = datetime.fromisoformat(r["t"].replace("Z", "+00:00"))
            t = t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t.astimezone(timezone.utc)
            if not isinstance(coin, str) or not coin or side not in (-1, 1) or isinstance(side, bool):
                raise ValueError("invalid coin/side")
            if any(not math.isfinite(x) or x <= 0 for x in (q, px)) or (fee is not None and not math.isfinite(fee)):
                raise ValueError("invalid quantity/price/fee")
            identity = r.get("oid") or r.get("cloid")
            if identity is None:
                raise ValueError("missing order identity")
            key = (coin, str(identity).lower())
            signature = (side, q, px, fee)
            if key in seen:
                if seen[key] != signature:
                    bad_coins.add(coin)
                    invalid += 1
                else:
                    duplicates += 1
                continue
            seen[key] = signature
            rows.append(dict(t=t.isoformat(), coin=coin, qty=q*side, price=px, fee=fee,
                             reduce_only=r.get("reduce_only") is True))
        except (TypeError, ValueError, KeyError, AttributeError, OverflowError):
            invalid += 1
            if isinstance(r, dict) and isinstance(r.get("coin"), str):
                bad_coins.add(r["coin"])
    rows.sort(key=lambda x: x["t"])
    positions, closes = {}, []
    for r in rows:
        c, q, px, fee = r["coin"], r["qty"], r["price"], r["fee"]
        old, avg, entry_fee = positions.get(c, (0., 0., 0.))
        if r["reduce_only"] and (old*q >= 0 or abs(q) > abs(old)+1e-8):
            bad_coins.add(c)
        if c in bad_coins:
            continue
        if old*q < 0:
            cut = min(abs(old), abs(q))
            gross = cut*(px-avg)*(1 if old > 0 else -1)
            net = None if fee is None or entry_fee is None else gross-entry_fee*cut/abs(old)-fee*cut/abs(q)
            closes.append(dict(t=r["t"], coin=c, quantity=cut, gross=gross, net=net))
            if abs(q) < abs(old):
                positions[c] = (old+q, avg, None if entry_fee is None else entry_fee*(1-cut/abs(old)))
            elif abs(q) > abs(old):
                positions[c] = (old+q, px, None if fee is None else fee*(1-cut/abs(q)))
            else:
                positions[c] = (0., 0., 0.)
        else:
            size = abs(old)+abs(q)
            positions[c] = (old+q, (abs(old)*avg+abs(q)*px)/size,
                            None if fee is None or entry_fee is None else entry_fee+fee)
    closes = [r for r in closes if r["coin"] not in bad_coins]
    return dict(status="unreconciled estimate", accepted_fills=len(rows), invalid=invalid,
                first_fill=rows[0]["t"] if rows else None,
                last_fill=rows[-1]["t"] if rows else None,
                duplicates=duplicates, unreconciled_coins=sorted(bad_coins),
                summary=summary(closes),
                by_coin={c: summary([r for r in closes if r["coin"] == c]) for c in sorted({r["coin"] for r in closes})},
                closes=closes,
                limitations=["Assumes zero positions before the supplied fill history.",
                             "Liquidations, external trades, funding and open P&L are not reconciled.",
                             "Each partial reduction is a closing fill, not a complete round trip.",
                             "No strategy promotion or profitability conclusion from this short record."])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exec-dir", type=Path, default=Path("state/hl_core_exec"))
    parser.add_argument("--runners", nargs="+", default=["stack_max", "stack_max_1k", "stack"])
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    rows, sources, malformed = [], [], 0
    for name in args.runners:
        path = args.exec_dir / name / "testnet_fills.jsonl"
        if not path.is_file():
            parser.error(f"missing fill history: {path}")
        sources.append(str(path))
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                malformed += 1
    report = analyse(rows)
    report.update(sources=sources, malformed_lines=malformed,
                  generated_at=datetime.now(timezone.utc).isoformat())
    data = json.dumps(report, indent=2, allow_nan=False)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(data+"\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k not in ("closes", "by_coin")}, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
