/**
 * APEX Oracle-Lag Deviation & Heartbeat Pre-Stager (Wave 18-B, Pure Lane A).
 *
 * Compares off-chain reference mid prices (CEX / Hyperliquid allMids) against on-chain push/pull oracle feeds
 * (Chainlink / RedStone `latestRoundData()` or Pyth `getPriceUnsafe()`), computes exact BigInt `divergenceBp`,
 * predicts imminent on-chain oracle pushes when:
 *   |divergenceBp| >= deviationThresholdBp   OR   nowS - updatedAtS >= heartbeatS - preStageLeadS
 * and pre-stages zero-capital liquidation backrun or PMM oracle-backrun bundles with exact BigInt profit math.
 *
 * Strictly dry-run / read-only: emits dryRun plans (`broadcast: false`), never signs or submits transactions.
 */
import {
  WAD,
  BPS,
  USD_MICRO,
  BROADCAST_CAPABLE,
  SafetyError,
  assertDisarmed,
  FN_LATEST_ROUND_DATA,
  FN_DECIMALS,
  FN_PYTH_GET_PRICE_UNSAFE,
  absBig,
  minBig,
  mulDivFloor,
  mulDivCeil,
  scaleToWad,
  parseDecimalToScaled,
  parseFlag01,
  reqBig,
  reqPos,
  reqBps,
  reqInt,
  reqId,
  reqAddress,
  reqBytes32,
  freshnessSkip,
  CHAIN_IDS_BY_NAME,
  assertUniqueOpportunityIds,
  callMany,
  chainNameForId,
  getHead,
  readAtLiveHead,
  rowChainSkip,
  scannerChainName,
  fetchPublicJson,
  readJsonFile,
  redactUrl,
  splitList,
  errText,
} from "./rpc_safety.mjs";
import { buildO3OnchainAgeRows } from "./o3_onchain_age_log.mjs";

export const SCANNER_NAME = "oracle_lag";
export const ACTION_PRESTAGE = "PRESTAGE";
export const ACTION_SKIP = "SKIP";

export const TRIGGER_NONE = "NONE";
export const TRIGGER_DEVIATION = "DEVIATION_THRESHOLD";
export const TRIGGER_HEARTBEAT = "HEARTBEAT_IMMINENT";
export const TRIGGER_BOTH = "DEVIATION_AND_HEARTBEAT";

export const BUNDLE_LIQUIDATION_BACKRUN = "LIQUIDATION_BACKRUN";
export const BUNDLE_PMM_BACKRUN = "PMM_ORACLE_BACKRUN";

const PYTH_HISTORY_MAX = 64; // ~25 s of one Hermes feed at 400 ms: covers the block time a scan reads at
export const SUPPORTED_WS_REF_PROTOCOLS = Object.freeze(new Set(["hyperliquid_allmids", "pyth_hermes", "cex_ticker"]));
const WS_LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]"]);
const DECIMAL_POS_RE = /^\d+(?:\.\d+)?$/;
const INT_SIGNED_RE = /^-?\d{1,38}$/;

// Pyth publish_time is whole SECONDS. Anything outside this window is not a seconds timestamp: a millisecond epoch
// (about 1.8e12 today) is above the upper bound, and both bounds reject junk without ever touching a clock.
const MIN_PUBLISH_TIME_S = 1_000_000_000; // 2001-09-09
const MAX_PUBLISH_TIME_S = 99_999_999_999; // year 5138; every millisecond epoch since 1973 is larger
const PUBLISH_MAX_AHEAD_MS = 5_000n; // PC-clock bound, refuse-only: a frame "from the future" of this PC is dropped
const PYTH_PRICE_ID_RE = /^(0x)?[0-9a-fA-F]{64}$/;
/**
 * Pyth mainnet price-feed ids (Crypto.<ASSET>/USD) that ORACLE_LAG_WS_PRICE_SYMBOLS may name, copied from the repo's
 * record of the public ids (apex/live_public_feeds.py PYTH_FEED_IDS; w70 test pins them equal). They live here, not in
 * env.example, because the fleet soak treats any 64-hex string in an env file as key material. Add a symbol only with
 * its id from Pyth's published price-feed id list.
 */
export const PYTH_MAINNET_FEED_IDS = Object.freeze({
  ETH: "ff61491a931112ddf1bd8147cd1b641375f79f5825126d665480874634fd0ace",
  BTC: "e62df6c8b4a85fe1a67db44dc12de5db330f7ac66b72dc658afedf0f4a415b43",
  HYPE: "4279e31cc369bbcc2faf022b382b080e32a8e689ff20fbc530d2a603eb6cd98b",
});
const PRICE_USD_SCALE = 10n ** 30n; // (qtyWad [1e18] * priceWad [1e18]) / 1e30 -> USD micro [1e6]

/** Strictly validates a read-only WS URL (`wss://` or loopback `ws://` only; zero credentials). */
export function validateWsUrl(url) {
  if (typeof url !== "string" || !url.trim()) {
    throw new SafetyError("BAD_CONFIG", "WS URL must be a non-empty string");
  }
  const raw = url.trim();
  let parsed;
  try {
    parsed = new URL(raw);
  } catch {
    throw new SafetyError("BAD_CONFIG", `invalid WS URL: ${redactUrl(raw).slice(0, 64)}`);
  }
  if (parsed.username || parsed.password) {
    throw new SafetyError("BAD_CONFIG", `WS URL must not embed credentials: ${redactUrl(raw).slice(0, 64)}`);
  }
  const loopback = WS_LOOPBACK_HOSTS.has(parsed.hostname);
  if (parsed.protocol !== "wss:" && !(parsed.protocol === "ws:" && loopback)) {
    throw new SafetyError("BAD_CONFIG", `WS URL must use wss:// (or loopback ws://): ${redactUrl(raw).slice(0, 64)}`);
  }
  return { url: raw, redacted: redactUrl(raw), loopback };
}

function normalizePriceIdKey(id) {
  return String(id || "").trim().replace(/^0x/i, "").toLowerCase();
}

function normalizeCexSymbolAliases(rawSym) {
  const up = String(rawSym || "").trim().toUpperCase();
  if (!up) return [];
  const aliases = [up];
  for (const suffix of ["USDT", "USDC", "-USD", "/USD", "USD"]) {
    if (up.length > suffix.length && up.endsWith(suffix)) {
      aliases.push(up.slice(0, -suffix.length));
      break;
    }
  }
  return aliases;
}

/**
 * Live WebSocket CEX / Hyperliquid `allMids` / Pyth Hermes off-chain reference price stream adapter
 * using Node 22 built-in `WebSocket` (injectable via `WebSocketImpl` for deterministic offline tests).
 * Enforces `ORACLE_REBASE_LIVE_ARMED=0` and fails closed on crossed books, negative prices, or wide
 * Pyth confidence intervals.
 */
