/**
 * APEX EVM Hidden Edges Bot — unified coalesced DRY-RUN loop (Wave 17-G, Lane A).
 *
 * One loop over three scanners (Uniswap Firepit/TokenJar basket, Morpho PreLiquidation + AdaptiveCurveIRM, Euler V2
 * EVC batch liquidation). Each cycle: HALT + circuit-breaker gate -> scanners -> de-duplicated alerts ->
 * atomic state/paper/evm_hidden_edges_bot/keeper_status.json + size-rotated events.jsonl.
 *
 *   node hidden_edges_runner.mjs --once                 one cycle, then exit
 *   node hidden_edges_runner.mjs --poll-ms 3000         coalesced loop (a slow cycle queues exactly one more)
 *   node hidden_edges_runner.mjs --once --offline-sample  deterministic fixtures, no network at all
 *   kill switch: create state/paper/evm_hidden_edges_bot/HALT
 *
 * HIDDEN_EDGES_LIVE_ARMED=0 is the only value this build runs with. It contains no signer and its RPC client has a
 * read-only method allowlist, so it cannot broadcast; HIDDEN_EDGES_LIVE_ARMED=1 is refused (exit 2), never honored.
 */
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import {
  SCHEMA_VERSION, BROADCAST_CAPABLE, DEFAULT_STATE_DIR, SafetyError, assertDryRunOnly, atomicWriteFileSync, appendEvent,
  checkHalt, createCircuitBreaker, errText, loadEnvFile, makeFailoverRpc, parseDecimalToScaled, redactUrl, reqInt, safeJson, sleep,
  maskAddress,
} from "./rpc_and_safety.mjs";
import { firepitConfigFromEnv, scanFirepit } from "./firepit_basket_scanner.mjs";
import { morphoConfigFromEnv, scanMorpho } from "./morpho_preliq_watcher.mjs";
import { eulerConfigFromEnv, scanEuler } from "./euler_evc_scanner.mjs";

const MODULE_DIR = path.dirname(fileURLToPath(import.meta.url));
const REALERT_EVERY_CYCLES = 30;

export const HELP = `usage: node hidden_edges_runner.mjs [--once] [--poll-ms N] [--offline-sample] [--state-dir DIR] [--help]
  --once             run one cycle and exit (exit 3 if HALT or the circuit breaker is tripped)
  --poll-ms N        loop interval in ms (500..600000, default 3000)
  --offline-sample   run the scanners on built-in fixtures; no network access
  --state-dir DIR    state directory (default state/paper/evm_hidden_edges_bot, HIDDEN_EDGES_STATE_DIR overrides)
DRY RUN ONLY: HIDDEN_EDGES_LIVE_ARMED must be 0 (default); this build has no signer and cannot broadcast.`;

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
    } else throw new SafetyError("USAGE", `unknown argument ${String(a).slice(0, 40)}`);
  }
  return out;
}

