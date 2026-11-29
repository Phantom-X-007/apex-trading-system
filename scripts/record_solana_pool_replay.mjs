#!/usr/bin/env node
/**
 * APEX Wave 27 — PR 2 (Pure Lane A):
 * Read-Only Solana Account-Delta Replay Recorder CLI.
 *
 * Strictly disarmed (`SOL_JITO_LIVE_ARMED=0`, `LIVE_BROADCAST_CAPABLE === false`),
 * zero external npm dependencies (Node 22 ESM built-ins ONLY), read-only RPC
 * allowlist (`getSlot` + `getMultipleAccounts`), fail-closed Drift exclusion,
 * zero secrets/RPC URLs persisted, and writes strictly under
 * `state/paper/sol_jito_bot/replays/`.
 *
 * Examples:
 *   node scripts/record_solana_pool_replay.mjs --sample --out sample_orca.v1.json --verify
 *   node scripts/record_solana_pool_replay.mjs --pool <id> --venue orca_whirlpool \
 *     --accounts <a,b,c> --polls 5 --interval-ms 250 --out capture.v1.json
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  BlockedProtocolError,
  LIVE_BROADCAST_CAPABLE,
  LiveArmViolationError,
  assertProtocolAllowed,
  createSolanaReadOnlyRpcClient,
  enforceDisarmedMode,
  errText,
  redactUrl,
  serializeJsonSafe,
  sleep,
  toStrictBigInt,
} from "../sol_jito_bot/sol_rpc_safety.mjs";
import {
  DEFAULT_GOLDEN_FIXTURE_PATH,
  DEFAULT_REPLAY_DIR,
  GOLDEN_FIXTURE_SCHEMA,
  REPLAY_SCHEMA,
  REPLAY_SCHEMA_VERSION,
  ReplayPathViolationError,
  ReplayValidationError,
  SYSVAR_CLOCK_ADDRESS,
  VENUE_PROGRAM_IDS,
  computeDependencyDigest,
  makeReplayAccountRecord,
  makeReplayUpdateRecord,
  replayAccountDeltas,
  resolveSafeReplayPath,
  sha256Hex,
  verifyGoldenReplayFixture,
  writeReplayArtifact,
} from "../sol_jito_bot/account_replay.mjs";

const __filename = fileURLToPath(import.meta.url);

// Public read-only Solana mainnet fallback (never contains credentials)
const DEFAULT_PUBLIC_SOL_RPC_URL = "https://api.mainnet-beta.solana.com";
const MAX_ACCOUNTS_PER_BATCH = 100;

export { LIVE_BROADCAST_CAPABLE };

export function parseRecorderArgs(argv = []) {
  const opts = {
    sample: false,
    fromFixture: null,
    scenario: null,
    out: null,
    pool: null,
    venue: null,
    mintA: null,
    mintB: null,
    accounts: [],
    polls: 1,
    intervalMs: 250,
    commitment: "confirmed",
    verify: false,
    help: false,
  };

  for (let i = 0; i < argv.length; i++) {
    const arg = String(argv[i]);
    if (arg === "--help" || arg === "-h") {
      opts.help = true;
    } else if (arg === "--sample") {
      opts.sample = true;
    } else if (arg === "--verify") {
      opts.verify = true;
    } else if (arg === "--from-fixture") {
      const next = argv[++i];
      if (!next) throw new RangeError("--from-fixture requires a path");
      opts.fromFixture = String(next);
    } else if (arg.startsWith("--from-fixture=")) {
      opts.fromFixture = arg.slice("--from-fixture=".length);
    } else if (arg === "--scenario") {
      const next = argv[++i];
      if (!next) throw new RangeError("--scenario requires an id");
      opts.scenario = String(next);
    } else if (arg.startsWith("--scenario=")) {
      opts.scenario = arg.slice("--scenario=".length);
    } else if (arg === "--out" || arg === "--output") {
      const next = argv[++i];
      if (!next) throw new RangeError(`${arg} requires a target filename under state/paper/sol_jito_bot/replays/`);
      opts.out = String(next);
    } else if (arg.startsWith("--out=")) {
      opts.out = arg.slice("--out=".length);
    } else if (arg.startsWith("--output=")) {
      opts.out = arg.slice("--output=".length);
    } else if (arg === "--pool") {
      const next = argv[++i];
      if (!next) throw new RangeError("--pool requires a pool pubkey");
      opts.pool = String(next).trim();
    } else if (arg.startsWith("--pool=")) {
      opts.pool = arg.slice("--pool=".length).trim();
    } else if (arg === "--venue") {
      const next = argv[++i];
      if (!next) throw new RangeError("--venue requires a venue id");
      opts.venue = String(next).trim().toLowerCase();
    } else if (arg.startsWith("--venue=")) {
      opts.venue = arg.slice("--venue=".length).trim().toLowerCase();
    } else if (arg === "--mint-a") {
      const next = argv[++i];
      if (!next) throw new RangeError("--mint-a requires a mint pubkey");
      opts.mintA = String(next).trim();
    } else if (arg === "--mint-b") {
      const next = argv[++i];
      if (!next) throw new RangeError("--mint-b requires a mint pubkey");
      opts.mintB = String(next).trim();
    } else if (arg === "--accounts") {
      const next = argv[++i];
      if (!next) throw new RangeError("--accounts requires comma-separated pubkeys");
      for (const item of String(next).split(",")) {
        const trimmed = item.trim();
        if (trimmed) opts.accounts.push(trimmed);
      }
    } else if (arg.startsWith("--accounts=")) {
      for (const item of arg.slice("--accounts=".length).split(",")) {
        const trimmed = item.trim();
        if (trimmed) opts.accounts.push(trimmed);
      }
    } else if (arg === "--polls") {
      const next = Number.parseInt(String(argv[++i]), 10);
      if (!Number.isInteger(next) || next < 1 || next > 1000) {
        throw new RangeError("--polls must be an integer between 1 and 1000");
      }
      opts.polls = next;
    } else if (arg.startsWith("--polls=")) {
      const next = Number.parseInt(arg.slice("--polls=".length), 10);
      if (!Number.isInteger(next) || next < 1 || next > 1000) {
        throw new RangeError("--polls must be an integer between 1 and 1000");
      }
      opts.polls = next;
    } else if (arg === "--interval-ms") {
      const next = Number.parseInt(String(argv[++i]), 10);
      if (!Number.isInteger(next) || next < 50 || next > 60_000) {
        throw new RangeError("--interval-ms must be an integer between 50 and 60000");
      }
      opts.intervalMs = next;
    } else if (arg.startsWith("--interval-ms=")) {
      const next = Number.parseInt(arg.slice("--interval-ms=".length), 10);
      if (!Number.isInteger(next) || next < 50 || next > 60_000) {
        throw new RangeError("--interval-ms must be an integer between 50 and 60000");
      }
      opts.intervalMs = next;
    } else if (arg === "--commitment") {
      const next = String(argv[++i] ?? "").trim();
      if (!["processed", "confirmed", "finalized"].includes(next)) {
        throw new RangeError("--commitment must be processed, confirmed, or finalized");
      }
      opts.commitment = next;
    } else {
      throw new RangeError(`Unknown CLI flag: ${redactUrl(arg).slice(0, 64)}`);
    }
  }

  return opts;
}

async function fetchAccountsBatch(rpcClient, addresses, commitment) {
  const byAddress = new Map();
  let maxContextSlot = 0n;

  for (let offset = 0; offset < addresses.length; offset += MAX_ACCOUNTS_PER_BATCH) {
    const chunk = addresses.slice(offset, offset + MAX_ACCOUNTS_PER_BATCH);
    const res = await rpcClient.getMultipleAccounts(chunk, {
      encoding: "base64",
      commitment,
    });
    const ctxSlot =
      res?.context?.slot != null
        ? toStrictBigInt(res.context.slot, "getMultipleAccounts.context.slot", { min: 0n })
        : await rpcClient.getSlot(commitment);
    if (ctxSlot > maxContextSlot) maxContextSlot = ctxSlot;

    const values = Array.isArray(res?.value) ? res.value : [];
    for (let i = 0; i < chunk.length; i++) {
      const address = chunk[i];
      const info = values[i] ?? null;
      if (!info) {
        byAddress.set(address, { missing: true, slot: ctxSlot });
        continue;
      }
      const owner = String(info.owner ?? "").trim();
      assertProtocolAllowed(owner, `rpc.account(${address}).owner`);

      const dataField = Array.isArray(info.data) ? info.data[0] : info.data;
      const dataBuf = Buffer.from(String(dataField ?? ""), "base64");
      byAddress.set(address, {
        missing: false,
        address,
        slot: ctxSlot,
        owner,
        lamports: toStrictBigInt(info.lamports ?? 0n, `rpc.account(${address}).lamports`, { min: 0n }),
        executable: Boolean(info.executable),
        data: dataBuf,
        dataSha256: sha256Hex(dataBuf),
      });
    }
  }

  return { slot: maxContextSlot, byAddress };
}

/**
 * Records a read-only `schemaVersion: 1` Solana account-delta replay either:
 *   - Offline from a golden fixture (`sample: true` or `fromFixture`), OR
 *   - Read-only via `createSolanaReadOnlyRpcClient` (`getSlot` + `getMultipleAccounts`).
 *
 * Always writes strictly inside `baseDir` (default `state/paper/sol_jito_bot/replays/`),
 * persists ZERO secrets or RPC URLs, enforces `SOL_JITO_LIVE_ARMED=0`, and blocks Drift fail-closed.
 */
