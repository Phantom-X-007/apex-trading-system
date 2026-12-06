/**
 * W67 (Lane B): live read-only Solana pool / reserve snapshot writer. Offline only: every account is a binary fixture built
 * here with the on-chain layouts, served by a mock read-only RPC. The PDA vectors were checked once against mainnet.
 */

import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import * as W from "../../live_pool_snapshot_writer.mjs";
import { solanaClmmQuote, solanaDlmmQuote } from "../../native_speed_kernels.mjs";
import { DRIFT_PROGRAM_ID } from "../../sol_rpc_safety.mjs";
import { KAMINO_FRACTION_ONE, KAMINO_MAIN_MARKET, KAMINO_U64_MAX, kaminoFlashFeeSfFromBp } from "../../lending_liq_scanner.mjs";
import { SUPPORTED_LSTS } from "../../lst_clmm_scanner.mjs";

const JITOSOL = SUPPORTED_LSTS.JitoSOL.mint;
const WSOL = W.WSOL_MINT;
const ONE_BP_SF = KAMINO_FRACTION_ONE / 10_000n; // floor: exactly 1 bp after the ceiling

// ----------------------------------------------------------------------------- fixture encoders

const key = (label) => W.base58Encode(crypto.createHash("sha256").update(`fixture:${label}`).digest());
const pkBytes = (pk) => W.base58Decode(pk, 32);
const putPk = (buf, o, pk) => pkBytes(pk).copy(buf, o);
const putU128 = (buf, o, v) => {
  const x = BigInt.asUintN(128, BigInt(v));
  buf.writeBigUInt64LE(x & ((1n << 64n) - 1n), o);
  buf.writeBigUInt64LE(x >> 64n, o + 8);
};
const disc = (buf, d) => d.copy(buf, 0);
const acct = (owner, data) => ({ owner, data });

function encodeWhirlpool(f) {
  const b = Buffer.alloc(W.WHIRLPOOL_ACCOUNT_LENGTH);
  disc(b, W.DISCRIMINATORS.whirlpool);
  putPk(b, 8, f.config ?? key("wp-config"));
  b.writeUInt16LE(Number(f.tickSpacing), 41);
  b.writeUInt16LE(Number(f.feeTierIndex ?? f.tickSpacing), 43);
  b.writeUInt16LE(Number(f.feeRate), 45);
  b.writeUInt16LE(Number(f.protocolFeeRate ?? 1300n), 47);
  putU128(b, 49, f.liquidity);
  putU128(b, 65, f.sqrtPrice);
  b.writeInt32LE(Number(f.tickCurrentIndex), 81);
  putPk(b, 101, f.mintA);
  putPk(b, 133, f.vaultA);
  putPk(b, 181, f.mintB);
  putPk(b, 213, f.vaultB);
  return b;
}

function encodeOrcaTickArray(whirlpool, start, spacing, ticks) {
  const b = Buffer.alloc(W.ORCA_TICK_ARRAY_ACCOUNT_LENGTH);
  disc(b, W.DISCRIMINATORS.orcaTickArray);
  b.writeInt32LE(Number(start), 8);
  for (const [t, net] of ticks) {
    const i = Number((BigInt(t) - BigInt(start)) / BigInt(spacing));
    if (i < 0 || i >= W.ORCA_TICK_ARRAY_SIZE) continue;
    const o = 12 + i * 113;
    b[o] = 1;
    putU128(b, o + 1, net);
    putU128(b, o + 17, net < 0n ? -net : net);
  }
  putPk(b, 12 + W.ORCA_TICK_ARRAY_SIZE * 113, whirlpool);
  return b;
}

function encodeRaydiumPool(f) {
  const b = Buffer.alloc(W.RAYDIUM_POOL_ACCOUNT_LENGTH);
  disc(b, W.DISCRIMINATORS.raydiumPoolState);
  putPk(b, 9, f.ammConfig);
  putPk(b, 73, f.mint0);
  putPk(b, 105, f.mint1);
  putPk(b, 137, f.vault0);
  putPk(b, 169, f.vault1);
  b[233] = Number(f.decimals0 ?? 9);
  b[234] = Number(f.decimals1 ?? 9);
  b.writeUInt16LE(Number(f.tickSpacing), 235);
  putU128(b, 237, f.liquidity);
  putU128(b, 253, f.sqrtPriceX64);
  b.writeInt32LE(Number(f.tickCurrent), 269);
  b[389] = Number(f.status ?? 0);
  b.writeBigUInt64LE(BigInt(f.openTime ?? 0n), 1080);
  return b;
}

function encodeRaydiumAmmConfig(f) {
  const b = Buffer.alloc(W.RAYDIUM_AMM_CONFIG_ACCOUNT_LENGTH);
  disc(b, W.DISCRIMINATORS.raydiumAmmConfig);
  b.writeUInt16LE(2, 9);
  b.writeUInt32LE(120_000, 43);
  b.writeUInt32LE(Number(f.tradeFeeRate), 47);
  b.writeUInt16LE(Number(f.tickSpacing), 51);
  b.writeUInt32LE(40_000, 53);
  return b;
}

function encodeRaydiumTickArray(pool, start, spacing, ticks) {
  const b = Buffer.alloc(W.RAYDIUM_TICK_ARRAY_ACCOUNT_LENGTH);
  disc(b, W.DISCRIMINATORS.raydiumTickArray);
  putPk(b, 8, pool);
  b.writeInt32LE(Number(start), 40);
  for (const [t, net] of ticks) {
    const i = Number((BigInt(t) - BigInt(start)) / BigInt(spacing));
    if (i < 0 || i >= W.RAYDIUM_TICK_ARRAY_SIZE) continue;
    const o = 44 + i * 168;
    b.writeInt32LE(Number(t), o);
    putU128(b, o + 4, net);
    putU128(b, o + 20, net < 0n ? -net : net);
  }
  return b;
}

function encodeLbPair(f) {
  const b = Buffer.alloc(W.LB_PAIR_ACCOUNT_LENGTH);
  disc(b, W.DISCRIMINATORS.lbPair);
  b.writeUInt16LE(Number(f.baseFactor ?? 10_000), 8);
  b.writeUInt16LE(30, 10);
  b.writeUInt16LE(600, 12);
  b.writeUInt16LE(5_000, 14);
  b.writeUInt32LE(Number(f.variableFeeControl ?? 120_000), 16);
  b.writeUInt32LE(300_000, 20);
  b.writeInt32LE(-443_636, 24);
  b.writeInt32LE(443_636, 28);
  b.writeUInt16LE(1_000, 32);
  b[34] = Number(f.baseFeePowerFactor ?? 0);
  b.writeUInt32LE(Number(f.volatilityAccumulator ?? 0), 40);
  b.writeUInt32LE(0, 44);
  b.writeInt32LE(Number(f.activeId), 48);
  b.writeBigInt64LE(BigInt(f.lastUpdateTimestamp ?? 1_700_000_000n), 56);
  b.writeInt32LE(Number(f.activeId), 76);
  b.writeUInt16LE(Number(f.binStep), 80);
  b[82] = Number(f.status ?? 0);
  b[86] = Number(f.activationType ?? 0);
  putPk(b, 88, f.mintX);
  putPk(b, 120, f.mintY);
  putPk(b, 152, f.reserveX);
  putPk(b, 184, f.reserveY);
  b[880] = Number(f.xFlag ?? 0);
  b[881] = Number(f.yFlag ?? 0);
  return b;
}

function encodeBinArray(lbPair, index, binStep, binFn) {
  const b = Buffer.alloc(W.BIN_ARRAY_ACCOUNT_LENGTH);
  disc(b, W.DISCRIMINATORS.binArray);
  b.writeBigInt64LE(BigInt(index), 8);
  putPk(b, 24, lbPair);
  for (let i = 0; i < 70; i++) {
    const binId = BigInt(index) * 70n + BigInt(i);
    const { x = 0n, y = 0n, storePrice = true } = binFn(binId) ?? {};
    const o = 56 + i * 144;
    b.writeBigUInt64LE(x, o);
    b.writeBigUInt64LE(y, o + 8);
    if (storePrice) putU128(b, o + 16, W.dlmmPriceX64FromBinId(binId, binStep));
  }
  return b;
}

function encodeStakePool(f) {
  const parts = [];
  const u8 = (v) => parts.push(Buffer.from([Number(v)]));
  const u64 = (v) => {
    const b = Buffer.alloc(8);
    b.writeBigUInt64LE(BigInt(v));
    parts.push(b);
  };
  const pk = (v) => parts.push(pkBytes(v));
  const fee = ([num, den]) => {
    u64(den);
    u64(num);
  };
  const opt = (v) => (v ? (u8(1), pk(v)) : u8(0));
  const fut = (v) => (v ? (u8(1), fee(v)) : u8(0));
  u8(f.accountType ?? 1);
  pk(key("sp-manager"));
  pk(key("sp-staker"));
  pk(key("sp-deposit-auth"));
  u8(255);
  pk(key("sp-validator-list"));
  pk(key("sp-reserve"));
  pk(f.poolMint);
  pk(key("sp-manager-fee"));
  pk(f.tokenProgram ?? W.SPL_TOKEN_PROGRAM_ID);
  u64(f.totalLamports);
  u64(f.poolTokenSupply);
  u64(f.lastUpdateEpoch);
  u64(0n);
  u64(0n);
  pk(key("sp-custodian"));
  fee(f.epochFee ?? [4n, 100n]);
  fut(f.nextEpochFee ?? null);
  opt(f.preferredDeposit ?? null);
  opt(null);
  fee([0n, 0n]);
  fee([1n, 1000n]);
  fut(null);
  u8(0);
  opt(f.solDepositAuthority ?? null);
  fee(f.solDepositFee ?? [0n, 0n]);
  u8(0);
  opt(null);
  fee(f.solWithdrawalFee ?? [1n, 1000n]);
  fut([2n, 1000n]);
  u64(f.poolTokenSupply);
  u64(f.totalLamports);
  return Buffer.concat([...parts, Buffer.alloc(f.padTo ? Math.max(0, f.padTo - parts.reduce((a, p) => a + p.length, 0)) : 0)]);
}

