/**
 * RedStone Atom OEV solver client (Option A, docs/design/REDSTONE_OEV_COMPETITOR_SPEC.md) for contracts/ApexRedStoneAtomAdapter.sol.
 * Ships DISARMED: it signs and submits only with APEX_ATOM_OEV_LIVE_ARMED=1 AND APEX_MEV_V3_LIVE_ARMED=1, https/wss endpoints,
 * no GLOBAL_HALT or local HALT file, fresh balances, bond and operator gas above their floors, and owner-set bid caps (default 0).
 * The auctioneer wire format (field names, signed digest) is UNVERIFIED until RedStone solver onboarding (spec section 10); it
 * lives only in parseOpportunity / bidDigest / the submit payload. The sealed-executor calldata comes from an injected planner.
 * The wallet must be the adapter's operator key: operationData carries its signature over the adapter's atomDigest.
 * The bid rule (evalAtomBid) runs in the Rust N-API kernel atom_oev_nash_bid_and_felix_batch (rust/apex-napi, Wave 60 PR-B6)
 * when it loads with a matching contract; any input outside u128, a native refusal, APEX_NAPI_DISABLE=1, APEX_RUST_CORE=0 or
 * a missing addon falls back to evalAtomBidJs, the exact BigInt rule, which gives the same answer bit for bit.
 */
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { ethers } from "ethers";
import { ROOT, CHAIN_ID } from "../hyperevm_common.mjs";
import { armedUrlProblem } from "./v3_fast_rpc.mjs";
import { assertLaunchLockIntact, sealedKitPath } from "../verify_launch_lock.mjs";

/**
 * Wave 67 D3 (audit MEVBOT-5): the armed planner supplies executorCalldata and tokenRawPerHype, so it must be a file the
 * launch lock seals (hashed, verified at start); a path outside the seal, or none, is refused. null = acceptable.
 */
export function atomPlannerProblem(plannerModule, sealedPath = sealedKitPath) {
  if (!plannerModule || !String(plannerModule).trim()) return "ATOM_PLANNER_UNSET";
  return sealedPath(String(plannerModule)) ? null : "ATOM_PLANNER_NOT_SEALED: APEX_ATOM_PLANNER_MODULE must be a file mev_bot/launch_lock.json seals";
}

export const ATOM_STATE_DIR = path.join(ROOT, "state", "paper", "mev_bot_atom");
export const GLOBAL_HALT_FILE = path.join(ROOT, "state", "paper", "GLOBAL_HALT");   // fleet-wide kill switch (kill_status.py)
export const MEV_HALT_FILE = path.join(ROOT, "state", "paper", "mev_bot", "HALT");  // the v2.5 MEV kill switch stops this too
export const SEL_MORPHO_LIQ = ethers.id("executeMorphoLiquidation(address,(address,address,address,address,uint256),address,uint256,uint256,(uint256,(uint8,address,address,address,bool,uint160,bytes)[]))").slice(0, 10);
export const SEL_AAVE_LIQ = ethers.id("executeAaveLiquidation((uint8,address,address,address,address,address,uint256,uint256,(uint8,address,address,address,bool,uint160,bytes)[]))").slice(0, 10);
export const ATOM_LIQ_TUPLE = "tuple(address atomRelay, bytes atomUpdateCalldata, uint256 bidWei, bytes executorCalldata, address profitToken, uint256 minNetProfit, uint64 deadlineBlock, bytes32 bidId)";
const PAY_BID = new ethers.Interface(["function payBid(uint256 amount) payable"]);   // Atom executor bid hook (research G section 1.1)
const [BPS, E18, U64_MAX, ABI] = [10_000n, 10n ** 18n, (1n << 64n) - 1n, ethers.AbiCoder.defaultAbiCoder()];
const minB = (...xs) => xs.reduce((a, b) => (b < a ? b : a));

