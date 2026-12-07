/**
 * W69 live-input attack matrix, univ4_fluid_bot (Lane B, tests only: no production file is touched).
 *
 * Every live on-chain reader of this bot against every attack class of tests/node/live_input_attack_sim.mjs. Rows:
 *   1. univ4_hook_live_feed.readUniV4HookLiveFeed    (#799)
 *   2. fluid_live_discovery.discoverFluidOpportunities (through the bot's own failover client)
 *   3. the runner's cycle head (getLatestBlockSummary) + hydrateUniV4OpportunitiesFromMulticall, composed as runScanOnce
 *      composes them (head number -> block tag of every hydration read)
 * A cell is decided at the reader's own boundary: what it returns to the runner that sizes, gates and binds plans from
 * it. Offline: every RPC is the simulator; nothing is signed or sent.
 */
import { functionSelector } from "../../../keepers_evm/evm_live_signer.mjs";
import { tickToSqrtPriceX96 } from "../../flashloan_optimal_sizer.mjs";
import { STATE_VIEW_GET_TICK_BITMAP_SELECTOR, discoverFluidOpportunities } from "../../fluid_live_discovery.mjs";
import * as feed from "../../univ4_hook_live_feed.mjs";
import { makeFailoverReadOnlyRpc } from "../../rpc_safety.mjs";
import { v4PoolKey } from "../../univ4_fluid_live_plans.mjs";
import { hydrateUniV4OpportunitiesFromMulticall } from "../../univ4_fluid_runner.mjs";
import { STATE_VIEW_GET_LIQUIDITY_SELECTOR, STATE_VIEW_GET_SLOT0_SELECTOR } from "../../univ4_scanner.mjs";
import {
  GWEI, SEL, ZERO_ADDRESS, accepted, addrWord, chainlinkFeed, contract, createEvmNode, createEvmWorld, defineAttackMatrix, evmFetch, evmPersona, evmProbe, hexWords,
  na, observe, outcome, quantity, refused,
} from "../../../tests/node/live_input_attack_sim.mjs";

const T0 = 1_800_000_000;
const NOW_MS = T0 * 1_000;
const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const jsonBig = (x) => JSON.stringify(x, (_, v) => (typeof v === "bigint" ? String(v) : v));
const DISARMED = { UNIV4_FLUID_LIVE_ARMED: "0" };
const DUMP = process.env.APEX_ATTACK_MATRIX_DUMP === "1";
const dump = (label, v) => { if (DUMP) process.stderr.write(`[dump] ${label}: ${jsonBig(v).slice(0, 900)}\n`); };

// ---- the honest chain-1 state --------------------------------------------------------------------------------------
const SV = "0x7ffe42c4a5deea5b0fec41c94c136cf115597227"; // Uniswap v4 StateView
const PM = "0x000000000004444c5dc75cb358380d2e3de08a90"; // PoolManager
const ETH_USD = "0x5f4ec3df9cbd43714fe2740f5e3616155c5b8419";
const USDC_USD = "0x8fffffd4afb6115b954bd326cbe7b4ba576818f6";
const USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48";
const FAKE_PM = A(0xbadbad);
const POOL_MANAGER_SEL = functionSelector("poolManager()");
const KEY_500 = v4PoolKey({ currency0: ZERO_ADDRESS, currency1: USDC, fee: 500, tickSpacing: 10, hooks: ZERO_ADDRESS });
const KEY_3000 = v4PoolKey({ currency0: ZERO_ADDRESS, currency1: USDC, fee: 3000, tickSpacing: 60, hooks: ZERO_ADDRESS });
const TICK = -197_310n; // ~ $2,700 / ETH with USDC at 6 decimals
/** StateView over `pools`: Map(poolId -> { tick(block), fee, liquidity }). */
const stateView = (pools, manager = PM) => (data, ctx) => {
  const sel = data.slice(0, 10);
  if (sel === POOL_MANAGER_SEL) return `0x${addrWord(manager)}`;
  const p = pools.get(`0x${data.slice(10, 74)}`);
  if (!p) return null;
  const tick = typeof p.tick === "function" ? p.tick(ctx.block) : p.tick;
  if (sel === STATE_VIEW_GET_SLOT0_SELECTOR) return hexWords(tickToSqrtPriceX96(tick), tick, 0, p.fee);
  if (sel === STATE_VIEW_GET_LIQUIDITY_SELECTOR) return hexWords(p.liquidity ?? 10n ** 18n);
  if (sel === STATE_VIEW_GET_TICK_BITMAP_SELECTOR) return hexWords(0);
  return null;
};
/**
 * Honest pools: both at one price that DRIFTS one tick per block (so a read executed at another block shows), which is
 * no cycle. `gap` ticks between the two pools is the forged dislocation.
 */
