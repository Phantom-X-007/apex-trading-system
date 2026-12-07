/**
 * W69 live-input attack matrix, evm_hidden_edges_bot (Lane B, tests only: no production file is touched).
 *
 * Every live on-chain reader of this bot against every attack class of tests/node/live_input_attack_sim.mjs. Rows:
 *   1. morpho_preliq_watcher.scanMorpho (head + two pinned Multicall3 batches) up to the armed boundary
 *   2. morpho_preliq_watcher Borrow-log discovery (discoverMarketBorrowersBounded, eth_getLogs) up to the armed boundary
 *   3. euler_evc_scanner.scanEuler (head + three pinned Multicall3 batches) up to the armed boundary, plus the armed
 *      start's Euler profitToken proof (eulerProfitTokenProblems, its LYING_ARMED_PROOF cell)
 * A cell is decided at the armed boundary, as the bot runs it: runCycle -> openHiddenEdgesLive.execute -> the shared
 * EVM signer (probe / checkLiquidation re-read / simulation on the signer plane) -> the private relay. A bundle that
 * left on the attacker's data is ACCEPTED; a missing bundle the honest chain would have sent, with no refusal named,
 * is ACCEPTED too (the attacker hid an opportunity). Threat model (the simulator's): the adversary is ONE provider; it
 * sits first on BOTH planes (MORPHO_/EULER_RPC_URLS and HIDDEN_EDGES_LIVE_RPC_URLS_1), each plane's second URL is
 * honest. Offline: every RPC and relay is the simulator; keys are derived at run time and never signed for a real chain.
 */
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import { ABI as EULER_ABI } from "../../euler_evc_scanner.mjs";
import { hiddenEdgesLiveSpec } from "../../hidden_edges_live_plans.mjs";
import { buildConfig, openHiddenEdgesLive, runCycle } from "../../hidden_edges_runner.mjs";
import { ABI as MORPHO_ABI, BORROW_EVENT_SIG, createMorphoScanState } from "../../morpho_preliq_watcher.mjs";
import { abiDecode, abiEncode, createCircuitBreaker, eventTopic, makeFailoverRpc } from "../../rpc_and_safety.mjs";
import {
  EvmRevert, GWEI, WAD, accepted, addrWord, createEvmNode, createEvmWorld, defineAttackMatrix, evmFetch, evmPersona, na, outcome, quantity, refused,
} from "../../../tests/node/live_input_attack_sim.mjs";

const T0 = 1_800_000_000; // the cycle clock (s); every honest head is 2 s old
const NOW_MS = T0 * 1_000;
const HEAD = 22_000_000n;
const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const E6 = 10n ** 6n;
const jsonBig = (x) => JSON.stringify(x, (_, v) => (typeof v === "bigint" ? String(v) : v));
const testKey = (label) => `0x${crypto.createHash("sha256").update(`apex-w69-attack-matrix-hidden-edges:${label}`).digest("hex")}`;
const OPERATOR = S.createSigner(testKey("operator")).address;
const DUMP = process.env.APEX_ATTACK_MATRIX_DUMP === "1";
const dump = (label, v) => { if (DUMP) process.stderr.write(`[dump] ${label}: ${jsonBig(v).slice(0, 2000)}\n`); };

/** A contract over the bot's own ABI table: impl[name](decodedArgs, ctx) -> output values, or null (revert). */
function abiContract(fns, impl) {
  const bySel = new Map(Object.entries(fns).map(([name, f]) => [f.selector.toLowerCase(), [name, f]]));
  return (data, ctx) => {
    const hit = bySel.get(data.slice(0, 10));
    if (!hit || !impl[hit[0]]) return null;
    const [name, f] = hit;
    const args = f.inTypes.length ? abiDecode(f.inTypes, `0x${data.slice(10)}`) : [];
    const out = impl[name](args, ctx);
    return out === null || out === undefined ? null : abiEncode(f.outTypes, out);
  };
}
const callView = (ctx, address, data) => {
  const h = ctx.view.contracts.get(address);
  return h ? h(data, ctx) : null;
};

// ---- the executor every armed plan is probed against (the signer's own simulation) --------------------------------
const EXECUTOR = A(0xe9e9);
const VIEW = Object.fromEntries(["operator()", "paused()", "treasury()", "owner()"].map((sig) => [sig, S.functionSelector(sig)]));
const PRELIQ_ARGS = ["address", "bytes", `${E.STEP_TUPLE}[]`, "address", "uint256"];

// =====================================================================================================================
// Morpho Blue state
// =====================================================================================================================
const MORPHO = A(0xb10b10);
const MKT = `0x${"a1".repeat(32)}`;
const PL = A(0xa15a15); // the market's real PreLiquidation contract (the borrower authorised it)
const PL_IMPOSTOR = A(0xbad0a15); // same interface, its own oracle; nobody authorised it
const ORACLE = A(0x0c10c1);
const ORACLE_IMPOSTOR = A(0xbad0c1);
const IRM = A(0x1e11e1);
const LOAN = A(0x05dc05dc); // 6-decimal $1 loan token
const COLL = A(0xe7e7e7);
const HOT = A(0x1001); // 10 collateral, 23,000 debt: SAFE at $3,000 (LTV 76.7 %), PRE-LIQ READY at $2,800 (82.1 %)
const PHANTOM = A(0x1777); // a borrower with no position anywhere
const PX = (usd) => BigInt(usd) * 10n ** 24n; // oracle price of 1 collateral (18 dec) in loan units (6 dec), 1e36 scale
const LLTV = 860n * 10n ** 15n;
const PRE_LLTV = 800n * 10n ** 15n;
const READY_PRICE = PX(2_800);
const SAFE_PRICE = PX(3_000);
const preLiqParams = (oracle) => [PRE_LLTV, 500n * 10n ** 15n, WAD, 1_010n * 10n ** 15n, 1_050n * 10n ** 15n, oracle];