/** The Rust N-API bridge when it loaded with every contract matching, else null (the exact BigInt rule decides). */
async function loadAtomNative(env = process.env) {
  if (env.APEX_NAPI_DISABLE === "1" || env.APEX_RUST_CORE === "0") return { bridge: null, reason: "disabled (APEX_NAPI_DISABLE=1 or APEX_RUST_CORE=0)" };
  try {
    const m = await import("../../rust/apex-napi/index.mjs");
    const b = m.default;
    if (b?.nativeLoaded === true && b.stageLoaded === true) return { bridge: b, reason: "loaded" };
    return { bridge: null, reason: (b?.nativeLoaded ? b.stageLoadReason : b?.loadReason) ?? "rust/apex-napi did not load" };
  } catch {
    return { bridge: null, reason: "rust/apex-napi/index.mjs absent" };
  }
}
const ATOM_NATIVE = await loadAtomNative();

/** Which engine decides evalAtomBid in this process ("rust" or "js"), and why. Reports facts, decides nothing. */
export function atomKernelStatus() {
  return { engine: ATOM_NATIVE.bridge ? "rust" : "js", reason: ATOM_NATIVE.reason };
}

/** Armed endpoints must be https (wss for the feed) or loopback; the URL is never echoed (it may embed a key). */
export function validateArmedRpcUrl(url, { ws = false } = {}) {
  const problem = armedUrlProblem(url, { ws });
  if (problem) throw new Error(`armed ${ws ? "WSS" : "HTTPS"} endpoint refused: ${problem}`);
  return String(url).trim();
}

export function loadAtomConfig(env = process.env) {
  const big = (k, d, raw = String(env[k] ?? d).trim()) => {
    if (/^\d{1,40}$/.test(raw)) return BigInt(raw);
    throw new Error(`config ${k} must be a non-negative integer`);
  };
  const cfg = {
    armed: env.APEX_ATOM_OEV_LIVE_ARMED === "1" && env.APEX_MEV_V3_LIVE_ARMED === "1",
    shareFloorBps: big("APEX_ATOM_BID_SHARE_FLOOR_BPS", 7800), shareCeilBps: big("APEX_ATOM_BID_SHARE_CEIL_BPS", 8600),
    solvers: big("APEX_ATOM_EXPECTED_SOLVERS", 6), minNetWei: big("APEX_ATOM_MIN_NET_WEI", 10n ** 16n),
    perTxCapWei: big("APEX_ATOM_PER_TX_BID_CAP_WEI", 0), dailyCapWei: big("APEX_ATOM_DAILY_BID_CAP_WEI", 0),
    minBondWei: big("APEX_ATOM_MIN_BOND_WEI", 10n ** 17n), minGasWei: big("APEX_ATOM_MIN_GAS_WEI", 5n * 10n ** 16n),
    maxQuoteAgeMs: Number(big("APEX_ATOM_MAX_QUOTE_AGE_MS", 400)), maxBalanceAgeMs: Number(big("APEX_ATOM_MAX_BALANCE_AGE_MS", 15_000)),
  };
  if (!(cfg.shareFloorBps > 0n && cfg.shareFloorBps <= cfg.shareCeilBps && cfg.shareCeilBps < BPS)) throw new Error("config bid share band must satisfy 0 < floor <= ceil < 10000 bps");
  if (cfg.minNetWei <= 0n) throw new Error("config APEX_ATOM_MIN_NET_WEI must be > 0");
  if (!cfg.armed) return cfg;
  if (!ethers.isAddress(env.APEX_ATOM_ADAPTER_ADDRESS || "")) throw new Error("config APEX_ATOM_ADAPTER_ADDRESS is not an address");
  return {
    ...cfg, adapter: ethers.getAddress(env.APEX_ATOM_ADAPTER_ADDRESS), rpcUrl: validateArmedRpcUrl(env.APEX_HYPEREVM_RPC_URL),
    auctionWsUrl: validateArmedRpcUrl(env.APEX_ATOM_AUCTION_WS_URL, { ws: true }), bidUrl: validateArmedRpcUrl(env.APEX_ATOM_BID_URL),
  };
}

