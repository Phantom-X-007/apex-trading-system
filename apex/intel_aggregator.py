"""Pure, as-of institutional intelligence for the paper shadow book."""

from __future__ import annotations

import json
import math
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
    hash_field: str = "snapshot_sha256"
    optional: bool = False
    clock_in_summary: bool = False
    allow_finite_floats: bool = False
    allowed_keys: frozenset[str] = frozenset()


# Fast market reads expire in minutes. Risk reports and commercial/catalog
# rollups are allowed their slower reporting cadence. Wave 7-11 feeds are
# marked optional so existing 10-feed callers degrade cleanly when absent,
# while any supplied corrupt/stale snapshot still fails closed as INVALID.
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
    # Wave 7-11 institutional engines
    "sor_plan": _Feed("apex.sor_plan.v1", "now_ms", 15 * _MINUTE, critical=False,
                      hash_field="plan_sha256", optional=True),
    "liq_squeeze_radar": _Feed("apex.liq_squeeze_radar.v1", "generated_ms", 15 * _MINUTE,
                               critical=True, optional=True),
    "sql_workbench": _Feed("apex.sql_workbench.v1", "generated_ms", _DAY, critical=False,
                           optional=True, allow_finite_floats=True),
    "prediction_arb": _Feed("apex.prediction_arb.v1", "now_ms", _HOUR, critical=False, optional=True),
    "prime_admin": _Feed("apex.prime_admin.v1", "now_ms", _DAY, critical=False, optional=True),
    "alpha_combiner": _Feed("apex.alpha_combiner.v1", "now_ms", _HOUR, critical=False, optional=True),
    "regime_detector": _Feed("apex.regime_detector.v1", "now_ms", _HOUR, critical=True, optional=True),
    "compliance_surveillance": _Feed("apex.compliance_surveillance.v1", "now_ms", _HOUR,
                                     critical=True, optional=True),
    "treasury_yield": _Feed("apex.treasury_yield.v1", "generated_ms", _DAY, critical=True, optional=True),
    "funding_basis": _Feed("apex.funding_basis.v1", "now_ms", _HOUR, critical=False,
                           hash_field="content_sha256", optional=True),
    "mm_quoting": _Feed("apex.mm_quoting.v1", "now_ms", 15 * _MINUTE, critical=False,
                        hash_field="content_sha256", optional=True),
    "margin_tier": _Feed("apex.margin_tier.v1", "now_ms", _HOUR, critical=True,
                         hash_field="content_sha256", optional=True),
    "factor_hedge": _Feed("apex.factor_hedge.v1", "now_ms", _DAY, critical=False,
                          hash_field="content_sha256", optional=True),
    "venue_sla": _Feed("apex.venue_sla.v1", "now_ms", 15 * _MINUTE, critical=True,
                       hash_field="content_sha256", optional=True),
    "counterparty_credit": _Feed("apex.counterparty_credit.v1", "now_ms", _DAY, critical=True,
                                 hash_field="content_sha256", optional=True, clock_in_summary=True),
    "options_hedger": _Feed("apex.options_hedger.v1", "now_ms", 15 * _MINUTE, critical=True,
                            hash_field="content_sha256", optional=True,
                            allowed_keys=frozenset({"client_order_id"})),
    # Wave 12-16 zero-capital extraction engines (optional, $0 collateral)
    "zero_cap_orchestrator": _Feed("apex.zero_cap_meta_orchestrator.v1", "evaluated_at_ms", _DAY,
                                   critical=False, hash_field="report_sha256", optional=True),
    "multichain_venue_scorer": _Feed("apex.multichain_mev_venue_scorer.v1", "now_ms", _DAY,
                                     critical=False, hash_field="content_sha256", optional=True,
                                     allowed_keys=frozenset({"seed"})),
    "felix_cdp_watcher": _Feed("apex.felix_cdp_liquidation_watcher.v1", "now_ms", 15 * _MINUTE,
                               critical=False, hash_field="report_sha256", optional=True),
    "quiet_day_yield": _Feed("apex.quiet_day_yield_extractors.v1", "evaluated_at_ms", _HOUR,
                             critical=False, hash_field="report_sha256", optional=True),
    "sui_ptb_engine": _Feed("apex.sui_ptb_zero_contract_engine.v1", "evaluated_at_ms", 15 * _MINUTE,
                            critical=False, hash_field="plan_sha256", optional=True),
    "firepit_preliq_evc": _Feed("apex.firepit_preliq_evc_engine.v1", "evaluated_at_ms", _HOUR,
                                critical=False, hash_field="report_sha256", optional=True),
    # Wave 21 Master Strategy desk feeds (optional, backward-compatible)
    "usd_rate_map": _Feed("apex.usd_rate_map.v1", "as_of_ms", _HOUR, critical=False, optional=True),
    "meme_shield_desk": _Feed("apex.meme_desk.v1", "now_ms", 15 * _MINUTE, critical=False, optional=True),
    "liq_oracle_desk": _Feed("apex.liq_desk.cascade_and_radar.v1", "now_ms", 15 * _MINUTE,
                             critical=False, optional=True, allowed_keys=frozenset({"token"})),
    "ground_truth_desk": _Feed("apex.ground_truth.thermal_and_onchain.v1", "decision_ts_ms", _DAY,
                               critical=False, optional=True, allowed_keys=frozenset({"token"})),
    "weather_markets": _Feed("apex.weather_markets.i2.v1", "decision_ts_ms", _HOUR, critical=False, optional=True),
    # Wave 27 Solana speed-stack / LaserStream relay telemetry (optional, viewer-safe, paper/shadow only)
    "solana_speed_stack": _Feed("apex.solana_speed_stack.v1", "now_ms", 15 * _MINUTE, critical=False,
                                hash_field="content_sha256", optional=True),
}

_ZERO_CAP_FEEDS: tuple[str, ...] = (
    "zero_cap_orchestrator",
    "multichain_venue_scorer",
    "felix_cdp_watcher",
    "quiet_day_yield",
    "sui_ptb_engine",
    "firepit_preliq_evc",
)

_MASTER_STRATEGY_FEEDS: tuple[str, ...] = (
    "usd_rate_map",
    "meme_shield_desk",
    "liq_oracle_desk",
    "ground_truth_desk",
    "weather_markets",
)

_SOLANA_SPEED_FEEDS: tuple[str, ...] = (
    "solana_speed_stack",
)

# Solana speed-stack invariants and guards (Wave 27). The RSS guard is the relay's own memory budget;
# MarginFi v2 flash loans are fee-free, so the Kamino premium is measured against exactly 0 bp.
SOLANA_RSS_GUARD_MB = Decimal(500)
SOLANA_MARGINFI_V2_FLASH_FEE_BPS = Decimal(0)
_SOLANA_RUST_ENGINES: tuple[str, ...] = ("meme_shield", "jito_ev", "hl_alo", "solana_amm")
_SOLANA_RUST_STATES = frozenset({"RUST_ACTIVE", "PYTHON_FALLBACK", "DISABLED", "PARITY_MISMATCH"})
_SOLANA_BENCH_VERDICTS = frozenset({"GO", "NO_GO"})
_SOLANA_MAX_BLOCKERS = 16
# The relay snapshot is published to viewers, so anything that could name an endpoint, a key or a wallet is
# refused outright (the whole feed becomes INVALID) rather than scrubbed and trusted.
_SOLANA_BASE58 = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,}")
_SOLANA_URL = re.compile(
    r"(?i)[a-z][a-z0-9+.-]*://|\bwss?:|\bhttps?:|\bwww\.|"
    r"\b[a-z0-9-]+\.(?:com|io|net|org|xyz|dev|app|cloud|so|network|rpcpool)\b|"
    r"[?&;](?:api[-_]?key|token|secret|x-token)="
)
_SOLANA_BLOCKER = re.compile(r"[A-Za-z0-9_:-]{1,64}")
_SOLANA_PRIVATE_KEY_PARTS = ("url", "endpoint", "wallet", "address", "pubkey", "keypair", "hostname")

_DECIMAL_CANONICAL_FEEDS: frozenset[str] = frozenset({
    "liq_oracle_desk",
    "ground_truth_desk",
    "weather_markets",
})

_TICKER_TOKEN = re.compile(r"[A-Z0-9][A-Z0-9._-]{0,23}")


class _Rejected(ValueError):
    """Input rejection with a fixed, publishable reason."""


# --- input provenance (W35-E) ------------------------------------------------------------------------
# A row with this status came from a verified, fresh *offline fixture* (synthetic sample / red-team stress
# drill) while the caller declared `input_mode="live-public"`. It is shown, never scored: it adds nothing to
# the risk score, flags, compound alerts or the opportunity board, and it is not counted as blind coverage.
# Corrupt, stale, future or unsafe fixtures still fail closed as INVALID.
SIMULATED = "SIMULATED"
OFFLINE_FIXTURE_ORIGIN = "offline_fixture"
# Live-public mode is defined by these producers. A fixture standing in for one means its live refresh
# failed, so it is never quarantined: it fails closed as INVALID (blind coverage), never reads as calm.
LIVE_CORE_FEEDS: tuple[str, ...] = ("ops_sentinel", "telemetry_spine", "oev_oracle")


class SnapshotSet(dict):
    """Engine snapshots keyed by feed name that remember which entries are offline fixtures.

    Replacing an entry (`[]=`, `update`, `setdefault`, `|=`) drops its fixture mark, so a live overlay
    written over a sample baseline is scored as live evidence while untouched baselines stay fixtures.
    """

    def __init__(self, items=(), *, offline_fixture_feeds: Iterable[str] = ()):
        super().__init__(items)
        self._offline_fixture_feeds = {name for name in offline_fixture_feeds if isinstance(name, str)}

    @property
    def offline_fixture_feeds(self) -> frozenset[str]:
        return frozenset(name for name in self._offline_fixture_feeds if name in self)

    def mark_offline_fixture(self, name: str) -> None:
        if isinstance(name, str) and name in self:
            self._offline_fixture_feeds.add(name)

    def __setitem__(self, key, value) -> None:
        super().__setitem__(key, value)
        self._offline_fixture_feeds.discard(key)

    def update(self, *args, **kwargs) -> None:
        for key, value in dict(*args, **kwargs).items():
            self[key] = value

    def setdefault(self, key, default=None):
        if key not in self:
            self[key] = default
        return self[key]

    def __ior__(self, other):
        self.update(other)
        return self

    def copy(self) -> "SnapshotSet":
        return SnapshotSet(self, offline_fixture_feeds=self._offline_fixture_feeds)

    def __deepcopy__(self, memo):
        from copy import deepcopy

        return SnapshotSet({key: deepcopy(value, memo) for key, value in self.items()},
                           offline_fixture_feeds=self._offline_fixture_feeds)

    def __reduce__(self):
        return (_rebuild_snapshot_set, (dict(self), sorted(self._offline_fixture_feeds)))


def _rebuild_snapshot_set(items, fixtures):
    return SnapshotSet(items, offline_fixture_feeds=fixtures)


def _fixture_feeds(snapshots: Mapping, explicit) -> frozenset[str]:
    names = set(snapshots.offline_fixture_feeds) if isinstance(snapshots, SnapshotSet) else set()
    if explicit is not None:
        if isinstance(explicit, (str, bytes)) or not isinstance(explicit, Iterable):
            raise ValueError("offline_fixture_feeds must be an iterable of feed names")
        explicit = list(explicit)
        if any(not isinstance(name, str) for name in explicit):
            raise ValueError("offline_fixture_feeds must be an iterable of feed names")
        names.update(explicit)
    return frozenset(name for name in names if name in _FEEDS and name in snapshots)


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


def _validate_tree(
    value,
    *,
    allow_finite_floats: bool = False,
    allowed_keys: frozenset[str] = frozenset(),
) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if type(key) is not str:
                raise _Rejected("payload")
            if key not in allowed_keys and _private_key(key):
                raise _Rejected("forbidden_key")
            _validate_tree(item, allow_finite_floats=allow_finite_floats, allowed_keys=allowed_keys)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _validate_tree(item, allow_finite_floats=allow_finite_floats, allowed_keys=allowed_keys)
    elif isinstance(value, Decimal):
        _number(value)
    elif allow_finite_floats and type(value) is float:
        if not math.isfinite(value):
            raise _Rejected("payload")
    elif value is not None and not isinstance(value, (str, bool, int)):
        raise _Rejected("payload")


def _strip_sql_volatile(value):
    if isinstance(value, dict):
        return {
            key: _strip_sql_volatile(item)
            for key, item in value.items()
            if key not in {"elapsed_ms", "snapshot_sha256"}
        }
    if isinstance(value, list):
        return [_strip_sql_volatile(item) for item in value]
    return value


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


