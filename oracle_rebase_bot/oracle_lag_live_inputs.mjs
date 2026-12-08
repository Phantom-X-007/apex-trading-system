/**
 * W69 (Lane B): the LIVE supplier of buildOracleLagEvidence inputs (oracle_lag_evidence.mjs) for every
 * ORACLE_LAG_PRESTAGE_PLAN. Before this module the CLI wired no evidence source, so every oracle-lag plan was vetoed
 * ORACLE_EVIDENCE_MISSING; no fixture, file or hand-written value ever reaches the producer from here.
 *
 * Read-only: zero keys, zero signing, zero sends (every RPC client asserts rpc_safety READ_ONLY_METHODS).
 *   On-chain: AggregatorV3 `latestRoundData()` + `decimals()` of every needed feed in ONE Multicall3 aggregate3 per
 *     provider, pinned by EIP-1898 { blockHash, requireCanonical } to the hash that provider answered for block N = the
 *     oracle-lag scan's own block (scan.summary.blockNumber), so the evidence is read
 *     at the very block whose time the producer ages it against. Block N (hash AND timestamp) must be answered
 *     identically by >= 2 DISTINCT providers (keepers_evm rpcProviderKey) and contradicted by none, its timestamp must
 *     equal the scan's, and every decoded value must be identical on each provider (the keepers_evm W68
 *     scan-price-trust rule). Per provider: eth_chainId + block N in parallel, then the aggregate3 at N's hash.
 *   Off-chain: the Pyth Hermes stream's own exact { price, conf, expo, publish_time } as of block N's time: the newest
 *     held quote with publish_time <= block time (getFreshPythQuotes atOrBeforeS).
 * Each value carries its source and time (`provenance`: chain id, feed, block number / hash / timestamp, providers;
 * Hermes price id, publish time, hold age). Fail closed PER FEED, never a default: a refused feed gets no `oracle`
 * input, only `refusedReason` (the runner's gate vetoes it with that code). The PC clock is refuse-only (head age,
 * clock skew, Hermes age); every age the producer computes is block time.
 */
import {
  BPS, FN_AGGREGATE3, FN_DECIMALS, FN_LATEST_ROUND_DATA, MULTICALL3_ADDRESS, SafetyError, chainNameForId, makeRpc,
  mulDivCeil, quantityToBig, readJsonFile, toQuantity,
} from "./rpc_safety.mjs";
import { oracleLagFeedIds } from "./oracle_lag_watcher.mjs";
import { rpcProviderKey } from "../keepers_evm/evm_rpc.mjs";

export const LIVE_INPUTS_SCHEMA = "apex.oracle_rebase_bot.oracle_lag_live_inputs.v1";
export const MIN_ATTESTING_PROVIDERS = 2;
/**
 * Bounds (seconds / bps). maxHeadAgeS / maxClockSkewS: block time against the PC clock, refuse-only. maxHermesLagS: the
 * quote may be at most this much older than block N (the producer's maxPythAgeS default). maxConfidenceRatioBps: the
 * producer's default.
 */
export const DEFAULT_LIVE_BOUNDS = Object.freeze({ maxHeadAgeS: 30n, maxClockSkewS: 5n, maxHermesLagS: 5n, maxConfidenceRatioBps: 25n });

const BLOCK_HASH_RE = /^0x[0-9a-fA-F]{64}$/;
const REFUSAL_CODE_RE = /^[A-Z0-9_]{1,48}$/;
const WORD_HEX = 64;

/** Enforce strict XOR on `{ [evidenceKey] }` vs `{ refusedReason }`: never both and never neither. */
export function guardExclusiveResult(res, evidenceKey, invalidReason) {
  if (!res || typeof res !== "object") return { refusedReason: invalidReason };
  const [ev, rr] = [res[evidenceKey], res.refusedReason];
  if ((ev !== undefined && ev !== null) === (rr !== undefined && rr !== null)) return { refusedReason: invalidReason };
  if (ev !== undefined && ev !== null) {
    if (typeof ev !== "object" || Array.isArray(ev)) return { refusedReason: invalidReason };
    const { refusedReason: _r, ...rest } = res;
    return rest;
  }
  if (typeof rr !== "string" || !REFUSAL_CODE_RE.test(rr)) return { refusedReason: invalidReason };
  const { [evidenceKey]: _e, ...rest } = res;
  return rest;
}

