/**
 * APEX Wave 58 PR-B8 (Lane B) — exact Solidity ABI calldata for contracts/ApexAtomicFlashExecutorV3.sol and the
 * direct-EOA protocol calls of the Stage 1 EVM bots. Pure Node 22 ESM, zero dependencies (Keccak-256 comes from
 * ./evm_live_signer.mjs).
 *
 * V3 entrypoints (signatures read line by line from the contract; selectors are computed, never hand-typed):
 *   executeUniV4Unlock(address poolManager, bytes unlockData, address profitToken, uint256 minProfit)
 *       unlockData = abi.encode(Step[])
 *   executeFlashSteps(uint8 flashKind, address provider, address loanToken, uint256 amount, Step[] steps,
 *                     address profitToken, uint256 minProfit)       FLASH_MORPHO 0, FLASH_BALANCER 1, FLASH_AAVE 2, FLASH_EULER 3
 *   executeMorphoPreLiq(address preLiqContract, bytes preLiqCalldata, Step[] unwindSteps, address loanToken,
 *                       uint256 minProfit)                           preLiqCalldata = abi.encode(borrower, seized, shares)
 *   executeBatchSteps(Step[] steps, address profitToken, uint256 minProfit)
 *   Step = (address target, address tokenIn, address tokenOut, uint8 mode, uint256 amountIn, uint256 patchOffset,
 *           bytes callData), MODE_CALL 0 / MODE_PAY 1, NATIVE = 0xEeee...EEeE
 *
 * Client-side refusals BEFORE anything is simulated (each mirrors an on-chain revert, so a bad plan never costs a
 * round trip): minProfit must be > 0 (ZeroMinProfit), every target / provider / profit token a valid non-zero hex
 * address (bad mixed-case checksums refused), mode in {0, 1}, patchOffset 0 or >= 4 inside callData (BadPatch), and
 * none of the 10 approval-granting selectors the contract refuses (ForbiddenSelector).
 *
 * Direct EOA calls (no executor): Sky Dog.bark / Clipper.redo / Clipper.take, Curve PegKeeperV2.update(address) and the
 * Euler V2 EVC.batch(BatchItem[]) liquidation path (the EVC is called directly by the EOA, never allowlisted on V3).
 */

import {
  LiveSignerError,
  MAX_UINT256,
  ZERO_ADDRESS,
  bytesToHex,
  concatBytes,
  functionSelector,
  hexToBytes,
  isValidAddress,
  utf8Bytes,
} from "./evm_live_signer.mjs";

const lc = (s) => String(s ?? "").toLowerCase();
const HEX_RE = /^0x(?:[0-9a-fA-F]{2})*$/;
const BYTES32_RE = /^0x[0-9a-fA-F]{64}$/;

// ---------------------------------------------------------------------------------------------------------------
// Generic ABI codec (address, bool, uint<M>, int<M>, bytes<M>, bytes, string, T[], T[k], tuples)
// ---------------------------------------------------------------------------------------------------------------
function splitTopLevel(s) {
  const out = [];
  let depth = 0;
  let cur = "";
  for (const ch of s) {
    if (ch === "(") depth++;
    if (ch === ")") depth--;
    if (ch === "," && depth === 0) {
      out.push(cur);
      cur = "";
    } else cur += ch;
  }
  if (depth !== 0) throw new LiveSignerError("ABI_TYPE", "unbalanced tuple parentheses");
  if (cur.length || out.length) out.push(cur);
  return out;
}

const TYPE_CACHE = new Map();

export function parseAbiType(raw) {
  const t = String(raw).trim();
  if (TYPE_CACHE.has(t)) return TYPE_CACHE.get(t);
  let node;
  const arr = /^(.*)\[(\d*)\]$/.exec(t);
  if (arr) node = { kind: "array", inner: parseAbiType(arr[1]), length: arr[2] === "" ? null : Number(arr[2]) };
  else if (t.startsWith("(") && t.endsWith(")")) node = { kind: "tuple", components: (t.length === 2 ? [] : splitTopLevel(t.slice(1, -1))).map(parseAbiType) };
  else if (t === "address") node = { kind: "address" };
  else if (t === "bool") node = { kind: "bool" };
  else if (t === "bytes") node = { kind: "bytes" };
  else if (t === "string") node = { kind: "string" };
  else {
    const m = /^(u?int)(\d*)$/.exec(t);
    const b = /^bytes(\d+)$/.exec(t);
    if (m) {
      const bits = m[2] === "" ? 256 : Number(m[2]);
      if (bits < 8 || bits > 256 || bits % 8) throw new LiveSignerError("ABI_TYPE", `bad integer width in ${t}`);
      node = { kind: m[1], bits };
    } else if (b) {
      const n = Number(b[1]);
      if (n < 1 || n > 32) throw new LiveSignerError("ABI_TYPE", `bad fixed bytes width in ${t}`);
      node = { kind: "fixedBytes", size: n };
    } else throw new LiveSignerError("ABI_TYPE", `unsupported ABI type ${t.slice(0, 40)}`);
  }
  TYPE_CACHE.set(t, node);
  return node;
}

function isDynamic(node) {
  if (node.kind === "bytes" || node.kind === "string") return true;
  if (node.kind === "array") return node.length === null || isDynamic(node.inner);
  if (node.kind === "tuple") return node.components.some(isDynamic);
  return false;
}

function staticSize(node) {
  if (node.kind === "tuple") return node.components.reduce((s, c) => s + staticSize(c), 0);
  if (node.kind === "array") return node.length * staticSize(node.inner);
  return 32;
}

const toBigInt = (v, what) => {
  if (typeof v === "bigint") return v;
  if (typeof v === "number" && Number.isSafeInteger(v)) return BigInt(v);
  if (typeof v === "string" && /^-?(?:0x[0-9a-fA-F]+|\d+)$/.test(v)) return v.startsWith("-") ? -BigInt(v.slice(1)) : BigInt(v);
  if (typeof v === "boolean") throw new LiveSignerError("ABI_VALUE", `${what} must be an integer, not a boolean`);
  throw new LiveSignerError("ABI_VALUE", `${what} must be an integer`);
};

function word(n) {
  const out = new Uint8Array(32);
  let v = n;
  for (let i = 31; i >= 0 && v > 0n; i--) {
    out[i] = Number(v & 0xffn);
    v >>= 8n;
  }
  return out;
}

function padRight(bytes) {
  const len = Math.ceil(bytes.length / 32) * 32;
  const out = new Uint8Array(len);
  out.set(bytes);
  return out;
}

