// OEV P2 offline fixture: an in-memory Ethereum with the Aave v3 Pool / AaveOracle / Multicall3 views the evaluator reads,
// an SVR DualAggregator whose views are DECODED FROM ITS STORAGE (slot 13 s_hotVars, slot 17 s_transmissions, written
// independently of the module), the geth state-override 3rd param, QuoterV2 quotes and the V3 executor's
// InsufficientProfit probe. getUserAccountData uses this file's own v3.8 formula (not the module's).
import {
  FN_AGGREGATE3, MULTICALL3_ADDRESS, RpcAnswerError, abiDecode, abiEncode, defineFn, keccak256, makeFailoverRpc, openScanQuorum, toQuantity,
} from "../../../evm_hidden_edges_bot/rpc_and_safety.mjs";
import * as S from "../../aave_v3_borrower_scan.mjs";
import * as I from "../../aave_v3_liquidation_inputs.mjs";
import * as X from "../../aave_v3_liquidation_exec.mjs";
import * as E from "../../executor_v3_encoder.mjs";
import * as O from "../../oev_opportunity_eval.mjs";
import { encodeForward } from "./atlas_svr_r9_shapes.mjs";

export const E6 = 10n ** 6n;
export const E8 = 10n ** 8n;
export const WAD = 10n ** 18n;
export const MAXU = (1n << 256n) - 1n;
const M32 = (1n << 32n) - 1n;
export const addr = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const hex32 = (v) => `0x${v.toString(16).padStart(64, "0")}`;
export const HOSTS = ["https://rpc.alpha.invalid/k", "https://rpc.beta.invalid/k", "https://rpc.gamma.invalid/k"];
export const NOW_MS = 1_800_000_000_000;
export const NOW_S = BigInt(NOW_MS / 1000);
export const D1 = S.AAVE_V3_DEPLOYMENTS[1];
export const P1 = I.AAVE_V3_PERIPHERY[1];
export const V1 = X.UNIV3_VENUES[1];
export const HEAD = D1.startBlock + 1_000n;
export const HASH = `0x${"ab".repeat(32)}`;
export const BASE_FEE = 7n;
export const ETH_AGG = "0x7c7fdfca295a787ded12bb5c1a49a8d2cc20e3f8";
export const SP = O.SVR_AAVE_V3_FEEDS[1][ETH_AGG].secondaryProxy;
export const [WETH, USDC, WSTETH] = [P1.weth, addr(0xa0b8), addr(0x7f39)];
export const EXEC = addr(0xe3e3);
export const OPERATOR = addr(0x0a0a);
export const PHASE = 6n << 64n;
export const ROUND0 = 100n;
export const OBS0 = NOW_S - 100n;
export const FLASH_STEPS_ARGS = ["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"];
export const LIQ_SELECTOR = E.encodeFunctionCall(X.LIQUIDATION_CALL_SIG, [WETH, USDC, addr(1), 1n, false]).slice(0, 10);

// ---- DualAggregator storage (Sourcify storageLayout of 0x7c7fdfca…: mapping slot 4 Signer, slot 11 latest config digest,
// slot 13 HotVars, mapping slot 17 Transmission) ----
export const transSlot = (round) => BigInt(keccak256(Buffer.from(hex32(round).slice(2) + hex32(17n).slice(2), "hex")));
export const signerSlotOf = (a) => BigInt(keccak256(Buffer.from(a.slice(2).padStart(64, "0") + hex32(4n).slice(2), "hex")));
export const signerWord = ({ active = true, index }) => (active ? 1n : 0n) | (BigInt(index) << 8n);
export const CONFIG_DIGEST = BigInt(`0x0001${"c0".repeat(30)}`);
export const EPOCH_ROUND0 = 0x1234n; // hotWord's default latestEpochAndRound

