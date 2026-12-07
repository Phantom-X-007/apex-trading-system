/**
 * W69: the committed, generated EVM bot target files load through each bot's OWN loader and scan as N targets in
 * disarmed dry-run mode (offline: fake read-only nodes, no network, no keys).
 *
 *   stablecoin_depeg_bot/targets/depeg_pools.json      STABLE_DEPEG_POOLS_FILE   (buildConfig -> scanStableDepegs)
 *   stablecoin_depeg_bot/targets/token_allowlist.proposed.json  STABLE_DEPEG_TOKEN_ALLOWLIST_JSON (loadDepegTokenAllowlist)
 *   stablecoin_depeg_bot/targets/owner_book.tokens.json         scripts/generate_bot_routes.mjs --owner-book
 *   keepers_evm/targets/pegkeeper_pools.json           KEEPER_PEGKEEPER_POOLS_FILE (loadRunnerConfig -> scanPegKeepersV2)
 *
 * Plus: every address in a target file has a provenance row (chain id, source, block number, verification date,
 * checks), and the generators' pure helpers.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { buildConfig } from "../../stablecoin_depeg_bot/depeg_runner.mjs";
import { SUPPORTED_CHAINS, scanStableDepegs } from "../../stablecoin_depeg_bot/psm_depeg_scanner.mjs";
import { loadDepegTokenAllowlist } from "../../stablecoin_depeg_bot/depeg_live_plans.mjs";
import {
  FN_AGGREGATE3, FN_BALANCE_OF, FN_CURVE_A_PRECISE, FN_CURVE_FEE, FN_CURVE_GET_BALANCES, FN_CURVE_OFFPEG_FEE_MULT, FN_CURVE_STORED_RATES,
  FN_LIQUIDITY, FN_PSM_TIN, FN_PSM_TOUT, FN_SLOT0, MULTICALL3_ADDRESS as DEPEG_MULTICALL3, abiDecode, abiEncode,
} from "../../stablecoin_depeg_bot/rpc_safety.mjs";
import {
  ALLOWLIST_FILE, OWNER_BOOK_FILE, POOLS_FILE as DEPEG_POOLS_FILE, PROVENANCE_FILE as DEPEG_PROVENANCE_FILE, TOKEN_ANCHORS,
  anchorIndex, curveCandidates, curveClmmSpec, ownerBookTokens, proposedAllowlist, psmDexSpec, specTokens, tokenListHas,
} from "../../stablecoin_depeg_bot/targets/generate_depeg_targets.mjs";
import { isForbiddenOutputPath, parseFlags, stableJson } from "../../stablecoin_depeg_bot/targets/target_gen_common.mjs";
import {
  POOLS_FILE as PK_POOLS_FILE, PROVENANCE_FILE as PK_PROVENANCE_FILE, assertSelectorsMatchKeeper, parseActionDelays, pegKeeperRow,
} from "../../keepers_evm/targets/generate_pegkeeper_targets.mjs";
import { loadRunnerConfig, resolveKeeperTargetFiles } from "../../keepers_evm/keeper_runner.mjs";
import { PEG_KEEPER_SELECTORS, scanPegKeepersV2 } from "../../keepers_evm/pegkeeper_v2.mjs";
import { POLICY_SELECTORS, buildEvmCallPolicy } from "../../keepers_evm/evm_live_signer.mjs";
import { MULTICALL3_ADDRESS, WAD, makeEvmRpc, padUint256 } from "../../keepers_evm/evm_rpc.mjs";
import { answerBatch, parentOf } from "../../keepers_evm/test/unit/attested_multicall_fixture.mjs";
import { generateForBot } from "../../scripts/generate_bot_routes.mjs";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const DEPEG_DIR = path.join(ROOT, "stablecoin_depeg_bot", "targets");
const PK_DIR = path.join(ROOT, "keepers_evm", "targets");
const readJson = (p) => JSON.parse(fs.readFileSync(p, "utf8"));
const lc = (s) => String(s).toLowerCase();
const ADDR_RE = /^0x[0-9a-f]{40}$/;
const tmpState = () => fs.mkdtempSync(path.join(os.tmpdir(), "w69-targets-"));

const depegSpecs = readJson(path.join(DEPEG_DIR, DEPEG_POOLS_FILE));
const depegProv = readJson(path.join(DEPEG_DIR, DEPEG_PROVENANCE_FILE));
const pkRows = readJson(path.join(PK_DIR, PK_POOLS_FILE));
const pkProv = readJson(path.join(PK_DIR, PK_PROVENANCE_FILE));

/** Every address a depeg spec names (pool / PSM / pocket / gem). */
function specAddresses(s) {
  if (s.routeKind === "CURVE_CLMM_ARB") return [s.curve.poolAddress, s.clmm.poolAddress];
  return [s.psm.address, s.psm.pocketAddress, s.psm.gemAddress, s.dex.poolAddress];
}