function encodeKlendReserve(f) {
  const b = Buffer.alloc(W.KLEND_RESERVE_ACCOUNT_LENGTH);
  disc(b, W.DISCRIMINATORS.klendReserve);
  b.writeBigUInt64LE(1n, 8);
  b.writeBigUInt64LE(BigInt(f.lastUpdateSlot ?? 1000n), 16);
  putPk(b, 32, f.market ?? KAMINO_MAIN_MARKET);
  putPk(b, 128, f.mint ?? WSOL);
  putPk(b, 160, key("klend-supply"));
  b.writeBigUInt64LE(BigInt(f.available), 224);
  b.writeBigUInt64LE(BigInt(f.decimals ?? 9n), 272);
  putPk(b, 408, f.tokenProgram ?? W.SPL_TOKEN_PROGRAM_ID);
  b[4856] = Number(f.status ?? 0);
  b.writeBigUInt64LE(BigInt(f.flashLoanFeeSf), 4856 + 48);
  return b;
}

function encodeTokenAccount(mint, owner, amount, state = 1) {
  const b = Buffer.alloc(165);
  putPk(b, 0, mint);
  putPk(b, 32, owner);
  b.writeBigUInt64LE(BigInt(amount), 64);
  b[108] = state;
  return b;
}

function encodeClock({ slot, epoch, unix }) {
  const b = Buffer.alloc(40);
  b.writeBigUInt64LE(BigInt(slot), 0);
  b.writeBigInt64LE(BigInt(unix) - 3600n, 8);
  b.writeBigUInt64LE(BigInt(epoch), 16);
  b.writeBigUInt64LE(BigInt(epoch) + 1n, 24);
  b.writeBigInt64LE(BigInt(unix), 32);
  return b;
}

// ----------------------------------------------------------------------------- fixture world (JitoSOL on 3 venues)

const EPOCH = 900n;
const UNIX = 1_800_000_000n;
const START_SLOT = 400_000_000n;

function buildWorld({ dlmmPools = 1, dlmmRadius = 2, stakeEpoch = EPOCH, reserve = {} } = {}) {
  const accounts = new Map();
  const put = (address, owner, data) => accounts.set(address, acct(owner, data));
  put(W.SYSVAR_CLOCK_ADDRESS, W.SYSVAR_PROGRAM_ID, encodeClock({ slot: START_SLOT, epoch: EPOCH, unix: UNIX }));
  const reserveAddr = key("klend-wsol-reserve");
  put(reserveAddr, W.KLEND_PROGRAM_ID, encodeKlendReserve({ available: 250_000_000_000_000n, flashLoanFeeSf: ONE_BP_SF, ...reserve }));
  const stakePool = key("jito-stake-pool");
  put(stakePool, W.SPL_STAKE_POOL_PROGRAM_ID, encodeStakePool({
    poolMint: JITOSOL,
    totalLamports: 1_315_000_000_000_000n,
    poolTokenSupply: 1_000_000_000_000_000n,
    lastUpdateEpoch: stakeEpoch,
    solDepositFee: [0n, 0n],
    solWithdrawalFee: [1n, 1000n],
  }));

  // Orca: WSOL = A, JitoSOL = B, B per A ~ 0.7605 -> tick ~ -2738; tick spacing 8, fee 100 ppm.
  const orca = key("orca-pool");
  const orcaTick = -2738n;
  const orcaSqrt = W.sqrtPriceX64FromTick(orcaTick) + 12_345n;
  const orcaTicks = [[-4000n, 5_000_000_000_000n], [-2800n, 5_000_000_000_000n], [-2600n, -5_000_000_000_000n], [-1504n, -5_000_000_000_000n]];
  const orcaVaultA = key("orca-vault-a");
  const orcaVaultB = key("orca-vault-b");
  put(orca, W.ORCA_WHIRLPOOL_PROGRAM_ID, encodeWhirlpool({
    tickSpacing: 8n, feeRate: 100n, liquidity: 10_000_000_000_000n, sqrtPrice: orcaSqrt, tickCurrentIndex: orcaTick,
    mintA: WSOL, vaultA: orcaVaultA, mintB: JITOSOL, vaultB: orcaVaultB,
  }));
  put(orcaVaultA, W.SPL_TOKEN_PROGRAM_ID, encodeTokenAccount(WSOL, orca, 40_000_000_000_000n));
  put(orcaVaultB, W.SPL_TOKEN_PROGRAM_ID, encodeTokenAccount(JITOSOL, orca, 30_000_000_000_000n));
  const orcaPlan = W.tickArrayStarts(orcaTick, 8n, W.ORCA_TICK_ARRAY_SIZE, 2);
  for (const s of orcaPlan.starts) put(W.orcaTickArrayAddress(orca, s), W.ORCA_WHIRLPOOL_PROGRAM_ID, encodeOrcaTickArray(orca, s, 8n, orcaTicks));

  // Raydium: JitoSOL = token 0, WSOL = token 1, 1 per 0 ~ 1.3143 -> tick ~ 2734; spacing 1, trade fee 100 ppm.
  const ray = key("raydium-pool");
  const rayCfg = key("raydium-amm-config");
  const rayTick = 2734n;
  const raySqrt = W.sqrtPriceX64FromTick(rayTick) + 777n;
  const rayTicks = [[2700n, 3_000_000_000_000n], [2760n, -3_000_000_000_000n], [2650n, 1_000_000_000_000n], [2820n, -1_000_000_000_000n]];
  const rayVault0 = key("ray-vault-0");
  const rayVault1 = key("ray-vault-1");
  put(ray, W.RAYDIUM_CLMM_PROGRAM_ID, encodeRaydiumPool({
    ammConfig: rayCfg, mint0: JITOSOL, mint1: WSOL, vault0: rayVault0, vault1: rayVault1, tickSpacing: 1n,
    liquidity: 4_000_000_000_000n, sqrtPriceX64: raySqrt, tickCurrent: rayTick,
  }));
  put(rayCfg, W.RAYDIUM_CLMM_PROGRAM_ID, encodeRaydiumAmmConfig({ tradeFeeRate: 100n, tickSpacing: 1n }));
  put(rayVault0, W.SPL_TOKEN_PROGRAM_ID, encodeTokenAccount(JITOSOL, ray, 9_000_000_000_000n));
  put(rayVault1, W.SPL_TOKEN_PROGRAM_ID, encodeTokenAccount(WSOL, ray, 11_000_000_000_000n));
  const rayPlan = W.tickArrayStarts(rayTick, 1n, W.RAYDIUM_TICK_ARRAY_SIZE, 2);
  for (const s of rayPlan.starts) put(W.raydiumTickArrayAddress(ray, s), W.RAYDIUM_CLMM_PROGRAM_ID, encodeRaydiumTickArray(ray, s, 1n, rayTicks));

  // Meteora DLMM: X = WSOL, Y = JitoSOL, bin step 1, active id -2740 (Y per X ~ 0.7603), base fee power factor 1.
  const dlmmAddrs = [];
  for (let n = 0; n < dlmmPools; n++) {
    const dl = key(`dlmm-pool-${n}`);
    dlmmAddrs.push(dl);
    const activeId = -2740n;
    const rx = key(`dlmm-reserve-x-${n}`);
    const ry = key(`dlmm-reserve-y-${n}`);
    put(dl, W.METEORA_DLMM_PROGRAM_ID, encodeLbPair({
      activeId, binStep: 1n, baseFactor: 1_000, baseFeePowerFactor: 1, volatilityAccumulator: 5_000,
      mintX: WSOL, mintY: JITOSOL, reserveX: rx, reserveY: ry, lastUpdateTimestamp: UNIX - 100n,
    }));
    put(rx, W.SPL_TOKEN_PROGRAM_ID, encodeTokenAccount(WSOL, dl, 5_000_000_000_000n));
    put(ry, W.SPL_TOKEN_PROGRAM_ID, encodeTokenAccount(JITOSOL, dl, 4_000_000_000_000n));
    const binFn = (id) => {
      const d = id - activeId;
      if (d < -60n || d > 60n) return null;
      return {
        x: d >= 0n ? 50_000_000_000n : 0n,
        y: d <= 0n ? 40_000_000_000n : 0n,
        storePrice: d !== -3n, // one bin without a stored price exercises the first-principles fallback
      };
    };
    for (const i of W.binArrayIndexes(activeId, dlmmRadius).indexes) {
      put(W.meteoraBinArrayAddress(dl, i), W.METEORA_DLMM_PROGRAM_ID, encodeBinArray(dl, i, 1n, binFn));
    }
  }

  const config = {
    kaminoWsolReserve: { address: reserveAddr },
    lsts: [{
      lstSymbol: "JitoSOL",
      stakePool: { address: stakePool },
      sanctum: { venue: "sanctum_infinity", unstakeFeeBp: 8, mintFeeBp: 0 },
      pools: [
        { dexVenue: "orca_whirlpool", address: orca },
        { dexVenue: "raydium_clmm", address: ray },
        ...dlmmAddrs.map((a) => ({ dexVenue: "meteora_dlmm", address: a, arrayRadius: dlmmRadius })),
      ],
    }],
  };
  return { accounts, config, addrs: { orca, ray, rayCfg, dlmm: dlmmAddrs, reserveAddr, stakePool } };
}

/**
 * Mock read-only RPC. Each getMultipleAccounts call answers at the next context slot (`ctxSlots[i]` when scripted, else
 * START_SLOT + i * slotStep); the Clock sysvar reports the slot of the call that returned it (as on chain, unless
 * `clockSlotDelta` skews it); getSlot answers `headSlot` or the last context slot + headLead.
 */
