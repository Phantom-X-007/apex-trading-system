"""Fleet health board and the refusal-code dictionary for the Liquidation Engine tab."""

import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest

from apex.app import liquidation_shadow_data as data
from apex.app import liquidation_status_codes as status_codes

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000_000

# Every status or refusal code grepped from the liquidation bot sources on feat/agent-desk and the open
# liquidation PR heads (#830-#852, 2026-12-09), with the extraction rules below. BUSY/PENDING/TIMEOUT are
# the Morpho runner's stub statuses (first argument of blueLiqStub), which the adapter also forwards.
GREPPED_CODES = """
AAVE_CATALOG_CHANGED AAVE_WIRING_CHANGED ABI_DECODE_ERROR ABI_ENCODE_ERROR ABI_TYPE_UNSUPPORTED
ACCOUNT_LENGTH_MISMATCH AGGREGATOR_NOT_PINNED AGGREGATOR_STATE_INVALID ANSWER_OUT_OF_RANGE ASSET_LIST_UNREADABLE
ATLAS_MISMATCH BACKFILL_IN_PROGRESS BAD_AUCTION_ID BAD_DEBT_UNSUPPORTED BAD_FIELD BAD_HINT BASE_FEE_MISMATCH
BASE_FEE_UNATTESTED BELOW_DEDUP_FLOOR BLOCKED_PROTOCOL_DRIFT BREAKER_STATE_CORRUPT BREAKER_STATE_UNREADABLE BUSY
CHAIN_NOT_PINNED CHAIN_UNSUPPORTED COMET_WIRING_CHANGED CONFIG_INVALID CONTROL_MISMATCH CURSOR_UNCONFIRMED
DAPP_MISMATCH DEGRADED DISABLED DISCOVERY_BEHIND DUPLICATE_AUCTION ELEVATION_GROUP_UNKNOWN EMODE_UNKNOWN
ENCODER_INVARIANT ENV_FILE_UNREADABLE ERROR EXECUTOR_NOT_CONFIGURED EXECUTOR_OPERATOR_UNSET FARM_PATH_UNVERIFIED
FEED_MAPPING_CHANGED FEED_TABLE_INVALID FEED_UNMAPPED FLAG_MALFORMED FORWARD_ABI_INVALID FRAME_TOO_LARGE
FULL_LIQUIDATION_ABOVE_MAX_AT_ONCE FULL_LIQUIDATION_COLLATERAL_SHORTFALL FUTURE_HEAD GAS_ESTIMATE_UNAVAILABLE
GAS_EXCEEDS_PROFIT HALT_CHECK_ERROR HEAD_BEFORE_START HEAD_BEHIND_INDEX HINTS_MISSING HINT_CALLDATA_MISSING
HINT_CHAIN_MISMATCH HINT_DECODE_ERROR HINT_FIELD_INVALID HINT_HASH_INVALID HINT_JSON_INVALID
HINT_MULTIPLE_SVR_UPDATES HINT_NOT_OBJECT HINT_NO_TXS HINT_OVERSIZE HINT_SELECTOR_MISMATCH
HINT_STATE_BLOCK_MISSING INDEX_AHEAD_OF_HEAD INDEX_CHAIN_MISMATCH INDEX_CORRUPT INDEX_ERROR INDEX_INCOMPLETE
INDEX_MORPHO_MISMATCH INDEX_NOT_A_FILE INDEX_SYMLINK_REFUSED INDEX_UNREADABLE INPUT_FILE_INVALID
INPUT_FILE_MISSING INVALID_AMOUNT INVALID_INPUT INVALID_PUBKEY LIQUIDATION_BONUS_OUT_OF_RANGE
LIQUIDATION_TOO_SMALL LIVE_ARMED_REFUSED MALFORMED_ENVELOPE MALFORMED_JSON MARKETS_CORRUPT MARKETS_UNREADABLE
MARKET_EMERGENCY_MODE MARKET_FIELD_MISSING MISSING_FIELD MODEL_MISMATCH MULTICALL_LENGTH_MISMATCH
NEGATIVE_INTEREST NOTHING_TO_SEIZE NOT_CHECKSUMMED NOT_CREATED NOT_FOR_SALE NOT_LIQUIDATABLE NOT_SIZED
NOT_SIZED_CAP NOT_SUBSCRIBED NOT_SVR_FORWARD NOT_TRANSMIT_SECONDARY NO_COLLATERAL_FOR_SALE NO_DEBT
NO_FLASH_CAPACITY NO_LIQUIDATABLE_COLLATERAL NO_LIQUIDATABLE_PAIR NO_NATIVE_PRICE NO_PRIORITY_DEBT_RESERVE
NO_SWAP_ROUTE OBLIGATION_HEALTHY ONCHAIN_READ_FAILED ORACLE_ANSWER_INVALID ORACLE_BASE_UNIT_UNSUPPORTED
ORACLE_PRICES_LENGTH_MISMATCH ORACLE_PRICE_INVALID ORACLE_PRICE_STALE ORACLE_REVERTED ORACLE_ZERO
PARAMS_MISMATCH PENDING PERMISSIONED_MARKET PERSIST_FAILED PIN_STALE POOL_REVISION_UNSUPPORTED
PREVIOUS_SCAN_IN_FLIGHT PRICE_RATIO_OUT_OF_BOUND PROGRAM_ACCOUNT_INVALID PROVIDER_DISAGREEMENT QUOTE_SHORTFALL
QUOTE_STATE_MISMATCH RANGE_LIMIT_AT_FLOOR READ_ONLY_RPC_VIOLATION REDIRECT_REFUSED REFERRER_UNSUPPORTED
REORG_BELOW_CURSOR REPORT_ABI_INVALID REPORT_ALREADY_ONCHAIN REPORT_OBSERVATIONS_UNSORTED RESERVE_CONFIG_INVALID
RESERVE_EMERGENCY_MODE RESERVE_FIELD_MISSING RESERVE_MISSING RESERVE_NOT_IN_OBLIGATION RESERVE_NO_ORACLE
RESERVE_ORACLE_CONFIG_INVALID RESERVE_STALE ROUNDING_EDGE RPC_ALL_ENDPOINTS_FAILED RPC_ERROR RPC_FAILED
RPC_MALFORMED RPC_METHOD_FORBIDDEN RPC_NO_ENDPOINTS RPC_NO_FETCH RPC_PROVIDERS_INSUFFICIENT RPC_QUORUM_UNMET
RPC_RESPONSE_TOO_LARGE RPC_URL_INVALID RPC_WRONG_CHAIN SCAN_BLOCK_NOT_CANONICAL SCAN_HEADER_MISMATCH
SCAN_HEADER_UNATTESTED SCAN_IN_FLIGHT SCAN_PIN_STALE SCAN_PIN_UNCONFIRMED SCAN_QUORUM_UNMET SCAN_STATE_MISMATCH
SCAN_TIMEOUT SIMULATED_READY SIM_MODEL_MISMATCH SIM_OVERRIDE_INEFFECTIVE SIM_PRICES_UNREADABLE
SIM_PROVIDER_DISAGREEMENT SIM_QUORUM_UNMET SIM_REVERTED SIM_UNEXPECTED_SUCCESS SIZED SIZING_FIELD_MISSING
STALE_DEADLINE STALE_HEAD STALE_SLOT STALE_SOCKET STALE_TARGET_BLOCK_PASSED STOREFRONT_UNREADABLE STREAM_ENDED
STREAM_STALE SUBSCRIPTION_MISMATCH TIMEOUT TRANSMIT_ABI_INVALID TRIGGER_EXPIRED TRIGGER_INVALID
UNKNOWN_ACCOUNT_VERSION UNKNOWN_FIELD UNKNOWN_METHOD UNKNOWN_RESPONSE UNKNOWN_TYPE UNVERIFIED_KAMINO_MARKET
VENUE_WIRING_CHANGED VERIFIED WITHDRAW_RESERVE_ILLIQUID WRONG_DISCRIMINATOR WRONG_OWNER
""".split()
# Same rules, re-run on feat/agent-desk at a118e872c and the open liquidation PR heads #832 #833 #838 #842 #846-#848
# #850-#852 #874 (2026-12-10): codes those branches add that the list above lacked.
GREPPED_CODES += """
ARCHIVE_UNAVAILABLE AUCTION_CLOCK_UNAVAILABLE AUCTION_FUTURE AUCTION_RATE_EXCEEDED AUCTION_REPLAY_CHANGED AUCTION_STALE
BAD_CLOCK BAD_HEAD CLOCK_FAULT CURSOR_UNANCHORED FEED_BAD_TIMESTAMP FEED_DECIMALS_CHANGED FEED_INCOMPLETE_ROUND
FEED_NON_POSITIVE FEED_REVERTED FEED_STALE FIXED_POINT_OVERFLOW FLASHLOAN_DISABLED FLASH_AMOUNT_INVALID INTERNAL_ERROR
LOG_RANGE_REFUSED MARKETS_FILE_TOO_LARGE MARKETS_PIN_BEHIND_CURSOR MARKETS_SELF_CHECK_FAILED OBLIGATION_CHANGED
ORACLE_PRICE_ZERO QUERY_FAILED RECONCILING_INDEX REPLY_BELOW_MIN_SLOT REPORT_TIMESTAMP_MISSING RESULT_MISMATCH
RPC_LOG_PAGES_EXCEEDED RPC_RATE_LIMITED RPC_SCOPE_PROVIDER_MISMATCH SIZING_SEARCH_BUDGET TRUSTED WETH_PRICE_ZERO
""".split()
# The adapter drops these generic statuses before they reach the ledger (scripts/liquidation_shadow_adapter.named_codes).
ADAPTER_DROPS = {"OK", "DISABLED", "NOT_RUN", "ERROR", "DEGRADED"}

