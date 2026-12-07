/**
 * W68 Stage 1 fix round (Lane B) — regression tests for the cross-vendor review of PR #735 at beaa5c7a.
 * Offline fixtures only: a deterministic test seed, the in-memory fake Solana network, no real key, no network.
 *
 *   P0  Hard Line 5: Drift's staked SOL (dSOL) is refused at the central choke point (`isBlockedProtocol` in
 *       `sol_rpc_safety.mjs`), so the signer, the executor, both scanners, the feeder and the live pipeline inherit it.
 *       One test per bypass the reviewer reproduced; each asserts zero bundles and nothing simulated or signed.
 *   P1  Allowlist / registry lookups are own-key lookups (`constructor`, `__proto__`, `toString` are not venues).
 *   P2  The blockhash cache validates a refresh in full before it changes any state.
 *
 * A fix that refuses everything is a defect, so every refusal sits next to a control that still executes.
 */

import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import * as S from "../../sol_live_tx_signer.mjs";
import * as B from "../../jito_bundle_broadcaster.mjs";
import * as X from "../../sol_live_executor.mjs";
import {
  BLOCKED_SCAN_BUDGET_EXCEEDED,
  DRIFT_DSOL_MINT,
  DRIFT_PROGRAM_ID,
  bytesTouchDrift,
  createSolanaReadOnlyRpcClient,
  findBlockedProtocolPath,
  isBlockedProtocol,
  isDriftStakedSol,
} from "../../sol_rpc_safety.mjs";
import * as lstMod from "../../lst_clmm_scanner.mjs";
import { SAMPLE_LENDING_OBLIGATIONS, evaluateLendingLiquidation } from "../../lending_liq_scanner.mjs";
import * as writerMod from "../../live_pool_snapshot_writer.mjs";
import * as producerMod from "../../live_opportunity_producer.mjs";
import * as canaryMod from "../../quote_parity_and_canary.mjs";
import { buildSanctumCatalog, normalizeOrcaRow } from "../../pool_discovery_feeder.mjs";
import { BLOCKHASH_VALIDITY_BLOCKS, createBlockhashLeaderCache } from "../../blockhash_leader_cache.mjs";
import { loadRunnerConfig, runScanOnce } from "../../sol_jito_runner.mjs";
import {
  FAKE_BLOCK_ENGINE_URL,
  FAKE_FALLBACK_RPC_URL,
  FAKE_JUPITER_BASE,
  FAKE_RPC_URL,
  createFakeSolanaNetwork,
  pubkeyFor,
  seedFor,
  tokenAccountData,
} from "../helpers/fake_solana_network.mjs";

const { SAMPLE_LST_CLMM_OPPORTUNITIES, SUPPORTED_LSTS, evaluateLstClmmArb, scanLstClmmOpportunities } = lstMod;

const SCAN_CFG = Object.freeze({
  currentSlot: 310_000_102n,
  solPriceUsdMicros: 150_000_000n,
  microLamportsPerCu: 20_000n,
  tipFloorP50Lamports: 15_000n,
  tipFloorP75Lamports: 60_000n,
  tipFloorP95Lamports: 250_000n,
});
const DSOL_BYTES = S.decodePubkey(DRIFT_DSOL_MINT);
const DRIFT_BYTES = S.decodePubkey(DRIFT_PROGRAM_ID);
const SIGNER = S.solanaSignerFromSeed(seedFor("sol-operator"));
const PAYER = SIGNER.publicKey;
const ataOf = (mint, tokenProgram = S.SPL_TOKEN_PROGRAM_ID) => S.getAssociatedTokenAddress({ owner: PAYER, mint, tokenProgram });
const WSOL_ATA = ataOf(S.WSOL_MINT);
const DSOL_ATA = ataOf(DRIFT_DSOL_MINT);
const JITOSOL_MINT = SUPPORTED_LSTS.JitoSOL.mint;
const BORROW = 10_000_000_000n;
const PROFITABLE_OUT = BORROW + 5_000_000_000n;
const TIP = S.JITO_TIP_ACCOUNTS[2];
const JITOSOL_SAMPLE = SAMPLE_LST_CLMM_OPPORTUNITIES.find((o) => o.lstSymbol === "JitoSOL");
const KLEND_OBLIGATION = SAMPLE_LENDING_OBLIGATIONS.find((o) => o.protocol === "klend");

function tmp(t, prefix) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

const tokenAcct = (mint, amount) => ({ lamports: 2_039_280n, owner: S.SPL_TOKEN_PROGRAM_ID, data: tokenAccountData({ mint, owner: PAYER, amount }) });

/** Fake mainnet: the payer holds SOL, WSOL, a little JitoSOL and (so nothing fails for lack of an account) a dSOL account. */
function makeNet({ jupiter = null } = {}) {
  const net = createFakeSolanaNetwork({
    slot: 310_000_102n,
    jupiter,
    simulate: (ctx) => {
      const post = new Map(ctx.pre);
      const payer = ctx.pre.get(PAYER);
      const tip = ctx.tx.message.compiledInstructions.at(-1).data.readBigUInt64LE(4);
      post.set(PAYER, { ...payer, lamports: payer.lamports - tip - 20_000n });
      const preWsol = ctx.pre.get(WSOL_ATA)?.data?.readBigUInt64LE(64) ?? 0n;
      post.set(WSOL_ATA, tokenAcct(S.WSOL_MINT, preWsol + tip + 5_000_000n));
      return { post, unitsConsumed: 310_000 };
    },
  });
  net.setAccount(PAYER, { lamports: 5_000_000_000n });
  net.setAccount(WSOL_ATA, tokenAcct(S.WSOL_MINT, 2_000_000_000n));
  net.setAccount(DSOL_ATA, tokenAcct(DRIFT_DSOL_MINT, 10_000n));
  net.setAccount(ataOf(JITOSOL_MINT), tokenAcct(JITOSOL_MINT, 10_000n));
  return net;
}

function armedEnv(extra = {}) {
  return {
    SOL_JITO_LIVE_ARMED: "1",
    APEX_SOL_PRIVATE_KEY: JSON.stringify([...seedFor("sol-operator"), ...SIGNER.publicKeyBytes]),
    SOL_RPC_PRIMARY_URL: FAKE_RPC_URL,
    SOL_RPC_FALLBACK_URL: FAKE_FALLBACK_RPC_URL,
    SOL_JITO_BLOCK_ENGINE_REGIONS: "frankfurt",
    SOL_JITO_KLEND_FLASH_FEE_BPS: "0",
    ...extra,
  };
}

const JUPITER_ENV = Object.freeze({
  SOL_JITO_JUPITER_API_URL: FAKE_JUPITER_BASE,
  SOL_JITO_KLEND_LENDING_MARKET_AUTHORITY: pubkeyFor("klend-lma"),
  SOL_JITO_KLEND_WSOL_RESERVE: pubkeyFor("klend-wsol-reserve"),
  SOL_JITO_KLEND_WSOL_LIQUIDITY_SUPPLY: pubkeyFor("klend-wsol-supply"),
  SOL_JITO_KLEND_WSOL_FEE_RECEIVER: pubkeyFor("klend-wsol-fee"),
  SOL_JITO_KLEND_FLASH_FEE_BPS: "1",
  SOL_JITO_LIVE_SLIPPAGE_BPS: "30",
});

const ro = (pubkey, isSigner = false) => ({ pubkey, isSigner, isWritable: false });
const rw = (pubkey) => ({ pubkey, isSigner: false, isWritable: true });

/** One Orca Whirlpool exact-in swap. `extraReadonly` appends accounts; `extraData` appends raw bytes to the data. */
function orcaSwap(src, out, amount, minOut, { extraReadonly = [], extraData = Buffer.alloc(0) } = {}) {
  const args = Buffer.alloc(34);
  args.writeBigUInt64LE(amount, 0);
  args.writeBigUInt64LE(minOut, 8);
  args[32] = 1;
  args[33] = 1;
  return {
    programId: S.ORCA_WHIRLPOOL_PROGRAM_ID,
    accounts: [
      ro(S.SPL_TOKEN_PROGRAM_ID),
      ro(PAYER, true),
      rw(pubkeyFor("whirlpool")),
      rw(src),
      rw(pubkeyFor("vault-a")),
      rw(out),
      rw(pubkeyFor("vault-b")),
      rw(pubkeyFor("tick-0")),
      ro(pubkeyFor("oracle")),
      ...extraReadonly.map((pk) => ro(pk)),
    ],
    data: Buffer.concat([S.anchorDiscriminator("swap"), args, extraData]).toString("base64"),
  };
}

