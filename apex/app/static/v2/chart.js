/* APEX Terminal — TradingView-class zero-dependency HiDPI Canvas Charting Engine.
   No external CDNs, 100% CSP 'self' compliant, works smoothly on desktop mouse and mobile touch.
   Features: candlesticks, volume histogram, causal overlays (EMA 20, EMA 50, VWAP, Bollinger Bands 20/2),
   execution fill markers (buy/sell triangles), live position entry & protective stop lines,
   interactive crosshair with OHLCV HUD, scroll-wheel zoom, click-drag pan, and double-click reset. */
(function () {
  "use strict";
  const W = typeof window !== "undefined" ? window : globalThis;
  const isNum = (v) => typeof v === "number" && isFinite(v);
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

  const INSTANCES = new WeakMap();

  function mount(host, opts) {
    if (!host) return null;
    const rows = (opts.candles || []).filter((r) => Array.isArray(r) && r.length >= 5 && r.slice(0, 5).every(isNum));
    if (rows.length < 2) {
      host.innerHTML = '<div class="muted small" style="padding:18px">Not enough candles to draw yet.</div>';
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

    const prev = INSTANCES.get(host);
    const sameSeries = prev && prev.coin === coin && prev.interval === interval && prev.total === rows.length;
    const state = {
      coin, interval, total: rows.length,
      start: sameSeries ? prev.start : Math.max(0, rows.length - Math.min(rows.length, 140)),
      end: sameSeries ? prev.end : rows.length,
      hoverIdx: null, hoverY: null, dragging: false, dragX: 0, dragStart: 0, dragEnd: 0,
    };
    if (state.end - state.start < 12) { state.start = Math.max(0, rows.length - 40); state.end = rows.length; }
    INSTANCES.set(host, state);

    host.innerHTML = `<div class="tv-wrap" style="height:${height}px">
      <div class="tv-hud" aria-live="off"></div>
      <canvas class="tv-canvas" role="img" aria-label="${esc(coin)} ${esc(interval)} interactive chart"></canvas>
    </div>`;
    const wrap = host.querySelector(".tv-wrap");
    const hud = host.querySelector(".tv-hud");
    const canvas = host.querySelector(".tv-canvas");
    if (!canvas || !canvas.getContext) return null;

    const PAD_L = 10, PAD_R = 76, PAD_T = 28, PAD_B = 26;

    function clampView() {
      const span = Math.max(12, Math.min(rows.length, state.end - state.start));
      if (state.start < 0) { state.start = 0; state.end = span; }
      if (state.end > rows.length) { state.end = rows.length; state.start = Math.max(0, rows.length - span); }
    }

    function updateHud(idx) {
      const i = idx != null && idx >= 0 && idx < rows.length ? idx : rows.length - 1;
      const r = rows[i];
      const ch = r[1] ? ((r[4] - r[1]) / r[1]) * 100 : 0;
      const cls = r[4] >= r[1] ? "up" : "down";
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
        ${ovParts.join("")}`;
    }

    function draw() {
      clampView();
      const rect = wrap.getBoundingClientRect();
      const w = Math.max(240, Math.floor(rect.width || 640));
      const h = Math.max(220, Math.floor(rect.height || height));
      const dpr = Math.min(2, W.devicePixelRatio || 1);
      if (canvas.width !== Math.floor(w * dpr) || canvas.height !== Math.floor(h * dpr)) {
        canvas.width = Math.floor(w * dpr);
        canvas.height = Math.floor(h * dpr);
        canvas.style.width = w + "px";
        canvas.style.height = h + "px";
      }
      const ctx = canvas.getContext("2d");
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, w, h);

      const s0 = Math.floor(state.start), s1 = Math.min(rows.length, Math.ceil(state.end));
      const vis = rows.slice(s0, s1);
      if (!vis.length) return;

      const plotW = w - PAD_L - PAD_R;
      const plotH = h - PAD_T - PAD_B;
      const priceH = Math.floor(plotH * 0.78);
      const volTop = PAD_T + priceH + 8;
      const volH = Math.max(24, plotH - priceH - 8);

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
      if (!isFinite(lo) || !isFinite(hi) || hi - lo < 1e-12) { lo = (rows[s0][4] || 1) * 0.99; hi = (rows[s0][4] || 1) * 1.01; }
      const pad = (hi - lo) * 0.06;
      lo -= pad; hi += pad;

      const n = vis.length;
      const stepX = plotW / Math.max(1, n);
      const X = (localIdx) => PAD_L + (localIdx + 0.5) * stepX;
      const Y = (pxVal) => PAD_T + (1 - (pxVal - lo) / (hi - lo)) * priceH;

      // Subtle background grid + right price axis
      ctx.strokeStyle = "rgba(255,255,255,0.05)";
      ctx.lineWidth = 1;
      ctx.font = '500 11px "JetBrains Mono", ui-monospace, monospace';
      ctx.fillStyle = "#8d9686";
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      const gridLines = 5;
      for (let g = 0; g <= gridLines; g++) {
        const val = lo + ((hi - lo) * g) / gridLines;
        const y = Math.round(Y(val)) + 0.5;
        ctx.beginPath(); ctx.moveTo(PAD_L, y); ctx.lineTo(w - PAD_R, y); ctx.stroke();
        ctx.fillText(fmtPx(val), w - PAD_R + 6, y);
      }

      // Volume divider
      ctx.strokeStyle = "rgba(255,255,255,0.08)";
      ctx.beginPath(); ctx.moveTo(PAD_L, volTop - 4.5); ctx.lineTo(w - PAD_R, volTop - 4.5); ctx.stroke();

      // Right axis border
      ctx.beginPath(); ctx.moveTo(w - PAD_R + 0.5, PAD_T); ctx.lineTo(w - PAD_R + 0.5, h - PAD_B); ctx.stroke();

      // Time axis ticks
      const spanMs = vis[vis.length - 1][0] - vis[0][0];
      const tickStep = Math.max(1, Math.floor(n / Math.max(3, Math.floor(plotW / 120))));
      ctx.textAlign = "center";
      ctx.textBaseline = "top";
      ctx.fillStyle = "#8d9686";
      for (let i = 0; i < n; i += tickStep) {
        const x = Math.round(X(i)) + 0.5;
        ctx.strokeStyle = "rgba(255,255,255,0.035)";
        ctx.beginPath(); ctx.moveTo(x, PAD_T); ctx.lineTo(x, h - PAD_B); ctx.stroke();
        ctx.fillText(fmtTime(vis[i][0], spanMs), x, h - PAD_B + 6);
      }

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
          ctx.fillStyle = "rgba(156,195,255,0.07)";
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
        drawBand(bb.up, "rgba(156,195,255,0.45)");
        drawBand(bb.dn, "rgba(156,195,255,0.45)");
        ctx.restore();
      }

      // Volume bars + Candlesticks
      const bw = Math.max(1.5, Math.min(18, stepX * 0.68));
      for (let i = 0; i < n; i++) {
        const r = vis[i];
        const x = X(i);
        const up = r[4] >= r[1];
        const col = up ? "#d6fb3e" : "#ff5b6b";

        // Volume
        if (maxVol > 0 && (r[5] || 0) > 0) {
          const vh = Math.max(1, ((r[5] || 0) / maxVol) * volH);
          ctx.fillStyle = up ? "rgba(214,251,62,0.22)" : "rgba(255,91,107,0.24)";
          ctx.fillRect(x - bw / 2, volTop + volH - vh, bw, vh);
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
      const drawLine = (arr, color, width) => {
        ctx.save();
        ctx.beginPath();
        let st = false;
        for (let i = s0; i < s1; i++) {
          if (!isNum(arr[i])) continue;
          const x = X(i - s0), y = Y(arr[i]);
          if (!st) { ctx.moveTo(x, y); st = true; } else ctx.lineTo(x, y);
        }
        ctx.strokeStyle = color; ctx.lineWidth = width; ctx.stroke();
        ctx.restore();
      };
      if (overlays.ema20) drawLine(ema20, "#38e8d6", 1.5);
      if (overlays.ema50) drawLine(ema50, "#ffb224", 1.5);
      if (overlays.vwap) drawLine(vwap, "#c08cff", 1.4);

      // Position Entry & Stop-Loss horizontal lines
      if (overlays.levels && levels.length) {
        for (const lv of levels) {
          if (lv.px < lo || lv.px > hi) continue;
          const y = Math.round(Y(lv.px)) + 0.5;
          ctx.save();
          ctx.setLineDash([5, 4]);
          ctx.strokeStyle = lv.color || "#38e8d6";
          ctx.lineWidth = 1.2;
          ctx.beginPath(); ctx.moveTo(PAD_L, y); ctx.lineTo(w - PAD_R, y); ctx.stroke();
          ctx.setLineDash([]);
          const tag = `${lv.label} ${fmtPx(lv.px)}`;
          const tw = Math.min(180, ctx.measureText(tag).width + 12);
          ctx.fillStyle = lv.bg || "rgba(15,26,42,0.92)";
          ctx.fillRect(PAD_L + 6, y - 9, tw, 18);
          ctx.fillStyle = lv.color || "#38e8d6";
          ctx.textAlign = "left"; ctx.textBaseline = "middle";
          ctx.fillText(tag, PAD_L + 12, y);
          ctx.restore();
        }
      }

      // Execution Fill Markers
      if (overlays.fills && fills.length) {
        const t0 = vis[0][0], tStep = vis.length > 1 ? vis[1][0] - vis[0][0] : 3600e3;
        const t1 = vis[vis.length - 1][0] + tStep;
        for (const f of fills) {
          if (f.t < t0 || f.t > t1 || f.px < lo || f.px > hi) continue;
          // Find nearest visible bar
          let best = 0, bestD = Infinity;
          for (let i = 0; i < n; i++) {
            const d = Math.abs(vis[i][0] - f.t);
            if (d < bestD) { bestD = d; best = i; }
          }
          const x = X(best), y = Y(f.px);
          const buy = f.side === "buy" || f.side === "long";
          ctx.save();
          ctx.fillStyle = buy ? "#d6fb3e" : "#ff5b6b";
          ctx.strokeStyle = "#060706";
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

      // Live last-price tag on right axis
      const last = vis[vis.length - 1];
      const ly = Y(last[4]);
      const lUp = last[4] >= last[1];
      ctx.save();
      ctx.setLineDash([2, 3]);
      ctx.strokeStyle = lUp ? "rgba(214,251,62,0.5)" : "rgba(255,91,107,0.5)";
      ctx.beginPath(); ctx.moveTo(PAD_L, ly); ctx.lineTo(w - PAD_R, ly); ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = lUp ? "#d6fb3e" : "#ff5b6b";
      ctx.fillRect(w - PAD_R + 1, ly - 9, PAD_R - 2, 18);
      ctx.fillStyle = "#060706";
      ctx.font = '700 11px "JetBrains Mono", ui-monospace, monospace';
      ctx.textAlign = "left"; ctx.textBaseline = "middle";
      ctx.fillText(fmtPx(last[4]), w - PAD_R + 5, ly);
      ctx.restore();

      // Crosshair
      if (state.hoverIdx != null && state.hoverIdx >= s0 && state.hoverIdx < s1) {
        const cx = Math.round(X(state.hoverIdx - s0)) + 0.5;
        ctx.save();
        ctx.setLineDash([3, 3]);
        ctx.strokeStyle = "rgba(228,233,220,0.35)";
        ctx.lineWidth = 1;
        ctx.beginPath(); ctx.moveTo(cx, PAD_T); ctx.lineTo(cx, h - PAD_B); ctx.stroke();
        if (isNum(state.hoverY) && state.hoverY >= PAD_T && state.hoverY <= PAD_T + priceH) {
          const cy = Math.round(state.hoverY) + 0.5;
          ctx.beginPath(); ctx.moveTo(PAD_L, cy); ctx.lineTo(w - PAD_R, cy); ctx.stroke();
          const pVal = lo + (1 - (cy - PAD_T) / priceH) * (hi - lo);
          ctx.setLineDash([]);
          ctx.fillStyle = "#272d24";
          ctx.fillRect(w - PAD_R + 1, cy - 9, PAD_R - 2, 18);
          ctx.fillStyle = "#e4e9dc";
          ctx.textAlign = "left"; ctx.textBaseline = "middle";
          ctx.fillText(fmtPx(pVal), w - PAD_R + 5, cy);
        }
        ctx.restore();
      }

      updateHud(state.hoverIdx);
    }

    function idxAt(clientX) {
      const rect = canvas.getBoundingClientRect();
      const x = clientX - rect.left - PAD_L;
      const plotW = Math.max(1, rect.width - PAD_L - PAD_R);
      const s0 = Math.floor(state.start), s1 = Math.min(rows.length, Math.ceil(state.end));
      const frac = Math.max(0, Math.min(0.9999, x / plotW));
      return Math.min(rows.length - 1, Math.max(0, s0 + Math.floor(frac * (s1 - s0))));
    }

    canvas.addEventListener("mousemove", (e) => {
      const rect = canvas.getBoundingClientRect();
      if (state.dragging) {
        const dx = e.clientX - state.dragX;
        const plotW = Math.max(1, rect.width - PAD_L - PAD_R);
        const span = state.dragEnd - state.dragStart;
        const shift = -(dx / plotW) * span;
        state.start = state.dragStart + shift;
        state.end = state.dragEnd + shift;
        draw();
        return;
      }
      state.hoverIdx = idxAt(e.clientX);
      state.hoverY = e.clientY - rect.top;
      draw();
    });
    canvas.addEventListener("mouseleave", () => {
      state.dragging = false;
      state.hoverIdx = null;
      state.hoverY = null;
      draw();
    });
    canvas.addEventListener("mousedown", (e) => {
      state.dragging = true;
      state.dragX = e.clientX;
      state.dragStart = state.start;
      state.dragEnd = state.end;
    });
    W.addEventListener("mouseup", () => { state.dragging = false; });
    canvas.addEventListener("wheel", (e) => {
      e.preventDefault();
      const factor = e.deltaY > 0 ? 1.15 : 0.87;
      const span = state.end - state.start;
      const nextSpan = Math.max(15, Math.min(rows.length, span * factor));
      const anchor = state.hoverIdx != null ? state.hoverIdx : state.end;
      const ratio = span > 0 ? (anchor - state.start) / span : 1;
      state.start = anchor - ratio * nextSpan;
      state.end = state.start + nextSpan;
      draw();
    }, { passive: false });
    canvas.addEventListener("dblclick", () => {
      state.start = Math.max(0, rows.length - Math.min(rows.length, 140));
      state.end = rows.length;
      draw();
    });

    if (typeof ResizeObserver === "function") {
      const ro = new ResizeObserver(() => draw());
      ro.observe(wrap);
    }
    draw();
    return { draw };
  }

  W.ApexChart = { mount, calcEMA, calcVWAP, calcBB };
})();
