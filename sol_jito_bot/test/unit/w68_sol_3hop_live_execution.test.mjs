// W68 (Lane B): Real Atomic 3-Hop Triangular KLend Flashloan Live Execution end-to-end proof suite.
// Hermetic: in-memory fake Solana mainnet + fake Jupiter v6 + fake Jito Block Engine + throwaway seeds only (zero network).
// Proves:
//   1. Full armed --once cycle (SOL_JITO_LIVE_ARMED=1 + SOL_JITO_LIVE_TRIANGULAR=1) with a whale 3-hop dislocation
//      (WSOL -> JitoSOL -> mSOL -> WSOL): KLend flash borrow + 3 verified Jupiter v6 swap legs + KLend flash repay
//      (exact borrowInstructionIndex) + calibrated Jito tip -> v0 tx <= 1232 bytes with ALT -> Ed25519 verified ->
//      simulateTransaction(sigVerify:true) -> flashArbNetBalanceGuard exact positive net WSOL profit with zero principal ->
//      durable SIGNED_PRE_SEND journal written BEFORE sendBundle -> strictly 1 Jito bundle -> LANDED.
//   2. Default flag off (SOL_JITO_LIVE_TRIANGULAR=0 or unset): 3-hop stays shadow telemetry (0 bundles for 3-hop),
//      existing 2-hop behavior 100% unchanged; SOL_JITO_LIVE_ARMED=0 + SOL_JITO_LIVE_TRIANGULAR=1 never arms anything.
//   3. Joint ranking proof: 3-hop (5.0 SOL net) beats 2-hop (0.5 SOL net), strictly 1 bundle sent.
//   4. Adversarial fail-closed proofs: Drift / dSOL in leg 2 / quote / ALT / pre-sign; stale/missing/exceeded KLend fee
//      reader; borrowInstructionIndex mismatch; simulated slippage eating profit; payer SOL drop > tip + tx fee;
//      intermediate token balance drain; v0 wire size > 1232 bytes; CU > 1,400,000; ambiguous SOL_JITO_LIVE_TRIANGULAR=yes
//      exiting 2 before any I/O; direct DEX legBuilders path.
//   5. Real wall-clock latency check: local 3-hop build + sign + verify completes in < 50 ms.
// Fixtures are chain-accurate (a WSOL account holds rent + amount in lamports; both mints exist on chain). The PR #729
// review findings (rent, slot pin, mint allowlist, size cap, pool reuse, ranking) live in w68_sol_3hop_review_fixes.test.mjs.

import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { DRIFT_PROGRAM_ID, LiveArmViolationError, SOL_MAX_TX_COMPUTE_UNITS } from "../../sol_rpc_safety.mjs";
import { KAMINO_U64_MAX } from "../../lending_liq_scanner.mjs";
import { DRIFT_DSOL_MINT } from "../../live_pool_snapshot_writer.mjs";
import * as P from "../../live_opportunity_producer.mjs";
import * as S from "../../sol_live_tx_signer.mjs";
import * as X from "../../sol_live_executor.mjs";
import { loadRunnerConfig, main as solMain, runScanOnce } from "../../sol_jito_runner.mjs";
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
const Q64 = 1n << 64n;
const HEAD = 310_000_102n;
const MIN_SQRT = 4_295_048_016n;
const NAV_JITO = 1_162_000_000n; // SOL per JitoSOL (1e9 scale)
const NAV_MSOL = 1_250_000_000n; // SOL per mSOL (1e9 scale)
const ALT_PROGRAM = "AddressLookupTab1e1111111111111111111111111";

const JITOSOL_MINT = P.TRIANGULAR_TOKEN_MINTS.JitoSOL;
const MSOL_MINT = P.TRIANGULAR_TOKEN_MINTS.mSOL;

const SEED = seedFor("w68-3hop-live-operator");
const SIGNER = S.solanaSignerFromSeed(SEED);
const PAYER = SIGNER.publicKey;
const WSOL_ATA = S.getAssociatedTokenAddress({ owner: PAYER, mint: S.WSOL_MINT });
const JITO_ATA = S.getAssociatedTokenAddress({ owner: PAYER, mint: JITOSOL_MINT });
const MSOL_ATA = S.getAssociatedTokenAddress({ owner: PAYER, mint: MSOL_MINT });
const TIP = S.JITO_TIP_ACCOUNTS[0];

const ADDR = Object.freeze({
  orcaJito: pubkeyFor("w68-3hop-orca-jitosol-pool"),
  rayMsol: pubkeyFor("w68-3hop-ray-msol-pool"),
  crossJitoMsol: pubkeyFor("w68-3hop-cross-jitosol-msol-pool"),
  klendLma: pubkeyFor("w68-3hop-klend-lma"),
  klendReserve: pubkeyFor("w68-3hop-klend-wsol-reserve"),
  klendSupply: pubkeyFor("w68-3hop-klend-wsol-supply"),
  klendFee: pubkeyFor("w68-3hop-klend-wsol-fee"),
  eventAuth: pubkeyFor("w68-3hop-jup-event-auth"),
  altKey: pubkeyFor("w68-3hop-alt-main"),
  v1a: pubkeyFor("w68-3hop-v1a"),
  v1b: pubkeyFor("w68-3hop-v1b"),
  t1a: pubkeyFor("w68-3hop-t1a"),
  v2a: pubkeyFor("w68-3hop-v2a"),
  v2b: pubkeyFor("w68-3hop-v2b"),
  t2a: pubkeyFor("w68-3hop-t2a"),
  v3a: pubkeyFor("w68-3hop-v3a"),
  v3b: pubkeyFor("w68-3hop-v3b"),
  t3a: pubkeyFor("w68-3hop-t3a"),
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
  ADDR.t1a,
  ADDR.v2a,
  ADDR.v2b,
  ADDR.t2a,
  ADDR.v3a,
  ADDR.v3b,
  ADDR.t3a,
]);

