// W69 (lane-b) test fixture: three Morpho Blue markets on Base behind >= 2 mock providers (offline). Every market id is
// hashed from its params. REF (USDC loan / WETH collateral, $5M borrow) prices WETH at 3,000 USDC, inside the bound of
// the pinned Chainlink ETH/USD feed (FEED_ANSWER, $3,000, 60 s old; untrusted-price fix); MW lends WETH and MU lends
// USDC, each with one liquidatable borrower. Hooks let a test add answers (venues, an executor) per provider.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import * as S from "../../morpho_blue_liq_scanner.mjs";
import * as I from "../../morpho_borrower_indexer.mjs";
import { ABI } from "../../morpho_preliq_watcher.mjs";
import { FN_AGGREGATE3, MULTICALL3_ADDRESS, abiDecode, abiEncode, defineFn, makeFailoverRpc, toQuantity } from "../../rpc_and_safety.mjs";

export const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const word = (a) => `0x${"0".repeat(24)}${a.slice(2)}`;
export const E18 = 10n ** 18n;
export const E24 = 10n ** 24n;
export const SCALE = 10n ** 36n;
export const MORPHO = S.MORPHO_BLUE_SINGLETON;
export const CID = 8453;
export const NOW_MS = 1_800_000_000_000;
const S0 = S.MORPHO_BLUE_LIQ_CHAINS[CID].deployBlock + 100n;
export const HEAD = S0 + 999n;
const tsOf = (n) => 1_800_000_000n - (HEAD - n) * 2n;
export const HOSTS = ["https://rpc.alpha.invalid/k", "https://rpc.beta.invalid/k", "https://rpc.gamma.invalid/k"];
export const USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913";
export const WETH = "0x4200000000000000000000000000000000000006";
export const COLA = A(0x31);
export const COLB = A(0x32);
export const IRM = A(0x13);
export const LLTV = 860_000_000_000_000_000n;
const DEC = new Map([[USDC, 6n], [WETH, 18n], [COLA, 18n], [COLB, 18n]]);
export const BW = A(0x1001); // WETH-loan borrower: ~1 WETH debt (~$3,000)
export const BU = A(0x1002); // USDC-loan borrower: 2,000 USDC debt (larger in 18-dec raw units, smaller in USD)
// market(): tsa, tss, tba, tbs, lastUpdate, fee (tbs at the 1e6 virtual-share ratio)
const mk = (tba) => [tba * 2n, tba * 2n * 10n ** 6n, tba, tba * 10n ** 6n, 1_799_999_000n, 0n];
export const MKTS = [
  { name: "REF", params: [USDC, WETH, A(0x41), IRM, LLTV], price: 3_000n * E24, market: mk(5_000_000n * 10n ** 6n), pos: new Map() }, // WETH = 3,000 USDC
  { name: "MW", params: [WETH, COLA, A(0x42), IRM, LLTV], price: SCALE, market: mk(100n * E18), pos: new Map([[BW, [0n, E18 * 10n ** 6n, 1_100_000_000_000_000_000n]]]) },
  { name: "MU", params: [USDC, COLB, A(0x43), IRM, LLTV], price: 1_000n * E24, market: mk(100_000n * 10n ** 6n), pos: new Map([[BU, [0n, 2_000n * 10n ** 6n * 10n ** 6n, 2_200_000_000_000_000_000n]]]) },
].map((m) => ({ ...m, id: S.marketIdOf(m.params) }));
const byId = new Map(MKTS.map((m) => [m.id, m]));
export const CREATED = S0 + 5n;
const createLog = (m) => ({ address: MORPHO, topics: [S.CREATE_MARKET_TOPIC0, m.id], data: abiEncode(["address", "address", "address", "address", "uint256"], m.params), blockNumber: toQuantity(CREATED) });
const borrowLog = (m, who, block) => ({ address: MORPHO, topics: [I.BORROW_TOPIC0, m.id, word(who), word(A(0x999))], blockNumber: toQuantity(block), data: "0x" });
const BORROWS = [[MKTS[1], BW, S0 + 50n], [MKTS[2], BU, S0 + 60n]];
export const SEL = (fn) => fn.selector.toLowerCase();
const MC3 = new Map(["getChainId()", "getBlockNumber()", "getCurrentBlockTimestamp()", "getBasefee()"].map((sig) => [defineFn(sig, [], ["uint256"]).selector.toLowerCase(), sig]));
export const FEED = S.USD_FEEDS[CID][WETH].feed;
export const FEED_ANSWER = { value: 3_000n * 10n ** 8n, ageS: 60n }; // a test may move them (restore them after)
const FN_LRD = defineFn("latestRoundData()", [], ["uint80", "int256", "uint256", "uint256", "uint80"]);
const FN_TS = defineFn("totalSupply()", [], ["uint256"]);
// loan-token totalSupply() at the pin (round 2: an unreadable supply refuses the row, LOAN_SUPPLY_UNREADABLE)
export const SUPPLY = new Map([[USDC, 10n ** 9n * 10n ** 6n], [WETH, 10n ** 6n * E18]]);
export const SENDS = [];
export const LOGS_FROM = [];

/**
 * One provider. row(target, selector, argsHex) may answer a Multicall3 row ([ok, hex]) before the Morpho / oracle
 * defaults; raw(method, params, node) may answer any other request (return undefined to fall through).
 */