// ---------------------------------------------------------------------------------------------------------------
// stablecoin_depeg_bot
// ---------------------------------------------------------------------------------------------------------------
test("depeg pools file: the bot's own buildConfig loads it, and it is non-empty", () => {
  const cfg = buildConfig({ STABLE_DEPEG_POOLS_FILE: path.join(DEPEG_DIR, DEPEG_POOLS_FILE) }, { stateDir: tmpState() });
  assert.ok(Array.isArray(cfg.opportunities));
  assert.ok(cfg.opportunities.length > 0, "the generated pools file must not be empty");
  assert.equal(cfg.opportunities.length, depegProv.counts.specs);
});

test("depeg pools file: every spec matches the schema the scanner and README 'Pools file' define", () => {
  const ids = new Set();
  for (const s of depegSpecs) {
    assert.match(s.opportunityId, /^[A-Za-z0-9_.:/-]{1,96}$/);
    assert.ok(!ids.has(s.opportunityId), `duplicate opportunityId ${s.opportunityId}`);
    ids.add(s.opportunityId);
    const chain = SUPPORTED_CHAINS[s.chainName];
    assert.ok(chain, `unsupported chainName ${s.chainName}`);
    assert.equal(s.chainId, chain.chainId, "chainId must be the chainName's chain (POOL_CHAIN_MISMATCH otherwise)");
    assert.ok([1, 8453, 42161].includes(s.chainId));
    assert.equal(s.onChain, true, "every generated spec is hydrated on chain");
    for (const a of specAddresses(s)) assert.match(a, ADDR_RE);
    const anchors = anchorIndex(s.chainId);
    const bySym = new Map([...anchors.values()].map((t) => [t.symbol, t]));
    if (s.routeKind === "CURVE_CLMM_ARB") {
      for (const sym of [s.tokenA, s.tokenB]) assert.ok(chain.stablecoins.includes(sym), `${sym} is not a ${s.chainName} stablecoin of the scanner`);
      assert.equal(s.pair, `${s.tokenA}/${s.tokenB}`);
      // README: tokenA must be the CLMM pool's token0 (the lower address)
      assert.ok(lc(bySym.get(s.tokenA).address) < lc(bySym.get(s.tokenB).address), `${s.opportunityId}: tokenA is not token0`);
      assert.deepEqual([s.clmm.decimals0, s.clmm.decimals1], [bySym.get(s.tokenA).decimals, bySym.get(s.tokenB).decimals]);
      assert.notEqual(s.curve.idxA, s.curve.idxB);
      assert.ok([0, 1].includes(s.curve.idxA) && [0, 1].includes(s.curve.idxB));
      assert.equal(s.curve.decimals[s.curve.idxA], bySym.get(s.tokenA).decimals);
      assert.equal(s.curve.decimals[s.curve.idxB], bySym.get(s.tokenB).decimals);
      assert.equal(s.flashLoanSource, undefined);
      assert.equal(s.maxFlashUsdMicro, undefined, "size caps stay the scanner's defaults (owner ask)");
    } else {
      assert.equal(s.routeKind, "PSM_DEX_ARB");
      assert.equal(s.chainId, 1);
      assert.equal(s.psm.protocol, "SKY_LITE_PSM");
      assert.equal(s.psm.mintCapRemainingUsdMicro, "0", "the mint direction stays off (owner ask)");
      assert.equal(lc(s.psm.gemAddress), lc(bySym.get(s.reserveGem).address));
      assert.equal(s.psm.gemDecimals, bySym.get(s.reserveGem).decimals);
      const stableAddr = lc(bySym.get(s.protocolStable).address);
      if (s.dex.kind === "clmm_1bp") {
        assert.equal(s.dex.stableIsToken0, stableAddr < lc(s.psm.gemAddress), "stableIsToken0 must follow the token order");
      } else {
        assert.equal(s.dex.kind, "curve_stableswap_ng");
      }
    }
  }
});

