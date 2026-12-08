// W68 PR #729 fix round (Lane B): regression tests for the cross-vendor review of the live 3-hop KLend flash-arb path.
// Hermetic: in-memory fake Solana mainnet + fake Jupiter v6 + fake Jito Block Engine + throwaway seeds (zero network).
// Every token-account fixture is chain-accurate: a native WSOL account holds its rent reserve PLUS its token amount.
//   P1-1  payer SOL-drop guard: the rent allowance is only the rent the payer really adds (never a WSOL balance), and
//         dust sent to a not-yet-created token account no longer refuses every opportunity.
//   P1-2  token-account rent is part of the on-chain minimum-out and of the gas check: a landed bundle never realises
//         less than the configured minimum profit and never leaves the payer below the gas floor.
//   P1-3  the token-account read, the pre-state read and the simulation are pinned to the plan's slot.
//   P2-1  only producer-allowlisted, classic SPL mints reach signing.
//   P2-2  `maxTxBytes` above 1,232 refuses; Jupiter legs may not reuse a pool.
//   P2-3  candidate ranking is a total order; a candidate without a bigint net profit never outranks a priced one.

import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import * as P from "../../live_opportunity_producer.mjs";
import * as S from "../../sol_live_tx_signer.mjs";
import * as X from "../../sol_live_executor.mjs";
import { loadRunnerConfig } from "../../sol_jito_runner.mjs";
import {
  FAKE_FALLBACK_RPC_URL,
  FAKE_JUPITER_BASE,
  FAKE_RPC_URL,
  createFakeSolanaNetwork,
  lookupTableData,
  pubkeyFor,
  seedFor,
  tokenAccountData,
} from "../helpers/fake_solana_network.mjs";

const SOL = 1_000_000_000n;
const RENT = 2_039_280n; // rent-exempt minimum of a 165-byte token account, stated independently of the code under test
const Q64 = 1n << 64n;
const HEAD = 310_000_102n;
const MIN_SQRT = 4_295_048_016n;
const NAV_JITO = 1_162_000_000n;
const NAV_MSOL = 1_250_000_000n;
const ALT_PROGRAM = "AddressLookupTab1e1111111111111111111111111";
const ONE_BP_SF = S.KLEND_FRACTION_ONE / 10_000n;
const MIN_PROFIT = 50_000n;
const GAS_FLOOR = 500_000_000n;
const BASE_FEE = 5_000n;

const JITOSOL_MINT = P.TRIANGULAR_TOKEN_MINTS.JitoSOL;
const MSOL_MINT = P.TRIANGULAR_TOKEN_MINTS.mSOL;

const SEED = seedFor("w68-3hop-review-operator");
const SIGNER = S.solanaSignerFromSeed(SEED);
const PAYER = SIGNER.publicKey;
const WSOL_ATA = S.getAssociatedTokenAddress({ owner: PAYER, mint: S.WSOL_MINT });
const JITO_ATA = S.getAssociatedTokenAddress({ owner: PAYER, mint: JITOSOL_MINT });
const MSOL_ATA = S.getAssociatedTokenAddress({ owner: PAYER, mint: MSOL_MINT });
const ATAS = [
  [WSOL_ATA, S.WSOL_MINT],
  [JITO_ATA, JITOSOL_MINT],
  [MSOL_ATA, MSOL_MINT],
];
const TIP = S.JITO_TIP_ACCOUNTS[0];

const ADDR = Object.freeze({
  orcaJito: pubkeyFor("w68-fix-orca-jito"),
  rayMsol: pubkeyFor("w68-fix-ray-msol"),
  crossJitoMsol: pubkeyFor("w68-fix-cross-jito-msol"),
  klendLma: pubkeyFor("w68-fix-klend-lma"),
  klendReserve: pubkeyFor("w68-fix-klend-reserve"),
  klendSupply: pubkeyFor("w68-fix-klend-supply"),
  klendFee: pubkeyFor("w68-fix-klend-fee"),
  eventAuth: pubkeyFor("w68-fix-event-auth"),
  altKey: pubkeyFor("w68-fix-alt"),
  v1a: pubkeyFor("w68-fix-v1a"),
  v1b: pubkeyFor("w68-fix-v1b"),
});

const ALT_ADDRESSES = Object.freeze([
  S.SPL_TOKEN_PROGRAM_ID,
  S.SYSVAR_INSTRUCTIONS_ID,
  S.WSOL_MINT,
  JITOSOL_MINT,
  MSOL_MINT,
  WSOL_ATA,
  JITO_ATA,
  MSOL_ATA,
  X.KAMINO_MAIN_MARKET,
  ADDR.klendLma,
  ADDR.klendReserve,
  ADDR.klendSupply,
  ADDR.klendFee,
  ADDR.eventAuth,
  ADDR.orcaJito,
  ADDR.crossJitoMsol,
  ADDR.rayMsol,
  ADDR.v1a,
  ADDR.v1b,
]);

