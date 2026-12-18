#!/usr/bin/env node
/**
 * APEX OEV P3 — offline shade-table PROPOSAL for the owner (never applied; caps are untouched and stay owner-only).
 * No network. Samples: the census anchors below, plus an optional CSV (`--csv <file>`, header venue,gross_usd,paid_usd),
 * plus rows of the reconciler's rolling table when a caller passes them. Per spec §3 bucket (<$1k, $1-15k, $15-100k,
 * >$100k) the proposal is the `quantile` of revealed winning-bid shares (paid / gross), clamped to the 96% ceiling; an
 * empty bucket proposes 0 (no data, no bid: the optimizer's envelope still carries smaller buckets' bids upward).
 * Round 2 (Codex blockers 6 / 7): USD amounts are exact decimals scaled to BigInt (parseUsdDecimal: plain decimal
 * notation, <= 30 integer and <= 18 fractional digits, no sign / exponent; anything else refuses), so the share is
 * floor(paid x 10,000 / gross) in exact integer arithmetic (no binary float on the share path); proposeShadeTable never
 * throws: a malformed argument or sample returns a closed-list refusal (CALIBRATION_REFUSALS).
 * Usage: node keepers_evm/oev_shade_calibration.mjs --eth-usd 3000 [--venue svr-eth|atom] [--csv file] [--quantile 0.5]
 */
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { BID_SHARE_CEILING_BPS, validateShadeTable } from "./oev_bid_optimizer.mjs";

export const CALIBRATION_SCHEMA = "apex.keepers_evm.oev_shade_proposal.v2";
export const BUCKET_EDGES_USD = Object.freeze([1_000, 15_000, 100_000]);
/** USD amounts are integers in units of 10^-18 USD. */
export const USD_SCALE = 10n ** 18n;
export const USD_DECIMAL_RE = /^([0-9]{1,30})(?:\.([0-9]{1,18}))?$/;
/** R4: the closed list of proposal refusals. */
export const CALIBRATION_REFUSALS = Object.freeze(new Set(["CALIBRATION_ARGS_INVALID", "CALIBRATION_SAMPLE_INVALID", "CALIBRATION_TABLE_INVALID", "CALIBRATION_ERROR"]));

/** Exact: a plain decimal string ("0.55", "12000", "1.000000000000000001") -> USD x 10^18 as a BigInt; else null. */
export function parseUsdDecimal(text) {
  if (typeof text !== "string") return null;
  const m = USD_DECIMAL_RE.exec(text.trim());
  return m ? BigInt(m[1]) * USD_SCALE + BigInt((m[2] ?? "").padEnd(18, "0")) : null;
}
/** A USD amount given as a bigint / non-negative safe integer (whole USD) or a decimal string -> USD x 10^18, else null. */
function usdScaled(v) {
  if (typeof v === "bigint") return v >= 0n ? v * USD_SCALE : null;
  if (typeof v === "number") return Number.isSafeInteger(v) && v >= 0 ? BigInt(v) * USD_SCALE : null;
  return parseUsdDecimal(v);
}

const anchor = (venue, gross, paid) => Object.freeze({ venue, grossUsdE18: parseUsdDecimal(gross), paidUsdE18: parseUsdDecimal(paid) });
/** liquidation_census_2026-12 (Ethereum top-15 coinbase transfers) and the OEV spec §3 (Atom measured bids), in USD. */
export const CENSUS_ANCHORS = Object.freeze([
  anchor("svr-eth", "2245596", "210587"), anchor("svr-eth", "843868", "407813"), anchor("svr-eth", "323039", "219244"),
  anchor("atom", "300000", "174000"), anchor("atom", "433000", "333410"), anchor("atom", "500", "470"), anchor("atom", "4000", "3400"),
]);

/** CSV text -> [{ venue, grossUsdE18, paidUsdE18 }]; a row whose amounts are not exact decimals (or gross 0) is dropped. */
export function parseCensusCsv(text) {
  if (typeof text !== "string") throw new Error("CSV_INVALID: text expected"); // R8: the type first, never String()
  const [head, ...lines] = text.trim().split(/\r?\n/);
  const cols = head.split(",").map((c) => c.trim().toLowerCase());
  const [iv, ig, ip] = ["venue", "gross_usd", "paid_usd"].map((c) => cols.indexOf(c));
  if (Math.min(iv, ig, ip) < 0) throw new Error("CSV_HEADER: need venue,gross_usd,paid_usd");
  return lines.filter((l) => l.trim()).map((l) => l.split(","))
    .map((c) => ({ venue: typeof c[iv] === "string" ? c[iv].trim() : "", grossUsdE18: parseUsdDecimal(c[ig]), paidUsdE18: parseUsdDecimal(c[ip]) }))
    .filter((r) => r.venue && r.grossUsdE18 !== null && r.paidUsdE18 !== null && r.grossUsdE18 > 0n);
}