BOT_SOURCES = """keepers_evm/aave_v3_borrower_scan.mjs keepers_evm/compound_v3_borrower_scan.mjs
keepers_evm/oev_opportunity_eval.mjs keepers_evm/svr_mevshare_listener.mjs keepers_evm/atlas_svr_client.mjs
evm_hidden_edges_bot/morpho_blue_liq_scanner.mjs evm_hidden_edges_bot/morpho_borrower_indexer.mjs
evm_hidden_edges_bot/rpc_and_safety.mjs sol_jito_bot/kamino_liquidation_feed.mjs keepers_evm/aave_v3_liquidation_inputs.mjs
keepers_evm/aave_v3_liquidation_exec.mjs keepers_evm/compound_v3_liquidation_exec.mjs
evm_hidden_edges_bot/morpho_liquidation_exec.mjs sol_jito_bot/kamino_liquidation_exec.mjs
sol_jito_bot/klend_liquidation_encoder.mjs evm_hidden_edges_bot/hidden_edges_runner.mjs""".split()
_C = r"([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)"
_Q = r"[\"'`]"
_EMIT = [re.compile(p) for p in (
    r"\b(?:refuse|fail|reject|refusal|countRefusal|refused|bail|stop)\(\s*" + _Q + _C,
    r"\bREFUSAL\.\s*" + _C,
    r"\bR\.\s*" + _C,
    r"\b(?:status|code|reason|refusal)\s*(?:[:=]|===|!==|==)\s*" + _Q + _C,
    r"\bnew \w*Error\(\s*" + _Q + _C,
    r"\bstatus\s*=\s*[^;]*\?\s*" + _Q + _C,
    r"\blastError\s*=\s*" + _Q + _C,
    r"Stub\(\s*" + _Q + r"\w+" + _Q + r",\s*" + _Q + _C,
    r"(?:\?\s*null\s*:|return)\s*\[\s*" + _Q + _C + _Q + ",",
    _Q + _C + r":\s",
    r"\b(?:status|reason)\s*[:=]\s*" + _Q + r"([A-Z][A-Z0-9_]{2,})" + _Q,
)]
_TABLE = re.compile(r"\b\w*(?:REFUSAL|REFUSALS|CODES)\w*\s*=\s*[^\[{;]{0,60}[\[{]([^\]}]*)[\]}]", re.S)


