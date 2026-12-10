import json

from apex.app import liquidation_shadow_data as data
from scripts import liquidation_shadow_adapter as adapter


def row(**fields):
    return {"v": 1, "id": "test-1", "at_ms": 1760000000000,
            "bot": "aave", "chain": "8453", **fields}


def put(root, name, *rows):
    folder = root / data.LEDGER
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.jsonl").write_text(
        "".join((item if isinstance(item, str) else json.dumps(item)) + "\n" for item in rows),
        encoding="utf-8",
    )


def test_missing(tmp_path):
    snap = data.snapshot(tmp_path)
    assert snap["scans"] == snap["opportunities"] == snap["pnl"] == []
    assert snap["capture"] is None
    assert snap["invalid_rows"] == 0


def test_strict_validation_tail_and_address_mask(tmp_path, monkeypatch):
    address = "0x" + "1234567890" * 4
    monkeypatch.setattr(data, "TAIL_BYTES", 512)
    put(tmp_path, "scans", "x" * 800, "{", row(id="good", block="50", scanned=0))
    put(tmp_path, "opportunities", row(borrower=address, net_usd="1.15"), row(id="bad", net_usd=1.15))
    snap = data.snapshot(tmp_path, viewer=True)
    assert snap["truncated"]
    assert snap["invalid_rows"] == 2
    assert snap["scans"][0]["scanned"] == 0
    assert snap["opportunities"][0]["borrower"] == "0x\u20267890"
    assert address not in json.dumps(snap)


def test_totals_dedupe_and_capture(tmp_path):
    put(tmp_path, "opportunities",
        row(net_usd="12345678901234567890.00001"),
        row(net_usd="12345678901234567890.00001"),
        row(id="test-2", bot="atlas", net_usd="-0.00002"))
    put(tmp_path, "outcomes", row(id="coverage", actual=4, detected=1,
                                 window_start_ms=1759999999000, window_end_ms=1760000000000))
    snap = data.snapshot(tmp_path)
    assert snap["totals"]["total"] == "12345678901234567889.99999"
    assert len(snap["pnl"]) == 2
    assert snap["capture"]["actual"] == 4


def test_inflight_line_is_ignored(tmp_path):
    put(tmp_path, "scans", row(block="50"))
    path = tmp_path / data.LEDGER / "scans.jsonl"
    with path.open("a", encoding="utf-8") as file:
        file.write('{"partial":')
    assert data.snapshot(tmp_path)["invalid_rows"] == 0


def test_adapter_keeps_scans_auctions_and_verified_decisions_distinct(tmp_path):
    capture = tmp_path / "capture"
    capture.mkdir()
    base = capture / "base-paged"
    base.mkdir()
    (base / "verified-scan.json").write_text(json.dumps({
        "at": "2025-10-09T08:53:20Z", "providers": 2, "block": "50", "scanned": 12,
        "unreadable": 1, "liquidatableCount": 1, "candidates": [{"incentiveUsdMicro": "1000000"}],
    }), encoding="utf-8")
    (capture / "atlas_svr_shadow.jsonl").write_text(json.dumps({
        "ev": "auction", "ok": True, "auctionId": "auction-1", "chainId": 8453,
        "recvMs": 1760000000000, "deadline": "51",
    }) + "\n", encoding="utf-8")
    keeper = tmp_path / "paper" / "keepers_evm"
    keeper.mkdir(parents=True)
    status = {"mode": "DRY_RUN_SIMULATION_ONLY", "updatedUtc": "2025-10-09T08:53:21Z",
              "aaveV3Discovery": {"liveBroadcastCapable": False, "chains": [
                  {"status": "OK", "chainId": 1, "block": "100", "scanned": 3, "providers": 2,
                   "index": {"status": "DISCOVERY_BEHIND"}},
              ]}}
    (keeper / "keeper_status.json").write_text(json.dumps(status), encoding="utf-8")
    target = tmp_path / data.LEDGER
    adapter.convert(keeper.parent, capture, target)
    adapter.convert(keeper.parent, capture, target)
    snap = data.snapshot(tmp_path)
    assert len(snap["scans"]) == 3
    assert not snap["opportunities"] and not snap["totals"] and snap["capture"] is None
    auction = next(r for r in snap["scans"] if r["bot"] == "atlas")
    assert "block" not in auction
    assert snap["scans"][0]["refusals"] == ["DISCOVERY_BEHIND"]
    assert snap["scans"][0]["agreement"] is True

    (capture / "opportunities.jsonl").write_text(json.dumps(row(net_usd="1.25")) + "\n", encoding="utf-8")
    adapter.convert(keeper.parent, capture, target)
    assert data.snapshot(tmp_path)["totals"]["total"] == "1.25"


def test_scan_schema_v2_detail_fields_only_on_v2_hints_and_auctions():
    control = "0x" + "ab" * 20
    auction = row(bot="atlas", event="auction", dapp_control=control, source_id="a-1",
                  deadline_block="51", receipt_lag_ms=12446, parsed=True)
    assert not data.validate("scans", auction)  # v1 never carried detail fields.
    assert data.validate("scans", {**auction, "v": 2})
    assert not data.validate("scans", {**auction, "v": 2, "event": "scan", "scanned": 1})
    assert not data.validate("scans", {**auction, "v": 2, "deadline_block": 51})
    assert not data.validate("opportunities", row(v=2, net_usd="1"))
    assert data.validate("scans", row(event="scan", scanned=3))  # v1 rows stay readable.


