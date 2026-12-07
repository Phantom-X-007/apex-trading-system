/**
 * W69 test harness for the live UniV4 cycle feed: an in-memory multi-provider EVM (eth_chainId, eth_getBlockByNumber,
 * Multicall3 aggregate3 eth_call at {blockHash, requireCanonical}) that answers from a state map. No network.
 * Real Ethereum mainnet return data (block 26,577,549, read 2026-12-07 through two public RPCs) is the default state.
 */
import { encodeCall, padAddress, padBytes32, padInt256, padUint256 } from "../../rpc_safety.mjs";
import { STATE_VIEW_GET_LIQUIDITY_SELECTOR, STATE_VIEW_GET_SLOT0_SELECTOR } from "../../univ4_scanner.mjs";
import { tickToSqrtPriceX96 } from "../../flashloan_optimal_sizer.mjs";
import { LIVE_FEED_SELECTORS as SEL } from "../../univ4_hook_live_feed.mjs";

export const ZERO = "0x0000000000000000000000000000000000000000";
export const MC3 = "0xca11bde05977b3631167028862be2a173976ca11";
export const USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48";
export const SV = "0x7ffe42c4a5deea5b0fec41c94c136cf115597227";
export const PM = "0x000000000004444c5dc75cb358380d2e3de08a90";
export const ETH_USD = "0x5f4ec3df9cbd43714fe2740f5e3616155c5b8419";
export const USDC_USD = "0x8fffffd4afb6115b954bd326cbe7b4ba576818f6";
export const POOL_500 = "0x21c67e77068de97969ba93d4aab21826d33ca12bb9f565d8496e8fda8a82ca27"; // ETH/USDC 0.05% hookless
export const POOL_3000 = "0xdce6394339af00981949f5f3baf27e3610c76326a700af57e4b3e3ae4977f78d"; // ETH/USDC 0.30% hookless
export const BLOCK = Object.freeze({
  number: "0x1958a8d", hash: "0xcc3c2179a3637bc8ba977c8717db1e18e0dfea35360ad65ac0bec2f15642b4f7", timestamp: "0x6b168153", baseFeePerGas: "0x9f83e54",
});
export const BLOCK_TS_MS = Number(BigInt(BLOCK.timestamp)) * 1000;
export const REAL = Object.freeze({
  slot0_500: "0x000000000000000000000000000000000000000000028ad6ff02e7b6fb15f09bfffffffffffffffffffffffffffffffffffffffffffffffffffffffffffce66c000000000000000000000000000000000000000000000000000000000007d07d00000000000000000000000000000000000000000000000000000000000001f4",
  liq_500: "0x0000000000000000000000000000000000000000000000000106936feda04bbc",
  slot0_3000: "0x000000000000000000000000000000000000000000028b704a6beb40675307d3fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffce67e00000000000000000000000000000000000000000000000000000000001f41f40000000000000000000000000000000000000000000000000000000000000bb8",
  liq_3000: "0x00000000000000000000000000000000000000000000000001e61c3bef6bc4fa",
  ethUsdRound: "0x000000000000000000000000000000000000000000000007000000000000916c000000000000000000000000000000000000000000000000000000230ea8137e000000000000000000000000000000000000000000000000000000006b167fe8000000000000000000000000000000000000000000000000000000006b168003000000000000000000000000000000000000000000000007000000000000916c",
  feedDecimals: "0x0000000000000000000000000000000000000000000000000000000000000008",
  manager: "0x000000000000000000000000000000000004444c5dc75cb358380d2e3de08a90",
});

const hop = (fee, tickSpacing, zeroForOne, extra = {}) => ({ currency0: ZERO, currency1: USDC, fee, tickSpacing, hooks: ZERO, zeroForOne, ...extra });
export const feedConfig = (over = {}) => ({
  chainId: 1, stateView: SV, poolManager: PM, nativeUsdFeed: ETH_USD, maxHeadAgeMs: 15_000, priorityFeeGwei: "0.01",
  tokens: { ETH: { address: ZERO, decimals: 18 }, USDC: { address: USDC, decimals: 6, usdFeed: USDC_USD } },
  cycles: [{ id: "eth-usdc-500-3000", settlementToken: "ETH", maxFlashAmount: "50", hops: [hop(500, 10, true), hop(3000, 60, false)] }],
  ...over,
});
export { hop };

export const slot0Data = (sqrtPriceX96, tick, protocolFee, lpFee) => `0x${padUint256(sqrtPriceX96)}${padInt256(BigInt(tick))}${padUint256(protocolFee)}${padUint256(lpFee)}`;
export const slot0AtTick = (tick, protocolFee, lpFee) => slot0Data(tickToSqrtPriceX96(BigInt(tick)), tick, protocolFee, lpFee);
export const u256 = (v) => `0x${padUint256(v)}`;
export const roundData = ({ roundId = 1n, answer, startedAt = 0n, updatedAt, answeredInRound = roundId }) =>
  `0x${padUint256(roundId)}${padInt256(answer)}${padUint256(startedAt)}${padUint256(updatedAt)}${padUint256(answeredInRound)}`;

