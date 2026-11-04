"""What is the agent desk doing?  python scripts/desk_status.py

Prints each role's state, the last decision, whether the trace is intact, and the Analyst's scorecard.
Shows only whether a key is set, never its value.
"""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

from apex.desk.analyst import load_cached_panel
from apex.desk.scorecard import MIN_BATCHES, MIN_CALLS, score_calls, summarize
from apex.desk.trace import DecisionTrace

D = ROOT / "state" / "desk"


def main():
    provider = os.environ.get("APEX_ANALYST_PROVIDER", "grok").lower()
    key_name = {"grok": "XAI_API_KEY", "groq": "GROQ_API_KEY"}.get(provider, "?")
    venue = os.environ.get("APEX_DESK_VENUE", "paper").lower()
    print(f"analyst      {provider}, {key_name} {'set' if os.environ.get(key_name) else 'NOT SET (idle)'}")
    print(f"venue        {venue}" + ("" if venue == "paper" else f", testnet keys {'set' if os.environ.get('HL_TESTNET_KEY') and os.environ.get('HL_TESTNET_ADDRESS') else 'NOT SET'}"))
    print(f"testnet keys {'set' if os.environ.get('HL_TESTNET_KEY') and os.environ.get('HL_TESTNET_ADDRESS') else 'not set'}")
    print("real money   no mainnet venue exists in this codebase")
    tr = DecisionTrace(D / "decisions.jsonl")
    rows = [r for r in tr.rows() if r["event"] == "cycle"]
    if not rows:
        print("cycles       none yet")
        return 0
    r = rows[-1]
    risk, ex = r["risk"], r["execution"]
    print(f"cycles       {len(rows)}, trace {tr.verify()[1]}")
    print(f"last         {r['ts']}  book bar {r['cycle_id']}  data age {r['data_age_h']} h")
    print(f"risk         {'APPROVED' if risk['approved'] else 'HELD'}: {risk['reason']}")
    for n in risk.get("notes", [])[:8]:
        print("   note     ", n)
    print(f"execution    {len(ex['orders'])} orders, {ex['failed']} failed, {len(ex['skipped'])} skipped; equity {r['equity_after']:,.2f}, positions {r['positions_after']}")
    print(f"analyst run  {json.dumps(r['analyst'])}")
    calls_path = D / "analyst_calls.jsonl"
    calls = [json.loads(x) for x in calls_path.read_text(encoding="utf-8").splitlines() if x.strip()] if calls_path.exists() else []
    P, _, _ = load_cached_panel()
    table = summarize(score_calls(calls, P)) if calls and not P.empty else []
    print(f"scorecard    {len(calls)} calls logged; a verdict needs {MIN_CALLS} directional calls over {MIN_BATCHES} batches")
    for row in table:
        print("  ", row)
    return 0


if __name__ == "__main__":
    sys.exit(main())
