/**
 * APEX Unified Multi-Chain Stablecoin Depeg, Curve StableSwap-NG & Protocol PSM Runner (Wave 19-B, Pure Lane A).
 *
 * Strictly disarmed dry-run daemon / CLI:
 *   - Enforces STABLE_DEPEG_LIVE_ARMED=0 before any network I/O (any other value exits 2)
 *   - Coalesced non-overlapping scan loop (--once, --poll-ms <ms>, --sample, --state-dir <dir>)
 *   - Read-only EVM RPC allowlist + endpoint failover per chain
 *   - HALT kill switch at state/paper/stablecoin_depeg_bot/HALT (fail-closed -> exit 3 under --once)
 *   - Persisted rolling revert-gas circuit breaker (breaker_state.json -> trips & writes HALT)
 *   - Atomic keeper_status.json / keeper_status.sample.json + size-rotated events.jsonl
 *
 * ZERO EXTERNAL RUNTIME DEPENDENCIES: pure Node 20+/22 ESM built-ins only.
 */
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import {
  BROADCAST_CAPABLE,
  DEFAULT_STATE_DIR,
  SCHEMA_VERSION,
  SafetyError,
  USD_MICRO,
  appendEvent,
  assertDisarmed,
  atomicWriteFileSync,
  checkHalt,
  createCircuitBreaker,
  errText,
  loadEnvFile,
  makeFailoverRpc,
  parseDecimalToScaled,
  readJsonFile,
  redactUrl,
  reqInt,
  safeJson,
  sleep,
  splitList,
} from "./rpc_safety.mjs";
import {
  DEFAULT_STRESS_THRESHOLDS,
  SUPPORTED_CHAINS,
  scanStableDepegs,
} from "./psm_depeg_scanner.mjs";

const MODULE_DIR = path.dirname(fileURLToPath(import.meta.url));
export const DEFAULT_POLL_MS = 3_000;
const REALERT_EVERY_CYCLES = 20;

export const HELP = `APEX Wave 19-B Multi-Chain Stablecoin Depeg, Curve StableSwap-NG & Protocol PSM Scanner (DRY RUN ONLY)

Usage:
  node depeg_runner.mjs [--once] [--poll-ms <ms>] [--sample] [--state-dir <path>]

Options:
  --once             Run a single scan cycle and exit (0=ok, 1=error, 2=refused, 3=halted/tripped)
  --poll-ms <ms>     Polling interval in continuous dry-run loop (default: ${DEFAULT_POLL_MS})
  --sample           Offline multi-chain sample mode (6 chains, 0 network I/O, writes keeper_status.sample.json)
  --state-dir <dir>  Override state directory (default: state/paper/stablecoin_depeg_bot)
  -h, --help         Show this help text

Safety invariants:
  - STABLE_DEPEG_LIVE_ARMED=0 strictly enforced (any other value exits 2 before network I/O)
  - BROADCAST_CAPABLE=${BROADCAST_CAPABLE} (read-only RPC allowlist only; zero signing or broadcast)
  - Kill switch: create HALT inside the state directory to halt fail-closed`;

export function parseArgs(argv = []) {
  let once = false;
  let pollMs = DEFAULT_POLL_MS;
  let offlineSample = false;
  let stateDir = null;
  let help = false;

  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--once") once = true;
    else if (a === "--sample") {
      offlineSample = true;
      once = true;
    } else if (a === "--help" || a === "-h") help = true;
    else if (a === "--poll-ms") {
      const next = argv[++i];
      if (next === undefined || !/^\d+$/.test(next)) {
        throw new SafetyError("BAD_ARGS", "--poll-ms requires a positive integer");
      }
      pollMs = reqInt("pollMs", Number(next), { min: 250, max: 3_600_000 });
    } else if (a === "--state-dir") {
      const next = argv[++i];
      if (!next) throw new SafetyError("BAD_ARGS", "--state-dir requires a path");
      stateDir = path.resolve(next);
    } else {
      throw new SafetyError("BAD_ARGS", `unknown argument: ${a}`);
    }
  }
  return { once, pollMs, offlineSample, stateDir, help };
}

function parseIntEnv(name, val, def, { min = 0, max = Number.MAX_SAFE_INTEGER } = {}) {
  if (val === undefined || val === null || val === "") return def;
  if (!/^\d+$/.test(String(val).trim())) throw new SafetyError("BAD_CONFIG", `${name} must be a non-negative integer`);
  return reqInt(name, Number(String(val).trim()), { min, max });
}