def emitted_codes(text, name):
    """Status and refusal codes a bot source emits (the rules that produced GREPPED_CODES)."""
    if name.endswith("hidden_edges_runner.mjs"):
        text = "\n".join(line for line in text.splitlines() if "blueLiq" in line)
    found = {m.group(1) for pattern in _EMIT for m in pattern.finditer(text)}
    for table in _TABLE.finditer(text):
        found.update(re.findall(_Q + _C + _Q, table.group(1)))
    return {code for code in found if not code.startswith("KEEPER_")}  # Environment variable names, not statuses.


def scan(at, bot="aave", chain="1", **fields):
    row = {"v": 1, "id": f"{bot}-{chain}-{at}-{len(fields)}", "at_ms": at, "bot": bot, "chain": chain, "event": "scan"}
    row.update(fields)
    assert data.validate("scans", row), row
    return row


def health(rows, bot, chain, now=NOW):
    fleet = data.fleet_health(rows, now)
    return next(row for row in fleet["rows"] if row["bot"] == bot and row["chain"] == chain), fleet


def every(start, step, n, **fields):
    return [scan(start + i * step, **fields) for i in range(n)]


def full_fleet(now, overrides=None):
    """Healthy rows for every bot and chain; overrides replace one (bot, chain) with its own rows."""
    rows, overrides = [], overrides or {}
    for bot, chains in data.BOT_CHAINS.items():
        for chain in chains - {"unknown"}:
            if (bot, chain) in overrides:
                rows += overrides[bot, chain]
            elif bot in data.EVENT_FEEDS:
                event = data.EVENT_FEEDS[bot]
                rows += [{"v": 2, "id": f"{bot}{chain}{i}", "at_ms": now - 60_000 + i * 20_000, "bot": bot,
                          "chain": chain, "event": event, "parsed": True} for i in range(3)]
            else:
                rows += every(now - 90_000, 30_000, 3, bot=bot, chain=chain, scanned=100, providers=2, agreement=True)
    return sorted(rows, key=lambda row: row["at_ms"])