function tmp(t, prefix = "w68-fix-") {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

function isqrt(n) {
  if (n < 2n) return n;
  let x = n;
  let y = (x + 1n) / 2n;
  while (y < x) {
    x = y;
    y = (x + n / x) / 2n;
  }
  return x;
}

const clmmView = (priceBPerA1e9, liquidity, feePpm = 400n) => ({
  sqrtPriceX64: isqrt((Q64 * Q64 * priceBPerA1e9) / SOL).toString(),
  liquidity: liquidity.toString(),
  ticks: [],
  aToB: true,
  feePpm: feePpm.toString(),
  sqrtPriceLimitX64: (MIN_SQRT + 1n).toString(),
});
const L = 1_000_000_000_000_000n;

function makeSnapshot(dislocationBp = 150n, slot = HEAD - 1n) {
  const fairMsolPerJito = (NAV_JITO * SOL) / NAV_MSOL;
  const sanctum = (nav) => ({
    venue: "sanctum_infinity",
    navSolPerLst: nav.toString(),
    unstakeFeeBp: "4",
    mintFeeBp: "4",
    reserveSolLamports: (50_000n * SOL).toString(),
    slot: (slot - 1n).toString(),
  });
  const pool = (dexVenue, address, nav) => ({
    dexVenue,
    kind: "clmm",
    address,
    slot: slot.toString(),
    buy: clmmView((SOL * SOL) / nav, 40n * L),
    sell: clmmView(nav, 40n * L),
  });
  return {
    schema: P.POOL_SNAPSHOT_SCHEMA,
    asOfMs: 50_000,
    slot: slot.toString(),
    kaminoWsolReserve: {
      address: ADDR.klendReserve,
      lendingMarket: X.KAMINO_MAIN_MARKET,
      availableLiquidityLamports: (100_000n * SOL).toString(),
      flashLoanFeeSf: ONE_BP_SF.toString(),
      referralFeeBps: "0",
      slot: slot.toString(),
    },
    lsts: [
      { lstSymbol: "JitoSOL", sanctum: sanctum(NAV_JITO), pools: [pool("orca_whirlpool", ADDR.orcaJito, NAV_JITO)] },
      { lstSymbol: "mSOL", sanctum: sanctum(NAV_MSOL), pools: [pool("raydium_clmm", ADDR.rayMsol, NAV_MSOL)] },
    ],
    crossPools: [
      {
        address: ADDR.crossJitoMsol,
        dexVenue: "orca_whirlpool",
        kind: "clmm",
        tokenA: "JitoSOL",
        tokenB: "mSOL",
        slot: slot.toString(),
        aToB: clmmView((fairMsolPerJito * (10_000n + dislocationBp)) / 10_000n, L),
      },
    ],
  };
}

/** One real 3-hop opportunity (WSOL -> JitoSOL -> mSOL -> WSOL) from the producer, built on slot HEAD - 1. */
function produce3Hop(dislocationBp = 150n) {
  const cfg = P.loadProducerConfig({
    SOL_JITO_PRODUCER_MAX_BORROW_LAMPORTS: (50n * SOL).toString(), // #766 round 3: the 50 SOL live-producer cap binds 3-hop too
    SOL_JITO_PRODUCER_BORROW_STEP_LAMPORTS: SOL.toString(),
  });
  const res = P.produceFromSnapshot({
    doc: makeSnapshot(dislocationBp),
    headSlot: HEAD,
    config: cfg,
    jitoConfig: { minProfitLamports: MIN_PROFIT, microLamportsPerCu: 25_000n, lstSlippageBufferBp: 8n },
  });
  assert.equal(res.ok, true, res.reason);
  return res.triangularOpportunities[0];
}

const planSlotOf = (cand) =>
  [cand.producer?.snapshotSlot, ...cand.route.map((l) => l.slot)].filter((s) => s !== undefined && s !== null).map(BigInt).reduce((a, b) => (a > b ? a : b));

/** Chain-accurate SPL token account: a native WSOL account's lamports are rent + amount; any other mint holds rent only. */
const tokenAcct = (mint, amount, owner = PAYER) => ({
  lamports: mint === S.WSOL_MINT ? RENT + BigInt(amount) : RENT,
  owner: S.SPL_TOKEN_PROGRAM_ID,
  data: tokenAccountData({ mint, owner, amount }),
});
const isTokenAcct = (acct) => Boolean(acct && acct.owner === S.SPL_TOKEN_PROGRAM_ID && acct.data.length === 165);
const amountOf = (acct) => (isTokenAcct(acct) ? acct.data.readBigUInt64LE(64) : 0n);
/** An address a third party sent lamports to before any program initialized it. */
const dusted = (lamports) => ({ lamports: BigInt(lamports), owner: S.SYSTEM_PROGRAM_ID, data: Buffer.alloc(0) });
/** Initialized classic SPL mint (82 bytes, is_initialized at offset 45). */
const mintAcct = (owner = S.SPL_TOKEN_PROGRAM_ID) => {
  const data = Buffer.alloc(82);
  data[44] = 9;
  data[45] = 1;
  return { lamports: 1_461_600n, owner, data };
};

const ALL_EXIST = () => ({ wsol: tokenAcct(S.WSOL_MINT, 0n), jito: tokenAcct(JITOSOL_MINT, 0n), msol: tokenAcct(MSOL_MINT, 0n) });
const NONE_EXIST = () => ({ wsol: null, jito: null, msol: null });
/** Rent the idempotent creates debit for an `atas` fixture, computed here (not by the code under test). */
const rentOwed = (atas) =>
  [atas.wsol, atas.jito, atas.msol].reduce((acc, a) => acc + (isTokenAcct(a) ? 0n : RENT > (a?.lamports ?? 0n) ? RENT - (a?.lamports ?? 0n) : 0n), 0n);

function armedEnv(extra = {}) {
  return {
    SOL_JITO_LIVE_ARMED: "1",
    SOL_JITO_LIVE_TRIANGULAR: "1",
    APEX_SOL_PRIVATE_KEY: JSON.stringify([...SEED, ...SIGNER.publicKeyBytes]),
    SOL_RPC_PRIMARY_URL: FAKE_RPC_URL,
    SOL_RPC_FALLBACK_URL: FAKE_FALLBACK_RPC_URL,
    SOL_JITO_BLOCK_ENGINE_REGIONS: "frankfurt",
    SOL_JITO_JUPITER_API_URL: FAKE_JUPITER_BASE,
    SOL_JITO_KLEND_LENDING_MARKET: X.KAMINO_MAIN_MARKET,
    SOL_JITO_KLEND_LENDING_MARKET_AUTHORITY: ADDR.klendLma,
    SOL_JITO_KLEND_WSOL_RESERVE: ADDR.klendReserve,
    SOL_JITO_KLEND_WSOL_LIQUIDITY_SUPPLY: ADDR.klendSupply,
    SOL_JITO_KLEND_WSOL_FEE_RECEIVER: ADDR.klendFee,
    SOL_JITO_KLEND_FLASH_FEE_BPS: "1",
    SOL_JITO_LIVE_SLIPPAGE_BPS: "8",
    SOL_JITO_MIN_SOL_BALANCE_LAMPORTS: GAS_FLOOR.toString(),
    ...extra,
  };
}

/**
 * Fake Jupiter v6 with byte-exact `global:route` data. `fixed = { borrow, flashFee, premium }` prices a thin edge: legs 1
 * and 2 return their input and leg 3 returns borrow + flash fee + premium. `reuse`: "all" routes every leg through one
 * pool, "leg3" routes leg 3 through leg 1's pool.
 */
function makeJupiter({ dislocationBp = 150n, quotes = [], reuse = null, extraAccountsPerLeg = 0, includeAlt = true, fixed = null } = {}) {
  const ro = (pubkey) => ({ pubkey, isSigner: false, isWritable: false });
  const rw = (pubkey) => ({ pubkey, isSigner: false, isWritable: true });
  let call = 0;
  return {
    quote(q) {
      const amount = BigInt(q.amount);
      const slip = BigInt(q.slippageBps);
      const first = q.inputMint === S.WSOL_MINT;
      const last = q.outputMint === S.WSOL_MINT;
      let out;
      if (fixed) out = last ? fixed.borrow + fixed.flashFee + fixed.premium : amount;
      else if (first && q.outputMint === JITOSOL_MINT) out = (amount * SOL * 9_996n) / (NAV_JITO * 10_000n);
      else if (q.inputMint === JITOSOL_MINT && q.outputMint === MSOL_MINT) out = (amount * NAV_JITO * (10_000n + dislocationBp)) / (NAV_MSOL * 10_000n);
      else if (q.inputMint === JITOSOL_MINT && last) out = (amount * NAV_JITO * 10_060n) / (SOL * 10_000n); // 2-hop return leg
      else out = (amount * NAV_MSOL * 9_996n) / (SOL * 10_000n);
      let ammKey = first ? ADDR.orcaJito : last ? ADDR.rayMsol : ADDR.crossJitoMsol;
      if (reuse === "all" || (reuse === "leg3" && last)) ammKey = ADDR.orcaJito;
      const r = {
        inputMint: q.inputMint,
        outputMint: q.outputMint,
        inAmount: String(amount),
        outAmount: String(out),
        swapMode: "ExactIn",
        platformFee: null,
        contextSlot: 310_000_100, // Jupiter's priced-at slot (W68 #766: required on 2-hop legs)
        otherAmountThreshold: String((out * (10_000n - slip)) / 10_000n),
        slippageBps: Number(slip),
        routePlan: [{ swapInfo: { ammKey, label: "Whirlpool", inputMint: q.inputMint, outputMint: q.outputMint }, percent: 100 }],
      };
      quotes.push(r);
      return r;
    },
    swapInstructions(body) {
      const q = body.quoteResponse;
      const idx = call++;
      const tail = Buffer.alloc(19);
      tail.writeBigUInt64LE(BigInt(q.inAmount), 0);
      tail.writeBigUInt64LE(BigInt(q.outAmount), 8);
      tail.writeUInt16LE(q.slippageBps, 16);
      const ata = (mint) => S.getAssociatedTokenAddress({ owner: PAYER, mint });
      const junk = Array.from({ length: extraAccountsPerLeg }, (_, j) => ro(pubkeyFor(`w68-fix-junk-${idx}-${j}`)));
      const accounts = [
        ro(S.SPL_TOKEN_PROGRAM_ID),
        { pubkey: PAYER, isSigner: true, isWritable: false },
        rw(ata(q.inputMint)),
        rw(ata(q.outputMint)),
        ro(S.JUPITER_V6_PROGRAM_ID),
        ro(q.outputMint),
        ro(S.JUPITER_V6_PROGRAM_ID),
        ro(ADDR.eventAuth),
        ro(S.JUPITER_V6_PROGRAM_ID),
        rw(q.routePlan[0].swapInfo.ammKey),
        rw(ADDR.v1a),
        rw(ADDR.v1b),
        ...junk,
      ];
      const data = Buffer.concat([S.anchorDiscriminator("route"), Buffer.from([1, 0, 0, 0, 17, 1, 100, 0, 1]), tail]).toString("base64");
      return {
        setupInstructions: [],
        swapInstruction: { programId: S.JUPITER_V6_PROGRAM_ID, accounts, data },
        addressLookupTableAddresses: includeAlt ? [ADDR.altKey] : [],
      };
    },
  };
}

/** Reads the fee, tip and borrow an honest validator would charge from the signed wire transaction. */
function txEconomics(tx) {
  const ixs = tx.message.compiledInstructions;
  const keys = tx.message.staticAccountKeys;
  const cuLimit = BigInt(ixs[0].data.readUInt32LE(1));
  const cuPrice = ixs[1].data.readBigUInt64LE(1);
  const borrow = ixs.find((c) => keys[c.programIdIndex] === S.KLEND_PROGRAM_ID).data.readBigUInt64LE(8);
  const swaps = ixs.filter((c) => keys[c.programIdIndex] === S.JUPITER_V6_PROGRAM_ID);
  const last = swaps.at(-1).data;
  const quotedOut = last.readBigUInt64LE(last.length - 11);
  const slipBps = BigInt(last.readUInt16LE(last.length - 3));
  return {
    txFee: BASE_FEE + (cuLimit * cuPrice + 999_999n) / 1_000_000n,
    tip: ixs.at(-1).data.readBigUInt64LE(4),
    borrow,
    flashFee: (borrow + 9_999n) / 10_000n,
    swapCount: swaps.length,
    onchainMinOut: (quotedOut * (10_000n - slipBps)) / 10_000n, // what the final leg's instruction enforces on chain
  };
}

/**
 * Fake mainnet with an honest simulation: the idempotent creates debit the payer the rent shortfall of every watched
 * token account that is not initialized yet, and the WSOL account ends with rent + WSOL amount in lamports.
 * `stealLamports` models a hostile instruction taking native SOL from the payer.
 */
function makeNet({
  slot = HEAD,
  jupiter,
  quotes,
  payerLamports = 20n * SOL,
  atas = ALL_EXIST(),
  stealLamports = 0n,
  mintOwners = {},
  missingMints = [],
} = {}) {
  const net = createFakeSolanaNetwork({
    slot,
    jupiter,
    simulate: (ctx) => {
      const e = txEconomics(ctx.tx);
      const wsolGain = BigInt(quotes.at(-1).outAmount) - e.borrow - e.flashFee; // zero slippage in simulation
      const post = new Map(ctx.pre);
      let rentPaid = 0n;
      for (const [ata, mint] of ATAS) {
        if (!ctx.pre.has(ata)) continue;
        const before = ctx.pre.get(ata);
        if (!isTokenAcct(before)) rentPaid += RENT - (before?.lamports ?? 0n);
        post.set(ata, tokenAcct(mint, amountOf(before) + (mint === S.WSOL_MINT ? wsolGain : 0n)));
      }
      const payer = ctx.pre.get(PAYER);
      post.set(PAYER, { ...payer, lamports: payer.lamports - e.tip - e.txFee - rentPaid - stealLamports });
      return { post, unitsConsumed: e.swapCount === 3 ? 680_000 : 320_000 };
    },
  });
  net.setAccount(PAYER, { lamports: payerLamports });
  if (atas.wsol) net.setAccount(WSOL_ATA, atas.wsol);
  if (atas.jito) net.setAccount(JITO_ATA, atas.jito);
  if (atas.msol) net.setAccount(MSOL_ATA, atas.msol);
  for (const mint of [JITOSOL_MINT, MSOL_MINT]) {
    if (!missingMints.includes(mint)) net.setAccount(mint, mintAcct(mintOwners[mint] ?? S.SPL_TOKEN_PROGRAM_ID));
  }
  net.setAccount(ADDR.altKey, { lamports: 1n, owner: ALT_PROGRAM, data: lookupTableData(ALT_ADDRESSES) });
  return net;
}

const JITO_CFG = Object.freeze({ currentSlot: HEAD, maxSlotLag: 10n, minProfitLamports: MIN_PROFIT, microLamportsPerCu: 0n });

async function liveRuntime(t, net, { fetchImpl = net.fetch, env = {} } = {}) {
  const rt = await X.createSolLiveRuntime({
    env: armedEnv(env),
    cfg: loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: tmp(t, "w68-fix-state-") }),
    fetchImpl,
    signerLockDir: tmp(t, "w68-fix-lock-"),
    haltPaths: [],
    klendFlashFeeReader: async () => ({ flashLoanFeeSf: ONE_BP_SF }),
  });
  t.after(() => rt.release());
  return rt;
}