const k = (target, callData) => `${target.toLowerCase()}|${callData.toLowerCase()}`;
/** The real-mainnet state map for feedConfig(); `over` replaces entries (value null = the subcall reverts). */
export function realState(over = {}) {
  const ts = BigInt(BLOCK.timestamp);
  const m = new Map([
    [k(SV, SEL.poolManager), REAL.manager],
    [k(ETH_USD, SEL.latestRoundData), REAL.ethUsdRound], [k(ETH_USD, SEL.decimals), REAL.feedDecimals],
    [k(USDC_USD, SEL.latestRoundData), roundData({ roundId: 9n, answer: 99_990_000n, updatedAt: ts - 3_600n })], [k(USDC_USD, SEL.decimals), REAL.feedDecimals],
    [k(USDC, SEL.decimals), u256(6n)], [k(USDC, encodeCall(SEL.balanceOf, padAddress(PM))), u256(150_000_000n * 10n ** 6n)],
    [k(MC3, encodeCall(SEL.getEthBalance, padAddress(PM))), u256(40_000n * 10n ** 18n)],
    [k(SV, encodeCall(STATE_VIEW_GET_SLOT0_SELECTOR, padBytes32(POOL_500))), REAL.slot0_500],
    [k(SV, encodeCall(STATE_VIEW_GET_LIQUIDITY_SELECTOR, padBytes32(POOL_500))), REAL.liq_500],
    [k(SV, encodeCall(STATE_VIEW_GET_SLOT0_SELECTOR, padBytes32(POOL_3000))), REAL.slot0_3000],
    [k(SV, encodeCall(STATE_VIEW_GET_LIQUIDITY_SELECTOR, padBytes32(POOL_3000))), REAL.liq_3000],
  ]);
  for (const [name, v] of Object.entries(over)) m.set(name, v);
  return m;
}
export const stateKey = k;
export const slot0Key = (id) => k(SV, encodeCall(STATE_VIEW_GET_SLOT0_SELECTOR, padBytes32(id)));
export const liqKey = (id) => k(SV, encodeCall(STATE_VIEW_GET_LIQUIDITY_SELECTOR, padBytes32(id)));

export function encodeAggregate3Return(entries) {
  const tuples = entries.map(({ success, returnData }) => {
    const raw = returnData.slice(2).toLowerCase();
    return `${padUint256(success ? 1n : 0n)}${padUint256(64n)}${padUint256(BigInt(raw.length / 2))}${raw.padEnd(Math.ceil(raw.length / 64) * 64, "0")}`;
  });
  let cursor = BigInt(tuples.length) * 32n;
  const heads = tuples.map((t) => { const h = padUint256(cursor); cursor += BigInt(t.length / 2); return h; });
  return `0x${padUint256(32n)}${padUint256(BigInt(tuples.length))}${heads.join("")}${tuples.join("")}`;
}

export function decodeAggregate3Calls(data) {
  const h = data.slice(10);
  const at = (i) => Number(BigInt(`0x${h.slice(i, i + 64)}`));
  const start = (at(0) * 2) + 64;
  const n = at(at(0) * 2);
  return Array.from({ length: n }, (_, j) => {
    const t = start + at(start + j * 64) * 2;
    const dOff = t + at(t + 128) * 2;
    return { target: `0x${h.slice(t + 24, t + 64)}`, callData: `0x${h.slice(dOff + 64, dOff + 64 + at(dOff) * 2)}` };
  });
}

const HEADER_GETTERS = Object.freeze({
  [SEL.getChainId]: (h, chainId) => BigInt(chainId), [SEL.getBlockNumber]: (h) => BigInt(h.number),
  [SEL.getCurrentBlockTimestamp]: (h) => BigInt(h.timestamp), [SEL.getBasefee]: (h, _c, gasPrice) => (gasPrice === null ? 0n : BigInt(h.baseFeePerGas)),
});

/**
 * One mock provider. `block` its latest block (what it CLAIMS), `state` its state map, `chainId` what it reports;
 * `onCall` may override any answer (return undefined to fall through). Records every request in `log`.
 * Its EVM is honest: an eth_call at a canonical hash executes in that block's REAL header, looked up in `headers`
 * (default: the real BLOCK, plus `block` when its hash is new), so Multicall3's header getters answer the header the
 * call ran in, never the claim. Like geth: no gasPrice -> BASEFEE 0; a gasPrice below the base fee is refused
 * unless `enforceBaseFee` is false (some public endpoints skip that check).
 */
export function mockProvider({ block = BLOCK, state = realState(), chainId = "0x1", onCall = null, canonical = [BLOCK.hash], headers = [], enforceBaseFee = true } = {}) {
  const log = [];
  const byHash = new Map();
  for (const h of [...headers, BLOCK, block]) if (!byHash.has(h.hash)) byHash.set(h.hash, h);
  return {
    log,
    async call(method, params = []) {
      log.push({ method, params });
      const over = onCall ? await onCall(method, params) : undefined;
      if (over !== undefined) return over;
      if (method === "eth_chainId") return chainId;
      if (method === "eth_getBlockByNumber") return { ...block };
      if (method === "eth_call") {
        const tag = params[1];
        if (!tag?.requireCanonical || !canonical.includes(tag.blockHash)) throw Object.assign(new Error("block not canonical"), { code: -32000 });
        const header = byHash.get(tag.blockHash);
        const gasPrice = params[0].gasPrice === undefined ? null : BigInt(params[0].gasPrice);
        if (enforceBaseFee && gasPrice !== null && gasPrice < BigInt(header.baseFeePerGas)) {
          throw Object.assign(new Error("max fee per gas less than block base fee"), { code: -32000 });
        }
        const rows = decodeAggregate3Calls(params[0].data).map(({ target, callData }) => {
          const getter = target === MC3 ? HEADER_GETTERS[callData] : undefined;
          if (getter) return { success: true, returnData: u256(getter(header, chainId, gasPrice)) };
          const v = state.get(k(target, callData));
          return v ? { success: true, returnData: v } : { success: false, returnData: "0x" };
        });
        return encodeAggregate3Return(rows);
      }
      throw new Error(`unexpected ${method}`);
    },
  };
}