const KLEND = Object.freeze({
  lendingMarket: X.KAMINO_MAIN_MARKET,
  lendingMarketAuthority: pubkeyFor("klend-lma"),
  reserve: pubkeyFor("klend-wsol-reserve"),
  reserveLiquidityMint: S.WSOL_MINT,
  reserveLiquiditySupply: pubkeyFor("klend-wsol-supply"),
  reserveLiquidityFeeReceiver: pubkeyFor("klend-wsol-fee"),
});

const execution = (middleInstructions, addressLookupTableAddresses = []) => ({
  flashProvider: "klend",
  borrowLamports: String(BORROW),
  klend: { ...KLEND },
  middleInstructions,
  addressLookupTableAddresses,
});

const HEALTHY_SWAP = () => [orcaSwap(WSOL_ATA, WSOL_ATA, BORROW, PROFITABLE_OUT)];
const DSOL_NAMED_SWAPS = () => [
  orcaSwap(WSOL_ATA, DSOL_ATA, BORROW, BORROW, { extraReadonly: [DRIFT_DSOL_MINT] }),
  orcaSwap(DSOL_ATA, WSOL_ATA, BORROW, PROFITABLE_OUT, { extraReadonly: [DRIFT_DSOL_MINT] }),
];
/** A swap into and out of the payer's dSOL token account that never names the mint. */
const DSOL_ACCOUNT_ONLY_SWAPS = () => [orcaSwap(WSOL_ATA, DSOL_ATA, BORROW, BORROW), orcaSwap(DSOL_ATA, WSOL_ATA, BORROW, PROFITABLE_OUT)];

async function liveRuntime(t, net, env = armedEnv(), extra = {}) {
  const cfg = loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: tmp(t, "w68-hl5-") });
  const rt = await X.createSolLiveRuntime({ env, cfg, fetchImpl: net.fetch, signerLockDir: tmp(t, "w68-hl5-lock-"), haltPaths: [], ...extra });
  t.after(() => rt.release());
  return { rt, cfg };
}

/** The armed opportunity-file path, end to end: scanners -> live cycle -> fake Block Engine. */
async function armedScan(t, { net = makeNet(), env = armedEnv(), obligations = [], lstOpportunities = [], runtimeExtra = {} } = {}) {
  const { rt, cfg } = await liveRuntime(t, net, env, runtimeExtra);
  const scannerEnv = B.deriveScannerEnv(env);
  const rpcClient = createSolanaReadOnlyRpcClient({ rpcUrls: [FAKE_RPC_URL, FAKE_FALLBACK_RPC_URL], env: scannerEnv, fetchImpl: net.fetch });
  const res = await runScanOnce({ env: scannerEnv, config: cfg, rpcClient, live: rt, obligations, lstOpportunities });
  return { res, net, rt };
}

/** Nothing reached the key or the wire: no simulation (it runs on the signed bytes), no `sendBundle`, no bundle. */
function assertNothingSignedOrSent(net, label) {
  assert.equal(net.calls.sentBundles.length, 0, `${label}: zero bundles sent`);
  assert.equal(net.rpcMethods().includes("simulateTransaction"), false, `${label}: nothing was simulated (simulation runs on signed bytes)`);
  assert.equal(net.calls.blockEngine.filter((c) => c.method === "sendBundle").length, 0, `${label}: sendBundle was never called`);
}

function assertSentOne(net, label) {
  assert.equal(net.calls.sentBundles.length, 1, `${label}: exactly one bundle sent`);
  const wire = Buffer.from(net.calls.sentBundles[0].txs[0], "base64");
  assert.equal(wire.includes(DSOL_BYTES), false, `${label}: the signed bytes do not hold the dSOL mint`);
  assert.equal(wire.includes(S.decodePubkey(DSOL_ATA)), false, `${label}: the signed bytes do not hold the payer's dSOL account`);
}

// =============================================================================
// P0 — the central rule
// =============================================================================

test("central rule: the dSOL mint constant is the repo's one constant and decodes to a 32-byte key", () => {
  assert.equal(DRIFT_DSOL_MINT, SUPPORTED_LSTS.dSOL.mint, "the catalog entry uses the central constant");
  assert.equal(lstMod.DRIFT_DSOL_MINT, DRIFT_DSOL_MINT);
  assert.equal(writerMod.DRIFT_DSOL_MINT, DRIFT_DSOL_MINT);
  assert.equal(DSOL_BYTES.length, 32);
  assert.equal(S.base58Encode(DSOL_BYTES), DRIFT_DSOL_MINT, "round-trips through the signer's own base58 codec");
  assert.equal(lstMod.isDriftStakedSol, isDriftStakedSol, "one implementation, re-exported");
  assert.notEqual(DRIFT_DSOL_MINT, DRIFT_PROGRAM_ID);
});

test("central rule: isBlockedProtocol refuses the exact dSOL mint and the dsol symbol, and never case-folds a mint", () => {
  const blocked = [
    DRIFT_DSOL_MINT,
    ` ${DRIFT_DSOL_MINT}\n`,
    `orca_whirlpool:${DRIFT_DSOL_MINT}`,
    `${S.WSOL_MINT}/${DRIFT_DSOL_MINT}`,
    "dSOL",
    "dsol",
    "DSOL",
    " dSoL ",
    "\tdSOL\n",
    "dSOL/SOL",
    "SOL-dSOL",
    "sanctum_infinity:dSOL",
    Buffer.from(DSOL_BYTES),
    new Uint8Array(DSOL_BYTES),
    [...DSOL_BYTES],
    JSON.parse(JSON.stringify(Buffer.from(DSOL_BYTES))),
    Buffer.concat([Buffer.alloc(7, 1), DSOL_BYTES, Buffer.alloc(3, 2)]),
    Buffer.from(DRIFT_BYTES),
    Buffer.from("dSOL"),
    Buffer.from("drift_v2"),
    DRIFT_PROGRAM_ID,
    DRIFT_PROGRAM_ID.toLowerCase(),
    "drift",
  ];
  for (const v of blocked) assert.equal(isBlockedProtocol(v), true, `blocked: ${Buffer.isBuffer(v) ? `bytes(${v.length})` : JSON.stringify(v)}`);

  const amountThatSpellsDsol = Buffer.alloc(8);
  amountThatSpellsDsol.write("dsol", 0, "latin1"); // 1_819_243_364 lamports, little-endian: binary, not a symbol
  const allowed = [
    DRIFT_DSOL_MINT.toLowerCase(), // base58 is case-sensitive: a re-cased mint is not this mint
    DRIFT_DSOL_MINT.toUpperCase(),
    DRIFT_DSOL_MINT.slice(0, -1),
    "JitoSOL",
    "mSOL",
    "INF",
    "bSOL",
    "SOL",
    "wSOL",
    "dsolar",
    "bridgedsol",
    "xdsol1",
    SUPPORTED_LSTS.JitoSOL.mint,
    SUPPORTED_LSTS.mSOL.mint,
    SUPPORTED_LSTS.INF.mint,
    SUPPORTED_LSTS.bSOL.mint,
    S.WSOL_MINT,
    WSOL_ATA,
    DSOL_ATA, // a derived address is not recognisable as text: the live plan gate covers it (below)
    "orca_whirlpool",
    "klend",
    "sanctum_infinity",
    "Whirlpool",
    S.decodePubkey(S.WSOL_MINT),
    S.decodePubkey(SUPPORTED_LSTS.JitoSOL.mint),
    amountThatSpellsDsol,
    Buffer.alloc(64, 7),
    [1, 2, 3],
    "",
    null,
    undefined,
    0,
    123n,
  ];
  for (const v of allowed) assert.equal(isBlockedProtocol(v), false, `allowed: ${Buffer.isBuffer(v) ? `bytes(${v.length})` : JSON.stringify(typeof v === "bigint" ? String(v) : v)}`);

  // isDriftStakedSol is identity only (the whole value is the symbol or the mint), text or 32 raw bytes.
  for (const v of ["dSOL", " dsol ", "DSOL", DRIFT_DSOL_MINT, ` ${DRIFT_DSOL_MINT} `, Buffer.from(DSOL_BYTES), [...DSOL_BYTES]]) assert.equal(isDriftStakedSol(v), true);
  for (const v of ["JitoSOL", "dSOL/SOL", DRIFT_DSOL_MINT.toLowerCase(), S.decodePubkey(S.WSOL_MINT), "", null, undefined]) assert.equal(isDriftStakedSol(v), false);
  assert.equal(bytesTouchDrift(Buffer.concat([Buffer.alloc(40), DSOL_BYTES])), true);
  assert.equal(bytesTouchDrift(Buffer.alloc(31)), false);
});

