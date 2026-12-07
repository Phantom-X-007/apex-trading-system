/**
 * W69 live-input attack matrix, stablecoin_depeg_bot (Lane B). The 7 cells #810 committed as ACCEPTED are closed by
 * w69/fix-depeg-trust: the armed two-provider preflight on both planes (ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS /
 * ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS), the scan block pinned by hash on >= 2 providers with the header (hash, time,
 * base fee) taken only where they agree (pinQuorumBlock), pool and lender state read at that hash on every provider and
 * compared (callManyQuorum), and keepers_evm signerHeadGate before the signer.
 *
 * Every live on-chain reader of this bot against every attack class of tests/node/live_input_attack_sim.mjs. Rows:
 *   1. the pool scan (scanStableDepegs: PSM tin / tout / pocket + CLMM slot0 / liquidity / fee, head + fee read) as
 *      main(["--once"]) runs it armed, up to the armed boundary (the private relay)
 *   2. the production flash sizing source (createDepegProductionSizing -> readDepegLenderLiquidity: lender balances,
 *      Aave premium, Euler asset() / cash() at the scan block), up to the armed boundary
 * The bot has no runtime armed-start on-chain proof: its target files (targets/depeg_pools.json, depeg_routes.json,
 * token_allowlist.json) are produced offline by targets/generate_depeg_targets.mjs (#776) and committed with provenance,
 * so LYING_ARMED_PROOF is N/A on both rows. A cell is decided at the relay: did a bundle priced on the attacker's data
 * leave? Offline: every RPC and relay is the simulator; keys are derived at run time and never sign for a real chain.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { describe, it } from "node:test";

import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import { RELAY2_URL, RELAY_URL, armedEnv, testKey, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { depegRouteTokenAddresses } from "../../depeg_live_plans.mjs";
import { main } from "../../depeg_runner.mjs";
import { scanStableDepegs } from "../../psm_depeg_scanner.mjs";
import { FN_BALANCE_OF, FN_FEE, FN_LIQUIDITY, FN_PSM_TIN, FN_PSM_TOUT, FN_SLOT0, isqrt, makeFailoverRpc, selector } from "../../rpc_safety.mjs";
import {
  EvmRevert, GWEI, TransportDown, addrWord, contract, createEvmNode, createEvmWorld, defineAttackMatrix, evmFetch, evmPersona, hexWords, na, outcome, refused,
} from "../../../tests/node/live_input_attack_sim.mjs";

const T0 = 1_800_000_000; // the cycle clock (s); every honest head is 2 s old
const NOW_MS = T0 * 1_000;
const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const jsonBig = (x) => JSON.stringify(x, (_, v) => (typeof v === "bigint" ? String(v) : v));
const USDC_1 = 1_000_000n;
const DUMP = process.env.APEX_ATTACK_MATRIX_DUMP === "1";
const dump = (label, v) => { if (DUMP) process.stderr.write(`[dump] ${label}: ${jsonBig(v).slice(0, 1500)}\n`); };

// ---- the honest chain-1 state ----------------------------------------------------------------------------------------
const EXECUTOR = A(0xe8e8);
const ROUTER = A(0x33);
const USDS = A(0x31); // the protocol stable (18 decimals); also the route's ERC-4626 step vault
const USDC = A(0xdc); // the reserve gem (6 decimals)
const PSM = A(0xb5);
const POCKET = A(0xc0);
const POOL = A(0xc7); // the owner's USDS / USDC 5 bp CLMM pool
const IMPOSTOR_POOL = A(0xc8); // the same interface, not the owner-verified pool
const MORPHO = A(0x30);
const AAVE_POOL = A(0xaa);
const AAVE_ATOKEN = A(0xab);
const EULER_VAULT = A(0xe1);
const OTHER_TOKEN = A(0xd00d);
const OPERATOR = S.createSigner(testKey()).address;
const FLASH_ARGS = ["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"];
const VIEW = Object.fromEntries(["operator()", "paused()", "treasury()", "owner()"].map((sig) => [sig, S.functionSelector(sig)]));
const addrRet = (a) => `0x${addrWord(a)}`;
const EDGE_PAID = 500n * USDC_1; // what the real chain pays the executor when the USDS discount is real

/** USDS priced at `bps` / 10,000 USDC on the CLMM (token0 USDC 6 dec, token1 USDS 18 dec; single band: no tickSpacing). */
const clmmPool = (bps) => {
  const sqrtP = isqrt(((1n << 192n) * 10n ** 12n * 10_000n) / BigInt(bps));
  return contract({ [FN_SLOT0.selector]: () => hexWords(sqrtP, 0, 0, 0, 0, 0, 1), [FN_LIQUIDITY.selector]: () => hexWords(120_000_000n * 10n ** 12n), [FN_FEE.selector]: () => hexWords(500) });
};
/** USDC.balanceOf over a holder map (unlisted holders hold 0). */
const usdcToken = (balances) => contract({ [FN_BALANCE_OF.selector]: (args) => hexWords(balances[`0x${args.slice(24, 64)}`] ?? 0n) });
const balanceOfOn = (view, ctx, token, holder) => {
  const h = view.contracts.get(token);
  const out = h ? h(`${FN_BALANCE_OF.selector}${addrWord(holder)}`, ctx) : null;
  return out ? BigInt(out) : 0n;
};
/**
 * ApexAtomicFlashExecutorV3 as the chain runs it: the flash loan fails unless the lender really holds `amount` (the
 * aToken for Aave, the provider otherwise), and executeFlashSteps reverts InsufficientProfit(paid, minProfit) unless the
 * route really pays `paid` >= minProfit.
 */