test("depeg provenance: every address in the pools file has chain id, source, block number, verification date and checks", () => {
  const rows = new Map(depegProv.addresses.map((r) => [`${r.chainId}|${r.address}`, r]));
  for (const r of depegProv.addresses) {
    assert.match(r.address, ADDR_RE);
    assert.ok(typeof r.source === "string" && r.source.length > 0, `${r.address}: source`);
    assert.ok(Array.isArray(r.checks) && r.checks.length > 0, `${r.address}: checks`);
    assert.equal(r.blockNumber, depegProv.chains[r.chainId].blockNumber);
    assert.match(r.verifiedOn, /^\d{4}-\d{2}-\d{2}$/);
    assert.ok(r.checks.includes("code") || r.role === "sky-lite-psm-pocket", `${r.address}: code checked`);
  }
  for (const s of depegSpecs) {
    for (const a of specAddresses(s)) assert.ok(rows.has(`${s.chainId}|${lc(a)}`), `${s.opportunityId}: ${a} has no provenance row`);
    for (const a of specTokens(s)) assert.equal(rows.get(`${s.chainId}|${a}`)?.role, "token", `${s.opportunityId}: token ${a} not verified`);
    const pool = s.routeKind === "CURVE_CLMM_ARB" ? s.curve.poolAddress : s.dex.poolAddress;
    assert.ok(rows.get(`${s.chainId}|${lc(pool)}`).usedBy.includes(s.opportunityId));
  }
  assert.ok(Array.isArray(depegProv.excluded) && depegProv.excluded.every((e) => e.reason && ADDR_RE.test(e.address)));
  assert.ok(depegProv.ownerAsks.length >= 4);
  assert.equal(depegProv.counts.specs, depegSpecs.length);
});

test("depeg token allowlist proposal: the bot's own loader accepts it and it covers exactly the tokens the pools touch", () => {
  const text = fs.readFileSync(path.join(DEPEG_DIR, ALLOWLIST_FILE), "utf8");
  const allow = loadDepegTokenAllowlist({ STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: text }); // refuses forbidden / bad addresses
  const want = new Map();
  for (const s of depegSpecs) for (const a of specTokens(s)) want.set(s.chainId, new Set([...(want.get(s.chainId) ?? []), a]));
  assert.deepEqual([...allow.keys()].sort(), [...want.keys()].sort());
  for (const [cid, set] of want) assert.deepEqual([...allow.get(cid)].sort(), [...set].sort());
  // env.example keeps the arming allowlist blank: the proposal is the owner's to copy
  assert.match(fs.readFileSync(path.join(ROOT, "stablecoin_depeg_bot", "env.example"), "utf8"), /^STABLE_DEPEG_TOKEN_ALLOWLIST_JSON=$/m);
});

test("depeg dry run: without the file the scanner idles (IDLE_NO_CONFIG); with it, N targets reach the per-pool scan", async () => {
  const idle = await scanStableDepegs({ cfg: { env: {} }, rpcByChain: new Map(), opportunities: [], nowMs: 1_800_000_000_000 });
  assert.equal(idle.status, "IDLE_NO_CONFIG");
  const cfg = buildConfig({ STABLE_DEPEG_POOLS_FILE: path.join(DEPEG_DIR, DEPEG_POOLS_FILE) }, { stateDir: tmpState() });
  const scan = await scanStableDepegs({ cfg: { ...cfg.scanner, env: {} }, rpcByChain: new Map(), opportunities: cfg.opportunities, nowMs: 1_800_000_000_000 });
  assert.equal(scan.status, "OK");
  assert.equal(scan.summary.evaluated, depegSpecs.length);
  assert.ok(scan.results.every((r) => r.skipReason === "NO_RPC_FOR_CHAIN"), "no RPC configured: every target is skipped, none errors");
});