// ---- an INDEPENDENT secp256k1 signer for the fixture's oracles (affine, plain double-and-add; not the module's code) ----
const CP = BigInt(`0xffffffffffffffffffffffffffffffff${"fffffffffffffffffffffffefffffc2f"}`);
const CN = BigInt(`0xfffffffffffffffffffffffffffffffe${"baaedce6af48a03bbfd25e8cd0364141"}`);
const CG = [BigInt(`0x79be667ef9dcbbac55a06295ce870b07${"029bfcdb2dce28d959f2815b16f81798"}`), BigInt(`0x483ada7726a3c4655da4fbfc0e1108a8${"fd17b448a68554199c47d08ffb10d4b8"}`)];
const md = (a, m) => ((a % m) + m) % m;
const minv = (a, m) => { let [r0, r1, s0, s1] = [md(a, m), m, 1n, 0n]; while (r1) { const q = r0 / r1; [r0, r1, s0, s1] = [r1, r0 - q * r1, s1, s0 - q * s1]; } return md(s0, m); };
const padd = (p, q) => {
  if (!p) return q;
  if (!q) return p;
  if (p[0] === q[0] && md(p[1] + q[1], CP) === 0n) return null;
  const l = p[0] === q[0] ? md(3n * p[0] * p[0] * minv(2n * p[1], CP), CP) : md((q[1] - p[1]) * minv(q[0] - p[0], CP), CP);
  const x = md(l * l - p[0] - q[0], CP);
  return [x, md(l * (p[0] - x) - p[1], CP)];
};
const pmul = (k, p = CG) => { let r = null; for (let q = p; k > 0n; k >>= 1n, q = padd(q, q)) if (k & 1n) r = padd(r, q); return r; };
/** An oracle key -> its address (keccak of the uncompressed public key). */
export const oracleAddress = (key) => { const [x, y] = pmul(key); return `0x${keccak256(Buffer.from(hex32(x).slice(2) + hex32(y).slice(2), "hex")).slice(-40)}`; };
/** ECDSA over a 32-byte digest with a deterministic nonce -> { r, s, v (0 / 1: rawVs byte) }. */
export function oracleSign(key, digest) {
  const k = md(BigInt(keccak256(Buffer.from(hex32(key).slice(2) + hex32(digest).slice(2), "hex"))), CN - 1n) + 1n;
  const R = pmul(k);
  const r = md(R[0], CN);
  return { r, s: md(minv(k, CN) * (digest + r * key), CN), v: Number(R[1] & 1n) };
}
export const ORACLE_KEYS = [0x51n, 0x52n, 0x53n, 0x54n].map((k) => k * 0x1000_0000_0000_0001n);
export const ORACLES = ORACLE_KEYS.map(oracleAddress);
export const hotWord = ({ f = 1n, epochAndRound = 0x1234n, agg, sec, latestSecondary = true, gasWords = 0xabcdefn }) =>
  f | (epochAndRound << 8n) | (agg << 48n) | (sec << 80n) | (gasWords << 112n) | ((latestSecondary ? 1n : 0n) << 240n);
export const transWord = ({ answer, obs, rec }) => BigInt.asUintN(192, answer) | (obs << 192n) | (rec << 224n);
const hotOf = (w) => ({ agg: (w >> 48n) & M32, sec: (w >> 80n) & M32 });
const transOf = (w = 0n) => ({ answer: BigInt.asIntN(192, w & ((1n << 192n) - 1n)), obs: (w >> 192n) & M32, rec: (w >> 224n) & M32 });