function parseBigEnv(name, val, def, { min = 0n, max = 10_000n } = {}) {
  if (val === undefined || val === null || val === "") return def;
  if (!/^\d+$/.test(String(val).trim())) throw new SafetyError("BAD_CONFIG", `${name} must be a non-negative integer`);
  const b = BigInt(String(val).trim());
  if (b < min || b > max) throw new SafetyError("BAD_CONFIG", `${name} out of range [${min}, ${max}]`);
  return b;
}

export function buildConfig(env = process.env, args = {}) {
  const stateDir = args.stateDir
    ? path.resolve(args.stateDir)
    : env.STABLE_DEPEG_STATE_DIR
      ? path.resolve(env.STABLE_DEPEG_STATE_DIR)
      : DEFAULT_STATE_DIR;

  const fallbackRpcUrls = splitList(env.STABLE_DEPEG_RPC_URLS);
  const chainRpcUrls = {
    ethereum: splitList(env.STABLE_DEPEG_ETH_RPC_URLS || "").length ? splitList(env.STABLE_DEPEG_ETH_RPC_URLS) : fallbackRpcUrls,
    hyperevm: splitList(env.STABLE_DEPEG_HYPEREVM_RPC_URLS || ""),
    avalanche: splitList(env.STABLE_DEPEG_AVAX_RPC_URLS || ""),
    xlayer: splitList(env.STABLE_DEPEG_XLAYER_RPC_URLS || ""),
    base: splitList(env.STABLE_DEPEG_BASE_RPC_URLS || ""),
    plasma: splitList(env.STABLE_DEPEG_PLASMA_RPC_URLS || ""),
  };

  const poolsFile = env.STABLE_DEPEG_POOLS_FILE ? path.resolve(env.STABLE_DEPEG_POOLS_FILE) : null;
  const opportunities = poolsFile ? readJsonFile("STABLE_DEPEG_POOLS_FILE", poolsFile) : [];
  if (!Array.isArray(opportunities)) {
    throw new SafetyError("BAD_CONFIG", "STABLE_DEPEG_POOLS_FILE must contain a JSON array");
  }

  const moderateDislocationBp = parseBigEnv(
    "STABLE_DEPEG_MODERATE_BP",
    env.STABLE_DEPEG_MODERATE_BP,
    DEFAULT_STRESS_THRESHOLDS.moderateDislocationBp,
    { min: 1n, max: 10_000n },
  );
  const depegPanicBp = parseBigEnv(
    "STABLE_DEPEG_PANIC_BP",
    env.STABLE_DEPEG_PANIC_BP,
    DEFAULT_STRESS_THRESHOLDS.depegPanicBp,
    { min: moderateDislocationBp, max: 10_000n },
  );
  const hardDepegCircuitBreakerBp = parseBigEnv(
    "STABLE_DEPEG_HARD_BREAKER_BP",
    env.STABLE_DEPEG_HARD_BREAKER_BP,
    DEFAULT_STRESS_THRESHOLDS.hardDepegCircuitBreakerBp,
    { min: depegPanicBp, max: 10_000n },
  );

  return {
    stateDir,
    chainRpcUrls,
    poolsFile,
    opportunities,
    scanner: {
      minNetProfitUsdMicro: env.STABLE_DEPEG_MIN_NET_PROFIT_USD
        ? parseDecimalToScaled("STABLE_DEPEG_MIN_NET_PROFIT_USD", env.STABLE_DEPEG_MIN_NET_PROFIT_USD, 6)
        : 2n * USD_MICRO,
      minNetMarginBps: parseBigEnv("STABLE_DEPEG_MIN_NET_MARGIN_BPS", env.STABLE_DEPEG_MIN_NET_MARGIN_BPS, 0n, {
        min: 0n,
        max: 10_000n,
      }),
      maxTelemetryAgeMs: parseIntEnv("STABLE_DEPEG_MAX_TELEMETRY_AGE_MS", env.STABLE_DEPEG_MAX_TELEMETRY_AGE_MS, 30_000, {
        min: 1_000,
        max: 3_600_000,
      }),
      stressThresholds: {
        moderateDislocationBp,
        depegPanicBp,
        hardDepegCircuitBreakerBp,
      },
    },
    breaker: {
      maxRollingRevertGasUsdMicro: env.STABLE_DEPEG_MAX_REVERT_GAS_USD
        ? parseDecimalToScaled("STABLE_DEPEG_MAX_REVERT_GAS_USD", env.STABLE_DEPEG_MAX_REVERT_GAS_USD, 6)
        : 25n * USD_MICRO,
      windowS: parseIntEnv("STABLE_DEPEG_REVERT_WINDOW_S", env.STABLE_DEPEG_REVERT_WINDOW_S, 3600, { min: 1 }),
      maxConsecutiveReverts: parseIntEnv("STABLE_DEPEG_MAX_CONSECUTIVE_REVERTS", env.STABLE_DEPEG_MAX_CONSECUTIVE_REVERTS, 3, {
        min: 1,
      }),
    },
  };
}