# ---- dictionary --------------------------------------------------------------------------------------


def test_every_entry_is_complete():
    for code, entry in status_codes.CODES.items():
        assert re.fullmatch(r"[A-Z][A-Z0-9_]{1,63}", code)
        assert entry["severity"] in status_codes.SEVERITIES and entry["category"] in status_codes.CATEGORIES
        assert all(isinstance(entry[key], str) and entry[key].strip() for key in ("sentence", "cause", "fix")), code
        assert code not in entry["sentence"], f"{code}: the sentence must be plain English, not the code"


def test_dictionary_covers_every_grepped_code():
    missing = sorted(set(GREPPED_CODES) - ADAPTER_DROPS - status_codes.CODES.keys())
    assert not missing, f"add these to apex/app/liquidation_status_codes.py: {missing}"


def test_dictionary_covers_codes_in_this_checkouts_bot_sources():
    found = {}
    for name in BOT_SOURCES:
        path = ROOT / name
        if path.is_file():
            for code in emitted_codes(path.read_text(encoding="utf-8", errors="replace"), name):
                found.setdefault(code, name)
    assert found, "no liquidation bot source found in this checkout"
    missing = {code: name for code, name in found.items()
               if code not in status_codes.CODES and code not in ADAPTER_DROPS}
    assert not missing, f"add these to apex/app/liquidation_status_codes.py: {missing}"


def test_unknown_code_is_named_never_blank():
    entry = status_codes.describe("BRAND_NEW_CODE")
    assert entry["known"] is False and entry["sentence"] == "Unrecognised status BRAND_NEW_CODE"
    assert entry["severity"] == "warn" and entry["fix"]


# ---- fleet health ------------------------------------------------------------------------------------


def test_green_when_scanned_agreed_and_clean():
    rows = every(NOW - 120_000, 30_000, 4, scanned=736, liquidatable=0, providers=3, agreement=True)
    row, fleet = health(rows, "aave", "1")
    assert row["state"] == "green" and row["cause"] is None
    assert row["reason"] == "736 borrowers checked · 3 providers agreed"
    assert row["interval_ms"] == 30_000 and row["last_ms"] == NOW - 30_000