/**
 * A fake read-only node per chain that answers the bot's own Multicall3 reads of every generated spec with a
 * balanced 1:1 market (Curve NG getters, UniV3 slot0 / liquidity / fee, LitePSM tin / tout and the pocket balance).
 * Anything that is not a read throws.
 */
function fakeDepegNode(chainId, specs) {
  const curve = new Map();
  const clmm = new Map();
  const psm = new Set();
  const gems = new Set();
  for (const s of specs.filter((x) => x.chainId === chainId)) {
    if (s.routeKind === "CURVE_CLMM_ARB") {
      curve.set(lc(s.curve.poolAddress), s.curve.decimals);
      clmm.set(lc(s.clmm.poolAddress), [s.clmm.decimals0, s.clmm.decimals1]);
    } else {
      psm.add(lc(s.psm.address));
      gems.add(lc(s.psm.gemAddress));
      if (s.dex.kind === "clmm_1bp") clmm.set(lc(s.dex.poolAddress), [s.dex.decimals0, s.dex.decimals1]);
      else curve.set(lc(s.dex.poolAddress), s.dex.decimals);
    }
  }
  const sqrtX96 = ([d0, d1]) => (d1 >= d0 ? (2n ** 96n) * 10n ** BigInt((d1 - d0) / 2) : (2n ** 96n) / 10n ** BigInt((d0 - d1) / 2));
  const ok = (fn, values) => [true, `0x${abiEncode(fn.outTypes, values).slice(2)}`];
  const FAIL = [false, "0x"];
  const answer = ([target, , data]) => {
    const t = lc(target);
    const sel = data.slice(0, 10);
    if (curve.has(t)) {
      const decs = curve.get(t);
      if (sel === FN_CURVE_A_PRECISE.selector) return ok(FN_CURVE_A_PRECISE, [100_000n]);
      if (sel === FN_CURVE_FEE.selector) return ok(FN_CURVE_FEE, [1_000_000n]);
      if (sel === FN_CURVE_OFFPEG_FEE_MULT.selector) return ok(FN_CURVE_OFFPEG_FEE_MULT, [20_000_000_000n]);
      if (sel === FN_CURVE_GET_BALANCES.selector) return ok(FN_CURVE_GET_BALANCES, [decs.map((d) => 5_000_000n * 10n ** BigInt(d))]);
      if (sel === FN_CURVE_STORED_RATES.selector) return ok(FN_CURVE_STORED_RATES, [decs.map((d) => 10n ** BigInt(36 - d))]);
      return FAIL;
    }
    if (clmm.has(t)) {
      const decs = clmm.get(t);
      if (sel === FN_SLOT0.selector) return ok(FN_SLOT0, [sqrtX96(decs), 0n, 0n, 1n, 1n, 0n, true]);
      if (sel === FN_LIQUIDITY.selector) return ok(FN_LIQUIDITY, [10n ** BigInt(Math.floor((decs[0] + decs[1]) / 2)) * 10n ** 7n]);
      if (sel === FN_CURVE_FEE.selector) return ok(FN_CURVE_FEE, [100n]);
      return FAIL; // no tickSpacing(): the single-band CLMM model
    }
    if (psm.has(t)) {
      if (sel === FN_PSM_TIN.selector) return ok(FN_PSM_TIN, [0n]);
      if (sel === FN_PSM_TOUT.selector) return ok(FN_PSM_TOUT, [0n]);
      return FAIL;
    }
    if (gems.has(t) && sel === FN_BALANCE_OF.selector) return ok(FN_BALANCE_OF, [1_000_000n * 10n ** 6n]);
    return FAIL;
  };
  const calls = [];
  return {
    chainId,
    calls,
    async call(method, params = []) {
      calls.push(method);
      if (method === "eth_chainId") return `0x${chainId.toString(16)}`;
      if (method === "eth_maxPriorityFeePerGas") return "0x5f5e100";
      if (method === "eth_blockNumber") return "0x64";
      if (method === "eth_getBlockByNumber") return { number: "0x64", hash: `0x${"ab".repeat(32)}`, timestamp: `0x${(1_800_000_000).toString(16)}`, baseFeePerGas: "0x3b9aca00" };
      if (method === "eth_call") {
        assert.equal(lc(params[0].to), lc(DEPEG_MULTICALL3), "every pool read goes through Multicall3");
        const [inner] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
        return `0x${abiEncode(FN_AGGREGATE3.outTypes, [inner.map(answer)]).slice(2)}`;
      }
      throw new Error(`fake node: ${method} must never be sent`);
    },
  };
}