function tmp(t, prefix = "w68-3hop-") {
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
const sanctum = (nav) => ({
  venue: "sanctum_infinity",
  navSolPerLst: nav.toString(),
  unstakeFeeBp: "4",
  mintFeeBp: "4",
  reserveSolLamports: (50_000n * SOL).toString(),
  slot: (HEAD - 2n).toString(),
});

const ONE_BP_SF = S.KLEND_FRACTION_ONE / 10_000n; // <= 1.00 bp on-chain -> klendFlashFeeSfToBpsCeil === 1n
const THREE_BP_SF = (3n * S.KLEND_FRACTION_ONE) / 10_000n; // <= 3.00 bp -> ceil === 3n (> configured 1 bp)

/** Whale 3-hop dislocation snapshot (WSOL -> JitoSOL -> mSOL -> WSOL), optionally also adding a 2-hop discount. */
function whaleSnapshot({
  dislocationBp = 150n,
  twoHopDiscountPx = null,
  twoHopLiquidity = 10_000_000_000_000n,
  flashLoanFeeSf = ONE_BP_SF,
  asOfMs = Date.now(),
  slot = HEAD - 1n,
} = {}) {
  const fairMsolPerJito = (NAV_JITO * SOL) / NAV_MSOL;
  const jitoBuyView = twoHopDiscountPx
    ? clmmView((SOL * SOL) / twoHopDiscountPx, twoHopLiquidity)
    : clmmView((SOL * SOL) / NAV_JITO, 40n * L);
  return {
    schema: P.POOL_SNAPSHOT_SCHEMA,
    asOfMs,
    slot: slot.toString(),
    kaminoWsolReserve: {
      address: ADDR.klendReserve,
      lendingMarket: X.KAMINO_MAIN_MARKET,
      availableLiquidityLamports: (100_000n * SOL).toString(),
      flashLoanFeeSf: flashLoanFeeSf.toString(),
      referralFeeBps: "0",
      slot: slot.toString(),
    },
    lsts: [
      {
        lstSymbol: "JitoSOL",
        sanctum: sanctum(NAV_JITO),
        pools: [
          {
            dexVenue: "orca_whirlpool",
            kind: "clmm",
            address: ADDR.orcaJito,
            slot: slot.toString(),
            buy: jitoBuyView,
            sell: clmmView(NAV_JITO, 40n * L),
          },
        ],
      },
      {
        lstSymbol: "mSOL",
        sanctum: sanctum(NAV_MSOL),
        pools: [
          {
            dexVenue: "raydium_clmm",
            kind: "clmm",
            address: ADDR.rayMsol,
            slot: slot.toString(),
            buy: clmmView((SOL * SOL) / NAV_MSOL, 40n * L),
            sell: clmmView(NAV_MSOL, 40n * L),
          },
        ],
      },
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

const RENT = X.TOKEN_ACCOUNT_RENT_EXEMPT_LAMPORTS;
// A native WSOL token account holds its rent-exempt reserve PLUS its token amount in lamports; other mints hold rent only.
const tokenAcct = (mint, amount, owner = PAYER) => ({
  lamports: mint === S.WSOL_MINT ? RENT + BigInt(amount) : RENT,
  owner: S.SPL_TOKEN_PROGRAM_ID,
  data: tokenAccountData({ mint, owner, amount }),
});
const isTokenAcct = (acct) => Boolean(acct && acct.owner === S.SPL_TOKEN_PROGRAM_ID && acct.data.length === 165);
const amountOf = (acct) => (isTokenAcct(acct) ? acct.data.readBigUInt64LE(64) : 0n);
/** Initialized classic SPL mint account (82 bytes, is_initialized at offset 45). */
const mintAcct = (owner = S.SPL_TOKEN_PROGRAM_ID) => {
  const data = Buffer.alloc(82);
  data[44] = 9;
  data[45] = 1;
  return { lamports: 1_461_600n, owner, data };
};
/** Payer token-account plan for direct builder calls: all three accounts exist (no rent payable), read at HEAD. */
const TOKEN_STATE_EXISTING = X.planTriangularPayerTokenAccounts({
  payer: PAYER,
  mintA: JITOSOL_MINT,
  mintB: MSOL_MINT,
  snapshots: [tokenAcct(S.WSOL_MINT, 0n), tokenAcct(JITOSOL_MINT, 100_000n), tokenAcct(MSOL_MINT, 100_000n), mintAcct(), mintAcct()],
  // #729 round 3: existence is proven at `confirmed` (same accounts here).
  confirmedSnapshots: [tokenAcct(S.WSOL_MINT, 0n), tokenAcct(JITOSOL_MINT, 100_000n), tokenAcct(MSOL_MINT, 100_000n)],
  contextSlot: HEAD,
});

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
      tokenProgram: S.SPL_TOKEN_PROGRAM_ID,
    },
  };
}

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
    SOL_JITO_PRODUCER_MAX_BORROW_LAMPORTS: (50n * SOL).toString(), // #766 round 3: the 50 SOL live-producer cap binds 3-hop too
    SOL_JITO_PRODUCER_BORROW_STEP_LAMPORTS: SOL.toString(),
    ...extra,
  };
}

/** Fake Jupiter v6 supporting realistic 3-hop (WSOL -> JitoSOL -> mSOL -> WSOL) & 2-hop quotes + byte-exact `global:route`. */
function makeFakeJupiter({
  dislocationBp = 150n,
  twoHopEdgeBp = 60n,
  includeAlt = true,
  extraAccountsPerLeg = 0,
  injectDriftLegIndex = -1,
  injectDsolLegIndex = -1,
  injectRogueCleanup = false,
  injectRogueSetup = false,
  injectRogueDestAta = false,
  quotes = [],
  swapBodies = [],
} = {}) {
  const ro = (pubkey) => ({ pubkey, isSigner: false, isWritable: false });
  const rw = (pubkey) => ({ pubkey, isSigner: false, isWritable: true });
  let swapCall = 0;

  function poolAndExtras(inMint, outMint) {
    if (inMint === S.WSOL_MINT && outMint === JITOSOL_MINT) {
      return { pool: ADDR.orcaJito, label: "Whirlpool", extras: [rw(ADDR.v1a), rw(ADDR.v1b), ro(ADDR.t1a)] };
    }
    if (inMint === JITOSOL_MINT && outMint === MSOL_MINT) {
      return { pool: ADDR.crossJitoMsol, label: "Whirlpool", extras: [rw(ADDR.v2a), rw(ADDR.v2b), ro(ADDR.t2a)] };
    }
    if (inMint === MSOL_MINT && outMint === S.WSOL_MINT) {
      return { pool: ADDR.rayMsol, label: "Raydium CLMM", extras: [rw(ADDR.v3a), rw(ADDR.v3b), ro(ADDR.t3a)] };
    }
    // 2-hop return leg JitoSOL -> WSOL
    return { pool: ADDR.orcaJito, label: "Sanctum Infinity", extras: [rw(ADDR.v1a), rw(ADDR.v1b), ro(ADDR.t1a)] };
  }

  return {
    quote(q) {
      const amount = BigInt(q.amount);
      const slip = BigInt(q.slippageBps);
      let out;
      if (q.inputMint === S.WSOL_MINT && q.outputMint === JITOSOL_MINT) {
        out = (amount * SOL * 9_996n) / (NAV_JITO * 10_000n);
      } else if (q.inputMint === JITOSOL_MINT && q.outputMint === MSOL_MINT) {
        out = (amount * NAV_JITO * (10_000n + dislocationBp)) / (NAV_MSOL * 10_000n);
      } else if (q.inputMint === MSOL_MINT && q.outputMint === S.WSOL_MINT) {
        out = (amount * NAV_MSOL * 9_996n) / (SOL * 10_000n);
      } else if (q.inputMint === JITOSOL_MINT && q.outputMint === S.WSOL_MINT) {
        out = (amount * NAV_JITO * (10_000n + twoHopEdgeBp)) / (SOL * 10_000n);
      } else {
        out = amount;
      }
      const meta = poolAndExtras(q.inputMint, q.outputMint);
      const legIdx = quotes.length % 3;
      const ammKey = legIdx === injectDriftLegIndex ? DRIFT_PROGRAM_ID : meta.pool;
      const routePlan =
        legIdx === injectDsolLegIndex
          ? [
              { swapInfo: { ammKey, label: meta.label, inputMint: q.inputMint, outputMint: DRIFT_DSOL_MINT }, percent: 100 },
              { swapInfo: { ammKey, label: meta.label, inputMint: DRIFT_DSOL_MINT, outputMint: q.outputMint }, percent: 100 },
            ]
          : [{ swapInfo: { ammKey, label: meta.label, inputMint: q.inputMint, outputMint: q.outputMint }, percent: 100 }];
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
        routePlan,
      };
      quotes.push(r);
      return r;
    },
    swapInstructions(body) {
      swapBodies.push(body);
      const q = body.quoteResponse;
      const idx = swapCall++;
      const tail = Buffer.alloc(19);
      tail.writeBigUInt64LE(BigInt(q.inAmount), 0);
      tail.writeBigUInt64LE(BigInt(q.outAmount), 8);
      tail.writeUInt16LE(q.slippageBps, 16);
      const ata = (mint) => S.getAssociatedTokenAddress({ owner: PAYER, mint });
      const meta = poolAndExtras(q.inputMint, q.outputMint);
      const extraJunk = Array.from({ length: extraAccountsPerLeg }, (_, j) => ro(pubkeyFor(`w68-3hop-junk-${idx}-${j}`)));
      const accounts = [
        ro(S.SPL_TOKEN_PROGRAM_ID),
        { pubkey: PAYER, isSigner: true, isWritable: false },
        rw(ata(q.inputMint)),
        rw(injectRogueDestAta && idx === 1 ? pubkeyFor("w68-3hop-thief-ata") : ata(q.outputMint)),
        ro(S.JUPITER_V6_PROGRAM_ID),
        ro(q.outputMint),
        ro(S.JUPITER_V6_PROGRAM_ID),
        ro(ADDR.eventAuth),
        ro(S.JUPITER_V6_PROGRAM_ID),
        rw(q.routePlan[0].swapInfo.ammKey),
        ...meta.extras,
        ...extraJunk,
      ];
      const data = Buffer.concat([S.anchorDiscriminator("route"), Buffer.from([1, 0, 0, 0, 17, 1, 100, 0, 1]), tail]).toString("base64");
      const setupInstructions = injectRogueSetup
        ? [
            {
              programId: S.SYSTEM_PROGRAM_ID,
              accounts: [{ pubkey: PAYER, isSigner: true, isWritable: true }, rw(WSOL_ATA)],
              data: S.systemTransferIx({ from: PAYER, to: WSOL_ATA, lamports: SOL }).data.toString("base64"),
            },
          ]
        : [];
      const cleanup = injectRogueCleanup
        ? {
            programId: S.SPL_TOKEN_PROGRAM_ID,
            accounts: [rw(WSOL_ATA), rw(PAYER), { pubkey: PAYER, isSigner: true, isWritable: false }],
            data: Buffer.from([9]).toString("base64"),
          }
        : null;
      return {
        setupInstructions,
        swapInstruction: { programId: S.JUPITER_V6_PROGRAM_ID, accounts, data },
        ...(cleanup ? { cleanupInstruction: cleanup } : {}),
        addressLookupTableAddresses: includeAlt ? [ADDR.altKey] : [],
      };
    },
  };
}