function encodeNode(node, value, path) {
  switch (node.kind) {
    case "address": {
      if (typeof value !== "string" || !isValidAddress(value, { allowZero: true })) throw new LiveSignerError("ABI_VALUE", `${path} is not a valid address`);
      return word(BigInt(value));
    }
    case "bool":
      if (typeof value !== "boolean") throw new LiveSignerError("ABI_VALUE", `${path} must be a boolean`);
      return word(value ? 1n : 0n);
    case "uint": {
      const v = toBigInt(value, path);
      if (v < 0n || v >= 1n << BigInt(node.bits)) throw new LiveSignerError("ABI_VALUE", `${path} out of uint${node.bits} range`);
      return word(v);
    }
    case "int": {
      const v = toBigInt(value, path);
      const lim = 1n << BigInt(node.bits - 1);
      if (v < -lim || v >= lim) throw new LiveSignerError("ABI_VALUE", `${path} out of int${node.bits} range`);
      return word(v < 0n ? (1n << 256n) + v : v);
    }
    case "fixedBytes": {
      const b = typeof value === "string" ? hexToBytes(value) : value;
      if (!(b instanceof Uint8Array) || b.length !== node.size) throw new LiveSignerError("ABI_VALUE", `${path} must be exactly ${node.size} bytes`);
      return padRight(b);
    }
    case "bytes":
    case "string": {
      const b = node.kind === "string" ? utf8Bytes(value) : typeof value === "string" ? hexToBytes(value) : value;
      if (!(b instanceof Uint8Array)) throw new LiveSignerError("ABI_VALUE", `${path} must be 0x hex bytes`);
      return concatBytes(word(BigInt(b.length)), padRight(b));
    }
    case "array": {
      if (!Array.isArray(value)) throw new LiveSignerError("ABI_VALUE", `${path} must be an array`);
      if (node.length !== null && value.length !== node.length) throw new LiveSignerError("ABI_VALUE", `${path} must have ${node.length} items`);
      const body = encodeSequence(value.map(() => node.inner), value, path);
      return node.length === null ? concatBytes(word(BigInt(value.length)), body) : body;
    }
    case "tuple": {
      if (!Array.isArray(value) || value.length !== node.components.length) throw new LiveSignerError("ABI_VALUE", `${path} must be a ${node.components.length}-item tuple`);
      return encodeSequence(node.components, value, path);
    }
    default:
      throw new LiveSignerError("ABI_TYPE", `cannot encode ${node.kind}`);
  }
}

function encodeSequence(nodes, values, path) {
  const headSize = nodes.reduce((s, n) => s + (isDynamic(n) ? 32 : staticSize(n)), 0);
  const heads = [];
  const tails = [];
  let tailLen = 0;
  nodes.forEach((n, i) => {
    const enc = encodeNode(n, values[i], `${path}[${i}]`);
    if (isDynamic(n)) {
      heads.push(word(BigInt(headSize + tailLen)));
      tails.push(enc);
      tailLen += enc.length;
    } else heads.push(enc);
  });
  return concatBytes(...heads, ...tails);
}

/** abi.encode(types..., values...) -> 0x hex. Values: addresses as hex, integers as BigInt, tuples as arrays. */
export function abiEncode(types, values) {
  if (!Array.isArray(types) || !Array.isArray(values) || types.length !== values.length) throw new LiveSignerError("ABI_VALUE", "types and values must be equal-length arrays");
  return bytesToHex(encodeSequence(types.map(parseAbiType), values, "arg"));
}

function readWord(b, off) {
  if (off < 0 || off + 32 > b.length) throw new LiveSignerError("ABI_DECODE", "data too short");
  let v = 0n;
  for (let i = 0; i < 32; i++) v = (v << 8n) | BigInt(b[off + i]);
  return v;
}

function decodeNode(node, b, base, off) {
  switch (node.kind) {
    case "address": {
      const v = readWord(b, base + off);
      if (v >> 160n) throw new LiveSignerError("ABI_DECODE", "dirty address word");
      return `0x${v.toString(16).padStart(40, "0")}`;
    }
    case "bool": {
      const v = readWord(b, base + off);
      if (v > 1n) throw new LiveSignerError("ABI_DECODE", "dirty bool word");
      return v === 1n;
    }
    case "uint": {
      const v = readWord(b, base + off);
      if (v >> BigInt(node.bits)) throw new LiveSignerError("ABI_DECODE", `dirty uint${node.bits} word`);
      return v;
    }
    case "int": {
      const v = readWord(b, base + off);
      return v >= 1n << 255n ? v - (1n << 256n) : v;
    }
    case "fixedBytes":
      if (base + off + 32 > b.length) throw new LiveSignerError("ABI_DECODE", "data too short");
      return bytesToHex(b.subarray(base + off, base + off + node.size));
    case "bytes":
    case "string": {
      const at = base + Number(readWord(b, base + off));
      const len = Number(readWord(b, at));
      if (at + 32 + len > b.length) throw new LiveSignerError("ABI_DECODE", "bytes overrun");
      const slice = b.subarray(at + 32, at + 32 + len);
      return node.kind === "string" ? Buffer.from(slice).toString("utf8") : bytesToHex(slice);
    }
    case "array": {
      let start;
      let len;
      if (node.length === null) {
        start = base + Number(readWord(b, base + off));
        len = Number(readWord(b, start));
        if (len > 10_000) throw new LiveSignerError("ABI_DECODE", "array too long");
        start += 32;
      } else {
        start = isDynamic(node.inner) ? base + Number(readWord(b, base + off)) : base + off;
        len = node.length;
      }
      return decodeSequence(Array.from({ length: len }, () => node.inner), b, start);
    }
    case "tuple": {
      const start = isDynamic(node) ? base + Number(readWord(b, base + off)) : base + off;
      return decodeSequence(node.components, b, start);
    }
    default:
      throw new LiveSignerError("ABI_TYPE", `cannot decode ${node.kind}`);
  }
}

function decodeSequence(nodes, b, start) {
  const out = [];
  let off = 0;
  for (const n of nodes) {
    if (isDynamic(n)) {
      out.push(decodeNode(n, b, start, off));
      off += 32;
    } else {
      out.push(decodeNode(n, b, start, off));
      off += staticSize(n);
    }
  }
  return out;
}

/** abi.decode(hex, (types...)) -> array of values (BigInt integers, lowercase addresses, 0x hex bytes). */
export function abiDecode(types, hex) {
  const b = typeof hex === "string" ? hexToBytes(hex) : hex;
  return decodeSequence(types.map(parseAbiType), b, 0);
}

/** selector(signature) || abi.encode(args) for the argument types inside the signature's parentheses. */
export function encodeFunctionCall(signature, values) {
  const open = signature.indexOf("(");
  if (open <= 0 || !signature.endsWith(")")) throw new LiveSignerError("ABI_TYPE", "signature must be name(types)");
  const inner = signature.slice(open + 1, -1);
  const types = inner === "" ? [] : splitTopLevel(inner);
  return `${functionSelector(signature)}${abiEncode(types, values).slice(2)}`;
}

// ---------------------------------------------------------------------------------------------------------------
// ApexAtomicFlashExecutorV3
// ---------------------------------------------------------------------------------------------------------------
export const NATIVE = "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee";
export const FLASH_KIND = Object.freeze({ MORPHO: 0, BALANCER: 1, AAVE: 2, EULER: 3 });
export const MODE_CALL = 0;
export const MODE_PAY = 1;
export const MAX_STEPS = 32;
export const STEP_TUPLE = "(address,address,address,uint8,uint256,uint256,bytes)";
export const V3_SIGNATURES = Object.freeze({
  executeUniV4Unlock: "executeUniV4Unlock(address,bytes,address,uint256)",
  executeFlashSteps: `executeFlashSteps(uint8,address,address,uint256,${STEP_TUPLE}[],address,uint256)`,
  executeMorphoPreLiq: `executeMorphoPreLiq(address,bytes,${STEP_TUPLE}[],address,uint256)`,
  executeBatchSteps: `executeBatchSteps(${STEP_TUPLE}[],address,uint256)`,
});
export const V3_SELECTORS = Object.freeze(Object.fromEntries(Object.entries(V3_SIGNATURES).map(([k, s]) => [k, functionSelector(s)])));

