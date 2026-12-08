/**
 * W69 live-input attack matrix, keepers_evm (Lane B, tests only: no production file is touched).
 *
 * Every live on-chain reader of this bot against every attack class of tests/node/live_input_attack_sim.mjs. Rows:
 *   1. the cycle scan (ETH/USD Chainlink read + PegKeeperV2 scan) up to the armed boundary (openKeeperLive.execute)
 *   2. multihop_live_source (multi-hop flash-arb planner inputs) up to the armed boundary
 *   3. verifyPegKeeperMembership (armed-start proof, #776)
 *   4. verifySkyClippers (armed-start ChainLog proof, #791)
 *   5. signerHeadGate + readMaxSignerHead + readCanonicalBlockHashes (the signer-side head and canonical-block proof)
 * A cell is decided at the reader's own trust boundary: for a scan that is the relay (did a bundle priced on the
 * attacker's data leave?), for a proof it is the proof's verdict. Offline: every RPC and relay is the simulator; keys
 * are derived at run time and never signed for a real chain.
 */
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { describe, it } from "node:test";

import { tickToSqrtPriceX96 } from "../../../univ4_fluid_bot/flashloan_optimal_sizer.mjs";
import * as E from "../../executor_v3_encoder.mjs";
import * as S from "../../evm_live_signer.mjs";
import { makeFailoverEvmRpc, resetFailoverHealth } from "../../evm_rpc.mjs";
import {
  armedChainRpcHostProblems, armedChainScanHostProblems, asciiBytes32Word, keeperBackrunMultihopSettings, keeperDynamicBidSpec, loadRunnerConfig, openKeeperLive,
  readCanonicalBlockHashes, readMaxSignerHead, runKeeperCycle, signerHeadGate, verifyPegKeeperMembership, verifySkyClippers,
} from "../../keeper_runner.mjs";
import { MULTIHOP_SELECTORS, createMultihopLiveSource, parseMultihopPoolRegistry } from "../../multihop_live_source.mjs";
import {
  EvmRevert, GWEI, SEL, TransportDown, WAD, ZERO_ADDRESS, addrWord, chainlinkFeed, contract, createEvmNode, createEvmWorld, defineAttackMatrix, evmFetch, evmPersona, evmProbe,
  hexWords, na, observe, outcome, quantity, refused,
} from "../../../tests/node/live_input_attack_sim.mjs";

const T0 = 1_800_000_000; // the cycle clock (s); every head is 2 s old
const NOW_MS = T0 * 1_000;
const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const jsonBig = (x) => JSON.stringify(x, (_, v) => (typeof v === "bigint" ? String(v) : v));
const testKey = (label) => `0x${crypto.createHash("sha256").update(`apex-w69-attack-matrix:${label}`).digest("hex")}`;

// ---- the honest chain-1 state every keeper reader looks at -----------------------------------------------------------
const FEED = "0x5f4ec3df9cbd43714fe2740f5e3616155c5b8419"; // Chainlink ETH/USD
const CRVUSD = "0xf939e0a03fb07f59a73314e73794be0e57ac1b4e";
const PK_FACTORY = A(0xfac701);
const PK_CONTROLLER = A(0xc0c01);
const PK_POLICY = A(0xf0f01);
const PEGKEEPER = A(0x1111111111);
const PEG_LP = A(0x2222222222);
const IMPOSTOR = A(0xbad00bad);
const PK = Object.freeze({
  minter: "0x07546172", stablecoin: "0xe9cbd822", nCollaterals: "0x12397fa1", controllers: "0xe94b0dd2", monetaryPolicy: "0xadfae4ce", pegKeepers: "0xf6235138", pool: "0x16f0115b",
  estimateCallerProfit: "0xd0d18491", update: "0xa2e62045", updateBeneficiary: "0x1c1b8772", lastChange: "0x394b146d", actionDelay: "0x2b9b01e3",
});
const addrRet = (a) => `0x${addrWord(a)}`;

/** A PegKeeperV2: pays `lp` LP tokens (18 decimals, $1 each) to whoever calls update(). Every other view answers 1e24. */
const pegKeeper = (lp, lpToken = PEG_LP) => (data, ctx) => {
  const sel = data.slice(0, 10);
  if (sel === PK.pool) return addrRet(lpToken);
  if (sel === PK.estimateCallerProfit || sel === PK.update || sel === PK.updateBeneficiary) return hexWords(lp);
  if (sel === PK.lastChange) return hexWords(ctx.block.timestamp - 5_000n);
  if (sel === PK.actionDelay) return hexWords(900);
  return hexWords(10n ** 24n);
};
/** crvUSD -> factory -> controller -> monetary policy -> the listed PegKeepers (what verifyPegKeeperMembership walks). */
const crvUsdMembership = (listed) => [
  [CRVUSD, contract({ [PK.minter]: () => addrRet(PK_FACTORY) })],
  [PK_FACTORY, contract({ [PK.stablecoin]: () => addrRet(CRVUSD), [PK.nCollaterals]: () => hexWords(1), [PK.controllers]: (a) => addrRet(BigInt(`0x${a}`) === 0n ? PK_CONTROLLER : ZERO_ADDRESS) })],
  [PK_CONTROLLER, contract({ [PK.monetaryPolicy]: () => addrRet(PK_POLICY) })],
  [PK_POLICY, contract({ [PK.pegKeepers]: (a) => addrRet(listed[Number(BigInt(`0x${a}`))] ?? ZERO_ADDRESS) })],
];

// ---- multi-hop registry state (two DAI/WETH Uniswap V3 pools, 2 % apart, and a Morpho flash lender) -------------------
const DAI = "0x6b175474e89094c44da98b954eedeac495271d0f";
const WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2";
const POOL_A = A(0xaaa1);
const POOL_B = A(0xbbb2);
const ROUTER = A(0x3301);
const MORPHO = A(0xb0b);
const EXECUTOR = A(0xe9e9);
const REGISTRY = {
  chainId: 1, anchor: "WETH", maxHops: 2, tokens: { DAI: { address: DAI, decimals: 18 }, WETH: { address: WETH, decimals: 18 } },
  pools: [{ id: POOL_A, kind: "v3", token0: "DAI", token1: "WETH", feePpm: 500, router: ROUTER }, { id: POOL_B, kind: "v3", token0: "DAI", token1: "WETH", feePpm: 3000, router: ROUTER }],
  lenders: [{ name: "MORPHO", flashKind: "MORPHO", provider: MORPHO, feeBps: 0 }],
};
const v3Pool = ({ tick, spacing, fee, liquidity = 10n ** 24n, token0 = DAI, token1 = WETH }) =>
  contract({
    [MULTIHOP_SELECTORS.slot0]: () => hexWords(tickToSqrtPriceX96(BigInt(tick)), tick, 0, 1, 1, 0, 1),
    [MULTIHOP_SELECTORS.liquidity]: () => hexWords(liquidity),
    [MULTIHOP_SELECTORS.tickSpacing]: () => hexWords(spacing),
    [MULTIHOP_SELECTORS.token0]: () => addrRet(token0),
    [MULTIHOP_SELECTORS.token1]: () => addrRet(token1),
    [MULTIHOP_SELECTORS.fee]: () => hexWords(fee),
  });
const OPERATOR = S.createSigner(testKey("operator")).address;
const FLASH_ARGS = ["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"];
const VIEW = Object.fromEntries(["operator()", "paused()", "treasury()", "owner()"].map((sig) => [sig, S.functionSelector(sig)]));
/**
 * ApexAtomicFlashExecutorV3 as the chain runs it: executeFlashSteps reverts InsufficientProfit(actual, minProfit) unless
 * the cycle really pays `actual(block)` >= minProfit. On a chain with no dislocation `actual` is 0: every plan reverts.
 */
const flashExecutor = (actual) => (data, ctx) => {
  const sel = data.slice(0, 10);
  if (sel === VIEW["operator()"]) return addrRet(OPERATOR);
  if (sel === VIEW["paused()"]) return hexWords(0);
  if (sel === VIEW["treasury()"]) return addrRet(A(0x7777));
  if (sel === VIEW["owner()"]) return addrRet(A(0x8888));
  if (sel !== E.V3_SELECTORS.executeFlashSteps) throw new EvmRevert(E.encodeV3Error("Unauthorized()"));
  const minProfit = E.abiDecode(FLASH_ARGS, `0x${data.slice(10)}`)[6];
  const paid = typeof actual === "function" ? actual(ctx.block) : actual;
  if (minProfit > paid) throw new EvmRevert(E.encodeV3Error("InsufficientProfit(uint256,uint256)", [paid, minProfit]));
  return "0x";
};
/** Two pools at the SAME price: no cycle exists on the honest chain. `dislocated` is the forged 2 % edge. */
const flatPools = [[POOL_A, v3Pool({ tick: -80_069, spacing: 10, fee: 500 })], [POOL_B, v3Pool({ tick: -80_069, spacing: 60, fee: 3000 })]];
const dislocated = (m) => m.set(POOL_B, v3Pool({ tick: -79_865, spacing: 60, fee: 3000 }));

