"""W62 B16 (W61_LIQ_LANE_B_GAPS B6): the oracle-lag watcher's on-chain rows verify under Lane A's canonical JSON.

node builds rows with `oracle_rebase_bot/o3_onchain_age_log.mjs`; Python recomputes `row_sha256` with
`live_recorders_suite.canonical_json_str`, so Lane A can trust rows without trusting the bot. The rows carry the O3 row's
oracle-side field names and no CEX leg (the bot holds only a reference mid, never an executable quote).
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from apex import live_recorders_suite as lrs
from apex.liq_desk import o3_oracle_lag_recorder as o3r

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")

SCRIPT = """
import { buildO3OnchainAgeRows } from "./oracle_rebase_bot/o3_onchain_age_log.mjs";
const T = 1764806400n;
const feeds = [{ asset: "ETH", feedAddress: "0x5f4ec3df9cbd43714fe2740f5e3616155c5b8419" },
               { asset: "BTC", oracleKind: "pyth", feedAddress: "0x4305fb66699c3b2702d4d05cf36551390a4c69c6" }];
const perFeed = [{ decimals: 8, oracle: { oracleKind: "chainlink", roundId: 7n, answer: 312345678901n, updatedAtS: T - 684n } },
                 { oracle: { oracleKind: "pyth", price: 9512345000000n, conf: 1500000000n, expo: -8, publishTimeS: T - 3n } }];
const { rows } = buildO3OnchainAgeRows({ feeds, perFeed, head: { number: 21000000n, timestampS: T }, receiptMs: 1764806400900,
  chainName: "ethereum", chainId: 1 });
process.stdout.write(JSON.stringify(rows));
"""


def _rows() -> list[dict]:
    out = subprocess.run([NODE, "--input-type=module", "-e", SCRIPT], cwd=ROOT, check=True, timeout=60,
                         capture_output=True, text=True)
    return json.loads(out.stdout)


def test_node_rows_verify_with_lane_a_canonical_json() -> None:
    rows = _rows()
    assert len(rows) == 2
    for row in rows:
        body = {k: v for k, v in row.items() if k != "row_sha256"}
        assert row["row_sha256"] == hashlib.sha256(lrs.canonical_json_str(body).encode("utf-8")).hexdigest()
        tampered = {**body, "lag_ms": row["lag_ms"] + 1}
        assert row["row_sha256"] != hashlib.sha256(lrs.canonical_json_str(tampered).encode("utf-8")).hexdigest()


def test_rows_use_o3_oracle_field_names_and_carry_no_fill_leg() -> None:
    rows = _rows()
    assert rows[0]["o3_row_schema_compat"] == o3r.ROW_SCHEMA
    oracle_side = {"feed_key", "feed_kind", "asset", "chain", "oracle_price", "oracle_receipt_ms", "lag_ms", "lag_clock",
                   "cross_clock", "deviation_threshold_bps", "heartbeat_s", "block_number", "block_ts_s"}
    for row in rows:
        assert oracle_side <= set(row)
        assert not any(k.startswith("cex_") and k != "cex_leg" for k in row)
        assert row["fill_model_applies"] is False
    cl, py = rows
    assert (cl["lag_clock"], cl["cross_clock"], cl["chain_lag_s"], cl["lag_ms"]) == ("chain_block", False, 684, 684_000)
    assert (py["lag_clock"], py["cross_clock"], py["lag_ms"], py["oracle_price"]) == ("pyth_publish_vs_chain_block", True, 3000, "95123.45")