/** The 10 approval-granting selectors ApexAtomicFlashExecutorV3._isForbiddenSelector refuses (computed, then pinned). */
export const FORBIDDEN_SELECTOR_SIGNATURES = Object.freeze([
  "approve(address,uint256)",
  "increaseAllowance(address,uint256)",
  "increaseApproval(address,uint256)",
  "setApprovalForAll(address,bool)",
  "approve(address,uint256,uint256)", // ERC-6909 (Uniswap V4 PoolManager)
  "setOperator(address,bool)", // ERC-6909 (Uniswap V4 PoolManager)
  "approve(address,address,uint160,uint48)", // Permit2
  "setAccountOperator(address,address,bool)", // Euler EVC
  "permit(address,address,uint256,uint256,uint8,bytes32,bytes32)", // EIP-2612
  "permit(address,address,uint256,uint256,bool,uint8,bytes32,bytes32)", // DAI
]);
export const FORBIDDEN_SELECTORS = Object.freeze(FORBIDDEN_SELECTOR_SIGNATURES.map(functionSelector));
const FORBIDDEN_SET = new Set(FORBIDDEN_SELECTORS);

export const V3_ERROR_SIGNATURES = Object.freeze([
  "Unauthorized()", "IsPaused()", "Reentrancy()", "ZeroAddress()", "ZeroMinProfit()", "ProviderNotAllowed(address)",
  "TargetNotAllowed(address)", "NoCode(address)", "InvalidCallback(address)", "CallbackMissing()", "UnknownFlashKind(uint8)",
  "ForbiddenSelector(uint256)", "BadPatch(uint256)", "StepFailed(uint256)", "NothingSeized()", "BadAmount()",
  "BalanceDecreased(address,uint256,uint256)", "InsufficientProfit(uint256,uint256)", "TokenCallFailed(address)",
  "Error(string)", "Panic(uint256)",
]);
const ERROR_BY_SELECTOR = new Map(V3_ERROR_SIGNATURES.map((sig) => {
  const open = sig.indexOf("(");
  const inner = sig.slice(open + 1, -1);
  return [functionSelector(sig), { name: sig.slice(0, open), types: inner ? splitTopLevel(inner) : [] }];
}));

/** Decode a V3 custom error (or Error(string) / Panic(uint256)) revert payload; null when unknown or malformed. */
export function decodeV3Revert(hex) {
  if (typeof hex !== "string" || !HEX_RE.test(hex) || hex.length < 10) return null;
  const e = ERROR_BY_SELECTOR.get(lc(hex.slice(0, 10)));
  if (!e) return null;
  try {
    return { name: e.name, args: e.types.length ? abiDecode(e.types, `0x${hex.slice(10)}`) : [] };
  } catch {
    return null;
  }
}

export function encodeV3Error(signature, args = []) {
  const sel = functionSelector(signature);
  const open = signature.indexOf("(");
  const inner = signature.slice(open + 1, -1);
  return `${sel}${(inner ? abiEncode(splitTopLevel(inner), args) : "0x").slice(2)}`;
}

function reqAddr(v, what, { allowZero = false } = {}) {
  if (typeof v !== "string" || !isValidAddress(v, { allowZero })) throw new LiveSignerError("V3_INVALID", `${what} must be a ${allowZero ? "" : "non-zero "}hex address (valid checksum)`);
  return lc(v);
}

function reqUint(v, what, { min = 0n, max = MAX_UINT256 } = {}) {
  const n = toBigInt(v, what);
  if (n < min || n > max) throw new LiveSignerError("V3_INVALID", `${what} out of range`);
  return n;
}

/** The first 4 bytes of calldata, or null when shorter. */
export function selectorOf(callData) {
  return typeof callData === "string" && callData.length >= 10 ? lc(callData.slice(0, 10)) : null;
}

export function isForbiddenSelector(callData) {
  const sel = selectorOf(callData);
  return sel !== null && FORBIDDEN_SET.has(sel);
}

/** Validate + normalize one Step exactly as _runSteps will treat it; throws V3_INVALID with the step index. */
export function validateStep(step, i = 0) {
  if (!step || typeof step !== "object") throw new LiveSignerError("V3_INVALID", `step ${i} is not an object`);
  const target = reqAddr(step.target, `step ${i} target`);
  const tokenIn = reqAddr(step.tokenIn ?? ZERO_ADDRESS, `step ${i} tokenIn`, { allowZero: true });
  const tokenOut = reqAddr(step.tokenOut ?? ZERO_ADDRESS, `step ${i} tokenOut`, { allowZero: true });
  const mode = Number(step.mode ?? MODE_CALL);
  if (mode !== MODE_CALL && mode !== MODE_PAY) throw new LiveSignerError("V3_INVALID", `step ${i} mode must be 0 (CALL) or 1 (PAY)`);
  const amountIn = reqUint(step.amountIn ?? 0n, `step ${i} amountIn`);
  const patchOffset = reqUint(step.patchOffset ?? 0n, `step ${i} patchOffset`);
  const callData = step.callData ?? "0x";
  if (typeof callData !== "string" || !HEX_RE.test(callData)) throw new LiveSignerError("V3_INVALID", `step ${i} callData must be 0x hex`);
  const len = BigInt((callData.length - 2) / 2);
  if (patchOffset !== 0n && (patchOffset < 4n || len < 36n || patchOffset > len - 32n)) {
    throw new LiveSignerError("V3_INVALID", `step ${i} patchOffset must be 0 or >= 4 and inside callData (BadPatch)`);
  }
  if (isForbiddenSelector(callData)) throw new LiveSignerError("V3_FORBIDDEN_SELECTOR", `step ${i} calls approval-granting selector ${selectorOf(callData)}`);
  if (len === 0n && tokenIn !== NATIVE) throw new LiveSignerError("V3_INVALID", `step ${i} has no callData and sends no native value`);
  return { target, tokenIn, tokenOut, mode, amountIn, patchOffset, callData: lc(callData) };
}

function validateSteps(steps, what = "steps") {
  if (!Array.isArray(steps) || steps.length === 0) throw new LiveSignerError("V3_INVALID", `${what} must be a non-empty array`);
  if (steps.length > MAX_STEPS) throw new LiveSignerError("V3_INVALID", `${what} has more than ${MAX_STEPS} steps`);
  return steps.map((s, i) => validateStep(s, i));
}

const stepTuple = (s) => [s.target, s.tokenIn, s.tokenOut, s.mode, s.amountIn, s.patchOffset, s.callData];

/**
 * _runSteps starts with amt = 0 (batch / V4 unlock) or a non-zero amount (flash loan, PreLiquidation seized delta); a
 * patched step whose amount (amountIn, else the live amount) would be 0 reverts BadPatch on chain, so refuse it here.
 */