/**
 * Coalesce triggers of an async task: a trigger while it runs queues exactly one more run, started as soon as the
 * current one finishes (a burst during a slow scan costs one rescan; no trigger is silently dropped or doubled).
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
  return { trigger, get busy() { return running !== null; } };
}

export function buildConfig(env, args) {
  const stateDir = path.resolve(args.stateDir || env.HIDDEN_EDGES_STATE_DIR || DEFAULT_STATE_DIR);
  return {
    stateDir,
    firepit: firepitConfigFromEnv(env),
    morpho: morphoConfigFromEnv(env),
    euler: eulerConfigFromEnv(env),
    breaker: {
      maxRollingRevertGasUsdMicro: parseDecimalToScaled("HIDDEN_EDGES_MAX_REVERT_GAS_USD", env.HIDDEN_EDGES_MAX_REVERT_GAS_USD || "25", 6),
      windowS: reqInt("HIDDEN_EDGES_REVERT_WINDOW_S", Number(env.HIDDEN_EDGES_REVERT_WINDOW_S || 3600), { min: 1 }),
      maxConsecutiveReverts: reqInt("HIDDEN_EDGES_MAX_CONSECUTIVE_REVERTS", Number(env.HIDDEN_EDGES_MAX_CONSECUTIVE_REVERTS || 3), { min: 1 }),
    },
  };
}

function alertKey(plan) {
  return `${plan.kind}:${plan.opportunityId}:${plan.level ?? "READY"}`;
}

/** One cycle. Returns the status document that was (atomically) written. */
export async function runCycle(ctx) {
  const { cfg, now, cycle, sample, breaker, rpcFor, lastAlerts, say } = ctx;
  const nowMs = now();
  const halt = checkHalt(cfg.stateDir);
  const brk = breaker.status();
  const statusFile = path.join(cfg.stateDir, "keeper_status.json");
  const eventsFile = path.join(cfg.stateDir, "events.jsonl");
  const base = { schema: SCHEMA_VERSION, ts: nowMs, cycle, armed: false, dryRun: true, broadcastCapable: BROADCAST_CAPABLE, offlineSample: sample };

  if (halt.halted || brk.tripped) {
    const reason = halt.halted ? `HALT: ${halt.reason}` : `BREAKER: ${brk.reasons.join(",")}`;
    const doc = { ...base, halted: true, haltReason: reason, breaker: brk, scanners: {}, alerts: 0 };
    atomicWriteFileSync(statusFile, safeJson(doc));
    appendEvent(eventsFile, { ts: nowMs, type: "HALTED", cycle, reason });
    say(`cycle ${cycle} HALTED (${reason}); no scanner ran`);
    return doc;
  }

  const run = (name, fn, scfg) => fn({ cfg: scfg, rpc: sample ? null : rpcFor(name, scfg), nowMs, sample });
  const [firepit, morpho, euler] = await Promise.all([
    run("firepit", scanFirepit, cfg.firepit),
    run("morpho", scanMorpho, cfg.morpho),
    run("euler", scanEuler, cfg.euler),
  ]);

  let alerts = 0;
  for (const scan of [firepit, morpho, euler]) {
    for (const plan of scan.plans) {
      const key = alertKey(plan);
      const last = lastAlerts.get(key);
      if (last !== undefined && cycle - last < REALERT_EVERY_CYCLES) continue;
      lastAlerts.set(key, cycle);
      alerts++;
      appendEvent(eventsFile, { ts: nowMs, type: "ALERT", cycle, scanner: scan.scanner, plan });
      const who = plan.borrower ?? plan.violator ?? plan.tokenJarId;
      say(`ALERT ${plan.kind} ${scan.scanner} ${String(who).startsWith("0x") ? maskAddress(who) : who} dry-run only, nothing broadcast`);
    }
  }
  const scanners = {};
  for (const scan of [firepit, morpho, euler]) {
    scanners[scan.scanner] = { status: scan.status, error: scan.error ?? null, evaluated: scan.results.length, plans: scan.plans.length, summary: scan.summary };
    if (scan.status === "ERROR") appendEvent(eventsFile, { ts: nowMs, type: "SCANNER_ERROR", cycle, scanner: scan.scanner, error: scan.error, detail: scan.summary?.detail });
  }
  const doc = { ...base, halted: false, haltReason: null, breaker: brk, scanners, alerts };
  atomicWriteFileSync(statusFile, safeJson(doc));
  say(`cycle ${cycle} ${Object.entries(scanners).map(([k, v]) => `${k}=${v.status}`).join(" ")} alerts=${alerts}`);
  return doc;
}

/**
 * CLI entry. Returns the process exit code: 0 ok, 2 refused / bad config / bad usage, 3 halted or breaker tripped.
 * Dependencies are injectable so the tests run it offline.
 */
export async function main(argv = process.argv.slice(2), deps = {}) {
  const env = deps.env ?? process.env;
  const now = deps.now ?? (() => Date.now());
  const stdout = deps.stdout ?? process.stdout;
  const say = (line) => stdout.write(`${redactUrl(`[hidden-edges] ${line}`)}\n`);
  try {
    if (deps.loadDotenv !== false && env === process.env) loadEnvFile(path.join(MODULE_DIR, ".env"), env);
    assertDryRunOnly(env); // HIDDEN_EDGES_LIVE_ARMED=1 (or anything not 0/1) stops here, before any I/O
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
      const k = `${scfg.chainId}|${scfg.rpcUrls.join(",")}`;
      if (!rpcCache.has(k)) rpcCache.set(k, makeFailoverRpc(scfg.rpcUrls, { expectChainId: scfg.chainId, fetchImpl: deps.fetchImpl ?? globalThis.fetch, onSwitch: (a, b) => say(`rpc failover ${a} -> ${b}`) }));
      return rpcCache.get(k);
    };
    say(`DRY RUN ONLY, armed=0, broadcast_capable=${BROADCAST_CAPABLE}, state=${path.relative(process.cwd(), cfg.stateDir) || "."}${args.offlineSample ? ", offline sample" : ""}`);

    const lastAlerts = new Map();
    let cycle = 0;
    let last = null;
    let failed = false;
    const runner = createCoalescedRunner(async () => {
      cycle++;
      last = await runCycle({ cfg, now, cycle, sample: args.offlineSample, breaker, rpcFor, lastAlerts, say });
    }, { onError: (e) => {
      failed = true;
      say(`cycle error: ${errText(e)}`);
    } });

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
  main().then((code) => process.exit(code), (e) => {
    process.stderr.write(`${errText(e)}\n`);
    process.exit(1);
  });
}

