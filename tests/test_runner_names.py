import re
from pathlib import Path

from apex import runner_names as rn


def test_every_runner_list_is_the_one_list():
    from apex.app import data as D
    from apex.live import stack_testnet as tn, testnet_gap as tg
    assert tn.RUNNERS == tg.STACK_RUNNERS == D.TESTNET_RUNNERS == rn.STACK_RUNNERS
    assert D.RUNNER_ORDER == rn.PAPER_RUNNERS and D.RUNNER_ORDER[0] == "paper"


def test_the_keepalive_scripts_own_list_matches_the_python_list():
    """2026-11-20 05:37: stack_core was in seven lists and not in this one, so the testnet copy did not start for 15 minutes."""
    src = Path("scripts/keepalive.ps1").read_text(encoding="utf-8")
    m = re.search(r'\$values\["APEX_STACK_TESTNET"\]\s*-in\s*@\(([^)]*)\)', src)
    assert m, "the keepalive script's runner check moved; point this test at it"
    ps = tuple(re.findall(r'"([a-z0-9_]+)"', m.group(1)))
    assert ps == rn.STACK_RUNNERS