/** Realistic fake Solana mainnet wired with ALT, KLend fee accounting, and exact 3-hop/2-hop balance updates. */
function makeMainnet({
  jupiter,
  quotes,
  flashFeeBps = 1n,
  payerLamports = 12n * SOL,
  simWsolProfitOverride = null,
  simExtraPayerDrop = 0n,
  simJitoDrain = 0n,
  onSendBundle = null,
  altAddresses = ALT_ADDRESSES,
  existingAtas = true,
} = {}) {
  const net = createFakeSolanaNetwork({
    slot: HEAD,
    jupiter,
    onSendBundle,
    simulate: (ctx) => {
      const ixs = ctx.tx.message.compiledInstructions;
      const staticKeys = ctx.tx.message.staticAccountKeys;
      const cuLimitIx = ixs[0];
      const cuPriceIx = ixs[1];
      const cuLimit = BigInt(cuLimitIx.data.readUInt32LE(1));
      const cuPrice = cuPriceIx.data.readBigUInt64LE(1);
      const txFee = X.BASE_SIGNATURE_FEE_LAMPORTS + (cuLimit * cuPrice + 999_999n) / 1_000_000n;
      const tipPaid = ixs.at(-1).data.readBigUInt64LE(4);
      const klendBorrowIx = ixs.find((c) => staticKeys[c.programIdIndex] === S.KLEND_PROGRAM_ID);
      const borrow = klendBorrowIx.data.readBigUInt64LE(8);
      const flashFee = (borrow * flashFeeBps + 9_999n) / 10_000n;

      const swapCount = ixs.filter((c) => staticKeys[c.programIdIndex] === S.JUPITER_V6_PROGRAM_ID).length;
      // A 2-hop live-producer candidate is re-sized with parallel quotes (W68 #766), so its legs are matched by the borrowed
      // amount (leg 1 in = borrow, leg 2 in = leg 1's minimum out), not taken as the last two quotes.
      let legQuotes = quotes.slice(-swapCount);
      if (swapCount === 2) {
        const leg1 = quotes.findLast((q) => q.inputMint === S.WSOL_MINT && q.inAmount === String(borrow));
        const leg2 = leg1 && quotes.findLast((q) => q.inputMint === leg1.outputMint && q.inAmount === leg1.otherAmountThreshold);
        if (leg1 && leg2) legQuotes = [leg1, leg2];
      }
      const finalQuote = legQuotes.at(-1);
      const wsolGain = simWsolProfitOverride !== null ? simWsolProfitOverride : BigInt(finalQuote.outAmount) - borrow - flashFee;

      // The idempotent creates debit the payer the rent shortfall of every watched token account not initialized yet.
      let rentPaid = 0n;
      for (const ata of [WSOL_ATA, JITO_ATA, MSOL_ATA]) {
        if (!ctx.pre.has(ata) || isTokenAcct(ctx.pre.get(ata))) continue;
        rentPaid += RENT - (ctx.pre.get(ata)?.lamports ?? 0n);
      }
      const post = new Map(ctx.pre);
      post.set(PAYER, { ...ctx.pre.get(PAYER), lamports: ctx.pre.get(PAYER).lamports - tipPaid - txFee - rentPaid - simExtraPayerDrop });
      post.set(WSOL_ATA, tokenAcct(S.WSOL_MINT, amountOf(ctx.pre.get(WSOL_ATA)) + wsolGain));
      if (ctx.pre.has(JITO_ATA) && legQuotes.length >= 2) {
        const preJito = amountOf(ctx.pre.get(JITO_ATA));
        const dustA = BigInt(legQuotes[0].outAmount) - BigInt(legQuotes[1].inAmount);
        const postJito = simJitoDrain > 0n ? preJito - simJitoDrain : preJito + dustA;
        post.set(JITO_ATA, tokenAcct(JITOSOL_MINT, postJito));
      }
      if (ctx.pre.has(MSOL_ATA) && legQuotes.length >= 3) {
        const dustB = BigInt(legQuotes[1].outAmount) - BigInt(legQuotes[2].inAmount);
        post.set(MSOL_ATA, tokenAcct(MSOL_MINT, amountOf(ctx.pre.get(MSOL_ATA)) + dustB));
      }
      return { post, unitsConsumed: swapCount === 3 ? 680_000 : 320_000 };
    },
  });
  net.setAccount(PAYER, { lamports: payerLamports });
  if (existingAtas) {
    net.setAccount(WSOL_ATA, tokenAcct(S.WSOL_MINT, 0n)); // ZERO principal!
    net.setAccount(JITO_ATA, tokenAcct(JITOSOL_MINT, 100_000n));
    net.setAccount(MSOL_ATA, tokenAcct(MSOL_MINT, 100_000n));
  }
  net.setAccount(JITOSOL_MINT, mintAcct());
  net.setAccount(MSOL_MINT, mintAcct());
  net.setAccount(ADDR.altKey, { lamports: 1n, owner: ALT_PROGRAM, data: lookupTableData(altAddresses) });
  return net;
}

/** Produce one real 3-hop opportunity from `live_opportunity_producer.mjs`. */
function produceWhale3Hop(doc = whaleSnapshot({ asOfMs: 50_000 }), envExtra = {}) {
  const cfg = P.loadProducerConfig({
    SOL_JITO_PRODUCER_MAX_BORROW_LAMPORTS: (50n * SOL).toString(), // #766 round 3: the 50 SOL live-producer cap binds 3-hop too
    SOL_JITO_PRODUCER_BORROW_STEP_LAMPORTS: SOL.toString(),
    ...envExtra,
  });
  const res = P.produceFromSnapshot({
    doc,
    headSlot: HEAD,
    config: cfg,
    jitoConfig: { minProfitLamports: 50_000n, microLamportsPerCu: 25_000n, lstSlippageBufferBp: 8n },
  });
  assert.equal(res.ok, true, res.reason);
  assert.ok(res.triangularOpportunities.length >= 1, "expected at least 1 3-hop opportunity");
  return res.triangularOpportunities[0];
}

// =============================================================================
// 1. End-to-End Real-Money Proof: Armed --once Whale 3-Hop Dislocation -> LANDED
// =============================================================================