/** Runs one whale 3-hop candidate through a fresh armed runtime over `makeNet(netOpts)`. */
async function runWhale(t, netOpts = {}, { candidate = null, fetchWrap = null, jupiterOpts = {} } = {}) {
  const quotes = [];
  const net = makeNet({ jupiter: makeJupiter({ quotes, ...jupiterOpts }), quotes, ...netOpts });
  const rt = await liveRuntime(t, net, fetchWrap ? { fetchImpl: fetchWrap(net) } : {});
  const cand = candidate ?? produce3Hop(150n);
  const cycle = await rt.runCycle({ candidates: [cand], jitoConfig: JITO_CFG });
  return { net, rt, cand, cycle, row: cycle.results[0], quotes };
}

/** A thin-edge 3-hop candidate: `premium` lamports of WSOL above borrow + flash fee at zero slippage. */
function thinCandidate(borrow, premium) {
  return {
    ...produce3Hop(150n),
    borrowSolLamports: borrow,
    borrowLamports: borrow,
    grossProfitBeforeTipLamports: premium - BASE_FEE,
    netProfitLamports: (premium - BASE_FEE) / 2n,
  };
}

function klendConfig() {
  return {
    ok: true,
    accounts: {
      lendingMarket: X.KAMINO_MAIN_MARKET,
      lendingMarketAuthority: ADDR.klendLma,
      reserve: ADDR.klendReserve,
      reserveLiquidityMint: S.WSOL_MINT,
      reserveLiquiditySupply: ADDR.klendSupply,
      reserveLiquidityFeeReceiver: ADDR.klendFee,
    },
  };
}

/** The payer token-account plan a direct builder call needs (the runtime reads it from chain in `plan.prepare()`). */
const tokenState = (atas, contextSlot = HEAD) =>
  X.planTriangularPayerTokenAccounts?.({
    payer: PAYER,
    mintA: JITOSOL_MINT,
    mintB: MSOL_MINT,
    snapshots: [atas.wsol, atas.jito, atas.msol, mintAcct(), mintAcct()],
    confirmedSnapshots: [atas.wsol, atas.jito, atas.msol],
    contextSlot,
  }) ?? null;

function builderArgs(net, extra = {}) {
  return {
    opportunity: produce3Hop(150n),
    payer: PAYER,
    tipAccount: TIP,
    jupiterClient: X.createJupiterSwapClient({ baseUrl: FAKE_JUPITER_BASE, fetchImpl: net.fetch }),
    klendWsol: klendConfig(),
    klendFlashFeeReader: async () => ({ flashLoanFeeSf: ONE_BP_SF }),
    cfg: { currentSlot: HEAD, maxSlotLag: 10n, flashFeeBps: "1", minProfitLamports: MIN_PROFIT },
    addressLookupTables: [{ key: ADDR.altKey, addresses: [...ALT_ADDRESSES] }],
    payerTokenState: tokenState(ALL_EXIST()),
    ...extra,
  };
}

const rpcCalls = (net, method) => net.calls.rpc.filter((c) => c.method === method);

// =============================================================================
// P1-1: enforcePayerSolDrop is neither bypassable nor griefable
// =============================================================================

test("P1-1a: native SOL taken from the payer while its WSOL account is created is refused (a WSOL balance is never rent)", async (t) => {
  const stolen = 4n * SOL;
  const { net, rt, row } = await runWhale(t, { atas: NONE_EXIST(), stealLamports: stolen });
  assert.equal(row.status, "REFUSED");
  assert.equal(row.stage, "guard");
  const m = /^PAYER_SOL_DROP_EXCEEDED \((\d+) > (\d+)\)/.exec(row.reason);
  assert.ok(m, row.reason);
  // The allowance is exactly tip + fee + 3 rents: the whole theft is over the line, however large the ending WSOL balance.
  assert.equal(BigInt(m[1]) - BigInt(m[2]), stolen);
  assert.equal(net.calls.sentBundles.length, 0, "nothing sent");
  assert.equal(rt.journal.list().length, 0, "nothing journaled");

  // One lamport over the real rent is already refused.
  const one = await runWhale(t, { atas: NONE_EXIST(), stealLamports: 1n });
  assert.match(one.row.reason, /^PAYER_SOL_DROP_EXCEEDED/);
  assert.equal(one.net.calls.sentBundles.length, 0);
  assert.equal(X.TOKEN_ACCOUNT_RENT_EXEMPT_LAMPORTS, RENT, "rent-exempt minimum of a 165-byte token account: (128 + 165) * 3480 * 2");
  assert.equal(RENT, (128n + 165n) * 3_480n * 2n);
});

test("P1-1b: lamports sent to a not-yet-created payer token account do not refuse the opportunity", async (t) => {
  const cases = {
    "1 lamport on the JitoSOL account": { ...ALL_EXIST(), jito: dusted(1n) },
    "1 lamport on the WSOL account": { ...ALL_EXIST(), wsol: dusted(1n) },
    "dust on all three": { wsol: dusted(1n), jito: dusted(890_880n), msol: dusted(7n) },
    "already rent-funded but not initialized": { ...ALL_EXIST(), msol: dusted(RENT + 5n) },
  };
  for (const [name, atas] of Object.entries(cases)) {
    const { net, rt, row } = await runWhale(t, { atas });
    assert.equal(row.status, "SENT", `${name}: ${row.reason}`);
    assert.equal(net.calls.sentBundles.length, 1, name);
    const guard = rt.journal.list()[0].meta.guard;
    // The allowance the guard granted is exactly the rent shortfall the creates paid.
    assert.equal(BigInt(guard.payerTokenRentLamports ?? 0), rentOwed(atas), name);
  }
  // Dust lowers the allowance: with 1 lamport already there, a full rent debit is 1 lamport too many.
  const greedy = await runWhale(t, { atas: { ...ALL_EXIST(), jito: dusted(1n) }, stealLamports: 1n });
  assert.match(greedy.row.reason, /^PAYER_SOL_DROP_EXCEEDED/);
  assert.equal(greedy.net.calls.sentBundles.length, 0);
});

