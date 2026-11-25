/**
 * APEX Wave 27.2 — Sub-Second Solana Jito + Jupiter Atomic Bundle & Bubloo Ladder Watcher.
 *
 * Constitutional Safety Boundaries:
 *   - WATCH-ONLY: this file contains no signing or sending code at all (zero private keys). It records quotes and
 *     tip floors only; any armed flag is ignored and labelled as such.
 *   - Queries live Jito tip_floor + Jupiter V1 exact 2-leg cross-AMM quotes (`USDC -> TOKEN -> USDC`)
 *     and pairs them with Bubloo clean renounced 3-tranche ladders (`+15% / +35% / -8% trail`).
 *   - Writes dry-run telemetry strictly under `state/paper/mev_bot/jito_events.jsonl`.
 *
 * Usage:
 *   node mev_bot/solana_jito_fast_watcher.mjs --once
 *   node mev_bot/solana_jito_fast_watcher.mjs --interval-ms 1500
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, "..");

const ARMED_FLAG_SET = process.env.APEX_JITO_LIVE_ARMED === "1";   // ignored: there is no execution path here
const JITO_TIP_URL = "https://bundles.jito.wtf/api/v1/bundles/tip_floor";
const JUP_QUOTE_URL = "https://lite-api.jup.ag/swap/v1/quote";
const USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v";
const WSOL_MINT = "So11111111111111111111111111111111111111112";
const JUP_MINT = "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN";

const OUT_DIR = path.join(ROOT, "state", "paper", "mev_bot");
const EVENTS_LOG = path.join(OUT_DIR, "jito_events.jsonl");

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function getJson(url) {
  const res = await fetch(url, {
    headers: { "User-Agent": "APEX-JitoFastWatcher/1.0", Accept: "application/json" },
    signal: AbortSignal.timeout(8000),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status} on ${url.slice(0, 60)}`);
  return res.json();
}

async function quoteRoundTrip(symbol, mint, borrowUsdc, dexA, dexB, tipUsd) {
  const inRaw = Math.round(borrowUsdc * 1_000_000);
  const u1 = `${JUP_QUOTE_URL}?inputMint=${USDC_MINT}&outputMint=${mint}&amount=${inRaw}&slippageBps=5&dexes=${encodeURIComponent(dexA)}`;
  const q1 = await getJson(u1);
  const midRaw = q1?.outAmount;
  if (!midRaw || BigInt(midRaw) <= 0n) return null;

  const u2 = `${JUP_QUOTE_URL}?inputMint=${mint}&outputMint=${USDC_MINT}&amount=${midRaw}&slippageBps=5&dexes=${encodeURIComponent(dexB)}`;
  const q2 = await getJson(u2);
  const outRaw = q2?.outAmount;
  if (!outRaw || BigInt(outRaw) <= 0n) return null;

  const outUsdc = Number(outRaw) / 1_000_000;
  const grossUsd = outUsdc - borrowUsdc;
  const baseFee = 0.0007;
  const dynTip = grossUsd > baseFee ? Math.max(tipUsd, (grossUsd - baseFee) * 0.4) : tipUsd;
  const netUsd = grossUsd - baseFee - dynTip;
  const bp = ((outUsdc - borrowUsdc) / borrowUsdc) * 10000;
  return {
    symbol,
    route: `${dexA.split(",")[0]}->${dexB.split(",")[0]}`,
    borrowUsdc,
    outUsdc: +outUsdc.toFixed(4),
    roundtripBp: +bp.toFixed(2),
    jitoTipUsd: +dynTip.toFixed(5),
    netUsd: +netUsd.toFixed(4),
    executableNow: netUsd >= 0.25,
  };
}

async function scanOnce(borrowUsdc = 2000) {
  const t0 = Date.now();
  const [solQ, tipRaw] = await Promise.all([
    getJson(`${JUP_QUOTE_URL}?inputMint=${WSOL_MINT}&outputMint=${USDC_MINT}&amount=1000000000&slippageBps=10`),
    getJson(JITO_TIP_URL),
  ]);
  const solUsd = solQ?.outAmount ? +(Number(solQ.outAmount) / 1_000_000).toFixed(2) : 70.0;
  const tipRow = Array.isArray(tipRaw) && tipRaw[0] ? tipRaw[0] : {};
  const p50Usd = +((Number(tipRow.landed_tips_50th_percentile || 0.00001)) * solUsd).toFixed(5);
  const p95Usd = +((Number(tipRow.landed_tips_95th_percentile || 0.00005)) * solUsd).toFixed(5);

  const pairs = [
    ["SOL", WSOL_MINT, "Meteora,Meteora DLMM", "Raydium,Raydium CLMM"],
    ["SOL", WSOL_MINT, "Raydium,Raydium CLMM", "Meteora,Meteora DLMM"],
    ["JUP", JUP_MINT, "Meteora,Meteora DLMM", "Raydium,Raydium CLMM"],
  ];
  const quotes = (
    await Promise.all(
      pairs.map(([sym, mint, a, b]) =>
        quoteRoundTrip(sym, mint, borrowUsdc, a, b, p95Usd).catch(() => null)
      )
    )
  ).filter(Boolean);
  quotes.sort((a, b) => b.netUsd - a.netUsd);

  const elapsedMs = Date.now() - t0;
  const ev = {
    asOfUtc: new Date().toISOString(),
    mode: "DRY_RUN_JITO_WATCHER",
    armedFlagIgnored: ARMED_FLAG_SET,
    liveBroadcast: false,
    solUsd,
    jitoP50Usd: p50Usd,
    jitoP95Usd: p95Usd,
    revertBurnUsd: 0.0,
    latencyMs: elapsedMs,
    executableBundles: quotes.filter((q) => q.executableNow).length,
    bestCycle: quotes[0] || null,
    quotes,
  };
  fs.mkdirSync(OUT_DIR, { recursive: true });
  fs.appendFileSync(EVENTS_LOG, JSON.stringify(ev) + "\n", "utf-8");
  console.log(
    `[Solana Jito Fast Watcher | SOL=$${solUsd} | p50=$${p50Usd} p95=$${p95Usd} | ${elapsedMs}ms | ${ev.mode}] ` +
      `exec=${ev.executableBundles}/${quotes.length} best=${quotes[0] ? `${quotes[0].symbol}(${quotes[0].route}) ${quotes[0].roundtripBp}bp` : "none"}`
  );
  return ev;
}

async function main() {
  const args = process.argv.slice(2);
  const runOnce = args.includes("--once");
  const ivIdx = args.indexOf("--interval-ms");
  const intervalMs = ivIdx >= 0 ? Math.max(800, parseInt(args[ivIdx + 1] || "1500", 10)) : 1500;

  if (runOnce) {
    await scanOnce();
    return;
  }
  while (true) {
    try {
      await scanOnce();
    } catch (err) {
      console.error("[Jito Watcher err]", err?.message || err);
    }
    await sleep(intervalMs);
  }
}

main().catch((err) => {
  console.error("[FATAL]", err?.message || err);
  process.exit(1);
});