/** Strict eth_getBlockByNumber header: { number, hash (lower case), timestampS }. */
export function decodeBlockHeader(b) {
  if (!b || typeof b !== "object" || !BLOCK_HASH_RE.test(String(b.hash))) throw new SafetyError("RPC_MALFORMED", "block has no 32-byte hash");
  const number = quantityToBig(b.number, "block.number");
  const timestampS = quantityToBig(b.timestamp, "block.timestamp");
  if (timestampS <= 0n) throw new SafetyError("RPC_MALFORMED", "block.timestamp is zero");
  return { number, hash: b.hash.toLowerCase(), timestampS };
}

/** AggregatorV3 latestRoundData() return data: exactly 5 words (uint80, int256, uint256, uint256, uint80). */
export function decodeLatestRoundData(returnData) {
  if (typeof returnData !== "string" || returnData.length !== 2 + 5 * WORD_HEX) throw new SafetyError("ABI_DECODE_ERROR", "latestRoundData must return exactly 5 words");
  const [roundId, answer, startedAt, updatedAt, answeredInRound] = FN_LATEST_ROUND_DATA.decode(returnData);
  return { roundId, answer, startedAt, updatedAt, answeredInRound };
}

/** decimals() return data: exactly 1 word, uint8 <= 18 (the producer's bound). */
export function decodeFeedDecimals(returnData) {
  if (typeof returnData !== "string" || returnData.length !== 2 + WORD_HEX) throw new SafetyError("ABI_DECODE_ERROR", "decimals must return exactly 1 word");
  const [d] = FN_DECIMALS.decode(returnData);
  if (d > 18n) throw new SafetyError("ABI_DECODE_ERROR", `decimals ${d} > 18`);
  return Number(d);
}

const settled = (fn) => Promise.resolve().then(fn).then((value) => ({ ok: true, value }), (error) => ({ ok: false, error }));
const distinct = (rows) => new Set(rows.map((r) => r.provider)).size;
const ROUND_FIELDS = ["roundId", "answer", "startedAt", "updatedAt", "answeredInRound"];
const sameRead = (a, b) => a.decimals === b.decimals && ROUND_FIELDS.every((k) => a.round[k] === b.round[k]);

/** One feed's read on one provider: { round, decimals }, or a refusal code. */
function feedRead(rows, i) {
  const [[rOk, rData], [dOk, dData]] = [rows[2 * i], rows[2 * i + 1]];
  if (!rOk || !dOk) return "ONCHAIN_READ_REVERTED";
  try {
    return { round: decodeLatestRoundData(rData), decimals: decodeFeedDecimals(dData) };
  } catch {
    return "ONCHAIN_READ_MALFORMED";
  }
}