/** Non-overlapping coalesced async runner so slow RPC polls can never stack concurrently. */
export function createCoalescedRunner(fn, { onError = () => {} } = {}) {
  let active = null;
  let pending = false;

  async function runLoop() {
    do {
      pending = false;
      try {
        await fn();
      } catch (e) {
        onError(e);
      }
    } while (pending);
  }

  return {
    trigger() {
      if (active) {
        pending = true;
        return active;
      }
      active = runLoop().finally(() => {
        active = null;
      });
      return active;
    },
    get running() {
      return active !== null;
    },
  };
}

function alertKey(plan) {
  return `${plan.routeKind}|${plan.chainName}|${plan.opportunityId}|${plan.direction}|${plan.regime}`;
}

export async function runCycle({
  cfg,
  now = () => Date.now(),
  cycle = 1,
  sample = false,
  breaker,
  rpcByChain = new Map(),
  lastAlerts = new Map(),
  say = () => {},
} = {}) {
  const nowMs = now();
  const statusFile = path.join(cfg.stateDir, sample ? "keeper_status.sample.json" : "keeper_status.json");
  const eventsFile = path.join(cfg.stateDir, "events.jsonl");

  const base = {
    schema: SCHEMA_VERSION,
    ts: nowMs,
    cycle,
    dryRunOnly: true,
    liveArmed: false,
    broadcastCapable: BROADCAST_CAPABLE,
    sample,
  };

  // 1. Fail-closed HALT kill switch check
  const halt = checkHalt(cfg.stateDir);
  if (halt.halted) {
    const doc = { ...base, halted: true, haltReason: halt.reason, breaker: breaker.status(), scanner: null, alerts: 0 };
    atomicWriteFileSync(statusFile, safeJson(doc));
    appendEvent(eventsFile, { ts: nowMs, type: "HALTED", cycle, reason: halt.reason });
    say(`HALTED (${halt.reason}) — skipping cycle ${cycle}`);
    return doc;
  }

  // 2. Fail-closed persisted rolling circuit breaker check
  const brk = breaker.status();
  if (brk.tripped) {
    const reason = `breaker tripped: ${brk.reasons.join(",")}`;
    const doc = { ...base, halted: true, haltReason: reason, breaker: brk, scanner: null, alerts: 0 };
    atomicWriteFileSync(statusFile, safeJson(doc));
    appendEvent(eventsFile, { ts: nowMs, type: "BREAKER_TRIPPED", cycle, reasons: brk.reasons });
    say(`BREAKER TRIPPED (${brk.reasons.join(",")}) — skipping cycle ${cycle}`);
    return doc;
  }

  // 3. Execute multi-chain Curve StableSwap-NG + Protocol PSM + Depeg Stress scan
  const scan = await scanStableDepegs({
    cfg: cfg.scanner,
    rpcByChain,
    opportunities: cfg.opportunities,
    nowMs,
    sample,
  });

  let alerts = 0;
  for (const plan of scan.plans) {
    const key = alertKey(plan);
    const last = lastAlerts.get(key);
    if (last !== undefined && cycle - last < REALERT_EVERY_CYCLES) continue;
    lastAlerts.set(key, cycle);
    alerts++;
    appendEvent(eventsFile, { ts: nowMs, type: "ALERT", cycle, scanner: scan.scanner, plan });
    say(
      `ALERT ${plan.regime} ${plan.routeKind} [${plan.chainName}] ${plan.opportunityId} dir=${plan.direction} flash=$${plan.optimalFlashUsd} net=$${plan.netProfitUsd} dry-run only`,
    );
  }

  for (const res of scan.results) {
    if (res.status === "BLOCKED") {
      appendEvent(eventsFile, {
        ts: nowMs,
        type: "BROKEN_PEG_BLOCKED",
        cycle,
        opportunityId: res.opportunityId,
        chainName: res.chainName,
        pair: res.pair,
        depegBp: res.depegBp,
        reason: res.stressReason ?? res.skipReason,
      });
      say(`BLOCKED ${res.regime} [${res.chainName}] ${res.opportunityId} depeg=${res.depegBp}bp fail-closed`);
    }
  }

  if (scan.status === "ERROR") {
    appendEvent(eventsFile, {
      ts: nowMs,
      type: "SCANNER_ERROR",
      cycle,
      scanner: scan.scanner,
      error: scan.error,
      detail: scan.summary?.detail,
    });
  }

  const doc = {
    ...base,
    halted: false,
    haltReason: null,
    breaker: brk,
    scanner: {
      name: scan.scanner,
      status: scan.status,
      error: scan.error ?? null,
      summary: scan.summary,
      byChain: scan.byChain,
      byRegime: scan.byRegime,
      plans: scan.plans,
    },
    alerts,
  };
  atomicWriteFileSync(statusFile, safeJson(doc));
  say(
    `cycle ${cycle} status=${scan.status} evaluated=${scan.results.length} actionable=${scan.plans.length} blocked=${scan.summary?.blocked ?? 0} alerts=${alerts}`,
  );
  return doc;
}

