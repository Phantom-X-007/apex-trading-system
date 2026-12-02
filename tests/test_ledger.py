"""The forward ledger: the accounting, the chain, the outside time-stamps, and that a rewritten history fails however carefully it is redone."""
import ast
import json
import time
from pathlib import Path

import pandas as pd
import pytest

from apex.fund import ledger as L
from apex.fund import ledger_verify as lv

T0 = pd.Timestamp("2026-11-08 10:06:30", tz="UTC")
H = 3600_000


def der(tag, body):
    n = len(body)
    if n < 128:
        ln = bytes([n])
    else:
        nb = n.to_bytes((n.bit_length() + 7) // 8, "big")
        ln = bytes([0x80 | len(nb)]) + nb
    return bytes([tag]) + ln + body


def token(digest: bytes, when: pd.Timestamp) -> bytes:
    """A granted RFC 3161 reply in the CMS SignedData/id-ct-TSTInfo shape the services send, unsigned: the tests stub the signature check, which openssl does for real."""
    alg = der(0x30, der(0x06, bytes.fromhex("608648016503040201")) + b"\x05\x00")
    policy = der(0x06, bytes.fromhex("2a030401"))
    tst = der(0x30, der(0x02, b"\x01") + policy + der(0x30, alg + der(0x04, digest)) + der(0x02, b"\x07") + der(0x18, when.strftime("%Y%m%d%H%M%SZ").encode()))
    encap = der(0x30, der(0x06, bytes.fromhex("2a864886f70d0109100104")) + der(0xA0, der(0x04, tst)))
    signed_data = der(0x30, der(0x02, b"\x03") + der(0x31, alg) + encap + der(0x31, b""))
    content_info = der(0x30, der(0x06, bytes.fromhex("2a864886f70d010702")) + der(0xA0, signed_data))
    return der(0x30, der(0x30, der(0x02, b"\x00")) + content_info)


class Outside:
    """The time-stamp services and calendars, with a clock the test moves."""

    def __init__(self):
        self.clock, self.height, self.confirmed = T0, 900_000, False

    def __call__(self, url, data, headers):
        if url.endswith("/digest"):
            uri = url[:-len("/digest")].encode()
            p = lv.ots_varuint(len(uri)) + uri
            return b"\xf0\x04abcd\x08\x00" + lv.OTS_PENDING + lv.ots_varuint(len(p)) + p
        if "/timestamp/" in url:
            if not self.confirmed:
                raise OSError("404 Pending confirmation in Bitcoin blockchain")
            hp = lv.ots_varuint(self.height)
            return b"\x08\x00" + lv.OTS_BITCOIN + lv.ots_varuint(len(hp)) + hp
        digest = data[data.find(b"\x04\x20") + 2:][:32]
        return token(digest, self.clock)


class Venue:
    """Hyperliquid's public info API, as dicts. Prices move by hand; funding settles on the hour."""

    def __init__(self):
        self.mids = {"BTC": 100.0, "ETH": 50.0, "HYPE": 40.0, "@107": 40.0, "xyz:TSLA": 200.0}
        self.rate = {"BTC": 1e-5, "ETH": -2e-5, "HYPE": 1.25e-5, "xyz:TSLA": 0.0}
        self.asked = []
        self.closes = {}                     # coin -> {hour start in ms: close}; otherwise the current mid

    def __call__(self, body):
        k = body["type"]
        self.asked.append(k)
        if k == "spotMetaAndAssetCtxs":
            return [{"tokens": [{"index": 0, "name": "USDC"}, {"index": 150, "name": "HYPE"}], "universe": [{"name": "@107", "tokens": [150, 0]}]}, [{"coin": "@107", "dayNtlVlm": "5"}]]
        if k == "allMids":
            return {c: str(v) for c, v in self.mids.items() if (":" in c) == ("dex" in body)}
        if k == "fundingHistory":
            first = body["startTime"] // H * H
            return [{"coin": body["coin"], "fundingRate": str(self.rate[body["coin"]]), "premium": "0", "time": t + 3} for t in range(first, body["endTime"] + 1, H)
                    if body["startTime"] <= t + 3 <= body["endTime"]]       # as the venue does, a few ms past the hour       # as the venue does, a few ms past the hour
        if k == "borrowLendReserveState":
            return {"borrowYearlyRate": "0.08", "supplyYearlyRate": "0.04"}
        if k == "l2Book":
            m = self.mids[body["coin"]]
            return {"levels": [[{"px": str(m - 0.01 * m * i - 0.001 * m), "sz": "1.0", "n": 1} for i in range(3)], [{"px": str(m + 0.01 * m * i + 0.001 * m), "sz": "1.0", "n": 1} for i in range(3)]]}
        if k == "candleSnapshot":
            q = body["req"]
            first = q["startTime"] // H * H
            out = []
            for t in range(first, q["endTime"] + 1, H):
                c = self.closes.get(q["coin"], {}).get(t, self.mids[q["coin"]])
                out.append({"t": t, "T": t + H - 1, "s": q["coin"], "i": "1h", "o": str(c), "c": str(c), "h": str(c * 1.001), "l": str(c * 0.999), "v": "1", "n": 1})
            return out
        if k == "metaAndAssetCtxs":
            return [{"universe": [{"name": "xyz:TSLA", "growthMode": "enabled"}]}, [{}]]
        raise KeyError(k)


def targets(folder: Path, perps=None, spot=1 / 3):
    body = {"as_of": "2026-11-07", "capital": 0, "binance_sleeve_perps": perps if perps is not None else {"BTC": 0.2, "ETH": -0.1},
            "hype_sleeve": {"spot_HYPE": spot, "perp_HYPE": -spot}, "note": "test"}
    for f in ("hl_core_targets.json", "stack_b_targets.json"):
        (folder / f).write_text(json.dumps(body), encoding="utf-8")


@pytest.fixture
def world(tmp_path, monkeypatch):
    shadow = tmp_path / "shadow"
    shadow.mkdir()
    reg = json.loads(json.dumps(L.REGISTRY))
    reg["books"]["hl_core"]["targets"] = str(shadow / "hl_core_targets.json")
    reg["books"]["full_stack_b"]["targets"] = str(shadow / "stack_b_targets.json")
    reg["books"]["full_stack_b"]["fade"] = str(tmp_path / "fade_legs.json")
    monkeypatch.setattr(L, "REGISTRY", reg)
    monkeypatch.setattr(L, "INPUT_DIRS", (tmp_path / "unlocks",))
    monkeypatch.setattr(lv, "tsa_signed", lambda *a: True)     # these tests stand in for openssl's verdict; the tests at the end check what happens without it
    targets(shadow)
    return tmp_path / "ledger", shadow, Venue(), Outside()


def tick(world, at: pd.Timestamp, lag_s: float = 5.0) -> dict:
    folder, _, venue, outside = world
    outside.clock = at + pd.Timedelta(seconds=lag_s)
    return L.run(folder, now=at, fetch=venue, send=outside)


def three_hours(world):
    folder, shadow, venue, _ = world
    assert tick(world, T0)["status"] == "registered"
    assert tick(world, T0 + pd.Timedelta(hours=1))["status"] == "written"
    venue.mids.update({"BTC": 110.0, "HYPE": 38.0, "@107": 38.0})
    targets(shadow, {"BTC": 0.2, "ETH": -0.1, "SOL": 0.0})
    tick(world, T0 + pd.Timedelta(hours=2))
    tick(world, T0 + pd.Timedelta(hours=3))
    return folder


def test_fractions_follow_each_runner():
    body = {"binance_sleeve_perps": {"BTC": 0.1, "HYPE": 0.05}, "hype_sleeve": {"spot_HYPE": 0.33333, "perp_HYPE": -0.33333}}
    assert lv.fractions("core", body) == {"BTC": 0.1, "HYPE": pytest.approx(0.05 - 0.33333), "spot:HYPE": 0.33333}
    stack = lv.fractions("stack", body, {"xyz:TSLA": -0.2})
    assert stack == {"BTC": 0.2, "HYPE": pytest.approx(0.1 - 1.0), "spot:HYPE": 1.0, "xyz:TSLA": -0.2}     # stack_exec.stack_targets: carry doubled, one hedge unit, the fade on top
    assert lv.fractions("stack", {**body, "hype_sleeve": {"spot_HYPE": 0.0, "perp_HYPE": 0.0}}) == {"BTC": 0.2, "HYPE": 0.1}


def test_verifier_snapshot_does_not_call_valid_new_append_an_orphan(world):
    folder = three_hours(world)
    snapshot = lv.replay(folder)
    tick(world, T0 + pd.Timedelta(hours=4))
    a = lv.anchors(folder, snapshot["hashes"])
    assert not a["problems"]
    assert len(a["covered"]) == len(snapshot["hashes"])
    assert a["concurrent_anchors_left_out"] > 0


def test_one_hour_by_hand():
    reg = L.REGISTRY
    prev = {"equity": 1000.0, "units": {"BTC": 2.0, "spot:HYPE": 10.0, "HYPE": -10.0}, "marks": {"BTC": 100.0, "spot:HYPE": 40.0, "HYPE": 40.0}, "applied": {"BTC": 0.2, "spot:HYPE": 0.4, "HYPE": -0.4}}
    t0, t1 = "2026-11-08T10:06:30Z", "2026-11-08T11:06:30Z"
    settle = int(lv.ts("2026-11-08T11:00:00Z") * 1000)
    inp = {"mids": {"BTC": "110", "spot:HYPE": "38", "HYPE": "38"}, "funding": {"BTC": [[settle, "0.0001", "110", "candle"], [settle - H, "0.5", "1", "candle"], [int(lv.ts(t0) * 1000), "0.3", "1", "candle"]], "HYPE": [[settle, "0.0002", "38", "candle"]]},
           "l2": {"BTC": [[["109.9", "5"]], [["110.1", "0.5"], ["110.3", "5"]]]}}
    out = lv.step(prev, t0, t1, inp, {"BTC": 0.3, "spot:HYPE": 0.4, "HYPE": -0.4}, reg, 0.0876)
    assert out["price"] == pytest.approx(2 * 10 + 10 * -2 + -10 * -2)          # 20
    assert out["funding"] == pytest.approx(-(2 * 110 * 0.0001) - (-10 * 38 * 0.0002))   # settlements before t0, or at t0 itself, are not this hour's
    margin = (2 * 100 + 10 * 40) / reg["perp_leverage"]
    assert out["borrowed"] == pytest.approx(max(0.0, 400 + margin - 1000)) == 0.0
    e1 = 1000 + out["price"] + out["funding"]
    dq = 0.3 * e1 / 110 - 2.0
    fill = out["fills"][0]
    walked = (0.5 * 110.1 + (dq - 0.5) * 110.3) / dq
    assert fill["coin"] == "BTC" and fill["qty"] == pytest.approx(dq) and fill["px"] == pytest.approx(110 + walked - 110.0)
    assert out["cost"] == pytest.approx(dq * (fill["px"] - 110) + dq * fill["px"] * 4.5e-4)
    assert out["equity"] == pytest.approx(e1 - out["cost"]) and out["units"]["BTC"] == pytest.approx(0.3 * e1 / 110)
    assert [f["coin"] for f in out["fills"]] == ["BTC"]                      # HYPE's units stay as they were: its target did not move


def test_cash_short_of_the_hedge_is_borrowed_at_the_venues_rate():
    prev = {"equity": 1000.0, "units": {"spot:HYPE": 25.0, "HYPE": -25.0}, "marks": {"spot:HYPE": 40.0, "HYPE": 40.0}, "applied": {"spot:HYPE": 1.0, "HYPE": -1.0}}
    out = lv.step(prev, "2026-11-08T10:00:00Z", "2026-11-08T12:00:00Z", {"mids": {"spot:HYPE": "40", "HYPE": "40"}, "funding": {}}, {"spot:HYPE": 1.0, "HYPE": -1.0}, L.REGISTRY, 0.0876)
    assert out["borrowed"] == pytest.approx(1000 + 1000 / 5 - 1000) and out["borrow"] == pytest.approx(200 * 0.0876 * 2 / 8760)


def test_a_small_move_in_a_target_is_not_traded():
    assert lv.to_trade({"BTC": 0.2015, "ETH": 0.1}, {"BTC": 0.2, "SOL": 0.05}, 0.003) == ["ETH", "SOL"]


def test_three_hours_check_from_the_files_alone(world):
    folder = three_hours(world)
    r = lv.replay(folder)
    a = lv.anchors(folder, r["hashes"])
    assert r["problems"] == [] and a["problems"] == [] and len(r["entries"]) == 4
    assert all(c is not None for c in a["covered"]) and a["pending"] == 4 * 4
    eq = r["paths"]["hl_core"]
    assert eq[2][1] > eq[1][1]                                     # BTC long up 10 % and HYPE hedged: the book gained
    line = r["entries"][2]
    assert set(line["inputs"]["funding"]) == {"BTC", "ETH", "HYPE"} and line["inputs"]["funding"]["BTC"][0][0] == int(lv.ts("2026-11-08T12:00:00Z") * 1000) + 3
    assert lv.main([str(folder)]) == 0


def test_a_rewritten_history_fails_even_rechained_and_recomputed(world):
    folder = three_hours(world)
    raw = (folder / "ledger.jsonl").read_bytes().split(b"\n")[:-1]
    entries = [json.loads(x) for x in raw]
    entries[2]["inputs"]["mids"]["BTC"] = "120"                   # a better price for the hour, and every number after it redone to match
    reg, books, prev, t0, apr = entries[0]["registry"], None, lv.FIRST_PREV, entries[0]["t"], 0.0
    books = {b: lv.start_book(reg) for b in reg["books"]}
    out = []
    for e in entries:
        if e["kind"] == "hour":
            for b, spec in reg["books"].items():
                tg = e["inputs"]["targets"][b]
                s = lv.step(books[b], t0, e["t"], e["inputs"], lv.fractions(spec["kind"], tg["body"], tg.get("fade")), reg, apr)
                e["books"][b] = {**{k: v for k, v in s.items() if k != "marks"}, "fracs": e["books"][b]["fracs"]}
                books[b] = s
            t0, apr = e["t"], e["inputs"]["borrow_apr"]
        e["prev"] = prev
        line = lv.dumps(e)
        prev = lv.line_hash(line)
        out.append(line)
    (folder / "ledger.jsonl").write_bytes(b"\n".join(out) + b"\n")
    r = lv.replay(folder)
    assert r["problems"] == []                                     # the chain and the arithmetic are consistent again
    bad = lv.anchors(folder, r["hashes"])["problems"]
    assert any("000002" in p for p in bad) and any("000003" in p for p in bad)     # but the outside stamps were of the old lines
    assert lv.main([str(folder)]) == 1


def test_an_edited_number_or_a_broken_link_is_found(world):
    folder = three_hours(world)
    lines = (folder / "ledger.jsonl").read_bytes().split(b"\n")
    e = json.loads(lines[2])
    e["books"]["hl_core"]["equity"] += 50
    lines[2] = lv.dumps(e)
    (folder / "ledger.jsonl").write_bytes(b"\n".join(lines))
    probs = lv.replay(folder)["problems"]
    assert any("line 2 hl_core: equity does not recompute" in p for p in probs) and any("line 3: does not follow" in p for p in probs)


def test_a_dropped_last_line_is_found_from_its_stamps(world):
    folder = three_hours(world)
    lines = (folder / "ledger.jsonl").read_bytes().split(b"\n")
    (folder / "ledger.jsonl").write_bytes(b"\n".join(lines[:3]) + b"\n")
    r = lv.replay(folder)
    assert r["problems"] == [] and any("line 3 was time-stamped but is not in the ledger" in p for p in lv.anchors(folder, r["hashes"])["problems"])


def test_a_line_stamped_late_is_unproven_and_reported_apart(world):
    folder, _, venue, _ = world
    tick(world, T0)
    tick(world, T0 + pd.Timedelta(hours=1), lag_s=40 * 60)        # written with the hour's prices already known
    venue.mids.update({"BTC": 130.0})
    tick(world, T0 + pd.Timedelta(hours=2))
    r = lv.replay(folder)
    a = lv.anchors(folder, r["hashes"])
    assert a["covered"][1] - lv.ts(r["entries"][1]["t"]) == pytest.approx(40 * 60)
    n, pnl = lv.unproven(r["paths"]["hl_core"], a["covered"])
    assert n == 2 and pnl > 0                                      # both intervals touching the late line, and the BTC gain with them
    assert any("unproven: 2 intervals" in x for x in lv.board(r, a))


def test_a_line_claiming_a_later_time_than_it_was_written_is_unproven(world):
    folder, _, _, _ = world
    tick(world, T0)
    tick(world, T0 + pd.Timedelta(hours=1), lag_s=-10 * 60)       # stamped ten minutes before the time it claims
    tick(world, T0 + pd.Timedelta(hours=2))
    r = lv.replay(folder)
    assert lv.unproven(r["paths"]["hl_core"], lv.anchors(folder, r["hashes"])["covered"])[0] == 2


def test_a_ledger_that_stops_checking_is_reported(world):
    folder = three_hours(world)
    lines = (folder / "ledger.jsonl").read_bytes().split(b"\n")
    (folder / "ledger.jsonl").write_bytes(b"\n".join([lines[0], lines[2], lines[3]]) + b"\n")
    assert any("does not check" in p for p in L.health(folder, T0 + pd.Timedelta(hours=3, minutes=10)))


def test_targets_are_bound_to_their_file(world):
    folder = three_hours(world)
    lines = (folder / "ledger.jsonl").read_bytes().split(b"\n")
    e = json.loads(lines[3])
    e["books"]["hl_core"]["fracs"]["BTC"] = 0.9
    lines[3] = lv.dumps(e)
    (folder / "ledger.jsonl").write_bytes(b"\n".join(lines))
    assert any("its targets are not what its targets file says" in p for p in lv.replay(folder)["problems"])


def test_the_weekend_legs_join_the_stack_while_held(world, tmp_path):
    folder, _, venue, _ = world
    sunday = pd.Timestamp("2026-11-08 20:06:30", tz="UTC")
    (tmp_path / "fade_legs.json").write_text(json.dumps({"sunday": "2026-11-08", "targets": {"xyz:TSLA": -0.25}}), encoding="utf-8")
    tick(world, sunday)
    tick(world, sunday + pd.Timedelta(hours=1))
    e = lv.replay(folder)["entries"][1]
    assert e["books"]["full_stack_b"]["units"]["xyz:TSLA"] < 0 and "xyz:TSLA" not in e["books"]["hl_core"]["units"]
    fill = [f for f in e["books"]["full_stack_b"]["fills"] if f["coin"] == "xyz:TSLA"][0]
    assert fill["fee_bp"] == L.REGISTRY["fees_bp"]["builder_growth"] and e["inputs"]["growth"] == {"xyz:TSLA": True}
    tick(world, sunday + pd.Timedelta(hours=8))                    # Monday 04:06: past the exit, so the legs close
    last = lv.replay(folder)["entries"][-1]["books"]["full_stack_b"]
    assert "xyz:TSLA" not in last["units"] and lv.main([str(folder)]) == 0


def test_bitcoin_proofs_replace_promises_and_are_checked_against_the_block(world, monkeypatch):
    folder = three_hours(world)
    _, _, _, outside = world
    outside.confirmed = True
    hashes = dict(enumerate(lv.replay(folder)["hashes"]))
    later = max(lv.ts("2026-11-09T00:00:00Z"), time.time() + L.UPGRADE_AFTER_H * 3600 + 60)     # the files were written now, so "old enough" is measured from now
    assert L.upgrade(folder, hashes, later, outside) == 16
    seen = {}

    def block(height, msg, get):
        seen[height] = msg
        return lv.ts("2026-11-08T13:30:00Z")

    monkeypatch.setattr(lv, "block_check", block)
    a = lv.anchors(folder, list(hashes.values()), online=True)
    assert a["problems"] == [] and a["pending"] == 0 and set(a["bitcoin"]) == {0, 1, 2, 3} and set(seen) == {900_000}
    monkeypatch.setattr(lv, "block_check", lambda *a: None)       # a block whose merkle root is something else
    assert any("does not hold this proof" in p for p in lv.anchors(folder, list(hashes.values()), online=True)["problems"])


def test_the_tsa_reply_is_read_for_its_own_digest_only():
    d = bytes(range(32))
    t = token(d, T0)
    assert lv.tsa_time(t, d) == pytest.approx(T0.floor("s").timestamp())
    assert lv.tsa_time(t, bytes(32)) is None
    refused = der(0x30, der(0x30, der(0x02, b"\x02")))
    assert lv.tsa_time(refused, d) is None


def test_a_torn_last_line_is_set_aside_and_named(world):
    folder, _, _, _ = world
    tick(world, T0)
    tick(world, T0 + pd.Timedelta(hours=1))
    with open(folder / "ledger.jsonl", "ab") as f:
        f.write(b'{"seq":2,"half')
    tick(world, T0 + pd.Timedelta(hours=2))
    r = lv.replay(folder)
    assert r["problems"] == [] and len(r["entries"]) == 3 and r["entries"][2]["torn"] and list((folder / "torn").glob("*.bin"))


def test_a_ledger_that_does_not_check_is_not_built_on(world):
    folder = three_hours(world)
    lines = (folder / "ledger.jsonl").read_bytes().split(b"\n")
    (folder / "ledger.jsonl").write_bytes(b"\n".join([lines[0], lines[2], lines[3]]) + b"\n")
    out = tick(world, T0 + pd.Timedelta(hours=4))
    assert out["status"] == "refused" and len((folder / "ledger.jsonl").read_bytes().split(b"\n")) == 4


def test_the_input_schedules_are_kept_as_they_were(world, tmp_path):
    folder, _, _, _ = world
    (tmp_path / "unlocks").mkdir()
    (tmp_path / "unlocks" / "ARB.json").write_text('{"v": 1}', encoding="utf-8")
    tick(world, T0)
    tick(world, T0 + pd.Timedelta(hours=1))
    first = lv.replay(folder)["entries"][1]["inputs"]["inputs"]
    (tmp_path / "unlocks" / "ARB.json").write_text('{"v": 2}', encoding="utf-8")
    tick(world, T0 + pd.Timedelta(hours=2))
    second = lv.replay(folder)["entries"][2]["inputs"]["inputs"]
    assert first != second and len(list((folder / "inputs").glob("*.gz"))) == 4      # two versions of the file, two lists of the folder


def test_the_status_view_reports_a_stopped_ledger(world):
    folder = three_hours(world)
    late = (T0 + pd.Timedelta(hours=6)).tz_localize(None)
    assert any("has not written for 3 hours" in p for p in L.health(folder, late.tz_localize("UTC")))
    from apex import hl_status
    _, bad = hl_status.check(now=late, shadow=folder.parent / "shadow", exec_dir=folder.parent / "exec", tape=folder.parent / "tape", commit_gb=100, ledger=folder)
    assert any("forward ledger" in p for p in bad)


def test_the_scoreboard_shows_the_ledger_beside_the_records(world):
    folder = three_hours(world)
    from apex import hl_scoreboard as sb
    import apex.fund.ledger as led
    real = led.ROOT
    try:
        led.ROOT = folder
        text = "\n".join(led.board_lines(folder, world[1]))
    finally:
        led.ROOT = real
    assert "Forward ledger" in text and "hl_core" in text and "backtest (12.9% a year" in text and "COLLECTING" in text
    assert "Paper only" in "\n".join(sb.table(world[1]))


def test_the_verifier_needs_nothing_but_the_standard_library():
    tree = ast.parse(Path(lv.__file__).read_text(encoding="utf-8"))
    names = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    names |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    import sys
    assert names <= set(sys.stdlib_module_names) | {"__future__"}


def test_a_dangling_openssl_conf_is_dropped_and_a_real_one_kept(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENSSL_CONF", str(tmp_path / "gone.cnf"))
    assert "OPENSSL_CONF" not in lv.openssl_env()
    real = tmp_path / "openssl.cnf"
    real.write_text("", encoding="utf-8")
    monkeypatch.setenv("OPENSSL_CONF", str(real))
    assert lv.openssl_env()["OPENSSL_CONF"] == str(real)


def test_certifi_roots_are_offered_when_installed():
    import importlib.util
    spec = importlib.util.find_spec("certifi")
    if spec is None:
        pytest.skip("certifi not installed")
    assert any(Path(b).name == "cacert.pem" for b in lv.ca_bundles())


def test_the_tick_fixes_positions_after_the_targets_and_before_the_long_refresh():
    import importlib.util
    spec = importlib.util.spec_from_file_location("hl_tick", Path("scripts/hl_tick.py"))
    tick_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tick_mod)
    order = list(tick_mod.STEPS)
    assert order.index("hl_books") < order.index("stack") < order.index("ledger") < order.index("hl_xyz")


def test_score_net_more_writes_full_stack_bs_positions(tmp_path, monkeypatch):
    from apex import hl_pm, hl_supply
    from apex.fund import hl_shadow as hs
    from tests.test_xyz_shadow import _net_day
    import numpy as np
    d, root, idx = _net_day(tmp_path)
    monkeypatch.setattr(hl_pm, "pm_hype", lambda h, units, borrow: (pd.Series(0.002, index=idx), 0))
    monkeypatch.setattr(hl_supply, "blend_signal", lambda *a, **k: pd.DataFrame(np.random.default_rng(9).normal(size=d["P"].shape), index=idx, columns=d["P"].columns))
    hs.score_net_more(d, pd.DataFrame(index=idx), pd.Series(dtype=float), tmp_path, root)
    t = json.loads((tmp_path / "stack_b_targets.json").read_text(encoding="utf-8"))
    assert t["as_of"] == str(idx[-1].date()) and t["binance_sleeve_perps"] and max(abs(w) for w in t["binance_sleeve_perps"].values()) <= hs.COIN_CAP * 0.5 + 1e-9


# ------------------------------------------------------------------------------------------------ the outside review of 2026-11-07 (lanes/R/REVIEW.md)
def test_review_1_an_unverified_timestamp_is_not_proven_coverage(tmp_path, monkeypatch):
    """reproduce.py: a fabricated, unsigned token with the right hash counted as timely. Read but unverified stays apart, and the check fails."""
    (tmp_path / "anchors").mkdir()
    raw = b"fabricated"
    (tmp_path / "ledger.jsonl").write_bytes(raw + b"\n")
    h = lv.line_hash(raw)
    (tmp_path / "anchors" / "000000.fake.tsr").write_bytes(token(bytes.fromhex(h), T0))
    monkeypatch.setattr(lv, "tsa_signed", lambda *a: None)       # no openssl or no trusted roots on this machine
    a = lv.anchors(tmp_path, [h])
    assert a["covered"] == [None] and a["parsed"][0] is not None
    assert not lv.in_time(a["covered"][0], T0.isoformat())
    assert any("could not be checked" in p for p in lv.coverage_problems(a))
    monkeypatch.setattr(lv, "tsa_signed", lambda *a: False)      # with openssl: the fake is refused
    assert lv.anchors(tmp_path, [h])["covered"] == [None]


def test_review_1_without_openssl_the_verifier_does_not_pass(world, monkeypatch):
    folder = three_hours(world)
    monkeypatch.setattr(lv, "tsa_signed", lambda *a: None)
    assert lv.main([str(folder)]) == 1


def test_review_1_the_scoreboard_does_not_count_unverified_stamps(world, monkeypatch):
    folder = three_hours(world)
    monkeypatch.setattr(lv, "tsa_signed", lambda *a: None)
    text = "\n".join(L.board_lines(folder, world[1]))
    assert "unproven: 3 intervals" in text and "not verified" in text


def _rising(days=85):
    import datetime
    path = []
    for day in range(days):
        t = (datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc) + datetime.timedelta(days=day)).isoformat()
        path.append((t, 10000 * (1.001 ** day), {"cost": 0}))
    return {"registry": {"books": {"hl_core": L.REGISTRY["books"]["hl_core"]}}, "paths": {"hl_core": path}}