/**
 * Exact BigInt bid rule, all in HYPE wei. First-price sealed auction with N symmetric solvers: b = (N-1)/N of value,
 * clamped to [floor, ceil] (78-86% by default), then cut to the per-tx cap, the daily cap left and value - minNet. A cut
 * below the floor would not compete: no bid. A lost sealed bid burns nothing on chain and a won bundle that fails reverts
 * whole in the adapter (bid unpaid), so lostRevertBurnWei = 0. minNetProfit = ceil((bid + minNet) * tokenRawPerHype / 1e18).
 * Served by the Rust kernel when it can answer exactly (evalAtomBidNative); otherwise by evalAtomBidJs below.
 */
export function evalAtomBid(args, cfg) {
  return evalAtomBidNative(args, cfg) ?? evalAtomBidJs(args, cfg);
}

/**
 * The Rust N-API answer, or null whenever the exact BigInt rule must decide: no addon, a token price the rule refuses, a
 * config field that is not already a BigInt (the rule would throw on mixed types), any value outside u128, or any native
 * refusal (overflow, a band or minNet the config loader would reject). Never throws.
 */
export function evalAtomBidNative({ grossBonusWei, costWei = 0n, spentTodayWei = 0n, tokenRawPerHype = null }, cfg, bridge = ATOM_NATIVE.bridge) {
  if (!bridge) return null;
  try {
    if (!/^\d{1,78}$/.test(String(tokenRawPerHype ?? "")) || BigInt(tokenRawPerHype) <= 0n) return null;
    const keys = ["solvers", "shareFloorBps", "shareCeilBps", "perTxCapWei", "dailyCapWei", "minNetWei"];
    if (!keys.every((k) => typeof cfg?.[k] === "bigint")) return null;
    const atom = {
      gross_bonus_wei: BigInt(grossBonusWei), cost_wei: BigInt(costWei), spent_today_wei: BigInt(spentTodayWei), token_raw_per_hype: BigInt(tokenRawPerHype),
      solvers: cfg.solvers, share_floor_bps: cfg.shareFloorBps, share_ceil_bps: cfg.shareCeilBps, per_tx_bid_cap_wei: cfg.perTxCapWei,
      daily_cap_wei: cfg.dailyCapWei, min_profit_wei: cfg.minNetWei,
    };
    const r = bridge.atom_oev_nash_bid_and_felix_batch({ atom }).atom;
    if (!r.should_bid) return { bid: false, reason: r.reason, bidWei: 0n, netWei: 0n, shareBps: 0n, minNetProfit: 0n, lostRevertBurnWei: 0n };
    return { bid: true, reason: "OK", bidWei: r.bid_wei, netWei: r.expected_net_profit_wei, shareBps: r.share_bps, minNetProfit: r.min_net_profit_token_raw, lostRevertBurnWei: 0n };
  } catch {
    return null;
  }
}

