"""W62 B15 LB9: the JS M8 consumer reads recorder rows on the receipt clock, in parity with Python.

`meme_jito_bot/test/fixtures/w62_m8_listings.jsonl` is a hash-chained `listing_recorder` file (validated by
`ListingRecorder.rows()`); `w62_m8_expected.json` pins, from Python:

* `UnifiedFlowCalendar.latency_to_act` for every row with a publication stamp (receipt_to_act same clock,
  the rest cross-clock);
* `copy_grad_rot.plan_listing` on the clean label fixture with the announcement available at `received_ms`,
  for decisions around the 5 s receipt window and the opening time.

`meme_jito_bot/test/unit/m8_listing_notices.test.mjs` verifies the chain, the split and the M8 window in JS.
Regenerate with `python tests/test_w62_b15_m8_listing_parity.py --write`.
"""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex import meme_shield as shield  # noqa: E402
from apex.detective_h1_h16 import UnifiedFlowCalendar  # noqa: E402
from apex.meme_desk import copy_grad_rot as cgr  # noqa: E402
from apex.meme_desk import feed_frame_bridge as bridge  # noqa: E402
from apex.meme_desk import listing_recorder as LR  # noqa: E402

FIXTURES = ROOT / "meme_jito_bot" / "test" / "fixtures"
ROWS = FIXTURES / "w62_m8_listings.jsonl"
EXPECTED = FIXTURES / "w62_m8_expected.json"
R = 1_794_000_000_450  # clean fixture decision ms: the notice arrives exactly then
ACT_AFTER_MS = 1_500
WINDOW_OFFSETS = (0, 4_999, 5_000, 5_001, 59_999, 60_000)
OPENING_MS = R + 60_000


def _rows() -> list[dict]:
    specs = [  # (source, exchange, id, title, kind, assets, published, received, prev_poll)
        ("binance_new_listings", "binance", "900", "Binance Will List Old (OLD)", "listing_spot", ["OLD"],
         R - 86_400_000, R - 30_000, None),
        ("binance_new_listings", "binance", "901", "Binance Will List CleanMeme (CLEANMEME)", "listing_spot",
         ["CLEANMEME"], R - 1_200, R, R - 10_000),
        ("upbit_trade", "upbit", "5150", "[거래] 클린밈(CLEANMEME) KRW 마켓 디지털 자산 추가", "listing_spot",
         ["CLEANMEME"], R - 2_000, R + 300, R - 9_700),
        ("coinbase_products", "coinbase", "CLEANMEME-USD", "Coinbase product CLEANMEME-USD listed", "listing_spot",
         ["CLEANMEME"], None, R + 600, R - 9_400),
        ("bybit_new_crypto", "bybit", "b-77", "New perpetual: CLEANMEMEUSDT", "listing_perp", ["CLEANMEME"],
         R - 500, R + 900, R - 200_000),
        ("okx_new_listings", "okx", "ok-3", "OKX maintenance notice", "other", [], R - 100, R + 1_000, R - 9_000),
    ]
    prev, out = LR.GENESIS, []
    for seq, (source, exchange, nid, title, kind, assets, published, received, prev_poll) in enumerate(specs, 1):
        row = {"schema": LR.SCHEMA, "seq": seq, "source": source, "exchange": exchange, "notice_id": nid,
               "title": title, "kind": kind, "assets": assets, "url": f"https://example.invalid/{exchange}/{nid}",
               "published_ms": published, "received_ms": received, "request_sent_ms": received - 80,
               "prev_poll_received_ms": prev_poll, "backlog": prev_poll is None, "body_sha256": "ab" * 32,
               "prev_row_sha256": prev}
        row["row_sha256"] = LR._row_hash(row)
        prev = row["row_sha256"]
        out.append(row)
    return out


def _windows(row: dict) -> list[dict]:
    view = shield.build_clean_launch_fixture()
    market = view.launch.instrument
    at = shield.Stamp(view.decision.slot, row["received_ms"], 0)
    ann = cgr.ListingAnnouncement(at=at, ref="m8", exchange=row["exchange"], asset="CLEANMEME", opening_ms=OPENING_MS)
    out = []
    for offset in WINDOW_OFFSETS:
        decision = replace(view.decision, ms=row["received_ms"] + offset)
        signal = cgr.plan_listing(replace(view, decision=decision), ann, market)
        out.append({"decisionMs": decision.ms, "m8": signal is not None})
    return out


def build() -> tuple[str, str]:
    rows = _rows()
    text = "".join(LR._canonical(row) + "\n" for row in rows)
    calendar = UnifiedFlowCalendar()
    expected = {"openingMs": OPENING_MS, "frame": bridge.encode_frame(shield.build_clean_launch_fixture()), "rows": []}
    for row in rows:
        item = {"seq": row["seq"], "rowSha256": row["row_sha256"], "split": None}
        if row["published_ms"] is not None:
            entry = LR.to_flow_calendar_entry(row, hole="H13", effective_at_ms=OPENING_MS, payload={})
            calendar.register_event(entry)
            item["split"] = calendar.latency_to_act(entry.entry_id, row["received_ms"] + ACT_AFTER_MS)
        if row["seq"] == 2:
            item["windows"] = _windows(row)
        expected["rows"].append(item)
    def dump(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    rows_text = ",\n".join("  " + dump(row) for row in expected["rows"])
    return text, (f'{{\n "frame": {dump(expected["frame"])},\n "openingMs": {expected["openingMs"]},\n'
                  f' "rows": [\n{rows_text}\n ]\n}}\n')


def test_fixture_rows_are_a_valid_recorder_file_and_match_python(tmp_path):
    text, expected = build()
    assert ROWS.read_bytes().decode("utf-8") == text
    assert EXPECTED.read_bytes().decode("utf-8") == expected
    copy = tmp_path / "listings_m8.jsonl"
    copy.write_bytes(text.encode("utf-8"))
    assert [row["seq"] for row in LR.ListingRecorder(copy).rows()] == [1, 2, 3, 4, 5, 6]


def test_python_window_is_receipt_based():
    windows = {w["decisionMs"] - R: w["m8"] for w in json.loads(build()[1])["rows"][1]["windows"]}
    assert windows == {0: True, 4_999: True, 5_000: True, 5_001: False, 59_999: False, 60_000: False}


if __name__ == "__main__":
    if "--write" in sys.argv:
        text, expected = build()
        ROWS.write_bytes(text.encode("utf-8"))
        EXPECTED.write_bytes(expected.encode("utf-8"))
        print(f"wrote {ROWS} and {EXPECTED}")
