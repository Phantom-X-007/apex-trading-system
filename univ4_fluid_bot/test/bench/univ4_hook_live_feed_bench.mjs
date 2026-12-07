// W69 latency bench for the live UniV4 cycle feed against mocked providers (no network).
// Usage: node univ4_fluid_bot/test/bench/univ4_hook_live_feed_bench.mjs [iterations=500] [rttMs=20]
import { parseUniV4HookLiveFeedConfig, readUniV4HookLiveFeed } from "../../univ4_hook_live_feed.mjs";
import { BLOCK_TS_MS, feedConfig, hop, mockProvider } from "../unit/live_feed_harness.mjs";

const N = Number(process.argv[2] ?? 500);
const RTT = Number(process.argv[3] ?? 20);
const pct = (xs, p) => { const s = [...xs].sort((a, b) => a - b); return s[Math.min(s.length - 1, Math.floor((p / 100) * s.length))]; };
// 8 cycles over the two real pools (16 hop reads deduplicated to 2 pools, plus prices, balances and decimals)
const over = feedConfig();
over.cycles = Array.from({ length: 8 }, (_, i) => ({ id: `c${i}`, settlementToken: "ETH", maxFlashAmount: "10", hops: i % 2 ? [hop(3000, 60, true), hop(500, 10, false)] : [hop(500, 10, true), hop(3000, 60, false)] }));
const config = parseUniV4HookLiveFeedConfig(over);
async function run(rttMs) {
  const delay = (v) => (rttMs ? new Promise((r) => setTimeout(() => r(v), rttMs)) : v);
  const providers = [0, 1].map(() => { const p = mockProvider(); const call = p.call; return { call: async (m, a) => delay(await call(m, a)) }; });
  const decode = []; const cycle = [];
  for (let i = 0; i < N; i++) {
    const res = await readUniV4HookLiveFeed({ providers, config, nowMs: BLOCK_TS_MS + 3_000 });
    if (res.rows.some((r) => r.onChainHydrationError)) throw new Error("bench rows failed");
    decode.push(res.timings.decodeMs); cycle.push(res.timings.cycleMs);
  }
  return { rttMs, iterations: N, decodeP50: pct(decode, 50), decodeP99: pct(decode, 99), cycleP50: pct(cycle, 50), cycleP99: pct(cycle, 99) };
}
const fmt = (o) => Object.fromEntries(Object.entries(o).map(([k, v]) => [k, typeof v === "number" && !Number.isInteger(v) ? Number(v.toFixed(3)) : v]));
console.log(JSON.stringify([fmt(await run(0)), fmt(await run(RTT))], null, 1));
