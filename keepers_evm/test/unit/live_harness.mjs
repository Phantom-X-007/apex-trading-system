/**
 * Wave 58 PR-B8 test harness (not a test file): an in-memory EVM JSON-RPC endpoint, a private builder relay that
 * verifies every X-Flashbots-Signature header, and a sequencer endpoint — all behind one injectable fetch. Nothing
 * here touches the network.
 */
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import {
  createSigner,
  functionSelector,
  parseSignedEip1559,
  toQuantity,
  verifyFlashbotsSignatureHeader,
} from "../../evm_live_signer.mjs";
import { LISTED_PEGKEEPERS, answerPegKeeperMembership } from "./pegkeeper_membership_fixture.mjs";

export const RPC_URL = "https://rpc.live.invalid/v2/SECRET_TOKEN_SHOULD_NEVER_LEAK";
/** A second read provider (another host) answering from the SAME mock chain state (the armed two-host preflight). */
export const RPC_URL_B = "https://rpc2.live.invalid/v2/SECOND_SECRET_TOKEN";
export const RELAY_URL = "https://relay.live.invalid";
export const RELAY2_URL = "https://relay2.live.invalid";
export const SEQUENCER_URL = "https://seq.live.invalid";
export const GWEI = 1_000_000_000n;

/** Deterministic test keys derived at runtime (no key literal in the source tree). */
export function testKey(label = "operator") {
  return `0x${crypto.createHash("sha256").update(`apex-w58-b8-test-key:${label}`).digest("hex")}`;
}

export function tempDir(prefix = "apex-w58-live-") {
  return fs.mkdtempSync(path.join(os.tmpdir(), prefix));
}

export const word = (n) => BigInt(n).toString(16).padStart(64, "0");
/** The mock chain's block hash for a block number (32 bytes, deterministic). */
export const headHashOf = (n) => `0x${"b1".repeat(8)}${BigInt(n).toString(16).padStart(48, "0")}`;
export const wordAddr = (a) => String(a).toLowerCase().replace(/^0x/, "").padStart(64, "0");

/** The OP Stack GasPriceOracle predeploy (stated here, not imported: the harness must not depend on what it tests). */
export const OP_GAS_PRICE_ORACLE = "0x420000000000000000000000000000000000000f";
/** Multicall3 and its getBlockNumber() selector: the keeper runner reads the signer-side head with it before forwarding. */
export const MULTICALL3 = "0xca11bde05977b3631167028862be2a173976ca11";
export const GET_BLOCK_NUMBER = "0x42cbb15c";

/**
 * `Multicall3.aggregate3([getChainId(), getBlockNumber(), getLastBlockHash()])`, every call on Multicall3 itself and
 * allowFailure false: the batch the keeper runner reads the signer head with on every read URL (encoded here by hand).
 */
export const SIGNER_HEAD_BATCH = (() => {
  const tuple = (sel) => `${wordAddr(MULTICALL3)}${word(0)}${word(96)}${word(4)}${sel.slice(2).padEnd(64, "0")}`;
  const sels = ["0x3408e470", "0x42cbb15c", "0x27e86d6e"];
  return `0x82ad56cb${word(32)}${word(3)}${word(96)}${word(96 + 160)}${word(96 + 320)}${sels.map(tuple).join("")}`;
})();

/** An aggregate3 return of all-successful one-word results. */
export function aggregate3WordsReturn(values) {
  const tuples = values.map((v) => `${word(1)}${word(64)}${word(32)}${word(v)}`);
  const heads = values.map((_, i) => word(values.length * 32 + i * 128));
  return `0x${word(32)}${word(values.length)}${heads.join("")}${tuples.join("")}`;
}

const SEL = {
  operator: functionSelector("operator()"),
  paused: functionSelector("paused()"),
  treasury: functionSelector("treasury()"),
  owner: functionSelector("owner()"),
  l1FeeUpperBound: functionSelector("getL1FeeUpperBound(uint256)"),
  operatorFee: functionSelector("getOperatorFee(uint256)"),
};