export function createLiveRefPriceStreamAdapter({
  url,
  protocol = "hyperliquid_allmids",
  priceIdToSymbol = {},
  symbols = [],
  maxConfidenceBp = 50n,
  WebSocketImpl = globalThis.WebSocket,
  nowMs = () => Date.now(),
  // Monotonic clock (never steps). Every hold age, freshness and witness `heldMs` is measured on it; the wall clock
  // (nowMs) is used only for the refuse-only publish_time window. Injectable so tests move the two clocks apart.
  monoMs = () => performance.now(),
  onPriceUpdate = null,
  onError = null,
  // W68: called on every socket close while the adapter is open (the runner's push gate goes down at once, so the
  // poll fallback resumes on its next tick instead of after the stale window).
  onClose = null,
  reconnectDelayMs = 1_500,
  maxReconnectDelayMs = 30_000,
  // Publisher-time staleness bound applied AT PARSE (pyth_hermes): a frame whose publish_time is older than this (+1 s
  // for the 1 s resolution) or more than PUBLISH_MAX_AHEAD_MS ahead of this PC at receipt is rejected and counted; it
  // never replaces the cached quote and is never a liveness witness. The runner passes ORACLE_LAG_MAX_REF_AGE_MS.
  maxPublishAgeMs = 15_000n,
  env = process.env,
} = {}) {
  assertDisarmed(env);
  const maxPublishAge = BigInt(maxPublishAgeMs);
  if (maxPublishAge <= 0n) throw new SafetyError("BAD_CONFIG", "maxPublishAgeMs must be positive");
  const proto = String(protocol || "hyperliquid_allmids").toLowerCase();
  if (!SUPPORTED_WS_REF_PROTOCOLS.has(proto)) {
    throw new SafetyError("BAD_CONFIG", `unsupported WS reference price protocol: ${proto}`);
  }
  const endpoint = validateWsUrl(url);

  const idToSym = new Map();
  if (priceIdToSymbol && typeof priceIdToSymbol === "object") {
    for (const [id, sym] of Object.entries(priceIdToSymbol)) {
      const k = normalizePriceIdKey(id);
      if (PYTH_PRICE_ID_RE.test(k) && typeof sym === "string" && sym.trim()) idToSym.set(k, sym.trim().toUpperCase());
    }
  }
  if (proto === "pyth_hermes" && idToSym.size === 0) {
    throw new SafetyError("BAD_CONFIG", "pyth_hermes needs at least one 32-byte price id (a stream that subscribes to nothing is refused)");
  }

  if (typeof WebSocketImpl !== "function") {
    return Object.freeze({
      active: false,
      protocol: proto,
      getFreshMids: () => ({ source: `ws_${proto}`, mids: {} }),
      getFreshPythQuotes: () => ({}),
      close: () => {},
      stats: () => ({
        active: false,
        protocol: proto,
        endpoint: endpoint.redacted,
        framesReceived: 0,
        updatesApplied: 0,
        rejectedFrames: 0,
        rejectedPublishTime: 0,
        errors: 0,
        trackedSymbols: 0,
      }),
    });
  }

  const cache = new Map(); // SYMBOL -> { priceWad, recvMonoMs, providerPublishTimeS, conn }
  let closed = false;
  let socket = null;
  // One record per socket. `seen`: PRICE-FEED IDS whose first ACCEPTED frame on this connection has arrived;
  // `baselineS`: the largest publish_time among those first accepted frames (the snapshot Hermes replays on subscribe).
  // A rejected frame (malformed, stale, ahead of the PC clock, out of order) touches neither. Only an accepted frame
  // strictly newer than the baseline, on the current connection, is a liveness witness.
  let conn = null;
  let reconnectTimer = null;
  let retries = 0;
  let framesReceived = 0;
  let updatesApplied = 0;
  let rejectedFrames = 0;
  let rejectedPublishTime = 0;
  let errorCount = 0;

  function applyMid(symbol, priceWad, recvMonoBig, providerPublishTimeS = null, frameConn = null, pyth = null) {
    if (!symbol || typeof priceWad !== "bigint" || priceWad <= 0n) return false;
    // W69: the last PYTH_HISTORY_MAX accepted Hermes frames of this symbol with their exact fields (ascending publish
    // time: an out-of-order frame was rejected above), so evidence can pair a block with the quote as of its time
    const prevHist = cache.get(symbol.toUpperCase())?.pythHist ?? [];
    const pythHist = pyth ? [...prevHist.slice(1 - PYTH_HISTORY_MAX), { ...pyth, publishTimeS: providerPublishTimeS, recvMonoMs: recvMonoBig }] : [];
    cache.set(symbol.toUpperCase(), {
      priceWad,
      recvMonoMs: recvMonoBig,
      providerPublishTimeS,
      conn: frameConn,
      pythHist,
    });
    updatesApplied++;
    return true;
  }

  function parsePythFeedObject(feed, recvMsBig, recvMonoBig, frameConn) {
    if (!feed || typeof feed !== "object") return false;
    const idKey = normalizePriceIdKey(feed.id);
    const sym = idToSym.get(idKey);
    const pObj = feed.price;
    if (!sym || !pObj || typeof pObj !== "object") return false;
    // Hermes sends price and conf as decimal strings and expo as a JSON integer. Nothing is defaulted or coerced: a
    // missing / null conf is NOT 0 (that would pass every confidence gate), and a null / "" / false / [] expo is NOT 0.
    if (typeof pObj.price !== "string" || typeof pObj.conf !== "string" || typeof pObj.expo !== "number") return false;
    const rawPx = pObj.price;
    const rawConf = pObj.conf;
    const expo = pObj.expo;
    if (!INT_SIGNED_RE.test(rawPx) || !/^\d{1,38}$/.test(rawConf) || !Number.isSafeInteger(expo)) return false;
    const price = BigInt(rawPx);
    const conf = BigInt(rawConf);
    if (price <= 0n || conf < 0n) return false;
    const shift = 18 + expo;
    if (shift < -36 || shift > 36) return false;
    const confBp = mulDivCeil(conf, BPS, price);
    if (confBp > maxConfidenceBp) return false;
    const priceWad = shift >= 0 ? price * 10n ** BigInt(shift) : price / 10n ** BigInt(-shift);
    if (priceWad <= 0n) return false;
    // The publisher's own publish_time is mandatory (receipt time alone would call a replayed old price fresh) and
    // must be a JSON number of whole seconds: a string, an array, a fraction or a millisecond value is never coerced.
    const pubS = pObj.publish_time;
    if (typeof pubS !== "number" || !Number.isSafeInteger(pubS) || pubS < MIN_PUBLISH_TIME_S || pubS > MAX_PUBLISH_TIME_S) return false;
    const pub = BigInt(pubS);
    // Publisher time against this PC at receipt, refuse-only: too old (a replay) or ahead of the allowed bound (a bad
    // or spoofed frame) is rejected HERE, so it never replaces the cached quote and never reaches trustedTimes().
    const pubMs = pub * 1_000n;
    if (recvMsBig - pubMs > maxPublishAge + 1_000n || pubMs - recvMsBig > PUBLISH_MAX_AHEAD_MS) {
      rejectedPublishTime++;
      return false;
    }
    // out of order: an older publish_time than the quote already held for this symbol never replaces it
    const held = cache.get(sym);
    if (held && held.providerPublishTimeS !== null && pub < held.providerPublishTimeS) {
      rejectedPublishTime++;
      return false;
    }
    // Every rejection is above: a rejected frame changes nothing but its counter. The connect snapshot: the first
    // ACCEPTED frame of each price-feed id on this connection raises the baseline (keyed by id, so two ids mapped to one
    // symbol are two snapshots, never a snapshot and a witness).
    if (frameConn && !frameConn.seen.has(idKey)) {
      frameConn.seen.add(idKey);
      if (frameConn.baselineS === null || pub > frameConn.baselineS) frameConn.baselineS = pub;
    }
    return applyMid(sym, priceWad, recvMonoBig, pub, frameConn, { priceId: `0x${idKey}`, price, conf, expo });
  }

  function processFrame(rawData, frameConn = null) {
    framesReceived++;
    let msg;
    // size bound BEFORE decoding: an oversized binary frame is never turned into a string
    if (Buffer.isBuffer(rawData) && rawData.byteLength > 524_288) {
      rejectedFrames++;
      return;
    }
    try {
      const text = typeof rawData === "string" ? rawData : Buffer.isBuffer(rawData) ? rawData.toString("utf8") : String(rawData ?? "");
      if (!text || text.length > 524_288) {
        rejectedFrames++;
        return;
      }
      msg = JSON.parse(text);
    } catch {
      rejectedFrames++;
      return;
    }
    if (!msg || typeof msg !== "object") {
      rejectedFrames++;
      return;
    }

    const recvMsBig = BigInt(Math.floor(nowMs())); // wall clock: the refuse-only publish_time window only
    const recvMonoBig = BigInt(Math.floor(monoMs())); // monotonic: hold age, freshness, witness heldMs
    let changed = 0;

    if (proto === "hyperliquid_allmids") {
      const midsObj =
        msg.channel === "allMids" && msg.data && typeof msg.data.mids === "object"
          ? msg.data.mids
          : msg.mids && typeof msg.mids === "object"
            ? msg.mids
            : null;
      if (!midsObj) return;
      for (const [sym, px] of Object.entries(midsObj)) {
        if (typeof px !== "string" || !DECIMAL_POS_RE.test(px)) continue;
        try {
          const wad = parseDecimalToScaled(`ws.allMids.${sym}`, px, 18);
          if (applyMid(sym, wad, recvMonoBig)) changed++;
        } catch {
          /* ignore exotic malformed quote */
        }
      }
    } else if (proto === "pyth_hermes") {
      if (msg.type === "price_update" && msg.price_feed) {
        if (parsePythFeedObject(msg.price_feed, recvMsBig, recvMonoBig, frameConn)) changed++;
        else rejectedFrames++;
      } else if (Array.isArray(msg.parsed)) {
        for (const item of msg.parsed) {
          if (parsePythFeedObject(item, recvMsBig, recvMonoBig, frameConn)) changed++;
          else rejectedFrames++;
        }
      }
    } else if (proto === "cex_ticker") {
      const payload = msg.data && typeof msg.data === "object" ? msg.data : msg;
      const aliases = normalizeCexSymbolAliases(payload.s ?? payload.symbol ?? payload.product_id);
      if (aliases.length === 0) return;
      const bidStr = payload.b ?? payload.bid ?? payload.best_bid;
      const askStr = payload.a ?? payload.ask ?? payload.best_ask;
      const midStr = payload.mid ?? payload.c ?? payload.price;
      let midWad = null;
      try {
        if (typeof bidStr === "string" && typeof askStr === "string" && DECIMAL_POS_RE.test(bidStr) && DECIMAL_POS_RE.test(askStr)) {
          const bidWad = parseDecimalToScaled("ws.cex.bid", bidStr, 18);
          const askWad = parseDecimalToScaled("ws.cex.ask", askStr, 18);
          if (bidWad > 0n && askWad >= bidWad) {
            midWad = (bidWad + askWad) / 2n;
          } else {
            rejectedFrames++;
            return;
          }
        } else if (typeof midStr === "string" && DECIMAL_POS_RE.test(midStr)) {
          const pxWad = parseDecimalToScaled("ws.cex.mid", midStr, 18);
          if (pxWad > 0n) midWad = pxWad;
        }
      } catch {
        rejectedFrames++;
        return;
      }
      if (midWad !== null) {
        for (const sym of aliases) {
          if (applyMid(sym, midWad, recvMonoBig)) changed++;
        }
      }
    }

    if (changed > 0 && typeof onPriceUpdate === "function") {
      onPriceUpdate({ protocol: proto, updates: changed, timestampMs: recvMsBig });
    }
  }

  function scheduleReconnect() {
    if (closed) return;
    retries++;
    const delay = Math.min(maxReconnectDelayMs, reconnectDelayMs * 2 ** Math.min(retries - 1, 6));
    if (reconnectTimer) clearTimeout(reconnectTimer);
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null;
      connect();
    }, delay);
    if (typeof reconnectTimer.unref === "function") reconnectTimer.unref();
  }

  function connect() {
    if (closed) return;
    let ws;
    try {
      ws = new WebSocketImpl(endpoint.url);
    } catch (err) {
      errorCount++;
      if (typeof onError === "function") onError({ endpoint: endpoint.redacted, error: errText(err, 160) });
      scheduleReconnect();
      return;
    }
    socket = ws;
    const wsConn = { seen: new Set(), baselineS: null };
    conn = wsConn;

    const handleOpen = () => {
      if (closed) {
        try { ws.close(); } catch { /* ignore */ }
        return;
      }
      retries = 0;
      try {
        if (proto === "hyperliquid_allmids") {
          ws.send(JSON.stringify({ method: "subscribe", subscription: { type: "allMids" } }));
        } else if (proto === "pyth_hermes" && idToSym.size > 0) {
          ws.send(JSON.stringify({ type: "subscribe", ids: [...idToSym.keys()].map((id) => `0x${id}`) }));
        } else if (proto === "cex_ticker" && Array.isArray(symbols) && symbols.length > 0) {
          ws.send(JSON.stringify({ method: "SUBSCRIBE", params: symbols.map((s) => `${String(s).toLowerCase()}@bookTicker`), id: 1 }));
        }
      } catch (err) {
        errorCount++;
        if (typeof onError === "function") onError({ endpoint: endpoint.redacted, error: errText(err, 160) });
      }
    };

    const handleMessage = (ev) => {
      if (closed || socket !== ws) return; // a superseded socket's late frames are not this connection's
      const raw = ev && typeof ev === "object" && "data" in ev ? ev.data : ev;
      processFrame(raw, wsConn);
    };

    const handleError = (ev) => {
      errorCount++;
      if (typeof onError === "function") {
        onError({ endpoint: endpoint.redacted, error: redactUrl(ev?.error?.message || ev?.message || "ws error").slice(0, 160) });
      }
    };

    const handleClose = () => {
      const wasCurrent = socket === ws;
      if (wasCurrent) socket = null;
      if (!closed && wasCurrent && typeof onClose === "function") {
        try { onClose({ endpoint: endpoint.redacted }); } catch { /* observer never breaks reconnects */ }
      }
      if (!closed) scheduleReconnect();
    };

    if (typeof ws.addEventListener === "function") {
      ws.addEventListener("open", handleOpen);
      ws.addEventListener("message", handleMessage);
      ws.addEventListener("error", handleError);
      ws.addEventListener("close", handleClose);
    } else {
      ws.onopen = handleOpen;
      ws.onmessage = handleMessage;
      ws.onerror = handleError;
      ws.onclose = handleClose;
    }
  }

  connect();

  const monoNow = () => BigInt(Math.floor(monoMs()));

  /** How long we have held `entry`, on the monotonic clock; null when it is not usable (the clock went backward). */
  function holdAgeMs(entry, monoNowBig) {
    const age = monoNowBig - entry.recvMonoMs;
    return age < 0n ? null : age;
  }

  /**
   * The freshness checks every served quote passes: held (monotonic clock) at most maxAgeMs, and, refuse-only, the PC
   * wall clock against publisher time. A wall-clock step can make a quote look stale; it can never make one look fresh.
   */
  function entryFresh(entry, nowBig, heldMs, maxAgeBig) {
    if (heldMs === null || heldMs > maxAgeBig) return false;
    const pubS = entry.providerPublishTimeS;
    // PC clock against publisher time, refuse-only (the scan repeats both bounds against BLOCK time, which decides).
    // publish_time has 1 s resolution: one second on top of maxAgeMs, then the price is stale whatever its receipt.
    return pubS === null || !(nowBig - pubS * 1_000n > maxAgeBig + 1_000n || pubS * 1_000n - nowBig > PUBLISH_MAX_AHEAD_MS);
  }

  /**
   * Fresh quotes. `timestampMs` is the receipt time expressed on the caller's clock (`nowMs` minus the monotonic hold
   * age), so a caller's own freshness check against the same `nowMs` sees the true hold age whatever the wall clock did.
   */
  function getFreshMids({ nowMs: evalNowMs = nowMs(), maxAgeMs = 15_000n } = {}) {
    const nowBig = BigInt(Math.floor(evalNowMs));
    const maxAgeBig = typeof maxAgeMs === "bigint" ? maxAgeMs : BigInt(maxAgeMs);
    const m = monoNow();
    const mids = {};
    for (const [sym, entry] of cache.entries()) {
      const heldMs = holdAgeMs(entry, m);
      if (!entryFresh(entry, nowBig, heldMs, maxAgeBig)) continue;
      const pubS = entry.providerPublishTimeS;
      mids[sym] = { priceWad: entry.priceWad, timestampMs: nowBig - heldMs, ...(pubS !== null ? { publishTimeS: pubS } : {}) };
    }
    return { source: `ws_${proto}`, mids };
  }

  /**
   * W69: per symbol, the NEWEST held Hermes quote with publish_time <= atOrBeforeS (any, when null) that passes every
   * getFreshMids check, with the publisher's exact fields: { SYMBOL: { priceId, price, conf, expo, publishTimeS,
   * heldMs } } (BigInt except expo). Only pyth_hermes frames are held here.
   */
  function getFreshPythQuotes({ nowMs: evalNowMs = nowMs(), maxAgeMs = 15_000n, atOrBeforeS = null } = {}) {
    const nowBig = BigInt(Math.floor(evalNowMs));
    const maxAgeBig = typeof maxAgeMs === "bigint" ? maxAgeMs : BigInt(maxAgeMs);
    const m = monoNow();
    const out = {};
    for (const [sym, entry] of cache.entries()) {
      for (let i = entry.pythHist.length - 1; i >= 0; i--) {
        const { recvMonoMs, ...q } = entry.pythHist[i];
        if (atOrBeforeS !== null && q.publishTimeS > atOrBeforeS) continue;
        const heldMs = holdAgeMs({ recvMonoMs }, m);
        if (!entryFresh({ providerPublishTimeS: q.publishTimeS }, nowBig, heldMs, maxAgeBig)) break; // older ones are older still
        out[sym] = { ...q, heldMs };
        break;
      }
    }
    return out;
  }

  /**
   * Head-liveness WITNESSES: [{ timeS, heldMs }], the publisher's own publish_time of quotes that (1) pass every check
   * getFreshMids applies (received within maxAgeMs; publish_time neither stale nor ahead of this PC), (2) arrived on
   * the CURRENT connection, and (3) are strictly newer than every publish_time of that connection's first frames (the
   * snapshot replayed on subscribe), so a replay on connect is never a witness. heldMs is how long we have held it:
   * two readings of the MONOTONIC clock (the interval createHeadLiveness expects; a wall-clock step cannot change it);
   * whether a head agrees with it is decided by the head-liveness check.
   */
  function trustedTimes({ nowMs: evalNowMs = nowMs(), maxAgeMs = 15_000n } = {}) {
    const nowBig = BigInt(Math.floor(evalNowMs));
    const maxAgeBig = typeof maxAgeMs === "bigint" ? maxAgeMs : BigInt(maxAgeMs);
    const out = [];
    const current = conn;
    if (!current || current.baselineS === null) return out;
    const m = monoNow();
    for (const entry of cache.values()) {
      if (entry.providerPublishTimeS === null || entry.conn !== current || entry.providerPublishTimeS <= current.baselineS) continue;
      const heldMs = holdAgeMs(entry, m);
      if (!entryFresh(entry, nowBig, heldMs, maxAgeBig)) continue;
      out.push({ timeS: entry.providerPublishTimeS, heldMs });
    }
    return out;
  }

  function close() {
    if (closed) return;
    closed = true;
    if (reconnectTimer) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    if (socket) {
      try { socket.close(); } catch { /* ignore */ }
      socket = null;
    }
  }

  return Object.freeze({
    active: true,
    protocol: proto,
    getFreshMids,
    getFreshPythQuotes,
    trustedTimes,
    close,
    stats: () => ({
      active: !closed,
      protocol: proto,
      endpoint: endpoint.redacted,
      framesReceived,
      updatesApplied,
      rejectedFrames,
      rejectedPublishTime,
      errors: errorCount,
      trackedSymbols: cache.size,
    }),
  });
}