/** Attest the latest canonical head (`>= minBlockNumber`) answered identically by `>= minProviders` distinct providers. */
export async function readAttestedLatestHead({ probes = [], chainId, minBlockNumber = 1n, minProviders = MIN_ATTESTING_PROVIDERS } = {}) {
  const want = BigInt(chainId);
  const excluded = [];
  const parseBlk = (raw) => {
    const header = decodeBlockHeader(raw);
    let baseFee = null;
    try { baseFee = quantityToBig(raw.baseFeePerGas, "baseFeePerGas"); } catch { /* validated by simulation */ }
    return { header, baseFee };
  };
  const latest = await Promise.all(probes.map(async (p) => {
    const ask = (m, ps) => settled(() => p.call(m, ps));
    const [cid, blk] = await Promise.all([ask("eth_chainId", []), ask("eth_getBlockByNumber", ["latest", false])]);
    if (!(cid.ok && /^0x[0-9a-fA-F]{1,16}$/.test(String(cid.value)) && BigInt(cid.value) === want)) {
      excluded.push({ provider: p.provider, reason: cid.ok ? "WRONG_CHAIN" : "CHAIN_UNREADABLE" });
      return null;
    }
    if (!blk.ok || !blk.value) { excluded.push({ provider: p.provider, reason: "BLOCK_UNAVAILABLE" }); return null; }
    try {
      const e = parseBlk(blk.value);
      return { probe: p, provider: p.provider, headBlock: e.header.number, byNum: new Map([[e.header.number, e]]) };
    } catch { return { probe: p, provider: p.provider, contradicts: true }; }
  }));
  const live = latest.filter(Boolean);
  if (live.some((r) => r.contradicts)) return { ok: false, reason: "ONCHAIN_BLOCK_NOT_CANONICAL", excluded };
  const cands = [...new Set(live.map((r) => r.headBlock).filter((n) => n >= minBlockNumber))].sort((a, b) => (b > a ? 1 : -1)).slice(0, 2);
  if (minBlockNumber > 0n && !cands.includes(minBlockNumber)) cands.push(minBlockNumber);
  for (const n of cands) {
    const missing = live.filter((r) => !r.byNum.has(n));
    if (missing.length > 0 && distinct(live) >= minProviders) {
      await Promise.all(missing.map(async (r) => {
        const blk = await settled(() => r.probe.call("eth_getBlockByNumber", [toQuantity(n), false]));
        if (!blk.ok || !blk.value) return;
        try { const e = parseBlk(blk.value); r.byNum.set(n, e.header.number === n ? e : { contradicts: true }); }
        catch { r.byNum.set(n, { contradicts: true }); }
      }));
    }
    const atN = live.filter((r) => r.byNum.has(n)).map((r) => ({ ...r, entry: r.byNum.get(n) }));
    if (atN.some((r) => r.entry.contradicts) || new Set(atN.map((r) => `${r.entry.header.hash}:${r.entry.header.timestampS}`)).size > 1) {
      return { ok: false, reason: "ONCHAIN_BLOCK_NOT_CANONICAL", excluded };
    }
    if (distinct(atN) >= minProviders) {
      const attestedByProvider = new Map(atN.map((r) => [r.provider, { header: r.entry.header, baseFee: r.entry.baseFee, headBlock: r.headBlock }]));
      return { ok: true, block: atN[0].entry.header, attestingProbes: atN.map((r) => r.probe), attestedByProvider, excluded };
    }
  }
  return { ok: false, reason: "ONCHAIN_UNATTESTED", excluded };
}

/**
 * Read `feeds` ([{ key, feedAddress }]) at block `blockNumber`, attested by >= minProviders distinct providers.
 * probes: [{ provider, call(method, params) }]. Returns { ok: true, block, providers, rounds: Map(key -> { ok, round,
 * decimals } | { ok: false, reason }), excluded } or { ok: false, reason, excluded }. Never throws on provider faults.
 */
