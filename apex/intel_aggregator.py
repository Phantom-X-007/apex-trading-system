"""Pure, as-of institutional intelligence for the paper shadow book."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Context, Decimal, DecimalException, localcontext
from hashlib import sha256
from hmac import compare_digest

from apex.vol_surface_engine import snapshot_json as vol_snapshot_json

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.intel_summary.v1"

_MINUTE = 60_000
_HOUR = 60 * _MINUTE
_DAY = 24 * _HOUR
MAX_NOW_MS = 253_402_300_799_999
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_CONTEXT = Context(prec=192)
_HUNDRED = Decimal(100)
_RANK = {"OK": 0, "WARN": 1, "CRIT": 2}
_ADDRESS = re.compile(r"0x[0-9a-f]{40}", re.IGNORECASE)
_HASH = re.compile(r"[0-9a-f]{64}")
_LABEL = re.compile(r"[a-zA-Z0-9_.:-]{1,64}")
_PRIVATE_VALUE = re.compile(
    r"(?i)[0-9a-f]{64}|(?:sk-|gh[pousr]_)[a-z0-9_-]{12,}|AKIA[A-Z0-9]{16}|"
    r"(?:private[_.-]?key|api[_.-]?(?:key|secret|token)|authorization|bearer|password|mnemonic):"
)
_FORBIDDEN = frozenset({
    "apikey", "apisecret", "secretkey", "privatekey", "privkey", "signingkey", "walletkey",
    "mevkey", "secret", "secrets", "password", "passphrase", "seed", "seedphrase", "mnemonic",
    "token", "credentials", "accesstoken", "refreshtoken", "bearertoken", "authorization", "sessiontoken",
    "customerfunds", "clientfunds", "mainnetarmed",
})
_KEY_SUFFIX = re.compile(r"(?:privatekeys?|apisecrets?|apikeys?|apitokens?|accesstokens?|seedphrases?)$")
_PRIVATE_ORDER = re.compile(r"(?:customer|client|tenant)(?:individual|raw|live)?(?:order|fill|trade)")


@dataclass(frozen=True)
class _Feed:
    schema: str
    clock: str
    max_age_ms: int
    critical: bool = True
    stamped: bool = True


# Fast market reads expire in minutes. Risk reports and commercial/catalog
# rollups are allowed their slower reporting cadence.
_FEEDS = {
    "ops_sentinel": _Feed("apex.ops_sentinel.v1", "checked_at_ms", 15 * _MINUTE, stamped=False),
    "telemetry_spine": _Feed("apex.telemetry_spine.v1", "generated_ms", 5 * _MINUTE),
    "oev_oracle": _Feed("apex.oev_oracle.v1", "generated_ms", 5 * _MINUTE),
    "multi_exec": _Feed("apex.portfolio_multi_exec.v1", "now_ms", 15 * _MINUTE, critical=False),
    "vol_surface": _Feed("apex.vol_surface.v1", "now_ms", 15 * _MINUTE),
    "tca_report": _Feed("apex.tca_report.v1", "now_ms", _HOUR),
    "portfolio_risk": _Feed("apex.portfolio_risk.v1", "as_of_ms", _DAY),
    "onchain_flow": _Feed("apex.onchain_flow.v1", "generated_ms", _HOUR),
    "tenant_entitlements": _Feed("apex.tenant_entitlements.v1", "generated_ms", _DAY, critical=False),
    "catalog_manifest": _Feed("apex.data_catalog.manifest.v1", "generated_utc", _DAY,
                              critical=False, stamped=False),
}


class _Rejected(ValueError):
    """Input rejection with a fixed, publishable reason."""


def _number(value) -> Decimal:
    if type(value) not in (int, str, Decimal):
        raise _Rejected("payload")
    number = Decimal(value)
    if not number.is_finite() or abs(number.adjusted()) > 128 or len(number.as_tuple().digits) > 160:
        raise _Rejected("payload")
    return number


def _natural(value) -> int:
    if type(value) is not int or value < 0:
        raise _Rejected("payload")
    return value


def _object(value) -> dict:
    if not isinstance(value, dict):
        raise _Rejected("payload")
    return value


def _array(value) -> list:
    if not isinstance(value, list):
        raise _Rejected("payload")
    return value


def _rows(value):
    return [_object(row) for row in _array(value)]


def _boolean(value) -> bool:
    if type(value) is not bool:
        raise _Rejected("payload")
    return value


def _severity(value) -> str:
    if not isinstance(value, str) or value not in _RANK:
        raise _Rejected("payload")
    return value


def _worst(*severities: str) -> str:
    return max(severities, key=_RANK.__getitem__)


def _private_key(key: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", key.casefold())
    return normalized in _FORBIDDEN or bool(_KEY_SUFFIX.search(normalized) or _PRIVATE_ORDER.search(normalized))


def _validate_tree(value) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if type(key) is not str:
                raise _Rejected("payload")
            if _private_key(key):
                raise _Rejected("forbidden_key")
            _validate_tree(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _validate_tree(item)
    elif isinstance(value, Decimal):
        _number(value)
    elif value is not None and not isinstance(value, (str, bool, int)):
        raise _Rejected("payload")


def _label(value) -> str:
    # Only public identifiers from explicitly selected fields reach the board.
    # Paths, messages, tenant details, raw digests and credentials are excluded.
    if not isinstance(value, str):
        raise _Rejected("payload")
    if _PRIVATE_VALUE.search(value) or not _LABEL.fullmatch(value):
        return "redacted"
    return _ADDRESS.sub(lambda m: m[0][:6] + "..." + m[0][-4:], value)


def canonical_json(value, *, ensure_ascii: bool = True) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=ensure_ascii, allow_nan=False)


def _digest(value, *, ensure_ascii: bool = True) -> str:
    return sha256(canonical_json(value, ensure_ascii=ensure_ascii).encode("utf-8")).hexdigest()


def _wire_integrity(name: str, feed: _Feed, doc: dict) -> tuple[str, str, dict]:
    # Vol's Python API returns Decimals while its persisted form uses strings.
    if name == "vol_surface":
        doc = json.loads(vol_snapshot_json(doc))
    if not feed.stamped:
        return _digest(doc), "FINGERPRINTED", doc
    claimed = doc.get("snapshot_sha256")
    if not isinstance(claimed, str) or not _HASH.fullmatch(claimed):
        raise _Rejected("integrity")
    body = {key: value for key, value in doc.items() if key != "snapshot_sha256"}
    if name == "portfolio_risk":
        summary = _object(body["summary"])
        if summary.get("snapshot_sha256") != claimed:
            raise _Rejected("integrity")
        body["summary"] = {key: value for key, value in summary.items() if key != "snapshot_sha256"}
    digest = _digest(body, ensure_ascii=name != "tenant_entitlements")
    if not compare_digest(digest, claimed):
        raise _Rejected("integrity")
    return digest, "VERIFIED", doc


def _timestamp(doc: dict, feed: _Feed) -> int:
    value = doc[feed.clock]
    if feed.clock == "generated_utc":
        if not isinstance(value, str):
            raise _Rejected("payload")
        dt = datetime.fromisoformat(value)
        if dt.utcoffset() != _EPOCH.utcoffset():
            raise _Rejected("payload")
        delta = dt - _EPOCH
        # Round any sub-millisecond publication time up to the next watermark.
        value = delta.days * _DAY + delta.seconds * 1000 + (delta.microseconds + 999) // 1000
    return _natural(value)


def _text(number: Decimal) -> str:
    return format(number, "f")


def _opportunity(source, kind, subject, metric, value, reference, *, bidirectional=False, **details) -> dict:
    # A reference-size observation scores 50. Use the same bounded curve for
    # each kind, with explicit references in that metric's own units.
    strength = value.copy_abs() if bidirectional else max(Decimal(0), value)
    score = (_HUNDRED * strength / (strength + Decimal(reference))).quantize(Decimal("0.000001"))
    return {"source": source, "kind": kind, "subject": _label(subject), "metric": metric,
            "value": _text(value), "score": _text(score), **details}


def _ops(doc, flags, board, metrics):
    status = _severity(doc["status"])
    alerts = _rows(doc["alerts"])
    if _natural(doc["alert_count"]) != len(alerts):
        raise _Rejected("payload")
    errors = _array(doc["errors"])
    return _worst(status, "WARN" if errors else "OK", *(_severity(row["severity"]) for row in alerts))


def _telemetry(doc, flags, board, metrics):
    errors = _rows(doc["errors"])
    if any(row["source"] == "hyperliquid" for row in errors):
        raise _Rejected("upstream_unavailable")
    status = "WARN" if errors else "OK"
    for row in _rows(doc["funding_spreads"]):
        rate = _number(row["hl_rate_1h"])
        if _boolean(row["hl_cap_pin"]):
            flags.add("HL_CAP_PIN")
            status = _worst(status, "WARN")
            board.append(_opportunity("telemetry_spine", "HL_FUNDING_CAP_PIN", row["coin"],
                                      "funding_bp_1h", rate * 10_000, "45", bidirectional=True))
    for row in _rows(_object(doc["hip3_dislocations"])["markets"]):
        bp = _number(row["dislocation_bp"])
        if bp.copy_abs() >= 50:
            status = _worst(status, "CRIT" if bp.copy_abs() >= 150 else "WARN")
        if bp:
            board.append(_opportunity("telemetry_spine", "HIP3_MARK_ORACLE_DISLOCATION",
                                      row["coin"], "dislocation_bp", bp, "50", bidirectional=True))
    return status


def _oracle(doc, flags, board, metrics):
    summary = _object(doc["summary"])
    status = _severity(summary["status"])
    raw_dispersion = summary["max_dispersion_bp"]
    warn = _number(_object(doc["config"])["warn_dispersion_bp"])
    crit = _number(doc["config"]["crit_dispersion_bp"])
    if not 0 <= warn <= crit:
        raise _Rejected("payload")
    if raw_dispersion is not None:
        dispersion = _number(raw_dispersion)
        if dispersion < 0:
            raise _Rejected("payload")
        metrics["max_oracle_dispersion_bp"] = _text(dispersion)
        if dispersion >= warn:
            flags.add("ORACLE_DISPERSION")
            status = _worst(status, "CRIT" if dispersion >= crit else "WARN")
    for row in _rows(_object(doc["liquidation_cliffs"])["ladder"]):
        shock = _number(row["shock"]) * 100
        bonus = _number(row["gross_bonus_usd"])
        if _natural(row["new_count"]) and bonus > 0:
            flags.add("OEV_CLIFF")
        if bonus > 0:
            board.append(_opportunity("oev_oracle", "OEV_LIQUIDATION_CLIFF", "all_protocols",
                                      "gross_bonus_usd", bonus, "10000", shock_pct=_text(shock)))
    cliff = summary["cliff_20pct_bonus_usd"]
    metrics["cliff_20pct_bonus_usd"] = None if cliff is None else _text(_number(cliff))
    return _worst(status, "WARN" if _array(doc["errors"]) else "OK")


def _multi_exec(doc, flags, board, metrics):
    kpis = _object(doc["kpis"])
    metrics["planned_crossing_efficiency_pct"] = _text(_number(kpis["crossing_efficiency_pct"]))
    metrics["estimated_crossing_fee_savings_usd"] = _text(_number(kpis["estimated_fee_savings_usd"]))
    return "WARN" if _array(doc["warnings"]) else "OK"


def _vol(doc, flags, board, metrics):
    summary = _object(doc["summary"])
    regime = summary["regime"]
    if regime == "NO_DATA":
        raise _Rejected("upstream_unavailable")
    if regime not in ("POSITIVE_GAMMA_PIN", "NEUTRAL_GAMMA", "NEGATIVE_GAMMA_ACCEL"):
        raise _Rejected("payload")
    if regime == "NEGATIVE_GAMMA_ACCEL":
        flags.add(regime)
    backwardation = _boolean(summary["term_structure_alert"])
    for asset, surface in _object(doc["assets"]).items():
        hedge = _object(surface)["tail_hedge"]
        put = None if hedge is None else _object(hedge)["recommended_put"]
        if put is not None:
            put = _object(put)
            convexity = _number(put["convexity_per_carry"])
            carry = _number(put["annualized_carry_cost_pct"])
            strike = _number(put["strike"])
            expiry = _natural(put["expiry_ms"])
            if _boolean(put["within_budget"]) and convexity > 0:
                board.append(_opportunity("vol_surface", "TAIL_HEDGE_PUT", asset,
                                          "convexity_per_carry", convexity, "5",
                                          expiry_ms=expiry, strike=_text(strike),
                                          annualized_carry_cost_pct=_text(carry)))
    rejected = _array(doc["rejections"])
    return "WARN" if flags or backwardation or rejected else "OK"


def _tca(doc, flags, board, metrics):
    summary = _object(doc["summary"])
    if _boolean(summary["toxicity_alert"]):
        flags.add("TCA_TOXICITY")
    metrics["observed_cross_share_pct"] = _text(_number(summary["internal_cross_share_pct"]))
    metrics["observed_cross_savings_usd"] = _text(_number(summary["internal_cross_savings_usd"]))
    notional = _number(summary["internal_cross_benchmarked_notional_usd"])
    savings_bp = summary["internal_cross_savings_bp"]
    metrics["observed_cross_savings_bp"] = None if savings_bp is None else _text(_number(savings_bp))
    metrics["observed_cross_benchmarked_notional_usd"] = _text(notional)
    rejected = _array(doc["rejections"])
    return "WARN" if flags or rejected else "OK"


def _portfolio(doc, flags, board, metrics):
    summary = _object(doc["summary"])
    survived = _natural(summary["survived_crises_count"])
    total = _natural(summary["crises_total"])
    grade = summary["risk_grade"]
    vulnerable = _array(summary["liquidation_vulnerable_venues"])
    if total < 1 or survived > total or grade not in ("A", "B", "C", "D", "F"):
        raise _Rejected("payload")
    metrics.update(crises_survived=survived, crises_total=total, vulnerable_venue_count=len(vulnerable))
    if survived < max(7, total) or vulnerable:
        flags.add("LIQUIDATION_VULNERABILITY")
    if flags or grade in ("D", "F"):
        return "CRIT"
    return "WARN" if grade != "A" else "OK"


def _onchain(doc, flags, board, metrics):
    summary = _object(doc["summary"])
    status = _severity(summary["status"])
    for row in _rows(summary["depeg_alerts"]):
        status = _worst(status, _severity(row["status"]))
        if {"DEPEG_CRIT", "DEPEG_WARN"}.intersection(_array(row["reasons"])):
            flags.add("DEPEG")
    for row in _rows(summary["bank_run_alerts"]):
        # OUTFLOW_WARN is the producer's lower-severity bank-run warning.
        if row["status"] in ("BANK_RUN_CRIT", "OUTFLOW_WARN"):
            flags.add("BANK_RUN")
            status = _worst(status, "CRIT" if row["status"] == "BANK_RUN_CRIT" else "WARN")
    if _rows(summary["utilization_crunch_alerts"]):
        flags.add("UTILIZATION_CRUNCH")
        status = "CRIT"
    metrics["max_recommended_haircut_pct"] = _text(_number(summary["max_recommended_haircut_pct"]))
    for row in _rows(doc["smart_money_by_asset"]):
        signal = row["signal"]
        flow = _number(row["net_flow_usd_24h"])
        if signal in ("ACCUMULATING", "DISTRIBUTING"):
            if (signal == "ACCUMULATING" and flow <= 0) or (signal == "DISTRIBUTING" and flow >= 0):
                raise _Rejected("payload")
            kind = "SMART_MONEY_ACCUMULATION" if signal == "ACCUMULATING" else "SMART_MONEY_DISTRIBUTION"
            board.append(_opportunity("onchain_flow", kind, row["asset"], "net_flow_usd_24h", flow, "1000000",
                                      bidirectional=True))
        elif signal != "NEUTRAL":
            raise _Rejected("payload")
    return status


def _tenant(doc, flags, board, metrics):
    mrr = _number(doc["total_mrr_usd"])
    arr = _number(doc["total_arr_usd"])
    covered = sorted(
        ({"module": _label(module), "tenant_count": count}
         for module, value in _object(doc["module_adoption"]).items() if (count := _natural(value))),
        key=lambda row: (-row["tenant_count"], row["module"]),
    )
    if mrr < 0 or arr != mrr * 12:
        raise _Rejected("payload")
    board.append(_opportunity("tenant_entitlements", "LICENSING", "all_tenants",
                              "arr_usd", arr, "100000", mrr_usd=_text(mrr),
                              active_tenants=_natural(doc["active_tenants"]), module_coverage=covered))
    return "OK"


def _catalog(doc, flags, board, metrics):
    datasets = _natural(doc["dataset_count"])
    if datasets != len(_rows(doc["datasets"])):
        raise _Rejected("payload")
    metrics["catalog_dataset_count"] = datasets
    metrics["catalog_total_files"] = _natural(doc["total_files"])
    return "OK"


_INSPECT = {
    "ops_sentinel": _ops, "telemetry_spine": _telemetry, "oev_oracle": _oracle, "multi_exec": _multi_exec,
    "vol_surface": _vol, "tca_report": _tca, "portfolio_risk": _portfolio, "onchain_flow": _onchain,
    "tenant_entitlements": _tenant, "catalog_manifest": _catalog,
}


def _read(name, feed, value, now_ms, flags, board, metrics) -> dict:
    row = {"status": "INVALID", "sha12": None, "integrity": None, "age_ms": None}
    try:
        doc = _object(value)
        if doc.get("schema") != feed.schema:
            raise _Rejected("schema")
        _validate_tree(doc)
        digest, integrity, doc = _wire_integrity(name, feed, doc)
        row.update(sha12=digest[:12], integrity=integrity)
        if doc.get("live_order_capable", False) is not False or doc.get("paper_shadow_only", True) is not True:
            raise _Rejected("unsafe_mode")
        age = now_ms - _timestamp(doc, feed)
        row["age_ms"] = age
        if age < 0:
            raise _Rejected("future")
        if age > feed.max_age_ms:
            raise _Rejected("stale")
        local_flags, local_board, local_metrics = set(), [], {}
        row["status"] = _INSPECT[name](doc, local_flags, local_board, local_metrics)
    except _Rejected as exc:
        return {**row, "reason": str(exc)}
    except (ValueError, TypeError, KeyError, DecimalException, RecursionError):
        return {**row, "reason": "payload"}
    flags.update(local_flags)
    board.extend(local_board)
    metrics.update(local_metrics)
    return row


def _crossing_opportunity(upstreams, metrics, board) -> None:
    known = {name for name in ("multi_exec", "tca_report") if upstreams[name]["status"] in _RANK}
    estimate = metrics.get("estimated_crossing_fee_savings_usd")
    observed = metrics.get("observed_cross_savings_usd")
    # Rank using benchmarked observations when present. The estimate and
    # observed savings can overlap, so never add them together.
    measured = Decimal(metrics.get("observed_cross_benchmarked_notional_usd", "0")) > 0
    if not known:
        return
    value = Decimal(observed if measured else estimate or "0")
    if value or any(Decimal(metrics.get(field, "0")) for field in
                    ("planned_crossing_efficiency_pct", "observed_cross_share_pct")):
        board.append(_opportunity(
            "+".join(sorted(known)), "INTERNAL_CROSSING", "portfolio",
            "observed_savings_usd" if measured else "estimated_savings_usd", value, "100",
            estimated_fee_savings_usd=estimate, observed_savings_usd=observed,
            planned_crossing_efficiency_pct=metrics.get("planned_crossing_efficiency_pct"),
            observed_cross_share_pct=metrics.get("observed_cross_share_pct"),
        ))


def _rank_board(board: list[dict]) -> list[dict]:
    ordered = sorted(board, key=lambda row: (Decimal(row["score"]).copy_negate(), canonical_json(row)))
    counts: dict[str, int] = {}
    top = []
    for row in ordered:
        kind = row["kind"]
        counts[kind] = counts.get(kind, 0) + 1
        if counts[kind] <= 5:
            top.append({"rank": len(top) + 1, **row})
    return top


def _risk(upstreams, flags) -> tuple[Decimal, list[str]]:
    weights = {"OK": Decimal(0), "WARN": Decimal(12), "CRIT": Decimal(30)}
    unavailable = {
        name for name, row in upstreams.items() if row["status"] in ("MISSING", "INVALID")
    }
    blind = sum(_FEEDS[name].critical for name in unavailable)
    score = sum((weights[row["status"]] for row in upstreams.values() if row["status"] in weights), Decimal(0))
    score += Decimal(20) * blind + Decimal(8) * (len(unavailable) - blind)
    rules = (
        ("COMPOUND_GAMMA_CASCADE", "NEGATIVE_GAMMA_ACCEL" in flags and
         bool(flags & {"ORACLE_DISPERSION", "UTILIZATION_CRUNCH", "DEPEG"})),
        ("COMPOUND_COLLATERAL_CONTAGION", "LIQUIDATION_VULNERABILITY" in flags and
         bool(flags & {"DEPEG", "BANK_RUN"})),
        ("COMPOUND_EXECUTION_TOXICITY", "TCA_TOXICITY" in flags and
         bool(flags & {"HL_CAP_PIN", "ORACLE_DISPERSION"})),
        ("COMPOUND_BLIND_TELEMETRY", blind >= 3),
    )
    alerts = [code for code, triggered in rules if triggered]
    # Coverage loss alone reaches severe. Reserve the emergency band for
    # corroborated hazards or more extensive losses.
    score += Decimal(25) * (len(alerts) - int(blind >= 3))
    return min(_HUNDRED, score), alerts


_DEFCON = (
    (Decimal(85), "DEFCON_1_EMERGENCY", "EMERGENCY_HALT_OPENINGS_AND_REBALANCE"),
    (Decimal(60), "DEFCON_2_SEVERE", "REDUCE_ONLY_NEW_OPENINGS"),
    (Decimal(25), "DEFCON_3_ELEVATED", "TIGHTEN_LEVERAGE_AND_WIDEN_MM"),
    (Decimal(1), "DEFCON_4_GUARDED", "TIGHTEN_LEVERAGE_AND_WIDEN_MM"),
    (Decimal(0), "DEFCON_5_CALM", "NORMAL"),
)


def aggregate_institutional_intel(snapshots: Mapping, *, now_ms: int, input_mode: str = "saved") -> dict:
    """Classify the ten named snapshots at an explicit, inclusive watermark.

    Omit absent feeds. Supply malformed, unreadable or refused feeds as an
    invalid value (for example None). Only valid and fresh evidence contributes
    to cascade signals, aggregate metrics and the opportunity board.
    """
    if type(now_ms) is not int or not 0 <= now_ms <= MAX_NOW_MS:
        raise ValueError("now_ms must be a supported nonnegative epoch millisecond")
    if not isinstance(snapshots, Mapping) or input_mode not in ("saved", "offline-sample", "live-public"):
        raise ValueError("invalid aggregation input")
    flags, board, metrics = set(), [], {}
    with localcontext(_CONTEXT):
        upstreams = {
            name: _read(name, feed, snapshots[name], now_ms, flags, board, metrics) if name in snapshots else
            {"status": "MISSING", "sha12": None, "integrity": None, "age_ms": None, "reason": "absent"}
            for name, feed in _FEEDS.items()
        }
        score, alerts = _risk(upstreams, flags)
        _, defcon, posture = next(level for level in _DEFCON if score >= level[0])
        _crossing_opportunity(upstreams, metrics, board)
        summary = {
            "schema": SCHEMA, "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE,
            "now_ms": now_ms, "input_mode": input_mode, "defcon": defcon, "risk_score": _text(score),
            "recommended_posture": posture, "compound_alerts": alerts, "risk_signals": sorted(flags),
            "upstreams": upstreams, "metrics": metrics, "opportunities": _rank_board(board),
        }
    return {**summary, "snapshot_sha256": _digest(summary)}


def verify_intel_summary(doc: Mapping) -> bool:
    """Verify the canonical summary digest."""
    if not isinstance(doc, Mapping) or doc.get("schema") != SCHEMA:
        return False
    digest = doc.get("snapshot_sha256")
    if not isinstance(digest, str) or not _HASH.fullmatch(digest):
        return False
    try:
        return compare_digest(digest, _digest({key: value for key, value in doc.items() if key != "snapshot_sha256"}))
    except (ValueError, TypeError, RecursionError):
        return False


def intel_digest_series(frames: Iterable[Mapping]) -> list[int]:
    """One exact replay digest per independent frame of now_ms and snapshots."""
    digests = []
    for frame in frames:
        try:
            summary = aggregate_institutional_intel(frame["snapshots"], now_ms=frame["now_ms"])
        except (TypeError, KeyError, ValueError):
            digests.append(0)
        else:
            digests.append(int(summary["snapshot_sha256"], 16))
    return digests