async function mapWithConcurrency(items, concurrency, worker) {
  const limit = Math.max(1, Math.min(concurrency, items.length || 1));
  const out = new Array(items.length);
  let cursor = 0;
  async function runWorker() {
    while (cursor < items.length) {
      const idx = cursor++;
      out[idx] = await worker(items[idx], idx);
    }
  }
  await Promise.all(Array.from({ length: limit }, () => runWorker()));
  return out;
}

/**
 * Validate raw on-chain oracle round/price data and convert to WAD (1e18) price.
 * Fails closed on zero, negative, stale, future-dated, incomplete-round, or wide-confidence data.
 */
export function normalizeOnChainOracle(oracle, { nowS, heartbeatS, maxStaleGraceS = 60n, maxOracleAgeS = null, maxConfidenceBp = 50n }) {
  if (!oracle || typeof oracle !== "object") {
    return { ok: false, skipReason: "MALFORMED_ORACLE_DATA" };
  }
  const kind = String(oracle.oracleKind || "chainlink").toLowerCase();
  let priceWad;
  let updatedAtS;
  let confidenceBp = 0n;

  if (kind === "pyth") {
    if (
      typeof oracle.price !== "bigint" ||
      typeof oracle.conf !== "bigint" ||
      !Number.isSafeInteger(oracle.expo) ||
      typeof oracle.publishTimeS !== "bigint"
    ) {
      return { ok: false, skipReason: "MALFORMED_PYTH_DATA" };
    }
    if (oracle.price <= 0n) return { ok: false, skipReason: "NON_POSITIVE_ORACLE_ANSWER" };
    if (oracle.conf < 0n) return { ok: false, skipReason: "NEGATIVE_ORACLE_CONFIDENCE" };
    const shift = 18 + oracle.expo;
    if (shift < -36 || shift > 36) return { ok: false, skipReason: "ORACLE_EXPO_OUT_OF_RANGE" };
    priceWad = shift >= 0 ? oracle.price * 10n ** BigInt(shift) : oracle.price / 10n ** BigInt(-shift);
    if (priceWad <= 0n) return { ok: false, skipReason: "NON_POSITIVE_ORACLE_ANSWER" };
    confidenceBp = mulDivCeil(oracle.conf, BPS, oracle.price);
    if (confidenceBp > maxConfidenceBp) return { ok: false, skipReason: "WIDE_ORACLE_CONFIDENCE" };
    updatedAtS = oracle.publishTimeS;
  } else {
    // Chainlink / RedStone latestRoundData() -> (roundId, answer, startedAt, updatedAt, answeredInRound)
    const { roundId, answer, updatedAtS: uAt, answeredInRound, decimals } = oracle; // decimals never default
    if (typeof answer !== "bigint" || typeof uAt !== "bigint") {
      return { ok: false, skipReason: "MALFORMED_ORACLE_DATA" };
    }
    if (!Number.isSafeInteger(decimals) || decimals < 0 || decimals > 36) {
      return { ok: false, skipReason: "INVALID_ORACLE_DECIMALS" };
    }
    if (answer <= 0n) return { ok: false, skipReason: "NON_POSITIVE_ORACLE_ANSWER" };
    if (roundId !== undefined && answeredInRound !== undefined) {
      if (typeof roundId !== "bigint" || typeof answeredInRound !== "bigint") {
        return { ok: false, skipReason: "MALFORMED_ORACLE_ROUND" };
      }
      if (roundId <= 0n || answeredInRound < roundId) {
        return { ok: false, skipReason: "INCOMPLETE_ORACLE_ROUND" };
      }
    }
    priceWad = scaleToWad(answer, decimals);
    if (priceWad <= 0n) return { ok: false, skipReason: "NON_POSITIVE_ORACLE_ANSWER" };
    updatedAtS = uAt;
  }

  if (updatedAtS <= 0n) return { ok: false, skipReason: "ZERO_ORACLE_TIMESTAMP" };
  if (typeof nowS !== "bigint" || nowS <= 0n) return { ok: false, skipReason: "INVALID_CLOCK" };
  if (updatedAtS > nowS) return { ok: false, skipReason: "FUTURE_ORACLE_TIMESTAMP" };

  const ageS = nowS - updatedAtS;
  const effectiveMaxAgeS = maxOracleAgeS !== null ? maxOracleAgeS : heartbeatS + maxStaleGraceS;
  if (ageS > effectiveMaxAgeS) {
    return { ok: false, skipReason: "STALE_ORACLE", ageS, priceWad, updatedAtS };
  }

  return {
    ok: true,
    oracleKind: kind,
    priceWad,
    updatedAtS,
    ageS,
    confidenceBp,
  };
}