function checkLiveAmounts(steps, liveAtStart) {
  let live = liveAtStart;
  steps.forEach((s, i) => {
    const use = s.amountIn !== 0n ? s.amountIn : live;
    if (s.patchOffset !== 0n && use === 0n) throw new LiveSignerError("V3_INVALID", `step ${i} patches a live amount before any step produced one (BadPatch)`);
    if (s.tokenOut !== ZERO_ADDRESS) live = 1n;
  });
  return steps;
}

function reqMinProfit(minProfit) {
  const v = toBigInt(minProfit, "minProfit");
  if (v <= 0n) throw new LiveSignerError("V3_ZERO_MIN_PROFIT", "minProfit must be > 0 (ZeroMinProfit)");
  if (v > MAX_UINT256) throw new LiveSignerError("V3_INVALID", "minProfit exceeds uint256");
  return v;
}

/** abi.encode(Step[]) — the unlockData of executeUniV4Unlock. */
export function encodeSteps(steps) {
  const v = validateSteps(steps);
  return abiEncode([`${STEP_TUPLE}[]`], [v.map(stepTuple)]);
}

export function encodeExecuteUniV4Unlock({ poolManager, steps, profitToken, minProfit }) {
  const pm = reqAddr(poolManager, "poolManager");
  const v = checkLiveAmounts(validateSteps(steps), 0n);
  const unlockData = abiEncode([`${STEP_TUPLE}[]`], [v.map(stepTuple)]);
  return encodeFunctionCall(V3_SIGNATURES.executeUniV4Unlock, [pm, unlockData, reqAddr(profitToken, "profitToken"), reqMinProfit(minProfit)]);
}

export function encodeExecuteFlashSteps({ flashKind, provider, loanToken, amount, steps, profitToken, minProfit }) {
  const kind = Number(flashKind);
  if (!Object.values(FLASH_KIND).includes(kind)) throw new LiveSignerError("V3_INVALID", "flashKind must be FLASH_MORPHO 0, FLASH_BALANCER 1, FLASH_AAVE 2 or FLASH_EULER 3");
  const loan = reqAddr(loanToken, "loanToken");
  if (loan === NATIVE) throw new LiveSignerError("V3_INVALID", "loanToken may not be NATIVE (BadAmount)");
  const amt = reqUint(amount, "amount", { min: 1n });
  const v = checkLiveAmounts(validateSteps(steps), amt);
  return encodeFunctionCall(V3_SIGNATURES.executeFlashSteps, [
    kind, reqAddr(provider, "provider"), loan, amt, v.map(stepTuple), reqAddr(profitToken, "profitToken"), reqMinProfit(minProfit),
  ]);
}

/** Morpho PreLiquidation: exactly one of seizedAssets / repaidShares is non-zero (PreLiquidation's own rule). */
export function encodeExecuteMorphoPreLiq({ preLiquidation, borrower, seizedAssets = 0n, repaidShares = 0n, unwindSteps, loanToken, minProfit }) {
  const seized = reqUint(seizedAssets, "seizedAssets");
  const shares = reqUint(repaidShares, "repaidShares");
  if ((seized === 0n) === (shares === 0n)) throw new LiveSignerError("V3_INVALID", "exactly one of seizedAssets / repaidShares must be non-zero");
  const preLiqCalldata = abiEncode(["address", "uint256", "uint256"], [reqAddr(borrower, "borrower"), seized, shares]);
  const v = checkLiveAmounts(validateSteps(unwindSteps, "unwindSteps"), 1n);
  return encodeFunctionCall(V3_SIGNATURES.executeMorphoPreLiq, [
    reqAddr(preLiquidation, "preLiquidation"), preLiqCalldata, v.map(stepTuple), reqAddr(loanToken, "loanToken"), reqMinProfit(minProfit),
  ]);
}

export function encodeExecuteBatchSteps({ steps, profitToken, minProfit }) {
  const v = checkLiveAmounts(validateSteps(steps), 0n);
  return encodeFunctionCall(V3_SIGNATURES.executeBatchSteps, [v.map(stepTuple), reqAddr(profitToken, "profitToken"), reqMinProfit(minProfit)]);
}

/**
 * Own-property dispatch lookup: every dispatch table in this module is read through here, so an inherited
 * Object.prototype key ("constructor", "toString", "__proto__", "valueOf", ...) can never resolve to an implicit
 * builder/encoder. Returns undefined for any key the table does not own.
 */
export function ownDispatch(table, key) {
  if (typeof key !== "string" && typeof key !== "number") return undefined;
  const k = String(key);
  return Object.hasOwn(table, k) ? table[k] : undefined;
}

export const V3_PATHS = Object.freeze({
  UNIV4_UNLOCK: encodeExecuteUniV4Unlock,
  FLASH_STEPS: encodeExecuteFlashSteps,
  MORPHO_PRELIQ: encodeExecuteMorphoPreLiq,
  BATCH_STEPS: encodeExecuteBatchSteps,
});

/**
 * The binding a live session needs for one V3 call: encode(minProfit) re-encodes the SAME call with a new minProfit
 * (the session probes with type(uint256).max -> InsufficientProfit(actual, max), then signs with a minProfit just under
 * the probed profit), `floor` is the owner's minimum, decodeRevert names every V3 error. The call is validated once
 * here, so a bad plan throws before any simulation.
 */
export function bindV3Call(path, args) {
  const enc = ownDispatch(V3_PATHS, path);
  if (typeof enc !== "function") throw new LiveSignerError("V3_INVALID", `unknown V3 path ${String(path).slice(0, 24)}`);
  const floor = reqMinProfit(args.minProfit);
  const profitToken = path === "MORPHO_PRELIQ" ? reqAddr(args.loanToken, "loanToken") : reqAddr(args.profitToken, "profitToken");
  const data = enc({ ...args, minProfit: floor });
  return {
    path,
    selector: data.slice(0, 10),
    data,
    floor,
    profitToken,
    profitToWei: typeof args.profitToWei === "function" ? args.profitToWei : null,
    encode: (minProfit) => enc({ ...args, minProfit: reqMinProfit(minProfit) }),
    decodeRevert: decodeV3Revert,
  };
}

// ---------------------------------------------------------------------------------------------------------------
// Venue step builders (each returns a Step; live amounts are patched at the documented byte offset)
// ---------------------------------------------------------------------------------------------------------------
export const VENUE_SIGNATURES = Object.freeze({
  erc4626Deposit: "deposit(uint256,address)",
  erc4626Redeem: "redeem(uint256,address,address)",
  uniV3ExactInputSingle02: "exactInputSingle((address,address,uint24,address,uint256,uint256,uint160))",
  uniV3ExactInputSingle01: "exactInputSingle((address,address,uint24,address,uint256,uint256,uint256,uint160))",
  curveExchange: "exchange(int128,int128,uint256,uint256)",
  psmSellGem: "sellGem(address,uint256)",
  psmBuyGem: "buyGem(address,uint256)",
  fluidSwapIn: "swapIn(bool,uint256,uint256,address)",
  v4Swap: "swap((address,address,uint24,int24,address),(bool,int256,uint160),bytes)",
  v4Take: "take(address,address,uint256)",
  v4Sync: "sync(address)",
  v4Settle: "settle()",
});
export const V4_MIN_SQRT_PRICE_LIMIT = 4_295_128_740n; // MIN_SQRT_PRICE + 1
export const V4_MAX_SQRT_PRICE_LIMIT = 1_461_446_703_485_210_103_287_273_052_203_988_822_378_723_970_341n; // MAX_SQRT_PRICE - 1

