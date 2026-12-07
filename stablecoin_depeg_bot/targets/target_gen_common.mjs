/**
 * APEX W69 — shared, READ-ONLY helpers for the EVM bot target generators
 * (stablecoin_depeg_bot/targets/generate_depeg_targets.mjs, keepers_evm/targets/generate_pegkeeper_targets.mjs).
 *
 * Every chain read goes through the depeg bot's own JSON-RPC client (rpc_safety.makeRpc), whose method allowlist
 * (READ_ONLY_METHODS) refuses anything that is not a read BEFORE any network I/O: these generators can only call
 * eth_chainId / eth_blockNumber / eth_getBlockByNumber / eth_getCode / eth_call. No key is read, nothing is signed or
 * sent. All reads of one chain are pinned to ONE block (head minus a few confirmations) so a generated file states
 * exactly which block every address was verified at.
 *
 * Off-chain inputs (token lists, the Curve pool API, the Sky chainlog API) are untrusted discovery hints: a value from
 * them is only written after an on-chain read at the pinned block agrees with it.
 */

import fs from "node:fs";
import path from "node:path";

import { abiDecode, defineFn, makeRpc, quantityToBig, toQuantity } from "../rpc_safety.mjs";

export const GENERATOR_SCHEMA = "apex.evm_bot_targets.v1";
/** Generic client name for every request (no user or host detail). */
export const USER_AGENT = "apex-target-generator/1.0";
export const ZERO_ADDRESS = "0x0000000000000000000000000000000000000000";
const ADDRESS_RE = /^0x[0-9a-fA-F]{40}$/;

export const lc = (s) => String(s ?? "").toLowerCase();
export const isAddress = (v) => typeof v === "string" && ADDRESS_RE.test(v) && lc(v) !== ZERO_ADDRESS;

/** Public, key-free default RPC endpoints (override with --rpc-<chainId>). */
export const DEFAULT_RPC_URLS = Object.freeze({
  1: "https://ethereum-rpc.publicnode.com",
  8453: "https://mainnet.base.org",
  42161: "https://arbitrum-one-rpc.publicnode.com",
});

export const CHAIN_NAMES = Object.freeze({ 1: "ethereum", 8453: "base", 42161: "arbitrum" });

export const FN = Object.freeze({
  symbol: defineFn("symbol()", [], ["string"]),
  symbolBytes32: defineFn("symbol()", [], ["bytes32"]),
  decimals: defineFn("decimals()", [], ["uint8"]),
  balanceOf: defineFn("balanceOf(address)", ["address"], ["uint256"]),
  totalSupply: defineFn("totalSupply()", [], ["uint256"]),
});

/** fetch with a generic User-Agent and a bounded timeout; never sends cookies or credentials. */
export function genericFetch(fetchImpl = globalThis.fetch) {
  return (url, init = {}) => fetchImpl(url, { ...init, headers: { ...(init.headers ?? {}), "user-agent": USER_AGENT }, credentials: "omit" });
}

/** GET a JSON document (an untrusted discovery hint). */
export async function fetchJson(url, { fetchImpl = globalThis.fetch, timeoutMs = 60_000 } = {}) {
  const res = await genericFetch(fetchImpl)(url, { method: "GET", signal: AbortSignal.timeout(timeoutMs) });
  if (!res?.ok) throw new Error(`GET ${new URL(url).host} failed: HTTP ${res?.status ?? "?"}`);
  return JSON.parse(await res.text());
}

/**
 * A read-only reader for one chain, pinned to one block. `confirmations` blocks below the head so the block is not
 * reorged away while the generator runs.
 */
