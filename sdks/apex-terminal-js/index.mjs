/**
 * Official Zero-Dependency Read-Only JavaScript / TypeScript SDK for APEX TERMINAL (Commercial Edition).
 *
 * Security & Safety Guarantees
 * ----------------------------
 * 1. Strictly read-only HTTP GET surface: zero mutating methods and zero order authority.
 * 2. Pre-socket default-deny IP firewall: every request path is percent-decoded and normalized
 *    before `fetch` is ever invoked. Any path outside the 7 commercial `LICENSED_ALLOWED_PATHS`
 *    throws `ApexIpFirewallError` (`code === "APEX_IP_FIREWALL_BLOCKED"`).
 * 3. Transport hardening: permits ONLY loopback `http://127.0.0.1[:port]`, `http://localhost[:port]`,
 *    or encrypted `https://...`. Refuses redirects (`redirect: "error"`), embedded URL credentials,
 *    and query-string tokens.
 * 4. Automatic commercial wire projection: transmits `X-APEX-Edition: terminal` on every request
 *    and `X-APEX-Token` on authenticated routes, never leaking the bearer token in errors or logs.
 * 5. Pure ESM built-ins only (Node 18+ `fetch`, `URL`, `AbortController`, `TextDecoder`); zero external deps.
 */

export const SDK_VERSION = "1.2.0";

export const LICENSED_ALLOWED_PATHS = Object.freeze([
  "/api/ping",
  "/api/candles",
  "/api/depth",
  "/api/options",
  "/api/stream",
  "/api/apex2",
  "/api/overview",
]);

export const ALLOWED_INTERVALS = Object.freeze(["15m", "1h", "4h", "1d"]);
export const RETRYABLE_STATUS_CODES = Object.freeze([502, 503, 504]);
export const MAX_RESPONSE_BYTES = 10 * 1024 * 1024;
export const MODEL_PROVENANCE = "MODEL_ESTIMATE_NOT_A_QUOTE";

const LICENSED_ALLOWED_SET = new Set(LICENSED_ALLOWED_PATHS);
const RETRYABLE_STATUS_SET = new Set(RETRYABLE_STATUS_CODES);
const MAX_PATH_DECODE_ROUNDS = 3;

const CONTROL_CHAR_RE = /[\x00-\x1f\x7f]/;
const WHITESPACE_RE = /\s/;
const COIN_RE = /^[A-Za-z0-9]{1,20}(?::[A-Za-z0-9]{1,20})?$/;
const SAFE_PATH_RE = /^\/[a-z0-9_./-]*$/;
const HOSTNAME_RE =
  /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$/;