export async function readAttestedOracleRounds({ probes = [], chainId, blockNumber, feeds = [], minProviders = MIN_ATTESTING_PROVIDERS, attestedHead = null } = {}) {
  const want = BigInt(chainId);
  const tag = toQuantity(blockNumber);
  const calls = feeds.flatMap((f) => [[f.feedAddress, true, FN_LATEST_ROUND_DATA.data()], [f.feedAddress, true, FN_DECIMALS.data()]]);
  const data = FN_AGGREGATE3.data([calls]);
  const excluded = [...(attestedHead?.excluded ?? [])];
  const reads = await Promise.all((attestedHead ? attestedHead.attestingProbes : probes).map(async (p) => {
    const ask = (method, params) => settled(() => p.call(method, params));
    const preHeader = attestedHead?.attestedByProvider?.get(p.provider)?.header ?? null;
    const [cid, blk] = preHeader ? [{ ok: true, value: toQuantity(want) }, { ok: true, value: null }]
      : await Promise.all([ask("eth_chainId", []), ask("eth_getBlockByNumber", [tag, false])]);
    if (!preHeader && !(cid.ok && /^0x[0-9a-fA-F]{1,16}$/.test(String(cid.value)) && BigInt(cid.value) === want)) {
      excluded.push({ provider: p.provider, reason: cid.ok ? "WRONG_CHAIN" : "CHAIN_UNREADABLE" });
      return null; // a probe on another chain is no answer for any block, never a contradiction
    }
    if (!preHeader && (!blk.ok || !blk.value)) {
      excluded.push({ provider: p.provider, reason: "BLOCK_UNAVAILABLE" });
      return null; // the provider does not have block N (yet): no witness, never a contradiction
    }
    let header = preHeader;
    if (!header) {
      try {
        header = decodeBlockHeader(blk.value);
      } catch {
        return { provider: p.provider, contradicts: true }; // an answered but malformed block contradicts
      }
      if (header.number !== blockNumber) return { provider: p.provider, contradicts: true };
    }
    // Gemini #802 follow-up 2: the read is pinned to the HASH this provider just answered for block N (EIP-1898), so a
    // provider that reorgs between the header read and the call can only answer for that block or refuse.
    const mc = await ask("eth_call", [{ to: MULTICALL3_ADDRESS, data }, { blockHash: header.hash, requireCanonical: true }]);
    if (mc.ok && typeof mc.value === "string") {
      try {
        const [rows] = FN_AGGREGATE3.decode(mc.value);
        if (rows.length === calls.length) return { provider: p.provider, header, rows };
      } catch { /* below */ }
    }
    excluded.push({ provider: p.provider, reason: "MULTICALL_FAILED" });
    return { provider: p.provider, header, rows: null };
  }));
  const answered = reads.filter(Boolean);
  if (answered.some((r) => r.contradicts) || new Set(answered.map((r) => `${r.header.hash}:${r.header.timestampS}`)).size > 1) {
    return { ok: false, reason: "ONCHAIN_BLOCK_NOT_CANONICAL", excluded };
  }
  const attesting = answered.filter((r) => r.rows);
  if (distinct(attesting) < minProviders) return { ok: false, reason: "ONCHAIN_UNATTESTED", excluded };
  const rounds = new Map();
  feeds.forEach((f, i) => {
    const got = attesting.map((r) => feedRead(r.rows, i));
    const reason = got.find((g) => typeof g === "string") ?? (got.every((g) => sameRead(got[0], g)) ? null : "ONCHAIN_PROVIDER_DISAGREE");
    rounds.set(f.key, reason ? { ok: false, reason } : { ok: true, ...got[0] });
  });
  return { ok: true, block: attesting[0].header, providers: [...new Set(attesting.map((r) => r.provider))].sort(), rounds, excluded };
}

const intBig = (v, def) => (v === undefined || v === null ? def : Number.isSafeInteger(v) && v >= 0 ? BigInt(v) : null);

function hermesProblem(q, blockS, pcNowS, b) {
  if (!q) return "HERMES_NONE_AT_BLOCK";
  if (typeof q.price !== "bigint" || typeof q.conf !== "bigint" || typeof q.publishTimeS !== "bigint" || !Number.isSafeInteger(q.expo) || q.price <= 0n || q.conf < 0n) return "HERMES_MALFORMED";
  if (q.publishTimeS > blockS) return "HERMES_NONE_AT_BLOCK";
  if (q.publishTimeS > pcNowS + b.maxClockSkewS) return "CLOCK_SKEW";
  if (blockS - q.publishTimeS > b.maxHermesLagS) return "HERMES_STALE";
  return mulDivCeil(q.conf, BPS, q.price) > b.maxConfidenceRatioBps ? "HERMES_WIDE_CONFIDENCE" : null;
}

/**
 * The evidence source runCycle calls as `oracleEvidence({ scans })`: { schema, byOpportunity: { id: { oracle,
 * provenance } | { refusedReason } } }. No I/O when the cycle has no ORACLE_LAG_PRESTAGE_PLAN.
 * cfg: the oracle-lag scanner config (chainId, feedsFile, maxRefAgeMs, maxStaleGraceS); refStream: () => the live
 * Hermes stream (or null); now: PC clock in ms (refuse-only bounds).
 */