export function node({ row = null, raw = null, baseFee = 1n } = {}) {
  const hashAt = (b) => `0x${b.toString(16).padStart(62, "0")}00`;
  const n = {
    simCalls: 0,
    async call(method, params = []) {
      if (/send|sign/i.test(method)) SENDS.push(method);
      if (method === "eth_chainId") return toQuantity(BigInt(CID));
      if (method === "eth_getBlockByNumber") return { number: toQuantity(HEAD), hash: hashAt(HEAD), timestamp: toQuantity(tsOf(HEAD)), baseFeePerGas: toQuantity(baseFee) };
      if (method === "eth_getLogs") {
        const f = params[0];
        const [from, to] = [BigInt(f.fromBlock), BigInt(f.toBlock)];
        if (f.topics[0] === S.CREATE_MARKET_TOPIC0) {
          LOGS_FROM.push(from);
          return CREATED >= from && CREATED <= to ? MKTS.map(createLog) : [];
        }
        return BORROWS.filter(([m, , b]) => m.id === String(f.topics[1]).toLowerCase() && b >= from && b <= to).map(([m, w, b]) => borrowLog(m, w, b));
      }
      const rawAnswer = raw ? await raw(method, params, n) : undefined;
      if (rawAnswer !== undefined) return rawAnswer;
      if (method === "eth_call" && String(params[0].to).toLowerCase() === MULTICALL3_ADDRESS) {
        const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
        return abiEncode(FN_AGGREGATE3.outTypes, [calls.map(([target, , cd]) => {
          const t = String(target).toLowerCase();
          const sel = cd.slice(0, 10).toLowerCase();
          const args = `0x${cd.slice(10)}`;
          if (t === MULTICALL3_ADDRESS) {
            const v = MC3.get(sel);
            return [true, abiEncode(["uint256"], [v === "getChainId()" ? BigInt(CID) : v === "getBlockNumber()" ? HEAD : v === "getBasefee()" ? baseFee : tsOf(HEAD)])];
          }
          const extra = row ? row(t, sel, args) : null;
          if (extra) return extra;
          const mid = () => String(abiDecode(["bytes32"], args)[0]).toLowerCase();
          if (t === MORPHO && sel === SEL(ABI.market)) return [true, abiEncode(ABI.market.outTypes, byId.get(mid())?.market ?? [0n, 0n, 0n, 0n, 0n, 0n])];
          if (t === MORPHO && sel === SEL(ABI.idToMarketParams)) return [true, abiEncode(ABI.idToMarketParams.outTypes, byId.get(mid()).params)];
          if (t === MORPHO && sel === SEL(ABI.position)) {
            const [id, who] = abiDecode(["bytes32", "address"], args);
            return [true, abiEncode(ABI.position.outTypes, byId.get(String(id).toLowerCase()).pos.get(String(who).toLowerCase()) ?? [0n, 0n, 0n])];
          }
          if (t === FEED && sel === SEL(FN_LRD)) return [true, abiEncode(FN_LRD.outTypes, [7n, FEED_ANSWER.value, tsOf(HEAD) - FEED_ANSWER.ageS, tsOf(HEAD) - FEED_ANSWER.ageS, 7n])];
          if (SUPPLY.has(t) && sel === SEL(FN_TS)) return [true, abiEncode(["uint256"], [SUPPLY.get(t)])];
          if (t === FEED && sel === SEL(ABI.decimals)) return [true, abiEncode(["uint8"], [8n])];
          const orc = MKTS.find((m) => m.params[2] === t);
          if (orc && sel === SEL(ABI.oraclePrice)) return [true, abiEncode(["uint256"], [orc.price])];
          if (DEC.has(t) && sel === SEL(ABI.decimals)) return [true, abiEncode(["uint8"], [DEC.get(t)])];
          return [false, "0x"];
        })]);
      }
      throw new Error(`unexpected ${method}`);
    },
  };
  return n;
}
export const rpcOver = (nodes) => makeFailoverRpc(HOSTS.slice(0, nodes.length), { expectChainId: CID, retries: 0, clientFactory: (u) => nodes[HOSTS.indexOf(u)] });

const tmpDirs = [];
export const tmpDir = () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "w69-bluemm-"));
  tmpDirs.push(d);
  return d;
};
export const cleanupTmp = () => {
  for (const d of tmpDirs.splice(0)) fs.rmSync(d, { recursive: true, force: true });
};
export const cfgFor = ({ dir = tmpDir(), ...extra } = {}) => ({
  enabled: true, chainId: CID, rpcUrls: HOSTS, morpho: null, maxHeadLagS: 90, blockTimeMs: 2000n,
  index: { path: path.join(dir, "morpho_index.json"), maxChunksPerMarket: 8, maxBorrowersPerMarket: 5000 }, ...extra,
});
/** Cycle 1 finds the markets and reads totals; cycle 2 indexes, prices (USD references) and sizes. */
export async function twoCycles(nodes, cfg = cfgFor()) {
  const rpc = rpcOver(nodes);
  const morphoState = {};
  const first = await S.scanMorphoBlueLiq({ cfg, rpc, nowMs: NOW_MS, cycle: 1, morphoState });
  const second = await S.scanMorphoBlueLiq({ cfg, rpc, nowMs: NOW_MS, cycle: 2, morphoState });
  return { first, second, st: morphoState.blueLiq.get(CID), cfg };
}
export const cand = (scan, who) => scan.candidates.find((c) => c.borrower === who);