function mockRpc(accounts, { slotStep = 0n, headLead = 0n, ctxSlots = null, headSlot = null, clockSlotDelta = 0n, mutate = null, log = [] } = {}) {
  let i = 0;
  let last = START_SLOT;
  return {
    log,
    async call(method, params) {
      log.push({ method, n: method === "getMultipleAccounts" ? params[0].length : 0, params });
      if (method === "getSlot") return Number(headSlot ?? last + headLead);
      if (method !== "getMultipleAccounts") throw new Error(`unexpected ${method}`);
      assert.ok(params[0].length <= W.MAX_ACCOUNTS_PER_CALL);
      assert.equal(params[1].encoding, "base64");
      const ctx = ctxSlots ? ctxSlots[Math.min(i, ctxSlots.length - 1)] : START_SLOT + BigInt(i) * slotStep;
      i += 1;
      if (ctx > last) last = ctx;
      return {
        context: { slot: Number(ctx) },
        value: params[0].map((k) => {
          const a = accounts.get(k);
          if (!a) return null;
          let data = a.data;
          if (k === W.SYSVAR_CLOCK_ADDRESS) {
            data = Buffer.from(data);
            data.writeBigUInt64LE(ctx + clockSlotDelta, 0);
          }
          const value = { owner: a.owner, lamports: 1, executable: false, data: [data.toString("base64"), "base64"] };
          return mutate ? mutate(k, value) : value;
        }),
      };
    },
  };
}

const toJson = (v) => JSON.parse(JSON.stringify(v, (_k, x) => (typeof x === "bigint" ? x.toString() : x)));

// ----------------------------------------------------------------------------- base58, PDAs, math

test("module ships read-only", () => {
  assert.equal(W.LIVE_BROADCAST_CAPABLE, false);
  assert.equal(W.LIVE_ORDER_CAPABLE, false);
  const src = fs.readFileSync(new URL("../../live_pool_snapshot_writer.mjs", import.meta.url), "utf8");
  assert.ok(!src.includes("\r"), "LF line endings");
  for (const bad of ["sendTransaction", "sendBundle", "signTransaction", "crypto.sign(", "secretKey", "privateKey", "readKeypair"]) {
    assert.ok(!src.includes(bad), bad);
  }
});

test("base58 round trip, pubkey validation and Drift refusal", () => {
  for (const pk of [WSOL, JITOSOL, KAMINO_MAIN_MARKET, W.SYSVAR_CLOCK_ADDRESS, "11111111111111111111111111111111"]) {
    assert.equal(W.base58Encode(W.base58Decode(pk, 32)), pk);
  }
  assert.throws(() => W.assertPubkey("not-a-key"), { code: "INVALID_PUBKEY" });
  assert.throws(() => W.assertPubkey(DRIFT_PROGRAM_ID), { code: "BLOCKED_PROTOCOL_DRIFT" });
  assert.throws(() => W.base58Decode("0OIl"), { code: "INVALID_BASE58" });
});

test("PDA derivation matches mainnet tick / bin array addresses", () => {
  assert.equal(W.orcaTickArrayAddress("HJPjoWUrhoZzkNfRpHuieeFk9WcZWjwy6PBjZ81ngndJ", -28160n), "A2W6hiA2nf16iqtbZt9vX8FJbiXjv3DBUG3DgTja61HT");
  assert.equal(W.raydiumTickArrayAddress("2QdhepnKRTLjjSqPL1PtKNwqrUkoLee5Gqs8bvZhRdMv", -28800n), "BBG3DNdnJZXSxURzXSYZ7f8tW42EEDzsTt3Wj9AT1BBH");
  assert.equal(W.meteoraBinArrayAddress("5rCf1DM8LjKTw4YqhnoLcngyZYeNnQqztScTogYHAS6", -102n), "G5NjnfYb8NV1FYbdKW4KEQ4MnX7kX6cFqf1VWmfryokf");
  assert.equal(W.isOnEd25519Curve(W.base58Decode("G5NjnfYb8NV1FYbdKW4KEQ4MnX7kX6cFqf1VWmfryokf", 32)), false);
});

test("tick math: exact at tick 0, the program MIN sqrt price, monotone, live mainnet tick consistent", () => {
  assert.equal(W.sqrtPriceX64FromTick(0), 1n << 64n);
  assert.equal(W.sqrtPriceX64FromTick(W.CLMM_MIN_TICK), 4_295_048_016n);
  const max = W.sqrtPriceX64FromTick(W.CLMM_MAX_TICK);
  assert.ok(max > 79_226_673_515_401_279_992_447_579_000n && max < 79_226_673_515_401_279_992_447_579_100n);
  let prev = 0n;
  for (let t = -2000; t <= 2000; t += 37) {
    const v = W.sqrtPriceX64FromTick(t);
    assert.ok(v > prev);
    prev = v;
  }
  // Orca SOL/USDC observed on mainnet: sqrtPrice 4443696505770099663 at tickCurrentIndex -28470.
  assert.ok(W.sqrtPriceX64FromTick(-28470) <= 4_443_696_505_770_099_663n && 4_443_696_505_770_099_663n < W.sqrtPriceX64FromTick(-28469));
  assert.throws(() => W.sqrtPriceX64FromTick(443_637), { code: "TICK_OUT_OF_RANGE" });
  assert.equal(W.dlmmPriceX64FromBinId(0, 4), 1n << 64n);
});

// ----------------------------------------------------------------------------- decoders

test("Orca Whirlpool + TickArray round trip and fail-closed refusals", () => {
  const f = { tickSpacing: 64n, feeRate: 3000n, liquidity: (1n << 100n) + 7n, sqrtPrice: 4_443_696_505_770_099_663n, tickCurrentIndex: -28470n,
    mintA: WSOL, vaultA: key("va"), mintB: JITOSOL, vaultB: key("vb") };
  const d = W.decodeWhirlpool(acct(W.ORCA_WHIRLPOOL_PROGRAM_ID, encodeWhirlpool(f)));
  assert.equal(d.tickSpacing, 64n);
  assert.equal(d.feeRate, 3000n);
  assert.equal(d.protocolFeeRate, 1300n);
  assert.equal(d.liquidity, f.liquidity);
  assert.equal(d.sqrtPrice, f.sqrtPrice);
  assert.equal(d.tickCurrentIndex, -28470n);
  assert.deepEqual([d.tokenMintA, d.tokenVaultA, d.tokenMintB, d.tokenVaultB], [WSOL, f.vaultA, JITOSOL, f.vaultB]);
  const good = encodeWhirlpool(f);
  assert.throws(() => W.decodeWhirlpool(acct(W.RAYDIUM_CLMM_PROGRAM_ID, good)), { code: "WRONG_OWNER" });
  assert.throws(() => W.decodeWhirlpool(acct(DRIFT_PROGRAM_ID, good)), { code: "BLOCKED_PROTOCOL_DRIFT" });
  assert.throws(() => W.decodeWhirlpool(acct(W.ORCA_WHIRLPOOL_PROGRAM_ID, good.subarray(0, 600))), { code: "ACCOUNT_LENGTH_MISMATCH" });
  const bad = Buffer.from(good);
  bad[0] ^= 1;
  assert.throws(() => W.decodeWhirlpool(acct(W.ORCA_WHIRLPOOL_PROGRAM_ID, bad)), { code: "WRONG_DISCRIMINATOR" });
  assert.throws(() => W.decodeWhirlpool(acct(W.ORCA_WHIRLPOOL_PROGRAM_ID, encodeWhirlpool({ ...f, sqrtPrice: 0n }))), { code: "UNINITIALIZED_ACCOUNT" });
  assert.throws(() => W.decodeWhirlpool(acct(W.ORCA_WHIRLPOOL_PROGRAM_ID, encodeWhirlpool({ ...f, feeTierIndex: 1025n }))), {
    code: "ORCA_ADAPTIVE_FEE_UNSUPPORTED",
  });
  const wp = key("wp");
  const ta = W.decodeOrcaTickArray(
    acct(W.ORCA_WHIRLPOOL_PROGRAM_ID, encodeOrcaTickArray(wp, -5632n, 64n, [[-5632n, 10n], [-5568n, -(1n << 90n)], [-64n, 3n]])),
    { whirlpool: wp, tickSpacing: 64n },
  );
  assert.equal(ta.startTickIndex, -5632n);
  assert.deepEqual(ta.ticks.map((t) => [t.tickIndex, t.liquidityNet]), [[-5632n, 10n], [-5568n, -(1n << 90n)], [-64n, 3n]]);
  assert.throws(() => W.decodeOrcaTickArray(acct(W.ORCA_WHIRLPOOL_PROGRAM_ID, encodeOrcaTickArray(wp, -5632n, 64n, [])), { whirlpool: key("other") }), {
    code: "TICK_ARRAY_POOL_MISMATCH",
  });
  assert.throws(() => W.decodeOrcaTickArray(acct(W.ORCA_WHIRLPOOL_PROGRAM_ID, encodeOrcaTickArray(wp, -5600n, 64n, [])), { tickSpacing: 64n }), {
    code: "TICK_ARRAY_MISALIGNED",
  });
});

