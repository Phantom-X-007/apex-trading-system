/**
 * Live Jito tip-floor feed for sol_jito_bot (W68, Lane B, read-only).
 *
 * Reads Jito's public landed-tip percentiles (P50 / P75 / P95, published in SOL) in the BACKGROUND on a timer and keeps the
 * last good read with a monotonic-clock age. The tip calculation never awaits this feed: `resolve(fixedFloors)` is
 * synchronous and returns the live floors only while fresh, else the fixed env floors with the reason. Parsing is strict:
 * raw JSON number tokens (no float rounding), converted to integer lamports by ceiling, each in [1, 1 SOL], and
 * P50 <= P75 <= P95. The floors only feed the calibrator: the 5 SOL cap, share-of-profit cap and profit floor are applied
 * after them, unchanged. Fetch / parse logic follows meme_jito_bot/meme_rpc_jito.mjs (copied, not imported across bots).
 */
import { performance } from "node:perf_hooks";

export const JITO_TIP_FLOOR_URL = "https://bundles.jito.wtf/api/v1/bundles/tip_floor";
export const DEFAULT_LIVE_TIP_FLOOR_MAX_AGE_MS = 60_000;
export const DEFAULT_LIVE_TIP_FLOOR_REFRESH_MS = 10_000;
export const DEFAULT_LIVE_TIP_FLOOR_TIMEOUT_MS = 2_500;
/** A published floor above 1 SOL is treated as malformed (it is never a floor anyone should anchor on). */
export const MAX_SANE_LIVE_TIP_FLOOR_LAMPORTS = 1_000_000_000n;
/**
 * W69 #822 review 2. Measured on the public endpoint (2026-12-07, 152 read-only reads over 14 min): a new row every 26-34 s,
 * already 38.5-70.7 s old when read. `maxAgeMs` (env) bounds the time since the last good fetch; this bounds the row's own `time` (its age at
 * fetch plus the time since): the slowest observed row, one missed publish (+30 s) and a refresh (+10 s), rounded up.
 */
export const DEFAULT_LIVE_TIP_FLOOR_MAX_ROW_AGE_MS = 120_000;
/**
 * Upward bound against the owner's fixed floors: a live percentile above `fixed * ratio` falls back to the fixed floors
 * (LIVE_TIP_FLOOR_JUMP). Measured genuine P95 reached 97x the default fixed P95 (0.0243 SOL); 200x is twice that. Past it,
 * the fixed floors bid lower than the market: the bundle may not land, which costs nothing (zero revert burn). Below the
 * band, one endpoint can lift the bid, but never past the share-of-profit cap and the profit floor. There is no lower ratio
 * and no refresh-to-refresh step bound: genuine P75 sat 34x below the default fixed P75 and genuine P95 moved 637x between
 * two consecutive rows. A lower floor only lowers the bid, and the tip engine never bids below Jito's 1000-lamport minimum.
 */
export const DEFAULT_MAX_TIP_FLOOR_JUMP_RATIO = 200n;
/**
 * W69 #822 review 4. Jito publishes one tip-floor API, so a live floor is never confirmed by a second, independent source.
 * One unconfirmed source may therefore only LOWER a bid: each live percentile is used up to `fixed * ratio` (default 1: the
 * owner's fixed floor itself) and capped there. Below, it is bounded by Jito's 1000-lamport minimum tip, which the tip engine
 * never bids under; a floor that is too low only costs a bundle that does not land (zero revert burn). Raising a bid above
 * the owner's floor would pay a lie out of profit, so that is the owner's call (raise SOL_JITO_TIP_FLOOR_P*_LAMPORTS), never
 * one endpoint's. In the 57 real fixture reads, live P50 / P75 sat below the default fixed floors in 55 (the savings stay) and
 * P95 above the fixed P95 in 19 (those bids are now the fixed P95, as with the feed off).
 */
export const DEFAULT_MAX_LIVE_TIP_FLOOR_RAISE_RATIO = 1n;
const MAX_FUTURE_ROW_SKEW_MS = 5_000;
const ISO_UTC_TIME_RE = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})$/;
const MAX_BODY_CHARS = 65_536;
/** Byte bound on the HTTP body while it streams (the read is cancelled past it, never buffered whole). */
export const MAX_TIP_FLOOR_BODY_BYTES = 65_536;
const FIELDS = Object.freeze([
  ["tipFloorP50Lamports", "landed_tips_50th_percentile", "p50"],
  ["tipFloorP75Lamports", "landed_tips_75th_percentile", "p75"],
  ["tipFloorP95Lamports", "landed_tips_95th_percentile", "p95"],
]);
const TOKEN_RE = /"(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/g;

