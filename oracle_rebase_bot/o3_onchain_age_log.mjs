/**
 * Wave 62 B16 (Lane B, W61_LIQ_LANE_B_GAPS B6) - the oracle-lag watcher's on-chain oracle reads as O3 evidence rows.
 *
 * Lane A's O3 recorder (`apex/liq_desk/o3_oracle_lag_recorder.py`) can only see Pyth through Hermes (a lower bound on
 * the age a protocol prices from). This watcher reads the feeds ON CHAIN at one block (`latestRoundData()` /
 * Pyth `getPriceUnsafe()`), which is the age the consuming protocol itself checks. Each read becomes one sealed row in
 * `state/paper/oracle_rebase_bot/o3_onchain_oracle_age.jsonl`, using the O3 row's oracle-side field names
 * (`apex.liq_desk.o3_oracle_lag_row.v1`): feed_key, feed_kind, asset, chain, oracle_price, oracle_receipt_ms, lag_ms,
 * lag_clock, cross_clock, chain_lag_s, updated_at_s / publish_time_s, block_ts_s, block_number, round_id.
 *
 * Deliberately NOT a full O3 row: the watcher holds only a reference MID (HL allMids / WS / file), never an executable
 * CEX bid/ask, so no CEX leg is written and nothing here can be scored as a fill (no mid fills). Lane A joins these
 * rows with its own CEX quotes by asset and receipt time.
 *
 * Clocks: Chainlink/RedStone age = block.timestamp - updatedAt at the same block (chain clock only). Pyth age =
 * block.timestamp - publishTime: Pythnet publish clock vs the target chain's block clock (`cross_clock: true`), which is
 * exactly the comparison the protocol's own staleness check makes. A source time ahead of the block by more than
 * 60 s is not logged. `oracle_receipt_ms` is this PC's receipt of the multicall reply and is never subtracted from a
 * chain time.
 * Seal: `row_sha256` = sha256 of the canonical JSON of the row without the seal (keys sorted at every level, no spaces,
 * ASCII only; values are strings, safe integers, booleans or null), byte-identical to Lane A's
 * `live_recorders_suite.canonical_json_str`, so Lane A verifies rows without trusting the bot.
 * Observation only: no key, signer, arming flag or order path; a write fault is returned, never raised.
 */
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";

export const O3_ONCHAIN_AGE_SCHEMA = "apex.oracle_rebase_bot.o3_onchain_oracle_age_row.v1";
export const O3_ROW_SCHEMA_COMPAT = "apex.liq_desk.o3_oracle_lag_row.v1";
export const O3_ONCHAIN_AGE_FILE = "o3_onchain_oracle_age.jsonl";
export const O3_MAX_SOURCE_AHEAD_S = 60n;
const TOKEN_RE = /^[A-Za-z0-9._-]{1,32}$/;
const ADDR_RE = /^0x[0-9a-fA-F]{40}$/;

function canonical(value) {
  if (value === null || typeof value === "string" || typeof value === "boolean") return value;
  if (typeof value === "number") {
    if (!Number.isSafeInteger(value)) throw new TypeError("canonical rows hold safe integers only");
    return value;
  }
  if (Array.isArray(value)) return value.map(canonical);
  if (typeof value === "object") {
    const out = {};
    for (const k of Object.keys(value).sort()) out[k] = canonical(value[k]);
    return out;
  }
  throw new TypeError(`unsupported canonical type: ${typeof value}`);
}

export function canonicalJson(value) {
  const s = JSON.stringify(canonical(value));
  if (!/^[\x20-\x7e]*$/.test(s)) throw new TypeError("canonical rows are ASCII only");
  return s;
}

export function sealRow(row) {
  const { row_sha256: _drop, ...body } = row;
  return crypto.createHash("sha256").update(canonicalJson(body), "utf8").digest("hex");
}

/** Exact decimal string of `units * 10^exp` (BigInt units, integer exp). */
export function scaledDecimal(units, exp) {
  if (typeof units !== "bigint" || !Number.isSafeInteger(exp)) throw new TypeError("scaledDecimal(bigint, int)");
  const neg = units < 0n;
  const digits = (neg ? -units : units).toString();
  if (exp >= 0) return `${neg ? "-" : ""}${digits}${"0".repeat(exp)}`;
  const pad = digits.padStart(-exp + 1, "0");
  const int = pad.slice(0, pad.length + exp);
  const frac = pad.slice(pad.length + exp).replace(/0+$/, "");
  return `${neg ? "-" : ""}${int}${frac ? `.${frac}` : ""}`;
}

const safeInt = (b) => (typeof b === "bigint" && b >= 0n && b <= BigInt(Number.MAX_SAFE_INTEGER) ? Number(b) : null);

/**
 * Pure: one row per feed with a successful on-chain read. `perFeed[i].oracle` is the watcher's raw decode;
 * rows that cannot be stated exactly (bad token, non-positive answer, unsafe integer, source far ahead) are skipped
 * and counted in `skipped` by reason.
 */