test("Meteora DLMM LbPair (baseFeePowerFactor) + BinArray round trip and refusals", () => {
  const f = { activeId: -7118n, binStep: 4n, baseFactor: 10_000, baseFeePowerFactor: 2, variableFeeControl: 120_000, volatilityAccumulator: 58_984,
    mintX: WSOL, mintY: JITOSOL, reserveX: key("rx"), reserveY: key("ry"), lastUpdateTimestamp: 1_796_520_098n };
  const d = W.decodeLbPair(acct(W.METEORA_DLMM_PROGRAM_ID, encodeLbPair(f)));
  assert.equal(d.parameters.baseFactor, 10_000n);
  assert.equal(d.parameters.baseFeePowerFactor, 2n);
  assert.equal(d.parameters.variableFeeControl, 120_000n);
  assert.equal(d.parameters.filterPeriod, 30n);
  assert.equal(d.parameters.decayPeriod, 600n);
  assert.equal(d.parameters.reductionFactor, 5_000n);
  assert.equal(d.parameters.maxVolatilityAccumulator, 300_000n);
  assert.equal(d.vParameters.volatilityAccumulator, 58_984n);
  assert.equal(d.vParameters.lastUpdateTimestamp, 1_796_520_098n);
  assert.equal(d.activeId, -7118n);
  assert.equal(d.binStep, 4n);
  assert.equal(d.status, 0n);
  assert.deepEqual([d.tokenXMint, d.tokenYMint, d.reserveX, d.reserveY], [WSOL, JITOSOL, f.reserveX, f.reserveY]);
  // base = 10,000 * 4 * 10 * 10^2 = 40,000,000; variable = ceil(120,000 * (58,984 * 4)^2 / 1e11) = 66,799.
  assert.equal(W.dlmmFeeRate(d), 40_066_799n);
  assert.equal(W.dlmmFeeRate({ ...d, parameters: { ...d.parameters, baseFeePowerFactor: 3n } }), 100_000_000n); // capped at 10 %
  assert.equal(W.dlmmFeeRate({ ...d, parameters: { ...d.parameters, baseFeePowerFactor: 0n }, vParameters: { ...d.vParameters, volatilityAccumulator: 0n } }), 400_000n);
  assert.throws(() => W.decodeLbPair(acct(W.METEORA_DLMM_PROGRAM_ID, encodeLbPair({ ...f, status: 1 }))), { code: "POOL_DISABLED" });
  assert.throws(() => W.decodeLbPair(acct(W.METEORA_DLMM_PROGRAM_ID, encodeLbPair({ ...f, baseFeePowerFactor: 10 }))), { code: "INVALID_FEE" });
  assert.throws(() => W.decodeLbPair(acct(W.METEORA_DLMM_PROGRAM_ID, encodeLbPair({ ...f, yFlag: 1 }))), { code: "TOKEN_2022_UNSUPPORTED" });
  assert.throws(() => W.decodeLbPair(acct(W.METEORA_DLMM_PROGRAM_ID, encodeLbPair({ ...f, binStep: 0n }))), { code: "UNINITIALIZED_ACCOUNT" });
  assert.throws(() => W.decodeLbPair(acct(W.ORCA_WHIRLPOOL_PROGRAM_ID, encodeLbPair(f))), { code: "WRONG_OWNER" });
  const pair = key("pair");
  const ba = W.decodeBinArray(
    acct(W.METEORA_DLMM_PROGRAM_ID, encodeBinArray(pair, -102n, 4n, (id) => (id === -7118n ? { x: 9_925n, y: 1_430_492_317n } : null))),
    { lbPair: pair },
  );
  assert.equal(ba.index, -102n);
  assert.equal(ba.bins.length, 70);
  assert.equal(ba.bins[0].binId, -7140n);
  const active = ba.bins.find((b) => b.binId === -7118n);
  assert.deepEqual([active.reserveX, active.reserveY, active.storedPriceX64], [9_925n, 1_430_492_317n, W.dlmmPriceX64FromBinId(-7118n, 4n)]);
  assert.throws(() => W.decodeBinArray(acct(W.METEORA_DLMM_PROGRAM_ID, encodeBinArray(pair, 0n, 4n, () => null)), { lbPair: key("x") }), {
    code: "BIN_ARRAY_POOL_MISMATCH",
  });
});

test("Raydium CLMM PoolState + AmmConfig + TickArrayState round trip and refusals", () => {
  const f = { ammConfig: key("cfg"), mint0: JITOSOL, mint1: WSOL, vault0: key("v0"), vault1: key("v1"), tickSpacing: 10n,
    liquidity: 582_531_288_770n, sqrtPriceX64: 4_444_511_048_570_435_048n, tickCurrent: -28466n };
  const d = W.decodeRaydiumPoolState(acct(W.RAYDIUM_CLMM_PROGRAM_ID, encodeRaydiumPool(f)));
  assert.deepEqual([d.ammConfig, d.tokenMint0, d.tokenMint1, d.tokenVault0, d.tokenVault1], [f.ammConfig, JITOSOL, WSOL, f.vault0, f.vault1]);
  assert.deepEqual([d.mintDecimals0, d.mintDecimals1, d.tickSpacing, d.liquidity, d.sqrtPriceX64, d.tickCurrent, d.status],
    [9n, 9n, 10n, f.liquidity, f.sqrtPriceX64, -28466n, 0n]);
  assert.throws(() => W.decodeRaydiumPoolState(acct(W.RAYDIUM_CLMM_PROGRAM_ID, encodeRaydiumPool({ ...f, status: 16 }))), { code: "POOL_SWAP_DISABLED" });
  assert.throws(() => W.decodeRaydiumPoolState(acct(W.RAYDIUM_CLMM_PROGRAM_ID, encodeRaydiumPool(f).subarray(0, 1543))), { code: "ACCOUNT_LENGTH_MISMATCH" });
  const c = W.decodeRaydiumAmmConfig(acct(W.RAYDIUM_CLMM_PROGRAM_ID, encodeRaydiumAmmConfig({ tradeFeeRate: 500n, tickSpacing: 10n })));
  assert.deepEqual([c.index, c.protocolFeeRate, c.tradeFeeRate, c.tickSpacing, c.fundFeeRate], [2n, 120_000n, 500n, 10n, 40_000n]);
  const pool = key("rp");
  const ta = W.decodeRaydiumTickArray(
    acct(W.RAYDIUM_CLMM_PROGRAM_ID, encodeRaydiumTickArray(pool, -28800n, 10n, [[-28800n, 5n], [-28210n, -(1n << 100n)]])),
    { pool, tickSpacing: 10n },
  );
  assert.deepEqual(ta.ticks.map((t) => [t.tickIndex, t.liquidityNet]), [[-28800n, 5n], [-28210n, -(1n << 100n)]]);
  const broken = encodeRaydiumTickArray(pool, -28800n, 10n, [[-28790n, 5n]]);
  broken.writeInt32LE(-1, 44 + 168); // stored tick index disagrees with its slot
  assert.throws(() => W.decodeRaydiumTickArray(acct(W.RAYDIUM_CLMM_PROGRAM_ID, broken), { pool, tickSpacing: 10n }), { code: "TICK_ARRAY_INCONSISTENT" });
});

test("SPL / Sanctum stake pool: Borsh round trip, exact fair value and fees, refusals", () => {
  const f = { poolMint: JITOSOL, totalLamports: 10_024_206_576_564_143n, poolTokenSupply: 7_621_875_627_424_214n, lastUpdateEpoch: 1106n,
    solDepositFee: [3n, 10_000n], solWithdrawalFee: [1n, 1000n], nextEpochFee: [5n, 100n], preferredDeposit: key("vote"), solDepositAuthority: key("sda") };
  for (const program of W.STAKE_POOL_PROGRAM_IDS) {
    const sp = W.decodeStakePool(acct(program, encodeStakePool(f)));
    assert.equal(sp.poolMint, JITOSOL);
    assert.equal(sp.totalLamports, f.totalLamports);
    assert.equal(sp.poolTokenSupply, f.poolTokenSupply);
    assert.equal(sp.lastUpdateEpoch, 1106n);
    assert.deepEqual(sp.epochFee, { numerator: 4n, denominator: 100n });
    assert.deepEqual(sp.nextEpochFee, { phase: "one", fee: { numerator: 5n, denominator: 100n } });
    assert.equal(sp.preferredDepositValidatorVoteAddress, f.preferredDeposit);
    assert.equal(sp.solDepositAuthority, f.solDepositAuthority);
    assert.deepEqual(sp.solWithdrawalFee, { numerator: 1n, denominator: 1000n });
    assert.equal(sp.lastEpochTotalLamports, f.totalLamports);
  }
  const sp = W.decodeStakePool(acct(W.SPL_STAKE_POOL_PROGRAM_ID, encodeStakePool(f)));
  // Matches the live JitoSOL pool read during development: 1.315188946470881771 SOL per JitoSOL.
  assert.deepEqual(W.stakePoolFairValue(sp), { fairLamportsPerLstWad: 1_315_188_946_470_881_771n, navSolPerLst: 1_315_188_946n });
  assert.equal(W.stakePoolFeeBpsCeil(sp.solDepositFee), 3n);
  assert.equal(W.stakePoolFeeBpsCeil(sp.solWithdrawalFee), 10n);
  assert.equal(W.stakePoolFeeBpsCeil({ numerator: 1n, denominator: 3n }), 3334n);
  assert.equal(W.stakePoolFeeBpsCeil({ numerator: 5n, denominator: 0n }), 0n);
  assert.throws(() => W.decodeStakePool(acct(W.SPL_STAKE_POOL_PROGRAM_ID, encodeStakePool({ ...f, accountType: 2 }))), { code: "WRONG_ACCOUNT_TYPE" });
  assert.throws(() => W.decodeStakePool(acct(W.SPL_STAKE_POOL_PROGRAM_ID, encodeStakePool(f).subarray(0, 500))), { code: "ACCOUNT_LENGTH_MISMATCH" });
  assert.throws(() => W.decodeStakePool(acct("MarBmsSgKXdrN1egZf5sqe1TMai9K1rChYNDJgjq7aD", encodeStakePool(f))), { code: "WRONG_OWNER" });
  assert.throws(() => W.decodeStakePool(acct(W.SPL_STAKE_POOL_PROGRAM_ID, encodeStakePool({ ...f, poolTokenSupply: 0n }))), { code: "UNINITIALIZED_ACCOUNT" });
  assert.throws(() => W.decodeStakePool(acct(W.SPL_STAKE_POOL_PROGRAM_ID, encodeStakePool({ ...f, solWithdrawalFee: [2n, 1n] }))), { code: "INVALID_FEE" });
});