test("depeg dry run: every target hydrates through the bot's own on-chain readers and is evaluated (no errors, not idle)", async () => {
  const cfg = buildConfig({ STABLE_DEPEG_POOLS_FILE: path.join(DEPEG_DIR, DEPEG_POOLS_FILE), STABLE_DEPEG_LIVE_ARMED: "0" }, { stateDir: tmpState() });
  const chainIds = [...new Set(depegSpecs.map((s) => s.chainId))];
  const nodes = new Map(chainIds.map((c) => [c, fakeDepegNode(c, depegSpecs)]));
  const rpcByChain = new Map(chainIds.map((c) => [depegSpecs.find((s) => s.chainId === c).chainName, nodes.get(c)]));
  const scan = await scanStableDepegs({ cfg: { ...cfg.scanner, env: {} }, rpcByChain, opportunities: cfg.opportunities, nowMs: 1_800_000_000_000 });
  assert.equal(scan.status, "OK", JSON.stringify(scan.results.filter((r) => r.status === "ERROR")));
  assert.equal(scan.summary.evaluated, depegSpecs.length);
  assert.equal(scan.summary.errors, 0);
  for (const r of scan.results) {
    assert.notEqual(r.status, "ERROR", `${r.opportunityId}: ${r.error}`);
    assert.notEqual(r.skipReason, "NO_RPC_FOR_CHAIN");
    assert.ok(r.regime, `${r.opportunityId} was classified`);
  }
  for (const n of nodes.values()) assert.ok(n.calls.every((m) => ["eth_chainId", "eth_maxPriorityFeePerGas", "eth_getBlockByNumber", "eth_call", "eth_blockNumber"].includes(m)));
});

test("depeg pools file feeds scripts/generate_bot_routes.mjs as --bot-config with the generated owner-book tokens", () => {
  const ownerBook = readJson(path.join(DEPEG_DIR, OWNER_BOOK_FILE));
  assert.deepEqual(ownerBook, ownerBookTokens(depegSpecs));
  const s = depegSpecs.find((x) => x.routeKind === "CURVE_CLMM_ARB");
  const plan = { opportunityId: s.opportunityId, routeKind: "CURVE_CLMM_ARB", direction: "CURVE_TO_CLMM", chainId: s.chainId, borrowToken: s.tokenA, intermediateToken: s.tokenB, flashLoanSource: "MORPHO_BLUE_0BP" };
  const res = generateForBot({ bot: "stablecoin_depeg_bot", candidates: [plan], botConfig: depegSpecs, ownerBook });
  const d = res.drafts[0];
  assert.equal(d.status, "needs_owner", "prices, floors, router and flash provider are owner fields");
  const [curveLeg] = d.route.steps;
  assert.equal(curveLeg.pool, lc(s.curve.poolAddress), "the Curve pool comes from the generated bot config");
  assert.equal(curveLeg.tokenIn, ownerBook.chains[s.chainId].tokens[s.tokenA].address);
  assert.equal(curveLeg.tokenOut, ownerBook.chains[s.chainId].tokens[s.tokenB].address);
  const missing = d.needsOwner.map((n) => n.field).join(" ");
  assert.doesNotMatch(missing, /tokenA|tokenB|steps\[\]\.pool/);
  assert.match(missing, /profitTokenPriceUsd/);
});