/**
 * Evaluate a single feed for imminent oracle push (deviation threshold OR heartbeat countdown)
 * and exact BigInt profitability of the pre-staged zero-capital bundle (liquidation or PMM backrun).
 */
export function evaluateOracleLagOpportunity(input, cfg = {}) {
  const minNetProfitUsdMicro = cfg.minNetProfitUsdMicro ?? 5n * USD_MICRO;
  const maxRefAgeMs = cfg.maxRefAgeMs ?? 15_000n;
  const maxStaleGraceS = cfg.maxStaleGraceS ?? 60n;
  const maxConfidenceBp = cfg.maxConfidenceBp ?? 50n;

  const opportunityId = reqId("opportunityId", input.opportunityId);
  const chain = reqId("chain", input.chain).toLowerCase();
  const asset = reqId("asset", input.asset);
  const deviationThresholdBp = reqPos("deviationThresholdBp", input.deviationThresholdBp, BPS);
  const heartbeatS = reqPos("heartbeatS", input.heartbeatS, 86_400n * 30n);
  const preStageLeadS = reqBig("preStageLeadS", input.preStageLeadS ?? 30n, { min: 0n, max: heartbeatS });
  const nowS = reqPos("nowS", input.nowS);
  const nowMs = input.nowMs !== undefined ? reqPos("nowMs", input.nowMs) : nowS * 1000n;

  const base = {
    scanner: SCANNER_NAME,
    opportunityId,
    chain,
    chainId: input.chainId ?? null,
    asset,
    oracleProvider: String(input.oracleProvider || input.oracle?.oracleKind || "chainlink").toLowerCase(),
    refSource: String(input.refSource || "hyperliquid_allmids"),
    action: ACTION_SKIP,
    executable: false,
    imminentPush: false,
    triggerReason: TRIGGER_NONE,
    pushDirection: "FLAT",
    skipReason: null,
    zeroCapitalRequired: true,
    dryRun: true,
    broadcast: BROADCAST_CAPABLE,
  };

  // 1. Fail-closed validation on off-chain reference mid price & freshness
  if (typeof input.refMidWad !== "bigint" || input.refMidWad <= 0n) {
    return { ...base, skipReason: "NON_POSITIVE_REFERENCE_PRICE" };
  }
  if (input.refTimestampMs !== undefined) {
    if (typeof input.refTimestampMs !== "bigint") {
      return { ...base, skipReason: "MALFORMED_REFERENCE_TIMESTAMP" };
    }
    const refFresh = freshnessSkip(input.refTimestampMs, nowMs, maxRefAgeMs);
    if (refFresh) return { ...base, skipReason: `REF_${refFresh}` };
  }

  // 2. Fail-closed validation on on-chain oracle reading
  const maxOracleAgeS = input.maxOracleAgeS !== undefined ? reqPos("maxOracleAgeS", input.maxOracleAgeS) : null;
  const norm = normalizeOnChainOracle(input.oracle, {
    nowS,
    heartbeatS,
    maxStaleGraceS,
    maxOracleAgeS,
    maxConfidenceBp,
  });
  if (!norm.ok) {
    return {
      ...base,
      onChainPriceWad: norm.priceWad ?? 0n,
      refMidWad: input.refMidWad,
      oracleAgeS: norm.ageS ?? null,
      skipReason: norm.skipReason,
    };
  }

  // A reference that carries its publisher's time (Pyth Hermes) is judged against BLOCK time, never the PC clock:
  //   - more than maxHeadAgeMs past the block time: a live head is at most that old, so no real publish is later;
  //   - older than the block time by more than maxRefAgeMs (+1 s resolution): stale;
  //   - at or before the on-chain oracle's own update: the reference is not the newer side, so the "lag" is ours.
  //     EQUAL seconds refuses: both stamps have 1 s resolution, so equal cannot prove the reference is newer.
  if (typeof input.refPublishTimeS === "bigint") {
    const refSkip = input.refPublishTimeS > nowS + (cfg.maxHeadAgeMs ?? 30_000n) / 1_000n
      ? "REF_PUBLISH_AHEAD_OF_BLOCK"
      : (nowS - input.refPublishTimeS) * 1_000n > maxRefAgeMs + 1_000n
        ? "REF_STALE_VS_BLOCK"
        : input.refPublishTimeS <= norm.updatedAtS ? "REF_OLDER_THAN_ORACLE" : null;
    if (refSkip) return { ...base, onChainPriceWad: norm.priceWad, refMidWad: input.refMidWad, oracleAgeS: norm.ageS, skipReason: refSkip };
  }

  const onChainPriceWad = norm.priceWad;
  const refMidWad = input.refMidWad;
  const oracleAgeS = norm.ageS;
  const heartbeatRemainingS = heartbeatS - oracleAgeS;

  // Exact signed & absolute divergence in bps and WAD
  const priceDiffWad = refMidWad - onChainPriceWad;
  const absPriceDiffWad = absBig(priceDiffWad);
  const divergenceBp = (priceDiffWad * BPS) / onChainPriceWad;
  const absDivergenceBp = absBig(divergenceBp);
  const pushDirection = priceDiffWad > 0n ? "UP" : priceDiffWad < 0n ? "DOWN" : "FLAT";

  const deviationTriggered = absDivergenceBp >= deviationThresholdBp;
  const heartbeatTriggered = oracleAgeS >= heartbeatS - preStageLeadS;
  const imminentPush = deviationTriggered || heartbeatTriggered;

  let triggerReason = TRIGGER_NONE;
  if (deviationTriggered && heartbeatTriggered) triggerReason = TRIGGER_BOTH;
  else if (deviationTriggered) triggerReason = TRIGGER_DEVIATION;
  else if (heartbeatTriggered) triggerReason = TRIGGER_HEARTBEAT;

  const telemetry = {
    ...base,
    onChainPriceWad,
    refMidWad,
    divergenceBp,
    absDivergenceBp,
    deviationThresholdBp,
    oracleUpdatedAtS: norm.updatedAtS,
    oracleAgeS,
    heartbeatS,
    preStageLeadS,
    heartbeatRemainingS,
    deviationTriggered,
    heartbeatTriggered,
    imminentPush,
    triggerReason,
    pushDirection,
  };

  // 3. Evaluate pre-staged zero-capital bundle economics
  const strategyKind = input.candidatePosition ? BUNDLE_LIQUIDATION_BACKRUN : BUNDLE_PMM_BACKRUN;

  if (strategyKind === BUNDLE_LIQUIDATION_BACKRUN) {
    const pos = input.candidatePosition;
    const collateralQtyWad = reqPos("candidatePosition.collateralQtyWad", pos.collateralQtyWad);
    const debtUsdMicro = reqPos("candidatePosition.debtUsdMicro", pos.debtUsdMicro);
    const lltvWad = reqPos("candidatePosition.lltvWad", pos.lltvWad, WAD);
    const liquidationBonusBps = reqBps("candidatePosition.liquidationBonusBps", pos.liquidationBonusBps);
    const closeFactorWad = reqPos("candidatePosition.closeFactorWad", pos.closeFactorWad ?? WAD, WAD);
    const flashLoanFeeBps = reqBps("candidatePosition.flashLoanFeeBps", pos.flashLoanFeeBps ?? 0n);
    const dexSwapFeeBps = reqBps("candidatePosition.dexSwapFeeBps", pos.dexSwapFeeBps ?? 5n);
    const dexSlippageBps = reqBps("candidatePosition.dexSlippageBps", pos.dexSlippageBps ?? 15n);
    const priorityBidShareBps = reqBps("candidatePosition.priorityBidShareBps", pos.priorityBidShareBps ?? 3000n, { max: 5000n });
    const gasCostUsdMicro = reqBig("candidatePosition.gasCostUsdMicro", pos.gasCostUsdMicro ?? 0n);
    const maxFlashLoanUsdMicro = reqBig("candidatePosition.maxFlashLoanUsdMicro", pos.maxFlashLoanUsdMicro ?? 500_000n * USD_MICRO);

    const currentCollUsdMicro = mulDivFloor(collateralQtyWad, onChainPriceWad, PRICE_USD_SCALE);
    const projectedCollUsdMicro = mulDivFloor(collateralQtyWad, refMidWad, PRICE_USD_SCALE);
    const currentHfWad = mulDivFloor(currentCollUsdMicro, lltvWad, debtUsdMicro);
    const projectedHfWad = mulDivFloor(projectedCollUsdMicro, lltvWad, debtUsdMicro);
    const alreadyLiquidatable = currentHfWad < WAD;
    const oevUnlock = !alreadyLiquidatable && projectedHfWad < WAD;

    const liqBase = {
      ...telemetry,
      bundleKind: BUNDLE_LIQUIDATION_BACKRUN,
      lendingProtocol: String(pos.lendingProtocol || "morpho_blue"),
      positionId: pos.positionId ? reqId("candidatePosition.positionId", pos.positionId) : `${opportunityId}-pos`,
      currentHealthFactorWad: currentHfWad,
      projectedHealthFactorWad: projectedHfWad,
      alreadyLiquidatable,
      oevUnlock,
    };

    if (!imminentPush && !alreadyLiquidatable) {
      return { ...liqBase, skipReason: "NO_IMMINENT_ORACLE_PUSH" };
    }
    if (projectedHfWad >= WAD) {
      return { ...liqBase, skipReason: "POSITION_HEALTHY_POST_PUSH" };
    }
    if (maxFlashLoanUsdMicro <= 0n) {
      return { ...liqBase, skipReason: "ZERO_FLASH_LOAN_CAPACITY" };
    }

    const maxRepayClose = mulDivFloor(debtUsdMicro, closeFactorWad, WAD);
    const maxRepayColl = mulDivFloor(projectedCollUsdMicro, BPS, BPS + liquidationBonusBps);
    const repayUsdMicro = minBig(maxRepayClose, maxRepayColl, maxFlashLoanUsdMicro);
    if (repayUsdMicro <= 0n) {
      return { ...liqBase, skipReason: "ZERO_REPAY_SIZE" };
    }

    const grossBonusUsdMicro = mulDivFloor(repayUsdMicro, liquidationBonusBps, BPS);
    const seizedUsdMicro = repayUsdMicro + grossBonusUsdMicro;
    const flashFeeUsdMicro = mulDivCeil(repayUsdMicro, flashLoanFeeBps, BPS);
    const dexCostUsdMicro = mulDivCeil(seizedUsdMicro, dexSwapFeeBps + dexSlippageBps, BPS);
    const preBidCostUsdMicro = flashFeeUsdMicro + dexCostUsdMicro + gasCostUsdMicro;
    const preBidNetUsdMicro = grossBonusUsdMicro - preBidCostUsdMicro;
    const priorityBidUsdMicro = preBidNetUsdMicro > 0n ? mulDivCeil(preBidNetUsdMicro, priorityBidShareBps, BPS) : 0n;
    const totalCostUsdMicro = preBidCostUsdMicro + priorityBidUsdMicro;
    const netProfitUsdMicro = grossBonusUsdMicro - totalCostUsdMicro;
    const netMarginBps = (netProfitUsdMicro * BPS) / repayUsdMicro;

    let skipReason = null;
    if (netProfitUsdMicro <= 0n) skipReason = "NON_POSITIVE_NET_PROFIT";
    else if (netProfitUsdMicro < minNetProfitUsdMicro) skipReason = "BELOW_MIN_NET_PROFIT_HURDLE";

    const executable = skipReason === null;
    return {
      ...liqBase,
      action: executable ? ACTION_PRESTAGE : ACTION_SKIP,
      executable,
      skipReason,
      repayUsdMicro: executable ? repayUsdMicro : 0n,
      grossProfitUsdMicro: grossBonusUsdMicro,
      flashFeeUsdMicro,
      dexCostUsdMicro,
      gasCostUsdMicro,
      priorityBidUsdMicro,
      totalCostUsdMicro,
      netProfitUsdMicro,
      netMarginBps,
    };
  }

  // PMM / Oracle-backrun bundle
  const pmm = input.pmmOpportunity || {};
  const pmmMaxFillUsdMicro = reqBig("pmmOpportunity.maxFillUsdMicro", pmm.maxFillUsdMicro ?? 100_000n * USD_MICRO);
  const maxFlashLoanUsdMicro = reqBig("pmmOpportunity.maxFlashLoanUsdMicro", pmm.maxFlashLoanUsdMicro ?? 250_000n * USD_MICRO);
  const flashLoanFeeBps = reqBps("pmmOpportunity.flashLoanFeeBps", pmm.flashLoanFeeBps ?? 0n);
  const dexSwapFeeBps = reqBps("pmmOpportunity.dexSwapFeeBps", pmm.dexSwapFeeBps ?? 5n);
  const dexSlippageBps = reqBps("pmmOpportunity.dexSlippageBps", pmm.dexSlippageBps ?? 5n);
  const gasCostUsdMicro = reqBig("pmmOpportunity.gasCostUsdMicro", pmm.gasCostUsdMicro ?? 0n);

  const pmmBase = {
    ...telemetry,
    bundleKind: BUNDLE_PMM_BACKRUN,
    venue: String(pmm.venue || "pmm_oracle_pool"),
  };

  if (!imminentPush) {
    return { ...pmmBase, skipReason: "NO_IMMINENT_ORACLE_PUSH" };
  }
  if (absPriceDiffWad === 0n) {
    return { ...pmmBase, skipReason: "ZERO_ORACLE_DIVERGENCE" };
  }
  const notionalUsdMicro = minBig(pmmMaxFillUsdMicro, maxFlashLoanUsdMicro);
  if (notionalUsdMicro <= 0n) {
    return { ...pmmBase, skipReason: "ZERO_FILL_CAPACITY" };
  }

  const grossProfitUsdMicro = mulDivFloor(notionalUsdMicro, absPriceDiffWad, onChainPriceWad);
  const flashFeeUsdMicro = mulDivCeil(notionalUsdMicro, flashLoanFeeBps, BPS);
  const dexCostUsdMicro = mulDivCeil(notionalUsdMicro, dexSwapFeeBps + dexSlippageBps, BPS);
  const totalCostUsdMicro = flashFeeUsdMicro + dexCostUsdMicro + gasCostUsdMicro;
  const netProfitUsdMicro = grossProfitUsdMicro - totalCostUsdMicro;
  const netMarginBps = (netProfitUsdMicro * BPS) / notionalUsdMicro;

  let skipReason = null;
  if (netProfitUsdMicro <= 0n) skipReason = "NON_POSITIVE_NET_PROFIT";
  else if (netProfitUsdMicro < minNetProfitUsdMicro) skipReason = "BELOW_MIN_NET_PROFIT_HURDLE";

  const executable = skipReason === null;
  return {
    ...pmmBase,
    action: executable ? ACTION_PRESTAGE : ACTION_SKIP,
    executable,
    skipReason,
    notionalUsdMicro: executable ? notionalUsdMicro : 0n,
    grossProfitUsdMicro,
    flashFeeUsdMicro,
    dexCostUsdMicro,
    gasCostUsdMicro,
    totalCostUsdMicro,
    netProfitUsdMicro,
    netMarginBps,
  };
}