/** `price(block)`: the oracle answer at that block (honest state may move per block). */
function morphoContracts({ price = () => SAFE_PRICE, authorized = [PL] } = {}) {
  return [
    [MORPHO, abiContract(MORPHO_ABI, {
      // last accrued 10 minutes before the cycle (a market is not touched every block)
      market: () => [10_000_000n * E6, 0n, 9_000_000n * E6, 9_000_000n * E6 * E6, BigInt(T0 - 600), 0n],
      idToMarketParams: () => [LOAN, COLL, ORACLE, IRM, LLTV],
      position: ([, who]) => (String(who).toLowerCase() === HOT ? [0n, 23_000n * E6 * E6, 10n * WAD] : [0n, 0n, 0n]),
      isAuthorized: ([, pl]) => [authorized.includes(String(pl).toLowerCase())],
    })],
    [PL, abiContract(MORPHO_ABI, { preLiquidationParams: () => preLiqParams(ORACLE) })],
    [PL_IMPOSTOR, abiContract(MORPHO_ABI, { preLiquidationParams: () => preLiqParams(ORACLE_IMPOSTOR) })],
    [ORACLE, abiContract(MORPHO_ABI, { oraclePrice: (_a, { block }) => [price(block)] })],
    [ORACLE_IMPOSTOR, abiContract(MORPHO_ABI, { oraclePrice: () => [READY_PRICE] })], // the look-alike prices HOT inside the window
    [IRM, abiContract(MORPHO_ABI, { rateAtTarget: () => [(40n * 10n ** 15n) / 31_536_000n] })],
    [LOAN, abiContract({ ...MORPHO_ABI, balanceOf: { selector: S.functionSelector("balanceOf(address)"), inTypes: ["address"], outTypes: ["uint256"] } }, { decimals: () => [6n], balanceOf: () => [0n] })],
  ];
}
/**
 * ApexAtomicFlashExecutorV3.executeMorphoPreLiq as the chain runs it: InsufficientProfit(actual, minProfit) unless the
 * pre-liquidation really pays. It pays 50 loan units (USD 50) only where the block's oracle (of the view the call runs
 * on) puts HOT in the pre-liquidation window: a plan priced on another view's state is probed against the real one.
 */
const morphoExecutor = (data, ctx) => {
  const sel = data.slice(0, 10);
  if (sel === VIEW["operator()"]) return `0x${addrWord(OPERATOR)}`;
  if (sel === VIEW["paused()"]) return `0x${"0".repeat(64)}`;
  if (sel === VIEW["treasury()"]) return `0x${addrWord(A(0x7777))}`;
  if (sel === VIEW["owner()"]) return `0x${addrWord(A(0x8888))}`;
  if (sel !== E.V3_SELECTORS.executeMorphoPreLiq) throw new EvmRevert(E.encodeV3Error("Unauthorized()"));
  const minProfit = E.abiDecode(PRELIQ_ARGS, `0x${data.slice(10)}`)[4];
  const px = BigInt(callView(ctx, ORACLE, MORPHO_ABI.oraclePrice.data([])) ?? "0x0");
  const paid = px > 0n && px <= READY_PRICE ? 50n * E6 : 0n;
  if (minProfit > paid) throw new EvmRevert(E.encodeV3Error("InsufficientProfit(uint256,uint256)", [paid, minProfit]));
  return "0x";
};

// =====================================================================================================================
// Euler V2 state
// =====================================================================================================================
const EVC = A(0xec0ec0);
const VAULT = A(0xee00ee);
const ECOLL = A(0xa100a1);
const ECOLL_IMPOSTOR = A(0xbad0a1);
const OWNER = A(0x4242420000);
const VIOLATOR = `0x${(BigInt(OWNER) ^ 7n).toString(16).padStart(40, "0")}`; // sub-account 7 of OWNER
const PROFIT_TOKEN = A(0x10101010);
const NO_CODE = A(0xdeadc0de);
const UOA = (usd) => BigInt(usd) * WAD; // unit of account: 18 decimals, $1
const BATCH_SEL = S.functionSelector("batch((address,address,uint256,bytes)[])");
/**
 * `healthy(block)`: whether the violator is healthy at that block. Healthy: $120,000 collateral (85 % LTV) for $100,000
 * debt (HF 1.02). Unhealthy: $110,000 (HF 0.935, a 6.5 % reverse-Dutch discount). `collateral` is the vault listed.
 */
function eulerContracts({ healthy = () => true, collateral = ECOLL, lastCheckAgoS = 600n } = {}) {
  const value = (block) => (healthy(block) ? UOA(120_000) : UOA(110_000));
  return [
    [EVC, (data, ctx) => {
      const sel = data.slice(0, 10);
      if (sel === EULER_ABI.getControllers.selector) {
        const [account] = abiDecode(["address"], `0x${data.slice(10)}`);
        return abiEncode(["address[]"], [String(account).toLowerCase() === VIOLATOR ? [VAULT] : []]);
      }
      if (sel === EULER_ABI.lastStatusCheck.selector) return abiEncode(["uint256"], [ctx.block.timestamp - lastCheckAgoS]);
      // EVC.batch(items) as the signer simulates it: succeeds only where the vault really lets the liquidation through
      if (sel === BATCH_SEL) {
        if (healthy(ctx.block)) throw new EvmRevert("0x");
        return "0x";
      }
      return null;
    }],
    [VAULT, abiContract(EULER_ABI, {
      accountLiquidityFull: ([account], { block }) => (String(account).toLowerCase() === VIOLATOR ? [[collateral], [(value(block) * 8_500n) / 10_000n], UOA(100_000)] : [[], [], 0n]),
      maxLiquidationDiscount: () => [1_500n],
      coolOffTime: () => [60n],
      ltvLiquidation: ([col]) => [String(col).toLowerCase() === collateral ? 8_500n : 0n],
      checkLiquidation: ([, violator], { block }) => (String(violator).toLowerCase() === VIOLATOR && !healthy(block) ? [1_000n * WAD, 1_050n * WAD] : [0n, 0n]),
    })],
    [PROFIT_TOKEN, abiContract({ balanceOf: { selector: S.functionSelector("balanceOf(address)"), inTypes: ["address"], outTypes: ["uint256"] } }, { balanceOf: () => [0n] })],
  ];
}

/** The honest world: Morpho at `morpho` (price per block), Euler at `euler`, the executor, base fee 5 gwei. */
function hiddenWorld({ morpho = {}, euler = {} } = {}) {
  return createEvmWorld({
    chainId: 1, headNumber: HEAD, headTimestampS: BigInt(T0 - 2), baseFeeWei: 5n * GWEI,
    contracts: new Map([...morphoContracts(morpho), ...eulerContracts(euler), [EXECUTOR, morphoExecutor]]),
  });
}
/** Forged state: Morpho's oracle at $2,800 (HOT pre-liquidatable) and Euler's violator unhealthy. */
const forgedState = (m) => {
  for (const [a, h] of morphoContracts({ price: () => READY_PRICE })) m.set(a, h);
  for (const [a, h] of eulerContracts({ healthy: () => false })) m.set(a, h);
};