/**
 * createMockEvm({ chainId, operatorKey, executor, treasury, owner, balanceWei, baseFeeWei, headNumber, onCall, estimateGas, now, headTimestamp })
 * onCall({ from, to, data, value }) -> { result: "0x..." } | { revert: "0x<revert data>" } | null (default "0x").
 * The OP Stack GasPriceOracle predeploy is answered before onCall: getL1FeeUpperBound -> state.l1FeeUpperBoundWei
 * (default 1 wei, so a rollup session that predates the L1 fee gate still has a fee source; set a bigint to price it,
 * null to make the oracle revert, or a string to return that raw result) and getOperatorFee -> state.operatorFeeWei.
 * Multicall3 getBlockNumber() at "latest" -> state.headNumber (state.signerHeadNumber when set; a string is returned raw,
 * null makes it revert).
 * Every oracle call is logged in state.l1FeeLog as { fn, arg }.
 * W68 round 8 (R7-2b): the head's timestamp is state.headTimestamp (seconds) when set, else the clock now() (ms; default
 * the wall clock) at the moment of the read, so a test that never injects a clock can never age into STALE_HEAD
 * (the old fixed 1_800_000_000 stamp became 60 s old on 2027-01-15T08:01Z). A test with a fixed session clock passes the
 * same `now` (or a `headTimestamp`). Every head carries a 32-byte hash: state.headHash, else one derived from the number.
 * W69 round 2: `pegKeepers` (state.pegKeepers; default every pegKeeperRow() of this process) is the crvUSD monetary
 * policy's PegKeeper list the armed keeper proves its rows against at startup; those reads are answered before onCall.
 */
