/**
 * W68 (Lane B): reconnecting, loopback-only NDJSON reader for deploy/solana_laserstream_relay.mjs's event bus, used as a
 * push trigger by sol_jito_bot. Kept apart from push_trigger.mjs so the EVM bots never load a raw socket module.
 */
import net from "node:net";
import { LOOPBACK_HOSTS, reasonOf } from "./push_trigger.mjs";

/**
 * Reconnecting reader for the relay's loopback NDJSON event bus (`{"seq":N,"topic":"...","payload":...}` per line).
 * Loopback host or a unix socket path only. Backoff `reconnectDelayMs * 2^n` capped at `maxReconnectDelayMs`; the
 * backoff resets only after a connection has stayed up `stableResetMs` (a relay that accepts then drops at once never
 * turns the reconnect into a tight loop). A line over `maxLineBytes` drops the connection (and reconnects).
 * `onEvent({ seq, topic, payload })` gets every topic in `topics` (all when null; the relay numbers ALL topics with ONE
 * sequence, so a sequence-gated consumer must take all of them). `onClose()` fires on every disconnect (the consumer
 * marks its stream down at once). Never throws into the caller; `close()` stops it.
 */
export function createLoopbackBusTrigger({
  port = null,
  host = "127.0.0.1",
  socketPath = null,
  topics = null,
  onEvent = () => {},
  onError = () => {},
  onConnect = () => {},
  onClose = () => {},
  connectImpl = net.connect,
  reconnectDelayMs = 250,
  maxReconnectDelayMs = 5_000,
  stableResetMs = 10_000,
  maxLineBytes = 1_048_576,
} = {}) {
  if (socketPath === null && !LOOPBACK_HOSTS.has(String(host))) throw new RangeError("event bus host must be loopback");
  if (socketPath === null && (!Number.isSafeInteger(port) || port < 1 || port > 65_535)) throw new RangeError("event bus port must be 1-65535");
  const topicSet = Array.isArray(topics) ? new Set(topics) : null;
  let closed = false;
  let socket = null;
  let timer = null;
  let stableTimer = null;
  let retries = 0;
  const stats = { connects: 0, disconnects: 0, lines: 0, events: 0, errors: 0 };

  function schedule() {
    if (closed) return;
    retries += 1;
    const delay = Math.min(maxReconnectDelayMs, reconnectDelayMs * 2 ** Math.min(retries - 1, 8));
    timer = setTimeout(() => {
      timer = null;
      connect();
    }, delay);
    timer.unref?.();
  }

  function connect() {
    if (closed) return;
    let s;
    try {
      s = socketPath !== null ? connectImpl({ path: socketPath }) : connectImpl({ port, host });
    } catch (err) {
      stats.errors += 1;
      onError({ error: reasonOf(err, "CONNECT_FAILED") });
      schedule();
      return;
    }
    socket = s;
    let buffer = "";
    s.setEncoding?.("utf8");
    s.once?.("connect", () => {
      stats.connects += 1;
      if (stableTimer) clearTimeout(stableTimer);
      stableTimer = setTimeout(() => {
        stableTimer = null;
        if (socket === s) retries = 0; // stable for stableResetMs: the next drop reconnects fast again
      }, stableResetMs);
      stableTimer.unref?.();
      try { onConnect(); } catch { /* isolate */ }
    });
    s.on("data", (chunk) => {
      if (closed) return;
      buffer += chunk;
      if (buffer.length > maxLineBytes && !buffer.includes("\n")) {
        stats.errors += 1;
        onError({ error: "LINE_TOO_LONG" });
        s.destroy();
        return;
      }
      let nl = buffer.indexOf("\n");
      while (nl >= 0) {
        const raw = buffer.slice(0, nl);
        buffer = buffer.slice(nl + 1);
        nl = buffer.indexOf("\n");
        if (!raw.trim()) continue;
        stats.lines += 1;
        let msg;
        try {
          msg = JSON.parse(raw);
        } catch {
          continue;
        }
        if (!msg || typeof msg.topic !== "string" || (topicSet && !topicSet.has(msg.topic))) continue;
        stats.events += 1;
        try {
          onEvent({ seq: msg.seq, topic: msg.topic, payload: msg.payload ?? null });
        } catch {
          stats.errors += 1;
        }
      }
    });
    s.on("error", (err) => {
      stats.errors += 1;
      onError({ error: reasonOf(err, "SOCKET_ERROR") });
    });
    s.once("close", () => {
      if (socket === s) socket = null;
      if (stableTimer) {
        clearTimeout(stableTimer);
        stableTimer = null;
      }
      stats.disconnects += 1;
      if (!closed) {
        try { onClose(); } catch { /* observer never breaks reconnects */ }
      }
      schedule();
    });
  }

  connect();
  return Object.freeze({
    close() {
      if (closed) return;
      closed = true;
      if (timer) clearTimeout(timer);
      if (stableTimer) clearTimeout(stableTimer);
      try { socket?.destroy(); } catch { /* ignore */ }
      socket = null;
    },
    stats: () => ({ ...stats }),
  });
}
