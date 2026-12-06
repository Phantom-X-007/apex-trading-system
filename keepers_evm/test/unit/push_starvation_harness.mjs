// W68 PR #769 round 5 (Gemini P1, push-trigger starvation): shared offline harness for the runner-level tests in
// keepers_evm, stablecoin_depeg_bot, univ4_fluid_bot and sol_jito_bot. A fake newHeads socket (or a loopback relay bus)
// is spammed far faster than the min wake spacing while every cycle awaits a slow mock RPC (35-60 ms), the pattern that
// used to keep a coalesced loop's drain() busy forever: no poll timer, no signal handler, main() never returned.
// Nothing here touches a network; every timer and socket is closed by the caller's cleanup.
import fs from "node:fs";
import path from "node:path";

export const HASH = (n) => `0x${n.toString(16).padStart(64, "0")}`;
export const delay = (ms) => new Promise((r) => setTimeout(r, ms));

/** Fake newHeads WebSocket: answers eth_chainId with `chainIdHex`; `FakeWs.sockets` lists every socket created. */
export function makeFakeWs(chainIdHex = "0x1") {
  return class FakeWs {
    static sockets = [];
    constructor(url) {
      this.url = url;
      this.listeners = new Map();
      this.closed = false;
      FakeWs.sockets.push(this);
      queueMicrotask(() => this.emit("open", {}));
    }
    addEventListener(type, fn) {
      if (!this.listeners.has(type)) this.listeners.set(type, []);
      this.listeners.get(type).push(fn);
    }
    send(s) {
      const m = JSON.parse(s);
      if (m.method === "eth_chainId") queueMicrotask(() => this.emit("message", { data: JSON.stringify({ jsonrpc: "2.0", id: m.id, result: chainIdHex }) }));
    }
    emit(type, ev) {
      if (this.closed && type === "message") return;
      for (const fn of this.listeners.get(type) ?? []) fn(ev);
    }
    close() {
      this.closed = true;
    }
  };
}

/** A newHeads frame: block `n`, `ageS` seconds old (3,600 = a 1-hour-stale head: a wake, never a healthy stream). */
export function headFrame(n, ageS = 3_600) {
  const ts = Math.floor(Date.now() / 1000) - ageS;
  return {
    data: JSON.stringify({
      jsonrpc: "2.0",
      method: "eth_subscription",
      params: { subscription: "0x1", result: { number: `0x${n.toString(16)}`, hash: HASH(n), timestamp: `0x${ts.toString(16)}`, baseFeePerGas: "0x3b9aca00" } },
    }),
  };
}

export async function waitFor(pred, { timeoutMs = 3_000, stepMs = 10 } = {}) {
  const end = Date.now() + timeoutMs;
  while (Date.now() < end) {
    if (await pred()) return true;
    await delay(stepMs);
  }
  return Boolean(await pred());
}

/** Settles `p` within `ms`: { settled, value, error }. Never leaves a timer behind. */
export async function within(p, ms) {
  let timer;
  const timeout = new Promise((r) => {
    timer = setTimeout(() => r({ settled: false }), ms);
  });
  try {
    return await Promise.race([p.then((value) => ({ settled: true, value }), (error) => ({ settled: true, error })), timeout]);
  } finally {
    clearTimeout(timer);
  }
}

/** Calls `emitOne` every `everyMs` until stop(); every frame is counted. */
export function startSpam(emitOne, everyMs = 15) {
  let frames = 0;
  const timer = setInterval(() => {
    frames += 1;
    emitOne(frames);
  }, everyMs);
  return {
    get frames() {
      return frames;
    },
    stop: () => clearInterval(timer),
  };
}

/** The `soakMetrics.pushTrigger` block of `<dir>/keeper_status.json`, or null while the file is missing / mid-write. */
export function readPushStatus(dir, file = "keeper_status.json") {
  try {
    return JSON.parse(fs.readFileSync(path.join(dir, file), "utf8")).soakMetrics?.pushTrigger ?? null;
  } catch {
    return null;
  }
}

/** SIGINT / SIGTERM listeners currently registered on this process (the runner must remove its own on stop). */
export const signalListeners = () => process.listenerCount("SIGINT") + process.listenerCount("SIGTERM");