const cfgWord = ({ lt, bonus, decimals }) => 7_500n | (lt << 16n) | (bonus << 32n) | (decimals << 48n) | (1n << 56n) | (1n << 63n) | (1_000n << 152n); // active, flash-loan enabled
/** The chain truth. users: borrower -> { coll: { asset: amount }, debt: { asset: amount } } (config bits follow them). */
export function oevChain({ users = {}, answer = 3_000n * E8, extra = {} } = {}) {
  const storage = new Map([[13n, hotWord({ agg: ROUND0, sec: ROUND0 })], [transSlot(ROUND0), transWord({ answer, obs: OBS0, rec: NOW_S - 90n })], [11n, CONFIG_DIGEST],
    ...ORACLES.map((a, index) => [signerSlotOf(a), signerWord({ index })])]);
  return {
    reserves: [
      { asset: WETH, id: 0n, aToken: addr(0xa0), vDebt: addr(0xd0), cfg: { lt: 8_250n, bonus: 10_500n, decimals: 18n }, virtual: 10n ** 24n },
      { asset: USDC, id: 1n, aToken: addr(0xa1), vDebt: addr(0xd1), cfg: { lt: 7_800n, bonus: 10_450n, decimals: 6n }, virtual: 10n ** 13n },
      { asset: WSTETH, id: 2n, aToken: addr(0xa2), vDebt: addr(0xd2), cfg: { lt: 8_000n, bonus: 10_600n, decimals: 18n }, virtual: 10n ** 24n },
    ],
    storage, minAnswer: 1n, maxAnswer: 10n ** 14n, sources: { [WETH]: SP }, spAggregator: ETH_AGG, wstethRatio: [12n, 10n],
    users, operator: OPERATOR, baseFee: BASE_FEE,
    rates: { [WETH]: { 500: 2_990n, 3000: 2_970n }, [WSTETH]: { 500: 3_580n } }, // QuoterV2: USDC per token, by fee tier
    profit: {}, batchHaircutBps: 0n, gas: { base: 400_000n, perLiq: 500_000n },
    pulled: {}, // borrower -> what the Pool pulls for its liquidation (recorded by the single probe that passes step 0)
    ...extra,
  };
}

const reserveOf = (st, a) => st.reserves.find((r) => r.asset === a);
/** Views at a storage (the pinned state, or the overridden copy). */
function views(st, storage, overridden) {
  const { agg, sec } = hotOf(storage.get(13n));
  const prim = transOf(storage.get(transSlot(agg)));
  const second = transOf(storage.get(transSlot(sec)));
  const eth = second.answer;
  const prices = { [WETH]: eth, [USDC]: E8, [WSTETH]: (eth * st.wstethRatio[0]) / st.wstethRatio[1] };
  st.priceHook?.(prices, overridden);
  return { overridden, prim: [agg, prim.answer, prim.obs, prim.rec, agg], second: [PHASE | sec, second.answer, second.obs, second.rec, PHASE | sec], prices };
}
/** This file's own v3.8 getUserAccountData (GenericLogic): collateral floor, debt ceil, HF = wadDiv(sum c x LT, d) / 1e4. */
export function accountOf(st, u, prices) {
  let c = 0n, d = 0n, lt = 0n;
  const em = u?.eMode ? st.eModes?.[Number(u.eMode)] : null; // a category's LT on the reserves in its bitmap
  for (const r of st.reserves) {
    const unit = 10n ** r.cfg.decimals;
    const a = u?.coll?.[r.asset] ?? 0n;
    const b = u?.debt?.[r.asset] ?? 0n;
    if (a > 0n) { const v = (a * prices[r.asset]) / unit; c += v; lt += v * (em && ((em.bitmap >> r.id) & 1n) ? em.lt : r.cfg.lt); }
    if (b > 0n) d += (b * prices[r.asset] + unit - 1n) / unit;
  }
  return [c, d, 0n, c === 0n ? 0n : lt / c, 7_500n, d === 0n ? MAXU : (lt * WAD + d / 2n) / d / 10_000n];
}
const configOf = (st, u) => st.reserves.reduce((cfg, r) => cfg | ((u?.debt?.[r.asset] ?? 0n) > 0n ? 1n << (2n * r.id) : 0n) | ((u?.coll?.[r.asset] ?? 0n) > 0n ? 1n << (2n * r.id + 1n) : 0n), 0n);

const SEL = new Map([...Object.entries(I.FN), ...Object.entries(X.FN).map(([k, f]) => [`x_${k}`, f]), ...Object.entries(O.FN).map(([k, f]) => [`o_${k}`, f]), ["account", S.GET_USER_ACCOUNT_DATA_FN]]
  .map(([k, fn]) => [`${fn.selector.toLowerCase()}`, [k, fn]]));