export async function recordSolanaPoolReplay({
  sample = false,
  fromFixture = null,
  scenario = null,
  out = null,
  pool = null,
  venue = null,
  mintA = null,
  mintB = null,
  accounts = [],
  polls = 1,
  intervalMs = 250,
  commitment = "confirmed",
  verify = false,
  env = process.env,
  rpcClient = null,
  baseDir = DEFAULT_REPLAY_DIR,
  sleepFn = sleep,
} = {}) {
  // 1. Fail-closed disarmed guard BEFORE any network or filesystem I/O
  enforceDisarmedMode(env);

  // 2. Validate destination path strictly under state/paper/sol_jito_bot/replays/
  const targetName =
    out || (sample ? "sample_golden_replay.v1.json" : `sol_replay_${Date.now()}.v1.json`);
  const safeOutPath = resolveSafeReplayPath(targetName, { baseDir });

  // 3. Offline fixture mode (zero network I/O)
  if (sample || fromFixture) {
    const fixturePath = fromFixture ? path.resolve(fromFixture) : DEFAULT_GOLDEN_FIXTURE_PATH;
    const raw = JSON.parse(fs.readFileSync(fixturePath, "utf8"));
    let replayPayload;
    let checkpoints = [];

    if (raw.schema === GOLDEN_FIXTURE_SCHEMA && Array.isArray(raw.scenarios)) {
      const picked = scenario
        ? raw.scenarios.find((s) => s.id === scenario)
        : raw.scenarios[0];
      if (!picked) {
        throw new ReplayValidationError(`Scenario '${scenario}' not found in fixture`);
      }
      replayPayload = picked.replay;
      checkpoints = picked.checkpoints ?? [];
    } else {
      replayPayload = raw;
      checkpoints = raw.checkpoints ?? [];
    }

    const written = writeReplayArtifact(safeOutPath, replayPayload, { baseDir, env });
    let verification = null;
    if (verify) {
      verification =
        raw.schema === GOLDEN_FIXTURE_SCHEMA && !scenario
          ? verifyGoldenReplayFixture(raw, { repetitions: 2 })
          : replayAccountDeltas(replayPayload, checkpoints, { repetitions: 2 });
      if (!verification.ok) {
        throw new ReplayValidationError(
          `Offline replay verification failed: ${verification.failures.join("; ")}`,
          "REPLAY_VERIFICATION_FAILED",
        );
      }
    }

    return {
      ok: true,
      mode: "OFFLINE_FIXTURE_RECORD",
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
      outputPath: written.path,
      baseDependencyDigest: written.baseDependencyDigest,
      finalDependencyDigest: written.finalDependencyDigest,
      baseAccountCount: written.baseAccountCount,
      updatesCount: written.updatesCount,
      verification,
    };
  }

  // 4. Live read-only capture mode: fail-closed Drift check BEFORE any RPC call
  if (pool) assertProtocolAllowed(pool, "recorder.pool");
  if (venue) assertProtocolAllowed(venue, "recorder.venue");
  if (mintA) assertProtocolAllowed(mintA, "recorder.mintA");
  if (mintB) assertProtocolAllowed(mintB, "recorder.mintB");

  const addressSet = new Set([SYSVAR_CLOCK_ADDRESS]);
  if (pool) addressSet.add(pool);
  if (mintA) addressSet.add(mintA);
  if (mintB) addressSet.add(mintB);
  for (const addr of accounts) {
    assertProtocolAllowed(addr, "recorder.accounts");
    addressSet.add(addr);
  }
  const orderedAddresses = [...addressSet].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
  if (orderedAddresses.length <= 1) {
    throw new ReplayValidationError(
      "Live read-only capture requires --pool or --accounts (or use --sample for offline recording)",
    );
  }

  const poolCatalog = [];
  if (pool) {
    if (!venue || !VENUE_PROGRAM_IDS[venue]) {
      throw new ReplayValidationError(
        `--venue must be one of ${Object.keys(VENUE_PROGRAM_IDS).join(", ")} when --pool is specified`,
      );
    }
    poolCatalog.push({
      id: pool,
      venue,
      programId: VENUE_PROGRAM_IDS[venue],
      ...(mintA ? { mintA } : {}),
      ...(mintB ? { mintB } : {}),
    });
  }

  let client = rpcClient;
  if (!client) {
    const rawUrls = [env.SOL_RPC_PRIMARY_URL, env.SOL_RPC_FALLBACK_URL, env.SOL_RPC_URLS]
      .filter(Boolean)
      .join(",");
    const rpcUrls = rawUrls
      ? rawUrls
          .split(/[,\s]+/)
          .map((s) => s.trim())
          .filter(Boolean)
      : [DEFAULT_PUBLIC_SOL_RPC_URL];
    client = createSolanaReadOnlyRpcClient({ rpcUrls, env });
  }

  // Poll 0: base snapshot
  const initial = await fetchAccountsBatch(client, orderedAddresses, commitment);
  const baseAccounts = [];
  const baseMissing = [];
  const latestState = new Map();

  for (const addr of orderedAddresses) {
    const snap = initial.byAddress.get(addr);
    if (!snap || snap.missing) {
      baseMissing.push({ address: addr, slot: (snap?.slot ?? initial.slot).toString() });
      latestState.set(addr, { missing: true, slot: snap?.slot ?? initial.slot, dataSha256: null, owner: null });
    } else {
      baseAccounts.push(
        makeReplayAccountRecord({
          address: addr,
          slot: snap.slot,
          owner: snap.owner,
          lamports: snap.lamports,
          executable: snap.executable,
          data: snap.data,
        }),
      );
      latestState.set(addr, {
        missing: false,
        slot: snap.slot,
        owner: snap.owner,
        lamports: snap.lamports,
        executable: snap.executable,
        dataSha256: snap.dataSha256,
      });
    }
  }

  // Polls 1..(polls - 1): ordered account-delta stream
  const updates = [];
  let seq = 0;
  for (let p = 1; p < polls; p++) {
    await sleepFn(intervalMs);
    const batch = await fetchAccountsBatch(client, orderedAddresses, commitment);
    const elapsedMs = p * intervalMs;

    for (const addr of orderedAddresses) {
      const next = batch.byAddress.get(addr);
      const prev = latestState.get(addr);
      if (!next) continue;

      if (next.missing) {
        if (!prev?.missing) {
          seq += 1;
          updates.push(
            makeReplayUpdateRecord({
              seq,
              elapsedMs,
              address: addr,
              slot: next.slot,
              owner: null,
              data: null,
            }),
          );
          latestState.set(addr, { missing: true, slot: next.slot, dataSha256: null, owner: null });
        }
        continue;
      }

      const changed =
        prev?.missing ||
        prev?.owner !== next.owner ||
        prev?.dataSha256 !== next.dataSha256 ||
        (addr === SYSVAR_CLOCK_ADDRESS && prev?.slot !== next.slot);

      if (changed && next.slot >= (prev?.slot ?? 0n)) {
        seq += 1;
        updates.push(
          makeReplayUpdateRecord({
            seq,
            elapsedMs,
            address: addr,
            slot: next.slot,
            owner: next.owner,
            lamports: next.lamports,
            executable: next.executable,
            data: next.data,
          }),
        );
        latestState.set(addr, {
          missing: false,
          slot: next.slot,
          owner: next.owner,
          lamports: next.lamports,
          executable: next.executable,
          dataSha256: next.dataSha256,
        });
      }
    }
  }

  const baseDigestEntries = [
    ...baseAccounts,
    ...baseMissing.map((m) => ({ address: m.address, missing: true, slot: m.slot })),
  ];
  const baseDependencyDigest = computeDependencyDigest(baseDigestEntries);

  const replayPayload = {
    schema: REPLAY_SCHEMA,
    schemaVersion: REPLAY_SCHEMA_VERSION,
    liveBroadcastCapable: false,
    truncated: false,
    recordedAtSlot: initial.slot.toString(),
    clockAddress: SYSVAR_CLOCK_ADDRESS,
    poolCatalog,
    baseAccounts,
    baseMissing,
    updates,
    baseDependencyDigest,
  };

  // Persist strictly under state/paper/sol_jito_bot/replays/ (zero RPC URLs / secrets!)
  const written = writeReplayArtifact(safeOutPath, replayPayload, { baseDir, env });

  let verification = null;
  if (verify) {
    verification = replayAccountDeltas(
      { ...replayPayload, finalDependencyDigest: written.finalDependencyDigest },
      [],
      { repetitions: 2 },
    );
    if (!verification.ok) {
      throw new ReplayValidationError(
        `Recorded replay failed offline verification: ${verification.failures.join("; ")}`,
        "REPLAY_VERIFICATION_FAILED",
      );
    }
  }

  return {
    ok: true,
    mode: "READ_ONLY_RPC_RECORD",
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    outputPath: written.path,
    recordedAtSlot: initial.slot.toString(),
    baseDependencyDigest: written.baseDependencyDigest,
    finalDependencyDigest: written.finalDependencyDigest,
    baseAccountCount: written.baseAccountCount,
    updatesCount: written.updatesCount,
    verification,
  };
}

