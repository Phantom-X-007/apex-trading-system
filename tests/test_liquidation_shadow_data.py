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