const step = (s) => validateStep(s);

export const STEP_BUILDERS = Object.freeze({
  /** A fully explicit step (already-encoded callData). */
  raw: (t) => step({ target: t.target, tokenIn: t.tokenIn, tokenOut: t.tokenOut, mode: t.mode ?? MODE_CALL, amountIn: t.amountIn ?? 0n, patchOffset: t.patchOffset ?? 0n, callData: t.callData }),
  /** ERC-4626 deposit(assets, receiver): approve asset -> vault, live assets at byte 4, shares measured. */
  erc4626Deposit: (t) => step({
    target: t.vault, tokenIn: t.asset, tokenOut: t.vault, mode: MODE_CALL, amountIn: t.amountIn ?? 0n, patchOffset: 4n,
    callData: encodeFunctionCall(VENUE_SIGNATURES.erc4626Deposit, [1n, reqAddr(t.receiver, "receiver")]),
  }),
  /** ERC-4626 redeem(shares, receiver, owner): live shares at byte 4, assets measured. */
  erc4626Redeem: (t) => step({
    target: t.vault, tokenIn: t.vault, tokenOut: t.asset, mode: MODE_CALL, amountIn: t.amountIn ?? 0n, patchOffset: 4n,
    callData: encodeFunctionCall(VENUE_SIGNATURES.erc4626Redeem, [1n, reqAddr(t.receiver, "receiver"), reqAddr(t.owner, "owner")]),
  }),
  /** Uniswap V3 SwapRouter02 exactInputSingle: approve tokenIn -> router, live amountIn at byte 132. */
  uniV3ExactInputSingle: (t) => {
    const v1 = String(t.routerVersion ?? "02") === "01";
    const params = v1
      ? [reqAddr(t.tokenIn, "tokenIn"), reqAddr(t.tokenOut, "tokenOut"), reqUint(t.fee, "fee", { max: 1_000_000n }), reqAddr(t.recipient, "recipient"), MAX_UINT256, 1n, reqUint(t.amountOutMinimum ?? 0n, "amountOutMinimum"), reqUint(t.sqrtPriceLimitX96 ?? 0n, "sqrtPriceLimitX96")]
      : [reqAddr(t.tokenIn, "tokenIn"), reqAddr(t.tokenOut, "tokenOut"), reqUint(t.fee, "fee", { max: 1_000_000n }), reqAddr(t.recipient, "recipient"), 1n, reqUint(t.amountOutMinimum ?? 0n, "amountOutMinimum"), reqUint(t.sqrtPriceLimitX96 ?? 0n, "sqrtPriceLimitX96")];
    return step({
      target: t.router, tokenIn: t.tokenIn, tokenOut: t.tokenOut, mode: MODE_CALL, amountIn: t.amountIn ?? 0n, patchOffset: v1 ? 164n : 132n,
      callData: encodeFunctionCall(v1 ? VENUE_SIGNATURES.uniV3ExactInputSingle01 : VENUE_SIGNATURES.uniV3ExactInputSingle02, [params]),
    });
  },
  /** Curve StableSwap(-NG) exchange(i, j, dx, min_dy): approve tokenIn -> pool, live dx at byte 68. */
  curveExchange: (t) => step({
    target: t.pool, tokenIn: t.tokenIn, tokenOut: t.tokenOut, mode: MODE_CALL, amountIn: t.amountIn ?? 0n, patchOffset: 68n,
    callData: encodeFunctionCall(VENUE_SIGNATURES.curveExchange, [toBigInt(t.i, "i"), toBigInt(t.j, "j"), 1n, reqUint(t.minDy ?? 0n, "minDy")]),
  }),
  /** Sky LitePSM sellGem(usr, gemAmt): approve gem -> PSM, live gemAmt at byte 36, DAI/USDS measured. */
  psmSellGem: (t) => step({
    target: t.psm, tokenIn: t.gem, tokenOut: t.outToken, mode: MODE_CALL, amountIn: t.amountIn ?? 0n, patchOffset: 36n,
    callData: encodeFunctionCall(VENUE_SIGNATURES.psmSellGem, [reqAddr(t.usr, "usr"), 1n]),
  }),
  /** Sky LitePSM buyGem(usr, gemAmt): fixed gemAmt (gem units) and a fixed DAI/USDS approval amount (amountIn). */
  psmBuyGem: (t) => step({
    target: t.psm, tokenIn: t.inToken, tokenOut: t.gem, mode: MODE_CALL, amountIn: reqUint(t.amountIn, "amountIn", { min: 1n }), patchOffset: 0n,
    callData: encodeFunctionCall(VENUE_SIGNATURES.psmBuyGem, [reqAddr(t.usr, "usr"), reqUint(t.gemAmt, "gemAmt", { min: 1n })]),
  }),
  /** Fluid DEX swapIn(swap0to1, amountIn, amountOutMin, to): approve tokenIn -> DEX, live amountIn at byte 36. */
  fluidSwapIn: (t) => step({
    target: t.dex, tokenIn: t.tokenIn, tokenOut: t.tokenOut, mode: MODE_CALL, amountIn: t.amountIn ?? 0n, patchOffset: 36n,
    callData: encodeFunctionCall(VENUE_SIGNATURES.fluidSwapIn, [Boolean(t.swap0to1), 1n, reqUint(t.amountOutMin ?? 0n, "amountOutMin"), reqAddr(t.to, "to")]),
  }),
  /** Uniswap V4 PoolManager.swap inside unlock: flash accounting (no token moves), fixed signed amountSpecified. */
  v4Swap: (t) => {
    const zeroForOne = Boolean(t.zeroForOne);
    const limit = t.sqrtPriceLimitX96 !== undefined ? reqUint(t.sqrtPriceLimitX96, "sqrtPriceLimitX96") : zeroForOne ? V4_MIN_SQRT_PRICE_LIMIT : V4_MAX_SQRT_PRICE_LIMIT;
    const amountSpecified = toBigInt(t.amountSpecified, "amountSpecified");
    if (amountSpecified === 0n) throw new LiveSignerError("V3_INVALID", "v4Swap amountSpecified must be non-zero (negative = exact input)");
    const key = [reqAddr(t.currency0, "currency0", { allowZero: true }), reqAddr(t.currency1, "currency1"), reqUint(t.fee, "fee", { max: (1n << 24n) - 1n }), toBigInt(t.tickSpacing, "tickSpacing"), reqAddr(t.hooks ?? ZERO_ADDRESS, "hooks", { allowZero: true })];
    return step({
      target: t.poolManager, tokenIn: ZERO_ADDRESS, tokenOut: ZERO_ADDRESS, mode: MODE_CALL, amountIn: 0n, patchOffset: 0n,
      callData: encodeFunctionCall(VENUE_SIGNATURES.v4Swap, [key, [zeroForOne, amountSpecified, limit], t.hookData ?? "0x"]),
    });
  },
  /** PoolManager.take(currency, to, amount): the executor's balance delta of `currency` becomes the live amount. */
  v4Take: (t) => step({
    target: t.poolManager, tokenIn: ZERO_ADDRESS, tokenOut: lc(t.currency) === ZERO_ADDRESS ? NATIVE : t.currency, mode: MODE_CALL, amountIn: 0n, patchOffset: 0n,
    callData: encodeFunctionCall(VENUE_SIGNATURES.v4Take, [reqAddr(t.currency, "currency", { allowZero: true }), reqAddr(t.to, "to"), reqUint(t.amount, "amount", { min: 1n })]),
  }),
  /** PoolManager.sync(currency) before paying an ERC-20 debt. */
  v4Sync: (t) => step({
    target: t.poolManager, tokenIn: ZERO_ADDRESS, tokenOut: ZERO_ADDRESS, mode: MODE_CALL, amountIn: 0n, patchOffset: 0n,
    callData: encodeFunctionCall(VENUE_SIGNATURES.v4Sync, [reqAddr(t.currency, "currency", { allowZero: true })]),
  }),
  /** MODE_PAY: transfer `amountIn` (or the live amount) of tokenIn to the PoolManager, then settle(); NATIVE pays as msg.value. */
  v4Settle: (t) => step({
    target: t.poolManager, tokenIn: lc(t.currency) === ZERO_ADDRESS ? NATIVE : t.currency, tokenOut: ZERO_ADDRESS, mode: MODE_PAY,
    amountIn: t.amountIn ?? 0n, patchOffset: 0n, callData: encodeFunctionCall(VENUE_SIGNATURES.v4Settle, []),
  }),
});

