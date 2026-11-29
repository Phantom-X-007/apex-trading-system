import hashlib
import json
from datetime import date, datetime, timezone

import pandas as pd
import pytest

from apex import hl_pm, idea_mill, registry
from apex.desk.llm import LLMReply
from apex.fund import hl_shadow


def test_family_views_keep_archives_available():
    for canonical, archived, select in (
        (hl_pm.CANONICAL_PM_VARIANTS, hl_pm.ARCHIVED_NOISY_PM_VARIANTS, hl_pm.select_pm_variants),
        (hl_shadow.CANONICAL_FULL_STACK_VARIANTS, hl_shadow.ARCHIVED_NOISY_FULL_STACK_VARIANTS,
         hl_shadow.select_full_stack_variants),
    ):
        assert 1 <= len(canonical) <= 2
        assert archived and not canonical & archived
        rows = dict.fromkeys(canonical | archived | {"unrelated"}, {"verdict": "recorded"})
        assert set(select(rows)) == canonical | archived
        assert set(select(rows, canonical_only=True)) == canonical


def test_registry_describes_s07_calibration_as_paper():
    for name in ("stack_dyn", "stack_combo"):
        evidence = next(part.evidence for part in registry.REGISTRY if part.name == name)
        assert all(text in evidence for text in ("S07", "S13", "<5%", "stack_admission_calibrator"))


@pytest.mark.parametrize("name", [
    "roc_reset", "buy_the_breakers", "lead_lag_maker_c243", "hour_season", "traffic_density",
    "higher_moments", "tick_size_widen", "delist_last_minutes", "directional_binance_spot_basis",
])
def test_closed_registry_rejects_new_ideas(name):
    assert idea_mill.screen({**dict.fromkeys(idea_mill.REQUIRED, "x"), "name": name}, [])


def test_mill_annotates_routed_idea_and_rescreens_old_queue():
    proposal = {**dict.fromkeys(idea_mill.REQUIRED, "x"), "name": "upbit_settle"}

    class Fake:
        def complete(self, *_):
            return LLMReply(json.dumps([proposal]), "fake", "model", {})

    out = idea_mill.mill(Fake(), lenses=["mechanism"], tried=[])
    assert out["queue"][0]["target_desk"] == "H13"
    old = {**proposal, "name": "volume_jam"}
    out = idea_mill.tandem(Fake(), {"queue": [old]}, n_breed=0, tried=[])
    assert not out["queue"] and out["rejected"][0]["name"] == "volume_jam"


def test_kimchi_uses_matching_closed_utc_hour_and_verifiable_outputs(tmp_path):
    from apex import venue_measurement_recorders as venues

    now = datetime(2026, 11, 29, 12, 5, tzinfo=timezone.utc)
    hour = int(now.timestamp()) // 3600 * 3600 - 3600
    responses = {
        venues.UPBIT_HOURLY: [{"market": "KRW-BTC", "unit": 60,
                              "candle_date_time_utc": "2026-11-29T11:00:00", "trade_price": "150000000"}],
        venues.BTC_USDT_HOURLY: [[hour, "99000", "101000", "99000", "100000", "1"]],
        venues.USDT_USD_HOURLY: [[hour, "0.99", "1", "1", "1", "100"]],
        venues.USDKRW_DAILY: {"base": "USD", "date": "2026-11-27", "rates": {"KRW": "1400"}},
    }
    fetch = lambda url, *_: responses[url.split("?")[0]]
    recorder = venues.KimchiPremiumRecorder(tmp_path, fetch)
    result = recorder.record(now)
    assert result["premium_bp"].startswith("714.285714")
    manifest = json.loads((tmp_path / "kimchi_arb_upbit.manifest.json").read_text())
    for name, digest in manifest["files"].items():
        assert hashlib.sha256((tmp_path / name).read_bytes()).hexdigest() == digest
    with pytest.raises(venues.MeasurementError):
        recorder.record(now.replace(hour=13))
    assert manifest == json.loads((tmp_path / "kimchi_arb_upbit.manifest.json").read_text())


def test_peg_episode_is_persistent_and_ends_on_recovery(tmp_path):
    from apex import venue_measurement_recorders as venues

    now_ms = 1795953600000
    tick_ms = now_ms
    px = "0.96"

    def fetch(url, body):
        assert url == venues.HL_INFO
        if body["type"] == "spotMeta":
            return {"tokens": [{"index": 7, "name": "USDT0"}, {"index": 0, "name": "USDC"}],
                    "universe": [{"index": 99, "tokens": [7, 0], "name": "@99"}]}
        assert body == {"type": "l2Book", "coin": "@99"}
        return {"coin": "@99", "time": tick_ms,
                "levels": [[{"px": px, "sz": "1"}], [{"px": px, "sz": "1"}]]}

    def record():
        return venues.HlStablePegRecorder(tmp_path, fetch).record(
            datetime.fromtimestamp(tick_ms / 1000, tz=timezone.utc)
        )

    assert record()["episodes"][0]["status"] == "open"
    tick_ms += 60_000
    record()
    tick_ms += 60_000
    px = "0.97"
    episode, = record()["episodes"]
    assert episode["duration_ms"] == 120_000 and episode["status"] == "recovered"
    assert len(record()["episodes"]) == 1