test("P1-1 guard arithmetic: allowance = min(rent shortfall, non-token lamports added), per created account", () => {
  const tip = 10_000n;
  const signed = { analysis: { priorityFeeLamports: 0n, tipLamports: tip } };
  // #729 round 3: the 3-hop guard only grants rent to declared accounts; both may be created here (one rent each).
  const plan = {
    instructions: [],
    payerTokenAccounts: [
      { address: WSOL_ATA, mint: S.WSOL_MINT, create: true, rentPayableLamports: RENT },
      { address: JITO_ATA, mint: JITOSOL_MINT, create: true, rentPayableLamports: RENT },
    ],
  };
  const addresses = [PAYER, WSOL_ATA, JITO_ATA];
  const gain = 3n * SOL;
  const run = ({ preWsol = null, preJito = tokenAcct(JITOSOL_MINT, 0n), drop, guardOpts = {}, planExtra = {}, slots = {} }) =>
    X.flashArbNetBalanceGuard({ payer: PAYER, wsolAta: WSOL_ATA, minProfitLamports: MIN_PROFIT, enforcePayerSolDrop: true, ...guardOpts })({
      addresses,
      pre: [{ lamports: 10n * SOL, owner: S.SYSTEM_PROGRAM_ID, data: Buffer.alloc(0) }, preWsol, preJito],
      post: [{ lamports: 10n * SOL - drop, owner: S.SYSTEM_PROGRAM_ID, data: Buffer.alloc(0) }, tokenAcct(S.WSOL_MINT, gain), tokenAcct(JITOSOL_MINT, 0n)],
      signed,
      plan: { ...plan, ...planExtra },
      ...slots,
    });
  const base = tip + BASE_FEE;

  // WSOL account created: exactly one rent is allowed, although the account ends with rent + 3 SOL in lamports.
  assert.equal(run({ drop: base + RENT }).ok, true);
  assert.match(run({ drop: base + RENT + 1n }).reason, new RegExp(`^PAYER_SOL_DROP_EXCEEDED \\(${base + RENT + 1n} > ${base + RENT}\\)`));
  // Both accounts created, the JitoSOL one already holding 1 lamport: 2 rents - 1.
  assert.equal(run({ preJito: dusted(1n), drop: base + 2n * RENT - 1n }).ok, true);
  assert.match(run({ preJito: dusted(1n), drop: base + 2n * RENT }).reason, /^PAYER_SOL_DROP_EXCEEDED/);
  // A not-yet-initialized address that already holds the full rent earns no allowance.
  assert.match(run({ preWsol: tokenAcct(S.WSOL_MINT, 0n), preJito: dusted(RENT), drop: base + 1n }).reason, /^PAYER_SOL_DROP_EXCEEDED/);
  assert.equal(run({ preWsol: tokenAcct(S.WSOL_MINT, 0n), preJito: dusted(RENT), drop: base }).ok, true);
  // Existing accounts: no rent at all.
  assert.match(run({ preWsol: tokenAcct(S.WSOL_MINT, 0n), drop: base + 1n }).reason, /^PAYER_SOL_DROP_EXCEEDED/);
  // A dusted WSOL address counts as zero WSOL before (the guard used to throw on it).
  const dustWsol = run({ preWsol: dusted(1n), drop: base + RENT - 1n });
  assert.equal(dustWsol.ok, true, dustWsol.reason);
  assert.equal(dustWsol.summary.wsolDelta, gain.toString());

  // Plan-bound checks: rent above the plan's budget, payer below the gas floor, pre-state older than the plan slot.
  assert.match(run({ drop: base + RENT, planExtra: { payerTokenRentLamports: RENT - 1n } }).reason, /^PAYER_TOKEN_RENT_ABOVE_PLAN/);
  assert.equal(run({ drop: base + RENT, planExtra: { payerTokenRentLamports: RENT } }).ok, true);
  assert.match(run({ drop: base + RENT, guardOpts: { gasFloorLamports: 10n * SOL - base - RENT + 1n } }).reason, /^PAYER_BELOW_GAS_FLOOR/);
  assert.equal(run({ drop: base + RENT, guardOpts: { gasFloorLamports: 10n * SOL - base - RENT } }).ok, true);
  const slotPlan = { minContextSlot: 100n };
  assert.match(run({ drop: base + RENT, planExtra: slotPlan, slots: { preStateSlot: 99n, simSlot: 99n } }).reason, /^PRESTATE_SLOT_BEHIND_PLAN \(99 < 100\)/);
  assert.equal(run({ drop: base + RENT, planExtra: slotPlan, slots: { preStateSlot: 100n, simSlot: 99n } }).reason, "SIM_SLOT_REGRESSION");
  assert.equal(run({ drop: base + RENT, planExtra: slotPlan }).reason, "PLAN_SLOT_UNVERIFIABLE");
  assert.equal(run({ drop: base + RENT, planExtra: slotPlan, slots: { preStateSlot: 100n, simSlot: 101n } }).ok, true);
});

// =============================================================================
// Positive: a healthy 3-hop is signed and sent whether the token accounts exist or not
// =============================================================================

test("healthy 3-hop is signed and sent when all three token accounts exist and when none do", async (t) => {
  for (const [name, atas] of [["all exist", ALL_EXIST()], ["none exist", NONE_EXIST()]]) {
    const { net, rt, row } = await runWhale(t, { atas });
    assert.equal(row.status, "SENT", `${name}: ${row.reason}`);
    assert.equal(row.kind, P.TRIANGULAR_KIND);
    assert.equal(net.calls.sentBundles.length, 1, `${name}: exactly one bundle`);
    const wire = net.calls.sentBundles[0].txs[0];
    assert.equal(S.verifySignedV0Transaction(wire).ok, true);
    const decoded = S.decodeV0Transaction(wire);
    assert.ok(decoded.byteLength <= S.SOLANA_MAX_TX_BYTES);
    assert.equal(txEconomics(decoded).swapCount, 3);
    const entry = rt.journal.list()[0];
    assert.equal(entry.state, "SENT");
    assert.equal(BigInt(entry.meta.guard.payerTokenRentLamports ?? 0), rentOwed(atas), name);
    assert.ok(BigInt(entry.meta.guard.netLamports) >= MIN_PROFIT, name);
  }
});

// =============================================================================
// P1-2: token-account rent is in the on-chain floor and in the gas check
// =============================================================================

/** Realised PnL and payer balance if the bundle lands with the final leg at its encoded on-chain minimum. */
function landingAtFloor(net, { payerLamports, atas }) {
  const e = txEconomics(S.decodeV0Transaction(net.calls.sentBundles[0].txs[0]));
  const rent = rentOwed(atas);
  const wsolAtFloor = e.onchainMinOut - e.borrow - e.flashFee;
  const postSol = payerLamports - e.tip - e.txFee - rent;
  const settlement = X.extractConfirmedPayerSolWsolDelta(
    {
      slot: Number(HEAD + 1n),
      transaction: { message: { accountKeys: [PAYER, WSOL_ATA] } },
      meta: {
        err: null,
        fee: Number(e.txFee),
        preBalances: [Number(payerLamports), Number(atas.wsol?.lamports ?? 0n)],
        postBalances: [Number(postSol), Number(RENT + wsolAtFloor)],
        preTokenBalances: [],
        postTokenBalances: [{ accountIndex: 1, mint: S.WSOL_MINT, owner: PAYER, uiTokenAmount: { amount: wsolAtFloor.toString() } }],
      },
    },
    { payer: PAYER, wsolAta: WSOL_ATA },
  );
  assert.equal(settlement.ok, true, settlement.reason);
  return { ...e, rent, wsolAtFloor, postSol, realizedPnlLamports: settlement.realizedPnlLamports };
}

test("P1-2 reviewer case: 10 SOL borrow, fresh wallet just above the gas floor -> refused, never lands at a loss", async (t) => {
  const borrow = 10n * SOL;
  const fixed = { borrow, flashFee: 1_000_000n, premium: 14_005_000n };
  const candidate = thinCandidate(borrow, fixed.premium);

  // The reviewer's wallet: 507,000,000 lamports covers floor + tip + fee but not the 3 rents the creates debit.
  const poor = await runWhale(t, { atas: NONE_EXIST(), payerLamports: 507_000_000n }, { candidate, jupiterOpts: { fixed } });
  assert.equal(poor.row.status, "REFUSED");
  assert.equal(poor.row.stage, "gas");
  assert.equal(poor.row.reason, "GAS_BELOW_FLOOR");
  assert.equal(poor.net.calls.sentBundles.length, 0, "nothing sent");

  // Funded for the rent as well: it sends, and landing at the encoded minimum still clears the profit floor.
  const payerLamports = 520_000_000n;
  const rich = await runWhale(t, { atas: NONE_EXIST(), payerLamports }, { candidate, jupiterOpts: { fixed } });
  assert.equal(rich.row.status, "SENT", rich.row.reason);
  const land = landingAtFloor(rich.net, { payerLamports, atas: NONE_EXIST() });
  assert.equal(land.rent, 3n * RENT);
  assert.ok(land.realizedPnlLamports >= MIN_PROFIT, `realised PnL at the on-chain floor ${land.realizedPnlLamports} < ${MIN_PROFIT}`);
  assert.ok(land.postSol >= GAS_FLOOR, `payer after landing ${land.postSol} < gas floor ${GAS_FLOOR}`);
  // The on-chain minimum-out carries the rent: without it the floor would sit 6,117,840 lamports lower.
  assert.ok(land.onchainMinOut >= land.borrow + land.flashFee + land.tip + land.txFee + 3n * RENT + MIN_PROFIT);
});