const MC3_VIEWS = new Map(["getChainId()", "getBlockNumber()", "getCurrentBlockTimestamp()", "getBasefee()"].map((sig) => [defineFn(sig, [], ["uint256"]).selector.toLowerCase(), sig]));
const REVERT = Symbol("revert");
function answer(st, v, target, name, args) {
  const u = st.users[args[0]];
  switch (name) {
    case "revision": return [12n];
    case "getPool": return [D1.pool];
    case "getPriceOracle": return [P1.oracle];
    case "getPoolDataProvider": return [P1.dataProvider];
    case "reservesList": return [st.reserves.map((r) => r.asset)];
    case "premium": return [5n];
    case "baseUnit": return [E8];
    case "prices": case "o_prices": return [args[0].map((a) => v.prices[a] ?? E8)]; // (an added reserve: 1 USD)
    case "reserveData": { const r = reserveOf(st, args[0]); return [cfgWord(r.cfg), 0n, 0n, 0n, 0n, 0n, 0n, r.id, r.aToken, addr(0), r.vDebt, addr(0), 0n, 0n, 0n]; }
    case "grace": return [0n];
    case "virtualBalance": return [reserveOf(st, args[0]).virtual];
    case "decimals": return [reserveOf(st, target).cfg.decimals];
    case "totalSupply": return [10n ** 30n];
    case "eModeConfig": { const em = st.eModes?.[Number(args[0])]; return em ? [em.lt - 300n, em.lt, em.bonus] : [0n, 0n, 0n]; }
    case "eModeBitmap": return [st.eModes?.[Number(args[0])]?.bitmap ?? 0n];
    case "userConfig": return [configOf(st, u)];
    case "userEMode": return [u?.eMode ?? 0n];
    case "account": if (st.accountRevert?.has(args[0]) && (st.accountRevertWhenBorrower ? st.accountRevertWhenBorrower(v, args[0]) : (st.accountRevertWhen ?? (() => true))(v))) return REVERT;
      return st.accountLie ? st.accountLie(accountOf(st, u, v.prices), args[0], v) : accountOf(st, u, v.prices);
    case "balanceOf": {
      const under = st.reserves.find((r) => r.asset === target && r.aToken === args[0]); // #832 round 4: the reserve's cash
      if (under) return [under.cash ?? under.virtual];
      const a = st.reserves.find((r) => r.aToken === target);
      const d = st.reserves.find((r) => r.vDebt === target);
      return [(a ? u?.coll?.[a.asset] : u?.debt?.[d.asset]) ?? 0n];
    }
    case "x_factory": return [V1.factory];
    case "x_operator": return [st.operator];
    case "x_quote": { const rate = st.rates[args[0]]?.[Number(args[3])]; return rate == null ? REVERT : [(args[2] * rate * E6) / WAD, 0n, 1, 100_000n]; }
    case "o_roundData": return target === ETH_AGG ? v.prim : target === SP ? v.second : REVERT;
    case "o_aggregator": return [st.spAggregator];
    case "o_minAnswer": return [st.minAnswer];
    case "o_maxAnswer": return [st.maxAnswer];
    case "o_source": return [st.sources[args[0]] ?? addr(0xdead)];
    default: throw new Error(`unmocked ${name}`);
  }
}

/** The borrowers each liquidationCall step of an executeFlashSteps call names. */
export function liquidatedBorrowers(data) {
  const steps = E.abiDecode(FLASH_STEPS_ARGS, `0x${data.slice(10)}`)[4];
  return steps.filter((s) => s[6].slice(0, 10) === LIQ_SELECTOR).map((s) => E.abiDecode(["address", "address", "address", "uint256", "bool"], `0x${s[6].slice(10)}`)[2]);
}

