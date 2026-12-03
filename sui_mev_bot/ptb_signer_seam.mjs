/**
 * APEX Sui PTB Signer Interface, Gas Coin Pool N=16 Integration & Lane B Promotion Seam (Pure Lane A).
 *
 * Security & Lane Separation Posture:
 *   - Pure Lane A module: `LIVE_BROADCAST_CAPABLE = false`, `LANE_B_PROMOTION_REQUIRED = true`.
 *   - Holds ZERO private keys, ZERO seed phrases, ZERO signing material, ZERO live broadcast code.
 *   - `enforceDisarmedCli(env)` enforces `SUI_MEV_LIVE_ARMED=0` BEFORE any network or disk I/O
 *     (CLI exits with code `2` on any non-"0" value).
 *   - Packages the production PTB signing/submission seam (atomic N=16 gas-coin leasing, frozen
 *     execution requests with SHA-256 PTB fingerprint, treasury verification, post-verify HALT
 *     re-check, durable `submission_pending` interlock, and equivocation-safe quarantine on
 *     ambiguous outcomes) so a dedicated `<50` LOC Lane B PR can wire a private Sui gRPC signer
 *     once the owner signs off.
 */

import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { epochMs, suiGasMist } from './ptb_builder.mjs';
import { redactUrl } from './sui_rpc.mjs';
import {
  LIVE_BROADCAST_CAPABLE as GAS_POOL_LIVE_BROADCAST_CAPABLE,
  SuiLiveArmViolationError,
  assertSuiDisarmed,
} from './gas_coin_pool_n16.mjs';

export const SUI_SIGNER_SEAM_SCHEMA = 'apex.sui_mev_bot.ptb_signer_seam.v1';
export const LIVE_BROADCAST_CAPABLE = false;
export const LANE_B_PROMOTION_REQUIRED = true;
export const DISARMED_EXIT_CODE = 2;
/** Grace after a frozen request's `expiresAtMs` before an unresolved pending submission is quarantined & cleared. */
export const DEFAULT_PENDING_RECONCILE_GRACE_MS = 120_000;

const stringify = (value) => JSON.stringify(value, (_, entry) => (typeof entry === 'bigint' ? entry.toString() : entry));

/**
 * Fail-closed CLI disarmed guard. Must be called BEFORE any CLI flag side-effects,
 * filesystem directory creation, state reads, or network calls.
 * Throws `SuiLiveArmViolationError` (mapped to exit code `2`) on any non-"0" SUI_MEV_LIVE_ARMED.
 */
export function enforceDisarmedCli(env = process.env) {
  return assertSuiDisarmed(env);
}

/**
 * Default Lane A signer stub: strictly disarmed, holds zero keys, attempts zero broadcasts,
 * and fails closed with `SuiLiveArmViolationError` if invoked to sign/execute.
 */
export function createDisarmedLaneASigner() {
  const broadcastsAttempted = 0;
  return Object.freeze({
    schema: SUI_SIGNER_SEAM_SCHEMA,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    laneBPromotionRequired: LANE_B_PROMOTION_REQUIRED,
    get broadcastsAttempted() {
      return broadcastsAttempted;
    },
    async verifyTreasury() {
      return false;
    },
    async signAndExecute() {
      throw new SuiLiveArmViolationError(
        'LANE_B_PROMOTION_REQUIRED: Pure Lane A signer cannot sign or broadcast live Sui transactions',
      );
    },
    async reconcilePending() {
      return Object.freeze({
        reconciled: false,
        reason: 'LANE_B_PROMOTION_REQUIRED',
        broadcastsAttempted: 0,
      });
    },
    describe() {
      return Object.freeze({
        schema: SUI_SIGNER_SEAM_SCHEMA,
        liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
        laneBPromotionRequired: LANE_B_PROMOTION_REQUIRED,
        gasPoolBroadcastCapable: GAS_POOL_LIVE_BROADCAST_CAPABLE,
        broadcastsAttempted,
      });
    },
  });
}

/**
 * Normalizes either a legacy `(signerFn, verifyTreasuryFn)` callback pair or a structured
 * production `SuiPtbSignerAdapter` object (`{ signAndExecute, verifyTreasury?, reconcilePending? }`)
 * behind the Lane B promotion seam.
 */
