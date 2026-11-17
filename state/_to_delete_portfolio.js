/* ------------------------------------------------------------------------------------------ portfolio: accounts and the builder (HL_EDGE 86) */
UI.pf = UI.pf || { picks: null, method: "rp", capital: 5000, showVariants: false };
let PF = null;
const pfStd = (a) => { const m = a.reduce((x, y) => x + y, 0) / a.length; return Math.sqrt(a.reduce((x, y) => x + (y - m) ** 2, 0) / Math.max(1, a.length - 1)); };
const pfMean = (a) => a.reduce((x, y) => x + y, 0) / a.length;
function pfCorr(a, b) { const ma = pfMean(a), mb = pfMean(b); let n = 0, da = 0, db = 0; for (let i = 0; i < a.length; i++) { n += (a[i] - ma) * (b[i] - mb); da += (a[i] - ma) ** 2; db += (b[i] - mb) ** 2; } return da && db ? n / Math.sqrt(da * db) : 0; }
function pfAlign(names) {
  const R = PF.returns, idx = R.dates.map((_, i) => i).filter((i) => names.every((n) => R.series[n] && R.series[n][i] !== null && R.series[n][i] !== undefined));
  return { dates: idx.map((i) => R.dates[i]), cols: Object.fromEntries(names.map((n) => [n, idx.map((i) => R.series[n][i])])) };
}
function pfStats(r) {
  if (r.length < 2) return { days: r.length };
  let eq = 1, pk = 1, dd = 0; for (const x of r) { eq *= 1 + x; pk = Math.max(pk, eq); dd = Math.max(dd, 1 - eq / pk); }
  const m = pfMean(r), sd = pfStd(r);
  return { days: r.length, total: eq - 1, ann: m * 365, vol: sd * Math.sqrt(365), sharpe: sd ? (m / sd) * Math.sqrt(365) : null, maxdd: dd, up: r.filter((x) => x > 0).length / r.length };
}
function pfWeights(names, cols, method) {
  const sd = names.map((n) => pfStd(cols[n]) || 1e-6), mu = names.map((n) => pfMean(cols[n]));
  let w = method === "eq" ? names.map(() => 1) : method === "rp" ? sd.map((s) => 1 / s) : mu.map((m, i) => Math.max(0, m) / (sd[i] ** 2));
  if (w.every((x) => x <= 0)) w = names.map(() => 1);
  const cap = names.length > 2 ? 0.4 : 1;                                   // no strategy above 40 % of the portfolio
  for (let k = 0; k < 6; k++) { const s = w.reduce((a, b) => a + b, 0); w = w.map((x) => x / s); if (w.every((x) => x <= cap + 1e-9)) break; w = w.map((x) => Math.min(x, cap)); }
  const s = w.reduce((a, b) => a + b, 0); return w.map((x) => x / s);
}
function pfSuggest() {
  const R = PF.returns, M = R.meta || {};
  const base = Object.keys(R.series).filter((n) => !(M[n] || {}).variant && R.series[n].filter((v) => v !== null).length >= 5);
  const sh = (n) => { const r = R.series[n].filter((v) => v !== null); const s = pfStd(r); return s ? pfMean(r) / s : -9; };
  const ranked = base.sort((a, b) => sh(b) - sh(a)), picks = [];
  for (const n of ranked) { if (picks.length >= 6) break; if (sh(n) <= 0) break; const al = pfAlign([...picks, n]); if (al.dates.length < 4) continue; if (picks.every((p) => Math.abs(pfCorr(al.cols[p], al.cols[n])) < 0.7)) picks.push(n); }
  return picks;
}
function heatmap(names, cols) {
  const n = names.length, cell = Math.max(22, Math.min(44, Math.floor(420 / Math.max(1, n)))), lab = 128, W = lab + n * cell + 8, H = lab * 0 + n * cell + 96;
  const col = (c) => (c >= 0 ? `rgba(214,251,62,${(0.12 + 0.75 * c).toFixed(2)})` : `rgba(255,107,107,${(0.12 + 0.75 * -c).toFixed(2)})`);
  let g = "";
  names.forEach((a, i) => names.forEach((b, j) => { const c = i === j ? 1 : pfCorr(cols[a], cols[b]);
    g += `<rect x="${lab + j * cell}" y="${i * cell}" width="${cell - 2}" height="${cell - 2}" rx="4" fill="${col(c)}"><title>${esc(a)} × ${esc(b)}: ${c.toFixed(2)}</title></rect>${cell >= 30 ? `<text x="${lab + j * cell + cell / 2 - 1}" y="${i * cell + cell / 2 + 3}" text-anchor="middle" class="hm-v">${c.toFixed(1)}</text>` : ""}`; }));
  names.forEach((a, i) => { g += `<text x="${lab - 8}" y="${i * cell + cell / 2 + 4}" text-anchor="end" class="hm-l">${esc(a.length > 18 ? a.slice(0, 17) + "…" : a)}</text>`; });
  names.forEach((a, j) => { g += `<text transform="translate(${lab + j * cell + cell / 2},${n * cell + 8}) rotate(50)" class="hm-l">${esc(a.length > 14 ? a.slice(0, 13) + "…" : a)}</text>`; });
  return `<svg class="heatmap" viewBox="0 0 ${W} ${H}" role="img" aria-label="Correlation between the picked strategies">${g}</svg>`;
}
pages.portfolio = async (arg, local) => {
  if (!local || !PF) PF = await api("/api/portfolio");
  const S = UI.pf, R = PF.returns || { dates: [], series: {}, meta: {} }, M = R.meta || {};
  if (!S.picks) S.picks = pfSuggest();
  S.picks = S.picks.filter((n) => R.series[n]);
  // ---- accounts
  const acc = PF.accounts || [], vsum = (v) => acc.filter((a) => a.venue === v && isNum(a.equity)).reduce((x, a) => x + a.equity, 0);
  const accCards = acc.map((a) => `<div class="acc-card ${a.venue}">
      <div class="acc-top"><span class="pill ${a.venue === "mainnet" ? "money-live" : "money-tn"}">${a.venue === "mainnet" ? "REAL MONEY" : "TESTNET"}</span><span class="pill ${a.status === "live" || a.status === "armed" ? "ok" : "muted"}">${esc(a.status)}</span></div>
      <b class="acc-name">${esc(a.name)}</b><div class="small muted">${esc(a.stack || "no stack")}${a.cap_usd ? ` · cap ${money(a.cap_usd, 0)}` : ""}${a.address_short ? ` · ${esc(a.address_short)}` : ""}</div>
      ${a.ok ? `<div class="acc-eq">${money(a.equity)}</div><div class="acc-row"><span>Net since ${esc(String(a.since || "start").slice(0, 10))}</span>${signed$(a.net)}</div><div class="acc-row"><span>Win rate</span><b>${isNum(a.win_rate) ? Math.round(a.win_rate * 100) + "% of " + a.closed : DASH}</b></div><div class="acc-row"><span>Open</span><b>${num(a.open || 0, 0)} · ${signed$(a.upnl)}</b></div>${a.history && a.history.length > 1 ? spark(a.history) : ""}`
        : `<div class="small muted" style="margin-top:10px">${esc(a.error || (a.address_short ? "not readable yet" : "no address yet: enter it on Go live"))}</div>`}
      <div class="small faint" style="margin-top:8px">${esc(a.note || "")}</div>
      ${!a.fixed && !VIEWER ? act("portfolio", { value: "remove_account", target: a.id }, "Remove", "ghost small") : ""}</div>`).join("");
  const addForm = VIEWER ? "" : `<details class="acc-add"><summary>Add an account to watch</summary><div class="acc-form">
      <input id="pa-name" placeholder="Name, e.g. Carry account" maxlength="40"><select id="pa-venue"><option value="mainnet">Mainnet (real money)</option><option value="testnet">Testnet</option></select>
      <input id="pa-addr" placeholder="0x… account address" autocomplete="off"><select id="pa-stack">${(PF.stacks || []).map((s) => `<option>${esc(s)}</option>`).join("")}</select>
      <input id="pa-cap" type="number" min="0" step="100" placeholder="Capital cap, $"><button id="pa-save">Add</button></div>
      <p class="small muted">Added accounts are watched: read from the exchange, no orders. Running a stack on another account is a separate step you approve, like the mainnet pilot.</p></details>`;
  // ---- builder
  const names = S.picks, al = names.length ? pfAlign(names) : { dates: [], cols: {} }, enough = al.dates.length >= 3;
  const w = enough ? pfWeights(names, al.cols, S.method) : [];
  const port = enough ? al.dates.map((_, i) => names.reduce((x, n, k) => x + w[k] * al.cols[n][i], 0)) : [];
  const ps = pfStats(port), singles = enough ? names.map((n) => ({ n, s: pfStats(al.cols[n]) })) : [];
  const avgCorr = names.length > 1 && enough ? (() => { let s = 0, c = 0; for (let i = 0; i < names.length; i++) for (let j = i + 1; j < names.length; j++) { s += pfCorr(al.cols[names[i]], al.cols[names[j]]); c++; } return s / c; })() : null;
  const divRatio = enough && ps.vol ? names.reduce((x, n, k) => x + w[k] * (pfStats(al.cols[n]).vol || 0), 0) / ps.vol : null;
  const all = Object.keys(R.series).sort((a, b) => ((M[a] || {}).variant - (M[b] || {}).variant) || a.localeCompare(b));
  const chip = (n) => `<button class="chip ${names.includes(n) ? "on" : ""}" data-pick="${esc(n)}" title="${esc((M[n] || {}).what || "")}">${esc(n)}</button>`;
  const picker = `<div class="pf-pick"><div class="small muted" style="margin-bottom:6px">Strategies (${all.filter((n) => !(M[n] || {}).variant).length}) · tap to add or remove</div><div class="chips">${all.filter((n) => !(M[n] || {}).variant).map(chip).join("")}</div>
      <button class="ghost small" data-variants style="margin-top:8px">${S.showVariants ? "Hide" : "Show"} sizing variants (${all.filter((n) => (M[n] || {}).variant).length})</button>${S.showVariants ? `<div class="chips" style="margin-top:8px">${all.filter((n) => (M[n] || {}).variant).map(chip).join("")}</div>` : ""}
      <div class="actions" style="margin-top:10px"><button class="ghost small" data-suggest>Suggest a mix</button><button class="ghost small" data-clear>Clear</button></div></div>`;
  const kp = (label, v, sub) => `<div><span>${label}</span><b>${v}</b>${sub ? `<i>${sub}</i>` : ""}</div>`;
  const results = !names.length ? '<div class="empty">Pick strategies to build a portfolio.</div>' : !enough ? `<div class="empty">These picks share only ${al.dates.length} days of record: pick strategies with longer histories.</div>` : `
      <div class="hero-row pf-kpis">${kp("Return so far", pct(ps.total), `${ps.days} shared days`)}${kp("Yearly pace", pct(ps.ann, 1), "if these days repeated")}${kp("Volatility", pct(ps.vol, 1, false), "a year")}${kp("Sharpe", isNum(ps.sharpe) ? ps.sharpe.toFixed(2) : DASH, "return per unit of risk")}${kp("Worst drawdown", pct(-ps.maxdd), "")}${kp("Diversification", isNum(divRatio) ? divRatio.toFixed(2) + "x" : DASH, isNum(avgCorr) ? `average correlation ${avgCorr.toFixed(2)}` : "")}</div>
      <h3 style="margin:16px 0 8px">Allocation of ${money(S.capital, 0)}</h3>
      <div class="alloc">${names.map((n, k) => ({ n, w: w[k], s: singles[k].s })).sort((a, b) => b.w - a.w).map((x) => `<div class="alloc-row"><b>${esc(x.n)}</b><span class="alloc-bar"><span style="width:${(x.w * 100).toFixed(1)}%"></span></span><span class="alloc-v">${money(S.capital * x.w, 0)} <i>${(x.w * 100).toFixed(1)}%</i></span><span class="alloc-s small muted">${pct(x.s.total)} · vol ${pct(x.s.vol, 0, false)}</span></div>`).join("")}</div>
      <h3 style="margin:18px 0 8px">Growth: the mix against its parts</h3><div id="pf-curve"></div>
      ${names.length > 1 ? `<h3 style="margin:18px 0 8px">How the picks move together</h3><div class="small muted" style="margin-bottom:8px">Green moves together, red moves opposite. A mix of low or opposite pairs is steadier than any one of them.</div>${heatmap(names, al.cols)}` : ""}
      ${VIEWER ? "" : `<div class="actions" style="margin-top:16px"><input id="pf-name" placeholder="Plan name" maxlength="50"><button id="pf-save">Save plan</button></div>`}`;
  const planList = (PF.plans || []).slice().reverse().map((p) => `<div class="plan"><b>${esc(p.name)}</b><span class="small muted">${money(p.capital, 0)} · ${Object.keys(p.weights).length} strategies · ${esc({ rp: "risk-balanced", eq: "equal", mv: "return-weighted" }[p.method] || p.method)} · ${esc(String(p.created).slice(0, 10))}</span><span class="small">${Object.entries(p.weights).sort((a, b) => b[1] - a[1]).slice(0, 4).map(([n, x]) => `${esc(n)} ${(x * 100).toFixed(0)}%`).join(" · ")}</span>${VIEWER ? "" : act("portfolio", { value: "remove_plan", target: p.id }, "Delete", "ghost small")}</div>`).join("");
  view.innerHTML = head("Portfolio", "Every account APEX runs or watches, and a builder that combines strategies from their own daily records. Nothing on this page places an order.") +
    `<div class="acc-totals"><span>Real money <b>${money(vsum("mainnet"))}</b></span><span>Testnet <b>${money(vsum("testnet"))}</b></span><span class="muted small">kept apart: testnet is demo money</span></div>
     <div class="acc-grid">${accCards}</div>${addForm}
     <section class="hud panel pf-builder"><div class="panel-head"><h2>Portfolio builder</h2><div class="seg">${[["rp", "Risk-balanced"], ["eq", "Equal"], ["mv", "Return-weighted"]].map(([k, l]) => `<button data-method="${k}" class="${S.method === k ? "on" : ""}">${l}</button>`).join("")}</div></div>
       <p class="small muted" style="margin:0 0 12px"><b>Risk-balanced</b> gives each strategy the same say in the swings (calmer strategies get more money). <b>Equal</b> splits the money evenly. <b>Return-weighted</b> leans on what has paid most per unit of risk, at most 40% in one. With ${R.dates.length} days of record this shows how a mix behaves, not what it will earn: read it again as the records grow.</p>
       <div class="pf-grid">${picker}<div class="pf-out"><div class="actions" style="margin-bottom:10px"><label class="small muted">Capital $ <input id="pf-cap" type="number" min="100" step="100" value="${S.capital}" style="width:120px"></label></div>${results}</div></div></section>
     ${planList ? `<section class="hud panel"><div class="panel-head"><h2>Saved plans</h2><span class="hint">drafts: a plan runs only after it is registered and you approve it</span></div><div class="plans">${planList}</div></section>` : ""}`;
  if (enough) {
    let eq = 1; const pts = al.dates.map((d, i) => [Date.parse(d + "T00:00:00Z"), (eq *= 1 + port[i]) - 1]);
    const ser = [{ name: "Your mix", points: pts, color: ACID }];
    names.slice(0, 6).forEach((n, k) => { let e = 1; ser.push({ name: n, points: al.dates.map((d, i) => [Date.parse(d + "T00:00:00Z"), (e *= 1 + al.cols[n][i]) - 1]), color: PALETTE[(k + 1) % PALETTE.length] }); });
    lineChart($("#pf-curve"), ser, { height: 220, fmt: (v) => (v * 100).toFixed(2) + "%" });
  }
  const again = () => pages.portfolio(undefined, true);
  view.querySelectorAll("[data-pick]").forEach((b) => (b.onclick = () => { const n = b.dataset.pick; S.picks = S.picks.includes(n) ? S.picks.filter((x) => x !== n) : [...S.picks, n]; again(); }));
  view.querySelectorAll("[data-method]").forEach((b) => (b.onclick = () => { S.method = b.dataset.method; again(); }));
  const vb = view.querySelector("[data-variants]"); if (vb) vb.onclick = () => { S.showVariants = !S.showVariants; again(); };
  const sg = view.querySelector("[data-suggest]"); if (sg) sg.onclick = () => { S.picks = pfSuggest(); again(); };
  const cl = view.querySelector("[data-clear]"); if (cl) cl.onclick = () => { S.picks = []; again(); };
  const cap = $("#pf-cap"); if (cap) cap.onchange = () => { S.capital = Math.max(100, Number(cap.value) || 5000); again(); };
  const sv = $("#pf-save"); if (sv) sv.onclick = () => control("portfolio", { value: "save_plan", target: { name: $("#pf-name").value.trim() || "Plan", capital: S.capital, method: S.method,
    weights: Object.fromEntries(names.map((n, k) => [n, +w[k].toFixed(4)])), stats: { total: ps.total, vol: ps.vol, sharpe: ps.sharpe, maxdd: ps.maxdd, days: ps.days } } }).then((r) => { if (r && r.ok) { PF = null; pages.portfolio(); } });
  const pa = $("#pa-save"); if (pa) pa.onclick = () => control("portfolio", { value: "add_account", target: { name: $("#pa-name").value.trim(), venue: $("#pa-venue").value, address: $("#pa-addr").value.trim(), stack: $("#pa-stack").value, cap_usd: Number($("#pa-cap").value) || null } }).then((r) => { if (r && r.ok) { PF = null; pages.portfolio(); } });
};