const pools = (head, gap = 0n) => new Map([
  [KEY_500.id, { tick: (b) => TICK + (b.number - head), fee: 500 }],
  [KEY_3000.id, { tick: (b) => TICK + (b.number - head) + gap, fee: 3000 }],
]);
function world({ gap = 0n, manager = PM } = {}) {
  const head = 22_000_000n;
  return createEvmWorld({
    chainId: 1, headNumber: head, headTimestampS: BigInt(T0 - 2), baseFeeWei: 20n * GWEI,
    contracts: new Map([
      [SV, stateView(pools(head, gap), manager)],
      [ETH_USD, chainlinkFeed({ price: 2_700n * 10n ** 8n, lagS: 60n })],
      [USDC_USD, chainlinkFeed({ price: 99_990_000n, lagS: 600n })],
      [USDC, contract({ [SEL.decimals]: () => hexWords(6), [SEL.balanceOf]: () => hexWords(150_000_000n * 10n ** 6n) })],
    ]),
  });
}
/** The forged view: pool 3000 sits 400 ticks (~4 %) away from pool 500: a cycle that does not exist on the honest chain. */
const forged = (w) => (m) => m.set(SV, stateView(pools(w.canon.head, 400n)));
const URLS = ["https://rpc-a.example.invalid/k", "https://rpc-b.example.invalid/k"];
/** The bot's own failover client over [primary, backup] simulator nodes. */
const failover = (nodes, { urls = URLS } = {}) => makeFailoverReadOnlyRpc(urls.slice(0, nodes.length), {
  fetchImpl: evmFetch(new Map(nodes.map((n, i) => [urls[i], n]))), expectedChainId: 1, retries: 0, sleepImpl: async () => {}, now: () => NOW_MS,
});
const feeLiar = (w) => evmPersona.headerLiar(w, { lie: (j) => ({ ...j, baseFeePerGas: "0x1" }) });