def _canonicalize_decimals(value):
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise _Rejected("payload")
        if value == 0:
            return "0"
        norm = value.normalize()
        rendered = format(norm, "f")
        if "." in rendered:
            rendered = rendered.rstrip("0").rstrip(".")
        return "0" if rendered in ("", "-0") else rendered
    if isinstance(value, dict):
        return {key: _canonicalize_decimals(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonicalize_decimals(item) for item in value]
    return value


def _wire_integrity(name: str, feed: _Feed, doc: dict) -> tuple[str, str, dict]:
    # Vol's Python API returns Decimals while its persisted form uses strings.
    if name == "vol_surface":
        doc = json.loads(vol_snapshot_json(doc))
    elif name in _DECIMAL_CANONICAL_FEEDS:
        doc = _canonicalize_decimals(doc)
    if not feed.stamped:
        return _digest(doc), "FINGERPRINTED", doc
    claimed = doc.get(feed.hash_field)
    if not isinstance(claimed, str) or not _HASH.fullmatch(claimed):
        raise _Rejected("integrity")
    if name == "sql_workbench":
        body = _strip_sql_volatile(doc)
    else:
        body = {key: value for key, value in doc.items() if key != feed.hash_field}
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
    container = _object(doc["summary"]) if feed.clock_in_summary else doc
    value = container[feed.clock]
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


def _sor_plan(doc, flags, board, metrics):
    summary = _object(doc["summary"])
    orders_planned = _natural(summary["orders_planned"])
    unfilled = _natural(summary["unfilled_order_count"])
    savings_usd = _number(summary["total_sor_savings_usd"])
    avg_cost_bp = _number(summary["avg_all_in_cost_bp"])
    rejections = _array(doc["rejections"])
    metrics["sor_orders_planned"] = orders_planned
    metrics["sor_unfilled_orders"] = unfilled
    metrics["sor_savings_usd"] = _text(savings_usd)
    metrics["sor_avg_all_in_cost_bp"] = _text(avg_cost_bp)
    if savings_usd > 0:
        board.append(_opportunity("sor_plan", "SOR_EXECUTION_SAVINGS", "portfolio",
                                  "total_sor_savings_usd", savings_usd, "100"))
    return "WARN" if unfilled > 0 or rejections else "OK"


def _liq_squeeze_radar(doc, flags, board, metrics):
    summary = _object(doc["summary"])
    raw_status = summary["status"]
    if raw_status == "NO_DATA":
        raise _Rejected("upstream_unavailable")
    if raw_status in _RANK:
        status = raw_status
    elif raw_status in ("PARTIAL", "INSUFFICIENT_DATA"):
        status = "WARN"
    else:
        raise _Rejected("payload")
    imminent = _natural(summary["imminent_squeeze_count"])
    long_cascade = _natural(summary["long_cascade_count"])
    total_liq_5pct = _number(summary["total_liq_within_5pct_usd"])
    metrics["liq_imminent_squeeze_count"] = imminent
    metrics["liq_long_cascade_count"] = long_cascade
    metrics["liq_within_5pct_usd"] = _text(total_liq_5pct)
    valid_regimes = {
        "BALANCED", "CROWDED_LONG", "CROWDED_SHORT",
        "SHORT_SQUEEZE_IMMINENT", "LONG_CASCADE_RISK", "INSUFFICIENT_DATA",
    }
    for row in _rows(doc["markets"]):
        regime = row["regime"]
        if regime not in valid_regimes:
            raise _Rejected("payload")
        if regime == "SHORT_SQUEEZE_IMMINENT":
            flags.add("SHORT_SQUEEZE_IMMINENT")
            status = _worst(status, "WARN")
            squeeze_score = _number(row["short_squeeze_score"])
            if squeeze_score > 0:
                board.append(_opportunity("liq_squeeze_radar", "SHORT_SQUEEZE_RADAR", row["coin"],
                                          "squeeze_score", squeeze_score, "50"))
        elif regime == "LONG_CASCADE_RISK":
            flags.add("LONG_CASCADE_RISK")
            status = _worst(status, "WARN")
            cascade_score = _number(row["long_cascade_score"])
            if cascade_score > 0:
                board.append(_opportunity("liq_squeeze_radar", "LONG_CASCADE_RADAR", row["coin"],
                                          "cascade_score", cascade_score, "50"))
    if imminent > 0:
        flags.add("SHORT_SQUEEZE_IMMINENT")
        status = _worst(status, "WARN")
    if long_cascade > 0:
        flags.add("LONG_CASCADE_RISK")
        status = _worst(status, "WARN")
    return _worst(status, "WARN" if _array(doc["rejections"]) else "OK")


def _sql_workbench(doc, flags, board, metrics):
    db_status = doc["db_status"]
    manifest_status = doc["manifest_status"]
    if db_status not in ("OK", "MISSING", "DUCKDB_UNAVAILABLE", "ERROR"):
        raise _Rejected("payload")
    if manifest_status not in ("OK", "MISSING", "ERROR"):
        raise _Rejected("payload")
    views = _natural(doc["registered_view_count"])
    warnings = _array(doc["warnings"])
    metrics["sql_workbench_views"] = views
    metrics["sql_workbench_db_status"] = db_status
    return "WARN" if db_status == "ERROR" or manifest_status == "ERROR" or warnings else "OK"


def _prediction_arb(doc, flags, board, metrics):
    summary = _object(doc["summary"])
    raw_status = summary["status"]
    if not isinstance(raw_status, str):
        raise _Rejected("payload")
    status_norm = raw_status.upper()
    if status_norm in ("OK", "NO_USABLE_MARKETS"):
        status = "OK"
    elif status_norm in _RANK:
        status = status_norm
    else:
        raise _Rejected("payload")
    actionable = _natural(summary["actionable_arb_count"])
    best_edge = summary.get("best_net_edge_bp")
    rejections = _array(summary["rejections"])
    metrics["prediction_actionable_arbs"] = actionable
    if best_edge is not None:
        metrics["prediction_best_net_edge_bp"] = _text(_number(best_edge))
    for opp in _rows(doc["cross_venue_opps"]) + _rows(doc["dutch_book_opps"]):
        edge_bp = _number(opp["net_edge_bp"])
        if edge_bp > 0 and not _boolean(opp.get("advisory_only", False)):
            board.append(_opportunity("prediction_arb", "PREDICTION_MARKET_ARB", opp["event_group"],
                                      "net_edge_bp", edge_bp, "200"))
    return _worst(status, "WARN" if rejections else "OK")


def _prime_admin(doc, flags, board, metrics):
    verdict = doc["signoff_verdict"]
    if verdict not in ("READY_FOR_SIGNOFF", "HOLD_BREAKS_OPEN"):
        raise _Rejected("payload")
    recon = _object(doc["reconciliation"])
    recon_status = recon["recon_status"]
    if not isinstance(recon_status, str):
        raise _Rejected("payload")
    crit_breaks = _natural(recon["crit_break_count"])
    acct_errors = _array(doc["accounting_errors"])
    rejections = _array(doc["rejections"])
    metrics["prime_admin_signoff"] = verdict
    metrics["prime_admin_crit_breaks"] = crit_breaks
    nav = doc.get("nav_summary")
    if nav is not None:
        metrics["prime_admin_net_nav_usd"] = _text(_number(_object(nav)["ending_fund_net_nav_usd"]))
    if crit_breaks > 0 or acct_errors:
        flags.add("PRIME_RECON_BREAK")
        return "CRIT"
    if verdict != "READY_FOR_SIGNOFF" or recon_status != "CLEAN" or rejections:
        return "WARN"
    return "OK"


def _alpha_combiner(doc, flags, board, metrics):
    pm = _object(doc["portfolio_metrics"])
    active = _natural(pm["active_asset_count"])
    gross = _number(pm["gross_leverage"])
    net = _number(pm["net_exposure"])
    flatten = _boolean(pm["flatten_enforced"])
    reduce_only = _boolean(pm["reduce_only_enforced"])
    rejections = _array(doc["rejections"])
    metrics["alpha_active_assets"] = active
    metrics["alpha_gross_leverage"] = _text(gross)
    metrics["alpha_net_exposure"] = _text(net)
    for asset, score_val in _object(doc["combined_scores"]).items():
        score = _number(score_val)
        if score != 0:
            board.append(_opportunity("alpha_combiner", "COMBINED_ALPHA_SIGNAL", asset,
                                      "combined_score", score, "0.5", bidirectional=True))
    return "WARN" if flatten or reduce_only or rejections else "OK"


def _regime_detector(doc, flags, board, metrics):
    regime = doc["regime"]
    valid_regimes = {
        "LIQUIDITY_CRUNCH", "CORRELATION_BREAKDOWN_CRISIS",
        "VOL_EXPANSION", "TRENDING_CALM", "MEAN_REVERTING_RANGE", "UNDETERMINED",
    }
    if regime not in valid_regimes:
        raise _Rejected("payload")
    fail_closed = _boolean(doc["fail_closed"])
    turb_spike = _boolean(doc["turbulence_spike"])
    ar = doc.get("absorption_ratio")
    turb = doc.get("turbulence_index")
    rejections = _array(doc["rejections"])
    metrics["regime_current"] = regime
    if ar is not None:
        metrics["regime_absorption_ratio"] = _text(_number(ar))
    if turb is not None:
        metrics["regime_turbulence_index"] = _text(_number(turb))
    if regime == "CORRELATION_BREAKDOWN_CRISIS":
        flags.add("REGIME_CORRELATION_BREAKDOWN_CRISIS")
        return "CRIT"
    if regime == "LIQUIDITY_CRUNCH":
        flags.add("REGIME_LIQUIDITY_CRUNCH")
        return "CRIT"
    if regime in ("VOL_EXPANSION", "UNDETERMINED") or fail_closed or turb_spike or rejections:
        return "WARN"
    return "OK"


def _compliance_surveillance(doc, flags, board, metrics):
    summary = _object(doc["summary"])
    verdict = summary["compliance_verdict"]
    if verdict not in ("CLEAR", "REVIEW_REQUIRED", "ESCALATE_CRIT"):
        raise _Rejected("payload")
    wash = _natural(summary["wash_alerts"])
    spoof = _natural(summary["spoofing_alerts"])
    mark_close = _natural(summary["marking_close_alerts"])
    three_plane = _natural(summary["three_plane_breaches"])
    blocked_openings = _natural(summary["blocked_openings"])
    alerts = _rows(doc["surveillance_alerts"])
    rejections = _array(doc["rejections"])
    metrics["compliance_verdict"] = verdict
    metrics["compliance_three_plane_breaches"] = three_plane
    metrics["compliance_blocked_openings"] = blocked_openings
    critical_alert = any(
        row.get("severity") == "CRIT"
        or row.get("code") in {"THREE_PLANE_BREACH", "THREE_PLANE_AUDIT_BREACH"}
        for row in alerts
    )
    if verdict == "ESCALATE_CRIT" or three_plane > 0 or critical_alert:
        flags.add("COMPLIANCE_CRITICAL_BREACH")
        return "CRIT"
    if verdict == "REVIEW_REQUIRED" or wash > 0 or spoof > 0 or mark_close > 0 or blocked_openings > 0 or rejections:
        flags.add("COMPLIANCE_REVIEW")
        return "WARN"
    return "OK"


def _treasury_yield(doc, flags, board, metrics):
    summary = _object(doc["summary"])
    floor_met = _boolean(summary["liquidity_floor_met"])
    curr_floor_met = _boolean(summary["current_liquidity_floor_met"])
    t0_share = _number(summary["t0_instant_share_pct"])
    curr_t0_share = _number(summary["current_t0_instant_share_pct"])
    pickup = _number(summary["annual_yield_pickup_usd"])
    stressed = _array(summary["stressed_venues"])
    rejections = _array(doc["rejections"])
    metrics["treasury_t0_instant_share_pct"] = _text(curr_t0_share)
    metrics["treasury_target_t0_share_pct"] = _text(t0_share)
    metrics["treasury_annual_yield_pickup_usd"] = _text(pickup)
    metrics["treasury_liquidity_floor_met"] = floor_met and curr_floor_met
    if pickup > 0:
        board.append(_opportunity("treasury_yield", "TREASURY_YIELD_PICKUP", "treasury",
                                  "annual_yield_pickup_usd", pickup, "25000"))
    if not floor_met or not curr_floor_met:
        flags.add("TREASURY_LIQUIDITY_CRUNCH")
        return "CRIT"
    if stressed or rejections:
        return "WARN"
    return "OK"


def _funding_basis(doc, flags, board, metrics):
    summary = _object(doc["summary"])
    eligible = _natural(summary["eligible_count"])
    _natural(summary["opportunity_count"])
    gross_target = _number(summary["gross_target_usd"])
    warnings = _array(doc["risk_warnings"])
    metrics["funding_basis_eligible_count"] = eligible
    metrics["funding_basis_gross_target_usd"] = _text(gross_target)
    for opp in _rows(doc["opportunities"]):
        if _boolean(opp["eligible"]):
            net_apr = _number(opp["net_apr_pct"])
            if net_apr > 0:
                board.append(_opportunity("funding_basis", "FUNDING_BASIS_CARRY", opp["symbol"],
                                          "net_apr_pct", net_apr, "25"))
    return "WARN" if warnings else "OK"


def _mm_quoting(doc, flags, board, metrics):
    summary = _object(doc["summary"])
    market_count = _natural(summary["market_count"])
    quoted = _natural(summary["quoted_markets"])
    reduce_only = _natural(summary["reduce_only_markets"])
    warn_count = _natural(summary["risk_warning_count"])
    warnings = _array(doc["risk_warnings"])
    if warn_count != len(warnings):
        raise _Rejected("payload")
    metrics["mm_quoted_markets"] = quoted
    metrics["mm_reduce_only_markets"] = reduce_only
    if market_count > 0 and quoted == 0:
        flags.add("MM_QUOTES_HALTED")
        return "CRIT"
    if reduce_only > 0 or warnings:
        flags.add("MM_TOXIC_PULL")
        return "WARN"
    return "OK"


def _margin_tier(doc, flags, board, metrics):
    summary = _object(doc["summary"])
    grade = summary["worst_survival_grade"]
    if grade not in ("SAFE", "WATCH", "REDUCE_CAPS", "EMERGENCY_DELEVERAGE"):
        raise _Rejected("payload")
    oi_util = _number(summary["oi_utilization"])
    max_bad_debt = _number(summary["max_gross_bad_debt_usd"])
    cascade = _object(doc["cascade_stress"])
    scenarios = _rows(cascade["scenarios"])
    adl_any = any(_boolean(row["adl_triggered"]) for row in scenarios)
    warnings = _array(doc["risk_warnings"])
    metrics["margin_worst_survival_grade"] = grade
    metrics["margin_oi_utilization"] = _text(oi_util)
    metrics["margin_max_bad_debt_usd"] = _text(max_bad_debt)
    metrics["margin_adl_triggered"] = adl_any
    if grade == "EMERGENCY_DELEVERAGE":
        flags.add("MARGIN_EMERGENCY_DELEVERAGE")
    if adl_any:
        flags.add("MARGIN_ADL_TRIGGERED")
    if grade == "EMERGENCY_DELEVERAGE" or adl_any:
        return "CRIT"
    if grade in ("WATCH", "REDUCE_CAPS") or warnings:
        return "WARN"
    return "OK"


def _factor_hedge(doc, flags, board, metrics):
    summary = _object(doc["summary"])
    gross = _number(summary["gross_notional_usd"])
    breaches = _rows(doc["mandate_breaches"])
    warnings = _array(doc["risk_warnings"])
    metrics["factor_gross_notional_usd"] = _text(gross)
    metrics["factor_mandate_breaches"] = len(breaches)
    if breaches:
        flags.add("FACTOR_MANDATE_BREACH")
        return "WARN"
    return "WARN" if warnings else "OK"


def _venue_sla(doc, flags, board, metrics):
    summary = _object(doc["summary"])
    state_counts = _object(summary["state_counts"])
    circuit_open = _natural(state_counts["CIRCUIT_OPEN"])
    reduce_only = _natural(state_counts["REDUCE_ONLY"])
    degraded = _natural(state_counts["DEGRADED"])
    failover = _object(doc["failover_plan"])
    global_halt = _boolean(failover["global_routing_halt"])
    plan_venues = _rows(failover["venues"])
    alerts = _rows(doc["alerts"])
    has_circuit_open = circuit_open > 0 or any(row["state"] == "CIRCUIT_OPEN" for row in plan_venues)
    metrics["venue_sla_global_halt"] = global_halt
    metrics["venue_sla_circuit_open"] = circuit_open
    metrics["venue_sla_degraded"] = degraded
    if global_halt:
        flags.add("VENUE_SLA_GLOBAL_HALT")
    if has_circuit_open:
        flags.add("VENUE_SLA_CIRCUIT_OPEN")
    if global_halt or has_circuit_open:
        return "CRIT"
    if reduce_only > 0 or degraded > 0 or alerts:
        return "WARN"
    return "OK"


def _counterparty_credit(doc, flags, board, metrics):
    summary = _object(doc["summary"])
    total_ecl = _number(summary["total_expected_credit_loss_usd"])
    total_exp = _number(summary["total_exposure_usd"])
    counterparties = _rows(doc["counterparties"])
    alerts = _rows(doc["alerts"])
    actions = _rows(_object(doc["rebalance_plan"])["actions"])
    default_watch = any(row["credit_rating"] == "DEFAULT_WATCH" for row in counterparties)
    evacuate = any(row["action"] == "EVACUATE_IMMEDIATELY" for row in actions)
    withdrawals_halted = any(_boolean(row["withdrawals_halted"]) for row in counterparties)
    metrics["counterparty_expected_credit_loss_usd"] = _text(total_ecl)
    metrics["counterparty_total_exposure_usd"] = _text(total_exp)
    metrics["counterparty_evacuation_required"] = default_watch or evacuate
    if default_watch:
        flags.add("COUNTERPARTY_DEFAULT_WATCH")
    if evacuate:
        flags.add("COUNTERPARTY_EVACUATE_IMMEDIATELY")
    if default_watch or evacuate or withdrawals_halted:
        return "CRIT"
    if alerts or any(row["action"] == "TRIM_TO_CAP" for row in actions):
        return "WARN"
    return "OK"


def _options_hedger(doc, flags, board, metrics):
    summary = _object(doc["summary"])
    if not _boolean(summary["telemetry_valid"]):
        raise _Rejected("upstream_unavailable")
    short_gamma_flag = _boolean(summary["short_gamma_convexity_flag"])
    high_pin = _natural(summary["high_pin_risk_count"])
    watch_pin = _natural(summary["watch_pin_risk_count"])
    warnings = _array(doc["risk_warnings"])
    pin_alerts = _rows(doc["pin_risk_alerts"])
    has_high_pin = (
        high_pin > 0
        or "HIGH_PIN_RISK" in warnings
        or any(row.get("severity") == "HIGH_PIN_RISK" for row in pin_alerts)
    )
    totals = _object(summary["totals"])
    metrics["options_dollar_delta_usd"] = _text(_number(totals["dollar_delta_usd"]))
    metrics["options_dollar_gamma_1pct_usd"] = _text(_number(totals["dollar_gamma_1pct_usd"]))
    metrics["options_high_pin_risk_count"] = high_pin
    metrics["options_short_gamma_convexity_flag"] = short_gamma_flag
    if short_gamma_flag:
        flags.add("SHORT_GAMMA_CONVEXITY")
    if has_high_pin:
        flags.add("HIGH_PIN_RISK")
    if short_gamma_flag and has_high_pin:
        return "CRIT"
    if short_gamma_flag or has_high_pin or watch_pin > 0 or warnings:
        return "WARN"
    return "OK"


def _reject_non_int_seed(value) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "seed" and type(item) is not int:
                raise _Rejected("forbidden_key")
            _reject_non_int_seed(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _reject_non_int_seed(item)


def _norm_chain_key(value) -> str:
    if not isinstance(value, str):
        raise _Rejected("payload")
    raw = re.sub(r"[^a-z0-9]", "", value.casefold())
    aliases = {
        "hyperevm": "hyperevm",
        "avalanche": "avalanche",
        "avax": "avalanche",
        "xlayer": "xlayer",
        "sui": "sui",
        "suiptb": "sui",
        "flare": "flare",
        "plasma": "plasma",
        "robinhood": "robinhood",
        "arc": "arc",
    }
    return aliases.get(raw, raw[:32])


def _zero_cap_orchestrator(doc, flags, board, metrics, extra=None):
    summary = _object(doc["summary"])
    allocation = _object(doc["allocation"])
    breaker = _object(doc["revert_breaker"])
    collateral = _number(doc["collateral_budget_usd"])
    if collateral != 0:
        raise _Rejected("payload")
    tier_label = _label(summary["tier_label"])
    funded_count = _natural(summary["funded_venue_count"])
    active_chains = _natural(summary["active_chain_count"])
    halted_chains = _natural(summary["halted_chain_count"])
    global_halt = _boolean(summary["global_halt_active"])
    all_crash_ok = _boolean(summary["all_crash_reserves_ok"])
    conservation_ok = _boolean(summary["conservation_ok"])
    breaker_state = summary["global_breaker_state"]
    if breaker_state not in ("RUNNING", "PARTIAL_CHAIN_HALT", "HALT_PORTFOLIO_24H_CAP"):
        raise _Rejected("payload")
    if _boolean(breaker["global_halt_active"]) != global_halt:
        raise _Rejected("payload")
    total_budget = _number(summary["total_budget_usd"])
    alloc_infra = _number(summary["allocated_infra_usd"])
    alloc_gas = _number(summary["allocated_gas_usd"])
    unalloc = _number(summary["unallocated_reserve_usd"])
    if alloc_infra + alloc_gas + unalloc != total_budget:
        raise _Rejected("payload")
    daily_net = _number(allocation["total_expected_daily_net_usd"])
    tail_daily = _number(allocation["total_expected_tail_daily_ev_usd"])
    risk_adj = _number(allocation["total_risk_adjusted_daily_ev_usd"])

    funded_by_chain: dict[str, dict[str, str]] = {}
    for row in _rows(allocation["funded_venues"]):
        if _number(row["collateral_allocated_usd"]) != 0:
            raise _Rejected("payload")
        ckey = _norm_chain_key(row["chain"])
        dnet = _number(row["expected_daily_net_usd"])
        dtail = _number(row["expected_tail_daily_ev_usd"])
        funded_by_chain[ckey] = {
            "daily_net_usd": _text(dnet),
            "tail_daily_ev_usd": _text(dtail),
            "total_daily_ev_usd": _text(dnet + dtail),
            "status": "FUNDED_PASSIVE" if _boolean(row.get("is_crash_watchdog", False)) else "FUNDED_ACTIVE",
        }

    metrics["zero_cap_tier_label"] = tier_label
    metrics["zero_cap_funded_venues"] = funded_count
    metrics["zero_cap_active_chains"] = active_chains
    metrics["zero_cap_halted_chains"] = halted_chains
    metrics["zero_cap_breaker_state"] = breaker_state
    metrics["zero_cap_total_budget_usd"] = _text(total_budget)
    metrics["zero_cap_allocated_infra_usd"] = _text(alloc_infra)
    metrics["zero_cap_allocated_gas_usd"] = _text(alloc_gas)
    metrics["zero_cap_expected_daily_net_usd"] = _text(daily_net)
    metrics["zero_cap_expected_tail_daily_ev_usd"] = _text(tail_daily)
    metrics["zero_cap_risk_adjusted_daily_ev_usd"] = _text(risk_adj)
    metrics["zero_cap_crash_reserves_ok"] = all_crash_ok
    if extra is not None:
        extra["orchestrator_venues"] = funded_by_chain
        extra["orchestrator_summary"] = {
            "tier_label": tier_label,
            "breaker_state": breaker_state,
            "crash_reserves_ok": all_crash_ok,
            "total_budget_usd": _text(total_budget),
            "allocated_infra_usd": _text(alloc_infra),
            "allocated_gas_usd": _text(alloc_gas),
            "funded_venue_count": funded_count,
            "active_chain_count": active_chains,
            "halted_chain_count": halted_chains,
            "expected_daily_net_usd": _text(daily_net),
            "expected_tail_daily_ev_usd": _text(tail_daily),
            "risk_adjusted_daily_ev_usd": _text(risk_adj),
        }
    if risk_adj > 0:
        board.append(_opportunity("zero_cap_orchestrator", "ZERO_CAP_FLEET_EV", tier_label,
                                  "risk_adjusted_daily_ev_usd", risk_adj, "500"))
    if global_halt or breaker_state == "HALT_PORTFOLIO_24H_CAP" or not conservation_ok or not all_crash_ok:
        flags.add("ZERO_CAP_BREAKER_HALT")
        return "CRIT"
    if halted_chains > 0 or breaker_state == "PARTIAL_CHAIN_HALT":
        flags.add("ZERO_CAP_PARTIAL_HALT")
        return "WARN"
    return "OK"


def _multichain_venue_scorer(doc, flags, board, metrics, extra=None):
    _reject_non_int_seed(doc)
    summary = _object(doc["summary"])
    venues_eval = _natural(summary["venues_evaluated"])
    chains_cov = _natural(summary["chains_covered"])
    tier_counts = _object(summary["tier_counts"])
    deploy_now_count = _natural(tier_counts.get("DEPLOY_NOW", 0))
    deploy_now_ev = _number(summary["deploy_now_total_net_daily_usd"])
    top_vid = _label(summary["top_venue_id"]) if summary.get("top_venue_id") is not None else "none"
    top_ev = _number(summary["top_venue_net_daily_usd"]) if summary.get("top_venue_net_daily_usd") is not None else Decimal(0)
    causality_ok = summary.get("causality_proof_passed")
    if causality_ok is not None:
        causality_ok = _boolean(causality_ok)

    valid_tiers = {"DEPLOY_NOW", "NEXT_WAVE", "WATCHLIST", "AVOID_SATURATED"}
    chain_ev: dict[str, Decimal] = {}
    chain_tier: dict[str, str] = {}
    tier_ord = {"DEPLOY_NOW": 0, "NEXT_WAVE": 1, "WATCHLIST": 2, "AVOID_SATURATED": 3}
    for row in _rows(doc["rankings"]):
        tier = row["tier"]
        if tier not in valid_tiers:
            raise _Rejected("payload")
        coll = _number(row["collateral_required_usd"])
        net_daily = _number(row["expected_net_daily_usd"])
        ckey = _norm_chain_key(row["chain"])
        if coll == 0:
            if net_daily > 0:
                chain_ev[ckey] = chain_ev.get(ckey, Decimal(0)) + net_daily
            prev = chain_tier.get(ckey)
            if prev is None or tier_ord[tier] < tier_ord[prev]:
                chain_tier[ckey] = tier
            if tier == "DEPLOY_NOW" and net_daily > 0:
                board.append(_opportunity("multichain_venue_scorer", "MULTICHAIN_ZERO_CAP_VENUE",
                                          row["venue_id"], "expected_net_daily_usd", net_daily, "50"))

    metrics["multichain_venues_evaluated"] = venues_eval
    metrics["multichain_chains_covered"] = chains_cov
    metrics["multichain_deploy_now_count"] = deploy_now_count
    metrics["multichain_deploy_now_daily_ev_usd"] = _text(deploy_now_ev)
    metrics["multichain_top_venue_id"] = top_vid
    metrics["multichain_top_venue_net_daily_usd"] = _text(top_ev)
    if extra is not None:
        extra["scorer_chain_ev"] = {k: _text(v) for k, v in chain_ev.items()}
        extra["scorer_chain_tier"] = chain_tier
        extra["scorer_summary"] = {
            "venues_evaluated": venues_eval,
            "chains_covered": chains_cov,
            "deploy_now_count": deploy_now_count,
            "deploy_now_total_net_daily_usd": _text(deploy_now_ev),
            "top_venue_id": top_vid,
        }
    if causality_ok is False:
        return "WARN"
    if venues_eval > 0 and deploy_now_count == 0:
        return "WARN"
    return "OK"


def _felix_cdp_watcher(doc, flags, board, metrics, extra=None):
    zero_cap = _boolean(doc["zero_capital_required"])
    flash_req = _boolean(doc["flash_loan_required"])
    if not zero_cap or flash_req:
        raise _Rejected("payload")
    evaluation = _object(doc["evaluation"])
    eval_status = _severity(evaluation["status"])
    eval_fail_closed = _boolean(evaluation["fail_closed"])
    summary = _object(evaluation["summary"])
    cliff = _object(doc["cliff_ladder"])
    cliff_fail_closed = _boolean(cliff["fail_closed"])

    actionable = _natural(summary["actionable_troves"])
    liquidatable = _natural(summary["liquidatable_troves"])
    branches_fc = _natural(summary["branches_fail_closed"])
    recovery_branches = _array(summary["branches_in_recovery_mode"])
    liq_debt = _number(summary["liquidatable_debt_usd"])
    exp_net = _number(summary["expected_net_profit_usd"])
    risk_adj = _number(summary["risk_adjusted_net_profit_usd"])
    gross_comp = _number(summary["gross_comp_usd"])

    metrics["felix_cdp_actionable_troves"] = actionable
    metrics["felix_cdp_liquidatable_troves"] = liquidatable
    metrics["felix_cdp_liquidatable_debt_usd"] = _text(liq_debt)
    metrics["felix_cdp_expected_net_ev_usd"] = _text(exp_net)
    metrics["felix_cdp_risk_adjusted_ev_usd"] = _text(risk_adj)
    metrics["felix_cdp_recovery_branches_count"] = len(recovery_branches)
    if extra is not None:
        extra["felix_cdp"] = {
            "actionable_troves": actionable,
            "liquidatable_troves": liquidatable,
            "liquidatable_debt_usd": _text(liq_debt),
            "gross_comp_usd": _text(gross_comp),
            "expected_net_ev_usd": _text(exp_net),
            "risk_adjusted_ev_usd": _text(risk_adj),
            "recovery_branches_count": len(recovery_branches),
            "flash_loan_required": False,
        }
    if risk_adj > 0:
        board.append(_opportunity("felix_cdp_watcher", "FELIX_CDP_ZERO_CAP_LIQ", "felix_feusd",
                                  "risk_adjusted_net_profit_usd", risk_adj, "250"))
    if eval_fail_closed or cliff_fail_closed or eval_status == "CRIT":
        flags.add("FELIX_CDP_FAIL_CLOSED")
        return "CRIT"
    if branches_fc > 0 or eval_status == "WARN":
        return "WARN"
    return "OK"


def _quiet_day_yield(doc, flags, board, metrics, extra=None):
    summary = _object(doc["summary"])
    pnl_conserved = _boolean(summary["pnl_conserved"])
    zero_coll = _boolean(summary["zero_collateral_verified"])
    active_v = _natural(summary["active_verticals_count"])
    exec_cnt = _natural(summary["total_executable_count"])
    daily_ev = _number(summary["total_daily_expected_net_usd"])
    proj_30d = _number(summary["projected_30d_quiet_day_net_usd"])
    causality = summary.get("causality_passed")
    if causality is not None:
        causality = _boolean(causality)

    breakdown = _object(doc["vertical_breakdown"])
    vb_ev: dict[str, str] = {}
    for vkey in ("llamma_band_arb", "avantis_keeper", "euler_feeflow", "pendle_parity"):
        if vkey in breakdown:
            vrow = _object(breakdown[vkey])
            vb_ev[vkey] = _text(_number(vrow["daily_expected_net_usd"]))

    metrics["quiet_day_active_verticals"] = active_v
    metrics["quiet_day_executable_count"] = exec_cnt
    metrics["quiet_day_daily_expected_net_usd"] = _text(daily_ev)
    metrics["quiet_day_projected_30d_net_usd"] = _text(proj_30d)
    if extra is not None:
        extra["quiet_day"] = {
            "active_verticals": active_v,
            "executable_count": exec_cnt,
            "daily_expected_net_usd": _text(daily_ev),
            "projected_30d_net_usd": _text(proj_30d),
            "llamma_daily_ev_usd": vb_ev.get("llamma_band_arb", "0"),
            "avantis_daily_ev_usd": vb_ev.get("avantis_keeper", "0"),
            "euler_feeflow_daily_ev_usd": vb_ev.get("euler_feeflow", "0"),
            "pendle_daily_ev_usd": vb_ev.get("pendle_parity", "0"),
        }
    if daily_ev > 0:
        board.append(_opportunity("quiet_day_yield", "QUIET_DAY_ZERO_CAP_YIELD", "quiet_day_suite",
                                  "total_daily_expected_net_usd", daily_ev, "500"))
    if not pnl_conserved or not zero_coll:
        flags.add("QUIET_DAY_INVARIANT_BREACH")
        return "CRIT"
    if causality is False:
        return "WARN"
    return "OK"


def _sui_ptb_engine(doc, flags, board, metrics, extra=None):
    contracts_req = _natural(doc["contracts_deployed_required"])
    if contracts_req != 0:
        raise _Rejected("payload")
    raw_status = doc["status"]
    if not isinstance(raw_status, str) or raw_status not in ("OK", "WARN", "CRIT", "FAIL_CLOSED"):
        raise _Rejected("payload")
    fc_reasons = _array(doc["fail_closed_reasons"])
    summary = _object(doc["summary"])
    hot_potato_ok = _boolean(summary["all_hot_potato_invariants_valid"])
    pnl_exact = _boolean(summary["pnl_conservation_exact"])
    max_cmds = _natural(summary["max_ptb_commands_used"])
    cmd_limit = _natural(summary["ptb_command_limit"])
    if cmd_limit < 1 or max_cmds > cmd_limit:
        raise _Rejected("payload")
    exec_cnt = _natural(summary["executable_count"])
    db_zero = _natural(summary["deepbook_zero_fee_plans"])
    lst_cnt = _natural(summary["lst_executable_count"])
    liq_cnt = _natural(summary["liquidation_executable_count"])
    bucket_cnt = _natural(summary["bucket_usdb_executable_count"])
    rej_cnt = _natural(summary["rejected_count"])
    exp_ev = _number(summary["total_expected_net_ev_usd"])
    net_profit = _number(summary["total_net_profit_usd"])

    metrics["sui_ptb_contracts_required"] = 0
    metrics["sui_ptb_executable_count"] = exec_cnt
    metrics["sui_ptb_deepbook_zero_fee_plans"] = db_zero
    metrics["sui_ptb_expected_net_ev_usd"] = _text(exp_ev)
    metrics["sui_ptb_net_profit_usd"] = _text(net_profit)
    if extra is not None:
        extra["sui_ptb"] = {
            "contracts_deployed_required": 0,
            "executable_count": exec_cnt,
            "deepbook_zero_fee_plans": db_zero,
            "lst_executable_count": lst_cnt,
            "liquidation_executable_count": liq_cnt,
            "bucket_usdb_executable_count": bucket_cnt,
            "expected_net_ev_usd": _text(exp_ev),
            "net_profit_usd": _text(net_profit),
            "hot_potato_valid": hot_potato_ok,
        }
    if exp_ev > 0:
        board.append(_opportunity("sui_ptb_engine", "SUI_ZERO_CONTRACT_PTB", "sui_deepbook_ptb",
                                  "total_expected_net_ev_usd", exp_ev, "500"))
    if not hot_potato_ok or not pnl_exact or raw_status in ("FAIL_CLOSED", "CRIT") or fc_reasons:
        flags.add("SUI_PTB_FAIL_CLOSED")
        return "CRIT"
    if rej_cnt > 0 or raw_status == "WARN":
        return "WARN"
    return "OK"


def _firepit_preliq_evc(doc, flags, board, metrics, extra=None):
    summary = _object(doc["summary"])
    pnl_conserved = _boolean(summary["pnl_conserved"])
    zero_coll = _boolean(summary["zero_collateral_verified"])
    active_v = _natural(summary["active_verticals_count"])
    exec_cnt = _natural(summary["total_executable_count"])
    daily_ev = _number(summary["total_daily_expected_net_usd"])
    fp_alpha = _number(summary["firepit_total_long_tail_alpha_usd"])
    preliq_wins = _natural(summary["morpho_preliq_exclusive_wins"])
    euler_wins = _natural(summary["euler_nonzero_subaccount_wins"])
    alg_wins = _natural(summary["algebra_static_bot_blindspot_wins"])
    causality = summary.get("causality_passed")
    if causality is not None:
        causality = _boolean(causality)

    breakdown = _object(doc["vertical_breakdown"])
    vb_ev: dict[str, str] = {}
    for vkey in ("firepit_tokenjar_release", "morpho_preliq_irm", "euler_evc_liquidation", "keeper_and_algebra_decay"):
        if vkey in breakdown:
            vrow = _object(breakdown[vkey])
            vb_ev[vkey] = _text(_number(vrow["daily_expected_net_usd"]))

    metrics["firepit_preliq_active_verticals"] = active_v
    metrics["firepit_preliq_executable_count"] = exec_cnt
    metrics["firepit_preliq_daily_expected_net_usd"] = _text(daily_ev)
    metrics["firepit_long_tail_alpha_usd"] = _text(fp_alpha)
    metrics["morpho_preliq_exclusive_wins"] = preliq_wins
    metrics["euler_evc_nonzero_wins"] = euler_wins
    metrics["algebra_fee_decay_wins"] = alg_wins
    if extra is not None:
        extra["firepit_preliq_evc"] = {
            "active_verticals": active_v,
            "executable_count": exec_cnt,
            "daily_expected_net_usd": _text(daily_ev),
            "firepit_daily_ev_usd": vb_ev.get("firepit_tokenjar_release", "0"),
            "morpho_preliq_daily_ev_usd": vb_ev.get("morpho_preliq_irm", "0"),
            "euler_evc_daily_ev_usd": vb_ev.get("euler_evc_liquidation", "0"),
            "keeper_algebra_daily_ev_usd": vb_ev.get("keeper_and_algebra_decay", "0"),
            "firepit_long_tail_alpha_usd": _text(fp_alpha),
            "morpho_preliq_exclusive_wins": preliq_wins,
            "euler_nonzero_subaccount_wins": euler_wins,
            "algebra_fee_decay_wins": alg_wins,
        }
    if daily_ev > 0:
        board.append(_opportunity("firepit_preliq_evc", "FIREPIT_PRELIQ_EVC_GEMS", "hidden_gems_suite",
                                  "total_daily_expected_net_usd", daily_ev, "500"))
    if not pnl_conserved or not zero_coll:
        flags.add("FIREPIT_PRELIQ_INVARIANT_BREACH")
        return "CRIT"
    if causality is False:
        return "WARN"
    return "OK"


def _reject_non_symbol_token(value) -> None:
    """When `token` is allow-listed as an asset ticker, reject any non-ticker or secret-like string."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "token":
                if not isinstance(item, str) or _PRIVATE_VALUE.search(item) or not _TICKER_TOKEN.fullmatch(item):
                    raise _Rejected("forbidden_key")
            _reject_non_symbol_token(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _reject_non_symbol_token(item)


def _usd_rate_map(doc, flags, board, metrics, extra=None):
    summary = _object(doc["summary"])
    stress = _object(doc["stress_gate"])
    valid_boxes = _natural(summary["valid_box_count"])
    valid_rates = _natural(summary["valid_rate_count"])
    rejected_inputs = _array(doc["rejected_inputs"])
    if _natural(summary["rejected_count"]) != len(rejected_inputs):
        raise _Rejected("payload")

    regime = stress["regime"]
    if regime not in ("NORMAL", "ELEVATED", "STRESS", "CRISIS", "UNKNOWN_FAIL_CLOSED"):
        raise _Rejected("payload")
    allow_borrow = _boolean(stress["allow_new_borrowing"])
    lend_spike = _boolean(stress["lend_into_spike"])
    sleeve_mult = _number(stress["sleeve_leverage_multiplier"])
    raw_box_bp = stress.get("box_over_tbill_bp")
    box_bp = None if raw_box_bp is None else _number(raw_box_bp)
    raw_deribit_bp = stress.get("deribit_over_tbill_bp")
    deribit_bp = None if raw_deribit_bp is None else _number(raw_deribit_bp)

    borrow_ladder = _rows(doc["borrow_ladder"])
    lend_ladder = _rows(doc["lend_carry_ladder"])
    box_spreads = _rows(doc["box_spreads"])
    rate_quotes = _rows(doc["rate_quotes"])

    cb = summary.get("cheapest_borrow")
    cb = _object(cb) if cb is not None else (borrow_ladder[0] if borrow_ladder else None)
    hc = summary.get("highest_carry_or_lend")
    hc = _object(hc) if hc is not None else (lend_ladder[0] if lend_ladder else None)

    cb_id = _label(cb["quote_id"]) if cb is not None else None
    cb_venue = _label(cb["venue"]) if cb is not None else None
    cb_inst = _label(cb["instrument"]) if cb is not None else None
    cb_apr = _number(cb["effective_borrow_apr_pct"]) if cb is not None else None

    hc_id = _label(hc["quote_id"]) if hc is not None else None
    hc_venue = _label(hc["venue"]) if hc is not None else None
    hc_inst = _label(hc["instrument"]) if hc is not None else None
    hc_apr = _number(hc["effective_lend_carry_apr_pct"]) if hc is not None else None

    net_edge = None
    if cb_apr is not None and hc_apr is not None:
        net_edge = (hc_apr - cb_apr).quantize(Decimal("0.0001"))
        raw_headline = summary.get("headline_net_spread_pct")
        if raw_headline is not None and (_number(raw_headline) - net_edge).copy_abs() > Decimal("0.01"):
            raise _Rejected("payload")

    unified: list[tuple[Decimal, str, dict]] = []
    for box in box_spreads:
        qid = _label(box["quote_id"])
        venue = _label(box["venue"])
        cat = "DERIBIT_BOX" if venue.lower() == "deribit" else "SPX_BOX"
        inst = _label(f"{box['underlying']}_BOX_{box['tenor_label']}")
        tenor = _label(box["tenor_label"])
        mid_apr = _number(box["mid_apr_simple_pct"])
        bor_apr = _number(box["borrow_apr_simple_pct"])
        lend_apr = _number(box["lend_apr_simple_pct"])
        drag_apr = _number(box["borrow_cost_drag_apr_pct"])
        liq_usd = _number(box["available_notional_usd"])
        offshore = _boolean(box["is_offshore"])
        hl = "CHEAPEST_BORROW" if qid == cb_id else ("HIGHEST_YIELD" if qid == hc_id else "BOX")
        unified.append((
            bor_apr, qid,
            {
                "quote_id": qid, "category": cat, "venue": venue, "instrument": inst, "tenor": tenor,
                "mid_apr_pct": _text(mid_apr), "borrow_apr_pct": _text(bor_apr),
                "lend_carry_apr_pct": _text(lend_apr), "cost_drag_apr_pct": _text(drag_apr),
                "available_liquidity_usd": _text(liq_usd), "is_offshore": offshore, "highlight": hl,
            },
        ))

    for rq in rate_quotes:
        qid = _label(rq["quote_id"])
        cat = _label(rq["category"])
        venue = _label(rq["venue"])
        inst = _label(rq["instrument"])
        tenor = _label(rq["tenor_label"])
        bor_raw = rq.get("effective_borrow_apr_pct")
        lend_raw = rq.get("effective_lend_carry_apr_pct")
        bor_apr = None if bor_raw is None else _number(bor_raw)
        lend_apr = None if lend_raw is None else _number(lend_raw)
        if bor_apr is None and lend_apr is None:
            continue
        drag_apr = _number(rq["cost_drag_apr_pct"])
        liq_usd = _number(rq["available_liquidity_usd"])
        offshore = _boolean(rq["is_offshore"])
        sort_apr = bor_apr if bor_apr is not None else lend_apr
        if qid == cb_id:
            hl = "CHEAPEST_BORROW"
        elif qid == hc_id:
            hl = "HIGHEST_YIELD"
        elif cat == "TRADFI_BENCHMARK":
            hl = "BENCHMARK"
        else:
            hl = "STANDARD"
        unified.append((
            sort_apr, qid,
            {
                "quote_id": qid, "category": cat, "venue": venue, "instrument": inst, "tenor": tenor,
                "mid_apr_pct": _text(sort_apr),
                "borrow_apr_pct": None if bor_apr is None else _text(bor_apr),
                "lend_carry_apr_pct": None if lend_apr is None else _text(lend_apr),
                "cost_drag_apr_pct": _text(drag_apr),
                "available_liquidity_usd": _text(liq_usd), "is_offshore": offshore, "highlight": hl,
            },
        ))

    unified.sort(key=lambda item: (item[0], item[1]))
    ranked_rows = [{"rank": idx, **row} for idx, (_, _, row) in enumerate(unified, start=1)]
    clears_bar = bool(net_edge is not None and net_edge > Decimal("4.00") and allow_borrow)

    metrics["rate_valid_box_count"] = valid_boxes
    metrics["rate_valid_quote_count"] = valid_rates
    metrics["rate_box_stress_regime"] = regime
    metrics["rate_box_stress_bp"] = None if box_bp is None else _text(box_bp)
    metrics["rate_cheapest_borrow_venue"] = cb_venue
    metrics["rate_cheapest_borrow_apr_pct"] = None if cb_apr is None else _text(cb_apr)
    metrics["rate_highest_yield_venue"] = hc_venue
    metrics["rate_highest_yield_apr_pct"] = None if hc_apr is None else _text(hc_apr)
    metrics["rate_net_edge_pct"] = None if net_edge is None else _text(net_edge)
    metrics["rate_clears_arb_bar"] = clears_bar

    if extra is not None:
        extra["usd_rate_map"] = {
            "cheapest_borrow_venue": cb_venue,
            "cheapest_borrow_instrument": cb_inst,
            "cheapest_borrow_apr_pct": None if cb_apr is None else _text(cb_apr),
            "highest_yield_venue": hc_venue,
            "highest_yield_instrument": hc_inst,
            "highest_yield_apr_pct": None if hc_apr is None else _text(hc_apr),
            "net_rate_edge_pct": None if net_edge is None else _text(net_edge),
            "rate_edge_min_pct": "4.00",
            "clears_rate_arb_bar": clears_bar,
            "box_stress_bp": None if box_bp is None else _text(box_bp),
            "deribit_box_stress_bp": None if deribit_bp is None else _text(deribit_bp),
            "box_stress_regime": regime,
            "allow_new_borrowing": allow_borrow,
            "lend_into_spike": lend_spike,
            "sleeve_leverage_multiplier": _text(sleeve_mult),
            "valid_box_count": valid_boxes,
            "valid_rate_count": valid_rates,
            "rows": ranked_rows,
        }
    if net_edge is not None and net_edge > 0 and allow_borrow:
        board.append(_opportunity(
            "usd_rate_map", "RATE_DESK_CARRY_SPREAD",
            f"{cb_venue or 'borrow'}_to_{hc_venue or 'carry'}",
            "net_rate_edge_pct", net_edge, "8",
            cheapest_borrow_apr_pct=_text(cb_apr), highest_yield_apr_pct=_text(hc_apr),
        ))
    if regime in ("CRISIS", "UNKNOWN_FAIL_CLOSED"):
        flags.add("BOX_STRESS_CRISIS")
        return "CRIT"
    if regime in ("STRESS", "ELEVATED") or not allow_borrow or rejected_inputs:
        if regime in ("STRESS", "ELEVATED"):
            flags.add("BOX_STRESS_ELEVATED")
        return "WARN"
    return "OK"


def _meme_shield_desk(doc, flags, board, metrics, extra=None):
    if doc.get("meme_desk_live_armed", False) is not False:
        raise _Rejected("unsafe_mode")
    summary = _object(doc["summary"])
    net_sol = _number(summary["net_sol"])
    ctrl_sol = _number(summary["control_net_sol"])
    matched_pairs = _natural(summary["matched_pairs"])
    open_pos = _natural(summary["open_positions"])
    pending = _natural(summary["pending_entries"])
    missed = _natural(summary["missed_entries"])
    losses = _natural(summary["consecutive_losses"])
    killed = _boolean(summary["killed"])
    clean_passed = _natural(summary["clean_launches_passed"])
    rugs_blocked = _natural(summary["rug_launches_blocked"])
    blacklist_cnt = _natural(summary["factory_blacklist_count"])
    checks_cnt = _natural(summary["shield_checks_count"])
    if checks_cnt < 1:
        raise _Rejected("payload")
    active_modules = [_label(m) for m in _array(summary["active_modules"])]

    evals = _rows(doc.get("shield_evaluations", []))
    for row in evals:
        _label(row["asset"])
        _label(row["venue"])
        sc = _natural(row["score"])
        if sc > 12:
            raise _Rejected("payload")
        _boolean(row["allowed"])
        _boolean(row["exit_required"])
        _natural(row["flag_count"])

    metrics["meme_desk_net_sol"] = _text(net_sol)
    metrics["meme_desk_control_net_sol"] = _text(ctrl_sol)
    metrics["meme_desk_matched_pairs"] = matched_pairs
    metrics["meme_desk_open_positions"] = open_pos
    metrics["meme_desk_consecutive_losses"] = losses
    metrics["meme_desk_killed"] = killed
    metrics["meme_shield_clean_passed"] = clean_passed
    metrics["meme_shield_rugs_blocked"] = rugs_blocked
    metrics["meme_factory_blacklist_count"] = blacklist_cnt
    if extra is not None:
        extra["meme_shield_desk"] = {
            "net_sol": _text(net_sol),
            "control_net_sol": _text(ctrl_sol),
            "matched_pairs": matched_pairs,
            "open_positions": open_pos,
            "pending_entries": pending,
            "missed_entries": missed,
            "consecutive_losses": losses,
            "killed": killed,
            "clean_launches_passed": clean_passed,
            "rug_launches_blocked": rugs_blocked,
            "factory_blacklist_count": blacklist_cnt,
            "shield_checks_count": checks_cnt,
            "active_modules": active_modules,
            "evaluated_count": len(evals),
        }
    if net_sol > 0 and not killed:
        board.append(_opportunity("meme_shield_desk", "MEME_DESK_SHADOW_EDGE", "solana_meme_desk",
                                  "net_sol", net_sol, "1"))
    if killed:
        flags.add("MEME_DESK_KILL_SWITCH")
        return "CRIT"
    if losses >= 3:
        flags.add("MEME_DESK_LOSS_STREAK")
        return "WARN"
    return "OK"


def _liq_oracle_desk(doc, flags, board, metrics, extra=None):
    _reject_non_symbol_token(doc)
    if _boolean(doc["prohibits_price_pushing"]) is not True:
        raise _Rejected("unsafe_mode")
    coin = _label(doc["coin"])
    liq_map = _object(doc["o2_liquidation_map"])
    dense_long = _natural(liq_map["dense_long_count"])
    dense_short = _natural(liq_map["dense_short_count"])
    matched_pos = _natural(liq_map["matched_position_count"])
    _number(liq_map["mark_px"])
    _number(liq_map["oi_usd"])

    magnet = _object(doc["o2_front_run_magnet"])
    mag_active = _boolean(magnet["active"])
    mag_action = _label(magnet["action"])
    mag_net_pct = _number(magnet["expected_net_pct"]) if magnet.get("expected_net_pct") is not None else Decimal(0)

    chain = _object(doc["o2_ride_chain"])
    chain_active = _boolean(chain["active"])
    chain_action = _label(chain["action"])
    chain_net_pct = _number(chain["expected_net_pct"]) if chain.get("expected_net_pct") is not None else Decimal(0)

    fade_veto_obj = doc.get("coupling_11_weekend_fade_veto")
    fade_veto = False if fade_veto_obj is None else _boolean(_object(fade_veto_obj)["veto"])

    o4_reports = _rows(doc["o4_manipulation_radar"])
    o4_vetoed = [_label(t) for t in _array(doc["o4_vetoed_tokens"])]
    attacks_detected = 0
    self_defence_count = 0
    worst_o4 = "OK"
    o4_sev_map = {"NONE": "OK", "OK": "OK", "ELEVATED": "WARN", "WARN": "WARN", "CRITICAL": "CRIT", "CRIT": "CRIT"}
    for rep in o4_reports:
        if _boolean(rep["hard_line_1_compliant"]) is not True or _boolean(rep["prohibits_price_pushing"]) is not True:
            raise _Rejected("unsafe_mode")
        raw_sev = rep["severity"]
        if not isinstance(raw_sev, str) or raw_sev not in o4_sev_map:
            raise _Rejected("payload")
        sev = o4_sev_map[raw_sev]
        worst_o4 = _worst(worst_o4, sev)
        if _boolean(rep["attack_detected"]):
            attacks_detected += 1
        sd = _object(rep["self_defence"])
        if _boolean(sd["apex_self_defence_no_hold"]):
            self_defence_count += 1

    metrics["liq_desk_coin"] = coin
    metrics["liq_desk_dense_long_clusters"] = dense_long
    metrics["liq_desk_dense_short_clusters"] = dense_short
    metrics["liq_desk_magnet_active"] = mag_active
    metrics["liq_desk_chain_active"] = chain_active
    metrics["liq_desk_weekend_fade_veto"] = fade_veto
    metrics["liq_desk_o4_attacks_detected"] = attacks_detected
    metrics["liq_desk_o4_vetoed_count"] = len(o4_vetoed)
    if extra is not None:
        extra["liq_oracle_desk"] = {
            "coin": coin,
            "matched_positions": matched_pos,
            "dense_long_clusters": dense_long,
            "dense_short_clusters": dense_short,
            "magnet_active": mag_active,
            "magnet_action": mag_action,
            "chain_active": chain_active,
            "chain_action": chain_action,
            "weekend_fade_veto": fade_veto,
            "o4_attacks_detected": attacks_detected,
            "o4_vetoed_tokens": o4_vetoed,
            "o4_self_defence_active": self_defence_count > 0 or bool(o4_vetoed),
        }
    if mag_active and mag_net_pct > 0 and not o4_vetoed:
        board.append(_opportunity("liq_oracle_desk", "O2_CASCADE_MAGNET", coin,
                                  "expected_net_bp", mag_net_pct * 10_000, "100", action=mag_action))
    if chain_active and chain_net_pct > 0 and not o4_vetoed:
        board.append(_opportunity("liq_oracle_desk", "O2_RIDE_CHAIN", coin,
                                  "expected_net_bp", chain_net_pct * 10_000, "100", action=chain_action))
    if attacks_detected > 0 or self_defence_count > 0 or o4_vetoed or worst_o4 == "CRIT":
        flags.add("O4_MANIPULATION_SELF_DEFENCE")
        return "CRIT"
    if worst_o4 == "WARN":
        flags.add("O4_MANIPULATION_WATCH")
        return "WARN"
    return "OK"


def _ground_truth_desk(doc, flags, board, metrics, extra=None):
    _reject_non_symbol_token(doc)
    g1 = _object(doc["g1_g3_datacenter_thermal"])
    if _boolean(g1["strict_pit_enforced"]) is not True:
        raise _Rejected("payload")
    site_count = _natural(g1["site_count"])
    issuers = _object(g1["issuer_signals"])
    cold_roof_cnt = 0
    ahead_long_cnt = 0
    g1_s1_overnight_cnt = 0
    for issuer_key, row in issuers.items():
        _label(issuer_key)
        sig_obj = _object(row)
        sig = _label(sig_obj["signal"])
        if sig == "COLD_ROOF_SHORT":
            cold_roof_cnt += 1
        elif sig == "AHEAD_OF_GUIDANCE_LONG":
            ahead_long_cnt += 1
        if _boolean(sig_obj.get("coupling_15_g1_x_s1", False)):
            g1_s1_overnight_cnt += 1

    g2 = _object(doc["g2_onchain_thermal"])
    unlocks = _object(g2["unlock_cex_inflows"])
    unlock_shorts = [_label(t) for t in _array(unlocks["active_short_tokens"])]
    miners = _object(g2["miner_stress"])
    miner_stressed = [_label(t) for t in _array(miners["stressed_assets"])]
    mints = _object(g2["stablecoin_mints"])
    mint_triggered = _boolean(mints["triggered"])
    eff_mint = _number(mints["total_effective_mint_usd"])
    proto = _object(g2["protocol_reality"])
    defi_shorts = [_label(t) for t in _array(proto["active_short_tokens"])]
    cex = _object(g2["cex_reserve_withdrawals"])
    bank_run_ex = [_label(x) for x in _array(cex["bank_run_alert_exchanges"])]
    supply_drain = [_label(x) for x in _array(cex["bullish_supply_drain_assets"])]
    c12 = [_label(t) for t in _array(doc["coupling_12_g2_x_m5_high_conviction_shorts"])]

    metrics["ground_truth_sites_monitored"] = site_count
    metrics["ground_truth_cold_roof_shorts"] = cold_roof_cnt
    metrics["ground_truth_ahead_longs"] = ahead_long_cnt
    metrics["ground_truth_g1_s1_overnight_signals"] = g1_s1_overnight_cnt
    metrics["ground_truth_unlock_short_count"] = len(unlock_shorts)
    metrics["ground_truth_defi_cold_roof_count"] = len(defi_shorts)
    metrics["ground_truth_c12_confluence_count"] = len(c12)
    metrics["ground_truth_effective_mint_usd"] = _text(eff_mint)
    metrics["ground_truth_cex_bank_run_count"] = len(bank_run_ex)

    if extra is not None:
        extra["ground_truth_desk"] = {
            "site_count": site_count,
            "cold_roof_shorts": cold_roof_cnt,
            "ahead_longs": ahead_long_cnt,
            "g1_s1_overnight_signals": g1_s1_overnight_cnt,
            "unlock_short_tokens": unlock_shorts,
            "miner_stressed_assets": miner_stressed,
            "mint_triggered": mint_triggered,
            "effective_mint_usd": _text(eff_mint),
            "defi_cold_roof_tokens": defi_shorts,
            "cex_bank_run_exchanges": bank_run_ex,
            "cex_supply_drain_assets": supply_drain,
            "coupling_12_shorts": c12,
        }
    if mint_triggered and eff_mint > 0:
        board.append(_opportunity("ground_truth_desk", "G2_STABLECOIN_MINT_IMPULSE", "BTC_ETH",
                                  "effective_mint_usd", eff_mint, "250000000"))
    for tok in c12:
        board.append(_opportunity("ground_truth_desk", "COUPLING_12_G2_M5_SHORT", tok,
                                  "confluence_score", Decimal(100), "50"))
    if bank_run_ex:
        flags.add("GROUND_TRUTH_CEX_BANK_RUN")
        return "CRIT"
    return "OK"


def _weather_markets(doc, flags, board, metrics, extra=None):
    if "markets" in doc:
        markets = _rows(doc["markets"])
        market_count = _natural(doc["market_count"])
        if market_count < 1 or market_count != len(markets):
            raise _Rejected("payload")
        total_stake = _number(doc["total_daily_stake_usd"])
        day_cap = _number(doc["per_day_cap_usd"])
        trades = _rows(doc["actionable_trades"])
        trade_count = _natural(doc["actionable_trade_count"])
        if trade_count != len(trades) or total_stake < 0 or day_cap <= 0 or total_stake > day_cap:
            raise _Rejected("payload")
    else:
        markets = [doc]
        market_count = 1
        total_stake = _number(doc["total_market_stake_usd"])
        day_cap = _number(doc["per_day_cap_usd"])
        deployed_after = _number(doc["daily_deployed_after_usd"])
        trades = _rows(doc["actionable_trades"])
        trade_count = len(trades)
        if total_stake < 0 or day_cap <= 0 or deployed_after > day_cap:
            raise _Rejected("payload")

    total_ev = Decimal(0)
    stations: set[str] = set()
    venues: set[str] = set()
    models: set[str] = set()
    for mkt in markets:
        stations.add(_label(mkt["station_id"]))
        venues.add(_label(mkt["venue"]))
        ens = _object(mkt["ensemble"])
        if _number(ens["probability_sum"]) != Decimal(1):
            raise _Rejected("payload")
        for mod in _rows(ens["models"]):
            models.add(_label(mod["model_name"]))
        total_ev += _number(mkt["total_expected_profit_usd"])

    best_edge = Decimal(0)
    top_trade = None
    for tr in trades:
        edge = _number(tr["net_edge"])
        _number(tr["stake_usd"])
        _number(tr["expected_profit_usd"])
        if edge > best_edge:
            best_edge = edge
            top_trade = tr

    best_edge_pct = (best_edge * _HUNDRED).quantize(Decimal("0.01"))
    metrics["weather_market_count"] = market_count
    metrics["weather_actionable_trades"] = trade_count
    metrics["weather_daily_stake_usd"] = _text(total_stake)
    metrics["weather_daily_cap_usd"] = _text(day_cap)
    metrics["weather_expected_profit_usd"] = _text(total_ev)
    metrics["weather_best_net_edge_pct"] = _text(best_edge_pct)

    if extra is not None:
        extra["weather_markets"] = {
            "market_count": market_count,
            "actionable_trades": trade_count,
            "daily_stake_usd": _text(total_stake),
            "per_day_cap_usd": _text(day_cap),
            "expected_profit_usd": _text(total_ev),
            "best_net_edge_pct": _text(best_edge_pct),
            "stations": sorted(stations),
            "venues": sorted(venues),
            "models": sorted(models),
        }
    if top_trade is not None and best_edge > 0:
        board.append(_opportunity(
            "weather_markets", "I2_WEATHER_ENSEMBLE_EDGE", top_trade["station_id"],
            "net_edge_pct", best_edge_pct, "10",
            venue=_label(top_trade["venue"]), bucket_id=_label(top_trade["bucket_id"]),
        ))
    return "OK"


def _solana_scan_text(text: str) -> None:
    if _PRIVATE_VALUE.search(text) or _ADDRESS.search(text) or _SOLANA_BASE58.search(text) or _SOLANA_URL.search(text):
        raise _Rejected("forbidden_value")


def _solana_reject_private(value, *, top: bool = True) -> None:
    """Refuse any key or string that could carry an RPC URL, an API key or a wallet/signature."""
    if isinstance(value, dict):
        for key, item in value.items():
            if top and key == "content_sha256":
                continue
            normalized = re.sub(r"[^a-z0-9]", "", key.casefold())
            if any(part in normalized for part in _SOLANA_PRIVATE_KEY_PARTS):
                raise _Rejected("forbidden_key")
            _solana_scan_text(key)
            _solana_reject_private(item, top=False)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _solana_reject_private(item, top=False)
    elif isinstance(value, str):
        _solana_scan_text(value)


def _solana_speed_stack(doc, flags, board, metrics, extra=None):
    """Wave 27 Solana speed stack: LaserStream relay latency, benchmark gate, replay and Drift invariants.

    Only explicitly selected numeric/enumerated fields reach the summary. Two invariants must hold at exactly
    zero: ``golden_replay_mismatches`` (the Rust kernels disagree with the golden Python replay) and
    ``drift_executed_count`` (a Drift order was executed rather than blocked). Either breach is CRIT and
    raises a compound alert that floors the risk score at DEFCON 2.
    """
    _solana_reject_private(doc)
    relay = _object(doc["relay"])
    p50, p95, p99 = (_number(relay[key]) for key in ("p50_ms", "p95_ms", "p99_ms"))
    if not Decimal(0) <= p50 <= p95 <= p99:
        raise _Rejected("payload")
    rss = _number(relay["peak_rss_mb"])
    slope = _number(relay["queue_depth_slope"])
    cache_hit = _number(relay["exact_quote_cache_hit_rate_pct"])
    if rss < 0 or not Decimal(0) <= cache_hit <= _HUNDRED:
        raise _Rejected("payload")

    gate = _object(doc["thirty_min_benchmark_gate"])
    verdict = gate["verdict"]
    if type(verdict) is not str or verdict not in _SOLANA_BENCH_VERDICTS:
        raise _Rejected("payload")
    raw_blockers = _array(gate["blockers"])
    if len(raw_blockers) > _SOLANA_MAX_BLOCKERS:
        raise _Rejected("payload")
    # Blockers are short snake_case identifiers (no dots, so no hostnames) and are never rewritten or redacted.
    if not all(isinstance(item, str) and _SOLANA_BLOCKER.fullmatch(item) for item in raw_blockers):
        raise _Rejected("payload")
    blockers = list(raw_blockers)
    if verdict == "GO" and blockers:
        raise _Rejected("payload")

    mismatches = _natural(doc["golden_replay_mismatches"])
    kamino_fee = _number(doc["kamino_real_flash_fee_bps"])
    sim_pass = _number(doc["unsigned_sim_pass_rate_pct"])
    if kamino_fee < 0 or not Decimal(0) <= sim_pass <= _HUNDRED:
        raise _Rejected("payload")
    drift_blocked = _natural(doc["drift_blocked_count"])
    drift_executed = _natural(doc["drift_executed_count"])

    raw_rust = _object(doc["rust_hot_path_status"])
    if set(raw_rust) != set(_SOLANA_RUST_ENGINES):
        raise _Rejected("payload")
    rust: dict[str, str] = {}
    for engine in _SOLANA_RUST_ENGINES:
        state = raw_rust[engine]
        if type(state) is not str or state not in _SOLANA_RUST_STATES:
            raise _Rejected("payload")
        rust[engine] = state

    rss_breached = rss > SOLANA_RSS_GUARD_MB
    invariant_flags = []
    if drift_executed > 0:
        invariant_flags.append("SOLANA_DRIFT_EXECUTED")
    if mismatches > 0:
        invariant_flags.append("SOLANA_GOLDEN_REPLAY_MISMATCH")
    warn_flags = []
    if verdict == "NO_GO":
        warn_flags.append("SOLANA_BENCH_NO_GO")
    if rss_breached:
        warn_flags.append("SOLANA_RSS_GUARD_BREACH")
    if "PARITY_MISMATCH" in rust.values():
        warn_flags.append("SOLANA_RUST_PARITY_MISMATCH")

    metrics["solana_relay_p99_ms"] = _text(p99)
    metrics["solana_peak_rss_mb"] = _text(rss)
    metrics["solana_bench_gate"] = verdict
    metrics["solana_golden_replay_mismatches"] = mismatches
    metrics["solana_drift_blocked_count"] = drift_blocked
    metrics["solana_drift_executed_count"] = drift_executed
    if extra is not None:
        extra["solana_speed_stack"] = {
            "relay_p50_ms": _text(p50),
            "relay_p95_ms": _text(p95),
            "relay_p99_ms": _text(p99),
            "peak_rss_mb": _text(rss),
            "rss_guard_mb": _text(SOLANA_RSS_GUARD_MB),
            "rss_guard_breached": rss_breached,
            "queue_depth_slope": _text(slope),
            "exact_quote_cache_hit_rate_pct": _text(cache_hit),
            "thirty_min_benchmark_gate": verdict,
            "benchmark_blockers": blockers,
            "golden_replay_mismatches": mismatches,
            "kamino_real_flash_fee_bps": _text(kamino_fee),
            "marginfi_v2_flash_fee_bps": _text(SOLANA_MARGINFI_V2_FLASH_FEE_BPS),
            "kamino_fee_premium_bps": _text(kamino_fee - SOLANA_MARGINFI_V2_FLASH_FEE_BPS),
            "unsigned_sim_pass_rate_pct": _text(sim_pass),
            "drift_blocked_count": drift_blocked,
            "drift_executed_count": drift_executed,
            "invariant_flags": sorted(invariant_flags),
            "invariants_breached": bool(invariant_flags),
            "rust_hot_path_status": rust,
            "rust_engines_active": sum(1 for state in rust.values() if state == "RUST_ACTIVE"),
        }
    flags.update(invariant_flags)
    flags.update(warn_flags)
    if invariant_flags:
        return "CRIT"
    return "WARN" if warn_flags else "OK"


_INSPECT = {
    "ops_sentinel": _ops, "telemetry_spine": _telemetry, "oev_oracle": _oracle, "multi_exec": _multi_exec,
    "vol_surface": _vol, "tca_report": _tca, "portfolio_risk": _portfolio, "onchain_flow": _onchain,
    "tenant_entitlements": _tenant, "catalog_manifest": _catalog,
    "sor_plan": _sor_plan, "liq_squeeze_radar": _liq_squeeze_radar, "sql_workbench": _sql_workbench,
    "prediction_arb": _prediction_arb, "prime_admin": _prime_admin, "alpha_combiner": _alpha_combiner,
    "regime_detector": _regime_detector, "compliance_surveillance": _compliance_surveillance,
    "treasury_yield": _treasury_yield, "funding_basis": _funding_basis, "mm_quoting": _mm_quoting,
    "margin_tier": _margin_tier, "factor_hedge": _factor_hedge, "venue_sla": _venue_sla,
    "counterparty_credit": _counterparty_credit, "options_hedger": _options_hedger,
    "zero_cap_orchestrator": _zero_cap_orchestrator, "multichain_venue_scorer": _multichain_venue_scorer,
    "felix_cdp_watcher": _felix_cdp_watcher, "quiet_day_yield": _quiet_day_yield,
    "sui_ptb_engine": _sui_ptb_engine, "firepit_preliq_evc": _firepit_preliq_evc,
    "usd_rate_map": _usd_rate_map, "meme_shield_desk": _meme_shield_desk,
    "liq_oracle_desk": _liq_oracle_desk, "ground_truth_desk": _ground_truth_desk,
    "weather_markets": _weather_markets,
    "solana_speed_stack": _solana_speed_stack,
}


_EXPANSION_VENUE_CATALOG: tuple[dict, ...] = (
    {
        "venue_id": "hyperevm",
        "name": "HyperEVM",
        "chain_id": "999",
        "daily_ev_range_usd": "$130-$262",
        "contract_status": "MEV Kit v2.5 (Disarmed)",
        "svr_status": "RedStone Atom / No SVR",
        "capital_required_usd": "0",
        "role": "Track 1 Primary",
    },
    {
        "venue_id": "avalanche",
        "name": "Avalanche",
        "chain_id": "43114",
        "daily_ev_range_usd": "$80-$163",
        "contract_status": "Drop-In v2.5 Ready",
        "svr_status": "No SVR (PGA + Aave V3)",
        "capital_required_usd": "0",
        "role": "Wave 2 Expansion",
    },
    {
        "venue_id": "xlayer",
        "name": "X Layer",
        "chain_id": "196",
        "daily_ev_range_usd": "$55-$112",
        "contract_status": "Drop-In v2.5 Ready",
        "svr_status": "No SVR (Morpho 0-bp)",
        "capital_required_usd": "0",
        "role": "Wave 2 Expansion",
    },
    {
        "venue_id": "sui",
        "name": "Sui",
        "chain_id": "Zero-Contract PTB",
        "daily_ev_range_usd": "$155-$254",
        "contract_status": "0 Contracts (Move PTB)",
        "svr_status": "Shio SIP-19 / No SVR",
        "capital_required_usd": "0",
        "role": "Zero-Contract PTB",
    },
    {
        "venue_id": "flare",
        "name": "Flare",
        "chain_id": "14",
        "daily_ev_range_usd": "$35-$90",
        "contract_status": "FTSOv2 Adapter Ready",
        "svr_status": "No SVR (FTSOv2 + SparkDEX)",
        "capital_required_usd": "0",
        "role": "Wave 2 Expansion",
    },
    {
        "venue_id": "plasma",
        "name": "Plasma",
        "chain_id": "9745",
        "daily_ev_range_usd": "$2 quiet / $90 tail",
        "contract_status": "Passive Watchdog",
        "svr_status": "No SVR ($425M Aave Crash)",
        "capital_required_usd": "0",
        "role": "Passive Crash Watchdog",
    },
    {
        "venue_id": "robinhood",
        "name": "Robinhood",
        "chain_id": "4663",
        "daily_ev_range_usd": "Watchlist ($0 burn)",
        "contract_status": "L2 Adapter Staged",
        "svr_status": "No SVR (Early L2 Watch)",
        "capital_required_usd": "0",
        "role": "Expansion Watchlist",
    },
    {
        "venue_id": "arc",
        "name": "Arc",
        "chain_id": "5042",
        "daily_ev_range_usd": "Watchlist ($0 burn)",
        "contract_status": "L1 Adapter Staged",
        "svr_status": "No SVR (Stablecoin L1)",
        "capital_required_usd": "0",
        "role": "Expansion Watchlist",
    },
)


def _build_zero_capital_warroom(
    upstreams: dict,
    extra: dict,
    *,
    raw_upstreams: dict | None = None,
    input_mode: str = "offline-sample",
) -> dict:
    feed_statuses = {name: upstreams[name]["status"] for name in _ZERO_CAP_FEEDS}
    raw_src = raw_upstreams if isinstance(raw_upstreams, dict) else upstreams
    simulated_feeds = sorted(
        name for name in _ZERO_CAP_FEEDS
        if isinstance(raw_src.get(name), dict) and raw_src[name].get("status") == SIMULATED
    )
    is_simulated = bool(simulated_feeds) or input_mode != "live-public" or PAPER_SHADOW_ONLY or (not LIVE_ORDER_CAPABLE)
    active_count = sum(1 for st in feed_statuses.values() if st in _RANK)
    healthy_count = sum(1 for st in feed_statuses.values() if st == "OK")
    invalid_count = sum(1 for st in feed_statuses.values() if st == "INVALID")

    orch = extra.get("orchestrator_summary")
    orch_venues = extra.get("orchestrator_venues") or {}
    scorer_ev = extra.get("scorer_chain_ev") or {}
    scorer_tier = extra.get("scorer_chain_tier") or {}
    scorer_sum = extra.get("scorer_summary")
    felix = extra.get("felix_cdp")
    quiet = extra.get("quiet_day")
    sui = extra.get("sui_ptb")
    gems = extra.get("firepit_preliq_evc")

    if active_count == 0:
        readiness_status = "INVALID_FEEDS" if invalid_count > 0 else "OFFLINE_NO_FEEDS"
    elif invalid_count > 0 or any(st == "CRIT" for st in feed_statuses.values()):
        readiness_status = "DEGRADED"
    elif any(st == "WARN" for st in feed_statuses.values()):
        readiness_status = "GUARDED_PREVIEW"
    else:
        readiness_status = "READY_PREVIEW"

    top_venues = []
    for base in _EXPANSION_VENUE_CATALOG:
        vid = base["venue_id"]
        ov = orch_venues.get(vid)
        sev = scorer_ev.get(vid)
        stier = scorer_tier.get(vid)
        observed_ev = None
        if ov is not None:
            observed_ev = ov["total_daily_ev_usd"]
        elif sev is not None:
            observed_ev = sev
        venue_status = (
            ov["status"] if ov is not None
            else (stier if stier is not None else ("WATCHDOG" if vid == "plasma" else "STAGED"))
        )
        top_venues.append({
            **base,
            "status": venue_status,
            "observed_daily_ev_usd": observed_ev,
            "feed_backed": observed_ev is not None,
        })

    combined_ev = Decimal(0)
    if orch is not None:
        combined_ev += Decimal(orch["risk_adjusted_daily_ev_usd"])
    else:
        if felix is not None:
            combined_ev += Decimal(felix["risk_adjusted_ev_usd"])
        if sui is not None:
            combined_ev += Decimal(sui["expected_net_ev_usd"])
    if quiet is not None:
        combined_ev += Decimal(quiet["daily_expected_net_usd"])
    if gems is not None:
        combined_ev += Decimal(gems["daily_expected_net_usd"])

    return {
        "schema": "apex.zero_capital_warroom.v1",
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "is_simulated": is_simulated,
        "data_origin": "offline_sample" if is_simulated else "live_public",
        "simulated_feeds_count": len(simulated_feeds),
        "simulated_feeds": simulated_feeds,
        "collateral_required_usd": "0",
        "active_feeds_count": active_count,
        "total_feeds_count": len(_ZERO_CAP_FEEDS),
        "healthy_feeds_count": healthy_count,
        "invalid_feeds_count": invalid_count,
        "feed_statuses": feed_statuses,
        "monday_hyperevm_readiness": {
            "status": readiness_status,
            "track1_label": "HyperEVM Zero-Capital MEV Kit v2.5 ($0 collateral, disarmed preview)",
            "track2_label": "Mainnet Strategy-Ready (Disarmed Until Funded)",
            "mainnet_armed": False,
            "breaker_state": orch["breaker_state"] if orch else "UNKNOWN",
            "crash_reserves_ok": orch["crash_reserves_ok"] if orch else None,
            "tier_label": orch["tier_label"] if orch else "offline_preview",
            "total_budget_usd": orch["total_budget_usd"] if orch else "0",
            "allocated_infra_usd": orch["allocated_infra_usd"] if orch else "0",
            "allocated_gas_usd": orch["allocated_gas_usd"] if orch else "0",
            "funded_venue_count": orch["funded_venue_count"] if orch else 0,
            "active_chain_count": orch["active_chain_count"] if orch else 0,
            "halted_chain_count": orch["halted_chain_count"] if orch else 0,
            "deploy_now_venues": scorer_sum["deploy_now_count"] if scorer_sum else 0,
            "deploy_now_daily_ev_usd": scorer_sum["deploy_now_total_net_daily_usd"] if scorer_sum else "0",
        },
        "top_expansion_venues": top_venues,
        "sleeves": {
            "felix_cdp": {
                "status": feed_statuses["felix_cdp_watcher"],
                "actionable_troves": felix["actionable_troves"] if felix else 0,
                "liquidatable_troves": felix["liquidatable_troves"] if felix else 0,
                "liquidatable_debt_usd": felix["liquidatable_debt_usd"] if felix else "0",
                "expected_net_ev_usd": felix["expected_net_ev_usd"] if felix else "0",
                "risk_adjusted_ev_usd": felix["risk_adjusted_ev_usd"] if felix else "0",
                "flash_loan_required": False,
                "capital_required_usd": "0",
            },
            "sui_ptb": {
                "status": feed_statuses["sui_ptb_engine"],
                "contracts_deployed_required": 0,
                "executable_count": sui["executable_count"] if sui else 0,
                "deepbook_zero_fee_plans": sui["deepbook_zero_fee_plans"] if sui else 0,
                "lst_executable_count": sui["lst_executable_count"] if sui else 0,
                "liquidation_executable_count": sui["liquidation_executable_count"] if sui else 0,
                "bucket_usdb_executable_count": sui["bucket_usdb_executable_count"] if sui else 0,
                "expected_net_ev_usd": sui["expected_net_ev_usd"] if sui else "0",
                "net_profit_usd": sui["net_profit_usd"] if sui else "0",
                "capital_required_usd": "0",
            },
            "quiet_day_yield": {
                "status": feed_statuses["quiet_day_yield"],
                "active_verticals": quiet["active_verticals"] if quiet else 0,
                "executable_count": quiet["executable_count"] if quiet else 0,
                "daily_expected_net_usd": quiet["daily_expected_net_usd"] if quiet else "0",
                "projected_30d_net_usd": quiet["projected_30d_net_usd"] if quiet else "0",
                "llamma_daily_ev_usd": quiet["llamma_daily_ev_usd"] if quiet else "0",
                "avantis_daily_ev_usd": quiet["avantis_daily_ev_usd"] if quiet else "0",
                "euler_feeflow_daily_ev_usd": quiet["euler_feeflow_daily_ev_usd"] if quiet else "0",
                "pendle_daily_ev_usd": quiet["pendle_daily_ev_usd"] if quiet else "0",
                "capital_required_usd": "0",
            },
            "firepit_preliq_evc": {
                "status": feed_statuses["firepit_preliq_evc"],
                "active_verticals": gems["active_verticals"] if gems else 0,
                "executable_count": gems["executable_count"] if gems else 0,
                "daily_expected_net_usd": gems["daily_expected_net_usd"] if gems else "0",
                "firepit_daily_ev_usd": gems["firepit_daily_ev_usd"] if gems else "0",
                "morpho_preliq_daily_ev_usd": gems["morpho_preliq_daily_ev_usd"] if gems else "0",
                "euler_evc_daily_ev_usd": gems["euler_evc_daily_ev_usd"] if gems else "0",
                "keeper_algebra_daily_ev_usd": gems["keeper_algebra_daily_ev_usd"] if gems else "0",
                "firepit_long_tail_alpha_usd": gems["firepit_long_tail_alpha_usd"] if gems else "0",
                "morpho_preliq_exclusive_wins": gems["morpho_preliq_exclusive_wins"] if gems else 0,
                "euler_nonzero_subaccount_wins": gems["euler_nonzero_subaccount_wins"] if gems else 0,
                "algebra_fee_decay_wins": gems["algebra_fee_decay_wins"] if gems else 0,
                "capital_required_usd": "0",
            },
        },
        "combined_daily_ev_usd": _text(combined_ev),
    }


def _build_master_desks_board(upstreams: dict, metrics: dict, extra: dict) -> dict:
    feed_statuses = {name: upstreams[name]["status"] for name in _MASTER_STRATEGY_FEEDS}
    active_count = sum(1 for st in feed_statuses.values() if st in _RANK)
    healthy_count = sum(1 for st in feed_statuses.values() if st == "OK")
    invalid_count = sum(1 for st in feed_statuses.values() if st == "INVALID")

    rm = extra.get("usd_rate_map")
    meme = extra.get("meme_shield_desk")
    liq = extra.get("liq_oracle_desk")
    gt = extra.get("ground_truth_desk")
    wx = extra.get("weather_markets")

    rate_st = feed_statuses["usd_rate_map"]
    meme_st = feed_statuses["meme_shield_desk"]
    liq_st = feed_statuses["liq_oracle_desk"]
    gt_st = feed_statuses["ground_truth_desk"]
    wx_st = feed_statuses["weather_markets"]

    # Supporting statuses from Wave 1-11 feeds for the remaining 5 desks
    regime_st = upstreams["regime_detector"]["status"]
    alpha_st = upstreams["alpha_combiner"]["status"]
    carry_st = upstreams["funding_basis"]["status"]
    tel_st = upstreams["telemetry_spine"]["status"]
    sqz_st = upstreams["liq_squeeze_radar"]["status"]
    pred_st = upstreams["prediction_arb"]["status"]
    onchain_st = upstreams["onchain_flow"]["status"]
    comp_st = upstreams["compliance_surveillance"]["status"]

    def _desk_status(*sts: str) -> str:
        present = [s for s in sts if s in _RANK]
        if any(s == "INVALID" for s in sts):
            return "WARN" if present else "INVALID"
        if not present:
            return "STAGED"
        return _worst(*present)

    # 1. Trend desk
    trend_st = _desk_status(regime_st, alpha_st)
    trend_backed = regime_st in _RANK or alpha_st in _RANK
    trend_reg = metrics.get("regime_current")
    trend_posture = "REGIME_GATED" if trend_reg in ("LIQUIDITY_CRUNCH", "CORRELATION_BREAKDOWN_CRISIS") else (
        "PAPER_RUNNING" if trend_backed else "SHADOW_STANDBY"
    )
    trend_metric = (
        f"Regime {trend_reg or 'OK'} · {metrics.get('alpha_active_assets', 0)} active assets"
        if trend_backed else "bayes_band running · V1 ROC-reset measured"
    )

    # 2. Carry desk
    carry_desk_st = _desk_status(carry_st, tel_st)
    carry_backed = carry_st in _RANK or tel_st in _RANK
    carry_elig = metrics.get("funding_basis_eligible_count")
    carry_posture = "CARRY_ACTIVE" if carry_backed else "SHADOW_STANDBY"
    carry_metric = (
        f"{carry_elig if carry_elig is not None else 0} eligible opps · target ${metrics.get('funding_basis_gross_target_usd', '0')}"
        if carry_st in _RANK else ("Funding spine live · carry_sameday paper" if tel_st in _RANK else "carry_sameday + cross_venue")
    )

    # 3. Fade & Shocks desk
    fade_st = _desk_status(sqz_st, liq_st)
    fade_backed = sqz_st in _RANK or liq_st in _RANK
    fade_veto = bool(liq and liq.get("weekend_fade_veto"))
    fade_posture = "CASCADE_VETO_ACTIVE" if fade_veto else ("FADE_READY" if fade_backed else "SHADOW_STANDBY")
    fade_metric = (
        f"C11 veto={'ON' if fade_veto else 'OFF'} · {metrics.get('liq_imminent_squeeze_count', 0)} sqz / {metrics.get('liq_long_cascade_count', 0)} cas"
        if fade_backed else "Weekend fade ramp + buy-the-breakers measured"
    )

    # 4. Meme Desk (M1-M10)
    meme_posture = (
        "KILL_SWITCH_TRIPPED" if (meme and meme["killed"])
        else ("LOSS_STREAK_WARN" if (meme and meme["consecutive_losses"] >= 3)
              else ("SHADOW_ACTIVE" if meme else "SHADOW_STANDBY"))
    )
    meme_ks = "TRIPPED" if (meme and meme["killed"]) else "READY"
    meme_metric = (
        # W62: the five-loss latch is gone; `killed` is a module in its one-day CUSUM cooldown (apex/meme_desk/kill_rule.py)
        f"Net {meme['net_sol']} SOL · {meme['rug_launches_blocked']} rugs blocked · {meme['consecutive_losses']} losses in a row (CUSUM kill rule)"
        if meme else "12-check Meme Shield · M1-M10 disarmed"
    )

    # 5. Liquidation & Oracle Desk (O1-O4)
    liq_posture = (
        "O4_SELF_DEFENCE_NO_HOLD" if (liq and liq["o4_self_defence_active"])
        else ("CASCADE_MAGNET_ACTIVE" if (liq and (liq["magnet_active"] or liq["chain_active"]))
              else ("RADAR_WATCHING" if liq else "SHADOW_STANDBY"))
    )
    liq_ks = "SELF_DEFENCE_LOCK" if (liq and liq["o4_self_defence_active"]) else "READY"
    liq_metric = (
        f"{liq['coin']} · {liq['dense_long_clusters']}L/{liq['dense_short_clusters']}S clusters · {len(liq['o4_vetoed_tokens'])} O4 vetoes"
        if liq else "O2 HL cascade map + O4 Mango/JELLY radar"
    )

    # 6. Rate Desk (R1-R3)
    rate_posture = (
        "BOX_STRESS_CRISIS" if (rm and rm["box_stress_regime"] in ("CRISIS", "UNKNOWN_FAIL_CLOSED"))
        else ("BOX_STRESS_DELEVERAGE" if (rm and not rm["allow_new_borrowing"])
              else ("RATE_ARB_READY" if (rm and rm["clears_rate_arb_bar"])
                    else ("RATE_MAP_LIVE" if rm else "SHADOW_STANDBY")))
    )
    rate_ks = "BORROW_LOCKED" if (rm and not rm["allow_new_borrowing"]) else "READY"
    rate_metric = (
        f"Edge +{rm['net_rate_edge_pct']}% · Box +{rm['box_stress_bp'] or '0'}bp ({rm['box_stress_regime']})"
        if (rm and rm.get("net_rate_edge_pct") is not None)
        else "R1 SPX/Deribit box vs DeFi/perp carry map"
    )

    # 7. Ground-Truth Desk (G1-G3)
    gt_posture = (
        "CEX_BANK_RUN_ALERT" if (gt and gt["cex_bank_run_exchanges"])
        else ("THERMAL_SIGNALS_ACTIVE" if (gt and (gt["cold_roof_shorts"] or gt["coupling_12_shorts"] or gt["mint_triggered"]))
              else ("MONITORING" if gt else "SHADOW_STANDBY"))
    )
    gt_ks = "CEX_DEFENCE_ACTIVE" if (gt and gt["cex_bank_run_exchanges"]) else "READY"
    gt_metric = (
        f"{gt['site_count']} G1 sites · {len(gt['coupling_12_shorts'])} C12 shorts · {len(gt['cex_bank_run_exchanges'])} bank-run"
        if gt else "G1/G3 AI thermal + G2 5-stream on-chain camera"
    )

    # 8. Session Desk (S1-S3)
    sess_backed = tel_st in _RANK or gt is not None
    sess_st = _desk_status(tel_st, gt_st) if sess_backed else "STAGED"
    sess_posture = (
        "G1_S1_OVERNIGHT_READY" if (gt and gt["g1_s1_overnight_signals"] > 0)
        else ("SESSION_SHADOW_READY" if sess_backed else "SHADOW_STANDBY")
    )
    sess_metric = (
        f"G1xS1 overnight signals: {gt['g1_s1_overnight_signals']} · S3 maker-only hour_season"
        if gt else "S1 HL xyz overnight · S2 tug-of-war · S3 sessions"
    )

    # 9. Prediction & Weather Desk (I2)
    wx_desk_st = _desk_status(wx_st, pred_st)
    wx_backed = wx is not None or pred_st in _RANK
    wx_posture = (
        "ENSEMBLE_PRICING_ACTIVE" if wx
        else ("PRED_ARB_ACTIVE" if pred_st in _RANK else "SHADOW_STANDBY")
    )
    wx_metric = (
        f"{wx['market_count']} mkts · {wx['actionable_trades']} trades · ${wx['daily_stake_usd']}/${wx['per_day_cap_usd']} cap · +{wx['best_net_edge_pct']}%"
        if wx else "I2 NOAA GFS/NBM + ECMWF vs Polymarket/Kalshi"
    )

    # 10. Flow & Detective Desk (H1-H16)
    flow_st = _desk_status(onchain_st, comp_st)
    flow_backed = onchain_st in _RANK or comp_st in _RANK
    flow_posture = (
        "SURVEILLANCE_ALERT" if flow_st == "CRIT"
        else ("FLOW_ACTIVE" if flow_backed else "SHADOW_STANDBY")
    )
    flow_metric = (
        f"Compliance {metrics.get('compliance_verdict', 'CLEAR')} · Haircut {metrics.get('max_recommended_haircut_pct', '0')}%"
        if flow_backed else "TWAP-follow · depeg redemption · Detective H1-H16"
    )

    desks = [
        {
            "desk_id": "trend", "name": "Trend", "mnemonic": "TREND",
            "modules": "V1 ROC-reset · bayes_band", "venues": "Binance perps · HL xyz · MT5 demo",
            "mode": "PAPER_RUNNING", "status": trend_st, "posture": trend_posture,
            "feed_source": "regime_detector", "feed_backed": trend_backed,
            "kill_switch": "READY", "headline_metric": trend_metric,
        },
        {
            "desk_id": "carry", "name": "Carry", "mnemonic": "CARRY",
            "modules": "carry · carry_sameday · carry_glide_late · cross_venue", "venues": "HL · Binance · Bybit · OKX",
            "mode": "PAPER_RUNNING", "status": carry_desk_st, "posture": carry_posture,
            "feed_source": "funding_basis", "feed_backed": carry_backed,
            "kill_switch": "READY", "headline_metric": carry_metric,
        },
        {
            "desk_id": "fade_shocks", "name": "Fade & Shocks", "mnemonic": "FADE",
            "modules": "Weekend fade + 133-135 · buy the breakers · cascade-follow", "venues": "HL xyz · HL perps",
            "mode": "PAPER_RUNNING", "status": fade_st, "posture": fade_posture,
            "feed_source": "liq_squeeze_radar", "feed_backed": fade_backed,
            "kill_switch": "READY", "headline_metric": fade_metric,
        },
        {
            "desk_id": "meme", "name": "Meme Desk (M1–M10)", "mnemonic": "MEME",
            "modules": "Meme Shield (12) · M1–M10 sniper/factory/copy/rot/unlocks", "venues": "pump.fun · letsbonk · Base · BSC · HL",
            "mode": "PAPER_SHADOW", "status": meme_st if meme_st in _RANK else ("INVALID" if meme_st == "INVALID" else "STAGED"),
            "posture": meme_posture, "feed_source": "meme_shield_desk", "feed_backed": meme is not None,
            "kill_switch": meme_ks, "headline_metric": meme_metric,
        },
        {
            "desk_id": "liq_oracle", "name": "Liquidation & Oracle (O1–O4)", "mnemonic": "LIQ",
            "modules": "O1 liquidator · O2 HL cascade · O3 oracle-lag · O4 radar", "venues": "Kamino · MarginFi · Drift · Aave · Morpho · HL",
            "mode": "PAPER_SHADOW", "status": liq_st if liq_st in _RANK else ("INVALID" if liq_st == "INVALID" else "STAGED"),
            "posture": liq_posture, "feed_source": "liq_oracle_desk", "feed_backed": liq is not None,
            "kill_switch": liq_ks, "headline_metric": liq_metric,
        },
        {
            "desk_id": "rate", "name": "Rate Desk (R1–R3)", "mnemonic": "RATES",
            "modules": "R1 USD Rate Map · R2 Rate Arb & Stress Gate · R3 Financing", "venues": "IBKR SPX Box · Deribit Box · Aave/Morpho/Kamino · Perps",
            "mode": "PAPER_SHADOW", "status": rate_st if rate_st in _RANK else ("INVALID" if rate_st == "INVALID" else "STAGED"),
            "posture": rate_posture, "feed_source": "usd_rate_map", "feed_backed": rm is not None,
            "kill_switch": rate_ks, "headline_metric": rate_metric,
        },
        {
            "desk_id": "ground_truth", "name": "Ground-Truth (G1–G3)", "mnemonic": "GROUND",
            "modules": "G1/G3 AI Thermal & Grid · G2 On-Chain Thermal Camera", "venues": "HL xyz · MT5 demo · Crypto perps",
            "mode": "PAPER_SHADOW", "status": gt_st if gt_st in _RANK else ("INVALID" if gt_st == "INVALID" else "STAGED"),
            "posture": gt_posture, "feed_source": "ground_truth_desk", "feed_backed": gt is not None,
            "kill_switch": gt_ks, "headline_metric": gt_metric,
        },
        {
            "desk_id": "session", "name": "Session Desk (S1–S3)", "mnemonic": "SESSIONS",
            "modules": "S1 HL xyz overnight · S2 tug-of-war · S3 sessions + hour_season", "venues": "HL xyz · Crypto perps · MT5 demo",
            "mode": "PAPER_SHADOW", "status": sess_st, "posture": sess_posture,
            "feed_source": "ground_truth_desk", "feed_backed": sess_backed,
            "kill_switch": "READY", "headline_metric": sess_metric,
        },
        {
            "desk_id": "prediction_weather", "name": "Prediction & Weather (I2)", "mnemonic": "WEATHER",
            "modules": "I2 Weather Ensemble Pricer (NOAA/ECMWF) · Pred Arb", "venues": "Polymarket · Kalshi",
            "mode": "PAPER_SHADOW", "status": wx_desk_st, "posture": wx_posture,
            "feed_source": "weather_markets", "feed_backed": wx_backed,
            "kill_switch": "READY", "headline_metric": wx_metric,
        },
        {
            "desk_id": "flow_detective", "name": "Flow & Detective (H1–H16)", "mnemonic": "FLOW",
            "modules": "TWAP-follow · Depeg redemption · Detective H1–H16", "venues": "Hyperliquid · Stablecoins · Multi-Venue",
            "mode": "PAPER_SHADOW", "status": flow_st, "posture": flow_posture,
            "feed_source": "onchain_flow", "feed_backed": flow_backed,
            "kill_switch": "READY", "headline_metric": flow_metric,
        },
    ]

    rate_map_section = {
        "status": rate_st,
        "feed_backed": rm is not None,
        "cheapest_borrow_venue": rm["cheapest_borrow_venue"] if rm else None,
        "cheapest_borrow_instrument": rm["cheapest_borrow_instrument"] if rm else None,
        "cheapest_borrow_apr_pct": rm["cheapest_borrow_apr_pct"] if rm else None,
        "highest_yield_venue": rm["highest_yield_venue"] if rm else None,
        "highest_yield_instrument": rm["highest_yield_instrument"] if rm else None,
        "highest_yield_apr_pct": rm["highest_yield_apr_pct"] if rm else None,
        "net_rate_edge_pct": rm["net_rate_edge_pct"] if rm else None,
        "rate_edge_min_pct": "4.00",
        "clears_rate_arb_bar": rm["clears_rate_arb_bar"] if rm else False,
        "box_stress_bp": rm["box_stress_bp"] if rm else None,
        "deribit_box_stress_bp": rm["deribit_box_stress_bp"] if rm else None,
        "box_stress_regime": rm["box_stress_regime"] if rm else "OFFLINE",
        "allow_new_borrowing": rm["allow_new_borrowing"] if rm else None,
        "lend_into_spike": rm["lend_into_spike"] if rm else None,
        "sleeve_leverage_multiplier": rm["sleeve_leverage_multiplier"] if rm else "1.00",
        "valid_box_count": rm["valid_box_count"] if rm else 0,
        "valid_rate_count": rm["valid_rate_count"] if rm else 0,
        "rows": rm["rows"] if rm else [],
    }

    return {
        "schema": "apex.master_desks_board.v1",
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "active_feeds_count": active_count,
        "total_feeds_count": len(_MASTER_STRATEGY_FEEDS),
        "healthy_feeds_count": healthy_count,
        "invalid_feeds_count": invalid_count,
        "feed_statuses": feed_statuses,
        "usd_rate_map": rate_map_section,
        "desks": desks,
        "summary_counts": {
            "total_desks": len(desks),
            "feed_backed_desks": sum(1 for d in desks if d["feed_backed"]),
            "shadow_paper_desks": sum(1 for d in desks if d["mode"] in ("PAPER_SHADOW", "PAPER_RUNNING")),
            "kill_switch_ready_desks": sum(1 for d in desks if d.get("kill_switch") == "READY"),
            "alerting_desks": sum(1 for d in desks if d["status"] in ("WARN", "CRIT", "INVALID")),
        },
    }


def _build_solana_speed_board(upstreams: dict, extra: dict) -> dict:
    row = upstreams["solana_speed_stack"]
    snap = extra.get("solana_speed_stack")
    base = {
        "schema": "apex.solana_speed_stack_board.v1",
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "status": row["status"],
        "feed_backed": snap is not None,
    }
    if snap is not None:
        return {**base, **snap}
    return {
        **base,
        "relay_p50_ms": None, "relay_p95_ms": None, "relay_p99_ms": None,
        "peak_rss_mb": None, "rss_guard_mb": _text(SOLANA_RSS_GUARD_MB), "rss_guard_breached": None,
        "queue_depth_slope": None, "exact_quote_cache_hit_rate_pct": None,
        "thirty_min_benchmark_gate": None, "benchmark_blockers": [],
        "golden_replay_mismatches": None,
        "kamino_real_flash_fee_bps": None,
        "marginfi_v2_flash_fee_bps": _text(SOLANA_MARGINFI_V2_FLASH_FEE_BPS),
        "kamino_fee_premium_bps": None,
        "unsigned_sim_pass_rate_pct": None,
        "drift_blocked_count": None, "drift_executed_count": None,
        "invariant_flags": [], "invariants_breached": False,
        "rust_hot_path_status": {}, "rust_engines_active": 0,
    }


def _read_fixture(name, feed, value, now_ms, fixture_flags, fixture_metrics, extra) -> dict:
    """Verify an offline fixture exactly like live input, then quarantine it as SIMULATED.

    Its flags and metrics are kept apart from live evidence; its opportunities are dropped.
    """
    local_flags, local_metrics = set(), {}
    row = _read(name, feed, value, now_ms, local_flags, [], local_metrics, {} if name in LIVE_CORE_FEEDS else extra)
    if row["status"] not in _RANK:
        return row  # corrupt / stale / future / unsafe fixtures still fail closed
    if name in LIVE_CORE_FEEDS:
        return {**row, "status": "INVALID", "origin": OFFLINE_FIXTURE_ORIGIN, "reason": "offline_fixture_in_live_mode"}
    fixture_flags.update(local_flags)
    fixture_metrics.update(local_metrics)
    return {**row, "status": SIMULATED, "fixture_status": row["status"], "origin": OFFLINE_FIXTURE_ORIGIN,
            "simulated_stress_fixture": True, "reason": "offline_fixture_not_live_evidence"}


def _read(name, feed, value, now_ms, flags, board, metrics, extra=None) -> dict:
    row = {"status": "INVALID", "sha12": None, "integrity": None, "age_ms": None}
    try:
        doc = _object(value)
        if doc.get("schema") != feed.schema:
            raise _Rejected("schema")
        _validate_tree(
            doc,
            allow_finite_floats=feed.allow_finite_floats,
            allowed_keys=feed.allowed_keys,
        )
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
        local_flags, local_board, local_metrics, local_extra = set(), [], {}, {}
        inspector = _INSPECT[name]
        if name in _ZERO_CAP_FEEDS or name in _MASTER_STRATEGY_FEEDS or name in _SOLANA_SPEED_FEEDS:
            row["status"] = inspector(doc, local_flags, local_board, local_metrics, local_extra)
        else:
            row["status"] = inspector(doc, local_flags, local_board, local_metrics)
    except _Rejected as exc:
        return {**row, "reason": str(exc)}
    except (ValueError, TypeError, KeyError, DecimalException, RecursionError):
        return {**row, "reason": "payload"}
    flags.update(local_flags)
    board.extend(local_board)
    metrics.update(local_metrics)
    if extra is not None:
        extra.update(local_extra)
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
        name for name, row in upstreams.items()
        if row["status"] == "INVALID" or (row["status"] == "MISSING" and not _FEEDS[name].optional)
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
        ("REGIME_CORRELATION_SHORT_GAMMA_TRAP",
         bool(flags & {"REGIME_CORRELATION_BREAKDOWN_CRISIS", "REGIME_LIQUIDITY_CRUNCH"}) and
         bool(flags & {"SHORT_GAMMA_CONVEXITY", "HIGH_PIN_RISK"})),
        ("COUNTERPARTY_SOLVENCY_EVACUATION",
         bool(flags & {"COUNTERPARTY_DEFAULT_WATCH", "COUNTERPARTY_EVACUATE_IMMEDIATELY"}) or
         ("BANK_RUN" in flags and "TREASURY_LIQUIDITY_CRUNCH" in flags)),
        ("EXECUTION_SLA_COMPLIANCE_FREEZE",
         bool(flags & {"VENUE_SLA_GLOBAL_HALT", "VENUE_SLA_CIRCUIT_OPEN", "COMPLIANCE_CRITICAL_BREACH"})),
        ("MARGIN_CASCADE_SQUEEZE_CONTAGION",
         bool(flags & {"MARGIN_EMERGENCY_DELEVERAGE", "MARGIN_ADL_TRIGGERED"}) and
         bool(flags & {"SHORT_SQUEEZE_IMMINENT", "LONG_CASCADE_RISK"})),
        ("SOLANA_SPEED_STACK_INVARIANT_BREACH",
         bool(flags & {"SOLANA_DRIFT_EXECUTED", "SOLANA_GOLDEN_REPLAY_MISMATCH"})),
    )
    alerts = [code for code, triggered in rules if triggered]
    # Coverage loss alone reaches severe. Reserve the emergency band for
    # corroborated hazards or more extensive losses.
    score += Decimal(25) * (len(alerts) - int(blind >= 3))
    if set(alerts) & {
        "REGIME_CORRELATION_SHORT_GAMMA_TRAP",
        "COUNTERPARTY_SOLVENCY_EVACUATION",
        "EXECUTION_SLA_COMPLIANCE_FREEZE",
        "MARGIN_CASCADE_SQUEEZE_CONTAGION",
        "SOLANA_SPEED_STACK_INVARIANT_BREACH",
    }:
        score = max(score, Decimal(60))
    return min(_HUNDRED, score), alerts


_DEFCON = (
    (Decimal(85), "DEFCON_1_EMERGENCY", "EMERGENCY_HALT_OPENINGS_AND_REBALANCE"),
    (Decimal(60), "DEFCON_2_SEVERE", "REDUCE_ONLY_NEW_OPENINGS"),
    (Decimal(25), "DEFCON_3_ELEVATED", "TIGHTEN_LEVERAGE_AND_WIDEN_MM"),
    (Decimal(1), "DEFCON_4_GUARDED", "TIGHTEN_LEVERAGE_AND_WIDEN_MM"),
    (Decimal(0), "DEFCON_5_CALM", "NORMAL"),
)


INTEL_SUMMARY_ORIGINS = {"live-public": "live_public", "offline-sample": "offline_sample", "saved": "local_verified"}


def aggregate_institutional_intel(snapshots: Mapping, *, now_ms: int, input_mode: str = "saved",
                                  offline_fixture_feeds: Iterable[str] | None = None) -> dict:
    """Classify all institutional snapshots at an explicit, inclusive watermark.

    Omit absent feeds. Missing newer Wave 7-11 feeds degrade cleanly without
    penalizing legacy 10-feed callers; supply malformed, unreadable or refused
    feeds as an invalid value (for example None) to fail closed. Only valid and
    fresh evidence contributes to cascade signals, aggregate metrics and the
    opportunity board.

    Provenance: feeds named in `offline_fixture_feeds`, or marked as fixtures on a
    `SnapshotSet`, are synthetic samples. In `input_mode="live-public"` a verified, fresh
    fixture is reported as `SIMULATED` and never moves DEFCON (a sample stress drill is not a
    live emergency); a corrupt or stale one still fails closed. Other modes are unchanged,
    so offline drills keep their full red-team escalation.
    """
    if type(now_ms) is not int or not 0 <= now_ms <= MAX_NOW_MS:
        raise ValueError("now_ms must be a supported nonnegative epoch millisecond")
    if not isinstance(snapshots, Mapping) or input_mode not in INTEL_SUMMARY_ORIGINS:
        raise ValueError("invalid aggregation input")
    fixtures = _fixture_feeds(snapshots, offline_fixture_feeds) if input_mode == "live-public" else frozenset()
    flags, board, metrics, extra = set(), [], {}, {}
    fixture_flags, fixture_metrics = set(), {}
    with localcontext(_CONTEXT):
        upstreams = {}
        for name, feed in _FEEDS.items():
            if name not in snapshots:
                upstreams[name] = {"status": "MISSING", "sha12": None, "integrity": None, "age_ms": None,
                                   "reason": "absent"}
            elif name in fixtures:
                upstreams[name] = _read_fixture(name, feed, snapshots[name], now_ms, fixture_flags,
                                                fixture_metrics, extra)
            else:
                upstreams[name] = _read(name, feed, snapshots[name], now_ms, flags, board, metrics, extra)
        score, alerts = _risk(upstreams, flags)
        _, defcon, posture = next(level for level in _DEFCON if score >= level[0])
        evacuation_required = "COUNTERPARTY_SOLVENCY_EVACUATION" in alerts
        if evacuation_required:
            posture = (
                "EMERGENCY_HALT_OPENINGS_AND_EVACUATION_REVIEW"
                if defcon == "DEFCON_1_EMERGENCY"
                else "REDUCE_ONLY_AND_EVACUATION_REVIEW"
            )
        metrics["new_risk_entries_blocked"] = (
            defcon in {"DEFCON_1_EMERGENCY", "DEFCON_2_SEVERE"}
            or "EXECUTION_SLA_COMPLIANCE_FREEZE" in alerts
            or evacuation_required
        )
        metrics["risk_reductions_allowed"] = True
        metrics["evacuation_review_required"] = evacuation_required
        _crossing_opportunity(upstreams, metrics, board)
        # Paper display boards keep rendering simulated desks from their fixture status; only the risk
        # roll-up above (score, DEFCON, posture, alerts, signals, metrics, opportunities) is live-only.
        board_view = {name: ({**row, "status": row["fixture_status"]} if row["status"] == SIMULATED else row)
                      for name, row in upstreams.items()}
        zero_cap_warroom = _build_zero_capital_warroom(board_view, extra, raw_upstreams=upstreams, input_mode=input_mode)
        master_desks_board = _build_master_desks_board(board_view, {**fixture_metrics, **metrics}, extra)
        solana_speed_stack = _build_solana_speed_board(board_view, extra)
        summary = {
            "schema": SCHEMA, "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE,
            "now_ms": now_ms, "input_mode": input_mode, "data_origin": INTEL_SUMMARY_ORIGINS[input_mode],
            "defcon": defcon, "risk_score": _text(score),
            "recommended_posture": posture, "compound_alerts": alerts, "risk_signals": sorted(flags),
            "upstreams": upstreams, "metrics": metrics, "opportunities": _rank_board(board),
            "zero_capital_warroom": zero_cap_warroom,
            "master_desks_board": master_desks_board,
            "solana_speed_stack": solana_speed_stack,
        }
        if input_mode == "live-public":
            simulated = sorted(name for name, row in upstreams.items() if row["status"] == SIMULATED)
            summary["live_provenance"] = {
                "simulated_fixture_feeds": simulated,
                "simulated_fixture_signals": sorted(fixture_flags),
                "live_evidence_feed_count": sum(1 for row in upstreams.values() if row["status"] in _RANK),
                "simulated_feed_count": len(simulated),
                "note": "SIMULATED rows are verified offline fixtures shown for coverage only; "
                        "they never move DEFCON, risk_score, alerts or the opportunity board.",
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
