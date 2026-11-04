"""The fund at a glance: python scripts/fund_status.py. Reads state only; makes no network calls and spends nothing."""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

from apex.desk.trace import DecisionTrace  # noqa: E402
from apex.fund.committee import Committee, build  # noqa: E402
from apex.fund.fund import drift_from_book  # noqa: E402

STATE = ROOT / "state" / "fund"


def main() -> int:
    print("real money   no mainnet venue exists in this codebase")
    print(f"venue        {os.environ.get('APEX_DESK_VENUE', 'paper')}")
    print(f"committee    {os.environ.get('APEX_COMMITTEE_PROVIDER') or 'off (APEX_COMMITTEE_PROVIDER not set; nothing is spent)'}")
    tr = DecisionTrace(STATE / "decisions.jsonl")
    rows = [r for r in tr.rows() if r.get("event") == "cycle"] if (STATE / "decisions.jsonl").exists() else []
    if not rows:
        print("cycles       none yet: run scripts/fund_tick.py or scripts/install_fund_task.ps1")
    else:
        ok, why = tr.verify()
        r = rows[-1]
        print(f"cycles       {len(rows)}, trace {'ok' if ok else 'BROKEN: ' + why}; last {r['ts']}, bar {r['cycle_id']}, data age {r['data_age_h']} h")
        print(f"equity       {r['equity_after']:,.2f}, positions {r['positions_after']}, funding paid this cycle {r['funding_paid']:,.2f}")
        print(f"risk         {'APPROVED' if r['risk']['approved'] else 'HELD'}: {r['risk']['reason']}")
        print(f"pods         {r['pods']['budgets']}, leverage {r['pods']['leverage']}")
        for n in r["pods"]["notes"] + r["book"]["notes"]:
            print(f"  note       {n}")
        print(f"book         gross {r['book']['gross']}, before netting {r['book']['gross_before_netting']}")
        print(f"execution    {len(r['execution']['orders'])} orders, {r['execution']['failed']} failed, {len(r['execution']['skipped'])} skipped")
        d = drift_from_book(r["book"]["targets"])
        if d is not None:
            print(f"vs book      total weight gap to the paper book's holdings {d:.3f}")
    s = STATE / "macro_shadow" / "summary.json"
    if s.exists():
        m = json.loads(s.read_text(encoding="utf-8"))
        print(f"macro shadow since {m['start']}: {m['weeks']} weeks, return {m['total_return']:+.2%}, t {m['t']}, {m['verdict']}; gross {m['gross']}, signal {m['last_signal_day']}")
    else:
        print("macro shadow no run yet: python -m apex.fund.macro_shadow")
    c = Committee(None, STATE / "committee")
    n = len(c.calls())
    print(f"calls        {n} logged by the committee; a verdict needs 300 directional calls over 60 batches, per role and model")
    if n:
        from apex.desk.analyst import load_cached_panel
        P, _, _ = load_cached_panel()
        for row in c.scorecard(P):
            print(f"  {row['role']:30s} {row['model']:18s} calls {row['calls']:5d} net {row['mean_net_bp']:+7.1f} bp t {row['t_batches']:+.2f} control {row['control_bp']:+7.1f} {row['verdict']}")
    memos = sorted((STATE / "committee" / "memos").glob("*.md")) if (STATE / "committee" / "memos").exists() else []
    if memos:
        print(f"latest memo  {memos[-1]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