const IPV4_RE = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/;
const HEADER_TOKEN_RE = /(x-apex-token\s*[:=]\s*)([^\s,;'"<>]+)/gi;
const QUERY_TOKEN_RE = /([?&]t=)([^&\s'"<>]+)/g;

const PUBLIC_RATE_MAP_KEYS = Object.freeze([
  "status",
  "feed_backed",
  "cheapest_borrow_venue",
  "cheapest_borrow_instrument",
  "cheapest_borrow_apr_pct",
  "highest_yield_venue",
  "highest_yield_instrument",
  "highest_yield_apr_pct",
  "as_of_ms",
]);

const PUBLIC_RATE_ROW_KEYS = Object.freeze([
  "rank",
  "category",
  "venue",
  "instrument",
  "tenor",
  "mid_apr_pct",
  "borrow_apr_pct",
  "lend_carry_apr_pct",
  "available_liquidity_usd",
  "is_offshore",
]);

const PUBLIC_CTX_KEYS = Object.freeze(["prev", "mark", "vol", "fr", "oi"]);
const MICROSTRUCTURE_BAND_BP = 25.0;
const BPS_SCALE = 10_000.0;

// --------------------------------------------------------------------------- Helpers & token redaction
function isPlainObject(val) {
  return val !== null && typeof val === "object" && !Array.isArray(val);
}

function isFiniteNumber(val) {
  return typeof val === "number" && Number.isFinite(val);
}

function scrubTokenPatterns(text) {
  return String(text)
    .replace(HEADER_TOKEN_RE, "$1[REDACTED]")
    .replace(QUERY_TOKEN_RE, "$1[REDACTED]");
}

/**
 * Scrub literal, URL-encoded, header, or query-string bearer tokens to `[REDACTED]`.
 */
export function redactToken(text, token = "") {
  let out = text === null || text === undefined ? "" : String(text);
  if (typeof token === "string" && token.length > 0) {
    const encoded = encodeURIComponent(token);
    const plusEncoded = encoded.replace(/%20/g, "+");
    const variants = Array.from(new Set([token, encoded, plusEncoded])).sort(
      (a, b) => b.length - a.length
    );
    for (const variant of variants) {
      if (variant) {
        out = out.split(variant).join("[REDACTED]");
      }
    }
  }
  return scrubTokenPatterns(out);
}

function parseIpv4(host) {
  const m = IPV4_RE.exec(host);
  if (!m) return null;
  const octets = m.slice(1).map((part) => Number(part));
  if (octets.some((n) => !Number.isInteger(n) || n < 0 || n > 255)) return null;
  return octets;
}

function isIpv6Literal(host) {
  return host.startsWith("[") && host.endsWith("]");
}

function isDisallowedIpv6(bracketed) {
  const inner = bracketed.slice(1, -1).toLowerCase();
  if (inner === "::" || /^0*(?::0*)+$/.test(inner)) return true; // unspecified
  if (inner.startsWith("ff")) return true; // multicast ff00::/8
  return false;
}

/**
 * Strictly validate and normalize an APEX TERMINAL base URL.
 * Allows only `http://127.0.0.1[:port]`, `http://localhost[:port]`, or `https://<host>[:port]`.
 */
export function validateBaseUrl(baseUrl) {
  if (typeof baseUrl !== "string") {
    throw new TypeError("baseUrl must be a string");
  }
  const raw = baseUrl.trim();
  if (!raw) {
    throw new RangeError("baseUrl must not be empty");
  }
  if (CONTROL_CHAR_RE.test(raw) || WHITESPACE_RE.test(raw)) {
    throw new RangeError("baseUrl must not contain whitespace or control characters");
  }

  let parsed;
  try {
    parsed = new URL(raw);
  } catch {
    throw new RangeError("baseUrl is not a valid URL");
  }

  const scheme = parsed.protocol.toLowerCase();
  if (scheme !== "http:" && scheme !== "https:") {
    throw new RangeError(
      `unsupported URL scheme '${scheme}'; only loopback http:// or https:// is allowed`
    );
  }
  if (parsed.username !== "" || parsed.password !== "") {
    throw new RangeError("baseUrl must not contain embedded username or password credentials");
  }
  if (parsed.search !== "" || parsed.hash !== "") {
    throw new RangeError(
      "baseUrl must not contain query parameters or fragments (pass tokens via client options)"
    );
  }

  const host = (parsed.hostname || "").toLowerCase();
  if (!host) {
    throw new RangeError("baseUrl must specify a host");
  }
  if (parsed.port !== "") {
    const portNum = Number(parsed.port);
    if (!Number.isInteger(portNum) || portNum < 1 || portNum > 65535) {
      throw new RangeError(`baseUrl port out of range: ${parsed.port}`);
    }
  }

  const ipv4 = parseIpv4(host);
  const ipv6 = isIpv6Literal(host);

  if (scheme === "http:") {
    const isLoopback = host === "localhost" || host === "127.0.0.1";
    if (!isLoopback) {
      throw new RangeError(
        "unencrypted remote http:// baseUrl is forbidden; use https:// for remote hosts or http://127.0.0.1 / http://localhost for local loopback"
      );
    }
  } else {
    if (ipv4) {
      const isUnspecified = ipv4[0] === 0 && ipv4[1] === 0 && ipv4[2] === 0 && ipv4[3] === 0;
      const isMulticast = ipv4[0] >= 224 && ipv4[0] <= 239;
      if (isUnspecified || isMulticast) {
        throw new RangeError(`disallowed IP address for https:// baseUrl: '${host}'`);
      }
    } else if (ipv6) {
      if (isDisallowedIpv6(host)) {
        throw new RangeError(`disallowed IPv6 address for https:// baseUrl: '${host}'`);
      }
    } else if (!HOSTNAME_RE.test(host)) {
      throw new RangeError(`invalid hostname in baseUrl: '${host}'`);
    }
  }

  const rawPath = parsed.pathname.replace(/\/+$/, "");
  if (rawPath && (rawPath.split("/").includes("..") || rawPath.includes("//"))) {
    throw new RangeError("baseUrl path must not contain traversal segments");
  }

  const portPart = parsed.port ? `:${parsed.port}` : "";
  return `${scheme}//${host}${portPart}${rawPath}`;
}

function validateCoin(coin) {
  if (typeof coin !== "string") {
    throw new TypeError("coin must be a string");
  }
  let cleaned = coin.trim();
  if (cleaned.endsWith(" spot")) {
    cleaned = cleaned.slice(0, -5).trim();
  }
  if (!COIN_RE.test(cleaned)) {
    throw new RangeError(`invalid coin identifier: '${coin}'`);
  }
  return cleaned;
}

function validateInterval(interval) {
  if (typeof interval !== "string") {
    throw new TypeError("interval must be a string");
  }
  const cleaned = interval.trim();
  if (!ALLOWED_INTERVALS.includes(cleaned)) {
    throw new RangeError(
      `unsupported interval '${interval}'; expected one of ${ALLOWED_INTERVALS.join(", ")}`
    );
  }
  return cleaned;
}

// --------------------------------------------------------------------------- Errors
export class ApexClientError extends Error {
  constructor(
    message,
    { statusCode = null, endpoint = null, attempts = 1, retryable = false, code = "APEX_CLIENT_ERROR" } = {}
  ) {
    const cleanMsg = scrubTokenPatterns(message);
    super(cleanMsg);
    this.name = "ApexClientError";
    this.code = code;
    this.statusCode = statusCode;
    this.endpoint = endpoint === null || endpoint === undefined ? null : scrubTokenPatterns(endpoint);
    this.attempts = attempts;
    this.retryable = Boolean(retryable);
  }
}

export class ApexIpFirewallError extends Error {
  constructor(path, reason) {
    const safePath = scrubTokenPatterns(String(path ?? "").slice(0, 80));
    super(`endpoint '${safePath}' refused by APEX TERMINAL IP firewall: ${reason}`);
    this.name = "ApexIpFirewallError";
    this.code = "APEX_IP_FIREWALL_BLOCKED";
    this.path = safePath;
    this.reason = reason;
  }
}

// --------------------------------------------------------------------------- Pre-socket IP firewall
/**
 * Validate and canonicalize a request path against the 7-route commercial allowlist.
 * Throws `ApexIpFirewallError` (`code === "APEX_IP_FIREWALL_BLOCKED"`) before any socket is opened.
 */
export function checkLicensedEndpoint(path) {
  if (typeof path !== "string" || path.length === 0) {
    throw new ApexIpFirewallError(String(path ?? ""), "endpoint path must be a non-empty string");
  }
  const raw = path.split("#", 1)[0].split("?", 1)[0];
  let decoded = raw;
  for (let round = 0; round < MAX_PATH_DECODE_ROUNDS; round += 1) {
    let next;
    try {
      next = decodeURIComponent(decoded);
    } catch {
      throw new ApexIpFirewallError(raw, "endpoint path contains malformed percent-encoding");
    }
    if (next === decoded) break;
    decoded = next;
  }
  if (decoded.includes("%")) {
    throw new ApexIpFirewallError(raw, "endpoint path contains nested percent-encoding");
  }
  if (
    CONTROL_CHAR_RE.test(decoded) ||
    WHITESPACE_RE.test(decoded) ||
    decoded.includes("\\") ||
    decoded.includes(";")
  ) {
    throw new ApexIpFirewallError(
      raw,
      "endpoint path contains control, whitespace, backslash, or parameter characters"
    );
  }
  if (!decoded.startsWith("/")) {
    throw new ApexIpFirewallError(raw, "endpoint path must start with '/'");
  }
  const segments = decoded.toLowerCase().split("/");
  if (segments.includes("..") || segments.includes(".")) {
    throw new ApexIpFirewallError(raw, "endpoint path must not contain traversal segments");
  }
  const canon = "/" + segments.filter((s) => s.length > 0).join("/");
  if (!SAFE_PATH_RE.test(canon)) {
    throw new ApexIpFirewallError(raw, "endpoint path contains characters outside the licensed alphabet");
  }
  if (!LICENSED_ALLOWED_SET.has(canon)) {
    throw new ApexIpFirewallError(canon, "not in the APEX TERMINAL licensed endpoint allowlist");
  }
  return canon;
}

// --------------------------------------------------------------------------- SSE chunk parser & tick scrubber
function decodeChunkText(chunk) {
  if (typeof chunk === "string") return chunk;
  if (chunk instanceof Uint8Array || ArrayBuffer.isView(chunk)) {
    try {
      return new TextDecoder("utf-8", { fatal: true }).decode(chunk);
    } catch (err) {
      throw new ApexClientError(
        `invalid UTF-8 in SSE chunk: ${err instanceof Error ? err.message : String(err)}`,
        { endpoint: "/api/stream", code: "APEX_SSE_INVALID_UTF8" }
      );
    }
  }
  throw new ApexClientError("SSE chunk must be a string or Uint8Array", {
    endpoint: "/api/stream",
    code: "APEX_SSE_INVALID_CHUNK",
  });
}

/**
 * Incrementally parse a `text/event-stream` chunk into JSON SSE events plus carry-over remainder.
 *
 * - Skips keepalive comments (`: ...`) and control directives (`retry: ...`).
 * - Supports LF and CRLF delimiters and frames split across arbitrary chunk boundaries.
 * - Fails closed (`ApexClientError`) on malformed or non-object JSON payloads.
 */
export function parseSseChunk(chunk, carry = "") {
  const prev =
    typeof carry === "string"
      ? carry
      : isPlainObject(carry) && typeof carry.remainder === "string"
        ? carry.remainder
        : "";
  const text = decodeChunkText(chunk);
  const combined = (prev + text).replace(/\r\n/g, "\n");
  if (combined.length > MAX_RESPONSE_BYTES) {
    throw new ApexClientError(
      `SSE buffer exceeded maximum allowed size (${MAX_RESPONSE_BYTES} bytes)`,
      { endpoint: "/api/stream", code: "APEX_SSE_BUFFER_OVERFLOW" }
    );
  }

  const events = [];
  let cursor = 0;
  while (true) {
    const sepIdx = combined.indexOf("\n\n", cursor);
    if (sepIdx === -1) break;
    const rawBlock = combined.slice(cursor, sepIdx);
    cursor = sepIdx + 2;

    let eventName = null;
    let eventId = null;
    const dataLines = [];
    for (const rawLine of rawBlock.split("\n")) {
      const line = rawLine.endsWith("\r") ? rawLine.slice(0, -1) : rawLine;
      if (!line || line.startsWith(":")) continue;
      const colonIdx = line.indexOf(":");
      let field;
      let value;
      if (colonIdx === -1) {
        field = line;
        value = "";
      } else {
        field = line.slice(0, colonIdx);
        value = line.slice(colonIdx + 1);
        if (value.startsWith(" ")) value = value.slice(1);
      }
      if (field === "data") {
        dataLines.push(value);
      } else if (field === "event") {
        eventName = value.trim();
      } else if (field === "id") {
        eventId = value;
      }
    }

    if (dataLines.length === 0) continue;
    const rawData = dataLines.join("\n");
    let parsed;
    try {
      parsed = JSON.parse(rawData);
    } catch (err) {
      throw new ApexClientError(
        `invalid SSE JSON payload: ${err instanceof Error ? err.message : String(err)}`,
        { statusCode: 200, endpoint: "/api/stream", code: "APEX_SSE_MALFORMED_JSON" }
      );
    }
    if (!isPlainObject(parsed)) {
      throw new ApexClientError("invalid SSE JSON payload: expected JSON object", {
        statusCode: 200,
        endpoint: "/api/stream",
        code: "APEX_SSE_INVALID_SCHEMA",
      });
    }
    events.push({
      event: eventName || "message",
      id: eventId,
      data: parsed,
      rawData,
    });
  }

  return {
    events,
    remainder: combined.slice(cursor),
  };
}

function validateMoverRows(rows, side, endpoint) {
  if (!Array.isArray(rows)) {
    throw new ApexClientError(`invalid ${endpoint} schema: movers24.${side} must be a list`, {
      statusCode: 200,
      endpoint,
    });
  }
  return rows.map((row) => {
    if (
      !isPlainObject(row) ||
      typeof row.coin !== "string" ||
      !isFiniteNumber(row.ch) ||
      !isFiniteNumber(row.px) ||
      !isFiniteNumber(row.vol)
    ) {
      throw new ApexClientError(
        `invalid ${endpoint} schema: malformed mover row in movers24.${side}`,
        { statusCode: 200, endpoint }
      );
    }
    return { coin: row.coin, ch: row.ch, px: row.px, vol: row.vol };
  });
}

function scrubPublicRateMap(rm, endpoint) {
  if (!isPlainObject(rm)) {
    throw new ApexClientError(`invalid ${endpoint} schema: 'usd_rate_map' must be an object`, {
      statusCode: 200,
      endpoint,
    });
  }
  const rawRows = rm.rows === undefined ? [] : rm.rows;
  if (!Array.isArray(rawRows) || !rawRows.every(isPlainObject)) {
    throw new ApexClientError(
      `invalid ${endpoint} schema: usd_rate_map.rows must be a list of objects`,
      { statusCode: 200, endpoint }
    );
  }
  const out = {};
  for (const k of PUBLIC_RATE_MAP_KEYS) {
    if (Object.prototype.hasOwnProperty.call(rm, k)) {
      out[k] = rm[k];
    }
  }
  out.rows = rawRows.map((row) => {
    const cleanRow = {};
    for (const k of PUBLIC_RATE_ROW_KEYS) {
      if (Object.prototype.hasOwnProperty.call(row, k)) {
        cleanRow[k] = row[k];
      }
    }
    return cleanRow;
  });
  return out;
}

function resolveRateMap(page) {
  if (!isPlainObject(page)) return null;
  const obj = (v) => (isPlainObject(v) ? v : {});
  const iw = obj(page.intel_workbench);
  const iwSum = obj(iw.intel_summary);
  const pools = [page, iw, iwSum, obj(page.intel_summary), obj(page.overview)];
  for (const holder of [page.master_desks_board, iwSum.master_desks_board, iw.master_desks_board]) {
    if (isPlainObject(holder)) {
      pools.push(holder);
      break;
    }
  }
  for (const pool of pools) {
    if (isPlainObject(pool.usd_rate_map)) return pool.usd_rate_map;
  }
  return null;
}

function scrubStreamTick(raw, endpoint = "/api/stream") {
  if (!isPlainObject(raw)) {
    throw new ApexClientError(`invalid ${endpoint} SSE schema: expected JSON object`, {
      statusCode: 200,
      endpoint,
    });
  }
  let top = [];
  if (raw.top !== undefined && raw.top !== null) {
    if (!Array.isArray(raw.top)) {
      throw new ApexClientError(`invalid ${endpoint} SSE schema: 'top' must be a list`, {
        statusCode: 200,
        endpoint,
      });
    }
    top = raw.top.filter((c) => typeof c === "string" && c.length > 0);
  }
  const allowedCoins = top.length > 0 ? new Set(top) : null;

  const mnMids = {};
  const rawMnMids = isPlainObject(raw.mids) && isPlainObject(raw.mids.mainnet) ? raw.mids.mainnet : null;
  if (rawMnMids) {
    for (const [coin, px] of Object.entries(rawMnMids)) {
      if (isFiniteNumber(px) && (allowedCoins === null || allowedCoins.has(coin))) {
        mnMids[coin] = px;
      }
    }
  }

  const rawMidsAt = isPlainObject(raw.mids_at) ? raw.mids_at.mainnet : null;
  const mnMidsAt = isFiniteNumber(rawMidsAt) ? rawMidsAt : null;

  const mnCtx = {};
  const rawMnCtx = isPlainObject(raw.ctx) && isPlainObject(raw.ctx.mainnet) ? raw.ctx.mainnet : null;
  if (rawMnCtx) {
    for (const [coin, row] of Object.entries(rawMnCtx)) {
      if (isPlainObject(row) && (allowedCoins === null || allowedCoins.has(coin))) {
        const cleanRow = {};
        for (const k of PUBLIC_CTX_KEYS) {
          cleanRow[k] = isFiniteNumber(row[k]) ? row[k] : null;
        }
        mnCtx[coin] = cleanRow;
      }
    }
  }

  const rawCtxAt = isPlainObject(raw.ctx_at) ? raw.ctx_at.mainnet : null;
  const mnCtxAt = isFiniteNumber(rawCtxAt) ? rawCtxAt : null;

  let cleanMovers;
  if (raw.movers24 === undefined || raw.movers24 === null) {
    cleanMovers = { up: [], down: [], of: 0 };
  } else {
    if (!isPlainObject(raw.movers24)) {
      throw new ApexClientError(`invalid ${endpoint} SSE schema: 'movers24' must be an object`, {
        statusCode: 200,
        endpoint,
      });
    }
    const ofVal = raw.movers24.of === undefined ? 0 : raw.movers24.of;
    if (!Number.isInteger(ofVal) || ofVal < 0) {
      throw new ApexClientError(
        `invalid ${endpoint} SSE schema: movers24.of must be a non-negative integer`,
        { statusCode: 200, endpoint }
      );
    }
    cleanMovers = {
      up: validateMoverRows(raw.movers24.up ?? [], "up", endpoint),
      down: validateMoverRows(raw.movers24.down ?? [], "down", endpoint),
      of: ofVal,
    };
  }

  const rawFundingNext = isPlainObject(raw.clock) ? raw.clock.funding_next_ms : null;
  const fundingNextMs = isFiniteNumber(rawFundingNext) ? rawFundingNext : null;

  const out = {
    mids: { mainnet: mnMids },
    mids_at: { mainnet: mnMidsAt },
    ctx: { mainnet: mnCtx },
    ctx_at: { mainnet: mnCtxAt },
    movers24: cleanMovers,
    top,
    clock: { funding_next_ms: fundingNextMs },
    edition: "terminal",
  };
  if (Number.isInteger(raw.seq)) {
    out.seq = raw.seq;
  }
  if (isFiniteNumber(raw.at)) {
    out.at = raw.at;
  }
  return out;
}

// --------------------------------------------------------------------------- L2 microstructure fallback (mirrors orderbook_depth.py)
function unavailableMicrostructure(reason, bandBp = MICROSTRUCTURE_BAND_BP) {
  return {
    available: false,
    reason,
    band_bp: bandBp,
    mid: null,
    microprice: null,
    microprice_skew_bp: null,
    imbalance_top: null,
    imbalance_25bp: null,
    bid_usd_25bp: null,
    ask_usd_25bp: null,
    largest_bid_wall: null,
    largest_ask_wall: null,
  };
}

function sanitizeBookSide(levels, descending) {
  if (!Array.isArray(levels)) return [];
  const agg = new Map();
  for (const item of levels) {
    if (!Array.isArray(item) || item.length < 2) continue;
    const px = item[0];
    const sz = item[1];
    if (!isFiniteNumber(px) || !isFiniteNumber(sz) || px <= 0 || sz <= 0) continue;
    const usd = px * sz;
    if (!Number.isFinite(usd) || usd <= 0) continue;
    agg.set(px, (agg.get(px) || 0) + sz);
  }
  const cleaned = [];
  for (const [px, sz] of agg.entries()) {
    if (Number.isFinite(sz) && sz > 0) cleaned.push([px, sz]);
  }
  cleaned.sort((a, b) => (descending ? b[0] - a[0] : a[0] - b[0]));
  return cleaned;
}

function bandSummary(levels, mid, limitPx, isBid) {
  let total = 0;
  let wall = null;
  for (const [px, sz] of levels) {
    if ((isBid && px < limitPx) || (!isBid && px > limitPx)) break;
    const usd = px * sz;
    if (!Number.isFinite(usd) || usd <= 0) continue;
    total += usd;
    if (wall === null || usd > wall.usd) {
      wall = { px, usd, distance_bp: (Math.abs(px - mid) / mid) * BPS_SCALE };
    }
  }
  if (!Number.isFinite(total)) return [null, null];
  return [total, wall];
}

function depthPayloadMicrostructure(payload) {
  if (!isPlainObject(payload) || payload.ok !== true) {
    return unavailableMicrostructure("depth_unavailable");
  }
  if (isPlainObject(payload.microstructure) && typeof payload.microstructure.available === "boolean") {
    return { ...payload.microstructure };
  }
  if (
    isPlainObject(payload.analytics) &&
    isPlainObject(payload.analytics.microstructure) &&
    typeof payload.analytics.microstructure.available === "boolean"
  ) {
    return { ...payload.analytics.microstructure };
  }
  const bids = sanitizeBookSide(payload.bids, true);
  const asks = sanitizeBookSide(payload.asks, false);
  if (bids.length === 0 && asks.length === 0) return unavailableMicrostructure("empty_book");
  if (bids.length === 0 || asks.length === 0) return unavailableMicrostructure("one_sided_book");
  const [bidPx, bidSz] = bids[0];
  const [askPx, askSz] = asks[0];
  if (bidPx > askPx) return unavailableMicrostructure("crossed_book");
  if (bidPx === askPx) return unavailableMicrostructure("locked_book");
  const mid = bidPx + (askPx - bidPx) / 2.0;
  if (!Number.isFinite(mid) || mid <= 0) return unavailableMicrostructure("invalid_mid");
  const scale = Math.max(bidSz, askSz);
  const wBid = bidSz / scale;
  const wAsk = askSz / scale;
  const wTot = wBid + wAsk;
  if (!Number.isFinite(wTot) || wTot <= 0) return unavailableMicrostructure("invalid_top_size");
  const microprice = Math.min(askPx, Math.max(bidPx, (askPx * wBid + bidPx * wAsk) / wTot));
  const skewBp = ((microprice - mid) / mid) * BPS_SCALE;
  const imbalanceTop = Math.max(-1.0, Math.min(1.0, (wBid - wAsk) / wTot));
  const reach = mid * (MICROSTRUCTURE_BAND_BP / BPS_SCALE);
  const [bidTotal, bidWall] = bandSummary(bids, mid, mid - reach, true);
  const [askTotal, askWall] = bandSummary(asks, mid, mid + reach, false);
  let imbalanceBand = null;
  if (bidTotal !== null && askTotal !== null) {
    const denom = bidTotal + askTotal;
    if (Number.isFinite(denom) && denom > 0) {
      imbalanceBand = Math.max(-1.0, Math.min(1.0, (bidTotal - askTotal) / denom));
    }
  }
  return {
    available: true,
    reason: null,
    band_bp: MICROSTRUCTURE_BAND_BP,
    mid,
    microprice,
    microprice_skew_bp: Number.isFinite(skewBp) ? skewBp : null,
    imbalance_top: imbalanceTop,
    imbalance_25bp: imbalanceBand,
    bid_usd_25bp: bidTotal,
    ask_usd_25bp: askTotal,
    largest_bid_wall: bidWall,
    largest_ask_wall: askWall,
  };
}

// --------------------------------------------------------------------------- 6-Algo Cost Model (1-to-1 parity with Python & edition_studio.js)
const ALGO_MODEL = Object.freeze({
  twap: Object.freeze({ code: "TWAP", impact: 1.0, maker: 0.55 }),
  vwap: Object.freeze({ code: "VWAP", impact: 0.92, maker: 0.55 }),
  is: Object.freeze({ code: "IS", impact: 0.88, maker: 0.35 }),
  pov: Object.freeze({ code: "POV", impact: 0.95, maker: 0.45 }),
  iceberg: Object.freeze({ code: "ICEBERG", impact: 0.85, maker: 0.8 }),
  sor: Object.freeze({ code: "SOR", impact: 0.78, maker: 0.6 }),
});

export const ALGO_IDS = Object.freeze(Object.keys(ALGO_MODEL));

const ASSET_MODEL = Object.freeze({
  BTC: Object.freeze({ adv_usd: 20e9, sigma_daily_bps: 250.0, half_spread_bps: 0.5 }),
  ETH: Object.freeze({ adv_usd: 10e9, sigma_daily_bps: 330.0, half_spread_bps: 0.7 }),
  SOL: Object.freeze({ adv_usd: 3e9, sigma_daily_bps: 450.0, half_spread_bps: 1.2 }),
  HYPE: Object.freeze({ adv_usd: 0.6e9, sigma_daily_bps: 600.0, half_spread_bps: 2.0 }),
});

const URGENCY_MODEL = Object.freeze({
  passive: Object.freeze({ impact: 0.8, maker_adj: 0.2, kappa: 1.0 }),
  balanced: Object.freeze({ impact: 1.0, maker_adj: 0.0, kappa: 2.0 }),
  aggressive: Object.freeze({ impact: 1.35, maker_adj: -0.25, kappa: 3.5 }),
});

const SOR_VENUES = Object.freeze([
  Object.freeze(["hyperliquid", "Hyperliquid", 4.5, 1.5]),
  Object.freeze(["bybit", "Bybit", 5.5, 2.0]),
  Object.freeze(["okx", "OKX", 5.0, 2.0]),
  Object.freeze(["binance", "Binance", 5.0, 2.0]),
  Object.freeze(["coinbase", "Coinbase Intl", 4.0, 0.0]),
]);

const SOR_DEPTH = Object.freeze({
  BTC: Object.freeze({ hyperliquid: 0.24, bybit: 0.2, okx: 0.16, binance: 0.3, coinbase: 0.1 }),
  ETH: Object.freeze({ hyperliquid: 0.22, bybit: 0.2, okx: 0.17, binance: 0.31, coinbase: 0.1 }),
  SOL: Object.freeze({ hyperliquid: 0.26, bybit: 0.2, okx: 0.15, binance: 0.3, coinbase: 0.09 }),
  HYPE: Object.freeze({ hyperliquid: 0.62, bybit: 0.14, okx: 0.1, binance: 0.14, coinbase: 0.0 }),
});

const HL_BASE_TAKER_BP = 4.5;
const HL_BASE_MAKER_BP = 1.5;
const ALGO_ETA = 0.1;
const ALGO_NOTIONAL_MIN_USD = 10_000.0;
const ALGO_NOTIONAL_MAX_USD = 25_000_000.0;
const ALGO_HORIZON_MAX_MIN = 7 * 1440.0;
const HORIZON_SLICE_ANCHORS = Object.freeze([
  Object.freeze([15.0, 6]),
  Object.freeze([60.0, 12]),
  Object.freeze([240.0, 16]),
  Object.freeze([1440.0, 24]),
]);

function jsRound(value, digits) {
  const f = Math.pow(10, digits);
  const res = Math.floor(value * f + 0.5) / f;
  return res === 0 ? 0 : res;
}

function slicesForHorizon(horizonMin) {
  const pts = HORIZON_SLICE_ANCHORS;
  if (horizonMin <= pts[0][0]) return pts[0][1];
  if (horizonMin >= pts[pts.length - 1][0]) return pts[pts.length - 1][1];
  for (let i = 0; i < pts.length - 1; i += 1) {
    const [x0, y0] = pts[i];
    const [x1, y1] = pts[i + 1];
    if (x0 <= horizonMin && horizonMin <= x1) {
      const frac = (Math.log(horizonMin) - Math.log(x0)) / (Math.log(x1) - Math.log(x0));
      return Math.floor(y0 + frac * (y1 - y0) + 0.5);
    }
  }
  return pts[pts.length - 1][1];
}

function algoScheduleWeights(algoId, kappa, n) {
  const weights = [];
  for (let i = 0; i < n; i += 1) {
    const x = (i + 0.5) / n;
    const u = (2.0 * x - 1.0) ** 2;
    let v;
    if (algoId === "vwap") {
      v = 0.62 + 1.25 * u;
    } else if (algoId === "is") {
      v = Math.exp(-kappa * x);
    } else if (algoId === "pov") {
      v = 0.7 + 0.9 * u + 0.12 * Math.sin(6.0 * Math.PI * x);
    } else if (algoId === "iceberg") {
      v = i % 2 === 0 ? 1.0 : 0.82;
    } else if (algoId === "sor") {
      v = 1.12 - 0.24 * x;
    } else {
      v = 1.0;
    }
    weights.push(v);
  }
  const total = weights.reduce((acc, val) => acc + val, 0);
  return weights.map((val) => val / total);
}

function sorSplit(assetId) {
  const depth = SOR_DEPTH[assetId] || SOR_DEPTH.BTC;
  const rows = SOR_VENUES.map(([id, name, takerBp, makerBp]) => ({
    id,
    name,
    weight: depth[id] ?? 0.0,
    taker_bp: takerBp,
    maker_bp: makerBp,
  }));
  const total = rows.reduce((acc, r) => acc + r.weight, 0) || 1.0;
  for (const r of rows) {
    r.weight = r.weight / total;
  }
  return rows;
}

/**
 * Deterministic client-side 6-algo execution cost model (TWAP, VWAP, IS, POV, ICEBERG, SOR).
 * Matches Python `TerminalEditionClient.estimate_execution_algo` and browser `computeAlgoPlan` field-for-field.
 * Sends zero network requests and zero orders (`provenance === "MODEL_ESTIMATE_NOT_A_QUOTE"`, `order_capable === false`).
 */
export function estimateExecutionAlgo(paramsOrAlgo, notionalArg, urgencyArg, horizonArg, assetArg) {
  let algo;
  let notionalUsd;
  let urgency;
  let horizonMin;
  let asset;

  if (isPlainObject(paramsOrAlgo)) {
    algo = paramsOrAlgo.algo;
    notionalUsd =
      paramsOrAlgo.notionalUsd !== undefined ? paramsOrAlgo.notionalUsd : paramsOrAlgo.notional_usd;
    urgency = paramsOrAlgo.urgency === undefined ? "balanced" : paramsOrAlgo.urgency;
    const rawHorizon =
      paramsOrAlgo.horizonMin !== undefined ? paramsOrAlgo.horizonMin : paramsOrAlgo.horizon_min;
    horizonMin = rawHorizon === undefined ? 60.0 : rawHorizon;
    asset = paramsOrAlgo.asset === undefined ? "BTC" : paramsOrAlgo.asset;
  } else {
    algo = paramsOrAlgo;
    notionalUsd = notionalArg;
    urgency = urgencyArg === undefined ? "balanced" : urgencyArg;
    horizonMin = horizonArg === undefined ? 60.0 : horizonArg;
    asset = assetArg === undefined ? "BTC" : assetArg;
  }

  if (typeof algo !== "string" || !Object.prototype.hasOwnProperty.call(ALGO_MODEL, algo.trim().toLowerCase())) {
    throw new RangeError(
      `unknown algo '${String(algo)}'; expected one of ${Object.values(ALGO_MODEL).map((c) => c.code).join(", ")}`
    );
  }
  const algoId = algo.trim().toLowerCase();

  if (
    typeof urgency !== "string" ||
    !Object.prototype.hasOwnProperty.call(URGENCY_MODEL, urgency.trim().toLowerCase())
  ) {
    throw new RangeError(
      `unknown urgency '${String(urgency)}'; expected one of ${Object.keys(URGENCY_MODEL).join(", ")}`
    );
  }
  const urgencyId = urgency.trim().toLowerCase();

  if (
    typeof asset !== "string" ||
    !Object.prototype.hasOwnProperty.call(ASSET_MODEL, asset.trim().toUpperCase())
  ) {
    throw new RangeError(
      `unknown asset '${String(asset)}'; the model covers ${Object.keys(ASSET_MODEL).join(", ")}`
    );
  }
  const assetId = asset.trim().toUpperCase();

  if (
    !isFiniteNumber(notionalUsd) ||
    notionalUsd < ALGO_NOTIONAL_MIN_USD ||
    notionalUsd > ALGO_NOTIONAL_MAX_USD
  ) {
    throw new RangeError(
      `notionalUsd must be a finite number between ${ALGO_NOTIONAL_MIN_USD} and ${ALGO_NOTIONAL_MAX_USD}`
    );
  }
  if (!isFiniteNumber(horizonMin) || horizonMin <= 0.0 || horizonMin > ALGO_HORIZON_MAX_MIN) {
    throw new RangeError(
      `horizonMin must be a finite number of minutes in (0, ${ALGO_HORIZON_MAX_MIN}]`
    );
  }

  const q = notionalUsd;
  const hMin = horizonMin;
  const a = ALGO_MODEL[algoId];
  const m = ASSET_MODEL[assetId];
  const u = URGENCY_MODEL[urgencyId];
  const days = hMin / 1440.0;
  const nSlices = slicesForHorizon(hMin);

  const partRaw = q / (m.adv_usd * days);
  const part = Math.min(1.0, partRaw);
  const perm = 0.3 * m.sigma_daily_bps * (q / m.adv_usd);
  const temp = ALGO_ETA * m.sigma_daily_bps * Math.sqrt(part) * a.impact * u.impact;
  const impact = temp + perm;
  const makerShare = Math.min(0.95, Math.max(0.05, a.maker + u.maker_adj));
  const split = sorSplit(assetId);
  let takerBp = HL_BASE_TAKER_BP;
  let makerBp = HL_BASE_MAKER_BP;
  if (algoId === "sor") {
    takerBp = split.reduce((acc, r) => acc + r.weight * r.taker_bp, 0);
    makerBp = split.reduce((acc, r) => acc + r.weight * r.maker_bp, 0);
  }
  const fee = makerShare * makerBp + (1.0 - makerShare) * takerBp;
  const spreadCost = m.half_spread_bps * (1.0 - makerShare);
  const total = impact + fee + spreadCost;
  const sweepPart = Math.min(1.0, q / (m.adv_usd * (5.0 / 1440.0)));
  const sweepImpact =
    ALGO_ETA * m.sigma_daily_bps * Math.sqrt(sweepPart) * URGENCY_MODEL.aggressive.impact + perm;
  const sweep = sweepImpact + HL_BASE_TAKER_BP + m.half_spread_bps;
  const savings = sweep - total;
  const timing = m.sigma_daily_bps * Math.sqrt(days / 3.0) * (algoId === "is" ? 0.7 : 1.0);

  const weights = algoScheduleWeights(algoId, u.kappa, nSlices);
  let cum = 0.0;
  const slices = weights.map((w, i) => {
    cum += w;
    return {
      index: i + 1,
      weight: jsRound(w, 6),
      cumulative: jsRound(Math.min(1.0, cum), 6),
      notional_usd: jsRound(q * w, 2),
    };
  });

  return {
    provenance: MODEL_PROVENANCE,
    order_capable: false,
    inputs: {
      algo: a.code,
      notional_usd: q,
      urgency: urgencyId,
      horizon_min: hMin,
      asset: assetId,
    },
    participation_pct: jsRound(part * 100.0, 4),
    participation_capped: partRaw > 1.0,
    maker_share_pct: jsRound(makerShare * 100.0, 2),
    impact_bps: jsRound(impact, 4),
    fee_bps: jsRound(fee, 4),
    spread_cost_bps: jsRound(spreadCost, 4),
    total_cost_bps: jsRound(total, 4),
    total_cost_usd: jsRound((q * total) / 1e4, 2),
    sweep_cost_bps: jsRound(sweep, 4),
    savings_bps: jsRound(savings, 4),
    savings_usd: jsRound((q * savings) / 1e4, 2),
    timing_risk_bps: jsRound(timing, 4),
    slices,
    sor_split: split.map((r) => ({
      id: r.id,
      name: r.name,
      weight_pct: jsRound(r.weight * 100.0, 2),
    })),
  };
}

// --------------------------------------------------------------------------- Commercial TerminalEditionClient
function defaultSleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function readBoundedBytes(response, endpoint, attempts) {
  if (!response.body || typeof response.body.getReader !== "function") {
    const ab = await response.arrayBuffer();
    if (ab.byteLength > MAX_RESPONSE_BYTES) {
      throw new ApexClientError(
        `response exceeded maximum allowed size (${MAX_RESPONSE_BYTES} bytes)`,
        { statusCode: response.status, endpoint, attempts }
      );
    }
    return new Uint8Array(ab);
  }

  const reader = response.body.getReader();
  const chunks = [];
  let total = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      if (value) {
        total += value.byteLength;
        if (total > MAX_RESPONSE_BYTES) {
          await reader.cancel().catch(() => {});
          throw new ApexClientError(
            `response exceeded maximum allowed size (${MAX_RESPONSE_BYTES} bytes)`,
            { statusCode: response.status, endpoint, attempts }
          );
        }
        chunks.push(value);
      }
    }
  } finally {
    reader.releaseLock();
  }

  const out = new Uint8Array(total);
  let offset = 0;
  for (const ch of chunks) {
    out.set(ch, offset);
    offset += ch.byteLength;
  }
  return out;
}

export class TerminalEditionClient {
  static EDITION = "terminal";
  static EDITION_NAME = "APEX TERMINAL";
  static READ_ONLY = true;
  static ALLOWED_METHODS = Object.freeze(["GET"]);

  #baseUrl;
  #token;
  #timeoutMs;
  #maxRetries;
  #backoffMs;
  #userAgent;
  #fetchImpl;
  #sleepImpl;

  constructor(options = {}) {
    if (!isPlainObject(options)) {
      throw new TypeError("options must be an object");
    }
    const rawBaseUrl = options.baseUrl !== undefined ? options.baseUrl : options.base_url;
    this.#baseUrl = validateBaseUrl(rawBaseUrl);

    const rawToken = options.token === undefined ? "" : options.token;
    if (typeof rawToken !== "string") {
      throw new TypeError("token must be a string");
    }
    if (CONTROL_CHAR_RE.test(rawToken)) {
      throw new RangeError("token must not contain control characters or newlines");
    }
    this.#token = rawToken.trim();

    const timeoutMs = options.timeoutMs === undefined ? 10_000 : options.timeoutMs;
    if (!isFiniteNumber(timeoutMs) || timeoutMs <= 0 || timeoutMs > 120_000) {
      throw new RangeError("timeoutMs must be between 0 (exclusive) and 120000 ms");
    }
    this.#timeoutMs = timeoutMs;

    const maxRetries = options.maxRetries === undefined ? 2 : options.maxRetries;
    if (!Number.isInteger(maxRetries) || maxRetries < 0 || maxRetries > 5) {
      throw new RangeError("maxRetries must be an integer between 0 and 5");
    }
    this.#maxRetries = maxRetries;

    const backoffMs = options.backoffMs === undefined ? 250 : options.backoffMs;
    if (!isFiniteNumber(backoffMs) || backoffMs < 0 || backoffMs > 30_000) {
      throw new RangeError("backoffMs must be between 0 and 30000 ms");
    }
    this.#backoffMs = backoffMs;

    const userAgent = options.userAgent === undefined ? `APEX-Terminal-SDK/${SDK_VERSION}` : options.userAgent;
    if (typeof userAgent !== "string" || !userAgent.trim() || CONTROL_CHAR_RE.test(userAgent)) {
      throw new RangeError("userAgent must be a non-empty single-line string");
    }
    this.#userAgent = userAgent.trim().slice(0, 120);

    const fetchCandidate = options.fetchImpl ?? options.fetch ?? globalThis.fetch;
    if (typeof fetchCandidate !== "function") {
      throw new TypeError("a valid fetch implementation is required (Node 18+ global fetch or options.fetchImpl)");
    }
    this.#fetchImpl = fetchCandidate;

    const sleepCandidate = options.sleepImpl ?? defaultSleep;
    if (typeof sleepCandidate !== "function") {
      throw new TypeError("sleepImpl must be a function");
    }
    this.#sleepImpl = sleepCandidate;
  }

  get baseUrl() {
    return this.#baseUrl;
  }

  get edition() {
    return TerminalEditionClient.EDITION;
  }

  toString() {
    const tokLabel = this.#token ? "[REDACTED]" : "";
    return `TerminalEditionClient(baseUrl='${this.#baseUrl}', token='${tokLabel}', edition='${TerminalEditionClient.EDITION}', readOnly=true)`;
  }

  [Symbol.for("nodejs.util.inspect.custom")]() {
    return this.toString();
  }

  static licensedEndpoints() {
    return LICENSED_ALLOWED_PATHS;
  }

  static checkEndpoint(path) {
    return checkLicensedEndpoint(path);
  }

  static estimateExecutionAlgo(paramsOrAlgo, notionalUsd, urgency, horizonMin, asset) {
    return estimateExecutionAlgo(paramsOrAlgo, notionalUsd, urgency, horizonMin, asset);
  }

  estimateExecutionAlgo(paramsOrAlgo, notionalUsd, urgency, horizonMin, asset) {
    return estimateExecutionAlgo(paramsOrAlgo, notionalUsd, urgency, horizonMin, asset);
  }

  #error(message, opts = {}) {
    return new ApexClientError(redactToken(message, this.#token), {
      ...opts,
      endpoint: opts.endpoint ? redactToken(opts.endpoint, this.#token) : opts.endpoint,
    });
  }

  #buildHeaders({ requireAuth, accept, extra = null }) {
    const headers = {
      Accept: accept,
      "User-Agent": this.#userAgent,
      "X-APEX-Edition": TerminalEditionClient.EDITION,
    };
    if (requireAuth) {
      headers["X-APEX-Token"] = this.#token;
    }
    if (extra) {
      Object.assign(headers, extra);
    }
    return headers;
  }

  /**
   * Low-level GET JSON helper protected by the pre-socket IP firewall.
   */
  async _getJson(path, { query = null, requireAuth = true, signal = undefined } = {}) {
    const canonPath = checkLicensedEndpoint(path);
    if (requireAuth && !this.#token) {
      throw this.#error("authentication token is required for this endpoint", {
        statusCode: 401,
        endpoint: canonPath,
        attempts: 0,
      });
    }

    let endpoint = canonPath;
    if (isPlainObject(query)) {
      const qs = new URLSearchParams();
      for (const [k, v] of Object.entries(query)) {
        if (v !== undefined && v !== null) qs.append(k, String(v));
      }
      const qstr = qs.toString();
      if (qstr) endpoint = `${canonPath}?${qstr}`;
    }
    const url = `${this.#baseUrl}${endpoint}`;
    const headers = this.#buildHeaders({ requireAuth, accept: "application/json" });
    const maxAttempts = 1 + this.#maxRetries;

    for (let attempt = 1; attempt <= maxAttempts; attempt += 1) {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(new Error("request timed out")), this.#timeoutMs);
      const onCallerAbort = () => controller.abort(signal?.reason ?? new Error("aborted"));
      if (signal) {
        if (signal.aborted) {
          clearTimeout(timer);
          throw this.#error("request aborted by caller signal", {
            endpoint: canonPath,
            attempts: attempt,
          });
        }
        signal.addEventListener("abort", onCallerAbort, { once: true });
      }

      let resp;
      try {
        resp = await this.#fetchImpl(url, {
          method: "GET",
          headers,
          redirect: "error",
          signal: controller.signal,
        });
      } catch (err) {
        clearTimeout(timer);
        if (signal) signal.removeEventListener("abort", onCallerAbort);
        throw this.#error(
          `transport error (${err instanceof Error ? err.name : "Error"}): ${err instanceof Error ? err.message : String(err)}`,
          { statusCode: null, endpoint: canonPath, attempts: attempt, retryable: false }
        );
      }

      let bytes;
      try {
        bytes = await readBoundedBytes(resp, canonPath, attempt);
      } catch (err) {
        clearTimeout(timer);
        if (signal) signal.removeEventListener("abort", onCallerAbort);
        if (err instanceof ApexClientError) throw err;
        throw this.#error(
          `response read error: ${err instanceof Error ? err.message : String(err)}`,
          { statusCode: resp.status ?? null, endpoint: canonPath, attempts: attempt }
        );
      }
      clearTimeout(timer);
      if (signal) signal.removeEventListener("abort", onCallerAbort);

      const status = Number(resp.status || 0);
      const text = new TextDecoder("utf-8", { fatal: false }).decode(bytes);

      if (RETRYABLE_STATUS_SET.has(status)) {
        if (attempt < maxAttempts) {
          await this.#sleepImpl(this.#backoffMs * 2 ** (attempt - 1));
          continue;
        }
        const snippet = text.slice(0, 240).trim();
        throw this.#error(
          `HTTP ${status} transient error after ${attempt} attempts${snippet ? `: ${snippet}` : ""}`,
          { statusCode: status, endpoint: canonPath, attempts: attempt, retryable: true }
        );
      }

      if (status !== 200) {
        const snippet = text.slice(0, 240).trim();
        throw this.#error(`HTTP ${status} error${snippet ? `: ${snippet}` : ""}`, {
          statusCode: status,
          endpoint: canonPath,
          attempts: attempt,
          retryable: false,
        });
      }

      const ctype = resp.headers?.get?.("content-type") || "";
      if (ctype && !ctype.toLowerCase().includes("json")) {
        throw this.#error(`expected JSON response content-type, got '${ctype}'`, {
          statusCode: status,
          endpoint: canonPath,
          attempts: attempt,
        });
      }

      let decoded;
      try {
        decoded = JSON.parse(text);
      } catch (err) {
        throw this.#error(
          `invalid JSON payload: ${err instanceof Error ? err.message : String(err)}`,
          { statusCode: status, endpoint: canonPath, attempts: attempt }
        );
      }
      if (!isPlainObject(decoded)) {
        throw this.#error(`expected JSON object from ${canonPath}`, {
          statusCode: status,
          endpoint: canonPath,
          attempts: attempt,
        });
      }
      return decoded;
    }

    throw this.#error("request failed after exhausting retries", {
      endpoint: canonPath,
      attempts: maxAttempts,
      retryable: true,
    });
  }

  // ------------------------------------------------------------------ Commercial licensed API methods
  async getPing(opts = {}) {
    const data = await this._getJson("/api/ping", { requireAuth: false, signal: opts.signal });
    if (
      data.app !== "apex-control-center" ||
      typeof data.version !== "string" ||
      !data.version.trim()
    ) {
      throw this.#error(
        "invalid /api/ping schema: expected app='apex-control-center' and non-empty string version",
        { statusCode: 200, endpoint: "/api/ping" }
      );
    }
    return data;
  }

  async getCandles(coin, interval = "1h", opts = {}) {
    const cleanCoin = validateCoin(coin);
    const cleanInterval = validateInterval(interval);
    const data = await this._getJson("/api/candles", {
      query: { coin: cleanCoin, interval: cleanInterval },
      requireAuth: true,
      signal: opts.signal,
    });
    if (
      typeof data.ok !== "boolean" ||
      typeof data.coin !== "string" ||
      typeof data.interval !== "string"
    ) {
      throw this.#error(
        "invalid /api/candles schema: expected boolean 'ok', string 'coin', and string 'interval'",
        { statusCode: 200, endpoint: "/api/candles" }
      );
    }
    if (data.ok) {
      if (!Array.isArray(data.candles)) {
        throw this.#error("invalid /api/candles schema: expected list 'candles'", {
          statusCode: 200,
          endpoint: "/api/candles",
        });
      }
      for (const bar of data.candles) {
        if (
          !Array.isArray(bar) ||
          bar.length !== 6 ||
          !Number.isInteger(bar[0]) ||
          !bar.slice(1).every(isFiniteNumber)
        ) {
          throw this.#error(
            "invalid /api/candles schema: each candle must be [t_ms:int, o, h, l, c, v]",
            { statusCode: 200, endpoint: "/api/candles" }
          );
        }
      }
    } else if (typeof data.error !== "string") {
      throw this.#error("invalid /api/candles schema: ok=false payload must include string 'error'", {
        statusCode: 200,
        endpoint: "/api/candles",
      });
    }
    return data;
  }

  async getDepth(coin, opts = {}) {
    const cleanCoin = validateCoin(coin);
    const data = await this._getJson("/api/depth", {
      query: { coin: cleanCoin },
      requireAuth: true,
      signal: opts.signal,
    });
    if (typeof data.ok !== "boolean" || typeof data.coin !== "string") {
      throw this.#error("invalid /api/depth schema: expected boolean 'ok' and string 'coin'", {
        statusCode: 200,
        endpoint: "/api/depth",
      });
    }
    if (data.ok) {
      for (const side of ["bids", "asks"]) {
        const levels = data[side];
        if (!Array.isArray(levels)) {
          throw this.#error(`invalid /api/depth schema: expected list for '${side}'`, {
            statusCode: 200,
            endpoint: "/api/depth",
          });
        }
        for (const lvl of levels) {
          if (
            !Array.isArray(lvl) ||
            lvl.length < 2 ||
            !isFiniteNumber(lvl[0]) ||
            !isFiniteNumber(lvl[1])
          ) {
            throw this.#error(`invalid /api/depth schema: malformed price level in '${side}'`, {
              statusCode: 200,
              endpoint: "/api/depth",
            });
          }
        }
      }
    } else if (typeof data.error !== "string") {
      throw this.#error("invalid /api/depth schema: ok=false payload must include string 'error'", {
        statusCode: 200,
        endpoint: "/api/depth",
      });
    }
    return {
      ...data,
      microstructure: depthPayloadMicrostructure(data),
    };
  }

  async getMicrostructure(coin, opts = {}) {
    const depth = await this.getDepth(coin, opts);
    return depth.microstructure;
  }

  async getOptionsSurface(opts = {}) {
    const data = await this._getJson("/api/options", { requireAuth: true, signal: opts.signal });
    if (data.live_order_capable === true) {
      throw this.#error("refusing /api/options payload that claims live order capability", {
        statusCode: 200,
        endpoint: "/api/options",
      });
    }
    return data;
  }

  async getMovers24h(opts = {}) {
    const endpoint = "/api/stream";
    const snap = await this._getJson(endpoint, {
      query: { once: "1" },
      requireAuth: true,
      signal: opts.signal,
    });
    const mv = snap.movers24;
    if (!isPlainObject(mv)) {
      throw this.#error("invalid /api/stream schema: missing object 'movers24'", {
        statusCode: 200,
        endpoint,
      });
    }
    if (!Number.isInteger(mv.of) || mv.of < 0) {
      throw this.#error("invalid /api/stream schema: movers24.of must be a non-negative integer", {
        statusCode: 200,
        endpoint,
      });
    }
    return {
      up: validateMoverRows(mv.up, "up", endpoint),
      down: validateMoverRows(mv.down, "down", endpoint),
      of: mv.of,
    };
  }

  async getUsdRateMap(opts = {}) {
    const endpoint = "/api/apex2";
    const page = await this._getJson(endpoint, { requireAuth: true, signal: opts.signal });
    const rm = resolveRateMap(page);
    if (rm === null) {
      return { available: false, status: "MISSING", rows: [] };
    }
    const clean = scrubPublicRateMap(rm, endpoint);
    return { ...clean, available: true };
  }

  async getMarketOverview(opts = {}) {
    const endpoint = "/api/overview";
    const raw = await this._getJson(endpoint, { requireAuth: true, signal: opts.signal });
    if (typeof raw.version !== "string" || !raw.version.trim()) {
      throw this.#error("invalid /api/overview schema: missing string 'version'", {
        statusCode: 200,
        endpoint,
      });
    }
    if (typeof raw.now !== "string" || !raw.now.trim()) {
      throw this.#error("invalid /api/overview schema: missing string 'now'", {
        statusCode: 200,
        endpoint,
      });
    }
    if (raw.edition !== undefined && raw.edition !== null) {
      if (
        typeof raw.edition !== "string" ||
        raw.edition.trim().toLowerCase() !== TerminalEditionClient.EDITION
      ) {
        throw this.#error(
          `invalid /api/overview schema: expected edition='${TerminalEditionClient.EDITION}'`,
          { statusCode: 200, endpoint }
        );
      }
    }
    let cleanRm = null;
    if (Object.prototype.hasOwnProperty.call(raw, "usd_rate_map")) {
      if (raw.usd_rate_map !== null) {
        cleanRm = scrubPublicRateMap(raw.usd_rate_map, endpoint);
      }
    } else {
      const nested = resolveRateMap(raw);
      if (nested !== null) {
        cleanRm = scrubPublicRateMap(nested, endpoint);
      }
    }
    return {
      version: raw.version.trim(),
      now: raw.now.trim(),
      edition: TerminalEditionClient.EDITION,
      usd_rate_map: cleanRm,
    };
  }

  /**
   * Async generator streaming real-time SSE market ticks from `GET /api/stream`.
   * Scrubs every event to strictly public mainnet market telemetry (`mids`, `mids_at`,
   * `ctx`, `ctx_at`, `movers24`, `top`, `clock.funding_next_ms`).
   */
  async *streamMarketTicks({ maxEvents = null, timeoutMs = 30_000, signal = undefined } = {}) {
    const endpoint = checkLicensedEndpoint("/api/stream");
    if (maxEvents !== null && maxEvents !== undefined) {
      if (!Number.isInteger(maxEvents) || maxEvents < 0) {
        throw new RangeError("maxEvents must be null or a non-negative integer");
      }
    }
    if (!isFiniteNumber(timeoutMs) || timeoutMs <= 0) {
      throw new RangeError("timeoutMs must be a finite positive number");
    }
    if (!this.#token) {
      throw this.#error("authentication token is required for this endpoint", {
        statusCode: 401,
        endpoint,
        attempts: 0,
      });
    }
    if (maxEvents === 0) return;

    const url = `${this.#baseUrl}${endpoint}`;
    const headers = this.#buildHeaders({
      requireAuth: true,
      accept: "text/event-stream",
      extra: { "Cache-Control": "no-cache" },
    });

    const controller = new AbortController();
    let timer = null;
    const armTimer = () => {
      if (timer !== null) clearTimeout(timer);
      timer = setTimeout(() => controller.abort(new Error("SSE stream timed out")), timeoutMs);
    };
    const onCallerAbort = () => controller.abort(signal?.reason ?? new Error("aborted"));
    if (signal) {
      if (signal.aborted) {
        throw this.#error("SSE stream aborted by caller signal", { endpoint });
      }
      signal.addEventListener("abort", onCallerAbort, { once: true });
    }
    armTimer();

    let resp;
    try {
      resp = await this.#fetchImpl(url, {
        method: "GET",
        headers,
        redirect: "error",
        signal: controller.signal,
      });
    } catch (err) {
      if (timer !== null) clearTimeout(timer);
      if (signal) signal.removeEventListener("abort", onCallerAbort);
      throw this.#error(
        `SSE transport error (${err instanceof Error ? err.name : "Error"}): ${err instanceof Error ? err.message : String(err)}`,
        { statusCode: null, endpoint }
      );
    }

    const status = Number(resp.status || 0);
    if (status !== 200) {
      let snippet = "";
      try {
        snippet = (await resp.text()).slice(0, 240).trim();
      } catch {
        snippet = "";
      } finally {
        if (timer !== null) clearTimeout(timer);
        if (signal) signal.removeEventListener("abort", onCallerAbort);
      }
      throw this.#error(`HTTP ${status} error${snippet ? `: ${snippet}` : ""}`, {
        statusCode: status,
        endpoint,
        retryable: RETRYABLE_STATUS_SET.has(status),
      });
    }

    const ctype = resp.headers?.get?.("content-type") || "";
    if (ctype && !ctype.toLowerCase().includes("text/event-stream")) {
      if (timer !== null) clearTimeout(timer);
      if (signal) signal.removeEventListener("abort", onCallerAbort);
      try {
        await resp.body?.cancel?.();
      } catch {
        // ignore
      }
      throw this.#error(`expected text/event-stream response content-type, got '${ctype}'`, {
        statusCode: status,
        endpoint,
      });
    }

    if (!resp.body || typeof resp.body.getReader !== "function") {
      if (timer !== null) clearTimeout(timer);
      if (signal) signal.removeEventListener("abort", onCallerAbort);
      throw this.#error("SSE response body is not readable", { statusCode: status, endpoint });
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8", { fatal: true });
    let remainder = "";
    let emitted = 0;

    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) {
          const tail = decoder.decode();
          const finalText = remainder + tail;
          if (finalText.trim().length > 0 && /(?:^|\n)data:/.test(finalText)) {
            const parsedTail = parseSseChunk("\n\n", finalText);
            for (const ev of parsedTail.events) {
              if (ev.event !== "tick" && ev.event !== "message") continue;
              yield scrubStreamTick(ev.data, endpoint);
              emitted += 1;
              if (maxEvents !== null && maxEvents !== undefined && emitted >= maxEvents) {
                return;
              }
            }
          }
          break;
        }

        let chunkStr;
        try {
          chunkStr = typeof value === "string" ? value : decoder.decode(value, { stream: true });
        } catch (err) {
          throw this.#error(
            `invalid UTF-8 in SSE stream: ${err instanceof Error ? err.message : String(err)}`,
            { statusCode: 200, endpoint }
          );
        }

        const parsed = parseSseChunk(chunkStr, remainder);
        remainder = parsed.remainder;

        for (const ev of parsed.events) {
          if (ev.event !== "tick" && ev.event !== "message") continue;
          const tick = scrubStreamTick(ev.data, endpoint);
          armTimer();
          yield tick;
          emitted += 1;
          if (maxEvents !== null && maxEvents !== undefined && emitted >= maxEvents) {
            return;
          }
        }
      }
    } catch (err) {
      if (err instanceof ApexClientError || err instanceof ApexIpFirewallError) {
        throw err;
      }
      throw this.#error(
        `SSE stream error (${err instanceof Error ? err.name : "Error"}): ${err instanceof Error ? err.message : String(err)}`,
        { statusCode: null, endpoint }
      );
    } finally {
      if (timer !== null) clearTimeout(timer);
      if (signal) signal.removeEventListener("abort", onCallerAbort);
      try {
        await reader.cancel();
      } catch {
        // ignore cancel error on closed stream
      }
      try {
        reader.releaseLock();
      } catch {
        // ignore
      }
      controller.abort();
    }
  }
}