test("W68 3-hop E2E: armed --once whale dislocation -> KLend borrow + 3 verified Jupiter legs + repay + tip -> v0 <= 1232B -> sigVerify -> guard -> journal BEFORE sendBundle -> LANDED", async (t) => {
  const stateDir = tmp(t, "w68-e2e-state-");
  const lockDir = tmp(t, "w68-e2e-lock-");
  const journalDir = path.join(stateDir, "live_journal");
  const nowMs = Date.now();
  const quotes = [];
  const swapBodies = [];
  let journalAtSend = null;

  const jupiter = makeFakeJupiter({ dislocationBp: 150n, quotes, swapBodies });
  const net = makeMainnet({
    jupiter,
    quotes,
    flashFeeBps: 1n,
    onSendBundle: (rec) => {
      const file = path.join(journalDir, `${rec.sigs[0]}.json`);
      assert.equal(fs.existsSync(file), true, "durable journal file MUST exist on disk BEFORE sendBundle");
      journalAtSend = JSON.parse(fs.readFileSync(file, "utf8"));
    },
  });

  const doc = whaleSnapshot({ dislocationBp: 150n, asOfMs: nowMs });
  const res = await solMain(["--once", "--state-dir", stateDir], armedEnv(), {
    fetchImpl: net.fetch,
    signerLockDir: lockDir,
    haltPaths: [],
    poolSnapshotSource: P.createStaticPoolSnapshotSource(doc),
    nowFn: () => nowMs,
    loadKernels: async () => ({}),
    stdout: () => {},
    stderr: () => {},
  });
  process.exitCode = 0;

  assert.equal(res.ok, true, res.error ?? "solMain failed");
  assert.equal(res.status.mode, "LIVE_ARMED_ATOMIC");
  assert.equal(res.status.liveArmed, true);
  assert.equal(res.status.live.liveTriangularEnabled, true);
  assert.equal(res.status.broadcastsAttempted, 1);
  assert.equal(res.status.liveProducer.triangularThisCycle, 3);
  assert.equal(res.status.liveProducer.triangularLiveEnabled, true);
  assert.equal(res.status.liveProducer.triangularSubmittedThisCycle, 1);
  assert.equal(net.calls.sentBundles.length, 1, "strictly 1 Jito bundle sent");

  // Durable pre-send journal was fsynced + renamed as SIGNED_PRE_SEND BEFORE sendBundle fired.
  assert.equal(journalAtSend?.state, "SIGNED_PRE_SEND");
  const txSignature = res.liveCycle.results[0].txSignature;
  assert.equal(journalAtSend.txSignature, txSignature);
  assert.equal(res.liveCycle.results[0].status, "SENT");
  assert.equal(res.liveCycle.results[0].kind, P.TRIANGULAR_KIND);

  // Inspect the ACTUAL signed wire v0 transaction sent to Jito Block Engine!
  const sentBase64 = net.calls.sentBundles[0].txs[0];
  const decoded = S.decodeV0Transaction(sentBase64);
  assert.ok(decoded.byteLength <= S.SOLANA_MAX_TX_BYTES, `v0 tx ${decoded.byteLength} bytes > 1232`);
  assert.ok(decoded.message.addressTableLookups.length >= 1, "ALT compression active");

  // Ed25519 signature verifies cryptographically.
  const verified = S.verifySignedV0Transaction(sentBase64);
  assert.equal(verified.ok, true, verified.reason);
  assert.equal(verified.txSignature, txSignature);
  assert.equal(verified.payer, PAYER);

  // Exact instruction layout: [CU_limit, CU_price, KLend_borrow, 3x Jupiter_route, KLend_repay, Jito_tip]. All three payer
  // token accounts exist at `confirmed`, so no ATA create is signed (#729 round 3: a create is emitted only for an
  // account proven absent, and its rent is then charged).
  const ixs = decoded.message.compiledInstructions;
  const progs = ixs.map((c) => decoded.message.staticAccountKeys[c.programIdIndex]);
  assert.deepEqual(progs, [
    S.COMPUTE_BUDGET_PROGRAM_ID,
    S.COMPUTE_BUDGET_PROGRAM_ID,
    S.KLEND_PROGRAM_ID,
    S.JUPITER_V6_PROGRAM_ID,
    S.JUPITER_V6_PROGRAM_ID,
    S.JUPITER_V6_PROGRAM_ID,
    S.KLEND_PROGRAM_ID,
    S.SYSTEM_PROGRAM_ID,
  ]);
  // Verify exact borrowInstructionIndex in KLend flash_repay points directly at KLend flash_borrow (index 2)!
  const borrowIdx = progs.indexOf(S.KLEND_PROGRAM_ID);
  const repayIdx = progs.lastIndexOf(S.KLEND_PROGRAM_ID);
  assert.equal(borrowIdx, 2);
  assert.equal(repayIdx, 6);
  assert.equal(ixs[repayIdx].data[16], borrowIdx, "KLend flash_repay borrowInstructionIndex MUST equal borrow IX index");
  assert.equal(ixs[borrowIdx].data.readBigUInt64LE(8), ixs[repayIdx].data.readBigUInt64LE(8), "borrow & repay amounts match");

  // All 3 Jupiter swap-instructions calls used wrapAndUnwrapSol=false & useSharedAccounts=false (byte-exact route).
  assert.equal(swapBodies.length, 3);
  for (const b of swapBodies) {
    assert.equal(b.wrapAndUnwrapSol, false);
    assert.equal(b.useSharedAccounts, false);
  }

  // simulateTransaction ran with sigVerify:true and replaceRecentBlockhash:false.
  const simCall = net.calls.rpc.find((c) => c.method === "simulateTransaction");
  assert.equal(simCall.params[1].sigVerify, true);
  assert.equal(simCall.params[1].replaceRecentBlockhash, false);

  // Guard recorded exact positive WSOL profit with zero principal.
  const onDiskJournal = JSON.parse(fs.readFileSync(path.join(journalDir, `${txSignature}.json`), "utf8"));
  assert.equal(onDiskJournal.state, "SENT");
  assert.ok(BigInt(onDiskJournal.meta.guard.wsolDelta) > 0n, "positive WSOL gain");
  assert.ok(BigInt(onDiskJournal.meta.guard.netLamports) >= 50_000n, "net profit above floor");

  // Reconcile to LANDED via lookup-first getSignatureStatuses (confirmed) in a fresh runtime over the same journal.
  net.land(txSignature, { confirmationStatus: "confirmed" });
  const rt2 = await X.createSolLiveRuntime({
    env: armedEnv(),
    cfg: loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir }),
    fetchImpl: net.fetch,
    signerLockDir: lockDir,
    haltPaths: [],
    nowFn: () => nowMs,
  });
  t.after(() => rt2.release());
  const rec = await rt2.executor.reconcile();
  assert.equal(rec.landed, 1);
  assert.equal(rt2.journal.get(txSignature).state, "LANDED");
  assert.equal(net.calls.sentBundles.length, 1, "reconcile never resends");
});

// =============================================================================
// 2. Default Flag Off (SOL_JITO_LIVE_TRIANGULAR=0 / unset) & Never Self-Arms
// =============================================================================

test("W68 3-hop flag safety: default off (0/unset) keeps 3-hop shadow-only & 2-hop unchanged; SOL_JITO_LIVE_ARMED=0 + TRIANGULAR=1 never arms", async (t) => {
  const nowMs = Date.now();
  // 2a. Armed with SOL_JITO_LIVE_TRIANGULAR unset or "0" on a whale 3-hop-only snapshot -> 0 bundles sent.
  for (const flagVal of [undefined, "0"]) {
    const dir = tmp(t, "w68-flag-off-");
    const quotes = [];
    const net = makeMainnet({ jupiter: makeFakeJupiter({ quotes }), quotes });
    const env = armedEnv();
    if (flagVal === undefined) delete env.SOL_JITO_LIVE_TRIANGULAR;
    else env.SOL_JITO_LIVE_TRIANGULAR = flagVal;
    const res = await solMain(["--once", "--state-dir", dir], env, {
      fetchImpl: net.fetch,
      signerLockDir: tmp(t),
      haltPaths: [],
      poolSnapshotSource: P.createStaticPoolSnapshotSource(whaleSnapshot({ dislocationBp: 150n, asOfMs: nowMs })),
      nowFn: () => nowMs,
      loadKernels: async () => ({}),
      stdout: () => {},
      stderr: () => {},
    });
    process.exitCode = 0;
    assert.equal(res.ok, true);
    assert.equal(res.status.liveProducer.triangularThisCycle, 3);
    assert.equal(res.status.liveProducer.triangularLiveEnabled, false);
    assert.equal(res.status.liveProducer.triangularSubmittedThisCycle, 0);
    assert.equal(net.calls.sentBundles.length, 0, `flag=${flagVal}: 0 bundles sent for 3-hop`);
  }

  // 2b. Armed with SOL_JITO_LIVE_TRIANGULAR=0 on a snapshot with BOTH 2-hop and 3-hop -> ONLY 2-hop executes!
  {
    const dir = tmp(t, "w68-2hop-unchanged-");
    const quotes = [];
    const net = makeMainnet({ jupiter: makeFakeJupiter({ dislocationBp: 150n, twoHopEdgeBp: 100n, quotes }), quotes });
    const doc = whaleSnapshot({ dislocationBp: 150n, twoHopDiscountPx: 1_150_000_000n, asOfMs: nowMs });
    const res = await solMain(["--once", "--state-dir", dir], armedEnv({ SOL_JITO_LIVE_TRIANGULAR: "0" }), {
      fetchImpl: net.fetch,
      signerLockDir: tmp(t),
      haltPaths: [],
      poolSnapshotSource: P.createStaticPoolSnapshotSource(doc),
      nowFn: () => nowMs,
      loadKernels: async () => ({}),
      stdout: () => {},
      stderr: () => {},
    });
    process.exitCode = 0;
    assert.equal(res.ok, true);
    assert.equal(res.status.liveProducer.triangularLiveEnabled, false);
    assert.equal(res.status.liveProducer.triangularSubmittedThisCycle, 0);
    assert.equal(net.calls.sentBundles.length, 1, `2-hop still executes unchanged: ${JSON.stringify(res.liveCycle?.results ?? res.liveCycle, (k, v) => (typeof v === "bigint" ? String(v) : v))}`);
    assert.equal(res.liveCycle.results[0].kind, "SOL_LST_CLMM_ARB");
    const decoded = S.decodeV0Transaction(net.calls.sentBundles[0].txs[0]);
    const swapCount = decoded.message.compiledInstructions.filter(
      (c) => decoded.message.staticAccountKeys[c.programIdIndex] === S.JUPITER_V6_PROGRAM_ID,
    ).length;
    assert.equal(swapCount, 2, "2-hop tx carries exactly 2 Jupiter swap legs");
  }

  // 2c. Disarmed (SOL_JITO_LIVE_ARMED=0) + SOL_JITO_LIVE_TRIANGULAR=1 NEVER arms anything by itself!
  {
    const dir = tmp(t, "w68-never-self-arms-");
    const disarmedRes = await solMain(["--sample", "--state-dir", dir], { SOL_JITO_LIVE_ARMED: "0", SOL_JITO_LIVE_TRIANGULAR: "1" }, {
      stdout: () => {},
      stderr: () => {},
    });
    process.exitCode = 0;
    assert.equal(disarmedRes.ok, true);
    assert.equal(disarmedRes.status.mode, "DISARMED_DRY_RUN_ONLY");
    assert.equal(disarmedRes.status.liveArmed, false);
    assert.equal(disarmedRes.status.broadcastsAttempted, 0);
  }
});

