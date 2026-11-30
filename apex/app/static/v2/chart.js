/* APEX Terminal — TradingView-class zero-dependency HiDPI Canvas Charting Engine.
   No external CDNs, 100% CSP 'self' compliant, works smoothly on desktop mouse and mobile touch.
   Features: candlesticks, volume histogram, causal overlays (EMA 20, EMA 50, VWAP, Bollinger Bands 20/2),
   execution fill markers (buy/sell triangles), live position entry & protective stop lines,
   interactive crosshair with OHLCV HUD, scroll-wheel zoom, click-drag pan, and double-click reset. */
(function () {
  "use strict";
  const W = typeof window !== "undefined" ? window : globalThis;
  const isNum = (v) => typeof v === "number" && isFinite(v);
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  const MONO = '"JetBrains Mono", ui-monospace, monospace';
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  function fmtPx(v) {
    if (!isNum(v)) return "–";
    const a = Math.abs(v);
    const d = a >= 1000 ? 2 : a >= 10 ? 3 : a >= 1 ? 4 : a >= 0.01 ? 5 : 6;
    return v.toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
  }
  function fmtVol(v) {
    if (!isNum(v)) return "–";
    const a = Math.abs(v);
    if (a >= 1e9) return (v / 1e9).toFixed(2) + "B";
    if (a >= 1e6) return (v / 1e6).toFixed(2) + "M";
    if (a >= 1e3) return (v / 1e3).toFixed(1) + "K";
    return v.toFixed(1);
  }
  function fmtTime(ms, spanMs) {
    const d = new Date(ms);
    if (spanMs > 3 * 86400e3) return d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
    return d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false });
  }

  /* ---- Causal technical indicators (pure functions of closed/current bars) ---- */
  function calcEMA(rows, period) {
    const out = new Array(rows.length).fill(null);
    if (rows.length < 1 || period < 1) return out;
    const k = 2 / (period + 1);
    let ema = rows[0][4];
    out[0] = ema;
    for (let i = 1; i < rows.length; i++) {
      ema = rows[i][4] * k + ema * (1 - k);
      out[i] = ema;
    }
    return out;
  }

  function calcVWAP(rows) {
    const out = new Array(rows.length).fill(null);
    let cumPV = 0, cumV = 0;
    for (let i = 0; i < rows.length; i++) {
      const typ = (rows[i][2] + rows[i][3] + rows[i][4]) / 3;
      const v = Math.max(0, rows[i][5] || 0);
      cumPV += typ * v;
      cumV += v;
      out[i] = cumV > 0 ? cumPV / cumV : typ;
    }
    return out;
  }

  function calcBB(rows, period, mult) {
    const mid = new Array(rows.length).fill(null);
    const up = new Array(rows.length).fill(null);
    const dn = new Array(rows.length).fill(null);
    for (let i = period - 1; i < rows.length; i++) {
      let sum = 0;
      for (let j = i - period + 1; j <= i; j++) sum += rows[j][4];
      const m = sum / period;
      let vsum = 0;
      for (let j = i - period + 1; j <= i; j++) {
        const diff = rows[j][4] - m;
        vsum += diff * diff;
      }
      const sd = Math.sqrt(vsum / period);
      mid[i] = m;
      up[i] = m + mult * sd;
      dn[i] = m - mult * sd;
    }
    return { mid, up, dn };
  }

  // First ATR uses the mean of the first period true ranges; earlier bars are unseeded.
  function calcATR(rows, period = 14) {
    const out = new Array(rows.length).fill(null);
    if (!Number.isInteger(period) || period < 1) return out;
    let atr = 0, count = 0, prevClose = null;
    for (let i = 0; i < rows.length; i++) {
      const row = rows[i];
      const high = row?.[2], low = row?.[3], close = row?.[4];
      if (!isNum(high) || !isNum(low) || high < low || !isNum(close)) {
        atr = 0; count = 0; prevClose = null;
        continue;
      }
      const tr = prevClose === null ? high - low
        : Math.max(high - low, Math.abs(high - prevClose), Math.abs(low - prevClose));
      prevClose = close;
      count++;
      // Online arithmetic mean during warmup, Wilder smoothing thereafter.
      atr += (tr - atr) / Math.min(count, period);
      if (count >= period) out[i] = { usd: atr, bps: close > 0 ? (atr / close) * 10000 : null };
    }
    return out;
  }

  // First RSI uses period close-to-close changes. Flat prices produce 50.
  function calcRSI(rows, period = 14) {
    const out = new Array(rows.length).fill(null);
    if (!Number.isInteger(period) || period < 1) return out;
    let gain = 0, loss = 0, count = 0, prevClose = null;
    for (let i = 0; i < rows.length; i++) {
      const close = rows[i]?.[4];
      if (!isNum(close)) {
        gain = 0; loss = 0; count = 0; prevClose = null;
        continue;
      }
      if (prevClose !== null) {
        const change = close - prevClose;
        const divisor = Math.min(++count, period);
        gain += (Math.max(0, change) - gain) / divisor;
        loss += (Math.max(0, -change) - loss) / divisor;
        if (count >= period) out[i] = gain + loss === 0 ? 50 : 100 * (gain / (gain + loss));
      }
      prevClose = close;
    }
    return out;
  }

  // OHLCV does not locate individual trades. Allocate bar volume uniformly over its range.
  function calcVolumeProfile(rows, buckets = 18) {
    const empty = { buckets: [], pocPx: null, bucketSize: 0 };
    if (!Number.isSafeInteger(buckets) || buckets < 1) return empty;
    const valid = rows.filter((r) => r && isNum(r[2]) && isNum(r[3]) && r[2] >= r[3]);
    let lo = Infinity, hi = -Infinity;
    for (const r of valid) {
      lo = Math.min(lo, r[3]);
      hi = Math.max(hi, r[2]);
    }
    const bucketSize = (hi - lo) / buckets;
    if (!isNum(bucketSize)) return empty;
    if (bucketSize === 0) buckets = 1;
    const volumes = new Array(buckets).fill(0);
    const bucketAt = (px) => bucketSize === 0 ? 0 : clamp(Math.floor((px - lo) / bucketSize), 0, buckets - 1);
    for (const r of valid) {
      const [, , high, low, , volume] = r;
      if (!isNum(volume) || volume <= 0) continue;
      const first = bucketAt(low), last = bucketAt(high);
      if (first === last) {
        volumes[first] += volume;
        continue;
      }
      for (let i = first; i <= last; i++) {
        const from = Math.max(low, lo + i * bucketSize);
        const to = Math.min(high, i === buckets - 1 ? hi : lo + (i + 1) * bucketSize);
        volumes[i] += volume * (Math.max(0, to - from) / (high - low));
      }
    }
    let peak = 0, pocPx = null;
    for (let i = 0; i < buckets; i++) {
      if (volumes[i] > peak) { peak = volumes[i]; pocPx = lo + (i + 0.5) * bucketSize; }
    }
    if (!isNum(peak)) return empty;
    return {
      bucketSize, pocPx,
      buckets: volumes.map((volume, i) => ({
        px: lo + (i + 0.5) * bucketSize, volume, width: peak > 0 ? volume / peak : 0,
      })),
    };
  }

  function resolveTheme() {
    const root = typeof document === "undefined" ? null : document.documentElement;
    const css = root && typeof W.getComputedStyle === "function" ? W.getComputedStyle(root) : null;
    const pick = (prop, fallback) => css?.getPropertyValue(prop)?.trim() || fallback;
    return {
      bg: pick("--bg", "#07080a"), card: pick("--card", "#0d0f13"),
      line: pick("--line", "#252a34"), accent: pick("--accent", pick("--acid", "#ff6a2b")),
      up: pick("--up", "#34d399"), down: pick("--down", "#ff7080"),
      cyan: pick("--cyan", "#38e8d6"), warn: pick("--warn", "#ffc65c"),
      text: pick("--text", "#f4f5f7"), muted: pick("--muted", "#8e96a4"),
      info: pick("--info", "#8fc0ff"), violet: pick("--halt", "#c08cff"),
    };
  }

  const INSTANCES = new WeakMap();

  function mount(host, opts) {
    if (!host) return null;
    const prev = INSTANCES.get(host);
    prev?.dispose();
    const rows = (opts.candles || []).filter((r) => Array.isArray(r) && r.length >= 5 && r.slice(0, 5).every(isNum));
    if (rows.length < 2) {
      INSTANCES.delete(host);
      host.innerHTML = '<div class="tv-empty muted small">Not enough candles to draw yet.</div>';
      return null;
    }
    const overlays = opts.overlays || { ema20: true, ema50: true, vwap: false, bb: false, fills: true, levels: true };
    const fills = (opts.fills || []).filter((f) => f && isNum(f.t) && isNum(f.px));
    const levels = (opts.levels || []).filter((lv) => lv && isNum(lv.px));
    const coin = String(opts.coin || "");
    const interval = String(opts.interval || "1h");
    const height = Math.max(240, Number(opts.height) || 360);

    const ema20 = calcEMA(rows, 20);
    const ema50 = calcEMA(rows, 50);
    const vwap = calcVWAP(rows);
    const bb = calcBB(rows, 20, 2);
    const atr = calcATR(rows);
    const rsi = calcRSI(rows);

    const sameSeries = prev?.coin === coin && prev.interval === interval && prev.firstTime === rows[0][0];
    const atLiveEdge = sameSeries && prev.end === prev.total;
    const initialStart = () => Math.max(0, rows.length - 140);
    const state = {
      coin, interval, total: rows.length, firstTime: rows[0][0],
      start: sameSeries ? prev.start + (atLiveEdge ? rows.length - prev.total : 0) : initialStart(),
      end: sameSeries && !atLiveEdge ? prev.end : rows.length,
      hoverIdx: null, hoverY: null, dispose() {},
    };
    INSTANCES.set(host, state);

    host.innerHTML = `<div class="tv-wrap">
      <div class="tv-hud" aria-live="off"></div>
      <canvas class="tv-canvas" role="img" aria-label="${esc(coin)} ${esc(interval)} interactive chart"></canvas>
    </div>`;
    const wrap = host.querySelector(".tv-wrap");
    const hud = host.querySelector(".tv-hud");
    const canvas = host.querySelector(".tv-canvas");
    if (!canvas || !canvas.getContext) return null;
    if (wrap.style) wrap.style.height = height + "px";

    const PAD_L = 10, PAD_R = 76, PAD_B = 26;
    let profileStart = -1, profileEnd = -1, profile;
    let hudIndex = -1;
    // Wave 40-E: nothing on the hover path reads layout. The theme tokens are resolved once and again only when the theme or edition
    // changes (the MutationObserver below); the HUD's height and the canvas box are measured at mount and on resize; the pointer's
    // bounding rect is cached from pointerenter until the next resize or scroll.
    let theme = null, hudH = null, box = null, rect = null;
    const measureHud = () => { hudH = Math.max(0, Number(hud.offsetHeight) || 0); };
    const measureBox = () => {
      const r = wrap.getBoundingClientRect ? wrap.getBoundingClientRect() : null;
      box = {
        w: Math.max(PAD_L + PAD_R + 1, canvas.clientWidth || Math.floor((r && r.width) || 640)),
        h: Math.max(220, canvas.clientHeight || Math.floor((r && r.height) || height)),
      };
    };
    const pointerRect = () => rect || (rect = canvas.getBoundingClientRect());

    function setView(start, span) {
      const size = clamp(span, Math.min(12, rows.length), rows.length);
      state.start = clamp(start, 0, rows.length - size);
      state.end = state.start + size;
    }

    function updateHud(idx) {
      const i = idx != null && idx >= 0 && idx < rows.length ? idx : rows.length - 1;
      if (i === hudIndex) return;
      hudIndex = i;
      const r = rows[i];
      const ch = r[1] ? ((r[4] - r[1]) / r[1]) * 100 : 0;
      const cls = r[4] >= r[1] ? "up" : "down";
      const bp = (value) => isNum(value) ? `${value > 0 ? "+" : ""}${value.toFixed(1)} bp` : "–";
      const vwapDist = vwap[i] > 0 ? ((r[4] - vwap[i]) / vwap[i]) * 10000 : null;
      const ovParts = [];
      if (overlays.ema20 && isNum(ema20[i])) ovParts.push(`<span class="tv-tag ema20">EMA20 ${fmtPx(ema20[i])}</span>`);
      if (overlays.ema50 && isNum(ema50[i])) ovParts.push(`<span class="tv-tag ema50">EMA50 ${fmtPx(ema50[i])}</span>`);
      if (overlays.vwap && isNum(vwap[i])) ovParts.push(`<span class="tv-tag vwap">VWAP ${fmtPx(vwap[i])}</span>`);
      hud.innerHTML = `<span class="tv-sym">${esc(coin)} · ${esc(interval)}</span>
        <span class="num">O <b>${fmtPx(r[1])}</b></span>
        <span class="num">H <b>${fmtPx(r[2])}</b></span>
        <span class="num">L <b>${fmtPx(r[3])}</b></span>
        <span class="num">C <b class="${cls}">${fmtPx(r[4])}</b></span>
        <span class="num ${cls}">${ch >= 0 ? "+" : ""}${ch.toFixed(2)}%</span>
        <span class="num muted">Vol ${fmtVol(r[5] || 0)}</span>
        <span class="tv-tag muted">ATR(14) ${isNum(atr[i]?.bps) ? atr[i].bps.toFixed(1) + " bp" : "–"}</span>
        <span class="tv-tag muted">RSI(14) ${isNum(rsi[i]) ? rsi[i].toFixed(1) : "–"}</span>
        <span class="tv-tag muted">ΔVWAP ${bp(vwapDist)}</span>
        ${ovParts.join("")}`;
    }

    function draw() {
      setView(state.start, state.end - state.start);
      if (!box) measureBox();                    // layout is read before the HUD is written, never after it
      const w = box.w, h = box.h;
      const dpr = Math.min(2, W.devicePixelRatio || 1);
      if (canvas.width !== Math.floor(w * dpr) || canvas.height !== Math.floor(h * dpr)) {
        canvas.width = Math.floor(w * dpr);
        canvas.height = Math.floor(h * dpr);
      }
      const ctx = canvas.getContext("2d");
      if (!ctx) return;
      if (!theme) theme = resolveTheme();
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, w, h);
      ctx.fillStyle = theme.bg;
      ctx.fillRect(0, 0, w, h);

      const s0 = Math.floor(state.start), s1 = Math.min(rows.length, Math.ceil(state.end));
      const n = s1 - s0;
      if (n <= 0) return;
      const bar = (i) => rows[s0 + i];          // the visible window, by index: no copy of the rows on a hover frame
      updateHud(state.hoverIdx ?? s1 - 1);
      if (hudH === null) measureHud();

      const plotW = w - PAD_L - PAD_R;
      const PAD_T = Math.max(28, hudH + 12);
      const plotH = h - PAD_T - PAD_B;
      const rsiH = overlays.rsi ? Math.floor(h * 0.18) : 0;
      const tradeH = plotH - rsiH;
      const priceH = Math.floor(tradeH * 0.78);
      const volTop = PAD_T + priceH + 8;
      const volH = Math.max(1, tradeH - priceH - 8);
      const axisX = w - PAD_R;
      const timeY = h - PAD_B;

      let lo = Infinity, hi = -Infinity, maxVol = 0;
      for (let i = s0; i < s1; i++) {
        const r = rows[i];
        if (r[3] < lo) lo = r[3];
        if (r[2] > hi) hi = r[2];
        if ((r[5] || 0) > maxVol) maxVol = r[5] || 0;
        if (overlays.bb && isNum(bb.up[i]) && isNum(bb.dn[i])) {
          if (bb.dn[i] < lo) lo = bb.dn[i];
          if (bb.up[i] > hi) hi = bb.up[i];
        }
      }
      if (overlays.levels) {
        for (const lv of levels) {
          if (lv.px > lo * 0.7 && lv.px < hi * 1.3) {
            if (lv.px < lo) lo = lv.px;
            if (lv.px > hi) hi = lv.px;
          }
        }
      }
      if (!isFinite(lo) || !isFinite(hi) || hi <= lo) {
        const center = rows[s0][4];
        const delta = Math.max(Math.abs(center) * 0.01, 1e-12);
        lo = center - delta; hi = center + delta;
      }
      const pad = (hi - lo) * 0.06;
      lo -= pad; hi += pad;

      const stepX = plotW / (state.end - state.start);
      const X = (localIdx) => PAD_L + (s0 + localIdx - state.start + 0.5) * stepX;
      const Y = (pxVal) => PAD_T + (1 - (pxVal - lo) / (hi - lo)) * priceH;
      const line = (x1, y1, x2, y2) => {
        ctx.beginPath(); ctx.moveTo(x1, y1); ctx.lineTo(x2, y2); ctx.stroke();
      };

      // Subtle background grid + right price axis
      ctx.fillStyle = theme.card;
      ctx.fillRect(axisX, 0, PAD_R, h);
      ctx.strokeStyle = theme.line;
      ctx.lineWidth = 1;
      ctx.font = "500 11px " + MONO;
      ctx.fillStyle = theme.muted;
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      const gridLines = 5;
      for (let g = 0; g <= gridLines; g++) {
        const val = lo + ((hi - lo) * g) / gridLines;
        const y = Math.round(Y(val)) + 0.5;
        line(PAD_L, y, axisX + 4, y);
        ctx.fillText(fmtPx(val), axisX + 7, y, PAD_R - 10);
      }

      // Volume divider
      line(PAD_L, volTop - 4.5, axisX, volTop - 4.5);

      // Right axis border
      line(axisX + 0.5, PAD_T, axisX + 0.5, timeY);
      line(PAD_L, timeY + 0.5, axisX, timeY + 0.5);

      // Time axis ticks
      const spanMs = bar(n - 1)[0] - bar(0)[0];
      const tickStep = Math.max(1, Math.ceil(n / Math.max(1, Math.floor(plotW / 112))));
      ctx.textAlign = "center";
      ctx.textBaseline = "top";
      for (let i = Math.floor(tickStep / 2); i < n; i += tickStep) {
        const x = clamp(Math.round(X(i)) + 0.5, PAD_L, axisX);
        line(x, PAD_T, x, timeY);
        const labelW = Math.min(plotW, 110);
        ctx.fillText(fmtTime(bar(i)[0], spanMs), clamp(x, PAD_L + labelW / 2, axisX - labelW / 2), timeY + 6, labelW);
      }

      // Cache visible-range volume buckets across pointer redraws.
      if (overlays.vp !== false) {
        if (s0 !== profileStart || s1 !== profileEnd) {
          profile = calcVolumeProfile(rows.slice(s0, s1));
          profileStart = s0; profileEnd = s1;
        }
        if (profile.pocPx !== null) {
          const binH = Math.max(1, profile.bucketSize * priceH / (hi - lo));
          ctx.save();
          ctx.globalAlpha = 0.18;
          ctx.fillStyle = theme.accent;
          for (const bin of profile.buckets) {
            const bw = bin.width * plotW * 0.24;
            ctx.fillRect(axisX - bw, Y(bin.px) - binH / 2, bw, Math.max(1, binH - 1));
          }
          ctx.globalAlpha = 0.48;
          ctx.setLineDash([4, 5]);
          ctx.strokeStyle = theme.accent;
          const y = Y(profile.pocPx);
          line(PAD_L, y, axisX, y);
          ctx.textAlign = "right"; ctx.textBaseline = "bottom";
          ctx.fillText("POC", axisX - 4, y - 2);
          ctx.restore();
        }
      }

      ctx.save();
      ctx.beginPath();
      ctx.rect(PAD_L, PAD_T, plotW, timeY - PAD_T);
      ctx.clip();

      // Bollinger Bands fill + strokes
      if (overlays.bb) {
        ctx.save();
        ctx.beginPath();
        let started = false;
        for (let i = s0; i < s1; i++) {
          if (!isNum(bb.up[i])) continue;
          const x = X(i - s0), y = Y(bb.up[i]);
          if (!started) { ctx.moveTo(x, y); started = true; } else ctx.lineTo(x, y);
        }
        for (let i = s1 - 1; i >= s0; i--) {
          if (!isNum(bb.dn[i])) continue;
          ctx.lineTo(X(i - s0), Y(bb.dn[i]));
        }
        if (started) {
          ctx.closePath();
          ctx.fillStyle = theme.info;
          ctx.globalAlpha = 0.08;
          ctx.fill();
        }
        const drawBand = (arr, color) => {
          ctx.beginPath();
          let st = false;
          for (let i = s0; i < s1; i++) {
            if (!isNum(arr[i])) continue;
            const x = X(i - s0), y = Y(arr[i]);
            if (!st) { ctx.moveTo(x, y); st = true; } else ctx.lineTo(x, y);
          }
          ctx.strokeStyle = color; ctx.lineWidth = 1; ctx.stroke();
        };
        ctx.globalAlpha = 0.45;
        drawBand(bb.up, theme.info);
        drawBand(bb.dn, theme.info);
        ctx.restore();
      }

      // Volume bars + Candlesticks
      const bw = Math.max(1.5, Math.min(18, stepX * 0.68));
      for (let i = 0; i < n; i++) {
        const r = bar(i);
        const x = X(i);
        const up = r[4] >= r[1];
        const col = up ? theme.up : theme.down;

        // Volume
        if (maxVol > 0 && (r[5] || 0) > 0) {
          const vh = Math.max(1, ((r[5] || 0) / maxVol) * volH);
          ctx.fillStyle = col;
          ctx.globalAlpha = 0.24;
          ctx.fillRect(x - bw / 2, volTop + volH - vh, bw, vh);
          ctx.globalAlpha = 1;
        }

        // Wick
        ctx.strokeStyle = col;
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(Math.round(x) + 0.5, Y(r[2]));
        ctx.lineTo(Math.round(x) + 0.5, Y(r[3]));
        ctx.stroke();

        // Body
        const yTop = Y(Math.max(r[1], r[4]));
        const yBot = Y(Math.min(r[1], r[4]));
        ctx.fillStyle = col;
        ctx.fillRect(x - bw / 2, yTop, bw, Math.max(1.2, yBot - yTop));
      }

      // Line overlays (EMA 20, EMA 50, VWAP)
      const drawLine = (arr, color, width, yOf = Y) => {
        ctx.save();
        ctx.beginPath();
        let st = false;
        for (let i = s0; i < s1; i++) {
          if (!isNum(arr[i])) continue;
          const x = X(i - s0), y = yOf(arr[i]);
          if (!st) { ctx.moveTo(x, y); st = true; } else ctx.lineTo(x, y);
        }
        ctx.strokeStyle = color; ctx.lineWidth = width; ctx.stroke();
        ctx.restore();
      };
      if (overlays.ema20) drawLine(ema20, theme.cyan, 1.5);
      if (overlays.ema50) drawLine(ema50, theme.warn, 1.5);
      if (overlays.vwap) drawLine(vwap, theme.violet, 1.4);

      if (overlays.rsi) {
        const top = timeY - rsiH;
        const rsiY = (value) => top + (1 - value / 100) * rsiH;
        ctx.save();
        ctx.fillStyle = theme.card;
        ctx.fillRect(PAD_L, top, plotW, rsiH);
        ctx.strokeStyle = theme.line;
        line(PAD_L, top + 0.5, axisX, top + 0.5);
        for (const [edge, guide, color] of [[100, 70, theme.up], [0, 30, theme.down]]) {
          const gradient = ctx.createLinearGradient(0, rsiY(edge), 0, rsiY(guide));
          gradient.addColorStop(0, color);
          gradient.addColorStop(1, "transparent");
          ctx.fillStyle = gradient;
          ctx.globalAlpha = 0.19;
          ctx.fillRect(PAD_L, Math.min(rsiY(edge), rsiY(guide)), plotW, Math.abs(rsiY(edge) - rsiY(guide)));
          ctx.globalAlpha = 1;
          ctx.setLineDash([2, 3]);
          ctx.strokeStyle = theme.muted;
          line(PAD_L, rsiY(guide) + 0.5, axisX, rsiY(guide) + 0.5);
        }
        ctx.setLineDash([]);
        drawLine(rsi, theme.cyan, 1.4, rsiY);
        ctx.restore();
      }

      // Position Entry & Stop-Loss horizontal lines
      if (overlays.levels && levels.length) {
        for (const lv of levels) {
          if (lv.px < lo || lv.px > hi) continue;
          const y = Math.round(Y(lv.px)) + 0.5;
          ctx.save();
          ctx.setLineDash([5, 4]);
          ctx.strokeStyle = lv.color || theme.cyan;
          ctx.lineWidth = 1.2;
          ctx.beginPath(); ctx.moveTo(PAD_L, y); ctx.lineTo(w - PAD_R, y); ctx.stroke();
          ctx.setLineDash([]);
          const tag = `${lv.label} ${fmtPx(lv.px)}`;
          const tw = Math.min(plotW - 6, 180, ctx.measureText(tag).width + 12);
          ctx.fillStyle = lv.bg || theme.card;
          ctx.fillRect(PAD_L + 6, y - 9, tw, 18);
          ctx.fillStyle = lv.color || theme.cyan;
          ctx.textAlign = "left"; ctx.textBaseline = "middle";
          if (tw > 12) ctx.fillText(tag, PAD_L + 12, y, tw - 12);
          ctx.restore();
        }
      }

      // Execution Fill Markers
      if (overlays.fills && fills.length) {
        const t0 = bar(0)[0], tStep = n > 1 ? bar(1)[0] - bar(0)[0] : 3600e3;
        const t1 = bar(n - 1)[0] + tStep;
        for (const f of fills) {
          if (f.t < t0 || f.t > t1 || f.px < lo || f.px > hi) continue;
          // Find nearest visible bar
          let best = 0, bestD = Infinity;
          for (let i = 0; i < n; i++) {
            const d = Math.abs(bar(i)[0] - f.t);
            if (d < bestD) { bestD = d; best = i; }
          }
          const x = X(best), y = Y(f.px);
          const buy = f.side === "buy" || f.side === "long";
          ctx.save();
          ctx.fillStyle = buy ? theme.up : theme.down;
          ctx.strokeStyle = theme.bg;
          ctx.lineWidth = 1.2;
          ctx.beginPath();
          if (buy) {
            ctx.moveTo(x, y - 6); ctx.lineTo(x - 5, y + 4); ctx.lineTo(x + 5, y + 4);
          } else {
            ctx.moveTo(x, y + 6); ctx.lineTo(x - 5, y - 4); ctx.lineTo(x + 5, y - 4);
          }
          ctx.closePath(); ctx.fill(); ctx.stroke();
          ctx.restore();
        }
      }

      function priceTag(value, y, bg, fg) {
        ctx.fillStyle = bg;
        ctx.fillRect(axisX + 1, y - 9, PAD_R - 2, 18);
        ctx.fillStyle = fg;
        ctx.font = "700 11px " + MONO;
        ctx.textAlign = "left"; ctx.textBaseline = "middle";
        ctx.fillText(fmtPx(value), axisX + 5, y, PAD_R - 9);
      }

      ctx.restore(); // End data plot clip before right-axis tags.
      if (overlays.rsi) {
        ctx.textAlign = "left"; ctx.textBaseline = "middle";
        ctx.fillStyle = theme.muted;
        for (const guide of [30, 70]) ctx.fillText(String(guide), axisX + 7, timeY - (guide / 100) * rsiH);
      }

      // Live beacon always refers to the newest bar, including when panned back.
      const last = rows[rows.length - 1];
      const liveY = last[4] >= lo && last[4] <= hi ? Y(last[4]) : null;
      if (liveY !== null) {
        const color = last[4] >= last[1] ? theme.up : theme.down;
        ctx.save();
        ctx.setLineDash([2, 3]);
        ctx.strokeStyle = color;
        ctx.globalAlpha = 0.66;
        line(PAD_L, liveY, axisX, liveY);
        ctx.setLineDash([]);
        ctx.globalAlpha = 1;
        ctx.shadowColor = color;
        ctx.shadowBlur = 7;
        priceTag(last[4], liveY, color, theme.bg);
        ctx.restore();
      }

      // Crosshair
      if (state.hoverIdx != null && state.hoverIdx >= s0 && state.hoverIdx < s1) {
        const cx = clamp(Math.round(X(state.hoverIdx - s0)) + 0.5, PAD_L, axisX);
        ctx.save();
        ctx.setLineDash([3, 3]);
        ctx.strokeStyle = theme.muted;
        ctx.lineWidth = 1;
        ctx.beginPath(); ctx.moveTo(cx, PAD_T); ctx.lineTo(cx, h - PAD_B); ctx.stroke();
        if (isNum(state.hoverY) && state.hoverY >= PAD_T && state.hoverY <= PAD_T + priceH) {
          const cy = Math.round(state.hoverY) + 0.5;
          ctx.beginPath(); ctx.moveTo(PAD_L, cy); ctx.lineTo(w - PAD_R, cy); ctx.stroke();
          const pVal = lo + (1 - (cy - PAD_T) / priceH) * (hi - lo);
          ctx.setLineDash([]);
          if (liveY === null || Math.abs(cy - liveY) >= 18) priceTag(pVal, cy, theme.line, theme.text);
        }
        ctx.restore();
      }
    }

    function fraction(clientX, rect) {
      return clamp((clientX - rect.left - PAD_L) / Math.max(1, rect.width - PAD_L - PAD_R), 0, 1);
    }

    function zoom(from, to, scale) {
      const span = state.end - state.start;
      const next = clamp(span * scale, Math.min(12, rows.length), rows.length);
      setView(state.start + from * span - to * next, next);
    }

    let frame = null;
    function redraw() {
      if (frame !== null) return;
      if (typeof W.requestAnimationFrame !== "function") {
        draw();
        return;
      }
      frame = W.requestAnimationFrame(() => { frame = null; draw(); });
    }

    function setHover(e, rect) {
      const x = fraction(e.clientX, rect);
      state.hoverIdx = Math.min(Math.ceil(state.end) - 1, Math.floor(state.start + x * (state.end - state.start)));
      state.hoverY = e.clientY - rect.top;
    }

    const pointers = new Map();
    function gesture() {
      const [a, b] = pointers.values();
      if (!b) return { x: a.clientX, distance: null };
      return {
        x: (a.clientX + b.clientX) / 2,
        distance: Math.max(8, Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY)),
      };
    }

    canvas.addEventListener("pointerdown", (e) => {
      if (e.button !== 0 || pointers.size >= 2) return;
      canvas.setPointerCapture?.(e.pointerId);
      pointers.set(e.pointerId, e);
      state.hoverIdx = state.hoverY = null;
      redraw();
    });
    canvas.addEventListener("pointerenter", () => { rect = null; pointerRect(); });
    canvas.addEventListener("pointermove", (e) => {
      const rect = pointerRect();
      if (pointers.has(e.pointerId)) {
        const before = gesture();
        pointers.set(e.pointerId, e);
        const after = gesture();
        if (after.distance) {
          zoom(fraction(before.x, rect), fraction(after.x, rect), before.distance / after.distance);
        } else {
          const span = state.end - state.start;
          const shift = (before.x - after.x) / Math.max(1, rect.width - PAD_L - PAD_R);
          setView(state.start + shift * span, span);
        }
      } else if (!pointers.size && e.pointerType !== "touch") {
        setHover(e, rect);
      }
      redraw();
    });
    for (const event of ["pointerup", "pointercancel", "lostpointercapture"]) {
      canvas.addEventListener(event, (e) => { pointers.delete(e.pointerId); });
    }
    canvas.addEventListener("pointerleave", () => {
      state.hoverIdx = state.hoverY = null;
      redraw();
    });
    canvas.addEventListener("wheel", (e) => {
      e.preventDefault();
      const rect = pointerRect();
      const anchor = fraction(e.clientX, rect);
      const units = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? rect.height : 1;
      zoom(anchor, anchor, Math.exp(clamp(e.deltaY * units * 0.002, -0.4, 0.4)));
      setHover(e, rect);
      redraw();
    }, { passive: false });
    canvas.addEventListener("dblclick", () => {
      setView(initialStart(), rows.length - initialStart());
      state.hoverIdx = state.hoverY = null;
      redraw();
    });

    // A resize re-measures the box and the HUD; a theme, edition or inline-style change re-resolves the colours.
    const onResize = () => { if (wrap.isConnected === false) { state.dispose(); return; } box = null; hudH = null; rect = null; redraw(); };
    const onTheme = () => { if (wrap.isConnected === false) { state.dispose(); return; } theme = null; box = null; hudH = null; redraw(); };
    const onScroll = () => { rect = null; };
    const ro = typeof W.ResizeObserver === "function" ? new W.ResizeObserver(onResize) : null;
    const mo = typeof W.MutationObserver === "function" ? new W.MutationObserver(onTheme) : null;
    ro?.observe(wrap);
    if (mo && typeof document !== "undefined") {
      mo.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme", "data-edition", "class", "style"] });
      if (document.body) mo.observe(document.body, { attributes: true, attributeFilter: ["data-edition"] });
    }
    if (typeof W.addEventListener === "function") W.addEventListener("scroll", onScroll, { capture: true, passive: true });
    state.dispose = () => {
      ro?.disconnect();
      mo?.disconnect();
      if (typeof W.removeEventListener === "function") W.removeEventListener("scroll", onScroll, { capture: true });
      if (frame !== null) W.cancelAnimationFrame?.(frame);
    };
    draw();
    // An explicit redraw from the caller re-reads the theme tokens and the layout (as a theme switch would).
    return { draw: () => { theme = null; box = null; hudH = null; rect = null; draw(); } };
  }

  W.ApexChart = { mount, calcEMA, calcVWAP, calcBB, calcATR, calcRSI, calcVolumeProfile };
})();