export function resolveSignerSeam({ signer, verifyTreasury } = {}) {
  let signAndExecute = null;
  let verify = typeof verifyTreasury === 'function' ? verifyTreasury : null;
  let reconcilePending = null;

  if (typeof signer === 'function') {
    signAndExecute = signer;
  } else if (signer && typeof signer === 'object') {
    if (signer.liveBroadcastCapable === false || signer.laneBPromotionRequired === true) {
      return Object.freeze({ ready: false, reason: 'LANE_B_PROMOTION_REQUIRED', signAndExecute: null, verifyTreasury: null, reconcilePending: null });
    }
    if (typeof signer.signAndExecute === 'function') {
      signAndExecute = (request) => signer.signAndExecute(request);
    }
    if (!verify && typeof signer.verifyTreasury === 'function') {
      verify = (request) => signer.verifyTreasury(request);
    }
    if (typeof signer.reconcilePending === 'function') {
      reconcilePending = (fingerprint) => signer.reconcilePending(fingerprint);
    }
  }

  if (typeof signAndExecute !== 'function' || typeof verify !== 'function') {
    return Object.freeze({ ready: false, reason: 'LIVE_GATES_REQUIRED', signAndExecute: null, verifyTreasury: null, reconcilePending: null });
  }

  return Object.freeze({
    ready: true,
    reason: null,
    signAndExecute,
    verifyTreasury: verify,
    reconcilePending,
  });
}

/**
 * Builds a deeply frozen PTB execution request binding the exact BCS TransactionKind bytes,
 * SHA-256 deterministic idempotency fingerprint, and N=16 leased owned gas coin payment ref.
 */
export function buildFrozenPtbExecutionRequest({
  chainIdentifier,
  sender,
  treasury,
  bytes,
  gasPrice,
  gasBudgetMist,
  expiresAtMs,
  checkpointSeq = null,
  gasCoinLease = null,
} = {}) {
  const fingerprint = createHash('sha256').update(Buffer.from(bytes, 'base64')).digest('hex');
  const gasPayment = gasCoinLease
    ? Object.freeze({
      ptbId: gasCoinLease.ptbId,
      coinId: gasCoinLease.leasedGasCoinId,
      version: String(gasCoinLease.leasedGasCoinVersion),
      balanceMist: gasCoinLease.leasedGasCoinBalanceMist.toString(),
    })
    : null;

  return Object.freeze({
    chainIdentifier,
    sender,
    treasury,
    bytes,
    gasPrice: String(gasPrice),
    gasBudgetMist: typeof gasBudgetMist === 'bigint' ? gasBudgetMist.toString() : String(gasBudgetMist),
    expiresAtMs,
    checkpointSeq: checkpointSeq !== null && checkpointSeq !== undefined ? String(checkpointSeq) : null,
    fingerprint,
    gasPayment,
  });
}

/**
 * Production-grade PTB submission seam wired directly to `SuiGasCoinPoolN16` and the durable
 * circuit breaker + `submission_pending` crash-recovery interlock.
 *
 * Equivocation invariant:
 *   - Every submission leases a disjoint owned gas coin + locks owned/shared objects BEFORE signing.
 *   - Pre-send rejections (TREASURY_UNVERIFIED, HALT, STALE_CANDIDATE, LOCK_FAILED) release the
 *     lease unsettled (zero balance deduction, zero version bump).
 *   - Confirmed `success` / `failure` releases the lease settled with exact gas debit and bumped
 *     object versions (preventing stale version reuse).
 *   - Ambiguous / thrown / unconfirmed outcomes KEEP `submission_pending` on disk AND keep the
 *     gas coin quarantined in the pool so it can NEVER be double-spent / equivocated before
 *     reconciliation!
 */