// =============================================================================
// 3. Joint Ranking Proof: 3-Hop (5.0 SOL net) Beats 2-Hop (0.5 SOL net), 1 Bundle
// =============================================================================

test("W68 3-hop ranking: when both 2-hop (0.5 SOL net) and 3-hop (5.0 SOL net) exist, 3-hop wins and strictly 1 bundle is sent", async (t) => {
  const dir = tmp(t, "w68-rank-");
  const nowMs = Date.now();
  const quotes = [];
  const net = makeMainnet({ jupiter: makeFakeJupiter({ dislocationBp: 150n, twoHopEdgeBp: 100n, quotes }), quotes });

  const doc = whaleSnapshot({ dislocationBp: 150n, asOfMs: nowMs });
  const triCand = { ...produceWhale3Hop(doc), netProfitLamports: 5n * SOL };
  const twoHopCand = {
    kind: "SOL_LST_CLMM_ARB",
    opportunityId: "two-hop-05-sol",
    executable: true,
    lstSymbol: "JitoSOL",
    lstMint: JITOSOL_MINT,
    dexVenue: "orca_whirlpool",
    direction: "CLMM_BUY_LST_SANCTUM_UNSTAKE",
    borrowSolLamports: 100n * SOL,
    netProfitLamports: SOL / 2n, // 0.5 SOL
    jito: { optimalTipLamports: 100_000n },
  };

  const feeReader = async () => ({ flashLoanFeeSf: ONE_BP_SF, source: "live_pool_snapshot" });
  const rt = await X.createSolLiveRuntime({
    env: armedEnv(),
    cfg: loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: dir }),
    fetchImpl: net.fetch,
    signerLockDir: tmp(t),
    haltPaths: [],
    klendFlashFeeReader: feeReader,
    nowFn: () => nowMs,
  });
  t.after(() => rt.release());

  // Pass 2-hop FIRST in input array to prove ranking by exact BigInt netProfitLamports selects 3-hop!
  const cycle = await rt.runCycle({
    candidates: [twoHopCand, triCand],
    jitoConfig: { currentSlot: HEAD, maxSlotLag: 10n, minProfitLamports: 50_000n, microLamportsPerCu: 25_000n },
  });
  assert.equal(cycle.submitted, 1);
  assert.equal(cycle.results.length, 1);
  assert.equal(cycle.results[0].id, triCand.opportunityId);
  assert.equal(cycle.results[0].kind, P.TRIANGULAR_KIND);
  assert.equal(cycle.results[0].status, "SENT");
  assert.equal(net.calls.sentBundles.length, 1, "strictly 1 bundle sent (no double submit)");
  const decoded = S.decodeV0Transaction(net.calls.sentBundles[0].txs[0]);
  const swapCount = decoded.message.compiledInstructions.filter(
    (c) => decoded.message.staticAccountKeys[c.programIdIndex] === S.JUPITER_V6_PROGRAM_ID,
  ).length;
  assert.equal(swapCount, 3, "winning bundle is the 3-hop triangular tx");

  // Also prove end-to-end through solMain(--once) when a single snapshot produces BOTH a 2-hop and a higher-net 3-hop!
  const runnerDir = tmp(t, "w68-rank-runner-");
  const qBoth = [];
  const netBoth = makeMainnet({ jupiter: makeFakeJupiter({ dislocationBp: 150n, twoHopEdgeBp: 100n, quotes: qBoth }), quotes: qBoth });
  const bothDoc = whaleSnapshot({ dislocationBp: 150n, twoHopDiscountPx: 1_150_000_000n, asOfMs: nowMs });
  const rBoth = await solMain(["--once", "--state-dir", runnerDir], armedEnv(), {
    fetchImpl: netBoth.fetch,
    signerLockDir: tmp(t),
    haltPaths: [],
    poolSnapshotSource: P.createStaticPoolSnapshotSource(bothDoc),
    nowFn: () => nowMs,
    loadKernels: async () => ({}),
    stdout: () => {},
    stderr: () => {},
  });
  process.exitCode = 0;
  assert.equal(rBoth.ok, true);
  assert.ok(rBoth.status.liveProducer.producedThisCycle >= 1, "2-hop candidate produced");
  assert.ok(rBoth.status.liveProducer.triangularThisCycle >= 1, "3-hop candidate produced");
  assert.equal(rBoth.status.liveProducer.triangularLiveEnabled, true);
  assert.equal(rBoth.status.liveProducer.triangularSubmittedThisCycle, 1, "higher-net 3-hop won over 2-hop");
  assert.equal(netBoth.calls.sentBundles.length, 1, "strictly 1 bundle sent via runner");
  assert.equal(rBoth.liveCycle.results[0].kind, P.TRIANGULAR_KIND);
});

// =============================================================================
// 4. Adversarial Fail-Closed Proofs (Hard Line 5, Stale Fee, Index, Guard, Size, CU, Flag)
// =============================================================================