def test_review_2_a_record_with_no_timestamps_is_never_a_candidate():
    """reproduce.py: 84 days rising with no coverage at all printed CANDIDATE."""
    text = "\n".join(lv.board(_rising(), {"covered": [None] * 85}))
    assert "CANDIDATE" not in text and "Verdict now (return and Sharpe on proven intervals, drawdown and worst day with unproven losses): UNPROVEN" in text      # all of it unproven (HL_EDGE 95)
    assert "unproven: 84 intervals" in text and "+875.83" in text and "proven: 0 intervals" in text
    assert " hours not time-stamped" not in text


def test_review_2_proven_intervals_alone_make_the_verdict_and_failures_rule_it_out():
    r = _rising()
    covered = [lv.ts(t) + 5 for t, _, _ in r["paths"]["hl_core"]]
    assert "with unproven losses): CANDIDATE" in "\n".join(lv.board(r, {"covered": covered}))      # the verdict line (HL_EDGE 95 wording)
    assert "CANDIDATE" not in "\n".join(lv.board({**r, "problems": ["line 3: does not follow the line before it"]}, {"covered": covered}))
    assert "CANDIDATE" not in "\n".join(lv.board(r, {"covered": covered, "problems": ["000004.digicert.tsr: not a valid time-stamp of line 4"]}))
    half = covered[:40] + [None] * 45
    out = "\n".join(lv.board(r, {"covered": half}))
    assert "CANDIDATE" not in out and "proven: 39 intervals" in out          # under 12 weeks of proven time