export function buildPreStagePlan(result) {
  return {
    kind: "ORACLE_LAG_PRESTAGE_PLAN",
    scanner: SCANNER_NAME,
    opportunityId: result.opportunityId,
    chain: result.chain,
    chainId: result.chainId ?? null,
    asset: result.asset,
    bundleKind: result.bundleKind,
    triggerReason: result.triggerReason,
    pushDirection: result.pushDirection,
    divergenceBp: result.divergenceBp,
    heartbeatRemainingS: result.heartbeatRemainingS,
    netProfitUsdMicro: result.netProfitUsdMicro,
    grossProfitUsdMicro: result.grossProfitUsdMicro,
    totalCostUsdMicro: result.totalCostUsdMicro,
    level: result.deviationTriggered ? "IMMINENT_DEVIATION" : "IMMINENT_HEARTBEAT",
    dryRun: true,
    broadcast: BROADCAST_CAPABLE,
    steps:
      result.bundleKind === BUNDLE_LIQUIDATION_BACKRUN
        ? [
            `pre-stage 0bp flash borrow (${result.repayUsdMicro} usdMicro)`,
            `backrun ${result.oracleProvider} push -> liquidate ${result.positionId} on ${result.lendingProtocol}`,
            "unwind seized collateral on DEX & repay flash loan atomically",
          ]
        : [
            `pre-stage 0bp flash borrow (${result.notionalUsdMicro} usdMicro)`,
            `backrun ${result.oracleProvider} push (${result.pushDirection} ${result.divergenceBp} bp) on ${result.venue}`,
            "hedge/unwind on liquid spot venue & repay flash loan atomically",
          ],
  };
}