export function createPtbSubmissionSeam({
  config,
  gasPool,
  breaker,
  pendingPath,
  signer,
  verifyTreasury,
  now = Date.now,
  gate,
  snapshotFresh,
  getFreshHead,
  writeExclusive,
  unlink,
  valueInMist,
  onSettled = null,
  readPending = (path) => readFileSync(path, 'utf8'),
  pendingReconcileGraceMs = DEFAULT_PENDING_RECONCILE_GRACE_MS,
}) {
  const seam = resolveSignerSeam({ signer, verifyTreasury });
  // `gasPool` may be a pool instance or a getter (the keeper loads real coin refs from chain lazily).
  const currentPool = () => (typeof gasPool === 'function' ? gasPool() : gasPool);
  // Structured signers may expose a lookup even when not (yet) sign-ready (e.g. the disarmed Lane A stub).
  const lookup = seam.reconcilePending
    ?? (signer && typeof signer === 'object' && typeof signer.reconcilePending === 'function'
      ? (fingerprint) => signer.reconcilePending(fingerprint)
      : null);

  /**
   * Reconcile an on-disk `submission_pending` lock so an ambiguous submission can never deadlock the keeper:
   *   - signer lookup reports `success` / `failure` -> settle the lease from the tx effects, clear the lock;
   *   - still unknown after `expiresAtMs + pendingReconcileGraceMs` -> quarantine the gas coin & owned objects
   *     (`needsResync`, so a late-landing tx can never be equivocated) and clear the lock;
   *   - otherwise keep the lock (fail closed). Never re-sends anything ("lookup first, never blindly resend").
   */
  async function reconcilePending() {
    let raw;
    try {
      raw = readPending(pendingPath);
    } catch (err) {
      if (err?.code === 'ENOENT') return Object.freeze({ action: 'NONE', reason: 'NO_PENDING_SUBMISSION' });
      return Object.freeze({ action: 'KEEP', reason: 'PENDING_READ_FAILED' });
    }
    let pending;
    try {
      pending = JSON.parse(String(raw).trim());
    } catch {
      pending = null;
    }
    if (!pending || typeof pending !== 'object' || typeof pending.fingerprint !== 'string') {
      return Object.freeze({ action: 'KEEP', reason: 'PENDING_CORRUPT_MANUAL_REVIEW' });
    }
    const pool = currentPool();
    const nowMs = epochMs(now());
    const expiresAtMs = Number.isSafeInteger(Number(pending.expiresAtMs))
      ? Number(pending.expiresAtMs)
      : (Number.isSafeInteger(Number(pending.timestampMs)) ? Number(pending.timestampMs) + Number(config.maxAgeMs ?? 0) : 0);

    let res = null;
    if (lookup) {
      try {
        res = await lookup(pending.fingerprint);
      } catch {
        res = null;
      }
    }
    const status = res && typeof res === 'object' ? res.status : null;
    if (status === 'success' || status === 'failure') {
      const spent = res.gasUsed ? suiGasMist(res.gasUsed) : 0n;
      if (status === 'failure' && spent > 0n) breaker.recordRevert(spent, now());
      if (pool && pending.ptbId) {
        try {
          pool.releasePtb({
            ptbId: pending.ptbId,
            gasSpentMist: spent > 0n ? spent : 0n,
            settled: true,
            effects: res.effects ?? null,
            env: { SUI_MEV_LIVE_ARMED: '0' },
          });
        } catch {
          // No active lease (e.g. after a restart): the coin refs are re-read from chain on load.
        }
      }
      unlink(pendingPath);
      onSettled?.({ outcome: res, spent, gasCoinId: pending.gasCoinId ?? null });
      return Object.freeze({ action: 'CLEARED', reason: status === 'success' ? 'RECONCILED_CONFIRMED' : 'RECONCILED_REVERTED' });
    }
    if (nowMs > expiresAtMs + pendingReconcileGraceMs) {
      if (pool && pending.ptbId) {
        try {
          pool.quarantinePtb({ ptbId: pending.ptbId, env: { SUI_MEV_LIVE_ARMED: '0' } });
        } catch {
          // Lease already gone; nothing to quarantine in memory.
        }
      }
      unlink(pendingPath);
      return Object.freeze({ action: 'CLEARED', reason: 'RECONCILED_EXPIRED_QUARANTINED' });
    }
    return Object.freeze({ action: 'KEEP', reason: lookup ? 'RECONCILIATION_WAITING' : 'RECONCILIATION_WAITING_FOR_EXPIRY' });
  }

  async function submit({ row, bytes, gasPrice, head, headFetchedAtMs, report, ptbId }) {
    if (!seam.ready) return seam.reason;
    const gasPool = currentPool();

    const netFloor = valueInMist(row.ptb.minProfitUnits, row.ptb.assetType, row.valuation);
    if (netFloor < config.minNetProfitMist + config.maxGasBudgetMist) return 'LIVE_PROFIT_FLOOR_REQUIRED';

    let lease = null;
    let leaseReleased = false;
    const releaseUnsettled = () => {
      if (!lease || leaseReleased || !gasPool) return;
      leaseReleased = true;
      try {
        gasPool.releasePtb({
          ptbId: lease.ptbId,
          gasSpentMist: 0n,
          settled: false,
          env: { SUI_MEV_LIVE_ARMED: '0' },
        });
        report.gasPoolStatus = gasPool.poolStatus();
      } catch {
        // Lease state already cleared or corrupted; fail closed on next gate
      }
    };

    if (gasPool) {
      lease = gasPool.reservePtb({
        ptbId,
        requiredGasBudgetMist: config.maxGasBudgetMist,
        ownedObjects: Array.isArray(row.ownedObjects) ? row.ownedObjects : [],
        sharedObjects: Array.isArray(row.sharedObjects) ? row.sharedObjects : [],
        nowMs: epochMs(now()),
        checkpointTsMs: head.timestamp,
        maxCheckpointAgeMs: config.maxAgeMs,
        env: { SUI_MEV_LIVE_ARMED: '0' },
      });
      if (!lease.reserved) {
        report.rejected += 1;
        report.gasPoolRejected = lease.reasons;
        report.gasPoolStatus = gasPool.poolStatus();
        return 'GAS_POOL_REJECTED';
      }
    }

    const request = buildFrozenPtbExecutionRequest({
      chainIdentifier: config.chainIdentifier,
      sender: config.operator,
      treasury: config.treasury,
      bytes,
      gasPrice,
      gasBudgetMist: config.maxGasBudgetMist,
      expiresAtMs: Math.min(row.oracleMs, head.timestamp) + config.maxAgeMs,
      checkpointSeq: head.seq,
      gasCoinLease: lease,
    });

    let treasuryVerified = false;
    try {
      treasuryVerified = (await seam.verifyTreasury(request)) === true;
    } catch {
      releaseUnsettled();
      return 'TREASURY_UNVERIFIED';
    }
    if (!treasuryVerified) {
      releaseUnsettled();
      return 'TREASURY_UNVERIFIED';
    }

    const latestHead = await getFreshHead(head, headFetchedAtMs);
    if (!snapshotFresh(row, latestHead) || epochMs(now()) > request.expiresAtMs) {
      releaseUnsettled();
      return 'STALE_CANDIDATE';
    }

    const blocked = gate();
    if (blocked) {
      releaseUnsettled();
      return blocked;
    }

    try {
      writeExclusive(
        pendingPath,
        redactUrl(stringify({
          fingerprint: request.fingerprint,
          ptbId,
          gasCoinId: lease?.leasedGasCoinId ?? null,
          timestampMs: epochMs(now()),
          expiresAtMs: request.expiresAtMs,
        })) + '\n',
      );
    } catch {
      releaseUnsettled();
      return 'SUBMISSION_LOCK_FAILED';
    }

    const state = breaker.status(now());
    const expired = epochMs(now()) > request.expiresAtMs;
    if (state.blocked || expired) {
      unlink(pendingPath);
      releaseUnsettled();
      return state.blocked ? state.reason : 'STALE_CANDIDATE';
    }

    let outcome;
    try {
      outcome = await seam.signAndExecute(request);
      if (!['success', 'failure'].includes(outcome?.status)) {
        // Ambiguous outcome: keep submission_pending lock AND quarantine leased gas coin!
        if (gasPool) report.gasPoolStatus = gasPool.poolStatus();
        return 'SUBMISSION_RECONCILIATION_REQUIRED';
      }

      const spent = outcome.gasUsed ? suiGasMist(outcome.gasUsed) : 0n;
      let breakerFaultReason = null;
      if (outcome.status === 'failure' && spent > 0n) {
        const charged = breaker.recordRevert(spent, now());
        if (['BREAKER_STATE_ERROR', 'HALT_WRITE_FAILED'].includes(charged.reason)) {
          breakerFaultReason = charged.reason;
        }
      }

      if (lease && !leaseReleased && gasPool) {
        leaseReleased = true;
        const clampedDebit = spent <= 0n
          ? 0n
          : (spent > lease.leasedGasCoinBalanceMist ? lease.leasedGasCoinBalanceMist : spent);
        gasPool.releasePtb({
          ptbId: lease.ptbId,
          gasSpentMist: clampedDebit,
          settled: true,
          bumpedOwnedVersions: outcome.bumpedOwnedVersions ?? null,
          effects: outcome.effects ?? null,
          env: { SUI_MEV_LIVE_ARMED: '0' },
        });
        report.gasPoolStatus = gasPool.poolStatus();
      }

      if (breakerFaultReason) return breakerFaultReason;

      report.submitted += 1;
      unlink(pendingPath);
      onSettled?.({ outcome, spent, gasCoinId: lease?.leasedGasCoinId ?? null });
    } catch {
      // Thrown signer error: keep submission_pending lock AND quarantine leased gas coin!
      if (gasPool) report.gasPoolStatus = gasPool.poolStatus();
      return 'SUBMISSION_RECONCILIATION_REQUIRED';
    }

    return outcome.status === 'success' ? 'SUBMISSION_CONFIRMED' : 'SUBMISSION_REVERTED';
  }

  return Object.freeze({
    schema: SUI_SIGNER_SEAM_SCHEMA,
    ready: seam.ready,
    reason: seam.reason,
    submit,
    reconcilePending,
  });
}

export { SuiLiveArmViolationError };