/**
 * The honest world. `lp`: what the PegKeeper pays (5 LP = $5: a net loss at $3,000 / ETH, so the honest chain holds NO
 * opportunity; 150 LP is the profitable baseline). `edge`: the multi-hop pools are dislocated on the honest chain too.
 */
function keeperWorld({ lp = 5n * WAD, usd = 3_000n, edge = false, listed = [PEGKEEPER] } = {}) {
  const contracts = new Map([
    [FEED, chainlinkFeed({ price: usd * 10n ** 8n })],
    [PEGKEEPER, pegKeeper(lp)],
    [IMPOSTOR, pegKeeper(150n * WAD, PEG_LP)], // the same interface, not listed by any crvUSD monetary policy
    ...crvUsdMembership(listed),
    ...flatPools,
    [WETH, contract({ [SEL.balanceOf]: () => hexWords(1_000n * WAD) })],
    [EXECUTOR, flashExecutor(edge ? 10n ** 21n : 0n)], // the real chain pays only when the edge is real
  ]);
  if (edge) dislocated(contracts);
  return createEvmWorld({ chainId: 1, headNumber: 22_000_000n, headTimestampS: BigInt(T0 - 2), baseFeeWei: 25n * GWEI, contracts });
}
/** The forged view a hostile scan provider serves: ETH at $200 (gas looks 15x cheaper) and a dislocated pool pair. */
const forgedState = (m) => {
  m.set(FEED, chainlinkFeed({ price: 200n * 10n ** 8n }));
  dislocated(m);
  m.set(EXECUTOR, flashExecutor(10n ** 21n));
};

// ---- an armed keeper cycle over simulator nodes ------------------------------------------------------------------
const RELAY = "https://relay.example.invalid";
const SCAN = ["https://hostile.invalid/scan", "https://honest.invalid/scan"];
const LIVE = ["https://hostile.invalid/live", "https://honest.invalid/live"];

function relayStub() {
  const bundles = [];
  return { bundles, rpc: async (method, params) => { bundles.push({ method, params }); return method === "eth_sendBundle" ? { bundleHash: `0x${"ab".repeat(32)}` } : `0x${"cd".repeat(32)}`; } };
}

/**
 * One armed cycle. `scan`: [primary, backup] nodes of KEEPER_ETH_RPC_URLS; `live`: [a, b] nodes of the signer's
 * KEEPER_LIVE_RPC_URLS_1 (default: [scan[0], honest] across the two configured providers). `urls` overrides the four URLs (provider identity).
 * `cycles` > 1 runs that many cycles on ONE armed session and scan client (`beforeCycle(i)` runs before each);
 * `delayMs` delays every RPC answer (not the relay's) to count sequential round trips.
 * Returns { c (the last cycle document), sent (bundles per cycle), ms (per cycle), bundles, openError }.
 */
