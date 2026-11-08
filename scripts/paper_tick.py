"""One hourly cycle of the crypto paper book, for Windows Task Scheduler (run with pythonw.exe).

Task Scheduler runs this at HH:01:30 each hour; a missed hour (PC asleep/off) is caught up on the next
run: positions are re-marked to current mids and all funding since the last run is charged.
Output goes to logs/paper_tick.log (pythonw has no console), rotated at 5 MB.

Safety:
  - a lock file stops two cycles running at once (a lock older than 35 min is treated as dead and taken over)
  - state/crypto_book/health.json records the last success, the last error and consecutive failures;
    `python scripts/paper_status.py` reads it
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
LOG = LOGS / "paper_tick.log"
STATE = ROOT / "state" / "crypto_book"
STATE.mkdir(parents=True, exist_ok=True)
LOCK = STATE / "tick.lock"
HEALTH = STATE / "health.json"
LOCK_STALE_S = 35 * 60      # past the task's 30-minute limit, so a cycle still running is never taken over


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
                LOCK.unlink(missing_ok=True)            # previous run died: take over
                continue
            return False
    return False


def write_health(ok: bool, info: dict):
    h = json.loads(HEALTH.read_text(encoding="utf-8")) if HEALTH.exists() else {}
    h["last_attempt"] = now_iso()
    if ok:
        h.update(last_ok=h["last_attempt"], consecutive_errors=0, **info)
    else:
        h.update(last_error=h["last_attempt"], error=info.get("error"),
                 consecutive_errors=int(h.get("consecutive_errors", 0)) + 1)
    tmp = HEALTH.with_suffix(".tmp")
    tmp.write_text(json.dumps(h, indent=2), encoding="utf-8")
    tmp.replace(HEALTH)


if LOG.exists() and LOG.stat().st_size > 5_000_000:
    LOG.replace(LOG.with_suffix(".log.1"))
log = open(LOG, "a", encoding="utf-8", buffering=1)
sys.stdout = sys.stderr = log
print(f"--- {now_iso()} tick")

if not acquire_lock():
    print("another cycle is running; skipped")
    sys.exit(0)
try:
    from apex.cli import main
    from apex.live.crypto_book import CryptoBookRunner, HyperliquidFeed, PaperBook
    runner = CryptoBookRunner(HyperliquidFeed(), PaperBook())
    rec = runner.cycle()
    print(json.dumps({k: rec.get(k) for k in ("equity", "lev", "gross", "net", "last_bar", "warnings")}, default=str))
    print("trades:", rec["trades"])
    write_health(True, {"equity": rec["equity"], "last_bar": rec.get("last_bar"), "warnings": rec.get("warnings", []),
                        "trades": len(rec["trades"])})
except Exception as e:
    traceback.print_exc()
    try:
        write_health(False, {"error": repr(e)})
    except Exception:
        traceback.print_exc()
    sys.exit(1)
finally:
    LOCK.unlink(missing_ok=True)