test("central rule: findBlockedProtocolPath walks fields, keys, bytes and encoded instruction data, and fails closed past its budget", () => {
  assert.equal(findBlockedProtocolPath(JITOSOL_SAMPLE), null, "a healthy sample is clean");
  assert.equal(findBlockedProtocolPath({ ...JITOSOL_SAMPLE, execution: execution(HEALTHY_SWAP()) }), null, "a healthy execution block is clean");
  assert.equal(findBlockedProtocolPath({ a: { b: [{ pubkey: DRIFT_DSOL_MINT }] } }), "a.b[0].pubkey");
  assert.equal(findBlockedProtocolPath({ execution: execution(DSOL_NAMED_SWAPS()) }), "execution.middleInstructions[0].accounts[9].pubkey");
  assert.equal(findBlockedProtocolPath({ execution: execution(HEALTHY_SWAP(), [DRIFT_DSOL_MINT]) }), "execution.addressLookupTableAddresses[0]");
  assert.equal(findBlockedProtocolPath({ tokens: { dSOL: 1n } }), "tokens.dSOL(key)");
  assert.equal(findBlockedProtocolPath({ lstMint: Buffer.from(DSOL_BYTES) }), "lstMint");
  // The mint as raw bytes inside instruction data: base64 (the opportunity-file form), hex, and a Buffer.
  const withBytes = Buffer.concat([S.anchorDiscriminator("swap"), Buffer.alloc(34), DSOL_BYTES]);
  assert.equal(findBlockedProtocolPath({ ix: { data: withBytes.toString("base64") } }), "ix.data");
  assert.equal(findBlockedProtocolPath({ ix: { data: withBytes.toString("hex") } }), "ix.data");
  assert.equal(findBlockedProtocolPath({ ix: { data: `0x${withBytes.toString("hex")}` } }), "ix.data");
  assert.equal(findBlockedProtocolPath({ ix: { data: withBytes } }), "ix.data");
  assert.equal(findBlockedProtocolPath({ ix: { data: Buffer.concat([Buffer.alloc(9), DRIFT_BYTES]).toString("base64") } }), "ix.data");
  assert.equal(findBlockedProtocolPath({ ix: { data: Buffer.concat([S.anchorDiscriminator("swap"), Buffer.alloc(66)]).toString("base64") } }), null);
  // Too deep or too large to scan is refused, never waved through.
  let deep = { leaf: "ok" };
  for (let i = 0; i < 40; i += 1) deep = { next: deep };
  assert.equal(findBlockedProtocolPath(deep), BLOCKED_SCAN_BUDGET_EXCEEDED);
  assert.equal(findBlockedProtocolPath(Array.from({ length: 70_000 }, (_, i) => `k${i}`)), BLOCKED_SCAN_BUDGET_EXCEEDED);
  assert.equal(findBlockedProtocolPath(Array.from({ length: 12 }, () => ({ key: pubkeyFor("alt"), addresses: Array.from({ length: 256 }, (_, i) => pubkeyFor(`a${i}`)) }))), null, "a dozen full lookup tables fit the budget");
  const cyclic = { name: "loop" };
  cyclic.self = cyclic;
  assert.equal(findBlockedProtocolPath(cyclic), BLOCKED_SCAN_BUDGET_EXCEEDED);
  assert.equal(evaluateLstClmmArb({ ...JITOSOL_SAMPLE, extra: deep }, SCAN_CFG).reason, "BLOCKED_PROTOCOL_DRIFT", "an unscannable candidate is refused");
});

// =============================================================================
// P0 — the reviewer's reproduced bypasses, one test each
// =============================================================================

test("bypass 1 (armed, offline): a candidate labelled JitoSOL whose execution swaps dSOL is refused; the healthy JitoSOL arb still sends one bundle", async (t) => {
  const control = await armedScan(t, { lstOpportunities: [{ ...JITOSOL_SAMPLE, opportunityId: "healthy-jitosol-arb", borrowSolLamports: BORROW, execution: execution(HEALTHY_SWAP()) }] });
  assert.equal(control.res.liveCycle.results[0].status, "SENT");
  assertSentOne(control.net, "control");

  const disguises = {
    "mint as an instruction account": execution(DSOL_NAMED_SWAPS()),
    "mint in the lookup-table list": execution(HEALTHY_SWAP(), [DRIFT_DSOL_MINT]),
    "mint as raw bytes in instruction data": execution([orcaSwap(WSOL_ATA, WSOL_ATA, BORROW, PROFITABLE_OUT, { extraData: DSOL_BYTES })]),
    "Drift program id as raw bytes in instruction data": execution([orcaSwap(WSOL_ATA, WSOL_ATA, BORROW, PROFITABLE_OUT, { extraData: DRIFT_BYTES })]),
  };
  for (const [label, exec] of Object.entries(disguises)) {
    const candidate = { ...JITOSOL_SAMPLE, opportunityId: "disguised-in-execution", borrowSolLamports: BORROW, execution: exec };
    const verdict = evaluateLstClmmArb(candidate, SCAN_CFG);
    assert.equal(verdict.executable, false, label);
    assert.equal(verdict.reason, "BLOCKED_PROTOCOL_DRIFT", label);
    assert.match(verdict.blockedField, /^execution\./, `${label}: the refusal names where it was found`);
    const { res, net } = await armedScan(t, { lstOpportunities: [candidate] });
    assertNothingSignedOrSent(net, label);
    assert.equal(res.status.broadcastsAttempted, 0, label);
    assert.equal(res.liveCycle.submitted, 0, label);
  }
});

test("bypass 2 (armed, offline): a lending liquidation with dSOL collateral or debt is refused by the scanner and never sent", async (t) => {
  assert.equal(evaluateLendingLiquidation(KLEND_OBLIGATION, SCAN_CFG).executable, true, "control: the klend sample is executable");
  const fields = {
    collateralSymbol: "dSOL",
    collateralAsset: " dsol ",
    collateralMint: DRIFT_DSOL_MINT,
    debtSymbol: "DSOL",
    debtAsset: "dSOL",
    debtMint: DRIFT_DSOL_MINT,
    lstMint: DRIFT_DSOL_MINT,
    withdrawReserveMint: DRIFT_DSOL_MINT, // a field no list names: the walk still finds it
  };
  for (const [field, value] of Object.entries(fields)) {
    const verdict = evaluateLendingLiquidation({ ...KLEND_OBLIGATION, [field]: value }, SCAN_CFG);
    assert.equal(verdict.executable, false, field);
    assert.equal(verdict.blocked, true, field);
    assert.equal(verdict.reason, "BLOCKED_PROTOCOL_DRIFT", field);
    assert.equal(verdict.blockedField, field);
  }
  assert.equal(evaluateLendingLiquidation({ ...KLEND_OBLIGATION, collateralMint: Buffer.from(DSOL_BYTES) }, SCAN_CFG).reason, "BLOCKED_PROTOCOL_DRIFT", "mint as raw bytes");
  assert.equal(evaluateLendingLiquidation({ ...KLEND_OBLIGATION, collateralMint: SUPPORTED_LSTS.JitoSOL.mint, collateralSymbol: "JitoSOL" }, SCAN_CFG).executable, true, "JitoSOL collateral stays executable");

  // The reviewer's exact case, with an execution block that would clear the profit floor.
  const dsolLiquidation = {
    ...KLEND_OBLIGATION,
    obligationId: "klend-liq-fixture",
    collateralAsset: "dSOL",
    collateralSymbol: "dSOL",
    collateralMint: DRIFT_DSOL_MINT,
    execution: execution(DSOL_NAMED_SWAPS()),
  };
  const { res, net } = await armedScan(t, { obligations: [dsolLiquidation] });
  assert.equal(res.lendingSummary.executableCount, 0);
  assertNothingSignedOrSent(net, "dSOL-collateral liquidation");
  assert.equal(res.status.broadcastsAttempted, 0);
});

