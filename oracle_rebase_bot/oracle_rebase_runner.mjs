/**
 * APEX Oracle-Lag, Rebase-Block & Pendle Bot — unified coalesced DRY-RUN loop (Wave 18-B, Pure Lane A).
 *
 * Orchestrates all three read-only scanners in a single coalesced polling loop:
 *   1. Oracle-Lag Deviation & Heartbeat Pre-Stager (`oracle_lag_watcher.mjs`)
 *   2. LST / ERC-4626 Rebase-Block Arb Scanner (`rebase_arb_scanner.mjs`)
 *   3. Pendle `SY <-> PT + YT` Flash-Mint / Maturity Convergence Scanner (`pendle_arb_scanner.mjs`)
 *
 * Each cycle enforces HALT + persisted rolling revert-gas circuit breaker -> runs scanners -> deduplicates
 * alerts -> writes atomic `state/paper/oracle_rebase_bot/keeper_status.json` + rotated `events.jsonl`.
 *
 * STRICTLY DISARMED: `ORACLE_REBASE_LIVE_ARMED=0` enforced; any value !== "0" exits non-zero (exit 2).
 */
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import {
  SCHEMA_VERSION,
  BROADCAST_CAPABLE,
  DEFAULT_STATE_DIR,
  SafetyError,
  assertDisarmed,
  atomicWriteFileSync,
  appendEvent,
  checkHalt,
  createCircuitBreaker,
  errText,
  loadEnvFile,
  makeFailoverRpc,
  parseDecimalToScaled,
  redactUrl,
  reqInt,
  safeJson,
  sleep,
} from "./rpc_safety.mjs";
import { oracleLagConfigFromEnv, scanOracleLag } from "./oracle_lag_watcher.mjs";
import { rebaseArbConfigFromEnv, scanRebaseArb } from "./rebase_arb_scanner.mjs";
import { pendleArbConfigFromEnv, scanPendleArb } from "./pendle_arb_scanner.mjs";

const MODULE_DIR = path.dirname(fileURLToPath(import.meta.url));
const REALERT_EVERY_CYCLES = 30;

export const HELP = `usage: node oracle_rebase_runner.mjs [--once] [--poll-ms N] [--offline-sample] [--state-dir DIR] [--help]
  --once             run one cycle and exit (exit 3 if HALT or the circuit breaker is tripped)
  --poll-ms N        coalesced loop interval in ms (500..600000, default 3000)
  --offline-sample   run all 3 scanners on built-in fixtures with zero network access
  --state-dir DIR    state directory (default state/paper/oracle_rebase_bot; ORACLE_REBASE_STATE_DIR overrides)
STRICTLY DISARMED: ORACLE_REBASE_LIVE_ARMED=0 is enforced; this Lane A build is read-only and cannot broadcast.`;

export function parseArgs(argv) {
  const out = { once: false, pollMs: 3000, offlineSample: false, stateDir: null, help: false };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--once") out.once = true;
    else if (a === "--offline-sample") out.offlineSample = true;
    else if (a === "--help" || a === "-h") out.help = true;
    else if (a === "--poll-ms") {
      const v = argv[++i];
      if (!/^\d{1,7}$/.test(v ?? "")) throw new SafetyError("USAGE", "--poll-ms needs an integer");
      out.pollMs = reqInt("--poll-ms", Number(v), { min: 500, max: 600_000 });
    } else if (a === "--state-dir") {
      const v = argv[++i];
      if (!v) throw new SafetyError("USAGE", "--state-dir needs a path");
      out.stateDir = v;
    } else {
      throw new SafetyError("USAGE", `unknown argument ${String(a).slice(0, 40)}`);
    }
  }
  return out;
}

/**
 * Coalesce triggers of an async cycle: triggers arriving while a cycle is active queue at most one follow-up run.
 */
export function createCoalescedRunner(task, { onError = () => {} } = {}) {
  let running = null;
  let queued = false;
  async function loop() {
    do {
      queued = false;
      try {
        await task();
      } catch (e) {
        onError(e);
      }
    } while (queued);
  }
  function trigger() {
    if (running) {
      queued = true;
      return running;
    }
    running = loop().finally(() => {
      running = null;
    });
    return running;
  }
  return {
    trigger,
    get busy() {
      return running !== null;
    },
  };
}

export function buildConfig(env, args) {
  const stateDir = path.resolve(args.stateDir || env.ORACLE_REBASE_STATE_DIR || DEFAULT_STATE_DIR);
  return {
    stateDir,
    oracleLag: oracleLagConfigFromEnv(env),
    rebaseArb: rebaseArbConfigFromEnv(env),
    pendleArb: pendleArbConfigFromEnv(env),
    breaker: {
      maxRollingRevertGasUsdMicro: parseDecimalToScaled(
        "ORACLE_REBASE_MAX_REVERT_GAS_USD",
        env.ORACLE_REBASE_MAX_REVERT_GAS_USD || "25",
        6,
      ),
      windowS: reqInt("ORACLE_REBASE_REVERT_WINDOW_S", Number(env.ORACLE_REBASE_REVERT_WINDOW_S || 3600), { min: 1 }),
      maxConsecutiveReverts: reqInt(
        "ORACLE_REBASE_MAX_CONSECUTIVE_REVERTS",
        Number(env.ORACLE_REBASE_MAX_CONSECUTIVE_REVERTS || 3),
        { min: 1 },
      ),
    },
  };
}

function alertKey(plan) {
  return `${plan.kind}:${plan.opportunityId}:${plan.level ?? "READY"}`;
}