test("W68 3-hop fail-closed: Drift / dSOL in leg 2, Jupiter quote, ALT, or pre-sign is refused BEFORE signing/sending", async (t) => {
  const baseTri = produceWhale3Hop();
  const feeReader = async () => ({ flashLoanFeeSf: ONE_BP_SF });
  const quotes = [];
  const cleanJup = X.createJupiterSwapClient({ baseUrl: FAKE_JUPITER_BASE, fetchImpl: makeMainnet({ jupiter: makeFakeJupiter({ quotes }), quotes }).fetch });
  const baseArgs = {
    payer: PAYER,
    tipAccount: TIP,
    jupiterClient: cleanJup,
    klendWsol: klendConfig(),
    klendFlashFeeReader: feeReader,
    cfg: { currentSlot: HEAD, maxSlotLag: 10n, flashFeeBps: "1", minProfitLamports: 50_000n },
    addressLookupTables: [{ key: ADDR.altKey, addresses: [...ALT_ADDRESSES] }],
    payerTokenState: TOKEN_STATE_EXISTING,
  };

  // 4a. dSOL in leg 2 (intake): refused BEFORE any Jupiter/RPC call!
  const dsolLeg2 = structuredClone(baseTri);
  dsolLeg2.route[1].tokenOut = "dSOL";
  dsolLeg2.route[2].tokenIn = "dSOL";
  dsolLeg2.tokens = ["WSOL", "JitoSOL", "dSOL", "WSOL"];
  await assert.rejects(() => X.buildTriangularFlashArbInstructions({ ...baseArgs, opportunity: dsolLeg2 }), { code: "BLOCKED_PROTOCOL_DRIFT" });
  assert.equal(quotes.length, 0, "refused before any Jupiter call");

  // 4b. Drift program ID as leg 2 pool (intake): refused BEFORE any Jupiter/RPC call!
  const driftLeg2 = structuredClone(baseTri);
  driftLeg2.route[1].pool = DRIFT_PROGRAM_ID;
  await assert.rejects(() => X.buildTriangularFlashArbInstructions({ ...baseArgs, opportunity: driftLeg2 }), { code: "BLOCKED_PROTOCOL_DRIFT" });
  assert.equal(quotes.length, 0, "refused before any Jupiter call");

  // 4c. Drift injected inside Jupiter quote response for leg 2!
  const qDrift = [];
  const netDrift = makeMainnet({ jupiter: makeFakeJupiter({ injectDriftLegIndex: 1, quotes: qDrift }), quotes: qDrift });
  const jupDrift = X.createJupiterSwapClient({ baseUrl: FAKE_JUPITER_BASE, fetchImpl: netDrift.fetch });
  await assert.rejects(() => X.buildTriangularFlashArbInstructions({ ...baseArgs, opportunity: baseTri, jupiterClient: jupDrift }), {
    code: "BLOCKED_PROTOCOL_DRIFT",
  });

  // 4d. dSOL injected inside Jupiter quote response for leg 2!
  const qDsol = [];
  const netDsol = makeMainnet({ jupiter: makeFakeJupiter({ injectDsolLegIndex: 1, quotes: qDsol }), quotes: qDsol });
  const jupDsol = X.createJupiterSwapClient({ baseUrl: FAKE_JUPITER_BASE, fetchImpl: netDsol.fetch });
  await assert.rejects(() => X.buildTriangularFlashArbInstructions({ ...baseArgs, opportunity: baseTri, jupiterClient: jupDsol }), {
    code: "BLOCKED_PROTOCOL_DRIFT",
  });

  // 4e. dSOL smuggled as an unreferenced entry inside an Address Lookup Table!
  await assert.rejects(
    () =>
      X.buildTriangularFlashArbInstructions({
        ...baseArgs,
        opportunity: baseTri,
        addressLookupTables: [{ key: ADDR.altKey, addresses: [...ALT_ADDRESSES, DRIFT_DSOL_MINT] }],
      }),
    { code: "BLOCKED_PROTOCOL_DRIFT" },
  );

  // 4f. Pre-sign signer Hard Line 5 check blocks dSOL in an unreferenced ALT entry or instruction data!
  assert.throws(
    () => S.assertNoDrift({ instructions: [], addressLookupTables: [{ key: ADDR.altKey, addresses: [DRIFT_DSOL_MINT] }] }),
    (e) => e.code === "BLOCKED_PROTOCOL_DRIFT",
  );
  assert.throws(
    () =>
      S.assertNoDrift({
        instructions: [{ programId: S.JUPITER_V6_PROGRAM_ID, keys: [], data: S.decodePubkey(DRIFT_DSOL_MINT) }],
      }),
    (e) => e.code === "BLOCKED_PROTOCOL_DRIFT",
  );

  // 4g. Rogue cleanup, rogue setup (SOL wrap drain), and rogue destination ATA redirect -> all refused!
  const qClean = [];
  const netClean = makeMainnet({ jupiter: makeFakeJupiter({ injectRogueCleanup: true, quotes: qClean }), quotes: qClean });
  const jupClean = X.createJupiterSwapClient({ baseUrl: FAKE_JUPITER_BASE, fetchImpl: netClean.fetch });
  await assert.rejects(() => X.buildTriangularFlashArbInstructions({ ...baseArgs, opportunity: baseTri, jupiterClient: jupClean }), {
    code: "UNEXPECTED_CLEANUP_INSTRUCTION",
  });
  const qSetup = [];
  const netSetup = makeMainnet({ jupiter: makeFakeJupiter({ injectRogueSetup: true, quotes: qSetup }), quotes: qSetup });
  const jupSetup = X.createJupiterSwapClient({ baseUrl: FAKE_JUPITER_BASE, fetchImpl: netSetup.fetch });
  await assert.rejects(() => X.buildTriangularFlashArbInstructions({ ...baseArgs, opportunity: baseTri, jupiterClient: jupSetup }), {
    code: "UNEXPECTED_SETUP_INSTRUCTION",
  });
  const qDest = [];
  const netDest = makeMainnet({ jupiter: makeFakeJupiter({ injectRogueDestAta: true, quotes: qDest }), quotes: qDest });
  const jupDest = X.createJupiterSwapClient({ baseUrl: FAKE_JUPITER_BASE, fetchImpl: netDest.fetch });
  await assert.rejects(() => X.buildTriangularFlashArbInstructions({ ...baseArgs, opportunity: baseTri, jupiterClient: jupDest }), {
    code: "SWAP_INSTRUCTION_REJECTED",
  });
});

