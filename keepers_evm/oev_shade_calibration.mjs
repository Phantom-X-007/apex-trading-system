#!/usr/bin/env node
/**
 * APEX OEV P3 — offline shade-table PROPOSAL for the owner (never applied; caps are untouched and stay owner-only).
 * No network. Samples: the census anchors below, plus an optional CSV (`--csv <file>`, header venue,gross_usd,paid_usd),
 * plus rows of the reconciler's rolling table when a caller passes them. Per spec §3 bucket (<$1k, $1-15k, $15-100k,
 * >$100k) the proposal is the `quantile` of revealed winning-bid shares (paid / gross), clamped to the 96% ceiling; an
 * empty bucket proposes 0 (no data, no bid: the optimizer's envelope still carries smaller buckets' bids upward).
 * Usage: node keepers_evm/oev_shade_calibration.mjs --eth-usd 3000 [--venue svr-eth|atom] [--csv file] [--quantile 0.5]
 */
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { BID_SHARE_CEILING_BPS, validateShadeTable } from "./oev_bid_optimizer.mjs";

export const CALIBRATION_SCHEMA = "apex.keepers_evm.oev_shade_proposal.v1";
export const BUCKET_EDGES_USD = Object.freeze([1_000, 15_000, 100_000]);
/** liquidation_census_2026-12 (Ethereum top-15 coinbase transfers) and the OEV spec §3 (Atom measured bids), in USD. */
export const CENSUS_ANCHORS = Object.freeze([
  { venue: "svr-eth", grossUsd: 2_245_596, paidUsd: 210_587 }, { venue: "svr-eth", grossUsd: 843_868, paidUsd: 407_813 }, { venue: "svr-eth", grossUsd: 323_039, paidUsd: 219_244 },
  { venue: "atom", grossUsd: 300_000, paidUsd: 174_000 }, { venue: "atom", grossUsd: 433_000, paidUsd: 333_410 }, { venue: "atom", grossUsd: 500, paidUsd: 470 }, { venue: "atom", grossUsd: 4_000, paidUsd: 3_400 },
].map(Object.freeze));

export function parseCensusCsv(text) {
  if (typeof text !== "string") throw new Error("CSV_INVALID: text expected"); // R8: the type first, never String()
  const [head, ...lines] = text.trim().split(/\r?\n/);
  const cols = head.split(",").map((c) => c.trim().toLowerCase());
  const [iv, ig, ip] = ["venue", "gross_usd", "paid_usd"].map((c) => cols.indexOf(c));
  if (Math.min(iv, ig, ip) < 0) throw new Error("CSV_HEADER: need venue,gross_usd,paid_usd");
  return lines.filter((l) => l.trim()).map((l) => l.split(",")).map((c) => ({ venue: c[iv].trim(), grossUsd: Number(c[ig]), paidUsd: Number(c[ip]) }))
    .filter((r) => Number.isFinite(r.grossUsd) && Number.isFinite(r.paidUsd) && r.grossUsd > 0 && r.paidUsd >= 0);
}

/** Pure: samples [{ bucket, shareBps }] -> a shade table (upToNetWei from the USD edges at `ethUsd`) + per-bucket counts. */
export function proposeShadeTable({ samples, ethUsd, quantile = 0.5, edgesUsd = BUCKET_EDGES_USD }) {
  if (!(ethUsd > 0) || !(quantile >= 0 && quantile <= 1)) throw new Error("CALIBRATION_ARGS: ethUsd > 0 and quantile in [0, 1]");
  const edges = edgesUsd.map((u) => (BigInt(Math.round(u * 1e6)) * 10n ** 18n) / BigInt(Math.round(ethUsd * 1e6)));
  const table = [...edges, null].map((upToNetWei, k) => {
    const s = samples.filter((x) => x.bucket === k).map((x) => x.shareBps).sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
    const q = s.length ? s[Math.min(s.length - 1, Math.floor(quantile * s.length))] : 0n;
    return { upToNetWei, bidShareBps: q > BID_SHARE_CEILING_BPS ? BID_SHARE_CEILING_BPS : q, observations: s.length };
  });
  const err = validateShadeTable(table);
  if (err) throw new Error(`CALIBRATION_TABLE_INVALID: ${err}`);
  return table;
}

/** Pure: USD rows of one venue -> samples bucketed by the USD edges. */
export function samplesFromUsdRows(rows, venue, edgesUsd = BUCKET_EDGES_USD) {
  return rows.filter((r) => r.venue === venue).map((r) => {
    const k = edgesUsd.findIndex((e) => r.grossUsd < e);
    return { bucket: k < 0 ? edgesUsd.length : k, shareBps: BigInt(Math.floor((r.paidUsd * 10_000) / r.grossUsd)) };
  });
}

function main(argv) {
  const arg = (n) => (argv.includes(n) ? argv[argv.indexOf(n) + 1] : undefined);
  const [ethUsd, venue, quantile, csv] = [Number(arg("--eth-usd")), arg("--venue") ?? "svr-eth", Number(arg("--quantile") ?? 0.5), arg("--csv")];
  const rows = [...CENSUS_ANCHORS, ...(csv && fs.existsSync(csv) ? parseCensusCsv(fs.readFileSync(csv, "utf8")) : [])];
  const table = proposeShadeTable({ samples: samplesFromUsdRows(rows, venue), ethUsd, quantile });
  const json = JSON.stringify({ schema: CALIBRATION_SCHEMA, status: "PROPOSAL_ONLY_NOT_APPLIED", venue, ethUsd, quantile, csv: csv ? path.basename(csv) : null,
    note: "owner review only; per-tx and daily caps are owner-set and unchanged (default 0)", shadeTable: table }, (_k, v) => (typeof v === "bigint" ? v.toString() : v), 2);
  process.stdout.write(`${json}\n`);
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) main(process.argv.slice(2));