test("P1-2 invariant: any landing within the encoded bounds keeps realised PnL >= minProfit and the payer >= the gas floor", async (t) => {
  const scenarios = {
    "all exist": ALL_EXIST,
    "none exist": NONE_EXIST,
    "only WSOL exists": () => ({ ...NONE_EXIST(), wsol: tokenAcct(S.WSOL_MINT, 0n) }),
    "JitoSOL dusted": () => ({ ...ALL_EXIST(), jito: dusted(1n) }),
  };
  const sent = Object.fromEntries(Object.keys(scenarios).map((k) => [k, 0]));
  const payerLamports = 520_000_000n;
  for (const [name, mk] of Object.entries(scenarios)) {
    // #766 round 3: 50 SOL (the live-producer cap) replaces 100 SOL; a producer 3-hop above it is refused before quoting.
    for (const borrow of [10n * SOL, 50n * SOL]) {
      for (const premium of [5_000_000n, 8_000_000n, 14_005_000n, 60_000_000n]) {
        const atas = mk();
        const fixed = { borrow, flashFee: (borrow + 9_999n) / 10_000n, premium };
        const run = await runWhale(t, { atas, payerLamports }, { candidate: thinCandidate(borrow, premium), jupiterOpts: { fixed } });
        const label = `${name} borrow=${borrow} premium=${premium}`;
        if (run.row.status !== "SENT") {
          assert.equal(run.net.calls.sentBundles.length, 0, label);
          continue;
        }
        sent[name] += 1;
        const land = landingAtFloor(run.net, { payerLamports, atas });
        assert.ok(land.realizedPnlLamports >= MIN_PROFIT, `${label}: PnL at the floor ${land.realizedPnlLamports}`);
        assert.ok(land.postSol >= GAS_FLOOR, `${label}: payer after landing ${land.postSol}`);
        // Honest zero-slippage simulation agrees with the same accounting.
        assert.ok(BigInt(run.rt.journal.list()[0].meta.guard.netLamports) >= MIN_PROFIT, label);
      }
    }
  }
  // Not vacuous: every account state produced sent bundles, and a premium smaller than the rent was refused, not sent.
  for (const [name, n] of Object.entries(sent)) assert.ok(n >= 4, `${name}: only ${n} sent`);
  assert.ok(sent["none exist"] < sent["all exist"], "an edge thinner than the rent is refused only when rent is payable");
});

test("P1-2 builder: required-out = borrow + flash fee + tip + fee + rent payable + minProfit, rounded against ourselves", async () => {
  const req = (payerRentLamports) =>
    X.flashArbRequiredOut({
      borrowLamports: 10n * SOL,
      flashFeeBps: "1",
      tipLamports: 10_000n,
      computeUnitLimit: 900_000n,
      microLamportsPerCu: 0n,
      minProfitLamports: MIN_PROFIT,
      ...(payerRentLamports === undefined ? {} : { payerRentLamports }),
    });
  assert.equal(req().lamports, 10n * SOL + 1_000_000n + 10_000n + BASE_FEE + MIN_PROFIT);
  assert.equal(req(3n * RENT).lamports - req().lamports, 3n * RENT);
  assert.equal(req(-1n).ok, false);

  for (const [atas, rent] of [[ALL_EXIST(), 0n], [NONE_EXIST(), 3n * RENT], [{ ...ALL_EXIST(), jito: dusted(1n) }, RENT - 1n]]) {
    const quotes = [];
    const net = makeNet({ jupiter: makeJupiter({ quotes }), quotes, atas });
    const built = await X.buildTriangularFlashArbInstructions(builderArgs(net, { payerTokenState: tokenState(atas) }));
    assert.equal(built.payerTokenRentLamports, rent);
    const flashFee = (built.borrowLamports + 9_999n) / 10_000n;
    assert.equal(built.requiredOutLamports, built.borrowLamports + flashFee + built.tipLamports + BASE_FEE + rent + MIN_PROFIT);
    assert.ok(built.profitFloor.minOutLamports >= built.requiredOutLamports);
  }

  // No token-account state and no RPC to read it: the plan is refused, never priced on a guess.
  const quotes = [];
  const net = makeNet({ jupiter: makeJupiter({ quotes }), quotes });
  await assert.rejects(() => X.buildTriangularFlashArbInstructions(builderArgs(net, { payerTokenState: null })), { code: "PAYER_TOKEN_STATE_UNAVAILABLE" });
  // A state for another payer or mint pair is refused.
  await assert.rejects(
    () => X.buildTriangularFlashArbInstructions(builderArgs(net, { payerTokenState: { ...tokenState(ALL_EXIST()), mintB: JITOSOL_MINT } })),
    { code: "PAYER_TOKEN_STATE_INVALID" },
  );
  assert.equal(quotes.length, 0, "refused before any Jupiter call");
  // An unexpected account at the token-account address refuses.
  assert.throws(() => tokenState({ ...ALL_EXIST(), jito: tokenAcct(MSOL_MINT, 0n) }), { code: "PAYER_TOKEN_ACCOUNT_UNEXPECTED" });
  assert.throws(() => tokenState({ ...ALL_EXIST(), msol: tokenAcct(MSOL_MINT, 0n, pubkeyFor("w68-fix-someone-else")) }), { code: "PAYER_TOKEN_ACCOUNT_UNEXPECTED" });
});

// =============================================================================
// P1-3: reads and simulation are pinned to the slot the plan was built on
// =============================================================================

test("P1-3: a healthy run asks the RPC for the plan slot on the token-account read, the pre-state read and the simulation", async (t) => {
  const { net, cand, row } = await runWhale(t);
  assert.equal(row.status, "SENT", row.reason);
  const planSlot = planSlotOf(cand);
  assert.equal(planSlot, HEAD - 1n);
  const reads = rpcCalls(net, "getMultipleAccounts");
  const stateRead = reads.find((c) => c.params[0].length === 5 && c.params[0][0] === WSOL_ATA);
  const preRead = reads.find((c) => c.params[0][0] === PAYER);
  assert.ok(stateRead, "the payer token accounts and both mints are read in one call before the plan is priced");
  assert.equal(stateRead.params[1].minContextSlot, Number(planSlot));
  assert.equal(stateRead.params[1].commitment, "processed");
  assert.equal(preRead.params[1].minContextSlot, Number(planSlot));
  const sim = rpcCalls(net, "simulateTransaction")[0];
  assert.ok(BigInt(sim.params[1].minContextSlot) >= planSlot);
  // The lookup-table read happens before the plan exists and is not pinned.
  assert.equal(reads.find((c) => c.params[0][0] === ADDR.altKey).params[1].minContextSlot, undefined);

  const quotes = [];
  const built = await X.buildTriangularFlashArbInstructions(builderArgs(makeNet({ jupiter: makeJupiter({ quotes }), quotes })));
  assert.equal(built.minContextSlot, planSlot, "the plan carries max(snapshot slot, leg slots)");
  assert.equal(X.validateTriangularOpportunity(cand, { currentSlot: HEAD }).minContextSlot, planSlot);
  const newerLeg = structuredClone(cand);
  newerLeg.route[2].slot = HEAD;
  assert.equal(X.validateTriangularOpportunity(newerLeg, { currentSlot: HEAD }).minContextSlot, HEAD);
});