/** Execute one cycle and atomically write `keeper_status.json` + rotated `events.jsonl`. */
export async function runCycle(ctx) {
  const { cfg, now, cycle, sample, breaker, rpcFor, fetchImpl, lastAlerts, rateHistory, say } = ctx;
  const nowMs = now();
  const halt = checkHalt(cfg.stateDir);
  const brk = breaker.status();
  const statusFile = path.join(cfg.stateDir, "keeper_status.json");
  const eventsFile = path.join(cfg.stateDir, "events.jsonl");
  const base = {
    schema: SCHEMA_VERSION,
    ts: nowMs,
    cycle,
    armed: false,
    dryRun: true,
    broadcastCapable: BROADCAST_CAPABLE,
    offlineSample: sample,
  };

  if (halt.halted || brk.tripped) {
    const reason = halt.halted ? `HALT: ${halt.reason}` : `BREAKER: ${brk.reasons.join(",")}`;
    const doc = { ...base, halted: true, haltReason: reason, breaker: brk, scanners: {}, alerts: 0 };
    atomicWriteFileSync(statusFile, safeJson(doc));
    appendEvent(eventsFile, { ts: nowMs, type: "HALTED", cycle, reason });
    say(`cycle ${cycle} HALTED (${reason}); no scanner ran`);
    return doc;
  }

  const [oracleLag, rebaseArb, pendleArb] = await Promise.all([
    scanOracleLag({
      cfg: cfg.oracleLag,
      rpc: sample ? null : rpcFor("oracle_lag", cfg.oracleLag),
      fetchImpl,
      nowMs,
      sample,
    }),
    scanRebaseArb({
      cfg: cfg.rebaseArb,
      rpc: sample ? null : rpcFor("rebase_arb", cfg.rebaseArb),
      nowMs,
      sample,
      rateHistory,
    }),
    scanPendleArb({
      cfg: cfg.pendleArb,
      rpc: sample ? null : rpcFor("pendle_arb", cfg.pendleArb),
      nowMs,
      sample,
    }),
  ]);

  let alerts = 0;
  for (const scan of [oracleLag, rebaseArb, pendleArb]) {
    for (const plan of scan.plans) {
      const key = alertKey(plan);
      const last = lastAlerts.get(key);
      if (last !== undefined && cycle - last < REALERT_EVERY_CYCLES) continue;
      lastAlerts.set(key, cycle);
      alerts++;
      appendEvent(eventsFile, { ts: nowMs, type: "ALERT", cycle, scanner: scan.scanner, plan });
      say(`ALERT ${plan.kind} ${scan.scanner} ${plan.opportunityId} net_usd_micro=${plan.netProfitUsdMicro} dry-run only`);
    }
  }

  const scanners = {};
  for (const scan of [oracleLag, rebaseArb, pendleArb]) {
    scanners[scan.scanner] = {
      status: scan.status,
      error: scan.error ?? null,
      evaluated: scan.results.length,
      plans: scan.plans.length,
      summary: scan.summary,
    };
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
  }

  const doc = { ...base, halted: false, haltReason: null, breaker: brk, scanners, alerts };
  atomicWriteFileSync(statusFile, safeJson(doc));
  say(`cycle ${cycle} ${Object.entries(scanners).map(([k, v]) => `${k}=${v.status}`).join(" ")} alerts=${alerts}`);
  return doc;
}

/**
 * CLI entry point. Exit codes:
 *   0 = OK
 *   1 = internal runtime error
 *   2 = refused (ORACLE_REBASE_LIVE_ARMED !== "0", invalid config, bad CLI args)
 *   3 = HALT file present or circuit breaker tripped (under --once)
 */
export async function main(argv = process.argv.slice(2), deps = {}) {
  const env = deps.env ?? process.env;
  const now = deps.now ?? (() => Date.now());
  const stdout = deps.stdout ?? process.stdout;
  const say = (line) => stdout.write(`${redactUrl(`[oracle-rebase] ${line}`)}\n`);

  try {
    if (deps.loadDotenv !== false && env === process.env) loadEnvFile(path.join(MODULE_DIR, ".env"), env);
    assertDisarmed(env); // Strictly refuses ORACLE_REBASE_LIVE_ARMED !== "0" before any I/O
    const args = parseArgs(argv);
    if (args.help) {
      stdout.write(`${HELP}\n`);
      return 0;
    }
    const cfg = buildConfig(env, args);
    const breaker = createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now });
    const rpcCache = new Map();
    const rpcFor = (name, scfg) => {
      if (deps.rpcFactory) return deps.rpcFactory(name, scfg);
      if (!scfg.enabled || !scfg.rpcUrls?.length) return null;
      const key = `${scfg.chainId}|${scfg.rpcUrls.join(",")}`;
      if (!rpcCache.has(key)) {
        rpcCache.set(
          key,
          makeFailoverRpc(scfg.rpcUrls, {
            expectChainId: scfg.chainId,
            fetchImpl: deps.fetchImpl ?? globalThis.fetch,
            onSwitch: (a, b) => say(`rpc failover ${a} -> ${b}`),
          }),
        );
      }
      return rpcCache.get(key);
    };

    say(
      `DRY RUN ONLY, ORACLE_REBASE_LIVE_ARMED=0, broadcast_capable=${BROADCAST_CAPABLE}, state=${path.relative(process.cwd(), cfg.stateDir) || "."}${args.offlineSample ? ", offline sample" : ""}`,
    );

    const lastAlerts = new Map();
    const rateHistory = new Map();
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
          rpcFor,
          fetchImpl: deps.fetchImpl ?? globalThis.fetch,
          lastAlerts,
          rateHistory,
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