/** One provider over the truth `st`; `over` replaces fields for this provider only (lying / down / no override support). */
export function oevNode(st, over = {}, { delayMs = null } = {}) {
  const n = {
    methods: [], overrideReads: 0, sims: 0, estimates: 0,
    async call(method, params = []) {
      if (delayMs) await new Promise((r) => setTimeout(r, delayMs()));
      n.methods.push(method);
      const s = { ...st, ...over };
      // ignoreOverrideChunk(calls): this provider drops the override on the Multicall3 chunks the predicate selects
      const mcCalls = method === "eth_call" && String(params[0]?.to).toLowerCase() === MULTICALL3_ADDRESS ? abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`)[0] : null;
      const ov = s.ignoreOverride || (mcCalls && s.ignoreOverrideChunk?.(mcCalls)) ? null : params[method === "eth_call" || method === "eth_estimateGas" ? 2 : 99]?.[ETH_AGG]?.stateDiff;
      const storage = new Map(s.storage);
      if (ov) for (const [k, w] of Object.entries(ov)) storage.set(BigInt(k), BigInt(w));
      if (method === "eth_chainId") return "0x1";
      if (method === "eth_blockNumber") return toQuantity(HEAD);
      if (method === "eth_getBlockByNumber") return { number: toQuantity(HEAD), hash: HASH, timestamp: toQuantity(NOW_S), baseFeePerGas: toQuantity(s.baseFee) };
      if (method === "eth_getStorageAt") {
        if (params[2]?.blockHash !== HASH || params[2]?.requireCanonical !== true || params[0] !== ETH_AGG) throw new Error("unexpected storage read");
        n.storageServed = true;
        if (s.storageAnswer) return s.storageAnswer();
        return hex32((storage.get(BigInt(params[1])) ?? 0n) ^ (s.storageXor ?? 0n));
      }
      const liqs = params[0]?.to === EXEC ? liquidatedBorrowers(params[0].data) : [];
      if (method === "eth_estimateGas") {
        n.estimates++;
        if (!ov) throw new RpcAnswerError("execution reverted", 3, E.encodeV3Error("StepFailed(uint256)", [0n]));
        return toQuantity(s.gas.base + s.gas.perLiq * BigInt(liqs.length));
      }
      if (method !== "eth_call") throw new Error(`unexpected method ${method}`);
      if (params[1]?.blockHash !== HASH) throw new Error("header not found");
      // a provider that loses the pin once it served the storage word: its header-only (confirmPin) batch is refused
      if (s.pinLostAfterStorage && n.storageServed && params[0].to !== EXEC && abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`)[0].length === 4) {
        throw new RpcAnswerError("header not found", -32000, null);
      }
      if (s.batchError && params[0].to !== EXEC && s.batchError(Boolean(ov))) throw new RpcAnswerError("SECRET-PROVIDER-TEXT internal oops", -32000, null);
      if (params[0].to === EXEC) {
        n.sims++;
        // without the oracle update the borrower is healthy: liquidationCall reverts inside step 0
        if (!ov) throw new RpcAnswerError("execution reverted", 3, E.encodeV3Error("StepFailed(uint256)", [0n]));
        // #833 R5: the Pool pulls the flash amount of a single liquidation; a step 0 approval below it (the pull probe) fails
        const [, , , flashAmount, steps] = E.abiDecode(FLASH_STEPS_ARGS, `0x${params[0].data.slice(10)}`);
        if (liqs.length === 1 && steps[0][4] < flashAmount + (s.pullDelta ?? 0n)) throw new RpcAnswerError("execution reverted", 3, E.encodeV3Error("StepFailed(uint256)", [0n]));
        if (liqs.length === 1) st.pulled[liqs[0]] = flashAmount + (s.pullDelta ?? 0n);
        // a batch: each liquidation step pulls that borrower's own repayment (+ batchPullDelta); an approval below it fails there
        if (liqs.length > 1) {
          for (const [j, stp] of steps.entries()) {
            if (stp[6].slice(0, 10) !== LIQ_SELECTOR) continue;
            const b = E.abiDecode(["address", "address", "address", "uint256", "bool"], `0x${stp[6].slice(10)}`)[2];
            if (st.pulled[b] === undefined) throw new Error("batch before its single");
            if (stp[4] < st.pulled[b] + (s.batchPullDelta?.[b] ?? 0n)) throw new RpcAnswerError("execution reverted", 3, E.encodeV3Error("StepFailed(uint256)", [BigInt(j)]));
          }
        }
        const gross = liqs.reduce((a, b) => a + (s.profit[b] ?? 0n), 0n);
        const actual = liqs.length > 1 ? (gross * (10_000n - s.batchHaircutBps)) / 10_000n : gross;
        const minProfit = E.abiDecode(FLASH_STEPS_ARGS, `0x${params[0].data.slice(10)}`)[6];
        if (minProfit > actual) throw new RpcAnswerError("execution reverted", 3, E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]));
        return "0x";
      }
      if (ov) n.overrideReads++;
      const v = views(s, storage, Boolean(ov));
      const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
      return abiEncode(FN_AGGREGATE3.outTypes, [calls.map(([target, , cd]) => {
        const sel = cd.slice(0, 10).toLowerCase();
        const view = String(target).toLowerCase() === MULTICALL3_ADDRESS ? MC3_VIEWS.get(sel) : null;
        if (view) return [true, abiEncode(["uint256"], [view === "getChainId()" ? 1n : view === "getBlockNumber()" ? HEAD : view === "getBasefee()" ? s.baseFee : NOW_S])];
        const [name, fn] = SEL.get(sel);
        const out = answer(s, v, String(target).toLowerCase(), name, abiDecode(fn.inTypes, `0x${cd.slice(10)}`));
        return out === REVERT ? [false, "0x"] : [true, abiEncode(fn.outTypes, out)];
      })]);
    },
  };
  return n;
}
export const rpcOver = (nodes) => makeFailoverRpc(HOSTS.slice(0, nodes.length), { expectChainId: 1, retries: 0, clientFactory: (u) => nodes[HOSTS.indexOf(u)] });
export const quorumOf = (nodes, { chunkSize } = {}) => openScanQuorum(rpcOver(nodes), { chainId: 1, nowMs: NOW_MS, maxHeadLagS: 30, concurrency: 64, ...(chunkSize ? { chunkSize } : {}) });
/** A decodeSvrHint-shaped trigger (svr_mevshare_listener.mjs OEV P1) for the pinned ETH/USD SVR aggregator. */
export const trigger = (answer, over = {}) => ({
  kind: "svr_oracle_update", chainId: 1, hintHash: `0x${"11".repeat(32)}`, txHash: null, feed: "eth-usd-svr", aggregator: ETH_AGG, decimals: 8,
  answer: String(answer), observationsTimestamp: Number(OBS0 + 50n), observationCount: 9, stateBlock: Number(HEAD), blockTarget: { block: Number(HEAD) + 1, maxBlock: Number(HEAD) + 4 }, ...over,
});