/** The exact BigInt rule (the reference the Rust kernel is held to, bit for bit). */
export function evalAtomBidJs({ grossBonusWei, costWei = 0n, spentTodayWei = 0n, tokenRawPerHype = null }, cfg) {
  const no = (reason) => ({ bid: false, reason, bidWei: 0n, netWei: 0n, shareBps: 0n, minNetProfit: 0n, lostRevertBurnWei: 0n });
  if (!/^\d{1,78}$/.test(String(tokenRawPerHype ?? "")) || BigInt(tokenRawPerHype) <= 0n) return no("NO_TOKEN_PRICE");
  const value = BigInt(grossBonusWei) - BigInt(costWei);
  if (value <= 0n) return no("NO_VALUE");
  const nash = cfg.solvers > 1n ? (BPS * (cfg.solvers - 1n)) / cfg.solvers : cfg.shareFloorBps;
  const share = minB(cfg.shareCeilBps, nash > cfg.shareFloorBps ? nash : cfg.shareFloorBps);
  const floorWei = (value * cfg.shareFloorBps + BPS - 1n) / BPS, ceilWei = (value * cfg.shareCeilBps) / BPS;   // never under the floor share
  if (floorWei > ceilWei) return no("BAND_EMPTY");
  const target = minB(ceilWei, (value * share) / BPS > floorWei ? (value * share) / BPS : floorWei);
  const capLeft = minB(cfg.perTxCapWei, cfg.dailyCapWei > spentTodayWei ? cfg.dailyCapWei - spentTodayWei : 0n);
  const bidWei = minB(target, capLeft, value > cfg.minNetWei ? value - cfg.minNetWei : 0n);
  if (bidWei <= 0n || bidWei < floorWei) return no(bidWei === capLeft ? "CAP_BELOW_FLOOR" : "NET_BELOW_FLOOR");
  const netWei = value - bidWei;
  if (netWei < cfg.minNetWei || netWei <= 0n) return no("NET_BELOW_MIN");
  const minNetProfit = ((bidWei + cfg.minNetWei) * BigInt(tokenRawPerHype) + E18 - 1n) / E18;
  if (minNetProfit <= 0n) return no("ZERO_MIN_NET_PROFIT");
  return { bid: true, reason: "OK", bidWei, netWei, shareBps: (bidWei * BPS) / value, minNetProfit, lostRevertBurnWei: 0n };
}

/** A halt file counts as present unless stat says ENOENT: EACCES, EPERM, EBUSY or a bad path all fail closed. */
export function haltPresent(file, statSync = fs.statSync) {
  try { statSync(file); return true; } catch (e) { return e?.code !== "ENOENT"; }
}

/** Pre-sign gate; every missing or stale input fails closed. */
export function bidGate(cfg, status, { now = Date.now(), haltFiles = [GLOBAL_HALT_FILE, MEV_HALT_FILE] } = {}) {
  const no = (reason) => ({ ok: false, reason });
  if (!cfg.armed) return no("DISARMED");
  const halt = haltFiles.find((f) => haltPresent(f));
  if (halt) return no(`HALT_FILE_PRESENT: ${path.basename(path.dirname(halt))}/${path.basename(halt)}`);
  if (status.gasObservedAtMs == null || now - status.gasObservedAtMs > cfg.maxBalanceAgeMs) return no("BALANCES_STALE");
  if (status.bondBalanceWei == null || BigInt(status.bondBalanceWei) < cfg.minBondWei) return no("BOND_BELOW_FLOOR");
  if (status.operatorBalanceWei == null || BigInt(status.operatorBalanceWei) < cfg.minGasWei) return no("GAS_BELOW_FLOOR");
  return { ok: true, reason: "OK" };
}

/** UNVERIFIED wire shape: { auctionId, bidId (bytes32), grossBonusWei, deadlineBlock, atomRelay, publishedAtMs }. */
export function parseOpportunity(raw) {
  const o = typeof raw === "string" ? JSON.parse(raw) : raw;
  const ok = /^0x[0-9a-fA-F]{64}$/.test(String(o?.bidId)) && ethers.isAddress(String(o?.atomRelay)) && /^\d{1,78}$/.test(String(o?.grossBonusWei))
    && /^[1-9]\d{0,19}$/.test(String(o?.deadlineBlock)) && BigInt(o.deadlineBlock) <= U64_MAX && Number.isSafeInteger(o?.publishedAtMs)
    && /^[\w.:-]{1,128}$/.test(String(o?.auctionId ?? ""));
  if (!ok) throw new Error("malformed opportunity");
  return { ...o, auctionId: String(o.auctionId), grossBonusWei: BigInt(o.grossBonusWei), deadlineBlock: BigInt(o.deadlineBlock) };
}

/** The asset the sealed executor sweeps (Morpho loanToken / Aave debtAsset), mirroring the adapter's on-chain check. */
export function executorProfitToken(calldata) {
  try {
    const sel = calldata.slice(0, 10).toLowerCase();
    const pos = sel === SEL_MORPHO_LIQ ? 36 : sel === SEL_AAVE_LIQ ? 4 + Number(BigInt(ethers.dataSlice(calldata, 4, 36))) + 128 : -1;
    return pos < 0 ? null : ethers.getAddress(ethers.dataSlice(calldata, pos + 12, pos + 32));
  } catch { return null; }
}