/** A fake Jupiter: a direct route, or one that goes through `viaMint`. `legMints: false` hides the mints from the route plan. */
function jupiterRouting({ viaMint = null, legMints = true } = {}) {
  const POOL1 = pubkeyFor("jup-pool-1");
  const POOL2 = pubkeyFor("jup-pool-2");
  const leg = (ammKey, inputMint, outputMint) => ({ swapInfo: { ammKey, label: "Whirlpool", ...(legMints ? { inputMint, outputMint } : {}) }, percent: 100 });
  return {
    quote(q) {
      const amount = BigInt(q.amount);
      const out = q.inputMint === S.WSOL_MINT ? amount : (amount * 10_060n) / 10_000n;
      return {
        inputMint: q.inputMint,
        outputMint: q.outputMint,
        inAmount: String(amount),
        outAmount: String(out),
        swapMode: "ExactIn",
        platformFee: null,
        contextSlot: 310_000_100, // Jupiter's priced-at slot (W68 #766: required on 2-hop legs)
        otherAmountThreshold: String((out * (10_000n - BigInt(q.slippageBps))) / 10_000n),
        slippageBps: Number(q.slippageBps),
        routePlan: viaMint ? [leg(POOL1, q.inputMint, viaMint), leg(POOL2, viaMint, q.outputMint)] : [leg(POOL1, q.inputMint, q.outputMint)],
      };
    },
    swapInstructions({ quoteResponse: q }) {
      const tail = Buffer.alloc(19);
      tail.writeBigUInt64LE(BigInt(q.inAmount), 0);
      tail.writeBigUInt64LE(BigInt(q.outAmount), 8);
      tail.writeUInt16LE(q.slippageBps, 16);
      const accounts = [
        ro(S.SPL_TOKEN_PROGRAM_ID),
        ro(PAYER, true),
        rw(ataOf(q.inputMint)),
        rw(ataOf(q.outputMint)),
        ro(S.JUPITER_V6_PROGRAM_ID),
        ro(q.outputMint),
        ro(S.JUPITER_V6_PROGRAM_ID),
        ro(pubkeyFor("jup-event-auth")),
        ro(S.JUPITER_V6_PROGRAM_ID),
        rw(POOL1),
        ...(viaMint ? [ro(viaMint), rw(POOL2)] : []),
      ];
      const steps = viaMint ? [2, 0, 0, 0, 17, 1, 100, 0, 1, 17, 1, 100, 1, 2] : [1, 0, 0, 0, 17, 1, 100, 0, 1];
      const data = Buffer.concat([S.anchorDiscriminator("route"), Buffer.from(steps), tail]).toString("base64");
      return { swapInstruction: { programId: S.JUPITER_V6_PROGRAM_ID, accounts, data }, setupInstructions: [], addressLookupTableAddresses: [] };
    },
  };
}

const KLEND_FEE_READER = { klendFlashFeeReader: async () => ({ expectedFlashFeeBps: 1n, flashLoanFeeSf: S.KLEND_FRACTION_ONE / 10_000n }) };

test("bypass 3 (armed, offline): a healthy JitoSOL arb whose Jupiter route hops through dSOL is refused; the direct route still sends", async (t) => {
  const jito = { ...JITOSOL_SAMPLE, borrowSolLamports: BORROW };
  const env = armedEnv(JUPITER_ENV);

  const control = await armedScan(t, { net: makeNet({ jupiter: jupiterRouting() }), env, lstOpportunities: [jito], runtimeExtra: KLEND_FEE_READER });
  assert.equal(control.res.liveCycle.results[0].status, "SENT", "control: WSOL -> JitoSOL -> WSOL goes out");
  assertSentOne(control.net, "control");

  for (const [label, jupiter] of [
    ["dSOL named in the route plan", jupiterRouting({ viaMint: DRIFT_DSOL_MINT })],
    ["route plan hides the mints, the swap accounts still carry dSOL", jupiterRouting({ viaMint: DRIFT_DSOL_MINT, legMints: false })],
  ]) {
    const { res, net } = await armedScan(t, { net: makeNet({ jupiter }), env, lstOpportunities: [jito], runtimeExtra: KLEND_FEE_READER });
    const row = res.liveCycle.results[0];
    assert.equal(row.status, "REFUSED", label);
    assert.equal(row.reason, "BLOCKED_PROTOCOL_DRIFT", label);
    assert.equal(row.txSignature, null, `${label}: no signature exists`);
    assertNothingSignedOrSent(net, label);
  }
});

test("bypass 4a (armed, offline): a direct runCycle for the dSOL mint never signs, whatever the candidate calls itself", async (t) => {
  for (const lstSymbol of ["dSOL", "JitoSOL", undefined]) {
    const net = makeNet({ jupiter: jupiterRouting() });
    const { rt } = await liveRuntime(t, net, armedEnv(JUPITER_ENV), KLEND_FEE_READER);
    const res = await rt.runCycle({
      candidates: [
        {
          kind: "SOL_LST_CLMM_ARB",
          opportunityId: "direct-cycle-fixture",
          executable: true,
          ...(lstSymbol ? { lstSymbol } : {}),
          lstMint: DRIFT_DSOL_MINT,
          dexVenue: "orca_whirlpool",
          direction: "CLMM_BUY_LST_SANCTUM_UNSTAKE",
          borrowSolLamports: BORROW,
          grossProfitBeforeTipLamports: 20_000_000n,
          netProfitLamports: 10_000_000n,
        },
      ],
      jitoConfig: { minProfitLamports: 50_000n, microLamportsPerCu: 0n },
    });
    assert.equal(res.results[0].status, "REFUSED", `lstSymbol=${lstSymbol}`);
    assert.equal(res.results[0].reason, "BLOCKED_PROTOCOL_DRIFT", `lstSymbol=${lstSymbol}`);
    assertNothingSignedOrSent(net, `lstSymbol=${lstSymbol}`);
  }
});

function trySign({ middle, alts = [], labels = [] }) {
  const instructions = S.composeFlashArbInstructions({
    payer: PAYER,
    computeUnitLimit: 400_000n,
    computeUnitPriceMicroLamports: 1_000n,
    flashProvider: "klend",
    borrowLamports: BORROW,
    klend: { ...KLEND, userLiquidity: WSOL_ATA },
    middleInstructions: middle,
    tip: { account: TIP, lamports: 25_000n },
  });
  return S.buildSignedV0Transaction({ signer: SIGNER, instructions, recentBlockhash: pubkeyFor("bh-signer-test"), addressLookupTables: alts, layout: "flash_arb", labels });
}