def _archived(world, tmp_path):
    folder = world[0]
    (tmp_path / "unlocks").mkdir()
    (tmp_path / "unlocks" / "ARB.json").write_text('{"v": 1}', encoding="utf-8")
    tick(world, T0)
    tick(world, T0 + pd.Timedelta(hours=1))
    assert lv.main([str(folder)]) == 0
    return folder


def test_review_3_a_missing_archived_input_fails(world, tmp_path):
    folder = _archived(world, tmp_path)
    blob = [f for f in (folder / "inputs").glob("*.gz") if not f.name.endswith(".json.gz")][0]
    blob.unlink()
    assert any("missing" in p for p in lv.check_inputs(folder, lv.replay(folder)["entries"])) and lv.main([str(folder)]) == 1


def test_review_3_an_altered_archived_input_fails(world, tmp_path):
    import gzip
    folder = _archived(world, tmp_path)
    blob = [f for f in (folder / "inputs").glob("*.gz") if not f.name.endswith(".json.gz")][0]
    blob.write_bytes(gzip.compress(b'{"v": 99}'))
    assert any("altered" in p for p in lv.check_inputs(folder, lv.replay(folder)["entries"])) and lv.main([str(folder)]) == 1
    blob.write_bytes(b"not gzip")
    assert any("altered" in p for p in lv.check_inputs(folder, lv.replay(folder)["entries"]))
    manifest = [f for f in (folder / "inputs").glob("*.json.gz")][0]
    manifest.unlink()
    assert any("missing" in p for p in lv.check_inputs(folder, lv.replay(folder)["entries"]))