def test_catalog_uses_distinct_dated_events_and_is_order_independent(tmp_path):
    from apex import venue_measurement_recorders as venues

    events = [{"announced_on": f"2026-10-{i + 1:02d}", "old_token": f"A{i}", "new_token": f"B{i}",
               "source_url": f"https://www.binance.com/en/support/announcement/detail/{i:032x}"}
              for i in range(10)]
    catalog = venues.TokenMigrationCatalog(tmp_path)
    today = date(2026, 11, 29)
    assert not catalog.record(events[:9] * 2, today)["ready"]
    result = catalog.record(events, today)
    assert result["ready"] and result == catalog.record(reversed(events), today)


def test_audit_dates_and_dry_run_leave_state_untouched(tmp_path, capsys):
    from scripts import run_zero_blocker_shadows as launch

    shadow = tmp_path / "state/fund/hl_shadow"
    shadow.mkdir(parents=True)
    ledger = shadow / "rotation_calm_daily.parquet"
    pd.DataFrame({"net": [-0.1225]}, index=pd.to_datetime(["2026-11-20"])).to_parquet(ledger)
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    now = datetime(2026, 11, 29, tzinfo=timezone.utc)
    launch.main(["--dry-run", "--audit-dates"], root=tmp_path, now=now)
    result = json.loads(capsys.readouterr().out)
    assert result["dates"]["deposit_gate_premium"]["days_remaining"] == 10
    audit = result["dates"]["rotation_calm"]
    assert audit["status"] == "anomaly_present"
    assert "python -m apex.fund.hl_shadow --restate-rotation-calm" in audit["owner_restatement_command"]
    assert before == {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}


def test_o2_uses_fresh_public_cohort_and_keeps_wallets_out_of_snapshot(tmp_path):
    from apex.liq_desk.cascade_and_radar import verify_liq_desk_snapshot
    from scripts import run_zero_blocker_shadows as launch

    now = datetime(2026, 11, 29, 12, 5, tzinfo=timezone.utc)
    now_ms = int(now.timestamp() * 1000)
    end = now_ms // 3_600_000 * 3_600_000
    wallet = "0x" + "0123456789" * 4
    wallet_path = launch.wallet_book.snap_path(tmp_path, pd.Timestamp("2026-11-29 12:00"))
    wallet_path.parent.mkdir(parents=True)
    pd.DataFrame({"wallet": [wallet], "av": [1000]}).to_parquet(wallet_path)

    def post(body):
        match body["type"]:
            case "clearinghouseState":
                assert body["user"] == wallet
                return {"time": now_ms - 200, "assetPositions": [{"position": {
                    "coin": "HYPE", "szi": "100", "positionValue": "3000", "entryPx": "35",
                    "liquidationPx": "29", "leverage": {"value": 5},
                }}]}
            case "metaAndAssetCtxs":
                return [{"universe": [{"name": "HYPE"}]}, [{"markPx": "30", "openInterest": "100000"}]]
            case "l2Book":
                return {"coin": "HYPE", "time": now_ms - 100, "levels": [
                    [{"px": "29.9", "sz": "100"}, {"px": "29", "sz": "50"}],
                    [{"px": "30.1", "sz": "150"}, {"px": "31", "sz": "50"}],
                ]}
            case "candleSnapshot":
                return [{"s": "HYPE", "i": "1h", "t": end - 3_600_000, "T": end - 1, "v": "1000", "c": "30.4"}]
            case _:
                pytest.fail("Unexpected public request")

    out = tmp_path / "out"
    result = launch.record_o2(tmp_path, out, post=post, clock=lambda: now)
    assert result["status"] == "ok" and result["positions"] == 1
    report = next((out / "o2").glob("*.json")).read_text()
    assert wallet not in report and verify_liq_desk_snapshot(json.loads(report)["snapshot"])


def test_once_keeps_other_steps_running_when_one_recorder_fails(tmp_path, monkeypatch, capsys):
    from scripts import run_zero_blocker_shadows as launch

    def fail(*args, **kwargs):
        raise ValueError("invalid response with private details")

    monkeypatch.setattr(launch.copy_book, "vet", fail)
    monkeypatch.setattr(launch.whale_exit, "tick", lambda *_: {"legs": "ok"})
    monkeypatch.setattr(launch, "record_o2", lambda *_: {"status": "ok"})
    monkeypatch.setattr(launch.live_recorders_suite, "run_master_recorders",
                        lambda **_: {"all_ok": True, "succeeded": ["r1", "i2", "g2"],
                                     "degraded": [], "suite_sha256": "x"})
    monkeypatch.setattr(launch.KimchiPremiumRecorder, "record",
                        lambda _: {"hour_utc": "sample", "premium_bp": "200"})
    monkeypatch.setattr(launch.HlStablePegRecorder, "record", lambda _: {"mid": "1", "episodes": []})
    now = datetime(2026, 11, 29, 12, 5, tzinfo=timezone.utc)
    assert launch.main(["--once"], root=tmp_path, now=now) == 1
    output = capsys.readouterr().out
    recorders = json.loads(output)["recorders"]
    assert "private details" not in output
    assert recorders["copy_book"]["status"] == "degraded"
    assert recorders["stable_peg"]["status"] == "ok"
    assert recorders["token_migration"]["status"] == "waiting"
    assert not (tmp_path / "state/mainnet").exists()