export function buildO3OnchainAgeRows({ feeds, perFeed, head, receiptMs, chainName, chainId }) {
  const rows = [];
  const skipped = {};
  const skip = (why) => { skipped[why] = (skipped[why] || 0) + 1; };
  const blockTsS = safeInt(head?.timestampS);
  const blockNumber = safeInt(head?.number);
  if (blockTsS === null || blockNumber === null || !Number.isSafeInteger(receiptMs) || receiptMs <= 0) {
    return { rows, skipped: { BAD_HEAD_OR_CLOCK: feeds.length } };
  }
  feeds.forEach((f, idx) => {
    try {
      buildOne(f, idx);
    } catch {
      skip("BAD_FEED_SPEC");
    }
  });
  return { rows, skipped };

  function buildOne(f, idx) {
    const o = perFeed[idx]?.oracle;
    if (!o) return skip("NO_ONCHAIN_READ");
    const asset = String(f.asset || "").toUpperCase();
    const chain = String(f.chain || chainName || "").toLowerCase();
    const addr = String(f.feedAddress || "").toLowerCase();
    if (!TOKEN_RE.test(asset) || !TOKEN_RE.test(chain) || !ADDR_RE.test(addr)) return skip("BAD_IDENTITY");
    const pyth = o.oracleKind === "pyth";
    const kind = pyth ? "PYTH" : String(o.oracleKind || "chainlink").toUpperCase();
    if (!TOKEN_RE.test(kind)) return skip("BAD_IDENTITY");
    const srcS = pyth ? o.publishTimeS : o.updatedAtS;
    if (typeof srcS !== "bigint" || srcS <= 0n || safeInt(srcS) === null) return skip("BAD_SOURCE_TIME");
    if (srcS > BigInt(blockTsS) + (pyth ? O3_MAX_SOURCE_AHEAD_S : 0n)) return skip("FUTURE_SOURCE_CLOCK");
    const ageS = BigInt(blockTsS) - srcS;
    const lagS = ageS > 0n ? Number(ageS) : 0;
    let price;
    let extra;
    if (pyth) {
      if (typeof o.price !== "bigint" || o.price <= 0n || typeof o.conf !== "bigint" || o.conf < 0n || !Number.isSafeInteger(o.expo)) {
        return skip("BAD_ANSWER");
      }
      price = scaledDecimal(o.price, o.expo);
      extra = { lag_clock: "pyth_publish_vs_chain_block", cross_clock: true, protocol_side_age: true,
        publish_time_s: Number(srcS), pyth_conf: scaledDecimal(o.conf, o.expo), source_ahead_s: ageS < 0n ? Number(-ageS) : 0 };
    } else {
      const dec = perFeed[idx].decimals;
      if (typeof o.answer !== "bigint" || o.answer <= 0n || !Number.isSafeInteger(dec) || dec < 0 || dec > 36) return skip("BAD_ANSWER");
      price = scaledDecimal(o.answer, -dec);
      extra = { lag_clock: "chain_block", cross_clock: false, protocol_side_age: true, chain_lag_s: lagS,
        updated_at_s: Number(srcS), round_id: typeof o.roundId === "bigint" ? o.roundId.toString() : null };
    }
    const row = {
      row_schema: O3_ONCHAIN_AGE_SCHEMA,
      o3_row_schema_compat: O3_ROW_SCHEMA_COMPAT,
      source: "oracle_rebase_bot.oracle_lag_watcher",
      feed_key: `${kind}:${chain}:${asset}:${addr}`,
      feed_kind: kind,
      feed_address: addr,
      asset,
      chain,
      chain_id: Number.isSafeInteger(chainId) ? chainId : null,
      consumer_mapping: "declared",
      deviation_threshold_bps: safeInt(BigInt(f.deviationThresholdBp ?? 50)),
      heartbeat_s: safeInt(BigInt(f.heartbeatS ?? 3600)),
      oracle_price: price,
      oracle_receipt_ms: receiptMs,
      block_number: blockNumber,
      block_ts_s: blockTsS,
      lag_ms: lagS * 1000,
      cex_leg: "NONE_REFERENCE_IS_MID_ONLY",
      fill_model_applies: false,
      ...extra,
    };
    row.row_sha256 = sealRow(row);
    rows.push(row);
    return undefined;
  }
}

/** Append rows durably (one write + fsync), rotating to `.1` past `maxBytes`. Never throws. */
export function appendO3OnchainAgeRows(file, rows, { maxBytes = 64 * 1024 * 1024, fsImpl = fs } = {}) {
  if (!rows.length) return { ok: true, appended: 0 };
  try {
    const data = rows.map((r) => `${canonicalJson(r)}\n`).join("");
    fsImpl.mkdirSync(path.dirname(file), { recursive: true });
    let size = 0;
    try {
      size = fsImpl.statSync(file).size;
    } catch (e) {
      if (e?.code !== "ENOENT") throw e;
    }
    if (size > 0 && size + data.length > maxBytes) fsImpl.renameSync(file, `${file}.1`);
    const fd = fsImpl.openSync(file, "a");
    try {
      fsImpl.writeSync(fd, data);
      fsImpl.fsyncSync(fd);
    } finally {
      fsImpl.closeSync(fd);
    }
    return { ok: true, appended: rows.length };
  } catch (e) {
    return { ok: false, appended: 0, error: String(e?.code || e?.name || "Error") };
  }
}