def test_review_4_each_settlement_is_paid_at_its_own_hours_price():
    """The reviewer's case: one unit, a 1 % settlement at 100, the interval closing at 200. The charge is 1, not 2."""
    prev = {"equity": 1000.0, "units": {"BTC": 1.0}, "marks": {"BTC": 100.0}, "applied": {"BTC": 0.1}}
    t0, t1 = "2026-11-08T10:06:30Z", "2026-11-08T13:06:30Z"
    s11, s12 = int(lv.ts("2026-11-08T11:00:00Z") * 1000), int(lv.ts("2026-11-08T12:00:00Z") * 1000)
    inp = {"mids": {"BTC": "200"}, "funding": {"BTC": [[s11, "0.01", "100", "candle"], [s12, "0.01", "150", "candle"]]}}
    out = lv.step(prev, t0, t1, inp, {"BTC": 0.1}, L.REGISTRY, 0.0)
    assert out["funding"] == pytest.approx(-(1 * 100 * 0.01) - (1 * 150 * 0.01))


def test_review_4_the_ledger_prices_settlements_from_the_public_candle(world):
    folder, shadow, venue, _ = world
    tick(world, T0)
    tick(world, T0 + pd.Timedelta(hours=1))                        # BTC bought at 100
    settle = int(lv.ts("2026-11-08T12:00:00Z") * 1000)
    venue.closes = {"BTC": {settle - H: 101.0}}                    # the hour before the 12:00 settlement closed at 101
    venue.mids["BTC"] = 130.0                                      # and the interval ends far higher
    tick(world, T0 + pd.Timedelta(hours=2))
    e = lv.replay(folder)["entries"][2]
    row = e["inputs"]["funding"]["BTC"][0]
    assert row[0] == settle + 3 and float(row[2]) == 101.0 and row[3] == "candle"
    units = lv.replay(folder)["entries"][1]["books"]["hl_core"]["units"]
    btc_part = -units["BTC"] * 101.0 * venue.rate["BTC"]
    rest = sum(-units[c] * float(e["inputs"]["funding"][c][0][2]) * float(e["inputs"]["funding"][c][0][1]) for c in e["inputs"]["funding"] if c != "BTC")
    assert e["books"]["hl_core"]["funding"] == pytest.approx(btc_part + rest)