test("bypass 4b: the signer refuses the dSOL mint in an account, a lookup table and a label, exactly as it refuses the Drift program", () => {
  const clean = () => orcaSwap(WSOL_ATA, WSOL_ATA, BORROW, PROFITABLE_OUT);
  assert.match(trySign({ middle: [clean()] }).txSignature, /^[1-9A-HJ-NP-Za-km-z]{64,90}$/, "control: a clean plan signs");
  assert.match(trySign({ middle: [clean()], alts: [{ key: pubkeyFor("alt-ok"), addresses: [SUPPORTED_LSTS.JitoSOL.mint] }], labels: ["JitoSOL", "orca_whirlpool"] }).txSignature, /./, "control: JitoSOL in a table and a label signs");
  const refused = {
    "dSOL mint as an account": { middle: [orcaSwap(WSOL_ATA, WSOL_ATA, BORROW, PROFITABLE_OUT, { extraReadonly: [DRIFT_DSOL_MINT] })] },
    "Drift program in a lookup table": { middle: [clean()], alts: [{ key: pubkeyFor("alt-1"), addresses: [DRIFT_PROGRAM_ID] }] },
    "dSOL mint as a lookup table key": { middle: [clean()], alts: [{ key: DRIFT_DSOL_MINT, addresses: [pubkeyFor("x")] }] },
    "dSOL symbol in a label": { middle: [clean()], labels: ["dSOL"] },
    "dSOL symbol in a label, other case": { middle: [clean()], labels: ["  dsol "] },
    "dSOL mint in a label": { middle: [clean()], labels: [DRIFT_DSOL_MINT] },
    "Drift program as an account": { middle: [orcaSwap(WSOL_ATA, WSOL_ATA, BORROW, PROFITABLE_OUT, { extraReadonly: [DRIFT_PROGRAM_ID] })] },
  };
  for (const [label, args] of Object.entries(refused)) {
    assert.throws(() => trySign(args), (err) => err.code === "BLOCKED_PROTOCOL_DRIFT", label);
  }
  // Round 2 (re-review P2): the dSOL mint listed in a table at an index no instruction references. Today the signer
  // (locked by PR #729) still refuses the whole table; once its entry check reads `isBlockedUnreferencedTableEntry` it
  // signs, because the message loads nothing from that index. Both states are valid here; any other error is not.
  try {
    const signed = trySign({ middle: [clean()], alts: [{ key: pubkeyFor("alt-1"), addresses: [DRIFT_DSOL_MINT] }] });
    assert.equal(Buffer.from(signed.base64, "base64").includes(DSOL_BYTES), false, "an unreferenced entry never reaches the signed bytes");
  } catch (err) {
    assert.equal(err.code, "BLOCKED_PROTOCOL_DRIFT", `unreferenced dSOL table entry: ${err.message}`);
  }
});

test("bypass 4c: a dSOL mint supplied as raw bytes, or under a field no list names, never passes the LST scanner", () => {
  for (const [label, patch] of Object.entries({
    "raw 32-byte Buffer in lstMint": { lstMint: Buffer.from(DSOL_BYTES) },
    "Uint8Array in lstMint": { lstMint: new Uint8Array(DSOL_BYTES) },
    "byte array in lstMint": { lstMint: [...DSOL_BYTES] },
    "mint in tokenMint": { tokenMint: DRIFT_DSOL_MINT },
    "mint in outputMint": { outputMint: DRIFT_DSOL_MINT },
    "symbol in a nested note": { meta: { pair: "dSOL/SOL" } },
    "an id that names dSOL": { opportunityId: "dsol-orca-discount-005" },
  })) {
    const verdict = evaluateLstClmmArb({ ...JITOSOL_SAMPLE, ...patch }, SCAN_CFG);
    assert.equal(verdict.executable, false, label);
    assert.equal(verdict.reason, "BLOCKED_PROTOCOL_DRIFT", label);
    assert.equal(verdict.netProfitLamports, 0n, label);
  }
  assert.equal(evaluateLstClmmArb({ ...JITOSOL_SAMPLE, lstMint: S.decodePubkey(SUPPORTED_LSTS.JitoSOL.mint) }, SCAN_CFG).reason !== "BLOCKED_PROTOCOL_DRIFT", true, "JitoSOL's own mint bytes are not Drift");
});

test("bypass 4d: the pool-discovery feeder refuses dSOL pools by mint or by symbol, and still accepts the same pool on JitoSOL", () => {
  const row = (mintB, symbolB) => ({
    address: pubkeyFor("orca-lst-pool"),
    tokenMintA: S.WSOL_MINT,
    tokenMintB: mintB,
    tokenA: { address: S.WSOL_MINT, decimals: 9, symbol: "SOL" },
    tokenB: { address: mintB, decimals: 9, symbol: symbolB },
    tvlUsdc: "5000000",
    feeRate: 400,
    price: "1.08",
  });
  assert.equal(normalizeOrcaRow(row(SUPPORTED_LSTS.JitoSOL.mint, "JitoSOL")).ok, true, "control");
  assert.equal(normalizeOrcaRow(row(DRIFT_DSOL_MINT, "dSOL")).reason, "BLOCKED_PROTOCOL_DRIFT");
  assert.equal(normalizeOrcaRow(row(DRIFT_DSOL_MINT, "SOMETHING")).reason, "BLOCKED_PROTOCOL_DRIFT", "by mint alone");
  assert.equal(normalizeOrcaRow(row(pubkeyFor("unknown-mint"), " dSOL ")).reason, "BLOCKED_PROTOCOL_DRIFT", "by symbol alone");

  // The Sanctum catalog never turns dSOL into a pool, even with complete (valid) rows for it.
  const all = Object.fromEntries(Object.values(SUPPORTED_LSTS).map((l) => [l.mint, "1275866054"]));
  const built = buildSanctumCatalog(all, all, 150_000_000n);
  assert.deepEqual(built.pools.map((p) => p.pool.poolId).sort(), ["sanctum_infinity:INF", "sanctum_infinity:JitoSOL", "sanctum_infinity:bSOL", "sanctum_infinity:mSOL"]);
  assert.deepEqual(built.rejected, [{ poolId: "sanctum_infinity:dSOL", reason: "BLOCKED_PROTOCOL_DRIFT" }]);
});

test("scanner bypassed (armed, offline): a direct runCycle whose execution names the dSOL mint is refused at build, before simulation", async (t) => {
  const net = makeNet();
  const { rt } = await liveRuntime(t, net);
  const res = await rt.runCycle({
    candidates: [
      {
        kind: "SOL_LST_CLMM_ARB",
        opportunityId: "direct-execution-fixture",
        executable: true,
        lstSymbol: "JitoSOL",
        lstMint: JITOSOL_MINT,
        dexVenue: "orca_whirlpool",
        direction: "CLMM_BUY_LST_SANCTUM_UNSTAKE",
        borrowSolLamports: BORROW,
        grossProfitBeforeTipLamports: 20_000_000n,
        netProfitLamports: 10_000_000n,
        execution: execution(DSOL_NAMED_SWAPS()),
      },
    ],
    jitoConfig: { minProfitLamports: 50_000n, microLamportsPerCu: 0n },
  });
  assert.deepEqual([res.results[0].status, res.results[0].stage, res.results[0].reason, res.results[0].txSignature], ["REFUSED", "build", "BLOCKED_PROTOCOL_DRIFT", null]);
  assertNothingSignedOrSent(net, "direct execution");
});

// =============================================================================
// P0 — the live pipeline's plan gate: what the string checks cannot see
// =============================================================================