/** Pure, exact: USD rows of one venue -> samples [{ bucket, shareBps }] bucketed by the USD edges (malformed rows skipped). */
export function samplesFromUsdRows(rows, venue, edgesUsd = BUCKET_EDGES_USD) {
  const edges = Array.isArray(edgesUsd) ? Array.from(edgesUsd, (e) => usdScaled(e)) : [null];
  if (edges.some((e) => e === null)) return [];
  return (Array.isArray(rows) ? Array.from(rows) : []).filter((r) => r?.venue === venue && typeof r.grossUsdE18 === "bigint" && r.grossUsdE18 > 0n && typeof r.paidUsdE18 === "bigint" && r.paidUsdE18 >= 0n)
    .map((r) => {
      const k = edges.findIndex((e) => r.grossUsdE18 < e);
      return { bucket: k < 0 ? edges.length : k, shareBps: (r.paidUsdE18 * 10_000n) / r.grossUsdE18 };
    });
}

const refuse = (reason) => ({ schema: CALIBRATION_SCHEMA, status: "REFUSED", reason });
/**
 * Pure: samples [{ bucket, shareBps }] -> { status: "PROPOSAL", shadeTable } (upToNetWei from the USD edges at `ethUsd`,
 * plus per-bucket observation counts) or { status: "REFUSED", reason } (never throws). ethUsd and the edges: bigint /
 * safe-integer whole USD or an exact decimal string; quantile: a number or decimal string in [0, 1] (exact: the sample
 * index is floor(quantile x n) in integer arithmetic); a sample needs bucket = a safe integer in [0, edges] and
 * shareBps = a BigInt >= 0.
 */
export function proposeShadeTable(args) {
  try {
    const { samples, ethUsd, quantile = 0.5, edgesUsd = BUCKET_EDGES_USD } = args !== null && typeof args === "object" ? args : {};
    const eth = usdScaled(ethUsd);
    const q = parseUsdDecimal(typeof quantile === "number" && Number.isFinite(quantile) ? `${quantile}` : quantile); // (exponent forms refuse)
    // Array.from visits every index: a hole in a sparse array is an invalid entry (map / every / some would skip it)
    const edges = Array.isArray(edgesUsd) ? Array.from(edgesUsd, (e) => usdScaled(e)) : [null];
    if (eth === null || eth <= 0n || q === null || q > USD_SCALE || !edges.length || edges.length >= 8 || edges.some((e) => e === null)) return refuse("CALIBRATION_ARGS_INVALID");
    if (!Array.isArray(samples)) return refuse("CALIBRATION_SAMPLE_INVALID");
    const list = Array.from(samples, (x) => (x !== null && typeof x === "object" ? { bucket: x.bucket, shareBps: x.shareBps } : null)); // (each field read once)
    if (!list.every((x) => x && Number.isSafeInteger(x.bucket) && x.bucket >= 0 && x.bucket <= edges.length && typeof x.shareBps === "bigint" && x.shareBps >= 0n)) return refuse("CALIBRATION_SAMPLE_INVALID");
    const shadeTable = [...edges.map((e) => (e * 10n ** 18n) / eth), null].map((upToNetWei, k) => {
      const s = list.filter((x) => x.bucket === k).map((x) => x.shareBps).sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
      const i = Number((q * BigInt(s.length)) / USD_SCALE);
      const v = s.length ? s[Math.min(s.length - 1, i)] : 0n;
      return { upToNetWei, bidShareBps: v > BID_SHARE_CEILING_BPS ? BID_SHARE_CEILING_BPS : v, observations: s.length };
    });
    return validateShadeTable(shadeTable) ? refuse("CALIBRATION_TABLE_INVALID") : { schema: CALIBRATION_SCHEMA, status: "PROPOSAL", shadeTable };
  } catch {
    return refuse("CALIBRATION_ERROR");
  }
}

function main(argv) {
  const arg = (n) => (argv.includes(n) ? argv[argv.indexOf(n) + 1] : undefined);
  const [ethUsd, venue, quantile, csv] = [arg("--eth-usd"), arg("--venue") ?? "svr-eth", arg("--quantile") ?? "0.5", arg("--csv")];
  const text = csv && fs.existsSync(csv) ? fs.readFileSync(csv, "utf8") : null;
  const csvRows = text === null ? [] : parseCensusCsv(text);
  const csvRowsDropped = text === null ? 0 : text.trim().split(/\r?\n/).slice(1).filter((l) => l.trim()).length - csvRows.length;
  const res = proposeShadeTable({ samples: samplesFromUsdRows([...CENSUS_ANCHORS, ...csvRows], venue), ethUsd, quantile });
  const body = res.status === "PROPOSAL"
    ? { schema: CALIBRATION_SCHEMA, status: "PROPOSAL_ONLY_NOT_APPLIED", venue, ethUsd, quantile, csv: csv ? path.basename(csv) : null, csvRowsDropped,
      note: "owner review only; per-tx and daily caps are owner-set and unchanged (default 0)", shadeTable: res.shadeTable }
    : res;
  process.stdout.write(`${JSON.stringify(body, (_k, v) => (typeof v === "bigint" ? v.toString() : v), 2)}\n`);
  if (res.status !== "PROPOSAL") process.exitCode = 2;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) main(process.argv.slice(2));