const word = (v) => BigInt.asUintN(256, BigInt(v)).toString(16).padStart(64, "0");
/**
 * The exact forward(aggregator, transmitSecondary(ctx, report, rs, ss, vs)) calldata of an SVR update whose median is
 * `answer` and whose report is observed at `obs` (3 sorted observations), canonical as the aggregator requires (encoded
 * by atlas_svr_r9_shapes.mjs from the ABI spec, not by the module's decoder). By default the pinned fixture aggregator
 * ACCEPTS it: config digest = slot 11, epochAndRound = EPOCH_ROUND0 + 1, f + 1 = 2 signatures by registered oracles over
 * keccak256(abi.encode(keccak256(report), ctx)) (this file's own signer). `signWith`: oracle keys; `sigs`: raw
 * { r, s, v } overrides; `ctxWords`: the three context words.
 */
export function forwardFor(answer, obs, { aggregator = ETH_AGG, observations = [answer - 1n, answer, answer + 1n], epochAndRound = EPOCH_ROUND0 + 1n, configDigest = CONFIG_DIGEST,
  ctxWords = [configDigest, epochAndRound, 3n], signWith = ORACLE_KEYS.slice(0, 2), sigs = null, ...opt } = {}) {
  const report = word(obs) + `000102${"0".repeat(58)}` + word(0x80) + word(1n) + word(observations.length) + observations.map(word).join("");
  const digest = BigInt(keccak256(Buffer.from(keccak256(Buffer.from(report, "hex")).slice(2) + ctxWords.map(word).join(""), "hex")));
  const signed = sigs ?? signWith.map((k) => oracleSign(k, digest));
  const vs = signed.map((x) => x.v.toString(16).padStart(2, "0")).join("").padEnd(64, "0");
  return encodeForward({ agg: aggregator.slice(2), ctx: ctxWords.map(word), report, rs: signed.map((x) => word(x.r)), ss: signed.map((x) => word(x.s)), vs }, opt);
}
/** forwardFor of a fixture trigger (its answer and observationsTimestamp). */
export const forwardOf = (t, opt) => forwardFor(BigInt(t.answer), BigInt(t.observationsTimestamp), opt);
