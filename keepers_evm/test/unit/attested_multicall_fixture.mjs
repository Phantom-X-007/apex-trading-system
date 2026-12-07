/**
 * Test fixture (review r3): what a real node answers for a scan's Multicall3 batch. Every batch of a scan of
 * `makeEvmRpc` / `makeFailoverEvmRpc` carries `getChainId()`, `getBlockNumber()` and `getLastBlockHash()` of the
 * Multicall3 it is sent to as its first three calls; a node answers them from the chain and block it EXECUTED the batch
 * at. Fixture nodes call `answerBatch` with their own chain id, block number and parent hash (a node on another chain,
 * or serving another block, answers with its own: exactly what the attestation must catch).
 *
 * Pure helpers, no network, no keys.
 */
import {
  MULTICALL3_ADDRESS,
  MULTICALL3_GET_BLOCK_NUMBER_SELECTOR,
  MULTICALL3_GET_CHAIN_ID_SELECTOR,
  MULTICALL3_GET_LAST_BLOCK_HASH_SELECTOR,
  encodeDynamicBytes,
  padBool,
  padUint256,
} from "../../evm_rpc.mjs";

const ATTEST = [MULTICALL3_GET_CHAIN_ID_SELECTOR, MULTICALL3_GET_BLOCK_NUMBER_SELECTOR, MULTICALL3_GET_LAST_BLOCK_HASH_SELECTOR];

/** The fixture parent hash of a block hash (deterministic, distinct from it). */
export function parentOf(hash) {
  const h = String(hash).toLowerCase();
  return `0x${h.slice(2, 4) === "9e" ? "9f" : "9e"}${h.slice(4)}`;
}

/** Decode the inner calls of an `aggregate3((address,bool,bytes)[])` calldata. */
export function decodeAggregate3Calls(data) {
  const body = String(data).slice(10);
  const word = (bytePos) => BigInt(`0x${body.slice(bytePos * 2, bytePos * 2 + 64)}`);
  const arrayAt = Number(word(0));
  const count = Number(word(arrayAt));
  const headsAt = arrayAt + 32;
  const calls = [];
  for (let i = 0; i < count; i++) {
    const tupleAt = headsAt + Number(word(headsAt + i * 32));
    const target = `0x${body.slice(tupleAt * 2 + 24, tupleAt * 2 + 64)}`;
    const allowFailure = word(tupleAt + 32) === 1n;
    const bytesAt = tupleAt + Number(word(tupleAt + 64));
    const len = Number(word(bytesAt));
    calls.push({ target, allowFailure, callData: `0x${body.slice((bytesAt + 32) * 2, (bytesAt + 32 + len) * 2)}` });
  }
  return calls;
}

/** ABI-encode a Multicall3.aggregate3 return value from [{ success, returnData }]. */
export function aggregate3Return(results) {
  const tuples = results.map(({ success, returnData }) => padBool(success) + padUint256(64n) + encodeDynamicBytes(returnData));
  let offset = BigInt(tuples.length) * 32n;
  const heads = tuples.map((tuple) => {
    const head = padUint256(offset);
    offset += BigInt(tuple.length / 2);
    return head;
  });
  return `0x${padUint256(32n)}${padUint256(BigInt(results.length))}${heads.join("")}${tuples.join("")}`;
}

/** true when the batch starts with the three attestation reads of `multicall`. */
export function isAttested(calls, multicall = MULTICALL3_ADDRESS) {
  return calls.length >= 3 && ATTEST.every((sel, i) => calls[i].target === multicall.toLowerCase() && calls[i].callData.toLowerCase() === sel);
}

/** The node's own answers to the three attestation reads. */
export function attestationResults({ chain, number, parentHash }) {
  return [
    { success: true, returnData: `0x${padUint256(BigInt(chain))}` },
    { success: true, returnData: `0x${padUint256(BigInt(number))}` },
    { success: true, returnData: `0x${String(parentHash).slice(2).toLowerCase()}` },
  ];
}

const FEED_SELECTORS = new Set(["0xfeaf968c", "0x313ce567"]); // Chainlink latestRoundData(), decimals()

function decodeResults(hex) {
  const body = String(hex).slice(2);
  const word = (bytePos) => BigInt(`0x${body.slice(bytePos * 2, bytePos * 2 + 64)}`);
  const arrayAt = Number(word(0));
  const count = Number(word(arrayAt));
  const headsAt = arrayAt + 32;
  const out = [];
  for (let i = 0; i < count; i++) {
    const tupleAt = headsAt + Number(word(headsAt + i * 32));
    const bytesAt = tupleAt + Number(word(tupleAt + 32));
    const len = Number(word(bytesAt));
    out.push({ success: word(tupleAt) === 1n, returnData: `0x${body.slice((bytesAt + 32) * 2, (bytesAt + 32 + len) * 2)}` });
  }
  return out;
}

function encodeCalls(calls) {
  const tuples = calls.map((c) => `${padUint256(BigInt(c.target))}${padBool(c.allowFailure)}${padUint256(96n)}${encodeDynamicBytes(c.callData)}`);
  let offset = BigInt(tuples.length) * 32n;
  const heads = tuples.map((tuple) => {
    const head = padUint256(offset);
    offset += BigInt(tuple.length / 2);
    return head;
  });
  return `0x82ad56cb${padUint256(32n)}${padUint256(BigInt(calls.length))}${heads.join("")}${tuples.join("")}`;
}