def test_review_4_the_online_check_compares_payments_not_only_rates(world):
    folder = three_hours(world)
    _, _, venue, _ = world
    entries = lv.replay(folder)["entries"]
    assert lv.check_funding(entries, post=venue) == []
    settle = int(lv.ts("2026-11-08T12:00:00Z") * 1000)
    venue.closes = {"BTC": {settle - H: 77.0}}                     # the public price says otherwise: same rate, different payment
    bad = lv.check_funding(entries, post=venue)
    assert any("BTC" in p and "price" in p for p in bad) and any("funding paid does not match" in p for p in bad)


def test_review_4_the_scoreboard_calls_funding_and_borrow_modelled(world):
    folder = three_hours(world)
    text = "\n".join(L.board_lines(folder, world[1]))
    assert "modelled" in text


def test_missing_funding_response_refuses_new_line_without_rewriting_prefix(world):
    folder, _, venue, outside = world
    tick(world, T0)
    tick(world, T0 + pd.Timedelta(hours=1))
    prefix = (folder / 'ledger.jsonl').read_bytes()
    def missing(body):
        return [] if body['type'] == 'fundingHistory' else venue(body)
    with pytest.raises(ValueError, match='funding'):
        L.run(folder, now=T0 + pd.Timedelta(hours=2), fetch=missing, send=outside)
    assert (folder / 'ledger.jsonl').read_bytes() == prefix