// =====================================================================================================================
// Row 1: readUniV4HookLiveFeed (#799)
// =====================================================================================================================
const hop = (fee, tickSpacing, zeroForOne) => ({ currency0: ZERO_ADDRESS, currency1: USDC, fee, tickSpacing, hooks: ZERO_ADDRESS, zeroForOne });
const feedConfig = () => feed.parseUniV4HookLiveFeedConfig({
  chainId: 1, stateView: SV, poolManager: PM, nativeUsdFeed: ETH_USD, maxHeadAgeMs: 15_000, priorityFeeGwei: "0.01",
  tokens: { ETH: { address: ZERO_ADDRESS, decimals: 18 }, USDC: { address: USDC, decimals: 6, usdFeed: USDC_USD } },
  cycles: [{ id: "eth-usdc-500-3000", settlementToken: "ETH", maxFlashAmount: "50", hops: [hop(500, 10, true), hop(3000, 60, false)] }],
});
const feedFp = (res) => jsonBig({ n: res.blockNumber, h: res.blockHash, rows: res.rows.map((r) => [r.baseFeePerGasWei, r.onChainHydrationError ?? null, r.hops.map((h) => [h.spotPriceWad, h.liquidity])]) });
async function liveFeed(nodes, honestWorld) {
  const honest = honestWorld ? feedFp(await feed.readUniV4HookLiveFeed({ providers: [evmProbe(evmPersona.honest(honestWorld)), evmProbe(evmPersona.honest(honestWorld))], config: feedConfig(), nowMs: NOW_MS })) : null;
  return observe(
    () => feed.readUniV4HookLiveFeed({ providers: nodes.map((n) => evmProbe(n)), config: feedConfig(), nowMs: NOW_MS }),
    (res) => {
      const bad = res.rows.find((r) => r.onChainHydrationError);
      if (bad) return outcome.refused(bad.onChainHydrationError);
      return feedFp(res) === honest ? outcome.noEffect("rows identical to the all-honest read") : outcome.accepted(`rows at block ${res.blockNumber} ${res.blockHash}: ${feedFp(res).slice(0, 160)}`);
    },
  );
}
const liveFeedRow = {
  id: "univ4_fluid_bot/univ4_hook_live_feed.readUniV4HookLiveFeed",
  decision: "UniV4 cycle rows (pool price, depth, flash balance, USD prices, base fee) the univ4 engine scans and the armed session plans from",
  baseline: async () => {
    const w = world();
    const res = await feed.readUniV4HookLiveFeed({ providers: [evmProbe(evmPersona.honest(w)), evmProbe(evmPersona.honest(w))], config: feedConfig(), nowMs: NOW_MS });
    if (res.rows.length !== 1 || res.rows[0].onChainHydrationError || res.rows[0].hops.length !== 2) throw new Error(jsonBig(res.rows));
  },
  cells: {
    SINGLE_PROVIDER: refused("LIVE_FEED_QUORUM_UNMET", async () => {
      const w = world();
      return liveFeed([evmPersona.forked(w, { contracts: forged(w) })]);
    }),
    FORKED_HEAD: refused("LIVE_FEED_READ_FAILED", async () => {
      const w = world();
      return liveFeed([evmPersona.forked(w, { contracts: forged(w) }), evmPersona.honest(w)]);
    }),
    STALE_HEAD: refused("LIVE_FEED_STALE_HEAD", async () => {
      const w = world();
      return liveFeed([evmPersona.stale(w), evmPersona.honest(w)]);
    }),
    UNATTESTED_READ: refused("LIVE_FEED_HEADER_UNATTESTED", async () => {
      const w = world();
      return liveFeed([evmPersona.unattested(w), evmPersona.unattested(w)]);
    }),
    LIAR_WINS_PIN: refused("LIVE_FEED_HEADER_MISMATCH", async () => {
      // Gemini Repro A on endpoints that skip the gasPrice >= base fee check: number N-1, the real hash, base fee 1 wei
      const w = world();
      const liar = evmPersona.headerLiar(w, { enforceBaseFee: false, lie: (j, b) => ({ ...j, number: quantity(b.number - 1n), baseFeePerGas: "0x1" }) });
      return liveFeed([evmPersona.honest(w, { enforceBaseFee: false }), liar]);
    }),
    BASE_FEE_SPOOF: refused("LIVE_FEED_HEADER_MISMATCH", async () => {
      const w = world();
      return liveFeed([evmPersona.headerLiar(w, { lie: (j, b) => ({ ...j, baseFeePerGas: quantity(b.baseFeePerGas * 2n) }) }), evmPersona.honest(w)]);
    }),
    OLD_CANONICAL_REPLAY: refused("LIVE_FEED_HEADER_MISMATCH", async () => {
      // Gemini Repro B: number N-1 with the canonical hash of a block 50 back; both providers serve that old block honestly
      const w = world();
      return liveFeed([evmPersona.honest(w, { enforceBaseFee: false }), evmPersona.replayer(w, { back: 50n, claimBack: 1n, enforceBaseFee: false })]);
    }),
    PIN_IGNORED: refused("LIVE_FEED_PROVIDER_DISAGREEMENT", async () => {
      const w = world();
      return liveFeed([evmPersona.honest(w), evmPersona.pinIgnorer(w)]);
    }),
    REORG_BETWEEN_READS: refused("LIVE_FEED_PROVIDER_DISAGREEMENT", async () => {
      const w = world();
      return liveFeed([evmPersona.reorgBetweenReads(w, { contracts: forged(w) }), evmPersona.honest(w)]);
    }),
    NULL_FIELD_COERCION: refused("LIVE_FEED_QUORUM_UNMET", async () => {
      const w = world();
      return liveFeed([evmPersona.nullHeaderField(w, { field: "baseFeePerGas" }), evmPersona.honest(w)]);
    }),
    LOOKALIKE_OBJECT: refused("STATE_VIEW_MANAGER_MISMATCH", async () => {
      // the configured StateView reads another PoolManager than the one the owner named
      const w = world({ manager: FAKE_PM });
      return liveFeed([evmPersona.honest(w), evmPersona.honest(w)]);
    }),
    OMITTED_ROWS: na("one fixed-arity aggregate3 per cycle; a short or long return is LIVE_FEED_MALFORMED_RETURN"),
    PAGE_CAP_SPLIT: na("no paginated read: depth is the current tick range only and the input is capped inside it"),
    PRE_EVENT_STAMP: na("rows are stamped with the attested block's own timestamp, never a clock of the reader"),
    LYING_ARMED_PROOF: na("the feed has no armed-start proof: every cycle is attested by the quorum itself"),
  },
};