test("KLend Reserve: exact available liquidity and ceil-rounded flash fee from the 2^60 scaled fraction", () => {
  const sf = 11_529_215_046_068n; // mainnet SOL reserve: 0.1 bp
  const r = W.decodeKlendReserve(acct(W.KLEND_PROGRAM_ID, encodeKlendReserve({ available: 341_897_545_266_519n, flashLoanFeeSf: sf })));
  assert.equal(r.lendingMarket, KAMINO_MAIN_MARKET);
  assert.equal(r.liquidity.mintPubkey, WSOL);
  assert.equal(r.liquidity.availableAmount, 341_897_545_266_519n);
  assert.equal(r.config.status, 0n);
  assert.equal(r.config.fees.flashLoanFeeSf, sf);
  assert.equal(W.flashLoanFeeBpsCeil(sf), 1n); // 0.1 bp rounds UP to 1 bp
  assert.equal(W.flashLoanFeeBpsCeil(0n), 0n);
  assert.equal(W.flashLoanFeeBpsCeil(KAMINO_FRACTION_ONE / 1000n), 10n);
  const nineBpFloor = (9n * KAMINO_FRACTION_ONE) / 10_000n; // 2^60 is not a multiple of 10,000: one unit above rounds up
  assert.equal(W.flashLoanFeeBpsCeil(nineBpFloor), 9n);
  assert.equal(W.flashLoanFeeBpsCeil(nineBpFloor + 1n), 10n);
  assert.equal(W.flashLoanFeeBpsCeil(kaminoFlashFeeSfFromBp(9n)), 10n); // the scanner helper's ceiling sf is just above 9 bp
  assert.equal(W.flashLoanFeeBpsCeil(KAMINO_U64_MAX), null); // flash loans disabled
  assert.throws(() => W.decodeKlendReserve(acct(W.KLEND_PROGRAM_ID, encodeKlendReserve({ available: 1n, flashLoanFeeSf: 0n }).subarray(0, 8000))), {
    code: "ACCOUNT_LENGTH_MISMATCH",
  });
  assert.throws(() => W.decodeKlendReserve(acct(DRIFT_PROGRAM_ID, encodeKlendReserve({ available: 1n, flashLoanFeeSf: 0n }))), { code: "BLOCKED_PROTOCOL_DRIFT" });
});

test("token accounts and the Clock sysvar decode exactly", () => {
  const t = W.decodeTokenAccount(acct(W.SPL_TOKEN_PROGRAM_ID, encodeTokenAccount(WSOL, key("o"), 870_324_326_193n)));
  assert.deepEqual([t.mint, t.amount, t.frozen], [WSOL, 870_324_326_193n, false]);
  assert.throws(() => W.decodeTokenAccount(acct(W.SPL_TOKEN_PROGRAM_ID, encodeTokenAccount(WSOL, key("o"), 1n, 0))), { code: "UNINITIALIZED_ACCOUNT" });
  const c = W.decodeClock(acct(W.SYSVAR_PROGRAM_ID, encodeClock({ slot: 5n, epoch: 7n, unix: UNIX })));
  assert.deepEqual([c.slot, c.epoch, c.unixTimestamp], [5n, 7n, UNIX]);
});

// ----------------------------------------------------------------------------- full snapshot

test("fetchLivePoolSnapshot builds the PR #700 document; every view prices through the exact kernels", async () => {
  const { accounts, config, addrs } = buildWorld();
  const rpc = mockRpc(accounts);
  const doc = await W.fetchLivePoolSnapshot({ config, rpc, nowMs: () => 1_800_000_000_123 });
  assert.deepEqual([...new Set(rpc.log.map((c) => c.method))].sort(), ["getMultipleAccounts", "getSlot"]);
  assert.equal(doc.schema, "apex.sol_jito_bot.live_pool_snapshot.v1");
  assert.equal(doc.asOfMs, 1_800_000_000_123);
  assert.equal(doc.observedAtMs, doc.asOfMs);
  assert.equal(doc.slot, START_SLOT);
  assert.equal(doc.liveBroadcastCapable, false);
  assert.deepEqual(doc.rejections, []);
  const kr = doc.kaminoWsolReserve;
  assert.equal(kr.lendingMarket, KAMINO_MAIN_MARKET);
  assert.equal(kr.availableLiquidityLamports, 250_000_000_000_000n);
  assert.equal(kr.flashLoanFeeSf, ONE_BP_SF);
  assert.equal(kr.flashLoanFeeBps, 1n);
  assert.equal(kr.slot, START_SLOT);
  assert.equal(doc.lsts.length, 1);
  const l = doc.lsts[0];
  assert.equal(l.lstSymbol, "JitoSOL");
  assert.equal(l.lstMint, JITOSOL);
  assert.equal(l.fairLamportsPerLstWad, 1_315_000_000_000_000_000n);
  assert.deepEqual([l.sanctum.venue, l.sanctum.navSolPerLst, l.sanctum.unstakeFeeBp, l.sanctum.mintFeeBp], ["sanctum_infinity", 1_315_000_000n, 10n, 0n]);
  assert.deepEqual(l.pools.map((p) => p.dexVenue), ["orca_whirlpool", "raydium_clmm", "meteora_dlmm"]);
  for (const p of l.pools) {
    assert.ok(p.buy && p.sell, p.dexVenue);
    const quote = p.kind === "clmm" ? solanaClmmQuote : solanaDlmmQuote;
    const lstOut = quote(1_000_000_000n, p.buy).amountOut;
    const solOut = quote(1_000_000_000n, p.sell).amountOut;
    // ~0.76 LST per SOL and ~1.31 SOL per LST on every venue.
    assert.ok(lstOut > 755_000_000n && lstOut < 765_000_000n, `${p.dexVenue} buy ${lstOut}`);
    assert.ok(solOut > 1_305_000_000n && solOut < 1_320_000_000n, `${p.dexVenue} sell ${solOut}`);
    assert.ok(p.midSolPerLstWad > 1_300_000_000_000_000_000n && p.midSolPerLstWad < 1_320_000_000_000_000_000n);
  }
  const orca = l.pools[0];
  assert.equal(orca.wsolIsTokenA, true);
  assert.equal(orca.buy.aToB, true);
  assert.equal(orca.sell.aToB, false);
  assert.equal(orca.feePpm, 100n);
  assert.ok(orca.buy.ticks.some((t) => t.liquidityNet === 5_000_000_000_000n)); // the -2800 tick, crossed downward
  const big = solanaClmmQuote(100_000_000_000n, orca.buy); // 100 SOL crosses the -2800 tick
  assert.equal(big.ticksCrossed, 1);
  assert.equal(big.exhausted, false);
  const ray = l.pools[1];
  assert.equal(ray.wsolIsTokenA, false);
  assert.equal(ray.buy.aToB, false); // WSOL is token 1: buying JitoSOL is 1 -> 0
  const dl = l.pools[2];
  assert.equal(dl.buy.swapForY, true);
  assert.equal(dl.buy.baseFeePowerFactor, 1n);
  assert.equal(dl.buy.clockUnixTs, UNIX);
  assert.ok(dl.buy.bins.some((b) => b.binId === -2743n && b.priceX64 === W.dlmmPriceX64FromBinId(-2743n, 1n)));
  assert.ok(doc.spreads.direct.length === 3 && doc.spreads.dexToDex.length === 6);
  for (const s of doc.spreads.direct) assert.equal(typeof s.spreadBps, "bigint");
  assert.equal(addrs.dlmm.length, 1);
  // Serialised: BigInt -> decimal strings, LF, producer-shaped kernel views.
  const json = toJson(doc);
  assert.equal(json.kaminoWsolReserve.availableLiquidityLamports, "250000000000000");
  assert.equal(json.lsts[0].sanctum.navSolPerLst, "1315000000");
  assert.equal(typeof json.lsts[0].pools[0].buy.aToB, "boolean");
  assert.match(json.lsts[0].pools[0].buy.sqrtPriceX64, /^\d+$/);
});

test("chunked reads stay <= 100 accounts per call and a slot spread above the bound refuses (SNAPSHOT_SLOT_SKEW)", async () => {
  const { accounts, config } = buildWorld({ dlmmPools: 8, dlmmRadius: 6 });
  const ok = mockRpc(accounts);
  const doc = await W.fetchLivePoolSnapshot({ config, rpc: ok });
  assert.ok(ok.log.filter((c) => c.method === "getMultipleAccounts").length >= 3);
  assert.ok(ok.log.every((c) => c.n <= 100));
  assert.equal(doc.lsts[0].pools.length, 10);
  const skew = mockRpc(accounts, { slotStep: 3n });
  await assert.rejects(W.fetchLivePoolSnapshot({ config, rpc: skew }), { code: "SNAPSHOT_SLOT_SKEW" });
  const allowed = mockRpc(accounts, { slotStep: 3n });
  const wide = await W.fetchLivePoolSnapshot({ config: { ...config, maxSlotSpread: 3 }, rpc: allowed });
  assert.equal(wide.slotSpread, 3n);
  assert.equal(wide.slot, START_SLOT + 3n); // the oldest phase-B chunk
});

test("a head slot far ahead of the snapshot refuses (SNAPSHOT_STALE)", async () => {
  const { accounts, config } = buildWorld();
  await assert.rejects(W.fetchLivePoolSnapshot({ config, rpc: mockRpc(accounts, { headLead: 11n }) }), { code: "SNAPSHOT_STALE" });
  const doc = await W.fetchLivePoolSnapshot({ config, rpc: mockRpc(accounts, { headLead: 10n }) });
  assert.equal(doc.headSlot, START_SLOT + 10n);
});