/**
 * Wrap a fixture `fetch` of ONE honest node per URL (one backend: what it reports for eth_chainId and its head is what
 * it executes on) so it answers a scan's attested batches like a real Multicall3 would: the attestation reads from the
 * chain id that URL reported and the head (by the batch's pinned hash) it served; its head gets a `parentHash` when
 * the fixture gave none; Chainlink feed reads inside a batch are answered exactly as the node answers them directly.
 * Every other inner call reaches the fixture as the batch it always answered. Adversarial tests (a backend that
 * changes chain or block behind one URL) do NOT use this wrapper: their nodes answer the attestation themselves.
 */
export function attestingFetch(fetchImpl) {
  const chains = new Map();
  const heads = new Map();
  const reply = (id, result) => ({ status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id, result }) });
  return async (url, init) => {
    const body = JSON.parse(init.body);
    if (body.method === "eth_chainId" || body.method === "eth_getBlockByNumber") {
      const res = await fetchImpl(url, init);
      if (!res || typeof res.text !== "function") return res;
      const text = await res.text();
      let parsed;
      try {
        parsed = JSON.parse(text);
      } catch {
        return { ...res, text: async () => text };
      }
      if (body.method === "eth_chainId" && typeof parsed?.result === "string") chains.set(url, BigInt(parsed.result));
      if (body.method === "eth_getBlockByNumber" && parsed?.result && typeof parsed.result.hash === "string") {
        if (parsed.result.parentHash == null) parsed.result.parentHash = parentOf(parsed.result.hash);
        heads.set(`${url}|${parsed.result.hash.toLowerCase()}`, { number: BigInt(parsed.result.number), parentHash: parsed.result.parentHash });
      }
      return { status: res.status ?? 200, text: async () => JSON.stringify(parsed) };
    }
    const tx = body.params?.[0];
    if (body.method !== "eth_call" || String(tx?.to).toLowerCase() !== MULTICALL3_ADDRESS.toLowerCase()) return fetchImpl(url, init);
    const calls = decodeAggregate3Calls(tx.data);
    if (!isAttested(calls)) return fetchImpl(url, init);
    const rest = calls.slice(3);
    const head = heads.get(`${url}|${String(body.params[1]?.blockHash).toLowerCase()}`);
    const chain = chains.get(url);
    if (!head || chain === undefined) throw new Error("attestingFetch: a batch at a head this node never served");
    const send = async (inner) => {
      const res = await fetchImpl(url, { ...init, body: JSON.stringify(inner) });
      return JSON.parse(await res.text());
    };
    let answers;
    if (rest.length > 0 && rest.every((c) => FEED_SELECTORS.has(c.callData.slice(0, 10).toLowerCase()))) {
      answers = await Promise.all(rest.map(async (c) => {
        const out = await send({ ...body, params: [{ ...tx, to: c.target, data: c.callData }, body.params[1]] });
        return out.error ? { success: false, returnData: "0x" } : { success: true, returnData: out.result };
      }));
    } else {
      const out = await send({ ...body, params: [{ ...tx, data: encodeCalls(rest) }, body.params[1]] });
      if (out.error) return { status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, error: out.error }) };
      answers = decodeResults(out.result);
    }
    return reply(body.id, aggregate3Return([...attestationResults({ chain, number: head.number, parentHash: head.parentHash }), ...answers]));
  };
}

/**
 * Answer an aggregate3 calldata as a node at (chain, number, parentHash) would: the attestation reads (when present)
 * from those, the rest from `answerRest(restCalls)` (an array of { success, returnData }, one per rest call).
 */
export function answerBatch(data, node, answerRest) {
  const calls = decodeAggregate3Calls(data);
  const attested = isAttested(calls, node.multicall ?? MULTICALL3_ADDRESS);
  const rest = attested ? calls.slice(3) : calls;
  const answers = typeof answerRest === "function" ? answerRest(rest) : answerRest;
  return aggregate3Return([...(attested ? attestationResults(node) : []), ...answers]);
}

/**
 * W69 keepers trust: the signer hosts of a fixture are the SAME chain as its scan node. The armed boundary re-runs every
 * pinned scan read at its block hash (eth_call, `requireCanonical: true`) on each signer read URL and needs the scan's
 * exact bytes back; a fixture whose signer mock answers those reads from other state models two chains, not one. This
 * wraps the signer mock's fetch so those re-reads are answered by the scan node itself (`scan()` -> { fetchImpl, url },
 * read at call time; null: the signer mock answers as before). Everything else reaches the signer mock unchanged.
 */
export function signerSeesScan(signerFetch, scan) {
  return async (url, init) => {
    const body = JSON.parse(init.body);
    const s = typeof scan === "function" ? scan() : scan;
    if (s && body.method === "eth_call" && body.params?.[1]?.requireCanonical === true) {
      const text = await (await s.fetchImpl(s.url, init)).text(); // the scan node's own answer, as a full HTTP 200
      return { ok: true, status: 200, headers: new Headers({ "Content-Type": "application/json" }), text: async () => text, json: async () => JSON.parse(text) };
    }
    return signerFetch(url, init);
  };
}
