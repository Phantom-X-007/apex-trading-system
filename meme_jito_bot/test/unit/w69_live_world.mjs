// Test double for the W69 deep-pass suite: a pump.fun-shaped fake world (fake RPC + Block Engine + swap provider) whose
// landed bundles apply their simulated post-state to the chain. Not a test file itself (no `.test.mjs` suffix).
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { createMemeLiveRuntime } from '../../meme_live_executor.mjs';
import * as S from '../../../sol_jito_bot/sol_live_tx_signer.mjs';
import { createAtaIdempotentIx } from '../../../sol_jito_bot/sol_live_executor.mjs';
import * as F from '../../../sol_jito_bot/test/helpers/fake_solana_network.mjs';
import { withConfirmedTx } from './w67_live_risk_helpers.mjs';

export const SEED = 'w69-meme-deep-pass';
export const SIGNER = S.solanaSignerFromSeed(F.seedFor(SEED));
export const PAYER = SIGNER.publicKey;
export const STAKE = 200_000_000n;
export const START_SOL = 20_000_000_000n;

export function temp(t, prefix = 'apex-w69-meme-') {
  const dir = mkdtempSync(join(tmpdir(), prefix));
  t?.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

/** An initialized 82-byte SPL Token mint; `mintAuthority: true` sets the mint_authority COption tag (bytes 0..4) to Some. */
export function mintData({ mintAuthority = false } = {}) {
  const buf = Buffer.alloc(82);
  buf[45] = 1;
  if (mintAuthority) buf.writeUInt32LE(1, 0);
  return buf;
}

/**
 * `tune` is mutable: `minOut(out, slippageBps)` overrides the provider's quoted minimum out, `fill(out)` the units the
 * encoded buy really delivers, `out(amount)` the units a buy quote promises, `onQuote()` runs inside every quote and
 * `onSimulate()` inside every simulation (e.g. to advance a fake clock), and `tip` drives the Jito tip-floor endpoint:
 * `{ mode: 'ok' | 'hang', delayMs, calls }`. `drop(sig)` makes `landAll()` skip a bundle that never landed.
 *
 * Slots and commitment (W69 round 3): `landAll()` lands each bundle at the next slot and advances the chain to it, so a
 * confirmed read carries a context slot >= the landed slot, as a healthy RPC does. `finality` is mutable:
 * `lagSlots` (default 0) makes a `finalized` getMultipleAccounts answer as of `slot - lagSlots` (account values replayed
 * back through every landing past that slot), `omitContextSlot` drops `context` from finalized reads, and
 * `confirmedLag` (default 0) does the same for the next N `confirmed` reads only (a lagging failover RPC).
 *
 * W69 round 9: the chain honours the sell's balance assertion (tokenBalanceAssertIx, a self TransferChecked) as SPL Token
 * does: a simulation, or a landing, where the account holds fewer units than asserted fails with InsufficientFunds
 * (custom error 1) and changes nothing. `landAll()` lands such a bundle as FAILED (err set), so a test sees exactly
 * which attempt the chain refused.
 */
/** The balance assertion a transaction carries ({ index, account, minUnits }), or null. */
export function balanceAssertOf(tx) {
  const keys = tx.message.staticAccountKeys;
  for (const [index, ix] of tx.message.compiledInstructions.entries()) {
    const program = keys[ix.programIdIndex];
    if ((program === S.SPL_TOKEN_PROGRAM_ID || program === S.SPL_TOKEN_2022_PROGRAM_ID) && ix.data.length === 10 && ix.data[0] === 12
      && ix.accountKeyIndexes[0] === ix.accountKeyIndexes[2]) {
      return { index, account: keys[ix.accountKeyIndexes[0]], minUnits: ix.data.readBigUInt64LE(1) };
    }
  }
  return null;
}
const INSUFFICIENT_FUNDS = (index) => ({ InstructionError: [index, { Custom: 1 }] });

export function world(tune = {}) {
  const sims = new Map();
  const confirmed = new Map();
  const value = new Map();
  tune.tip ??= { mode: 'ok', delayMs: 0, calls: 0 };
  const ataOf = (mint) => S.getAssociatedTokenAddress({ owner: PAYER, mint, tokenProgram: S.SPL_TOKEN_PROGRAM_ID });
  const held = (acct) => (acct ? BigInt(acct.data.readBigUInt64LE(64)) : 0n);
  const net = F.createFakeSolanaNetwork({
    tipFloorSol: '0.0001',
    simulate: ({ tx, pre, verified }) => {
      const keys = tx.message.staticAccountKeys;
      const tip = tx.message.compiledInstructions.at(-1).data.readBigUInt64LE(4);
      const swap = tx.message.compiledInstructions.find((ix) => keys[ix.programIdIndex] === S.PUMP_FUN_PROGRAM_ID);
      const buy = swap.data.subarray(0, 8).equals(S.anchorDiscriminator('buy'));
      const mint = keys[swap.accountKeyIndexes[2]];
      const [a, b] = [swap.data.readBigUInt64LE(8), swap.data.readBigUInt64LE(16)];
      const post = new Map(pre);
      const payer = pre.get(PAYER);
      const units = held(pre.get(ataOf(mint)));
      const fee = 25_000n;
      tune.onSimulate?.({ buy, mint });
      const assertion = balanceAssertOf(tx);
      if (assertion && held(pre.get(assertion.account) ?? net.accounts.get(assertion.account)) < assertion.minUnits) {
        return { err: INSUFFICIENT_FUNDS(assertion.index), unitsConsumed: 5_000 };
      }
      post.set(PAYER, { ...payer, lamports: buy ? payer.lamports - b - tip - fee - 2_039_280n : payer.lamports + b - tip - fee });
      post.set(ataOf(mint), { lamports: 2_039_280n, owner: S.SPL_TOKEN_PROGRAM_ID, data: F.tokenAccountData({ mint, owner: PAYER, amount: buy ? units + a : units - a }) });
      sims.set(verified.txSignature, { post, mint, assertion });
      return { post, unitsConsumed: 180_000 };
    },
  });
  net.setAccount(PAYER, { lamports: START_SOL });
  const provider = {
    last: null,
    quotes: 0,
    async quote({ inputMint, outputMint, amount, slippageBps }) {
      const buy = inputMint === S.WSOL_MINT;
      const mint = buy ? outputMint : inputMint;
      const out = buy ? (tune.out ? tune.out(BigInt(amount)) : BigInt(amount) * 1_000n) : (BigInt(amount) * (value.get(mint) ?? 1_000n)) / 1_000_000n;
      this.last = { buy, mint };
      this.quotes += 1;
      await tune.onQuote?.({ buy, mint });
      const honest = (out * (10_000n - BigInt(slippageBps))) / 10_000n;
      return { inAmount: BigInt(amount), outAmount: out, minOutAmount: buy && tune.minOut ? tune.minOut(out, BigInt(slippageBps)) : honest };
    },
    async swapInstructions({ quote, userPublicKey }) {
      const { buy, mint } = this.last;
      const data = Buffer.concat([S.anchorDiscriminator(buy ? 'buy' : 'sell'), Buffer.alloc(16)]);
      data.writeBigUInt64LE(buy ? (tune.fill ? tune.fill(quote.outAmount) : quote.outAmount) : quote.inAmount, 8);
      data.writeBigUInt64LE(buy ? quote.inAmount : quote.minOutAmount, 16);
      const acct = (label, w = false) => ({ pubkey: F.pubkeyFor(label), isSigner: false, isWritable: w });
      return {
        setupInstructions: [createAtaIdempotentIx({ payer: userPublicKey, mint, tokenProgram: S.SPL_TOKEN_PROGRAM_ID })],
        swapInstruction: S.normalizeInstruction({ programId: S.PUMP_FUN_PROGRAM_ID, accounts: [
          acct('pump-global'), acct('pump-fee-recipient', true), { pubkey: mint, isSigner: false, isWritable: false },
          acct('pump-bonding-curve-' + mint, true), acct('pump-curve-ata-' + mint, true),
          { pubkey: ataOf(mint), isSigner: false, isWritable: true }, { pubkey: userPublicKey, isSigner: true, isWritable: true },
          { pubkey: S.SYSTEM_PROGRAM_ID, isSigner: false, isWritable: false }, { pubkey: S.SPL_TOKEN_PROGRAM_ID, isSigner: false, isWritable: false },
          acct('pump-event-authority'), { pubkey: S.PUMP_FUN_PROGRAM_ID, isSigner: false, isWritable: false },
        ], data }),
        cleanupInstructions: [],
        addressLookupTableAddresses: [],
      };
    },
  };
  const tokenBalance = (mint, amount) => [{ accountIndex: 1, mint, owner: PAYER, programId: S.SPL_TOKEN_PROGRAM_ID, uiTokenAmount: { amount: String(amount), decimals: 6 } }];
  const history = []; // { slot, key, prev } per account write at landing, oldest first
  const finality = { lagSlots: 0, omitContextSlot: false, confirmedLagSlots: 1 };
  // W69 (#818): the two providers serve the same chain, so each lags the same `confirmedLag` reads (one counter each)
  const RPCS = [F.FAKE_RPC_URL, F.FAKE_FALLBACK_RPC_URL];
  const lagLeft = new Map(RPCS.map((u) => [u, 0]));
  Object.defineProperty(finality, 'confirmedLag', {
    enumerable: true,
    get: () => Math.max(...lagLeft.values()),
    set: (n) => RPCS.forEach((u) => lagLeft.set(u, n)),
  });
  const landAll = () => {
    for (const bundle of net.calls.sentBundles) for (const sig of bundle.sigs) {
      if (net.signatureStatuses.has(sig) || !sims.has(sig)) continue;
      const { post, mint, assertion } = sims.get(sig);
      const pre = net.accounts.get(PAYER).lamports;
      const preUnits = held(net.accounts.get(ataOf(mint)));
      if (assertion && held(net.accounts.get(assertion.account)) < assertion.minUnits) {
        net.land(sig, { err: INSUFFICIENT_FUNDS(assertion.index) }); // the chain refuses it: nothing changes
        net.state.slot = BigInt(net.signatureStatuses.get(sig).slot);
        confirmed.set(sig, { slot: Number(net.state.slot), pre, post: pre, preTokenBalances: tokenBalance(mint, preUnits), postTokenBalances: tokenBalance(mint, preUnits) });
        continue;
      }
      net.land(sig);
      const slot = BigInt(net.signatureStatuses.get(sig).slot);
      net.state.slot = slot; // the chain tip has reached the landing
      for (const [k, v] of post) if (v) {
        history.push({ slot, key: k, prev: net.accounts.get(k) ?? null });
        net.accounts.set(k, v);
      }
      confirmed.set(sig, { slot: Number(slot), pre, post: net.accounts.get(PAYER).lamports, preTokenBalances: tokenBalance(mint, preUnits), postTokenBalances: tokenBalance(mint, held(net.accounts.get(ataOf(mint)))) });
    }
  };
  /** The account as of `slot`: the current value replayed back through every landing write after that slot. */
  const accountAt = (key, slot) => {
    let value = net.accounts.get(key) ?? null;
    for (let i = history.length - 1; i >= 0; i--) if (history[i].key === key && history[i].slot > slot) value = history[i].prev;
    return value;
  };
  const accountJson = (a) => (a ? { lamports: Number(a.lamports), owner: a.owner, data: [Buffer.from(a.data ?? Buffer.alloc(0)).toString('base64'), 'base64'], executable: false, rentEpoch: 0 } : null);
  const laggedRead = (req, slot, withContext) => new Response(JSON.stringify({
    jsonrpc: '2.0', id: req.id,
    result: { ...(withContext ? { context: { slot: Number(slot) } } : {}), value: req.params[0].map((k) => accountJson(accountAt(k, slot))) },
  }), { status: 200, headers: { 'content-type': 'application/json' } });
  const commitmentFetch = async (url, init) => {
    const u = String(url);
    if (lagLeft.has(u) && typeof init?.body === 'string') {
      const req = JSON.parse(init.body);
      const commitment = req.method === 'getMultipleAccounts' ? req.params?.[1]?.commitment : null;
      const log = u === F.FAKE_RPC_URL ? net.calls.rpc : net.calls.fallbackRpc;
      if (commitment === 'finalized' && (finality.lagSlots > 0 || finality.omitContextSlot)) {
        log.push({ method: req.method, params: req.params });
        return laggedRead(req, net.state.slot - BigInt(finality.lagSlots), !finality.omitContextSlot);
      }
      if (commitment === 'confirmed' && lagLeft.get(u) > 0) {
        lagLeft.set(u, lagLeft.get(u) - 1);
        log.push({ method: req.method, params: req.params });
        return laggedRead(req, net.state.slot - BigInt(finality.confirmedLagSlots), true);
      }
    }
    return net.fetch(url, init);
  };
  // W69 round 5: getTransaction carries the real landed slot; `hiddenTx` makes it answer null (not confirmed anywhere yet).
  const hiddenTx = new Set();
  const rpcFetch = withConfirmedTx(commitmentFetch, PAYER, (sig) => (hiddenTx.has(sig) ? null : confirmed.get(sig) ?? null));
  const hung = [];
  const fetch = async (url, init) => {
    if (String(url) !== F.TIP_FLOOR_URL) return rpcFetch(url, init);
    tune.tip.calls += 1;
    if (tune.tip.mode === 'hang') await new Promise((resolve) => hung.push(resolve));
    else if (tune.tip.delayMs) await new Promise((resolve) => setTimeout(resolve, tune.tip.delayMs));
    return rpcFetch(url, init);
  };
  const addMint = (label, options) => {
    const mint = F.pubkeyFor(label);
    net.setAccount(mint, { lamports: 1_461_600n, owner: S.SPL_TOKEN_PROGRAM_ID, data: mintData(options) });
    return mint;
  };
  return { net, provider, value, landAll, fetch, ataOf, addMint, tune, finality, hiddenTx, drop: (sig) => sims.delete(sig), releaseTip: () => hung.splice(0).forEach((resolve) => resolve()) };
}

export const liveEnv = (extra = {}) => ({
  MEME_JITO_PRIVATE_KEY: JSON.stringify([...F.seedFor(SEED), ...SIGNER.publicKeyBytes]),
  MEME_JITO_RPC_URLS: `${F.FAKE_RPC_URL},${F.FAKE_FALLBACK_RPC_URL}`, // two providers serving the same chain (W69 head quorum)
  MEME_JITO_BLOCK_ENGINE_URLS: F.FAKE_BLOCK_ENGINE_URL,
  ...extra,
});

export async function runtime(t, w, { dir, clock, limits = {}, env = liveEnv() }) {
  const rt = await createMemeLiveRuntime({
    env, stateDir: dir, limits: { maxConcurrent: 3, maxTipLamports: 20_000_000n, ...limits }, fetchImpl: w.fetch,
    signerLockDir: join(dir, 'locks'), haltPaths: [join(dir, 'GLOBAL_HALT'), join(dir, 'HALT')], swapProvider: w.provider, nowFn: () => clock.now,
  });
  t?.after(() => rt.release());
  return rt;
}

/** One decided record carrying a single live entry intent, decided `ageMs` before the fake clock's now. */
export const entryRecord = (mint, clock, { strategy = 'M1', ref = 'launch-' + mint.slice(0, 6), ageMs = 0, budget = STAKE } = {}) => ({
  market: { chain: 'solana', venue: 'pump.fun', asset: mint },
  decision: { slot: 1, ms: clock.now - ageMs, index: 0 },
  actions: [{ kind: 'entry_intent', strategy, budgetLamports: budget, triggerRef: ref }],
});

/** A decoded M1 launch frame (no quote: only the live leg trades). `h1` / `events` / `supply` overrides let a test bend it. */
export function launchFrame(i, t0, { mint, decisionOffsetMs = 10, slotOffset = 0, h1 = {}, events = [], supply = '1000000000000000' } = {}) {
  const at = (slot, ms, index = 0) => ({ slot, ms: t0 + ms, index });
  const base = 1000 + i * 100;
  const decision = at(base + slotOffset, decisionOffsetMs);
  return {
    launch: { kind: 'launch', ref: 'launch-' + i, at: at(base, 0), chain: 'solana', venue: 'pump.fun', asset: mint, deployer: 'dev-' + i,
      supply, earlierSuccess: true, socialsPresent: true, metadataBps: '9000' },
    decision,
    events: [{ kind: 'authority', ref: 'auth-' + i, at: at(base, 0, 1), mintLive: false, freezeLive: false, lpLocked: true },
      ...events.map((event) => ({ at: at(base, 0, 2), ...event }))],
    complete: true,
    h1H2: {
      h1: { observedMs: decision.ms, volumeUsd: '1000', uniqueTraders: 10, baselineVolumePerTraderUsd: '100', perpListed: false,
        circularFlowRatio: '0', sharedFunderRatio: '0', volumeMultiple: '1', holderGrowthRatio: '0.10', roundRepeatRatio: '0', ...h1 },
      h2: { observedMs: decision.ms, previousMs: decision.ms - 60_000, totalSupply: supply, perpListed: false,
        prevClusterBalance: '0', clusterBalance: '0', largestWalletBalance: '0' },
    },
  };
}
