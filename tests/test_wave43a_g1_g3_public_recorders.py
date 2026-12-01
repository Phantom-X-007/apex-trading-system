"""Wave 43-A tests: G1 AI Data-Center STAC Thermal Catalog & G3 Public Grid Queue Recorder (Pure Lane A)."""
from __future__ import annotations

import ast
from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
from urllib.error import HTTPError

import pytest

from apex import live_recorders_suite as suite
from apex.ground_truth import g1_g3_public_recorders as g1g3
from apex.ground_truth import thermal_and_onchain as gto
from apex.prediction_weather_live_edge import _assert_viewer_safe

NOW = g1g3.SAMPLE_DECISION_TS_MS  # 2026-11-29T00:00:00Z
HOUR = 3_600_000
DAY = 24 * HOUR


def _assert_zero_float_and_viewer_safe(doc: dict) -> str:
    raw = json.dumps(doc, allow_nan=False)
    json.loads(raw, parse_float=lambda tok: pytest.fail(f"Raw float on wire: {tok!r}"))
    _assert_viewer_safe(doc)
    assert "https://" not in raw
    assert "http://" not in raw
    assert "0x" not in raw
    assert "C:\\Users" not in raw and "/Users/" not in raw
    return raw


def _make_stac_fc(
    *,
    scene_id: str,
    acq_ts_ms: int,
    pub_ts_ms: int,
    platform: str = "landsat-9",
    cloud_cover: str = "5.25",
    sun_elev: str = "39.4",
    has_lwir11: bool = True,
    roof_delta_t_c: str | None = None,
    heat_footprint_pct: str | None = None,
    s2_score: str | None = None,
    extra_features: list[dict] | None = None,
) -> dict:
    props: dict = {
        "datetime": g1g3._ms_to_iso_utc(acq_ts_ms),
        "created": g1g3._ms_to_iso_utc(pub_ts_ms),
        "platform": platform,
        "eo:cloud_cover": cloud_cover,
        "view:sun_elevation": sun_elev,
        "view:sun_azimuth": "158.1",
        "view:off_nadir": "0",
        "landsat:wrs_path": "029",
        "landsat:wrs_row": "038",
        "landsat:correction": "L2SP",
        "landsat:collection_category": "T1",
    }
    if roof_delta_t_c is not None:
        props["apex:roof_delta_t_c"] = roof_delta_t_c
    if heat_footprint_pct is not None:
        props["apex:heat_footprint_pct"] = heat_footprint_pct
    if s2_score is not None:
        props["apex:sentinel2_construction_score"] = s2_score

    assets: dict = {}
    if has_lwir11:
        # Deliberately include an upstream external URL & 0x string to verify scrubbing!
        assets["lwir11"] = {
            "href": "https://landsateuwest.blob.core.windows.net/landsat-c2/lwir11.tif?sig=0x" + "a" * 40,
            "type": "image/tiff; application=geotiff",
        }
    feats = [{"id": scene_id, "properties": props, "assets": assets}]
    if extra_features:
        feats.extend(extra_features)
    return {"type": "FeatureCollection", "features": feats}


def _mock_ercot_json(now_ms: int = NOW) -> dict:
    report_ts = g1g3._ms_to_iso_utc(now_ms - 3 * DAY)
    return {
        "generated_at": report_ts,
        "site": "https://www.ercotqueue.com",  # Untrusted upstream URL must NEVER leak!
        "projects": [
            {
                "inr": "24INR0010",
                "name": "Abilene AI Power Substation A",
                "developer": "Crusoe Partner https://evil.example C:\\Users\\leak\\doc 0x" + "b" * 40,
                "county": "Taylor",
                "state": "TX",
                "capacity_mw": "400",
                "status_raw": "SS Completed, FIS Completed, IA",
                "funnel_stage": "5_commissioned",
                "is_commissioned": True,
                "has_ia": True,
                "fis_complete": True,
                "cod_delayed": False,
                "projected_cod": "2027-06-01",
                "milestones": {
                    "screening_started": "2024-02-01",
                    "ia_signed": "2025-05-15",
                    "approved_energization": "2026-10-10",
                    "construction_end": "2028-04-01",  # Future planned schedule date is valid!
                },
            },
            {
                "inr": "25INR0022",
                "name": "Childress Substation Expansion",
                "developer": "Grid Partner LLC",
                "county": "Childress",
                "state": "TX",
                "capacity_mw": "350",
                "status_raw": "SS Completed, FIS Started, No IA",
                "funnel_stage": "1_no_ia",
                "is_commissioned": False,
                "has_ia": False,
                "fis_complete": False,
                "cod_delayed": True,
                "substation_delay": True,
                "notes": "Transformer lead time and substation upgrade delay",
                "projected_cod": "2028-01-15",
                "milestones": {"screening_started": "2025-01-20"},
            },
            {
                "inr": "25INR0099",
                "name": "Denton HPC Feed",
                "developer": "North TX Power",
                "county": "Denton",
                "state": "TX",
                "capacity_mw": "300",
                "status_raw": "SS Completed, FIS Completed, IA",
                "funnel_stage": "3_ia_fis_complete",
                "is_commissioned": False,
                "has_ia": True,
                "fis_complete": True,
                "cod_delayed": False,
                "milestones": {"ia_signed": "2026-06-01"},
            },
            {
                # ERCOT wind repower negative MW de-rate should be cleanly excluded from additions
                "inr": "18INR0064",
                "name": "Silver Star repower",
                "developer": "Wind Co",
                "county": "Eastland",
                "state": "TX",
                "capacity_mw": "-7.2",
                "status_raw": "SS Completed, FIS Completed, IA",
                "milestones": {"ia_signed": "2020-01-10"},
            },
            {
                "inr": "23INR0777",
                "name": "Cancelled Solar",
                "developer": "Sun Co",
                "county": "Pecos",
                "state": "TX",
                "capacity_mw": "200",
                "status_raw": "Withdrawn",
                "milestones": {"screening_started": "2023-03-01"},
            },
        ],
    }