def test_long_funding_gap_pages_all_settlements():
    venue = Venue()
    t0 = T0
    calls = []
    def paged(body):
        r = venue(body)
        if body['type'] == 'fundingHistory':
            calls.append(body['startTime'])
            return r[:500]
        return r
    prev = {'t': str(t0)}
    reg = {'spot_pairs': {}, 'books': {'b': {'kind': 'core'}}, 'band': 0.003}
    book = {'b': {'units': {'BTC': 1.}, 'applied': {'BTC': 0.1}}}
    result = L.gather(prev, reg, {'b': {'body': None}}, t0 + pd.Timedelta(hours=501), paged, book)
    assert len(result['funding']['BTC']) == 501
    assert len(calls) == 2 and calls[1] > calls[0]


def test_empty_funding_inside_same_hour_is_legitimately_zero():
    venue = Venue()
    def empty(body):
        return [] if body['type'] == 'fundingHistory' else venue(body)
    reg = {'spot_pairs': {}, 'books': {'b': {'kind': 'core'}}, 'band': 0.003}
    book = {'b': {'units': {'BTC': 1.}, 'applied': {'BTC': 0.1}}}
    result = L.gather({'t': str(T0)}, reg, {'b': {'body': None}}, T0 + pd.Timedelta(minutes=30), empty, book)
    assert result['funding']['BTC'] == []