export async function openChainReader(chainId, url, { fetchImpl = globalThis.fetch, confirmations = 5, timeoutMs = 20_000 } = {}) {
  const rpc = makeRpc(url, { fetchImpl: genericFetch(fetchImpl), timeoutMs, retries: 2, retryDelayMs: 400 });
  const got = quantityToBig(await rpc.call("eth_chainId", []), "eth_chainId");
  if (got !== BigInt(chainId)) throw new Error(`RPC for chain ${chainId} answered chain ${got}`);
  const head = quantityToBig(await rpc.call("eth_blockNumber", []), "eth_blockNumber");
  const blockNumber = head - BigInt(confirmations);
  const blockTag = toQuantity(blockNumber);
  const block = await rpc.call("eth_getBlockByNumber", [blockTag, false]);
  if (!block || typeof block.hash !== "string") throw new Error(`chain ${chainId}: block ${blockNumber} unreadable`);
  const timestampS = Number(quantityToBig(block.timestamp, "timestamp"));
  const reader = {
    chainId,
    blockNumber: Number(blockNumber),
    blockHash: block.hash,
    timestampS,
    /** UTC date of the pinned block (the verification date recorded for every address read at it). */
    verifiedOn: new Date(timestampS * 1000).toISOString().slice(0, 10),
    async code(address) {
      const c = await rpc.call("eth_getCode", [address, blockTag]);
      return typeof c === "string" && c.length > 2;
    },
    /** The deployed bytecode at the pinned block ("0x" when none). */
    async codeHex(address) {
      const c = await rpc.call("eth_getCode", [address, blockTag]);
      return typeof c === "string" ? c : "0x";
    },
    /** eth_call at the pinned block; returns { ok, value } (a revert / empty return is ok:false, never a default). */
    async tryCall(to, fn, args = []) {
      try {
        const ret = await rpc.call("eth_call", [{ to, data: fn.data(args) }, blockTag]);
        if (typeof ret !== "string" || ret === "0x") return { ok: false, value: null };
        return { ok: true, value: fn.decode(ret) };
      } catch {
        return { ok: false, value: null };
      }
    },
    async call(to, fn, args = []) {
      const r = await reader.tryCall(to, fn, args);
      if (!r.ok) throw new Error(`chain ${chainId}: ${fn.sig} on ${to} failed at block ${blockNumber}`);
      return r.value;
    },
    /** symbol() as a string, or a bytes32 symbol (old tokens); null when neither decodes. */
    async symbol(token) {
      const s = await reader.tryCall(token, FN.symbol);
      if (s.ok) return s.value[0];
      const b = await reader.tryCall(token, FN.symbolBytes32);
      if (!b.ok) return null;
      return Buffer.from(b.value[0].slice(2), "hex").toString("utf8").replace(/\0+$/, "");
    },
  };
  return reader;
}

/** Map with a bounded number of concurrent async calls (public RPCs rate-limit bursts). */
export async function mapLimit(items, limit, fn) {
  const out = new Array(items.length);
  let next = 0;
  const worker = async () => {
    while (next < items.length) {
      const i = next++;
      out[i] = await fn(items[i], i);
    }
  };
  await Promise.all(Array.from({ length: Math.min(limit, items.length) }, worker));
  return out;
}

/** Normalise a raw token amount to whole-token units as a BigInt (floor). */
export const wholeUnits = (raw, decimals) => BigInt(raw) / 10n ** BigInt(decimals);

/** Pretty, stable JSON (2-space) with a trailing newline. BigInt values are refused: write decimal strings. */
export function stableJson(value) {
  return `${JSON.stringify(value, (_k, v) => {
    if (typeof v === "bigint") throw new TypeError("write BigInt values as decimal strings");
    return v;
  }, 2)}\n`;
}

/** True for a path the generators must never write: env / key / secret files, anything under state/mainnet. */
export function isForbiddenOutputPath(p) {
  const abs = path.resolve(String(p ?? "")).replace(/\\/g, "/").toLowerCase();
  const base = path.basename(abs);
  if (base.startsWith(".env") || base.endsWith(".key") || base.endsWith(".pem")) return true;
  if (/(private[_-]?key|secret|mnemonic|keystore)/.test(base)) return true;
  return /(^|\/)state\/mainnet(\/|$)/.test(abs);
}

export function writeOutputs(dir, files) {
  for (const f of files) {
    const p = path.join(dir, f.name);
    if (isForbiddenOutputPath(p) || !f.name.endsWith(".json")) throw new Error(`refusing to write ${f.name}`);
  }
  fs.mkdirSync(dir, { recursive: true });
  for (const f of files) fs.writeFileSync(path.join(dir, f.name), f.text, "utf8");
  return files.map((f) => path.join(dir, f.name));
}

/** --flag value / --flag=value parser for the generator CLIs (no positional arguments). */
export function parseFlags(argv, known) {
  const out = {};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--help" || a === "-h") {
      out.help = true;
      continue;
    }
    const m = /^--([a-z0-9-]+)(?:=(.*))?$/.exec(a);
    if (!m || !known.has(m[1])) throw new Error(`unknown argument ${String(a).slice(0, 40)}`);
    out[m[1]] = m[2] !== undefined ? m[2] : argv[++i];
    if (out[m[1]] === undefined) throw new Error(`--${m[1]} needs a value`);
  }
  return out;
}

export { abiDecode, defineFn };