test("read-only RPC: only getMultipleAccounts / getSlot / getEpochInfo, refused before fetch", async () => {
  let fetches = 0;
  const fetchImpl = async () => {
    fetches += 1;
    return { ok: true, status: 200, json: async () => ({ jsonrpc: "2.0", id: 1, result: 123 }) };
  };
  const client = W.createSnapshotRpcClient({ rpcUrls: ["https://rpc.example.invalid/?api-key=abc"], fetchImpl });
  for (const m of ["sendTransaction", "requestAirdrop", "simulateTransaction", "getProgramAccounts", "", null]) {
    await assert.rejects(client.call(m, []), { code: "READ_ONLY_RPC_VIOLATION" });
  }
  assert.equal(fetches, 0);
  assert.equal(await client.call("getSlot", []), 123);
  assert.equal(await client.call("getEpochInfo", []), 123);
  assert.equal(fetches, 2);
  assert.throws(() => W.createSnapshotRpcClient({ rpcUrls: ["http://rpc.example.invalid"], fetchImpl }), { code: "CONFIG_INVALID" });
  assert.ok(W.createSnapshotRpcClient({ rpcUrls: ["http://127.0.0.1:8899"], fetchImpl }));
  const failing = W.createSnapshotRpcClient({
    rpcUrls: ["https://rpc.example.invalid/?api-key=supersecretvalue"],
    fetchImpl: async () => ({ ok: false, status: 503 }),
  });
  await assert.rejects(failing.call("getSlot", []), (err) => err.code === "RPC_FAILED" && !err.message.includes("supersecretvalue"));
  // An injected client is wrapped by the same allowlist.
  const { accounts, config } = buildWorld();
  const sneaky = mockRpc(accounts);
  const orig = sneaky.call;
  let forwarded = 0;
  sneaky.call = (m, p) => {
    forwarded += 1;
    return orig(m, p);
  };
  await W.fetchLivePoolSnapshot({ config, rpc: sneaky });
  assert.ok(sneaky.log.every((c) => W.SNAPSHOT_READ_ONLY_RPC_METHODS.has(c.method)));
  assert.equal(forwarded, sneaky.log.length);
});

test("Hard Line 5: Drift in the config refuses before any RPC; a Drift-owned account refuses the snapshot", async () => {
  const { accounts, config } = buildWorld();
  const rpc = mockRpc(accounts);
  const withDrift = structuredClone(config);
  withDrift.lsts[0].pools.push({ dexVenue: "orca_whirlpool", address: DRIFT_PROGRAM_ID });
  await assert.rejects(W.fetchLivePoolSnapshot({ config: withDrift, rpc }), { code: "BLOCKED_PROTOCOL_DRIFT" });
  const named = structuredClone(config);
  named.lsts[0].sanctum.venue = "drift_vault";
  await assert.rejects(W.fetchLivePoolSnapshot({ config: named, rpc }), { code: "BLOCKED_PROTOCOL_DRIFT" });
  assert.equal(rpc.log.length, 0);
  const owned = new Map(accounts);
  const res = config.kaminoWsolReserve.address;
  owned.set(res, { owner: DRIFT_PROGRAM_ID, data: accounts.get(res).data });
  await assert.rejects(W.fetchLivePoolSnapshot({ config, rpc: mockRpc(owned) }), { code: "BLOCKED_PROTOCOL_DRIFT" });
});

test("reserve, stake pool and pool problems fail closed", async () => {
  const notMain = buildWorld({ reserve: { market: key("other-market") } });
  await assert.rejects(W.fetchLivePoolSnapshot({ config: notMain.config, rpc: mockRpc(notMain.accounts) }), { code: "KLEND_MARKET_UNVERIFIED" });
  const notWsol = buildWorld({ reserve: { mint: JITOSOL } });
  await assert.rejects(W.fetchLivePoolSnapshot({ config: notWsol.config, rpc: mockRpc(notWsol.accounts) }), { code: "KLEND_RESERVE_NOT_WSOL" });
  const paused = buildWorld({ reserve: { status: 1 } });
  await assert.rejects(W.fetchLivePoolSnapshot({ config: paused.config, rpc: mockRpc(paused.accounts) }), { code: "KLEND_RESERVE_NOT_ACTIVE" });
  const disabled = buildWorld({ reserve: { flashLoanFeeSf: KAMINO_U64_MAX } });
  const dd = await W.fetchLivePoolSnapshot({ config: disabled.config, rpc: mockRpc(disabled.accounts) });
  assert.deepEqual([dd.kaminoWsolReserve.flashLoansEnabled, dd.kaminoWsolReserve.flashLoanFeeBps], [false, null]);

  const stale = buildWorld({ stakeEpoch: EPOCH - 1n });
  const sd = await W.fetchLivePoolSnapshot({ config: stale.config, rpc: mockRpc(stale.accounts) });
  assert.equal(sd.lsts.length, 0);
  assert.equal(sd.rejections[0].reason, "STAKE_POOL_NOT_UPDATED");

  const w = buildWorld();
  const swapped = new Map(w.accounts);
  swapped.set(w.addrs.orca, acct(W.RAYDIUM_CLMM_PROGRAM_ID, w.accounts.get(w.addrs.orca).data)); // wrong owner
  const ammCfg = w.accounts.get(w.addrs.rayCfg);
  swapped.set(w.addrs.rayCfg, acct(ammCfg.owner, encodeRaydiumAmmConfig({ tradeFeeRate: 100n, tickSpacing: 60n }))); // mismatched spacing
  swapped.delete(w.addrs.dlmm[0]); // missing pool
  const pd = await W.fetchLivePoolSnapshot({ config: w.config, rpc: mockRpc(swapped) });
  assert.equal(pd.lsts[0].pools.length, 0);
  assert.deepEqual(pd.rejections.map((r) => r.reason).sort(), ["ACCOUNT_MISSING", "AMM_CONFIG_MISMATCH", "WRONG_OWNER"]);

  assert.throws(() => W.normalizeWriterConfig({ ...w.config, lsts: [{ ...w.config.lsts[0], lstSymbol: "NOPE" }] }), { code: "UNSUPPORTED_LST" });
  assert.throws(() => W.normalizeWriterConfig({ ...w.config, lsts: [{ ...w.config.lsts[0], pools: [{ dexVenue: "phoenix", address: key("p") }] }] }), {
    code: "UNSUPPORTED_VENUE",
  });
});

test("kernel views stop at the edge of the fetched contiguous arrays", () => {
  const span = 8n * 88n;
  const current = -2816n;
  const ticks = new Map([[current, [{ tickIndex: -2800n, liquidityNet: 5n }]], [current - span, null], [current + span, []]]);
  const sqrt = W.sqrtPriceX64FromTick(-2738n) + 5n;
  const down = W.buildClmmView({ sqrtPriceX64: sqrt, liquidity: 10n ** 13n, tickCurrent: -2738n, feePpm: 100n, aToB: true, arrays: ticks, current, span });
  assert.equal(down.coverageTick, current); // next array down missing: stop at this array's start
  assert.equal(down.view.sqrtPriceLimitX64, W.sqrtPriceX64FromTick(current));
  const up = W.buildClmmView({ sqrtPriceX64: sqrt, liquidity: 10n ** 13n, tickCurrent: -2738n, feePpm: 100n, aToB: false, arrays: ticks, current, span });
  assert.equal(up.coverageTick, current + 2n * span);
  const none = W.buildClmmView({ sqrtPriceX64: sqrt, liquidity: 1n, tickCurrent: -2738n, feePpm: 100n, aToB: true, arrays: new Map(), current, span });
  assert.deepEqual([none.view, none.reason], [null, "CURRENT_TICK_ARRAY_MISSING"]);
});

// ----------------------------------------------------------------------------- atomic writer

function tmpDir() {
  return fs.mkdtempSync(path.join(os.tmpdir(), "w67max-snap-"));
}

test("atomic write: round trip, decimal strings, LF, 0600, no temp files left", async () => {
  const { accounts, config } = buildWorld();
  const doc = await W.fetchLivePoolSnapshot({ config, rpc: mockRpc(accounts), nowMs: () => 1_800_000_000_000 });
  const dir = tmpDir();
  const file = path.join(dir, "nested", "live_pool_snapshot.json");
  const res = W.writeLivePoolSnapshotAtomic(file, doc);
  assert.equal(res.file, path.resolve(file));
  const raw = fs.readFileSync(file, "utf8");
  assert.ok(raw.endsWith("\n") && !raw.includes("\r"));
  assert.equal(res.sha256, crypto.createHash("sha256").update(raw).digest("hex"));
  const back = W.readLivePoolSnapshotFile(file);
  assert.deepEqual(back, toJson(doc));
  assert.equal(back.asOfMs, 1_800_000_000_000);
  assert.equal(back.kaminoWsolReserve.flashLoanFeeBps, "1");
  if (process.platform !== "win32") assert.equal(fs.statSync(file).mode & 0o777, 0o600);
  // Second write replaces atomically.
  W.writeLivePoolSnapshotAtomic(file, { ...doc, asOfMs: 1_800_000_000_500 });
  assert.equal(W.readLivePoolSnapshotFile(file).asOfMs, 1_800_000_000_500);
  assert.deepEqual(fs.readdirSync(path.dirname(file)), ["live_pool_snapshot.json"]);
  assert.throws(() => W.writeLivePoolSnapshotAtomic(file, { ...doc, schema: "other" }), { code: "SNAPSHOT_SCHEMA_MISMATCH" });
  assert.throws(() => W.writeLivePoolSnapshotAtomic(file, { ...doc, asOfMs: 1.5 }), { code: "SNAPSHOT_SCHEMA_MISMATCH" });
  fs.rmSync(dir, { recursive: true, force: true });
});

test("atomic write: a crash mid-write keeps the previous document and removes the temp file", async () => {
  const { accounts, config } = buildWorld();
  const doc = await W.fetchLivePoolSnapshot({ config, rpc: mockRpc(accounts), nowMs: () => 1_800_000_000_000 });
  const dir = tmpDir();
  const file = path.join(dir, "snap.json");
  W.writeLivePoolSnapshotAtomic(file, doc);
  const before = fs.readFileSync(file, "utf8");
  const crashing = { ...fs, writeSync: () => { throw Object.assign(new Error("disk full"), { code: "ENOSPC" }); } };
  assert.throws(() => W.writeLivePoolSnapshotAtomic(file, { ...doc, asOfMs: 1_800_000_009_999 }, { fsImpl: crashing }), { code: "ENOSPC" });
  assert.equal(fs.readFileSync(file, "utf8"), before);
  const failingRename = { ...fs, renameSync: () => { throw Object.assign(new Error("cross-device"), { code: "EXDEV" }); } };
  assert.throws(() => W.writeLivePoolSnapshotAtomic(file, doc, { fsImpl: failingRename }), { code: "EXDEV" });
  assert.deepEqual(fs.readdirSync(dir), ["snap.json"]);
  fs.rmSync(dir, { recursive: true, force: true });
});