export function createMockEvm({
  chainId = 1,
  operatorKey = testKey(),
  executor = null,
  treasury = "0x7777777777777777777777777777777777777777",
  owner = "0x8888888888888888888888888888888888888888",
  paused = false,
  balanceWei = 3n * 10n ** 18n,
  baseFeeWei = 10n * GWEI,
  headNumber = 20_000_000n,
  onCall = () => null,
  estimateGas = 250_000n,
  l1FeeUpperBoundWei = 1n,
  operatorFeeWei = 0n,
  now = () => Date.now(),
  headTimestamp = null,
  pegKeepers = LISTED_PEGKEEPERS,
} = {}) {
  const signer = createSigner(operatorKey);
  const state = {
    chainId,
    signer,
    executor: executor ? executor.toLowerCase() : null,
    treasury,
    owner,
    paused,
    balanceWei,
    baseFeeWei,
    headNumber,
    headTimestamp: headTimestamp === null || headTimestamp === undefined ? null : BigInt(headTimestamp),
    headHash: null,
    nonce: 0n,
    pendingNonce: null,
    receipts: new Map(),
    known: new Map(),
    readLog: [],
    relayLog: [],
    sequencerLog: [],
    estimateGas,
    l1FeeUpperBoundWei,
    operatorFeeWei,
    l1FeeLog: [],
    failBalance: false,
    // W69 round 2: the crvUSD monetary policy's PegKeeper list the armed startup proof reads (pegkeeper_membership_fixture)
    pegKeepers,
  };
  const reply = (id, payload) => ({ status: 200, ok: true, text: async () => JSON.stringify({ jsonrpc: "2.0", id, ...payload }) });
  function handleRead(body) {
    const { method, params } = body;
    state.readLog.push(method);
    switch (method) {
      case "eth_chainId":
        return { result: toQuantity(BigInt(state.chainId)) };
      case "eth_getBlockByNumber":
        // W68 scan price trust: a numbered block below the head is history (headHashOf), past it does not exist yet
        if (/^0x[0-9a-fA-F]+$/.test(String(params?.[0])) && BigInt(params[0]) !== state.headNumber) {
          const n = BigInt(params[0]);
          return { result: n > state.headNumber ? null : { number: toQuantity(n), hash: headHashOf(n), baseFeePerGas: toQuantity(state.baseFeeWei), timestamp: toQuantity(state.headTimestamp ?? BigInt(Math.floor(now() / 1_000))) } };
        }
        return { result: { number: toQuantity(state.headNumber), hash: state.headHash ?? headHashOf(state.headNumber), baseFeePerGas: toQuantity(state.baseFeeWei), timestamp: toQuantity(state.headTimestamp ?? BigInt(Math.floor(now() / 1_000))) } };
      case "eth_getCode":
        return { result: state.executor && params[0].toLowerCase() === state.executor ? "0x6080604052" : "0x" };
      case "eth_getTransactionCount":
        return { result: toQuantity(params[1] === "pending" && state.pendingNonce !== null ? state.pendingNonce : state.nonce) };
      case "eth_getBalance":
        if (state.failBalance) return { error: { code: -32000, message: "balance unavailable" } };
        return { result: toQuantity(state.balanceWei) };
      case "eth_getTransactionReceipt":
        return { result: state.receipts.get(String(params[0]).toLowerCase()) ?? null };
      case "eth_getTransactionByHash":
        return { result: state.known.get(String(params[0]).toLowerCase()) ?? null };
      case "eth_estimateGas":
        return { result: toQuantity(state.estimateGas) };
      case "eth_call": {
        const call = params[0];
        const to = String(call.to).toLowerCase();
        const oracleFn = to === OP_GAS_PRICE_ORACLE ? ["l1FeeUpperBound", "operatorFee"].find((k) => String(call.data).startsWith(SEL[k])) : null;
        if (oracleFn) {
          state.l1FeeLog.push({ fn: oracleFn, arg: BigInt(`0x${String(call.data).slice(10)}`) });
          const v = oracleFn === "operatorFee" ? state.operatorFeeWei : state.l1FeeUpperBoundWei;
          if (v === null) return { error: { code: 3, message: "execution reverted" } };
          return { result: typeof v === "bigint" ? `0x${word(v)}` : v };
        }
        if (to === MULTICALL3 && call.data === GET_BLOCK_NUMBER) {
          const h = state.signerHeadNumber === undefined ? state.headNumber : state.signerHeadNumber;
          if (h === null) return { error: { code: 3, message: "execution reverted" } };
          return { result: typeof h === "bigint" ? `0x${word(h)}` : h };
        }
        if (to === MULTICALL3 && String(call.data).toLowerCase() === SIGNER_HEAD_BATCH) {
          const h = state.signerHeadNumber === undefined ? state.headNumber : state.signerHeadNumber;
          if (h === null) return { error: { code: 3, message: "execution reverted" } };
          if (typeof h !== "bigint") return { result: h };
          const chain = state.signerHeadChainId === undefined ? BigInt(state.chainId) : state.signerHeadChainId;
          return { result: aggregate3WordsReturn([chain, h, 0xabcdefn]) };
        }
        if (state.executor && to === state.executor) {
          if (call.data === SEL.operator) return { result: `0x${wordAddr(state.signer.address)}` };
          if (call.data === SEL.paused) return { result: `0x${word(state.paused ? 1 : 0)}` };
          if (call.data === SEL.treasury) return { result: `0x${wordAddr(state.treasury)}` };
          if (call.data === SEL.owner) return { result: `0x${wordAddr(state.owner)}` };
        }
        const membership = state.pegKeepers ? answerPegKeeperMembership({ to, data: call.data }, state.pegKeepers) : null;
        if (membership) return { result: membership };
        const out = onCall({ from: call.from, to, data: call.data, value: call.value });
        if (out?.revert) return { error: { code: 3, message: "execution reverted", data: out.revert } };
        return { result: out?.result ?? "0x" };
      }
      default:
        return { error: { code: -32601, message: `method ${method} not supported by mock` } };
    }
  }
  function handleRelay(url, body, headers, rawBody) {
    const header = headers?.["X-Flashbots-Signature"] ?? null;
    const signedBy = header ? verifyFlashbotsSignatureHeader(header, rawBody) : null;
    const entry = { url, method: body.method, params: body.params, header, signedBy };
    state.relayLog.push(entry);
    if (body.method === "eth_sendBundle") return { result: { bundleHash: `0x${crypto.createHash("sha256").update(rawBody).digest("hex")}` } };
    if (body.method === "eth_sendPrivateTransaction") return { result: parseSignedEip1559(body.params[0].tx).hash };
    return { result: parseSignedEip1559(body.params[0]).hash };
  }
  function handleSequencer(body) {
    const parsed = parseSignedEip1559(body.params[0]);
    state.sequencerLog.push({ method: body.method, hash: parsed.hash, tx: parsed.tx, from: parsed.from });
    state.known.set(parsed.hash, { hash: parsed.hash, nonce: toQuantity(parsed.tx.nonce) });
    return { result: parsed.hash };
  }
  async function fetchImpl(url, init) {
    const rawBody = init.body;
    const body = JSON.parse(rawBody);
    const host = new URL(url).host;
    if (host === "rpc.live.invalid" || host === "rpc2.live.invalid") return reply(body.id, handleRead(body));
    if (host === "relay.live.invalid" || host === "relay2.live.invalid") return reply(body.id, handleRelay(url, body, init.headers, rawBody));
    if (host === "seq.live.invalid") return reply(body.id, handleSequencer(body));
    throw new Error(`unexpected host ${host}`);
  }
  return {
    fetchImpl,
    state,
    signer,
    /** Mine `hash` with status 1/0 and advance the account nonce. */
    mine(hash, status = 1, gasUsed = 210_000n, effectiveGasPrice = 12n * GWEI) {
      state.receipts.set(hash.toLowerCase(), {
        transactionHash: hash.toLowerCase(), blockNumber: toQuantity(state.headNumber + 1n), status: status ? "0x1" : "0x0",
        gasUsed: toQuantity(gasUsed), effectiveGasPrice: toQuantity(effectiveGasPrice),
      });
      state.nonce += 1n;
    },
    bundleTxs() {
      return state.relayLog.filter((e) => e.method === "eth_sendBundle").map((e) => e.params[0].txs[0]);
    },
  };
}