test("P1-3 reviewer case: an RPC 22 slots behind the plan refuses before anything is signed", async (t) => {
  const { net, rt, cand, row } = await runWhale(t, { slot: HEAD - 22n });
  assert.equal(planSlotOf(cand), HEAD - 1n);
  assert.equal(row.status, "REFUSED");
  assert.equal(row.stage, "prestate");
  assert.match(row.reason, /^PLAN_SLOT_NOT_REACHED/);
  assert.equal(net.calls.sentBundles.length, 0, "nothing sent");
  assert.equal(rt.journal.list().length, 0, "nothing journaled");
  assert.equal(rpcCalls(net, "simulateTransaction").length, 0, "nothing simulated");
  assert.equal(net.calls.jupiter.length, 0, "no quote was even requested");

  // A real node answers a too-high `minContextSlot` with JSON-RPC error -32016: also refused.
  const realNode = (n) => async (url, init = {}) => {
    const body = typeof init.body === "string" ? JSON.parse(init.body) : null;
    const opts = body && ["getMultipleAccounts", "simulateTransaction"].includes(body.method) ? body.params?.[1] : null;
    if ((String(url) === FAKE_RPC_URL || String(url) === FAKE_FALLBACK_RPC_URL) && opts?.minContextSlot !== undefined && BigInt(opts.minContextSlot) > n.state.slot) {
      return new Response(JSON.stringify({ jsonrpc: "2.0", id: body.id, error: { code: -32016, message: "Minimum context slot has not been reached" } }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    return n.fetch(url, init);
  };
  const strict = await runWhale(t, { slot: HEAD - 22n }, { fetchWrap: realNode });
  assert.equal(strict.row.status, "REFUSED");
  assert.equal(strict.row.stage, "prestate");
  assert.match(strict.row.reason, /^PAYER_TOKEN_STATE_READ_FAILED/);
  assert.equal(strict.net.calls.sentBundles.length, 0);
});

test("P1-3: failing over to a lagging node between the plan and the pre-state read (or the simulation) refuses", async (t) => {
  // The RPC is current while the plan is built, then the client fails over to a node 20 slots behind.
  const lagFrom = (method, firstKey = null) => (n) => async (url, init = {}) => {
    const body = typeof init.body === "string" ? JSON.parse(init.body) : null;
    if (String(url) === FAKE_RPC_URL && body?.method === method && (firstKey === null || body.params?.[0]?.[0] === firstKey)) n.state.slot = HEAD - 20n;
    return n.fetch(url, init);
  };
  const pre = await runWhale(t, {}, { fetchWrap: lagFrom("getMultipleAccounts", PAYER) });
  assert.equal(pre.row.status, "REFUSED");
  assert.equal(pre.row.stage, "prestate");
  assert.equal(pre.row.reason, "PRESTATE_SLOT_BEHIND_PLAN");
  assert.equal(rpcCalls(pre.net, "simulateTransaction").length, 0, "never simulated on the stale node");
  assert.equal(pre.net.calls.sentBundles.length, 0);
  assert.equal(pre.rt.journal.list().length, 0);

  const sim = await runWhale(t, {}, { fetchWrap: lagFrom("simulateTransaction") });
  assert.equal(sim.row.status, "REFUSED");
  assert.equal(sim.row.stage, "simulate");
  assert.equal(sim.net.calls.sentBundles.length, 0);
  assert.equal(sim.rt.journal.list().length, 0);

  // The pin itself: requests carry it, older answers refuse, and a stale release never clears a newer pin.
  const view = X.createSlotPinnedRpc({
    getMultipleAccounts: async (_k, opts) => ({ context: { slot: 50 }, value: [], opts }),
    simulateTransaction: async (_b, opts) => ({ context: { slot: 50 }, value: {}, opts }),
  });
  assert.equal((await view.getMultipleAccounts([], { commitment: "processed" })).opts.minContextSlot, undefined);
  const releaseA = view.pinMinContextSlot(60n);
  await assert.rejects(() => view.getMultipleAccounts([], { commitment: "processed" }), { code: "PRESTATE_SLOT_BEHIND_PLAN" });
  await assert.rejects(() => view.simulateTransaction("AA==", { minContextSlot: 40 }), { code: "SIM_SLOT_BEHIND_PLAN" });
  const releaseB = view.pinMinContextSlot(50n);
  releaseA(); // a stale release never clears a newer pin
  assert.equal(view.pinnedMinContextSlot(), 50n);
  assert.equal((await view.simulateTransaction("AA==", { minContextSlot: 40 })).opts.minContextSlot, 50);
  assert.equal((await view.simulateTransaction("AA==", { minContextSlot: 70 })).opts.minContextSlot, 70);
  releaseB();
  assert.equal(view.pinnedMinContextSlot(), null);

  // A token-account state read before the plan slot is refused by the builder too.
  const quotes = [];
  const net = makeNet({ jupiter: makeJupiter({ quotes }), quotes });
  await assert.rejects(() => X.buildTriangularFlashArbInstructions(builderArgs(net, { payerTokenState: tokenState(ALL_EXIST(), HEAD - 2n) })), {
    code: "PLAN_SLOT_NOT_REACHED",
  });
  await assert.rejects(() => X.buildTriangularFlashArbInstructions(builderArgs(net, { payerTokenState: tokenState(ALL_EXIST(), null) })), {
    code: "PLAN_SLOT_UNVERIFIABLE",
  });
});

// =============================================================================
// P2-1: only allowlisted, classic SPL mints reach signing
// =============================================================================

test("P2-1: the executor enforces the producer's mint allowlist and refuses a mint not owned by classic SPL Token", async (t) => {
  const base = produce3Hop(150n);
  const rogue = pubkeyFor("w68-fix-token2022-transfer-fee-mint");
  const rogueOpp = {
    ...base,
    tokens: ["WSOL", rogue, "mSOL", "WSOL"],
    route: [{ ...base.route[0], tokenOut: rogue, outputMint: rogue }, { ...base.route[1], tokenIn: rogue, inputMint: rogue }, { ...base.route[2] }],
  };
  const v = X.validateTriangularOpportunity(rogueOpp, { currentSlot: HEAD });
  assert.equal(v.ok, false);
  assert.equal(v.code, "TRIANGULAR_MINT_NOT_ALLOWLISTED");
  // Symbol left as the allowlisted name but the explicit mint swapped: still refused.
  const sneaky = structuredClone(base);
  sneaky.route[0].outputMint = rogue;
  assert.equal(X.validateTriangularOpportunity(sneaky, { currentSlot: HEAD }).ok, false);

  // The reviewer's leg-builder path: nothing is built, so nothing can be signed.
  let legBuilderCalls = 0;
  const quotes = [];
  const net = makeNet({ jupiter: makeJupiter({ quotes }), quotes });
  await assert.rejects(
    () =>
      X.buildTriangularFlashArbInstructions(
        builderArgs(net, {
          opportunity: rogueOpp,
          jupiterClient: null,
          legBuilders: () => {
            legBuilderCalls += 1;
            return {};
          },
        }),
      ),
    { code: "TRIANGULAR_MINT_NOT_ALLOWLISTED" },
  );
  assert.equal(legBuilderCalls, 0);

  // Single source of truth: every producer mint is accepted, in either intermediate position.
  const allowed = Object.entries(P.TRIANGULAR_TOKEN_MINTS).filter(([sym]) => sym !== "WSOL");
  assert.ok(allowed.length >= 2);
  for (const [sym, mint] of allowed) {
    const other = allowed.find(([s]) => s !== sym);
    const opp = structuredClone(base);
    opp.tokens = ["WSOL", sym, other[0], "WSOL"];
    Object.assign(opp.route[0], { tokenOut: sym, outputMint: mint });
    Object.assign(opp.route[1], { tokenIn: sym, inputMint: mint, tokenOut: other[0], outputMint: other[1] });
    Object.assign(opp.route[2], { tokenIn: other[0], inputMint: other[1] });
    const ok = X.validateTriangularOpportunity(opp, { currentSlot: HEAD });
    assert.equal(ok.ok, true, `${sym}: ${ok.code} ${ok.detail}`);
    assert.equal(ok.mintA, mint);
  }

  // An allowlisted address whose on-chain mint is owned by Token-2022 (or is missing) never reaches a quote.
  for (const [netOpts, code] of [
    [{ mintOwners: { [JITOSOL_MINT]: S.SPL_TOKEN_2022_PROGRAM_ID } }, /^TRIANGULAR_MINT_NOT_CLASSIC_SPL/],
    [{ missingMints: [MSOL_MINT] }, /^TRIANGULAR_MINT_ACCOUNT_MISSING/],
  ]) {
    const run = await runWhale(t, netOpts);
    assert.equal(run.row.status, "REFUSED");
    assert.equal(run.row.stage, "build");
    assert.match(run.row.reason, code);
    assert.equal(run.net.calls.jupiter.length, 0);
    assert.equal(run.net.calls.sentBundles.length, 0);
    assert.equal(run.rt.journal.list().length, 0);
  }
});

// =============================================================================
// P2-2: maxTxBytes cap is enforced; Jupiter legs may not reuse a pool
// =============================================================================

test("P2-2: cfg.maxTxBytes above 1,232 refuses, and an oversized transaction is never returned by the builder", async () => {
  const quotes = [];
  const fat = () => makeNet({ jupiter: makeJupiter({ quotes, extraAccountsPerLeg: 8, includeAlt: false }), quotes });
  const cfg = (maxTxBytes) => ({ currentSlot: HEAD, flashFeeBps: "1", minProfitLamports: MIN_PROFIT, ...(maxTxBytes === undefined ? {} : { maxTxBytes }) });

  // The reviewer's case: no lookup table, 8 extra accounts per leg, maxTxBytes = 5000.
  await assert.rejects(() => X.buildTriangularFlashArbInstructions(builderArgs(fat(), { cfg: cfg(5000), addressLookupTables: [] })), {
    code: "TRIANGULAR_CONFIG_INVALID",
  });
  await assert.rejects(() => X.buildTriangularFlashArbInstructions(builderArgs(fat(), { cfg: cfg(1233), addressLookupTables: [] })), {
    code: "TRIANGULAR_CONFIG_INVALID",
  });
  // At the cap the oversized transaction is refused by size.
  await assert.rejects(() => X.buildTriangularFlashArbInstructions(builderArgs(fat(), { cfg: cfg(1232), addressLookupTables: [] })), { code: "TX_TOO_LARGE" });
  await assert.rejects(() => X.buildTriangularFlashArbInstructions(builderArgs(fat(), { cfg: cfg(), addressLookupTables: [] })), { code: "TX_TOO_LARGE" });

  // A healthy plan fits, and a tighter cap than the protocol's is honoured too.
  const ok = await X.buildTriangularFlashArbInstructions(builderArgs(makeNet({ jupiter: makeJupiter({ quotes }), quotes }), { cfg: cfg(1232) }));
  assert.ok(ok.serializedBytes <= 1232);
  await assert.rejects(
    () => X.buildTriangularFlashArbInstructions(builderArgs(makeNet({ jupiter: makeJupiter({ quotes }), quotes }), { cfg: cfg(ok.serializedBytes - 1) })),
    { code: "TX_TOO_LARGE" },
  );
});

test("P2-2: a Jupiter route that reuses one pool across legs is refused (SAME_POOL_SELF_LOOP)", async (t) => {
  for (const reuse of ["all", "leg3"]) {
    const quotes = [];
    const net = makeNet({ jupiter: makeJupiter({ quotes, reuse }), quotes });
    await assert.rejects(() => X.buildTriangularFlashArbInstructions(builderArgs(net)), { code: "SAME_POOL_SELF_LOOP" });
    assert.equal(net.calls.jupiter.filter((c) => c.path.endsWith("/swap-instructions")).length, 0, `${reuse}: no swap instructions were fetched`);

    const run = await runWhale(t, {}, { jupiterOpts: { reuse } });
    assert.equal(run.row.status, "REFUSED");
    assert.equal(run.row.stage, "build");
    assert.equal(run.row.reason, "SAME_POOL_SELF_LOOP");
    assert.equal(run.net.calls.sentBundles.length, 0);
  }
});

// =============================================================================
// P2-3: candidate ranking is a total order
// =============================================================================

test("P2-3: compareLiveCandidates is a total order and a candidate without a bigint net profit sorts last", () => {
  const c = (opportunityId, netProfitLamports) => ({ opportunityId, netProfitLamports });
  const pool = [c("a", 5n), c("b", 5n), c("c", 1n), c("d", undefined), c("e", null), c("f", 7), c("g", "9"), c("h", 0n), c("i", -3n), c("j", 5n * SOL)];
  const sign = (n) => (n > 0 ? 1 : n < 0 ? -1 : 0);
  for (const x of pool) {
    assert.equal(X.compareLiveCandidates(x, x), 0);
    for (const y of pool) {
      assert.equal(sign(X.compareLiveCandidates(x, y)) + sign(X.compareLiveCandidates(y, x)), 0, `antisymmetry ${x.opportunityId}/${y.opportunityId}`);
      for (const z of pool) {
        if (X.compareLiveCandidates(x, y) <= 0 && X.compareLiveCandidates(y, z) <= 0) {
          assert.ok(X.compareLiveCandidates(x, z) <= 0, `transitivity ${x.opportunityId}/${y.opportunityId}/${z.opportunityId}`);
        }
      }
    }
  }
  const expected = ["j", "a", "b", "c", "h", "i", "d", "e", "f", "g"];
  let seed = 0x9e3779b9;
  const rand = () => ((seed = (Math.imul(seed, 1_664_525) + 1_013_904_223) >>> 0) / 2 ** 32);
  for (let n = 0; n < 200; n += 1) {
    const shuffled = [...pool];
    for (let i = shuffled.length - 1; i > 0; i -= 1) {
      const j = Math.floor(rand() * (i + 1));
      [shuffled[i], shuffled[j]] = [shuffled[j], shuffled[i]];
    }
    assert.deepEqual(shuffled.sort(X.compareLiveCandidates).map((x) => x.opportunityId), expected);
  }
});

test("P2-3 reviewer case: an executable 2-hop without a net profit no longer takes the cycle's slot from a 5 SOL 3-hop", async (t) => {
  const twoHopNoNet = {
    kind: "SOL_LST_CLMM_ARB",
    opportunityId: "two-hop-omitted-net",
    executable: true,
    lstSymbol: "JitoSOL",
    lstMint: JITOSOL_MINT,
    dexVenue: "orca_whirlpool",
    direction: "CLMM_BUY_LST_SANCTUM_UNSTAKE",
    borrowSolLamports: 10n * SOL,
    jito: { optimalTipLamports: 10_000n },
  };
  for (const order of ["3hop first", "2hop first"]) {
    const quotes = [];
    const net = makeNet({ jupiter: makeJupiter({ quotes }), quotes });
    const rt = await liveRuntime(t, net);
    const fiveSolTri = { ...produce3Hop(150n), netProfitLamports: 5n * SOL };
    const cycle = await rt.runCycle({
      candidates: order === "3hop first" ? [fiveSolTri, twoHopNoNet] : [twoHopNoNet, fiveSolTri],
      jitoConfig: JITO_CFG,
    });
    assert.equal(cycle.results.length, 1, order);
    assert.equal(cycle.results[0].id, fiveSolTri.opportunityId, order);
    assert.equal(cycle.results[0].kind, P.TRIANGULAR_KIND, order);
    assert.equal(cycle.results[0].status, "SENT", `${order}: ${cycle.results[0].reason}`);
    assert.equal(net.calls.sentBundles.length, 1, order);
    assert.equal(txEconomics(S.decodeV0Transaction(net.calls.sentBundles[0].txs[0])).swapCount, 3, order);
  }
});

// =============================================================================
// Latency note + the 2-hop path is unchanged
// =============================================================================

test("3-hop /swap-instructions calls go out together (three sequential round trips become one), each leg still verified", async () => {
  const quotes = [];
  const net = makeNet({ jupiter: makeJupiter({ quotes }), quotes });
  let inFlight = 0;
  let maxInFlight = 0;
  const order = [];
  const slow = async (url, init = {}) => {
    const u = String(url);
    if (!u.startsWith(FAKE_JUPITER_BASE)) return net.fetch(url, init);
    const swap = u.endsWith("/swap-instructions");
    order.push(swap ? "swap" : "quote");
    if (swap) {
      inFlight += 1;
      maxInFlight = Math.max(maxInFlight, inFlight);
      await new Promise((resolve) => setTimeout(resolve, 15));
      inFlight -= 1;
    }
    return net.fetch(url, init);
  };
  const jupiterClient = X.createJupiterSwapClient({ baseUrl: FAKE_JUPITER_BASE, fetchImpl: slow });
  const built = await X.buildTriangularFlashArbInstructions(builderArgs(net, { jupiterClient }));
  assert.deepEqual(order, ["quote", "quote", "quote", "swap", "swap", "swap"], "quotes stay chained, then one wave of swap instructions");
  assert.equal(maxInFlight, 3, "the three /swap-instructions requests are in flight together");
  assert.equal(built.legs.length, 3);

  // Per-leg validation is intact: one bad leg in the concurrent wave refuses the whole plan.
  const badQuotes = [];
  const base = makeJupiter({ quotes: badQuotes });
  let n = 0;
  const tampered = {
    quote: (q) => base.quote(q),
    swapInstructions: (body) => {
      const r = base.swapInstructions(body);
      n += 1;
      if (n === 2) r.swapInstruction.accounts[3] = { pubkey: pubkeyFor("w68-fix-thief-ata"), isSigner: false, isWritable: true };
      return r;
    },
  };
  const badNet = makeNet({ jupiter: tampered, quotes: badQuotes });
  await assert.rejects(() => X.buildTriangularFlashArbInstructions(builderArgs(badNet)), { code: "SWAP_INSTRUCTION_REJECTED" });
});

test("the 2-hop path: no token-account read, its own quote-slot pin (not the 3-hop's), no rent in its floor, and it still sends", async (t) => {
  const quotes = [];
  const net = makeNet({ jupiter: makeJupiter({ quotes }), quotes });
  const rt = await liveRuntime(t, net, { env: { SOL_JITO_MAX_PENDING_BUNDLES: "2" } });
  // A 3-hop goes first on the same runtime, so the 2-hop below also proves the 3-hop's slot pin was released.
  const first = await rt.runCycle({ candidates: [produce3Hop(150n)], jitoConfig: JITO_CFG });
  assert.equal(first.results[0].status, "SENT", first.results[0].reason);
  net.calls.rpc.length = 0;
  net.calls.sentBundles.length = 0;
  const twoHop = {
    kind: "SOL_LST_CLMM_ARB",
    opportunityId: "two-hop-healthy",
    executable: true,
    lstSymbol: "JitoSOL",
    lstMint: JITOSOL_MINT,
    dexVenue: "orca_whirlpool",
    direction: "CLMM_BUY_LST_SANCTUM_UNSTAKE",
    borrowSolLamports: 10n * SOL,
    netProfitLamports: 1_000_000n,
    jito: { optimalTipLamports: 10_000n },
  };
  const cycle = await rt.runCycle({ candidates: [twoHop], jitoConfig: JITO_CFG });
  assert.equal(cycle.results[0].status, "SENT", cycle.results[0].reason);
  assert.equal(cycle.results[0].kind, "SOL_LST_CLMM_ARB");
  assert.equal(net.calls.sentBundles.length, 1);
  const e = txEconomics(S.decodeV0Transaction(net.calls.sentBundles[0].txs[0]));
  assert.equal(e.swapCount, 2);
  assert.equal(e.tip, 10_000n);
  // Tightest floor the 2-hop route encodes: borrow + flash fee + tip + fee + minProfit, with no rent term.
  const required = e.borrow + e.flashFee + e.tip + e.txFee + MIN_PROFIT;
  assert.ok(e.onchainMinOut >= required);
  const reads = rpcCalls(net, "getMultipleAccounts");
  assert.equal(reads.filter((c) => c.params[0].length === 5 && c.params[0][0] === WSOL_ATA).length, 0, "no token-account plan read");
  // W68 #766 P1-2: the 2-hop pre-state read is pinned to the slot its two Jupiter legs were priced at (the fake prices at
  // 310_000_100), never left at the 3-hop's earlier pin.
  const firstPin = reads.find((c) => c.params[0][0] === PAYER).params[1];
  assert.deepEqual(firstPin, { encoding: "base64", commitment: "processed", minContextSlot: 310_000_100 }, "pre-state read pinned to the 2-hop quote slot");
});

// =============================================================================
// #766 fix round 3 P1-1: the 3-hop borrow is bounded like the 2-hop one (operator cap, live KLend liquidity, 50 SOL
// live-producer cap), at plan time and again in the builder right after the live fee read, before any quote.
// =============================================================================

/** Armed runtime with a live liquidity reader; runs one candidate with `jitoConfig` extras. */
async function runCapped(t, { candidate, liquidityLamports = null, jitoExtra = {} }) {
  const quotes = [];
  const premium = 60_000_000n;
  const net = makeNet({ jupiter: makeJupiter({ quotes, fixed: { borrow: candidate.borrowSolLamports, flashFee: (candidate.borrowSolLamports + 9_999n) / 10_000n, premium } }), quotes, payerLamports: 2n * SOL });
  const rt = await X.createSolLiveRuntime({
    env: armedEnv(),
    cfg: loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: tmp(t, "w68-r3-state-") }),
    fetchImpl: net.fetch,
    signerLockDir: tmp(t, "w68-r3-lock-"),
    haltPaths: [],
    klendFlashFeeReader: async () => ({ flashLoanFeeSf: ONE_BP_SF, ...(liquidityLamports === null ? {} : { availableLiquidityLamports: liquidityLamports }) }),
  });
  t.after(() => rt.release());
  const cycle = await rt.runCycle({ candidates: [candidate], jitoConfig: { ...JITO_CFG, ...jitoExtra } });
  return { net, row: cycle.results[0], quotes };
}

test("#766 round 3 P1-1: an armed 80 SOL 3-hop with maxBorrowLamports 12 SOL and 15 SOL of KLend liquidity is refused, never sent", async (t) => {
  const cand80 = thinCandidate(80n * SOL, 60_000_000n);
  // Before the fix this exact run was SENT with an 80 SOL borrow.
  const capped = await runCapped(t, { candidate: cand80, liquidityLamports: 15n * SOL, jitoExtra: { maxBorrowLamports: 12n * SOL } });
  assert.notEqual(capped.row.status, "SENT", JSON.stringify(capped.row, (k, v) => (typeof v === "bigint" ? String(v) : v)));
  assert.match(String(capped.row.reason), /BORROW_EXCEEDS_CAP/);
  assert.equal(capped.net.calls.sentBundles.length, 0);
  assert.equal(capped.quotes.length, 0, "refused before any quote");
  // No operator cap: the 50 SOL live-producer cap still refuses an 80 SOL producer 3-hop.
  const producerCap = await runCapped(t, { candidate: cand80, liquidityLamports: 100_000n * SOL });
  assert.match(String(producerCap.row.reason), /BORROW_EXCEEDS_CAP/);
  assert.equal(producerCap.net.calls.sentBundles.length, 0);
  // Not a producer candidate (no `producer`), no operator cap: the live KLend liquidity (15 SOL) refuses it in the builder.
  const { producer: _p, ...plain80 } = cand80;
  const shallow = await runCapped(t, { candidate: plain80, liquidityLamports: 15n * SOL });
  assert.match(String(shallow.row.reason), /KLEND_INSUFFICIENT_LIQUIDITY/);
  assert.equal(shallow.net.calls.sentBundles.length, 0);
  assert.equal(shallow.quotes.length, 0, "refused before any quote");
  // Inside every bound (10 SOL producer 3-hop, cap 12 SOL, 15 SOL liquidity) it is still sent.
  const ok = await runCapped(t, { candidate: thinCandidate(10n * SOL, 60_000_000n), liquidityLamports: 15n * SOL, jitoExtra: { maxBorrowLamports: 12n * SOL } });
  assert.equal(ok.row.status, "SENT", JSON.stringify(ok.row, (k, v) => (typeof v === "bigint" ? String(v) : v)));
  assert.equal(ok.net.calls.sentBundles.length, 1);
});

test("#766 round 3 P1-1 builder: cap, live liquidity and the producer cap are enforced right after the live fee read", async () => {
  const quotes = [];
  const net = makeNet({ jupiter: makeJupiter({ quotes }), quotes });
  const opp80 = { ...produce3Hop(150n), borrowSolLamports: 80n * SOL, borrowLamports: 80n * SOL };
  const { producer: _p, ...plain80 } = opp80;
  const reader = (liq) => async () => ({ flashLoanFeeSf: ONE_BP_SF, ...(liq === undefined ? {} : { availableLiquidityLamports: liq }) });
  const base = builderArgs(net);
  const build = (extra) => X.buildTriangularFlashArbInstructions({ ...base, ...extra, cfg: { ...base.cfg, ...(extra.cfg ?? {}) } });
  await assert.rejects(build({ opportunity: plain80, cfg: { maxBorrowLamports: 12n * SOL } }), { code: "BORROW_EXCEEDS_CAP" });
  await assert.rejects(build({ opportunity: plain80, klendFlashFeeReader: reader(15n * SOL) }), { code: "KLEND_INSUFFICIENT_LIQUIDITY" });
  await assert.rejects(build({ opportunity: opp80 }), { code: "BORROW_EXCEEDS_CAP" }, "producer 3-hop above 50 SOL");
  await assert.rejects(build({ opportunity: plain80, klendFlashFeeReader: reader("-1") }), { code: "KLEND_LIQUIDITY_TELEMETRY_INVALID" });
  await assert.rejects(build({ opportunity: plain80, cfg: { maxBorrowLamports: "12.5" } }), { code: "TRIANGULAR_CONFIG_INVALID" });
  assert.equal(quotes.length, 0, "no quote for any refused borrow");
  // Plan time: resolveSolExecution refuses an over-cap 3-hop before returning a plan.
  const plan = X.resolveSolExecution(opp80, {
    rpc: null, jupiter: base.jupiterClient, klendWsol: klendConfig(),
    cfg: { liveTriangularEnabled: true, currentSlot: HEAD, maxSlotLag: 10n, flashFeeBps: "1", minProfitLamports: MIN_PROFIT, klendFlashFeeReader: reader(), maxBorrowLamports: 12n * SOL },
  });
  assert.equal(plan.ok, false);
  assert.match(plan.reason, /^BORROW_EXCEEDS_CAP/);
  // #766 round 4 follow-up: the code appears once ("CODE: detail", never "CODE: CODE: detail").
  assert.doesNotMatch(plan.reason, /^BORROW_EXCEEDS_CAP: BORROW_EXCEEDS_CAP/);
  assert.equal(plan.reason.split("BORROW_EXCEEDS_CAP").length, 2, plan.reason);
  const badCap = X.resolveSolExecution(opp80, { rpc: null, jupiter: base.jupiterClient, klendWsol: klendConfig(), cfg: { liveTriangularEnabled: true, klendFlashFeeReader: reader(), maxBorrowLamports: "-5" } });
  assert.match(badCap.reason, /^INVALID_BORROW_CAP/);
  // Within the caps the builder still builds (10 SOL producer 3-hop, cap 12 SOL, 15 SOL liquidity).
  const built = await build({ opportunity: { ...produce3Hop(150n), borrowSolLamports: 10n * SOL, borrowLamports: 10n * SOL }, klendFlashFeeReader: reader(15n * SOL), cfg: { maxBorrowLamports: 12n * SOL } });
  assert.equal(built.borrowLamports, 10n * SOL);
});