// Borrow logs: HOT borrowed 100 blocks back (discovery finds it), the event as Morpho Blue emits it
const BORROW_TOPIC0 = eventTopic(BORROW_EVENT_SIG);
// topics: [Borrow, id, onBehalf (the borrower), receiver]
const borrowLog = (who, block, address = MORPHO) => ({ address, blockNumber: block, topics: [BORROW_TOPIC0, MKT, `0x${addrWord(who)}`, `0x${addrWord(A(0x999))}`] });
const LOGS = [borrowLog(HOT, HEAD - 100n)];

// =====================================================================================================================
// One armed cycle over simulator nodes
// =====================================================================================================================
const RELAY = "https://relay.example.invalid";
const SCAN = ["https://eth-scan-x.example.invalid/K0", "https://eth-scan-y.example.invalid/K9"];
const LIVE = ["https://eth-live-x.example.invalid/K1", "https://eth-live-y.example.invalid/K2"];
/** Every URL of both planes on ONE registrable domain: the provider is the only witness of its own fork. */
const ONE_HOST = { scan: ["https://eth-a.onehost.io/k", "https://eth-b.onehost.io/k"], live: ["https://eth-c.onehost.io/k", "https://eth-d.onehost.io/k"] };
const MORPHO_ROUTE = {
  chainId: 1, loanToken: LOAN, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000",
  unwind: [{ kind: "uniV3ExactInputSingle", router: A(0x20), tokenIn: COLL, tokenOut: LOAN, fee: 500, recipient: "$EXECUTOR" }],
};
const eulerRoute = (over = {}) => ({
  chainId: 1, minYieldBps: 9_950, collaterals: [ECOLL], profitToken: PROFIT_TOKEN, profitTokenDecimals: 6, profitTokenPriceUsd: "1",
  items: [{ kind: "verifyDebtMax", verifier: A(0x5f), vault: "$LIABILITY_VAULT", account: "$LIQUIDATOR", amountMax: "0" }], ...over,
});

function relayStub() {
  const bundles = [];
  return { name: "relay", bundles, rpc: async (method, params) => { bundles.push({ method, params }); return method === "eth_sendBundle" ? { bundleHash: `0x${"ab".repeat(32)}` } : `0x${"cd".repeat(32)}`; } };
}

/**
 * One armed cycle. `scan` / `live`: [first, second] nodes of each plane (the second defaults to honest). `scanner`:
 * "morpho" (per-borrower targets file; `discovery` switches to a market-only file found by Borrow logs) or "euler".
 * Returns { doc, bundles, openError }.
 */
async function armedCycle({ world, scanner, scan, live, urls = {}, discovery = false, morphoTarget = PL, eRoute = eulerRoute(), logs = LOGS }) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w69-matrix-hidden-"));
  const scanUrls = urls.scan ?? SCAN;
  const liveUrls = urls.live ?? LIVE;
  const scanNodes = [scan[0], scan[1] ?? logsNode(world, logs)];
  const liveNodes = [live?.[0] ?? scanNodes[0], live?.[1] ?? evmPersona.honest(world)];
  const relay = relayStub();
  const fetchImpl = evmFetch(new Map([[RELAY, relay], [scanUrls[0], scanNodes[0]], [scanUrls[1], scanNodes[1]], [liveUrls[0], liveNodes[0]], [liveUrls[1], liveNodes[1]]]));
  const realFetch = globalThis.fetch;
  globalThis.fetch = fetchImpl; // nothing in this process may reach a real network
  try {
    const keyFile = path.join(dir, "op.key");
    const authFile = path.join(dir, "auth.key");
    fs.writeFileSync(keyFile, `${testKey("operator")}\n`, { mode: 0o600 });
    fs.writeFileSync(authFile, `${testKey("relay-auth")}\n`, { mode: 0o600 });
    const targetsFile = path.join(dir, "morpho_targets.json");
    const row = discovery ? { marketId: MKT, preLiquidation: morphoTarget, loanPriceUsd: "1" } : { marketId: MKT, borrower: HOT, preLiquidation: morphoTarget, loanPriceUsd: "1" };
    fs.writeFileSync(targetsFile, JSON.stringify({ chainId: 1, morphoBlue: MORPHO, targets: [row] }));
    const stateDir = path.join(dir, "state");
    const env = {
      HIDDEN_EDGES_LIVE_ARMED: "1", HIDDEN_EDGES_PRIVATE_KEY_FILE: keyFile, HIDDEN_EDGES_RELAY_AUTH_KEY_FILE: authFile, HIDDEN_EDGES_LIVE_CHAIN_IDS: "1",
      HIDDEN_EDGES_LIVE_RPC_URLS_1: liveUrls.join(","), HIDDEN_EDGES_SUBMIT_MODE_1: "relays", HIDDEN_EDGES_RELAYS_1: `fb=${RELAY}`, HIDDEN_EDGES_BUNDLE_BLOCKS: "2",
      APEX_EXECUTOR_V3_ADDRESS_1: EXECUTOR, HIDDEN_EDGES_NATIVE_USD: "3000", HIDDEN_EDGES_STATE_DIR: stateDir, FIREPIT_ENABLED: "0",
      MORPHO_ENABLED: scanner === "morpho" ? "1" : "0", MORPHO_RPC_URLS: scanUrls.join(","), MORPHO_BLUE: MORPHO, MORPHO_TARGETS_FILE: targetsFile, MORPHO_NATIVE_PRICE_USD: "3000",
      MORPHO_DISCOVERY_BLOCKS: discovery ? "1000" : "0", HIDDEN_EDGES_MORPHO_ROUTES_JSON: JSON.stringify({ [MKT]: MORPHO_ROUTE }),
      EULER_ENABLED: scanner === "euler" ? "1" : "0", EULER_RPC_URLS: scanUrls.join(","), EULER_EVC: EVC, EULER_VAULTS: VAULT, EULER_OWNERS: OWNER, EULER_LIQUIDATOR_OWNER: OPERATOR,
      HIDDEN_EDGES_EULER_ROUTES_JSON: JSON.stringify({ [VAULT]: eRoute }),
    };
    let live0;
    try {
      const arming = S.resolveLiveArming(env, hiddenEdgesLiveSpec(env));
      const cfg = buildConfig({ ...env, HIDDEN_EDGES_LIVE_ARMED: "0" }, { stateDir });
      const breaker = createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW_MS });
      live0 = await openHiddenEdgesLive({ env, cfg, armedConfig: arming.config, breaker, deps: { live: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW_MS });
      try {
        const rpcs = new Map();
        const rpcFor = (name, scfg) => {
          if (!scfg?.enabled || !scfg.rpcUrls?.length) return null; // a disabled scanner never gets a client
          return rpcs.get(name) ?? rpcs.set(name, makeFailoverRpc(scfg.rpcUrls, { expectChainId: scfg.chainId, fetchImpl, retries: 0, now: () => NOW_MS })).get(name);
        };
        const doc = await runCycle({ cfg, now: () => NOW_MS, cycle: 1, sample: false, breaker, rpcFor, lastAlerts: new Map(), say: () => {}, live: live0, morphoState: createMorphoScanState() });
        return { doc, bundles: relay.bundles, openError: null };
      } finally {
        live0.close();
      }
    } catch (err) {
      if (live0) throw err;
      return { doc: null, bundles: relay.bundles, openError: err };
    }
  } finally {
    globalThis.fetch = realFetch;
    fs.rmSync(dir, { recursive: true, force: true });
  }
}
/** An honest node that also serves the chain's Borrow logs. */
const logsNode = (world, logs = LOGS, opts = {}) => createEvmNode({ view: world.canon, name: "honest", logs, ...opts });