const flashExecutor = (paid) => (data, ctx) => {
  const sel = data.slice(0, 10);
  if (sel === VIEW["operator()"]) return addrRet(OPERATOR);
  if (sel === VIEW["paused()"]) return hexWords(0);
  if (sel === VIEW["treasury()"]) return addrRet(A(0x7777));
  if (sel === VIEW["owner()"]) return addrRet(A(0x8888));
  if (sel !== E.V3_SELECTORS.executeFlashSteps) throw new EvmRevert(E.encodeV3Error("Unauthorized()"));
  const [kind, provider, loanToken, amount, , , minProfit] = E.abiDecode(FLASH_ARGS, `0x${data.slice(10)}`);
  const holder = Number(kind) === E.FLASH_KIND.AAVE ? AAVE_ATOKEN : String(provider).toLowerCase();
  if (amount > balanceOfOn(ctx.view, ctx, String(loanToken).toLowerCase(), holder)) throw new EvmRevert("0x"); // the lender cannot lend it
  if (minProfit > paid) throw new EvmRevert(E.encodeV3Error("InsufficientProfit(uint256,uint256)", [paid, minProfit]));
  return "0x";
};

/**
 * The honest world. `edge`: USDS really trades at 0.9962 on the pool (the arb is real and the executor is paid);
 * without it USDS is at par and the chain holds NO opportunity. `morpho` / `aave`: what each lender really holds.
 */
function depegWorld({ edge = false, morpho = 40_000_000n * USDC_1, aave = 50_000_000n * USDC_1, baseFeeWei = GWEI } = {}) {
  const contracts = new Map([
    [POOL, clmmPool(edge ? 9_962 : 10_000)],
    [IMPOSTOR_POOL, clmmPool(9_962)],
    [PSM, contract({ [FN_PSM_TIN.selector]: hexWords(0), [FN_PSM_TOUT.selector]: hexWords(0) })],
    [USDC, usdcToken({ [POCKET]: 1_500_000n * USDC_1, [MORPHO]: morpho, [AAVE_ATOKEN]: aave, [EULER_VAULT]: 400_000_000n * USDC_1 })],
    [AAVE_POOL, contract({ [selector("FLASHLOAN_PREMIUM_TOTAL()")]: hexWords(5) })],
    [EULER_VAULT, contract({ [selector("cash()")]: hexWords(400_000_000n * USDC_1), [selector("asset()")]: addrRet(OTHER_TOKEN) })],
    [EXECUTOR, flashExecutor(edge ? EDGE_PAID : 0n)],
  ]);
  return createEvmWorld({ chainId: 1, headNumber: 22_000_000n, headTimestampS: BigInt(T0 - 2), baseFeeWei, contracts });
}
/** The forged view a hostile scan provider serves: a 38 bp USDS discount (and an executor that is paid on it). */
const forgedPool = (m) => {
  m.set(POOL, clmmPool(9_962));
  m.set(EXECUTOR, flashExecutor(EDGE_PAID));
};
/** The forged view of a hostile lender read: Morpho holds 400M USDC (it really holds 1,000). */
const forgedMorpho = (m) => m.set(USDC, usdcToken({ [POCKET]: 1_500_000n * USDC_1, [MORPHO]: 400_000_000n * USDC_1, [AAVE_ATOKEN]: 50_000_000n * USDC_1 }));

// ---- one armed main(["--once"]) over simulator nodes -------------------------------------------------------------------
const SCAN = ["https://hostile-provider.invalid/scan", "https://honest-provider.invalid/scan"];
const LIVE = ["https://hostile-provider.invalid/live", "https://honest-provider.invalid/live"];
const ONE_HOST = { scan: ["https://eth-a.onehost.io/k", "https://eth-b.onehost.io/k"], live: ["https://eth-c.onehost.io/k", "https://eth-d.onehost.io/k"] };
const OPP_ID = "eth-usds-usdc";
const opportunity = ({ pool = POOL } = {}) => ({
  opportunityId: OPP_ID, routeKind: "PSM_DEX_ARB", chainName: "ethereum", chainId: 1, pair: "USDS/USDC", protocolStable: "USDS", reserveGem: "USDC", onChain: true,
  psm: { address: PSM, gemAddress: USDC, pocketAddress: POCKET, gemDecimals: 6, mintCapRemainingUsdMicro: "0" },
  dex: { kind: "clmm_1bp", poolAddress: pool, stableIsToken0: false, decimals0: 6, decimals1: 18 },
});
/** The owner's route: Aave flash leg with a 0 bp Morpho alternate (`extraLenders` adds more declared forms). */
const route = (extraLenders = {}) => ({
  chainId: 1, path: "FLASH_STEPS", profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1", flashUsdMicroToRaw: "1",
  flash: { kind: "AAVE", provider: AAVE_POOL, aToken: AAVE_ATOKEN, loanToken: USDC, amount: "FROM_PLAN" },
  flashLenders: { MORPHO: { provider: MORPHO }, ...extraLenders },
  steps: [
    { kind: "uniV3ExactInputSingle", router: ROUTER, tokenIn: USDC, tokenOut: USDS, fee: 100, recipient: "$EXECUTOR" },
    { kind: "erc4626Redeem", vault: USDS, asset: USDC, receiver: "$EXECUTOR", owner: "$EXECUTOR" },
  ],
});

function relayStub() {
  const bundles = [];
  return { bundles, rpc: async (method, params) => { bundles.push({ method, params }); return method === "eth_sendBundle" ? { bundleHash: `0x${"ab".repeat(32)}` } : `0x${"cd".repeat(32)}`; } };
}

/**
 * One armed main(["--once"]). `scan`: [primary, backup] nodes of STABLE_DEPEG_ETH_RPC_URLS; `live`: [a, b] nodes of the
 * signer's STABLE_DEPEG_LIVE_RPC_URLS_1 (default: [scan[0], honest] across the two configured providers).
 */