/** Build the Step[] of a JSON route template: [{ kind: "curveExchange", ...fields }, ...]; addresses are re-validated. */
export function buildStepsFromTemplate(templates, ctx = {}) {
  if (!Array.isArray(templates) || templates.length === 0) throw new LiveSignerError("V3_INVALID", "route template needs steps");
  return templates.map((tpl, i) => {
    const kind = typeof tpl?.kind === "string" ? tpl.kind : "";
    const b = ownDispatch(STEP_BUILDERS, kind);
    if (typeof b !== "function") throw new LiveSignerError("V3_INVALID", `UNKNOWN_STEP_KIND: step ${i}: unknown step kind ${kind.slice(0, 32)}`);
    const fill = (v) => (v === "$EXECUTOR" ? ctx.executor : v);
    const t = Object.fromEntries(Object.entries(tpl).map(([k, v]) => [k, fill(v)]));
    try {
      return b(t);
    } catch (err) {
      throw new LiveSignerError(err?.code || "V3_INVALID", `step ${i} (${kind}): ${String(err?.message ?? err).slice(0, 160)}`);
    }
  });
}

// ---------------------------------------------------------------------------------------------------------------
// Direct EOA protocol calls (no executor contract)
// ---------------------------------------------------------------------------------------------------------------
export const EOA_SIGNATURES = Object.freeze({
  dogBark: "bark(bytes32,address,address)",
  clipperRedo: "redo(uint256,address)",
  clipperTake: "take(uint256,uint256,uint256,address,bytes)",
  pegKeeperUpdate: "update(address)",
  evcBatch: "batch((address,address,uint256,bytes)[])",
  evcEnableController: "enableController(address,address)",
  evcEnableCollateral: "enableCollateral(address,address)",
  evkLiquidate: "liquidate(address,address,uint256,uint256)",
  evkDisableController: "disableController()",
  evkRepayWithShares: "repayWithShares(uint256,address)",
  swapVerifierVerifyDebtMax: "verifyDebtMax(address,address,uint256,uint256)",
});
export const EOA_SELECTORS = Object.freeze(Object.fromEntries(Object.entries(EOA_SIGNATURES).map(([k, s]) => [k, functionSelector(s)])));

/** bytes32 ilk of a Maker/Sky collateral type: a 0x 32-byte hex passes through; "ETH-A" is right-padded ASCII. */
export function ilkToBytes32(ilk) {
  const s = String(ilk ?? "");
  if (BYTES32_RE.test(s)) return lc(s);
  const b = utf8Bytes(s);
  if (b.length === 0 || b.length > 32) throw new LiveSignerError("EOA_INVALID", "ilk must be 1..32 ASCII bytes or a bytes32");
  const out = new Uint8Array(32);
  out.set(b);
  return bytesToHex(out);
}

export function encodeDogBark({ ilk, urn, kpr }) {
  return encodeFunctionCall(EOA_SIGNATURES.dogBark, [ilkToBytes32(ilk), reqAddr(urn, "urn"), reqAddr(kpr, "kpr")]);
}

export function encodeClipperRedo({ id, kpr }) {
  return encodeFunctionCall(EOA_SIGNATURES.clipperRedo, [reqUint(id, "id", { min: 1n }), reqAddr(kpr, "kpr")]);
}

/** Clipper.take(id, amt, max, who, data): `who` + `data` select an exchange callee (zero-capital take via flash swap). */
export function encodeClipperTake({ id, amt, max, who, data = "0x" }) {
  if (typeof data !== "string" || !HEX_RE.test(data)) throw new LiveSignerError("EOA_INVALID", "take data must be 0x hex");
  return encodeFunctionCall(EOA_SIGNATURES.clipperTake, [reqUint(id, "id", { min: 1n }), reqUint(amt, "amt", { min: 1n }), reqUint(max, "max", { min: 1n }), reqAddr(who, "who"), data]);
}

export function encodePegKeeperUpdate({ beneficiary }) {
  return encodeFunctionCall(EOA_SIGNATURES.pegKeeperUpdate, [reqAddr(beneficiary, "beneficiary")]);
}

/**
 * EVC.batch(BatchItem[]) with BatchItem = (address targetContract, address onBehalfOfAccount, uint256 value, bytes data).
 * Refuses approval / operator grants (setAccountOperator, approve, permit...) inside any item.
 * When `evcAddress` is supplied, also enforces EthereumVaultConnector.sol's rule that onBehalfOfAccount == address(0)
 * is ONLY permitted for EVC self-calls (targetContract == evcAddress); external targets with ZERO_ADDRESS always revert
 * EVC_NotAuthorized().
 */
export function encodeEvcBatch(items, { evcAddress = null } = {}) {
  if (!Array.isArray(items) || items.length === 0 || items.length > 32) throw new LiveSignerError("EOA_INVALID", "EVC batch needs 1..32 items");
  const evc = evcAddress !== null && evcAddress !== undefined ? reqAddr(evcAddress, "evcAddress") : null;
  const rows = items.map((it, i) => {
    const data = it?.data ?? "0x";
    if (typeof data !== "string" || !HEX_RE.test(data)) throw new LiveSignerError("EOA_INVALID", `batch item ${i} data must be 0x hex`);
    if (isForbiddenSelector(data)) throw new LiveSignerError("EOA_FORBIDDEN_SELECTOR", `batch item ${i} grants an approval/operator (${selectorOf(data)})`);
    const target = reqAddr(it.targetContract, `batch item ${i} targetContract`);
    const onBehalf = reqAddr(it.onBehalfOfAccount ?? ZERO_ADDRESS, `batch item ${i} onBehalfOfAccount`, { allowZero: true });
    if (evc && target !== evc && onBehalf === ZERO_ADDRESS) {
      throw new LiveSignerError("EOA_INVALID", `batch item ${i}: onBehalfOfAccount must not be ZERO_ADDRESS for external target (EVC_NotAuthorized)`);
    }
    return [target, onBehalf, reqUint(it.value ?? 0n, `batch item ${i} value`), lc(data)];
  });
  return encodeFunctionCall(EOA_SIGNATURES.evcBatch, [rows]);
}