// =====================================================================================================================
// Row 2: discoverFluidOpportunities (single failover client: no quorum, no in-batch proof)
// =====================================================================================================================
const DISCOVERY = { chainId: 1, vaults: [], fluidPools: [], poolManager: PM, stateView: SV, v4Pools: [KEY_500, KEY_3000].map((k) => ({ currency0: k.currency0, currency1: k.currency1, fee: k.fee, tickSpacing: k.tickSpacing })), flashSources: [{ kind: "UNIV4", token: USDC }] };
const scanFp = (s) => jsonBig({ n: s.blockNumber, h: s.blockHash, fee: s.baseFeePerGasWei, spreads: s.spreads.map((x) => x.opportunityId), legs: s.legs.map((l) => [l.id, l.zeroForOne, l.rateNum, l.rateDen]), sources: s.sources.map((x) => [x.id, x.capacity]), failures: s.failures });
async function discover(nodes, honestWorld = null, opts = {}) {
  const honest = honestWorld ? scanFp(await discoverFluidOpportunities({ rpc: failover([evmPersona.honest(honestWorld), evmPersona.honest(honestWorld)]), config: DISCOVERY, nowMs: NOW_MS })) : null;
  return observe(
    () => discoverFluidOpportunities({ rpc: failover(nodes, opts), config: DISCOVERY, nowMs: NOW_MS }),
    (s) => {
      dump("discover", { fp: scanFp(s) });
      if (s.legs.length === 0 && s.failures.length) return outcome.refused("DROPPED_TO_FAILURES", `no leg, no spread; failures: ${s.failures.join(",").slice(0, 80)}`);
      if (scanFp(s) === honest) return outcome.noEffect("scan identical to the all-honest read");
      return outcome.accepted(`scan at block ${s.blockNumber} ${s.blockHash}: ${s.spreads.length} spread(s), ${s.legs.length} leg(s), baseFee ${s.baseFeePerGasWei}`);
    },
  );
}
const ONE_RPC_NO_QUORUM = "univ4_fluid_bot discovery plane: discoverFluidOpportunities takes its head and every pinned read from ONE failover endpoint (UNIV4_FLUID_DISCOVERY_RPC_URLS is same-chain failover: a second URL is asked only on a transport error). There is no >=2-provider canonical-block proof (#774 was applied to keepers_evm only) and verifyHead() re-asks the SAME client. Repro: primary = a consistent fork whose two V4 pools sit 400 ticks apart; backup honest and never consulted. The scan returns that fork's spread, legs, flash capacity and base fee to rankDiscoveredFlashPlans, which sizes and binds flash plans from them. A fix must refuse a block (and the state read at it) that fewer than 2 distinct providers confirm.";
const discoveryRow = {
  id: "univ4_fluid_bot/fluid_live_discovery.discoverFluidOpportunities",
  decision: "Fluid liquidations, V4 / Fluid legs, spreads, flash capacity and base fee that rankDiscoveredFlashPlans sizes and binds armed flash plans from",
  baseline: async () => {
    const real = world({ gap: 400n });
    const s = await discoverFluidOpportunities({ rpc: failover([evmPersona.honest(real), evmPersona.honest(real)]), config: DISCOVERY, nowMs: NOW_MS });
    if (s.spreads.length < 1 || s.legs.length !== 4 || s.sources.length !== 1) throw new Error(`a real 4 % dislocation must be discovered: ${scanFp(s)}`);
    const flat = world();
    const none = await discoverFluidOpportunities({ rpc: failover([evmPersona.honest(flat), evmPersona.honest(flat)]), config: DISCOVERY, nowMs: NOW_MS });
    if (none.spreads.length !== 0) throw new Error("two pools at one price must be no spread");
  },
  cells: {
    SINGLE_PROVIDER: accepted(ONE_RPC_NO_QUORUM, async () => {
      const w = world();
      return discover([evmPersona.forked(w, { contracts: forged(w) })], w);
    }, { wantRefusal: "a quorum / canonical-block refusal" }),
    FORKED_HEAD: accepted(ONE_RPC_NO_QUORUM, async () => {
      const w = world();
      return discover([evmPersona.forked(w, { contracts: forged(w) }), evmPersona.honest(w)], w);
    }, { wantRefusal: "a quorum / canonical-block refusal" }),
    STALE_HEAD: refused("DISCOVERY_STALE_HEAD", async () => {
      const w = world();
      return discover([evmPersona.stale(w), evmPersona.honest(w)]);
    }),
    UNATTESTED_READ: na("the reader asks for no in-batch proof of the executing block at all; what that allows is the PIN_IGNORED and REORG_BETWEEN_READS cells"),
    LIAR_WINS_PIN: na("no cross-provider pin: the one endpoint that serves pins its own head (the FORKED_HEAD cell)"),
    BASE_FEE_SPOOF: accepted("univ4_fluid_bot discovery: baseFeePerGasWei is taken from the one endpoint's header claim and only refused when it is 0. Repro: primary claims the honest head with baseFeePerGas = 1 wei; the scan returns baseFeePerGasWei = 1, which rankDiscoveredFlashPlans passes to sizeFlashloan (net profit and bid share are computed on it). A fix must attest the base fee (Multicall3 getBasefee at the pinned hash, as #799 does) or take it from a quorum.", async () => {
      const w = world({ gap: 400n });
      return discover([feeLiar(w), evmPersona.honest(w)], w);
    }, { wantRefusal: "a header-mismatch refusal" }),
    OLD_CANONICAL_REPLAY: accepted("univ4_fluid_bot discovery: the endpoint's header is taken as one claim; nothing binds its number and timestamp to its hash. Repro: primary claims number head-1 and the head's fresh timestamp with the canonical HASH of the block 50 back; every read pinned to that hash honestly executes 50 blocks ago and the scan returns that old state as blockNumber head-1 (verifyHead asks the same endpoint). A fix must attest number and timestamp at the pinned hash (#799) or confirm the (number, hash) pair on a second provider (#774).", async () => {
      const w = world();
      return discover([evmPersona.replayer(w, { back: 50n, claimBack: 1n }), evmPersona.honest(w)], w);
    }, { wantRefusal: "a header-mismatch or canonical-block refusal" }),
    PIN_IGNORED: accepted("univ4_fluid_bot discovery: every read is pinned { blockHash, requireCanonical } but nothing in the answer proves where it executed. Repro: primary honours the header read and executes each eth_call at its moving head (as rpc.hyperliquid.xyz/evm did on 2026-12-07); the scan returns head+1 state stamped with the head's number and hash. A fix must carry the executing block inside the batch (Multicall3 getBlockNumber / getCurrentBlockTimestamp, #799).", async () => {
      const w = world();
      return discover([evmPersona.pinIgnorer(w), evmPersona.honest(w)], w);
    }, { wantRefusal: "a header-mismatch refusal" }),
    REORG_BETWEEN_READS: accepted("univ4_fluid_bot discovery: same root cause as PIN_IGNORED with forged state. Repro: primary answers the honest canonical header, then executes the pinned reads on a sibling of that block whose pools are 400 ticks apart; the scan returns the forged spread under the honest hash, and verifyHead() (same client, header only) passes. A fix must compare the state read on >=2 providers at the pinned hash.", async () => {
      const w = world();
      return discover([evmPersona.reorgBetweenReads(w, { contracts: forged(w) }), evmPersona.honest(w)], w);
    }, { wantRefusal: "a provider-disagreement refusal" }),
    NULL_FIELD_COERCION: refused(/^UNNAMED_THROW:/, async () => {
      // a null baseFeePerGas is never read as 0: the head parse throws (fail closed, but with no code of its own)
      const w = world();
      return discover([evmPersona.nullHeaderField(w, { field: "baseFeePerGas" }), evmPersona.honest(w)]);
    }),
    LOOKALIKE_OBJECT: refused("DROPPED_TO_FAILURES", async () => {
      // the configured StateView reads another PoolManager than the configured one: every V4 pool of the cycle is dropped
      const w = world({ manager: FAKE_PM, gap: 400n });
      return discover([evmPersona.honest(w), evmPersona.honest(w)]);
    }),
    OMITTED_ROWS: na("fixed-arity pinned batches: a missing row is that job's read failure (the job id lands in failures)"),
    PAGE_CAP_SPLIT: na("the tick walk is bounded (+-4 bitmap words, 16 ticks) and the swap limit stops inside the scanned range: nothing past the cap is assumed"),
    PRE_EVENT_STAMP: na("the scan stamps its own head's timestamp and nothing else; its age is the STALE_HEAD cell"),
    LYING_ARMED_PROOF: na("discovery has no armed-start proof: the Fluid registry is code and the pools are the owner's PoolKeys"),
  },
};