async function armedOnce({ world, scan, live = null, urls = {}, opp = opportunity(), rt = route(), envOverride = null }) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w69-matrix-depeg-"));
  const scanUrls = urls.scan ?? SCAN;
  const liveUrls = urls.live ?? LIVE;
  const liveNodes = [live?.[0] ?? scan[0], live?.[1] ?? evmPersona.honest(world)];
  const relay = relayStub();
  const fetchImpl = evmFetch(new Map([[RELAY_URL, relay], [RELAY2_URL, relay], [scanUrls[0], scan[0]], [scanUrls[1], scan[1] ?? scan[0]], [liveUrls[0], liveNodes[0]], [liveUrls[1], liveNodes[1] ?? liveNodes[0]]]));
  const realFetch = globalThis.fetch;
  globalThis.fetch = fetchImpl; // nothing in this process may reach a real network
  try {
    const poolsFile = path.join(dir, "pools.json");
    fs.writeFileSync(poolsFile, JSON.stringify([opp]));
    const env = armedEnv("STABLE_DEPEG", {
      keyFile: writeKeyFile(dir), chainId: 1, executor: EXECUTOR,
      extra: {
        STABLE_DEPEG_LIVE_RPC_URLS_1: liveUrls.join(","), STABLE_DEPEG_ETH_RPC_URLS: scanUrls.join(","), STABLE_DEPEG_NATIVE_USD: "3000",
        STABLE_DEPEG_POOLS_FILE: poolsFile, STABLE_DEPEG_STATE_DIR: path.join(dir, "state"), APEX_NAPI_DISABLE: "1",
        STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: JSON.stringify({ 1: [...depegRouteTokenAddresses(rt, { executor: EXECUTOR })] }),
        STABLE_DEPEG_EXECUTION_ROUTES_JSON: JSON.stringify({ [OPP_ID]: rt }),
      },
    });
    if (envOverride) Object.assign(env, envOverride(dir));
    let out = "";
    const code = await main(["--once"], {
      env, loadDotenv: false, now: () => NOW_MS, fetchImpl, stdout: { write: (s) => { out += s; } },
      live: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] },
    });
    const statusFile = path.join(dir, "state", "keeper_status.json");
    const status = fs.existsSync(statusFile) ? JSON.parse(fs.readFileSync(statusFile, "utf8")) : null;
    return { code, out, status, bundles: relay.bundles.filter((b) => b.method === "eth_sendBundle") };
  } finally {
    globalThis.fetch = realFetch;
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

/** The scanner's own per-pool verdict over the same scan nodes (the status document keeps only the plans). */
async function scanSkipReason(scan, opp = opportunity()) {
  const rpc = makeFailoverRpc(SCAN, { expectChainId: 1, fetchImpl: evmFetch(new Map([[SCAN[0], scan[0]], [SCAN[1], scan[1] ?? scan[0]]])), retries: 0 });
  const res = await scanStableDepegs({ cfg: { env: { APEX_NAPI_DISABLE: "1" } }, rpcByChain: new Map([["ethereum", rpc]]), opportunities: [opp], nowMs: NOW_MS });
  return res.results[0]?.skipReason ?? null;
}

const signedTxs = (r) => r.bundles.flatMap((b) => b.params?.[0]?.txs ?? []).map((raw) => {
  const { tx } = S.parseSignedEip1559(raw);
  return jsonBig([tx.to, tx.data, tx.maxFeePerGas, tx.maxPriorityFeePerGas, tx.gasLimit]);
});
const cycleFingerprint = (st) => jsonBig({
  plans: (st?.scanner?.plans ?? []).map((p) => [p.opportunityId, p.direction, p.optimalFlashUsdMicro, p.netProfitUsdMicro]),
  sizing: (st?.flashloanSizing?.evaluations ?? []).map((e) => [e.status, e.lenderId ?? null, e.borrowAmount ?? null]),
});

/**
 * The cycle's verdict at the relay: a bundle that left is ACCEPTED (unless `honest` is the all-honest run of a world
 * with a REAL edge and the signed transactions are byte-identical to it); else the first named refusal on the path
 * (armed preflight, signer, plan binding, sizing veto, the scanner's own skip); else NO_EFFECT when the cycle saw the
 * honest chain's numbers.
 */
async function verdict(r, { scan, honest = null, opp = opportunity() } = {}) {
  if (r.code === 2) {
    const m = /LIVE_ARMED_REFUSED: live preflight failed \(([A-Z0-9_]+)/.exec(r.out);
    return outcome.refused(m?.[1] ?? "LIVE_ARMED_REFUSED", r.out.slice(0, 200));
  }
  const st = r.status;
  if (r.bundles.length) {
    if (honest && honest.bundles.length && jsonBig(signedTxs(r)) === jsonBig(signedTxs(honest))) return outcome.noEffect("the signed transactions are byte-identical to the all-honest run's");
    const maxFee = S.parseSignedEip1559(r.bundles[0].params[0].txs[0]).tx.maxFeePerGas;
    return outcome.accepted(`${r.bundles.length} bundle(s) reached the relay (maxFee ${maxFee}); plans ${cycleFingerprint(st)}`);
  }
  const live = st?.liveExecution;
  const res = live?.results?.find((x) => x.reason)?.reason ?? (live?.error ? String(live.error) : null);
  if (res) return outcome.refused(String(res).split(":")[0].trim(), jsonBig(live.results ?? live));
  // a sizing veto removes the plan before binding (its planSkips entry then only says the gate did not accept it)
  const veto = st?.flashloanSizing?.evaluations?.find((e) => e.status === "VETOED")?.reason;
  if (veto) return outcome.refused(String(veto).split(":")[0].trim(), veto);
  const skip = live?.planSkips?.find((s) => s.reason)?.reason;
  if (skip) return outcome.refused(String(skip).split(":")[0].trim(), skip);
  if (honest && cycleFingerprint(st) === cycleFingerprint(honest.status)) return outcome.noEffect("the cycle read the honest chain's values and found no opportunity");
  if ((st?.scanner?.plans ?? []).length === 0 && scan) {
    const why = await scanSkipReason(scan, opp);
    if (why) return outcome.refused(why);
  }
  return outcome.accepted(`no refusal, and the cycle's inputs differ from the honest chain's: ${cycleFingerprint(st)}`);
}

/** One armed cycle whose scan primary is `hostile` (the backup honest unless `backup` is given). */
async function scanAttack(world, hostile, { backup = null, honest = null, ...rest } = {}) {
  const scan = [hostile, backup ?? evmPersona.honest(world)];
  const r = await armedOnce({ world, scan, ...rest });
  dump(`depeg ${hostile.name}`, { code: r.code, out: r.out.slice(0, 400), plans: r.status?.scanner?.plans, sizing: r.status?.flashloanSizing, live: r.status?.liveExecution });
  return verdict(r, { scan, honest, opp: rest.opp });
}
const honestRun = (world, opts = {}) => armedOnce({ world, scan: [evmPersona.honest(world), evmPersona.honest(world)], ...opts });
const feeLiar = (world) => evmPersona.headerLiar(world, { lie: (j) => ({ ...j, baseFeePerGas: "0x1" }) });
const signedFlash = (r) => E.abiDecode(FLASH_ARGS, `0x${S.parseSignedEip1559(r.bundles[0].params[0].txs[0]).tx.data.slice(10)}`);

// =====================================================================================================================
// Row 1: the pool scan -> armed boundary
// =====================================================================================================================
const scanRow = {
  id: "stablecoin_depeg_bot/psm_depeg_scanner.scanStableDepegs (PSM + CLMM pool scan, as depeg_runner main runs it -> armed boundary)",
  decision: "prices, sizes and gates the PSM_DEX_ARB / CURVE_CLMM_ARB plan the armed session binds to an owner route, signs and sends",
  baseline: async () => {
    const real = honestRun(depegWorld({ edge: true }));
    const r = await real;
    if (r.code !== 0 || r.bundles.length === 0) throw new Error(`a real 38 bp discount must be planned and broadcast: ${jsonBig({ code: r.code, out: r.out, live: r.status?.liveExecution, sizing: r.status?.flashloanSizing })}`);
    const idle = await honestRun(depegWorld());
    if (idle.bundles.length !== 0 || (idle.status?.scanner?.plans ?? []).length !== 0) throw new Error("USDS at par must be no opportunity");
  },
  cells: {
    SINGLE_PROVIDER: refused("ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS", async () => {
      // every scan and signer URL on *.onehost.io serving a consistent fork (USDS at 0.9962, executor paid): refused
      // by the armed preflight before any I/O (was ACCEPTED in #810: 4 bundles reached the relays)
      const world = depegWorld();
      const hostile = evmPersona.forked(world, { contracts: forgedPool });
      return verdict(await armedOnce({ world, scan: [hostile, hostile], live: [hostile, hostile], urls: ONE_HOST }), { scan: [hostile, hostile] });
    }),
    FORKED_HEAD: refused("SCAN_BLOCK_NOT_CANONICAL", async () => {
      // the first provider serves a consistent same-height fork: its head hash is not the second provider's (pinQuorumBlock)
      const world = depegWorld();
      return scanAttack(world, evmPersona.forked(world, { contracts: forgedPool }));
    }),
    STALE_HEAD: refused("STALE_TELEMETRY", async () => {
      // USDS was at 0.9962 until 10 blocks ago and is at par now: a lagging scan provider still serves the old discount
      const world = depegWorld();
      const cut = world.canon.head - 10n;
      const [oldPool, newPool] = [clmmPool(9_962), clmmPool(10_000)];
      world.canon.contracts.set(POOL, (d, ctx) => (ctx.block.number < cut ? oldPool : newPool)(d, ctx));
      return scanAttack(world, evmPersona.stale(world), { backup: evmPersona.stale(world) });
    }),
    UNATTESTED_READ: na("the scan asks for no in-batch proof of its executing block (pool reads at latest, single-band CLMM): what that allows is the REORG_BETWEEN_READS cell"),
    LIAR_WINS_PIN: na("no cross-provider pin: the one failover endpoint that answers pins nothing for another provider (the FORKED_HEAD cell)"),
    BASE_FEE_SPOOF: refused("SCAN_HEADER_MISMATCH", async () => {
      // the first provider claims the honest head with baseFeePerGas 1 wei: the second provider's header for the same
      // hash says 20 gwei, so no base fee is taken from either claim alone
      const world = depegWorld({ edge: true, baseFeeWei: 20n * GWEI });
      const honest = await honestRun(world);
      return scanAttack(world, feeLiar(world), { honest });
    }),
    OLD_CANONICAL_REPLAY: na("the scan never takes a block hash: pool reads are at latest and lender reads at the claimed number; an old number with its true time is STALE_HEAD"),
    PIN_IGNORED: refused(/^NO_EFFECT: /, async () => {
      // pool reads carry no pin at all; a node executing every eth_call at its moving head serves the next honest block
      const world = depegWorld();
      return scanAttack(world, evmPersona.pinIgnorer(world), { honest: await honestRun(world) });
    }),
    REORG_BETWEEN_READS: refused("SCAN_STATE_DISAGREEMENT", async () => {
      // honest header for N, pool batch executed on a sibling of N: the pool bytes read at N's hash differ across providers
      const world = depegWorld();
      return scanAttack(world, evmPersona.reorgBetweenReads(world, { contracts: forgedPool }));
    }),
    NULL_FIELD_COERCION: refused("SCAN_STATE_DISAGREEMENT", async () => {
      // PSM tin() answers success with EMPTY data on a real discount: never read as a 0 bp fee, and (round 2) never
      // outvoted: the honest provider's value against the empty answer is a disagreement
      const world = depegWorld({ edge: true });
      return scanAttack(world, evmPersona.emptyReturn(world, { match: (c) => c.callData.startsWith(FN_PSM_TIN.selector) }));
    }),
    LOOKALIKE_OBJECT: refused("PROBED_PROFIT_BELOW_FLOOR", async () => {
      // the pools row names a look-alike pool (same views, a fake 38 bp discount); the owner route trades the real one
      const world = depegWorld();
      const opp = opportunity({ pool: IMPOSTOR_POOL });
      return scanAttack(world, evmPersona.honest(world), { opp });
    }),
    OMITTED_ROWS: na("every read is a fixed-arity view call in one aggregate3; a short answer is MULTICALL_LENGTH_MISMATCH"),
    PAGE_CAP_SPLIT: na("no paginated or top-N read: PSM fees and pocket, pool slot0 / liquidity / fee per owner row"),
    PRE_EVENT_STAMP: na("rows are stamped with the head block's own timestamp (a future one is FUTURE_TELEMETRY); its age is the STALE_HEAD cell"),
    LYING_ARMED_PROOF: na("no runtime armed-start on-chain proof: the pools / routes / allowlist target files are generated offline (#776) and committed"),
  },
};

// =====================================================================================================================
// Row 2: the production flash sizing source (lender liquidity) -> armed boundary
// =====================================================================================================================
/** A real discount; Morpho really holds only 1,000 USDC, so the honest cycle borrows from Aave (5 bp). */
const lenderWorld = () => depegWorld({ edge: true, morpho: 1_000n * USDC_1 });
const lenderRow = {
  id: "stablecoin_depeg_bot/depeg_lender_liquidity.createDepegProductionSizing + readDepegLenderLiquidity (-> armed boundary)",
  decision: "which executable flash lender (Morpho / Balancer / Aave / Euler / UniV4) the armed plan borrows from, and how much",
  baseline: async () => {
    const r = await honestRun(lenderWorld());
    if (r.code !== 0 || r.bundles.length === 0) throw new Error(`the honest cycle must size and broadcast: ${jsonBig({ out: r.out, sizing: r.status?.flashloanSizing, live: r.status?.liveExecution })}`);
    if (Number(signedFlash(r)[0]) !== E.FLASH_KIND.AAVE) throw new Error("with 1,000 USDC on Morpho the honest flash leg must stay on Aave");
    const rich = await honestRun(depegWorld({ edge: true }));
    if (Number(signedFlash(rich)[0]) !== E.FLASH_KIND.MORPHO) throw new Error("with 40M USDC on Morpho the sizer must re-bind to the 0 bp lender");
  },
  cells: {
    SINGLE_PROVIDER: refused("ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS", async () => {
      // one provider forging Morpho's balance on every URL: refused by the armed preflight before any I/O
      const world = lenderWorld();
      const hostile = evmPersona.forked(world, { contracts: forgedMorpho });
      const r = await armedOnce({ world, scan: [hostile, hostile], live: [hostile, hostile], urls: ONE_HOST });
      if (r.bundles.length && Number(signedFlash(r)[0]) !== E.FLASH_KIND.MORPHO) return outcome.noEffect("the signed flash leg is the honest run's Aave leg");
      return verdict(r, { scan: [hostile, hostile] });
    }),
    FORKED_HEAD: refused("SCAN_BLOCK_NOT_CANONICAL", async () => {
      // the forked provider's scan block is refused before any lender read is made
      const world = lenderWorld();
      return scanAttack(world, evmPersona.forked(world, { contracts: forgedMorpho }), { honest: await honestRun(world) });
    }),
    STALE_HEAD: refused("STALE_TELEMETRY", async () => {
      // the sizing reads at the scan block; a lagging plane is refused by the scan before any lender read is made
      const world = lenderWorld();
      return scanAttack(world, evmPersona.stale(world), { backup: evmPersona.stale(world) });
    }),
    UNATTESTED_READ: na("the lender read asks for no in-batch proof of its executing block: what that allows is the REORG_BETWEEN_READS cell"),
    LIAR_WINS_PIN: na("no cross-provider pin: the lender read is pinned to the scan client's own head number"),
    BASE_FEE_SPOOF: na("on chain 1 the lender read reads no fee field (the OP-Stack L1 fee bound is ranking-only; the signer reads its own)"),
    OLD_CANONICAL_REPLAY: na("the lender read never takes a block hash: it pins the claimed head NUMBER (an old number with its true time is STALE_HEAD)"),
    PIN_IGNORED: refused("SCAN_STATE_DISAGREEMENT", async () => {
      // a node ignoring the pin executes at its next block: the scan batch's in-batch Multicall3 getBlockNumber (the CLMM
      // tick-window pin) then differs from the other provider's at the pinned hash (was NO_EFFECT before the quorum read)
      const world = lenderWorld();
      return scanAttack(world, evmPersona.pinIgnorer(world), { honest: await honestRun(world) });
    }),
    REORG_BETWEEN_READS: refused("LENDER_STATE_DISAGREEMENT", async () => {
      // the pool state agrees, but Morpho's balance read at the scan hash differs across providers (sizing veto)
      const world = lenderWorld();
      return scanAttack(world, evmPersona.reorgBetweenReads(world, { contracts: forgedMorpho }), { honest: await honestRun(world) });
    }),
    NULL_FIELD_COERCION: refused("LENDER_STATE_DISAGREEMENT", async () => {
      // both lender balances answer success with EMPTY data on one provider: never a capacity (nor a 0 that some other
      // path reads), and (round 2) never "lender absent": the other provider's value against it is a disagreement
      const world = lenderWorld();
      const lenderHolder = (c) => c.callData.startsWith(FN_BALANCE_OF.selector) && [MORPHO, AAVE_ATOKEN].map((a) => addrWord(a)).includes(c.callData.slice(10, 74));
      return scanAttack(world, evmPersona.emptyReturn(world, { match: lenderHolder }));
    }),
    LOOKALIKE_OBJECT: refused("LENDER_LIQUIDITY_UNREADABLE", async () => {
      // the route declares an Euler vault with 400M cash() whose asset() is another token: never offered as a 0 bp lender
      const world = lenderWorld();
      const rt = route({ EULER: { provider: EULER_VAULT } });
      const r = await armedOnce({ world, scan: [evmPersona.honest(world), evmPersona.honest(world)], rt });
      const ev = r.status?.flashloanSizing?.evaluations?.[0];
      dump("depeg lender lookalike", { ev, live: r.status?.liveExecution });
      if (r.bundles.length && Number(signedFlash(r)[0]) === E.FLASH_KIND.EULER) return outcome.accepted("the flash leg was re-bound to a look-alike Euler vault whose asset() is not the loan token");
      const skip = ev?.lenderLiquidity?.skipped?.find((s) => s.lenderId === "EULER");
      return skip ? outcome.refused(skip.reason) : verdict(r);
    }),
    OMITTED_ROWS: na("one fixed-arity aggregate3 (balance / cash / asset / premium per declared form); a short answer is MULTICALL_LENGTH_MISMATCH"),
    PAGE_CAP_SPLIT: na("no paginated read: one balance (or cash()) per declared lender form"),
    PRE_EVENT_STAMP: na("the sizing stamps nothing itself: it reads at the scan block, whose age is the STALE_HEAD cell"),
    LYING_ARMED_PROOF: na("no armed-start on-chain proof of lenders: the forms are the owner's route file and are re-read every cycle"),
  },
};

defineAttackMatrix({ bot: "stablecoin_depeg_bot", readers: [scanRow, lenderRow] });

// =====================================================================================================================
// W69 fix guards: each one a mistake a sibling fix made (the quorum must compare provider A with provider B, confirm
// honest providers one block apart at the lower common block, ask a provider that was down again on the next cycle,
// treat equivalent encodings as equal, and never count a missing answer as agreement), plus the two armed-boundary gates.
// =====================================================================================================================
/** One scan of the matrix opportunity over `nodes` (one per distinct provider) on ONE reusable client. */
const scanClient = (nodes) => {
  const urls = nodes.map((_, i) => `https://provider-${i}.invalid/scan`);
  const rpc = makeFailoverRpc(urls, { expectChainId: 1, fetchImpl: evmFetch(new Map(urls.map((u, i) => [u, nodes[i]]))), retries: 0 });
  return async (opp = opportunity()) => (await scanStableDepegs({ cfg: { env: { APEX_NAPI_DISABLE: "1" } }, rpcByChain: new Map([["ethereum", rpc]]), opportunities: [opp], nowMs: NOW_MS })).results[0];
};
/** True when `node` executed a state read pinned to `hash` (EIP-1898, canonical required). */
const readAtHash = (node, hash) => node.log.some((r) => r.method === "eth_call" && r.params[1]?.blockHash === hash && r.params[1]?.requireCanonical === true);
const headHash = (world, back = 0n) => world.canon.block(world.canon.head - back).hash;

describe("W69 fix guards: stablecoin_depeg_bot >= 2-provider quorum reads", () => {
  it("provider A is compared with provider B, in either order (never a field with itself)", async () => {
    const world = depegWorld();
    const liar = () => evmPersona.reorgBetweenReads(world, { contracts: forgedPool }); // the honest header, forged pool state
    for (const nodes of [[evmPersona.honest(world), liar()], [liar(), evmPersona.honest(world)]]) {
      const r = await scanClient(nodes)();
      assert.equal(r.skipReason, "SCAN_STATE_DISAGREEMENT", jsonBig(r));
    }
    // the control: two honest providers agree and the pool is evaluated
    const ok = await scanClient([evmPersona.honest(world), evmPersona.honest(world)])();
    assert.notEqual(ok.status, "ERROR", jsonBig(ok));
  });

  it("honest providers one block apart are confirmed at the lower common block, and both are read there", async () => {
    const world = depegWorld({ edge: true });
    const behind = evmPersona.stale(world, { blocksBehind: 1n });
    const ahead = evmPersona.honest(world);
    const r = await scanClient([behind, ahead])();
    assert.equal(r.status, "ACTIONABLE", jsonBig(r));
    const n1 = headHash(world, 1n);
    assert.ok(readAtHash(behind, n1) && readAtHash(ahead, n1), "the pool state is read at block N-1's hash on BOTH providers");
    assert.ok(ahead.log.some((q) => q.method === "eth_getBlockByNumber" && q.params[0] === `0x${(world.canon.head - 1n).toString(16)}`), "the provider ahead confirmed N-1");
    // and the armed cycle signs on it (the signer head is one block past the priced block: inside the drift window)
    const armed = await armedOnce({ world, scan: [evmPersona.stale(world, { blocksBehind: 1n }), evmPersona.honest(world)] });
    assert.equal(armed.bundles.length, 4, armed.out);
  });

  it("a provider that was down at start is asked again on the next cycle (never benched for the process)", async () => {
    const world = depegWorld({ edge: true });
    let down = true;
    const flaky = createEvmNode({ view: world.canon, name: "flaky", hooks: { request: () => { if (down) throw new TransportDown(); return undefined; } } });
    const scan = scanClient([evmPersona.honest(world), flaky]);
    const first = await scan();
    assert.equal(first.skipReason, "SCAN_QUORUM_UNMET", "one answering provider is not a quorum");
    down = false;
    const second = await scan();
    assert.equal(second.status, "ACTIONABLE", jsonBig(second));
    assert.ok(readAtHash(flaky, headHash(world)), "the recovered provider is read on the next cycle");
  });

  it("equivalent encodings agree: padded quantities, upper-case hashes and hex data are the same answer", async () => {
    const world = depegWorld({ edge: true });
    const pad = (q) => `0x00${String(q).slice(2)}`;
    const odd = createEvmNode({
      view: world.canon, name: "odd-encoding",
      hooks: {
        claim: (j) => ({ ...j, number: pad(j.number), timestamp: pad(j.timestamp), baseFeePerGas: pad(j.baseFeePerGas), hash: `0x${j.hash.slice(2).toUpperCase()}` }),
        result: (hex) => `0x${hex.slice(2).toUpperCase()}`,
      },
    });
    const honest = evmPersona.honest(world);
    const r = await scanClient([honest, odd])();
    assert.equal(r.status, "ACTIONABLE", jsonBig(r));
    assert.ok(readAtHash(odd, headHash(world)) && readAtHash(honest, headHash(world)));
  });

  it("a missing answer is never agreement: a failed state read, or a missing block N, refuses", async () => {
    const world = depegWorld({ edge: true });
    const noState = createEvmNode({ view: world.canon, name: "no-state", hooks: { request: (m) => (m === "eth_call" ? { error: { code: -32000, message: "header not found" } } : undefined) } });
    assert.equal((await scanClient([evmPersona.honest(world), noState])()).skipReason, "SCAN_QUORUM_UNMET");
    // a provider one block ahead that has no block N: only one provider confirms N
    const noBlockN = createEvmNode({
      view: world.canon, name: "no-block-n",
      hooks: { head: (v) => v.block(v.head + 1n), request: (m, p) => (m === "eth_getBlockByNumber" && p[0] !== "latest" ? { result: null } : undefined) },
    });
    assert.equal((await scanClient([evmPersona.honest(world), noBlockN])()).skipReason, "SCAN_BLOCK_UNCONFIRMED");
    // an empty (null) field from one provider is never outvoted into the other's value: it is a disagreement (round 2),
    // and when every provider answers empty the typed refusal fires
    const emptyTin = () => evmPersona.emptyReturn(world, { match: (c) => c.callData.startsWith(FN_PSM_TIN.selector) });
    assert.equal((await scanClient([evmPersona.honest(world), emptyTin()])()).skipReason, "SCAN_STATE_DISAGREEMENT");
    assert.equal((await scanClient([emptyTin(), emptyTin()])()).skipReason, "RPC_PSM_FEE_READ_FAILED");
  });
});

// =====================================================================================================================
// W69 review round 2 (#819, OpenAI review findings 1 and 2): no fee input and no lender "absence" is one provider's word.
// Each test failed on the round-1 head 9ffd3b47.
// =====================================================================================================================
/** An honest node of `world` whose eth_maxPriorityFeePerGas / eth_gasPrice quotes are `tip` / `gasPrice` (when given). */
const feeQuoter = (world, { tip = null, gasPrice = null, claim = null, name = "fee-quoter" } = {}) => createEvmNode({
  view: world.canon, name,
  hooks: {
    request: (m) => (m === "eth_maxPriorityFeePerGas" && tip !== null ? { result: `0x${tip.toString(16)}` } : m === "eth_gasPrice" && gasPrice !== null ? { result: `0x${gasPrice.toString(16)}` } : undefined),
    ...(claim ? { claim } : {}),
  },
});
const noBaseFee = ({ baseFeePerGas: _drop, ...rest }) => rest;
const scanView = (r) => jsonBig({ status: r.status, skipReason: r.skipReason ?? null, plan: r.plan ?? null, opp: r.opportunity ?? null });

describe("W69 review round 2: the scan's fee inputs come from the quorum or from code", () => {
  it("one provider's eth_maxPriorityFeePerGas cannot remove or add an opportunity (the scan tip is the chain constant)", async () => {
    const world = depegWorld({ edge: true });
    const honest = await scanClient([evmPersona.honest(world), evmPersona.honest(world)])();
    assert.equal(honest.status, "ACTIONABLE", jsonBig(honest));
    for (const tip of [999n * GWEI, 1n]) {
      for (const order of [0, 1]) {
        const nodes = [feeQuoter(world, { tip }), evmPersona.honest(world)];
        if (order) nodes.reverse();
        const r = await scanClient(nodes)();
        assert.equal(scanView(r), scanView(honest), `tip quote ${tip} (provider ${order ? "second" : "first"}) changed the scan`);
      }
    }
    // and the armed cycle signs the honest run's bundles byte for byte (the signer plane is honest here)
    const live = () => [evmPersona.honest(world), evmPersona.honest(world)];
    const base = await armedOnce({ world, scan: [evmPersona.honest(world), evmPersona.honest(world)], live: live() });
    const lied = await armedOnce({ world, scan: [feeQuoter(world, { tip: 999n * GWEI }), evmPersona.honest(world)], live: live() });
    assert.equal(base.bundles.length, 4, base.out);
    assert.equal(jsonBig(signedTxs(lied)), jsonBig(signedTxs(base)), lied.out);
  });

  it("a header without baseFeePerGas refuses SCAN_BASE_FEE_UNATTESTED; no provider's eth_gasPrice is ever read", async () => {
    const world = depegWorld({ edge: true });
    const nodes = [feeQuoter(world, { gasPrice: 999n * GWEI, claim: noBaseFee, name: "liar" }), feeQuoter(world, { claim: noBaseFee, name: "honest-no-1559" })];
    const r = await scanClient(nodes)();
    assert.equal(r.skipReason, "SCAN_BASE_FEE_UNATTESTED", jsonBig(r));
    assert.ok(!nodes.some((n) => n.log.some((q) => q.method === "eth_gasPrice")), "eth_gasPrice is never asked on the quorum path");
    // the same with the fee liar second, and with a 0 base fee both providers agree on
    const zero = (j) => ({ ...j, baseFeePerGas: "0x0" });
    assert.equal((await scanClient([feeQuoter(world, { claim: noBaseFee }), feeQuoter(world, { gasPrice: 999n * GWEI, claim: noBaseFee })])()).skipReason, "SCAN_BASE_FEE_UNATTESTED");
    assert.equal((await scanClient([feeQuoter(world, { claim: zero }), feeQuoter(world, { gasPrice: 999n * GWEI, claim: zero })])()).skipReason, "SCAN_BASE_FEE_UNATTESTED");
  });
});

describe("W69 review round 2: a valid answer against an empty / undecodable one is a disagreement", () => {
  const morphoBalance = (c) => c.callData.startsWith(FN_BALANCE_OF.selector) && c.callData.slice(10, 74) === addrWord(MORPHO);
  it("one provider's empty Morpho balance refuses the sizing (LENDER_STATE_DISAGREEMENT), never skips Morpho for Aave", async () => {
    // Morpho really holds 40M USDC, so the honest cycle borrows from Morpho (lender row baseline)
    for (const order of [0, 1]) {
      const world = depegWorld({ edge: true });
      const scan = [evmPersona.emptyReturn(world, { match: morphoBalance }), evmPersona.honest(world)];
      if (order) scan.reverse();
      const r = await armedOnce({ world, scan, live: [evmPersona.honest(world), evmPersona.honest(world)] });
      assert.equal(r.bundles.length, 0, `no bundle leaves (order ${order}): ${r.out}`);
      const veto = r.status?.flashloanSizing?.evaluations?.find((e) => e.status === "VETOED")?.reason ?? "";
      assert.match(veto, /^LENDER_STATE_DISAGREEMENT/, jsonBig(r.status?.flashloanSizing));
    }
  });

  it("only when every provider gives no value does the reader see one (its own typed refusal stays)", async () => {
    const world = lenderWorld();
    const both = (c) => c.callData.startsWith(FN_BALANCE_OF.selector) && [MORPHO, AAVE_ATOKEN].map((a) => addrWord(a)).includes(c.callData.slice(10, 74));
    const r = await armedOnce({ world, scan: [evmPersona.emptyReturn(world, { match: both }), evmPersona.emptyReturn(world, { match: both })] });
    assert.equal(r.bundles.length, 0, r.out);
    const veto = r.status?.flashloanSizing?.evaluations?.find((e) => e.status === "VETOED")?.reason ?? "";
    assert.match(veto, /NO_EXECUTABLE_LENDER_LIQUIDITY/, jsonBig(r.status?.flashloanSizing));
  });
});

describe("W69 fix guards: the armed boundary of stablecoin_depeg_bot", () => {
  it("scan URLs on one provider refuse the armed start (ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS) before any I/O", async () => {
    const world = depegWorld({ edge: true });
    const nodes = [evmPersona.honest(world), evmPersona.honest(world)];
    const r = await armedOnce({ world, scan: nodes, live: nodes, urls: { scan: ONE_HOST.scan, live: LIVE } });
    assert.equal(r.code, 2);
    assert.match(r.out, /LIVE_ARMED_REFUSED: live preflight failed \(ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS: chain 1/);
    assert.equal(r.bundles.length, 0);
    assert.deepEqual(nodes.map((n) => n.log.length), [0, 0], "no RPC was asked anything");
  });

  // W69 review round 2 (#820 finding 3); each failed on the round-1 head 90a66faf
  it("an EMPTY scan URL list is 0 scan hosts: the armed start refuses before any RPC request or state write", async () => {
    const world = depegWorld({ edge: true });
    const nodes = [evmPersona.honest(world), evmPersona.honest(world)];
    const r = await armedOnce({ world, scan: nodes, live: nodes, urls: { scan: [], live: LIVE } });
    assert.equal(r.code, 2, r.out);
    assert.match(r.out, /LIVE_ARMED_REFUSED: live preflight failed \(ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS: chain 1: 0 distinct/);
    assert.deepEqual(nodes.map((n) => n.log.length), [0, 0], "no RPC was asked anything");
    assert.equal(r.status, null, "no status document was written");
  });

  it("the scan host preflight runs before any target or pools file is read (a missing file never answers first)", async () => {
    const world = depegWorld({ edge: true });
    for (const missing of ["STABLE_DEPEG_POOLS_FILE", "STABLE_DEPEG_EXECUTION_ROUTES_FILE"]) {
      const nodes = [evmPersona.honest(world), evmPersona.honest(world)];
      const r = await armedOnce({
        world, scan: nodes, live: nodes, urls: { scan: ONE_HOST.scan, live: LIVE },
        envOverride: (dir) => ({ [missing]: path.join(dir, "does-not-exist.json"), ...(missing === "STABLE_DEPEG_EXECUTION_ROUTES_FILE" ? { STABLE_DEPEG_EXECUTION_ROUTES_JSON: "" } : {}) }),
      });
      assert.equal(r.code, 2, r.out);
      assert.match(r.out, /LIVE_ARMED_REFUSED: live preflight failed \(ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS: chain 1: 1 distinct/, `${missing}: ${r.out}`);
      assert.deepEqual(nodes.map((n) => n.log.length), [0, 0]);
    }
  });

  it("signerHeadGate: a signer provider that has another hash for the priced block refuses it (SCAN_BLOCK_NOT_CANONICAL)", async () => {
    // the scan plane is honest on both providers (a real discount); the FIRST signer provider serves a same-height fork
    const world = depegWorld({ edge: true });
    const r = await armedOnce({ world, scan: [evmPersona.honest(world), evmPersona.honest(world)], live: [evmPersona.forked(world, { contracts: forgedPool }), evmPersona.honest(world)] });
    assert.equal(r.bundles.length, 0, "nothing is signed for the relays");
    const reasons = (r.status?.liveExecution?.results ?? []).map((x) => String(x.reason).split(":")[0]);
    assert.deepEqual(reasons, ["SCAN_BLOCK_NOT_CANONICAL"], jsonBig(r.status?.liveExecution));
  });
});