export function createLiveOracleLagEvidenceSource({ cfg, probes = [], refStream = () => null, now = () => Date.now(), bounds = {}, readFeeds = (f) => readJsonFile("ORACLE_LAG_FEEDS_FILE", f) } = {}) {
  const b = { ...DEFAULT_LIVE_BOUNDS, ...bounds };
  return async function liveOracleLagEvidence({ scans = [], onWanted = null } = {}) {
    const byOpportunity = {};
    const out = { schema: LIVE_INPUTS_SCHEMA, byOpportunity };
    const refuse = (id, reason) => { byOpportunity[id] = guardExclusiveResult({ refusedReason: reason }, "oracle", "ORACLE_EVIDENCE_RESULT_INVALID"); };
    const scan = (Array.isArray(scans) ? scans : []).find((s) => s?.scanner === "oracle_lag");
    const plans = (Array.isArray(scan?.plans) ? scan.plans : []).filter((p) => p?.kind === "ORACLE_LAG_PRESTAGE_PLAN" && typeof p.opportunityId === "string");
    if (!plans.length) return out;
    const all = (reason) => { for (const p of plans) refuse(p.opportunityId, reason); return out; };
    if (scan.chainId !== cfg.chainId) return all("EVIDENCE_WRONG_CHAIN");
    const scanBlock = scan.summary?.blockNumber;
    const scanBlockS = scan.summary?.blockTimestampS;
    if (typeof scanBlock !== "bigint" || scanBlock <= 0n || typeof scanBlockS !== "bigint" || scanBlockS <= 0n) return all("SCAN_BLOCK_UNKNOWN");
    let feeds;
    try {
      feeds = readFeeds(cfg.feedsFile);
      if (!Array.isArray(feeds)) throw new Error("not an array");
    } catch {
      return all("FEEDS_FILE_UNREADABLE");
    }
    const ids = oracleLagFeedIds(feeds, chainNameForId(scan.chainId));
    const pcNowMs = Math.floor(now());
    const pcNowS = BigInt(Math.floor(pcNowMs / 1_000));
    const stream = refStream();
    const quotesAt = (atOrBeforeS) => stream.getFreshPythQuotes({ nowMs: pcNowMs, maxAgeMs: cfg.maxRefAgeMs ?? 15_000n, atOrBeforeS });
    const quotes = stream && typeof stream.getFreshPythQuotes === "function" ? quotesAt(null) : null;
    const wanted = [];
    for (const plan of plans) {
      const id = plan.opportunityId;
      const f = ids.indexOf(id) >= 0 ? feeds[ids.indexOf(id)] : null;
      const asset = String(f?.asset ?? "").toUpperCase();
      if (!f || !asset || asset !== String(plan.asset ?? "").toUpperCase()) { refuse(id, "FEED_ROW_MISSING"); continue; }
      if (String(f.oracleKind || "chainlink").toLowerCase() === "pyth") { refuse(id, "ORACLE_KIND_UNSUPPORTED"); continue; }
      const params = { deviationBps: intBig(f.deviationThresholdBp, 50n), heartbeatS: intBig(f.heartbeatS, 3_600n), preStageLeadS: intBig(f.preStageLeadS, 30n) };
      const feedAddress = /^0x[0-9a-fA-F]{40}$/.test(String(f.feedAddress)) ? f.feedAddress.toLowerCase() : null;
      if (!feedAddress || Object.values(params).includes(null) || (f.decimals !== undefined && !Number.isSafeInteger(f.decimals))) { refuse(id, "FEED_ROW_INVALID"); continue; }
      if (!quotes) { refuse(id, "HERMES_UNAVAILABLE"); continue; }
      if (!Object.hasOwn(quotes, asset)) { refuse(id, "HERMES_MISSING"); continue; }
      wanted.push({ key: id, plan, feedAddress, f, asset, params });
    }
    if (!wanted.length) return out;
    const read = await (onWanted ? onWanted({ wanted, scan, scanBlock }) : readAttestedOracleRounds({ probes, chainId: cfg.chainId, blockNumber: scanBlock, feeds: wanted })).catch(() => ({ ok: false, reason: "ONCHAIN_READ_FAILED" }));
    if (!read.ok) {
      for (const w of wanted) refuse(w.key, read.reason);
      return out;
    }
    const { block } = read;
    const badScanBlock = block.number === scanBlock ? block.timestampS !== scanBlockS : block.number < scanBlock || block.timestampS < scanBlockS;
    // W69 #815 follow-up (N1): the coalesced source re-pins the evidence to a fresher attested head, so the attested block's
    // age alone no longer bounds the scan's own block. A scan priced on a block older than maxHeadAgeS is refused even when
    // the attested head is fresh (on the non-coalesced path block === scan block, so this is the same check as before).
    const headWhy = badScanBlock ? "SCAN_BLOCK_MISMATCH"
      : block.timestampS > pcNowS + b.maxClockSkewS ? "CLOCK_SKEW"
        : pcNowS - block.timestampS > b.maxHeadAgeS || pcNowS - scanBlockS > b.maxHeadAgeS ? "ONCHAIN_HEAD_STALE" : null;
    const graceS = cfg.maxStaleGraceS ?? 60n;
    const atBlock = quotesAt(block.timestampS);
    for (const { key, feedAddress, f, asset, params } of wanted) {
      const r = read.rounds.get(key);
      const q = Object.hasOwn(atBlock, asset) ? atBlock[asset] : null;
      let why = headWhy ?? (r.ok ? null : r.reason) ?? hermesProblem(q, block.timestampS, pcNowS, b);
      if (!why && f.decimals !== undefined && f.decimals !== r.decimals) why = "DECIMALS_MISMATCH";
      if (!why && r.round.updatedAt > block.timestampS) why = "ONCHAIN_ROUND_FUTURE";
      if (!why && block.timestampS - r.round.updatedAt > params.heartbeatS + graceS) why = "ONCHAIN_ROUND_STALE";
      if (why) { refuse(key, why); continue; }
      const { roundId, answer, updatedAt, answeredInRound } = r.round;
      byOpportunity[key] = guardExclusiveResult({
        oracle: {
          chainlink: { roundId, answer, updatedAt, answeredInRound, decimals: r.decimals },
          pyth: { price: q.price, conf: q.conf, expo: q.expo, publishTime: q.publishTimeS },
          nowS: block.timestampS, ...params, maxStaleGraceS: graceS, maxPythAgeS: b.maxHermesLagS, maxConfidenceRatioBps: b.maxConfidenceRatioBps,
        },
        provenance: {
          chainlink: { source: "onchain_multicall3", chainId: cfg.chainId, feedAddress, blockNumber: block.number, blockHash: block.hash, blockTimestampS: block.timestampS, providers: read.providers },
          pyth: { source: String(stream.protocol ?? "pyth_hermes"), priceId: q.priceId ?? null, publishTimeS: q.publishTimeS, heldMs: q.heldMs ?? null },
        },
      }, "oracle", "ORACLE_EVIDENCE_RESULT_INVALID");
    }
    return out;
  };
}