function parseOptionalJsonObject(name, raw) {
  if (!raw || !String(raw).trim()) return {};
  let parsed;
  try {
    parsed = JSON.parse(String(raw));
  } catch {
    throw new SafetyError("BAD_CONFIG", `${name} must be valid JSON object`);
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new SafetyError("BAD_CONFIG", `${name} must be a JSON object`);
  }
  return parsed;
}

/** The opportunity id of each feeds-file row (the scan and the evidence supplier derive it the same way). */
export const oracleLagFeedIds = (feeds, chainName) => feeds.map((f, idx) => f.opportunityId || `oracle-${chainName}-${String(f.asset || "").toLowerCase()}-${idx}`);

/**
 * Head-liveness witnesses a reference stream holds: the stream's own `trustedTimes()` (the Hermes adapter: fresh,
 * post-connect-snapshot publish times only), else none. A stream without publisher times (allMids, CEX tickers)
 * contributes nothing, and then no scanner can prove its head live (HEAD_LIVENESS_UNPROVEN).
 */
export function trustedTimesOf(refStream, { nowMs, maxAgeMs = 15_000n } = {}) {
  if (!refStream || typeof refStream.trustedTimes !== "function") return [];
  const out = refStream.trustedTimes({ nowMs, maxAgeMs });
  return Array.isArray(out) ? out : [];
}

export function oracleLagConfigFromEnv(env = process.env) {
  const enabled = parseFlag01("ORACLE_LAG_ENABLED", env.ORACLE_LAG_ENABLED, true);
  const rpcUrls = splitList(env.ORACLE_LAG_RPC_URLS || env.ORACLE_REBASE_RPC_URLS);
  const chainId = reqInt("ORACLE_LAG_CHAIN_ID", Number(env.ORACLE_LAG_CHAIN_ID || 1), { min: 1 });
  const wsUrl = env.ORACLE_LAG_WS_URL ? validateWsUrl(env.ORACLE_LAG_WS_URL).url : "";
  const wsProtocol = String(env.ORACLE_LAG_WS_PROTOCOL || "hyperliquid_allmids").trim().toLowerCase();
  if (!SUPPORTED_WS_REF_PROTOCOLS.has(wsProtocol)) {
    throw new SafetyError("BAD_CONFIG", `ORACLE_LAG_WS_PROTOCOL must be one of ${[...SUPPORTED_WS_REF_PROTOCOLS].join(", ")}`);
  }
  const wsPriceIds = parseOptionalJsonObject("ORACLE_LAG_WS_PRICE_IDS_JSON", env.ORACLE_LAG_WS_PRICE_IDS_JSON);
  // W70: symbols resolved through PYTH_MAINNET_FEED_IDS join the explicit map and pass the same checks below
  for (const sym of splitList(env.ORACLE_LAG_WS_PRICE_SYMBOLS)) {
    const id = Object.hasOwn(PYTH_MAINNET_FEED_IDS, sym.toUpperCase()) ? PYTH_MAINNET_FEED_IDS[sym.toUpperCase()] : null;
    if (!id) throw new SafetyError("BAD_CONFIG", `ORACLE_LAG_WS_PRICE_SYMBOLS: no built-in Pyth id for ${sym.slice(0, 24)}; give it in ORACLE_LAG_WS_PRICE_IDS_JSON`);
    if (Object.keys(wsPriceIds).some((k) => normalizePriceIdKey(k) === id)) throw new SafetyError("BAD_CONFIG", `ORACLE_LAG_WS_PRICE_IDS_JSON lists price id 0x${id.slice(0, 8)}... more than once`);
    wsPriceIds[id] = sym.toUpperCase();
  }
  const seenIds = new Set();
  const seenSyms = new Set();
  for (const [id, sym] of Object.entries(wsPriceIds)) {
    if (!PYTH_PRICE_ID_RE.test(id.trim()) || typeof sym !== "string" || !/^[A-Za-z0-9._-]{1,24}$/.test(sym.trim())) {
      throw new SafetyError("BAD_CONFIG", "ORACLE_LAG_WS_PRICE_IDS_JSON entries must be \"0x<64 hex price id>\": \"SYMBOL\"");
    }
    // One feed per symbol and one symbol per feed: two feeds behind one symbol would share one cached quote, and two
    // spellings of one id (with and without 0x, any case) are one feed.
    const idKey = normalizePriceIdKey(id);
    const symKey = sym.trim().toUpperCase();
    if (seenIds.has(idKey)) throw new SafetyError("BAD_CONFIG", `ORACLE_LAG_WS_PRICE_IDS_JSON lists price id 0x${idKey.slice(0, 8)}... more than once`);
    if (seenSyms.has(symKey)) throw new SafetyError("BAD_CONFIG", `ORACLE_LAG_WS_PRICE_IDS_JSON maps more than one price id to symbol ${symKey}`);
    seenIds.add(idKey);
    seenSyms.add(symKey);
  }
  // Pyth Hermes is refused unless complete: no silent downgrade to the HTTP / file fallback, no stream that subscribes to nothing.
  if (wsProtocol === "pyth_hermes" && enabled) {
    if (!wsUrl) throw new SafetyError("BAD_CONFIG", "ORACLE_LAG_WS_PROTOCOL=pyth_hermes needs ORACLE_LAG_WS_URL (the Hermes wss:// endpoint, with its key in the path if the provider issues one)");
    if (Object.keys(wsPriceIds).length === 0) throw new SafetyError("BAD_CONFIG", "ORACLE_LAG_WS_PROTOCOL=pyth_hermes needs ORACLE_LAG_WS_PRICE_IDS_JSON ({\"0x<price id>\": \"SYMBOL\"}) or ORACLE_LAG_WS_PRICE_SYMBOLS");
  }
  return {
    enabled,
    rpcUrls,
    chainId,
    chainName: scannerChainName("ORACLE_LAG_CHAIN_NAME", env.ORACLE_LAG_CHAIN_NAME, chainId),
    feedsFile: env.ORACLE_LAG_FEEDS_FILE || "",
    refQuotesFile: env.ORACLE_LAG_REF_QUOTES_FILE || "",
    hlInfoUrl: env.ORACLE_LAG_HL_INFO_URL || "",
    wsUrl,
    wsProtocol,
    wsPriceIds,
    rpcConcurrency: reqInt("ORACLE_LAG_RPC_CONCURRENCY", Number(env.ORACLE_LAG_RPC_CONCURRENCY || 4), { min: 1, max: 16 }),
    rpcBatchSize: reqInt("ORACLE_LAG_RPC_BATCH_SIZE", Number(env.ORACLE_LAG_RPC_BATCH_SIZE || 32), { min: 1, max: 200 }),
    minNetProfitUsdMicro: parseDecimalToScaled("ORACLE_LAG_MIN_NET_PROFIT_USD", env.ORACLE_LAG_MIN_NET_PROFIT_USD || "5", 6),
    maxRefAgeMs: BigInt(reqInt("ORACLE_LAG_MAX_REF_AGE_MS", Number(env.ORACLE_LAG_MAX_REF_AGE_MS || 15_000), { min: 100 })),
    maxStaleGraceS: BigInt(reqInt("ORACLE_LAG_MAX_STALE_GRACE_S", Number(env.ORACLE_LAG_MAX_STALE_GRACE_S || 60), { min: 0 })),
    maxHeadAgeMs: BigInt(reqInt("ORACLE_LAG_MAX_HEAD_AGE_MS", Number(env.ORACLE_LAG_MAX_HEAD_AGE_MS || 30_000), { min: 100 })),
  };
}