test("W68 3-hop fail-closed: stale/missing/exceeded KLend fee reader, borrowInstructionIndex mismatch, CU > 1.4M, v0 > 1232B, ambiguous flag exit 2", async (t) => {
  const baseTri = produceWhale3Hop();
  const quotes = [];
  const net = makeMainnet({ jupiter: makeFakeJupiter({ quotes }), quotes });
  const jup = X.createJupiterSwapClient({ baseUrl: FAKE_JUPITER_BASE, fetchImpl: net.fetch });
  const cleanAlts = [{ key: ADDR.altKey, addresses: [...ALT_ADDRESSES] }];
  const goodFeeReader = async () => ({ flashLoanFeeSf: ONE_BP_SF });

  // 4h. Missing klendFlashFeeReader -> KLEND_FEE_READER_REQUIRED before any Jupiter call.
  await assert.rejects(
    () =>
      X.buildTriangularFlashArbInstructions({
        opportunity: baseTri,
        payer: PAYER,
        tipAccount: TIP,
        jupiterClient: jup,
        klendWsol: klendConfig(),
        klendFlashFeeReader: null,
        cfg: { currentSlot: HEAD, flashFeeBps: "1", minProfitLamports: 50_000n },
        addressLookupTables: cleanAlts,
      }),
    { code: "KLEND_FEE_READER_REQUIRED" },
  );
  assert.equal(quotes.length, 0);

  // 4i. Stale KLend fee reader -> SNAPSHOT_STALE before any Jupiter call.
  await assert.rejects(
    () =>
      X.buildTriangularFlashArbInstructions({
        opportunity: baseTri,
        payer: PAYER,
        tipAccount: TIP,
        jupiterClient: jup,
        klendWsol: klendConfig(),
        klendFlashFeeReader: async () => {
          throw new (await import("../../jito_bundle_broadcaster.mjs")).LiveExecutionRefusal("SNAPSHOT_STALE", "stale snapshot");
        },
        cfg: { currentSlot: HEAD, flashFeeBps: "1", minProfitLamports: 50_000n },
        addressLookupTables: cleanAlts,
      }),
    { code: "SNAPSHOT_STALE" },
  );
  assert.equal(quotes.length, 0);

  // 4j. On-chain KLend fee > configured flashFeeBps -> KLEND_FLASH_FEE_EXCEEDS_CONFIG; u64::MAX -> KLEND_FLASH_LOAN_DISABLED.
  await assert.rejects(
    () =>
      X.buildTriangularFlashArbInstructions({
        opportunity: baseTri,
        payer: PAYER,
        tipAccount: TIP,
        jupiterClient: jup,
        klendWsol: klendConfig(),
        klendFlashFeeReader: async () => ({ flashLoanFeeSf: THREE_BP_SF }),
        cfg: { currentSlot: HEAD, flashFeeBps: "1", minProfitLamports: 50_000n },
        addressLookupTables: cleanAlts,
      }),
    { code: "KLEND_FLASH_FEE_EXCEEDS_CONFIG" },
  );
  await assert.rejects(
    () =>
      X.buildTriangularFlashArbInstructions({
        opportunity: baseTri,
        payer: PAYER,
        tipAccount: TIP,
        jupiterClient: jup,
        klendWsol: klendConfig(),
        klendFlashFeeReader: async () => ({ flashLoanFeeSf: KAMINO_U64_MAX }),
        cfg: { currentSlot: HEAD, flashFeeBps: "1", minProfitLamports: 50_000n },
        addressLookupTables: cleanAlts,
      }),
    { code: "KLEND_FLASH_LOAN_DISABLED" },
  );

  // 4k. CU > 1,400,000 -> CU_LIMIT_EXCEEDED before any Jupiter call!
  const overCu = structuredClone(baseTri);
  overCu.computeUnits = SOL_MAX_TX_COMPUTE_UNITS + 1n;
  await assert.rejects(
    () =>
      X.buildTriangularFlashArbInstructions({
        opportunity: overCu,
        payer: PAYER,
        tipAccount: TIP,
        jupiterClient: jup,
        klendWsol: klendConfig(),
        klendFlashFeeReader: goodFeeReader,
        cfg: { currentSlot: HEAD, flashFeeBps: "1", minProfitLamports: 50_000n },
        addressLookupTables: cleanAlts,
      }),
    { code: "CU_LIMIT_EXCEEDED" },
  );

  // 4k-bis. Stale leg slot, non-closed cycle, same-pool self-loop, zero borrow -> refused before any Jupiter call!
  const staleLeg = structuredClone(baseTri);
  staleLeg.route[1].slot = HEAD - 50n;
  assert.equal(X.validateTriangularOpportunity(staleLeg, { currentSlot: HEAD, maxSlotLag: 10n }).code, "STALE_SLOT");
  const openCycle = structuredClone(baseTri);
  openCycle.route[2].tokenOut = "JitoSOL";
  openCycle.tokens = ["WSOL", "JitoSOL", "mSOL", "JitoSOL"];
  assert.equal(X.validateTriangularOpportunity(openCycle, { currentSlot: HEAD }).code, "TRIANGULAR_CYCLE_NOT_CLOSED");
  const selfLoop = structuredClone(baseTri);
  selfLoop.route[2].pool = selfLoop.route[1].pool;
  assert.equal(X.validateTriangularOpportunity(selfLoop, { currentSlot: HEAD }).code, "SAME_POOL_SELF_LOOP");
  const zeroBorrow = structuredClone(baseTri);
  zeroBorrow.borrowSolLamports = 0n;
  assert.equal(X.validateTriangularOpportunity(zeroBorrow, { currentSlot: HEAD }).code, "TRIANGULAR_BORROW_INVALID");

  // 4k-ter. GLOBAL_HALT blocks 3-hop execution BEFORE signing; SOL_JITO_KLEND_FEE_FROM_SNAPSHOT=0 refuses 3-hop (KLEND_FEE_READER_REQUIRED)!
  const haltDir = tmp(t, "w68-halt-");
  fs.writeFileSync(path.join(haltDir, "GLOBAL_HALT"), "");
  const qHalt = [];
  const netHalt = makeMainnet({ jupiter: makeFakeJupiter({ quotes: qHalt }), quotes: qHalt });
  const haltRes = await solMain(["--once", "--state-dir", tmp(t)], armedEnv(), {
    fetchImpl: netHalt.fetch,
    signerLockDir: tmp(t),
    haltPaths: [path.join(haltDir, "GLOBAL_HALT")],
    poolSnapshotSource: P.createStaticPoolSnapshotSource(whaleSnapshot({ asOfMs: Date.now() })),
    loadKernels: async () => ({}),
    stdout: () => {},
    stderr: () => {},
  });
  process.exitCode = 0;
  assert.equal(haltRes.exitCode, 2, "GLOBAL_HALT refuses armed preflight");
  assert.equal(netHalt.calls.sentBundles.length, 0);

  const qNoReader = [];
  const netNoReader = makeMainnet({ jupiter: makeFakeJupiter({ quotes: qNoReader }), quotes: qNoReader });
  const noReaderNow = Date.now();
  const noReaderRes = await solMain(["--once", "--state-dir", tmp(t)], armedEnv({ SOL_JITO_KLEND_FEE_FROM_SNAPSHOT: "0" }), {
    fetchImpl: netNoReader.fetch,
    signerLockDir: tmp(t),
    haltPaths: [],
    poolSnapshotSource: P.createStaticPoolSnapshotSource(whaleSnapshot({ asOfMs: noReaderNow })),
    nowFn: () => noReaderNow,
    loadKernels: async () => ({}),
    stdout: () => {},
    stderr: () => {},
  });
  process.exitCode = 0;
  assert.equal(noReaderRes.ok, true);
  assert.equal(noReaderRes.status.liveProducer.triangularSubmittedThisCycle, 0);
  assert.equal(netNoReader.calls.sentBundles.length, 0, "missing klendFlashFeeReader refuses 3-hop (0 bundles sent)");
  assert.equal(noReaderRes.liveCycle.results[0].reason, "KLEND_FEE_READER_REQUIRED");

  // 4l. borrowInstructionIndex mismatch -> FLASH_BORROW_INDEX_MISMATCH refused before signing!
  const built = await X.buildTriangularFlashArbInstructions({
    opportunity: baseTri,
    payer: PAYER,
    tipAccount: TIP,
    jupiterClient: jup,
    klendWsol: klendConfig(),
    klendFlashFeeReader: goodFeeReader,
    cfg: { currentSlot: HEAD, flashFeeBps: "1", minProfitLamports: 50_000n },
    addressLookupTables: cleanAlts,
    payerTokenState: TOKEN_STATE_EXISTING,
  });
  const tamperedIxs = built.instructions.map((ix, i) => {
    if (i !== built.repayInstructionIndex) return ix;
    const badData = Buffer.from(ix.data);
    badData[16] = built.borrowInstructionIndex - 1; // wrong borrowInstructionIndex!
    return { ...ix, data: badData };
  });
  assert.throws(
    () =>
      S.buildSignedV0Transaction({
        signer: SIGNER,
        instructions: tamperedIxs,
        recentBlockhash: net.state.blockhash,
        addressLookupTables: built.addressLookupTables,
        layout: "flash_arb",
        expectedTip: built.expectedTip,
      }),
    (e) => e.code === "FLASH_BORROW_INDEX_MISMATCH",
  );

  // 4m. Serialized v0 tx > 1,232 bytes -> TX_TOO_LARGE refused!
  const qBig = [];
  const netBig = makeMainnet({ jupiter: makeFakeJupiter({ includeAlt: false, extraAccountsPerLeg: 8, quotes: qBig }), quotes: qBig });
  const jupBig = X.createJupiterSwapClient({ baseUrl: FAKE_JUPITER_BASE, fetchImpl: netBig.fetch });
  await assert.rejects(
    () =>
      X.buildTriangularFlashArbInstructions({
        opportunity: baseTri,
        payer: PAYER,
        tipAccount: TIP,
        jupiterClient: jupBig,
        klendWsol: klendConfig(),
        klendFlashFeeReader: goodFeeReader,
        cfg: { currentSlot: HEAD, flashFeeBps: "1", minProfitLamports: 50_000n },
        payerTokenState: TOKEN_STATE_EXISTING,
      }),
    { code: "TX_TOO_LARGE" },
  );

  // 4n. Ambiguous SOL_JITO_LIVE_TRIANGULAR=yes -> exit 2 BEFORE any I/O!
  assert.throws(() => X.readLiveTriangularFlag({ SOL_JITO_LIVE_TRIANGULAR: "yes" }), LiveArmViolationError);
  const emptyDir = tmp(t, "w68-ambig-");
  for (const badEnv of [
    { SOL_JITO_LIVE_ARMED: "0", SOL_JITO_LIVE_TRIANGULAR: "yes" },
    { SOL_JITO_LIVE_ARMED: "1", SOL_JITO_LIVE_TRIANGULAR: "true" },
    { SOL_JITO_LIVE_ARMED: "1", SOL_JITO_LIVE_TRIANGULAR: "" },
  ]) {
    const r = await solMain(["--once", "--state-dir", emptyDir], badEnv, { stdout: () => {}, stderr: () => {} });
    assert.equal(r.exitCode, 2, JSON.stringify(badEnv));
    assert.equal(r.ok, false);
  }
  assert.equal(fs.readdirSync(emptyDir).length, 0, "ambiguous SOL_JITO_LIVE_TRIANGULAR writes zero files before exiting 2");
  process.exitCode = 0;
});

