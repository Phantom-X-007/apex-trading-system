/**
 * W69 latency bench for the Kamino liquidation feed on a MOCKED transport (no network): per-obligation decode, health
 * evaluate and liquidate-v2 encode, plus one full `scan()` over a 500-obligation window built from the real mainnet fixture.
 * Run: node sol_jito_bot/test/bench/klend_liq_feed.bench.mjs  -> prints p50 / p99 in milliseconds.
 */
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import * as K from "../../kamino_liquidation_feed.mjs";
import { base58Encode, decodeClock } from "../../live_pool_snapshot_writer.mjs";

const FIX = JSON.parse(fs.readFileSync(path.join(path.dirname(fileURLToPath(import.meta.url)), "../fixtures/klend_mainnet_obligation_snapshot.json"), "utf8"));
// The captured collateral reserve carries klend's `stale` flag (LastUpdate byte 24, set by mark_stale after its last user op);
// the evaluator refuses that (RESERVE_STALE, own test). These fixtures model the same bytes right after a refresh_reserve.
const refreshed = (a) => {
  if (a.data.length === 8624) a.data[24] = 0;
  return a;
};
const acc = (a) => refreshed({ owner: a.owner, data: Buffer.from(a.data, "base64") });
const accounts = new Map(FIX.accounts.map((a) => [a.address, acc(a)]));
const ob = acc(FIX.obligation);
const o = 1208 + 88;
const sf = ob.data.readBigUInt64LE(o) | (ob.data.readBigUInt64LE(o + 8) << 64n);
const v = (sf * 13n) / 10n; // liquidatable at the captured prices
ob.data.writeBigUInt64LE(v & ((1n << 64n) - 1n), o);
ob.data.writeBigUInt64LE(v >> 64n, o + 8);
const keys = Array.from({ length: 500 }, (_, i) => base58Encode(crypto.createHash("sha256").update(`bench-${i}`).digest()));
for (const k of keys) accounts.set(k, ob);
const SLOT = Number(FIX.slot);
const enc = (a) => (a ? { owner: a.owner, data: [a.data.toString("base64"), "base64"] } : null);
const rpc = {
  async call(method, params) {
    if (method === "getProgramAccounts") return { context: { slot: SLOT }, value: keys.map((pubkey) => ({ pubkey })) };
    return { context: { slot: SLOT }, value: params[0].map((k) => enc(accounts.get(k))) };
  },
};

const pct = (xs, p) => xs.slice().sort((a, b) => a - b)[Math.min(xs.length - 1, Math.floor((xs.length - 1) * p))];
const time = (n, fn) => {
  const out = [];
  for (let i = 0; i < n; i++) {
    const t = process.hrtime.bigint();
    fn();
    out.push(Number(process.hrtime.bigint() - t) / 1e6);
  }
  return out;
};
const market = K.decodeKlendLendingMarket(accounts.get("7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF"));
const clock = decodeClock(accounts.get("SysvarC1ock11111111111111111111111111111111"));
const rk = FIX.accounts.slice(2).map((a) => a.address);
const reserves = new Map(rk.map((k) => [k, K.decodeKlendReserve(accounts.get(k))]));
const obligation = K.decodeKlendObligation(ob);
const row = K.evaluateKlendObligation({ address: keys[0], obligation, reserves, market, clockUnixTs: clock.unixTimestamp, obligationSlot: BigInt(SLOT), reserveSlot: BigInt(SLOT) });
const liquidator = keys[1];
const results = {
  decodeObligation: time(5_000, () => K.decodeKlendObligation(ob)),
  decodeReserve: time(5_000, () => K.decodeKlendReserve(accounts.get(rk[0]))),
  evaluate: time(5_000, () => K.evaluateKlendObligation({ address: keys[0], obligation, reserves, market, clockUnixTs: clock.unixTimestamp, obligationSlot: BigInt(SLOT), reserveSlot: BigInt(SLOT) })),
  encode: time(2_000, () => K.buildKlendLiquidationInstructions({ liquidator, obligationAddress: keys[0], obligation, reserves, repayReserve: row.kaminoLiquidation.repayReserve, withdrawReserve: row.kaminoLiquidation.withdrawReserve, liquidityAmount: 1_000_000n, minReceivedLiquidityAmount: 1n })),
};
const scans = [];
for (let i = 0; i < 40; i++) {
  const feed = K.createKlendLiquidationFeed({ rpc, maxObligations: 500 });
  const t = process.hrtime.bigint();
  const out = await feed.scan({ headSlot: BigInt(SLOT) });
  scans.push(Number(process.hrtime.bigint() - t) / 1e6);
  if (out.obligations.length !== 500) throw new Error(`expected 500 liquidatable rows, got ${out.obligations.length}`);
}
results.scan500 = scans;
for (const [k, xs] of Object.entries(results)) console.log(`${k.padEnd(18)} n=${String(xs.length).padStart(5)}  p50=${pct(xs, 0.5).toFixed(4)} ms  p99=${pct(xs, 0.99).toFixed(4)} ms`);