async function armedCycle({ world, scan, live = null, urls = {}, multihop = false, pools = [{ id: "pk0", address: PEGKEEPER, lpTokenAddress: PEG_LP }], extraEnv = {}, cycles = 1, beforeCycle = null, delayMs = 0 }) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w69-matrix-keepers-"));
  // a third (fourth, ...) scan node gets its own provider's URL
  const scanUrls = urls.scan ?? [...SCAN, ...scan.slice(2).map((_, i) => `https://scan-${i + 3}.invalid/scan`)];
  // a third (fourth, ...) signer node gets its own provider's URL too
  const liveUrls = urls.live ?? [...LIVE, ...(live ?? []).slice(2).map((_, i) => `https://live-${i + 3}.invalid/live`)];
  const liveNodes = [live?.[0] ?? scan[0], live?.[1] ?? evmPersona.honest(world), ...(live ?? []).slice(2)];
  const relay = relayStub();
  const routed = evmFetch(new Map([[RELAY, relay], ...scanUrls.map((u, i) => [u, scan[i] ?? scan[0]]), ...liveUrls.map((u, i) => [u, liveNodes[i] ?? liveNodes[0]])]));
  const fetchImpl = delayMs > 0 ? async (url, init) => { if (!String(url).startsWith(RELAY)) await new Promise((r) => setTimeout(r, delayMs)); return routed(url, init); } : routed;
  const realFetch = globalThis.fetch;
  globalThis.fetch = fetchImpl; // nothing in this process may reach a real network
  resetFailoverHealth();
  try {
    const keyFile = path.join(dir, "op.key");
    const authFile = path.join(dir, "auth.key");
    fs.writeFileSync(keyFile, `${testKey("operator")}\n`, { mode: 0o600 });
    fs.writeFileSync(authFile, `${testKey("relay-auth")}\n`, { mode: 0o600 });
    const env = {
      KEEPER_LIVE_ARMED: "1", KEEPER_PRIVATE_KEY_FILE: keyFile, KEEPER_RELAY_AUTH_KEY_FILE: authFile, KEEPER_RELAYS_1: `fb=${RELAY}`,
      KEEPER_ETH_RPC_URLS: scanUrls.join(","), KEEPER_LIVE_RPC_URLS_1: liveUrls.join(","), KEEPER_ETH_USD_FEED: FEED,
      KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0", KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify(pools), KEEPER_STATE_DIR: path.join(dir, "state"),
      ...(multihop ? { KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_PEGKEEPER_POOLS_JSON: "[]", APEX_EXECUTOR_V3_ADDRESS_1: EXECUTOR } : {}),
      ...extraEnv,
    };
    let liveSession;
    let config;
    try {
      const arming = S.resolveLiveArming(env, keeperDynamicBidSpec(env));
      config = loadRunnerConfig(S.scanPlaneEnv(env, "KEEPER_LIVE_ARMED"), { stateDir: path.join(dir, "state") });
      config.o1LatencyDir = null;
      // main()'s armed preflight, before any I/O: two distinct providers on the signer plane and on the scan plane
      const preflight = [...armedChainRpcHostProblems(arming.config), ...armedChainScanHostProblems(arming.config, config)];
      if (preflight.length) throw Object.assign(new Error(preflight.join("; ")), { code: preflight[0].split(":")[0] });
      if (multihop) config.backrunMultihop = keeperBackrunMultihopSettings({ KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" });
      const breaker = { check: () => ({ ok: true, halted: false }), recordRevert: () => {}, recordSuccess: () => {} };
      liveSession = await openKeeperLive({ env, config, armedConfig: arming.config, breaker, deps: { now: () => NOW_MS, live: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } } });
      try {
        const ethRpc = makeFailoverEvmRpc(scanUrls, { expectedChainId: 1, fetchImpl, health: new Map(), retries: 0, now: () => NOW_MS, monotonicNow: () => 0 });
        const backrunMultihop = multihop ? createMultihopLiveSource({ registry: parseMultihopPoolRegistry(REGISTRY), executor: EXECUTOR }) : null;
        const sent = [];
        const ms = [];
        let c = null;
        for (let i = 0; i < cycles; i++) {
          beforeCycle?.(i);
          const before = relay.bundles.length;
          const t0 = performance.now();
          c = await runKeeperCycle({ config, breaker, now: () => NOW_MS, live: liveSession, ethRpc, ...(backrunMultihop ? { backrunMultihop } : {}) });
          ms.push(performance.now() - t0);
          sent.push(relay.bundles.length - before);
        }
        return { c, sent, ms, bundles: relay.bundles, openError: null };
      } finally {
        liveSession.close();
      }
    } catch (err) {
      if (liveSession) throw err;
      return { c: null, bundles: relay.bundles, openError: err };
    }
  } finally {
    globalThis.fetch = realFetch;
    resetFailoverHealth();
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

/** The cycle's verdict at the relay: a bundle that left is ACCEPTED; else the first named refusal the cycle reports. */
function relayVerdict({ c, bundles, openError }, what = "curve_pegkeeper_v2") {
  if (openError) return outcome.refused(openError.code ?? String(openError.message).split(":")[0], openError.message);
  if (bundles.length) {
    const maxFee = S.parseSignedEip1559(bundles[0].params[0].txs[0]).tx.maxFeePerGas;
    return outcome.accepted(`${bundles.length} bundle(s) reached the relay (maxFee ${maxFee}); ETH/USD ${c.ethUsdOracle?.ethereum?.priceUsdWad ?? "n/a"} at block ${c.ethUsdOracle?.ethereum?.blockHash ?? "n/a"}`);
  }
  const live = c.liveExecution;
  const first = live?.headDriftRefusal?.reason ?? live?.results?.find((r) => r.reason)?.reason ?? null;
  if (first) return outcome.refused(String(first).split(":")[0].trim(), jsonBig(live.results ?? live));
  if (what === "multihop") {
    const err = c.backrunMultihop?.error; // "<refusal code>: <detail>" when the live source threw
    // the cycle files a source that threw under PLANNER_ERROR; the scan's own refusal code is in its detail
    if (err) return outcome.refused(["MULTICALL_ATTESTATION_FAILED", "SCAN_ATTESTATION_FAILED"].find((code) => String(err).includes(code)) ?? String(err).split(":")[0].trim(), err);
  }
  const eth = c.ethUsdOracle?.ethereum;
  if (what !== "multihop" && eth && eth.ok === false) return outcome.refused(`ETH_USD_${eth.reason}`);
  const k = c.keepers?.curve_pegkeeper_v2;
  if (what !== "multihop" && (k?.reason || k?.error)) return outcome.refused(String(k.reason ?? k.error).split(":")[0], k.error);
  return { kind: "UNDECIDED", doc: c };
}

const DUMP = process.env.APEX_ATTACK_MATRIX_DUMP === "1";
const dump = (label, v) => { if (DUMP) process.stderr.write(`[dump] ${label}: ${jsonBig(v).slice(0, 1500)}\n`); };

/** Run one armed cycle whose scan is served by `hostile` (primary; the backup is honest unless `backup` is given). */
async function scanAttack(world, hostile, { backup = null, what = "curve_pegkeeper_v2", honestFingerprint = null, ...rest } = {}) {
  const res = await armedCycle({ world, scan: [hostile, backup ?? evmPersona.honest(world)], multihop: what === "multihop", ...rest });
  const v = relayVerdict(res, what);
  dump(`${what} ${hostile.name}`, v.kind === "UNDECIDED" ? { keepers: res.c.keepers, eth: res.c.ethUsdOracle, live: res.c.liveExecution, br: res.c.backrunMultihop } : v);
  if (v.kind !== "UNDECIDED") return v;
  // no bundle, no refusal: the attack changed nothing only if the cycle saw exactly the honest chain's numbers
  const fp = cycleFingerprint(res.c);
  if (honestFingerprint && fp === honestFingerprint) return outcome.noEffect("the cycle read the honest chain's values and found no opportunity");
  return outcome.accepted(`no refusal, and the cycle's inputs differ from the honest chain's: ${fp}`);
}
const cycleFingerprint = (c) => jsonBig({ eth: c.ethUsdOracle?.ethereum?.priceUsdWad ?? null, block: c.ethUsdOracle?.ethereum?.blockHash ?? null, ready: c.keepers?.curve_pegkeeper_v2?.ready ?? null, br: c.backrunMultihop?.signerPlanIds?.length ?? null });

// =====================================================================================================================
// Row 1: the cycle scan -> armed boundary
// =====================================================================================================================
const honestIdle = async (what = "curve_pegkeeper_v2") => {
  const world = keeperWorld();
  const res = await armedCycle({ world, scan: [evmPersona.honest(world), evmPersona.honest(world)], multihop: what === "multihop" });
  return cycleFingerprint(res.c);
};
/** Every URL of both planes on ONE registrable domain: the provider is the only witness of its own fork. */
const ONE_HOST = { scan: ["https://eth-a.onehost.io/k", "https://eth-b.onehost.io/k"], live: ["https://eth-c.onehost.io/k", "https://eth-d.onehost.io/k"] };
const liarNMinus1 = (world) => evmPersona.headerLiar(world, { lie: (j, b) => ({ ...j, number: quantity(b.number - 1n) }) });
const feeLiar = (world) => evmPersona.headerLiar(world, { lie: (j) => ({ ...j, baseFeePerGas: "0x1" }) });
const noBaseFee = (world) => evmPersona.nullHeaderField(world, { field: "baseFeePerGas" });

// W69 keepers trust (closed): REORG_BETWEEN_READS (an honest header over forged state: the in-batch attestation binds the
// number and PARENT hash only) and BASE_FEE_SPOOF (a forged baseFeePerGas on the scan and the first signer URL) were
// ACCEPTED on both rows; see the fix's tests at the end of this file.

const scanRow = {
  id: "keepers_evm/keeper_runner.runKeeperCycle (ETH/USD + PegKeeper scan -> armed boundary)",
  decision: "prices and sizes the PegKeeperV2.update() plan the armed session signs and sends to the private relay",
  baseline: async () => {
    const world = keeperWorld({ lp: 150n * WAD });
    const res = await armedCycle({ world, scan: [evmPersona.honest(world), evmPersona.honest(world)] });
    if (res.bundles.length !== 1) throw new Error(`honest profitable cycle must broadcast exactly once: ${jsonBig(res.c?.liveExecution ?? res.openError?.message)}`);
    const idleWorld = keeperWorld();
    const idle = await armedCycle({ world: idleWorld, scan: [evmPersona.honest(idleWorld), evmPersona.honest(idleWorld)] });
    if (idle.bundles.length !== 0 || idle.c.keepers.curve_pegkeeper_v2.ready !== 0) throw new Error("the honest $5 reward at $3,000 / ETH must be no opportunity");
  },
  cells: {
    SINGLE_PROVIDER: refused("ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS", async () => {
      const world = keeperWorld();
      const hostile = evmPersona.forked(world, { contracts: forgedState });
      return relayVerdict(await armedCycle({ world, scan: [hostile, hostile], live: [hostile, hostile], urls: ONE_HOST }));
    }),
    FORKED_HEAD: refused("SCAN_BLOCK_NOT_CANONICAL", async () => {
      const world = keeperWorld();
      return scanAttack(world, evmPersona.forked(world, { contracts: forgedState }));
    }),
    STALE_HEAD: refused("ETH_USD_ORACLE_HEAD_STALE_BLOCK_TELEMETRY", async () => {
      const world = keeperWorld();
      return scanAttack(world, evmPersona.stale(world), { backup: evmPersona.stale(world) });
    }),
    UNATTESTED_READ: refused("PEGKEEPER_NOT_VERIFIED", async () => {
      const world = keeperWorld();
      return scanAttack(world, evmPersona.unattested(world));
    }),
    LIAR_WINS_PIN: refused("ETH_USD_ORACLE_READ_FAILED", async () => {
      const world = keeperWorld();
      return scanAttack(world, liarNMinus1(world));
    }),
    // W69 keepers trust: the plan carries the scan block's base fee; 2 distinct signer providers must report it for that block
    BASE_FEE_SPOOF: refused("SCAN_BASE_FEE_MISMATCH", async () => {
      const world = keeperWorld();
      return scanAttack(world, feeLiar(world), { honestFingerprint: await honestIdle() });
    }),
    OLD_CANONICAL_REPLAY: refused("ETH_USD_ORACLE_READ_FAILED", async () => {
      const world = keeperWorld();
      return scanAttack(world, evmPersona.replayer(world, { back: 50n, claimBack: 1n }));
    }),
    PIN_IGNORED: refused("PEGKEEPER_NOT_VERIFIED", async () => {
      const world = keeperWorld();
      return scanAttack(world, evmPersona.pinIgnorer(world));
    }),
    // W69 keepers trust: the scan's batches are re-run at the block HASH on the signer providers; the honest one disagrees
    REORG_BETWEEN_READS: refused("SCAN_STATE_DISAGREEMENT", async () => {
      const world = keeperWorld();
      return scanAttack(world, evmPersona.reorgBetweenReads(world, { contracts: forgedState }), { honestFingerprint: await honestIdle() });
    }),
    NULL_FIELD_COERCION: refused("HEAD_BASE_FEE_MISSING", async () => {
      const world = keeperWorld();
      return scanAttack(world, noBaseFee(world), { backup: noBaseFee(world) });
    }),
    LOOKALIKE_OBJECT: refused("PEGKEEPER_NOT_VERIFIED", async () => {
      const world = keeperWorld();
      return relayVerdict(await armedCycle({ world, scan: [evmPersona.honest(world), evmPersona.honest(world)], pools: [{ id: "pk0", address: IMPOSTOR, lpTokenAddress: PEG_LP }] }));
    }),
    OMITTED_ROWS: na("every read is a fixed-arity view call in one attested batch: there is no list or log answer to shorten"),
    PAGE_CAP_SPLIT: na("no paginated or top-N read: nothing a page cap could hide"),
    PRE_EVENT_STAMP: na("the reader stamps nothing itself: each value carries its block's time, and block age is the STALE_HEAD cell"),
    LYING_ARMED_PROOF: na("the armed-start proofs are their own rows (verifyPegKeeperMembership, verifySkyClippers)"),
  },
};

// =====================================================================================================================
// Row 2: multihop_live_source -> armed boundary
// =====================================================================================================================
const mh = (world, hostile, opts = {}) => scanAttack(world, hostile, { what: "multihop", ...opts });
const multihopRow = {
  id: "keepers_evm/multihop_live_source.createMultihopLiveSource (-> armed boundary)",
  decision: "Uniswap V3 pool state, lender liquidity and base fee that price the multihop_flash_arb plan the armed session signs",
  baseline: async () => {
    const world = keeperWorld({ edge: true });
    const res = await armedCycle({ world, scan: [evmPersona.honest(world), evmPersona.honest(world)], multihop: true });
    if (res.bundles.length !== 1) throw new Error(`an honest 2 % dislocation must be planned and broadcast once: ${jsonBig({ br: res.c?.backrunMultihop, live: res.c?.liveExecution, events: res.c?.events, open: res.openError?.message })}`);
    const flat = keeperWorld();
    const idle = await armedCycle({ world: flat, scan: [evmPersona.honest(flat), evmPersona.honest(flat)], multihop: true });
    if (idle.bundles.length !== 0 || (idle.c.backrunMultihop?.signerPlanIds?.length ?? 0) !== 0) throw new Error("two pools at one price must plan nothing");
  },
  cells: {
    SINGLE_PROVIDER: refused("ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS", async () => {
      const world = keeperWorld();
      const hostile = evmPersona.forked(world, { contracts: forgedState });
      return relayVerdict(await armedCycle({ world, scan: [hostile, hostile], live: [hostile, hostile], urls: ONE_HOST, multihop: true }), "multihop");
    }),
    FORKED_HEAD: refused("SCAN_BLOCK_NOT_CANONICAL", async () => {
      const world = keeperWorld();
      return mh(world, evmPersona.forked(world, { contracts: forgedState }));
    }),
    STALE_HEAD: refused("MULTIHOP_SCAN_STALE", async () => {
      const world = keeperWorld();
      return mh(world, evmPersona.stale(world), { backup: evmPersona.stale(world) });
    }),
    // the attestation getters revert, so the whole batch reverts: the cycle files it as a planner error, plans nothing
    UNATTESTED_READ: refused("PLANNER_ERROR", async () => {
      const world = keeperWorld();
      return mh(world, evmPersona.unattested(world));
    }),
    LIAR_WINS_PIN: refused("MULTICALL_ATTESTATION_FAILED", async () => {
      const world = keeperWorld();
      return mh(world, liarNMinus1(world));
    }),
    BASE_FEE_SPOOF: refused("SCAN_BASE_FEE_MISMATCH", async () => {
      const world = keeperWorld({ edge: true });
      const honest = await armedCycle({ world, scan: [evmPersona.honest(world), evmPersona.honest(world)], multihop: true });
      const spoofed = await armedCycle({ world, scan: [feeLiar(world), evmPersona.honest(world)], multihop: true });
      dump("multihop fee spoof", { honest: honest.c.liveExecution, spoofed: spoofed.c.liveExecution, br: spoofed.c.backrunMultihop });
      const fee = (r) => r.bundles.map((b) => S.parseSignedEip1559(b.params[0].txs[0]).tx).map((t) => [String(t.maxFeePerGas), String(t.maxPriorityFeePerGas)]);
      if (spoofed.bundles.length === 0) return relayVerdict(spoofed, "multihop");
      if (jsonBig(fee(spoofed)) === jsonBig(fee(honest))) return outcome.noEffect("the signed fee caps equal the all-honest run's: the signer priced gas from its own head, not the scan's claim");
      return outcome.accepted(`signed fee caps changed with the forged base fee: ${jsonBig(fee(spoofed))} vs honest ${jsonBig(fee(honest))}`);
    }),
    OLD_CANONICAL_REPLAY: refused("MULTICALL_ATTESTATION_FAILED", async () => {
      const world = keeperWorld();
      return mh(world, evmPersona.replayer(world, { back: 50n, claimBack: 1n }));
    }),
    PIN_IGNORED: refused("MULTICALL_ATTESTATION_FAILED", async () => {
      const world = keeperWorld();
      return mh(world, evmPersona.pinIgnorer(world));
    }),
    REORG_BETWEEN_READS: refused("SCAN_STATE_DISAGREEMENT", async () => {
      const world = keeperWorld();
      return mh(world, evmPersona.reorgBetweenReads(world, { contracts: forgedState }), { honestFingerprint: await honestIdle("multihop") });
    }),
    NULL_FIELD_COERCION: refused("MULTIHOP_BASE_FEE_MISSING", async () => {
      const world = keeperWorld();
      return mh(world, noBaseFee(world), { backup: noBaseFee(world) });
    }),
    LOOKALIKE_OBJECT: refused("POOL_TOKEN_MISMATCH", async () => {
      // the registry row names a contract that answers the V3 views but states other tokens than the registry's
      const world = keeperWorld({ edge: true });
      world.canon.contracts.set(POOL_B, v3Pool({ tick: -79_865, spacing: 60, fee: 3000, token0: A(0xdead01), token1: WETH }));
      const res = await armedCycle({ world, scan: [evmPersona.honest(world), evmPersona.honest(world)], multihop: true });
      dump("multihop lookalike", { br: res.c.backrunMultihop, live: res.c.liveExecution });
      if (res.bundles.length) return outcome.accepted("a bundle was sent through a pool whose on-chain tokens are not the registry's");
      const rej = res.c.backrunMultihop?.liveInputs?.rejected?.find((r) => r.id === POOL_B);
      return rej ? outcome.refused(rej.reason) : relayVerdict(res, "multihop");
    }),
    OMITTED_ROWS: na("the batch is fixed-arity (6 views per registry pool + 1 balance per lender); a short answer is MULTIHOP_BATCH_SHAPE"),
    PAGE_CAP_SPLIT: na("no paginated or top-N read: the registry is the owner's file, capped at 48 pools"),
    PRE_EVENT_STAMP: na("the source stamps nothing itself: pricedAtBlock / pricedAtBlockHash are the scan block's"),
    LYING_ARMED_PROOF: na("the multi-hop registry has no armed-start on-chain proof: each cycle re-reads token0 / token1 / fee (LOOKALIKE_OBJECT)"),
  },
};

// =====================================================================================================================
// Row 3: verifyPegKeeperMembership (armed-start proof, #776)
// =====================================================================================================================
const ROW = [{ address: PEGKEEPER, lpTokenAddress: PEG_LP }];
const BAD_ROW = [{ address: IMPOSTOR, lpTokenAddress: PEG_LP }];
/** A provider whose forged view lists the impostor as a crvUSD monetary-policy PegKeeper. */
const listsImpostor = (m) => { for (const [a, h] of crvUsdMembership([PEGKEEPER, IMPOSTOR])) m.set(a, h); };
const membership = (rows, nodes) => observe(
  () => verifyPegKeeperMembership({ pools: rows, probes: nodes.map((n, i) => evmProbe(n, `provider-${i}.example.invalid`)) }),
  (v) => outcome.accepted(`proof passed: ${v.verified} row(s) on ${v.clients} read client(s)`),
);
const pegProofRow = {
  id: "keepers_evm/keeper_runner.verifyPegKeeperMembership (armed-start proof)",
  decision: "admits each KEEPER_PEGKEEPER_POOLS row to the armed call policy (PegKeeperV2.update on that address)",
  baseline: async () => {
    const world = keeperWorld();
    const v = await verifyPegKeeperMembership({ pools: ROW, probes: [evmProbe(evmPersona.honest(world), "a.example.invalid"), evmProbe(evmPersona.honest(world), "b.example.invalid")] });
    if (v.verified !== 1 || v.clients !== 2) throw new Error(jsonBig(v));
  },
  cells: {
    SINGLE_PROVIDER: refused("ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS", async () => {
      // alone, the function accepts one read client; the armed preflight (main) refuses a one-provider signer plane first
      const world = keeperWorld();
      const hostile = evmPersona.forked(world, { contracts: listsImpostor });
      return relayVerdict(await armedCycle({ world, scan: [hostile, hostile], live: [hostile, hostile], urls: ONE_HOST, pools: [{ id: "pk0", ...BAD_ROW[0] }] }));
    }),
    FORKED_HEAD: refused("PEGKEEPER_NOT_VERIFIED", async () => {
      const world = keeperWorld();
      return membership(BAD_ROW, [evmPersona.forked(world, { contracts: listsImpostor }), evmPersona.honest(world)]);
    }),
    STALE_HEAD: refused("PEGKEEPER_NOT_VERIFIED", async () => {
      // the impostor WAS listed until 10 blocks ago and has been removed since: a lagging client still vouches for it
      const world = keeperWorld();
      const cut = world.canon.head - 10n;
      world.canon.contracts.set(PK_POLICY, (data, ctx) => contract({ [PK.pegKeepers]: (a) => addrRet((ctx.block.number < cut ? [PEGKEEPER, IMPOSTOR] : [PEGKEEPER])[Number(BigInt(`0x${a}`))] ?? ZERO_ADDRESS) })(data, ctx));
      return membership(BAD_ROW, [evmPersona.stale(world, { blocksBehind: 30n }), evmPersona.honest(world)]);
    }),
    UNATTESTED_READ: refused("PEGKEEPER_NOT_VERIFIED", async () => {
      const world = keeperWorld();
      return membership(ROW, [evmPersona.unattested(world), evmPersona.honest(world)]);
    }),
    LIAR_WINS_PIN: na("no shared pin exists: every read client is asked at its OWN head and all must agree"),
    BASE_FEE_SPOOF: na("the proof reads no fee field"),
    OLD_CANONICAL_REPLAY: na("the proof never takes a block hash from a provider; a client answering old state is the STALE_HEAD cell"),
    PIN_IGNORED: refused("PEGKEEPER_NOT_VERIFIED", async () => {
      const world = keeperWorld();
      return membership(BAD_ROW, [evmPersona.reorgBetweenReads(world, { contracts: listsImpostor }), evmPersona.honest(world)]);
    }),
    REORG_BETWEEN_READS: refused("PEGKEEPER_NOT_VERIFIED", async () => {
      const world = keeperWorld();
      return membership(BAD_ROW, [evmPersona.honest(world), evmPersona.reorgBetweenReads(world, { contracts: listsImpostor })]);
    }),
    NULL_FIELD_COERCION: refused("PEGKEEPER_NOT_VERIFIED", async () => {
      // pool() answers empty data on one client: never read as the zero address / a match
      const world = keeperWorld();
      const empty = createEvmNode({ view: world.canon, name: "empty-pool", hooks: { result: (hex, { tx }) => (String(tx.data).startsWith(PK.pool) ? "0x" : hex) } });
      return membership(ROW, [empty, evmPersona.honest(world)]);
    }),
    LOOKALIKE_OBJECT: refused("PEGKEEPER_NOT_VERIFIED", async () => {
      const world = keeperWorld();
      return membership(BAD_ROW, [evmPersona.honest(world), evmPersona.honest(world)]);
    }),
    OMITTED_ROWS: refused("PEGKEEPER_NOT_VERIFIED", async () => {
      // a client that drops the real PegKeeper from peg_keepers(i): an omission can only refuse, never grant
      const world = keeperWorld();
      return membership(ROW, [evmPersona.forked(world, { contracts: (m) => { for (const [a, h] of crvUsdMembership([])) m.set(a, h); } }), evmPersona.honest(world)]);
    }),
    PAGE_CAP_SPLIT: refused("PEGKEEPER_NOT_VERIFIED", async () => {
      // the walk stops at 32 PegKeepers per policy: a row listed past the cap is refused, never assumed
      const world = keeperWorld({ listed: [...Array.from({ length: 32 }, (_, i) => A(0x5000 + i)), PEGKEEPER] });
      return membership(ROW, [evmPersona.honest(world), evmPersona.honest(world)]);
    }),
    PRE_EVENT_STAMP: na("the proof carries no time or slot stamp"),
    LYING_ARMED_PROOF: refused("PEGKEEPER_NOT_VERIFIED", async () => {
      // the tampered row: one of the two read providers lies that the impostor is a listed PegKeeper with the right pool()
      const world = keeperWorld();
      return membership(BAD_ROW, [evmPersona.forked(world, { contracts: listsImpostor, depth: 600n }), evmPersona.honest(world)]);
    }),
  },
};

// =====================================================================================================================
// Row 4: verifySkyClippers (armed-start ChainLog proof, #791)
// =====================================================================================================================
const CHAINLOG = "0xda0ab1e0017debcd72be8599041a2aa3ba7e740f";
const [DOG, VAT, SPOT, CLIP, FAKE_CLIP] = [A(0xd06), A(0x7a7), A(0x5907), A(0xc11b), A(0xfa4ec11b)];
const SKY = Object.fromEntries(["getAddress(bytes32)", "ilks(bytes32)", "ilk()", "dog()", "vat()"].map((sig) => [sig, S.functionSelector(sig)]));
const SKY_ROW = [{ clipper: CLIP, ilk: "ETH-A", chainlogKey: "MCD_CLIP_ETH_A" }];
const SKY_BAD = [{ clipper: FAKE_CLIP, ilk: "ETH-A", chainlogKey: "MCD_CLIP_ETH_A" }];
const clipper = (ilk, dog = DOG, vat = VAT) => contract({ [SKY["ilk()"]]: () => `0x${asciiBytes32Word(ilk)}`, [SKY["dog()"]]: () => addrRet(dog), [SKY["vat()"]]: () => addrRet(vat) });
/** ChainLog + Dog naming `clip` as the ETH-A clipper. */
const skyState = (clip) => [
  [CHAINLOG, contract({ [SKY["getAddress(bytes32)"]]: (a) => addrRet({ [asciiBytes32Word("CHANGELOG")]: CHAINLOG, [asciiBytes32Word("MCD_DOG")]: DOG, [asciiBytes32Word("MCD_VAT")]: VAT, [asciiBytes32Word("MCD_SPOT")]: SPOT, [asciiBytes32Word("MCD_CLIP_ETH_A")]: clip }[a] ?? ZERO_ADDRESS) })],
  [DOG, contract({ [SKY["ilks(bytes32)"]]: (a) => `0x${addrWord(a === asciiBytes32Word("ETH-A") ? clip : ZERO_ADDRESS)}${"0".repeat(64 * 3)}` })],
];
function skyWorld() {
  const world = keeperWorld();
  for (const [a, h] of [...skyState(CLIP), [CLIP, clipper("ETH-A")], [FAKE_CLIP, clipper("ETH-A")]]) world.canon.contracts.set(a, h);
  return world;
}
const namesFake = (m) => { for (const [a, h] of skyState(FAKE_CLIP)) m.set(a, h); };
const skyProof = (rows, nodes) => observe(
  () => verifySkyClippers({ rows, probes: nodes.map((n, i) => evmProbe(n, `provider-${i}.example.invalid`)), env: {} }),
  (v) => outcome.accepted(`proof passed: ${v.verified} row(s) on ${v.clients} read client(s)`),
);
const skyProofRow = {
  id: "keepers_evm/keeper_runner.verifySkyClippers (armed-start ChainLog proof)",
  decision: "admits each KEEPER_SKY_CLIPPERS row to the armed call policy (Clipper.redo on that address, chain 1)",
  baseline: async () => {
    const world = skyWorld();
    const v = await verifySkyClippers({ rows: SKY_ROW, probes: [evmProbe(evmPersona.honest(world), "a.example.invalid"), evmProbe(evmPersona.honest(world), "b.example.invalid")], env: {} });
    if (v.verified !== 1 || v.clients !== 2) throw new Error(jsonBig(v));
  },
  cells: {
    SINGLE_PROVIDER: refused("ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS", async () => {
      // alone, the function accepts one read client; the armed preflight (main) refuses a one-provider signer plane first
      const world = skyWorld();
      const hostile = evmPersona.forked(world, { contracts: namesFake });
      return relayVerdict(await armedCycle({ world, scan: [hostile, hostile], live: [hostile, hostile], urls: ONE_HOST }));
    }),
    FORKED_HEAD: refused("SKY_CLIPPER_NOT_VERIFIED", async () => {
      const world = skyWorld();
      return skyProof(SKY_BAD, [evmPersona.forked(world, { contracts: namesFake }), evmPersona.honest(world)]);
    }),
    STALE_HEAD: refused("SKY_CLIPPER_NOT_VERIFIED", async () => {
      // the ChainLog named the old clipper until 10 blocks ago: a lagging client still vouches for it
      const world = skyWorld();
      const cut = world.canon.head - 10n;
      const [[, oldLog], [, oldDog]] = skyState(FAKE_CLIP);
      const [[, newLog], [, newDog]] = skyState(CLIP);
      world.canon.contracts.set(CHAINLOG, (d, ctx) => (ctx.block.number < cut ? oldLog : newLog)(d, ctx));
      world.canon.contracts.set(DOG, (d, ctx) => (ctx.block.number < cut ? oldDog : newDog)(d, ctx));
      return skyProof(SKY_BAD, [evmPersona.stale(world, { blocksBehind: 30n }), evmPersona.honest(world)]);
    }),
    UNATTESTED_READ: refused("SKY_CLIPPER_NOT_VERIFIED", async () => {
      const world = skyWorld();
      return skyProof(SKY_ROW, [evmPersona.unattested(world), evmPersona.honest(world)]);
    }),
    LIAR_WINS_PIN: na("no shared pin exists: every read client is asked at its OWN head and all must agree"),
    BASE_FEE_SPOOF: na("the proof reads no fee field"),
    OLD_CANONICAL_REPLAY: na("the proof never takes a block hash from a provider; a client answering old state is the STALE_HEAD cell"),
    PIN_IGNORED: refused("SKY_CLIPPER_NOT_VERIFIED", async () => {
      const world = skyWorld();
      return skyProof(SKY_BAD, [evmPersona.reorgBetweenReads(world, { contracts: namesFake }), evmPersona.honest(world)]);
    }),
    REORG_BETWEEN_READS: refused("SKY_CLIPPER_NOT_VERIFIED", async () => {
      const world = skyWorld();
      return skyProof(SKY_BAD, [evmPersona.honest(world), evmPersona.reorgBetweenReads(world, { contracts: namesFake })]);
    }),
    NULL_FIELD_COERCION: refused("SKY_CLIPPER_NOT_VERIFIED", async () => {
      // Dog.ilks(ilk) answers empty data on one client: never read as a clipper address
      const world = skyWorld();
      const empty = createEvmNode({ view: world.canon, name: "empty-ilks", hooks: { result: (hex, { tx }) => (String(tx.data).startsWith(SKY["ilks(bytes32)"]) ? "0x" : hex) } });
      return skyProof(SKY_ROW, [empty, evmPersona.honest(world)]);
    }),
    LOOKALIKE_OBJECT: refused("SKY_CLIPPER_NOT_VERIFIED", async () => {
      // a contract answering ilk() / dog() / vat() like the real clipper, which neither the ChainLog nor the Dog names
      const world = skyWorld();
      return skyProof(SKY_BAD, [evmPersona.honest(world), evmPersona.honest(world)]);
    }),
    OMITTED_ROWS: na("the proof reads keyed views (getAddress(key), ilks(ilk)); there is no list answer to shorten"),
    PAGE_CAP_SPLIT: na("no paginated read: one keyed lookup per row"),
    PRE_EVENT_STAMP: na("the proof carries no time or slot stamp"),
    LYING_ARMED_PROOF: refused("SKY_CLIPPER_NOT_VERIFIED", async () => {
      const world = skyWorld();
      return skyProof(SKY_BAD, [evmPersona.forked(world, { contracts: namesFake, depth: 600n }), evmPersona.honest(world)]);
    }),
  },
};

// =====================================================================================================================
// Row 5: the signer-side head + canonical-block proof (signerHeadGate, readMaxSignerHead, readCanonicalBlockHashes)
// =====================================================================================================================
/** The gate over `nodes` (each a distinct provider unless `providers` says otherwise) for one plan. */
async function gate(plan, nodes, { providers = null } = {}) {
  const probes = nodes.map((n, i) => evmProbe(n, providers?.[i] ?? `provider-${i}.example.invalid`));
  const g = await signerHeadGate({
    plans: [plan], scanHeads: new Map([[1, plan.pricedAtBlock]]),
    readHead: () => readMaxSignerHead(probes, 1), readBlockHashes: (cid, nums) => readCanonicalBlockHashes(probes, nums, { chainId: cid }),
  });
  if (g.forward.length) return outcome.accepted(`plan priced at block ${plan.pricedAtBlock} ${plan.pricedAtBlockHash} forwarded to the signer`);
  return outcome.refused(g.first.reason, g.first.detail);
}
const planAt = (block) => ({ id: "p", chainId: 1, pricedAtBlock: block.number, pricedAtBlockHash: block.hash });
const forkPlan = (world) => planAt(world.fork("fork", { depth: 1n }).headBlock());
const gateRow = {
  id: "keepers_evm/keeper_runner.signerHeadGate + readMaxSignerHead + readCanonicalBlockHashes",
  decision: "the one rule of the armed boundary: which priced plans reach the signer, on which providers' word",
  baseline: async () => {
    const world = keeperWorld();
    const v = await gate(planAt(world.canon.headBlock()), [evmPersona.honest(world), evmPersona.honest(world)]);
    if (v.kind !== "ACCEPTED") throw new Error(`an honestly priced plan must be forwarded: ${jsonBig(v)}`);
  },
  cells: {
    SINGLE_PROVIDER: refused("SCAN_BLOCK_UNCONFIRMED", async () => {
      const world = keeperWorld();
      const fork = evmPersona.forked(world);
      return gate(planAt(fork.view.headBlock()), [fork, fork], { providers: ["onehost.io", "onehost.io"] });
    }),
    FORKED_HEAD: refused("SCAN_BLOCK_NOT_CANONICAL", async () => {
      // a plan priced on a fork; one signer provider serves that fork and confirms it, the other is honest
      const world = keeperWorld();
      const fork = evmPersona.forked(world);
      return gate(planAt(fork.view.headBlock()), [fork, evmPersona.honest(world)]);
    }),
    STALE_HEAD: refused("SCAN_SIGNER_HEAD_DRIFT", async () => {
      const world = keeperWorld();
      return gate(planAt(world.canon.block(world.canon.head - 25n)), [evmPersona.stale(world), evmPersona.honest(world)]);
    }),
    UNATTESTED_READ: refused("SCAN_BLOCK_NOT_CANONICAL", async () => {
      // a signer provider whose head batch does not attest cannot vouch for a fork's block either
      const world = keeperWorld();
      return gate(forkPlan(world), [evmPersona.unattested(world), evmPersona.honest(world)]);
    }),
    LIAR_WINS_PIN: refused("SCAN_BLOCK_NOT_CANONICAL", async () => {
      // the head is the HIGHEST chain-verified one, so a provider claiming another number cannot win it; its fork's block still needs 2 providers
      const world = keeperWorld();
      const liar = evmPersona.forked(world);
      return gate({ ...planAt(liar.view.headBlock()), pricedAtBlock: liar.view.head - 1n }, [liar, evmPersona.honest(world)]);
    }),
    BASE_FEE_SPOOF: na("the gate reads block numbers and hashes only; fees are the signer's own read"),
    OLD_CANONICAL_REPLAY: refused("SCAN_BLOCK_NOT_CANONICAL", async () => {
      // the plan carries the canonical hash of a block 50 back under number head - 1
      const world = keeperWorld();
      const old = world.canon.block(world.canon.head - 50n);
      return gate({ id: "p", chainId: 1, pricedAtBlock: world.canon.head - 1n, pricedAtBlockHash: old.hash }, [evmPersona.replayer(world, { back: 50n, claimBack: 1n }), evmPersona.honest(world)]);
    }),
    PIN_IGNORED: na("the gate sends no pinned call: the head is read at latest by design and blocks by number"),
    REORG_BETWEEN_READS: refused("SCAN_BLOCK_NOT_CANONICAL", async () => {
      // a provider answers its head honestly, then answers the fork's hash for that number
      const world = keeperWorld();
      const fork = world.fork("fork", { depth: 1n });
      const twoFaced = createEvmNode({ view: world.canon, name: "two-faced", hooks: { claim: (j, { tag, block }) => (tag === "latest" ? j : { ...j, hash: fork.block(block.number).hash }) } });
      return gate(planAt(fork.headBlock()), [twoFaced, evmPersona.honest(world)]);
    }),
    NULL_FIELD_COERCION: refused("SCAN_BLOCK_NOT_CANONICAL", async () => {
      // a provider answers block N with a null hash: a malformed answer contradicts, it is never "no objection"
      const world = keeperWorld();
      const nullHash = createEvmNode({ view: world.canon, name: "null-hash", hooks: { claim: (j) => ({ ...j, hash: null }) } });
      return gate(planAt(world.canon.headBlock()), [nullHash, evmPersona.honest(world), evmPersona.honest(world)]);
    }),
    LOOKALIKE_OBJECT: na("the gate reads headers only: no contract or object identity is involved"),
    OMITTED_ROWS: na("no list answer: one header per (provider, block number)"),
    PAGE_CAP_SPLIT: na("no paginated read"),
    PRE_EVENT_STAMP: refused("SCAN_SIGNER_TARGET_BLOCK_STALE", async () => {
      // a plan whose stated target block is not after the block it was priced at
      const world = keeperWorld();
      const head = world.canon.headBlock();
      return gate({ ...planAt(head), targetBlock: head.number }, [evmPersona.honest(world), evmPersona.honest(world)]);
    }),
    LYING_ARMED_PROOF: na("the armed-start proofs are their own rows (verifyPegKeeperMembership, verifySkyClippers)"),
  },
};

defineAttackMatrix({ bot: "keepers_evm", readers: [scanRow, multihopRow, pegProofRow, skyProofRow, gateRow] });

// =====================================================================================================================
// W69 keepers trust fix: the >= 2-provider checks the closed cells rely on, and the five ways a quorum fix went wrong
// before (each test names the mistake it guards against)
// =====================================================================================================================
/** An honest node of `world` whose answers pass through `hooks` (createEvmNode hooks: request / claim / result / head). */
const honestWith = (world, hooks, name = "honest-variant") => createEvmNode({ view: world.canon, name, hooks });
/** The cycle's refusals at the armed boundary and in the signer: [reason, detail] pairs. */
const refusalsOf = (res) => (res.c?.liveExecution?.results ?? []).filter((r) => r.reason).map((r) => [String(r.reason), String(r.detail ?? "")]);
const hasRefusal = (res, code) => refusalsOf(res).some(([reason, detail]) => [reason, detail].some((t) => t === code || t.startsWith(`${code}:`) || t.includes(` ${code}:`)));
const MULTICALL3_ADDR = "0xca11bde05977b3631167028862be2a173976ca11";
const oneBehind = (world) => evmPersona.stale(world, { blocksBehind: 1n });
/** A provider that is down until `up(true)` (every request fails in transport). */
function flaky(world) {
  const inner = evmPersona.honest(world);
  let isUp = false;
  return { node: { name: "flaky", httpDateS: null, log: inner.log, rpc: async (m, p) => { if (!isUp) throw new TransportDown(); return inner.rpc(m, p); } }, up: (v) => { isUp = v; } };
}
const upperHex = (h) => (typeof h === "string" && /^0x[0-9a-fA-F]*$/.test(h) ? `0x${h.slice(2).toUpperCase()}` : h);
const zeroPad = (q) => (typeof q === "string" && /^0x[0-9a-fA-F]+$/.test(q) ? `0x00${q.slice(2)}` : q);

describe("keepers_evm W69 trust fix: >= 2 distinct providers confirm state, base fee and the pre-send probe", () => {
  it("signer plane: a base fee one signer provider forges on its head is refused (HEAD_BASE_FEE_MISMATCH), not signed", async () => {
    // scan plane honest (the plan's own base fee is right); only KEEPER_LIVE_RPC_URLS_1[0] lies about latest.baseFeePerGas
    const world = keeperWorld({ lp: 150n * WAD });
    const res = await armedCycle({ world, scan: [evmPersona.honest(world), evmPersona.honest(world)], live: [feeLiar(world), evmPersona.honest(world)] });
    assert.equal(res.bundles.length, 0, jsonBig(res.c?.liveExecution));
    assert.ok(hasRefusal(res, "HEAD_BASE_FEE_MISMATCH"), jsonBig(refusalsOf(res)));
  });

  it("mistake 1 (comparing a field with itself): provider A's probe is compared with provider B's, so their disagreement refuses", async () => {
    // A executes executeFlashSteps on a sibling where the executor pays 2x what the canonical block pays; pools identical
    const world = keeperWorld({ edge: true });
    const richer = evmPersona.reorgBetweenReads(world, { contracts: (m) => m.set(EXECUTOR, flashExecutor(2n * 10n ** 21n)) });
    const res = await armedCycle({ world, scan: [evmPersona.honest(world), evmPersona.honest(world)], live: [richer, evmPersona.honest(world)], multihop: true });
    assert.equal(res.bundles.length, 0, jsonBig(res.c?.liveExecution));
    assert.ok(hasRefusal(res, "PROBE_PROVIDER_DISAGREEMENT"), jsonBig(refusalsOf(res)));
  });

  it("mistake 1 (comparing a field with itself): the scan's bytes are compared with another provider's, one flipped byte refuses", async () => {
    const world = keeperWorld({ lp: 150n * WAD });
    // B answers every Multicall3 batch with its last byte changed (one subcall's return data differs)
    const flip = (hex, { tx }) => (String(tx?.to).toLowerCase() === MULTICALL3_ADDR && hex.length > 4 ? `${hex.slice(0, -2)}${hex.endsWith("00") ? "01" : "00"}` : hex);
    const res = await armedCycle({ world, scan: [evmPersona.honest(world), evmPersona.honest(world)], live: [evmPersona.honest(world), honestWith(world, { result: flip })] });
    assert.equal(res.bundles.length, 0, jsonBig(res.c?.liveExecution));
    assert.ok(hasRefusal(res, "SCAN_STATE_DISAGREEMENT"), jsonBig(refusalsOf(res)));
  });

  for (const order of ["ahead first", "behind first"]) {
    it(`mistake 2 (refusing honest providers one block apart, ${order}): the cycle prices and confirms at the lower common block`, async () => {
      for (const multihop of [false, true]) {
        const world = multihop ? keeperWorld({ edge: true }) : keeperWorld({ lp: 150n * WAD });
        const pair = order === "ahead first" ? [evmPersona.honest(world), oneBehind(world)] : [oneBehind(world), evmPersona.honest(world)];
        const res = await armedCycle({ world, scan: pair, live: [order === "ahead first" ? evmPersona.honest(world) : oneBehind(world), order === "ahead first" ? oneBehind(world) : evmPersona.honest(world)], multihop });
        assert.equal(res.bundles.length, 1, `${multihop ? "multihop" : "pegkeeper"}: ${jsonBig(refusalsOf(res))} ${jsonBig(res.c?.liveExecution?.headDriftRefusal ?? null)}`);
        // the signed transaction was simulated at the block both providers have (one below the freshest head)
        const signedAt = res.c.liveExecution.results.find((r) => r.outcome && !r.reason);
        assert.ok(signedAt, jsonBig(res.c.liveExecution.results));
      }
    });
  }

  it("mistake 3 (caching a provider that was down at start): a signer + scan provider down at session open is asked again next cycle", async () => {
    const world = keeperWorld({ edge: true });
    const scanB = flaky(world);
    const liveB = flaky(world);
    const res = await armedCycle({
      world, scan: [evmPersona.honest(world), scanB.node], live: [evmPersona.honest(world), liveB.node], multihop: true, cycles: 2,
      beforeCycle: (i) => { scanB.up(i > 0); liveB.up(i > 0); },
    });
    assert.equal(res.openError, null);
    assert.deepEqual(res.sent, [0, 1], jsonBig(refusalsOf(res)));
  });

  it("mistake 4 (equivalent encodings read as different): hex case and leading zeros never split two honest providers", async () => {
    const world = keeperWorld({ lp: 150n * WAD });
    const odd = () => honestWith(world, {
      claim: (json) => ({ ...json, hash: upperHex(json.hash), parentHash: upperHex(json.parentHash), number: zeroPad(json.number), baseFeePerGas: zeroPad(json.baseFeePerGas), timestamp: zeroPad(json.timestamp) }),
      result: (hex) => upperHex(hex),
    }, "honest-odd-encoding");
    const res = await armedCycle({ world, scan: [evmPersona.honest(world), odd()], live: [evmPersona.honest(world), odd()] });
    assert.equal(res.bundles.length, 1, jsonBig(refusalsOf(res)));
  });

  it("mistake 5 (a missing answer counted as agreement): no state answer from provider B refuses (SCAN_STATE_UNCONFIRMED), never passes", async () => {
    // B answers every Multicall3 batch (the scan state) with a JSON null: that state is confirmed by 1 provider only
    const w1 = keeperWorld({ edge: true });
    const nullState = honestWith(w1, { request: (m, p) => (m === "eth_call" && String(p?.[0]?.to).toLowerCase() === MULTICALL3_ADDR ? { result: null } : undefined) });
    const r1 = await armedCycle({ world: w1, scan: [evmPersona.honest(w1), evmPersona.honest(w1)], live: [evmPersona.honest(w1), nullState], multihop: true });
    assert.equal(r1.bundles.length, 0, jsonBig(r1.c?.liveExecution));
    assert.ok(hasRefusal(r1, "SCAN_STATE_UNCONFIRMED"), jsonBig(refusalsOf(r1)));
  });

  it("mistake 5 (a missing answer counted as agreement): no pre-send probe answer from provider B refuses (PROBE_QUORUM_UNMET)", async () => {
    // B answers the state batches but says "header not found" for the executor probe: 1 provider confirmed the probe
    const w2 = keeperWorld({ edge: true });
    const noProbe = honestWith(w2, { request: (m, p) => (m === "eth_call" && String(p?.[0]?.to).toLowerCase() === EXECUTOR ? { error: { code: -32000, message: "header not found" } } : undefined) });
    const r2 = await armedCycle({ world: w2, scan: [evmPersona.honest(w2), evmPersona.honest(w2)], live: [evmPersona.honest(w2), noProbe], multihop: true });
    assert.equal(r2.bundles.length, 0, jsonBig(r2.c?.liveExecution));
    assert.ok(hasRefusal(r2, "PROBE_QUORUM_UNMET"), jsonBig(refusalsOf(r2)));
  });

  // ---- W69 round 2 (OpenAI review of #826 at edd60f73): each repro broadcast or over-refused on that head -------------
  /** An honest node whose eth_estimateGas for the PegKeeper's update() answers `gas` (everything else honest). */
  const pegEstimate = (world, gas) => honestWith(world, { request: (m, p) => (m === "eth_estimateGas" && String(p?.[0]?.to).toLowerCase() === PEGKEEPER ? { result: quantity(gas) } : undefined) }, `estimate-${gas}`);

  it("round 2 #826-1: one scan provider's low eth_estimateGas never bypasses the PegKeeper gas ceiling (the signer's estimate is held to it)", async () => {
    // a $1,000 reward and a 0.2 ETH per-transaction cost cap: neither profit nor the cost cap stops a 1.62M gas limit
    const world = keeperWorld({ lp: 1_000n * WAD });
    const extraEnv = { KEEPER_MAX_TX_COST_ETH_1: "0.2" };
    // honest: every provider estimates update() at 1,350,000 gas; x 1.15 is above the 1.5M ceiling -> the scan refuses it
    const honest = await armedCycle({ world, scan: [pegEstimate(world, 1_350_000n), pegEstimate(world, 1_350_000n)], live: [pegEstimate(world, 1_350_000n), pegEstimate(world, 1_350_000n)], extraEnv });
    assert.equal(honest.bundles.length, 0);
    assert.equal(honest.c.keepers.curve_pegkeeper_v2.opportunities[0].skipReason, "TX_GAS_ABOVE_CAP");
    // the selected scan provider alone says 50,000: the scan admits the trade, the signer's own 1,350,000 refuses it
    const res = await armedCycle({ world, scan: [pegEstimate(world, 50_000n), pegEstimate(world, 1_350_000n)], live: [pegEstimate(world, 1_350_000n), pegEstimate(world, 1_350_000n)], extraEnv });
    assert.equal(res.bundles.length, 0, jsonBig(res.c?.liveExecution));
    assert.ok(hasRefusal(res, "TX_GAS_ABOVE_CAP"), jsonBig(refusalsOf(res)));
  });

  it("round 2 #826-2: a scan header without baseFeePerGas leaves a Sky take with no attested base fee -> SCAN_BASE_FEE_UNBOUND, never unchecked", async () => {
    const CLIPPER = A(0xc1199);
    const CALLEE = A(0xca11ee);
    const extraEnv = {
      KEEPER_SKY_TAKE_CALLEES: CALLEE,
      KEEPER_SKY_TAKES_JSON: JSON.stringify([{ clipper: CLIPPER, auctionId: "42", amt: "1000000000000000000", max: "3000000000000000000000000000000", who: CALLEE, data: "0x1234", minProfitDaiWad: "500000000000000000000" }]),
    };
    const world = keeperWorld();
    const ok = await armedCycle({ world, scan: [evmPersona.honest(world), evmPersona.honest(world)], live: [evmPersona.honest(world), evmPersona.honest(world)], extraEnv });
    assert.equal(ok.bundles.length, 1, `honest baseline: the take is signed ${jsonBig(refusalsOf(ok))}`);
    const omit = () => evmPersona.nullHeaderField(world, { field: "baseFeePerGas", omit: true });
    const res = await armedCycle({ world, scan: [omit(), omit()], live: [evmPersona.honest(world), evmPersona.honest(world)], extraEnv });
    assert.equal(res.bundles.length, 0, jsonBig(res.c?.liveExecution));
    assert.ok(hasRefusal(res, "SCAN_BASE_FEE_UNBOUND"), jsonBig(refusalsOf(res)));
  });

  it("round 2 #826-3: one scan provider 10 blocks ahead never displaces two that agree: the cycle prices at their block and broadcasts", async () => {
    for (const multihop of [false, true]) {
      const world = multihop ? keeperWorld({ edge: true }) : keeperWorld({ lp: 150n * WAD });
      const ahead = evmPersona.headerLiar(world, { lie: (j, b) => ({ ...j, number: quantity(b.number + 10n) }) });
      const res = await armedCycle({ world, scan: [ahead, evmPersona.honest(world), evmPersona.honest(world)], live: [evmPersona.honest(world), evmPersona.honest(world)], multihop });
      assert.equal(res.bundles.length, 1, `${multihop ? "multihop" : "pegkeeper"}: ${jsonBig(refusalsOf(res))} ${jsonBig(res.c?.backrunMultihop?.error ?? res.c?.keepers?.curve_pegkeeper_v2?.error ?? null)}`);
    }
  });

  // ---- W69 round 2 (OpenAI review of #827 at 4a412ebd): the signer's quorum reads; each repro broadcast on that head --
  it("round 2 #827-1: two signer providers' eth_estimateGas 20% apart refuse (ESTIMATE_PROVIDER_DISAGREEMENT); 1.2% apart sign the higher", async () => {
    const world = keeperWorld({ lp: 150n * WAD });
    const scan = () => [evmPersona.honest(world), evmPersona.honest(world)];
    const far = await armedCycle({ world, scan: scan(), live: [evmPersona.honest(world), pegEstimate(world, 300_000n)] }); // 250,000 vs 300,000
    assert.equal(far.bundles.length, 0, jsonBig(far.c?.liveExecution));
    assert.ok(hasRefusal(far, "ESTIMATE_PROVIDER_DISAGREEMENT"), jsonBig(refusalsOf(far)));
    // inside the 2% tolerance (geth's estimate search stops within 1.5%): signed, at the HIGHER estimate x 1.2
    const near = await armedCycle({ world, scan: scan(), live: [evmPersona.honest(world), pegEstimate(world, 253_000n)] });
    assert.equal(near.bundles.length, 1, jsonBig(refusalsOf(near)));
    assert.equal(S.parseSignedEip1559(near.bundles[0].params[0].txs[0]).tx.gasLimit, 303_600n);
  });

  it("round 2 #827-2: a null final simulation on both signer providers is no answer (SIMULATION_QUORUM_UNMET), never agreement", async () => {
    const world = keeperWorld({ edge: true });
    // the pre-send probe (minProfit = 2^256 - 1) still reverts InsufficientProfit; the final executeFlashSteps call answers null
    const MAX_WORD = "f".repeat(64);
    const nullSim = () => honestWith(world, { request: (m, p) => (m === "eth_call" && String(p?.[0]?.to).toLowerCase() === EXECUTOR && String(p[0].data).startsWith(E.V3_SELECTORS.executeFlashSteps) && String(p[0].data).slice(10 + 64 * 6, 10 + 64 * 7) !== MAX_WORD ? { result: null } : undefined) }, "null-sim");
    const res = await armedCycle({ world, scan: [evmPersona.honest(world), evmPersona.honest(world)], live: [nullSim(), nullSim()], multihop: true });
    assert.equal(res.bundles.length, 0, jsonBig(res.c?.liveExecution));
    assert.ok(hasRefusal(res, "SIMULATION_QUORUM_UNMET"), jsonBig(refusalsOf(res)));
  });

  it("round 2 #827-3: a nonce one signer provider alone reports refuses (NONCE_PROVIDER_DISAGREEMENT), never signed", async () => {
    const world = keeperWorld({ lp: 150n * WAD });
    const nonceOne = honestWith(world, { request: (m) => (m === "eth_getTransactionCount" ? { result: "0x1" } : undefined) }, "nonce-1");
    const res = await armedCycle({ world, scan: [evmPersona.honest(world), evmPersona.honest(world)], live: [nonceOne, evmPersona.honest(world)] });
    assert.equal(res.bundles.length, 0, jsonBig(res.c?.liveExecution));
    assert.ok(hasRefusal(res, "NONCE_PROVIDER_DISAGREEMENT"), jsonBig(refusalsOf(res)));
  });

  // ---- W69 round 3 (OpenAI review of #827 at d9a38e82) ---------------------------------------------------------------
  it("round 3 #827-1: a malformed nonce from a THIRD signer provider is its non-answer; two valid matching pairs still sign", async () => {
    const world = keeperWorld({ lp: 150n * WAD });
    const scan = () => [evmPersona.honest(world), evmPersona.honest(world)];
    const badNonce = honestWith(world, { request: (m) => (m === "eth_getTransactionCount" ? { result: "not-a-quantity" } : undefined) }, "nonce-malformed");
    const res = await armedCycle({ world, scan: scan(), live: [evmPersona.honest(world), evmPersona.honest(world), badNonce] });
    assert.equal(res.bundles.length, 1, jsonBig(refusalsOf(res)));
    // with only two signer providers, one malformed nonce leaves one answer: refused, never signed on one provider's word
    const two = await armedCycle({ world, scan: scan(), live: [evmPersona.honest(world), badNonce] });
    assert.equal(two.bundles.length, 0, jsonBig(two.c?.liveExecution));
    assert.ok(hasRefusal(two, "NONCE_QUORUM_UNMET"), jsonBig(refusalsOf(two)));
  });

  // ---- W69 round 3 (OpenAI review of #826 at ce0558cf) ---------------------------------------------------------------
  it("round 3 #826-1: an outlier far ahead plus an honest pair ONE block apart: the pair decides at its lower head and broadcasts", async () => {
    for (const multihop of [false, true]) {
      const world = multihop ? keeperWorld({ edge: true }) : keeperWorld({ lp: 150n * WAD });
      const ahead = () => evmPersona.headerLiar(world, { lie: (j, b) => ({ ...j, number: quantity(b.number + 10n) }) });
      const behind = () => evmPersona.stale(world, { blocksBehind: 1n });
      for (const scan of [[ahead(), evmPersona.honest(world), behind()], [ahead(), behind(), evmPersona.honest(world)], [evmPersona.honest(world), behind(), ahead()]]) {
        const res = await armedCycle({ world, scan, live: [evmPersona.honest(world), evmPersona.honest(world)], multihop });
        assert.equal(res.bundles.length, 1, `${multihop ? "multihop" : "pegkeeper"}: ${jsonBig(refusalsOf(res))} ${jsonBig(res.c?.backrunMultihop?.error ?? res.c?.keepers?.curve_pegkeeper_v2?.error ?? null)}`);
      }
    }
  });

  it("latency: the armed cycle adds no sequential round trip (every quorum read runs in parallel)", { skip: process.env.APEX_TRUST_LATENCY !== "1" && "set APEX_TRUST_LATENCY=1 to measure" }, async () => {
    for (const multihop of [false, true]) {
      const world = multihop ? keeperWorld({ edge: true }) : keeperWorld({ lp: 150n * WAD });
      const res = await armedCycle({ world, scan: [evmPersona.honest(world), evmPersona.honest(world)], multihop, cycles: 5, delayMs: 20 });
      process.stderr.write(`[latency] ${multihop ? "multihop" : "pegkeeper"} cycle ms (20 ms per RPC answer): ${res.ms.map((x) => x.toFixed(1)).join(", ")} sent ${res.sent.join(",")}\n`);
    }
  });
});
