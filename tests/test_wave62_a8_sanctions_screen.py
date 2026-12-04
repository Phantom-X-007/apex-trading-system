"""Wave 62 A8 (Lane A): OFAC SDN crypto-address screen from a local owner file, wired into counterparty-targeting decisions."""
from __future__ import annotations

import ast
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path

import pytest

from apex import sanctions_screen as S
from apex.liq_desk import o1_liquidator_shadow as o1
from apex.meme_desk.copy_grad_rot import plan_wallet_copy
from apex.meme_desk.sniper_engine import plan_sniper
from apex.meme_shield import Buy
from tests.test_meme_shield_and_desk import clean, stamp, wallets

EVM = "0x" + "AbC1" * 10
SOL = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
OFAC_CSV = (
    '36. "SOME, ENTITY",-0-,"CYBER2",-0-,-0-,-0-,-0-,-0-,-0-,-0-,-0-,"Digital Currency Address - ETH '
    + EVM + '; Digital Currency Address - SOL ' + SOL + '; alt. Digital Currency Address - XBT '
    '1BoatSLRHtKNngkdXEeobR76b53LETtpyT."\n'
)
OFAC_XML = "<id><idType>Digital Currency Address - TRX</idType><idNumber>TXyz123456789012345678901234567890</idNumber></id>"


def test_parses_ofac_csv_xml_and_plain_lists(tmp_path):
    parsed = S.parse_sdn_addresses(OFAC_CSV + OFAC_XML + "\n# comment\nETH,0x" + "11" * 20 + "\nbc1qxyzxyzxyzxyzxyzxyzxyz00\n")
    assert parsed[EVM.lower()] == "ETH" and parsed[SOL] == "SOL" and parsed["1BoatSLRHtKNngkdXEeobR76b53LETtpyT"] == "XBT"
    assert parsed["TXyz123456789012345678901234567890"] == "TRX"
    assert parsed["0x" + "11" * 20] == "ETH" and parsed["bc1qxyzxyzxyzxyzxyzxyzxyz00"] == "UNSPECIFIED"


def test_load_from_env_file_and_hash(tmp_path):
    f = tmp_path / "sdn.csv"
    f.write_text(OFAC_CSV, encoding="utf-8")
    screen = S.load_sdn_screen(env={S.ENV_FILE: str(f)})
    assert screen.loaded and screen.address_count == 3 and len(screen.file_sha256) == 64
    assert screen.check(EVM.upper().replace("0X", "0x"))["status"] == S.SANCTIONED_COUNTERPARTY      # EVM case-insensitive
    assert screen.check(SOL.lower())["status"] == S.SCREENED_CLEAR                                   # base58 exact


def test_no_list_is_flagged_not_refused_and_broken_list_fails_closed(tmp_path):
    empty = S.load_sdn_screen(env={})
    assert empty is S.EMPTY_SCREEN and empty.check(EVM)["status"] == S.NO_LIST_LOADED and not empty.is_sanctioned(EVM)
    with pytest.raises(S.SanctionsListError):
        S.load_sdn_screen(env={}, required=True)
    with pytest.raises(S.SanctionsListError):
        S.load_sdn_screen(tmp_path / "missing.csv")
    (tmp_path / "junk.txt").write_text("no addresses here\n", encoding="utf-8")
    with pytest.raises(S.SanctionsListError):
        S.load_sdn_screen(tmp_path / "junk.txt")


def test_module_has_no_network_imports():
    tree = ast.parse(Path(S.__file__).read_text(encoding="utf-8"))
    names = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
             for a in (n.names if isinstance(n, ast.Import) else [ast.alias(n.module or "")])}
    assert not names & {"socket", "requests", "urllib", "http", "httpx", "aiohttp"}


# ------------------------------------------------------------------------------------------------ meme copy / snipe
COPIED = "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM"
DEPLOYER = "DevXJ4p1aYp6g4Hx9rL5qG1bq2vP3mN8sT7wE6uR5yZk"


def copy_setup():
    buy = Buy(stamp(500, 101), "copied", COPIED, D(1))
    view = clean(buy, decision=stamp(550, 101))
    view = replace(view, launch=replace(view.launch, deployer=DEPLOYER))
    rank = wallets()
    rank = replace(rank, wallets=tuple(replace(w, wallet=COPIED) for w in rank.wallets))
    return view, buy, rank


def test_copy_refused_when_copied_wallet_or_deployer_listed():
    view, buy, rank = copy_setup()
    assert plan_wallet_copy(view, buy, rank) is not None
    assert plan_wallet_copy(view, buy, rank, sanctions=S.screen_from(["0x" + "22" * 20])) is not None
    assert plan_wallet_copy(view, buy, rank, sanctions=S.screen_from([COPIED])) is None
    assert plan_wallet_copy(view, buy, rank, sanctions=S.screen_from([DEPLOYER])) is None


def test_snipe_refused_when_deployer_listed():
    view = clean()
    view = replace(view, launch=replace(view.launch, deployer=DEPLOYER))
    assert plan_sniper(view) is not None
    assert plan_sniper(view, sanctions=S.screen_from([DEPLOYER])) is None
    assert plan_sniper(view, sanctions=S.EMPTY_SCREEN) is not None


# ------------------------------------------------------------------------------------------------ O1 liquidation target
def test_o1_liquidation_of_listed_borrower_is_vetoed():
    frames = o1.build_offline_o1_sample_timeline()
    frame = next(f for f in frames if any(o1.score_liquidation_candidate(c, f["now_ms"])["actionable"] for c in f["candidates"]))
    cand = next(c for c in frame["candidates"] if o1.score_liquidation_candidate(c, frame["now_ms"])["actionable"])
    cand = replace(cand, borrower_address=EVM)
    screen = S.screen_from([EVM])
    row = o1.score_liquidation_candidate(cand, frame["now_ms"], sanctions=screen)
    assert row["actionable"] is False and row["decision"] == "VETO_SANCTIONED_COUNTERPARTY"
    clear = o1.score_liquidation_candidate(replace(cand, borrower_address="0x" + "33" * 20), frame["now_ms"], sanctions=screen)
    assert clear["actionable"] is True and clear["sanctions_screen"] == S.SCREENED_CLEAR
    snap = o1.evaluate_o1_liquidator_shadow_snapshot([cand], frame["now_ms"], sanctions=screen)
    assert snap["summary"]["actionable_count"] == 0 and snap["opportunities"][0]["decision"] == "VETO_SANCTIONED_COUNTERPARTY"