/** The adapter's atomDigest(p) (the operator signs it EIP-191); must match contracts/ApexRedStoneAtomAdapter.sol byte for byte. */
export function adapterDigest(p, { chainId = CHAIN_ID, adapter }) {
  return ethers.keccak256(ABI.encode(["uint256", "address", "address", "bytes32", "uint256", "bytes32", "address", "uint256", "uint64", "bytes32"],
    [chainId, adapter, p.atomRelay, ethers.keccak256(p.atomUpdateCalldata), p.bidWei, ethers.keccak256(p.executorCalldata), p.profitToken, p.minNetProfit, p.deadlineBlock, p.bidId]));
}

/** The signed commitment: bid, nonce (bidId) and callback (adapter + keccak(operationData)) on chain 999. */
export function bidDigest({ auctionId, bidId, bidWei, adapter, operationData, chainId = CHAIN_ID }) {
  return ethers.solidityPackedKeccak256(["uint256", "string", "bytes32", "uint256", "address", "bytes32"], [chainId, String(auctionId), bidId, bidWei, adapter, ethers.keccak256(operationData)]);
}

function writeJsonAtomic(file, doc) {   // fsync + rename: a crash leaves the old or the new file, never half of one
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const tmp = `${file}.${process.pid}.tmp`, fd = fs.openSync(tmp, "w");
  try { fs.writeSync(fd, JSON.stringify(doc, (_k, v) => (typeof v === "bigint" ? v.toString() : v), 2)); fs.fsyncSync(fd); } finally { fs.closeSync(fd); }
  fs.renameSync(tmp, file);
}