def test_adapter_carries_real_atlas_and_svr_detail(tmp_path):
    capture = tmp_path / "capture"
    (capture / "svr_shadow").mkdir(parents=True)
    (capture / "atlas_svr_shadow.jsonl").write_text(json.dumps({
        "ev": "auction", "ok": True, "auctionId": "252dff4a-d987-4d51-a625-3d94a8a45849", "chainId": 42161,
        "control": "0xe15bba987c002ecc3586e81244517877d294d291",
        "aggregator": "0xa5e1a36938769cbd5a26f5e19d8fcb379f597c83", "deadline": "531736863",
        "reportTimestamp": 1796823094, "recvMs": 1796823106446,
    }) + "\n", encoding="utf-8")
    (capture / "svr_shadow" / "triggers.jsonl").write_text(json.dumps({
        "kind": "svr_oracle_update", "chainId": 1, "hintHash": "0x" + "28" * 32, "feed": "link-usd-shared-svr",
        "pair": "LINK/USD", "stateBlock": 26592940, "blockTarget": {"block": 26592941, "maxBlock": 26592944},
        "observationsTimestamp": 1796823057, "receivedAtMs": 1796823074496, "decodeMs": 0.09,
    }) + "\n", encoding="utf-8")
    target = tmp_path / data.LEDGER
    adapter.convert(tmp_path / "paper", capture, target)
    scans = data.read_rows(target, "scans")[0]
    atlas = next(r for r in scans if r["bot"] == "atlas")
    hint = next(r for r in scans if r["bot"] == "svr")
    assert atlas["v"] == hint["v"] == 2
    assert atlas["dapp_control"] == "0xe15bba987c002ecc3586e81244517877d294d291"
    assert (atlas["deadline_block"], atlas["receipt_lag_ms"], atlas["parsed"]) == ("531736863", 12446, True)
    assert atlas["source_id"] == "252dff4a-d987-4d51-a625-3d94a8a45849"
    assert "feed" not in atlas and "pair" not in atlas and "block" not in atlas  # Never invented.
    assert (hint["feed"], hint["pair"], hint["block"]) == ("link-usd-shared-svr", "LINK/USD", "26592940")
    assert (hint["target_block"], hint["max_target_block"], hint["latency_ms"]) == ("26592941", "26592944", "0.090")
    assert hint["receipt_lag_ms"] == 17496


def test_bursts_group_before_display_limit_and_every_bot_keeps_rows(tmp_path):
    rows = [row(id=f"scan-{chain}", at_ms=1760000000000 + i, chain=chain, event="scan", scanned=10 * (i + 1),
                liquidatable=i)
            for i, chain in enumerate(("1", "8453"))]
    rows.append(row(id="scan-1-old", at_ms=1759999999000, chain="1", event="scan", scanned=999, liquidatable=9))
    rows.append(row(id="compound", bot="compound", chain="1", at_ms=1760000000005, event="scan", scanned=4))
    rows += [{**row(id=f"atlas-{i}", bot="atlas", chain=("8453", "42161")[i % 2], at_ms=1760000001000 + i,
                    event="auction", source_id=f"a-{i}"), "v": 2} for i in range(200)]
    rows.append(row(id="svr-1", bot="svr", chain="1", at_ms=1760000002000, event="hint"))
    put(tmp_path, "scans", *rows)
    snap = data.snapshot(tmp_path)
    groups = snap["screening_groups"]
    assert groups[0]["bot"] == "svr" and groups[0]["count"] == 1
    burst = groups[1]
    assert (burst["bot"], burst["event"], burst["count"]) == ("atlas", "auction", 200)
    assert sorted(burst["chains"]) == ["42161", "8453"] and len(burst["rows"]) == data.GROUP_ROWS
    assert burst["last_ms"] == 1760000001199 and burst["first_ms"] == 1760000001000
    assert burst["rows"][0]["source_id"] == "a-199" and burst["key"] == "atlas-0"
    assert {g["bot"] for g in groups} == {"svr", "atlas", "aave", "compound"}
    totals = snap["screening_totals"]
    # Latest per lender and chain: Aave 1 (10), Aave 8453 (20), Compound 1 (4). Not the older 999.
    assert (totals["scanned"], totals["liquidatable"], totals["lender_chains"]) == (34, 1, 3)
    assert (totals["scans"], totals["auctions"], totals["hints"], totals["would_take"]) == (4, 200, 1, 0)
    assert snap["v"] == 2


def test_group_floor_per_bot_survives_a_long_scan_stream(tmp_path):
    rows = [row(id="morpho-old", bot="morpho", chain="1", at_ms=1750000000000, event="scan", scanned=1)]
    rows += [row(id=f"s{i}", chain=("1", "8453")[i % 2], at_ms=1760000000000 + i, event="scan", scanned=i)
             for i in range(150)]
    put(tmp_path, "scans", *rows)
    groups = data.snapshot(tmp_path)["screening_groups"]
    assert sum(g["bot"] == "aave" for g in groups) == data.DISPLAY_ROWS
    assert [g["bot"] for g in groups].count("morpho") == 1


def test_counters_stay_absent_without_measurements(tmp_path):
    put(tmp_path, "scans", row(event="refusal", refusals=["CHAIN_NOT_PINNED"]))
    totals = data.snapshot(tmp_path)["screening_totals"]
    assert totals["scanned"] is None and totals["liquidatable"] is None and totals["scans"] == 0