// ---------------------------------------------------------------------------------------------------------------
// keepers_evm PegKeeperV2
// ---------------------------------------------------------------------------------------------------------------
test("PegKeeper pools file: loadRunnerConfig reads it through KEEPER_PEGKEEPER_POOLS_FILE (disarmed) as N rows", () => {
  const config = loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: tmpState(), KEEPER_PEGKEEPER_POOLS_FILE: path.join(PK_DIR, PK_POOLS_FILE) });
  assert.ok(pkRows.length > 0);
  assert.deepEqual(config.pegKeeper.pools, pkRows);
  for (const row of pkRows) {
    assert.deepEqual(Object.keys(row).sort(), ["address", "decimals", "id", "lpTokenAddress", "rewardTokenPriceUsd", ...(row.actionDelayS !== undefined ? ["actionDelayS"] : [])].sort());
    assert.match(row.address, ADDR_RE);
    assert.match(row.lpTokenAddress, ADDR_RE);
    assert.equal(row.decimals, 18);
    assert.equal(row.rewardTokenPriceUsd, "1");
  }
});

test("PegKeeper provenance: every row's PegKeeper and LP token are verified with the keeper's own reads", () => {
  assertSelectorsMatchKeeper();
  const rows = new Map(pkProv.addresses.map((r) => [`${r.role}|${r.address}`, r]));
  for (const row of pkRows) {
    const pk = rows.get(`crvusd-pegkeeper-v2|${row.address}`);
    assert.ok(pk, `${row.address} has no provenance row`);
    assert.equal(pk.chainId, 1);
    assert.equal(pk.blockNumber, pkProv.chains[1].blockNumber);
    assert.match(pk.verifiedOn, /^\d{4}-\d{2}-\d{2}$/);
    for (const c of ["code", `pool()=${row.lpTokenAddress}`, "estimate_caller_profit()", "last_change()", "debt()"]) assert.ok(pk.checks.some((x) => x.startsWith(c)), `${row.address}: ${c}`);
    assert.match(pk.source, /peg_keepers\(i\) of monetary polic/);
    const lp = rows.get(`curve-pool-lp-token|${row.lpTokenAddress}`);
    assert.ok(lp?.checks.includes("decimals()=18"));
    assert.ok(lp.checks.includes("coins(0)=0xf939e0a03fb07f59a73314e73794be0e57ac1b4e") || lp.checks.includes("coins(1)=0xf939e0a03fb07f59a73314e73794be0e57ac1b4e"), "the pool holds crvUSD");
  }
  for (const e of pkProv.excluded) assert.ok(ADDR_RE.test(e.address) && e.reason);
});

test("PegKeeper dry run: scanPegKeepersV2 scans every row of the file (offline node), none idle", async () => {
  const NOW_S = 1_800_000_000;
  const hash = `0x${"cd".repeat(32)}`;
  const parentHash = parentOf(hash);
  const word = (n) => ({ success: true, returnData: `0x${padUint256(BigInt(n))}` });
  const fetchImpl = async (_url, init) => {
    const body = JSON.parse(init.body);
    const reply = (result) => ({ status: 200, ok: true, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result }) });
    if (body.method === "eth_chainId") return reply("0x1");
    if (body.method === "eth_getBlockByNumber") return reply({ number: "0x65", hash, parentHash, timestamp: `0x${NOW_S.toString(16)}`, baseFeePerGas: "0x2540be400" });
    if (body.method === "eth_call" && lc(body.params[0].to) === lc(MULTICALL3_ADDRESS)) {
      return reply(answerBatch(body.params[0].data, { chain: 1, number: 101, parentHash }, (calls) => calls.map((c) => {
        assert.ok(pkRows.some((r) => r.address === lc(c.target)), "only the file's PegKeepers are read");
        if (c.callData === PEG_KEEPER_SELECTORS.lastChange) return word(NOW_S - 5_000);
        if (c.callData === PEG_KEEPER_SELECTORS.actionDelay) return word(12);
        if (c.callData === PEG_KEEPER_SELECTORS.debt) return word(0);
        return word(0); // estimate_caller_profit() = 0: nothing to defend
      })));
    }
    throw new Error(`fake node: ${body.method} must never be sent`);
  };
  const config = loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: tmpState(), KEEPER_PEGKEEPER_POOLS_FILE: path.join(PK_DIR, PK_POOLS_FILE) });
  const rpc = makeEvmRpc("https://eth.example.invalid", { fetchImpl, retries: 0 });
  const res = await scanPegKeepersV2({ rpc, pools: config.pegKeeper.pools, ethPriceUsdWad: 3_000n * WAD, nowS: () => NOW_S });
  assert.equal(res.scanned, pkRows.length);
  assert.deepEqual(res.opportunities.map((o) => o.poolId), pkRows.map((r) => r.id));
  for (const o of res.opportunities) assert.notEqual(o.skipReason, "ACTION_DELAY_UNREADABLE");
});

