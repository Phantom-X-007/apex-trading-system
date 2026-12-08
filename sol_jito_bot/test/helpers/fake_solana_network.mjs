// Deterministic in-memory Solana mainnet + Jito Block Engine + Jupiter + tip-floor fake for the Wave 58 live tests.
// Any URL it does not own throws, so a test can never reach a real network. Every call is recorded.

import crypto from "node:crypto";

import {
  JITO_TIP_ACCOUNTS,
  SPL_TOKEN_PROGRAM_ID,
  base58Encode,
  decodeV0Transaction,
  verifySignedV0Transaction,
} from "../../sol_live_tx_signer.mjs";
import { SOLANA_MAINNET_GENESIS_HASH } from "../../jito_bundle_broadcaster.mjs";

export const FAKE_RPC_URL = "https://rpc.fake-solana.test/";
export const FAKE_FALLBACK_RPC_URL = "https://rpc-backup.fake-solana-b.test/";
export const FAKE_BLOCK_ENGINE_URL = "https://frankfurt.mainnet.block-engine.jito.wtf/api/v1/bundles";
export const FAKE_JUPITER_BASE = "https://jupiter.fake.test/swap/v1";
export const TIP_FLOOR_URL = "https://bundles.jito.wtf/api/v1/bundles/tip_floor";

/** Deterministic 32-byte seed / pubkey material derived from a label (no hard-coded secrets in the repo). */
export function seedFor(label) {
  return crypto.createHash("sha256").update(`apex-wave58-test|${label}`).digest();
}

export function pubkeyFor(label) {
  return base58Encode(crypto.createHash("sha256").update(`apex-wave58-pubkey|${label}`).digest());
}

/** SPL token account bytes (165): mint | owner | amount u64 | ... (initialized state). */
export function tokenAccountData({ mint, owner, amount }) {
  const buf = Buffer.alloc(165);
  Buffer.from(decode32(mint)).copy(buf, 0);
  Buffer.from(decode32(owner)).copy(buf, 32);
  buf.writeBigUInt64LE(BigInt(amount), 64);
  buf[108] = 1;
  return buf;
}

/** Address Lookup Table account bytes: 56-byte meta (active, no authority) + addresses. */
export function lookupTableData(addresses) {
  const meta = Buffer.alloc(56);
  meta.writeUInt32LE(1, 0);
  meta.writeBigUInt64LE((1n << 64n) - 1n, 4);
  meta.writeBigUInt64LE(1n, 12);
  meta[20] = 0;
  meta[21] = 0;
  return Buffer.concat([meta, ...addresses.map((a) => Buffer.from(decode32(a)))]);
}

function decode32(b58) {
  const ALPHA = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
  let n = 0n;
  for (const c of b58) n = n * 58n + BigInt(ALPHA.indexOf(c));
  const out = [];
  while (n > 0n) {
    out.unshift(Number(n & 0xffn));
    n >>= 8n;
  }
  for (const c of b58) {
    if (c !== "1") break;
    out.unshift(0);
  }
  while (out.length < 32) out.unshift(0);
  return out;
}

function rpcJson(value) {
  return JSON.stringify(value, (_k, v) => (typeof v === "bigint" ? `__BIG__${v}` : v)).replace(/"__BIG__(\d+)"/g, "$1");
}

function respond(body, status = 200, headers = {}) {
  return new Response(typeof body === "string" ? body : rpcJson(body), { status, headers: { "content-type": "application/json", ...headers } });
}