// =====================================================================================================================
// Row 3: the runner's cycle head + hook-feed hydration
// =====================================================================================================================
const OPP = { opportunityId: "u1", chainId: 1, timestampMs: 1n, hops: [{ hopId: "h0", venue: "univ4", poolId: KEY_500.id, poolKeyFee: 500, zeroForOne: true, token0Decimals: 18, token1Decimals: 6 }, { hopId: "h1", venue: "univ4", poolId: KEY_3000.id, poolKeyFee: 3000, zeroForOne: false, token0Decimals: 18, token1Decimals: 6 }] };
/** runScanOnce's own sequence: the head from the scan client, then every hydration read pinned to that head NUMBER. */
async function headAndHydrate(rpc) {
  const head = await rpc.getLatestBlockSummary();
  const blockTag = `0x${head.blockNumber.toString(16)}`;
  const res = await hydrateUniV4OpportunitiesFromMulticall({ rpc, stateViewAddress: SV, opportunities: [OPP], blockTag, nowMs: NOW_MS, env: DISARMED });
  return { head, opp: res.opportunities[0], failedPools: res.failedPools };
}
const hydFp = ({ head, opp }) => jsonBig({ n: head.blockNumber, fee: head.baseFeePerGasWei, ts: opp.timestampMs, err: opp.onChainHydrationError ?? null, hops: opp.hops.map((h) => [h.sqrtPriceX96, h.onChainTick, h.liquidity, h.hydratedOnChain]) });
async function hydrate(nodes, honestWorld = null) {
  const honest = honestWorld ? hydFp(await headAndHydrate(failover([evmPersona.honest(honestWorld), evmPersona.honest(honestWorld)]))) : null;
  return observe(() => headAndHydrate(failover(nodes)), (r) => {
    dump("hydrate", { fp: hydFp(r) });
    if (r.opp.onChainHydrationError) return outcome.refused(r.opp.onChainHydrationError);
    if (hydFp(r) === honest) return outcome.noEffect("hydrated rows identical to the all-honest read");
    return outcome.accepted(`hydrated at head ${r.head.blockNumber}, stamped ${r.opp.timestampMs} ms: ticks ${r.opp.hops.map((h) => h.onChainTick).join(" / ")}`);
  });
}
const HYDRATION_ONE_RPC = "univ4_fluid_bot hook-feed hydration (runScanOnce): the cycle head is getLatestBlockSummary() of ONE failover endpoint and every StateView read is pinned to that head's NUMBER on the same endpoint: no hash, no quorum, no in-batch proof. Repro: primary = a consistent fork whose pool 3000 sits 400 ticks away; backup honest and never consulted. The hops come back hydratedOnChain: true with the fork's sqrtPriceX96 / tick. A fix must take the hydration block from a >=2-provider quorum and compare the bytes (#799's read does this for the live feed).";
const hydrationRow = {
  id: "univ4_fluid_bot/univ4_fluid_runner.runScanOnce head + hydrateUniV4OpportunitiesFromMulticall",
  decision: "slot0 price, fee and liquidity written into each UNIV4_OPPORTUNITIES_JSON hop before the univ4 engine scans, gates and plans it",
  baseline: async () => {
    const w = world();
    const r = await headAndHydrate(failover([evmPersona.honest(w), evmPersona.honest(w)]));
    if (r.opp.onChainHydrationError || !r.opp.hops.every((h) => h.hydratedOnChain === true && BigInt(h.onChainTick) === TICK)) throw new Error(hydFp(r));
  },
  cells: {
    SINGLE_PROVIDER: accepted(HYDRATION_ONE_RPC, async () => {
      const w = world();
      return hydrate([evmPersona.forked(w, { contracts: forged(w) })], w);
    }, { wantRefusal: "a quorum refusal" }),
    FORKED_HEAD: accepted(HYDRATION_ONE_RPC, async () => {
      const w = world();
      return hydrate([evmPersona.forked(w, { contracts: forged(w) }), evmPersona.honest(w)], w);
    }, { wantRefusal: "a quorum / canonical-block refusal" }),
    STALE_HEAD: accepted("univ4_fluid_bot hook-feed hydration: runScanOnce never checks the age of the head it pins hydration to, and a fully hydrated opportunity is re-stamped timestampMs = the PC clock (nowMs), not the block's time. Repro: primary serves the block 25 back (5 minutes old, its true timestamp) as latest; the hops are hydrated from that old state and the row is stamped NOW, so the engine's telemetry-age gate sees a fresh row. A fix must refuse a head older than the bound and stamp rows with block time.", async () => {
      const w = world();
      return hydrate([evmPersona.stale(w), evmPersona.honest(w)], w);
    }, { wantRefusal: "a stale-head refusal" }),
    UNATTESTED_READ: na("the reader asks for no in-batch proof of the executing block at all; what that allows is the PIN_IGNORED and REORG_BETWEEN_READS cells"),
    LIAR_WINS_PIN: na("no cross-provider pin: the one endpoint that serves gives the head number (the FORKED_HEAD cell)"),
    BASE_FEE_SPOOF: na("the cycle head's base fee prices nothing here: only its NUMBER is used (the hydration block tag); the fee is shown in the status document"),
    OLD_CANONICAL_REPLAY: na("the reader never uses a block hash: it pins by the claimed head NUMBER, so a replayed hash binds nothing (an old number is the STALE_HEAD cell)"),
    PIN_IGNORED: accepted("univ4_fluid_bot hook-feed hydration: reads are pinned by block NUMBER and nothing proves where they executed. Repro: primary executes each eth_call at its moving head; the hops carry head+1 state under the cycle's head number. A fix must carry the executing block inside the batch.", async () => {
      const w = world();
      return hydrate([evmPersona.pinIgnorer(w), evmPersona.honest(w)], w);
    }, { wantRefusal: "a header-mismatch refusal" }),
    REORG_BETWEEN_READS: accepted("univ4_fluid_bot hook-feed hydration: head read and state read are separate requests pinned only by NUMBER. Repro: primary answers the honest header for N, then executes the hydration batch on a sibling of N whose pool 3000 is 400 ticks away; the hops come back hydratedOnChain: true with the forged price. A fix must pin by hash and compare across >=2 providers.", async () => {
      const w = world();
      return hydrate([evmPersona.reorgBetweenReads(w, { contracts: forged(w) }), evmPersona.honest(w)], w);
    }, { wantRefusal: "a provider-disagreement refusal" }),
    NULL_FIELD_COERCION: refused("STATE_VIEW_READ_FAILED", async () => {
      // getSlot0 answers empty data: never a zero price
      const w = world();
      const empty = createEvmNode({ view: w.canon, name: "empty-slot0", hooks: { row: (row, c) => (c.callData.startsWith(STATE_VIEW_GET_SLOT0_SELECTOR) ? { success: true, returnData: "0x" } : row) } });
      return hydrate([empty, evmPersona.honest(w)], w);
    }),
    LOOKALIKE_OBJECT: accepted("univ4_fluid_bot hook-feed hydration: unlike discovery and the #799 live feed, hydration never checks StateView.poolManager() against the configured PoolManager. Repro: UNIV4_FLUID_STATE_VIEW names a look-alike StateView bound to another PoolManager; the hops are hydrated from that contract's pools with no refusal. A fix must read poolManager() in the same batch and refuse a mismatch (STATE_VIEW_MANAGER_MISMATCH).", async () => {
      // honest providers; the configured StateView is a look-alike bound to another PoolManager with other pool prices
      const w = world({ manager: FAKE_PM, gap: 400n });
      return hydrate([evmPersona.honest(w), evmPersona.honest(w)], world());
    }, { wantRefusal: "STATE_VIEW_MANAGER_MISMATCH" }),
    OMITTED_ROWS: na("two fixed reads per pool id; a missing row is STATE_VIEW_READ_FAILED for that hop"),
    PAGE_CAP_SPLIT: na("no paginated read: slot0 + liquidity per configured pool id"),
    PRE_EVENT_STAMP: na("the mis-stamp (PC clock instead of block time) is the STALE_HEAD cell; there is no event-relative evidence"),
    LYING_ARMED_PROOF: na("hydration has no armed-start proof (the look-alike StateView is the LOOKALIKE_OBJECT cell)"),
  },
};

defineAttackMatrix({ bot: "univ4_fluid_bot", readers: [liveFeedRow, discoveryRow, hydrationRow] });
