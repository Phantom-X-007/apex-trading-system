"""One hourly cycle of the agent desk, for Windows Task Scheduler (runs at HH:06:30, after the paper book's HH:01:30).

Venue:    APEX_DESK_VENUE = paper (default) | hl_testnet (needs HL_TESTNET_ADDRESS, HL_TESTNET_KEY)
Analyst:  APEX_ANALYST_PROVIDER = grok (default, XAI_API_KEY) | groq (GROQ_API_KEY). No key: the Analyst stays idle.
Never touches state/crypto_book except to read it. Log: logs/desk_tick.log. State: state/desk/.
"""
import json
import os
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
LOGS = ROOT / "logs"
LOGS.mkdir(exist_ok=True)
LOG = LOGS / "desk_tick.log"
STATE = ROOT / "state" / "desk"
STATE.mkdir(parents=True, exist_ok=True)
LOCK = STATE / "tick.lock"
HEALTH = STATE / "health.json"
LOCK_STALE_S = 25 * 60


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def acquire_lock() -> bool:
    for _ in range(2):
        try:
            fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()} {now_iso()}".encode())
            os.close(fd)
            return True
        except FileExistsError:
            if time.time() - LOCK.stat().st_mtime > LOCK_STALE_S:
                LOCK.unlink(missing_ok=True)
                continue
            return False
    return False


def write_health(ok: bool, info: dict):
    h = json.loads(HEALTH.read_text(encoding="utf-8")) if HEALTH.exists() else {}
    h["last_attempt"] = now_iso()
    if ok:
        h.update(last_ok=h["last_attempt"], consecutive_errors=0, **info)
    else:
        h.update(last_error=h["last_attempt"], error=info.get("error"), consecutive_errors=int(h.get("consecutive_errors", 0)) + 1)
    tmp = HEALTH.with_suffix(".tmp")
    tmp.write_text(json.dumps(h, indent=2), encoding="utf-8")
    tmp.replace(HEALTH)


def build_desk():
    from apex.desk.analyst import Analyst
    from apex.desk.desk import Desk
    from apex.desk.execution import HyperliquidTestnetVenue, PaperVenue
    from apex.desk.llm import make_client
    from apex.live.crypto_book import HyperliquidFeed
    market_mids = HyperliquidFeed().mids                 # public, read-only prices
    choice = os.environ.get("APEX_DESK_VENUE", "paper").lower()
    if choice == "paper":
        venue = PaperVenue(STATE, market_mids)
    elif choice == "hl_testnet":
        venue = HyperliquidTestnetVenue()
    else:
        raise ValueError(f"unknown APEX_DESK_VENUE {choice!r}; use paper or hl_testnet")
    return Desk(venue, analyst=Analyst(make_client(), STATE), market_mids=market_mids)


if __name__ == "__main__":
    if LOG.exists() and LOG.stat().st_size > 5_000_000:
        LOG.replace(LOG.with_suffix(".log.1"))
    log = open(LOG, "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = log
    print(f"--- {now_iso()} desk tick")
    if not acquire_lock():
        print("another cycle is running; skipped")
        sys.exit(0)
    try:
        rec = build_desk().cycle()
        print(json.dumps({"venue": rec["venue"], "approved": rec["risk"]["approved"], "reason": rec["risk"]["reason"], "orders": len(rec["execution"]["orders"]),
                          "failed": rec["execution"]["failed"], "analyst": rec["analyst"].get("status"), "equity": rec["equity_after"]}))
        write_health(True, {"venue": rec["venue"], "reason": rec["risk"]["reason"], "analyst": rec["analyst"].get("status"), "failed_orders": rec["execution"]["failed"]})
        try:                                             # the shadow book must never be able to stop the desk
            from apex.desk import shadow
            if shadow.due():
                s = shadow.run()
                print("shadow", s["last_bar"], {k: v["trades"] for k, v in s["strategies"].items()})
        except Exception:
            traceback.print_exc()
    except Exception as e:
        traceback.print_exc()
        try:
            write_health(False, {"error": repr(e)[:400]})
        except Exception:
            traceback.print_exc()
        sys.exit(1)
    finally:
        LOCK.unlink(missing_ok=True)