const MUTATING_HTTP_METHODS = Object.freeze(["post", "put", "patch", "delete", "options", "trace"]);

/**
 * Verify an OpenAPI 3.1 document against the strictly read-only APEX TERMINAL licensed surface.
 * Zero network calls; fail-closed on missing/unauthorized routes, mutating methods, or auth/SSE drift.
 */
export function verifyOpenApiContract(spec) {
  const violations = [];
  if (!isPlainObject(spec)) {
    return {
      ok: false,
      openapi_version: null,
      spec_version: null,
      sdk_version: SDK_VERSION,
      endpoint_count: 0,
      endpoints: [],
      violations: ["SPEC_NOT_OBJECT"],
    };
  }

  const oaVersion = typeof spec.openapi === "string" ? spec.openapi : "";
  if (!oaVersion.startsWith("3.1.")) {
    violations.push(`OPENAPI_VERSION_UNSUPPORTED:${oaVersion || "missing"}`);
  }

  const info = isPlainObject(spec.info) ? spec.info : {};
  const specVersion = typeof info.version === "string" ? info.version : "";
  if (specVersion !== SDK_VERSION) {
    violations.push(`SDK_VERSION_MISMATCH:${specVersion || "missing"}!=${SDK_VERSION}`);
  }

  const paths = isPlainObject(spec.paths) ? spec.paths : {};
  const expected = new Set(LICENSED_ALLOWED_PATHS);
  const actual = new Set(Object.keys(paths));

  for (const ep of [...expected].sort()) {
    if (!actual.has(ep)) violations.push(`MISSING_ENDPOINT:${ep}`);
  }
  for (const ep of [...actual].sort()) {
    if (!expected.has(ep)) violations.push(`UNAUTHORIZED_ENDPOINT:${ep}`);
  }

  const matched = [...actual].filter((ep) => expected.has(ep)).sort();
  for (const ep of matched) {
    const item = paths[ep];
    if (!isPlainObject(item)) {
      violations.push(`INVALID_PATH_ITEM:${ep}`);
      continue;
    }
    const keysLower = new Set(Object.keys(item).map((k) => k.toLowerCase()));
    if (!keysLower.has("get")) {
      violations.push(`MISSING_GET_OPERATION:${ep}`);
    }
    for (const badMethod of MUTATING_HTTP_METHODS) {
      if (keysLower.has(badMethod)) {
        violations.push(`MUTATING_METHOD_FORBIDDEN:${ep}:${badMethod}`);
      }
    }
    const op = isPlainObject(item.get) ? item.get : {};
    const sec = op.security;
    if (ep === "/api/ping") {
      if (!Array.isArray(sec) || sec.length !== 0) {
        violations.push("PING_MUST_ALLOW_UNAUTHENTICATED");
      }
    } else {
      const hasAuth = Array.isArray(sec) && sec.some((s) => isPlainObject(s) && Object.hasOwn(s, "ApexTokenAuth"));
      if (!hasAuth) {
        violations.push(`ENDPOINT_MISSING_TOKEN_AUTH:${ep}`);
      }
    }
    if (ep === "/api/stream") {
      const responses = isPlainObject(op.responses) ? op.responses : {};
      const r200 = isPlainObject(responses["200"]) ? responses["200"] : {};
      const content = isPlainObject(r200.content) ? r200.content : {};
      if (!Object.hasOwn(content, "text/event-stream")) {
        violations.push("STREAM_MISSING_SSE_CONTENT_TYPE");
      }
      if (!Object.hasOwn(content, "application/json")) {
        violations.push("STREAM_MISSING_JSON_SNAPSHOT_CONTENT_TYPE");
      }
    }
  }

  const comps = isPlainObject(spec.components) ? spec.components : {};
  const schemes = isPlainObject(comps.securitySchemes) ? comps.securitySchemes : {};
  const auth = isPlainObject(schemes.ApexTokenAuth) ? schemes.ApexTokenAuth : {};
  if (auth.type !== "apiKey" || auth.in !== "header" || auth.name !== "X-APEX-Token") {
    violations.push("INVALID_APEX_TOKEN_SECURITY_SCHEME");
  }
  const params = isPlainObject(comps.parameters) ? comps.parameters : {};
  const edHdr = isPlainObject(params.ApexEditionHeader) ? params.ApexEditionHeader : {};
  if (edHdr.in !== "header" || edHdr.name !== "X-APEX-Edition") {
    violations.push("INVALID_APEX_EDITION_HEADER_PARAM");
  }

  return {
    ok: violations.length === 0,
    openapi_version: oaVersion || null,
    spec_version: specVersion || null,
    sdk_version: SDK_VERSION,
    endpoint_count: matched.length,
    endpoints: matched,
    violations,
  };
}