def test_status_and_due_never_recover_or_truncate_a_torn_tail(world):
    folder = three_hours(world)
    path = folder / 'ledger.jsonl'
    with path.open('ab') as f:
        f.write(b'{"torn":')
    before = path.read_bytes()
    issues = L.health(folder, T0 + pd.Timedelta(hours=4))
    L.due(folder, T0 + pd.Timedelta(hours=4))
    assert path.read_bytes() == before
    assert any('part-written' in x for x in issues)
    assert not (folder / 'torn').exists()


def test_status_reports_a_ledger_with_only_an_incomplete_genesis(tmp_path):
    folder = tmp_path / 'ledger'
    folder.mkdir()
    path = folder / 'ledger.jsonl'
    path.write_bytes(b'{"unfinished":')
    assert any('part-written' in issue for issue in L.health(folder, T0))
    assert path.read_bytes() == b'{"unfinished":'


def test_repeated_full_funding_page_fails_instead_of_looping():
    t0 = int(T0.timestamp() * 1000)
    first = (t0 // H + 1) * H
    page = [{'time': first + h * H + 3, 'fundingRate': '0.00001'} for h in range(500)]
    with pytest.raises(ValueError, match='non-progressing funding'):
        L.funding_rows('BTC', t0, t0 + 501 * H, lambda body: page)


def test_a_settlement_the_venue_never_published_does_not_stop_the_ledger_for_good():
    """A chain halt leaves an hour with no settlement for ever; only the recent hours may refuse, or every later line would refuse too."""
    t0 = int(T0.timestamp() * 1000)
    halted = (t0 // H + 1) * H                                   # the first hour in the window never settles
    def rows(t1):
        return [{'time': h + 3, 'fundingRate': '0.00001'} for h in range((t0 // H + 1) * H, t1 // H * H + 1, H) if h != halted]
    t1 = halted + 30 * 60_000                                    # 30 min later: may still be a short answer, refused
    with pytest.raises(ValueError, match='incomplete funding'):
        L.funding_rows('BTC', t0, t1, lambda body: rows(t1))
    t1 = halted + 2 * H + 7 * 60_000                             # two hours on and still absent: the venue's record, the line is written
    got = L.funding_rows('BTC', t0, t1, lambda body: rows(t1))
    assert [r['time'] // H * H for r in got] == [halted + H, halted + 2 * H]
    with pytest.raises(ValueError, match='incomplete funding'):  # the newest hour missing still refuses
        L.funding_rows('BTC', t0, t1, lambda body: rows(t1)[:-1])


def test_a_held_coin_with_no_mid_and_no_funding_does_not_stop_the_ledger():
    """A delisted coin keeps its units (no mid, no trade, marked stale by the step); the venue has no settlements for it any more."""
    venue = Venue()
    def delisted(body):
        if body['type'] == 'fundingHistory' and body['coin'] == 'ETH':
            return []
        r = venue(body)
        return {c: v for c, v in r.items() if c != 'ETH'} if body['type'] == 'allMids' else r
    reg = {'spot_pairs': {}, 'books': {'b': {'kind': 'core'}}, 'band': 0.003}
    book = {'b': {'units': {'BTC': 1., 'ETH': -2.}, 'applied': {'BTC': 0.1, 'ETH': -0.1}}}
    result = L.gather({'t': str(T0)}, reg, {'b': {'body': None}}, T0 + pd.Timedelta(hours=3), delisted, book)
    assert result['funding']['ETH'] == [] and len(result['funding']['BTC']) == 3


def test_the_online_check_waits_out_a_rate_limit_and_still_raises_other_errors(monkeypatch):
    import io
    import urllib.error
    calls, slept = [], []
    def http(url, body):
        calls.append(body)
        if len(calls) < 3:
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, io.BytesIO(b""))
        return b'{"ok": 1}'
    monkeypatch.setattr(lv, "_http", http)
    assert lv.info({"type": "x"}, pause=0, sleep=slept.append) == {"ok": 1}
    assert len(calls) == 3 and slept == [0, 30, 0, 60, 0]
    def bad(url, body):
        raise urllib.error.HTTPError(url, 400, "Bad Request", {}, io.BytesIO(b""))
    monkeypatch.setattr(lv, "_http", bad)
    with pytest.raises(urllib.error.HTTPError):
        lv.info({"type": "x"}, pause=0, sleep=slept.append)



def test_a_second_writer_waits_for_the_first_and_the_bare_command_does_not_write(tmp_path):
    import os
    import subprocess
    import sys
    from apex.compact import _try_lock, _unlock
    from apex.fund import ledger as lg
    fd = os.open(tmp_path / ".writer.lock", os.O_RDWR | os.O_CREAT)
    _try_lock(fd)
    try:
        assert lg.run(tmp_path, wait=0.3)["status"].startswith("busy")
        assert not (tmp_path / "ledger.jsonl").exists()
    finally:
        _unlock(fd)
        os.close(fd)
    r = subprocess.run([sys.executable, "-m", "apex.fund.ledger"], capture_output=True, text=True,
                       cwd=Path(__file__).resolve().parents[1])
    assert r.returncode == 2 and "usage" in r.stderr


# ------------------------------------------------------------------------------------------------ task 34: a registry line adds bayes_band
def band_spec(shadow: Path, **over) -> dict:
    spec = {**L.BAYES_BAND_BOOK, "targets": str(shadow / "band_targets.json"), "registered": "2026-11-09",
            "band": {"annual": 0.30, "vol": 0.25, "source": "test"}, "audit_range": [0.05, 0.4]}
    spec.update(over)
    return spec


def band_targets(shadow: Path, legs: dict):
    L.write_band_targets(shadow / "band_targets.json", pd.Timestamp("2026-11-08 12:00"), legs=legs)


def test_task34_an_old_chain_still_verifies_and_has_no_registry_line(world):
    folder = three_hours(world)
    r = lv.replay(folder)
    assert [e["kind"] for e in r["entries"]] == ["genesis", "hour", "hour", "hour"]
    assert r["problems"] == [] and lv.main([str(folder)]) == 0
    assert sorted(r["paths"]) == ["full_stack_b", "hl_core"] and r["paths"]["hl_core"].seqs == [0, 1, 2, 3]
    assert lv.hours_only(r["entries"]) == r["entries"]


def test_task34_a_chain_with_a_registry_line_verifies_and_the_old_books_are_untouched(world, monkeypatch, capsys):
    folder, shadow, venue, outside = world
    codes = iter([{"f": "a"}] * 2 + [{"f": "b"}] * 50)
    monkeypatch.setattr(L, "code_hash", lambda root=Path("."): next(codes))
    assert tick(world, T0)["status"] == "registered"
    assert tick(world, T0 + pd.Timedelta(hours=1))["status"] == "written"
    outside.clock = T0 + pd.Timedelta(hours=1, minutes=40)
    band_targets(shadow, {"BTC": 0.3, "ETH": -0.2})
    got = L.registry_change(folder, {"bayes_band": band_spec(shadow)}, "task 34: bayes_band joins", now=T0 + pd.Timedelta(hours=1, minutes=35), send=outside)
    assert got["status"] == "registered" and got["seq"] == 2 and got["anchors"]["digicert"] == "ok"
    assert tick(world, T0 + pd.Timedelta(hours=2))["status"] == "written"
    band_targets(shadow, {"BTC": 0.3, "ETH": -0.2, "SOL": 0.0})
    assert tick(world, T0 + pd.Timedelta(hours=3))["status"] == "written"
    r = lv.replay(folder)
    a = lv.anchors(folder, r["hashes"])
    assert r["problems"] == [] and a["problems"] == []
    assert [e["kind"] for e in r["entries"]] == ["genesis", "hour", "registry", "hour", "hour"]
    assert set(r["registry"]["books"]) == {"hl_core", "full_stack_b", "bayes_band"}
    band = r["paths"]["bayes_band"]
    assert band[0][0] == r["entries"][2]["t"] and band[0][1] == 10_000.0 and band.seqs == [2, 3, 4]
    assert r["entries"][3]["books"]["bayes_band"]["fills"] and r["entries"][3]["books"]["bayes_band"]["hours"] == pytest.approx(0.4167, abs=1e-3)   # from the registry line, not the hour before
    assert band[1][2]["units"]["BTC"] > 0 > band[1][2]["units"]["ETH"]     # it took its legs on the first hour line after the registry line
    iv = lv.proven(band, a["covered"])
    assert len(iv) == 2 and all(x[4] for x in iv)                      # each interval is proven by its own lines' stamps
    assert len(r["paths"]["hl_core"]) == 4 and lv.proven(r["paths"]["hl_core"], a["covered"])[-1][4]
    assert lv.check_funding(r["entries"], post=venue) == [] and lv.check_prices(r["entries"], r["registry"], post=venue) == []
    assert lv.main([str(folder)]) == 0
    out = capsys.readouterr().out
    assert "changed at lines 2" in out and "bayes_band  registered 2026-11-09" in out and "PASS" in out
    assert not [p for p in L.health(folder, T0 + pd.Timedelta(hours=3))]


def test_task34_a_registry_line_cannot_change_a_registered_book_or_skip_its_band(world):
    folder, shadow, venue, outside = world
    tick(world, T0)
    tick(world, T0 + pd.Timedelta(hours=1))
    before = (folder / "ledger.jsonl").read_bytes()
    now = T0 + pd.Timedelta(hours=1, minutes=40)
    assert L.registry_change(folder, {"hl_core": band_spec(shadow)}, "x", now=now, send=outside)["status"] == "refused"
    assert L.registry_change(folder, {"bayes_band": band_spec(shadow, band={"annual": None, "vol": None})}, "x", now=now, send=outside)["status"] == "refused"
    assert L.BAYES_BAND_BOOK["band"]["annual"] == 0.289 and L.BAYES_BAND_BOOK["band"]["vol"] == 0.271    # filled from reports/bayes_band_231.json (2026-11-20)
    assert L.registry_change(folder, {"bayes_band": band_spec(shadow)}, "x", now=T0, send=outside)["status"] == "refused"       # not after the newest line
    assert (folder / "ledger.jsonl").read_bytes() == before


def test_task34_a_forged_registry_line_fails_the_verifier(world):
    folder = three_hours(world)
    raw = (folder / "ledger.jsonl").read_bytes().split(b"\n")[:-1]
    entries = [json.loads(x) for x in raw]
    fee = json.loads(json.dumps(entries[0]["registry"]["books"]["hl_core"]))
    forged = {"seq": 4, "t": "2026-11-08T14:06:30Z", "prev": lv.line_hash(raw[-1]), "kind": "registry", "reason": "x", "code": {"f": "a"},
              "change": {"add_books": {"hl_core": fee}}}                       # re-registers an old book: the way to change its band
    (folder / "ledger.jsonl").write_bytes(b"\n".join(raw + [lv.dumps(forged)]) + b"\n")
    assert any("already registered" in p for p in lv.replay(folder)["problems"])
    other = {**forged, "change": {"set_fees": {"perp": 0.0}}}
    (folder / "ledger.jsonl").write_bytes(b"\n".join(raw + [lv.dumps(other)]) + b"\n")
    assert any("may only add books" in p for p in lv.replay(folder)["problems"])
    bare = {**forged, "change": {"add_books": {"b2": {"kind": "band"}}}, "code": {}}
    (folder / "ledger.jsonl").write_bytes(b"\n".join(raw + [lv.dumps(bare)]) + b"\n")
    probs = lv.replay(folder)["problems"]
    assert any("code hashes" in p for p in probs) and any("not a complete registration" in p for p in probs)


def test_task34_band_targets_are_legs_as_fractions():
    assert lv.fractions("band", {"legs": {"BTC": 0.05, "ETH": 0.0, "SOL": -0.02}}) == {"BTC": 0.05, "SOL": -0.02}
    assert lv.fractions("band", None) == {} and lv.fractions("band", {"legs": {}}) == {}
