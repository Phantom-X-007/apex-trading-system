// W69 read-only check of the live UniV4 cycle feed against two public Ethereum RPCs. Never signs or sends.
// Usage: node univ4_fluid_bot/test/live/univ4_hook_live_feed_mainnet_check.mjs [url1] [url2]   (network; not part of the unit suite)
import { makeReadOnlyRpc } from "../../rpc_safety.mjs";
import { scanUniV4Opportunities } from "../../univ4_scanner.mjs";
import { parseUniV4HookLiveFeedConfig, readUniV4HookLiveFeed } from "../../univ4_hook_live_feed.mjs";

const urls = process.argv.slice(2).length >= 2 ? process.argv.slice(2) : ["https://ethereum-rpc.publicnode.com", "https://eth.drpc.org"];
const ZERO = "0x0000000000000000000000000000000000000000";
const USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48";
const cfg = parseUniV4HookLiveFeedConfig({
  chainId: 1, stateView: "0x7ffe42c4a5deea5b0fec41c94c136cf115597227", poolManager: "0x000000000004444c5dc75cb358380d2e3de08a90",
  nativeUsdFeed: "0x5f4ec3df9cbd43714fe2740f5e3616155c5b8419", maxHeadAgeMs: 30_000, maxFeedAgeS: 90_000, priorityFeeGwei: "0.01",
  tokens: { ETH: { address: ZERO, decimals: 18 }, USDC: { address: USDC, decimals: 6, usdFeed: "0x8fffffd4afb6115b954bd326cbe7b4ba576818f6" } },
  cycles: [{ id: "eth-usdc-500-3000", settlementToken: "ETH", maxFlashAmount: "50", hops: [
    { currency0: ZERO, currency1: USDC, fee: 500, tickSpacing: 10, hooks: ZERO, zeroForOne: true },
    { currency0: ZERO, currency1: USDC, fee: 3000, tickSpacing: 60, hooks: ZERO, zeroForOne: false },
  ] }],
});
const providers = urls.map((u) => makeReadOnlyRpc(u, { retries: 1, timeoutMs: 8000 }));
const res = await readUniV4HookLiveFeed({ providers, config: cfg });
const row = res.rows[0];
const scan = scanUniV4Opportunities(res.rows, {}, Date.now());
console.log(JSON.stringify({
  blockNumber: res.blockNumber, blockHash: res.blockHash, providersAgreed: res.providersAgreed, timings: res.timings,
  error: row.onChainHydrationError ?? null, ethUsdMicros: row.nativePriceUsdMicros, maxFlashAmountWad: row.maxFlashAmountWad,
  hops: row.hops.map((h) => ({ poolId: h.poolId, spotPriceWad: h.spotPriceWad, depthWad: h.poolLiquidityInWad, capWad: h.inRangeInputCapWad, tick: h.onChainTick, lpFee: h.baseLpFeePpm })),
  scan: { executable: scan.results[0]?.executable, skipReason: scan.results[0]?.skipReason, net: scan.results[0]?.rawNetProfitUsd },
}, (_, v) => (typeof v === "bigint" ? v.toString() : v), 2));