export const encodeEvcEnableController = ({ account, vault }) => encodeFunctionCall(EOA_SIGNATURES.evcEnableController, [reqAddr(account, "account"), reqAddr(vault, "vault")]);
export const encodeEvcEnableCollateral = ({ account, vault }) => encodeFunctionCall(EOA_SIGNATURES.evcEnableCollateral, [reqAddr(account, "account"), reqAddr(vault, "vault")]);
/** EVK liquidate(violator, collateral, repayAssets, minYieldBalance): type(uint256).max repays the vault's maximum. */
export const encodeEvkLiquidate = ({ violator, collateral, repayAssets, minYieldBalance }) => encodeFunctionCall(EOA_SIGNATURES.evkLiquidate, [
  reqAddr(violator, "violator"), reqAddr(collateral, "collateral"), reqUint(repayAssets, "repayAssets", { min: 1n }), reqUint(minYieldBalance, "minYieldBalance"),
]);
export const encodeEvkDisableController = () => encodeFunctionCall(EOA_SIGNATURES.evkDisableController, []);
export const encodeEvkRepayWithShares = ({ amount, receiver }) => encodeFunctionCall(EOA_SIGNATURES.evkRepayWithShares, [reqUint(amount, "amount", { min: 1n }), reqAddr(receiver, "receiver")]);
/** Euler SwapVerifier.verifyDebtMax(vault, account, amountMax, deadline): reverts if `account` still owes > amountMax. */
export const encodeVerifyDebtMax = ({ vault, account, amountMax = 0n, deadline }) => encodeFunctionCall(EOA_SIGNATURES.swapVerifierVerifyDebtMax, [
  reqAddr(vault, "vault"), reqAddr(account, "account"), reqUint(amountMax, "amountMax"), reqUint(deadline, "deadline", { min: 1n }),
]);

// ---------------------------------------------------------------------------------------------------------------
// Owner-verified route templates (JSON) -> V3 bindings
// ---------------------------------------------------------------------------------------------------------------
const ROUTE_KEY_RE = /^[A-Za-z0-9:_.\-]{1,160}$/;

/**
 * Parse a route table: a JSON object { "<routeKey>": route } (or a JSON array of { key, ...route }), at most 256
 * routes. Returns a Map; throws (naming the variable, never echoing values) on malformed JSON or keys.
 */
export function parseRouteTable(raw, what = "routes") {
  const s = String(raw ?? "").trim();
  const out = new Map();
  if (!s) return out;
  let parsed;
  try {
    parsed = JSON.parse(s);
  } catch {
    throw new LiveSignerError("ROUTES_INVALID", `${what} is not valid JSON`);
  }
  const entries = Array.isArray(parsed)
    ? parsed.map((r) => [String(r?.key ?? ""), r])
    : parsed && typeof parsed === "object" ? Object.entries(parsed) : null;
  if (!entries) throw new LiveSignerError("ROUTES_INVALID", `${what} must be a JSON object or array`);
  if (entries.length > 256) throw new LiveSignerError("ROUTES_INVALID", `${what} has more than 256 routes`);
  for (const [key, route] of entries) {
    if (!ROUTE_KEY_RE.test(key)) throw new LiveSignerError("ROUTES_INVALID", `${what} has an invalid route key`);
    if (!route || typeof route !== "object" || Array.isArray(route)) throw new LiveSignerError("ROUTES_INVALID", `${what}.${key.slice(0, 40)} is not an object`);
    out.set(lc(key), route);
  }
  return out;
}

const FLASH_KIND_IDS = new Set(Object.values(FLASH_KIND));
const flashKindOf = (k) => {
  // strict: only a safe-integer id or a string (never an array / boolean / object coerced through String())
  if (typeof k === "number") {
    if (Number.isSafeInteger(k) && FLASH_KIND_IDS.has(k)) return k;
    throw new LiveSignerError("V3_INVALID", "flash.kind must be MORPHO, BALANCER, AAVE or EULER");
  }
  if (typeof k !== "string") throw new LiveSignerError("V3_INVALID", "flash.kind must be MORPHO, BALANCER, AAVE or EULER");
  if (/^\d$/.test(k)) {
    if (FLASH_KIND_IDS.has(Number(k))) return Number(k);
    throw new LiveSignerError("V3_INVALID", "flash.kind must be MORPHO, BALANCER, AAVE or EULER");
  }
  const v = ownDispatch(FLASH_KIND, k.toUpperCase());
  if (typeof v !== "number") throw new LiveSignerError("V3_INVALID", "flash.kind must be MORPHO, BALANCER, AAVE or EULER");
  return v;
};

/** Canonical wrapped-native ERC-20 addresses (18 decimals, 1:1 with the chain's native gas wei). */
export const WRAPPED_NATIVE_BY_CHAIN = Object.freeze({
  1: "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",
  10: "0x4200000000000000000000000000000000000006",
  130: "0x4200000000000000000000000000000000000006",
  196: "0xe538905cf8410324e03a5a23c1c177a474d59b2b",
  480: "0x4200000000000000000000000000000000000006",
  999: "0x5555555555555555555555555555555555555555",
  8453: "0x4200000000000000000000000000000000000006",
  42161: "0x82af49447d8a07e3bd95bd0d56f35241523fbab1",
  43114: "0xb31f66aa3c1e785363f0875a1b74e27b85fd66c7",
  59144: "0xe5d7c2a44ffddf6b295a15c148167daaaf5cf34f",
  81457: "0x4200000000000000000000000000000000000006",
  534352: "0x5300000000000000000000000000000000000004",
});

export function isWrappedNativeToken(chainId, token) {
  const t = lc(token);
  if (t === NATIVE) return true;
  // strict chain id: a safe integer or a canonical decimal string (never true, [1], "0x1" or " 1")
  const cid = typeof chainId === "number" ? chainId : typeof chainId === "string" && /^[1-9]\d{0,15}$/.test(chainId) ? Number(chainId) : NaN;
  if (!Number.isSafeInteger(cid) || cid <= 0) return false;
  const w = ownDispatch(WRAPPED_NATIVE_BY_CHAIN, cid);
  return Boolean(w && t === w);
}

function parsePositiveUsdMicro(raw, what) {
  if (typeof raw === "bigint") {
    if (raw <= 0n) throw new LiveSignerError("V3_INVALID", `${what} must be positive`);
    return raw;
  }
  const s = String(raw ?? "").trim();
  const m = /^(\d{1,30})(?:\.(\d{1,36}))?$/.exec(s);
  if (!m) throw new LiveSignerError("V3_INVALID", `${what} must be a positive decimal USD price`);
  if ((m[2] ?? "").length > 6 && /[1-9]/.test(m[2].slice(6))) {
    throw new LiveSignerError("V3_INVALID", `${what} has more than 6 decimal places`);
  }
  const frac = (m[2] ?? "").slice(0, 6).padEnd(6, "0");
  const v = BigInt(m[1]) * 1_000_000n + BigInt(frac);
  if (v <= 0n) throw new LiveSignerError("V3_INVALID", `${what} must be positive`);
  return v;
}