test("atomic write refuses a symlinked target and a directory target", async (t) => {
  const { accounts, config } = buildWorld();
  const doc = await W.fetchLivePoolSnapshot({ config, rpc: mockRpc(accounts) });
  const dir = tmpDir();
  fs.mkdirSync(path.join(dir, "adir"));
  assert.throws(() => W.writeLivePoolSnapshotAtomic(path.join(dir, "adir"), doc), { code: "SNAPSHOT_PATH_UNSAFE" });
  const victim = path.join(dir, "victim.txt");
  fs.writeFileSync(victim, "keep");
  const link = path.join(dir, "link.json");
  try {
    fs.symlinkSync(victim, link, "file");
  } catch (err) {
    fs.rmSync(dir, { recursive: true, force: true });
    t.skip(`symlinks unavailable here (${err.code})`);
    return;
  }
  assert.throws(() => W.writeLivePoolSnapshotAtomic(link, doc), { code: "SNAPSHOT_PATH_UNSAFE" });
  assert.throws(() => W.readLivePoolSnapshotFile(link), { code: "SNAPSHOT_PATH_UNSAFE" });
  assert.equal(fs.readFileSync(victim, "utf8"), "keep");
  fs.rmSync(dir, { recursive: true, force: true });
});

// ----------------------------------------------------------------------------- review fixes (P1-1..3, Hard Line 5, P2-1..5)

const DSOL = W.DRIFT_DSOL_MINT;

test("P1-1: phase B behind phase A, a snapshot ahead of the head slot, and a Clock outside the chunk slots all refuse", async () => {
  const { accounts, config } = buildWorld();
  // Phase A answered at S + 5, phase B at S + 3: a regression behind minContextSlot.
  await assert.rejects(W.fetchLivePoolSnapshot({ config, rpc: mockRpc(accounts, { ctxSlots: [START_SLOT + 5n, START_SLOT + 3n] }) }), {
    code: "SNAPSHOT_SLOT_SKEW",
  });
  // Future slot: the accounts claim a slot the head has not reached.
  await assert.rejects(W.fetchLivePoolSnapshot({ config, rpc: mockRpc(accounts, { headSlot: START_SLOT - 1n }) }), { code: "SNAPSHOT_SLOT_SKEW" });
  // Clock must sit inside [minSlot, maxSlot] exactly: lagging by one slot is refused even within maxSlotSpread.
  await assert.rejects(W.fetchLivePoolSnapshot({ config, rpc: mockRpc(accounts, { clockSlotDelta: -1n }) }), { code: "SNAPSHOT_SLOT_SKEW" });
  await assert.rejects(W.fetchLivePoolSnapshot({ config, rpc: mockRpc(accounts, { clockSlotDelta: 1n }) }), { code: "SNAPSHOT_SLOT_SKEW" });
  const noClock = new Map(accounts);
  noClock.delete(W.SYSVAR_CLOCK_ADDRESS);
  await assert.rejects(W.fetchLivePoolSnapshot({ config, rpc: mockRpc(noClock) }), { code: "ACCOUNT_MISSING" });
  // Phase B is pinned to phase A's slot.
  const rpc = mockRpc(accounts, { ctxSlots: [START_SLOT, START_SLOT + 1n] });
  const doc = await W.fetchLivePoolSnapshot({ config, rpc });
  assert.equal(doc.slot, START_SLOT + 1n);
  const gma = rpc.log.filter((c) => c.method === "getMultipleAccounts");
  assert.equal(gma[0].params[1].minContextSlot, undefined);
  assert.equal(gma[1].params[1].minContextSlot, Number(START_SLOT));
});

test("P1-2: DLMM bin step / bin id bounds and kernel-range bin prices", () => {
  assert.throws(() => W.dlmmPriceX64FromBinId(0, 10_001), { code: "INVALID_BIN_STEP" });
  assert.throws(() => W.dlmmPriceX64FromBinId(443_637, 1), { code: "BIN_ID_OUT_OF_RANGE" });
  assert.throws(() => W.dlmmPriceX64FromBinId(-443_637, 1), { code: "BIN_ID_OUT_OF_RANGE" });
  assert.throws(() => W.dlmmPriceX64FromBinId(64, 10_000), { code: "BIN_PRICE_OUT_OF_RANGE" }); // 2^64 * 2^64 > u128::MAX
  assert.throws(() => W.dlmmPriceX64FromBinId(-65, 10_000), { code: "BIN_PRICE_OUT_OF_RANGE" }); // floors to 0
  assert.equal(W.dlmmPriceX64FromBinId(63, 10_000), 1n << 127n);
  const f = { activeId: 60n, binStep: 10_000n, mintX: WSOL, mintY: JITOSOL, reserveX: key("rx"), reserveY: key("ry") };
  assert.throws(() => W.decodeLbPair(acct(W.METEORA_DLMM_PROGRAM_ID, encodeLbPair({ ...f, binStep: 10_001n }))), { code: "INVALID_BIN_STEP" });
  assert.throws(() => W.decodeLbPair(acct(W.METEORA_DLMM_PROGRAM_ID, encodeLbPair({ ...f, activeId: 443_637n }))), { code: "BIN_ID_OUT_OF_RANGE" });
  const pairKey = key("wide-pair");
  const pair = W.decodeLbPair(acct(W.METEORA_DLMM_PROGRAM_ID, encodeLbPair(f)));
  const binFn = (id) => ({ x: id >= 60n ? 1n : 0n, y: id <= 60n ? 1n : 0n, storePrice: false }); // 1-unit reserves keep maxIn within u64 at 2^124 prices
  const binArrays = new Map(
    [-1n, 0n, 1n].map((i) => [i, W.decodeBinArray(acct(W.METEORA_DLMM_PROGRAM_ID, encodeBinArray(pairKey, i, 10_000n, binFn)), { lbPair: pairKey })]),
  );
  const up = W.buildDlmmView({ pair, binArrays, clockUnixTs: 1_800_000_000n, swapForY: false });
  assert.equal(up.reason, "BIN_RANGE_END");
  assert.deepEqual(up.view.bins.map((b) => b.binId), [60n, 61n, 62n, 63n]); // bin 64's price would exceed u128::MAX
  for (const b of up.view.bins) assert.ok(W.isKernelBinPrice(b.priceX64));
  assert.ok(solanaDlmmQuote(10n, up.view)); // the exact kernel accepts every emitted bin
  const down = W.buildDlmmView({ pair, binArrays, clockUnixTs: 1_800_000_000n, swapForY: true });
  for (const b of down.view.bins) assert.ok(W.isKernelBinPrice(b.priceX64));
  assert.equal(down.view.bins.at(-1).binId, -64n); // bin -65 floors to a zero price: coverage stops before it
});

test("P1-3: a zero fair value or a zero DEX mid is isolated in rejections, never a division-by-zero crash", async () => {
  const w = buildWorld();
  const sp = new Map(w.accounts);
  sp.set(w.addrs.stakePool, acct(W.SPL_STAKE_POOL_PROGRAM_ID, encodeStakePool({
    poolMint: JITOSOL, totalLamports: 1n, poolTokenSupply: 1_000_000_000_000_000_000n, lastUpdateEpoch: EPOCH,
  })));
  const d1 = await W.fetchLivePoolSnapshot({ config: w.config, rpc: mockRpc(sp) });
  assert.equal(d1.lsts.length, 0);
  assert.equal(d1.rejections[0].reason, "STAKE_POOL_FAIR_VALUE_OUT_OF_RANGE");

  // Raydium pool (WSOL = token 1) priced at the bottom of the tick range: SOL per LST floors to 0 at WAD scale.
  const mid = new Map(w.accounts);
  const tick = -443_600n;
  mid.set(w.addrs.ray, acct(W.RAYDIUM_CLMM_PROGRAM_ID, encodeRaydiumPool({
    ammConfig: w.addrs.rayCfg, mint0: JITOSOL, mint1: WSOL, vault0: key("ray-vault-0"), vault1: key("ray-vault-1"), tickSpacing: 1n,
    liquidity: 4_000_000_000_000n, sqrtPriceX64: W.sqrtPriceX64FromTick(tick) + 1n, tickCurrent: tick,
  })));
  for (const s of W.tickArrayStarts(tick, 1n, W.RAYDIUM_TICK_ARRAY_SIZE, 2).starts) {
    mid.set(W.raydiumTickArrayAddress(w.addrs.ray, s), acct(W.RAYDIUM_CLMM_PROGRAM_ID, encodeRaydiumTickArray(w.addrs.ray, s, 1n, [])));
  }
  const d2 = await W.fetchLivePoolSnapshot({ config: w.config, rpc: mockRpc(mid) });
  assert.deepEqual(d2.rejections.map((r) => r.reason), ["MID_PRICE_OUT_OF_RANGE"]);
  assert.deepEqual(d2.lsts[0].pools.map((p) => p.dexVenue), ["orca_whirlpool", "meteora_dlmm"]);
  assert.equal(d2.spreads.dexToDex.length, 2);
});