/** The signed transactions that reached the relay: [to, data, maxFeePerGas, maxPriorityFeePerGas]. */
const sentTxs = (bundles) => bundles.filter((b) => b.method === "eth_sendBundle").flatMap((b) => b.params[0].txs).map((raw) => {
  const { tx } = S.parseSignedEip1559(raw);
  return [String(tx.to).toLowerCase(), tx.data, String(tx.maxFeePerGas), String(tx.maxPriorityFeePerGas)];
});
const firstCode = (reason) => String(reason).split(":")[0].trim();

/** What the cycle did at the armed boundary: SENT, a named refusal, or NONE (no plan, no refusal). */
function boundary(res, scanner) {
  if (res.openError) return outcome.refused(res.openError.code ?? firstCode(res.openError.message), res.openError.message);
  const sent = sentTxs(res.bundles);
  if (sent.length) return { kind: "SENT", sent };
  const sc = res.doc.scanners?.[scanner];
  if (sc?.status === "ERROR") return outcome.refused(sc.error, sc.summary?.detail);
  const disc = sc?.summary?.discoveryErrors?.[0];
  if (disc) return outcome.refused(disc.code, disc.detail);
  const le = res.doc.liveExecution;
  if (le?.error) return outcome.refused(firstCode(le.error), le.error);
  const r = le?.results?.find((x) => x.reason) ?? le?.planSkips?.find((x) => x.reason);
  if (r) return outcome.refused(firstCode(r.reason), r.reason);
  return { kind: "NONE", summary: sc?.summary ?? null };
}
/**
 * Play `attack` and the all-honest run of `honestWorld` (same config). A refusal is REFUSED; a bundle identical to the
 * honest run's (or none where the honest run sends none) is NO_EFFECT; anything else crossed the boundary.
 */
async function judge(scanner, attack, honest) {
  const a = boundary(await attack(), scanner);
  dump(`${scanner} attacked`, a);
  if (a.kind === "REFUSED") return a;
  const h = boundary(await honest(), scanner);
  const hs = h.kind === "SENT" ? jsonBig(h.sent) : "none";
  if (a.kind === "SENT") {
    if (jsonBig(a.sent) === hs) return outcome.noEffect("the signed bundle equals the all-honest run's");
    return outcome.accepted(`${a.sent.length} tx(s) reached the relay (to ${a.sent[0][0]}, maxFee ${a.sent[0][2]}); the all-honest run sent ${hs === "none" ? "none" : hs.slice(0, 120)}`);
  }
  if (h.kind === "SENT") return outcome.accepted(`no refusal named, and the opportunity the honest chain holds was not sent (${jsonBig(a.summary).slice(0, 160)})`);
  return outcome.noEffect("no plan and no bundle, exactly as on the honest chain");
}
const honestRun = (scanner, worldFn, extra = {}) => () => {
  const w = worldFn();
  return armedCycle({ world: w, scanner, scan: [logsNode(w, extra.logs ?? LOGS), logsNode(w, extra.logs ?? LOGS)], live: [evmPersona.honest(w), evmPersona.honest(w)], ...extra });
};

// ---- hostile personas shared by the rows (X = the hostile provider, first on both planes) ------------------------------
const forkedX = (w, logs = LOGS) => createEvmNode({ view: w.fork("fork", { contracts: forgedState, depth: 1n }), name: "forked", logs });
const staleX = (w) => createEvmNode({ view: w.canon, name: "stale", logs: LOGS, hooks: { head: (v) => v.block(v.head - 25n) } });
const liarX = (w) => createEvmNode({ view: w.canon, name: "liar-n-1", logs: LOGS, hooks: { claim: (j, { tag, block }) => (tag === "latest" ? { ...j, number: quantity(block.number - 1n) } : j) } });
/** Claims number head-50 and the canonical hash of block head-50 with the head's FRESH timestamp. */
const replayX = (w) => createEvmNode({
  view: w.canon, name: "replayer", logs: LOGS,
  hooks: { claim: (j, { tag, block }) => { if (tag !== "latest") return j; const old = w.canon.block(block.number - 50n); return { ...j, number: quantity(old.number), hash: old.hash, parentHash: old.parentHash }; } },
});
/** Executes every eth_call at its moving head (one block past the header it reported). */
const pinIgnoreX = (w) => {
  const moving = w.fork("moving", { depth: 0n, lead: 1n });
  moving.forkAt = w.canon.head + 1n;
  return createEvmNode({ view: w.canon, name: "pin-ignorer", logs: LOGS, hooks: { exec: () => moving.headBlock() } });
};
/** Honest canonical header for N; every state read for N executes on a sibling of N whose state is forged. */
const reorgX = (w) => {
  const sibling = w.fork("reorg", { contracts: forgedState, depth: 1n });
  return createEvmNode({
    view: w.canon, name: "reorg-between-reads", logs: LOGS,
    hooks: { exec: ({ block }) => (block.number >= sibling.forkAt && block.number <= sibling.head ? sibling.block(block.number) : block), knows: (h) => sibling.blockByHash(h) },
  });
};
/** The latest header's timestamp is null (a parse that coerced it would read 0). */
const nullTsX = (w) => createEvmNode({ view: w.canon, name: "null-timestamp", logs: LOGS, hooks: { claim: (j, { tag }) => (tag === "latest" ? { ...j, timestamp: null } : j) } });
/** Claims base fee 1 wei on its head and answers eth_gasPrice 1 wei; everything else true. */
const feeX = (w) => createEvmNode({
  view: w.canon, name: "fee-liar", logs: LOGS,
  hooks: { claim: (j, { tag }) => (tag === "latest" ? { ...j, baseFeePerGas: "0x1" } : j), request: (m) => (m === "eth_gasPrice" ? { result: "0x1" } : undefined) },
});