/** `SOL_JITO_LIVE_TIP_FLOOR`: unset / "" / "0" = off (fixed floors), "1" = on; anything else is a config error. */
export function readLiveTipFloorFlag(env) {
  const raw = env?.SOL_JITO_LIVE_TIP_FLOOR;
  if (raw === undefined || String(raw).trim() === "" || String(raw).trim() === "0") return false;
  if (String(raw).trim() === "1") return true;
  throw new RangeError('SOL_JITO_LIVE_TIP_FLOOR must be "0" or "1"');
}

/** Decimal SOL literal -> integer lamports (ceiling). Refuses signs, NaN / Infinity, and anything that is not a plain number. */
export function solLiteralToLamports(value) {
  const parts = /^(\d{1,20})(?:\.(\d{1,30}))?(?:[eE]([+-]?\d{1,3}))?$/.exec(typeof value === "string" ? value : "");
  if (!parts) throw new RangeError("tip floor is not a non-negative decimal SOL literal");
  const fraction = parts[2] ?? "";
  const power = 9 - fraction.length + Number(parts[3] ?? 0);
  if (Math.abs(power) > 40) throw new RangeError("tip floor exponent out of range");
  const digits = BigInt(parts[1] + fraction);
  if (power >= 0) return digits * 10n ** BigInt(power);
  const div = 10n ** BigInt(-power);
  return (digits + div - 1n) / div;
}

/** Parses Jito's tip_floor body into exact lamport floors, or throws. Number tokens stay raw strings (no float rounding). */
export function parseJitoTipFloorBody(body) {
  if (typeof body !== "string" || body.length > MAX_BODY_CHARS) throw new RangeError("tip floor body missing or too large");
  const data = JSON.parse(body.replace(TOKEN_RE, (t) => (t.startsWith('"') ? t : JSON.stringify(t))));
  const row = Array.isArray(data) ? data[0] : null;
  if (!row || typeof row !== "object" || Array.isArray(row)) throw new RangeError("tip floor body has no percentile row");
  if (typeof row.time !== "string" || !ISO_UTC_TIME_RE.test(row.time)) throw new RangeError("tip floor row time missing or invalid");
  const rowTimeMs = Date.parse(row.time);
  if (!Number.isFinite(rowTimeMs)) throw new RangeError("tip floor row time invalid");
  const out = {};
  for (const [key, field] of FIELDS) {
    const lamports = solLiteralToLamports(row[field]);
    if (lamports < 1n || lamports > MAX_SANE_LIVE_TIP_FLOOR_LAMPORTS) throw new RangeError(`${field} out of range`);
    out[key] = lamports;
  }
  if (out.tipFloorP50Lamports > out.tipFloorP75Lamports || out.tipFloorP75Lamports > out.tipFloorP95Lamports) {
    throw new RangeError("tip floor percentiles are not monotonic");
  }
  Object.defineProperty(out, "rowTimeMs", { value: rowTimeMs, enumerable: false });
  return Object.freeze(out);
}

function exceedsTipFloorJump(candidate, fixed, ratio) {
  if (ratio === null) return false;
  for (const [key] of FIELDS) {
    const a = fixed?.[key];
    if (typeof a === "bigint" && a >= 1n && candidate[key] > a * ratio) return true;
  }
  return false;
}

/** Owner's fixed curve: exact BigInts, `0 <= P50 <= P75 <= P95` (the tip engine's own curve rule). */
function isValidFixedCurve(fixed) {
  const v = FIELDS.map(([key]) => fixed?.[key]);
  return v.every((x) => typeof x === "bigint" && x >= 0n) && v[0] <= v[1] && v[1] <= v[2];
}

function readOnlyEndpoint(endpoint) {
  let url;
  try {
    url = new URL(endpoint);
  } catch {
    throw new RangeError("tip floor endpoint is invalid");
  }
  const local = url.protocol === "http:" && ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
  if ((url.protocol !== "https:" && !local) || url.username || url.password || url.hash) {
    throw new RangeError("tip floor endpoint must be https without credentials or fragment");
  }
  return url.href;
}