test("Hard Line 5: Drift's dSOL is refused by symbol and by mint, in config and on chain", async () => {
  assert.equal(W.isDriftLst("dSOL"), true);
  assert.equal(W.isDriftLst("DSOL"), true);
  assert.equal(W.isDriftLst(DSOL), true);
  assert.equal(W.isDriftLst("JitoSOL"), false);
  assert.equal(DSOL, SUPPORTED_LSTS.dSOL.mint); // still in the shared scanner list, refused here
  const w = buildWorld();
  const rpc = mockRpc(w.accounts);
  for (const symbol of ["dSOL", "dsol", "DSOL"]) {
    const c = structuredClone(w.config);
    c.lsts[0].lstSymbol = symbol;
    await assert.rejects(W.fetchLivePoolSnapshot({ config: c, rpc }), { code: "BLOCKED_PROTOCOL_DRIFT" });
  }
  const byMint = structuredClone(w.config);
  byMint.lsts[0].stakePool.address = DSOL;
  await assert.rejects(W.fetchLivePoolSnapshot({ config: byMint, rpc }), { code: "BLOCKED_PROTOCOL_DRIFT" });
  assert.equal(rpc.log.length, 0); // refused before any RPC
  // On chain: a configured pool that actually trades dSOL, or a stake pool minting dSOL, refuses the snapshot.
  const pool = new Map(w.accounts);
  pool.set(w.addrs.orca, acct(W.ORCA_WHIRLPOOL_PROGRAM_ID, encodeWhirlpool({
    tickSpacing: 8n, feeRate: 100n, liquidity: 1n, sqrtPrice: W.sqrtPriceX64FromTick(-2738n) + 1n, tickCurrentIndex: -2738n,
    mintA: WSOL, vaultA: key("orca-vault-a"), mintB: DSOL, vaultB: key("orca-vault-b"),
  })));
  await assert.rejects(W.fetchLivePoolSnapshot({ config: w.config, rpc: mockRpc(pool) }), { code: "BLOCKED_PROTOCOL_DRIFT" });
  const sp = new Map(w.accounts);
  sp.set(w.addrs.stakePool, acct(W.SPL_STAKE_POOL_PROGRAM_ID, encodeStakePool({
    poolMint: DSOL, totalLamports: 2n, poolTokenSupply: 1n, lastUpdateEpoch: EPOCH,
  })));
  await assert.rejects(W.fetchLivePoolSnapshot({ config: w.config, rpc: mockRpc(sp) }), { code: "BLOCKED_PROTOCOL_DRIFT" });
});

test("P2-1: Raydium openTime in the future and an unknown DLMM activationType are refused", async () => {
  const w = buildWorld();
  const m = new Map(w.accounts);
  const rayTick = 2734n;
  m.set(w.addrs.ray, acct(W.RAYDIUM_CLMM_PROGRAM_ID, encodeRaydiumPool({
    ammConfig: w.addrs.rayCfg, mint0: JITOSOL, mint1: WSOL, vault0: key("ray-vault-0"), vault1: key("ray-vault-1"), tickSpacing: 1n,
    liquidity: 4_000_000_000_000n, sqrtPriceX64: W.sqrtPriceX64FromTick(rayTick) + 777n, tickCurrent: rayTick, openTime: UNIX + 1n,
  })));
  const d = await W.fetchLivePoolSnapshot({ config: w.config, rpc: mockRpc(m) });
  assert.deepEqual(d.rejections.map((r) => r.reason), ["POOL_NOT_ACTIVATED"]);
  const f = { activeId: 0n, binStep: 1n, mintX: WSOL, mintY: JITOSOL, reserveX: key("rx"), reserveY: key("ry") };
  assert.throws(() => W.decodeLbPair(acct(W.METEORA_DLMM_PROGRAM_ID, encodeLbPair({ ...f, activationType: 2 }))), { code: "ACCOUNT_DATA_INVALID" });
  assert.equal(W.decodeLbPair(acct(W.METEORA_DLMM_PROGRAM_ID, encodeLbPair({ ...f, activationType: 1 }))).activationType, 1n);
});

test("P2-2: symlinked or non-directory ancestors, POSIX-only fchmod tolerance, and an fd-based reader", async (t) => {
  const { accounts, config } = buildWorld();
  const doc = await W.fetchLivePoolSnapshot({ config, rpc: mockRpc(accounts) });
  const dir = tmpDir();
  const plain = path.join(dir, "plain-file");
  fs.writeFileSync(plain, "x");
  assert.throws(() => W.writeLivePoolSnapshotAtomic(path.join(plain, "sub", "snap.json"), doc), { code: "SNAPSHOT_PATH_UNSAFE" });
  // fchmod failure is tolerated only on Windows.
  const noChmod = { ...fs, fchmodSync: () => { throw Object.assign(new Error("EPERM"), { code: "EPERM" }); } };
  const target = path.join(dir, "snap.json");
  if (process.platform === "win32") {
    assert.ok(W.writeLivePoolSnapshotAtomic(target, doc, { fsImpl: noChmod }).bytes > 0);
  } else {
    assert.throws(() => W.writeLivePoolSnapshotAtomic(target, doc, { fsImpl: noChmod }), { code: "EPERM" });
    W.writeLivePoolSnapshotAtomic(target, doc);
  }
  // The reader goes through one opened descriptor (fstat + read), never a path-based readFileSync.
  const noPathRead = { ...fs, readFileSync: () => { throw new Error("path read used"); } };
  assert.equal(W.readLivePoolSnapshotFile(target, { fsImpl: noPathRead }).schema, W.POOL_SNAPSHOT_SCHEMA);
  assert.throws(() => W.readLivePoolSnapshotFile(target, { maxBytes: 10 }), { code: "SNAPSHOT_PATH_UNSAFE" });
  const realDir = path.join(dir, "real");
  fs.mkdirSync(realDir);
  const linkDir = path.join(dir, "linkdir");
  try {
    fs.symlinkSync(realDir, linkDir, "dir");
  } catch (err) {
    fs.rmSync(dir, { recursive: true, force: true });
    t.skip(`symlinks unavailable here (${err.code})`);
    return;
  }
  assert.throws(() => W.writeLivePoolSnapshotAtomic(path.join(linkDir, "nested", "snap.json"), doc), { code: "SNAPSHOT_PATH_UNSAFE" });
  assert.deepEqual(fs.readdirSync(realDir), []);
  fs.rmSync(dir, { recursive: true, force: true });
});

test("P2-3: Token-2022 pool vaults and a non-SPL / non-9-decimal KLend reserve are refused", async () => {
  const w = buildWorld();
  const m = new Map(w.accounts);
  const vault = key("orca-vault-a");
  m.set(vault, acct(W.SPL_TOKEN_2022_PROGRAM_ID, Buffer.concat([encodeTokenAccount(WSOL, w.addrs.orca, 1n), Buffer.alloc(2)])));
  const d = await W.fetchLivePoolSnapshot({ config: w.config, rpc: mockRpc(m) });
  assert.deepEqual(d.rejections.map((r) => r.reason), ["TOKEN_2022_UNSUPPORTED"]);
  const t22 = buildWorld({ reserve: { tokenProgram: W.SPL_TOKEN_2022_PROGRAM_ID } });
  await assert.rejects(W.fetchLivePoolSnapshot({ config: t22.config, rpc: mockRpc(t22.accounts) }), { code: "KLEND_RESERVE_TOKEN_MISMATCH" });
  const dec = buildWorld({ reserve: { decimals: 6n } });
  await assert.rejects(W.fetchLivePoolSnapshot({ config: dec.config, rpc: mockRpc(dec.accounts) }), { code: "KLEND_RESERVE_TOKEN_MISMATCH" });
});

test("P2-4: a pool's slot is the oldest slot across its own accounts", () => {
  const w = buildWorld();
  const config = W.normalizeWriterConfig(w.config);
  const newer = START_SLOT + 2n;
  const slots = new Map([...w.accounts.keys()].map((k) => [k, newer]));
  slots.set(key("orca-vault-b"), START_SLOT); // one vault came from an older chunk
  slots.set(W.raydiumTickArrayAddress(w.addrs.ray, W.tickArrayStarts(2734n, 1n, W.RAYDIUM_TICK_ARRAY_SIZE, 0).current), START_SLOT + 1n);
  const doc = W.buildLivePoolSnapshot({ config, accounts: w.accounts, accountSlots: slots, slot: START_SLOT, observedAtMs: 1 });
  const [orca, ray, dl] = doc.lsts[0].pools;
  assert.equal(orca.slot, START_SLOT);
  assert.equal(ray.slot, START_SLOT + 1n);
  assert.equal(dl.slot, newer);
});

test("P2-5: strict base64 account data, safe minContextSlot, and out-of-range current ticks are refused", async () => {
  const { accounts, config } = buildWorld();
  const notString = mockRpc(accounts, { mutate: (k, v) => (k === W.SYSVAR_CLOCK_ADDRESS ? { ...v, data: [123, "base64"] } : v) });
  await assert.rejects(W.fetchLivePoolSnapshot({ config, rpc: notString }), { code: "RPC_MALFORMED" });
  for (const bad of ["abc$", "abc", "ab=c", "a===", " QUJD"]) {
    const rpc = mockRpc(accounts, { mutate: (k, v) => (k === W.SYSVAR_CLOCK_ADDRESS ? { ...v, data: [bad, "base64"] } : v) });
    await assert.rejects(W.fetchLivePoolSnapshot({ config, rpc }), { code: "RPC_MALFORMED" }, bad);
  }
  let calls = 0;
  const call = async () => {
    calls += 1;
    return { context: { slot: 1 }, value: [null] };
  };
  await assert.rejects(W.getAccountsChunked(call, [W.SYSVAR_CLOCK_ADDRESS], { minContextSlot: 1n << 60n }), { code: "RPC_MALFORMED" });
  assert.equal(calls, 0);
  const wpFix = { tickSpacing: 8n, feeRate: 100n, liquidity: 1n, sqrtPrice: 1n << 64n, mintA: WSOL, vaultA: key("a"), mintB: JITOSOL, vaultB: key("b") };
  assert.throws(() => W.decodeWhirlpool(acct(W.ORCA_WHIRLPOOL_PROGRAM_ID, encodeWhirlpool({ ...wpFix, tickCurrentIndex: 443_637n }))), {
    code: "TICK_OUT_OF_RANGE",
  });
  assert.throws(() => W.decodeRaydiumPoolState(acct(W.RAYDIUM_CLMM_PROGRAM_ID, encodeRaydiumPool({
    ammConfig: key("c"), mint0: JITOSOL, mint1: WSOL, vault0: key("v0"), vault1: key("v1"), tickSpacing: 1n, liquidity: 1n,
    sqrtPriceX64: 1n << 64n, tickCurrent: -443_637n,
  }))), { code: "TICK_OUT_OF_RANGE" });
  assert.throws(() => W.assertCurrentTick(-443_637), { code: "TICK_OUT_OF_RANGE" });
  assert.equal(W.assertCurrentTick(443_636), 443_636n);
});