test("PegKeeper file: the live signer's update() allowlist and the scan read the same rows", () => {
  const env = resolveKeeperTargetFiles({ KEEPER_PEGKEEPER_POOLS_FILE: path.join(PK_DIR, PK_POOLS_FILE) });
  const policy = buildEvmCallPolicy({ config: { prefix: "KEEPER", chains: new Map([[1, { chainId: 1 }]]) }, env });
  for (const row of pkRows) assert.ok(policy.rules.has(`1|${row.address}|${POLICY_SELECTORS.pegKeeperUpdate}`), row.address);
  const updates = [...policy.rules.keys()].filter((k) => k.endsWith(`|${POLICY_SELECTORS.pegKeeperUpdate}`));
  assert.equal(updates.length, pkRows.length);
});

test("env templates point the operator at the committed files", () => {
  const depegEnv = fs.readFileSync(path.join(ROOT, "stablecoin_depeg_bot", "env.example"), "utf8");
  assert.match(depegEnv, /^STABLE_DEPEG_POOLS_FILE=stablecoin_depeg_bot\/targets\/depeg_pools\.json$/m);
  assert.match(depegEnv, /^STABLE_DEPEG_LIVE_ARMED=0$/m);
  const keeperEnv = fs.readFileSync(path.join(ROOT, "keepers_evm", "env.example"), "utf8");
  assert.match(keeperEnv, /^KEEPER_PEGKEEPER_POOLS_FILE=keepers_evm\/targets\/pegkeeper_pools\.json$/m);
  assert.match(keeperEnv, /^KEEPER_PEGKEEPER_POOLS_JSON=\[\]$/m);
  assert.match(keeperEnv, /^KEEPER_LIVE_ARMED=0$/m);
  for (const p of ["stablecoin_depeg_bot/targets/depeg_pools.json", "keepers_evm/targets/pegkeeper_pools.json"]) assert.ok(fs.existsSync(path.join(ROOT, p)), p);
});

// ---------------------------------------------------------------------------------------------------------------
// generator helpers (pure)
// ---------------------------------------------------------------------------------------------------------------
const USDC = TOKEN_ANCHORS[1].find((t) => t.symbol === "USDC").address;
const USDT = TOKEN_ANCHORS[1].find((t) => t.symbol === "USDT").address;
const DAI = TOKEN_ANCHORS[1].find((t) => t.symbol === "DAI").address;
const USDS = TOKEN_ANCHORS[1].find((t) => t.symbol === "USDS").address;

test("curveCandidates keeps only 2-coin pools of anchored stables, once each, above the API hint", () => {
  const fake = "0x00000000000000000000000000000000000000f1";
  const rows = [
    { address: "0x1111111111111111111111111111111111111111", coinsAddresses: [USDC, USDT, "0x0000000000000000000000000000000000000000"], usdTotal: 9e6, id: "a" },
    { address: "0x1111111111111111111111111111111111111111", coinsAddresses: [USDC, USDT], usdTotal: 9e6, id: "dup" },
    { address: "0x2222222222222222222222222222222222222222", coinsAddresses: [USDC, fake], usdTotal: 9e9, id: "unanchored" },
    { address: "0x3333333333333333333333333333333333333333", coinsAddresses: [USDC, USDT, DAI], usdTotal: 9e9, id: "3coin" },
    { address: "0x4444444444444444444444444444444444444444", coinsAddresses: [DAI, USDC], usdTotal: 10, id: "tiny" },
    { address: "0x5555555555555555555555555555555555555555", coinsAddresses: [USDC, USDC], usdTotal: 9e9, id: "same" },
  ];
  const out = curveCandidates(rows, 1, { hintMinUsd: 5_000 });
  assert.deepEqual(out.map((c) => c.apiId), ["a"]);
  assert.deepEqual(out[0].coins, [lc(USDC), lc(USDT)]);
});