/** The dedicated X-Flashbots-Signature key writeKeyFile() puts next to the funds key (W62 B4: never the funds key). */
export const RELAY_AUTH_KEY_LABEL = "relay-auth";
export const relayAuthKeyFileFor = (keyFile) => path.join(path.dirname(String(keyFile)), "relay_auth.key");
/** The address of the relay auth key writeKeyFile() writes (what every X-Flashbots-Signature must recover to). */
export const relayAuthAddress = () => createSigner(testKey(RELAY_AUTH_KEY_LABEL)).address;

/** A complete armed env for one bot prefix (funds key file, relay auth key file, https RPC, private relays, caps). */
export function armedEnv(prefix, { keyFile, chainId = 1, executor = null, extra = {}, relayAuthKeyFile } = {}) {
  const env = {
    [`${prefix}_LIVE_ARMED`]: "1",
    [`${prefix}_PRIVATE_KEY_FILE`]: keyFile,
    ...(relayAuthKeyFile === null ? {} : { [`${prefix}_RELAY_AUTH_KEY_FILE`]: relayAuthKeyFile ?? relayAuthKeyFileFor(keyFile) }),
    [`${prefix}_LIVE_CHAIN_IDS`]: String(chainId),
    [`${prefix}_LIVE_RPC_URLS_${chainId}`]: RPC_URL,
    [`${prefix}_SUBMIT_MODE_${chainId}`]: "relays",
    [`${prefix}_RELAYS_${chainId}`]: `flashbots=${RELAY_URL},titan=${RELAY2_URL}`,
    [`${prefix}_BUNDLE_BLOCKS`]: "2",
    ...extra,
  };
  if (executor) env[`APEX_EXECUTOR_V3_ADDRESS_${chainId}`] = executor;
  return env;
}

/** Writes the funds key (operator.key) and a separate relay auth key (relay_auth.key), both 0600; returns the funds key path. */
export function writeKeyFile(dir, key = testKey()) {
  const f = path.join(dir, "operator.key");
  fs.writeFileSync(f, `${key}\n`, { mode: 0o600 });
  fs.writeFileSync(relayAuthKeyFileFor(f), `${testKey(RELAY_AUTH_KEY_LABEL)}\n`, { mode: 0o600 });
  return f;
}