export function sampleOracleLagInputs(nowMs) {
  const nowS = BigInt(Math.floor(nowMs / 1000));
  const nowBigMs = BigInt(nowMs);
  return [
    // 1. Chainlink ETH/USD deviation-threshold breach (-65 bp vs 50 bp threshold) unlocking Morpho liquidation
    {
      opportunityId: "oracle-eth-chainlink-liq-01",
      chain: "ethereum",
      asset: "ETH",
      oracleProvider: "chainlink",
      refSource: "hyperliquid_allmids",
      refMidWad: 3_179_200_000_000_000_000_000n, // $3,179.20
      refTimestampMs: nowBigMs - 400n,
      deviationThresholdBp: 50n,
      heartbeatS: 3600n,
      preStageLeadS: 30n,
      nowS,
      nowMs: nowBigMs,
      oracle: {
        oracleKind: "chainlink",
        roundId: 110680464442257320001n,
        answeredInRound: 110680464442257320001n,
        answer: 320_000_000_000n, // $3,200.00 (8 decimals)
        decimals: 8,
        updatedAtS: nowS - 420n,
      },
      candidatePosition: {
        positionId: "morpho-eth-usdc-borrower-01",
        lendingProtocol: "morpho_blue",
        collateralQtyWad: 40n * WAD, // 40 ETH
        debtUsdMicro: 110_000n * USD_MICRO, // $110k debt
        lltvWad: 860_000_000_000_000_000n, // 86% LLTV (HF at $3200 = 1.0007, at $3179.20 = 0.9942 -> OEV unlock!)
        liquidationBonusBps: 450n,
        closeFactorWad: WAD,
        flashLoanFeeBps: 0n,
        dexSwapFeeBps: 5n,
        dexSlippageBps: 15n,
        priorityBidShareBps: 3000n,
        gasCostUsdMicro: 12n * USD_MICRO,
        maxFlashLoanUsdMicro: 500_000n * USD_MICRO,
      },
    },
    // 2. RedStone HYPE/USD heartbeat countdown (10s left before 180s heartbeat) with +35 bp divergence -> PMM backrun
    {
      opportunityId: "oracle-hyperevm-hype-hb-02",
      chain: "hyperevm",
      asset: "HYPE",
      oracleProvider: "redstone",
      refSource: "hyperliquid_allmids",
      refMidWad: 28_600_000_000_000_000_000n, // $28.60 (+35 bp vs $28.50)
      refTimestampMs: nowBigMs - 250n,
      deviationThresholdBp: 50n,
      heartbeatS: 180n,
      preStageLeadS: 20n,
      nowS,
      nowMs: nowBigMs,
      oracle: {
        oracleKind: "redstone",
        roundId: 90012n,
        answeredInRound: 90012n,
        answer: 2_850_000_000n, // $28.50 (8 decimals)
        decimals: 8,
        updatedAtS: nowS - 170n, // 10s until heartbeat!
      },
      pmmOpportunity: {
        venue: "hyperevm_pmm_backrun",
        maxFillUsdMicro: 80_000n * USD_MICRO,
        maxFlashLoanUsdMicro: 250_000n * USD_MICRO,
        flashLoanFeeBps: 0n,
        dexSwapFeeBps: 5n,
        dexSlippageBps: 8n,
        gasCostUsdMicro: 50_000n, // $0.05
      },
    },
    // 3. Calm BTC/USD feed (10 bp divergence < 50 bp threshold, 2000s until heartbeat) -> skipped cleanly
    {
      opportunityId: "oracle-arb-btc-calm-03",
      chain: "arbitrum",
      asset: "BTC",
      oracleProvider: "chainlink",
      refSource: "hyperliquid_allmids",
      refMidWad: 95_095_000_000_000_000_000_000n, // $95,095 (+10 bp)
      refTimestampMs: nowBigMs - 300n,
      deviationThresholdBp: 50n,
      heartbeatS: 3600n,
      preStageLeadS: 30n,
      nowS,
      nowMs: nowBigMs,
      oracle: {
        oracleKind: "chainlink",
        roundId: 50001n,
        answeredInRound: 50001n,
        answer: 9_500_000_000_000n, // $95,000
        decimals: 8,
        updatedAtS: nowS - 1600n,
      },
      pmmOpportunity: {
        venue: "arb_pmm",
        maxFillUsdMicro: 50_000n * USD_MICRO,
        gasCostUsdMicro: 500_000n,
      },
    },
  ];
}

async function fetchRefMids({ cfg, fetchImpl, nowMs }) {
  if (cfg.refQuotesFile) {
    const raw = readJsonFile("ORACLE_LAG_REF_QUOTES_FILE", cfg.refQuotesFile);
    if (!raw || typeof raw !== "object" || !raw.mids || typeof raw.mids !== "object") {
      throw new SafetyError("INPUT_FILE_INVALID", "ref quotes file requires { generatedAtMs, mids }");
    }
    const tsMs = BigInt(reqInt("refQuotes.generatedAtMs", raw.generatedAtMs, { min: 1 }));
    const mids = {};
    for (const [sym, px] of Object.entries(raw.mids)) {
      mids[sym.toUpperCase()] = { priceWad: parseDecimalToScaled(`mids.${sym}`, px, 18), timestampMs: tsMs };
    }
    return { source: "ref_quotes_file", mids };
  }
  if (cfg.hlInfoUrl) {
    const raw = await fetchPublicJson(cfg.hlInfoUrl, { method: "POST", body: { type: "allMids" }, fetchImpl });
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
      throw new SafetyError("FEED_MALFORMED", "Hyperliquid allMids response must be an object");
    }
    const tsMs = BigInt(nowMs);
    const mids = {};
    for (const [sym, px] of Object.entries(raw)) {
      if (typeof px !== "string" || !/^\d+(\.\d+)?$/.test(px)) continue;
      try {
        mids[sym.toUpperCase()] = { priceWad: parseDecimalToScaled(`allMids.${sym}`, px, 18), timestampMs: tsMs };
      } catch {
        /* ignore overly precise / malformed exotic tickers */
      }
    }
    return { source: "hyperliquid_allmids", mids };
  }
  return null;
}