export async function main(argv = process.argv.slice(2), env = process.env) {
  try {
    // Hard fail-closed disarmed guard BEFORE any parsing/network/file side effects
    enforceDisarmedMode(env);
    const cli = parseRecorderArgs(argv);
    if (cli.help) {
      process.stdout.write(
        "Usage: node scripts/record_solana_pool_replay.mjs [--sample | --from-fixture <path> | --accounts <a,b>] --out <file.v1.json> [--verify]\n",
      );
      return { ok: true, exitCode: 0 };
    }
    const result = await recordSolanaPoolReplay({
      ...cli,
      env,
      baseDir: DEFAULT_REPLAY_DIR,
    });
    process.stdout.write(`${redactUrl(serializeJsonSafe(result, 0))}\n`);
    return { ok: true, exitCode: 0, result };
  } catch (err) {
    let code = 1;
    if (err instanceof LiveArmViolationError) code = 2;
    else if (err instanceof BlockedProtocolError) code = 3;
    else if (err instanceof ReplayPathViolationError) code = 4;
    process.stderr.write(`[record_solana_pool_replay] FATAL: ${errText(err, 240)}\n`);
    process.exitCode = code;
    return { ok: false, exitCode: code, error: errText(err, 240) };
  }
}

const isDirectRun =
  process.argv[1] && path.resolve(process.argv[1]) === path.resolve(__filename);
if (isDirectRun) {
  main().catch((err) => {
    process.stderr.write(`[record_solana_pool_replay] unhandled error: ${errText(err, 240)}\n`);
    process.exitCode = 1;
  });
}
