
/* ------------------------------------------------------------------------------------------ trading desk: the home page (HL_EDGE 84) */
UI.desk = UI.desk || { book: "all", outcome: "all", q: "", openSrc: "live", curve: { "testnet account": true } };
let DESK = null, DESK_SEEN = new Set(), DESK_FIRST = true;
function ring(frac, size = 120, stroke = 10, label = "", sub = "") {
  const r = (size - stroke) / 2, c = 2 * Math.PI * r, v = isNum(frac) ? Math.max(0, Math.min(1, frac)) : 0;
  const tone = !isNum(frac) ? "var(--faint)" : frac >= 0.5 ? "var(--acid)" : "var(--loss)";
  return `<svg class="ring" viewBox="0 0 ${size} ${size}" width="${size}" height="${size}" role="img" aria-label="${esc(label)} ${isNum(frac) ? Math.round(frac * 100) + "%" : "no data"}">
    <circle cx="${size / 2}" cy="${size / 2}" r="${r}" stroke-width="${stroke}" class="ring-bg"/>
    <circle cx="${size / 2}" cy="${size / 2}" r="${r}" stroke-width="${stroke}" stroke="${tone}" class="ring-fg" stroke-dasharray="${(c * v).toFixed(1)} ${c.toFixed(1)}" transform="rotate(-90 ${size / 2} ${size / 2})"/>
    <text x="50%" y="${sub ? "47%" : "53%"}" class="ring-v" style="font-size:${Math.round(size * 0.24)}px">${isNum(frac) ? Math.round(frac * 100) + "%" : "–"}</text>
    ${sub ? `<text x="50%" y="66%" class="ring-s" style="font-size:${Math.max(10, Math.round(size * 0.095))}px">${esc(sub)}</text>` : ""}</svg>`;
}
const signed$ = (v, d = 2) => (isNum(v) ? `<span class="${v > 0 ? "up" : v < 0 ? "down" : ""}">${v > 0 ? "+" : ""}${money(v, d)}</span>` : DASH);
const pf = (v) => (v === null || v === undefined ? DASH : !isFinite(v) ? "∞" : num(v, 2));
function countUp(root) {
  if (!DESK_FIRST || window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  root.querySelectorAll("[data-count]").forEach((el) => {
    const end = Number(el.dataset.count), dec = Number(el.dataset.dec || 2), pre = el.dataset.pre || "", t0 = performance.now();
    const step = (t) => { const k = Math.min(1, (t - t0) / 900), e = 1 - Math.pow(1 - k, 3);
      el.textContent = pre + (end * e).toLocaleString("en-US", { minimumFractionDigits: dec, maximumFractionDigits: dec }); if (k < 1) requestAnimationFrame(step); };
    requestAnimationFrame(step);
  });
}
function dirPill(d, side) {
  const close = /Close|>/.test(d || ""), long = /Long/.test(d || "") ? true : /Short/.test(d || "") ? false : side === "buy";
  return `<span class="dir ${close ? "close" : "open"} ${long ? "long" : "short"}">${esc(d || (side === "buy" ? "Buy" : "Sell"))}</span>`;
}
pages.desk = async () => {
  const D = (DESK = await api("/api/desk")), L = D.live || {}, P = D.paper || {}, S = UI.desk;
  const liveSt = L.stats || {}, papSt = P.stats || {};
  const allClosed = D.closed || [];
  const allWins = allClosed.filter((c) => c.pnl > 0).length, allN = allClosed.length;
  const books = [
    ...(L.ok ? [{ book: "testnet account", stats: liveSt, upnl: L.upnl, live: true }] : []),
    { book: "all paper books", stats: papSt, upnl: P.upnl, all: true },
    ...(P.books || []),
  ];
  const curveNames = Object.keys(D.curves || {});
  const hero = `<section class="hud hero">
      <div class="hero-main">
        <div class="hero-tag"><span class="live-dot"></span>LIVE <span class="muted">· ${esc(L.venue || "Hyperliquid testnet")} · ${esc(D.testnet_runner || "")}</span></div>
        <div class="hero-eq"><span data-count="${L.equity || 0}" data-pre="$">${money(L.equity)}</span></div>
        <div class="hero-sub">account equity${L.ok ? "" : ` · <span class="down">${esc(L.error || "unreachable")}</span>`}</div>
        <div class="hero-row">
          <div><span>Unrealized</span><b>${signed$(L.upnl)}</b></div>
          <div><span>Realized, net of fees</span><b>${signed$(liveSt.realized)}</b></div>
          <div><span>Fees paid</span><b>${money(liveSt.fees)}</b></div>
          <div><span>Open positions</span><b>${num((L.open || []).length, 0)}</b></div>
        </div>
      </div>
      <div class="hero-ring">${ring(allN ? allWins / allN : null, 168, 13, "Combined win rate", `${allWins} of ${allN} won`)}<div class="ring-cap">combined win rate<br><span class="muted">every closed position, live and paper</span></div></div>
      <div class="hero-side">
        <div class="kpi"><span>Live win rate</span><b>${isNum(liveSt.win_rate) ? Math.round(liveSt.win_rate * 100) + "%" : DASH}</b><i>${num(liveSt.closed || 0, 0)} closed</i></div>
        <div class="kpi"><span>Paper win rate</span><b>${isNum(papSt.win_rate) ? Math.round(papSt.win_rate * 100) + "%" : DASH}</b><i>${num(papSt.closed || 0, 0)} closed · 11 books</i></div>
        <div class="kpi"><span>Profit factor, live</span><b>${pf(liveSt.profit_factor)}</b><i>gross wins ÷ gross losses</i></div>
        <div class="kpi"><span>Best / worst, live</span><b>${signed$(liveSt.best, 0)} <span class="faint">/</span> ${signed$(liveSt.worst, 0)}</b><i>one closed position</i></div>
      </div>
    </section>`;
  const chart = `<section class="hud panel desk-chart"><div class="panel-head"><h2>Equity</h2><div class="chips">${curveNames.map((n) => `<button class="chip ${S.curve[n] !== false ? "on" : ""}" data-curve="${esc(n)}">${esc(n === "testnet account" ? "Testnet account" : n + " (paper)")}</button>`).join("")}</div></div><div id="desk-curve"></div><div class="small muted">Growth of each book since its first recorded pass. Hover for values.</div></section>`;
  const feed = (L.feed || []).slice(0, 40);
  const newIds = new Set(feed.map((f) => f.t + f.coin + f.qty));
  const feedHtml = `<section class="hud panel desk-feed"><div class="panel-head"><h2><span class="live-dot"></span>Live trades</h2><span class="hint">${esc(L.venue || "")} · ${num(L.fills || 0, 0)} fills · refreshes every 15 s</span></div>
      <div class="feed">${feed.map((f) => { const id = f.t + f.coin + f.qty, fresh = !DESK_FIRST && !DESK_SEEN.has(id);
        return `<div class="feed-row ${fresh ? "flash" : ""}"><span class="ft">${esc(when(f.t + "Z"))}</span><b class="fc">${esc(f.coin)}</b>${dirPill(f.dir, f.side)}<span class="fq">${money(f.usd, 0)} <i>@ ${num(f.px, f.px < 1 ? 5 : 2)}</i></span><span class="fp">${f.pnl !== null && f.pnl !== undefined ? signed$(f.pnl) : '<span class="faint">open</span>'}</span></div>`; }).join("") || '<div class="empty">No fills on the account yet.</div>'}</div></section>`;
  DESK_SEEN = newIds;
  const maxAbs = Math.max(1, ...books.map((b) => Math.abs((b.stats || {}).realized || 0) + Math.abs(b.upnl || 0)));
  const board = `<section class="hud panel"><div class="panel-head"><h2>Win rate by book</h2><span class="hint">tap a book to see its closed positions</span></div>
      <div class="board">${books.map((b) => { const s = b.stats || {}, tot = (s.realized || 0) + (b.upnl || 0);
        return `<button class="board-row ${S.book === b.book ? "on" : ""} ${b.live ? "live" : ""} ${b.all ? "all" : ""}" data-book="${esc(b.all ? "paper" : b.book)}">
          ${ring(s.win_rate, 46, 5)}
          <span class="bn"><b>${esc(b.book)}</b><i>${num(s.closed || 0, 0)} closed · ${num(s.wins || 0, 0)} won${isNum(s.profit_factor) || s.profit_factor === Infinity ? " · PF " + pf(s.profit_factor) : ""}</i></span>
          <span class="bv"><span>realized</span>${signed$(s.realized, 0)}</span>
          <span class="bv"><span>open P&L</span>${signed$(b.upnl, 0)}</span>
          <span class="bbar"><span class="${tot >= 0 ? "pos" : "neg"}" style="width:${Math.min(100, (Math.abs(tot) / maxAbs) * 100).toFixed(1)}%"></span></span></button>`; }).join("")}</div></section>`;
  const opens = S.openSrc === "live" ? (L.open || []) : (D.open || []);
  const openHtml = `<section class="hud panel"><div class="panel-head"><h2>Open positions</h2><div class="seg"><button data-open="live" class="${S.openSrc === "live" ? "on" : ""}">Live account</button><button data-open="paper" class="${S.openSrc === "paper" ? "on" : ""}">Paper books</button></div></div>
      ${table([{ h: "Position", f: (p) => `<b>${esc(p.coin)}</b> <span class="dir open ${p.side === "long" ? "long" : "short"}">${p.side}</span>${S.openSrc === "paper" ? `<div class="small muted">${esc(p.book)}</div>` : ""}`, sort: (p) => p.coin },
               { h: "Size", n: 1, f: (p) => money(p.value, 0), sort: (p) => p.value || 0 }, { h: "Entry", n: 1, f: (p) => num(p.entry, p.entry < 1 ? 5 : 2) }, { h: "Mark", n: 1, f: (p) => num(p.mark, p.mark < 1 ? 5 : 2) },
               { h: "Open P&L", n: 1, f: (p) => signed$(p.upnl), sort: (p) => p.upnl || 0 }], opens.slice(0, 60), { empty: "No open positions.", scroll: true })}</section>`;
  const fl = allClosed.filter((c) => (S.book === "all" || (S.book === "paper" ? c.book !== "testnet account" : c.book === S.book)) && (S.outcome === "all" || (S.outcome === "win" ? c.pnl > 0 : c.pnl < 0)) && (!S.q || String(c.coin).toLowerCase().includes(S.q.toLowerCase())));
  const fs = fl.length ? { n: fl.length, w: fl.filter((c) => c.pnl > 0).length, sum: fl.reduce((a, c) => a + c.pnl, 0) } : null;
  const closedHtml = `<section class="hud panel" id="desk-closed"><div class="panel-head"><h2>Closed positions</h2>
        <div class="actions"><select id="dk-book">${[["all", "All books"], ["paper", "All paper books"], ...books.filter((b) => !b.all).map((b) => [b.book, b.book])].map(([v, l]) => `<option value="${esc(v)}" ${S.book === v ? "selected" : ""}>${esc(l)}</option>`).join("")}</select>
        <div class="seg">${[["all", "All"], ["win", "Wins"], ["loss", "Losses"]].map(([v, l]) => `<button data-outcome="${v}" class="${S.outcome === v ? "on" : ""}">${l}</button>`).join("")}</div>
        <input id="dk-q" placeholder="Coin" value="${esc(S.q)}" autocomplete="off"></div></div>
      <div class="closed-sum">${fs ? `<span><b>${fs.n}</b> positions</span><span><b>${Math.round((fs.w / fs.n) * 100)}%</b> won</span><span>${signed$(fs.sum)} total</span>` : '<span class="muted">Nothing matches.</span>'}</div>
      ${table([{ h: "Closed", f: (c) => `<span class="small">${esc(when((c.closed || "") + (String(c.closed).endsWith("Z") ? "" : "Z")))}</span>`, sort: (c) => c.closed || "" },
               { h: "Book", f: (c) => `<span class="small ${c.book === "testnet account" ? "acid" : "muted"}">${esc(c.book)}</span>`, sort: (c) => c.book },
               { h: "Coin", f: (c) => `<b>${esc(c.coin)}</b> <span class="dir open ${c.side === "long" ? "long" : "short"}">${c.side}</span>`, sort: (c) => c.coin },
               { h: "Entry → exit", n: 1, f: (c) => `${isNum(c.entry) ? num(c.entry, c.entry < 1 ? 5 : 2) + " → " : ""}${num(c.exit, c.exit < 1 ? 5 : 2)}` },
               { h: "P&L", n: 1, f: (c) => signed$(c.pnl), sort: (c) => c.pnl }, { h: "Return", n: 1, f: (c) => pct(c.ret), sort: (c) => c.ret ?? 0 }], fl.slice(0, 200), { empty: "No closed positions match.", scroll: true })}</section>`;
  const strat = (D.strategies || []).filter((s) => isNum(s.win_rate) && s.days >= 3).sort((a, b) => b.win_rate - a.win_rate || b.total - a.total);
  const stratHtml = `<section class="hud panel"><div class="panel-head"><h2>Strategies: winning days</h2><span class="hint">${strat.length} strategies scored daily, no orders · share of days that made money</span></div>
      <div class="strat-grid">${strat.slice(0, 48).map((s) => `<div class="strat">${ring(s.win_rate, 54, 6)}<div><b>${esc(s.name)}</b><i>${s.up} of ${s.up + s.down} days · ${pct(s.total)}</i></div></div>`).join("")}</div></section>`;
  view.innerHTML = `<div class="desk">${head("Trading desk", `Every trade the system makes: the live account's real fills from Hyperliquid, and the eleven paper books rebuilt from their own fills. Live P&L is net of fees; paper trade P&L leaves out funding and fees, which are in each book's equity.`)}
    ${hero}<div class="desk-grid">${chart}${feedHtml}</div>${board}<div class="desk-grid">${openHtml}${closedHtml}</div>${stratHtml}</div>`;
  const drawCurve = () => {
    const ser = curveNames.filter((n) => S.curve[n] !== false && (D.curves[n] || []).length > 1).map((n, i) => ({ name: n === "testnet account" ? "Testnet account" : n + " (paper)", points: growth(D.curves[n]).map((p) => [p[0], p[1] - 1]), color: i ? "#7aa7ff" : ACID }));
    lineChart($("#desk-curve"), ser, { height: 230, area: true, fmt: (v) => (v * 100).toFixed(2) + "%", empty: "The curve appears after the first passes." });
  };
  drawCurve();
  countUp(view);
  DESK_FIRST = false;
  view.querySelectorAll("[data-curve]").forEach((b) => (b.onclick = () => { S.curve[b.dataset.curve] = S.curve[b.dataset.curve] === false; b.classList.toggle("on"); drawCurve(); }));
  view.querySelectorAll("[data-book]").forEach((b) => (b.onclick = () => { S.book = S.book === b.dataset.book ? "all" : b.dataset.book; pages.desk().then(() => $("#desk-closed").scrollIntoView({ behavior: "smooth", block: "start" })); }));
  view.querySelectorAll("[data-open]").forEach((b) => (b.onclick = () => { S.openSrc = b.dataset.open; pages.desk(); }));
  view.querySelectorAll("[data-outcome]").forEach((b) => (b.onclick = () => { S.outcome = b.dataset.outcome; pages.desk(); }));
  const bk = $("#dk-book"); if (bk) bk.onchange = () => { S.book = bk.value; pages.desk(); };
  const q = $("#dk-q"); if (q) { let tq; q.oninput = () => { clearTimeout(tq); tq = setTimeout(() => { S.q = q.value.trim(); pages.desk().then(() => { const n = $("#dk-q"); n.focus(); n.setSelectionRange(n.value.length, n.value.length); }); }, 250); }; }
};
