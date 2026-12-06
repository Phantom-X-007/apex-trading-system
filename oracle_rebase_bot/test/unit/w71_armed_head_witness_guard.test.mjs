// W71 (PR #751 review P2): an armed main() must have the Pyth Hermes head witness before it touches the key.
//   A  armed with no witness (protocol omitted, or hyperliquid_allmids as the fleet env forwarded it) read the key, took
//      the signer lock, logged LIVE ARMED, could never plan (HEAD_LIVENESS_UNPROVEN) and exited 0 under --once.
//      Now: LIVE_ARMED_REFUSED, exit 2, before any key read, lock or RPC I/O (whatever ORACLE_LAG_ENABLED says).
//   B  with ORACLE_LAG_ENABLED=0 and pyth_hermes without price ids, the stream threw BAD_CONFIG after the live session
//      opened and outside its try/finally: the signer lock file and telemetry timer leaked. Now refused up front, and
//      everything after the live session opens runs under try/finally (proved with an injected witness).
// Offline only: mock EVM (no real RPC), fake WebSocket (no real Hermes), throwaway test keys in a temp dir.
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import { armedEnv, createMockEvm, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { oracleLagConfigFromEnv } from "../../oracle_lag_watcher.mjs";
import * as R from "../../oracle_rebase_runner.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const EXECUTOR = A(0xe7e7);
const NOW_S = 1_800_000_000n;
const NOW_MS = Number(NOW_S * 1_000n);
const HERMES_URL = "wss://hermes.example.invalid/ws";
const ETH_PRICE_ID = "ff61491a931112ddf1bd8147cd1b641375f79f5825126d665480874634fd0ace";

class FakeWs {
  static all = [];
  static onCreate = null;
  constructor(url) {
    this.url = url;
    this.h = {};
    this.closed = false;
    FakeWs.all.push(this);
    const hook = FakeWs.onCreate;
    if (hook) setImmediate(() => hook(this));
  }
  addEventListener(type, fn) { this.h[type] = fn; }
  send() {}
  close() { this.closed = true; }
  open() { this.h.open?.(); }
  emit(publishTimeS) {
    this.h.message?.({ data: JSON.stringify({ type: "price_update", price_feed: { id: ETH_PRICE_ID, price: { price: "323200000000", conf: "100000000", expo: -8, publish_time: Number(publishTimeS) } } }) });
  }
}

/** fs spy: records every call whose first argument names a key file (operator.key / relay_auth.key). */
function keySpyFs() {
  const keyReads = [];
  const fsImpl = new Proxy(fs, {
    get(target, prop) {
      const v = Reflect.get(target, prop);
      if (typeof v !== "function") return v;
      return (...args) => {
        if (/(operator|relay_auth)\.key/.test(String(args[0] ?? ""))) keyReads.push(String(prop));
        return v.apply(target, args);
      };
    },
  });
  return { fsImpl, keyReads };
}

async function runArmed(dir, { extraEnv = {}, deps = {} } = {}) {
  const keyFile = writeKeyFile(dir);
  const lockDir = path.join(dir, "locks");
  const { fsImpl, keyReads } = keySpyFs();
  const mock = createMockEvm({ chainId: 1, executor: EXECUTOR });
  let fetches = 0;
  const fetchImpl = (...a) => {
    fetches++;
    return mock.fetchImpl(...a);
  };
  const logs = [];
  FakeWs.all = [];
  const code = await R.main(["--once", "--state-dir", path.join(dir, "state")], {
    env: { ...armedEnv("ORACLE_REBASE", { keyFile, chainId: 1, executor: EXECUTOR }), ...extraEnv },
    loadDotenv: false,
    now: () => NOW_MS,
    stdout: { write: (s) => logs.push(String(s).trim()) },
    fetchImpl,
    WebSocketImpl: FakeWs,
    onceWitnessTimeoutMs: 200,
    onceWitnessPollMs: 5,
    live: { fetchImpl, fsImpl, lockDir, haltFiles: [] },
    ...deps,
  });
  const locks = fs.existsSync(lockDir) ? fs.readdirSync(lockDir).filter((f) => f.startsWith(".signer_lock_")) : [];
  return { code, logs, keyReads, fetches, locks, sockets: FakeWs.all };
}

const withDir = (fn) => async () => {
  const dir = tempDir("apex-w71-witness-");
  try {
    await fn(dir);
  } finally {
    FakeWs.onCreate = null;
    fs.rmSync(dir, { recursive: true, force: true });
  }
};

describe("W71 P2-A: an armed run without the Hermes head witness is refused before the key", () => {
  for (const [name, extraEnv] of [
    ["protocol omitted", {}],
    ["protocol omitted, ORACLE_LAG_ENABLED=0", { ORACLE_LAG_ENABLED: "0" }],
    ["hyperliquid_allmids (the stale fleet env)", { ORACLE_LAG_WS_PROTOCOL: "hyperliquid_allmids", ORACLE_LAG_WS_URL: "wss://api.hyperliquid.example.invalid/ws", ORACLE_LAG_WS_PRICE_IDS_JSON: "{}" }],
    ["pyth_hermes without a URL, ORACLE_LAG_ENABLED=0", { ORACLE_LAG_ENABLED: "0", ORACLE_LAG_WS_PROTOCOL: "pyth_hermes", ORACLE_LAG_WS_PRICE_SYMBOLS: "ETH" }],
  ]) {
    it(`${name}: exit 2, LIVE_ARMED_REFUSED, no key read, no lock, no RPC, no stream`, withDir(async (dir) => {
      const r = await runArmed(dir, { extraEnv });
      assert.equal(r.code, 2);
      assert.ok(r.logs.some((l) => l.includes("LIVE_ARMED_REFUSED") && l.includes("Pyth Hermes head witness")), r.logs.join("\n"));
      assert.ok(!r.logs.some((l) => l.includes("LIVE ARMED,")), "never logs LIVE ARMED");
      assert.deepEqual(r.keyReads, []);
      assert.deepEqual(r.locks, []);
      assert.equal(r.fetches, 0);
      assert.equal(r.sockets.length, 0);
    }));
  }
});

describe("W71 P2-B: ORACLE_LAG_ENABLED=0 with pyth_hermes and no price ids", () => {
  const extraEnv = { ORACLE_LAG_ENABLED: "0", ORACLE_LAG_WS_PROTOCOL: "pyth_hermes", ORACLE_LAG_WS_URL: HERMES_URL, ORACLE_LAG_WS_PRICE_SYMBOLS: "", ORACLE_LAG_WS_PRICE_IDS_JSON: "{}" };

  it("is refused up front: exit 2, no key read, no leaked .signer_lock_* file", withDir(async (dir) => {
    const r = await runArmed(dir, { extraEnv });
    assert.equal(r.code, 2);
    assert.ok(r.logs.some((l) => l.includes("LIVE_ARMED_REFUSED") && l.includes("no price id")), r.logs.join("\n"));
    assert.deepEqual(r.keyReads, []);
    assert.deepEqual(r.locks, []);
  }));

  it("a throw after the live session opened (injected witness, stream BAD_CONFIG) still releases the signer lock", withDir(async (dir) => {
    const r = await runArmed(dir, { extraEnv, deps: { headLivenessFor: () => null } });
    assert.ok(r.keyReads.length > 0, "the live session did open (key read)");
    assert.ok(r.logs.some((l) => l.includes("LIVE ARMED,")), r.logs.join("\n"));
    assert.ok(r.logs.some((l) => l.includes("BAD_CONFIG")), r.logs.join("\n"));
    assert.equal(r.code, 2);
    assert.deepEqual(r.locks, [], "no leaked .signer_lock_* file");
  }));
});

describe("W71: a healthy armed Hermes config still starts; disarmed defaults unchanged", () => {
  it("pyth_hermes + URL + ORACLE_LAG_WS_PRICE_SYMBOLS=ETH: LIVE ARMED, stream on the Hermes URL, lock released after --once", withDir(async (dir) => {
    FakeWs.onCreate = (ws) => {
      ws.open();
      ws.emit(NOW_S - 2n);
      ws.emit(NOW_S - 1n);
    };
    const r = await runArmed(dir, { extraEnv: { ORACLE_LAG_ENABLED: "0", ORACLE_LAG_WS_PROTOCOL: "pyth_hermes", ORACLE_LAG_WS_URL: HERMES_URL, ORACLE_LAG_WS_PRICE_SYMBOLS: "ETH" } });
    assert.ok(!r.logs.some((l) => l.includes("LIVE_ARMED_REFUSED")), r.logs.join("\n"));
    assert.ok(r.logs.some((l) => l.includes("LIVE ARMED,")), r.logs.join("\n"));
    assert.ok(r.keyReads.length > 0);
    assert.equal(r.sockets.length, 1);
    assert.equal(r.sockets[0].url, HERMES_URL);
    assert.ok(r.sockets[0].closed, "stream closed on exit");
    assert.equal(r.code, 0, r.logs.join("\n"));
    assert.deepEqual(r.locks, [], "signer lock released on exit");
  }));

  it("oracleLagConfigFromEnv({}) keeps its disarmed default, and armedHeadWitnessGap names it", () => {
    const c = oracleLagConfigFromEnv({});
    assert.equal(c.wsProtocol, "hyperliquid_allmids");
    assert.equal(c.wsUrl, "");
    assert.equal(c.enabled, true);
    assert.match(R.armedHeadWitnessGap(c), /ORACLE_LAG_WS_PROTOCOL=pyth_hermes/);
    assert.equal(R.armedHeadWitnessGap({ wsProtocol: "pyth_hermes", wsUrl: HERMES_URL, wsPriceIds: { [`0x${ETH_PRICE_ID}`]: "ETH" } }), null);
  });

  it("a disarmed run with no witness configured is not refused by the armed guard", withDir(async (dir) => {
    const logs = [];
    const code = await R.main(["--once", "--offline-sample", "--state-dir", path.join(dir, "state")], {
      env: { ORACLE_REBASE_LIVE_ARMED: "0" },
      loadDotenv: false,
      now: () => NOW_MS,
      stdout: { write: (s) => logs.push(String(s).trim()) },
      fetchImpl: () => { throw new Error("no network in a disarmed sample run"); },
      WebSocketImpl: FakeWs,
    });
    assert.equal(code, 0, logs.join("\n"));
    assert.ok(logs.some((l) => l.includes("DRY RUN ONLY")));
    assert.ok(!logs.some((l) => l.includes("LIVE_ARMED_REFUSED")));
  }));
});