/**
 * Raw `profitToken` units -> native gas wei (floor-rounded; never overstates profit).
 *   - Native (`NATIVE`) / canonical wrapped native / `profitTokenIsNative: true`: exact 1:1 wei (no USD price needed).
 *   - Non-native `profitToken`: converts via `profitTokenDecimals` + `profitTokenPriceUsd` (or `profitTokenPriceUsdMicro`)
 *     + `nativeUsdMicro`; returns `null` (fail closed: PROFIT_WEI_UNKNOWN) whenever any of those three is missing.
 */
export function createProfitToWei({
  chainId,
  profitToken,
  profitTokenIsNative = false,
  profitTokenDecimals = null,
  profitTokenPriceUsd = null,
  profitTokenPriceUsdMicro = null,
  nativeUsdMicro = null,
} = {}) {
  const native = profitTokenIsNative === true || isWrappedNativeToken(chainId, profitToken);
  if (native) {
    return (rawProfit) => (typeof rawProfit === "bigint" && rawProfit >= 0n ? rawProfit : null);
  }
  let decimals = null;
  if (profitTokenDecimals !== undefined && profitTokenDecimals !== null && profitTokenDecimals !== "") {
    const d = Number(profitTokenDecimals);
    if (!Number.isSafeInteger(d) || d < 0 || d > 36) throw new LiveSignerError("V3_INVALID", "profitTokenDecimals must be an integer in [0, 36]");
    decimals = d;
  }
  let tokenUsdMicro = null;
  if (profitTokenPriceUsdMicro !== undefined && profitTokenPriceUsdMicro !== null && profitTokenPriceUsdMicro !== "") {
    tokenUsdMicro = reqUint(profitTokenPriceUsdMicro, "profitTokenPriceUsdMicro", { min: 1n });
  } else if (profitTokenPriceUsd !== undefined && profitTokenPriceUsd !== null && profitTokenPriceUsd !== "") {
    tokenUsdMicro = parsePositiveUsdMicro(profitTokenPriceUsd, "profitTokenPriceUsd");
  }
  const scale = decimals !== null ? 10n ** BigInt(decimals) : null;
  return (rawProfit) => {
    if (typeof rawProfit !== "bigint" || rawProfit < 0n) return null;
    if (scale === null || tokenUsdMicro === null || typeof nativeUsdMicro !== "bigint" || nativeUsdMicro <= 0n) return null;
    return (rawProfit * tokenUsdMicro * 10n ** 18n) / (scale * nativeUsdMicro);
  };
}

/**
 * Bind one route template to a live V3 call. `route`:
 *   { chainId, path: BATCH_STEPS | FLASH_STEPS | UNIV4_UNLOCK | MORPHO_PRELIQ, profitToken, minProfit (raw units, > 0),
 *     steps | unwind: [step templates], poolManager?, flash?: { kind, provider, loanToken, amount },
 *     loanToken? (MORPHO_PRELIQ), profitTokenIsNative?, profitTokenDecimals?, profitTokenPriceUsd?,
 *     profitTokenPriceUsdMicro?, expectedProfitWei? (native wei upper bound / ranking hint) }
 * `overrides` supplies scanner facts (MORPHO_PRELIQ: preLiquidation, borrower, seizedAssets; FLASH_STEPS: amount when
 * the template says "FROM_PLAN"). `nativeUsdMicro` is the chain's native gas coin USD price (1e6 micro-USD), required
 * for non-native `profitToken` conversion; if missing, `binding.profitToWei(...)` returns `null` so the session fails
 * closed with `PROFIT_WEI_UNKNOWN`. Returns { chainId, binding, expectedProfitWei }.
 */
export function bindV3Route(route, { executor, overrides = {}, nativeUsdMicro = null } = {}) {
  if (!route || typeof route !== "object") throw new LiveSignerError("V3_INVALID", "route must be an object");
  const chainId = Number(route.chainId);
  if (!Number.isSafeInteger(chainId) || chainId <= 0) throw new LiveSignerError("V3_INVALID", "route.chainId must be a positive integer");
  const ex = reqAddr(executor, "executor");
  const path = String(route.path ?? "");
  const steps = buildStepsFromTemplate(path === "MORPHO_PRELIQ" ? route.unwind ?? route.steps : route.steps, { executor: ex });
  let args;
  if (path === "BATCH_STEPS") args = { steps, profitToken: route.profitToken, minProfit: route.minProfit };
  else if (path === "UNIV4_UNLOCK") args = { poolManager: route.poolManager, steps, profitToken: route.profitToken, minProfit: route.minProfit };
  else if (path === "FLASH_STEPS") {
    const f = route.flash ?? {};
    const amount = f.amount === "FROM_PLAN" ? overrides.amount : f.amount;
    if (amount === undefined || amount === null) throw new LiveSignerError("V3_INVALID", "flash.amount is FROM_PLAN but the plan carries no amount");
    args = { flashKind: flashKindOf(f.kind), provider: f.provider, loanToken: f.loanToken, amount, steps, profitToken: route.profitToken, minProfit: route.minProfit };
  } else if (path === "MORPHO_PRELIQ") {
    args = {
      preLiquidation: overrides.preLiquidation ?? route.preLiquidation, borrower: overrides.borrower, seizedAssets: overrides.seizedAssets ?? 0n,
      repaidShares: overrides.repaidShares ?? 0n, unwindSteps: steps, loanToken: route.loanToken, minProfit: route.minProfit,
    };
  } else throw new LiveSignerError("V3_INVALID", `route.path ${path.slice(0, 24)} is not a V3 path`);
  const profitToken = path === "MORPHO_PRELIQ" ? reqAddr(args.loanToken, "loanToken") : reqAddr(args.profitToken, "profitToken");
  const profitToWei = createProfitToWei({
    chainId,
    profitToken,
    profitTokenIsNative: route.profitTokenIsNative === true,
    profitTokenDecimals: route.profitTokenDecimals,
    profitTokenPriceUsd: route.profitTokenPriceUsd,
    profitTokenPriceUsdMicro: route.profitTokenPriceUsdMicro,
    nativeUsdMicro,
  });
  const binding = bindV3Call(path, { ...args, profitToWei });
  let expectedProfitWei = null;
  if (route.expectedProfitWei !== undefined && route.expectedProfitWei !== null && route.expectedProfitWei !== "") {
    expectedProfitWei = reqUint(route.expectedProfitWei, "expectedProfitWei");
  }
  return { chainId, binding, expectedProfitWei };
}

/** USD micro-units -> native wei at `nativeUsdMicro` USD micro per 1 native unit (null when either is missing). */
export function usdMicroToWei(usdMicro, nativeUsdMicro) {
  if (typeof usdMicro !== "bigint" || typeof nativeUsdMicro !== "bigint" || usdMicro <= 0n || nativeUsdMicro <= 0n) return null;
  return (usdMicro * 10n ** 18n) / nativeUsdMicro;
}