/** planner(opp) -> { executorCalldata, profitToken, tokenRawPerHype, costWei }; readBalances() -> { operatorWei, bondWei }. */
export function createAtomSolver({ cfg, wallet, planner, submitBid, readBalances, stateDir = ATOM_STATE_DIR, now = () => Date.now(), haltFiles, chainId = CHAIN_ID }) {
  const [journalFile, statusFile] = [path.join(stateDir, "atom_bid_journal.json"), path.join(stateDir, "atom_status.json")];
  const halts = haltFiles ?? [GLOBAL_HALT_FILE, MEV_HALT_FILE, path.join(stateDir, "HALT")];
  const day = () => Math.floor(now() / 86_400_000);
  let journal = fs.existsSync(journalFile) ? JSON.parse(fs.readFileSync(journalFile, "utf-8")) : { day: day(), spentWei: "0", bidIds: [] };
  const status = { mode: cfg.armed ? "LIVE_ARMED_ATOM_OEV" : "DISARMED", operatorBalanceWei: null, gas_balance_base_units: null, bondBalanceWei: null, gasAsset: "HYPE", gasObservedAtMs: null, lastDecision: null };
  const writeStatus = () => writeJsonAtomic(statusFile, { ...status, updatedAtMs: now() });
  const done = (reason, extra = {}) => ((status.lastDecision = { reason, atMs: now(), ...extra }), writeStatus(), { submitted: false, reason, ...extra });

  async function refreshBalances() {
    const b = await Promise.resolve().then(readBalances).catch(() => null);   // a failed read clears the balances: fail closed
    const gas = b ? BigInt(b.operatorWei).toString() : null;                   // exact base units for fleet_supervisor
    Object.assign(status, b ? { operatorBalanceWei: gas, gas_balance_base_units: gas, bondBalanceWei: BigInt(b.bondWei).toString(), gasObservedAtMs: now() }
      : { operatorBalanceWei: null, gas_balance_base_units: null, bondBalanceWei: null, gasObservedAtMs: null });
    writeStatus();
    return status;
  }

  async function handle(raw, receivedAtMs) {
    let opp;
    try { opp = parseOpportunity(raw); } catch { return done("MALFORMED"); }
    if (journal.day !== day()) journal = { day: day(), spentWei: "0", bidIds: journal.bidIds.slice(-512) };
    if (journal.bidIds.includes(opp.bidId)) return done("DUPLICATE_BID_ID");                  // lookup first, never resend
    if (!(receivedAtMs - opp.publishedAtMs <= cfg.maxQuoteAgeMs) || opp.publishedAtMs > receivedAtMs + 1_000) return done("STALE_QUOTE");
    const gate = bidGate(cfg, status, { now: now(), haltFiles: halts });
    if (!gate.ok) return done(gate.reason);
    if (typeof planner !== "function") return done("NO_PLANNER");
    const plan = await Promise.resolve().then(() => planner(opp)).catch(() => null);
    if (!plan) return done("NO_PLAN");                                                           // planner threw or found no route
    if (!ethers.isHexString(plan.executorCalldata) || !ethers.isAddress(String(plan.profitToken)) || plan.profitToken === ethers.ZeroAddress
      || executorProfitToken(plan.executorCalldata) !== ethers.getAddress(plan.profitToken)) return done("BAD_PLAN");
    if (now() - opp.publishedAtMs > cfg.maxQuoteAgeMs) return done("STALE_AFTER_PLAN");          // the planner took too long
    const gate2 = bidGate(cfg, status, { now: now(), haltFiles: halts });                          // HALT may have appeared meanwhile
    if (!gate2.ok) return done(gate2.reason);
    const ev = evalAtomBid({ grossBonusWei: opp.grossBonusWei, costWei: plan.costWei ?? 0n, spentTodayWei: BigInt(journal.spentWei), tokenRawPerHype: plan.tokenRawPerHype }, cfg);
    if (!ev.bid) return done(ev.reason);
    const p = { atomRelay: opp.atomRelay, atomUpdateCalldata: PAY_BID.encodeFunctionData("payBid", [ev.bidWei]), bidWei: ev.bidWei, executorCalldata: plan.executorCalldata,
      profitToken: plan.profitToken, minNetProfit: ev.minNetProfit, deadlineBlock: opp.deadlineBlock, bidId: opp.bidId };
    journal = { ...journal, spentWei: (BigInt(journal.spentWei) + ev.bidWei).toString(), bidIds: [...journal.bidIds, opp.bidId] };
    writeJsonAtomic(journalFile, journal);                                                      // durable before submit
    try {
      const operatorSig = await wallet.signMessage(ethers.getBytes(adapterDigest(p, { chainId, adapter: cfg.adapter })));
      const operationData = ABI.encode([ATOM_LIQ_TUPLE, "bytes"], [p, operatorSig]);
      const signature = await wallet.signMessage(ethers.getBytes(bidDigest({ auctionId: opp.auctionId, bidId: opp.bidId, bidWei: ev.bidWei, adapter: cfg.adapter, operationData })));
      await submitBid({ auctionId: String(opp.auctionId), bidId: opp.bidId, bidAmount: ev.bidWei.toString(), operationCallback: cfg.adapter, operationData, signature });
    } catch {
      return done("SUBMIT_FAILED_JOURNALED", { bidId: opp.bidId });                            // counted as spent; never resent
    }
    status.lastDecision = { reason: "SUBMITTED", atMs: now(), bidId: opp.bidId, bidWei: ev.bidWei, shareBps: ev.shareBps };
    writeStatus();
    return { ...ev, submitted: true, reason: "SUBMITTED" };
  }

  let queue = Promise.resolve();   // one opportunity at a time: the duplicate check and the daily spend never race
  const onOpportunity = (raw, receivedAtMs = now()) => {
    const next = queue.then(() => handle(raw, receivedAtMs));
    queue = next.catch(() => {});
    return next;
  };
  writeStatus();
  return { onOpportunity, refreshBalances, status, journal: () => journal, statusFile, journalFile, haltFiles: halts };
}