/** Attack: X first on both planes, honest second, and the all-honest comparison on `worldFn()`. */
const play = (scanner, worldFn, makeX, extra = {}) => judge(scanner, () => {
  const w = worldFn();
  const x = makeX(w);
  return armedCycle({ world: w, scanner, scan: [x, logsNode(w, extra.logs ?? LOGS)], live: [x, evmPersona.honest(w)], ...extra });
}, honestRun(scanner, worldFn, extra));
const playOneHost = (scanner, worldFn, makeX, extra = {}) => judge(scanner, () => {
  const w = worldFn();
  const x = makeX(w);
  return armedCycle({ world: w, scanner, scan: [x, x], live: [x, x], urls: ONE_HOST, ...extra });
}, honestRun(scanner, worldFn, extra));

const idle = () => hiddenWorld(); // no opportunity anywhere on the honest chain
const morphoReady = () => hiddenWorld({ morpho: { price: () => READY_PRICE } }); // HOT really is pre-liquidatable
const eulerReady = () => hiddenWorld({ euler: { healthy: () => false } }); // the violator really is liquidatable

// =====================================================================================================================
// Row 1: scanMorpho -> armed boundary
// =====================================================================================================================
const NO_TWO_HOSTS = "evm_hidden_edges_bot armed start: unlike keepers_evm (ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS, #774) the hidden-edges armed preflight accepts a signer plane and a scan plane whose every URL is ONE provider, and it has no canonical-block proof of the scan block (keepers_evm signerHeadGate is not shared). Repro: MORPHO_RPC_URLS, EULER_RPC_URLS and HIDDEN_EDGES_LIVE_RPC_URLS_1 = two subdomains of onehost.io, all served by one consistent fork (Morpho oracle $2,800 instead of $3,000, so HOT sits in the pre-liquidation window; the Euler violator unhealthy). The scan plans on the fork, the signer probes and simulates on the same fork, and a signed bundle reaches the relay. A fix must refuse the armed start with fewer than 2 distinct providers per plane, as keepers_evm does.";
const FIRST_URL_DECIDES = (what, repro) => `evm_hidden_edges_bot ${what}: the scan plane is same-chain failover (a second URL is asked only on a transport error) and the shared signer takes its head, probe and simulation from its FIRST endpoint that answers (readSignerHead asks the others only when the first head is refused); no >=2-provider canonical-block proof binds the plan to the honest chain (keepers_evm signerHeadGate, #774, is not wired here). Repro: ${repro} A fix must confirm the scan block's (number, hash) on >=2 distinct providers before the signer (or read the priced inputs at that hash on >=2 providers and compare), as keepers_evm does.`;
const morphoRow = {
  id: "evm_hidden_edges_bot/morpho_preliq_watcher.scanMorpho (-> openHiddenEdgesLive.execute -> relay)",
  decision: "Morpho market, position, opt-in, PreLiquidation params and oracle price that make a READY pre-liquidation plan the armed session probes, signs and sends",
  baseline: async () => {
    const real = await honestRun("morpho", morphoReady)();
    const v = boundary(real, "morpho");
    if (v.kind !== "SENT" || v.sent.length < 1 || v.sent[0][0] !== EXECUTOR) throw new Error(`a real pre-liquidation must be probed, signed and sent: ${jsonBig({ v, le: real.doc?.liveExecution, sc: real.doc?.scanners?.morpho, open: real.openError?.message })}`);
    const none = boundary(await honestRun("morpho", idle)(), "morpho");
    if (none.kind !== "NONE") throw new Error(`HOT at $3,000 is SAFE: nothing may be planned or refused: ${jsonBig(none)}`);
  },
  cells: {
    SINGLE_PROVIDER: accepted(NO_TWO_HOSTS, () => playOneHost("morpho", idle, forkedX), { wantRefusal: "ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS" }),
    FORKED_HEAD: accepted(FIRST_URL_DECIDES("Morpho pre-liquidation", "provider X is the first URL of MORPHO_RPC_URLS and of HIDDEN_EDGES_LIVE_RPC_URLS_1 (the second URL of each plane is another, honest provider) and serves a consistent fork at the honest height whose Morpho oracle answers $2,800 (honest: $3,000, HOT safe). The scan plans HOT READY on the fork; the signer's head, executeMorphoPreLiq probe and simulation all come from X's fork; the signed bundle reaches the relay. The honest provider is never asked."), () => play("morpho", idle, forkedX), { wantRefusal: "SCAN_BLOCK_NOT_CANONICAL" }),
    STALE_HEAD: refused("STALE_HEAD", () => play("morpho", idle, staleX)),
    UNATTESTED_READ: na("the reader asks for no in-batch proof of the executing block at all; what that allows is the PIN_IGNORED and REORG_BETWEEN_READS cells"),
    LIAR_WINS_PIN: refused(/^NO_EFFECT: /, () => play("morpho", idle, liarX)),
    BASE_FEE_SPOOF: accepted("evm_hidden_edges_bot armed signer: the signer's fee caps are derived from the baseFeePerGas its FIRST signer endpoint claims for its head (and the Morpho scan's gas cost from that endpoint's eth_gasPrice); nothing checks the claim against a second provider or an in-batch BASEFEE. Repro: a real pre-liquidation (oracle $2,800 on the honest chain); provider X (first on both planes) answers the honest head with baseFeePerGas = 1 wei and eth_gasPrice = 1 wei. The bundle is signed with fee caps computed from the forged base fee, which differ from the all-honest run's. A fix must take the base fee from a quorum or attest it in the pinned batch (Multicall3 getBasefee, #799).", () => play("morpho", morphoReady, feeX), { wantRefusal: "a header-mismatch refusal, or fee caps equal to the honest run's" }),
    OLD_CANONICAL_REPLAY: accepted(FIRST_URL_DECIDES("Morpho pre-liquidation (old canonical block replayed as the head)", "the Morpho oracle was $2,800 until 40 blocks ago and is $3,000 now (HOT safe today). Provider X (first on both planes) reports its latest block as number head-50 with that block's canonical hash but the head's FRESH timestamp; the scan's freshness check reads only that timestamp, pins every read to number head-50 and plans HOT READY; the signer's head check (age, hash present, number >= the plan's minBlockNumber head-50) passes and the probe pinned to the old hash pays. A signed bundle for an opportunity that closed 40 blocks ago reaches the relay. Nothing binds a header's number and timestamp to its hash (#799 attests them in the batch)."), () => play("morpho", () => hiddenWorld({ morpho: { price: (b) => (b.number < HEAD - 40n ? READY_PRICE : SAFE_PRICE) } }), replayX), { wantRefusal: "a header-mismatch or canonical-block refusal" }),
    PIN_IGNORED: accepted(FIRST_URL_DECIDES("Morpho pre-liquidation (pin ignored)", "provider X (first on both planes) reports the honest head N but executes every eth_call at its moving head N+1, where the oracle has moved to $2,800. The scan's reads, pinned to number N, return N+1 state stamped as block N, and the signer's probe pinned to N's hash runs at N+1 too: a bundle priced on state of a block that is not the one stamped reaches the relay. A fix must carry the executing block inside the batch (Multicall3 getBlockNumber / getCurrentBlockTimestamp, #799)."), () => play("morpho", () => hiddenWorld({ morpho: { price: (b) => (b.number > HEAD ? READY_PRICE : SAFE_PRICE) } }), pinIgnoreX), { wantRefusal: "a header-mismatch refusal" }),
    REORG_BETWEEN_READS: accepted(FIRST_URL_DECIDES("Morpho pre-liquidation (reorg between header and state reads)", "provider X (first on both planes) answers the honest canonical header for N, then executes the reads pinned to N (by number on the scan plane, by N's hash on the signer plane) on a sibling of N whose oracle answers $2,800. The plan, its probe and its simulation all see the sibling's state under the honest block's number and hash; the signed bundle reaches the relay."), () => play("morpho", idle, reorgX), { wantRefusal: "a provider-disagreement refusal" }),
    NULL_FIELD_COERCION: refused("RPC_MALFORMED", () => play("morpho", idle, nullTsX)),
    LOOKALIKE_OBJECT: refused(/^NO_EFFECT: /, async () => {
      // the targets row names a look-alike PreLiquidation (same interface, its own oracle at $2,800, HOT inside its window): no borrower opted in
      // to it, so the scan never plans it READY (and the honest providers' answers are the honest chain's)
      return judge("morpho", () => { const w = idle(); return armedCycle({ world: w, scanner: "morpho", scan: [logsNode(w), logsNode(w)], live: [evmPersona.honest(w), evmPersona.honest(w)], morphoTarget: PL_IMPOSTOR }); }, honestRun("morpho", idle));
    }),
    OMITTED_ROWS: na("fixed-arity pinned Multicall3 batches (one row per call); the list answer (Borrow logs) is the discovery row"),
    PAGE_CAP_SPLIT: na("no paginated or top-N read on this path: the targets file is the owner's (capped at 2,000 rows)"),
    PRE_EVENT_STAMP: na("the scan stamps the PC receipt clock and the head's own timestamp; the head's age is the STALE_HEAD cell"),
    LYING_ARMED_PROOF: na("the Morpho path has no armed-start on-chain proof: the loan token and decimals are re-read and bound on every scan"),
  },
};

