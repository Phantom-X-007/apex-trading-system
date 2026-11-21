"""What the Control Center says about the real-money limits matches the code that enforces them.

Audit 2026-11-21, finding A5: the classic and v2 pages and the help text said the mainnet pilot holds at most 25 % of equity in one coin;
apex/live/mainnet.py has enforced 5 % since 2026-11-20 (GROUND_TRUTH section 4). And the top HALT button described every HALT as
"reductions only", where a testnet or paper runner's HALT holds every order (hl_core_exec.review(paused=True)).
"""
import re
from pathlib import Path

from apex.live import mainnet

APP = Path(__file__).resolve().parents[1] / "apex" / "app"
FILES = [APP / "static" / "app.js", APP / "static" / "v2" / "app.js", APP / "guide.py", APP / "static" / "v2" / "DATA_MAP.md"]
CLAIM = re.compile(r"(\d+(?:\.\d+)?) ?(?:%|percent) (?:of equity )?(?:in one coin|a coin)")


def test_every_per_coin_claim_is_the_enforced_cap():
    want = round(mainnet.MAX_COIN * 100, 6)
    seen = []
    for f in FILES:
        for m in CLAIM.finditer(f.read_text(encoding="utf-8")):
            seen.append((f.name, float(m.group(1))))
    assert seen, "no per-coin claim found: the pattern needs updating"
    wrong = [s for s in seen if s[1] != want]
    assert not wrong, f"pages state a per-coin cap other than mainnet.MAX_COIN = {want} %: {wrong}"


def test_a_runner_halt_is_not_called_reductions_only():
    src = (APP / "static" / "v2" / "app.js").read_text(encoding="utf-8")
    assert '"HALT: no orders"' in src and 'h.action === "mainnet.halt" ? "HALT: reductions only"' in src
    guide = (APP / "guide.py").read_text(encoding="utf-8")
    assert "on a testnet or paper runner HALT stops every order" in guide


def test_a_missing_testnet_address_is_not_sent_to_the_mainnet_setup():
    """Audit 2026-11-21, A7: with no testnet address found, Testnet pages said it turns on when the MAINNET address is entered."""
    src = (APP / "static" / "v2" / "app.js").read_text(encoding="utf-8")
    i = src.index("const accNote")
    note = src[i:src.index("\n", src.index("A.notConnected ?", i))]
    assert 'A.notConnected && A.money === "testnet"' in note and "state/testnet_check/log.jsonl" in note