def test_amber_when_discovery_behind_with_coverage():
    rows = every(NOW - 120_000, 30_000, 4, chain="42161", scanned=487, providers=2, agreement=True,
                 refusals=["DISCOVERY_BEHIND"])
    row, _ = health(rows, "aave", "42161")
    assert row["state"] == "amber" and row["cause"] == "provider"
    assert row["reason"].startswith("487 borrowers checked, coverage incomplete")
    assert row["fix"] == status_codes.CODES["DISCOVERY_BEHIND"]["fix"]
    assert row["code"] == "DISCOVERY_BEHIND" and row["codes"] == []


def test_red_when_nothing_scanned():
    zero = every(NOW - 180_000, 60_000, 3, bot="morpho", chain="8453", scanned=0, providers=3, agreement=True,
                 refusals=["DISCOVERY_BEHIND"])
    row, fleet = health(full_fleet(NOW, {("morpho", "8453"): zero}), "morpho", "8453")
    assert row["state"] == "red" and row["cause"] == "provider"
    assert row["reason"].startswith("No borrowers checked — borrower list still catching up")
    assert fleet["dominant_red_cause"] == "provider"


def test_red_when_quorum_unmet():
    rows = [scan(NOW - 60_000, bot="kamino", chain="solana", scanned=900),
            scan(NOW - 1_000, bot="kamino", chain="solana", refusals=["RPC_QUORUM_UNMET"])]
    row, _ = health(rows, "kamino", "solana")
    assert row["state"] == "red" and row["reason"] == status_codes.CODES["RPC_QUORUM_UNMET"]["sentence"]


def test_recovered_scan_is_amber_not_held_red():
    rows = every(NOW - 120_000, 30_000, 3, scanned=700, providers=3, agreement=True)
    rows.insert(1, scan(NOW - 100_000, refusals=["SCAN_QUORUM_UNMET"]))
    row, _ = health(rows, "aave", "1")
    assert row["state"] == "amber" and row["code"] == "SCAN_QUORUM_UNMET"
    assert row["reason"] == "700 borrowers checked · 1 of the last 4 scans skipped because data providers did not agree on the chain state"


def test_two_scanners_on_one_chain_do_not_flap():
    # A paged scanner checks borrowers while the keeper's own discovery still reports 0: both orders read the same.
    states = set()
    for keeper_last in (True, False):
        paged = every(NOW - 100_000, 11_000, 9, chain="8453", scanned=320, providers=2, agreement=True)
        keeper = every(NOW - 95_000, 31_000, 3, chain="8453", scanned=0, providers=3, agreement=True,
                       refusals=["DISCOVERY_BEHIND"])
        keeper.append(scan(NOW - 500 if keeper_last else NOW - 30_000, chain="8453", scanned=0, providers=3,
                           agreement=True, refusals=["DISCOVERY_BEHIND"]))
        row, _ = health(sorted(paged + keeper, key=lambda r: r["at_ms"]), "aave", "8453")
        states.add((row["state"], row["scanned"]))
    assert states == {("amber", 320)}


def test_stale_and_missing_rows_are_red():
    rows = every(NOW - 3_600_000, 30_000, 4, scanned=50, providers=2, agreement=True)
    row, fleet = health(rows, "aave", "1")
    assert row["state"] == "red" and row["cause"] == "stale" and "5× its normal interval" in row["reason"]
    missing = next(item for item in fleet["rows"] if item["bot"] == "compound" and item["chain"] == "1")
    assert missing["state"] == "red" and missing["reason"] == "No scans in the retained ledger window"
    assert missing["last_ms"] is None
    assert fleet["dominant_red_cause"] == "stale"


def test_event_feeds_green_on_live_auctions_and_info_codes():
    rows = [{"v": 2, "id": f"a{i}", "at_ms": NOW - 60_000 + i * 3_000, "bot": "atlas", "chain": "8453",
             "event": "auction", "parsed": True} for i in range(20)]
    rows.append({"v": 1, "id": "r1", "at_ms": NOW - 10_000, "bot": "atlas", "chain": "8453", "event": "refusal",
                 "refusals": ["STALE_SOCKET", "BELOW_DEDUP_FLOOR"]})
    assert all(data.validate("scans", row) for row in rows)
    row, _ = health(rows, "atlas", "8453")
    assert row["state"] == "green" and row["reason"].startswith("Receiving auctions")
    hints = [{"v": 2, "id": "h1", "at_ms": NOW - 7_200_000, "bot": "svr", "chain": "1", "event": "hint", "parsed": True}]
    row, _ = health(hints, "svr", "1")
    assert row["state"] == "red" and row["cause"] == "stale"