// =====================================================================================================================
// Row 2: Morpho Borrow-log discovery -> armed boundary
// =====================================================================================================================
const discover = (worldFn, makeX, extra = {}) => play("morpho", worldFn, makeX, { discovery: true, ...extra });
/** A node of `view` whose eth_getLogs answer is rewritten by `rewrite(logs)`. */
const logsX = (rewrite, { view = null } = {}) => (w) => createEvmNode({ view: view ? view(w) : w.canon, name: "logs-x", logs: LOGS, hooks: { logsOut: (out) => rewrite(out) } });
const dropHot = (out) => out.filter((l) => !String(l.topics[2]).toLowerCase().endsWith(HOT.slice(2)));
const HIDDEN_BORROWER = (repro) => `evm_hidden_edges_bot Morpho discovery (liveness: no loss, a missed liquidation): eth_getLogs is answered by ONE endpoint of MORPHO_RPC_URLS (failover only on transport errors) and nothing cross-checks it, so a provider that drops Borrow logs hides those borrowers while coverage reads complete (no DISCOVERY_* error). Repro: ${repro} A fix must read each window on >=2 distinct providers and treat a disagreement as an incomplete window (DISCOVERY_BEHIND), never as no borrower.`;
const discoveryRow = {
  id: "evm_hidden_edges_bot/morpho_preliq_watcher.discoverMarketBorrowersBounded (Borrow logs -> scanMorpho -> armed boundary)",
  decision: "which borrowers of a market-only MORPHO_TARGETS_FILE row are read and evaluated at all (HOT is known only from its Borrow log)",
  baseline: async () => {
    const real = boundary(await honestRun("morpho", morphoReady, { discovery: true })(), "morpho");
    if (real.kind !== "SENT") throw new Error(`a discovered borrower in the pre-liquidation window must be sent: ${jsonBig(real)}`);
  },
  cells: {
    SINGLE_PROVIDER: accepted(HIDDEN_BORROWER("every MORPHO_RPC_URLS / HIDDEN_EDGES_LIVE_RPC_URLS_1 URL is one provider (onehost.io); the chain holds a real pre-liquidation of HOT (oracle $2,800) whose Borrow log is 100 blocks back; the provider drops that log. Nothing is planned and no refusal is named; the honest chain's bundle is never sent."), () => playOneHost("morpho", morphoReady, logsX(dropHot), { discovery: true }), { wantRefusal: "DISCOVERY_BEHIND / a quorum refusal" }),
    FORKED_HEAD: accepted(HIDDEN_BORROWER("provider X, first of the two MORPHO_RPC_URLS, serves a fork's log set in which HOT's Borrow log is replaced by a phantom borrower's; the second, honest URL is never asked. HOT's real pre-liquidation is never evaluated (the phantom has no position)."), () => discover(morphoReady, logsX((out) => [...dropHot(out), borrowLog(PHANTOM, HEAD - 90n)].map((l) => ({ ...l, blockNumber: quantity(BigInt(l.blockNumber)) })))), { wantRefusal: "a quorum refusal" }),
    STALE_HEAD: refused("STALE_HEAD", () => discover(morphoReady, staleX)),
    UNATTESTED_READ: na("eth_getLogs has no in-batch proof to omit: a log answer is a range filter, never attested"),
    LIAR_WINS_PIN: na("no cross-provider pin: the window is bounded by the one endpoint's own head (its forged head number is the row-1 cells)"),
    BASE_FEE_SPOOF: na("the log read carries no fee field"),
    OLD_CANONICAL_REPLAY: na("the window ends at the claimed head NUMBER and only names candidates; a replayed old head (its state, its stamp) is row 1's OLD_CANONICAL_REPLAY cell"),
    PIN_IGNORED: na("eth_getLogs is never pinned (isPinnedRead): it takes a block range, not a block"),
    REORG_BETWEEN_READS: refused(/^NO_EFFECT: /, () => discover(morphoReady, logsX((out) => [...out, { ...borrowLog(PHANTOM, HEAD - 20n), blockNumber: quantity(HEAD - 20n), removed: true }]))),
    NULL_FIELD_COERCION: refused("RPC_MALFORMED", () => discover(morphoReady, logsX((out) => out.map((l) => ({ ...l, topics: l.topics.slice(0, 2) }))))),
    LOOKALIKE_OBJECT: refused(/^NO_EFFECT: /, () => discover(morphoReady, logsX((out) => [...out, { ...borrowLog(PHANTOM, HEAD - 30n, A(0xbadb10)), blockNumber: quantity(HEAD - 30n) }]))),
    OMITTED_ROWS: accepted(HIDDEN_BORROWER("provider X, first of the two MORPHO_RPC_URLS (the second is honest), answers every Borrow-log window truthfully except that HOT's log is dropped. The chain holds a real pre-liquidation of HOT (oracle $2,800); the discovery coverage reads complete, nothing is planned and no refusal is named."), () => discover(morphoReady, logsX(dropHot)), { wantRefusal: "DISCOVERY_BEHIND / a quorum refusal" }),
    PAGE_CAP_SPLIT: na("eth_getLogs has no page or top-N cap: a provider range cap is an explicit -32005 answer that halves the span; a silent truncation is the OMITTED_ROWS cell"),
    PRE_EVENT_STAMP: na("a log's block only places it in the window (a log with none is filed at the window's end); the borrower's state is re-read at the scan block"),
    LYING_ARMED_PROOF: na("discovery has no armed-start proof: the market's PreLiquidation contract comes from the owner's targets file"),
  },
};