/**
 * CLI entry point. Exit codes:
 *   0 = OK
 *   1 = internal runtime error
 *   2 = refused (STABLE_DEPEG_LIVE_ARMED !== "0", invalid config, bad CLI args)
 *   3 = HALT file present or circuit breaker tripped (under --once)
 */
export async function main(argv = process.argv.slice(2), deps = {}) {
  const env = deps.env ?? process.env;
  const now = deps.now ?? (() => Date.now());
  const stdout = deps.stdout ?? process.stdout;
  const say = (line) => stdout.write(`${redactUrl(`[stable-depeg] ${line}`)}\n`);

  try {
    if (deps.loadDotenv !== false && env === process.env) loadEnvFile(path.join(MODULE_DIR, ".env"), env);
    assertDisarmed(env); // Strictly refuses STABLE_DEPEG_LIVE_ARMED !== "0" BEFORE any network or disk I/O
    const args = parseArgs(argv);
    if (args.help) {
      stdout.write(`${HELP}\n`);
      return 0;
    }
    const cfg = buildConfig(env, args);
    const breaker = createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now });

    const rpcByChain = new Map();
    if (!args.offlineSample) {
      for (const [chainName, meta] of Object.entries(SUPPORTED_CHAINS)) {
        const urls = cfg.chainRpcUrls[chainName] ?? [];
        if (deps.rpcFactory) {
          const r = deps.rpcFactory(chainName, meta, urls);
          if (r) rpcByChain.set(chainName, r);
        } else if (urls.length > 0) {
          rpcByChain.set(
            chainName,
            makeFailoverRpc(urls, {
              expectChainId: meta.chainId,
              fetchImpl: deps.fetchImpl ?? globalThis.fetch,
              onSwitch: (a, b) => say(`rpc failover [${chainName}] ${a} -> ${b}`),
            }),
          );
        }
      }
    }

    say(
      `DRY RUN ONLY, STABLE_DEPEG_LIVE_ARMED=0, broadcast_capable=${BROADCAST_CAPABLE}, state=${path.relative(process.cwd(), cfg.stateDir) || "."}${args.offlineSample ? ", offline sample" : ""}`,
    );

    const lastAlerts = new Map();
    let cycle = 0;
    let last = null;
    let failed = false;

    const runner = createCoalescedRunner(
      async () => {
        cycle++;
        last = await runCycle({
          cfg,
          now,
          cycle,
          sample: args.offlineSample,
          breaker,
          rpcByChain,
          lastAlerts,
          say,
        });
      },
      {
        onError: (e) => {
          failed = true;
          say(`cycle error: ${errText(e)}`);
        },
      },
    );

    if (args.once) {
      await runner.trigger();
      if (failed || last === null) return 1;
      return last.halted ? 3 : 0;
    }

    let stop = false;
    const onStop = () => {
      stop = true;
    };
    process.once("SIGINT", onStop);
    process.once("SIGTERM", onStop);
    while (!stop) {
      runner.trigger();
      await (deps.sleep ?? sleep)(args.pollMs);
      if (deps.maxCycles && cycle >= deps.maxCycles) break;
    }
    await runner.trigger();
    return 0;
  } catch (e) {
    say(`refused: ${errText(e)}`);
    return e instanceof SafetyError ? 2 : 1;
  }
}

const isMain = process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href;
if (isMain) {
  main().then(
    (code) => process.exit(code),
    (e) => {
      process.stderr.write(`${errText(e)}\n`);
      process.exit(1);
    },
  );
}