test("W68 3-hop fail-closed simulation guard: slippage below minProfit, excess payer SOL drop, or intermediate token drain -> 0 journals & 0 bundles", async (t) => {
  const nowMs = Date.now();
  const doc = whaleSnapshot({ dislocationBp: 150n, asOfMs: nowMs });
  const triCand = produceWhale3Hop(doc);
  const feeReader = async () => ({ flashLoanFeeSf: ONE_BP_SF });

  const cases = [
    { name: "slippage ate edge (< minProfit)", simOpts: { simWsolProfitOverride: 10_000n }, match: /WSOL_BELOW_MIN_PROFIT|NET_BELOW_MIN_PROFIT/ },
    { name: "payer SOL drop > tip + txFee", simOpts: { simExtraPayerDrop: 500_000n }, match: /PAYER_SOL_DROP_EXCEEDED/ },
    { name: "unauthorized intermediate JitoSOL drain", simOpts: { simJitoDrain: 50_000n }, match: /PAYER_TOKEN_DECREASE/ },
  ];

  for (const tc of cases) {
    const stateDir = tmp(t, "w68-guard-");
    const quotes = [];
    const net = makeMainnet({ jupiter: makeFakeJupiter({ dislocationBp: 150n, quotes }), quotes, ...tc.simOpts });
    const rt = await X.createSolLiveRuntime({
      env: armedEnv(),
      cfg: loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir }),
      fetchImpl: net.fetch,
      signerLockDir: tmp(t),
      haltPaths: [],
      klendFlashFeeReader: feeReader,
      nowFn: () => nowMs,
    });
    t.after(() => rt.release());
    const cycle = await rt.runCycle({
      candidates: [triCand],
      jitoConfig: { currentSlot: HEAD, maxSlotLag: 10n, minProfitLamports: 50_000n, microLamportsPerCu: 25_000n },
    });
    assert.equal(cycle.results[0].status, "REFUSED", tc.name);
    assert.equal(cycle.results[0].stage, "guard", tc.name);
    assert.match(cycle.results[0].reason, tc.match, tc.name);
    assert.equal(rt.journal.list().length, 0, `${tc.name}: refused BEFORE journaling`);
    assert.equal(net.calls.sentBundles.length, 0, `${tc.name}: 0 bundles sent`);
  }
});

test("W68 3-hop direct DEX legBuilders path: builds verified 3-leg Orca exact-in flash arb passing layout + profit floor + Ed25519 sign", async () => {
  const baseTri = produceWhale3Hop();
  const feeReader = async () => ({ flashLoanFeeSf: ONE_BP_SF });
  const orcaIx = ({ pool, src, dst, inAmt, minOut, vA, vB }) => {
    const args = Buffer.alloc(34);
    args.writeBigUInt64LE(inAmt, 0);
    args.writeBigUInt64LE(minOut, 8);
    args[32] = 1; // exact-in
    args[33] = 1; // aToB
    const keys = [S.SPL_TOKEN_PROGRAM_ID, PAYER, pool, src, vA, dst, vB].map((pubkey, i) => ({
      pubkey,
      isSigner: i === 1,
      isWritable: i >= 2,
    }));
    return { programId: S.ORCA_WHIRLPOOL_PROGRAM_ID, keys, data: Buffer.concat([S.anchorDiscriminator("swap"), args]) };
  };

  const legBuilder = ({ index, inputMint, outputMint, amountIn, requiredOutLamports }) => {
    const src = S.getAssociatedTokenAddress({ owner: PAYER, mint: inputMint });
    const dst = S.getAssociatedTokenAddress({ owner: PAYER, mint: outputMint });
    const pool = [ADDR.orcaJito, ADDR.crossJitoMsol, ADDR.rayMsol][index];
    const [vA, vB] = [[ADDR.v1a, ADDR.v1b], [ADDR.v2a, ADDR.v2b], [ADDR.v3a, ADDR.v3b]][index];
    const minOut = index === 2 ? requiredOutLamports + 1_000_000n : amountIn;
    return {
      swapInstruction: orcaIx({ pool, src, dst, inAmt: amountIn, minOut, vA, vB }),
      outAmount: minOut,
      minOutAmount: minOut,
    };
  };

  const built = await X.buildTriangularFlashArbInstructions({
    opportunity: baseTri,
    payer: PAYER,
    tipAccount: TIP,
    legBuilders: legBuilder,
    klendWsol: klendConfig(),
    klendFlashFeeReader: feeReader,
    cfg: { currentSlot: HEAD, maxSlotLag: 10n, flashFeeBps: "1", minProfitLamports: 50_000n },
    addressLookupTables: [{ key: ADDR.altKey, addresses: [...ALT_ADDRESSES] }],
    payerTokenState: TOKEN_STATE_EXISTING,
  });
  assert.ok(built.serializedBytes <= S.SOLANA_MAX_TX_BYTES);
  assert.equal(built.legs.length, 3);
  const signed = S.buildSignedV0Transaction({
    signer: SIGNER,
    instructions: built.instructions,
    recentBlockhash: pubkeyFor("w68-direct-bh"),
    addressLookupTables: built.addressLookupTables,
    layout: "flash_arb",
    expectedTip: built.expectedTip,
    labels: built.labels,
  });
  assert.equal(crypto.createHash("sha256").update(Buffer.from(signed.base64, "base64")).digest("hex"), "79a77c0f56dafee2333882aa5c731a864267131582fa0eeda7eccde5a42f4160");
  assert.equal(S.verifySignedV0Transaction(signed.base64).ok, true);
  assert.ok(signed.serializedBytes <= S.SOLANA_MAX_TX_BYTES);
});

// =============================================================================
// 5. Real Wall-Clock Latency Check: Local 3-Hop Build + Sign + Verify < 50 ms
// =============================================================================

test("W68 3-hop latency: local 3-hop build + Ed25519 sign + verify pipeline completes in < 50 ms", async () => {
  const baseTri = produceWhale3Hop();
  const quotes = [];
  const net = makeMainnet({ jupiter: makeFakeJupiter({ dislocationBp: 150n, quotes }), quotes });
  const jup = X.createJupiterSwapClient({ baseUrl: FAKE_JUPITER_BASE, fetchImpl: net.fetch });
  const feeReader = async () => ({ flashLoanFeeSf: ONE_BP_SF });
  const alts = [{ key: ADDR.altKey, addresses: [...ALT_ADDRESSES] }];

  // One warmup run (JIT + module caches), then measure exact wall-clock latency across the full build + sign + verify path.
  await X.buildTriangularFlashArbInstructions({
    opportunity: baseTri,
    payer: PAYER,
    tipAccount: TIP,
    jupiterClient: jup,
    klendWsol: klendConfig(),
    klendFlashFeeReader: feeReader,
    cfg: { currentSlot: HEAD, maxSlotLag: 10n, flashFeeBps: "1", minProfitLamports: 50_000n },
    recentBlockhash: net.state.blockhash,
    addressLookupTables: alts,
    payerTokenState: TOKEN_STATE_EXISTING,
  });

  const t0 = process.hrtime.bigint();
  const built = await X.buildTriangularFlashArbInstructions({
    opportunity: baseTri,
    payer: PAYER,
    tipAccount: TIP,
    jupiterClient: jup,
    klendWsol: klendConfig(),
    klendFlashFeeReader: feeReader,
    cfg: { currentSlot: HEAD, maxSlotLag: 10n, flashFeeBps: "1", minProfitLamports: 50_000n },
    recentBlockhash: net.state.blockhash,
    addressLookupTables: alts,
    payerTokenState: TOKEN_STATE_EXISTING,
  });
  const signed = S.buildSignedV0Transaction({
    signer: SIGNER,
    instructions: built.instructions,
    recentBlockhash: net.state.blockhash,
    addressLookupTables: built.addressLookupTables,
    layout: "flash_arb",
    expectedTip: built.expectedTip,
    labels: built.labels,
  });
  const verified = S.verifySignedV0Transaction(signed.base64);
  const elapsedMs = Number(process.hrtime.bigint() - t0) / 1_000_000;

  assert.equal(verified.ok, true);
  assert.ok(signed.serializedBytes <= S.SOLANA_MAX_TX_BYTES);
  assert.ok(elapsedMs < 50, `3-hop build+sign+verify took ${elapsedMs.toFixed(2)} ms (>= 50 ms)`);
});