export async function scanOracleLag({
  cfg,
  rpc,
  refStream = null,
  decimalsCache = null,
  fetchImpl = globalThis.fetch,
  nowMs = Date.now(),
  sample = false,
  clockMs = () => Date.now(),
  headLiveness = null,
} = {}) {
  if (!cfg.enabled) {
    return { scanner: SCANNER_NAME, status: "DISABLED", results: [], plans: [], summary: {} };
  }
  if (sample) {
    const inputs = sampleOracleLagInputs(nowMs);
    const results = inputs.map((inp) => evaluateOracleLagOpportunity({ ...inp, chainId: CHAIN_IDS_BY_NAME[inp.chain] ?? null }, cfg));
    const plans = results.filter((r) => r.executable).map(buildPreStagePlan);
    return {
      scanner: SCANNER_NAME,
      status: "OK",
      results,
      plans,
      summary: {
        mode: "offline_sample",
        feedsEvaluated: results.length,
        imminentCount: results.filter((r) => r.imminentPush).length,
        preStagedCount: plans.length,
      },
    };
  }
  if (!rpc || !cfg.feedsFile) {
    return { scanner: SCANNER_NAME, status: "UNCONFIGURED", results: [], plans: [], summary: {} };
  }

  try {
    const feeds = readJsonFile("ORACLE_LAG_FEEDS_FILE", cfg.feedsFile);
    if (!Array.isArray(feeds) || !feeds.length) {
      throw new SafetyError("INPUT_FILE_INVALID", "feeds file must be a non-empty JSON array");
    }

    const wsData =
      refStream && typeof refStream.getFreshMids === "function"
        ? refStream.getFreshMids({ nowMs, maxAgeMs: cfg.maxRefAgeMs ?? 15_000n })
        : null;
    const wsMids = wsData?.mids ?? {};
    const neededAssets = new Set(feeds.map((f) => String(f.asset || "").toUpperCase()).filter(Boolean));
    const wsCoversAll = neededAssets.size > 0 && [...neededAssets].every((sym) => Boolean(wsMids[sym]));
    const hasHttpOrFileFallback = Boolean(cfg.refQuotesFile || cfg.hlInfoUrl);

    if (!wsCoversAll && !hasHttpOrFileFallback && Object.keys(wsMids).length === 0) {
      return {
        scanner: SCANNER_NAME,
        status: "UNCONFIGURED",
        results: [],
        plans: [],
        summary: {
          detail:
            "no reference mid feed configured (set ORACLE_LAG_WS_URL, ORACLE_LAG_HL_INFO_URL, or ORACLE_LAG_REF_QUOTES_FILE)",
        },
      };
    }

    const calls = [];
    const callMeta = [];
    // decimals: absent -> read on chain (null); stated -> must be a plain integer. null / "8" / 8.5 are never coerced:
    // NaN stays on the row and the feed is refused INVALID_ORACLE_DECIMALS.
    const perFeed = feeds.map((f) => ({
      decimals: f.decimals === undefined ? null : typeof f.decimals === "number" && Number.isSafeInteger(f.decimals) ? f.decimals : Number.NaN,
      oracle: null,
      error: null,
    }));

    for (let idx = 0; idx < feeds.length; idx++) {
      const f = feeds[idx];
      const kind = String(f.oracleKind || "chainlink").toLowerCase();
      const addr = reqAddress(`feeds[${idx}].feedAddress`, f.feedAddress);
      if (kind === "pyth") {
        const priceId = reqBytes32(`feeds[${idx}].priceId`, f.priceId);
        calls.push({ target: addr, fn: FN_PYTH_GET_PRICE_UNSAFE, args: [priceId] });
        callMeta.push({ idx, role: "pyth", addr });
      } else {
        calls.push({ target: addr, fn: FN_LATEST_ROUND_DATA, args: [] });
        callMeta.push({ idx, role: "round", addr });
        if (perFeed[idx].decimals === null) {
          const decCacheKey = `${cfg.chainId}:${addr}`;
          const cachedDec = decimalsCache instanceof Map ? decimalsCache.get(decCacheKey) : undefined;
          if (cachedDec !== undefined) {
            perFeed[idx].decimals = cachedDec;
          } else {
            calls.push({ target: addr, fn: FN_DECIMALS, args: [] });
            callMeta.push({ idx, role: "decimals", addr, decCacheKey });
          }
        }
      }
    }

    // Execute chunked Multicall3 oracle reads concurrently with bounded concurrency!
    const batchSize = Math.max(1, Number(cfg.rpcBatchSize || 32));
    const concurrency = Math.max(1, Number(cfg.rpcConcurrency || 4));
    const chunks = [];
    for (let start = 0; start < calls.length; start += batchSize) {
      chunks.push(calls.slice(start, start + batchSize));
    }
    // The chain read (verified chain id, head, oracle reads pinned to that head) and the fallback reference request do
    // not depend on each other: they run CONCURRENTLY. One chunk: head + reads in one aggregate3 on the fast-path chains,
    // else head then the reads pinned to it. More chunks: head first, every chunk pinned to it.
    const readChunks = async () => {
      const head = await getHead(rpc);
      const blockTag = `0x${head.number.toString(16)}`;
      return { head, replies: (await mapWithConcurrency(chunks, concurrency, (chunk) => callMany(rpc, chunk, { blockTag }))).flat() };
    };
    const [fallbackRefData, chainRead] = await Promise.all([
      !wsCoversAll && hasHttpOrFileFallback ? fetchRefMids({ cfg, fetchImpl, nowMs }) : null,
      // A head that is not provably live is OUR lagging read: a "lagging oracle" seen at it is not an edge (throws).
      readAtLiveHead(rpc, calls, {
        chainId: cfg.chainId, nowMs, maxHeadAgeMs: cfg.maxHeadAgeMs ?? 30_000n, headLiveness,
        trustedTimes: trustedTimesOf(refStream, { nowMs, maxAgeMs: cfg.maxRefAgeMs ?? 15_000n }), read: chunks.length <= 1 ? null : readChunks,
      }),
    ]);
    const { head, replies, chainId } = chainRead;
    const chainName = chainNameForId(chainId);
    const oracleReceiptMs = Math.floor(clockMs()); // W62 B16: PC receipt of the on-chain reads (never subtracted from chain time)

    const mergedMids = {};
    let wsRefHits = 0;
    let fallbackRefHits = 0;
    if (fallbackRefData?.mids) {
      for (const [sym, entry] of Object.entries(fallbackRefData.mids)) {
        mergedMids[sym] = { ...entry, source: fallbackRefData.source };
      }
    }
    for (const [sym, entry] of Object.entries(wsMids)) {
      mergedMids[sym] = { ...entry, source: wsData.source };
    }
    for (const sym of neededAssets) {
      if (wsMids[sym]) wsRefHits++;
      else if (fallbackRefData?.mids?.[sym]) fallbackRefHits++;
    }
    const primaryRefSource =
      wsRefHits > 0 && fallbackRefHits > 0
        ? `${wsData.source}+${fallbackRefData.source}`
        : wsRefHits > 0
          ? wsData.source
          : fallbackRefData?.source ?? wsData?.source ?? "none";

    for (let i = 0; i < replies.length; i++) {
      const { idx, role, decCacheKey } = callMeta[i];
      const rep = replies[i];
      if (!rep.ok) {
        perFeed[idx].error = rep.error;
        continue;
      }
      if (role === "decimals") {
        const decVal = Number(rep.value[0]);
        perFeed[idx].decimals = decVal;
        if (decimalsCache instanceof Map && decCacheKey) decimalsCache.set(decCacheKey, decVal);
      } else if (role === "round") {
        const [roundId, answer, _startedAt, updatedAtS, answeredInRound] = rep.value;
        perFeed[idx].oracle = { oracleKind: String(feeds[idx].oracleKind || "chainlink").toLowerCase(), roundId, answer, updatedAtS, answeredInRound };
      } else if (role === "pyth") {
        const [[price, conf, expo, publishTimeS]] = rep.value;
        perFeed[idx].oracle = { oracleKind: "pyth", price, conf, expo: Number(expo), publishTimeS };
      }
    }

    const nowBigMs = BigInt(nowMs);
    const ids = oracleLagFeedIds(feeds, chainName);
    assertUniqueOpportunityIds(ids, "feeds file");
    const results = feeds.map((f, idx) => {
      const assetKey = String(f.asset || "").toUpperCase();
      const refEntry = mergedMids[assetKey];
      const pf = perFeed[idx];
      // A row that claims another chain than the one this RPC was verified to be is refused: it is never relabelled.
      const chainSkip = rowChainSkip(f, chainId);
      if (chainSkip) {
        return { scanner: SCANNER_NAME, opportunityId: reqId("opportunityId", ids[idx]), chain: chainName, chainId, asset: f.asset, action: ACTION_SKIP, executable: false, imminentPush: false, skipReason: chainSkip, dryRun: true, broadcast: BROADCAST_CAPABLE };
      }
      const oracle = pf.oracle
        ? pf.oracle.oracleKind === "pyth"
          ? pf.oracle
          : { ...pf.oracle, decimals: pf.decimals } // a failed decimals() read stays null -> INVALID_ORACLE_DECIMALS
        : null;
      return evaluateOracleLagOpportunity(
        {
          opportunityId: ids[idx],
          chain: chainName,
          chainId,
          asset: f.asset,
          oracleProvider: f.oracleKind || "chainlink",
          refSource: refEntry?.source ?? primaryRefSource,
          refMidWad: refEntry ? refEntry.priceWad : 0n,
          refTimestampMs: refEntry ? refEntry.timestampMs : undefined,
          refPublishTimeS: refEntry?.publishTimeS,
          deviationThresholdBp: BigInt(f.deviationThresholdBp ?? 50),
          heartbeatS: BigInt(f.heartbeatS ?? 3600),
          preStageLeadS: BigInt(f.preStageLeadS ?? 30),
          nowS: head.timestampS,
          nowMs: nowBigMs,
          oracle,
          pmmOpportunity: f.pmmOpportunity
            ? {
                venue: f.pmmOpportunity.venue,
                maxFillUsdMicro: parseDecimalToScaled("maxFillUsd", f.pmmOpportunity.maxFillUsd ?? "50000", 6),
                maxFlashLoanUsdMicro: parseDecimalToScaled("maxFlashLoanUsd", f.pmmOpportunity.maxFlashLoanUsd ?? "250000", 6),
                flashLoanFeeBps: BigInt(f.pmmOpportunity.flashLoanFeeBps ?? 0),
                dexSwapFeeBps: BigInt(f.pmmOpportunity.dexSwapFeeBps ?? 5),
                dexSlippageBps: BigInt(f.pmmOpportunity.dexSlippageBps ?? 5),
                gasCostUsdMicro: parseDecimalToScaled("gasCostUsd", f.pmmOpportunity.gasCostUsd ?? "1", 6),
              }
            : undefined,
        },
        cfg,
      );
    });

    const plans = results.filter((r) => r.executable).map(buildPreStagePlan);
    // W62 B16 (B6): the same on-chain reads as sealed O3-field rows for Lane A. Evidence only: a fault here never
    // changes the scan's status, results or plans.
    let o3 = { rows: [], skipped: {} };
    try {
      o3 = buildO3OnchainAgeRows({ feeds, perFeed, head, receiptMs: oracleReceiptMs, chainName, chainId });
    } catch {
      o3 = { rows: [], skipped: { BUILD_FAULT: feeds.length } };
    }
    return {
      scanner: SCANNER_NAME,
      status: "OK",
      chainId, // the chain this scan's RPC was verified to be; every plan of this scan executes there or nowhere
      results,
      plans,
      o3Rows: o3.rows,
      summary: {
        headEvidence: chainRead.liveness.evidence,
        o3OnchainRows: o3.rows.length,
        o3OnchainSkipped: o3.skipped,
        blockNumber: head.number,
        blockTimestampS: head.timestampS,
        refSource: primaryRefSource,
        wsRefHits,
        fallbackRefHits,
        rpcBatches: chunks.length,
        rpcConcurrency: concurrency,
        feedsEvaluated: results.length,
        imminentCount: results.filter((r) => r.imminentPush).length,
        preStagedCount: plans.length,
      },
    };
  } catch (e) {
    return {
      scanner: SCANNER_NAME,
      status: "ERROR",
      error: e?.code || "SCAN_ERROR",
      results: [],
      plans: [],
      summary: { detail: errText(e, 180) },
    };
  }
}