/**
 * Reads a fetch Response body as UTF-8 text, cancelling the stream once it passes `maxBytes` (a hostile or broken endpoint
 * cannot make the feed buffer an unbounded body). Falls back to `text()` + a byte check when there is no readable stream.
 */
export async function readBoundedBodyText(res, maxBytes = MAX_TIP_FLOOR_BODY_BYTES) {
  const reader = res?.body && typeof res.body.getReader === "function" ? res.body.getReader() : null;
  if (!reader) {
    const text = await res.text();
    if (typeof text !== "string" || Buffer.byteLength(text, "utf8") > maxBytes) throw new RangeError("tip floor body too large");
    return text;
  }
  const decoder = new TextDecoder("utf-8", { fatal: true });
  let total = 0;
  let out = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > maxBytes) {
      try {
        await reader.cancel();
      } catch {
        // already closed / errored: nothing more to release
      }
      throw new RangeError("tip floor body too large");
    }
    out += decoder.decode(value, { stream: true });
  }
  return out + decoder.decode();
}

function positiveInt(value, label) {
  if (!Number.isSafeInteger(value) || value < 1) throw new RangeError(`${label} must be a positive integer`);
  return value;
}

/**
 * Background tip-floor cache. `start()` refreshes now and every `refreshMs` (single-flight, never throws); `resolve()` is
 * synchronous and never triggers I/O. Only a successful, valid read moves the age, so a failing feed ages out to fixed.
 */
