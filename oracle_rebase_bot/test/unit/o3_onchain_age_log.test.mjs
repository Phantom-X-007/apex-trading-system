// W62 B16 (Lane B, W61_LIQ_LANE_B_GAPS B6): on-chain oracle age rows in O3 field names.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import {
  O3_ONCHAIN_AGE_SCHEMA,
  appendO3OnchainAgeRows,
  buildO3OnchainAgeRows,
  canonicalJson,
  scaledDecimal,
  sealRow,
} from "../../o3_onchain_age_log.mjs";

const BLOCK_TS = 1_764_806_400n;
const HEAD = { number: 21_000_000n, timestampS: BLOCK_TS };
const ADDR = "0x4305FB66699C3B2702D4d05CF36551390A4c69C6";
const feed = (over = {}) => ({ asset: "eth", feedAddress: ADDR, deviationThresholdBp: 50, heartbeatS: 3600, ...over });
const build = (feeds, perFeed, over = {}) =>
  buildO3OnchainAgeRows({ feeds, perFeed, head: HEAD, receiptMs: 1_764_806_400_900, chainName: "ethereum", chainId: 1, ...over });

test("chainlink row: chain-clock age at one block, exact price, sealed", () => {
  const { rows } = build([feed()], [{ decimals: 8, oracle: { oracleKind: "chainlink", roundId: 18446744073709562000n, answer: 312_345_678_901n, updatedAtS: BLOCK_TS - 684n } }]);
  const r = rows[0];
  assert.equal(r.row_schema, O3_ONCHAIN_AGE_SCHEMA);
  assert.equal(r.feed_key, `CHAINLINK:ethereum:ETH:${ADDR.toLowerCase()}`);
  assert.equal(r.oracle_price, "3123.45678901");
  assert.equal(r.chain_lag_s, 684);
  assert.equal(r.lag_ms, 684_000);
  assert.equal(r.lag_clock, "chain_block");
  assert.equal(r.cross_clock, false);
  assert.equal(r.round_id, "18446744073709562000");
  assert.equal(r.cex_leg, "NONE_REFERENCE_IS_MID_ONLY");
  assert.equal(r.row_sha256, sealRow(r));
});

test("pyth row: protocol-side age is cross-clock and keeps the confidence exactly", () => {
  const { rows } = build([feed({ asset: "BTC" })], [{ oracle: { oracleKind: "pyth", price: 9_512_345_000_000n, conf: 1_500_000_000n, expo: -8, publishTimeS: BLOCK_TS - 3n } }]);
  const r = rows[0];
  assert.equal(r.feed_kind, "PYTH");
  assert.equal(r.oracle_price, "95123.45");
  assert.equal(r.pyth_conf, "15");
  assert.equal(r.lag_ms, 3000);
  assert.equal(r.cross_clock, true);
  assert.equal(r.lag_clock, "pyth_publish_vs_chain_block");
});

test("pyth publish a little ahead of the block is age 0; far ahead or chainlink ahead is never logged", () => {
  const ahead = build([feed()], [{ oracle: { oracleKind: "pyth", price: 1n, conf: 0n, expo: 0, publishTimeS: BLOCK_TS + 2n } }]);
  assert.equal(ahead.rows[0].lag_ms, 0);
  assert.equal(ahead.rows[0].source_ahead_s, 2);
  const far = build([feed()], [{ oracle: { oracleKind: "pyth", price: 1n, conf: 0n, expo: 0, publishTimeS: BLOCK_TS + 61n } }]);
  assert.deepEqual([far.rows.length, far.skipped], [0, { FUTURE_SOURCE_CLOCK: 1 }]);
  const cl = build([feed()], [{ decimals: 8, oracle: { oracleKind: "chainlink", answer: 1n, updatedAtS: BLOCK_TS + 1n } }]);
  assert.deepEqual(cl.skipped, { FUTURE_SOURCE_CLOCK: 1 });
});

test("rows that cannot be stated exactly are skipped and counted, never guessed", () => {
  const feeds = [feed(), feed(), feed({ asset: "E/TH" }), feed({ feedAddress: "0x12" }), feed(), feed({ heartbeatS: 1.5 })];
  const perFeed = [
    { oracle: null },
    { decimals: 8, oracle: { oracleKind: "chainlink", answer: 0n, updatedAtS: BLOCK_TS } },
    { decimals: 8, oracle: { oracleKind: "chainlink", answer: 1n, updatedAtS: BLOCK_TS } },
    { decimals: 8, oracle: { oracleKind: "chainlink", answer: 1n, updatedAtS: BLOCK_TS } },
    { decimals: null, oracle: { oracleKind: "chainlink", answer: 1n, updatedAtS: BLOCK_TS } },
    { decimals: 8, oracle: { oracleKind: "chainlink", answer: 1n, updatedAtS: BLOCK_TS } },
  ];
  const { rows, skipped } = build(feeds, perFeed);
  assert.equal(rows.length, 0);
  assert.deepEqual(skipped, { NO_ONCHAIN_READ: 1, BAD_ANSWER: 2, BAD_IDENTITY: 2, BAD_FEED_SPEC: 1 });
  assert.deepEqual(build([feed()], [{}], { receiptMs: 0 }).skipped, { BAD_HEAD_OR_CLOCK: 1 });
});

test("the seal detects any edit", () => {
  const { rows } = build([feed()], [{ decimals: 8, oracle: { oracleKind: "chainlink", answer: 5n, updatedAtS: BLOCK_TS - 1n } }]);
  const edited = { ...rows[0], lag_ms: 0 };
  assert.notEqual(sealRow(edited), rows[0].row_sha256);
});

test("canonical JSON matches the Lane A form: sorted keys, compact, ASCII, safe integers only", () => {
  assert.equal(canonicalJson({ b: 1, a: { d: [true, null], c: "x" } }), '{"a":{"c":"x","d":[true,null]},"b":1}');
  assert.throws(() => canonicalJson({ a: 1.5 }), TypeError);
  assert.throws(() => canonicalJson({ a: "é" }), TypeError);
});

test("scaledDecimal is exact", () => {
  assert.equal(scaledDecimal(123n, -5), "0.00123");
  assert.equal(scaledDecimal(1_000n, -3), "1");
  assert.equal(scaledDecimal(-15n, -1), "-1.5");
  assert.equal(scaledDecimal(7n, 2), "700");
});

test("append is durable, rotates past the cap, and never throws", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-o3onchain-"));
  try {
    const fp = path.join(dir, "o3.jsonl");
    const { rows } = build([feed()], [{ decimals: 8, oracle: { oracleKind: "chainlink", answer: 5n, updatedAtS: BLOCK_TS - 1n } }]);
    assert.deepEqual(appendO3OnchainAgeRows(fp, rows), { ok: true, appended: 1 });
    assert.deepEqual(appendO3OnchainAgeRows(fp, rows, { maxBytes: 10 }), { ok: true, appended: 1 });
    assert.equal(fs.readFileSync(`${fp}.1`, "utf8").trim().split("\n").length, 1);
    const line = JSON.parse(fs.readFileSync(fp, "utf8").trim());
    assert.equal(line.row_sha256, sealRow(line));
    assert.deepEqual(appendO3OnchainAgeRows(fp, []), { ok: true, appended: 0 });
    const failing = { ...fs, openSync: () => { throw Object.assign(new Error("EACCES /x"), { code: "EACCES" }); } };
    assert.deepEqual(appendO3OnchainAgeRows(fp, rows, { fsImpl: failing }), { ok: false, appended: 0, error: "EACCES" });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