test("curveClmmSpec makes tokenA the CLMM token0 even when the Curve pool lists it second", () => {
  const spec = curveClmmSpec({
    chainId: 1,
    curve: { address: "0x1111111111111111111111111111111111111111", coins: [lc(USDT), lc(USDC)], offpegFeeMultiplier: 0 },
    clmm: { address: "0x2222222222222222222222222222222222222222", token0: lc(USDC), token1: lc(USDT), fee: 100 },
  });
  assert.equal(spec.tokenA, "USDC");
  assert.equal(spec.curve.idxA, 1);
  assert.equal(spec.curve.idxB, 0);
  assert.equal(spec.curve.offpegFeeMultiplier, 0);
  assert.deepEqual(spec.curve.decimals, [6, 6]);
});

test("psmDexSpec sets stableIsToken0 from the token order (DAI < USDC, USDC < USDS)", () => {
  const psm = (stable, key) => ({ key, address: "0x3333333333333333333333333333333333333333", gem: lc(USDC), pocket: "0x4444444444444444444444444444444444444444", stable: lc(stable) });
  const clmm = (a, b) => ({ kind: "clmm", address: "0x5555555555555555555555555555555555555555", token0: lc(a) < lc(b) ? lc(a) : lc(b), token1: lc(a) < lc(b) ? lc(b) : lc(a), fee: 100 });
  assert.equal(psmDexSpec({ psm: psm(DAI, "MCD_LITE_PSM_USDC_A"), dex: clmm(DAI, USDC) }).dex.stableIsToken0, true);
  const usds = psmDexSpec({ psm: psm(USDS, "WRAPPER_USDS_LITE_PSM_USDC_A"), dex: clmm(USDS, USDC) });
  assert.equal(usds.dex.stableIsToken0, false);
  assert.equal(usds.psm.mintCapRemainingUsdMicro, "0");
  assert.deepEqual([usds.dex.decimals0, usds.dex.decimals1], [6, 18]);
  assert.deepEqual(proposedAllowlist([usds]), { 1: [lc(USDC), lc(USDS)].sort() });
});

test("tokenListHas matches chain, address and symbol; parseActionDelays and pegKeeperRow keep owner values explicit", () => {
  const list = { tokens: [{ chainId: 1, address: USDC, symbol: "USDC" }, { chainId: 8453, address: USDT, symbol: "USDT" }] };
  assert.equal(tokenListHas(list, 1, lc(USDC), ["USDC"]), true);
  assert.equal(tokenListHas(list, 1, USDT, ["USDT"]), false);
  assert.equal(tokenListHas(list, 1, USDC, ["USDT"]), false);
  const pk = "0x9201da0d97caaaff53f01b2fb56767c7072de340";
  assert.deepEqual([...parseActionDelays(`${pk.toUpperCase().replace("0X", "0x")}=900`)], [[pk, "900"]]);
  assert.throws(() => parseActionDelays(`${pk}=0`));
  assert.throws(() => parseActionDelays("nope"));
  assert.equal(parseActionDelays("").size, 0);
  assert.equal(pegKeeperRow({ pegKeeper: pk, pool: USDC, otherSymbol: "USDC", lpDecimals: 18 }).actionDelayS, undefined);
  assert.equal(pegKeeperRow({ pegKeeper: pk, pool: USDC, otherSymbol: "USDC", lpDecimals: 18, actionDelayS: 900 }).actionDelayS, 900);
});

test("generator output guards: never an env / key / state/mainnet path; strict flags; no BigInt in JSON", () => {
  for (const p of [".env", "x/.env.local", "a/operator.key", "b/secret.json", "state/mainnet/x.json"]) assert.equal(isForbiddenOutputPath(p), true, p);
  assert.equal(isForbiddenOutputPath("stablecoin_depeg_bot/targets/depeg_pools.json"), false);
  assert.throws(() => parseFlags(["--bogus", "1"], new Set(["out"])));
  assert.throws(() => parseFlags(["--out"], new Set(["out"])));
  assert.deepEqual(parseFlags(["--out=x", "--rpc-1", "u"], new Set(["out", "rpc-1"])), { out: "x", "rpc-1": "u" });
  assert.throws(() => stableJson({ a: 1n }));
});
