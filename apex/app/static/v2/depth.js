/* APEX Terminal — Zero-dependency HiDPI Canvas L2 Orderbook Depth & Imbalance renderer.
   CSP 'self' compliant: zero external URLs, zero network calls, zero inline scripts.
   Safe to load in headless Node VM (without DOM) for deterministic curve & math testing. */
(function (root) {
  "use strict";

  const BPS_SCALE = 10000;
  const DEFAULT_BENCHMARKS = [10000, 50000, 250000];

  /* Obsidian fallbacks for headless rendering and shells without theme tokens. */
  const THEME = {
    bg: "#07080a",
    card: "#0d0f13",
    raise: "#13161c",
    line: "#1f242e",
    edge: "#2b313e",
    text: "#f4f5f7",
    text2: "#cfd4dc",
    soft: "#9ca3b0",
    muted: "#8e96a4",
    acid: "#34d399",
    up: "#34d399",
    accent: "#ff6a2b",
    cyan: "#38e8d6",
    askLine: "#ff7080",
    down: "#ff7080",
    danger: "#ff4f5e",
    warn: "#ffcf70",
    info: "#9cc3ff",
    bidGradTop: "rgba(52, 211, 153, 0.28)",
    bidGradBottom: "rgba(52, 211, 153, 0.02)",
    askGradTop: "rgba(255, 112, 128, 0.28)",
    askGradBottom: "rgba(255, 112, 128, 0.02)",
    fontSans: '"Inter", system-ui, -apple-system, "Segoe UI", Roboto, sans-serif',
    fontMono: '"JetBrains Mono", "Cascadia Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
    fontNum: '"Archivo", "Bahnschrift", "DIN Alternate", "Inter", system-ui, sans-serif',
  };

  function isFinitePos(v) {
    return typeof v === "number" && Number.isFinite(v) && v > 0;
  }

  function toNum(v) {
    if (typeof v === "boolean" || v === null || v === undefined || v === "") return NaN;
    const n = Number(v);
    return Number.isFinite(n) ? n : NaN;
  }

  function parseLevel(item) {
    if (!item) return null;
    let pxRaw;
    let szRaw;
    if (Array.isArray(item)) {
      if (item.length < 2) return null;
      pxRaw = item[0];
      szRaw = item[1];
    } else if (typeof item === "object") {
      pxRaw = item.px !== undefined ? item.px : item.price;
      szRaw = item.sz !== undefined ? item.sz : (item.size !== undefined ? item.size : item.qty);
    } else {
      return null;
    }
    const px = toNum(pxRaw);
    const sz = toNum(szRaw);
    if (!isFinitePos(px) || !isFinitePos(sz)) return null;
    const usd = px * sz;
    if (!isFinitePos(usd)) return null;
    return [px, sz];
  }

  function sanitizeSide(levels, descending) {
    if (!Array.isArray(levels)) return [];
    const agg = new Map();
    for (let i = 0; i < levels.length; i++) {
      const parsed = parseLevel(levels[i]);
      if (!parsed) continue;
      const px = parsed[0];
      const sz = parsed[1];
      agg.set(px, (agg.get(px) || 0) + sz);
    }
    const out = [];
    agg.forEach(function (sz, px) {
      if (isFinitePos(sz)) out.push([px, sz]);
    });
    out.sort(function (a, b) {
      return descending ? b[0] - a[0] : a[0] - b[0];
    });
    return out;
  }

  function computeObi(bids, asks, depth) {
    let bSum = 0;
    let aSum = 0;
    const bLim = Math.min(depth, bids.length);
    const aLim = Math.min(depth, asks.length);
    for (let i = 0; i < bLim; i++) bSum += bids[i][1];
    for (let i = 0; i < aLim; i++) aSum += asks[i][1];
    const total = bSum + aSum;
    if (!(total > 0) || !Number.isFinite(total)) return 0;
    const raw = (bSum - aSum) / total;
    return Math.max(-1, Math.min(1, raw));
  }

  function uncrossedMid(bids, asks) {
    if (!bids.length || !asks.length || bids[0][0] >= asks[0][0]) return null;
    return bids[0][0] + (asks[0][0] - bids[0][0]) / 2;
  }

  function microprice(bids, asks, mid) {
    if (mid === null) return { mid: null, microPrice: null, skewBps: null };
    const [bid, bidSize] = bids[0];
    const [ask, askSize] = asks[0];
    const scale = Math.max(bidSize, askSize);
    const bidWeight = bidSize / scale;
    const askWeight = askSize / scale;
    const px = mid + ((ask - bid) / 2) * ((bidWeight - askWeight) / (bidWeight + askWeight));
    return { mid, microPrice: px, skewBps: ((px - mid) / mid) * BPS_SCALE };
  }

  /** Size-weighted price inside the spread. Missing, locked and crossed books are unavailable. */
  function computeMicroprice(bids, asks) {
    const bidLevels = sanitizeSide(bids, true);
    const askLevels = sanitizeSide(asks, false);
    return microprice(bidLevels, askLevels, uncrossedMid(bidLevels, askLevels));
  }

  function rangeImbalance(bids, asks, mid, depthBps) {
    const topImbalance = mid === null ? null : computeObi(bids, asks, 1);
    const summarize = (levels, limit, side) => {
      let total = 0, wall = null;
      for (const [px, sz] of levels) {
        if (side * (px - limit) > 0) break;
        const usd = px * sz;
        total += usd;
        if (!wall || usd > wall.usd) wall = { px, usd, distanceBps: (Math.abs(px - mid) / mid) * BPS_SCALE };
      }
      return Number.isFinite(total) ? { total, wall } : { total: null, wall: null };
    };
    if (mid === null || !Number.isFinite(depthBps) || depthBps < 0) {
      return { topImbalance, depthImbalance: null, bidDepthUsd: 0, askDepthUsd: 0, largestBidWall: null, largestAskWall: null };
    }
    const range = mid * (depthBps / BPS_SCALE);
    const bid = summarize(bids, mid - range, -1);
    const ask = summarize(asks, mid + range, 1);
    const scale = Math.max(bid.total, ask.total);
    const b = bid.total / scale, a = ask.total / scale;
    const depthImbalance = bid.total === null || ask.total === null ? null : scale > 0 ? (b - a) / (b + a) : 0;
    return {
      topImbalance, depthImbalance, bidDepthUsd: bid.total, askDepthUsd: ask.total,
      largestBidWall: bid.wall, largestAskWall: ask.wall,
    };
  }

  /** Top-of-book size imbalance and notional imbalance within a symmetric band around mid. */
  function computeOrderbookImbalance(bids, asks, depthBps = 25) {
    const bidLevels = sanitizeSide(bids, true);
    const askLevels = sanitizeSide(asks, false);
    return rangeImbalance(bidLevels, askLevels, uncrossedMid(bidLevels, askLevels), depthBps);
  }

  function walkSide(levels, sizeUsd, side, mid) {
    if (!levels.length || !isFinitePos(sizeUsd)) {
      return {
        vwap: null,
        slippageBp: null,
        fillPct: 0,
        filledUsd: 0,
        filledQty: 0,
        partial: true,
      };
    }
    let remaining = sizeUsd;
    let filledUsd = 0;
    let filledQty = 0;
    let levelsConsumed = 0;
    let worstPx = null;
    const touchPx = levels[0][0];
    for (let i = 0; i < levels.length && remaining > 1e-12; i++) {
      const px = levels[i][0];
      const sz = levels[i][1];
      const levelUsd = px * sz;
      if (!isFinitePos(levelUsd)) continue;
      levelsConsumed += 1;
      worstPx = px;
      if (remaining <= levelUsd) {
        filledUsd += remaining;
        filledQty += remaining / px;
        remaining = 0;
        break;
      }
      filledUsd += levelUsd;
      filledQty += sz;
      remaining -= levelUsd;
    }
    if (!isFinitePos(filledQty) || !isFinitePos(filledUsd)) {
      return {
        vwap: null,
        slippageBp: null,
        fillPct: 0,
        filledUsd: 0,
        filledQty: 0,
        partial: true,
      };
    }
    let vwap = levelsConsumed === 1 && worstPx !== null ? worstPx : (filledUsd / filledQty);
    if (levelsConsumed > 1 && worstPx !== null) {
      const loPx = Math.min(touchPx, worstPx);
      const hiPx = Math.max(touchPx, worstPx);
      vwap = Math.min(hiPx, Math.max(loPx, vwap));
    }
    const partial = remaining > Math.max(1e-9, sizeUsd * 1e-12);
    const fillPct = partial ? Math.max(0, Math.min(100, (filledUsd / sizeUsd) * 100)) : 100;
    let slippageBp = null;
    if (isFinitePos(mid)) {
      slippageBp = side === "buy"
        ? ((vwap - mid) / mid) * BPS_SCALE
        : ((mid - vwap) / mid) * BPS_SCALE;
    }
    return {
      vwap: vwap,
      slippageBp: slippageBp,
      fillPct: fillPct,
      filledUsd: partial ? filledUsd : sizeUsd,
      filledQty: filledQty,
      partial: partial,
    };
  }

  /**
   * Pure deterministic L2 depth curve & microstructure calculator.
   * Accepts raw [[px, sz], ...] arrays and returns cumulative depth points,
   * stepped Canvas polyline vertices, OBI metrics, and benchmark slippage.
   */
  function computeCurve(bidsInput, asksInput, options) {
    const opts = options && typeof options === "object" ? options : {};
    const bids = sanitizeSide(bidsInput, true);
    const asks = sanitizeSide(asksInput, false);
    const benchmarks = Array.isArray(opts.benchmarkSizes) && opts.benchmarkSizes.length
      ? opts.benchmarkSizes.map(toNum).filter(isFinitePos)
      : DEFAULT_BENCHMARKS.slice();

    const bestBid = bids.length ? bids[0][0] : null;
    const bestBidSz = bids.length ? bids[0][1] : null;
    const bestAsk = asks.length ? asks[0][0] : null;
    const bestAskSz = asks.length ? asks[0][1] : null;

    let mid = null;
    let spreadUsd = null;
    let spreadBp = null;
    let microPrice = null;
    let crossed = false;

    if (bestBid !== null && bestAsk !== null) {
      mid = 0.5 * (bestBid + bestAsk);
      spreadUsd = bestAsk - bestBid;
      crossed = bestBid >= bestAsk;
      if (isFinitePos(mid)) {
        spreadBp = (spreadUsd / mid) * BPS_SCALE;
      }
      const topSz = bestBidSz + bestAskSz;
      if (isFinitePos(topSz)) {
        microPrice = (bestBid * bestAskSz + bestAsk * bestBidSz) / topSz;
      }
    } else if (bestBid !== null) {
      mid = bestBid;
    } else if (bestAsk !== null) {
      mid = bestAsk;
    }

    const obi1 = computeObi(bids, asks, 1);
    const obi5 = computeObi(bids, asks, 5);
    const obi20 = computeObi(bids, asks, 20);
    const validMid = uncrossedMid(bids, asks);

    const bidPoints = [];
    let cumBidSz = 0;
    let cumBidUsd = 0;
    for (let i = 0; i < bids.length; i++) {
      const px = bids[i][0];
      const sz = bids[i][1];
      const usd = px * sz;
      cumBidSz += sz;
      cumBidUsd += usd;
      bidPoints.push({
        px: px,
        sz: sz,
        usd: usd,
        cumSz: cumBidSz,
        cumUsd: cumBidUsd,
        distBp: isFinitePos(mid) ? ((px - mid) / mid) * BPS_SCALE : null,
      });
    }

    const askPoints = [];
    let cumAskSz = 0;
    let cumAskUsd = 0;
    for (let i = 0; i < asks.length; i++) {
      const px = asks[i][0];
      const sz = asks[i][1];
      const usd = px * sz;
      cumAskSz += sz;
      cumAskUsd += usd;
      askPoints.push({
        px: px,
        sz: sz,
        usd: usd,
        cumSz: cumAskSz,
        cumUsd: cumAskUsd,
        distBp: isFinitePos(mid) ? ((px - mid) / mid) * BPS_SCALE : null,
      });
    }

    /* Symmetric price bounds around mid so center mid/spread stays balanced. */
    let xMin = null;
    let xMax = null;
    if (isFinitePos(mid)) {
      let maxHalf = 0;
      if (bidPoints.length) {
        maxHalf = Math.max(maxHalf, Math.abs(mid - bidPoints[bidPoints.length - 1].px));
      }
      if (askPoints.length) {
        maxHalf = Math.max(maxHalf, Math.abs(askPoints[askPoints.length - 1].px - mid));
      }
      if (isFinitePos(opts.maxRangeBp)) {
        maxHalf = Math.min(maxHalf || (mid * opts.maxRangeBp / BPS_SCALE), mid * opts.maxRangeBp / BPS_SCALE);
      }
      if (!(maxHalf > 0)) {
        maxHalf = mid * 0.0025;
      }
      const padded = maxHalf * 1.04;
      xMin = Math.max(0, mid - padded);
      xMax = mid + padded;
    }

    /* Build exact stepped L2 curves ordered left-to-right (ascending price),
       matching C_bid(p) = sum_{b_i >= p} usd_i and C_ask(p) = sum_{a_i <= p} usd_i. */
    const bidSteps = [];
    if (bidPoints.length) {
      const outerBid = bidPoints[bidPoints.length - 1];
      if (xMin !== null && xMin < outerBid.px) {
        bidSteps.push({
          px: xMin,
          cumUsd: outerBid.cumUsd,
          distBp: isFinitePos(mid) ? ((xMin - mid) / mid) * BPS_SCALE : null,
          side: "bid",
        });
      }
      for (let i = bidPoints.length - 1; i >= 0; i--) {
        const cur = bidPoints[i];
        bidSteps.push({ px: cur.px, cumUsd: cur.cumUsd, distBp: cur.distBp, side: "bid" });
        const innerCum = i > 0 ? bidPoints[i - 1].cumUsd : 0;
        bidSteps.push({ px: cur.px, cumUsd: innerCum, distBp: cur.distBp, side: "bid" });
      }
    }

    const askSteps = [];
    if (askPoints.length) {
      for (let i = 0; i < askPoints.length; i++) {
        const cur = askPoints[i];
        const prevCum = i > 0 ? askPoints[i - 1].cumUsd : 0;
        askSteps.push({ px: cur.px, cumUsd: prevCum, distBp: cur.distBp, side: "ask" });
        askSteps.push({ px: cur.px, cumUsd: cur.cumUsd, distBp: cur.distBp, side: "ask" });
      }
      const outerAsk = askPoints[askPoints.length - 1];
      if (xMax !== null && xMax > outerAsk.px) {
        askSteps.push({
          px: xMax,
          cumUsd: outerAsk.cumUsd,
          distBp: isFinitePos(mid) ? ((xMax - mid) / mid) * BPS_SCALE : null,
          side: "ask",
        });
      }
    }

    /* Visible Y-axis maximum cumulative depth. */
    let yMax = 0;
    for (let i = 0; i < bidPoints.length; i++) {
      if (xMin === null || bidPoints[i].px >= xMin) {
        if (bidPoints[i].cumUsd > yMax) yMax = bidPoints[i].cumUsd;
      }
    }
    for (let i = 0; i < askPoints.length; i++) {
      if (xMax === null || askPoints[i].px <= xMax) {
        if (askPoints[i].cumUsd > yMax) yMax = askPoints[i].cumUsd;
      }
    }

    const impact = [];
    for (let i = 0; i < benchmarks.length; i++) {
      const szUsd = benchmarks[i];
      const buy = walkSide(asks, szUsd, "buy", mid);
      const sell = walkSide(bids, szUsd, "sell", mid);
      impact.push({
        sizeUsd: szUsd,
        buy: buy,
        sell: sell,
      });
    }

    return {
      bestBid: bestBid,
      bestAsk: bestAsk,
      mid: mid,
      spreadUsd: spreadUsd,
      spreadBp: spreadBp,
      crossed: crossed,
      microPrice: microPrice,
      microstructure: microprice(bids, asks, validMid),
      rangeImbalance: rangeImbalance(bids, asks, validMid, 25),
      obi1: obi1,
      obi5: obi5,
      obi20: obi20,
      bidDepthUsd: cumBidUsd,
      askDepthUsd: cumAskUsd,
      maxCumUsd: Math.max(cumBidUsd, cumAskUsd),
      yMax: yMax,
      xMin: xMin,
      xMax: xMax,
      bids: bidPoints,
      asks: askPoints,
      bidSteps: bidSteps,
      askSteps: askSteps,
      impact: impact,
    };
  }

  /**
   * Pure hit-test lookup: given a computed curve and cursor price, returns exact
   * snapped price, side ("bid" | "ask" | "spread"), cumulative USD liquidity,
   * and distance from mid in bps.
   */
  function lookupAtPrice(curve, price) {
    if (!curve || !isFinitePos(price) || !isFinitePos(curve.mid)) return null;
    const mid = curve.mid;
    const distBp = ((price - mid) / mid) * BPS_SCALE;

    /* Inside spread between bestBid and bestAsk (uncrossed book). */
    if (
      curve.bestBid !== null &&
      curve.bestAsk !== null &&
      !curve.crossed &&
      price > curve.bestBid &&
      price < curve.bestAsk
    ) {
      return {
        side: "spread",
        px: price,
        cumUsd: 0,
        distBp: distBp,
        levelPx: null,
      };
    }

    /* Bid side: cumulative liquidity available at or above cursor price. */
    if (price <= mid && curve.bids.length) {
      let chosen = null;
      for (let i = 0; i < curve.bids.length; i++) {
        if (curve.bids[i].px >= price) {
          chosen = curve.bids[i];
        } else {
          break;
        }
      }
      if (!chosen) chosen = curve.bids[0];
      return {
        side: "bid",
        px: price,
        levelPx: chosen.px,
        cumUsd: chosen.cumUsd,
        distBp: distBp,
      };
    }

    /* Ask side: cumulative liquidity available at or below cursor price. */
    if (price >= mid && curve.asks.length) {
      let chosen = null;
      for (let i = 0; i < curve.asks.length; i++) {
        if (curve.asks[i].px <= price) {
          chosen = curve.asks[i];
        } else {
          break;
        }
      }
      if (!chosen) chosen = curve.asks[0];
      return {
        side: "ask",
        px: price,
        levelPx: chosen.px,
        cumUsd: chosen.cumUsd,
        distBp: distBp,
      };
    }

    return {
      side: "spread",
      px: price,
      levelPx: null,
      cumUsd: 0,
      distBp: distBp,
    };
  }

  /* ------------------------------------------------------------------ formatting helpers */
  function fmtPrice(v) {
    if (typeof v !== "number" || !Number.isFinite(v)) return "--";
    const a = Math.abs(v);
    const digits = a >= 1000 ? 2 : a >= 10 ? 3 : a >= 1 ? 4 : 6;
    return "$" + v.toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits });
  }

  function fmtUsdCompact(v) {
    if (typeof v !== "number" || !Number.isFinite(v)) return "--";
    const a = Math.abs(v);
    const sign = v < 0 ? "-" : "";
    if (a >= 1e9) return sign + "$" + (a / 1e9).toFixed(2) + "B";
    if (a >= 1e6) return sign + "$" + (a / 1e6).toFixed(2) + "M";
    if (a >= 1e3) return sign + "$" + (a / 1e3).toFixed(a >= 1e5 ? 0 : 1) + "k";
    return sign + "$" + a.toFixed(0);
  }

  const USD_EXACT = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });

  function fmtBp(v, signed, digits = 1) {
    if (typeof v !== "number" || !Number.isFinite(v)) return "--";
    const prefix = signed && v > 0 ? "+" : "";
    return prefix + v.toFixed(digits) + " bp";
  }

  function fmtObi(v) {
    if (typeof v !== "number" || !Number.isFinite(v)) return "0.0%";
    const pct = v * 100;
    return (pct > 0 ? "+" : "") + pct.toFixed(1) + "%";
  }

  function resolveTheme(el) {
    const t = Object.assign({}, THEME);
    const themeRoot = typeof document === "undefined" ? null : document.documentElement;
    if (typeof root.getComputedStyle === "function" && (themeRoot || el?.nodeType === 1)) {
      try {
        const cs = root.getComputedStyle(themeRoot || el);
        const pick = function (prop, fallback) {
          const v = cs.getPropertyValue(prop);
          return v && v.trim() ? v.trim() : fallback;
        };
        t.bg = pick("--bg", t.bg);
        t.card = pick("--card", t.card);
        t.raise = pick("--raise", t.raise);
        t.line = pick("--line", t.line);
        t.edge = pick("--edge", t.edge);
        t.text = pick("--text", t.text);
        t.text2 = pick("--text2", t.text2);
        t.soft = pick("--soft", t.soft);
        t.muted = pick("--muted", t.muted);
        t.accent = pick("--accent", pick("--acid", t.accent));
        t.up = pick("--up", t.up);
        t.acid = t.up;
        t.down = pick("--down", t.down);
        t.askLine = t.down;
        t.cyan = pick("--cyan", t.cyan);
        t.danger = pick("--danger", t.danger);
        t.warn = pick("--warn", t.warn);
        t.info = pick("--info", t.info);
        // Style tokens are passed directly to Canvas, including non-hex CSS colors.
        t.bidGradTop = t.up;
        t.bidGradBottom = "transparent";
        t.askGradTop = t.down;
        t.askGradBottom = "transparent";
        t.gradientAlpha = 0.34;
      } catch (e) {
        /* ignore style lookup errors in synthetic environments */
      }
    }
    return t;
  }

  function roundRectPath(ctx, x, y, w, h, r) {
    const rr = Math.max(0, Math.min(r, w / 2, h / 2));
    ctx.beginPath();
    ctx.moveTo(x + rr, y);
    ctx.lineTo(x + w - rr, y);
    ctx.quadraticCurveTo(x + w, y, x + w, y + rr);
    ctx.lineTo(x + w, y + h - rr);
    ctx.quadraticCurveTo(x + w, y + h, x + w - rr, y + h);
    ctx.lineTo(x + rr, y + h);
    ctx.quadraticCurveTo(x, y + h, x, y + h - rr);
    ctx.lineTo(x, y + rr);
    ctx.quadraticCurveTo(x, y, x + rr, y);
    ctx.closePath();
  }

  /**
   * Normalize either raw { bids, asks } or Python book_analytics() JSON payload
   * into a render-ready curve object.
   */
  function normalizeInput(input, options) {
    if (!input || typeof input !== "object") {
      return computeCurve([], [], options);
    }
    if (Array.isArray(input.bidSteps) && Array.isArray(input.askSteps) && Array.isArray(input.impact)) {
      return input;
    }
    if (Array.isArray(input.consolidated_bids) || Array.isArray(input.consolidated_asks)) {
      return computeCurve(input.consolidated_bids || [], input.consolidated_asks || [], options);
    }
    if (input.depth_curve && typeof input.depth_curve === "object") {
      return computeCurve(input.depth_curve.bids || [], input.depth_curve.asks || [], options);
    }
    return computeCurve(input.bids || [], input.asks || [], options);
  }

  /**
   * Core HiDPI Canvas draw routine. Works in browser 2D contexts and mock Node contexts.
   */
  function drawCanvas(ctx, width, height, curve, hover, theme) {
    const W = Math.max(140, width || 640);
    const H = Math.max(140, height || 320);
    const T = theme ? { ...THEME, ...theme } : THEME;

    ctx.save();
    ctx.clearRect(0, 0, W, H);

    /* Card backdrop */
    ctx.fillStyle = T.bg;
    ctx.fillRect(0, 0, W, H);

    const compact = W < 500;
    const padL = compact ? 48 : 56;
    const padR = compact ? 8 : 16;
    const headerH = 24;
    const obiH = 24;
    const stripH = 32;
    const axisH = 24;
    const plotX = padL;
    const plotY = headerH + 6;
    const plotW = Math.max(80, W - padL - padR);
    const plotH = Math.max(24, H - plotY - axisH - obiH - stripH - 12);
    const plotBottom = plotY + plotH;

    /* Empty state */
    if (!curve || !isFinitePos(curve.mid) || (!curve.bids.length && !curve.asks.length)) {
      ctx.fillStyle = T.muted;
      ctx.font = "500 13px " + T.fontSans;
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText("No orderbook depth available", W / 2, H / 2);
      ctx.restore();
      return { plotX: plotX, plotY: plotY, plotW: plotW, plotH: plotH };
    }

    const xMin = curve.xMin;
    const xMax = curve.xMax;
    const xSpan = Math.max(1e-12, xMax - xMin);
    const yMax = Math.max(1, curve.yMax * 1.12);

    const xOf = function (px) {
      return plotX + ((px - xMin) / xSpan) * plotW;
    };
    const yOf = function (usd) {
      const ratio = Math.max(0, Math.min(1, usd / yMax));
      return plotBottom - ratio * plotH;
    };

    /* 1. Spread pill sits above the microprice and mid guides. */
    const badgeLabel = curve.crossed
      ? "CROSSED  " + fmtPrice(curve.mid) + "  " + fmtBp(curve.spreadBp, true)
      : "MID " + fmtPrice(curve.mid) + "  ·  SPR " + fmtBp(curve.spreadBp, false);
    ctx.font = "600 10.5px " + T.fontMono;
    const badgeTextW = ctx.measureText ? ctx.measureText(badgeLabel).width : badgeLabel.length * 7;
    const badgeW = Math.min(plotW, badgeTextW + 16);
    const badgeH = 20;
    const badgeX = plotX + plotW / 2 - badgeW / 2;
    const badgeY = 4;
    roundRectPath(ctx, badgeX, badgeY, badgeW, badgeH, 5);
    ctx.fillStyle = T.card;
    ctx.fill();
    ctx.strokeStyle = curve.crossed ? T.warn : T.accent;
    ctx.lineWidth = 1;
    ctx.stroke();

    ctx.fillStyle = curve.crossed ? T.warn : T.text;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(badgeLabel, plotX + plotW / 2, badgeY + badgeH / 2 + 0.5, badgeW - 10);
    const sideLabelW = (plotW - badgeW) / 2 - 6;
    if (sideLabelW >= 32) {
      ctx.textAlign = "left";
      ctx.fillStyle = T.acid;
      ctx.fillText("BIDS " + fmtUsdCompact(curve.bidDepthUsd), plotX, 14, sideLabelW);
      ctx.textAlign = "right";
      ctx.fillStyle = T.down;
      ctx.fillText("ASKS " + fmtUsdCompact(curve.askDepthUsd), plotX + plotW, 14, sideLabelW);
    }

    /* 2. Horizontal Gridlines & Y-Axis Labels */
    const yTicks = 4;
    ctx.lineWidth = 1;
    ctx.font = "500 10.5px " + T.fontMono;
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    for (let i = 0; i <= yTicks; i++) {
      const frac = i / yTicks;
      const y = plotBottom - frac * plotH;
      ctx.strokeStyle = i === 0 ? T.edge : T.line;
      ctx.beginPath();
      ctx.moveTo(plotX, y);
      ctx.lineTo(plotX + plotW, y);
      ctx.stroke();
      ctx.fillStyle = T.muted;
      ctx.fillText(fmtUsdCompact(frac * yMax), plotX - 8, y);
    }

    /* Center vertical Mid guide */
    const midX = xOf(curve.mid);
    ctx.save();
    ctx.strokeStyle = T.muted;
    ctx.globalAlpha = 0.5;
    ctx.setLineDash([4, 4]);
    ctx.beginPath();
    ctx.moveTo(midX, plotY);
    ctx.lineTo(midX, plotBottom);
    ctx.stroke();
    ctx.restore();

    /* Clip plot interior before drawing stepped curves */
    ctx.save();
    ctx.beginPath();
    ctx.rect(plotX, plotY, plotW, plotH);
    ctx.clip();

    /* 3. Stepped bid curve */
    if (curve.bidSteps.length >= 2) {
      const bidGrad = ctx.createLinearGradient(0, plotY, 0, plotBottom);
      bidGrad.addColorStop(0, T.bidGradTop);
      bidGrad.addColorStop(1, T.bidGradBottom);

      ctx.beginPath();
      ctx.moveTo(xOf(curve.bidSteps[0].px), plotBottom);
      for (let i = 0; i < curve.bidSteps.length; i++) {
        ctx.lineTo(xOf(curve.bidSteps[i].px), yOf(curve.bidSteps[i].cumUsd));
      }
      ctx.lineTo(xOf(curve.bidSteps[curve.bidSteps.length - 1].px), plotBottom);
      ctx.closePath();
      ctx.fillStyle = bidGrad;
      ctx.globalAlpha = T.gradientAlpha ?? 1;
      ctx.fill();
      ctx.globalAlpha = 1;

      ctx.beginPath();
      for (let i = 0; i < curve.bidSteps.length; i++) {
        const sx = xOf(curve.bidSteps[i].px);
        const sy = yOf(curve.bidSteps[i].cumUsd);
        if (i === 0) ctx.moveTo(sx, sy);
        else ctx.lineTo(sx, sy);
      }
      ctx.strokeStyle = T.acid;
      ctx.lineWidth = 2;
      ctx.stroke();
    }

    /* 4. Stepped ask curve */
    if (curve.askSteps.length >= 2) {
      const askGrad = ctx.createLinearGradient(0, plotY, 0, plotBottom);
      askGrad.addColorStop(0, T.askGradTop);
      askGrad.addColorStop(1, T.askGradBottom);

      ctx.beginPath();
      ctx.moveTo(xOf(curve.askSteps[0].px), plotBottom);
      for (let i = 0; i < curve.askSteps.length; i++) {
        ctx.lineTo(xOf(curve.askSteps[i].px), yOf(curve.askSteps[i].cumUsd));
      }
      ctx.lineTo(xOf(curve.askSteps[curve.askSteps.length - 1].px), plotBottom);
      ctx.closePath();
      ctx.fillStyle = askGrad;
      ctx.globalAlpha = T.gradientAlpha ?? 1;
      ctx.fill();
      ctx.globalAlpha = 1;

      ctx.beginPath();
      for (let i = 0; i < curve.askSteps.length; i++) {
        const sx = xOf(curve.askSteps[i].px);
        const sy = yOf(curve.askSteps[i].cumUsd);
        if (i === 0) ctx.moveTo(sx, sy);
        else ctx.lineTo(sx, sy);
      }
      ctx.strokeStyle = T.askLine;
      ctx.lineWidth = 2;
      ctx.stroke();
    }

    /* 5. Microprice beacon, liquidity walls, and sweep readout. */
    const micro = curve.microstructure;
    const microPx = micro ? micro.microPrice : !curve.crossed && curve.bestBid && curve.bestAsk ? curve.microPrice : null;
    if (isFinitePos(microPx) && microPx >= xMin && microPx <= xMax) {
      const mx = Math.round(xOf(microPx)) + 0.5;
      ctx.save();
      ctx.strokeStyle = T.cyan;
      ctx.lineWidth = 1;
      ctx.setLineDash([2, 3]);
      ctx.beginPath();
      ctx.moveTo(mx, plotY);
      ctx.lineTo(mx, plotBottom);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = T.cyan;
      ctx.fillRect(mx - 2, plotY, 4, 6);
      ctx.textAlign = "left";
      ctx.textBaseline = "top";
      ctx.font = "600 10px " + T.fontMono;
      ctx.fillText("MICRO " + fmtPrice(microPx) + "  " + fmtBp(micro?.skewBps, true), mx + 6, plotY + 3, plotX + plotW - mx - 6);
      ctx.restore();
    }

    const range = curve.rangeImbalance;
    const walls = [];
    for (const [wall, points, color] of [
      [range?.largestBidWall, curve.bids, T.acid],
      [range?.largestAskWall, curve.asks, T.askLine],
    ]) {
      if (!wall || wall.px < xMin || wall.px > xMax) continue;
      const point = points.find((p) => p.px === wall.px);
      if (!point) continue;
      const x = xOf(wall.px), y = yOf(point.cumUsd);
      walls.push({ ...wall, x, y });
      ctx.strokeStyle = color;
      ctx.lineWidth = 1.4;
      ctx.beginPath();
      ctx.arc(x, y, 4, 0, Math.PI * 2);
      ctx.stroke();
    }

    if (hover && hover.x >= plotX && hover.x <= plotX + plotW && (hover.y == null || (hover.y >= plotY && hover.y <= plotBottom))) {
      const nearWall = walls.filter((wall) => Math.abs(hover.x - wall.x) <= 7)
        .sort((a, b) => Math.abs(hover.x - a.x) - Math.abs(hover.x - b.x))[0];
      const cursorPx = nearWall ? nearWall.px : xMin + ((hover.x - plotX) / plotW) * xSpan;
      const hit = lookupAtPrice(curve, cursorPx);
      if (hit) {
        const snapX = nearWall ? nearWall.x : hover.x;
        const snapY = yOf(hit.cumUsd);
        const accent = hit.side === "bid" ? T.acid : hit.side === "ask" ? T.askLine : T.cyan;
        const isBid = hit.side === "bid";
        const level = hit.levelPx !== null && (isBid ? curve.bids : curve.asks).find((p) => p.px === hit.levelPx);
        const wall = isBid ? range?.largestBidWall : range?.largestAskWall;
        const isWall = level && wall?.px === level.px;
        const slip = level?.cumSz > 0 ? (level.cumUsd / level.cumSz - curve.mid) / curve.mid
          * (isBid ? -BPS_SCALE : BPS_SCALE) : null;

        ctx.save();
        ctx.strokeStyle = T.cyan;
        ctx.globalAlpha = 0.55;
        ctx.lineWidth = 1;
        ctx.setLineDash([3, 3]);
        ctx.beginPath();
        ctx.moveTo(snapX, plotY);
        ctx.lineTo(snapX, plotBottom);
        ctx.moveTo(plotX, snapY);
        ctx.lineTo(plotX + plotW, snapY);
        ctx.stroke();
        ctx.restore();

        /* Active point marker */
        ctx.beginPath();
        ctx.arc(snapX, snapY, isWall ? 6 : 4.5, 0, Math.PI * 2);
        ctx.fillStyle = T.bg;
        ctx.fill();
        ctx.strokeStyle = accent;
        ctx.lineWidth = 2;
        ctx.stroke();

        /* Tooltip card inside plot bounds */
        const tipW = Math.min(185, plotW - 8);
        const tipH = 59;
        let tipX = snapX + 12;
        if (tipX + tipW > plotX + plotW - 4) tipX = snapX - tipW - 12;
        tipX = Math.max(plotX + 4, Math.min(plotX + plotW - tipW - 4, tipX));
        const tipY = Math.max(plotY + 6, Math.min(plotBottom - tipH - 6, snapY - tipH / 2));

        roundRectPath(ctx, tipX, tipY, tipW, tipH, 3);
        ctx.fillStyle = T.card;
        ctx.fill();
        ctx.strokeStyle = accent;
        ctx.lineWidth = 1;
        ctx.stroke();

        ctx.textAlign = "left";
        ctx.textBaseline = "top";
        ctx.font = "700 10.5px " + T.fontMono;
        ctx.fillStyle = accent;
        const sideLabel = level ? (isBid ? "BID" : "ASK") + (isWall ? " LIQUIDITY WALL" : " DEPTH") : "INSIDE SPREAD";
        const textW = tipW - 20;
        ctx.fillText(sideLabel, tipX + 10, tipY + 6, textW);

        ctx.font = "500 11px " + T.fontMono;
        ctx.fillStyle = T.text;
        const priceLabel = "PX   " + fmtPrice(level ? level.px : hit.px);
        ctx.fillText(priceLabel + (isWall ? "  " + fmtBp(wall.distanceBps, false) : ""), tipX + 10, tipY + 19, textW);
        ctx.fillStyle = T.text2;
        ctx.fillText("CUM  " + USD_EXACT.format(hit.cumUsd), tipX + 10, tipY + 32, textW);
        ctx.fillText("SLIP " + fmtBp(slip, true, 2), tipX + 10, tipY + 45, textW);
      }
    }

    ctx.restore(); /* end plot clip */

    /* 6. X-Axis Price Ticks */
    const xTickY = plotBottom + 12;
    ctx.font = "500 10.5px " + T.fontMono;
    ctx.fillStyle = T.muted;
    ctx.textBaseline = "middle";
    const xFracs = compact ? [0.12, 0.5, 0.88] : [0.08, 0.28, 0.5, 0.72, 0.92];
    for (let i = 0; i < xFracs.length; i++) {
      const f = xFracs[i];
      const tx = plotX + f * plotW;
      const tpx = xMin + f * xSpan;
      ctx.textAlign = "center";
      ctx.fillStyle = f === 0.5 ? T.cyan : T.muted;
      ctx.fillText(fmtPrice(tpx), tx, xTickY, plotW * (compact ? 0.25 : 0.16));
    }

    /* 7. Order-Book Imbalance (OBI) Bar */
    const obiY = plotBottom + axisH + 4;
    const obiBarH = 8;
    const obiBarY = obiY + 9;
    const useRange = Number.isFinite(range?.depthImbalance);
    const obiLabelW = compact ? 68 : 92;
    const obiValW = compact ? 48 : 64;
    const trackX = plotX + obiLabelW;
    const trackW = Math.max(0, plotW - obiLabelW - obiValW);
    const centerX = trackX + trackW / 2;

    ctx.font = "600 10.5px " + T.fontMono;
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    ctx.fillStyle = T.soft;
    ctx.fillText(useRange ? "OBI ±25 bp" : "OBI (L5)", plotX, obiBarY + obiBarH / 2, obiLabelW - 4);

    roundRectPath(ctx, trackX, obiBarY, trackW, obiBarH, 4);
    ctx.fillStyle = T.line;
    ctx.fill();

    const obiVal = useRange ? range.depthImbalance : Math.max(-1, Math.min(1, curve.obi5 || 0));
    const fillW = Math.abs(obiVal) * (trackW / 2);
    if (fillW >= 1) {
      const fx = obiVal >= 0 ? centerX : centerX - fillW;
      roundRectPath(ctx, fx, obiBarY, fillW, obiBarH, 3);
      ctx.fillStyle = obiVal >= 0 ? T.acid : T.askLine;
      ctx.fill();
    }

    /* Center zero hairline on OBI bar */
    ctx.fillStyle = T.text2;
    ctx.fillRect(centerX - 0.5, obiBarY - 2, 1, obiBarH + 4);

    ctx.textAlign = "right";
    ctx.fillStyle = obiVal > 0 ? T.acid : obiVal < 0 ? T.down : T.muted;
    ctx.fillText(fmtObi(obiVal), plotX + plotW, obiBarY + obiBarH / 2);

    /* 8. Benchmark Slippage Strip ($10k / $50k / $250k) */
    const stripY = obiY + obiH + 4;
    const items = curve.impact || [];
    if (items.length) {
      const gap = Math.min(8, plotW / (items.length * 2));
      const cellW = (plotW - gap * (items.length - 1)) / items.length;
      for (let i = 0; i < items.length; i++) {
        const it = items[i];
        const cx = plotX + i * (cellW + gap);
        roundRectPath(ctx, cx, stripY, cellW, stripH - 4, 2);
        ctx.fillStyle = T.raise;
        ctx.fill();
        ctx.strokeStyle = T.line;
        ctx.lineWidth = 1;
        ctx.stroke();

        const bSlip = it.buy && it.buy.slippageBp !== null ? fmtBp(it.buy.slippageBp, false) : "--";
        const sSlip = it.sell && it.sell.slippageBp !== null ? fmtBp(it.sell.slippageBp, false) : "--";
        const isPartial = (it.buy && it.buy.partial) || (it.sell && it.sell.partial);

        ctx.textBaseline = "middle";
        ctx.textAlign = cellW < 158 ? "center" : "left";
        ctx.font = "700 10.5px " + T.fontMono;
        ctx.fillStyle = isPartial ? T.warn : T.text;
        const stacked = cellW < 158;
        const labelX = cx + (stacked ? cellW / 2 : 8);
        ctx.fillText(fmtUsdCompact(it.sizeUsd), labelX, stripY + (stacked ? 7 : 14), stacked ? cellW - 4 : 47);
        ctx.textAlign = stacked ? "center" : "right";
        ctx.font = "500 10px " + T.fontMono;
        ctx.fillStyle = T.text2;
        const summary = "B " + bSlip + " / S " + sSlip;
        ctx.fillText(summary, cx + (stacked ? cellW / 2 : cellW - 8), stripY + (stacked ? 20 : 14), cellW - (stacked ? 4 : 60));
      }
    }

    ctx.restore();
    return { plotX: plotX, plotY: plotY, plotW: plotW, plotH: plotH };
  }

  // Wave 40-E: one live instance per host. Mounting again on the same host destroys the previous instance and removes every
  // canvas left inside it first, so depth canvases can never stack.
  const MOUNTS = typeof WeakMap === "function" ? new WeakMap() : null;

  /**
   * Mount an interactive HiDPI L2 depth chart onto a <canvas> or container element.
   */
  function mount(target, options) {
    const opts = options && typeof options === "object" ? options : {};
    const doc = typeof document !== "undefined" ? document : null;
    let canvas = null;
    let ownsCanvas = false;

    if (target && MOUNTS) {
      const prev = MOUNTS.get(target);
      if (prev && typeof prev.destroy === "function") {
        try { prev.destroy(); } catch (e) { /* a broken previous mount never blocks a fresh one */ }
      }
      MOUNTS.delete(target);
    }
    if (target && typeof target.getContext === "function") {
      canvas = target;
    } else if (target && doc && typeof doc.createElement === "function") {
      if (typeof target.querySelectorAll === "function") {
        Array.prototype.slice.call(target.querySelectorAll("canvas")).forEach(function (old) {
          if (old && old.parentNode && typeof old.parentNode.removeChild === "function") old.parentNode.removeChild(old);
        });
      }
      canvas = doc.createElement("canvas");
      canvas.style.width = "100%";
      canvas.style.height = (opts.height || target.clientHeight || 320) + "px";
      canvas.style.display = "block";
      target.appendChild(canvas);
      ownsCanvas = true;
    }

    let curve = computeCurve([], [], opts);
    let hover = null;
    let width = opts.width || 640;
    let height = opts.height || 320;
    let destroyed = false;
    let theme = null;            // resolved once; invalidated only by the theme/edition MutationObserver
    let rect = null;             // the canvas box, cached between resizes and scrolls
    let frame = 0;
    const raf = typeof root.requestAnimationFrame === "function" ? root.requestAnimationFrame.bind(root) : null;
    const caf = typeof root.cancelAnimationFrame === "function" ? root.cancelAnimationFrame.bind(root) : null;

    function measure() {
      if (!rect && canvas && typeof canvas.getBoundingClientRect === "function") rect = canvas.getBoundingClientRect() || null;
      return rect;
    }

    function syncSize() {
      if (!canvas) return;
      const dpr = Math.max(1, Math.min(3, (typeof root.devicePixelRatio === "number" && root.devicePixelRatio) || 1));
      const r = measure();
      if (r && r.width > 0) width = r.width;
      if (r && r.height > 0) height = r.height;
      const pxW = Math.round(width * dpr);
      const pxH = Math.round(height * dpr);
      if (canvas.width !== pxW) canvas.width = pxW;
      if (canvas.height !== pxH) canvas.height = pxH;
      const ctx = canvas.getContext("2d");
      if (ctx && typeof ctx.setTransform === "function") {
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      }
    }

    function redraw() {
      if (destroyed || !canvas) return;
      const ctx = canvas.getContext("2d");
      if (!ctx) return;
      syncSize();
      if (!theme) theme = resolveTheme(canvas);
      drawCanvas(ctx, width, height, curve, hover, theme);
    }

    // Pointer moves are coalesced: at most one redraw per animation frame, from the newest pointer position.
    function scheduleRedraw() {
      if (destroyed) return;
      if (!raf) { redraw(); return; }
      if (frame) return;
      frame = raf(function () { frame = 0; redraw(); });
    }

    function onPointerEnter() {
      rect = null;
      measure();
    }

    function onPointerMove(ev) {
      if (!canvas || !ev) return;
      const r = measure() || { left: 0, top: 0 };
      hover = { x: ev.clientX - r.left, y: ev.clientY - r.top };
      scheduleRedraw();
    }

    function onPointerLeave() {
      hover = null;
      scheduleRedraw();
    }

    function onScroll() {
      rect = null;
    }

    let resizeObserver = null;
    let themeObserver = null;
    if (canvas && typeof canvas.addEventListener === "function") {
      canvas.addEventListener("pointerenter", onPointerEnter);
      canvas.addEventListener("pointermove", onPointerMove);
      if (!root.PointerEvent) canvas.addEventListener("mousemove", onPointerMove);
      canvas.addEventListener("pointerleave", onPointerLeave);
      if (!root.PointerEvent) canvas.addEventListener("mouseleave", onPointerLeave);
    }
    if (canvas && typeof root.ResizeObserver === "function") {
      try {
        resizeObserver = new root.ResizeObserver(function () {
          if (canvas.isConnected === false) {
            resizeObserver.disconnect();
            themeObserver?.disconnect();
          } else {
            rect = null;
            redraw();
          }
        });
        resizeObserver.observe(canvas);
      } catch (e) {
        resizeObserver = null;
      }
    }
    if (canvas && doc?.documentElement && typeof root.MutationObserver === "function") {
      themeObserver = new root.MutationObserver(function () {
        if (canvas.isConnected === false) { themeObserver.disconnect(); return; }
        theme = null;
        scheduleRedraw();
      });
      themeObserver.observe(doc.documentElement, { attributes: true, attributeFilter: ["data-theme", "data-edition", "class", "style"] });
      if (doc.body) themeObserver.observe(doc.body, { attributes: true, attributeFilter: ["data-edition"] });
    }
    if (canvas && typeof root.addEventListener === "function") root.addEventListener("scroll", onScroll, { capture: true, passive: true });

    if (opts.data) {
      curve = normalizeInput(opts.data, opts);
    }
    redraw();

    const instance = {
      update: function (bookData) {
        curve = normalizeInput(bookData, opts);
        redraw();
        return curve;
      },
      resize: function () {
        rect = null;
        redraw();
      },
      getState: function () {
        return { curve: curve, hover: hover, width: width, height: height };
      },
      canvas: canvas,
      destroy: function () {
        destroyed = true;
        if (frame && caf) caf(frame);
        frame = 0;
        if (typeof root.removeEventListener === "function") root.removeEventListener("scroll", onScroll, { capture: true });
        if (MOUNTS && target && MOUNTS.get(target) === instance) MOUNTS.delete(target);
        if (canvas && typeof canvas.removeEventListener === "function") {
          canvas.removeEventListener("pointerenter", onPointerEnter);
          canvas.removeEventListener("pointermove", onPointerMove);
          canvas.removeEventListener("mousemove", onPointerMove);
          canvas.removeEventListener("pointerleave", onPointerLeave);
          canvas.removeEventListener("mouseleave", onPointerLeave);
        }
        if (resizeObserver && typeof resizeObserver.disconnect === "function") {
          resizeObserver.disconnect();
        }
        themeObserver?.disconnect();
        if (ownsCanvas && canvas && canvas.parentNode && typeof canvas.parentNode.removeChild === "function") {
          canvas.parentNode.removeChild(canvas);
        }
      },
    };
    if (MOUNTS && target && typeof target === "object") MOUNTS.set(target, instance);
    return instance;
  }

  const ApexDepth = {
    version: "1.0.0",
    THEME: THEME,
    computeCurve: computeCurve,
    computeMicroprice: computeMicroprice,
    computeOrderbookImbalance: computeOrderbookImbalance,
    lookupAtPrice: lookupAtPrice,
    drawCanvas: drawCanvas,
    mount: mount,
    create: mount,
  };

  if (typeof window !== "undefined" && window) {
    window.ApexDepth = ApexDepth;
  }
  if (root && typeof root === "object") {
    root.ApexDepth = ApexDepth;
  }
  if (typeof module !== "undefined" && module && module.exports) {
    module.exports = ApexDepth;
  }
})(typeof window !== "undefined" ? window : (typeof globalThis !== "undefined" ? globalThis : this));