export function createFakeSolanaNetwork({
  slot = 310_000_102n,
  blockHeight = 289_500_044n,
  finalizedBlockHeight = null,
  lastValidBlockHeight = 289_500_194n,
  blockhash = base58Encode(crypto.createHash("sha256").update("apex-wave58-blockhash").digest()),
  genesisHash = SOLANA_MAINNET_GENESIS_HASH,
  tipAccounts = JITO_TIP_ACCOUNTS,
  tipFloorSol = null,
  jupiter = null,
  simulate = null,
  onSendBundle = null,
  sendBundleResponder = null,
} = {}) {
  const accounts = new Map(); // pubkey -> { lamports, owner, data }
  // Optional per-account view served to `confirmed` / `finalized` reads (null = missing there). Unset keys fall back to
  // `accounts`, so a test that never sets one sees one chain state at every commitment.
  const confirmedAccounts = new Map();
  const signatureStatuses = new Map(); // txSignature -> status
  const calls = { rpc: [], fallbackRpc: [], blockEngine: [], jupiter: [], tipFloor: 0, sentBundles: [] };
  const state = { slot, blockHeight, finalizedBlockHeight: finalizedBlockHeight ?? blockHeight, lastValidBlockHeight, blockhash };

  const accountJson = (a) =>
    a ? { lamports: a.lamports, owner: a.owner, data: [Buffer.from(a.data ?? Buffer.alloc(0)).toString("base64"), "base64"], executable: false, rentEpoch: 0, space: (a.data ?? Buffer.alloc(0)).length } : null;

  function handleRpc(method, params) {
    switch (method) {
      case "getGenesisHash":
        return genesisHash;
      case "getSlot":
        return state.slot;
      case "getBlockHeight":
        return params?.[0]?.commitment === "finalized" ? state.finalizedBlockHeight : state.blockHeight;
      case "getLatestBlockhash":
        return { context: { slot: state.slot }, value: { blockhash: state.blockhash, lastValidBlockHeight: state.lastValidBlockHeight } };
      case "getRecentPrioritizationFees":
        return [{ slot: state.slot, prioritizationFee: 25_000 }];
      case "getBalance":
        return { context: { slot: state.slot }, value: accounts.get(params[0])?.lamports ?? 0n };
      case "getAccountInfo":
        return { context: { slot: state.slot }, value: accountJson(accounts.get(params[0])) };
      case "getMultipleAccounts": {
        const c = params?.[1]?.commitment;
        const atConfirmed = c === "confirmed" || c === "finalized";
        const view = (k) => (atConfirmed && confirmedAccounts.has(k) ? confirmedAccounts.get(k) : accounts.get(k));
        return { context: { slot: state.slot }, value: params[0].map((k) => accountJson(view(k))) };
      }
      case "getSignatureStatuses":
        return { context: { slot: state.slot }, value: params[0].map((s) => signatureStatuses.get(s) ?? null) };
      case "simulateTransaction": {
        const [b64, opts] = params;
        const tx = decodeV0Transaction(b64);
        const verified = verifySignedV0Transaction(b64);
        if (opts?.sigVerify && !verified.ok) return { context: { slot: state.slot }, value: { err: "SignatureFailure", logs: [], unitsConsumed: 0 } };
        const addresses = opts?.accounts?.addresses ?? [];
        const pre = new Map(addresses.map((a) => [a, accounts.get(a) ?? null]));
        const out = simulate ? simulate({ tx, opts, addresses, pre, accounts, verified }) : {};
        const post = out.post ?? pre;
        return {
          context: { slot: state.slot },
          value: {
            err: out.err ?? null,
            logs: out.logs ?? ["Program log: ok"],
            unitsConsumed: out.unitsConsumed ?? 210_000,
            accounts: addresses.length ? addresses.map((a) => accountJson(post.get(a))) : null,
          },
        };
      }
      default:
        throw new Error(`fake RPC: unsupported method ${method}`);
    }
  }

  function handleBlockEngine(method, params, headers) {
    if (method === "getTipAccounts") return tipAccounts;
    if (method === "getBundleStatuses") return { context: { slot: state.slot }, value: [] };
    if (method === "sendBundle") {
      const [txs, opts] = params;
      const sigs = txs.map((t) => base58Encode(decodeV0Transaction(t).signatures[0]));
      const record = { txs, opts, sigs, auth: headers["x-jito-auth"] ?? null };
      calls.sentBundles.push(record);
      if (typeof onSendBundle === "function") onSendBundle(record);
      return crypto.createHash("sha256").update(sigs.join("")).digest("hex");
    }
    throw new Error(`fake Block Engine: unsupported method ${method}`);
  }

  async function fakeFetch(url, init = {}) {
    const u = new URL(String(url));
    const body = typeof init.body === "string" ? JSON.parse(init.body) : null;
    const headers = Object.fromEntries(Object.entries(init.headers ?? {}).map(([k, v]) => [k.toLowerCase(), v]));
    if (u.href === FAKE_RPC_URL || u.href === FAKE_FALLBACK_RPC_URL) {
      (u.href === FAKE_RPC_URL ? calls.rpc : calls.fallbackRpc).push({ method: body.method, params: body.params });
      try {
        return respond({ jsonrpc: "2.0", id: body.id, result: handleRpc(body.method, body.params) });
      } catch (err) {
        return respond({ jsonrpc: "2.0", id: body.id, error: { code: -32601, message: err.message } });
      }
    }
    if (u.href === FAKE_BLOCK_ENGINE_URL) {
      calls.blockEngine.push({ method: body.method, params: body.params, headers });
      if (body.method === "sendBundle" && typeof sendBundleResponder === "function") {
        const custom = sendBundleResponder({ body, headers });
        if (custom) return custom;
      }
      return respond({ jsonrpc: "2.0", id: body.id, result: handleBlockEngine(body.method, body.params, headers) });
    }
    if (u.href.startsWith(FAKE_JUPITER_BASE)) {
      calls.jupiter.push({ path: u.pathname, query: Object.fromEntries(u.searchParams), body });
      if (!jupiter) return respond({ error: "no jupiter fake" }, 500);
      if (u.pathname.endsWith("/quote")) return respond(jupiter.quote(Object.fromEntries(u.searchParams)));
      if (u.pathname.endsWith("/swap-instructions")) return respond(jupiter.swapInstructions(body));
      return respond({ error: "unknown jupiter path" }, 404);
    }
    if (u.href === TIP_FLOOR_URL) {
      calls.tipFloor += 1;
      if (tipFloorSol === null) return respond("[]", 503);
      return respond(`[{"landed_tips_50th_percentile":${tipFloorSol}}]`);
    }
    throw new Error(`fake network refuses ${u.origin}`);
  }

  return {
    fetch: fakeFetch,
    calls,
    state,
    accounts,
    signatureStatuses,
    setAccount(pubkey, account) {
      accounts.set(pubkey, { lamports: BigInt(account.lamports ?? 0n), owner: account.owner ?? "11111111111111111111111111111111", data: account.data ?? Buffer.alloc(0) });
    },
    /** Sets what `confirmed` / `finalized` reads see for `pubkey` (null = missing at those commitments). */
    setConfirmedAccount(pubkey, account) {
      confirmedAccounts.set(
        pubkey,
        account ? { lamports: BigInt(account.lamports ?? 0n), owner: account.owner ?? "11111111111111111111111111111111", data: account.data ?? Buffer.alloc(0) } : null,
      );
    },
    setTokenAccount(pubkey, { mint, owner, amount, lamports = 2_039_280n, program = SPL_TOKEN_PROGRAM_ID }) {
      accounts.set(pubkey, { lamports, owner: program, data: tokenAccountData({ mint, owner, amount }) });
    },
    land(txSignature, { err = null, confirmationStatus = "confirmed" } = {}) {
      signatureStatuses.set(txSignature, {
        slot: Number(state.slot) + 1,
        confirmations: confirmationStatus === "processed" ? 0 : 1,
        err,
        confirmationStatus,
      });
    },
    rpcMethods: () => calls.rpc.map((c) => c.method),
  };
}
