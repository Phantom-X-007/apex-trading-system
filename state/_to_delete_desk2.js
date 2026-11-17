/* ------------------------------------------------------------------------------------------ trading desk: the home page (HL_EDGE 84) */
UI.desk = UI.desk || { tab: "live", win: "2d", book: "all", outcome: "all", q: "", sortClosed: "new", rankBy: "pnl", stratBy: "ret", more: {} };
let DESK = null, DESK_SEEN = new Set(), DESK_FIRST = true;
const WIN_LABEL = { "1d": "24 hours", "2d": "2 days", "7d": "7 days", all: "All time" };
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
const px = (v) => num(v, isNum(v) && Math.abs(v) < 1 ? 5 : 2);
const zt = (t) => when(String(t || "").endsWith("Z") ? t : t + "Z");
function countUp(root) {
  if (!DESK_FIRST || window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  root.querySelectorAll("[data-count]").forEach((el) => {
    const end = Number(el.dataset.count), t0 = performance.now();
    const step = (t) => { const k = Math.min(1, (t - t0) / 900), e = 1 - Math.pow(1 - k, 3); el.textContent = money(end * e); if (k < 1) requestAnimationFrame(step); else el.textContent = money(end); };
    requestAnimationFrame(step);
  });
}
function dirPill(d, side) {
  const close = /Close|>/.test(d || ""), long = /Long/.test(d || "") ? true : /Short/.test(d || "") ? false : side === "buy";
  return `<span class="dir ${close ? "close" : "open"} ${long ? "long" : "short"}">${esc(d || (side === "buy" ? "Buy" : "Sell"))}</span>`;
}
const moreBtn = (key, shown, total) => (total > shown ? `<button class="ghost small more-btn" data-more="${key}">Show ${Math.min(total - shown, shown)} more of ${total - shown}</button>` : "");
function closedTable(rows, withBook) {
  return table([{ h: "Closed", f: (c) => `<span class="small">${zt(c.closed)}</span>`, sort: (c) => c.closed || "" },
    ...(withBook ? [{ h: "Book", f: (c) => `<span class="small muted">${esc(c.book)}</span>`, sort: (c) => c.book }] : []),
    { h: "Position", f: (c) => `<b>${esc(c.coin)}</b> <span class="dir open ${c.side === "long" ? "long" : "short"}">${c.side}</span>`, sort: (c) => c.coin },
    { h: "Entry → exit", n: 1, f: (c) => `${isNum(c.entry) ? px(c.entry) + " → " : ""}${px(c.exit)}` },
    { h: "P&L", n: 1, f: (c) => signed$(c.pnl), sort: (c) => c.pnl }, { h: "Return", n: 1, f: (c) => pct(c.ret), sort: (c) => c.ret ?? 0 }], rows, { empty: "No closed positions match." });
}
function openTable(rows, withBook) {
  return table([{ h: "Position", f: (p) => `<b>${esc(p.coin)}</b> <span class="dir open ${p.side === "long" ? "long" : "short"}">${p.side}</span>${withBook ? `<div class="small muted">${esc(p.book)}</div>` : ""}`, sort: (p) => p.coin },
    { h: "Size", n: 1, f: (p) => money(p.value, 0), sort: (p) => p.value || 0 }, { h: "Entry", n: 1, f: (p) => px(p.entry) }, { h: "Mark", n: 1, f: (p) => px(p.mark) },
    { h: "Open P&L", n: 1, f: (p) => signed$(p.upnl), sort: (p) => p.upnl || 0 }], rows, { empty: "No open positions." });
}
pages.desk = async () => {
  const D = (DESK = await api("/api/desk")), S = UI.desk;
  const A = D.active === "mainnet" ? D.mainnet : D.live, real = D.active === "mainnet";
  const W = ((A.windows || {})[S.win]) || A.stats || {};
  const winSeg = `<div class="seg period">${Object.entries(WIN_LABEL).map(([k, l]) => `<button data-win="${k}" class="${S.win === k ? "on" : ""}">${l}</button>`).join("")}</div>`;
  const hero = `<section class="hud hero ${real ? "real" : ""}">
      <div class="hero-main">
        <div class="hero-tag"><span class="live-dot"></span>${real ? "LIVE · REAL MONEY" : "LIVE · TESTNET"} <span class="muted">· ${esc(A.venue || "")}${D.testnet_runner && !real ? " · " + esc(D.testnet_runner) : ""}</span></div>
        <div class="hero-eq"><span data-count="${A.equity || 0}">${money(A.equity)}</span></div>
        <div class="hero-sub">account equity${A.ok ? (isNum(A.spot_value) && A.spot_value > 1 ? ` · perp ${money(A.perp_value, 0)} + spot ${money(A.spot_value, 0)}` : "") : ` · <span class="down">${esc(A.error || "unreachable")}</span>`}</div>
        <div class="hero-period">${winSeg}<span class="small muted">${S.win === "all" ? `since ${esc(A.first || "the first fill")}` : "closed positions, fills, fees and funding in this period"}</span></div>
        <div class="hero-row">
          <div class="big"><span>Net realized</span><b>${signed$(W.net_realized)}</b><i>closed P&L − fees + funding</i></div>
          <div><span>Closed P&L</span><b>${signed$(W.closed_pnl)}</b></div>
          <div><span>Fees</span><b>${isNum(W.fees) ? "−" + money(W.fees) : DASH}</b></div>
          <div><span>Funding</span><b>${signed$(W.funding)}</b></div>
          <div><span>Open P&L now</span><b>${signed$(A.upnl)}</b></div>
          <div><span>Open positions</span><b>${num((A.open || []).length, 0)}</b></div>
        </div>
      </div>
      <div class="hero-ring">${ring(W.win_rate, 168, 13, "Win rate", `${W.wins || 0} of ${W.closed || 0} won`)}<div class="ring-cap">win rate, ${esc(WIN_LABEL[S.win].toLowerCase())}<br><span class="muted">closed positions, net of fees</span></div></div>
      <div class="hero-side">
        <div class="kpi"><span>Closed positions</span><b>${num(W.closed || 0, 0)}</b><i>${num(W.wins || 0, 0)} won · ${num(W.losses || 0, 0)} lost</i></div>
        <div class="kpi"><span>Profit factor</span><b>${pf(W.profit_factor)}</b><i>gross wins ÷ gross losses</i></div>
        <div class="kpi"><span>Average win / loss</span><b>${signed$(W.avg_win)} <span class="faint">/</span> ${signed$(W.avg_loss)}</b><i>per closed position</i></div>
        <div class="kpi"><span>Best / worst</span><b>${signed$(W.best)} <span class="faint">/</span> ${signed$(W.worst)}</b><i>one closed position</i></div>
      </div>
    </section>
    ${real ? "" : `<div class="hint-line">Real money: ${D.mainnet && D.mainnet.ok ? (D.mainnet_armed ? "armed" : "connected, not armed") : "not connected yet"}. The figures above switch to the mainnet account the moment it is armed.</div>`}`;
  const tabs = [["live", "Live"], ["positions", "Positions"], ["books", "Paper books"], ["strategies", "Strategies"]];
  const tabBar = `<div class="desk-tabs" role="tablist">${tabs.map(([k, l]) => `<button role="tab" aria-selected="${S.tab === k}" data-dtab="${k}" class="${S.tab === k ? "on" : ""}">${l}</button>`).join("")}</div>`;
  let body = "";
  if (S.tab === "live") {
    const curveNames = Object.keys(D.curves || {});
    S.curve = S.curve || { "testnet account": true };
    const feedAll = A.feed || [], nFeed = 12 * (S.more.feed || 1), feed = feedAll.slice(0, nFeed);
    const feedHtml = `<section class="hud panel desk-feed"><div class="panel-head"><h2><span class="live-dot"></span>Live trades</h2><span class="hint">${num(A.fills || 0, 0)} fills · refreshes every 15 s</span></div>
      <div class="feed">${feed.map((f) => { const id = f.t + f.coin + f.qty, fresh = !DESK_FIRST && !DESK_SEEN.has(id);
        return `<div class="feed-row ${fresh ? "flash" : ""}"><span class="ft">${zt(f.t)}</span><b class="fc">${esc(f.coin)}</b>${dirPill(f.dir, f.side)}<span class="fq">${money(f.usd, 0)} <i>@ ${px(f.px)}</i></span><span class="fp">${f.pnl !== null && f.pnl !== undefined ? signed$(f.pnl) : '<span class="faint">open</span>'}</span></div>`; }).join("") || '<div class="empty">No fills on the account yet.</div>'}</div>${moreBtn("feed", feed.length, feedAll.length)}</section>`;
    DESK_SEEN = new Set(feedAll.slice(0, 40).map((f) => f.t + f.coin + f.qty));
    body = `<div class="desk-grid"><section class="hud panel desk-chart"><div class="panel-head"><h2>Equity</h2><div class="chips">${curveNames.map((n) => `<button class="chip ${S.curve[n] !== false ? "on" : ""}" data-curve="${esc(n)}">${esc(n === "testnet account" ? "Testnet account" : n + " (paper)")}</button>`).join("")}</div></div><div id="desk-curve"></div><div class="small muted">Growth since each book's first recorded pass. Hover for values.</div></section>${feedHtml}</div>`;
  } else if (S.tab === "positions") {
    const iso = (W.since || "");
    const cl = (A.closed || []).filter((c) => (S.win === "all" || (c.closed || "") >= iso) && (S.outcome === "all" || (S.outcome === "win" ? c.pnl > 0 : c.pnl < 0)) && (!S.q || String(c.coin).toLowerCase().includes(S.q.toLowerCase())));
    const sorted = [...cl].sort(S.sortClosed === "best" ? (a, b) => b.pnl - a.pnl : S.sortClosed === "worst" ? (a, b) => a.pnl - b.pnl : (a, b) => (b.closed || "").localeCompare(a.closed || ""));
    const nC = 25 * (S.more.closed || 1);
    const sum = cl.length ? `<span><b>${cl.length}</b> positions</span><span><b>${Math.round((cl.filter((c) => c.pnl > 0).length / cl.length) * 100)}%</b> won</span><span>${signed$(cl.reduce((a, c) => a + c.pnl, 0))} net</span>` : '<span class="muted">Nothing matches.</span>';
    const op = [...(A.open || [])].sort((a, b) => (b.upnl || 0) - (a.upnl || 0)), nO = 15 * (S.more.open || 1);
    body = `<section class="hud panel"><div class="panel-head"><h2>Open positions</h2><span class="hint">${esc(A.book || "")} · best to worst open P&L</span></div>${openTable(op.slice(0, nO))}${moreBtn("open", Math.min(nO, op.length), op.length)}</section>
      <section class="hud panel" id="desk-closed"><div class="panel-head"><h2>Closed positions</h2><span class="hint">${esc(WIN_LABEL[S.win].toLowerCase())} · net of fees</span></div>
        <div class="filters"><div class="seg">${[["all", "All"], ["win", "Wins"], ["loss", "Losses"]].map(([v, l]) => `<button data-outcome="${v}" class="${S.outcome === v ? "on" : ""}">${l}</button>`).join("")}</div>
          <div class="seg">${[["new", "Newest"], ["best", "Best"], ["worst", "Worst"]].map(([v, l]) => `<button data-sortc="${v}" class="${S.sortClosed === v ? "on" : ""}">${l}</button>`).join("")}</div>
          <input id="dk-q" placeholder="Coin" value="${esc(S.q)}" autocomplete="off" inputmode="search"></div>
        <div class="closed-sum">${sum}</div>${closedTable(sorted.slice(0, nC))}${moreBtn("closed", Math.min(nC, sorted.length), sorted.length)}</section>`;
  } else if (S.tab === "books") {
    const P = D.paper || {};
    const key = S.rankBy === "win" ? (b) => (b.stats || {}).win_rate ?? -1 : (b) => ((b.stats || {}).realized || 0) + (b.upnl || 0);
    const ranked = [...(P.books || [])].sort((a, b) => key(b) - key(a));
    const maxAbs = Math.max(1, ...ranked.map((b) => Math.abs(((b.stats || {}).realized || 0) + (b.upnl || 0))));
    const board = `<section class="hud panel"><div class="panel-head"><h2>Paper books, best to worst</h2><div class="seg">${[["pnl", "By P&L"], ["win", "By win rate"]].map(([v, l]) => `<button data-rank="${v}" class="${S.rankBy === v ? "on" : ""}">${l}</button>`).join("")}</div></div>
      <p class="small muted" style="margin:0 0 10px">Simulated $10,000 books at real prices, no money. P&L here is trade P&L: realized on closed positions plus open P&L now; funding and fees are in each book's equity. Tap a book for its closed positions.</p>
      <div class="board">${ranked.map((b, i) => { const s = b.stats || {}, tot = (s.realized || 0) + (b.upnl || 0);
        return `<button class="board-row ${S.book === b.book ? "on" : ""}" data-book="${esc(b.book)}"><span class="rank">${i + 1}</span>
          ${ring(s.win_rate, 46, 5)}
          <span class="bn"><b>${esc(b.book)}</b><i>${num(s.closed || 0, 0)} closed · ${num(s.wins || 0, 0)} won${s.closed ? " · PF " + pf(s.profit_factor) : ""}</i></span>
          <span class="bv"><span>trade P&L</span>${signed$(tot, 0)}</span>
          <span class="bbar"><span class="${tot >= 0 ? "pos" : "neg"}" style="width:${Math.min(100, (Math.abs(tot) / maxAbs) * 100).toFixed(1)}%"></span></span></button>`; }).join("")}</div></section>`;
    const fl = (D.closed || []).filter((c) => S.book === "all" || c.book === S.book), nB = 25 * (S.more.bclosed || 1);
    const ps = P.stats || {};
    body = board + `<section class="hud panel" id="desk-closed"><div class="panel-head"><h2>${S.book === "all" ? "All paper books" : esc(S.book)}: closed positions</h2>${S.book !== "all" ? '<button class="ghost small" data-book="all">Show all books</button>' : `<span class="hint">${num(ps.closed || 0, 0)} closed · ${isNum(ps.win_rate) ? Math.round(ps.win_rate * 100) + "% won" : ""}</span>`}</div>${closedTable(fl.slice(0, nB), S.book === "all")}${moreBtn("bclosed", Math.min(nB, fl.length), fl.length)}</section>`;
  } else {
    const all = (D.strategies || []).filter((s) => isNum(s.win_rate) && s.days >= 3);
    const ranked = all.sort(S.stratBy === "win" ? (a, b) => b.win_rate - a.win_rate || b.total - a.total : (a, b) => b.total - a.total);
    const nS = 30 * (S.more.strat || 1);
    body = `<section class="hud panel"><div class="panel-head"><h2>Strategies, best to worst</h2><div class="seg">${[["ret", "By return"], ["win", "By winning days"]].map(([v, l]) => `<button data-strat="${v}" class="${S.stratBy === v ? "on" : ""}">${l}</button>`).join("")}</div></div>
      <p class="small muted" style="margin:0 0 10px">Every strategy scored forward on paper each day, no orders. The ring is its share of days that made money.</p>
      <div class="strat-list">${ranked.slice(0, nS).map((s, i) => `<div class="strat"><span class="rank">${i + 1}</span>${ring(s.win_rate, 48, 5)}<div class="sn"><b>${esc(s.name)}</b><i>${s.up} of ${s.up + s.down} days up · worst day ${pct(s.worst)}</i></div><div class="sv">${pct(s.total)}<i>max DD ${pct(s.max_dd, 2, false)}</i></div></div>`).join("")}</div>${moreBtn("strat", Math.min(nS, ranked.length), ranked.length)}</section>`;
  }
  view.innerHTML = `<div class="desk">${head("Trading desk", real ? "The real-money account, straight from Hyperliquid mainnet." : "The live testnet account, straight from Hyperliquid. Real money appears here once mainnet is armed.")}${hero}${tabBar}${body}</div>`;
  if (S.tab === "live") {
    const curveNames = Object.keys(D.curves || {});
    const drawCurve = () => {
      const ser = curveNames.filter((n) => S.curve[n] !== false && (D.curves[n] || []).length > 1).map((n, i) => ({ name: n === "testnet account" ? "Testnet account" : n + " (paper)", points: growth(D.curves[n]).map((p) => [p[0], p[1] - 1]), color: n === "testnet account" ? ACID : "#7aa7ff" }));
      lineChart($("#desk-curve"), ser, { height: 230, area: true, fmt: (v) => (v * 100).toFixed(2) + "%", empty: "The curve appears after the first passes." });
    };
    drawCurve();
    view.querySelectorAll("[data-curve]").forEach((b) => (b.onclick = () => { S.curve[b.dataset.curve] = S.curve[b.dataset.curve] === false; b.classList.toggle("on"); drawCurve(); }));
  }
  countUp(view);
  DESK_FIRST = false;
  const again = () => pages.desk();
  view.querySelectorAll("[data-dtab]").forEach((b) => (b.onclick = () => { S.tab = b.dataset.dtab; S.more = {}; again(); }));
  view.querySelectorAll("[data-win]").forEach((b) => (b.onclick = () => { S.win = b.dataset.win; again(); }));
  view.querySelectorAll("[data-more]").forEach((b) => (b.onclick = () => { S.more[b.dataset.more] = (S.more[b.dataset.more] || 1) + 1; again(); }));
  view.querySelectorAll("[data-outcome]").forEach((b) => (b.onclick = () => { S.outcome = b.dataset.outcome; S.more.closed = 1; again(); }));
  view.querySelectorAll("[data-sortc]").forEach((b) => (b.onclick = () => { S.sortClosed = b.dataset.sortc; again(); }));
  view.querySelectorAll("[data-rank]").forEach((b) => (b.onclick = () => { S.rankBy = b.dataset.rank; again(); }));
  view.querySelectorAll("[data-strat]").forEach((b) => (b.onclick = () => { S.stratBy = b.dataset.strat; again(); }));
  view.querySelectorAll("[data-book]").forEach((b) => (b.onclick = () => { S.book = S.book === b.dataset.book ? "all" : b.dataset.book; S.more.bclosed = 1; again().then(() => { const c = $("#desk-closed"); if (c && S.book !== "all") c.scrollIntoView({ behavior: "smooth", block: "start" }); }); }));
  const q = $("#dk-q"); if (q) { let tq; q.oninput = () => { clearTimeout(tq); tq = setTimeout(() => { S.q = q.value.trim(); again().then(() => { const n = $("#dk-q"); if (n) { n.focus(); n.setSelectionRange(n.value.length, n.value.length); } }); }, 300); }; }
};