def _mock_pjm_csv() -> str:
    return "\n".join([
        "Queue Number,State,County,Status,MFO,Queue Date,Original In-Service Date,Revised In-Service Date,Notes",
        "AF2-101,VA,Loudoun,Suspended - Delay,850,2026-08-10,2026-12-01,2027-09-01,Substation delay backlog",
        "AF2-202,OH,Franklin,In Service,450,2026-09-05,2026-10-01,2026-10-01,Energized data center substation",
        "AF2-303,VA,Mecklenburg,Engineering and Procurement,600,2026-10-12,2027-03-01,2027-03-01,ISA executed",
        "AF2-404,IN,St. Joseph,Facilities Study,1200,2026-07-01,2027-11-01,2027-11-01,Hyperscale large load",
    ])


def _mock_eia_json(now_ms: int = NOW) -> dict:
    return {
        "generated_at": g1g3._ms_to_iso_utc(now_ms - 5 * DAY),
        "records": [
            {
                "project_id": "EIA-MISO-001",
                "iso": "MISO",
                "state": "WI",
                "county": "Racine",
                "capacity_mw": "600",
                "queue_status": "ENERGIZED",
                "large_load": True,
                "filing_date": "2026-11-10",
            },
            {
                "project_id": "EIA-SERC-002",
                "iso": "SERC",
                "state": "TN",
                "county": "Shelby",
                "capacity_mw": "300",
                "queue_status": "ENERGIZED",
                "large_load": True,
                "filing_date": "2026-11-15",
            },
        ],
    }


# ---------------------------------------------------------------------------
# 1. Curated 24-Site Catalog Integrity & Pure Lane A Safety
# ---------------------------------------------------------------------------


def test_catalog_24_sites_integrity_tickers_isos_cooling_and_decimals():
    sites = g1g3.G1_AI_DATACENTER_SITES
    assert len(sites) == 24
    summary = g1g3.validate_catalog(sites)
    assert summary["site_count"] == 24
    assert set(summary["issuers"]) == g1g3.EXPECTED_CATALOG_TICKERS
    assert set(summary["iso_regions"]) == g1g3.VALID_CATALOG_ISOS
    assert set(summary["cooling_architectures"]) == g1g3.VALID_COOLING_ARCHITECTURES

    expected_cities = {
        "Abilene", "Memphis", "Rayville", "Prineville", "Mount Pleasant",
        "New Carlisle", "Boardman", "Council Bluffs", "The Dalles", "Childress",
        "Ellendale", "Barker", "Ashburn", "Columbus", "Mesa", "Denton",
        "Altoona", "West Des Moines", "Goodyear", "Cheyenne", "Pryor",
        "Quincy", "Midlothian", "Boydton",
    }
    assert {s.city for s in sites} == expected_cities
    assert len({s.site_id for s in sites}) == 24

    for spec in sites:
        assert isinstance(spec.lat, Decimal) and isinstance(spec.lon, Decimal)
        assert isinstance(spec.planned_mw, Decimal) and spec.planned_mw > 0
        assert isinstance(spec.energized_mw, Decimal) and Decimal("0") <= spec.energized_mw <= spec.planned_mw
        min_lon, min_lat, max_lon, max_lat = spec.bbox
        assert all(isinstance(v, Decimal) for v in spec.bbox)
        assert Decimal("-180") <= min_lon < spec.lon < max_lon <= Decimal("180")
        assert Decimal("-90") <= min_lat < spec.lat < max_lat <= Decimal("90")
        dc = spec.to_datacenter_site(NOW)
        assert isinstance(dc, gto.DataCenterSite)
        assert dc.site_id == spec.site_id
        assert g1g3._to_scoring_iso(spec.iso_region) in gto._VALID_ISOS

    # Scoring all 24 catalog sites directly succeeds (site_count == 24, never 0!)
    dc_sites = [s.to_datacenter_site(NOW) for s in sites]
    scored = gto.score_g1_datacenter_thermal(dc_sites, [], NOW)
    assert scored["site_count"] == 24
    assert set(scored["issuer_signals"]) == g1g3.EXPECTED_CATALOG_TICKERS