def test_unknown_codes_are_counted_and_explained(tmp_path):
    folder = tmp_path / data.LEDGER
    folder.mkdir(parents=True)
    import time
    now = time.time_ns() // 1_000_000
    rows = every(now - 90_000, 30_000, 3, scanned=10, providers=2, agreement=True, refusals=["BRAND_NEW_CODE"])
    (folder / "scans.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    snap = data.snapshot(tmp_path)
    row = next(item for item in snap["fleet"]["rows"] if item["bot"] == "aave" and item["chain"] == "1")
    assert row["state"] == "amber" and "unrecognised status BRAND_NEW_CODE" in row["reason"]
    assert snap["fleet"]["unknown_codes"] == {"BRAND_NEW_CODE": 3}
    assert snap["code_book"]["BRAND_NEW_CODE"]["known"] is False
    assert snap["screening_totals"]["liquidatable_by"] == []


def test_liquidatable_by_names_where_candidates_are():
    rows = [scan(NOW - 9, bot="morpho", chain="1", scanned=560, liquidatable=3),
            scan(NOW - 8, scanned=700, liquidatable=0)]
    totals = data._screening_totals(rows, [])
    assert totals["liquidatable_by"] == [{"bot": "morpho", "chain": "1", "count": 3}]
    assert totals["liquidatable_scans"] == 1 and totals["would_take"] == 0


# ---- rendered tab (node) -----------------------------------------------------------------------------

RENDER = r"""
const fs = require("fs"), vm = require("vm");
const ctx = { window: {}, BigInt, Intl, Math, Date, Number, Set, Object, console };
ctx.esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), ctx);
const data = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
process.stdout.write(ctx.window.ApexLiquidation.renderFeed(data, false));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_rendered_tab_explains_codes_and_never_shows_a_bare_dash(tmp_path):
    import time
    now = time.time_ns() // 1_000_000
    rows = full_fleet(now, {
        ("compound", "8453"): every(now - 90_000, 30_000, 3, bot="compound", chain="8453", scanned=0, providers=3,
                                    agreement=True, refusals=["DISCOVERY_BEHIND"]),
        ("morpho", "8453"): every(now - 90_000, 30_000, 3, bot="morpho", chain="8453", scanned=0, providers=3,
                                  agreement=True, refusals=["DISCOVERY_BEHIND"]),
        ("morpho", "1"): every(now - 90_000, 30_000, 3, bot="morpho", chain="1", scanned=560, liquidatable=3,
                               refusals=["ORACLE_REVERTED", "BRAND_NEW_CODE"]),
        ("aave", "42161"): [],  # Never seen: red, but its cause is not a provider refusal.
    })
    folder = tmp_path / data.LEDGER
    folder.mkdir(parents=True)
    (folder / "scans.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    (tmp_path / "snap.json").write_text(json.dumps(data.snapshot(tmp_path)), encoding="utf-8")
    (tmp_path / "render.js").write_text(RENDER, encoding="utf-8")
    html = subprocess.run(["node", str(tmp_path / "render.js"), str(ROOT / "apex/app/static/v2/liquidation.js"),
                           str(tmp_path / "snap.json")], capture_output=True, text=True, check=True).stdout
    assert "Fleet health" in html and "liq-h-red" in html and "liq-h-green" in html
    assert "Using free public data providers" in html
    assert "Borrower list still catching up with the chain <code>DISCOVERY_BEHIND</code>" in html
    assert "Unrecognised status BRAND_NEW_CODE <code>BRAND_NEW_CODE</code>" in html
    assert "1 unrecognised: <code>BRAND_NEW_CODE</code>" in html
    assert "No trade yet" in html and "3 liquidatable borrowers found" in html
    assert "No simulated trades yet" in html and "Awaiting" not in html
    assert not re.search(r">\s*—\s*<", html), "a bare dash reached the page"
