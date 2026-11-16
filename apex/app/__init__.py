"""APEX Control Center: one local app to see and steer the whole system.

    python -m apex.app            serve on http://127.0.0.1:8765 (local only, token-protected)
    python -m apex.app --open     and open it in the browser

Reads the same files the runners and scorers write. Every control writes one of the operator files the system already
reads (HALT, FLATTEN, gear.txt, FORCE, RESTART, a command-inbox JSON) and is logged to state/app/audit.jsonl.
Testnet and paper only, like the rest of the system: there is no mainnet path here either.
"""