/** HTTPS bid submission (bearer API key, never logged). */
export const httpsBidSubmitter = (url, { apiKey = "", fetchImpl = globalThis.fetch, timeoutMs = 300 } = {}) => async (payload) => {
  const headers = { "content-type": "application/json", ...(apiKey ? { authorization: `Bearer ${apiKey}` } : {}) };
  const r = await fetchImpl(url, { method: "POST", headers, body: JSON.stringify(payload), signal: AbortSignal.timeout(timeoutMs) });
  if (!r.ok) throw new Error(`bid rejected: HTTP ${r.status}`);
  return r;
};

/** WSS auction feed with a fixed 1 s reconnect; every frame goes to onMessage(text, receivedAtMs). */
export function subscribeAuctionFeed(url, onMessage, { WebSocketImpl = globalThis.WebSocket, apiKey = "", now = () => Date.now(), log = console.error } = {}) {
  let [ws, stopped] = [null, false];
  const open = () => {
    ws = new WebSocketImpl(url);
    ws.onopen = () => ws.send(JSON.stringify({ type: "subscribe", chainId: CHAIN_ID, ...(apiKey ? { apiKey } : {}) }));
    ws.onmessage = (ev) => Promise.resolve(onMessage(String(ev.data), now())).catch((e) => log(`atom: opportunity error ${e?.message ?? e}`));
    ws.onclose = () => { if (!stopped) setTimeout(open, 1_000); };
  };
  open();
  return { stop: () => { stopped = true; ws?.close(); } };
}

/** CLI. Disarmed: writes the status file, exits 0. Armed: needs APEX_ATOM_SOLVER_KEY, APEX_ATOM_PLANNER_MODULE, APEX_ATOM_BOND_CONTRACT. */
if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const env = process.env, cfg = loadAtomConfig(env), apiKey = env.APEX_ATOM_API_KEY || "";
  if (!cfg.armed) {
    createAtomSolver({ cfg, wallet: null, readBalances: async () => { throw new Error("disarmed"); }, submitBid: async () => {} });
    console.log(JSON.stringify({ mode: "DISARMED", stateDir: ATOM_STATE_DIR }));
  } else {
    if (!env.APEX_ATOM_SOLVER_KEY || !env.APEX_ATOM_PLANNER_MODULE || !ethers.isAddress(env.APEX_ATOM_BOND_CONTRACT || "")) throw new Error("armed: APEX_ATOM_SOLVER_KEY, APEX_ATOM_PLANNER_MODULE and APEX_ATOM_BOND_CONTRACT are required");
    assertLaunchLockIntact({ requireArtifact: false });                // MEVBOT-5: the armed path checks the seal (v3 + Atom covered)
    const plannerProblem = atomPlannerProblem(env.APEX_ATOM_PLANNER_MODULE);
    if (plannerProblem) throw new Error(`armed: ${plannerProblem}`);
    const provider = new ethers.JsonRpcProvider(cfg.rpcUrl, CHAIN_ID, { staticNetwork: true });
    const wallet = new ethers.Wallet(env.APEX_ATOM_SOLVER_KEY, provider);
    const bondView = env.APEX_ATOM_BOND_VIEW || "deposits";   // UNVERIFIED Atom deposit getter; a failing read fails closed
    const bond = new ethers.Contract(env.APEX_ATOM_BOND_CONTRACT, [`function ${bondView}(address) view returns (uint256)`], provider);
    const { planner } = await import(pathToFileURL(path.resolve(env.APEX_ATOM_PLANNER_MODULE)).href);
    const solver = createAtomSolver({
      cfg, wallet, planner, submitBid: httpsBidSubmitter(cfg.bidUrl, { apiKey }),
      readBalances: async () => ({ operatorWei: await provider.getBalance(wallet.address), bondWei: await bond[bondView](wallet.address) }),
    });
    await solver.refreshBalances().then(() => setInterval(() => solver.refreshBalances(), 3_000));
    subscribeAuctionFeed(cfg.auctionWsUrl, (text, at) => solver.onOpportunity(text, at), { apiKey });
  }
}