export function createLiveTipFloorFeed({
  enabled = true,
  fetchImpl = globalThis.fetch,
  endpoint = JITO_TIP_FLOOR_URL,
  maxAgeMs = DEFAULT_LIVE_TIP_FLOOR_MAX_AGE_MS,
  refreshMs = DEFAULT_LIVE_TIP_FLOOR_REFRESH_MS,
  timeoutMs = DEFAULT_LIVE_TIP_FLOOR_TIMEOUT_MS,
  maxRowAgeMs = DEFAULT_LIVE_TIP_FLOOR_MAX_ROW_AGE_MS,
  maxJumpRatio = DEFAULT_MAX_TIP_FLOOR_JUMP_RATIO,
  maxRaiseRatio = DEFAULT_MAX_LIVE_TIP_FLOOR_RAISE_RATIO,
  nowMs = () => Date.now(),
  monoNowMs = () => performance.now(),
  setIntervalFn = setInterval,
  clearIntervalFn = clearInterval,
} = {}) {
  const url = readOnlyEndpoint(endpoint);
  positiveInt(maxAgeMs, "maxAgeMs");
  positiveInt(refreshMs, "refreshMs");
  positiveInt(timeoutMs, "timeoutMs");
  positiveInt(maxRowAgeMs, "maxRowAgeMs");
  if (maxJumpRatio !== null && (typeof maxJumpRatio !== "bigint" || maxJumpRatio < 1n)) {
    throw new RangeError("maxJumpRatio must be a positive BigInt or null");
  }
  if (maxRaiseRatio !== null && (typeof maxRaiseRatio !== "bigint" || maxRaiseRatio < 1n)) {
    throw new RangeError("maxRaiseRatio must be a positive BigInt or null");
  }
  let floors = null;
  let fetchedAtMono = null;
  let rowAgeAtFetchMs = 0;
  let lastError = null;
  let inFlight = null;
  let inFlightAbort = null;
  let timer = null;
  const stats = { reads: 0, failures: 0 };

  function refresh() {
    if (!enabled) return Promise.resolve();
    if (inFlight) return inFlight;
    inFlight = (async () => {
      let stage = "LIVE_READ_FAILED";
      const controller = new AbortController();
      inFlightAbort = controller;
      try {
        // stop() aborts an in-flight read; the timeout bounds a hung one.
        const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(timeoutMs)]);
        const res = await fetchImpl(url, { method: "GET", redirect: "error", signal });
        if (!res || res.ok !== true) throw new Error("tip floor HTTP failure");
        const text = await readBoundedBodyText(res);
        stage = "LIVE_READ_MALFORMED";
        const parsed = parseJitoTipFloorBody(text);
        const wallAgeMs = nowMs() - parsed.rowTimeMs;
        if (!Number.isFinite(wallAgeMs) || wallAgeMs > maxRowAgeMs || wallAgeMs < -MAX_FUTURE_ROW_SKEW_MS) {
          stage = "LIVE_READ_STALE";
          throw new RangeError("tip floor row time is stale or future-skewed");
        }
        floors = parsed;
        fetchedAtMono = monoNowMs();
        rowAgeAtFetchMs = Math.max(0, Math.floor(wallAgeMs));
        lastError = null;
        stats.reads += 1;
      } catch {
        lastError = stage;
        stats.failures += 1;
      } finally {
        inFlight = null;
        if (inFlightAbort === controller) inFlightAbort = null;
      }
    })();
    return inFlight;
  }

  /** Synchronous hot-path read: `{ floors, status }` where status.source is "live" or "fixed_fallback" (with reason). */
  function resolve(fixed) {
    const fixedFloors = {
      tipFloorP50Lamports: fixed.tipFloorP50Lamports,
      tipFloorP75Lamports: fixed.tipFloorP75Lamports,
      tipFloorP95Lamports: fixed.tipFloorP95Lamports,
    };
    const base = { maxAgeMs, lastError, reads: stats.reads, failures: stats.failures };
    if (!enabled) return { floors: fixedFloors, status: { source: "fixed_fallback", reason: "LIVE_TIP_FLOOR_DISABLED", ageMs: null, ...base } };
    if (floors === null) {
      return { floors: fixedFloors, status: { source: "fixed_fallback", reason: lastError ?? "NO_LIVE_READ_YET", ageMs: null, ...base } };
    }
    const age = monoNowMs() - fetchedAtMono;
    const ageMs = Number.isFinite(age) ? Math.floor(age) : null;
    if (!Number.isFinite(age) || age < 0 || age > maxAgeMs || age + rowAgeAtFetchMs > maxRowAgeMs) {
      return { floors: fixedFloors, status: { source: "fixed_fallback", reason: "LIVE_READ_STALE", ageMs, ...base } };
    }
    // #822 r5: the fixed curve is validated BEFORE any comparison with it (a jump must never mask an invalid fixed floor).
    // Not exact non-negative monotonic BigInts = no ceiling: the fixed floors as given, exactly as with the feed off.
    if (!isValidFixedCurve(fixedFloors)) {
      return { floors: fixedFloors, status: { source: "fixed_fallback", reason: "FIXED_TIP_FLOOR_INVALID", ageMs, ...base } };
    }
    if (exceedsTipFloorJump(floors, fixedFloors, maxJumpRatio)) {
      return { floors: fixedFloors, status: { source: "fixed_fallback", reason: "LIVE_TIP_FLOOR_JUMP", ageMs, ...base } };
    }
    // #822 r4: an unconfirmed live floor never raises a bid above the owner's fixed floor (x maxRaiseRatio).
    // #822 r5: `lowered` marks each percentile the live read STRICTLY lowered under the fixed one; only those may bid below
    // their floor (jito_tip_engine `liveTipFloorLowered`). A percentile capped back to (or equal to) the fixed floor keeps
    // the fixed floor's refusal semantics, so a live read equal to the fixed floors behaves exactly as the feed being off.
    const used = {};
    const lowered = {};
    let capped = false;
    for (const [key, , tier] of FIELDS) {
      const cap = maxRaiseRatio === null ? null : fixedFloors[key] * maxRaiseRatio;
      const over = cap !== null && floors[key] > cap;
      used[key] = over ? cap : floors[key];
      capped ||= over;
      lowered[tier] = used[key] < fixedFloors[key];
    }
    return { floors: used, lowered, status: { source: "live", reason: capped ? "FRESH_CAPPED_AT_FIXED" : "FRESH", ageMs, ...base } };
  }

  return {
    get enabled() {
      return enabled;
    },
    refresh,
    resolve,
    start() {
      if (!enabled || timer !== null) return;
      void refresh();
      timer = setIntervalFn(() => void refresh(), refreshMs);
      if (timer && typeof timer.unref === "function") timer.unref();
    },
    stop() {
      if (timer !== null) clearIntervalFn(timer);
      timer = null;
      if (inFlightAbort) inFlightAbort.abort();
    },
  };
}

/** Fixed-floor status used when no feed is configured (sample mode, or SOL_JITO_LIVE_TIP_FLOOR unset / "0"). */
export function fixedTipFloorStatus(reason = "LIVE_TIP_FLOOR_DISABLED") {
  return { source: "fixed_fallback", reason, ageMs: null };
}