test("live plan gate: findDriftInLivePlan sees mint bytes in instruction data and the payer's own dSOL token account", () => {
  const compose = (middle) =>
    S.composeFlashArbInstructions({
      payer: PAYER,
      computeUnitLimit: 400_000n,
      computeUnitPriceMicroLamports: 0n,
      flashProvider: "klend",
      borrowLamports: BORROW,
      klend: { ...KLEND, userLiquidity: WSOL_ATA },
      middleInstructions: middle,
      tip: { account: TIP, lamports: 25_000n },
    });
  const own = B.driftStakedSolAccountsOf(PAYER);
  assert.deepEqual(own, [DSOL_ATA, ataOf(DRIFT_DSOL_MINT, S.SPL_TOKEN_2022_PROGRAM_ID)]);
  assert.equal(B.findDriftInLivePlan({ payer: PAYER, instructions: compose(HEALTHY_SWAP()), labels: ["JitoSOL", "orca_whirlpool"] }), null, "a healthy plan is clean");
  assert.match(B.findDriftInLivePlan({ payer: PAYER, instructions: compose([orcaSwap(WSOL_ATA, WSOL_ATA, BORROW, PROFITABLE_OUT, { extraData: DSOL_BYTES })]) }), /^instructions\[\d+\]\.data$/);
  assert.match(B.findDriftInLivePlan({ payer: PAYER, instructions: compose(DSOL_ACCOUNT_ONLY_SWAPS()) }), /payer's dSOL token account/);
  for (const account of own) {
    assert.match(B.findDriftInLivePlan({ payer: PAYER, instructions: compose([orcaSwap(WSOL_ATA, account, BORROW, PROFITABLE_OUT)]) }), /payer's dSOL token account/);
    assert.match(B.findDriftInLivePlan({ payer: PAYER, instructions: compose(HEALTHY_SWAP()), addressLookupTables: [{ key: pubkeyFor("alt"), addresses: [account] }] }), /addressLookupTables\[0\]\.addresses\[0\]/);
  }
  // Round 2: the dSOL mint listed in a table at an index no instruction references is not a dSOL trade (a transaction can
  // only load what it references); the Drift program id still fails the whole table. Both directions are covered in
  // `w68_dsol_exact_exposure_round2.test.mjs`.
  assert.equal(B.findDriftInLivePlan({ payer: PAYER, instructions: compose(HEALTHY_SWAP()), addressLookupTables: [{ key: pubkeyFor("alt"), addresses: [DRIFT_DSOL_MINT] }] }), null);
  assert.equal(B.findDriftInLivePlan({ payer: PAYER, instructions: compose(HEALTHY_SWAP()), addressLookupTables: [{ key: pubkeyFor("alt"), addresses: [DRIFT_PROGRAM_ID] }] }), "addressLookupTables[0].addresses[0]");
  assert.equal(B.findDriftInLivePlan({ payer: PAYER, instructions: compose(HEALTHY_SWAP()), labels: ["klend", "dSOL"] }), "labels[1]");
  // Someone else's dSOL account is a different address: not derivable here (listed as open in the PR).
  const other = S.getAssociatedTokenAddress({ owner: pubkeyFor("someone-else"), mint: DRIFT_DSOL_MINT });
  assert.equal(B.findDriftInLivePlan({ payer: PAYER, instructions: compose([orcaSwap(WSOL_ATA, other, BORROW, PROFITABLE_OUT)]) }), null);
});

/** The live bundle executor on the fake network, with a signer that counts every signature it is asked for. */
async function countingExecutor(t, net) {
  const signs = { count: 0 };
  const signer = Object.create(SIGNER, { sign: { value: (...args) => ((signs.count += 1), SIGNER.sign(...args)) } });
  const rpc = B.createLiveSolanaRpcClient({ rpcUrls: [FAKE_RPC_URL, FAKE_FALLBACK_RPC_URL], fetchImpl: net.fetch });
  const lock = B.acquireSolSignerLock({ pubkey: PAYER, dir: tmp(t, "w68-hl5-l-") });
  t.after(() => lock.release());
  const executor = B.createLiveBundleExecutor({
    armed: true,
    signer,
    signerLock: lock,
    rpc,
    blockEngine: B.createJitoBlockEngineClient({ urls: [FAKE_BLOCK_ENGINE_URL], fetchImpl: net.fetch, ourSigner: PAYER }),
    journal: B.createPreSendJournal({ dir: tmp(t, "w68-hl5-j-") }),
    haltPaths: [],
    gas: B.createSolGasTelemetry({ rpc, pubkey: PAYER }),
    blockhashSource: createBlockhashLeaderCache({ rpc, env: { SOL_JITO_LIVE_ARMED: "0" }, commitment: "confirmed" }),
    pickTipAccount: () => TIP,
  });
  return { executor, signs };
}

function submission(intentKey, middle, { simAddresses = [WSOL_ATA], addressLookupTables = [] } = {}) {
  // Composed inside the pipeline's build step (as the executor does), so a composer refusal is seen as a pipeline refusal.
  const compose = () =>
    S.composeFlashArbInstructions({
      payer: PAYER,
      computeUnitLimit: 600_000n,
      computeUnitPriceMicroLamports: 0n,
      flashProvider: "klend",
      borrowLamports: BORROW,
      klend: { ...KLEND, userLiquidity: WSOL_ATA },
      middleInstructions: middle,
      tip: { account: TIP, lamports: 25_000n },
    });
  return {
    intentKey,
    layout: "flash_arb",
    simAddresses,
    requiredLamports: 30_000n,
    guard: () => ({ ok: true }),
    buildInstructions: async () => ({ instructions: compose(), addressLookupTables, expectedTip: { account: TIP, lamports: 25_000n } }),
  };
}

test("live plan gate (armed, offline): the pipeline refuses dSOL before the key is used; a healthy plan signs once and sends once", async (t) => {
  {
    const net = makeNet();
    const { executor, signs } = await countingExecutor(t, net);
    const res = await executor.submit(submission("gate-control", HEALTHY_SWAP()));
    assert.equal(res.ok, true, `control: ${res.stage}: ${res.reason} ${res.detail ?? ""}`);
    assert.equal(signs.count, 1, "control: the counting signer sees the one signature");
    assertSentOne(net, "control");
  }
  const refused = {
    "dSOL mint only as raw bytes in instruction data": [orcaSwap(WSOL_ATA, WSOL_ATA, BORROW, PROFITABLE_OUT, { extraData: DSOL_BYTES })],
    "swap into the payer's dSOL account, mint never named": DSOL_ACCOUNT_ONLY_SWAPS(),
    "dSOL mint as an instruction account": DSOL_NAMED_SWAPS(),
  };
  for (const [label, middle] of Object.entries(refused)) {
    const net = makeNet();
    const { executor, signs } = await countingExecutor(t, net);
    const res = await executor.submit(submission(`gate-${label}`, middle));
    assert.deepEqual([res.ok, res.stage, res.reason], [false, "build", "BLOCKED_PROTOCOL_DRIFT"], label);
    assert.equal(signs.count, 0, `${label}: the signer was never asked to sign`);
    assertNothingSignedOrSent(net, label);
  }
});

test("live plan gate (armed, offline): an opportunity-file execution that swaps into the payer's dSOL account is refused end to end", async (t) => {
  const candidate = { ...JITOSOL_SAMPLE, opportunityId: "account-only-fixture", borrowSolLamports: BORROW, execution: execution(DSOL_ACCOUNT_ONLY_SWAPS()) };
  assert.equal(evaluateLstClmmArb(candidate, SCAN_CFG).executable, true, "the scanner cannot see a derived address: this is the pipeline gate's job");
  const { res, net } = await armedScan(t, { lstOpportunities: [candidate] });
  const row = res.liveCycle.results[0];
  assert.deepEqual([row.status, row.stage, row.reason, row.txSignature], ["REFUSED", "build", "BLOCKED_PROTOCOL_DRIFT", null]);
  assertNothingSignedOrSent(net, "account-only execution");
});

test("live pipeline (armed, offline): a read account that holds dSOL (any address) stops the bundle before simulation and send", async (t) => {
  // A dSOL token account at an address nothing can derive. Once the caller declares it for the pre-state read, its data
  // (mint in the first 32 bytes) gives it away. The transaction is already signed at that point; it is never simulated or sent.
  const hidden = pubkeyFor("hidden-dsol-token-account");
  const net = makeNet();
  net.setAccount(hidden, tokenAcct(DRIFT_DSOL_MINT, 5n));
  const { executor } = await countingExecutor(t, net);
  const middle = [orcaSwap(WSOL_ATA, hidden, BORROW, BORROW), orcaSwap(hidden, WSOL_ATA, BORROW, PROFITABLE_OUT)];
  const res = await executor.submit(submission("prestate-fixture", middle, { simAddresses: [WSOL_ATA, hidden] }));
  assert.deepEqual([res.ok, res.stage, res.reason], [false, "prestate", "BLOCKED_PROTOCOL_DRIFT"]);
  assert.equal(net.calls.sentBundles.length, 0);
  assert.equal(net.rpcMethods().includes("simulateTransaction"), false);
});

test("live pipeline (armed, offline): runCycle watches every writable account, so a hidden dSOL account or a dSOL pool stops the bundle", async (t) => {
  const hidden = pubkeyFor("hidden-dsol-token-account");
  const cases = {
    "a dSOL token account at an underivable address": {
      middle: [orcaSwap(WSOL_ATA, hidden, BORROW, BORROW), orcaSwap(hidden, WSOL_ATA, BORROW, PROFITABLE_OUT)],
      seed: (net) => net.setAccount(hidden, tokenAcct(DRIFT_DSOL_MINT, 5n)),
    },
    "a pool whose state names the dSOL mint": {
      middle: HEALTHY_SWAP(),
      seed: (net) => net.setAccount(pubkeyFor("whirlpool"), { lamports: 5_000_000n, owner: S.ORCA_WHIRLPOOL_PROGRAM_ID, data: Buffer.concat([Buffer.alloc(101, 3), DSOL_BYTES, Buffer.alloc(200, 4)]) }),
    },
    "a Drift-owned account": {
      middle: HEALTHY_SWAP(),
      seed: (net) => net.setAccount(pubkeyFor("vault-a"), { lamports: 5_000_000n, owner: DRIFT_PROGRAM_ID, data: Buffer.alloc(64, 9) }),
    },
  };
  for (const [label, { middle, seed }] of Object.entries(cases)) {
    const net = makeNet();
    seed(net);
    const { rt } = await liveRuntime(t, net);
    const res = await rt.runCycle({
      candidates: [
        {
          kind: "SOL_LST_CLMM_ARB",
          opportunityId: "watched-accounts-fixture",
          executable: true,
          lstSymbol: "JitoSOL",
          lstMint: JITOSOL_MINT,
          dexVenue: "orca_whirlpool",
          direction: "CLMM_BUY_LST_SANCTUM_UNSTAKE",
          borrowSolLamports: BORROW,
          grossProfitBeforeTipLamports: 20_000_000n,
          netProfitLamports: 10_000_000n,
          execution: execution(middle),
        },
      ],
      jitoConfig: { minProfitLamports: 50_000n, microLamportsPerCu: 0n },
    });
    assert.deepEqual([res.results[0].status, res.results[0].stage, res.results[0].reason], ["REFUSED", "prestate", "BLOCKED_PROTOCOL_DRIFT"], label);
    assert.equal(net.calls.sentBundles.length, 0, label);
    assert.equal(net.rpcMethods().includes("simulateTransaction"), false, `${label}: never simulated`);
    assert.equal(net.calls.blockEngine.filter((c) => c.method === "sendBundle").length, 0, label);
  }
});

// Still open, and only closable in `sol_live_tx_signer.mjs` (locked by PR #729): a caller that hands instructions straight
// to the signer, without the scanners or the live pipeline. The signer does not yet look for the dSOL mint as raw bytes in
// instruction data, nor for the payer's dSOL token account. This test holds in both states: today (the signer signs, the
// pipeline gate is the control that refuses) and once the signer refuses on its own. The fleet soak allows no `todo` test.
test("known gap (signer, locked by #729): for the two shapes the signer cannot see yet, the live plan gate is the control that refuses", () => {
  const shapes = {
    "dSOL mint as raw bytes in instruction data": [orcaSwap(WSOL_ATA, WSOL_ATA, BORROW, PROFITABLE_OUT, { extraData: DSOL_BYTES })],
    "the payer's dSOL token account, mint never named": DSOL_ACCOUNT_ONLY_SWAPS(),
  };
  for (const [label, middle] of Object.entries(shapes)) {
    let signerRefused = false;
    try {
      trySign({ middle });
    } catch (err) {
      assert.equal(err.code, "BLOCKED_PROTOCOL_DRIFT", `${label}: if the signer refuses, it is the Hard Line 5 refusal`);
      signerRefused = true;
    }
    const instructions = S.composeFlashArbInstructions({
      payer: PAYER,
      computeUnitLimit: 400_000n,
      computeUnitPriceMicroLamports: 1_000n,
      flashProvider: "klend",
      borrowLamports: BORROW,
      klend: { ...KLEND, userLiquidity: WSOL_ATA },
      middleInstructions: middle,
      tip: { account: TIP, lamports: 25_000n },
    });
    assert.notEqual(B.findDriftInLivePlan({ payer: PAYER, instructions }), null, `${label}: refused before signing in the live pipeline (signer refused on its own: ${signerRefused})`);
  }
});

// =============================================================================
// P0 — nothing healthy was refused
// =============================================================================

test("healthy LSTs still execute: JitoSOL, mSOL and INF stay executable and only dSOL is blocked in the built-in samples", () => {
  const scan = scanLstClmmOpportunities(SAMPLE_LST_CLMM_OPPORTUNITIES, SCAN_CFG);
  const byId = Object.fromEntries(scan.results.map((r) => [r.lstSymbol, [r.executable, r.reason]]));
  assert.deepEqual(byId, {
    JitoSOL: [true, "OK"],
    mSOL: [true, "OK"],
    INF: [true, "OK"],
    bSOL: [false, "NEGATIVE_GROSS_ARB_SPREAD"],
    dSOL: [false, "BLOCKED_PROTOCOL_DRIFT"],
  });
  assert.equal(scan.executableCount, 3);
  for (const symbol of ["JitoSOL", "mSOL", "INF"]) {
    const sample = SAMPLE_LST_CLMM_OPPORTUNITIES.find((o) => o.lstSymbol === symbol);
    const verdict = evaluateLstClmmArb({ ...sample, execution: execution(HEALTHY_SWAP()) }, SCAN_CFG);
    assert.equal(verdict.executable, true, `${symbol} with a healthy execution block`);
    assert.ok(verdict.netProfitLamports > 0n, symbol);
  }
  assert.equal(SAMPLE_LENDING_OBLIGATIONS.filter((o) => evaluateLendingLiquidation(o, SCAN_CFG).executable).length, 3, "the three executable lending samples are untouched");
});

// =============================================================================
// P1 — own-key lookups
// =============================================================================

const PROTOTYPE_NAMES = ["constructor", "__proto__", "toString", "valueOf", "hasOwnProperty", "isPrototypeOf"];

test("own keys: the snapshot writer config refuses Object.prototype names as a pool venue and still accepts a real venue", () => {
  const config = (dexVenue) => ({
    kaminoWsolReserve: { address: pubkeyFor("klend-res") },
    lsts: [{ lstSymbol: "JitoSOL", stakePool: { address: pubkeyFor("jito-sp") }, pools: [{ dexVenue, address: pubkeyFor(`pool-${dexVenue}`) }] }],
  });
  const ok = writerMod.normalizeWriterConfig(config("orca_whirlpool"));
  assert.equal(ok.lsts[0].pools[0].kind, "clmm");
  assert.equal(typeof ok.lsts[0].pools[0].programId, "string");
  for (const name of PROTOTYPE_NAMES) {
    assert.throws(() => writerMod.normalizeWriterConfig(config(name)), (err) => err.code === "UNSUPPORTED_VENUE", name);
  }
});

test("own keys: the Jupiter parity quoter never serializes a prototype member into the dexes parameter", async () => {
  const urls = [];
  const quoter = canaryMod.createJupiterExternalQuoter({
    env: { SOL_JITO_LIVE_ARMED: "0" },
    requestIntervalMs: 0,
    fetchImpl: async (url) => (urls.push(String(url)), { ok: true, text: async () => "{}" }),
  });
  const dexesFor = async (venue) => {
    await quoter({ inputMint: canaryMod.WSOL_MINT, outputMint: canaryMod.USDC_MINT, amountIn: 1_000n, venue });
    return new URL(urls.at(-1)).searchParams.get("dexes");
  };
  const [realVenue, realLabel] = Object.entries(canaryMod.JUPITER_DEX_LABELS)[0];
  assert.equal(await dexesFor(realVenue), realLabel, "a listed venue still pins its dex");
  for (const name of [...PROTOTYPE_NAMES, "", "not_a_venue", undefined]) {
    assert.equal(await dexesFor(name), null, `venue=${name}`);
  }
  assert.ok(urls.every((u) => !u.includes("native")), "no `function ... { [native code] }` ever reached a URL");
});

test("own keys: the opportunity producer refuses an unknown direction instead of pricing it under the premium view", () => {
  const args = (direction) => ({
    lst: { lstSymbol: "JitoSOL", sanctum: { venue: "sanctum_infinity", navSolPerLst: 1_100_000_000n, unstakeFeeBp: 5n, mintFeeBp: 5n, reserveSolLamports: null, slot: 10n } },
    pool: { dexVenue: "orca_whirlpool", kind: "clmm", poolTag: "p0", slot: 10n, computeUnits: 300_000n, buy: null, sell: null },
    direction,
    reserve: { lendingMarket: X.KAMINO_MAIN_MARKET, availableLiquidityLamports: 100_000_000_000n, flashLoanFeeSf: 0n, referralFeeBps: 0n, slot: 10n },
    snapshotSlot: 10n,
    headSlot: 10n,
    config: producerMod.loadProducerConfig({}),
  });
  for (const name of [...PROTOTYPE_NAMES, "", "SIDEWAYS", undefined]) {
    const res = producerMod.evaluateLstFlashPair(args(name));
    assert.equal(res.ok, false, `direction=${name}`);
    assert.equal(res.reason, "UNSUPPORTED_DIRECTION", `direction=${name}`);
    assert.doesNotMatch(res.opportunityId, /native code|undefined|function/, `direction=${name}`);
  }
  const known = producerMod.evaluateLstFlashPair(args(lstMod.ARB_DIRECTIONS.DISCOUNT_UNSTAKE));
  assert.equal(known.reason, "POOL_VIEW_MISSING", "a real direction gets past the direction check (this fixture has no pool view)");
  assert.match(known.opportunityId, /-discount-10$/);
});

// =============================================================================
// P2 — blockhash cache: validate first, commit atomically
// =============================================================================

const DISARMED = Object.freeze({ SOL_JITO_LIVE_ARMED: "0" });
const HASH = (n) => `Hash${n}`.padEnd(44, "1");
const cacheOver = (rpc, extra = {}) => createBlockhashLeaderCache({ rpc, env: DISARMED, nowFn: () => 10_000, ...extra });

test("blockhash cache: a malformed refresh changes nothing (pair, height and the inline-height memo all keep their values)", async () => {
  const replies = [
    { blockhash: HASH(1), lastValidBlockHeight: 1_150n, contextSlot: 5_000n },
    { blockhash: "", lastValidBlockHeight: 1_350n, contextSlot: 5_200n }, // malformed: empty blockhash
    { blockhash: "", blockHeight: 1_200n }, // malformed, with a bogus inline height
    { blockhash: HASH(2), lastValidBlockHeight: "not-a-number", contextSlot: 5_210n },
    { blockhash: HASH(2), lastValidBlockHeight: 1_360n, contextSlot: -1n },
    { blockhash: HASH(2), lastValidBlockHeight: 1_360n, contextSlot: 5_210n, blockHeight: "bogus" },
    null,
    { blockhash: HASH(3), lastValidBlockHeight: 1_370n, contextSlot: 5_220n },
  ];
  let step = 0;
  let heightCalls = 0;
  const rpc = {
    async getLatestBlockhash() {
      return replies[step++];
    },
    async getBlockHeight() {
      heightCalls += 1;
      return step <= 1 ? 1_000n : 1_200n; // after the first refresh the chain is past the first pair's last valid height
    },
  };
  const cache = cacheOver(rpc);
  assert.deepEqual(await cache.refreshBlockhash(), { ok: true });
  const good = cache.getBlockhash();
  assert.deepEqual([good.ok, good.blockhash, good.currentBlockHeight, good.lastValidBlockHeight], [true, HASH(1), 1_000n, 1_150n]);
  for (let i = 1; i <= 6; i += 1) {
    const res = await cache.refreshBlockhash();
    assert.equal(res.ok, false, `malformed reply #${i} fails the refresh`);
    const kept = cache.getBlockhash();
    assert.deepEqual([kept.ok, kept.blockhash, kept.currentBlockHeight, kept.lastValidBlockHeight], [true, HASH(1), 1_000n, 1_150n], `reply #${i}: the previous verified pair is still served`);
  }
  assert.equal(heightCalls, 7, "the bogus inline height never switched the separate height read off");
  assert.deepEqual(await cache.refreshBlockhash(), { ok: true });
  const next = cache.getBlockhash();
  assert.deepEqual([next.ok, next.blockhash, next.lastValidBlockHeight], [true, HASH(3), 1_370n]);
  assert.equal(cache.snapshot().stats.blockhashRefreshes, 2);
  assert.equal(cache.snapshot().stats.errors, 6);
});

test("blockhash cache: a lagging answer is dropped whole (the height that came with it is not kept either)", async () => {
  let step = 0;
  const rpc = {
    async getLatestBlockhash() {
      step += 1;
      return step === 1 ? { blockhash: HASH(1), lastValidBlockHeight: 1_150n, contextSlot: 5_100n } : { blockhash: HASH(9), lastValidBlockHeight: 1_100n, contextSlot: 5_050n };
    },
    async getBlockHeight() {
      return step === 1 ? 1_000n : 1_005n;
    },
  };
  const cache = cacheOver(rpc);
  await cache.refreshBlockhash();
  assert.deepEqual(await cache.refreshBlockhash(), { ok: true, ignored: true });
  const kept = cache.getBlockhash();
  assert.deepEqual([kept.blockhash, kept.currentBlockHeight, kept.contextSlot], [HASH(1), 1_000n, 5_100n]);
  assert.equal(cache.snapshot().stats.blockhashRegressionsIgnored, 1);
  assert.equal(cache.snapshot().stats.blockhashRefreshes, 1);
});

test("blockhash cache: a synchronous throw from one read leaves no orphaned promise behind", async () => {
  const unhandled = [];
  const onUnhandled = (err) => unhandled.push(String(err?.message ?? err));
  process.on("unhandledRejection", onUnhandled);
  try {
    for (const [label, rpc] of Object.entries({
      "getLatestBlockhash throws synchronously": {
        getLatestBlockhash() {
          throw new Error("sync blockhash throw");
        },
        getBlockHeight: () => new Promise((_, reject) => setTimeout(() => reject(new Error("late height rejection")), 5)),
      },
      "getBlockHeight throws synchronously": {
        getLatestBlockhash: () => new Promise((_, reject) => setTimeout(() => reject(new Error("late blockhash rejection")), 5)),
        getBlockHeight() {
          throw new Error("sync height throw");
        },
      },
      "both reject, one late": {
        getLatestBlockhash: async () => {
          throw new Error("blockhash rejection");
        },
        getBlockHeight: () => new Promise((_, reject) => setTimeout(() => reject(new Error("late height rejection")), 5)),
      },
    })) {
      const cache = cacheOver(rpc);
      const res = await cache.refreshBlockhash();
      assert.equal(res.ok, false, label);
      assert.equal(cache.getBlockhash().reason, "BLOCKHASH_UNAVAILABLE", label);
    }
    await new Promise((resolve) => setTimeout(resolve, 40));
  } finally {
    process.off("unhandledRejection", onUnhandled);
  }
  assert.deepEqual(unhandled, []);
});

test("blockhash cache: a height read from an older slot than the blockhash cannot overstate the blocks left", async () => {
  assert.equal(BLOCKHASH_VALIDITY_BLOCKS, 150n);
  const pairAt = (height) => ({
    async getLatestBlockhash() {
      return { blockhash: HASH(5), lastValidBlockHeight: 1_150n, contextSlot: 5_005n }; // issued at block height 1_000
    },
    async getBlockHeight() {
      return height;
    },
  });
  const remaining = async (height) => {
    const cache = cacheOver(pairAt(height));
    await cache.refreshBlockhash();
    const got = cache.getBlockhash();
    return got.ok ? got.lastValidBlockHeight - got.currentBlockHeight : got.reason;
  };
  assert.equal(await remaining(997n), 150n, "a replica 3 blocks behind used to report 153 blocks left");
  assert.equal(await remaining(1_000n), 150n, "consistent reads are unchanged");
  assert.equal(await remaining(1_004n), 146n, "a replica ahead only shortens the margin");
  assert.equal(await remaining(1_150n), 0n, "still valid at the last valid height");
  assert.equal(await remaining(1_151n), "BLOCKHASH_EXPIRED");
  // No height source at all is still refused, never derived.
  const bare = cacheOver({ getLatestBlockhash: async () => ({ blockhash: HASH(6), lastValidBlockHeight: 1_150n, contextSlot: 5_005n }) });
  assert.deepEqual(await bare.refreshBlockhash(), { ok: true });
  assert.equal(bare.getBlockhash().reason, "BLOCK_HEIGHT_UNAVAILABLE");
});