/**
 * One read probe per DISTINCT provider (rpcProviderKey; a second URL of the same provider is dropped, it is not a
 * second witness), no retries, no failover: each probe answers for itself.
 */
export function oracleLagEvidenceProbes(urls = [], { fetchImpl = globalThis.fetch, clientFactory = makeRpc, timeoutMs = 2_000 } = {}) {
  const seen = new Set();
  const out = [];
  for (const url of urls) {
    const provider = rpcProviderKey(url) ?? String(url).toLowerCase();
    if (seen.has(provider)) continue;
    seen.add(provider);
    const client = clientFactory(url, { fetchImpl, retries: 0, timeoutMs });
    out.push({ provider, call: (m, p) => client.call(m, p) });
  }
  return out;
}

/**
 * The runner's live evidence source from its own config, or null when there is nothing to read (offline sample,
 * oracle-lag disabled, no feeds file or no RPC URL). `probes` overrides the per-URL clients (tests: mocked transport).
 */
export function liveOracleLagEvidenceFromConfig({ cfg, sample = false, fetchImpl, probes = null, refStream, now }) {
  if (sample || !cfg?.enabled || !cfg.feedsFile || !cfg.rpcUrls?.length) return null;
  return createLiveOracleLagEvidenceSource({ cfg, probes: probes ?? oracleLagEvidenceProbes(cfg.rpcUrls, { fetchImpl }), refStream, now });
}