def test_catalog_rejects_bad_bbox_and_floats():
    bad = g1g3.G1_AI_DATACENTER_SITES[0].to_dict()
    bad["lat"] = 32.515  # raw float forbidden!
    with pytest.raises(gto.GroundTruthValidationError):
        g1g3.validate_catalog([bad])

    bad2 = g1g3.G1_AI_DATACENTER_SITES[0].to_dict()
    bad2["bbox"] = [Decimal("-99.70"), Decimal("32.48"), Decimal("-99.78"), Decimal("32.54")]  # inverted lon
    with pytest.raises(gto.GroundTruthValidationError):
        g1g3.validate_catalog([bad2])


def test_module_lane_a_flags_and_zero_live_imports():
    assert g1g3.PAPER_SHADOW_ONLY is True
    assert g1g3.LIVE_ORDER_CAPABLE is False
    assert g1g3.READ_ONLY_PUBLIC_DATA is True
    assert g1g3.EXECUTION_MODE == "PAPER_SHADOW_ONLY"

    src = Path(g1g3.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("apex.live")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("apex.live")


# ---------------------------------------------------------------------------
# 2. STAC Landsat-8/9 C2 L2 Thermal Scene Adapter
# ---------------------------------------------------------------------------


def test_stac_query_parses_landsat_filters_clouds_and_strips_urls():
    seen_requests = []
    abilene = g1g3.get_site_by_id("g1_abilene_tx_stargate")
    assert abilene is not None

    def transport(url, params, timeout_s):
        seen_requests.append((url, params, timeout_s))
        assert url == g1g3.PLANETARY_COMPUTER_STAC_SEARCH_URL
        assert params["collections"] == ["landsat-c2-l2"]
        assert params["query"]["eo:cloud_cover"]["lte"] == Decimal("25")
        return _make_stac_fc(
            scene_id="LC09_L2SP_029038_20261124_02_T1",
            acq_ts_ms=NOW - 5 * DAY,
            pub_ts_ms=NOW - 4 * DAY,
            platform="landsat-9",
            cloud_cover="3.75",
            sun_elev="37.25",
            has_lwir11=True,
            roof_delta_t_c="8.8",
            heat_footprint_pct="0.90",
            s2_score="0.92",
            extra_features=[
                # Cloudy scene > 25% should be filtered out
                {
                    "id": "LC09_CLOUDY_REJECTED",
                    "properties": {
                        "datetime": g1g3._ms_to_iso_utc(NOW - 2 * DAY),
                        "created": g1g3._ms_to_iso_utc(NOW - DAY),
                        "platform": "landsat-9",
                        "eo:cloud_cover": "42.0",
                    },
                    "assets": {"lwir11": {"href": "https://example.invalid/x.tif"}},
                },
                # Non-Landsat-8/9 platform should be filtered out
                {
                    "id": "LT05_OLD_PLATFORM",
                    "properties": {
                        "datetime": g1g3._ms_to_iso_utc(NOW - 3 * DAY),
                        "created": g1g3._ms_to_iso_utc(NOW - 2 * DAY),
                        "platform": "landsat-5",
                        "eo:cloud_cover": "1.0",
                    },
                    "assets": {},
                },
            ],
        )

    res = g1g3.query_g1_stac_thermal_scenes([abilene], decision_ts_ms=NOW, transport=transport)
    assert len(seen_requests) == 1
    assert res["total_scenes"] == 1
    assert res["lwir11_ready_scenes"] == 1
    assert res["measured_thermal_observations_count"] == 1
    site_res = res["by_site"][abilene.site_id]
    assert site_res["cloud_filtered_count"] == 1
    assert site_res["platform_filtered_count"] == 1
    assert site_res["latest_lwir11_available"] is True
    assert site_res["scenes"][0]["sensor"] == "LANDSAT_9_TIRS"
    assert site_res["scenes"][0]["cloud_cover_unit"] == Decimal("0.037500")
    # External URLs from assets.lwir11.href must NEVER appear in parsed scene metadata
    assert "https://" not in json.dumps(suite._canonicalize(site_res))
    assert "0x" not in json.dumps(suite._canonicalize(site_res))

    obs = res["thermal_observations"][0]
    assert isinstance(obs, gto.SatelliteThermalObservation)
    assert obs.sensor == "LANDSAT_9_TIRS"
    assert obs.roof_delta_t_c == Decimal("8.8")
    assert obs.cloud_cover_pct == Decimal("0.037500")


def test_stac_empty_feature_collection_is_honest_no_clear_scenes():
    site = g1g3.get_site_by_id("g1_quincy_wa_msft")
    parsed = g1g3.parse_stac_thermal_feature_collection(
        {"type": "FeatureCollection", "features": []},
        site=site,
        decision_ts_ms=NOW,
    )
    assert parsed["scene_count"] == 0
    assert parsed["status"] == "NO_CLEAR_SCENES"
    assert parsed["thermal_observations"] == []


# ---------------------------------------------------------------------------
# 3. G3 Public ERCOT / PJM / EIA Grid Interconnection Queue Adapter
# ---------------------------------------------------------------------------


def test_g3_parses_ercot_json_pjm_csv_and_eia_json_with_ratios_and_delays():
    feeds = [
        {"source": "ercot_gis", "iso": "ERCOT", "url": g1g3.ERCOT_GIS_PUBLIC_JSON_URL, "format": "json"},
        {"source": "pjm_queue", "iso": "PJM", "url": g1g3.PJM_PUBLIC_QUEUE_URL, "format": "csv"},
        {"source": "eia_queue", "iso": "MISO", "url": g1g3.EIA_PUBLIC_QUEUE_URL, "format": "json"},
    ]

    def transport(url, params, timeout_s):
        if url == g1g3.ERCOT_GIS_PUBLIC_JSON_URL:
            return _mock_ercot_json(NOW)
        if url == g1g3.PJM_PUBLIC_QUEUE_URL:
            return _mock_pjm_csv()
        if url == g1g3.EIA_PUBLIC_QUEUE_URL:
            return _mock_eia_json(NOW)
        raise AssertionError(f"Unexpected URL: {url}")

    res = g1g3.record_g3_grid_interconnection_queue(
        decision_ts_ms=NOW,
        transport=transport,
        feeds=feeds,
    )
    assert set(res["by_iso"]) == {"ERCOT", "PJM", "MISO", "SERC"}

    # ERCOT: 400 MW energized (Taylor), 350 MW delayed (Childress), 300 MW IA (Denton), 200 MW withdrawn, -7.2 derate excluded
    ercot = res["by_iso"]["ERCOT"]
    assert ercot["active_project_count"] == 3
    assert ercot["energized_mw"] == Decimal("400.0000")
    assert ercot["delayed_mw"] == Decimal("350.0000")
    assert ercot["ia_executed_mw"] == Decimal("300.0000")
    assert ercot["withdrawn_mw"] == Decimal("200.0000")
    assert ercot["energized_vs_queued_ratio"] == Decimal("0.6154")  # 400 / 650
    assert ercot["transformer_substation_delay_flag"] is True
    assert "SUBSTATION_UPGRADE_DELAY" in ercot["delay_reason_codes"]

    # PJM CSV: 450 energized (Franklin/GOOGL), 850 delayed (Loudoun/AMZN), 600 IA (Mecklenburg/MSFT), 1200 FIS (St. Joseph/AMZN)
    pjm = res["by_iso"]["PJM"]
    assert pjm["active_project_count"] == 4
    assert pjm["energized_mw"] == Decimal("450.0000")
    assert pjm["delayed_mw"] == Decimal("850.0000")
    assert pjm["transformer_substation_delay_flag"] is True

    # Issuer power-energization lead signals
    assert res["issuer_power_signals"]["ORCL"]["power_lead_signal"] == "ENERGIZATION_LEAD_BULLISH"
    assert res["issuer_power_signals"]["IREN"]["power_lead_signal"] == "GRID_DELAY_HEADWIND"
    assert res["issuer_power_signals"]["IREN"]["transformer_substation_delay_flag"] is True
    assert res["issuer_power_signals"]["AMZN"]["power_lead_signal"] == "GRID_DELAY_HEADWIND"
    assert res["issuer_power_signals"]["NVDA"]["power_lead_signal"] == "ENERGIZATION_LEAD_BULLISH"

    # GridPermitSignals ready for score_g1_datacenter_thermal (SERC mapped cleanly to OTHER!)
    sig_by_site = {g.site_id: g for g in res["grid_permit_signals"]}
    assert sig_by_site["g1_abilene_tx_stargate"].queue_status == "ENERGIZED"
    assert sig_by_site["g1_childress_tx_iren"].queue_status == "DELAYED"
    assert sig_by_site["g1_memphis_tn_colossus"].iso_region == "OTHER"
    assert sig_by_site["g1_memphis_tn_colossus"].queue_status == "ENERGIZED"


# ---------------------------------------------------------------------------
# 4. Composition with score_g1_datacenter_thermal & Sealed Snapshot
# ---------------------------------------------------------------------------


def test_full_composition_cold_roof_short_and_ahead_of_guidance_long(tmp_path):
    abilene = g1g3.get_site_by_id("g1_abilene_tx_stargate")  # ORCL, RAMPING
    ashburn = g1g3.get_site_by_id("g1_ashburn_va_amzn")      # AMZN, LIVE
    memphis = g1g3.get_site_by_id("g1_memphis_tn_colossus")  # NVDA, LIVE (SERC -> OTHER)

    def transport(url, params, timeout_s):
        if url == g1g3.PLANETARY_COMPUTER_STAC_SEARCH_URL:
            bbox = params["bbox"]
            if bbox == list(abilene.bbox):
                # Hot ramping campus + energized ERCOT -> AHEAD_OF_GUIDANCE_LONG
                return _make_stac_fc(
                    scene_id="LC09_ABILENE_HOT",
                    acq_ts_ms=NOW - 4 * DAY,
                    pub_ts_ms=NOW - 3 * DAY,
                    roof_delta_t_c="9.0",
                    heat_footprint_pct="0.95",
                    s2_score="0.95",
                )
            if bbox == list(ashburn.bbox):
                # Stone-cold LIVE campus + delayed PJM -> COLD_ROOF_SHORT
                return _make_stac_fc(
                    scene_id="LC08_ASHBURN_COLD",
                    acq_ts_ms=NOW - 3 * DAY,
                    pub_ts_ms=NOW - 2 * DAY,
                    platform="landsat-8",
                    roof_delta_t_c="-1.2",
                    heat_footprint_pct="0.00",
                    s2_score="0.90",
                )
            # Metadata-only (no raster metrics) -> honest NO_OBSERVATIONS
            return _make_stac_fc(
                scene_id="LC09_MEMPHIS_META_ONLY",
                acq_ts_ms=NOW - 2 * DAY,
                pub_ts_ms=NOW - DAY,
            )
        if url == g1g3.ERCOT_GIS_PUBLIC_JSON_URL:
            return _mock_ercot_json(NOW)
        if url == g1g3.PJM_PUBLIC_QUEUE_URL:
            return _mock_pjm_csv()
        raise AssertionError(url)

    feeds = [
        {"source": "ercot_gis", "iso": "ERCOT", "url": g1g3.ERCOT_GIS_PUBLIC_JSON_URL, "format": "json"},
        {"source": "pjm_queue", "iso": "PJM", "url": g1g3.PJM_PUBLIC_QUEUE_URL, "format": "csv"},
    ]

    doc = g1g3.record_g1_g3_ground_truth(
        transport=transport,
        clock=lambda: NOW,
        out_dir=tmp_path / "state",
        data_dir=tmp_path / "data" / "recorders",
        dry_run=False,
        sites=[abilene, ashburn, memphis],
        g3_feeds=feeds,
    )

    assert doc["schema"] == "apex.g1_g3_ground_truth_live.v1"
    assert doc["status"] == "OK"
    assert doc["paper_shadow_only"] is True
    assert doc["live_order_capable"] is False
    assert doc["viewer_safe"] is True
    assert doc["site_count"] == 3
    assert g1g3.verify_g1_g3_snapshot(doc) is True
    _assert_zero_float_and_viewer_safe(doc)

    scoring = doc["g1_g3_scoring"]
    assert scoring["module"] == "G1_G3_AI_DATACENTER_THERMAL_AND_GRID"
    assert scoring["site_count"] == 3
    assert scoring["issuer_signals"]["ORCL"]["signal"] == "AHEAD_OF_GUIDANCE_LONG"
    assert scoring["issuer_signals"]["ORCL"]["direction"] == "LONG"
    assert scoring["issuer_signals"]["ORCL"]["coupling_15_g1_x_s1"] is True
    assert scoring["issuer_signals"]["AMZN"]["signal"] == "COLD_ROOF_SHORT"
    assert scoring["issuer_signals"]["AMZN"]["direction"] == "SHORT"
    assert scoring["issuer_signals"]["AMZN"]["cold_live_site_ids"] == ["g1_ashburn_va_amzn"]
    assert scoring["issuer_signals"]["NVDA"]["signal"] == "CLOUD_OBSCURED_NO_SIGNAL"
    assert scoring["issuer_signals"]["NVDA"]["direction"] == "FLAT"

    # Persistence: snapshot JSON + verified JSONL record
    snap_file = tmp_path / "state" / "g1_g3_ground_truth_live.json"
    tape_file = tmp_path / "data" / "recorders" / "g1_g3_ground_truth.jsonl"
    assert snap_file.is_file()
    assert tape_file.is_file()
    saved_snap = json.loads(snap_file.read_text(encoding="utf-8"))
    assert saved_snap == doc
    lines = tape_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    manifest = json.loads(lines[0])
    assert g1g3.verify_g1_g3_jsonl_record(manifest) is True
    _assert_zero_float_and_viewer_safe(manifest)


# ---------------------------------------------------------------------------
# 5. Causal prefix_sha256 Proof & Deliberate Leaky Negative Control
# ---------------------------------------------------------------------------


def test_prove_g1_g3_causality_passes_and_catches_leaky_negative_control():
    proof = g1g3.prove_g1_g3_causality()
    assert proof["passed"] is True
    assert proof["causal_passed"] is True
    assert proof["cuts_checked"] == 5
    assert proof["perturbations_checked"] == ["truncate", "shuffle", "reverse", "negate", "perturb"]
    assert proof["offending_index"] is None
    assert len(proof["prefix_sha256"]) == 5
    for cut_key, digest in proof["prefix_sha256"].items():
        assert cut_key.isdigit()
        assert len(digest) == 64

    # Deliberate leaky negative control MUST fail and be detected!
    leaky_meta = proof["leaky_negative_control"]
    assert leaky_meta["passed"] is False
    assert leaky_meta["detected"] is True
    assert leaky_meta["cut"] is not None
    assert leaky_meta["perturbation"] in proof["perturbations_checked"]
    assert leaky_meta["offending_index"] is not None

    # Passing leaky_g1_g3_series directly as the candidate function MUST FAIL the proof!
    failed_proof = g1g3.prove_g1_g3_causality(fn=g1g3.leaky_g1_g3_series)
    assert failed_proof["causal_passed"] is False
    assert failed_proof["passed"] is False
    assert failed_proof["offending_index"] is not None


# ---------------------------------------------------------------------------
# 6. Fail-Closed Future Timestamps, NaN/Inf, Malformed Payloads & SSRF Guard
# ---------------------------------------------------------------------------


def test_future_stac_acquisition_and_publication_fail_closed():
    site = g1g3.get_site_by_id("g1_abilene_tx_stargate")

    future_acq = _make_stac_fc(
        scene_id="LC09_FUTURE_ACQ",
        acq_ts_ms=NOW + 1000,
        pub_ts_ms=NOW + 2000,
    )
    with pytest.raises(gto.PointInTimeViolationError):
        g1g3.parse_stac_thermal_feature_collection(future_acq, site=site, decision_ts_ms=NOW)

    future_pub = _make_stac_fc(
        scene_id="LC09_FUTURE_PUB",
        acq_ts_ms=NOW - HOUR,
        pub_ts_ms=NOW + 1000,
    )
    with pytest.raises(gto.PointInTimeViolationError):
        g1g3.parse_stac_thermal_feature_collection(future_pub, site=site, decision_ts_ms=NOW)

    pub_before_acq = _make_stac_fc(
        scene_id="LC09_INVERTED_PUB",
        acq_ts_ms=NOW - HOUR,
        pub_ts_ms=NOW - 2 * HOUR,
    )
    with pytest.raises(gto.PointInTimeViolationError):
        g1g3.parse_stac_thermal_feature_collection(pub_before_acq, site=site, decision_ts_ms=NOW)


def test_future_g3_filing_and_milestone_fail_closed():
    future_report = {
        "generated_at": g1g3._ms_to_iso_utc(NOW + DAY),
        "projects": [{"project_id": "X1", "county": "Taylor", "state": "TX", "capacity_mw": "100"}],
    }
    with pytest.raises(gto.PointInTimeViolationError):
        g1g3.parse_g3_grid_queue_payload(future_report, decision_ts_ms=NOW)

    future_filing = {
        "projects": [{
            "project_id": "X2",
            "county": "Taylor",
            "state": "TX",
            "capacity_mw": "100",
            "filing_ts_ms": NOW + 1,
        }],
    }
    with pytest.raises(gto.PointInTimeViolationError):
        g1g3.parse_g3_grid_queue_payload(future_filing, decision_ts_ms=NOW)

    future_milestone = {
        "projects": [{
            "project_id": "X3",
            "county": "Taylor",
            "state": "TX",
            "capacity_mw": "100",
            "milestones": {"ia_signed": "2026-12-15"},
        }],
    }
    with pytest.raises(gto.PointInTimeViolationError):
        g1g3.parse_g3_grid_queue_payload(future_milestone, decision_ts_ms=NOW)


@pytest.mark.parametrize(
    "bad_stac",
    [
        "",
        b"{",
        b'{"type":"FeatureCollection","features":[{"id":"S1","properties":{"datetime":"2026-11-28T00:00:00Z","platform":"landsat-9","eo:cloud_cover":NaN}}]}',
        b'{"type":"FeatureCollection","features":[{"id":"S1","properties":{"datetime":"2026-11-28T00:00:00Z","platform":"landsat-9","eo:cloud_cover":Infinity}}]}',
        {"type": "FeatureCollection", "features": [{"id": "S1", "properties": {"datetime": "2026-11-28T00:00:00Z", "platform": "landsat-9", "eo:cloud_cover": float("nan")}}]},
        {"type": "NotFeatureCollection", "features": []},
    ],
)
def test_stac_nan_inf_and_malformed_fail_closed(bad_stac):
    site = g1g3.get_site_by_id("g1_abilene_tx_stargate")
    with pytest.raises((gto.GroundTruthValidationError, suite.RecorderError)):
        g1g3.parse_stac_thermal_feature_collection(bad_stac, site=site, decision_ts_ms=NOW)


@pytest.mark.parametrize(
    "bad_g3",
    [
        "",
        b'{"projects":[{"project_id":"P1","capacity_mw":NaN}]}',
        b'{"projects":[{"project_id":"P1","capacity_mw":Infinity}]}',
        {"projects": [{"project_id": "P1", "capacity_mw": float("inf")}]},
        {"projects": [{"project_id": "P1", "capacity_mw": "-15"}]},  # All negative -> 0 valid additions!
        {"projects": []},
        "only_one_column\n123\n",
        "Queue Number,MFO\nP1,NaN\n",
    ],
)
def test_g3_nan_inf_empty_and_malformed_fail_closed(bad_g3):
    with pytest.raises((gto.GroundTruthValidationError, suite.RecorderError)):
        g1g3.parse_g3_grid_queue_payload(bad_g3, decision_ts_ms=NOW)


@pytest.mark.parametrize(
    ("bad_url", "params"),
    [
        ("http://planetarycomputer.microsoft.com/api/stac/v1/search", None),
        ("https://127.0.0.1/api/stac/v1/search", None),
        ("https://169.254.169.254/latest/meta-data", None),
        ("https://evil.example.com/data/projects.json", None),
        ("https://planetarycomputer.microsoft.com:8443/api/stac/v1/search", None),
        ("https://user:pass@planetarycomputer.microsoft.com/api/stac/v1/search", None),
        ("https://www.ercotqueue.com/data/projects.json?api_key=secret123456", None),
        ("https://planetarycomputer.microsoft.com/api/stac/v1/search", {"api_key": "leaked"}),
    ],
)
def test_default_transport_blocks_ssrf_and_credentials(bad_url, params):
    with pytest.raises(suite.RecorderSecurityError):
        g1g3.default_g1_g3_transport(bad_url, params, timeout_s=2.0)


def test_degraded_run_fails_closed_without_clobbering_last_valid_snapshot(tmp_path):
    site = g1g3.get_site_by_id("g1_abilene_tx_stargate")

    def good_transport(url, params, timeout_s):
        if url == g1g3.PLANETARY_COMPUTER_STAC_SEARCH_URL:
            return _make_stac_fc(scene_id="LC09_GOOD", acq_ts_ms=NOW - DAY, pub_ts_ms=NOW - HOUR)
        return _mock_ercot_json(NOW)

    good = g1g3.record_g1_g3_ground_truth(
        transport=good_transport,
        clock=lambda: NOW,
        out_dir=tmp_path / "state",
        data_dir=tmp_path / "data" / "recorders",
        dry_run=False,
        sites=[site],
    )
    assert good["status"] == "OK"

    def bad_transport(url, params, timeout_s):
        if url == g1g3.PLANETARY_COMPUTER_STAC_SEARCH_URL:
            return _make_stac_fc(scene_id="LC09_FUTURE", acq_ts_ms=NOW + DAY, pub_ts_ms=NOW + 2 * DAY)
        raise HTTPError("https://www.ercotqueue.com/data/projects.json?token=secret", 500, "err", {}, None)

    degraded = g1g3.record_g1_g3_ground_truth(
        transport=bad_transport,
        clock=lambda: NOW + 60_000,
        out_dir=tmp_path / "state",
        data_dir=tmp_path / "data" / "recorders",
        dry_run=False,
        sites=[site],
    )
    assert degraded["status"] == "DEGRADED"
    assert g1g3.verify_g1_g3_snapshot(degraded) is True
    assert degraded["g1_stac_thermal"]["total_scenes"] == 0
    assert degraded["g3_grid_queue"]["total_projects"] == 0
    assert {e["code"] for e in degraded["errors"]} == {"POINT_IN_TIME_VIOLATION", "HTTP_500"}
    _assert_zero_float_and_viewer_safe(degraded)

    # Prior valid snapshot and 1-line JSONL tape must remain completely untouched!
    saved = json.loads((tmp_path / "state" / "g1_g3_ground_truth_live.json").read_text(encoding="utf-8"))
    assert saved == good
    tape_lines = (tmp_path / "data" / "recorders" / "g1_g3_ground_truth.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(tape_lines) == 1


# ---------------------------------------------------------------------------
# 7. JSONL Idempotency, Offline-Only Mode & Tamper Rejection
# ---------------------------------------------------------------------------


def test_jsonl_deduplication_idempotency_and_torn_tape_fail_closed(tmp_path):
    site = g1g3.get_site_by_id("g1_abilene_tx_stargate")

    def transport(url, params, timeout_s):
        if url == g1g3.PLANETARY_COMPUTER_STAC_SEARCH_URL:
            return _make_stac_fc(scene_id="LC09_IDEM", acq_ts_ms=NOW - DAY, pub_ts_ms=NOW - HOUR)
        return _mock_ercot_json(NOW)

    out_dir = tmp_path / "state"
    data_dir = tmp_path / "data" / "recorders"
    tape = data_dir / "g1_g3_ground_truth.jsonl"

    # dry_run writes nothing
    dry = g1g3.record_g1_g3_ground_truth(
        transport=transport, clock=lambda: NOW, out_dir=out_dir, data_dir=data_dir, dry_run=True, sites=[site]
    )
    assert g1g3.verify_g1_g3_snapshot(dry) is True
    assert not out_dir.exists() and not data_dir.exists()

    # Run 1 writes 1 line
    r1 = g1g3.record_g1_g3_ground_truth(
        transport=transport, clock=lambda: NOW, out_dir=out_dir, data_dir=data_dir, dry_run=False, sites=[site]
    )
    assert len(tape.read_text(encoding="utf-8").splitlines()) == 1

    # Run 2 identical clock + inputs -> exact same snapshot_sha256, 0 duplicate rows appended!
    r2 = g1g3.record_g1_g3_ground_truth(
        transport=transport, clock=lambda: NOW, out_dir=out_dir, data_dir=data_dir, dry_run=False, sites=[site]
    )
    assert r2["snapshot_sha256"] == r1["snapshot_sha256"]
    assert len(tape.read_text(encoding="utf-8").splitlines()) == 1

    # Run 3 newer timestamp -> appends row #2!
    r3 = g1g3.record_g1_g3_ground_truth(
        transport=transport, clock=lambda: NOW + 60_000, out_dir=out_dir, data_dir=data_dir, dry_run=False, sites=[site]
    )
    assert r3["snapshot_sha256"] != r1["snapshot_sha256"]
    lines = tape.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert all(g1g3.verify_g1_g3_jsonl_record(json.loads(line)) for line in lines)

    # Run 4 older timestamp -> does not append stale out-of-order row!
    g1g3.record_g1_g3_ground_truth(
        transport=transport, clock=lambda: NOW - 60_000, out_dir=out_dir, data_dir=data_dir, dry_run=False, sites=[site]
    )
    assert len(tape.read_text(encoding="utf-8").splitlines()) == 2

    # Torn JSONL tape fails closed!
    with tape.open("ab") as fh:
        fh.write(b'{"torn":')
    with pytest.raises(suite.RecorderDataError):
        g1g3.record_g1_g3_ground_truth(
            transport=transport, clock=lambda: NOW + 120_000, out_dir=out_dir, data_dir=data_dir, dry_run=False, sites=[site]
        )


def test_offline_only_mode_makes_zero_network_calls():
    def forbidden_transport(url, params, timeout_s):
        raise AssertionError("Transport must NEVER be called in offline_only=True mode")

    doc = g1g3.record_g1_g3_ground_truth(
        transport=forbidden_transport,
        clock=lambda: NOW,
        dry_run=True,
        offline_only=True,
    )
    assert doc["status"] == "OFFLINE_CATALOG_ONLY"
    assert doc["data_origin"] == "offline_only"
    assert doc["site_count"] == 24
    assert doc["g1_g3_scoring"]["site_count"] == 24
    assert doc["causality_proof"]["passed"] is True
    assert g1g3.verify_g1_g3_snapshot(doc) is True
    _assert_zero_float_and_viewer_safe(doc)


@pytest.mark.parametrize(
    "unsafe_value",
    [
        "https://external.example/leak",
        "0x" + "c" * 40,
        r"C:\Users\owner\secret.txt",
        "/home/operator/private.key",
        "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
    ],
)
def test_verify_snapshot_rejects_tampering_flags_floats_and_resealed_viewer_unsafe(unsafe_value):
    doc = g1g3.record_g1_g3_ground_truth(clock=lambda: NOW, dry_run=True, offline_only=True)
    assert g1g3.verify_g1_g3_snapshot(doc) is True

    # 1. Single-field tamper without re-sealing
    tampered = deepcopy(doc)
    tampered["site_count"] = 99
    assert g1g3.verify_g1_g3_snapshot(tampered) is False

    # 2. Re-sealed with viewer-unsafe string MUST STILL FAIL
    resealed_unsafe = deepcopy(doc)
    resealed_unsafe.pop("snapshot_sha256")
    resealed_unsafe["injected_note"] = unsafe_value
    resealed_unsafe["snapshot_sha256"] = suite.sha256_canonical(resealed_unsafe)
    assert g1g3.verify_g1_g3_snapshot(resealed_unsafe) is False

    # 3. Re-sealed with live_order_capable=True MUST FAIL
    resealed_live = deepcopy(doc)
    resealed_live.pop("snapshot_sha256")
    resealed_live["live_order_capable"] = True
    resealed_live["snapshot_sha256"] = suite.sha256_canonical(resealed_live)
    assert g1g3.verify_g1_g3_snapshot(resealed_live) is False

    # 4. Raw float anywhere in snapshot MUST FAIL
    with_float = deepcopy(doc)
    with_float["site_count"] = 24.0
    assert g1g3.verify_g1_g3_snapshot(with_float) is False