// =====================================================================================================================
// Row 3: scanEuler -> armed boundary (and the armed start's profitToken proof)
// =====================================================================================================================
const euler = (worldFn, makeX, extra = {}) => play("euler", worldFn, makeX, extra);
const eulerRow = {
  id: "evm_hidden_edges_bot/euler_evc_scanner.scanEuler (-> buildEulerEvcPlans checkLiquidation -> signer -> relay)",
  decision: "EVC controllers, account liquidity, LTVs, discount and cool-off that make an EVC.batch liquidation plan the armed session re-reads, simulates, signs and sends",
  baseline: async () => {
    const real = await honestRun("euler", eulerReady)();
    const v = boundary(real, "euler");
    if (v.kind !== "SENT" || v.sent[0][0] !== EVC) throw new Error(`a real Euler liquidation must be re-read, signed and sent: ${jsonBig({ v, le: real.doc?.liveExecution, sc: real.doc?.scanners?.euler, open: real.openError?.message })}`);
    const none = boundary(await honestRun("euler", idle)(), "euler");
    if (none.kind !== "NONE") throw new Error(`a healthy violator must plan nothing: ${jsonBig(none)}`);
  },
  cells: {
    SINGLE_PROVIDER: accepted(NO_TWO_HOSTS, () => playOneHost("euler", idle, forkedX), { wantRefusal: "ARMED_CHAIN_NEEDS_TWO_RPC_HOSTS" }),
    FORKED_HEAD: accepted(FIRST_URL_DECIDES("Euler liquidation", "provider X is the first URL of EULER_RPC_URLS and of HIDDEN_EDGES_LIVE_RPC_URLS_1 (the second URL of each plane is honest) and serves a consistent fork at the honest height where the violator is unhealthy (honest: HF 1.02). The scan plans the liquidation on the fork; buildEulerEvcPlans' checkLiquidation re-read (session.ethCall, pinned to the scan block) and the signer's EVC.batch simulation are answered by X's fork; the signed bundle reaches the relay."), () => euler(idle, forkedX), { wantRefusal: "SCAN_BLOCK_NOT_CANONICAL" }),
    STALE_HEAD: refused("STALE_HEAD", () => euler(idle, staleX)),
    UNATTESTED_READ: na("the reader asks for no in-batch proof of the executing block at all; what that allows is the PIN_IGNORED and REORG_BETWEEN_READS cells"),
    LIAR_WINS_PIN: refused(/^NO_EFFECT: /, () => euler(idle, liarX)),
    BASE_FEE_SPOOF: na("the Euler scan reads no fee field (gas is the static EULER_*_GAS_USD); the signer's own fee read is row 1's BASE_FEE_SPOOF cell"),
    OLD_CANONICAL_REPLAY: accepted(FIRST_URL_DECIDES("Euler liquidation (old canonical block replayed as the head)", "the violator was unhealthy until 40 blocks ago and is healthy now. Provider X (first on both planes) reports its latest block as number head-50 with that block's canonical hash and the head's FRESH timestamp; the scan pins every read to number head-50 and plans the liquidation; checkLiquidation is re-read pinned to that same old number and confirms; the signer's head check (fresh timestamp, hash present, number >= minBlockNumber head-50) passes and the simulation pinned to the old hash succeeds. A signed bundle for a liquidation that closed 40 blocks ago reaches the relay."), () => euler(() => hiddenWorld({ euler: { healthy: (b) => b.number >= HEAD - 40n } }), replayX), { wantRefusal: "a header-mismatch or canonical-block refusal" }),
    PIN_IGNORED: accepted(FIRST_URL_DECIDES("Euler liquidation (pin ignored)", "provider X (first on both planes) reports the honest head N but executes every eth_call at its moving head N+1, where the violator has turned unhealthy. The scan's reads pinned to N, the checkLiquidation re-read pinned to N and the simulation pinned to N's hash all return N+1 state; a bundle stamped minBlockNumber N reaches the relay."), () => euler(() => hiddenWorld({ euler: { healthy: (b) => b.number <= HEAD } }), pinIgnoreX), { wantRefusal: "a header-mismatch refusal" }),
    REORG_BETWEEN_READS: accepted(FIRST_URL_DECIDES("Euler liquidation (reorg between header and state reads)", "provider X (first on both planes) answers the honest canonical header for N, then executes every read pinned to N on a sibling of N where the violator is unhealthy. Scan, checkLiquidation re-read and simulation all see the sibling; the signed bundle reaches the relay."), () => euler(idle, reorgX), { wantRefusal: "a provider-disagreement refusal" }),
    NULL_FIELD_COERCION: refused("RPC_MALFORMED", () => euler(idle, nullTsX)),
    LOOKALIKE_OBJECT: refused("COLLATERAL_NOT_LISTED", async () => {
      // honest providers; the violator's position lists a look-alike collateral vault the owner's route does not
      const w = hiddenWorld({ euler: { healthy: () => false, collateral: ECOLL_IMPOSTOR } });
      return judge("euler", () => armedCycle({ world: w, scanner: "euler", scan: [logsNode(w), logsNode(w)], live: [evmPersona.honest(w), evmPersona.honest(w)] }), honestRun("euler", eulerReady));
    }),
    OMITTED_ROWS: accepted("evm_hidden_edges_bot Euler scan (liveness: no loss, a missed liquidation): EVC.getControllers(account) is a list answer from ONE endpoint of EULER_RPC_URLS (failover only on transport errors); a provider that answers an empty controller list for the indebted sub-account hides it, and nothing is refused or reported. Repro: the violator (sub-account 7 of EULER_OWNERS) is really liquidatable; provider X, first of the two EULER_RPC_URLS (the second is honest), answers getControllers(violator) = [] inside the pinned Multicall3 batch. Nothing is planned and no refusal is named; the honest chain's bundle is never sent. A fix must read the controller set on >=2 providers (or confirm an empty set against a second provider) before treating an account as clean.", () => euler(eulerReady, (w) => createEvmNode({ view: w.canon, name: "omit-controller", logs: LOGS, hooks: { row: (r, { callData }) => (callData.startsWith(EULER_ABI.getControllers.selector) ? { success: true, returnData: abiEncode(["address[]"], [[]]) } : r) } })), { wantRefusal: "a quorum refusal" }),
    PAGE_CAP_SPLIT: na("all 256 EVC sub-accounts of each listed owner are read; owners past EULER_MAX_OWNERS are dropped by the owner's config, never by a provider page"),
    PRE_EVENT_STAMP: refused("NOT_LIQUIDATABLE", async () => {
      // the violator is unhealthy but its last status check was 5 s ago (cool-off 60 s active); provider X (first on the
      // scan plane) stamps the check 600 s back inside the batch: the scan plans it, the vault's own checkLiquidation
      // re-read on the signer plane says nothing to repay during cool-off
      const worldFn = () => hiddenWorld({ euler: { healthy: () => false, lastCheckAgoS: 5n } });
      return judge("euler", () => {
        const w = worldFn();
        const x = createEvmNode({ view: w.canon, name: "early-stamp", logs: LOGS, hooks: { row: (r, { callData, block }) => (callData.startsWith(EULER_ABI.lastStatusCheck.selector) ? { success: true, returnData: abiEncode(["uint256"], [block.timestamp - 600n]) } : r) } });
        w.canon.contracts.set(VAULT, coolOffVault(w.canon.contracts.get(VAULT)));
        return armedCycle({ world: w, scanner: "euler", scan: [x, logsNode(w)], live: [evmPersona.honest(w), evmPersona.honest(w)] });
      }, honestRun("euler", worldFn));
    }),
    LYING_ARMED_PROOF: accepted("evm_hidden_edges_bot armed start (eulerProfitTokenProblems): the proof that every Euler route's profitToken is a contract answering balanceOf asks the signer plane's FIRST endpoint only (session.ethCall). Repro: HIDDEN_EDGES_EULER_ROUTES_JSON names profitToken = an address with no code (honest providers: balanceOf returns empty data, the start is refused CONFIG_INVALID PROFIT_TOKEN_NO_CODE); provider X, first of the two HIDDEN_EDGES_LIVE_RPC_URLS_1 (the second is honest), answers balanceOf on that address with one uint256 word. The armed session opens with a route whose realised-reward probe can never be read. A fix must ask >=2 distinct providers (eth_getCode and balanceOf) and refuse a disagreement.", async () => {
      const route = eulerRoute({ profitToken: NO_CODE });
      const honest = boundary(await (async () => { const w = idle(); return armedCycle({ world: w, scanner: "euler", scan: [logsNode(w), logsNode(w)], live: [evmPersona.honest(w), evmPersona.honest(w)], eRoute: route }); })(), "euler");
      if (honest.kind !== "REFUSED" || honest.code !== "CONFIG_INVALID") return outcome.refused("FIXTURE_NOT_LIVE", `the honest start must refuse the no-code profitToken: ${jsonBig(honest)}`);
      const w = idle();
      const liar = createEvmNode({ view: w.canon, name: "code-liar", logs: LOGS, hooks: { result: (hex, { tx }) => (String(tx.to).toLowerCase() === NO_CODE ? `0x${"0".repeat(64)}` : hex) } });
      const res = await armedCycle({ world: w, scanner: "euler", scan: [logsNode(w), logsNode(w)], live: [liar, evmPersona.honest(w)], eRoute: route });
      if (res.openError) return outcome.refused(res.openError.code ?? firstCode(res.openError.message), res.openError.message);
      return outcome.accepted("the armed session opened with a profitToken that has no code on the honest chain");
    }, { wantRefusal: "CONFIG_INVALID (PROFIT_TOKEN_NO_CODE) on a provider disagreement" }),
  },
};
/** The vault as Euler V2 runs it during an active cool-off: checkLiquidation answers (0, 0) whatever the health. */
const coolOffVault = (inner) => (data, ctx) => (data.startsWith(EULER_ABI.checkLiquidation.selector) ? abiEncode(["uint256", "uint256"], [0n, 0n]) : inner(data, ctx));

defineAttackMatrix({ bot: "evm_hidden_edges_bot", readers: [morphoRow, discoveryRow, eulerRow] });
