/* APEX Control Center — front end. No libraries: the page works offline and answers only to this machine. */
"use strict";

// Phones over Tailscale HTTPS open Control Center 2.0 (/v2/) by default unless Classic was explicitly requested.
(function () {
  if (typeof location === "undefined" || location.protocol !== "https:") return;
  if (/[?&]classic=1(?:&|$)/.test(location.search || "")) {
    try { sessionStorage.setItem("apex.classic", "1"); } catch (e) {}
    return;
  }
  try { if (sessionStorage.getItem("apex.classic") === "1") return; } catch (e) {}
  if (location.pathname === "/" || location.pathname === "/index.html") {
    location.replace("/v2/" + (location.hash || ""));
  }
})();

const TOKEN = document.querySelector('meta[name="apex-token"]').content;
const ROLE = (document.querySelector('meta[name="apex-role"]') || {}).content || "owner";
const VIEWER = ROLE === "viewer", WHO = (document.querySelector('meta[name="apex-who"]') || {}).content || "";
if (VIEWER) document.body.classList.add("viewer");
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => Array.from(el.querySelectorAll(s));
const view = $("#view");
const PALETTE = ["#d6fb3e", "#3fe0d0", "#c08cff", "#ffb224", "#ff6fae", "#7fb2ff", "#efff7a", "#ff7a59", "#7dffb3", "#a3ab9c", "#ff9f43", "#2bb3a3"];
const ACID = "#d6fb3e";

/* ------------------------------------------------------------------------------------------ formatting */
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const isNum = (v) => typeof v === "number" && isFinite(v);
const DASH = '<span class="faint">–</span>';
// hide balance: the account equity shows as $•••• (everything else stays); remembered on this device
let HIDE = (() => { try { return localStorage.getItem("apex.hide") === "1"; } catch (e) { return false; } })();
const usd0 = (v) => "$" + num(v, 0);
const equity = (v, d = 2) => (HIDE && isNum(v) ? "$••••" : money(v, d));
const EYE = (off) => `<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>${off ? '<path d="M3 3l18 18"/>' : ""}</svg>`;
const hideBtn = (cls = "") => `<button class="hide-bal ${cls}" data-hide-bal aria-pressed="${HIDE}" title="${HIDE ? "Show balance" : "Hide balance"}" aria-label="${HIDE ? "Show balance" : "Hide balance"}">${EYE(HIDE)}</button>`;
function setHide(v) {
  HIDE = v; try { localStorage.setItem("apex.hide", v ? "1" : "0"); } catch (e) {}
  document.body.classList.toggle("bal-hidden", v);
  document.querySelectorAll("[data-hide-bal]").forEach((b) => { b.outerHTML = hideBtn(b.classList.contains("in-strip") ? "in-strip" : ""); });
  render();
}
document.addEventListener("DOMContentLoaded", () => { document.body.classList.toggle("bal-hidden", HIDE); document.querySelectorAll("[data-hide-bal]").forEach((b) => { b.outerHTML = hideBtn(b.classList.contains("in-strip") ? "in-strip" : ""); }); });
document.addEventListener("click", (e) => {
  if (e.target.closest("#try-v2")) { try { sessionStorage.removeItem("apex.classic"); } catch (_) {} return; }
  if (e.target.closest("[data-hide-bal]")) { e.preventDefault(); setHide(!HIDE); }
});
function money(v, d = 2) { return isNum(v) ? (v < 0 ? "−$" : "$") + Math.abs(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d }) : DASH; }
function smoney(v, d = 2) { if (!isNum(v)) return DASH; const s = (v > 0 ? "+" : v < 0 ? "−" : "") + "$" + Math.abs(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d }); return `<span class="${v > 0 ? "up" : v < 0 ? "down" : ""}">${s}</span>`; }
function pct(v, d = 2, signed = true) { if (!isNum(v)) return DASH; const s = (signed && v > 0 ? "+" : v < 0 ? "−" : "") + Math.abs(v * 100).toFixed(d) + "%"; return signed ? `<span class="${v > 0 ? "up" : v < 0 ? "down" : ""}">${s}</span>` : s; }
function upct(v, d = 1) { return isNum(v) ? (v * 100).toFixed(d) + "%" : DASH; }
function num(v, d = 2) { return isNum(v) ? v.toLocaleString("en-US", { maximumFractionDigits: d, minimumFractionDigits: Math.min(d, 0) }) : DASH; }
function qty(v) { if (!isNum(v)) return DASH; const a = Math.abs(v); return v.toLocaleString("en-US", { maximumFractionDigits: a >= 1000 ? 0 : a >= 1 ? 3 : 6 }); }
function px(v) { if (!isNum(v)) return DASH; const a = Math.abs(v); return v.toLocaleString("en-US", { maximumFractionDigits: a >= 100 ? 2 : a >= 1 ? 4 : 6 }); }
function ago(s) {
  if (!isNum(s)) return DASH;
  if (s < 60) return Math.round(s) + " s ago";
  if (s < 3600) return Math.round(s / 60) + " min ago";
  if (s < 172800) return (s / 3600).toFixed(1) + " h ago";
  return (s / 86400).toFixed(1) + " d ago";
}
function ageOf(stamp) {
  if (!stamp) return null;
  let t = String(stamp).replace(" ", "T");
  if (!/[zZ]|[+-]\d\d:?\d\d$/.test(t)) t += "Z";
  const ms = Date.parse(t);
  return isFinite(ms) ? (Date.now() - ms) / 1000 : null;
}
function when(stamp) {
  if (!stamp) return DASH;
  let t = String(stamp).replace(" ", "T");
  if (!/[zZ]|[+-]\d\d:?\d\d$/.test(t)) t += "Z";
  const d = new Date(t);
  if (isNaN(d)) return esc(stamp);
  return `<span title="${esc(stamp)} UTC">${d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })}</span>`;
}
const fresh = (s, okBelow, warnBelow) => (!isNum(s) ? "muted" : s <= okBelow ? "ok" : s <= warnBelow ? "warn" : "bad");
function statusPill(s) {
  if (!s) return '<span class="pill muted">none</span>';
  const k = /^(ok|traded|watched|flat|resized|exited|running|ready|PASS|done)$/i.test(s) ? "ok" : /held|skipped|COLLECTING|waiting|handed|queued/i.test(s) ? "wait" : /flatten|error|refused|fail|bad|not installed|disabled|stopped/i.test(s) ? "bad" : "muted";
  return `<span class="pill ${k}">${esc(s)}</span>`;
}
function verdictPill(v) { const k = { CANDIDATE: "ok", PASSED: "ok", FAILED: "bad", COLLECTING: "wait" }[v] || "muted"; return `<span class="pill ${k}">${esc(v)}</span>`; }
function marginBar(m) { if (!isNum(m)) return DASH; const w = Math.min(100, m * 100); return `<div class="bar ${m >= 1 ? "over" : m >= 0.8 ? "hi" : ""}" title="${(m * 100).toFixed(1)}% model margin (portfolio-margin assumption), not the exchange's"><i style="width:${w}%"></i></div><span class="small num">${(m * 100).toFixed(0)}%</span>`; }
function wbar(w, max) {
  if (!isNum(w)) return DASH;
  const p = Math.min(50, (Math.abs(w) / (max || 0.1)) * 50);
  return `<div class="wbar"><div class="track"><i class="${w >= 0 ? "l" : "s"}" style="width:${p}%"></i></div><span class="num small" style="min-width:52px;text-align:right">${pct(w, 2)}</span></div>`;
}
const runnerLabel = (n) => n.endsWith("/testnet") ? `${n.split("/")[0]} · testnet` : n;


/* ------------------------------------------------------------------------------------------ what each account is, in plain words */
const ACCOUNTS = {
  fund: { short: "Fund", money: "paper", start: "$100,000 simulated",
    what: "A simulated hedge fund. Three strategy teams (carry, momentum, trend) each propose positions in about 30 large crypto coins; a CIO gives each team a risk budget, one combined book is built, a risk officer checks it, and it trades every hour on a paper account at real Hyperliquid prices." },
  crypto_book: { short: "Crypto book", money: "paper", start: "$100,000 simulated",
    what: "The original paper book of the same three strategies (xs_carry, xs_mom, ts_trend) on the same coins, sized straight from the backtest with no committee in between. It is the registry's one 'funded' strategy: funded with paper money, on a 12-week forward trial. The Fund is checked against it." },
  paper: { short: "paper (hl_core)", money: "paper", start: "$10,000 simulated",
    what: "Trades hl_core's daily targets: funding carry across coins plus a HYPE spot-and-short hedge. Flattens itself at a 10% drawdown or a −3% day." },
  stack: { short: "stack", money: "paper", start: "$10,000 simulated",
    what: "full_stack: the three best books at full size at once: daily carry, the HYPE hedge and the weekend fade, going on and off at their hours." },
  stack_c: { short: "stack_c", money: "paper", start: "$10,000 simulated",
    what: "stack with carry spread across 100 coins and no coin above 5% of capital." },
  stack_n: { short: "stack_n", money: "paper", start: "$10,000 simulated",
    what: "stack with the carry and token-unlock books netted against each other first." },
  stack_max: { short: "stack_max", money: "paper", start: "$10,000 simulated",
    what: "The largest book: stack_n plus trend, ML, macro and the bayes_band trend sleeve, eight parts in all, with a margin target and net-direction caps." },
  stack_lab: { short: "stack_lab", money: "paper", start: "$10,000 simulated",
    what: "stack_c plus the Bayesian trend sleeve, the one estate rule that held in every period tested." },
  stack_all: { short: "stack_all", money: "paper", start: "$10,000 simulated",
    what: "Everything that has held up, in one book: stack_max's eight parts (carry, unlocks, HYPE hedge, weekend fade, trend, ML, macro, bayes_band) plus the two chassis trend rules that passed their tests. Kept on paper as the tested-only comparison to stack_best." },
  stack_combo: { short: "stack_combo", money: "paper", start: "$10,000 simulated",
    what: "The combined book: every sleeve half at stack_best's fixed weight and half at stack_dyn's governed share, the carry lever half 1x and half governed. The testnet account copies this stack, and the mainnet pilot would run it." },
  stack_dyn: { short: "stack_dyn", money: "paper", start: "$10,000 simulated",
    what: "The dynamic stack: every sleeve at once, each sleeve's share set daily from its own forward record. Failing parts are cut automatically, new ones admitted on evidence, the carry leg levered between 1x and 3x on core_turbo_30's record. Paper, as the all-dynamic comparison." },
  stack_best: { short: "stack_best", money: "paper", start: "$10,000 simulated",
    what: "stack_all plus the owner's three picks from the estate's first forward week (superatr_stop_1h, superatr_breadth, lab_bayesian_trend), each at 12 % of equity. The picks failed their own tests; they run here on the owner's instruction. Paper, as a fixed-weight comparison to stack_dyn." },
  stack_max_1k: { short: "stack_max_1k", money: "paper", start: "$10,000 simulated",
    what: "stack_max with every sleeve concentrated as if the account were $1,000, to show a book a small real account could actually hold." },
};
function accountInfo(name) {
  if (name.endsWith("/testnet")) {
    const base = name.split("/")[0];
    return { short: `${base} on testnet`, money: "testnet", start: "demo funds",
      what: `The Hyperliquid testnet account copying ${base}: real orders and fills on Hyperliquid's practice exchange, with demo money that cannot be withdrawn. Every real leg is the runner's size times the gear. Markets the testnet cannot fill are carried on paper ("shadow legs").` };
  }
  const a = ACCOUNTS[name] || { short: name, money: "paper", start: "simulated", what: "A paper runner." };
  return name.startsWith("stack") ? { ...a, what: a.what + " Flattens itself at a 25% drawdown or a −8% day." } : a;
}
function moneyPill(kind) {
  return kind === "testnet" ? '<span class="pill money-tn" title="Hyperliquid practice exchange: real orders, demo money">testnet demo</span>'
    : '<span class="pill money-paper" title="Simulated money at real market prices">paper</span>';
}
/* ready-helpers: the mainnet checklist in the owner's words (tests/test_app.py runs this block in node). Display only.
   An item saved before the checklist carried who/todo shows its detail as it always did. */
const READY_WHO = { owner: ["You", "warn", "Only you can do this"], system: ["Automatic", "muted", "Clears by itself at a later check"] };
function readyWho(i) {
  const w = READY_WHO[(i || {}).who];
  if (i && i.ok) return '<span class="small muted">done</span>';
  return w ? `<span class="pill ${w[1]}" title="${w[2]}">${w[0]}</span>` : "";
}
function readyDetail(i) {
  const d = `<span class="small">${esc((i || {}).detail || "")}</span>`;
  return i && !i.ok && i.todo ? `${d}<div class="small ready-todo"><b>What to do:</b> ${esc(i.todo)}</div>` : d;
}
function readyCount(items) {
  const all = (items || []).filter((i) => i && typeof i === "object"), red = all.filter((i) => !i.ok);
  return { green: all.length - red.length, total: all.length, need: red.filter((i) => i.who === "owner").length, known: all.some((i) => i.who) };
}
function readySum(items) {
  const c = readyCount(items);
  return `${c.green} of ${c.total} checks green${c.known ? ` · ${c.need} need${c.need === 1 ? "s" : ""} you` : ""}`;
}
function readyChip(b) {
  if (!b || !b.total) return "";
  const need = b.need_you || 0;
  return `<a class="env-chip dk-ready ${need ? "need" : ""}" id="dk-ready" href="#/golive" title="The last mainnet readiness check${b.ran ? ", " + esc(b.ran) : ""}. The pilot runs on real exchange margin: at most 80% used, 2x gross, no HYPE hedge. Open Go live to see each check and what to do.">Mainnet readiness: ${b.green} of ${b.total} · ${need} need${need === 1 ? "s" : ""} you</a>`;
}
/* /ready-helpers */
function moneyBanner(mn) {
  if (mn && mn.armed) return `<div class="nomoney" style="border-left-color:var(--loss)"><b style="color:var(--loss)">Real money is armed.</b> <span>The mainnet pilot trades your Hyperliquid account, sized on at most $${num(mn.cap, 0)}, since ${when(mn.since)}: real exchange margin, at most 80% used, 2x gross, no HYPE hedge. Paper and testnet accounts are unchanged.</span> <a href="#/golive">Go live: halt, flatten or disarm</a></div>`;
  return `<div class="nomoney"><b>No real money is trading.</b> <span>Paper accounts are simulations at real market prices. The testnet account trades on Hyperliquid's practice exchange with demo funds. The mainnet pilot is built and disarmed: it trades only after you arm it on Go live, on real exchange margin (at most 80% used, 2x gross, no HYPE hedge).</span> <a href="#/guide">How to read this app</a></div>`;
}


/* ------------------------------------------------------------------------------------------ what each warning means */
/* Each status-check line, matched most specific first, gets what it means in plain words and the page to fix it from. */
const ATTENTION = [
  [/growth mode|ten times the fee/i, "A builder market lost Hyperliquid's growth-mode fee discount, so taking trades there now costs about ten times more. It only matters if a scored book trades that market.", "growth"],
  [/testnet copy's latest cycle had \d+ failed orders?.*(no resting order|thin testnet book|no testnet (buyer|seller))/i, "The practice exchange had nobody on the other side of this order within the allowed price range. Nothing is wrong with APEX: the market is kept on paper for a day and tried again. This clears by itself after the next hourly pass.", "testnet"],
  [/testnet copy's latest cycle had \d+ failed/i, "Some testnet orders were rejected. The copy tries again every hour. The Testnet account page lists each order and the exchange's reason.", "testnet"],
  [/testnet copy has not run/i, "The loop that copies a runner to the testnet account has stopped, so its losses are not being checked. The keepalive task restarts it within 15 minutes; Services shows whether it is back.", "services"],
  [/^no internet:/i, "The PC cannot reach the internet right now, so everything that reads the exchange is missing its pass. Nothing is lost: each one retries by itself every hour. If it stays, check the PC's Wi-Fi or router.", "logs"],
  [/exits the thin testnet books have not filled/i, "The practice exchange has almost nobody trading these coins, so the copy cannot sell them yet. It tries every hour, closing only, and widens its price step by step up to 5%. Nothing for you to do; on mainnet these books are deep.", "testnet"],
  [/testnet copy: /i, "The testnet copy refused to trade, for example because of a wrong account, a missing key or a failed safety check. The Testnet account page shows the reason and a button to clear it once fixed.", "testnet"],
  [/runner's latest cycle had \d+ failed/i, "Some of a paper runner's simulated orders failed, usually because a market had no price that hour. It tries again next hour; the runner's page lists them.", "runners"],
  [/flat after a limit/i, "A loss limit closed every position. The runner stays flat until someone clears its risk file, on purpose, once the cause is understood.", "runners"],
  [/stopped part way/i, "A pass crashed in the middle, so some of its orders may not have been sent. The runner tries again next hour; read the journal or log if it repeats.", "logs"],
  [/operator HALT or FLATTEN/i, "Someone halted or flattened this runner, possibly from this app. Lift it from the runner's page when you want it to trade again.", "runners"],
  [/fast watch/i, "The 5-minute limit watch is not running, so losses are checked only once an hour. Services → Run keepalive now starts it again.", "services"],
  [/hedge gap/i, "The HYPE spot and its short no longer match, so part of the book is unhedged. The runner fixes it on its next pass; if it persists, read the runner's notes.", "runners"],
  [/margin/i, "A runner is using more margin than its cap, or its margin could not be measured. The 5-minute watch cuts it back; if it repeats, lower the testnet gear or check the runner.", "runners"],
  [/delisted|holds markets with no price/i, "A runner holds or wants a market Hyperliquid has removed, so it cannot be priced or closed normally. The runner page shows which.", "runners"],
  [/FAILED its forward rule/i, "A forward test broke its pre-registered rule. That is a result, not a fault: the strategy does not get capital.", "forward"],
  [/funding is low/i, "Market conditions, not a fault: funding rates are low, so the carry and HYPE strategies earn far less than usual. Nothing to fix.", "papers"],
  [/funding (feed|missing)|could not read funding/i, "A funding-rate download failed or lagged, so a forward test is not being charged funding correctly. It usually catches up next hour.", "forward"],
  [/slippage/i, "Real fills cost more than the backtest assumed. The forward test's record already uses the real cost.", "forward"],
  [/record has a gap|was not scored today|score failed|missing coins|bars have a gap/i, "One scoring run failed, so that forward test misses a day or an hour of its record. Usually a data download; check Logs if it repeats.", "forward"],
  [/TWAP lifecycle failed/i, "One of the hourly public data reads for the TWAP study failed. It retries next hour; nothing to do unless it repeats for hours.", null],
  [/disk is low|memory is nearly gone/i, "The PC is short of disk or memory, which can stop the tick or the recorder. Free space or close programs.", "services"],
  [/recorder|tape covers|not taping/i, "The market recorder saves order books and trades that cannot be downloaded later, so a gap here is permanent. Services shows the recorder and the PC.", "services"],
  [/outcome/i, "An outcome-market feed or scorer is behind. These markets keep no history, so missed hours cannot be filled. Services shows the loops behind it.", "services"],
  [/\bstale\b|has not (run|traded)|not been checked|never run|last (wrote|write)/i, "Something has not updated on time, so its record has a hole. Services shows the tick, loop or feed behind it.", "services"],
  [/ledger|anchor/i, "The tamper-evident record of results failed a check. Logs shows the online ledger log.", "logs"],
  [/failed|error|refused/i, "Something did not complete. Logs has the step named here.", "logs"],
];
const PAGE_NAMES = { testnet: "Testnet account", services: "Services", runners: "Runners", forward: "Forward tests", papers: "Paper scoring", logs: "Logs", statarb: "Stat arb" };
function explain(msg) { for (const [rx, means, link] of ATTENTION) if (rx.test(msg)) return { means, link }; return { means: "The status check flagged this line. Forward tests shows the full check it comes from.", link: "forward" }; }
let GROWTH_LOST = null;
// "… had 9 failed orders (CHIP: reason, 1 cycle in a row; FIL: reason, …)" reads as a wall: say each reason once, with its markets
function tidyHealth(b) {
  const m = /^(.*?had \d+ failed orders?) \((.+)\)$/.exec(b);
  if (!m) return esc(b);
  const groups = {};
  m[2].split("; ").forEach((part) => { const k = /^([^:]+): (.*?)(?:, (\d+) cycles? in a row)?$/.exec(part); if (!k) { (groups[part] = groups[part] || []); return; }
    (groups[k[2]] = groups[k[2]] || []).push(k[1] + (k[3] && +k[3] > 1 ? ` (${k[3]} passes running)` : "")); });
  return `${esc(m[1])}.<ul class="attn-why">${Object.entries(groups).map(([why, coins]) => `<li><b>${esc(coins.join(", ") || "")}</b>${coins.length ? ": " : ""}${esc(why)}</li>`).join("")}</ul>`;
}
async function attentionList(bad) {
  if (!bad.length) return "";
  if (bad.some((b) => /growth mode/i.test(b)) && GROWTH_LOST === null) { try { GROWTH_LOST = (await api("/api/attention")).growth_lost; } catch (_) { GROWTH_LOST = []; } }
  return `<div class="attn">${bad.map((b) => {
    const e = explain(b);
    let action = e.link ? `<a href="#/${e.link}">Open ${PAGE_NAMES[e.link] || e.link}</a>` : "";
    if (e.link === "growth") {
      action = (GROWTH_LOST || []).map((g) => g.used_by_books ? `<span class="pill warn" title="${esc(g.why)}">${esc(g.market)} is traded: keep</span>` : act("alert.ack_growth", { target: g.market }, `Clear ${esc(g.market)}`, "ghost small", `title="${esc(g.why)}"`)).join(" ");
    }
    return `<div class="attn-item"><div class="msg">${tidyHealth(b)}</div><div class="act">${action}</div><div class="means">${esc(e.means)}${e.link === "growth" && GROWTH_LOST ? " " + GROWTH_LOST.map((g) => `${esc(g.market)}: ${esc(g.why)}.`).join(" ") : ""}</div></div>`;
  }).join("")}</div>`;
}

/* ------------------------------------------------------------------------------------------ network */
async function api(path, params) {
  const q = params ? "?" + new URLSearchParams(params).toString() : "";
  const r = await fetch(path + q, { headers: { "X-APEX-Token": TOKEN }, cache: "no-store" });
  const body = await r.json().catch(() => ({ error: `HTTP ${r.status}` }));
  if (!r.ok) throw new Error(body.error || `HTTP ${r.status}`);
  return body;
}
async function post(path, body) {
  const r = await fetch(path, { method: "POST", headers: { "X-APEX-Token": TOKEN, "Content-Type": "application/json" }, body: JSON.stringify(body) });
  return r.json().catch(() => ({ ok: false, error: `HTTP ${r.status}` }));
}
function toast(title, msg, bad) {
  const el = document.createElement("div");
  el.className = "toast" + (bad ? " bad" : "");
  el.innerHTML = `<b>${esc(title)}</b>${esc(msg || "")}`;
  $("#toasts").appendChild(el);
  setTimeout(() => el.remove(), bad ? 9000 : 5000);
}

/* ------------------------------------------------------------------------------------------ controls */
const PHRASE = {
  "runner.flatten": (p) => (p.value === true ? `FLATTEN ${p.target}` : null),
  "testnet.runner": (p) => `SWITCH ${p.value}`,
  "testnet.clear_refused": (p) => `CLEAR ${p.target}`,
  "book.command": (p) => (p.value && p.value.cmd === "flatten_all" ? `FLATTEN ${p.target}` : null),
  "mainnet.arm": (p) => p._phrase,
  "dynamic.mode": (p) => `MODE ${String(p.value).toUpperCase()}`,
  "dynamic.switch": (p) => (p.value === "in" || p.value === "out" ? `SWITCH ${p.target} ${p.value.toUpperCase()}` : null),
  "mainnet.halt": (p) => (p.value === false ? "LIFT HALT MAINNET" : null),
  "mainnet.flatten": (p) => (p.value ? "FLATTEN MAINNET" : "LIFT FLATTEN MAINNET"),
  "phone": (p) => (p.value === "rotate_owner" ? "ROTATE OWNER LINK" : null),
  "mainnet.approve": (p) => `APPROVE ${p.target}`,
  "testnet.reset": () => "RESET TESTNET",                 // the server has always asked for it; the page never did, so Reset was refused (2026-11-20)
};
function describe(action, p) {
  const t = p.target ? runnerLabel(p.target) : "";
  const dir = p.target ? `state/hl_core_exec/${esc(p.target)}/` : "";   // lands in #cf-body.innerHTML via d.effect
  switch (action) {
    case "runner.halt":
      return p.value
        ? { title: `Halt ${t}`, level: "caution", effect: `Creates <code>${dir}HALT</code>. The runner sends no orders at all from its next pass — no entries, no rebalancing, no exits by its own rules. Its drawdown and day-loss flattens still fire.`, ok: "Halt" }
        : { title: `Resume ${t}`, level: "safe", effect: `Removes <code>${dir}HALT</code>. The runner trades to its targets again on its next pass.`, ok: "Resume" };
    case "runner.flatten":
      return p.value
        ? { title: `Flatten ${t}`, level: "danger", effect: `Creates <code>${dir}FLATTEN</code>. The 5-minute watch fires a cycle that closes every position (the hourly pass at the latest), and the runner stays flat while the file exists.${t.includes("testnet") ? " <b>This sends real testnet orders.</b>" : ""}`, ok: "Flatten" }
        : { title: `Lift flatten on ${t}`, level: "caution", effect: `Removes <code>${dir}FLATTEN</code>. The runner rebuilds its book toward its targets on its next scheduled pass.`, ok: "Lift flatten" };
    case "testnet.gear":
      return { title: `Set testnet gear to ${p.value}×`, level: "caution", effect: `Writes <code>state/testnet/gear.txt</code> = ${esc(p.value)}. Every real testnet leg becomes ${esc(p.value)}× the runner's size from the next pass that trades. No order adding exposure is sent past 80% margin. Add FORCE to trade to it now.`, ok: "Set gear" };
    case "testnet.gear_glide":
      return { title: `Glide testnet gear to ${p.value}×`, level: "caution", effect: `Moves <code>state/testnet/gear.txt</code> toward ${esc(p.value)} one step now and one step an hour after that, so each pass trades a small part of the book and pays less on thin markets. Set stops it where it is. <b>Sends testnet orders.</b>`, ok: "Start" };
    case "testnet.leverage_auto":
      return p.value
        ? { title: "Let the copy lower leverage", level: "caution", effect: "Creates <code>state/testnet/LEVERAGE_AUTO</code>. The testnet copy may then send one more kind of instruction besides orders: a cut in one market's cross leverage, one notch at a time, and only when the exchange has refused an order for position size. Lower leverage lets the position grow and posts more margin for it; the 80% margin ceiling still applies. Testnet only: the mainnet loop cannot do this.", ok: "Turn on" }
        : { title: "Stop lowering leverage", level: "safe", effect: "Removes <code>state/testnet/LEVERAGE_AUTO</code>. Leverage already lowered stays as it is on the exchange.", ok: "Turn off" };
    case "testnet.force":
      return { title: "Force one pass", level: "caution", effect: "Creates <code>state/testnet/FORCE</code>. The next loop pass trades the testnet account to its targets now, then deletes the flag. <b>Sends testnet orders.</b>", ok: "Force a pass" };
    case "testnet.restart":
      return { title: "Restart the testnet copy and watch", level: "caution", effect: "Creates <code>state/testnet/RESTART</code>. The scheduled keepalive task (every 15 minutes) stops the testnet copy and the fast watch and starts them on the current code, runner and gear. It waits if a pass holds the runners' lock, so no order is cut off.", ok: "Request restart" };
    case "testnet.reset":
      return { title: "Reset the testnet performance count", level: "danger", effect: "Starts the P&L, win rate, every period (24 h, 7 days, all time) and the full-stack view from <b>now</b>, at the balance and prices read now. Positions are kept and count from their prices now. Nothing is closed and no trading setting changes. The previous count is kept in the record.", ok: "Reset the count" };
    case "testnet.cancel_flag":
      return { title: `Cancel pending ${p.value}`, level: "safe", effect: `Removes <code>state/testnet/${esc(p.value)}</code> before the loop acts on it.`, ok: "Cancel it" };
    case "testnet.runner":
      return { title: `Switch the testnet copy to ${p.value}`, level: "danger", effect: `Writes <code>state/testnet/runner.txt</code> = ${esc(p.value)} (the old value is backed up). On the next restart, ${esc(p.value)} takes the account over through its handover and trades the book to its own targets. <b>Real testnet orders follow.</b> Request a restart afterwards.`, ok: "Switch runner" };
    case "testnet.clear_refused":
      return { title: `Clear the refusal on ${p.target}`, level: "danger", effect: `Moves <code>state/hl_core_exec/${esc(p.target)}/testnet/REFUSED</code> aside (kept as REFUSED.cleared_…). The copy was holding because the account or URL was not what it left. It resumes checking and trading on its next pass, so only clear it once you understand the reason.`, ok: "Clear refusal" };
    case "book.command": {
      const c = p.value || {}, b = p.target === "fund" ? "the fund" : "the crypto book";
      const inbox = `<code>state/${esc(p.target)}/control/commands/</code>`;
      const what = {
        pause: [`Pause ${b}`, "caution", "No trades at all until resumed; open positions are held."],
        resume: [`Resume ${b}`, "safe", "Trading resumes on the next cycle."],
        size_multiplier: [`Size ${b} at ${c.value}×`, "caution", `Every target is scaled by ${esc(c.value)} on the next cycle (0 to 2).`],
        disable_strategy: [`Take ${c.strategy} out of ${b}`, "caution", `The ${esc(c.strategy)} pod is dropped from the book on the next cycle.`],
        enable_strategy: [`Put ${c.strategy} back into ${b}`, "safe", `The ${esc(c.strategy)} pod rejoins the book on the next cycle.`],
        disable_symbol: [`Disable ${c.symbol} in ${b}`, "caution", `${esc(c.symbol)} goes to zero on the next cycle.`],
        enable_symbol: [`Enable ${c.symbol} in ${b}`, "safe", `${esc(c.symbol)} may be held again.`],
        circuit_level: [c.level == null ? `Clear the manual circuit level on ${b}` : `Set ${b}'s circuit breaker to level ${c.level}`, "caution", "L1 size ×0.75, L2 ×0.5, L3 ×0.25, L4 no new entries, L5 flatten and halt until reset."],
        circuit_reset: [`Reset ${b}'s circuit breaker`, "safe", "Clears the automatic and manual levels."],
        flatten_all: [`Flatten ${b}`, "danger", "Every position is closed on the next cycle and the pods are disabled."],
      }[c.cmd] || [c.cmd, "caution", ""];
      return { title: what[0], level: what[1], effect: `${what[2]} Drops one command into ${inbox}; the book runs it on its next hourly cycle and files the result in commands/done/.`, ok: "Send command" };
    }
    case "alert.ack_growth":
      return { title: `Clear ${p.target} from the fee watch`, level: "safe", effect: `${esc(p.target)} lost Hyperliquid's growth-mode fee discount. No scored book trades it, so it changes no result. Clearing removes it from <code>state/fund/hl_shadow/growth_seen.json</code>; it comes back only if it regains the discount and loses it again.`, ok: "Clear it" };
    case "job.run":
      return { title: p._title || `Run ${p.target}`, level: p._level || "safe", effect: esc(p._desc || ""), ok: "Run" };
    case "dynamic.mode":
      return p.value === "confirm"
        ? { title: "Confirm mode: you admit new strategies", level: "caution", effect: "A strategy that earns its place in the dynamic stack waits for your click instead of joining on its own. Cuts still happen on their own.", ok: "Switch to confirm" }
        : { title: "Auto mode: the stack admits on evidence", level: "caution", effect: "A strategy that earns its place (28 days, Sharpe 1+, a gain, under 5 % drawdown) joins the dynamic stack at 0.12 on its own. Cuts happen on their own either way.", ok: "Switch to auto" };
    case "dynamic.switch":
      return p.value === "in" ? { title: `Switch ${p.target} in`, level: "caution", effect: `Holds ${esc(p.target)} in the dynamic stack (at its starting share, 0.12 if it starts at 0) until you clear the switch. A risk cut still takes it out. Today's shares are recomputed now; the books trade it at their next pass.`, ok: "Switch in" }
        : p.value === "out" ? { title: `Switch ${p.target} out`, level: "caution", effect: `Holds ${esc(p.target)} at 0 in the dynamic stack until you clear the switch. The fixed half of stack_combo keeps its own share.`, ok: "Switch out" }
        : { title: `Clear the switch on ${p.target}`, level: "safe", effect: "The dynamic rule decides its share again.", ok: "Clear" };
    case "portfolio":
      return p.value === "add_account" ? { title: "Watch another account", level: "safe", effect: "Adds the account to the Portfolio page. It is read from the exchange only: no orders, no keys.", ok: "Add" }
        : p.value === "save_plan" ? { title: "Save this plan", level: "safe", effect: "Saves the mix as a draft. It trades nothing; running it on an account is a separate step you approve.", ok: "Save" }
        : { title: p.value === "remove_plan" ? "Delete this plan" : "Stop watching this account", level: "safe", effect: "Removes it from the Portfolio page. Nothing on any account changes.", ok: "Remove" };
    case "alerts":
      return p.value === "setup" ? { title: "Set up phone alerts", level: "safe", effect: "Makes a private alert topic on ntfy.sh with a long random name (like a password). Alerts go to every phone subscribed to it: nobody else can guess it.", ok: "Set up" }
        : p.value === "test" ? { title: "Send a test alert", level: "safe", effect: "Sends one test message to the phones subscribed to your APEX topic.", ok: "Send test" }
        : p.value === "heartbeat" ? { title: "Save the offline watchdog", level: "safe", effect: "The PC pings this address every hour. If the pings stop (PC off, asleep or offline), the watchdog service alerts you.", ok: "Save" }
        : { title: p.value === "daily_on" ? "Turn the daily summary on" : "Turn the daily summary off", level: "safe", effect: "A short message every morning at 08:00 Bali: the live account's day, its record, open risk and anything waiting for you.", ok: "Save" };
    case "phone":
      return p.value === "on" ? { title: "Turn on phone access", level: "caution", effect: "Runs <code>tailscale serve</code> on this PC: the app answers at this PC's Tailscale address, reachable only from devices in your private Tailscale network, never the open internet. Each phone still needs its own APEX link.", ok: "Turn on" }
        : p.value === "off" ? { title: "Turn off phone access", level: "safe", effect: "Phones stop reaching the app at once. Links are kept and work again when you turn it back on.", ok: "Turn off" }
        : p.value === "add" ? { title: `Make a view-only link for ${esc(p.target)}`, level: "caution", effect: "Anyone with this link, on a device inside your Tailscale network, can see every page. It cannot press any control. You can remove it at any time.", ok: "Make link" }
        : p.value === "rotate_owner" ? { title: "Replace your owner link", level: "danger", effect: "Generates a new 256-bit owner token in <code>state/app/token</code> and revokes every previous owner link and cookie at once. Re-open your new link on each phone and replace the home-screen icon. Team view-only links keep working.", ok: "Replace link" }
        : { title: "Remove this team link", level: "safe", effect: "The link stops working at once. Its phone shows the locked page.", ok: "Remove" };
    case "mainnet.config":
      return { title: "Save the mainnet settings", level: "caution", effect: "Writes <code>state/mainnet/config.json</code>. A new cap disarms the copy; you arm it again at the new figure.", ok: "Save" };
    case "mainnet.arm":
      return { title: "Arm the real-money account", level: "danger", effect: `Writes <code>state/mainnet/ARMED</code>. Once your launcher runs, the copy trades <b>real money</b>: the dynamic stack at your approved shares, sized on at most $${num(p._cap, 0)}, flattening itself at a 10 % drawdown or a 3 % day. Every check must be green or this is refused.`, ok: "Arm" };
    case "mainnet.disarm":
      return { title: "Disarm the real-money account", level: "safe", effect: "Moves <code>state/mainnet/ARMED</code> aside. The copy sends nothing more; what it holds stays until you flatten or arm again.", ok: "Disarm" };
    case "mainnet.halt":
      return p.value ? { title: "Halt the real-money copy", level: "safe", effect: "Creates <code>state/mainnet/HALT</code>: nothing new is opened until lifted. The 10% / 3% limits are still checked every 5 minutes, and a limit trip or a Flatten still closes positions.", ok: "Halt" }
        : { title: "Lift the mainnet halt", level: "caution", effect: "Removes <code>state/mainnet/HALT</code>; the next pass trades to its targets.", ok: "Lift" };
    case "mainnet.flatten":
      return p.value ? { title: "Flatten the real-money account", level: "danger", effect: "Creates <code>state/mainnet/book/FLATTEN</code>: the next pass (within 5 minutes) <b>closes every position with real orders</b> and holds the book flat while the file exists.", ok: "Flatten" }
        : { title: "Lift the mainnet flatten", level: "caution", effect: "Removes the flatten; the book rebuilds toward its targets at the next full pass.", ok: "Lift" };
    case "mainnet.approve":
      return { title: `Approve ${p.target === "all" ? "every proposal" : p.target} for real money`, level: "danger", effect: `Raises the mainnet share${p.target === "all" ? "s" : ""} to what the testnet allocation holds now. Cuts never wait for you; this is the only way a share goes up with real money.`, ok: "Approve" };
    default:
      return { title: action, level: "caution", effect: "", ok: "Confirm" };
  }
}
function confirmDialog(d, phrase) {
  return new Promise((resolve) => {
    const dlg = $("#confirm");
    dlg.className = d.level === "danger" ? "danger" : "";
    $("#cf-title").textContent = d.title;
    $("#cf-body").innerHTML = `<div class="effect">${d.effect}</div><div class="small muted">Recorded in the control log${d.real ? ". <b>This touches the real-money account.</b>" : "."}</div>`;
    $("#cf-ok").textContent = d.ok || "Confirm";
    $("#cf-ok").className = d.level === "danger" ? "" : d.level === "caution" ? "" : "";
    const wrap = $("#cf-phrase-wrap"), input = $("#cf-input");
    wrap.hidden = !phrase;
    input.value = "";
    $("#cf-phrase").textContent = phrase || "";
    const okBtn = $("#cf-ok");
    const sync = () => { okBtn.disabled = !!phrase && input.value.trim() !== phrase; };
    input.oninput = sync;
    sync();
    dlg.onclose = () => resolve(dlg.returnValue === "ok" ? input.value.trim() : null);
    dlg.returnValue = "";
    dlg.showModal();
    (phrase ? input : okBtn).focus();
  });
}
async function control(action, params) {
  if (VIEWER) { toast("View only", "This link can look but not change anything.", true); return { ok: false }; }
  const d = { ...describe(action, params), real: /^mainnet\.(arm|approve|flatten|halt)$/.test(action) };
  const phrase = PHRASE[action] ? PHRASE[action](params) : null;
  const typed = await confirmDialog(d, phrase);
  if (typed === null) return null;
  const clean = Object.fromEntries(Object.entries(params).filter(([k]) => !k.startsWith("_")));
  if (phrase) clean.confirm = typed;
  const res = await post("/api/control", { action, params: clean });
  if (res.ok) {
    const r = res.result || {};
    toast(d.title, r.note || (r.file ? `${r.file}: done` : "done"));
  } else toast(`${d.title}: not done`, res.error, true);
  refreshNow();
  return res;
}
document.addEventListener("click", (e) => {
  const cp = e.target.closest("[data-copy]");
  if (cp) { e.preventDefault(); copyText(cp.dataset.copy, cp.dataset.copyWhat || "Link"); return; }
  const b = e.target.closest("[data-act]");
  if (!b || b.disabled) return;
  e.preventDefault();
  let params = {};
  try { params = JSON.parse(b.dataset.params || "{}"); } catch (_) { }
  control(b.dataset.act, params);
});
const act = (action, params, label, cls = "ghost", extra = "") => VIEWER ? "" : `<button class="${cls}" data-act="${action}" data-params='${esc(JSON.stringify(params))}' ${extra}>${label}</button>`;

/* ------------------------------------------------------------------------------------------ charts */
function niceTicks(lo, hi, n = 4) {
  const span = hi - lo || Math.abs(hi) || 1;
  const step0 = span / n, mag = Math.pow(10, Math.floor(Math.log10(step0)));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => span / s <= n) || step0;
  const out = [];
  for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-9; v += step) out.push(+v.toFixed(10));
  return out;
}
function lineChart(el, series, opts = {}) {
  el.classList.add("chart");
  const H = opts.height || 220, W = Math.max(320, el.clientWidth || 800);
  const padL = opts.padL ?? 64, padR = 12, padT = 10, padB = 24;
  const live = series.filter((s) => s.points && s.points.length && !s.off);
  if (!live.length) { el.innerHTML = `<div class="empty">${opts.empty || "No data yet."}</div>`; return; }
  const xs = live.flatMap((s) => [s.points[0][0], s.points[s.points.length - 1][0]]);
  let x0 = Math.min(...xs), x1 = Math.max(...xs);
  if (x1 === x0) { x0 -= 3600e3; x1 += 3600e3; }
  let ys = live.flatMap((s) => s.points.map((p) => p[1]));
  if (isNum(opts.base)) ys.push(opts.base);
  let y0 = Math.min(...ys), y1 = Math.max(...ys);
  if (y1 - y0 < 1e-12) { y0 -= Math.abs(y0) * 0.01 || 1; y1 += Math.abs(y1) * 0.01 || 1; }
  const padY = (y1 - y0) * 0.06; y0 -= padY; y1 += padY;
  const X = (t) => padL + ((t - x0) / (x1 - x0)) * (W - padL - padR);
  const Y = (v) => padT + (1 - (v - y0) / (y1 - y0)) * (H - padT - padB);
  const fmt = opts.fmt || ((v) => num(v, 2));
  let g = `<g class="grid">`;
  for (const v of niceTicks(y0, y1, 4)) g += `<line x1="${padL}" x2="${W - padR}" y1="${Y(v)}" y2="${Y(v)}"/><text x="${padL - 8}" y="${Y(v) + 4}" text-anchor="end">${fmt(v)}</text>`;
  const days = (x1 - x0) / 86400e3;
  const tf = (t) => new Date(t).toLocaleString(undefined, days > 2 ? { month: "short", day: "numeric" } : { hour: "2-digit", minute: "2-digit" });
  const nx = W < 520 ? 2 : 4;                                   // fewer time labels on a narrow chart, so they never overlap
  for (let i = 0; i <= nx; i++) { const t = x0 + ((x1 - x0) * i) / nx; g += `<text x="${X(t)}" y="${H - 6}" text-anchor="${i === 0 ? "start" : i === nx ? "end" : "middle"}">${tf(t)}</text>`; }
  g += `</g>`;
  let paths = "";
  if (isNum(opts.base)) paths += `<line class="base" x1="${padL}" x2="${W - padR}" y1="${Y(opts.base)}" y2="${Y(opts.base)}"/>`;
  live.forEach((s) => {
    const d = s.points.map((p, i) => `${i ? "L" : "M"}${X(p[0]).toFixed(1)},${Y(p[1]).toFixed(1)}`).join("");
    if (opts.area && live.length === 1) paths += `<path class="area" fill="${s.color}" d="${d}L${X(s.points[s.points.length - 1][0])},${H - padB}L${X(s.points[0][0])},${H - padB}Z"/>`;
    // A stretch with no readings (the PC offline, an outage) is drawn faint and dashed, not as a solid straight line that looks like data
    const steps = s.points.slice(1).map((p, i) => p[0] - s.points[i][0]).sort((a, b) => a - b);
    const med = steps.length ? steps[steps.length >> 1] : 0, gapMs = Math.min(6 * 3600e3, Math.max(2 * 3600e3, 8 * med));   // never more than 6 h of straight line
    let solid = "", dashed = "";
    s.points.forEach((p, i) => {
      const pt = `${X(p[0]).toFixed(1)},${Y(p[1]).toFixed(1)}`;
      if (i && p[0] - s.points[i - 1][0] > gapMs) {
        const q = s.points[i - 1];
        dashed += `M${X(q[0]).toFixed(1)},${Y(q[1]).toFixed(1)}L${pt}`;
        solid += `M${pt}`;
      } else solid += `${i ? "L" : "M"}${pt}`;
    });
    paths += `<path class="ln" stroke="${s.color}" d="${solid}"/>`;
    if (dashed) paths += `<path class="ln" stroke="${s.color}" stroke-dasharray="3 4" opacity="0.45" d="${dashed}"/>`;
  });
  el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" height="${H}" preserveAspectRatio="none" role="img" aria-label="${esc(opts.label || "chart")}">${g}${paths}<line class="cross" y1="${padT}" y2="${H - padB}" x1="0" x2="0" visibility="hidden"/><g class="dots"></g><rect x="${padL}" y="0" width="${W - padL - padR}" height="${H}" fill="transparent"/></svg><div class="tip" hidden></div>`;
  const svg = $("svg", el), tip = $(".tip", el), cross = $(".cross", el), dots = $(".dots", el);
  const nearest = (pts, t) => { let lo = 0, hi = pts.length - 1; while (hi - lo > 1) { const m = (lo + hi) >> 1; if (pts[m][0] < t) lo = m; else hi = m; } return Math.abs(pts[lo][0] - t) <= Math.abs(pts[hi][0] - t) ? pts[lo] : pts[hi]; };
  svg.addEventListener("mousemove", (ev) => {
    const r = svg.getBoundingClientRect();
    const sx = ((ev.clientX - r.left) / r.width) * W;
    const t = x0 + ((sx - padL) / (W - padL - padR)) * (x1 - x0);
    const hits = live.map((s) => ({ s, p: nearest(s.points, t) }));
    const tx = X(hits[0].p[0]);
    cross.setAttribute("x1", tx); cross.setAttribute("x2", tx); cross.setAttribute("visibility", "visible");
    dots.innerHTML = hits.map((h) => `<circle cx="${X(h.p[0])}" cy="${Y(h.p[1])}" r="3.2" fill="${h.s.color}"/>`).join("");
    tip.hidden = false;
    tip.style.left = (tx / W) * r.width + "px";
    tip.style.top = (Math.min(...hits.map((h) => Y(h.p[1]))) / H) * r.height + "px";
    tip.innerHTML = `<div class="muted">${new Date(hits[0].p[0]).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })}</div>` +
      hits.slice(0, 10).map((h) => `<div><i style="background:${h.s.color}"></i>${esc(h.s.name || "")}<span style="margin-left:auto">${fmt(h.p[1])}</span></div>`).join("");
  });
  svg.addEventListener("mouseleave", () => { tip.hidden = true; dots.innerHTML = ""; cross.setAttribute("visibility", "hidden"); });
}
function chartWithLegend(el, series, opts) {
  el.innerHTML = `<div class="chart"></div><div class="legend"></div>`;
  const c = $(".chart", el), lg = $(".legend", el);
  const draw = () => lineChart(c, series, opts);
  if (series.length > 1) {
    lg.innerHTML = series.map((s, i) => `<span data-i="${i}" class="${s.off ? "off" : ""}"><i style="background:${s.color}"></i>${esc(s.name)}</span>`).join("");
    lg.onclick = (e) => { const sp = e.target.closest("span[data-i]"); if (!sp) return; const s = series[+sp.dataset.i]; s.off = !s.off; sp.classList.toggle("off", s.off); draw(); };
  }
  draw();
}
function spark(points, color) {
  if (!points || points.length < 2) return '<span class="faint small">–</span>';
  const vs = points.map((p) => p[1]), lo = Math.min(...vs), hi = Math.max(...vs), t0 = points[0][0], t1 = points[points.length - 1][0];
  const X = (t) => 2 + ((t - t0) / (t1 - t0 || 1)) * 116, Y = (v) => 28 - ((v - lo) / (hi - lo || 1)) * 26;
  const c = color || (vs[vs.length - 1] >= vs[0] ? "var(--gain)" : "var(--loss)");
  return `<svg class="spark" viewBox="0 0 120 30" preserveAspectRatio="none"><polyline stroke="${c}" points="${points.map((p) => `${X(p[0]).toFixed(1)},${Y(p[1]).toFixed(1)}`).join(" ")}"/></svg>`;
}
const growth = (pts) => (pts && pts.length ? pts.map((p) => [p[0], p[1] / pts[0][1]]) : []);

/* ------------------------------------------------------------------------------------------ tables */
function table(cols, rows, opts = {}) {
  if (!rows.length) return `<div class="empty">${opts.empty || "Nothing here yet."}</div>`;
  const id = "t" + Math.random().toString(36).slice(2, 8);
  const head = cols.map((c, i) => `<th class="${c.n ? "n" : ""} ${c.sort ? "sortable" : ""}" data-i="${i}">${c.h}</th>`).join("");
  const labels = cols.map((c) => esc(String(c.h).replace(/<[^>]*>/g, "").trim()));
  const body = rows.map((r) => `<tr class="${opts.rowClass ? opts.rowClass(r) : ""}" ${opts.rowAttr ? opts.rowAttr(r) : ""}>${cols.map((c, i) => `<td class="${c.n ? "n" : ""}" data-label="${labels[i]}">${c.f(r)}</td>`).join("")}</tr>`).join("");
  setTimeout(() => {
    const t = document.getElementById(id);
    if (!t) return;
    const w = t.parentElement, edge = () => { w.classList.toggle("more-r", w.scrollLeft + w.clientWidth < w.scrollWidth - 4); w.classList.toggle("more-l", w.scrollLeft > 4); };
    edge(); w.addEventListener("scroll", edge, { passive: true });
    t.querySelectorAll("th.sortable").forEach((th) => th.addEventListener("click", () => {
      const c = cols[+th.dataset.i], dir = th.dataset.dir === "asc" ? "desc" : "asc";
      th.dataset.dir = dir;
      const tb = t.tBodies[0], trs = Array.from(tb.rows), idx = rows.map((_, i) => i);
      idx.sort((a, b) => { const va = c.sort(rows[a]), vb = c.sort(rows[b]); return (va > vb ? 1 : va < vb ? -1 : 0) * (dir === "asc" ? 1 : -1); });
      idx.forEach((i) => tb.appendChild(trs[i]));
    }));
  });
  return `<div class="tbl-wrap ${opts.scroll ? "scroll-y" : ""}"><table id="${id}" class="${opts.cls || ""}"><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
}
const S = (k) => (r) => (isNum(r[k]) ? r[k] : -Infinity);

/* ------------------------------------------------------------------------------------------ markdown (small and safe) */
function md(src) {
  const lines = src.replace(/\r/g, "").split("\n");
  let out = "", i = 0;
  const inline = (s) => esc(s)
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
    .replace(/(^|[^*])\*([^*\s][^*]*)\*/g, "$1<i>$2</i>")
    .replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (m, t, u) => /^(https?:)?\/\//.test(u) ? `<a href="${u}" target="_blank" rel="noopener noreferrer">${t}</a>` : `<a href="#/docs/${encodeURIComponent(resolveDoc(u))}">${t}</a>`);
  while (i < lines.length) {
    const l = lines[i];
    if (/^```/.test(l)) { let b = ""; i++; while (i < lines.length && !/^```/.test(lines[i])) b += lines[i++] + "\n"; i++; out += `<pre><code>${esc(b)}</code></pre>`; continue; }
    const h = l.match(/^(#{1,4})\s+(.*)/);
    if (h) { out += `<h${h[1].length}>${inline(h[2])}</h${h[1].length}>`; i++; continue; }
    if (/^\s*\|.*\|\s*$/.test(l) && i + 1 < lines.length && /^\s*\|?\s*:?-{2,}/.test(lines[i + 1])) {
      const cells = (s) => s.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
      let t = `<div class="tbl-wrap"><table><thead><tr>${cells(l).map((c) => `<th>${inline(c)}</th>`).join("")}</tr></thead><tbody>`;
      i += 2;
      while (i < lines.length && /^\s*\|/.test(lines[i])) { t += `<tr>${cells(lines[i]).map((c) => `<td>${inline(c)}</td>`).join("")}</tr>`; i++; }
      out += t + "</tbody></table></div>"; continue;
    }
    if (/^\s*([-*]|\d+\.)\s+/.test(l)) {
      const ordered = /^\s*\d+\./.test(l); let t = ordered ? "<ol>" : "<ul>";
      while (i < lines.length && /^\s*([-*]|\d+\.)\s+/.test(lines[i])) {
        let item = lines[i].replace(/^\s*([-*]|\d+\.)\s+/, ""); i++;
        while (i < lines.length && /^\s{2,}\S/.test(lines[i]) && !/^\s*([-*]|\d+\.)\s+/.test(lines[i])) item += " " + lines[i++].trim();
        t += `<li>${inline(item)}</li>`;
      }
      out += t + (ordered ? "</ol>" : "</ul>"); continue;
    }
    if (/^>\s?/.test(l)) { let b = ""; while (i < lines.length && /^>\s?/.test(lines[i])) b += lines[i++].replace(/^>\s?/, "") + " "; out += `<blockquote>${inline(b)}</blockquote>`; continue; }
    if (/^\s*$/.test(l)) { i++; continue; }
    if (/^-{3,}\s*$/.test(l)) { out += "<hr class=rule>"; i++; continue; }
    let p = l; i++;
    while (i < lines.length && lines[i].trim() && !/^(#{1,4}\s|```|\s*([-*]|\d+\.)\s|\s*\||>)/.test(lines[i])) p += " " + lines[i++];
    out += `<p>${inline(p)}</p>`;
  }
  return out;
}
let currentDoc = "";
function resolveDoc(u) {
  const clean = u.split("#")[0];
  if (!clean) return currentDoc;
  const base = currentDoc.includes("/") ? currentDoc.slice(0, currentDoc.lastIndexOf("/") + 1) : "";
  const parts = (clean.startsWith("/") ? clean.slice(1) : base + clean).split("/");
  const st = [];
  for (const p of parts) { if (p === "..") st.pop(); else if (p && p !== ".") st.push(p); }
  return st.join("/");
}

/* ------------------------------------------------------------------------------------------ status strip (always on) */
let OVERVIEW = null;
async function refreshStrip() {
  try {
    OVERVIEW = await api("/api/overview");
  } catch (e) {
    $("#strip-state").innerHTML = `<span class="dot bad"></span>Server unreachable`;
    $("#strip-items").innerHTML = `<span class="muted">${esc(e.message)}. Start it again with APEX Control Center.bat.</span>`;
    return;
  }
  const o = OVERVIEW, bad = (o.health.bad || []).length, flags = o.flags.length;
  const st = o.health.at == null ? `<span class="dot wait"></span>Checking…` : bad ? `<span class="dot warn"></span>${bad} need${bad === 1 ? "s" : ""} a look` : `<span class="dot ok"></span>All healthy`;
  $("#strip-state").innerHTML = st + `<span class="strip-more" aria-hidden="true">${o.loops.length + 3} services</span>`;
  const SHORT = { stack_testnet: "Trading loop", fast_watch: "Watch", hl_outcomes_trades: "Trade feed", hl_outcomes_record: "Book recorder" };
  const loops = o.loops.map((l) => `<span title="${esc(l.label)}${l.pid ? ", PID " + l.pid : ""}: ${l.running === true ? "running" : l.running === false ? "stopped" : "unknown"}"><span class="dot ${l.running === true ? "ok" : l.running === false ? "bad" : "muted"}"></span>${esc(SHORT[l.name] || l.label)}</span>`).join("");
  document.title = (bad ? `(${bad}) ` : "") + "APEX Control Center";
  const tapeAge = Math.max(...Object.values(o.tape).map((t) => (isNum(t.age_s) ? t.age_s : 1e9)));
  const fund = o.ticks.fund || {}, cb = o.ticks.crypto_book || {};
  $("#strip-items").innerHTML = loops +
    `<span title="Newest market tape write"><span class="dot ${fresh(tapeAge, 120, 600)}"></span>Tape ${tapeAge < 1e8 ? ago(tapeAge) : "missing"}</span>` +
    `<span title="Last good fund cycle"><span class="dot ${fresh(fund.age_s, 3900, 7500)}"></span>Fund ${ago(fund.age_s)}</span>` +
    `<span title="Last good crypto book cycle"><span class="dot ${fresh(cb.age_s, 3900, 7500)}"></span>Crypto ${ago(cb.age_s)}</span>` +
    (flags ? `<span><span class="pill solid-halt">${flags} flag${flags > 1 ? "s" : ""} set</span></span>` : "");
}
function clock() {
  const d = new Date();
  $("#strip-clock").innerHTML = `<b>${d.toISOString().slice(11, 16)}</b> UTC &nbsp; <b>${d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })}</b> local`;
}

/* ------------------------------------------------------------------------------------------ pages */
const pages = {};
const UI = { runnerTab: "positions", bookTab: "fund", fwdGroup: "all", regFilter: "all", regSearch: "", papersView: "table", logName: "", logGrep: "", logN: 400, logFollow: true, docName: "", testnetTab: "fills", showInactive: false };

function head(title, sub, actions = "") { return `<div class="page-head"><div><h1>${title}</h1>${sub ? `<div class="sub">${sub}</div>` : ""}</div><div class="actions">${actions}</div></div>`; }
function flagPills(f) {
  if (!f) return "";
  return [f.HALT ? '<span class="pill solid-halt">HALT</span>' : "", f.FLATTEN ? '<span class="pill solid-bad">FLATTEN</span>' : "", f.REFUSED ? '<span class="pill solid-bad">REFUSED</span>' : ""].join(" ");
}
function activeCopy(r, tn) { return !r.testnet || (tn && r.base === tn.runner); }

/* ---- overview */
pages.overview = async () => {
  const o = OVERVIEW || (await api("/api/overview"));
  const h = o.health, bad = h.bad || [];
  const tn = o.testnet || {};
  const rn = o.runners.filter((r) => !r.error && activeCopy(r, tn));
  const paperRunners = rn.filter((r) => !r.testnet);
  const dayKnown = paperRunners.filter((r) => isNum(r.day_pnl));       // no runner has a figure yet: a dash, not $0.00
  const today = dayKnown.length ? dayKnown.reduce((a, r) => a + r.day_pnl, 0) : null;
  const fund = o.books.fund || {}, cb = o.books.crypto_book || {};
  const verdict = h.at == null
    ? `<div class="verdict ok"><div class="glyph">…</div><div><h1>Running the first status check</h1><div class="meta">It reads the tape and every scorer; about ten seconds.</div></div></div>`
    : `<div class="verdict ${bad.length ? "bad" : "ok"}"><div class="glyph">${bad.length ? bad.length : "✓"}</div><div>
        <h1>${bad.length ? (bad.length === 1 ? "One thing needs a look." : `${bad.length} things need a look.`) : "Everything is running and inside its limits."}</h1>
        ${await attentionList(bad)}
        <div class="meta">Status check ${when(h.at)} (${h.took_s ?? "?"} s, ${h.n_lines} lines). ${act("health.refresh", {}, "Check again", "ghost small")}</div></div></div>`;
  const figs = [
    [`Fund ${moneyPill("paper")}`, money(fund.equity), `${smoney(fund.day_pnl)} today, from $100,000 simulated`, ACCOUNTS.fund.what],
    [`Crypto book ${moneyPill("paper")}`, money(cb.equity), `${smoney(cb.day_pnl)} today, from $100,000 simulated`, ACCOUNTS.crypto_book.what],
    [`Testnet account ${moneyPill("testnet")}`, money(tn.equity), `<span id="ov-tn-day">${smoney(tn.day_pnl)} in 24 h</span>, copying ${esc(tn.runner || "?")} at ${num(tn.gear, 1)}×`, accountInfo((tn.runner || "stack_max") + "/testnet").what],
    [`Paper runners today`, smoney(today), `${paperRunners.length} runners, $10,000 simulated each`, "The hourly paper runners together: how much their simulated $10,000 accounts made or lost since 00:00 UTC."],
    ["Operator flags", `<span class="${o.flags.length ? "warnc" : ""}">${o.flags.length}</span>`, o.flags.length ? o.flags.map((f) => `${esc(f.flag)} ${esc(runnerLabel(f.runner))}`).join(", ") : "nothing halted or flattened", "Halt, flatten, pause and circuit-breaker switches currently set by you."],
  ];
  const board = boardTable(o.runners, o.books, tn, true);
  view.innerHTML = verdict +
    moneyBanner(o.mainnet) +
    ((o.notices || []).length ? `<section class="panel" style="margin-bottom:18px;border-color:rgba(214,251,62,.35)"><div class="panel-head"><h2>For you</h2><a href="#/strategies">Open Strategies</a></div>${o.notices.map((x) => `<div class="small" style="padding:4px 0"><span class="pill ${x.kind === "change" ? "muted" : "ok"}">${x.kind === "change" ? "changed" : x.kind === "ready" ? "ready" : "candidate"}</span> ${esc(x.text)}</div>`).join("")}</section>` : "") +
    `<div class="figures">${figs.map((f) => `<div class="fig" title="${esc(f[3] || "")}"><div class="k">${f[0]}</div><div class="v">${f[1]}</div><div class="s">${f[2]}</div></div>`).join("")}</div>` +
    `<div class="grid g-main"><div class="stack">
      <section class="panel"><div class="panel-head"><h2>Accounts</h2><span class="hint">Hover a name for what it is. Click a row to open it.</span></div>${board}</section>
      <section class="panel"><div class="panel-head"><h2>Growth of 1, every account</h2><span class="hint">Click a name to hide it</span></div><div id="ov-chart"></div></section>
     </div><div class="stack">
      <section class="panel"><h3>Services</h3>${servicesMini(o)}</section>
      <section class="panel"><h3>Recent controls</h3><div id="ov-audit" class="small muted">Loading…</div></section>
      <section class="panel"><h3>Machine</h3>${machineMini(o.machine)}</section>
     </div></div>`;
  const series = [];
  rn.forEach((r) => r.curve && r.curve.length > 1 && series.push({ name: runnerLabel(r.name), points: growth(r.curve) }));
  [fund, cb].forEach((b) => b.curve && b.curve.length > 1 && series.push({ name: b.name === "fund" ? "fund" : "crypto book", points: growth(b.curve) }));
  series.forEach((s, i) => (s.color = PALETTE[i % PALETTE.length]));
  chartWithLegend($("#ov-chart"), series, { height: 260, base: 1, fmt: (v) => ((v - 1) * 100).toFixed(1) + "%" });
  // the desk's own 24-hour figure and its period: after a reset under a day ago it is the count since the reset, and says so
  api("/api/desk").then((dk) => {
    const L = dk.live || {}, W1 = (L.windows || {})["1d"] || {}, el = $("#ov-tn-day");
    if (el && L.ok && isNum(W1.total_pnl)) el.innerHTML = `${smoney(W1.total_pnl)} ${esc(periodLabel(L, "1d", "in 24 h"))}`;
  }).catch(() => { });
  api("/api/audit", { n: 6 }).then((a) => { $("#ov-audit").innerHTML = auditList(a.audit.filter((x) => !String(x.action).startsWith("app.")).slice(0, 6)) || "No controls used yet."; }).catch(() => { });
};
function boardTable(runners, books, tn, compact) {
  const rows = [];
  runners.forEach((r) => { if (!r.error && (activeCopy(r, tn) || UI.showInactive)) rows.push({ kind: "runner", ...r, inactive: !activeCopy(r, tn) }); });
  Object.values(books || {}).forEach((b) => !b.error && rows.push({ kind: "book", name: b.name, equity: b.equity, day_pnl: b.day_pnl, day_return: b.day_return, return: b.return, drawdown: b.drawdown, curve: b.curve, control: b.control, health: b.health, ran_age_s: b.health_age_s, status: b.health && b.health.consecutive_errors ? "error" : "ok" }));
  const cols = [
    { h: "Account", f: (r) => { const a = accountInfo(r.name); return `<div class="name" title="${esc(a.what)}">${esc(r.kind === "book" ? a.short : runnerLabel(r.name))}${a.money === "testnet" ? " " + moneyPill("testnet") : ""}<small>${r.inactive ? "handed over, no longer trading" : "from " + esc(a.start)}</small></div>`; }, sort: (r) => r.name },
    { h: "Equity", n: 1, f: (r) => money(r.equity), sort: S("equity") },
    { h: "Today", n: 1, f: (r) => `${smoney(r.day_pnl)}<div class="small">${pct(r.day_return)}</div>`, sort: S("day_pnl") },
    { h: "Since start", n: 1, f: (r) => pct(r.return), sort: S("return") },
    { h: "Drawdown", n: 1, f: (r) => `<span class="${r.drawdown > 0.05 ? "down" : ""}">${upct(r.drawdown, 2)}</span>`, sort: S("drawdown") },
    { h: "Model margin", f: (r) => (r.kind === "book" ? DASH : `<div style="display:flex;gap:6px;align-items:center">${marginBar(r.margin_use)}</div>`), sort: S("margin_use") },
    { h: "Last cycle", f: (r) => `<div style="white-space:nowrap" title="${esc(r.trigger || "")}">${statusPill(r.status)} <span class="small muted">${ago(r.ran_age_s)}</span></div>${r.trigger ? `<div class="small faint trig">${esc(String(r.trigger))}</div>` : ""}` },
    { h: "Flags", f: (r) => r.kind === "book" ? [(r.control || {}).paused ? '<span class="pill solid-halt">PAUSED</span>' : "", (r.control || {}).level ? `<span class="pill warn">L${r.control.level}</span>` : ""].join(" ") || '<span class="faint">–</span>' : flagPills(r.flags) || '<span class="faint">–</span>' },
    { h: "Curve", f: (r) => spark(r.curve) },
  ];
  return table(cols, rows, { cls: "board", rowClass: (r) => "click" + (r.inactive ? " dim" : ""), rowAttr: (r) => `data-href="${r.kind === "book" ? "#/books/" + r.name : "#/runner/" + encodeURIComponent(r.name)}"` });
}
document.addEventListener("click", (e) => {
  const g = e.target.closest("[data-goto]");
  if (g) { if (g.dataset.goto === "reload") location.reload(); else location.hash = g.dataset.goto; return; }
  const tr = e.target.closest("tr[data-href]");
  if (tr && !e.target.closest("button,a,input,select")) location.hash = tr.dataset.href;
});
function servicesMini(o) {
  const rows = o.loops.map((l) => `<div class="control-row"><div class="what"><b>${esc(l.label)}</b><span>${l.pid ? "PID " + l.pid : "no PID file"}${l.proc ? ` · ${l.proc.rss_mb} MB` : ""}</span></div>${l.running === true ? '<span class="pill ok">running</span>' : l.running === false ? '<span class="pill bad">stopped</span>' : '<span class="pill muted">unknown</span>'}</div>`).join("");
  const tape = Object.entries(o.tape).map(([k, t]) => `<span title="${esc(t.file || "")}"><span class="dot ${fresh(t.age_s, 120, 600)}"></span>${k} ${ago(t.age_s)}</span>`).join(" &nbsp; ");
  return rows + `<div class="control-row"><div class="what"><b>Market tape</b><span>${tape}</span></div></div><div style="margin-top:10px"><a href="#/services">All services, tasks and jobs</a></div>`;
}
function machineMini(m) {
  if (!m) return "";
  return `<div class="small">${[["Disk free", isNum(m.disk_free_gb) ? m.disk_free_gb + " GB" : null], ["Memory", isNum(m.mem_used_pct) ? m.mem_used_pct + "% used" : null], ["Commit free", isNum(m.commit_free_gb) ? m.commit_free_gb + " GB" : null], ["CPU", isNum(m.cpu_pct) ? m.cpu_pct + "%" : null], ["Python", m.python]].filter((x) => x[1]).map((x) => `<div class="control-row" style="padding:6px 0"><span class="muted">${x[0]}</span><span class="num">${esc(x[1])}</span></div>`).join("")}</div>`;
}
function auditList(rows) {
  return rows.map((a) => `<div class="control-row" style="padding:7px 0"><div class="what"><b style="font-weight:500">${esc(a.action)} ${esc(a.params && (a.params.target || "") || "")} ${a.params && a.params.value !== undefined ? esc(typeof a.params.value === "object" ? a.params.value.cmd : a.params.value) : ""}</b><span>${when(a.t)}</span></div>${a.ok ? '<span class="pill ok">done</span>' : `<span class="pill bad" title="${esc(a.error || "")}">refused</span>`}</div>`).join("");
}

/* ---- runners list */
pages.runners = async () => {
  const [r, o] = await Promise.all([api("/api/runners"), OVERVIEW ? Promise.resolve(OVERVIEW) : api("/api/overview")]);
  const tn = o.testnet || {};
  view.innerHTML = head("Runners", "The stack runners trade paper books hourly from the same targets; one of them is copied to the Hyperliquid testnet account. The 5-minute watch checks their limits between passes.",
    `<label class="small muted"><input type="checkbox" id="show-inactive" ${UI.showInactive ? "checked" : ""}> show handed-over testnet copies</label>`) +
    `<section class="panel">${boardTable(r.runners, {}, tn)}</section>
     <section class="panel" style="margin-top:16px"><div class="panel-head"><h2>Equity, paper runners</h2></div><div id="rn-chart"></div></section>`;
  $("#show-inactive").onchange = (e) => { UI.showInactive = e.target.checked; render(); };
  const series = r.runners.filter((x) => !x.error && !x.testnet && x.curve && x.curve.length > 1).map((x, i) => ({ name: x.name, points: x.curve, color: PALETTE[i % PALETTE.length] }));
  chartWithLegend($("#rn-chart"), series, { height: 280, fmt: (v) => usd0(v) });
};

/* ---- one runner */
pages.runner = async (name) => {
  const r = await api("/api/runner", { name });
  const testnet = r.testnet;
  const f = r.flags || {};
  const controls = `
    <div class="control-row"><div class="what"><b>Halt</b><span>${f.HALT ? "Halted: no orders are sent. Its own limit flattens still fire." : "Stop every order from this runner until resumed."}</span></div>
      ${f.HALT ? act("runner.halt", { target: name, value: false }, "Resume", "halt on") : act("runner.halt", { target: name, value: true }, "Halt", "halt")}</div>
    <div class="control-row"><div class="what"><b>Flatten</b><span>${f.FLATTEN ? "Flatten in force: the runner closes everything and stays flat." : "Close every position within minutes and stay flat."}</span></div>
      ${f.FLATTEN ? act("runner.flatten", { target: name, value: false }, "Lift flatten", "danger on") : act("runner.flatten", { target: name, value: true }, "Flatten", "danger")}</div>
    ${r.has_testnet ? `<div class="control-row"><div class="what"><b>Testnet copy</b><span>This runner's testnet account folder.</span></div><a href="#/runner/${encodeURIComponent(name + "/testnet")}">Open</a></div>` : ""}
    ${testnet ? `<div class="control-row"><div class="what"><b>Gear, force, restart</b><span>Account-wide testnet settings.</span></div><a href="#/testnet">Testnet page</a></div>` : ""}`;
  const figs = [
    ["Equity", money(r.equity), `peak ${money(r.peak)}`],
    ["Today", smoney(r.day_pnl), pct(r.day_return)],
    ["Since start", pct(r.return), `from ${money(r.start_equity)}`],
    ["Drawdown", upct(r.drawdown, 2), `worst ${upct(r.max_dd, 2)}`],
    ["Model margin", upct(r.margin_use, 1), `portfolio-margin assumption${isNum(r.margin_trigger) ? ` · target 80%, the hourly watch cuts past ${upct(r.margin_trigger, 0)}` : ""}${r.exposure ? ` · gross ${num(r.exposure.gross_x, 2)}× · net ${num(r.exposure.net_x, 2)}×` : ""}`],
    ["Funding", smoney(r.funding_paid), testnet ? `shadow equity ${money(r.shadow_equity)}` : "paid (−) or received (+)"],
  ];
  const ai = accountInfo(name);
  view.innerHTML = head(`${esc(runnerLabel(name))} ${moneyPill(ai.money)} ${flagPills(f)}`,
    `<span class="what">${esc(ai.what)} Started with ${esc(ai.start)}.</span><br>${statusPill(r.status)} last cycle ${when(r.ran)} (${ago(r.ran_age_s)})${r.trigger ? ", trigger: " + esc(r.trigger) : ""}. Last traded ${ago(r.traded_age_s)}. 5-minute watch ${statusPill(r.fast.status)} ${ago(r.fast.age_s)}.`,
    `<button class="ghost" data-goto="#/runners">All runners</button>`) +
    `<div class="figures">${figs.map((x) => `<div class="fig"><div class="k">${x[0]}</div><div class="v">${x[1]}</div><div class="s">${x[2]}</div></div>`).join("")}</div>
    <div class="grid g-main">
      <section class="panel"><div class="panel-head"><h2>Equity</h2><span class="hint">${r.cycles_n} journal cycles</span></div><div id="rd-chart"></div></section>
      <section class="panel"><h3>Controls</h3>${controls}
        ${(r.notes || []).length || (r.fast.reasons || []).length ? `<hr class="rule"><h4>Notes</h4><ul class="small" style="padding-left:16px;margin:6px 0">${[...r.notes, ...r.fast.reasons].map((n) => `<li>${esc(n)}</li>`).join("")}</ul>` : ""}
        ${r.funding_stopped && r.funding_stopped.length ? `<div class="small muted">Funding stop holds out: ${r.funding_stopped.map(esc).join(", ")}</div>` : ""}
      </section>
    </div>
    <section class="panel" style="margin-top:16px">
      <div class="tabs" id="rd-tabs">${[["positions", `Positions (${r.positions.length})`], ["cycles", "Cycles"], ["tickets", "Order tickets"], ["targets", "Targets"], ["raw", "Funding stops, fade legs, last run"]].map(([k, t]) => `<button data-tab="${k}" class="${UI.runnerTab === k ? "on" : ""}">${t}</button>`).join("")}</div>
      <div id="rd-body"></div>
    </section>`;
  lineChart($("#rd-chart"), [{ name: runnerLabel(name), points: r.curve, color: ACID }], { height: 240, area: true, base: r.start_equity, fmt: (v) => usd0(v) });
  const body = $("#rd-body");
  const drawTab = () => {
    $$("#rd-tabs button").forEach((b) => b.classList.toggle("on", b.dataset.tab === UI.runnerTab));
    if (UI.runnerTab === "positions") body.innerHTML = positionsBlock(r.positions, r.exposure, testnet);
    if (UI.runnerTab === "cycles") body.innerHTML = cyclesTable(r.cycles);
    if (UI.runnerTab === "tickets") body.innerHTML = `<pre class="block" style="max-height:560px">${hlLog(r.tickets.slice().reverse().join("\n"))}</pre>`;
    if (UI.runnerTab === "targets") {
      const t = Object.entries(r.extra_applied || {}).map(([coin, w]) => ({ coin, w })).sort((a, b) => Math.abs(b.w) - Math.abs(a.w));
      const mx = Math.max(0.01, ...t.map((x) => Math.abs(x.w)));
      body.innerHTML = `<p class="small muted">The overlay weights applied on the last pass (share of equity).</p>` + table([{ h: "Market", f: (x) => esc(x.coin), sort: (x) => x.coin }, { h: "Weight", f: (x) => wbar(x.w, mx), sort: (x) => x.w }], t, { scroll: true, empty: "No overlay targets on the last pass." });
    }
    if (UI.runnerTab === "raw") body.innerHTML = `<div class="grid g3"><div><h4>Last run</h4><pre class="block">${esc(JSON.stringify(r.last_run, null, 1))}</pre></div><div><h4>Funding stops</h4><pre class="block">${esc(JSON.stringify(r.funding_stop, null, 1))}</pre></div><div><h4>Fade legs</h4><pre class="block">${esc(JSON.stringify(r.fade_legs_detail, null, 1))}</pre><h4 style="margin-top:12px">Files</h4><div class="small muted">${r.files.map(esc).join(", ")}</div></div></div>`;
  };
  $("#rd-tabs").onclick = (e) => { const b = e.target.closest("button[data-tab]"); if (b) { UI.runnerTab = b.dataset.tab; drawTab(); } };
  drawTab();
};
function positionsBlock(pos, ex, testnet) {
  if (!pos.length) return '<div class="empty">Flat: no positions.</div>';
  const mx = Math.max(0.01, ...pos.map((p) => Math.abs(p.weight || 0)));
  const groups = {};
  pos.forEach((p) => { const g = p.venue; groups[g] = groups[g] || { n: 0, net: 0, gross: 0 }; groups[g].n++; groups[g].net += p.notional || 0; groups[g].gross += Math.abs(p.notional || 0); });
  const sum = ex ? `<div class="figures" style="margin-bottom:14px">${[["Long", money(ex.long, 0)], ["Short", money(-ex.short, 0)], ["Net", smoney(ex.net, 0)], ["Gross", `${money(ex.gross, 0)} <span class="small muted">${num(ex.gross_x, 2)}×</span>`], ...Object.entries(groups).map(([g, v]) => [`${g} (${v.n})`, `${smoney(v.net, 0)} <span class="small muted">net</span>`])].map((x) => `<div class="fig"><div class="k">${x[0]}</div><div class="v" style="font-size:19px">${x[1]}</div></div>`).join("")}</div>` : "";
  const cols = [
    { h: "Market", f: (p) => `<b>${esc(p.coin)}</b>${testnet ? ` <span class="pill ${p.leg === "real" ? "ok" : "muted"}">${p.leg}</span>` : ""}`, sort: (p) => p.coin },
    { h: "Side", f: (p) => `<span class="${p.side === "long" ? "up" : "down"}">${p.side}</span>`, sort: (p) => p.side },
    { h: "Quantity", n: 1, f: (p) => qty(p.qty), sort: S("qty") },
    { h: "Mark", n: 1, f: (p) => px(p.px), sort: S("px") },
    { h: "Notional", n: 1, f: (p) => smoney(p.notional, 0), sort: (p) => Math.abs(p.notional || 0) },
    { h: "Weight of equity", f: (p) => wbar(p.weight, mx), sort: (p) => p.weight || 0 },
  ];
  return sum + table(cols, pos, { scroll: true });
}
function cyclesTable(cycles) {
  return table([
    { h: "Ran", f: (c) => when(c.ran), sort: (c) => c.ran },
    { h: "Cycle", f: (c) => `<span class="small mono">${esc(c.cycle || "")}</span>` },
    { h: "Status", f: (c) => statusPill(c.status) },
    { h: "Equity", n: 1, f: (c) => money(c.equity), sort: S("equity") },
    { h: "Orders", n: 1, f: (c) => `${c.fills_ok}/${c.orders}${c.failed ? ` <span class="down">${c.failed} failed</span>` : ""}`, sort: (c) => c.orders },
    { h: "Notes", f: (c) => `<span class="small">${esc([c.reason && c.reason !== "ok" ? c.reason : "", ...c.notes, ...(c.blocked.length ? ["gate blocked " + c.blocked.join(", ")] : [])].filter(Boolean).join(" · ").slice(0, 300))}</span>` },
  ], cycles, { scroll: true });
}
function hlLog(t) {
  return esc(t).split("\n").map((l) => /error|traceback|failed|refused|exception|BLOCK/i.test(l) ? `<span class="hl-err">${l}</span>` : /warn|stale|skipped|held/i.test(l) ? `<span class="hl-warn">${l}</span>` : / PASS|\bok\b|traded/i.test(l) ? `<span class="hl-ok">${l}</span>` : l).join("\n");
}

/* ---- testnet */
pages.testnet = async () => {
  const t = await api("/api/testnet");
  const s = t.summary || {}, st = t.status || {}, gap = t.gap || {}, fl = t.flags || {};
  const sub = t.runner ? `state/hl_core_exec/${t.runner}/testnet` : "";
  const ctrl = `
    <div class="control-row wrap"><div class="what"><b>Gear</b><span>Real legs at gear × the runner's size. Read every pass; 1 to 5.${isNum(t.gear_target) && t.gear_target !== t.gear ? ` <b class="warnc">Moving to ${num(t.gear_target, 1)}×, one step an hour${t.gear_wait ? `; next step waits: ${esc(t.gear_wait)}` : ""}.</b> Set stops it here.` : " Set jumps at once; Glide moves one step an hour, which costs less on thin books."}</span></div>
      <div class="gear"><input type="range" id="gear" min="1" max="5" step="0.5" value="${UI.gearPick ?? t.gear}"><span class="gv" id="gear-v">${num(UI.gearPick ?? t.gear, 1)}×</span><button class="caution small" id="gear-set" ${(UI.gearPick ?? t.gear) === t.gear && !isNum(t.gear_target) ? "disabled" : ""}>Set</button><button class="ghost small" id="gear-glide" ${(UI.gearPick ?? t.gear) === t.gear ? "disabled" : ""}>Glide</button></div></div>
    <div class="control-row"><div class="what"><b>Force one pass</b><span>${fl.FORCE ? "Pending: the next loop pass trades to targets, then removes the flag." : "Trade to targets on the next loop pass (after a gear or balance change)."}</span></div>
      ${fl.FORCE ? act("testnet.cancel_flag", { value: "FORCE" }, "Cancel", "ghost small") : act("testnet.force", {}, "Force", "caution")}</div>
    <div class="control-row"><div class="what"><b>Restart copy and watch</b><span>${fl.RESTART ? "Pending: the scheduled keepalive restarts them within 15 minutes." : "Restarts on the current code, runner and gear at keepalive's next scheduled run (every 15 minutes)."}</span></div>
      ${fl.RESTART ? act("testnet.cancel_flag", { value: "RESTART" }, "Cancel", "ghost small") : act("testnet.restart", {}, "Restart", "caution")}</div>
    <div class="control-row"><div class="what"><b>Reset the performance count</b><span>Counts P&amp;L, win rate and every period from now. Closes nothing.</span></div>
      ${act("testnet.reset", {}, "Reset", "danger")}</div>
    <div class="control-row"><div class="what"><b>Lower leverage at a size limit</b><span>${fl.LEVERAGE_AUTO ? "On: when the exchange refuses to grow a position past the size its leverage allows, that market's leverage is stepped down one notch and the order goes again next pass." : "Off: a position that reaches the size its leverage allows stays there (the order is skipped, not failed). Turn on to let the copy step that market's leverage down and keep building."}</span></div>
      ${fl.LEVERAGE_AUTO ? act("testnet.leverage_auto", { value: false }, "Turn off", "ghost small") : act("testnet.leverage_auto", { value: true }, "Turn on", "caution")}</div>
    <div class="control-row"><div class="what"><b>Runner followed</b><span>Switching hands the account to another stack runner at the next restart.</span></div>
      <div class="actions"><select id="tn-runner">${t.runners.map((r) => `<option ${r === (UI.tnPick || t.runner) ? "selected" : ""}>${r}</option>`).join("")}</select><button class="danger small" id="tn-switch" ${(UI.tnPick || t.runner) === t.runner ? "disabled" : ""}>Switch</button></div></div>
    ${t.runner ? `<div class="control-row"><div class="what"><b>Halt / flatten this account</b><span>Per-account flags in ${esc(sub)}.</span></div><a href="#/runner/${encodeURIComponent(t.runner + "/testnet")}">Open the account</a></div>` : ""}`;
  const refusedNote = t.refused ? `<section class="panel" style="border-color:rgba(227,115,95,.6);margin-bottom:16px"><h2 class="down">The testnet copy is holding after a refusal</h2><pre class="block">${esc(t.refused)}</pre><div class="actions" style="margin-top:10px">${act("testnet.clear_refused", { target: t.runner }, "Clear refusal", "danger")}</div></section>` : "";
  const figs = [
    ["Account equity", `<span id="tn-eq">${money(s.equity)}</span>`, `<span id="tn-day">reading the exchange…</span>`],
    ["Drawdown", upct(s.drawdown, 2), s.baseline_from ? `from the peak since the reset, ${money(s.peak)}${isNum(s.stop_peak) && s.stop_peak > s.peak + 0.5 ? ` · the stop still counts from the all-time peak ${money(s.stop_peak)} (${upct(s.stop_drawdown, 2)})` : ""}` : `peak ${money(s.peak)}`],
    ["Model margin (portfolio-margin assumption)", upct(s.margin_use, 1), `every leg, simulated ones included${isNum(s.margin_trigger) ? ` · target 80%, the hourly watch cuts past ${upct(s.margin_trigger, 0)}` : ""} · not the exchange's margin: mainnet takes no portfolio margin`],
    ["Return vs paper", pct(gap.testnet_return), `paper modelled ${pct(gap.paper_return_modelled)} · gap ${pct(gap.gap_to_paper)}`],
    [(t.fill_stats || {}).since ? "Fills since the reset" : "Fills (last 150)", `${(t.fill_stats || {}).ok ?? "–"}<span class="small muted"> ok</span>`, `${(t.fill_stats || {}).failed ?? 0} failed · avg slip ${num((t.fill_stats || {}).avg_slip_bp, 2)} bp`],
    ["Copy status", statusPill(st.status), `${esc(st.cycle || "")} ${when(st.ran)}`],
  ];
  view.innerHTML = head(`Testnet account ${moneyPill("testnet")} ${flagPills(s.flags)}`,
    `<span class="what">Real orders on Hyperliquid's practice exchange with demo money that cannot be withdrawn. It copies one paper runner, each real position sized at the runner's size times the gear. Markets the testnet cannot fill are carried on paper as shadow legs.</span><br>Following <b>${esc(t.runner || "nothing")}</b> at <b>${num(t.gear, 1)}×</b>. ${t.configured ? "Identity file present (never read here)." : '<span class="down">state/testnet/run.ps1 is missing: the copy cannot start.</span>'} ${t.address ? `Account <span class="mono">${esc(t.address.slice(0, 8))}…${esc(t.address.slice(-4))}</span>.` : ""}`,
    `<button class="ghost" id="tn-live">Read the account from the exchange</button>`) + refusedNote +
    `<div class="figures">${figs.map((x) => `<div class="fig"><div class="k">${x[0]}</div><div class="v">${x[1]}</div><div class="s">${x[2]}</div></div>`).join("")}</div>
    <div class="grid g-main">
      <div class="stack">
        <section class="panel"><div class="panel-head"><h2>Account equity</h2><span class="hint" id="tn-chart-hint">from Hyperliquid</span></div><div id="tn-chart"></div></section>
        <section class="panel" id="tn-live-panel" hidden></section>
      </div>
      <section class="panel"><h3>Controls</h3>${ctrl}</section>
    </div>
    <div class="grid g2" style="margin-top:16px">
      <section class="panel"><div class="panel-head"><h2>Why testnet differs from paper</h2><span class="hint">${esc(gap.from || "")} to ${esc(gap.to || "")}, ${num(gap.hours, 1)} h</span></div>${waterfall(gap.parts)}<p class="small muted" style="margin-top:10px">${esc(gap.funding_source || "")}</p></section>
      <section class="panel"><h2>Legs</h2><p class="small muted">Real legs trade on the testnet. Shadow legs are markets the testnet cannot fill (no book, priced off the oracle, or not listed) and are carried on paper. A shadow leg returns to the account as soon as its book can take it.</p>
        <h4>Real (${(st.real_legs || []).length})</h4><p class="small">${(st.real_legs || []).map(esc).join(", ") || "–"}</p>
        <h4>Shadow (${(st.shadow_legs || []).length})</h4><p class="small">${(st.shadow_legs || []).map(esc).join(", ") || "–"}</p>
        ${t.no_book && Object.keys(t.no_book).length ? `<h4>Sent to the shadow for a day</h4><pre class="block">${esc(JSON.stringify(t.no_book, null, 1))}</pre>` : ""}</section>
    </div>
    <section class="panel" style="margin-top:16px" id="tn-markets"><div class="panel-head"><h2>Every leg, and where it trades</h2><span class="hint">reading the exchange…</span></div><div class="skeleton" style="height:120px"></div></section>
    <section class="panel" style="margin-top:16px">
      <div class="tabs" id="tn-tabs">${[["fills", "Fills"], ["skipped", "Skipped orders"], ["handover", "Copies and handovers"], ["keepalive", "Keepalive log"], ["loop", "Loop log"], ["profit", "Profitability report"]].map(([k, x]) => `<button data-tab="${k}" class="${UI.testnetTab === k ? "on" : ""}">${x}</button>`).join("")}</div>
      <div id="tn-body"></div></section>`;
  api("/api/desk").then((dk) => {                                   // the account's own value history from Hyperliquid, not the copy's journal
    const L = dk.live || {}, W = (L.windows || {}).track || {}, v = (((L.curves || {}).track || {}).value || []);
    const de = $("#tn-day"), ee = $("#tn-eq"), ch = $("#tn-chart-hint");
    if (ee && isNum(L.equity)) ee.innerHTML = money(L.equity);
    if (de) de.innerHTML = isNum(W.total_pnl) ? `${signed$(W.total_pnl)} ${esc(periodLabel(L, "track"))}` : "";
    if (ch) ch.textContent = `${periodLabel(L, "track")} · read from Hyperliquid each minute`;
    lineChart($("#tn-chart"), v.length > 1 ? [{ name: "Account value (Hyperliquid)", points: v, color: ACID }] : [{ name: "testnet", points: s.curve || [], color: ACID }],
      { height: 240, area: true, fmt: (x) => usd0(x) });
  }).catch(() => lineChart($("#tn-chart"), [{ name: "testnet", points: s.curve || [], color: ACID }], { height: 240, area: true, base: s.start_equity, fmt: (v) => usd0(v) }));
  const g = $("#gear"), gv = $("#gear-v"), gs = $("#gear-set");
  const gg = $("#gear-glide");
  g.oninput = () => { UI.gearPick = +g.value; gv.textContent = num(+g.value, 1) + "×"; gs.disabled = +g.value === t.gear && !isNum(t.gear_target); if (gg) gg.disabled = +g.value === t.gear; };
  if (gg) gg.onclick = async () => { const r = await control("testnet.gear_glide", { value: +g.value }); if (r && r.ok) UI.gearPick = null; };
  gs.onclick = async () => { const r = await control("testnet.gear", { value: +g.value }); if (r && r.ok) UI.gearPick = null; };
  const sel = $("#tn-runner"), sw = $("#tn-switch");
  sel.onchange = () => { UI.tnPick = sel.value; sw.disabled = sel.value === t.runner; };
  sw.onclick = async () => { const r = await control("testnet.runner", { value: sel.value }); if (r && r.ok) UI.tnPick = null; };
  $("#tn-live").onclick = () => liveAccount();
  // every leg the stack holds: on the account or simulated, why, its book, and the testnet's price against mainnet's
  api("/api/testnet/markets").then((M) => {
    const host = $("#tn-markets"); if (!host) return;
    if (!M.ok) { host.innerHTML = `<div class="panel-head"><h2>Every leg, and where it trades</h2></div><div class="empty">${esc(M.error || "Not read.")}</div>`; return; }
    const why = Object.entries((M.simulated || {}).why || {}).sort((a, b) => b[1] - a[1]);
    const fx = M.real.price_effect, bg = M.by_gear || {};
    const gapCell = (r) => (isNum(r.gap_bp) ? `<span class="${Math.abs(r.gap_bp) >= 100 ? "down" : Math.abs(r.gap_bp) >= 30 ? "warnc" : "muted"}">${r.gap_bp >= 0 ? "+" : "−"}${(Math.abs(r.gap_bp) / 100).toFixed(2)}%</span>` : DASH);
    host.innerHTML = `<div class="panel-head"><h2>Every leg, and where it trades</h2><span class="hint">read from the exchange ${when(M.at)} · book = what rests within ${(M.band * 100).toFixed(1)}% of the price</span></div>
      <div class="hero-row risk-row"><div><span>On the account</span><b>${M.real.legs} legs</b><i>${money(M.real.usd, 0)} in real orders, at ${num(M.gear, 1)}× the stack's size</i></div>
        <div><span>Simulated beside it</span><b>${M.simulated.legs} legs</b><i>${money(M.simulated.usd_1x, 0)} at the stack's own size, mainnet prices</i></div>
        <div><span>Open P&L from testnet pricing</span><b>${signed$(fx, 0)}</b><i>of ${signed$(M.real.upnl, 0)} open. Not bankable: it is the gap between the testnet's prices and mainnet's</i></div>
        <div><span>Legs one order can fill</span><b>${[1, 2, 3, 5].map((g) => (bg[g] || {}).legs ?? "–").join(" · ")}</b><i>at 1×, 2×, 3× and 5×, of ${M.rows.filter((r) => r.listed && !r.isolated && r.coin !== "HYPE").length} markets</i></div></div>
      ${M.costs && M.costs.fills ? `<p class="small muted" style="margin:12px 0 0">Trading cost since the count was reset: ${money(M.costs.notional, 0)} traded in ${M.costs.fills} fills, <b>${money(M.costs.fees, 0)}</b> in fees and <b>${money(M.costs.slippage, 0)}</b> lost to the distance between each fill and the market price (${isNum(M.costs.slip_bp) ? M.costs.slip_bp.toFixed(0) : "–"} bp a trade; mainnet's books for the pilot's sizes are about 3 bp wide).</p>` : ""}
      ${why.length ? `<p class="small muted" style="margin:12px 0 0">Why legs are simulated: ${why.map(([k, v]) => `${esc(k)} <b>${money(v, 0)}</b>`).join(" · ")}.</p>` : ""}
      ${table([{ h: "Market", f: (r) => `<b>${esc(r.coin)}</b> <span class="small muted">${r.side}</span>`, sort: (r) => r.coin },
        { h: "Where", f: (r) => (r.where === "account" ? '<span class="pill ok">account</span>' : `<div class="cellstack"><span class="pill muted">simulated</span><div class="small muted" style="margin-top:3px;white-space:normal">${esc(r.why || "")}</div></div>`), sort: (r) => r.where },
        { h: "Leg at 1×", n: 1, f: (r) => money(r.usd_1x, 0), sort: S("usd_1x") },
        { h: "Book", n: 1, f: (r) => (isNum(r.depth_usd) ? money(r.depth_usd, 0) : DASH), sort: S("depth_usd") },
        { h: "Fits up to", n: 1, f: (r) => (isNum(r.fits_gear) ? `<b class="${r.fits_gear >= M.gear ? "up" : r.fits_gear >= 1 ? "" : "down"}">${r.fits_gear >= 5 ? "5×+" : r.fits_gear.toFixed(1) + "×"}</b>` : DASH), sort: S("fits_gear") },
        { h: "Testnet vs mainnet price", n: 1, f: gapCell, sort: S("gap_bp") },
        { h: "P&L from that", n: 1, f: (r) => (isNum(r.price_effect) ? signed$(r.price_effect, 0) : DASH), sort: S("price_effect") }], M.rows, { scroll: true })}`;
  }).catch(() => {});
  const body = $("#tn-body");
  const draw = () => {
    $$("#tn-tabs button").forEach((b) => b.classList.toggle("on", b.dataset.tab === UI.testnetTab));
    if (UI.testnetTab === "fills") body.innerHTML = table([
      { h: "Time", f: (x) => when(x.t), sort: (x) => x.t }, { h: "Market", f: (x) => esc(x.coin), sort: (x) => x.coin },
      { h: "Side", f: (x) => `<span class="${x.side > 0 ? "up" : "down"}">${x.side > 0 ? "buy" : "sell"}</span>${x.reduce_only ? ' <span class="pill muted">reduce</span>' : ""}` },
      { h: "Filled", n: 1, f: (x) => qty(x.filled) }, { h: "Price", n: 1, f: (x) => px(x.avg_px) },
      { h: "Slippage", n: 1, f: (x) => (isNum(x.slippage_bp) ? `${num(x.slippage_bp, 2)} bp` : DASH), sort: S("slippage_bp") },
      { h: "Fee", n: 1, f: (x) => money(x.fee, 4) },
      { h: "Result", f: (x) => (x.ok ? '<span class="pill ok">filled</span>' : `<span class="pill bad">failed</span> <span class="small">${esc(String(x.error || "").slice(0, 90))}</span>`) },
    ], t.fills || [], { scroll: true });
    if (UI.testnetTab === "skipped") body.innerHTML = table([{ h: "Time", f: (x) => when(x.t) }, { h: "Market", f: (x) => esc(x.coin) }, { h: "Side", f: (x) => (x.side > 0 ? "buy" : "sell") }, { h: "USD", n: 1, f: (x) => money(x.usd) }, { h: "Why", f: (x) => `<span class="small">${esc(x.why || "")}</span>` }], t.skipped || [], { scroll: true });
    if (UI.testnetTab === "handover") body.innerHTML = table([{ h: "Runner", f: (x) => `<b>${esc(x.runner)}</b>` }, { h: "Status", f: (x) => statusPill(x.status) }, { h: "Last pass", f: (x) => when(x.ran) }, { h: "Handover", f: (x) => (x.handover ? `${esc(x.handover.from)} → ${esc(x.handover.to)} ${when(x.handover.t)}` : DASH) }, { h: "Refusal", f: (x) => (x.refused ? `<span class="down small">${esc(x.refused.slice(0, 120))}</span>` : DASH) }], t.copies || []);
    if (UI.testnetTab === "keepalive") body.innerHTML = `<pre class="block">${hlLog((t.keepalive || []).slice().reverse().join("\n"))}</pre>`;
    if (UI.testnetTab === "loop") body.innerHTML = `<pre class="block">${hlLog((t.loop_log || []).slice().reverse().join("\n"))}</pre>`;
    if (UI.testnetTab === "profit") body.innerHTML = t.profitability ? `<p class="small muted">${esc(t.profitability.file)}</p><pre class="block" style="max-height:520px">${esc(JSON.stringify(t.profitability.data, null, 1))}</pre>` : '<div class="empty">No profitability report yet.</div>';
  };
  $("#tn-tabs").onclick = (e) => { const b = e.target.closest("button[data-tab]"); if (b) { UI.testnetTab = b.dataset.tab; draw(); } };
  draw();
};
function waterfall(parts) {
  if (!parts) return '<div class="empty">No gap measurement yet.</div>';
  const rows = Object.entries(parts).filter(([, v]) => isNum(v));
  const mx = Math.max(0.001, ...rows.map(([, v]) => Math.abs(v)));
  const label = { testnet_prices: "Testnet prices", tracking: "Tracking", funding_testnet: "Funding (testnet)", funding_tracking: "Funding tracking", fees: "Fees", slippage: "Slippage", paper_costs: "Paper costs", rest: "Unexplained" };
  return `<div class="wf">${rows.map(([k, v]) => `<div class="row"><span>${esc(label[k] || k)}</span><div class="track"><i style="${v >= 0 ? `left:50%;width:${(v / mx) * 50}%;background:var(--gain)` : `right:50%;width:${(-v / mx) * 50}%;background:var(--loss)`}"></i></div><span class="num" style="text-align:right">${pct(v, 2)}</span></div>`).join("")}</div>`;
}
async function liveAccount() {
  const p = $("#tn-live-panel");
  p.hidden = false;
  p.innerHTML = `<h2>From the exchange</h2><div class="empty">Reading Hyperliquid testnet…</div>`;
  try {
    const a = await api("/api/testnet/live");
    if (!a.ok) { p.innerHTML = `<h2>From the exchange</h2><div class="down">${esc(a.error)}</div>`; return; }
    p.innerHTML = `<div class="panel-head"><h2>From the exchange</h2><span class="hint">public clearinghouse read ${when(a.at)}, no key used</span></div>
      <div class="figures">${[["Account value", money(a.account_value)], ["Unrealised P&L", smoney(a.upnl)], ["Margin used", money(a.margin_used)], ["Open notional", money(a.ntl, 0)], ["Available", money(a.withdrawable)], ["Margin in use", isNum(a.margin_share) ? (a.margin_share * 100).toFixed(1) + "%" : DASH]].map((x) => `<div class="fig"><div class="k">${x[0]}</div><div class="v" style="font-size:20px">${x[1]}</div></div>`).join("")}</div>` +
      table([{ h: "Market", f: (x) => `<b>${esc(x.coin)}</b>`, sort: (x) => x.coin }, { h: "Size", n: 1, f: (x) => `<span class="${x.qty > 0 ? "up" : "down"}">${qty(x.qty)}</span>` }, { h: "Entry", n: 1, f: (x) => px(x.entry) }, { h: "Value", n: 1, f: (x) => money(x.value, 0), sort: S("value") }, { h: "Unrealised", n: 1, f: (x) => smoney(x.upnl), sort: S("upnl") }, { h: "Leverage", n: 1, f: (x) => `${esc(x.lev ?? "")}× ${esc(x.lev_type || "")}` }, { h: "Liquidation", n: 1, f: (x) => px(x.liq) }, { h: "Funding", n: 1, f: (x) => smoney(isNum(x.funding_since_open) ? -x.funding_since_open : null) }], a.positions, { scroll: true });
  } catch (e) { p.innerHTML = `<h2>From the exchange</h2><div class="down">${esc(e.message)}</div>`; }
}

/* ---- fund and crypto book */
pages.books = async (which) => {
  if (which && which !== UI.bookTab) { UI.bookTab = which; UI.bkSize = UI.bkLvl = UI.bkSym = null; }
  const b = await api("/api/book", { name: UI.bookTab });
  const c = b.control || {};
  const nm = UI.bookTab === "fund" ? "fund" : "crypto book";
  const strat = (b.strategies || []).map((s) => {
    const off = (c.disabled_strategies || []).includes(s);
    return `<div class="control-row"><div class="what"><b>${esc(s)}</b><span>${off ? "Out of the book" : "In the book"}${b.last_cycle && b.last_cycle.budgets && isNum(b.last_cycle.budgets[s]) ? ` · risk budget ${num(b.last_cycle.budgets[s], 2)}` : ""}</span></div>${off ? act("book.command", { target: UI.bookTab, value: { cmd: "enable_strategy", strategy: s } }, "Put back", "ghost small") : act("book.command", { target: UI.bookTab, value: { cmd: "disable_strategy", strategy: s } }, "Take out", "caution small")}</div>`;
  }).join("");
  const ctrl = `
    <div class="control-row"><div class="what"><b>Trading</b><span>${c.paused ? "Paused: no trades until resumed." : "Trading each hourly cycle."}</span></div>${c.paused ? act("book.command", { target: UI.bookTab, value: { cmd: "resume" } }, "Resume", "halt on") : act("book.command", { target: UI.bookTab, value: { cmd: "pause" } }, "Pause", "halt")}</div>
    <div class="control-row"><div class="what"><b>Size multiplier</b><span>Now ${num(c.size_multiplier ?? 1, 2)}× on every target.</span></div><div class="actions"><input id="bk-size" type="number" min="0" max="2" step="0.05" value="${UI.bkSize ?? c.size_multiplier ?? 1}" style="width:80px"><button class="caution small" id="bk-size-set">Set</button></div></div>
    <div class="control-row"><div class="what"><b>Circuit breaker</b><span>Level ${c.level ?? 0}${c.manual_level != null ? " (manual)" : c.auto_level ? " (automatic)" : ""}. Size L1 ×0.75, L2 ×0.5, L3 ×0.25, L4 no entries, L5 flat.</span></div><div class="actions"><select id="bk-lvl">${[0, 1, 2, 3, 4, 5].map((l) => `<option ${l === (UI.bkLvl ?? c.level ?? 0) ? "selected" : ""}>${l}</option>`).join("")}</select><button class="caution small" id="bk-lvl-set">Set</button>${act("book.command", { target: UI.bookTab, value: { cmd: "circuit_reset" } }, "Reset", "ghost small")}</div></div>
    ${strat}
    <div class="control-row"><div class="what"><b>Disable a market</b><span>${(c.disabled_symbols || []).length ? "Disabled: " + c.disabled_symbols.map((x) => `${esc(x)} ${act("book.command", { target: UI.bookTab, value: { cmd: "enable_symbol", symbol: x } }, "enable", "ghost small")}`).join(" ") : "None disabled."}</span></div><div class="actions"><input id="bk-sym" placeholder="e.g. DOGE" style="width:100px" value="${esc(UI.bkSym || "")}"><button class="caution small" id="bk-sym-set">Disable</button></div></div>
    <div class="control-row"><div class="what"><b>Flatten</b><span>Close every position on the next cycle.</span></div>${act("book.command", { target: UI.bookTab, value: { cmd: "flatten_all" } }, "Flatten", "danger")}</div>`;
  const figs = [["Equity", money(b.equity), `peak ${money(b.peak)}`], ["Today", smoney(b.day_pnl), pct(b.day_return)], ["Since start", pct(b.return), `from ${money(b.start_equity)}`], ["Drawdown", upct(b.drawdown, 2), `worst ${upct(b.max_dd, 2)}`], ["Gross", `${num(b.exposure.gross_x, 2)}×`, `net ${num(b.exposure.net_x, 2)}× · ${b.exposure.n} markets`], ["Last cycle", statusPill(b.health.reason || (b.health.consecutive_errors ? "error" : "ok")), `${ago(b.health_age_s)} · ${b.health.consecutive_errors || 0} errors in a row`]];
  const pend = (b.commands_pending || []).length ? `<div class="small warnc" style="margin:8px 0">${b.commands_pending.length} command${b.commands_pending.length > 1 ? "s" : ""} waiting for the next cycle: ${b.commands_pending.map((x) => esc(x.cmd)).join(", ")}</div>` : "";
  view.innerHTML = head(`${UI.bookTab === "fund" ? "Fund" : "Crypto book"} ${moneyPill("paper")} ${c.paused ? '<span class="pill solid-halt">PAUSED</span>' : ""} ${c.level ? `<span class="pill warn">CIRCUIT L${c.level}</span>` : ""}`,
    `<span class="what">${esc(ACCOUNTS[UI.bookTab].what)}</span> Started with ${ACCOUNTS[UI.bookTab].start}; nothing here is real money. ${UI.bookTab === "fund" ? "Compare it with the Crypto book: same strategies, built the plain way." : "Compare it with the Fund: the same strategies run through a CIO and a risk officer."}`,
    `<div class="seg"><button class="${UI.bookTab === "fund" ? "on" : ""}" data-goto="#/books/fund">Fund</button><button class="${UI.bookTab === "crypto_book" ? "on" : ""}" data-goto="#/books/crypto_book">Crypto book</button></div>`) +
    `<div class="figures">${figs.map((x) => `<div class="fig"><div class="k">${x[0]}</div><div class="v">${x[1]}</div><div class="s">${x[2]}</div></div>`).join("")}</div>
     <div class="grid g-main"><div class="stack">
       <section class="panel"><h2>Equity</h2><div id="bk-chart"></div></section>
       <section class="panel"><h2>Positions</h2>${positionsBlock(b.positions, b.exposure, false)}</section>
       <section class="panel"><h2>Recent cycles</h2>${UI.bookTab === "fund" ? table([{ h: "Cycle", f: (x) => esc(x.cycle_id) }, { h: "Equity", n: 1, f: (x) => money(x.equity) }, { h: "Level", n: 1, f: (x) => esc(x.level) }, { h: "Gross", n: 1, f: (x) => num(x.gross, 3) }, { h: "Leverage", n: 1, f: (x) => num(x.leverage, 2) }, { h: "Budgets", f: (x) => `<span class="small">${x.budgets ? Object.entries(x.budgets).map(([k, v]) => `${esc(k)} ${num(v, 2)}`).join(" · ") : ""}</span>` }, { h: "Risk", f: (x) => (x.approved ? '<span class="pill ok">approved</span>' : `<span class="pill warn">${esc(x.reason || "held")}</span>`) }], b.recent, { scroll: true }) : `<pre class="block">${esc(JSON.stringify(b.recent.slice(0, 12), null, 1))}</pre>`}</section>
     </div><div class="stack">
       <section class="panel"><h3>Controls</h3><p class="small muted">Each control drops a command for the book's next hourly cycle.</p>${pend}${ctrl}</section>
       <section class="panel"><h3>Command results</h3>${(b.commands_done || []).length ? b.commands_done.map((x) => `<div class="control-row" style="padding:7px 0"><div class="what"><b style="font-weight:500">${esc((x.command || {}).cmd || x.file)}</b><span>${esc(x.result || x.error || "")}</span></div>${x.ok ? '<span class="pill ok">done</span>' : '<span class="pill bad">refused</span>'}</div>`).join("") : '<div class="empty">No commands run yet.</div>'}</section>
       ${b.health.warnings && b.health.warnings.length ? `<section class="panel"><h3>Warnings</h3><ul class="small">${b.health.warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul></section>` : ""}
     </div></div>`;
  lineChart($("#bk-chart"), [{ name: nm, points: b.curve, color: ACID }], { height: 250, area: true, base: b.start_equity, fmt: (v) => usd0(v) });
  $("#bk-size").oninput = (e) => (UI.bkSize = e.target.value);
  $("#bk-lvl").onchange = (e) => (UI.bkLvl = +e.target.value);
  $("#bk-sym").oninput = (e) => (UI.bkSym = e.target.value);
  const sent = (r, key) => { if (r && r.ok) UI[key] = null; };
  $("#bk-size-set").onclick = async () => sent(await control("book.command", { target: UI.bookTab, value: { cmd: "size_multiplier", value: +$("#bk-size").value } }), "bkSize");
  $("#bk-lvl-set").onclick = async () => sent(await control("book.command", { target: UI.bookTab, value: { cmd: "circuit_level", level: +$("#bk-lvl").value } }), "bkLvl");
  $("#bk-sym-set").onclick = async () => { const s = $("#bk-sym").value.trim(); if (s) sent(await control("book.command", { target: UI.bookTab, value: { cmd: "disable_symbol", symbol: s } }), "bkSym"); };
};

/* ---- paper scoring */
pages.papers = async () => {
  const [p, e] = await Promise.all([api("/api/papers"), api("/api/estate")]);
  const books = p.books;
  const prog = (r) => { const w = Math.min(1, (r.weeks || 0) / (r.verdict_weeks || 12)); return `<div style="display:flex;gap:6px;align-items:center"><div class="bar" style="min-width:60px"><i style="width:${w * 100}%;background:var(--brass)"></i></div><span class="small num">${num(r.weeks, 1)}/${r.verdict_weeks} wk</span></div>`; };
  const cols = [
    { h: "Book", f: (r) => `<b>${esc(r.name)}</b>`, sort: (r) => r.name },
    { h: "Verdict", f: (r) => verdictPill(r.verdict), sort: (r) => r.verdict },
    { h: "Evidence", f: prog, sort: S("weeks") },
    { h: "Return", n: 1, f: (r) => pct(r.total_return), sort: S("total_return") },
    { h: "Annualised", n: 1, f: (r) => ((r.weeks || 0) < 4 ? `<span class="faint" title="Annualising under four weeks of evidence says nothing">${isNum(r.ann_return) ? "n/m" : "–"}</span>` : pct(r.ann_return, 1)), sort: S("ann_return") },
    { h: "Max DD", n: 1, f: (r) => upct(r.max_dd, 2), sort: S("max_dd") },
    { h: "Worst day", n: 1, f: (r) => pct(r.worst_day), sort: S("worst_day") },
    { h: "Verdict due", f: (r) => esc(r.verdict_due || ""), sort: (r) => r.verdict_due || "" },
    { h: "Curve", f: (r) => spark(r.curve) },
  ];
  const group = (g) => books.filter((b) => b.group === g);
  const multiples = (rows) => `<div class="multiples">${rows.map((r) => `<div class="multiple"><div class="t"><b>${esc(r.name)}</b>${pct(r.total_return)}</div><div class="chart" data-book="${esc(r.name)}"></div><div class="small muted">${verdictPill(r.verdict)} max DD ${upct(r.max_dd, 2)}</div></div>`).join("")}</div>`;
  view.innerHTML = head("Paper scoring", `Forward paper books scored daily net of modelled costs. A verdict is only read at its registered window; nothing is promoted before. Core books last scored ${ago(p.ran_age_s)}, builder-market books ${ago(p.xyz_ran_age_s)}.`,
    `<div class="seg"><button class="${UI.papersView === "table" ? "on" : ""}" data-pv="table">Table</button><button class="${UI.papersView === "charts" ? "on" : ""}" data-pv="charts">Charts</button></div>`) +
    (p.missing.length ? `<div class="panel warnc" style="margin-bottom:16px">Missing: ${p.missing.map(esc).join(", ")}</div>` : "") +
    `<section class="panel"><div class="panel-head"><h2>Core Hyperliquid books (${group("core").length})</h2><span class="hint">started ${esc(p.start || "")}</span></div>${UI.papersView === "table" ? table(cols, group("core")) : multiples(group("core"))}</section>
     <section class="panel" style="margin-top:16px"><div class="panel-head"><h2>Builder-market books (${group("builder").length})</h2><span class="hint">xyz cross-asset perps, weekend fades and gaps</span></div>${UI.papersView === "table" ? table(cols, group("builder")) : multiples(group("builder"))}</section>
     <section class="panel" style="margin-top:16px"><div class="panel-head"><h2>Estate shadow rules (${e.rules.length})</h2><span class="hint">last run ${ago(e.ran_age_s)}, last bar ${esc(e.last_bar || "")}; verdict at 26 weeks</span></div>
     ${table([{ h: "Rule", f: (r) => `<b>${esc(r.name)}</b>${r.design ? `<div class="small muted">${esc(r.design)}</div>` : ""}`, sort: (r) => r.name }, { h: "Cluster", n: 1, f: (r) => esc(r.cluster), sort: S("cluster") }, { h: "Verdict", f: (r) => verdictPill(r.verdict) }, { h: "Weeks", n: 1, f: (r) => num(r.weeks, 1) }, { h: "Closed", n: 1, f: (r) => esc(r.closed ?? "–"), sort: S("closed") }, { h: "Open", n: 1, f: (r) => esc(r.open ?? "–") }, { h: "Net", n: 1, f: (r) => pct(r.total_net), sort: S("total_net") }, { h: "Mean / trade", n: 1, f: (r) => (isNum(r.mean_net_bp) ? num(r.mean_net_bp, 1) + " bp" : DASH) }, { h: "Sharpe", n: 1, f: (r) => num(r.sharpe, 2), sort: S("sharpe") }, { h: "Due", f: (r) => esc(r.verdict_due || "") }], e.rules)}</section>`;
  $$("[data-pv]").forEach((b) => (b.onclick = () => { UI.papersView = b.dataset.pv; render(); }));
  if (UI.papersView === "charts") $$(".multiple .chart").forEach((el) => { const r = books.find((x) => x.name === el.dataset.book); lineChart(el, [{ name: r.name, points: r.curve, color: (r.total_return || 0) >= 0 ? ACID : "#ff4f5e" }], { height: 90, padL: 40, base: 1, fmt: (v) => ((v - 1) * 100).toFixed(1) + "%" }); });
};


/* ---- statistical arbitrage */
function barClose(bar) {
  const t = new Date(String(bar).replace(" ", "T") + "Z");
  if (isNaN(t)) return String(bar);
  t.setUTCHours(t.getUTCHours() + 4);
  return t.toISOString().slice(0, 16).replace("T", " ");
}
pages.statarb = async () => {
  const s = await api("/api/statarb");
  const btRow = (b) => b.backtest ? `${pct(b.backtest.dev_total)} <span class="small muted">Sharpe ${num(b.backtest.dev_sharpe, 2)}, before costs ${num(b.backtest.before_cost_sharpe, 2)}${b.backtest.trades != null ? `, ${b.backtest.trades} trades` : ""}${b.backtest.window ? `, order book ${esc(b.backtest.window)}` : ""}</span>` : DASH;
  const btPill = (v) => !v ? "" : /PASS|promising/i.test(v) ? `<span class="pill ok">${/promising/i.test(v) ? "promising" : "passed"}</span>` : /too few/i.test(v) ? '<span class="pill muted">too few trades yet</span>' : '<span class="pill bad">failed</span>';
  const cards = s.books.map((b) => `<div class="multiple" style="padding:14px 16px">
      <div class="t"><b style="font-size:16px">${esc(b.name)}</b>${verdictPill(b.verdict || "COLLECTING")}</div>
      <p class="small" style="margin:6px 0 8px;color:#cbd2c3">${esc(b.what)}</p>
      <div class="small"><span class="muted">${b.backtest && b.backtest.window ? "First read:" : "Backtest:"}</span> ${btRow(b)} ${b.backtest ? btPill(b.backtest.verdict) : ""}</div>
      <div class="small"><span class="muted">Forward on paper:</span> ${pct(b.total_return)} over ${b.days ?? 0} days, week ${b.weeks ?? 0} of ${b.verdict_weeks ?? 12}${b.holding && b.holding.length ? ` · holding ${b.holding.length}` : ""}</div>
      <div class="chart" data-sb="${esc(b.name)}" style="margin-top:6px"></div></div>`).join("");
  const zcell = (z) => isNum(z) ? `<div style="display:flex;gap:8px;align-items:center"><div class="zbar"><span class="mid"></span><i style="left:${50 + Math.max(-1, Math.min(1, z / 4)) * 50}%;background:${Math.abs(z) >= 2 ? "var(--acid)" : "var(--text)"}"></i></div><span class="num small" style="min-width:42px">${num(z, 2)}</span></div>` : DASH;
  const holdAll = s.books.flatMap((b) => (b.holding || []).map((h) => ({ book: b.name, ...h })));
  view.innerHTML = head("Statistical arbitrage", `Spread trades across Hyperliquid's builder markets: commodities, indices, an index against its biggest stocks, currencies, sector peers, and assets listed twice. Every book here runs forward on paper from ${esc(s.start || "2026-11-16")}, with no capital and no orders, and none is in a trading stack. The first four failed their backtests; the three order-book twin books passed their first 11-day read and now have to hold up forward. None can trade on the testnet, which lists no builder markets. Last scored ${ago(s.ran_age_s)}.`,
    act("job.run", { target: "statarb_now", _title: "Score the stat-arb books now", _desc: "Runs the forward scoring and refreshes today's spreads.", _level: "safe" }, "Score now", "ghost")) +
    (s.missing ? `<div class="panel warnc" style="margin-bottom:16px">Not scored yet: the hourly tick scores these every 4 hours, or press Score now.</div>` : "") +
    `<section class="panel" style="margin-bottom:16px"><h2>What the tests found</h2>
      <p>The 15 cross-asset spreads did not come back often enough: they lost even before costs (Sharpe −1.37), so these markets drifted further apart more than they reverted over five days. <b>Assets listed twice do converge</b>: before costs the gated twin trade made Sharpe <b class="up">1.80</b>, far above random. Taker fees and spread take all of it (−0.20 after costs). The next step is to trade those gaps with resting orders instead of paying the spread, measured on the recorded order book once it holds four weeks. Rules and full results: <a href="#/docs/docs%2FHL_EDGE.md">docs/HL_EDGE.md</a> sections 72 to 75.</p>
      <p><b>Then the twins were rebuilt on the recorded order book</b>, at the real bid and ask every 5 minutes instead of a 4-hour cost estimate. Real costs are about 10 bp per leg, a fraction of what the backtest charged, and over 11 days every 1 % trade made money (8 of 8, +1.1 % on $10,000). The tighter version won 19 of 20 (+1.2 %), stayed positive 5 minutes late and at double cost, and beat random sides: <b class="up">promising</b>. Eleven days is too short for a verdict, so all three run forward on paper from the live recorder, verdict at 12 weeks. They trade builder markets, which the testnet does not list, so running them for real would mean mainnet: your decision once the forward record is in.</p>
      <p class="small muted" style="margin-bottom:0">Crypto pairs on Hyperliquid were tested before these and failed too: cointegrated pairs picked from the data (<code>pairs_arb</code>, cluster 245), every coin's leftover move after the market's (<code>pca_statarb</code>, cluster 76: Sharpe 1.21 before costs, 0.30 after), the same traded slowly (<code>statarb_slow</code>, cluster 87: 0.75, just short of a pass with its holdout still unopened) and on Hyperliquid's own top 50 (<code>hl_statarb</code>: −0.80). The pattern repeats: the effect is real before costs and too small to pay a taker.</p></section>
    <div class="multiples" style="grid-template-columns:repeat(auto-fill,minmax(320px,1fr));margin-bottom:16px">${cards}</div>
    <section class="panel"><div class="panel-head"><h2>The spreads right now</h2><span class="hint">z is how many standard deviations a spread is from its 30-day hedge line. Beyond ±2 (the green marks) the plain book trades it.</span></div>
    ${s.bar ? `<p class="small muted" style="margin:0 0 10px">Prices from the 4-hour bar that closed ${esc(barClose(s.bar))} UTC. Builder market prices are downloaded once a day, so this table can be up to a day behind the live market; the forward record is replayed bar by bar, so a late download delays it but does not change it.</p>` : ""}
    ${table([
      { h: "Spread", f: (r) => `<b>${esc(r.spread)}</b><div class="small muted">${esc(r.a.join(" + ").replace(/xyz:/g, ""))} vs ${esc(r.b.join(" + ").replace(/xyz:/g, ""))}</div>`, sort: (r) => r.spread },
      { h: "Family", f: (r) => esc(r.family), sort: (r) => r.family },
      { h: "z now", f: (r) => zcell(r.z), sort: (r) => Math.abs(r.z || 0) },
      { h: "Hedge", n: 1, f: (r) => num(r.beta, 2) },
      { h: "Gap vs cost", n: 1, f: (r) => isNum(r.resid_bp) ? `${num(r.resid_bp, 0)} bp / ${num(r.round_trip_bp, 0)} bp` : DASH, sort: (r) => Math.abs(r.resid_bp || 0) },
      { h: "7-day funding", n: 1, f: (r) => isNum(r.carry_7d_bp) ? `<span class="${r.carry_7d_bp >= 0 ? "up" : "down"}">${num(r.carry_7d_bp, 1)} bp</span>` : DASH },
      { h: "Signal", f: (r) => r.signal === "none" ? '<span class="faint">none</span>' : `${esc(r.signal)} ${r.gated_would_enter ? '<span class="pill ok">gate passes</span>' : '<span class="pill muted">gate says no</span>'}` },
      { h: "Liquid", f: (r) => (r.liquid ? '<span class="up">yes</span>' : '<span class="faint">no</span>') },
    ], s.now, { empty: "No spreads scored yet." })}</section>
    <section class="panel" style="margin-top:16px"><h2>What the paper books hold</h2>${table([
      { h: "Book", f: (h) => esc(h.book) }, { h: "Spread", f: (h) => `<b>${esc(h.spread)}</b>` }, { h: "Position", f: (h) => esc(h.side) },
      { h: "Since", f: (h) => when(h.since) }, { h: "At entry", n: 1, f: (h) => h.gap_at_entry != null ? `gap ${num(h.gap_at_entry, 2)} %` : `z ${num(h.z_at_entry, 2)}` }, { h: "Hedge", n: 1, f: (h) => h.beta != null ? num(h.beta, 2) : "1 : 1" }], holdAll, { empty: "Flat: no spread is open." })}</section>`;
  $$("[data-sb]").forEach((el) => { const b = s.books.find((x) => x.name === el.dataset.sb); lineChart(el, [{ name: b.name, points: b.curve, color: ACID }], { height: 80, padL: 44, base: 1, fmt: (v) => ((v - 1) * 100).toFixed(1) + "%", empty: "Forward record starts with the first full day." }); });
};

/* ---- forward tests (hl_status blocks) */
pages.forward = async () => {
  const h = await api("/api/health");
  const blocks = h.blocks.filter((b) => b.group !== "runner");
  const g = UI.fwdGroup;
  const show = blocks.filter((b) => g === "all" || b.group === g);
  view.innerHTML = head("Forward tests", `Every forward experiment, recorder and scorer as the status check reads them (${when(h.at)}). A figure is only judged at its registered look.`,
    `<div class="seg">${[["all", "All"], ["forward", "Experiments"], ["books", "Books"], ["tape", "Data and recorders"]].map(([k, t]) => `<button data-g="${k}" class="${g === k ? "on" : ""}">${t}</button>`).join("")}</div> ${act("health.refresh", {}, "Check again", "ghost")}`) +
    ((h.bad || []).length ? `<section class="panel" style="margin-bottom:16px"><h3 class="warnc">Needs attention</h3>${await attentionList(h.bad)}</section>` : "") +
    `<div class="hblocks">${show.map((b) => `<div class="hblock"><h3>${esc(b.title)}</h3>${b.text ? `<p>${esc(b.text)}</p>` : ""}${b.detail.length ? `<ul>${b.detail.slice(0, 40).map((d) => `<li>${esc(d)}</li>`).join("")}</ul>` : ""}</div>`).join("") || '<div class="empty">The status check has not finished yet.</div>'}</div>`;
  $$("[data-g]").forEach((b) => (b.onclick = () => { UI.fwdGroup = b.dataset.g; render(); }));
};

/* ---- research and registry */
/* ---- go live: the real-money account (HL_EDGE section 78) */
// W66 (after #665): "halt" is what the funded loop reads (its own HALT or the fleet's state/paper/GLOBAL_HALT). Only the owner is told which
// file holds it and how to lift it; Lift halt clears only state/mainnet/HALT, so it is not offered while GLOBAL_HALT holds the loop.
const MN_GLOBAL_HALT_NOTE = "Held by the fleet's GLOBAL_HALT (phone / fleet kill) — delete state/paper/GLOBAL_HALT on this host to lift";
const mnOwnHalt = (m) => !!(m && (Object.prototype.hasOwnProperty.call(m, "halt_own") ? m.halt_own : m.halt));
const mnGlobalHaltNote = (m) => (m && m.global_halt && !VIEWER ? ` <b class="warnc" data-global-halt="1">${esc(MN_GLOBAL_HALT_NOTE)}.</b>` : "");
function mnHaltAct(m) {
  const own = mnOwnHalt(m);
  if (m && m.global_halt) return own ? "" : act("mainnet.halt", { value: true }, "Also halt this loop", "ghost");
  return act("mainnet.halt", { value: !own }, own ? "Lift halt" : "Halt", "ghost");
}
pages.golive = async () => {
  const m = await api("/api/mainnet");
  const c = m.config, rd = m.readiness || {}, d = m.dry_run || {}, al = m.allocation || {};
  const items = rd.items || [];
  const green = items.filter((i) => i.ok).length;
  const state = m.armed ? '<span class="pill solid-bad">ARMED: real money</span>' : '<span class="pill muted">disarmed</span>';
  const check = items.length ? `<p class="ready-sum" id="mn-ready-sum">${readySum(items)}</p>` + table([
    { h: "", f: (i) => `<span class="dot ${i.ok ? "ok" : "bad"}"></span>` },
    { h: "Check", f: (i) => `<b>${esc(i.label)}</b>` },
    { h: "Who", f: readyWho },
    { h: "Detail", f: readyDetail }], items)
    : '<div class="empty">Not checked yet: press Check readiness.</div>';
  const props = (al.proposals || []);
  const sleeves = Object.entries(al.sleeves || {});
  view.innerHTML = head("Go live", `The real-money account on Hyperliquid mainnet. It runs the combined stack (half fixed best stack, half dynamic) at the shares <b>you</b> approve, sized on at most <b>$${num(c.cap_usd, 0)}</b>, and flattens itself at a <b>${(c.max_dd * 100).toFixed(0)} % drawdown</b> or a <b>${(c.max_day * 100).toFixed(0)} % day</b>. Cuts happen on their own; increases wait for your approval. It signs with an API wallet, which can trade and can never withdraw. ${state}`,
      act("job.run", { target: "mainnet_check", _title: "Check mainnet readiness", _desc: "Reads the mainnet account publicly, no key.", _level: "safe" }, "Check readiness", "ghost") + " " +
      act("job.run", { target: "mainnet_dry_run", _title: "Mainnet dry run", _desc: "What the first pass would send at the cap, on a paper copy. Nothing is signed.", _level: "safe" }, "Dry run", "ghost")) +
    `<div class="g2">
      <section class="panel"><div class="panel-head"><h2>Readiness</h2><span class="hint">${items.length ? `${green} of ${items.length} green · checked ${when(rd.ran)}` : ""}</span></div>${check}
        <div class="control-row" style="margin-top:12px"><div class="what"><b>${m.armed ? "Armed" : "Arm"}</b><span>${m.armed ? `since ${when(m.armed.at)} at $${num(m.armed.cap_usd, 0)}` : `Type <code>${esc(m.arm_phrase)}</code> once every other check is green.`}</span></div>
          ${m.armed ? act("mainnet.disarm", {}, "Disarm", "ghost") : act("mainnet.arm", { _phrase: m.arm_phrase, _cap: c.cap_usd }, "Arm", "danger", rd.ready === false && items.some((i) => !i.ok && i.key !== "armed") ? "disabled" : "")}</div>
        <div class="control-row"><div class="what"><b>Emergency</b><span>Halt stops all orders. Flatten closes everything with real orders and holds it flat.${mnGlobalHaltNote(m)}</span></div>
          ${mnHaltAct(m)} ${act("mainnet.flatten", { value: !m.flatten }, m.flatten ? "Lift flatten" : "Flatten", m.flatten ? "ghost" : "danger")}</div></section>
      <section class="panel"><h2>Account</h2>
        <div class="control-row"><div class="what"><b>Mainnet account address</b><span>Your Hyperliquid account (public).</span></div><input id="mn-addr" value="${esc(c.address)}" placeholder="0x…" style="width:330px"></div>
        <div class="control-row"><div class="what"><b>API wallet address</b><span>Create it on app.hyperliquid.xyz → API, approve it, and put its key only in the launcher.</span></div><input id="mn-agent" value="${esc(c.agent_address)}" placeholder="0x…" style="width:330px"></div>
        <div class="control-row"><div class="what"><b>Capital cap</b><span>At most $${num(m.hard_cap, 0)}. Changing it disarms.</span></div><input id="mn-cap" type="number" min="100" max="${m.hard_cap}" step="100" value="${c.cap_usd}" style="width:120px"></div>
        <div style="text-align:right;margin-top:8px"><button class="ghost" id="mn-save">Save</button></div>
        <p class="small muted" style="margin-top:10px">Key launcher: ${m.launcher ? '<span class="pill ok">in place</span>' : '<span class="pill warn">missing</span>'} <code>state/mainnet/run.ps1</code>. Copy <code>scripts/mainnet_run.ps1.template</code> to <code>state/mainnet/run.ps1</code>, paste the named API wallet's key where it says, and start it with <b>APEX Mainnet.bat</b>. The key never goes into this app.</p></section>
    </div>
    <section class="panel" style="margin-top:16px"><div class="panel-head"><h2>What would trade</h2><span class="hint">${d.ran ? `dry run ${when(d.ran)} · ${d.orders} orders · gross ${num(d.gross, 2)}× · ${d.preview ? "preview: nothing approved yet, so this is what approving every share would send" : d.ok ? "passed" : "did not pass"}` : "No dry run yet."}</span></div>
      ${d.legs && d.legs.length ? table([{ h: "Market", f: (r) => `<b>${esc(r.coin)}</b>` }, { h: "Side", f: (r) => r.side > 0 ? "buy" : "sell" }, { h: "USD", n: 1, f: (r) => money(Math.abs(r.usd), 2) }], d.legs.slice(0, 40)) : '<div class="empty">Run the dry run to see the first pass.</div>'}
      ${(d.builder_traded || []).length ? `<p class="small muted">Commodities and indices in the pilot: <b>${d.builder_traded.map((c) => esc(c.replace("xyz:", ""))).join(", ")}</b>. These are builder markets: they trade only when the mainnet account is a <b>unified account</b> (one USDC balance for everything). On any other account mode the loop skips them and the rest trades as shown.</p>` : ""}
      ${(d.builder_skipped || []).length ? `<p class="small muted">Left out for now: ${d.builder_skipped.map((c) => esc(c.replace("xyz:", ""))).join(", ")}. These take isolated margin only, at up to 50× on the exchange's side, and how a unified account reports that margin has to be measured on the live account first.</p>` : ""}
      ${(d.notes || []).length ? `<p class="small muted">${d.notes.map(esc).join(" · ")}</p>` : ""}</section>
    <section class="panel" style="margin-top:16px"><div class="panel-head"><h2>Shares: testnet now and what real money may hold</h2><span class="hint">Carry lever ${num((al.carry || {}).mult, 2)}× on the testnet, ${num(al.mainnet_carry, 2)}× approved for mainnet</span></div>
      <p class="small muted" style="margin:0 0 10px">Shares move by confidence: a sleeve's live Sharpe counts in proportion to its days against 90 days of its tested prior, so a week of luck barely moves it. ML allocator (shadow): ${esc((al.ml || {}).status || "not run yet")}${(al.ml || {}).switch ? ` · ${esc(al.ml.switch)}` : ""}${(al.ml || {}).applied ? ' · <b class="up">applied</b>' : " · not applied until its own record earns it"}.</p>
      ${props.length ? `<div class="control-row"><div class="what"><b>${props.length} increase${props.length > 1 ? "s" : ""} waiting for you</b><span>The testnet allocation holds more than real money is allowed. Approve one at a time below, or all at once.</span></div>${act("mainnet.approve", { target: "all" }, "Approve all", "danger")}</div>` : ""}
      ${table([{ h: "Sleeve", f: (r) => `<b>${esc(r[0])}</b><div class="small muted">${esc(r[1].why || "")}</div>` },
        { h: "Testnet share", n: 1, f: (r) => num(r[1].share, 2) }, { h: "Mainnet share", n: 1, f: (r) => num(r[1].mainnet, 2) },
        { h: "Forward", n: 1, f: (r) => r[1].days ? `${r[1].days} d · Sharpe ${num(r[1].sharpe, 2)}` : DASH },
        { h: "", f: (r) => r[1].share > r[1].mainnet + 1e-9 ? act("mainnet.approve", { target: r[0] }, "Approve", "ghost small") : "" }], sleeves)}</section>
    <section class="panel" style="margin-top:16px"><h2>Live book</h2>${(m.book.journal || []).length ? table([{ h: "Pass", f: (j) => when(j.ran) }, { h: "Status", f: (j) => statusPill(j.status) }, { h: "Orders", n: 1, f: (j) => (j.orders || []).length }, { h: "Failed", n: 1, f: (j) => j.failed || 0 }, { h: "Equity", n: 1, f: (j) => money(j.equity, 2) }], m.book.journal.slice().reverse()) : '<div class="empty">No live pass yet.</div>'}</section>`;
  // ---- what real money will run, the hard shut-offs, security (HL_EDGE 85 audit)
  api("/api/strategies").then((st) => {
    const C = (st.stacks || []).find((x) => x.name === "stack_combo"); if (!C) return;
    const R = st.rows || {}, sh = C.shares || {};
    const fam = { Carry: [], Event: [], Trend: [], ML: [], Macro: [], Other: [] };
    C.parts.forEach((n) => { const r = R[n] || {}, k = fam[r.kind] ? r.kind : "Other"; fam[k].push({ n, r, s: sh[n] }); });
    const famName = { Carry: "Carry: paid funding to hold hedged positions", Event: "Events: token unlocks and weekend moves", Trend: "Trend: following price", ML: "Machine learning", Macro: "Macro: indices, bonds, gold, currencies", Other: "Other" };
    const rows = Object.entries(fam).filter(([, v]) => v.length).map(([k, v]) => `<div class="mstack-fam"><h3>${famName[k]}</h3>${v.sort((a, b) => ((b.s || {}).share || 0) - ((a.s || {}).share || 0)).map((x) => `<div class="mstack-row ${((x.s || {}).share || 0) === 0 ? "off" : ""}"><b>${esc(x.n)}</b>${testedPill(x.r.tested)}<span class="mstack-share">${x.s ? (x.s.share === 0 ? "held at 0" : (x.n === "core_turbo_30" || x.n === "binance_carry" || x.n === "unlock_hl" ? num(x.s.share, 2) + "x" : num(x.s.share, 2))) : DASH}</span><span class="small muted mstack-what">${esc((x.r.guide || {}).plain || x.r.what || "")}</span>${x.r.guide ? `<div class="mstack-guide">${guideBlock(x.r.guide)}</div>` : ""}</div>`).join("")}</div>`).join("");
    const html = `<section class="panel mstack" style="margin-bottom:16px"><div class="panel-head"><h2>What real money will run</h2><span class="pill money-live">stack_combo</span></div>
      <p class="small" style="margin:0 0 10px;color:#cbd2c3">The same book the testnet account runs now: <b>${C.n} strategies, ${C.fully_tested} proven</b>, combined into one book and netted coin by coin. Half of each share is fixed, half is set daily from each strategy's live record, so losers are cut and winners grow slowly. Real money holds the <b>smaller</b> of your approved share and today's share, so the allocator can lower real exposure but never raise it. Shares below are today's.</p>
      <div class="mstack-grid">${rows}</div><p class="small muted" style="margin:10px 0 0">Builder markets (stocks, indices, commodities) trade for real only on mainnet; on the testnet those legs run as paper.</p></section>
    <section class="panel" style="margin-bottom:16px"><div class="panel-head"><h2>Hard shut-offs</h2><span class="hint">built in, tested, not changeable from the app</span></div>
      ${table([{ h: "Protection", f: (r) => `<b>${r[0]}</b>` }, { h: "What it does", f: (r) => `<span class="small">${r[1]}</span>` }, { h: "", f: (r) => `<span class="pill ${r[2] ? "ok" : "warn"}">${r[2] ? "in place" : "proposed"}</span>` }], [
        [`$${num(m.hard_cap, 0)} hard cap`, `The book sizes on the lower of the account's equity and your capital cap ($${num(c.cap_usd, 0)}, code ceiling $${num(m.hard_cap, 0)}). Above $${num(m.hard_cap, 0)} needs a code change.`, true],
        ["10% drawdown stop", "Closes everything if the account falls 10% from its peak. Checked every 5 minutes.", true],
        ["3% daily-loss stop", "Closes everything on a 3% losing day. Checked every 5 minutes.", true],
        ["Leverage and size caps", "At most 2x gross leverage, 5% of equity in one coin, 4x turnover a day; orders that would push margin use past 80% are refused. This 80% is the real margin Hyperliquid holds on the account, with no HYPE hedge: not the testnet desk's model margin (a portfolio-margin assumption), which has an 80% target of its own.", true],
        ["Price-band check", "An order whose price is too far from the mid is refused instead of sent.", true],
        ["Signer lock", "The trading key can only place or cancel orders, only on mainnet, only while armed. It can never withdraw.", true],
        ["Arming", "Nothing trades until every readiness check is green and you type the arming phrase. Disarm, HALT and FLATTEN are one click, also from your phone.", true],
        ["A fault mid-flight", "If Hyperliquid does not answer, or the testnet twin misses its hour, the real account holds: stops keep running, nothing new is traded, and your phone is told after 15 minutes. If something real changes (the API wallet is removed, the account mode changes) it disarms and alerts you at once.", true],
        ["Money above the cap", "The stops watch the capped amount only, so arming is refused while the account holds more than the cap. Keep only what you want traded in this account.", true],
        ["Offline protection", "If this PC is off or offline, the stops above cannot run. Stop orders resting on Hyperliquid itself would close positions anyway. Proposed: needs your approval before it is built.", false],
      ])}</section>
    <section class="panel" style="margin-bottom:16px"><div class="panel-head"><h2>Security checklist</h2><span class="hint">your accounts: do these once</span></div>
      <ul class="checklist small">
        <li>Two-factor sign-in on the wallet or email that owns the Hyperliquid account.</li>
        <li>Two-factor sign-in on your Tailscale account (it controls who reaches this app).</li>
        <li>Trade with an API wallet only: it cannot withdraw. Never put the main wallet's key on this PC.</li>
        <li>A Windows password on this PC, and BitLocker on its drive: the launcher file holds the trading key.</li>
        <li>Keep the ntfy topic and team links private; remove a link the moment someone leaves.</li>
        <li>Set Windows to never sleep while plugged in, and keep the PC on a UPS if power is unreliable.</li>
      </ul></section>`;
    const anchor = view.querySelector(".page-head"); if (anchor) anchor.insertAdjacentHTML("afterend", html);
    api("/api/mainnet/liquidity").then((L) => {
      const host = [...view.querySelectorAll("section.panel")].find((x) => /Hard shut-offs/.test((x.querySelector("h2") || {}).textContent || "")); if (!host) return;
      const body = !L.ok ? `<div class="empty">${esc(L.error || "Not read yet.")}</div>` : `
        <div class="hero-row risk-row"><div><span>Orders that fit the book</span><b>${L.fillable} of ${L.read}</b><i>the first pass at the cap, ${money(L.total_usd, 0)} in all</i></div>
          <div><span>Typical cover</span><b>${isNum(L.median_cover) ? Math.round(L.median_cover).toLocaleString("en-US") + "x" : DASH}</b><i>book within 0.5% ÷ order size, median</i></div>
          <div><span>Typical spread</span><b>${isNum(L.median_spread_bp) ? L.median_spread_bp.toFixed(1) + " bp" : DASH}</b><i>widest ${isNum(L.worst_spread_bp) ? L.worst_spread_bp.toFixed(0) + " bp" : "–"}</i></div>
          <div><span>Not readable</span><b>${(L.unread || []).length}</b><i>${esc((L.unread || []).slice(0, 4).join(", ") || "every market read")}</i></div></div>
        ${L.tiers && !L.tiers.error && L.tiers.read ? `<p class="small muted" style="margin:12px 0 0">Position size limits: ${L.tiers.limited ? `the lowest the exchange sets at top leverage in these markets is <b>${money(L.tiers.lowest_usd, 0)}</b> (${esc(L.tiers.lowest_coin)})` : "none of these markets has one"}; the largest position here is ${money(L.tiers.largest_position_usd, 0)}. ${(L.tiers.over || []).length ? `<b class="down">Over the limit: ${esc(L.tiers.over.join(", "))}</b>` : "Nothing is near a limit."}</p>` : ""}
        <h3 style="margin:14px 0 8px">Thinnest markets for this book</h3>
        ${table([{ h: "Market", f: (r) => `<b>${esc(r.coin)}</b> <span class="small muted">${r.side}</span>` }, { h: "Order", n: 1, f: (r) => money(r.usd, 0) }, { h: "Book within 0.5%", n: 1, f: (r) => money(r.depth_usd, 0) },
          { h: "Cover", n: 1, f: (r) => `<b class="${r.cover >= 5 ? "up" : r.cover >= 1 ? "" : "down"}">${r.cover >= 10 ? Math.round(r.cover).toLocaleString("en-US") : r.cover.toFixed(1)}x</b>` }, { h: "Spread", n: 1, f: (r) => (isNum(r.spread_bp) ? r.spread_bp.toFixed(1) + " bp" : DASH) }], L.thinnest || [])}`;
      host.insertAdjacentHTML("afterend", `<section class="panel" style="margin-bottom:16px"><div class="panel-head"><h2>Mainnet liquidity</h2><span class="hint">the dry run's orders against Hyperliquid mainnet's own order books, read just now · no key used</span></div>${body}</section>`);
    }).catch(() => {});
  }).catch(() => {});
  view.insertAdjacentHTML("beforeend", `<section class="panel" style="margin-top:16px"><div class="panel-head"><h2>Scaling plan</h2><span class="pill warn">draft for your decision</span></div>
    <p class="small muted" style="margin:0 0 10px">How real money would grow, step by step, only when the record earns it. Nothing here happens on its own: each step is your approval on this page. Edit or reject any of it.</p>
    ${table([{ h: "Step", f: (r) => `<b>${r[0]}</b>` }, { h: "Capital", f: (r) => r[1] }, { h: "Move up when", f: (r) => `<span class="small">${r[2]}</span>` }], [
      ["1 · First week", "$5,000 at half the testnet shares", "Day one. Each day, live fees and slippage are compared with the testnet's (Desk, Risk tab)."],
      ["2 · Full pilot", "$5,000 at full shares", "After 7 days: no stop hit, live costs no more than 1.5 times the testnet's, every order accounted for."],
      ["3 · Double", "$10,000", "After 8 weeks at full shares: net positive after fees and funding, worst drawdown under 6%, no stop hit."],
      ["4 · Scale", "$25,000", "After the 12-week verdicts on the carry book and the main strategies: they pass, and step 3 held for 4 more weeks."],
      ["Step back", "one step down", "Any stop hit, or two weeks below zero: shares drop a step until the record recovers."],
    ])}</section>`);
  const save = $("#mn-save");
  if (save) save.onclick = () => control("mainnet.config", { value: { address: $("#mn-addr").value.trim(), agent_address: $("#mn-agent").value.trim(), cap_usd: Number($("#mn-cap").value) } });
};

/* ---- strategies: every strategy and arb, stack by stack */
const TESTED = {
  passed: ["proven", "ok", "Passed every test before going in: made money on past data, held up on data it was never tuned on, still made money with trading costs doubled, and beat random versions of itself."],
  promising: ["promising", "info", "Looked good in a short first read (11 days of real order book). Needs a longer live record before it counts."],
  weak: ["small edge", "warn", "Real but small results. Kept at a small size inside a stack on purpose."],
  none: ["variant", "muted", "A bigger, smaller or regrouped version of proven strategies, scored side by side to choose between them."],
  failed: ["didn't pass", "bad", "Missed the bar in testing. Runs on paper, or at a small share where the owner chose it; the dynamic allocator cuts it if it loses."],
};
function testedPill(t) { const k = TESTED[t] || [t, "muted"]; return `<span class="pill ${k[1]}" title="${esc(k[2] || "")}">${esc(k[0])}</span>`; }
function fwdCell(f) {
  if (!f) return '<span class="muted small">no forward record yet</span>';
  const bits = [];
  if (isNum(f.return)) bits.push(pct(f.return));
  if (f.weeks != null) bits.push(`<span class="small muted">week ${esc(f.weeks)}</span>`);
  if (f.trades != null) bits.push(`<span class="small muted">${esc(f.trades)} trades</span>`);
  return `${bits.join(" ")} ${f.verdict ? verdictPill(f.verdict) : ""}`;
}
const LEAD_WHY = {
  core_turbo_30: "in the stack as the carry lever (1x to 3x), today 2x",
  core_turbo_20: "the same carry at 20 % volatility; core_turbo_30 is the one wired in",
  hl_core: "in the stack as binance_carry plus hype_carry",
  full_stack_max: "every sleeve at full size: run as the stack_max paper book",
};
// full explanation of a strategy or stack (apex/app/guide.py)
function guideBlock(g, open = false) {
  if (!g) return "";
  const steps = (g.how || []).map((x) => `<li>${esc(x)}</li>`).join("");
  return `<details class="guide"${open ? " open" : ""}><summary>How it works</summary>
    ${steps ? `<h4>What it does, step by step</h4><ol>${steps}</ol>` : ""}
    ${g.edge || g.why ? `<h4>Why it should make money</h4><p>${esc(g.edge || g.why)}</p>` : ""}
    ${g.risk ? `<h4>When it loses</h4><p>${esc(g.risk)}</p>` : ""}
    ${g.where ? `<h4>Where it runs</h4><p>${esc(g.where)}</p>` : ""}</details>`;
}
pages.strategies = async () => {
  const s = await api("/api/strategies");
  const R = s.rows;
  const partRows = (names, shares) => table([
    { h: "Strategy", f: (n) => `<b>${esc(n)}</b><div class="small muted">${esc(R[n].kind)}</div>` },
    { h: "What it does", f: (n) => `<div class="small what-plain">${esc((R[n].guide || {}).plain || R[n].what)}</div>${R[n].guide ? guideBlock(R[n].guide) : ""}` },
    { h: "Test result", f: (n) => testedPill(R[n].tested) },
    { h: "Forward so far", f: (n) => fwdCell(R[n].forward) },
    ...(shares ? [{ h: "Share today", n: 1, f: (n) => shares[n] ? `<b>${num(shares[n].share, 2)}</b><div class="small muted" title="${esc(shares[n].why || "")}">${esc((shares[n].why || "").slice(0, 60))}</div>` : DASH }] : []),
    ...(shares ? [{ h: "Switch", f: (n) => switchCell(n) }] : []),
  ], names);
  const D = s.dynamic || {}, rev = Object.fromEntries(Object.entries(D.alias || {}).map(([k, v]) => [v, k]));
  function switchCell(n) {
    const k = rev[n] || n;
    if (!(D.sleeves || []).includes(k)) return '<span class="small muted">core</span>';
    const o = (D.overrides || {})[k];
    return o ? `<span class="pill ${o === "in" ? "ok" : "warn"}">${o}</span> ${act("dynamic.switch", { target: k, value: "none" }, "Clear", "ghost small")}`
      : `${act("dynamic.switch", { target: k, value: "in" }, "In", "ghost small")} ${act("dynamic.switch", { target: k, value: "out" }, "Out", "ghost small")}`;
  }
  const dynPanel = `<section class="panel" style="margin-bottom:16px"><div class="panel-head"><h2>Dynamic control</h2><span class="hint">decision for ${esc(D.day || "today")}</span></div>
      <div class="control-row"><div class="what"><b>Admission: ${D.mode === "confirm" ? "you confirm each new strategy" : "automatic on evidence"}</b><span>Cuts are always automatic. In confirm mode a strategy that earns its place pops up on this PC (and your phone, if the alert link is set), is listed below and on the overview, and joins when you switch it in.</span></div>
        ${D.mode === "confirm" ? act("dynamic.mode", { value: "auto" }, "Switch to auto", "ghost") : act("dynamic.mode", { value: "confirm" }, "Switch to confirm", "ghost")}</div>
      <div class="control-row"><div class="what"><b>Waiting for you</b><span>${(s.notices || []).filter((x) => x.kind !== "change").map((x) => esc(x.text)).join("<br>") || "Nothing yet. A strategy reaches this list after 28 days of forward record at Sharpe 1+ with a gain (sleeves), or 4 weeks with a gain and a tested-or-promising label (paper books)."}</span></div></div>
      <div class="control-row"><div class="what"><b>Changed today</b><span>${(D.changes || []).map((c) => `${esc(c.sleeve)} ${num(c.from, 3)} → ${num(c.to, 3)}: ${esc(c.why)}`).join("<br>") || "No share changed today: every sleeve is still on its starting share until its record is long enough to count."}</span></div></div>
      <div class="control-row"><div class="what"><b>ML allocator</b><span>${esc(((D.ml || {}).status) || "not run yet")}${(D.ml || {}).switch ? ` · ${esc(D.ml.switch)}` : ""}. In shadow until its own record earns it.</span></div></div></section>`;
  const stacks = s.stacks.map((st) => `<section class="panel" style="margin-bottom:16px">
      <div class="panel-head"><h2>${esc(st.name)} ${st.testnet ? '<span class="pill money-tn">on the testnet account</span>' : `<span class="pill money-paper">paper</span>`}</h2>
        <span class="hint">${st.fully_tested} of ${st.n} strategies proven${isNum(st.equity) ? ` · equity $${num(st.equity, 0)}` : ""}${isNum(st.return) ? ` · ${pct(st.return)} since ${esc(st.started || "start")}` : ""}${isNum(st.last_24h) ? ` · ${pct(st.last_24h)} last 24 h` : ""}</span></div>
      <p class="small" style="margin:0 0 6px;color:#e4e9dc">${esc((st.guide || {}).plain || st.what)}</p>${st.guide ? guideBlock(st.guide, st.testnet) : ""}${partRows(st.parts, st.shares)}</section>`).join("");
  const board = `<section class="panel" style="margin-bottom:16px"><div class="panel-head"><h2>Stacks side by side</h2><span class="hint">a stack is a bundle of strategies traded as one book · they started on different days, so compare the last 24 h, not the totals</span></div>
      ${table([{ h: "Stack", f: (st) => `<b>${esc(st.name)}</b> ${st.testnet ? '<span class="pill money-tn">testnet</span>' : ""}`, sort: (st) => st.name },
               { h: "Started", f: (st) => esc(st.started || "–"), sort: (st) => st.started || "" },
               { h: "Since start", n: 1, f: (st) => (isNum(st.return) ? pct(st.return) : DASH), sort: (st) => st.return ?? -9 },
               { h: "Last 24 h", n: 1, f: (st) => (isNum(st.last_24h) ? pct(st.last_24h) : DASH), sort: (st) => st.last_24h ?? -9 },
               { h: "Proven strategies", n: 1, f: (st) => `${st.fully_tested} of ${st.n}` }], s.stacks.filter((st) => !["fund", "crypto_book"].includes(st.name)))}</section>`;
  const top = Object.values(R).filter((r) => r.forward && isNum(r.forward.return) && r.where !== "retired").sort((a, b) => b.forward.return - a.forward.return).slice(0, 15);
  const leaders = `<section class="panel" style="margin-bottom:16px"><div class="panel-head"><h2>Best forward records so far</h2><span class="hint">8 to 21 days each: a ranking to watch, not a verdict</span></div>
      ${table([{ h: "Strategy", f: (r) => `<b>${esc(r.name)}</b><div class="small muted">${esc(r.kind)}</div>` }, { h: "Forward", f: (r) => fwdCell(r.forward) }, { h: "Test result", f: (r) => testedPill(r.tested) },
               { h: "In the testnet stack", f: (r) => ((r.stacks || []).includes(s.testnet_runner) ? `<span class="pill ok">yes</span>${r.note ? `<div class="small muted">${esc(r.note)}</div>` : ""}` : `<span class="small muted">${esc(LEAD_WHY[r.name] || (r.kind === "Combined" ? "a combined variant: its parts are in the stack at other sizes" : "paper only"))}</span>`) }], top)}</section>`;
  const K = s.desk || {}, cells = (K.cells || []).filter((c) => isNum(c.t)).slice(0, 10);
  const deskPanel = `<section class="panel" style="margin-bottom:16px"><div class="panel-head"><h2>Research desk: the newest signals</h2><span class="hint">forward only, no orders · first formal look at 28 days</span></div>
      <p class="small" style="margin:0 0 10px;color:#cbd2c3">Tradable books built from the order-flow, wallet, TWAP, learner and Kronos signals, and the raw signals ranked by their t statistic against the bar of ${esc(String((cells[0] || {}).bar || 3.9))}. A signal must clear the bar at its look and its book must hold up before it can join a stack. When one does, you get a pop-up on this PC (and a phone push if the alert link is set), and it is listed here and on the overview.</p>
      ${table([{ h: "Desk book", f: (b) => `<b>${esc(b.name)}</b>` }, { h: "Scored days", n: 1, f: (b) => num(b.days, 0) }, { h: "Since", f: (b) => esc(b.first || "–") }, { h: "Return", n: 1, f: (b) => pct(b.return) }], K.books || [], { empty: "No desk books yet." })}
      <h3 style="margin:18px 0 8px">Strongest signals</h3>
      ${table([{ h: "Signal", f: (c) => `<b>${esc(c.signal)}</b><div class="small muted">${esc(c.scorer)} · ${esc(c.source)} · ${esc(c.universe)}</div>` }, { h: "Hold", n: 1, f: (c) => (c.hold_h ? `${c.hold_h} h` : "timing") }, { h: "Days", n: 1, f: (c) => num(c.days, 0) },
               { h: "Net bp a day", n: 1, f: (c) => (isNum(c.net_bp_day) ? num(c.net_bp_day, 0) : DASH) }, { h: "t", n: 1, f: (c) => `<b>${num(c.t, 2)}</b>${c.metric === "ic" ? '<div class="small muted">of the IC</div>' : ""}` },
               { h: "Against the bar", f: (c) => (isNum(c.bar) ? (c.t >= c.bar ? '<span class="pill ok">above, look at 28 days</span>' : '<span class="pill muted">below</span>') : '<span class="pill muted">timing only</span>') }], cells, { empty: "No signals scored yet." })}
      <p class="small muted" style="margin:10px 0 0">${K.orb ? `xyz opening range: ${K.orb.days} day scored, longs ${num(K.orb.long_bp, 0)} bp over ${K.orb.long_trades} trades, shorts ${num(K.orb.short_bp, 0)} bp over ${K.orb.short_trades}. ` : ""}${K.kronos ? `Kronos price model: on since ${esc(K.kronos.since)}, ${K.kronos.days} days of forecasts, scored in the forward desk as k4 and k24.` : ""}</p></section>`;
  view.innerHTML = head("Strategies", `Every strategy and arbitrage in APEX, stack by stack, then everything scored on paper outside the stacks. Within each list: fully tested first, then by forward return. The testnet account copies <b>${esc(s.testnet_runner || "none")}</b>. One to three weeks of forward data says very little: verdicts come at 12 or 26 weeks.`) +
    `<section class="panel" style="margin-bottom:16px"><div class="panel-head"><h2>How APEX works</h2><span class="hint">the words used on this page</span></div>${table([{ h: "", f: (r) => `<b>${esc(r[0])}</b>` }, { h: "", f: (r) => `<span class="small">${esc(r[1])}</span>` }], s.overview || [])}<p class="small muted" style="margin:10px 0 0">Every strategy below has a <b>How it works</b> button: what it does step by step, why it should make money, when it loses, and where it runs.</p></section>` +
    board + leaders + dynPanel + `<section class="panel" style="margin-bottom:16px"><h2>What the labels mean</h2>${table([{ h: "Label", f: (k) => testedPill(k) }, { h: "Means", f: (k) => esc(TESTED[k][2]) }], Object.keys(TESTED))}</section>` +
    stacks +
    deskPanel + `<section class="panel" style="margin-bottom:16px"><div class="panel-head"><h2>Scored on paper, in no stack</h2><span class="hint">${s.forward_only.length} books: no orders, scored daily so their record builds before any of them is given money.</span></div>${partRows(s.forward_only)}</section>` +
    `<details class="panel"><summary><b>Retired: tested and dropped (${s.retired.length})</b></summary>${partRows(s.retired)}</details>`;
};

// The research queue's studies (apex/research_jobs.py): newest first, each with its verdict in its own words (HL_EDGE sections 97 on).
function studiesPanel(st) {
  if (!st.length) return "";
  const pill = (v) => `<span class="pill ${{ passes: "ok", fails: "bad", running: "wait", void: "muted" }[v] || "muted"}">${esc(v)}</span>`;
  return `<section class="panel" style="margin-top:16px"><div class="panel-head"><h2>Studies from the research queue</h2><span class="hint">reports/research · rules fixed before each ran (docs/HL_EDGE.md)</span></div>
    <p class="small muted" style="margin:0 0 10px">A study that passes opens its locked period once; one that passes that gets a paper book, and the self-adjusting stack admits it only on its own forward record.</p>
    ${st.map((x) => `<details class="study"${x.verdict === "passes" ? " open" : ""}><summary>${pill(x.verdict)} <b>${esc(x.study)}</b> <span class="small muted">${x.section ? "section " + x.section + " · " : ""}${when(x.ran)}${x.note ? " · " + esc(x.note) : ""}</span></summary>
      <pre class="block" style="max-height:260px">${esc(x.lines.join("\n"))}</pre></details>`).join("")}</section>`;
}
pages.research = async () => {
  const r = await api("/api/research");
  const f = UI.regFilter, q = UI.regSearch.toLowerCase();
  const rows = r.registry.filter((p) => (f === "all" || p.status === f) && (!q || (p.name + " " + p.evidence + " " + p.kind).toLowerCase().includes(q)));
  const lo = r.ledger_online || {};
  view.innerHTML = head("Research and registry", "Capital follows evidence: every part of the estate with its status and the evidence behind it, the cluster verdicts from the estate ledger, and the hash-chained forward ledger.",
      act("job.run", { target: "track_record", _title: "Build the track record pack", _desc: "One printable page for outside investors, every figure from the ledger's own verifier. Read-only, no network.", _level: "safe" }, "Build track record pack", "ghost") +
      (VIEWER ? "" : ' <a class="button ghost" href="/track_record.html" target="_blank" rel="noopener">Open track record pack</a>')) +
    `<div class="figures">${[["Forward ledger", `${num(r.ledger && r.ledger.entries, 0)}<span class="small muted"> entries</span>`, r.ledger ? `last ${when(r.ledger.last)} · ${esc(r.ledger.kind || "")}` : "not found"], ["Online verification", statusPill(lo.verdict), esc(lo.file || "never run")], ...Object.entries(r.counts).map(([k, v]) => [k.replace("_", " "), v, ""])].map((x) => `<div class="fig"><div class="k">${x[0]}</div><div class="v">${x[1]}</div><div class="s">${x[2]}</div></div>`).join("")}</div>
     <section class="panel"><div class="panel-head"><h2>Registry (${rows.length} of ${r.registry.length})</h2><div class="actions"><div class="seg">${["all", ...Object.keys(r.counts)].map((k) => `<button data-f="${k}" class="${f === k ? "on" : ""}">${esc(k.replace("_", " "))}</button>`).join("")}</div><input id="reg-q" placeholder="Search" value="${esc(UI.regSearch)}"></div></div>
     ${table([{ h: "Part", f: (p) => `<b>${esc(p.name)}</b><div class="small muted mono">${esc(p.source)}</div>`, sort: (p) => p.name }, { h: "Kind", f: (p) => esc(p.kind), sort: (p) => p.kind }, { h: "Status", f: (p) => `<span class="pill ${{ funded: "ok", shadow: "wait", retired: "muted", infrastructure: "muted", no_venue: "warn" }[p.status] || "muted"}">${esc(p.status)}</span>`, sort: (p) => p.status }, { h: "Evidence", f: (p) => `<div class="small" style="max-width:80ch">${esc(p.evidence)}</div>` }], rows, { scroll: true })}</section>
     <section class="panel" style="margin-top:16px"><div class="panel-head"><h2>Cluster verdicts</h2><span class="hint"><a href="#/docs/docs%2FESTATE_LEDGER.md">docs/ESTATE_LEDGER.md</a></span></div>
     ${table([{ h: "Cluster", n: 1, f: (c) => esc(c.clusters), sort: S("cluster") }, { h: "Test", f: (c) => esc(c.title) }, { h: "", f: (c) => `<span class="pill ${c.tag === "pass" ? "ok" : c.tag === "fail" ? "bad" : "muted"}">${c.tag}</span>` }, { h: "Verdict", f: (c) => `<span class="small">${esc(c.verdict)}</span>` }], r.clusters, { scroll: true })}</section>
     ${studiesPanel(r.studies || [])}
     ${lo.tail ? `<section class="panel" style="margin-top:16px"><h3>Online ledger check, last lines</h3><pre class="block">${esc(lo.tail.join("\n"))}</pre></section>` : ""}`;
  $$("[data-f]").forEach((b) => (b.onclick = () => { UI.regFilter = b.dataset.f; render(); }));
  const qi = $("#reg-q");
  qi.oninput = () => { UI.regSearch = qi.value; clearTimeout(qi._t); qi._t = setTimeout(() => { render().then(() => { const n = $("#reg-q"); n.focus(); n.setSelectionRange(n.value.length, n.value.length); }); }, 250); };
};

/* ---- services */
pages.services = async () => {
  const [s, c] = await Promise.all([api("/api/services"), api("/api/controls")]);
  const m = s.machine, t = s.ticks;
  const jobs = c.jobs.map((j) => `<div class="control-row"><div class="what"><b>${esc(j.title)}</b><span>${esc(j.desc)}${j.last ? `<br>${j.last.status === "running" ? "started" : "ran"} ${when(j.last.started)} ${j.last.code == null ? "" : j.last.code === 0 ? '<span class="pill ok">finished</span>' : `<span class="pill warn" title="${j.id === "hl_status" ? "exit 1 means the status check listed something that needs a look" : "non-zero exit"}">exit ${j.last.code}</span>`}${j.last.log ? ` <a href="#/logs/${encodeURIComponent(j.last.log)}">see output</a>` : ""}` : ""}</span></div>
      ${!j.available ? '<span class="pill muted">PC only</span>' : j.running ? '<span class="pill wait">running</span>' : act("job.run", { target: j.id, _title: j.title, _desc: j.desc, _level: j.level }, "Run", j.level === "caution" ? "caution small" : "ghost small")}</div>`).join("");
  view.innerHTML = head("Services", "The session loops (kept alive by the keepalive task), the scheduled hourly ticks, the market tape and this PC.") +
    `<div class="grid g2">
      <section class="panel"><h2>Session loops</h2>${table([{ h: "Loop", f: (l) => `<b>${esc(l.label)}</b><div class="small muted mono">${esc(l.name)}</div>` }, { h: "State", f: (l) => (l.running === true ? '<span class="pill ok">running</span>' : l.running === false ? '<span class="pill bad">stopped</span>' : '<span class="pill muted">unknown</span>') }, { h: "PID", n: 1, f: (l) => esc(l.pid ?? "–") }, { h: "Since", f: (l) => (l.proc ? `<span style="white-space:nowrap">${when(new Date(l.proc.started * 1000).toISOString())}</span>` : DASH) }, { h: "Memory", n: 1, f: (l) => (l.proc ? l.proc.rss_mb + " MB" : DASH) }], s.loops)}
        <p class="small muted" style="margin-top:10px">A loop holds state/locks/&lt;name&gt;.lock while it lives. A stopped loop is restarted by the scheduled keepalive within 15 minutes; "Run keepalive now" below can start a missing loop sooner.</p></section>
      <section class="panel"><h2>Scheduled tasks</h2>${table([{ h: "Task", f: (x) => `<b>${esc(x.name)}</b>` }, { h: "Status", f: (x) => (x.status === "not installed" && /outcome/i.test(x.name) ? '<span class="pill muted" title="Keepalive runs this loop instead">via keepalive</span>' : statusPill(x.status)) }, { h: "Last run", f: (x) => esc(x.last_run || "–") }, { h: "Last result", f: (x) => taskResult(x) }, { h: "Next run", f: (x) => esc(x.next_run || "–") }], s.tasks)}</section>
      <section class="panel"><h2>Hourly ticks</h2>
        <div class="control-row"><div class="what"><b>Fund tick</b><span>last ok ${when(t.fund.last_ok)} (${ago(t.fund.age_s)}) · ${t.fund.errors || 0} errors in a row ${t.fund.running ? "· running now" : ""}</span></div>${statusPill(t.fund.reason)}</div>
        <div class="control-row"><div class="what"><b>Crypto book tick</b><span>last ok ${when(t.crypto_book.last_ok)} (${ago(t.crypto_book.age_s)}) · ${t.crypto_book.errors || 0} errors in a row${t.crypto_book.last_error ? `<br>${t.crypto_book.errors ? "last error" : "earlier error, since recovered"} ${when(t.crypto_book.last_error_at)}: ${esc(/getaddrinfo|URLError|timed out|ConnectionError/i.test(t.crypto_book.last_error) ? "the internet connection dropped for a moment (" + t.crypto_book.last_error.slice(0, 60) + ")" : t.crypto_book.last_error)}` : ""}</span></div>${statusPill(t.crypto_book.errors ? "error" : "ok")}</div>
        <div class="control-row"><div class="what"><b>5-minute watch</b><span>${when(t.fast_watch.ran)} · every ${esc(t.fast_watch.every_min ?? "?")} min · ${Object.entries(t.fast_watch.runners || {}).map(([k, v]) => `${esc(k)} ${esc(v.status)}`).join(", ")}</span></div>${statusPill(t.fast_watch.status)}</div>
        ${(t.crypto_book.warnings || []).length ? `<div class="small" style="margin:8px 0 0">${t.crypto_book.warnings.map((w) => `<div class="muted">Crypto book note: ${esc(w)}</div>`).join("")}</div>` : ""}
        <h4 style="margin-top:14px">Last fund tick, step by step${t.fund.last && t.fund.last.at ? ` · started ${when(t.fund.last.at)}` : ""}</h4>
        ${t.fund.last && t.fund.last.steps.length ? table([{ h: "Step", f: (x) => `<b>${esc(x.label)}</b>` }, { h: "Result", f: (x) => `<span class="small">${esc(x.summary)}</span>` }, { h: "", n: 1, f: (x) => `<span class="dot ${x.level === "ok" ? "ok" : x.level === "bad" ? "bad" : x.level === "warn" ? "warn" : "muted"}" title="${esc(x.level)}"></span>` }], t.fund.last.steps) : '<div class="empty">No tick on file yet.</div>'}
        <details style="margin-top:10px"><summary class="small muted">Raw tick log</summary><pre class="block" style="max-height:240px">${hlLog(t.fund.log.slice(-25).reverse().join("\n"))}</pre></details></section>
      <section class="panel"><h2>Market tape and machine</h2>${table([{ h: "Feed", f: (x) => esc(x[0]) }, { h: "Newest file", f: (x) => `<span class="mono small">${esc(x[1].file || "none today")}</span>` }, { h: "Last write", n: 1, f: (x) => `<span class="dot ${fresh(x[1].age_s, 120, 600)}"></span> ${ago(x[1].age_s)}` }], Object.entries(s.tape))}
        <hr class="rule">${machineMini(m)}</section>
      <section class="panel"><h2>Jobs</h2><p class="small muted">Run the system's own tools from here. Output lands in state/app/jobs and opens in Logs.</p>${jobs}</section>
      <section class="panel"><h2>Child errors</h2>${s.child_errors.length ? table([{ h: "File", f: (x) => `<a href="#/logs/${encodeURIComponent("logs/child_errors/" + x.name)}">${esc(x.name)}</a>` }, { h: "When", n: 1, f: (x) => ago(x.age_s) }, { h: "Size", n: 1, f: (x) => num(x.size / 1024, 1) + " KB" }], s.child_errors) : '<div class="empty">No crashed tick steps on file.</div>'}
        ${s.ops_audit ? `<h4 style="margin-top:14px">Latest ops audit · ${esc(s.ops_audit.file)}</h4>${table([{ h: "Service", f: (x) => esc(x[0]) }, { h: "Status", f: (x) => statusPill(x[1].status) }, { h: "Instances", n: 1, f: (x) => (x[1].instances || []).length }], Object.entries((s.ops_audit.data || {}).services || {}))}` : ""}</section>
    </div>`;
};

const TASK_CODES = { "0": ["ok", "ok"], "267009": ["running now", "wait"], "267011": ["not run yet", "muted"], "267014": ["stopped by user", "warn"],
  "-2147020576": ["skipped: already running", "muted"], "-2147216609": ["skipped: an instance is running", "muted"], "2147946720": ["skipped: already running", "muted"], "1": ["exit 1", "warn"] };
function taskResult(x) {
  if (x.last_result == null) return DASH;
  const k = TASK_CODES[String(x.last_result).trim()];
  return k ? `<span class="pill ${k[1]}" title="code ${esc(x.last_result)}">${k[0]}</span>` : `<span class="pill warn" title="Windows task result code">code ${esc(x.last_result)}</span>`;
}


/* ---- guide: how to read and use this app */
pages.guide = async () => {
  const rows = (list) => list.map(([a, b]) => `<tr><td style="white-space:nowrap"><b>${a}</b></td><td>${b}</td></tr>`).join("");
  const acct = Object.entries(ACCOUNTS).map(([k, a]) => [`${esc(a.short)} ${moneyPill(a.money)}`, `${esc(a.what)} <span class="muted">Started with ${esc(a.start)}.</span>`]);
  acct.splice(2, 0, [`Testnet account ${moneyPill("testnet")}`, esc(accountInfo("stack_max/testnet").what.replace("stack_max", "the runner named on the Testnet page")) + ' <span class="muted">Demo funds.</span>']);
  view.innerHTML = head("How to read this app", "Everything on these pages comes from files the trading system writes. The controls write the same switch files the system already obeys. This page explains the money, the accounts, the numbers and every control.") +
  `<div class="guide">
   <section class="panel"><h2>Is any of this real money?</h2>
    <p><b>No.</b> There are two kinds of account, and neither holds real money:</p>
    <table><tbody>${rows([
      [moneyPill("paper") + " Paper", "Simulated money. Orders are filled in software at real Hyperliquid prices, and real funding rates are charged, so the result shows what the strategy would have done. The Fund and the Crypto book each started with $100,000 of simulated money; each stack runner started with $10,000."],
      [moneyPill("testnet") + " Testnet", "Hyperliquid's practice exchange. Orders are real and fill against other testnet traders, so slippage and fees are real, but the funds are demo money that cannot be withdrawn. This is the step before real money."],
      ["Real money", "None until you arm it. The mainnet copy (Go live) runs on your own Hyperliquid account at the shares you approve, sized on at most your configured Go-live capital cap (code ceiling up to $250,000), flattening at a 10 % drawdown or a 3 % day. It signs with an API wallet that cannot withdraw."]])}</tbody></table>
   </section>
   <section class="panel"><h2>The accounts</h2><table><tbody>${rows(acct)}</tbody></table>
    <p class="small muted" style="margin-top:10px">The Fund and the Crypto book run the same three strategies on the same coins. The Crypto book is the plain version; the Fund puts a CIO and a risk officer around it (its advisory committee is switched off until a model provider is set). If the Fund drifts away from the Crypto book, one of them is doing something unexpected. The stack runners are a separate family: they trade the Hyperliquid books in docs/HL_EDGE.md, and one of them is copied to the testnet account.</p>
   </section>
   <section class="panel"><h2>How a trade happens</h2>
    <ol>
     <li><b>Targets.</b> Each hour the scorers turn market data into target positions for every book.</li>
     <li><b>Runner.</b> Each runner compares its targets with what it holds and decides what to change.</li>
     <li><b>Risk review.</b> Limits on size, data age, drawdown and day loss can shrink or stop the orders.</li>
     <li><b>Order gate.</b> A last check per order: count, size against equity, and reductions first.</li>
     <li><b>Fill.</b> Paper accounts fill in software; the testnet account sends real orders to the practice exchange.</li>
     <li><b>Watch.</b> Every five minutes the limit watch re-checks drawdown, day loss, margin and funding, and acts between the hourly passes.</li>
    </ol></section>
   <section class="panel"><h2>The controls</h2><table><tbody>${rows([
     ["Halt / Resume", "Halt stops every order from that runner, including its normal exits, until you resume it. Its own safety limits still close positions (paper runner: 10% drawdown or a −3% day; stack runners: 25% drawdown or a −8% day). Use it to freeze a runner while you look into something."],
     ["Flatten / Lift flatten", "Closes every position within about five minutes and keeps the runner flat until you lift it. Lifting lets the runner rebuild its book on its next pass. On a testnet row this sends real testnet orders. You type the name to confirm."],
     ["Gear (testnet)", "How big the testnet copy is compared with its runner: 1× to 5×. It takes effect on the next pass that trades; press Force to trade to it now. No order that adds exposure is sent past 80% margin."],
     ["Force one pass (testnet)", "Trades the testnet account to its targets on the next loop pass instead of waiting. You can cancel it until the loop picks it up."],
     ["Restart (testnet)", "Asks keepalive to restart the testnet copy and the 5-minute watch on the current code, runner and gear. It waits if a pass is placing orders. The scheduled keepalive task does this within 15 minutes."],
     ["Switch runner (testnet)", "Points the testnet account at a different stack runner. It hands over at the next restart and then trades the account to the new runner's targets. You type the name to confirm."],
     ["Clear refusal (testnet)", "The testnet copy stops itself when the account or exchange is not what it left. Read the reason first. Clearing it moves the note aside (it is kept) and lets the copy resume."],
     ["Pause / Resume (Fund, Crypto book)", "No trades at all until resumed, from the book's next hourly cycle."],
     ["Size multiplier", "Scales every target of the book, from 0 to 2. 0.5 halves every position on the next cycle."],
     ["Circuit breaker", "Level 1 sizes at 75%, 2 at 50%, 3 at 25%, 4 allows no new entries, 5 closes everything and halts. The book also raises it by itself after losses. Reset clears it."],
     ["Take out / Put back (strategies)", "Removes one strategy team (carry, momentum or trend) from the book, or brings it back."],
     ["Disable a market", "Sends that coin's target to zero in the book until you enable it again."],
     ["Flatten (Fund, Crypto book)", "Closes every position on the next cycle. You type the name to confirm."],
     ["Stat arb page", "Spread trades between related markets. All four books failed their backtests, so they run on paper only and are in no stack; the page shows why, what each holds and every spread's distance from its mean right now."],
     ["Jobs (Services page)", "Run the system's own tools: status check, reports, the ledger check, the tests, keepalive, and a full check of every control on a sandbox copy that never touches the live accounts."],
     ["Every control", "Shows exactly what it will do before it does it, and is written to the Control log, refused attempts included."]])}</tbody></table></section>
   <section class="panel"><h2>Reading the numbers</h2><table><tbody>${rows([
     ["Equity", "What the account is worth now: cash plus positions at current prices."],
     ["Today", "Change since 00:00 UTC (08:00 in Bali)."],
     ["Since start", "Change since the account's first recorded value. For the testnet account it starts after the demo funds were added."],
     ["Drawdown", "How far the account is below its highest value. Worst is the deepest it has been."],
     ["Margin use", "Share of the account tied up as exchange margin. Above 80% is amber, above 100% is red."],
     ["Funding", "Perpetual futures pay or charge funding every hour. Negative means the account paid."],
     ["Gross / Net", "Gross is all positions added up regardless of side; net is longs minus shorts. Both are shown as a multiple of equity."],
     ["Weight of equity", "One position's size as a share of the account. Green bars are longs, red bars are shorts."],
     ["Real / shadow legs", "On the testnet account, real legs trade on the exchange; shadow legs are markets the testnet cannot fill, carried on paper so the book stays whole."],
     ["Verdict", "COLLECTING means still gathering forward evidence. A book is judged only at its registered date (Verdict due), as CANDIDATE or FAILED. Nothing earns capital before that."],
     ["Evidence", "Weeks of forward record against the weeks needed for a verdict. Annualised figures are hidden under four weeks because they mean nothing yet."],
     ["Hedge gap", "How far the HYPE spot and short are from matching. Near zero is right."]])}</tbody></table></section>
   <section class="panel"><h2>Colours and the top bar</h2><table><tbody>${rows([
     ['<span class="up">Green</span>', "Money made, or a service running and fresh."],
     ['<span class="down">Red</span>', "Money lost, or a service stopped."],
     ['<span class="warnc">Amber</span>', "Something to look at: the status check's attention list, high margin, a stale feed."],
     ['<span style="color:var(--halt)">Purple</span>', "An operator switch you set: halted or paused."],
     ["Top bar", "The status check's verdict, the four always-on loops (testnet copy, 5-minute watch, outcome trade feed, outcome book recorder), how fresh the market tape is, and when the Fund and Crypto book last completed a cycle."]])}</tbody></table></section>
  </div>`;
};

/* ---- logs */
let logTimer = null;
pages.logs = async (name) => {
  if (name) UI.logName = name;
  const l = await api("/api/logs");
  if (!UI.logName && l.logs.length) UI.logName = l.logs[0].name;
  view.innerHTML = head("Logs", "Everything the loops, ticks and jobs write. Anything that looks like a key is redacted before it reaches this page.") +
    `<div class="grid" style="grid-template-columns:300px minmax(0,1fr)"><section class="panel loglist">${l.logs.map((x) => `<a href="#/logs/${encodeURIComponent(x.name)}" class="${x.name === UI.logName ? "on" : ""}"><span>${esc(x.name)}</span><span>${ago(x.age_s)}</span></a>`).join("")}</section>
     <section class="panel"><div class="panel-head"><h3 class="mono" style="font-size:14px">${esc(UI.logName)}</h3><div class="actions"><input id="lg-grep" placeholder="Filter lines" value="${esc(UI.logGrep)}"><select id="lg-n">${[200, 400, 1000, 3000].map((n) => `<option ${n === UI.logN ? "selected" : ""}>${n}</option>`).join("")}</select><label class="small muted"><input type="checkbox" id="lg-follow" ${UI.logFollow ? "checked" : ""}> follow</label></div></div><div class="logbox" id="lg-box">Loading…</div></section></div>`;
  const load = async () => {
    if (!UI.logName) return;
    try {
      const d = await api("/api/log", { name: UI.logName, n: UI.logN, grep: UI.logGrep });
      const box = $("#lg-box");
      if (!box) return;
      const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 30;
      box.innerHTML = hlLog(d.lines.join("\n")) || '<span class="faint">empty</span>';
      if (UI.logFollow && atBottom) box.scrollTop = box.scrollHeight;
    } catch (e) { const box = $("#lg-box"); if (box) box.textContent = e.message; }
  };
  await load();
  $("#lg-box").scrollTop = 1e9;
  $("#lg-grep").oninput = (e) => { UI.logGrep = e.target.value; clearTimeout(e.target._t); e.target._t = setTimeout(load, 250); };
  $("#lg-n").onchange = (e) => { UI.logN = +e.target.value; load(); };
  $("#lg-follow").onchange = (e) => (UI.logFollow = e.target.checked);
  clearInterval(logTimer);
  logTimer = setInterval(() => { if (route().page !== "logs") return clearInterval(logTimer); if (UI.logFollow && !document.hidden) load(); }, 5000);
};

/* ---- docs */
pages.docs = async (name) => {
  if (name) UI.docName = name;
  const l = await api("/api/docs");
  if (!UI.docName) UI.docName = (l.docs.find((d) => d.name === "docs/SYSTEM.md") || l.docs[0] || {}).name || "";
  currentDoc = UI.docName;
  let body = '<div class="empty">Choose a document.</div>';
  if (UI.docName) { try { const d = await api("/api/doc", { name: UI.docName }); body = `<div class="small muted" style="margin-bottom:10px">${esc(d.name)} · changed ${ago(Date.now() / 1000 - d.mtime)}</div><div class="md">${md(d.text)}</div>`; } catch (e) { body = `<div class="down">${esc(e.message)}</div>`; } }
  const groups = { docs: [], reports: [], other: [] };
  l.docs.forEach((d) => (d.name.startsWith("docs/") ? groups.docs : d.name.startsWith("reports/") ? groups.reports : groups.other).push(d));
  const list = (title, rows) => rows.length ? `<h4 style="margin:10px 8px 4px">${title}</h4>` + rows.map((d) => `<a href="#/docs/${encodeURIComponent(d.name)}" class="${d.name === UI.docName ? "on" : ""}"><span>${esc(d.name.replace(/^(docs|reports)\//, ""))}</span><span>${num(d.size / 1024, 0)} KB</span></a>`).join("") : "";
  view.innerHTML = head("Docs", "The system's own documentation: plans, audits, handoffs and daily reports.") +
    `<div class="grid" style="grid-template-columns:300px minmax(0,1fr)"><section class="panel loglist">${list("Project", groups.other)}${list("Docs", groups.docs)}${list("Reports", groups.reports)}</section><section class="panel">${body}</section></div>`;
};

/* ---- control log */
async function copyText(text, what) {
  try { await navigator.clipboard.writeText(text); toast(`${what} copied`, "Paste it into a message to that phone."); }
  catch (e) { window.prompt(`Copy the ${what.toLowerCase()}:`, text); }
}
pages.phones = async () => {
  if (VIEWER) { view.innerHTML = head("Phones", "You are on a view-only link: every page, no controls. Ask the owner for anything that needs changing."); return; }
  const P = await api("/api/phone"), T = P.tailscale || {};
  const step = (n, title, ok, body) => `<section class="panel phone-step ${ok ? "done" : ""}"><div class="panel-head"><h2><span class="step-n">${ok ? "✓" : n}</span>${title}</h2></div>${body}</section>`;
  const linkCard = (who, url, qr, extra = "") => url ? `<div class="link-card">${qr ? `<div class="qr" aria-label="QR code for ${esc(who)}'s link">${qr}</div>` : ""}<div class="link-body"><b>${esc(who)}</b><div class="small muted mono link-url">${esc(url.replace(/\?t=.*/, "?t=…"))}</div>
      <div class="actions"><button class="ghost small" data-copy="${esc(url)}" data-copy-what="${esc(who)}'s link">Copy link</button>${extra}</div>${qr ? '<div class="small muted">Scan with the phone camera, or copy and send it.</div>' : ""}</div></div>` : "";
  const s1 = !T.installed
    ? `<p>Tailscale is not on this PC yet. It makes a private network between this PC and the phones you choose: nothing is opened to the internet.</p><ol class="small"><li>Download and install Tailscale for Windows from <a href="https://tailscale.com/download/windows" target="_blank" rel="noopener noreferrer">tailscale.com/download</a>.</li><li>Open it from the tray and sign in (Google, Microsoft or Apple account).</li><li>Come back here: this step turns green.</li></ol>`
    : T.state !== "Running" ? `<p>Tailscale is installed but not signed in (${esc(T.state || "stopped")}). Open it from the tray and log in.</p>`
    : `<p>Signed in as <b>${esc(T.user || "you")}</b>. This PC is <span class="mono">${esc(T.dns || "")}</span> on your private network.</p>`;
  const s2 = P.on
    ? `<p>On. Phones in your Tailscale network reach the app at <span class="mono">https://${esc(P.host || T.dns || "")}/</span>.</p>${P.check ? `<p class="small">${P.check.ok ? '<span class="pill ok">reachable</span> This PC reached the app through that address, the same way a phone will.' : `<span class="pill warn">not reachable yet</span> ${esc(P.check.why)}. A new address can take a minute to get its certificate; reload this page.`}</p>` : ""}${act("phone", { value: "off" }, "Turn off phone access", "ghost")}`
    : `<p>Off. Turning it on serves the app at this PC's private Tailscale address. It stays off the open internet.</p>${P.needs ? `<div class="callout warn" style="margin:8px 0 12px"><b>Tailscale needs your OK once.</b> Open <a href="${esc(P.needs)}" target="_blank" rel="noopener noreferrer">this Tailscale page</a>, sign in if asked and click <b>Enable</b> (it allows Serve and HTTPS certificates for your private network). Then press Turn on phone access again.</div>` : ""}${T.state === "Running" ? act("phone", { value: "on" }, "Turn on phone access") : '<span class="small muted">Finish step 1 first.</span>'}`;
  const rotBtn = !REMOTE ? act("phone", { value: "rotate_owner" }, "Replace my link", "danger small") : "";
  const s3 = P.owner ? `<p class="small">Full control, the same as this PC. Keep it on your own phone only.</p>${linkCard("Your phone", P.owner.url, P.owner.qr, rotBtn)}` : `<p class="small muted">Appears when phone access is on.</p>${rotBtn ? `<div class="toolbar">${rotBtn}</div>` : ""}`;
  const team = (P.viewers || []).map((v) => linkCard(v.name, v.url, v.qr, act("phone", { value: "remove", target: v.id }, "Remove", "ghost small")) || `<div class="link-card"><div class="link-body"><b>${esc(v.name)}</b><div class="small muted">Link ready; it shows here when phone access is on.</div>${act("phone", { value: "remove", target: v.id }, "Remove", "ghost small")}</div></div>`).join("");
  const s4 = `<p class="small">Each person gets their own link: every page, no controls. Remove one and it stops working at once.</p>
      <div class="actions" style="margin:6px 0 14px"><input id="ph-name" placeholder="Name, e.g. Dan" maxlength="40" autocomplete="off"><button id="ph-add">Make view-only link</button></div>${team || '<p class="small muted">No team links yet.</p>'}`;
  const AL = P.alerts || {};
  const alertsHtml = `<section class="panel phone-step ${AL.url ? "done" : ""}"><div class="panel-head"><h2><span class="step-n">${AL.url ? "✓" : "!"}</span>Phone alerts</h2></div>
      ${AL.url ? `<p class="small">Alerts go to every phone subscribed to your private topic: risk stops, failed orders, strategies ready, admitted or cut, and the morning summary.</p>
        <div class="link-card">${AL.qr ? `<div class="qr">${AL.qr}</div>` : ""}<div class="link-body"><b>Topic: <span class="mono">${esc(AL.topic || "")}</span></b>
          <ol class="small"><li>Install the free <b>ntfy</b> app (App Store / Google Play).</li><li>Tap <b>+</b>, type the topic above exactly (or scan the code), Subscribe.</li><li>Press <b>Send test</b> below.</li></ol>
          <div class="actions">${act("alerts", { value: "test" }, "Send test")} <button class="ghost small" data-copy="${esc(AL.topic || "")}" data-copy-what="Topic">Copy topic</button></div>
          <div class="small muted">Keep the topic private: anyone with it can read the alerts. Give it to your team so they get them too.</div></div></div>
        <div class="control-row"><div class="what"><b>Morning summary</b><span>Every day at 08:00 Bali${AL.last_daily ? ` · last sent ${esc(AL.last_daily)}` : ""}.</span></div>${AL.daily ? act("alerts", { value: "daily_off" }, "Turn off", "ghost") : act("alerts", { value: "daily_on" }, "Turn on", "ghost")}</div>`
      : `<p>Phone alerts are not set up, so warnings only reach this PC's screen. With real money you want them on your phone.</p>${act("alerts", { value: "setup" }, "Set up phone alerts")}`}
      <div class="control-row"><div class="what"><b>Offline watchdog</b><span>This PC cannot tell you it has switched off. A free check at <b>healthchecks.io</b> can: make a check (period 1 hour, grace 1 hour), point its alerts at your phone, paste its ping address here.${AL.heartbeat_url ? ' <span class="pill ok">on</span>' : ""}</span></div>
        <div class="actions"><input id="hb-url" placeholder="https://hc-ping.com/…" value="${esc(AL.heartbeat_url || "")}" autocomplete="off"><button class="ghost" id="hb-save">Save</button></div></div></section>`;
  view.innerHTML = head("Phones & alerts", "Open APEX on your phone and your team's phones, and get alerts there. Set up once. The app never goes on the open internet.") + alertsHtml +
    step(1, "Tailscale on this PC", T.installed && T.state === "Running", s1) + step(2, "Phone access", P.on, s2) + step(3, "Your phone", !!P.owner, s3) + step(4, "Team phones, view only", (P.viewers || []).length > 0, s4) +
    `<section class="panel"><h2>On each phone</h2><ol class="small"><li>Install the <b>Tailscale</b> app and sign in. Your own phone: your account. A team member: invite them from the Tailscale admin page (Users, Invite), or share this PC with them (Machines, this PC, Share).</li><li>Open the link you sent them. The first time, it signs that phone in to APEX.</li><li>Add it to the home screen. iPhone: Safari, Share, <b>Add to Home Screen</b>. Android: Chrome, menu, <b>Add to Home screen</b> or <b>Install app</b>.</li></ol><p class="small muted">${P.qr ? "" : "QR codes appear once the segno package is installed (Services, Install QR support). Links can be copied meanwhile."}</p></section>`;
  const hb = $("#hb-save"); if (hb) hb.onclick = () => control("alerts", { value: "heartbeat", target: $("#hb-url").value.trim() });
  const add = $("#ph-add");
  if (add) add.onclick = () => { const n = $("#ph-name").value.trim(); if (!n) return toast("Name needed", "Type the team member's name first.", true); control("phone", { value: "add", target: n }); };
};

pages.audit = async () => {
  const a = await api("/api/audit", { n: 500 });
  view.innerHTML = head("Control log", "Every control used from this app, including refused ones, from state/app/audit.jsonl.") +
    `<section class="panel">${table([{ h: "When", f: (x) => when(x.t), sort: (x) => x.t }, { h: "Action", f: (x) => `<b>${esc(x.action)}</b>` , sort: (x) => x.action }, { h: "Target", f: (x) => esc((x.params || {}).target || "") }, { h: "Value", f: (x) => `<span class="mono small">${esc(JSON.stringify((x.params || {}).value ?? ""))}</span>` }, { h: "Level", f: (x) => (x.level ? `<span class="pill ${x.level === "danger" ? "bad" : x.level === "caution" ? "warn" : "muted"}">${esc(x.level)}</span>` : "") }, { h: "Result", f: (x) => (x.ok ? `<span class="pill ok">done</span> <span class="small muted">${esc(((x.result || {}).file || (x.result || {}).note || ""))}</span>` : `<span class="pill bad">refused</span> <span class="small">${esc(x.error || "")}</span>`) }], a.audit, { empty: "No controls used yet." })}</section>`;
};


/* ------------------------------------------------------------------------------------------ trading desk: the home page (HL_EDGE 84) */
UI.desk = UI.desk || { tab: "live", win: "track", book: "all", outcome: "all", q: "", sortClosed: "new", rankBy: "pnl", stratBy: "ret", more: {} };
let DESK = null, DESK_SEEN = new Set(), DESK_FIRST = true;
// Full stack (the account plus the legs carried beside it in simulation) or the account alone: the owner's choice, kept on this browser.
const deskView = () => { try { return localStorage.getItem("apex.deskview") === "account" ? "account" : "full"; } catch (e) { return "full"; } };
const setDeskView = (v) => { try { localStorage.setItem("apex.deskview", v); } catch (e) { } };
let DESK_WHY = {}, DESK_WHY_AT = 0;                        // why each carried leg is carried, from /api/testnet/markets
const WIN_LABEL = { track: "Since start", "1d": "24 hours", "7d": "7 days", all: "All time" };
const trackLabel = (iso) => { if (!iso) return "Since start"; const d = new Date(iso); return "Since " + d.toLocaleDateString("en-GB", { day: "numeric", month: "short" }); };
// The reset's day and time on this device's clock: "18 Nov 10:11".
const resetStamp = (iso) => { const d = new Date(iso); return isNaN(d) ? "" : d.toLocaleString("en-GB", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", hour12: false }).replace(",", ""); };
// Does this period of the account start at its tracking start? Then it is not "the last 7 days": it is the count since then.
const fromStart = (A, k) => { const w = (A.windows || {})[k] || {}, t = (A.windows || {}).track || {}; return k === "track" || w.from_reset === true || (!!w.since && w.since === t.since); };
// What a period is called wherever a figure of it is shown. plain: the wording when the period is its own ("in 24 h").
function periodLabel(A, k, plain) {
  if (fromStart(A, k)) return A.reset && A.track_since ? `since reset, ${resetStamp(A.track_since)}` : trackLabel(A.track_since).replace(/^S/, "s");
  return plain || (k === "all" ? "all time" : k === "1d" ? "last 24 hours" : k === "2d" ? "last 2 days" : "last 7 days");
}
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
const fpx = (v) => num(v, isNum(v) && Math.abs(v) < 1 ? 5 : 2);
const zt = (t) => when(String(t || "").endsWith("Z") ? t : t + "Z");
function countUp(root) {
  if (HIDE || !DESK_FIRST || window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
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
    { h: "Entry → exit", n: 1, f: (c) => `${isNum(c.entry) ? fpx(c.entry) + " → " : ""}${fpx(c.exit)}` },
    { h: "P&L", n: 1, f: (c) => signed$(c.pnl), sort: (c) => c.pnl }, { h: "Return", n: 1, f: (c) => pct(c.ret), sort: (c) => c.ret ?? 0 }], rows, { empty: "No closed positions match." });
}
function openTable(rows, withBook, empty = "No open positions.") {
  const why = (p) => p.why || DESK_WHY[String(p.coin).replace(" spot", "")] || "";
  return table([{ h: "Position", f: (p) => `<b>${esc(p.coin)}</b> <span class="dir open ${p.side === "long" ? "long" : "short"}">${p.side}</span>${withBook ? `<div class="small muted">${esc(p.book)}</div>` : ""}${p.carried ? `<div class="small muted" data-carried="${esc(String(p.coin).replace(" spot", ""))}">carried in simulation${why(p) ? ": " + esc(why(p)) : ""}${p.pilot === false ? " · not in the mainnet pilot" : ""}</div>` : ""}`, sort: (p) => p.coin },
    { h: "Size", n: 1, f: (p) => money(p.value, 0), sort: (p) => p.value || 0 },
    { h: "Entry", n: 1, f: (p) => fpx(p.entry) + (isNum(p.entry_exchange) ? `<div class="small muted">${fpx(p.entry_exchange)} original entry</div>` : "") },
    { h: "Mark", n: 1, f: (p) => fpx(p.mark) + (p.marked_at ? `<div class="small warnc">marked at ${esc(new Date(p.marked_at).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", hour12: false }))}</div>` : "") },
    { h: "Open P&L", n: 1, f: (p) => signed$(p.upnl) + (isNum(p.upnl_entry) ? `<div class="small muted">${signed$(p.upnl_entry)} from original entry</div>` : ""), sort: (p) => p.upnl || 0 }], rows, { empty });
}
// ---- desk visuals: instrument arc, position map, bars
function dial(frac, big, label, sub, tone = "") {
  const v = isNum(frac) ? Math.max(0, Math.min(1, frac)) : 0, r = 46, c = Math.PI * r;
  return `<div class="dial ${tone}"><svg viewBox="0 0 108 62" role="img" aria-label="${esc(label)} ${esc(String(big).replace(/<[^>]+>/g, ""))}">
      <path d="M8 56 A46 46 0 0 1 100 56" class="dial-bg"/><path d="M8 56 A46 46 0 0 1 100 56" class="dial-fg" stroke-dasharray="${(c * v).toFixed(1)} ${c.toFixed(1)}"/></svg>
    <b>${big}</b><span>${label}</span><i>${sub || ""}</i></div>`;
}
function squarify(items, W, H) {                               // a treemap: rectangles whose areas are the values, as square as they can be
  const total = items.reduce((a, i) => a + i.v, 0), out = [];
  if (!total || W <= 0 || H <= 0) return out;
  const k = (W * H) / total;
  let x = 0, y = 0, w = W, h = H, row = [];
  const rest = items.map((i) => ({ i, a: i.v * k }));
  const worst = (r, side) => { const s = r.reduce((a, b) => a + b.a, 0), mx = Math.max(...r.map((b) => b.a)), mn = Math.min(...r.map((b) => b.a)); return Math.max((side * side * mx) / (s * s), (s * s) / (side * side * mn)); };
  const lay = (r) => { const s = r.reduce((a, b) => a + b.a, 0);
    if (w >= h) { const cw = s / h; let cy = y; r.forEach((b) => { const ch = b.a / cw; out.push({ x, y: cy, w: cw, h: ch, item: b.i }); cy += ch; }); x += cw; w -= cw; }
    else { const ch = s / w; let cx = x; r.forEach((b) => { const cw = b.a / ch; out.push({ x: cx, y, w: cw, h: ch, item: b.i }); cx += cw; }); y += ch; h -= ch; } };
  while (rest.length) {
    const side = Math.min(w, h), nxt = rest[0];
    if (!row.length || worst([...row, nxt], side) <= worst(row, side)) { row.push(nxt); rest.shift(); } else { lay(row); row = []; }
  }
  if (row.length) lay(row);
  return out;
}
function positionMap(el, open) {
  const items = open.filter((p) => p.value > 0).map((p) => ({ v: p.value, p })).sort((a, b) => b.v - a.v);
  const W = el.clientWidth, H = el.clientHeight;
  if (!items.length || !W || !H) { el.innerHTML = '<div class="empty">No open positions.</div>'; return; }
  el.innerHTML = squarify(items, W, H).map((c) => {
    const p = c.item.p, r = p.value ? (p.upnl || 0) / p.value : 0, t = Math.min(1, Math.abs(r) / 0.02);
    const bg = r >= 0 ? `rgba(214,251,62,${(0.07 + 0.6 * t).toFixed(2)})` : `rgba(255,79,94,${(0.1 + 0.6 * t).toFixed(2)})`;
    const big = c.w > 74 && c.h > 46, mid = c.w > 44 && c.h > 22;
    return `<div class="pm-cell ${r >= 0 ? "g" : "l"} ${t > 0.55 && r >= 0 ? "ink" : ""}" style="left:${(c.x / W * 100).toFixed(2)}%;top:${(c.y / H * 100).toFixed(2)}%;width:${(c.w / W * 100).toFixed(2)}%;height:${(c.h / H * 100).toFixed(2)}%;background:${bg}"
      title="${esc(p.coin)} ${p.side} · ${money(p.value, 0).replace("−", "-")} · open P&L ${(p.upnl >= 0 ? "+" : "-") + "$" + Math.abs(p.upnl || 0).toFixed(2)} (${(r * 100).toFixed(2)}%)">
      ${mid ? `<b>${esc(p.coin)}</b>` : ""}${big ? `<span>${(p.upnl >= 0 ? "+" : "−") + "$" + Math.abs(p.upnl || 0).toFixed(Math.abs(p.upnl) >= 100 ? 0 : 2)}</span><i>${p.side} ${money(p.value, 0)}</i>` : ""}</div>`; }).join("");
}
let DESK_ST = null, DESK_ST_AT = 0;
// The engine note about the legs carried beside the account in simulation. Its figure is the full stack's own (shadow_view: perp and HYPE
// spot legs together, since the reset, at mainnet prices, on the account's gear), never the paper venue's perp-only running total, which
// left the spot leg out (+$4,997 shown against +$687, 2026-11-18). It says whether the figures above include them.
function engineNote(E, F, view) {
  const head = `${E.real_legs} markets trade on the account at ${num(E.gear || 1, 0)}x the stack's base size. ${E.shadow_legs} more are carried beside it in simulation (the HYPE hedge, and markets that are missing or too thin to fill here)`;
  if (!F || !F.ok) return `${head}. Their figure is not available: ${esc((F && F.error) || "the simulated legs could not be read")}.`;
  const what = `${money(F.carried_gross, 0)} of positions at ${num(F.gear || 1, 0)}x, ${signed$(F.carried)} since the reset (${esc(resetStamp(F.since))}), perp and HYPE spot legs together, priced at ${esc(F.priced || "mainnet prices")}`;
  return `${head}: ${what}. ${view === "account" ? "They are not in the Account only figures above; the Full stack view adds them." : "They are in the Full stack figures above."}`;
}
// The running stack's parts as a board of cards (owner, 2026-11-19, after an "agent swarm" video: one card per part, what it does and how it
// is doing). Each card is that part's own forward paper record, scored alone at mainnet prices; how much of the account's P&L each part
// made is not measured, and the board says so rather than inventing a split.
const FAM = { Carry: ["CA", "#d6fb3e"], Event: ["EV", "#ffb224"], Trend: ["TR", "#7fb2ff"], ML: ["ML", "#c08cff"], Macro: ["MA", "#5fd4c4"], Other: ["··", "#8d9686"] };
const FAM_LABEL = { Carry: "Carry", Event: "Events", Trend: "Trend", ML: "Machine learning", Macro: "Macro", Other: "Other" };
function engineHtml(s, papers) {
  const C = (s.stacks || []).find((x) => x.testnet) || (s.stacks || [])[0];
  if (!C) return '<div class="empty">No stack is running.</div>';
  const R = s.rows || {}, sh = C.shares, fixed = !sh;
  const lever = new Set(["core_turbo_30", "binance_carry", "unlock_hl"]);
  const curves = {};
  ((papers || {}).books || []).forEach((b) => { if ((b.curve || []).length > 1) curves[b.name] = b.curve; });
  const share = (n) => (fixed ? 1 : ((sh[n] || {}).share || 0));
  const parts = [...C.parts].sort((a, b) => share(b) - share(a) || (((R[b] || {}).forward || {}).return ?? -9) - (((R[a] || {}).forward || {}).return ?? -9));
  const on = parts.filter((n) => share(n) > 0).length;
  const first = (t) => { const m = String(t || "").match(/^.*?[.!?](\s|$)/); return (m ? m[0] : String(t || "")).trim(); };
  const due = (d) => { const t = Date.parse(d); return isNaN(t) ? "" : " · verdict " + new Date(t).toLocaleDateString("en-GB", { month: "short", year: "numeric" }); };
  const card = (n) => {
    const r = R[n] || {}, f = r.forward || {}, fam = FAM[r.kind] ? r.kind : "Other", [code, col] = FAM[fam], x = share(n), live = x > 0;
    const ret = isNum(f.return) ? f.return : null, wk = isNum(f.weeks) ? f.weeks : null, cv = curves[n];
    const tested = r.tested === "passed" ? ["passed its test", "ok"] : r.tested === "weak" ? ["weak alone, kept for balance", "warn"] : [r.tested || "untested", "muted"];
    return `<a class="pc ${live ? "" : "off"}" href="#/strategies" style="--pc:${col}">
      <div class="pc-top"><span class="pc-av">${code}</span><span class="pc-id"><b>${esc(n)}</b><i>${FAM_LABEL[fam]}</i></span>
        <em class="pc-sh">${fixed ? "fixed" : live ? num(x, 2) + (lever.has(n) ? "x" : "") : "bench"}</em></div>
      <p class="pc-what">${esc(first(((r.guide || {}).plain) || r.what || ""))}</p>
      <div class="pc-num">${ret !== null ? pct(ret) : `<span class="faint">${wk !== null ? "no result yet" : "no own record"}</span>`}<span>${ret !== null ? `own paper record, ${wk} week${wk === 1 ? "" : "s"}` : wk !== null ? `on paper ${wk} weeks, no figure yet` : "scored only inside the stack and the paper Fund"}</span></div>
      <div class="pc-spark">${cv ? spark(cv) : ""}</div>
      <div class="pc-foot"><span class="pill ${tested[1]}">${tested[0]}</span><span>${esc(String(f.verdict || "").toLowerCase() || "")}${f.due ? due(f.due) : ""}${isNum(f.dd) ? ` · worst dip ${upct(f.dd, 1)}` : ""}</span></div></a>`;
  };
  return `<div class="eng-sum"><b>${esc(C.name)}</b>: ${on} of ${parts.length} parts trading in one book${fixed ? ", each at its fixed size" : ", shares set daily from each one's record"}${isNum(C.return) ? ` · the whole book on paper ${pct(C.return)} since ${esc(C.started || "it started")}` : ""}</div>
    <div class="pc-grid">${parts.map(card).join("")}</div>
    <p class="small muted pc-note">Each card is that part's own paper record at mainnet prices, scored alone and counted from when its record started. How much of the account's profit each part made is not measured, so no card claims a share of it. Tap a card for how it works.</p>`;
}
let DESK_PAPERS = null;
pages.desk = async (arg, local) => {
  if (!DESK && !local) view.innerHTML = `<div class="desk">${head("Trading desk", "Reading the account from Hyperliquid…")}<div class="dk-skel"><span></span><span></span><span></span></div></div>`;
  const D = local && DESK ? DESK : (DESK = await api("/api/desk")), S = UI.desk;
  const A = D.active === "mainnet" ? D.mainnet : D.live, real = D.active === "mainnet";
  if (!WIN_LABEL[S.win]) S.win = "track";
  WIN_LABEL.track = trackLabel(A.track_since);
  const W = ((A.windows || {})[S.win]) || A.stats || {};
  const winSeg = `<div class="seg period">${Object.entries(WIN_LABEL).map(([k, l]) => `<button data-win="${k}" class="${S.win === k ? "on" : ""}" title="${esc(periodLabel(A, k))}">${l}</button>`).join("")}</div>`;
  const PL = periodLabel(A, S.win), PT = periodLabel(A, "track");           // the selected period, and the tracking period, as they are called everywhere below
  // Full stack: the account's real fills plus the legs the stack carries in simulation at mainnet prices, both since the reset. Never
  // for the real-money account. FS is null in the account-only view and when the carried legs could not be read.
  S.view = S.view || deskView();
  const FULL = !real && D.full ? D.full : null, FS = FULL && FULL.ok && S.view !== "account" ? FULL : null;
  const FW = FS ? (FS.windows || {})[S.win] || {} : {}, fsOk = FS && isNum(FW.total);      // a later period whose start was not recorded has no full figure
  // the full stack's realized split like the account's (closed, fees and costs, funding), so the cards read one set of figures that adds up
  const FX = fsOk && FW.from_reset && isNum(FW.realized) && isNum(FS.carried_cost) && isNum(W.fees) && isNum(W.funding) && isNum(W.notional) ? FS : null;
  const fFees = FX ? W.fees + FS.carried_cost : null, fFund = FX ? W.funding + (FS.carried_funding || 0) : null;
  const fClosed = FX ? FW.realized + fFees - fFund - (FS.carried_other || 0) : null;
  const viewSeg = FULL ? `<div class="seg view" title="Full stack: the account plus the legs carried in simulation at mainnet prices. Account only: the testnet account's real fills.">${[["full", "Full stack (real + simulated)"], ["account", "Account only"]].map(([k, l]) => `<button data-view="${k}" class="${S.view === k || (k === "full" && S.view !== "account") ? "on" : ""}">${l}</button>`).join("")}</div>` : "";
  const E = D.engine || {}, CV = (A.curves || {})[S.win] || {}, R0 = D.risk || {}, opens = (A.open || []).filter((p) => !/spot/.test(p.coin));
  // the account's positions could not be read (trading.live_account: open is null): every figure made from them is "–", never 0 or "none"
  const posUnknown = !!A.ok && A.open === null, nOpen = posUnknown ? DASH : num(opens.length, 0);
  const tot = fsOk ? FW.total : W.total_pnl, eqShown = FS ? FS.equity : A.equity, eq0 = isNum(tot) && isNum(eqShown) ? eqShown - tot : null;
  const totPct = S.win === "track" && isNum(tot) && eq0 > 0 ? tot / eq0 : null;
  // In the full-stack view the dials are the whole book's: margin by the stack's own model (a portfolio-margin assumption, not what mainnet would post, for every leg,
  // carried ones included), leverage over real and carried positions, win rate over the account's and the carried legs' closes.
  const FX0 = FS && fsOk && FW.from_reset ? FS : null;
  const mshare = FX0 && isNum(FS.margin_use) ? FS.margin_use : isNum(A.margin_used) && A.equity ? A.margin_used / A.equity : null;
  const FE = FX0 && isNum((FS.exposure || {}).leverage) ? FS.exposure : null;     // the account's own figures when the whole book's are missing
  const lev = FE && isNum(FE.leverage) ? FE.leverage : R0.leverage, levMax = real ? 2 : Math.max(FE ? 5 : 3, (R0.gear || 1) * 1.2);
  const LS = FE ? FE : R0;
  const cN = FX0 ? (W.closed || 0) + (FS.carried_closed_n || 0) : W.closed || 0, cW = FX0 ? (W.wins || 0) + (FS.carried_wins || 0) : W.wins || 0;
  const cL = FX0 ? (W.losses || 0) + (FS.carried_losses || 0) : W.losses || 0;
  const wr = FX0 ? (cN ? cW / cN : null) : W.win_rate;
  const paused = !real && E.status && E.on_account === false;
  const stale = !real && isNum(E.age_s) && E.age_s > 2.2 * 3600;
  const banner = paused ? `<div class="dk-alert bad"><b>Trading is paused on the account.</b> ${esc(String(E.reason || "").replace(/^TESTNET NOT STARTED, paper only: /, "").slice(0, 220))} Open positions are held and the 5-minute stop check keeps running.</div>`
    : stale ? `<div class="dk-alert warn"><b>The trading loop last ran ${ago(E.age_s)}.</b> It should run every hour: check Services.</div>` : "";
  const resetWarn = (A.reset_warning ? `<div class="dk-alert warn" id="dk-reset-warning"><b>The reset is incomplete.</b> ${esc(A.reset_warning)}</div>` : "")
    + (A.ok && A.equity_error ? `<div class="dk-alert bad"><b>The account balance could not be read.</b> ${esc(A.equity_error)}. Equity and the figures that depend on it are left blank until the next read.</div>` : "")
    + (A.ok && A.funding_error ? `<div class="dk-alert warn" id="dk-funding-error"><b>Funding is not known for this read.</b> ${esc(A.funding_error)}: funding and realized P&L are left blank, and closed positions and P&L by market leave funding out, until the next read.</div>` : "");
  const tapeItems = opens.filter((p) => (p.value || 0) >= 50).sort((a, b) => (b.value || 0) - (a.value || 0)).map((p) => `<span class="tk"><b>${esc(p.coin)}</b><i class="${p.side}">${p.side === "long" ? "L" : "S"}</i>${money(p.value, 0)}<em class="${(p.upnl || 0) >= 0 ? "up" : "down"}">${(p.upnl || 0) >= 0 ? "+" : "−"}$${Math.abs(p.upnl || 0).toFixed(2)}</em></span>`).join("");
  const tape = opens.length > 6 ? `<div class="tape" aria-hidden="true"><div class="tape-run" style="animation-delay:-${((Date.now() / 1000) % 120).toFixed(1)}s">${tapeItems}${tapeItems}</div></div>` : "";
  const pnlLabel = fsOk ? `Full stack P&L ${PL}` : FS ? `Account P&L ${PL}` : `P&L ${PL}`;
  const hhmm = (iso) => { const d = new Date(iso); return isNaN(d) ? "" : d.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", hour12: false }); };
  const fsLine = fsOk ? `account ${signed$(FW.account)} real fills ${FW.carried >= 0 ? "+" : "−"} ${money(Math.abs(FW.carried))} carried at mainnet prices`
    : FS && FW.from_reset ? "the account's P&L since the reset is not known (below), so neither is the full stack's"
    : FS ? "the carried legs were not being recorded when this period began: this is the account alone" : "";
  // A blank P&L says why: money paid in or out since the reset could not be read (or could only be taken from a read minutes old)
  const totWhy = A.total_error && fromStart(A, S.win) ? `<span class="dk-s ${isNum(W.total_pnl) ? "warnc" : "down"}" id="dk-total-why">${esc(A.total_error)}</span>` : "";
  const staleNote = FS && (FS.stale || []).length ? ` <b>${num(FS.stale.length, 0)} leg${FS.stale.length === 1 ? " is" : "s are"} at the shadow's last marks</b> (${esc(FS.stale.slice(0, 6).join(", "))}${FS.stale.length > 6 ? "…" : ""}), marked at ${esc(hhmm(FS.marked_at))}: mainnet's price could not be read just now.` : "";
  // The testnet's funding re-priced at mainnet's rates (trading.funding_at_mainnet): since the reset, and only once some payments matched.
  const MF0 = !real && A.funding_mainnet && fromStart(A, S.win) ? A.funding_mainnet : null;
  const MF = MF0 && MF0.matched > 0 && isNum(MF0.at_mainnet) && isNum(W.funding) ? MF0 : null;
  const mfGap = MF ? MF.at_mainnet - MF.testnet : 0;     // what mainnet's rates change, added to any total that holds the testnet's funding
  // The account's positions at mainnet's prices now (trading.account_at_mainnet): the testnet marks at its own, thinner prices.
  const AM = !real && D.at_mainnet && D.at_mainnet.ok && fromStart(A, S.win) ? D.at_mainnet : null;
  // the same trades at mainnet's prices (trading.trades_at_mainnet): every step re-priced, not today's marks against testnet entries
  const TM = !real && A.trades_mainnet && A.trades_mainnet.ok && A.trades_mainnet.matched > 0 && fromStart(A, S.win) ? A.trades_mainnet : null;
  const pxGap = TM ? TM.mainnet - TM.testnet : 0;
  const tmOut = TM ? TM.unmarked || [] : [], tmKept = TM ? (TM.missing || []).filter((c) => !tmOut.includes(c)) : [];
  const base0 = fsOk && FW.from_reset ? FW.total : W.total_pnl;
  const mnTotal = isNum(base0) ? base0 + (MF ? mfGap : 0) + pxGap : null;
  const bigGaps = AM ? AM.rows.filter((r) => isNum(r.gap_bp) && Math.abs(r.gap_bp) >= 25).slice(0, 5) : [];
  const mfNote = (MF && Math.abs(mfGap) >= 1) || (TM && Math.abs(pxGap) >= 1) || (AM && isNum(AM.median_gap_bp) && AM.median_gap_bp >= 10) ? `<div class="small dk-banner" id="dk-mf-note"><b>What mainnet would show.</b> ${MF && Math.abs(mfGap) >= 1 ? `Funding: the account paid ${signed$(MF.testnet)} since the reset; at mainnet's rates for the same coins and hours, ${signed$(MF.at_mainnet)} (${num(MF.matched, 0)} of ${num(MF.payments, 0)} payments matched${(MF.unmatched_coins || []).length ? `; kept at the testnet's amount: ${esc(MF.unmatched_coins.slice(0, 6).join(", "))}${MF.unmatched_coins.length > 6 ? "…" : ""}` : ""}). ` : ""}${TM ? `Prices: the same trades at mainnet's prices (the positions held at the reset at mainnet's price then, every fill at mainnet's 1-minute close, today's positions at mainnet's mid) made ${signed$(TM.mainnet)} before fees and funding, against ${signed$(TM.testnet)} at the testnet's (${num(TM.matched, 0)} of ${num(TM.coins, 0)} markets priced${tmKept.length ? `; kept at the testnet's: ${esc(tmKept.slice(0, 6).join(", "))}` : ""}${tmOut.length ? `; left out of both, held at the reset with no price saved: ${esc(tmOut.slice(0, 6).join(", "))}` : ""}). ` : ""}${AM && isNum(AM.median_gap_bp) ? `Testnet prices sit a median ${num(AM.median_gap_bp, 0)} bp from mainnet's now${bigGaps.length ? ` (furthest: ${bigGaps.map((r) => `${esc(r.coin)} ${r.gap_bp > 0 ? "+" : ""}${num(r.gap_bp, 0)} bp`).join(", ")})` : ""}. ` : ""}${isNum(mnTotal) ? `With both, ${fsOk && FW.from_reset ? "the full stack" : "the account"} would be <b>${signed$(mnTotal)}</b> instead of ${signed$(base0)}.` : ""} ${FS ? ((FS.stale || []).length ? `The simulated legs are at mainnet's prices except ${num(FS.stale.length, 0)} at their last marks.` : "The simulated legs are already at mainnet's prices.") : ""}</div>` : "";
  // What earned and what cost, by part of the book (owner, 2026-11-18: "how is real + simulated not more profit?"). Since the reset only.
  const AT = FS && fsOk && FW.from_reset ? FS.attribution : null;
  const attrHtml = AT && AT.ok ? (() => {
    const v$ = (v) => (isNum(v) && Math.abs(v) >= 0.005 ? signed$(v) : "–");
    const tbl = table([
      { h: "Part of the book", f: (g) => `<b>${esc(g.name)}</b>${g.simulated ? ' <span class="pill muted">simulated</span>' : ""}${isNum(g.size) && g.size ? `<div class="small muted">${money(g.size, 0)} held now${g.legs ? ` · ${num(g.legs, 0)} leg${g.legs === 1 ? "" : "s"}` : ""}</div>` : ""}` },
      { h: "Closed", n: 1, f: (g) => v$(g.closed) }, { h: "Costs", n: 1, f: (g) => v$(isNum(g.costs) ? -g.costs : null) },
      { h: "Funding", n: 1, f: (g) => v$(g.funding) }, { h: "Open now", n: 1, f: (g) => v$(g.open) }, { h: "Other", n: 1, f: (g) => v$(g.other) },
      { h: "Total", n: 1, f: (g) => `<b>${signed$(g.total)}</b>` }], AT.groups);
    const P = AT.hedge_payback || {};
    const pay = isNum(P.days) ? `The hedge's trading costs since the reset (putting it on and every rebalance) were ${money(P.cost)}; at the carried funding's rate so far (${money(P.funding_per_day)} a day) that is paid back in about <b>${P.days < 1 ? "under a day" : num(P.days, 1) + " days"}</b>. An estimate: the simulation keeps funding as one total for every carried leg, and the hedge's short is most of them.`
      : isNum(P.cost) && P.cost > 0 ? `The hedge's trading costs since the reset (putting it on and every rebalance) were ${money(P.cost)}. ${isNum(P.funding_per_day) ? "The carried funding so far is not positive, so there is no payback estimate yet." : "Too early for a payback estimate (under an hour of funding)."}` : "";
    return `<section class="panel" id="dk-attr" style="margin-top:14px"><div class="panel-head"><h2>What earned, what cost</h2><span class="hint">since the reset · adds up to the full stack's ${signed$(AT.total)}</span></div>
      ${tbl}
      <p class="small muted" style="margin:8px 0 0">Before costs the whole book made ${signed$(AT.before_costs)}; trading costs were ${money(AT.costs)}, funding ${signed$(AT.funding)}${Math.abs(AT.other || 0) >= 0.005 ? ` and what is not split by market ${signed$(AT.other)}` : ""}. Costs on the simulated legs are the paper venue's modelled ones. ${pay}</p></section>`;
  })() : "";
  const fsNotes = FS ? `<div class="small muted dk-banner" id="dk-fs-note">The carried part is a simulation, not money in any account: ${num(FS.legs, 0)} legs the testnet cannot hold (perp and HYPE spot), counted from the same reset${isNum(FS.gear) && FS.gear !== 1 ? ` at the account's ${num(FS.gear, 0)}x` : ""}, priced at ${esc(FS.priced || "mainnet prices")}. Every figure in this view is the whole book: the account's real fills plus the carried legs (their costs are the paper venue's modelled ones). Margin is the stack's own model for every leg, a portfolio-margin assumption: mainnet takes no portfolio margin, so it is not what mainnet would post (see the capital it really needs). Account only shows the real fills alone.${staleNote}${(FS.notes || []).length ? ` <b>${FS.approximate ? "Approximate" : "Note"}:</b> ${esc(FS.notes.join("; "))}.` : ""}</div>`
    : FULL && !FULL.ok && S.view !== "account" ? `<div class="small dk-banner warn" id="dk-fs-none">Full stack (real + simulated) is not available: ${esc(FULL.error || "the carried legs could not be read")}. Showing the account alone.</div>` : "";
  // The mainnet comparison: the paper runner the pilot copies, at mainnet prices with modelled costs, beside the account and the full stack.
  // Never added to either. Only for a period that starts at the reset (its return is counted from the reset).
  const CP = D.compare || {}, pc = (v) => (isNum(v) ? (v >= 0 ? "+" : "−") + Math.abs(v * 100).toFixed(2) + "%" : "–");
  const Wt = (A.windows || {}).track || {}, acctPct = isNum(Wt.total_pnl) && isNum(A.equity) && A.equity - Wt.total_pnl > 0 ? Wt.total_pnl / (A.equity - Wt.total_pnl) : null;
  const FWt = FULL && FULL.ok ? (FULL.windows || {}).track || {} : {}, fullPct = isNum(FWt.total) && isNum(FULL.equity) && FULL.equity - FWt.total > 0 ? FWt.total / (FULL.equity - FWt.total) : null;
  const gearX = (FULL && FULL.gear) || E.gear || 1;
  // the full stack on a standard mainnet account, which takes no portfolio margin (trading.standard_capital): since the reset only
  const SC = FULL && FULL.ok && FULL.standard && isNum(FULL.standard.capital) ? FULL.standard : null, stdPct = SC && fromStart(A, S.win) ? SC.return : null;
  const stdNote = isNum(stdPct) && !HIDE ? `<div class="small muted dk-banner" id="dk-std-note"><b>Return on the capital it really needs: ${pc(stdPct)}.</b> A standard mainnet account takes no portfolio margin, so the spot HYPE is paid for in full and every perp needs its own margin: spot HYPE ${money(SC.spot_hype, 0)} + margin ${money(SC.perp_margin, 0)} on ${money(SC.perp_gross, 0)} of perps (at an assumed ${num(SC.perp_lev, 0)}x, the HYPE hedge ${num(SC.hedge_lev, 0)}x) = ${money(SC.needed, 0)}${isNum(SC.equity) && SC.equity > SC.needed ? `; the equity, ${money(SC.equity, 0)}, is more, so the return is on that` : ` (equity ${money(SC.equity, 0)})`}.</div>` : "";
  const compare = !real && fromStart(A, S.win) && D.compare ? `<span class="dk-s dk-compare" id="dk-compare" title="${esc(CP.ok ? `${CP.runner}: $10,000 in simulation at mainnet prices with modelled costs, at the stack's base size, from ${money(CP.base_equity)} at ${resetStamp(CP.base_at)}. The mainnet pilot holds neither the HYPE hedge nor the isolated builder markets. Not part of either figure.` : CP.error || "")}">
      account <b>${pc(acctPct)}</b> · full stack <b>${pc(fullPct)}</b>${isNum(stdPct) ? ` (<b id="dk-std-pct">${pc(stdPct)}</b> on the capital it really needs)` : ""} · paper at mainnet prices <b>${CP.ok ? pc(CP.return) : "–"}</b>${CP.ok && isNum(CP.margin_use) ? ` <i>(sized to use ${Math.round(CP.margin_use * 100)}% of its model margin, a portfolio-margin assumption, not the exchange's; target ${Math.round((CP.margin_target || 0.8) * 100)}%, the hourly watch cuts past ${Math.round((CP.margin_trigger || 0.9) * 100)}%)</i>` : ""}${CP.ok && gearX > 1 ? ` <i>(roughly ${pc(CP.return * gearX)} at ${num(gearX, 0)}x: approximate, the return times the gear, on the same portfolio-margin model)</i>` : ""}${CP.ok ? "" : ` <i>${esc(CP.error || "")}</i>`}</span>` : "";
  // From the tracking start the open part is the open P&L shown on the tile; what is left over, if anything, is named.
  const openPart = W.exact && isNum(W.open_pnl) ? W.open_pnl : W.open_change;
  const other = W.exact && isNum(W.residual) && Math.abs(W.residual) >= 0.005 ? ` · other ${signed$(W.residual)}` : "";
  // the full stack's headline: whatever realized and open do not explain is named, exact or not, so the parts always add to the headline
  const fsLeft = fsOk && isNum(FW.realized) && isNum(FW.open) ? FW.total - FW.realized - FW.open : null;
  const fsOther = isNum(fsLeft) && Math.abs(fsLeft) >= 0.01 ? ` · other ${signed$(fsLeft)}` : "";
  const hero = `${banner}${resetWarn}${tape}<section class="hud dk-hero ${real ? "real" : ""}">
      <div class="dk-top">
        <div class="dk-id"><span class="live-dot"></span><b>Live</b>${D.testnet_runner && !real ? `<span>${esc(D.testnet_runner)}</span>` : ""}<span>Hyperliquid</span>
          ${real ? '<span class="env-chip real" title="The real-money account on Hyperliquid mainnet.">real money</span>' : ""}
          ${E.at && !paused ? `<span class="dk-pass">last pass ${ago(E.age_s)}${E.real_legs ? ` · ${E.real_legs} markets` : ""}</span>` : ""}
          ${!D.mainnet_armed && !real ? readyChip(D.mainnet_readiness) : ""}</div>
        ${viewSeg}${winSeg}
      </div>
      <div class="dk-main">
        <div class="dk-fig">
          <span class="dk-k">${FS ? "Full-stack value" : "Account equity"}</span>
          <div class="hero-eq"><span${isNum(eqShown) ? ` data-count="${eqShown}"` : ""}>${isNum(eqShown) ? equity(eqShown) : "–"}</span>${hideBtn()}</div>
          ${A.ok && A.equity_counts ? `<span class="dk-s" id="dk-eq-counts">account equity counts ${esc(A.equity_counts)}</span>` : ""}
          ${FS ? `<span class="dk-s" id="dk-fs-eq">account ${isNum(A.equity) ? `<b>${equity(A.equity)}</b>` : "–"} testnet balance ${FS.carried >= 0 ? "+" : "−"} <b>${HIDE ? "$••••" : money(Math.abs(FS.carried))}</b> carried legs' simulated P&L</span>` : ""}
          <span class="dk-s">${A.ok ? (HIDE ? "balance hidden" : `${isNum(A.available) ? `<b>${money(A.available, 0)}</b> available · ` : ""}${isNum(A.margin_used) ? `<b>${money(A.margin_used, 0)}</b> margin in use` : ""}`) : `<span class="down">${esc(A.error || "unreachable")}</span>`}</span>
        </div>
        <div class="dk-fig pnl">
          <span class="dk-k">${esc(pnlLabel)}${isNum(D.account_read_age_s) && D.account_read_age_s > 60 ? ` <i class="warnc" id="dk-read-age" title="the account was last read from the exchange at ${esc(resetStamp(D.account_read_at))}">read ${ago(D.account_read_age_s)}</i>` : ""}</span>
          <div class="dk-pnl ${isNum(tot) ? (tot >= 0 ? "up" : "down") : ""}">${isNum(tot) ? (tot >= 0 ? "+" : "−") + "$" + Math.abs(tot).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : "–"}${isNum(totPct) ? `<small>${(totPct >= 0 ? "+" : "−") + Math.abs(totPct * 100).toFixed(3)}%</small>` : ""}</div>
          ${fsLine ? `<span class="dk-s" id="dk-fs-line">${fsLine}</span>` : ""}${totWhy}
          <span class="dk-s">${fsOk && isNum(FW.realized) ? `realized ${signed$(FW.realized)} · open positions ${signed$(FW.open)}${fsOther}` : `${FS ? "account: " : ""}realized ${signed$(W.net_realized)} · open positions ${signed$(openPart)}${other}`}</span>
          ${compare}
        </div>
        <div class="dk-dials">
          ${dial(mshare, isNum(mshare) ? (mshare * 100).toFixed(1) + "%" : "–", FX0 && isNum(FS.margin_use) ? "Model margin" : "Margin in use", FX0 && isNum(FS.margin_use) ? `target ${Math.round((FS.margin_target || 0.8) * 100)}% · cuts at ${Math.round((FS.margin_trigger || 0.9) * 100)}% · real ${isNum(A.margin_used) && A.equity ? (A.margin_used / A.equity * 100).toFixed(0) + "%" : "–"}` : isNum(A.available) && !HIDE ? money(A.available, 0) + " free" : "", FX0 && isNum(FS.margin_use) ? (mshare > (FS.margin_trigger || 0.9) ? "bad" : mshare > (FS.margin_target || 0.8) ? "warn" : "") : isNum(mshare) && mshare > 0.8 ? "bad" : isNum(mshare) && mshare > 0.6 ? "warn" : "")}
          ${dial(isNum(lev) ? lev / levMax : null, isNum(lev) ? lev.toFixed(2) + "x" : "–", FE ? "Leverage, full stack" : FS ? "Leverage, account" : "Leverage", `long ${money(LS.longs, 0)} · short ${money(LS.shorts, 0)}`)}
          ${dial(wr, isNum(wr) ? Math.round(wr * 100) + "%" : "–", FX0 ? "Win rate, full stack" : "Win rate", FX0 ? `${cW} of ${cN} closed` : `${W.wins || 0} of ${W.closed || 0} closed`)}
        </div>
      </div>
      <div class="dk-chart-head"><div class="seg">${[["pnl", "P&L"], ["value", "Value"], ["bench", "vs BTC"]].map(([v, l]) => `<button data-cmode="${v}" class="${(S.cmode || "pnl") === v ? "on" : ""}">${l}</button>`).join("")}</div>
        <span class="small muted">${fromStart(A, S.win) && A.baseline_equity ? `counted from ${esc(resetStamp(A.track_since))}${HIDE ? "" : ", at " + money(A.baseline_equity, 0)}${!HIDE && A.flows && isNum(A.flows.net) && Math.abs(A.flows.net) >= 0.005 ? `, ${A.flows.net > 0 ? "less " + money(A.flows.net, 0) + " paid in" : "plus " + money(-A.flows.net, 0) + " taken out"} since` : ""}` : "realized and open together, as Hyperliquid counts it"}${fsOk ? ` · ${((FS.curves || {})[S.win] || {}).first_recorded ? `full-stack line: the account's curve plus the carried legs' figure at each minute it was recorded${FS.rebuilt_until ? `; until ${esc(resetStamp(FS.rebuilt_until))}, when recording began, the carried figure is rebuilt from the simulated legs' own fills at mainnet 5-minute prices` : ""}${FS.curves[S.win].gap ? `, from ${esc(resetStamp(FS.curves[S.win].first_recorded))} (nothing was recorded between the reset and then)` : ""}` : "the carried legs have no recorded points yet: the full-stack line starts with the next reading"}` : ""}</span></div>
      <div id="desk-curve" class="dk-curve"></div>
    </section>
    ${fsNotes}${stdNote}${mfNote}${fsOk ? `<div class="dk-kpis" id="dk-fs-split">
      <div><span>Account</span><b>${signed$(FW.account)}</b><i>real testnet fills</i></div>
      <div><span>Carried, in the mainnet pilot</span><b>${FW.from_reset ? signed$(FS.carried_held) : DASH}</b><i>simulated · legs the pilot would hold</i></div>
      <div><span>Carried, not in the pilot</span><b>${FW.from_reset ? signed$(FS.carried_not_held) : DASH}</b><i>simulated · HYPE hedge, isolated builder markets</i></div>
      <div><span>Carried funding${Math.abs(FS.carried_other || 0) >= 0.005 ? " and other" : ""}</span><b>${FW.from_reset ? signed$(FS.carried_unsplit) : DASH}</b><i>simulated · not split by market${Math.abs(FS.carried_other || 0) >= 0.005 ? ` · funding ${signed$(FS.carried_funding || 0)}, other ${signed$(FS.carried_other)}` : ""}</i></div>
      <div><span>Carried, all</span><b>${signed$(FW.carried)}</b><i>simulated at mainnet prices</i></div>
      <div><span>Full stack</span><b>${signed$(FW.total)}</b><i>${esc(PL)}</i></div>
    </div>` : ""}
    <div class="dk-kpis">
      <div><span>Realized${fsOk && isNum(FW.realized) ? ", full stack" : FS ? ", account" : ""}</span><b>${signed$(fsOk && isNum(FW.realized) ? FW.realized : W.net_realized)}</b><i>${FX ? `closed ${signed$(fClosed)} − fees ${money(fFees)} + funding ${signed$(fFund)}${Math.abs(FS.carried_other) >= 0.01 ? ` + other ${signed$(FS.carried_other)}` : ""}` : `closed − fees + funding · ${esc(PL)}`}</i></div>
      <div><span>Open P&L now${FS ? ", full stack" : ""}</span><b>${signed$(FS ? FS.upnl : A.upnl)}</b><i>${FS ? `${nOpen} on the account ${signed$(A.upnl)} + ${num(FS.legs, 0)} carried ${signed$(FS.carried_upnl)}` : `${nOpen} positions${A.rebased ? ` · ${esc(PT)}` : ""}`}</i>${A.rebased && isNum(A.upnl_exchange) ? `<i class="orig">${FS ? "account: " : ""}${signed$(A.upnl_exchange)} from each position's original entry, before the reset</i>` : ""}</div>
      ${FX ? `<div><span>Fees and costs, full stack</span><b>−${money(fFees)}</b><i>account ${money(W.fees)} + carried ${money(FS.carried_cost)} (modelled)</i></div>
      <div><span>Funding, full stack</span><b>${signed$(fFund)}</b><i>account ${signed$(W.funding)} + carried ${signed$(FS.carried_funding || 0)}</i>${MF ? `<i class="orig">account at mainnet's rates: ${signed$(MF.at_mainnet)}</i>` : ""}</div>
      <div><span>Volume, full stack</span><b>${money(W.notional + FS.carried_volume, 0)}</b><i>account ${money(W.notional, 0)} + carried ${money(FS.carried_volume, 0)}</i></div>` : `<div><span>Fees</span><b>${isNum(W.fees) ? "−" + money(W.fees) : DASH}</b><i>${isNum(W.notional) && W.notional ? (W.fees / W.notional * 1e4).toFixed(1) + " bp of volume" : ""}</i></div>
      <div><span>Funding</span><b>${signed$(W.funding)}</b><i>paid to hold positions</i>${MF ? `<i class="orig">at mainnet's rates: ${signed$(MF.at_mainnet)}</i>` : ""}</div>
      <div><span>Volume</span><b>${isNum(W.notional) ? money(W.notional, 0) : DASH}</b><i>${num(W.fills || 0, 0)} fills</i></div>`}
      ${FX0 ? `<div><span>Closed positions, full stack</span><b>${num(cN, 0)}</b><i>${num(cW, 0)} won · ${num(cL, 0)} lost · account ${num(W.closed || 0, 0)} + carried ${num(FS.carried_closed_n || 0, 0)}</i></div>` : `<div><span>Closed positions${FS ? ", account" : ""}</span><b>${num(W.closed || 0, 0)}</b><i>${num(W.wins || 0, 0)} won · ${num(W.losses || 0, 0)} lost${W.closed ? " · PF " + pf(W.profit_factor) : ""}</i></div>`}
    </div>${attrHtml}`;
  const tabs = [["live", "Live"], ["positions", "Positions"], ["risk", "Risk"], ["books", "Models"], ["strategies", "Strategies"]];
  const acctName = real ? "Mainnet account" : "Main account";
  const tabBar = `<div class="desk-tabs" role="tablist">${tabs.map(([k, l]) => `<button role="tab" aria-selected="${S.tab === k}" data-dtab="${k}" class="${S.tab === k ? "on" : ""}">${l}</button>`).join("")}</div>`;
  let body = "";
  if (S.tab === "live") {
    const feedAll = A.feed || [], nFeed = 10 * (S.more.feed || 1), feed = feedAll.slice(0, nFeed);
    const feedHtml = `<section class="hud panel desk-feed"><div class="panel-head"><h2><span class="live-dot"></span>Live trades</h2><span class="hint">${num(A.fills || 0, 0)} fills ${esc(PT)} · refreshes every 15 s</span></div>
      <div class="feed">${feed.map((f) => { const id = f.t + f.coin + f.qty, fresh = !DESK_FIRST && !DESK_SEEN.has(id);
        return `<div class="feed-row ${fresh ? "flash" : ""}"><span class="ft">${zt(f.t)}</span><b class="fc">${esc(f.coin)}</b>${dirPill(f.dir, f.side)}<span class="fq">${money(f.usd, 0)} <i>@ ${fpx(f.px)}</i></span><span class="fp"${isNum(f.pnl_exchange) ? ` title="${f.pnl_exchange >= 0 ? "+" : "−"}$${Math.abs(f.pnl_exchange).toFixed(2)} from original entry"` : ""}>${f.pnl !== null && f.pnl !== undefined ? signed$(f.pnl) : '<span class="faint">open</span>'}</span></div>`; }).join("") || '<div class="empty">No fills on the account yet.</div>'}</div>${moreBtn("feed", feed.length, feedAll.length)}</section>`;
    DESK_SEEN = new Set(feedAll.slice(0, 40).map((f) => f.t + f.coin + f.qty));
    const bc = ((FS ? FS.by_coin : A.by_coin) || []).filter((r) => Math.abs(r.total) >= 0.005), best = bc.slice(0, 5), worst = bc.slice(-5).filter((r) => !best.includes(r)).reverse();
    const bmax = Math.max(1e-9, ...bc.map((r) => Math.abs(r.total)));
    const brow = (r) => `<div class="pl-row"${r.carried ? ` title="carried in simulation at mainnet prices${r.why ? ": " + esc(r.why) : ""}${r.pilot === false ? " · not in the mainnet pilot" : ""}"` : ""}><b>${esc(r.coin)}${r.carried && !r.note ? ' <i class="small muted" style="font-style:normal;font-weight:400">carried</i>' : ""}</b><span class="pl-bar"><span class="${r.total >= 0 ? "pos" : "neg"}" style="width:${(Math.abs(r.total) / bmax * 50).toFixed(1)}%"></span></span><span class="pl-v">${signed$(r.total)}</span></div>`;
    const act = A.activity || [], amax = Math.max(1, ...act.map((b) => b[2])), afills = act.reduce((a, b) => a + b[1], 0), avol = act.reduce((a, b) => a + b[2], 0);
    const hh = (t) => new Date(t).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
    const W1 = (A.windows || {})["1d"] || {}, P1 = periodLabel(A, "1d");      // the Activity panel's own period: its cost is that period's too
    const cost1 = isNum(W1.fees) && W1.notional ? W1.fees / W1.notional * 1e4 : null;
    const XF = FS ? FS.exposure || {} : null, XL = XF ? XF.longs : R0.longs, XS = XF ? XF.shorts : R0.shorts;      // the full stack's, in its view
    const lsum = (XL || 0) + (XS || 0), liq = (R0.liquidation || [])[0];
    body = `<div class="dk-grid a">
        <section class="hud panel"><div class="panel-head"><h2>Position map</h2><span class="hint">area is position size · colour is open P&L <span class="pm-key"><i class="l"></i>−2%<i class="z"></i>0<i class="g"></i>+2%</span></span></div><div id="dk-map" class="pm"></div></section>
        ${feedHtml}</div>
      <div class="dk-grid b">
        <section class="hud panel"><div class="panel-head"><h2>P&L by market</h2><span class="hint" id="dk-bc-hint">${esc(PT)} · realized net of fees${posUnknown ? `, realized only${FS ? " on the account" : ""}: its open positions could not be read just now` : ", plus open"}${FS ? " · full stack: carried legs are simulated" : ""}</span></div>
          ${bc.length ? `<div class="pl">${best.map(brow).join("")}${worst.length ? '<div class="pl-gap"></div>' + worst.map(brow).join("") : ""}</div>` : '<div class="empty">No trades in this period yet.</div>'}</section>
        <section class="hud panel"><div class="panel-head"><h2>Exposure</h2><span class="hint" id="dk-exp-hint">${XF ? `full stack · ${num(XF.positions, 0)} positions: ${num(XF.account_positions, 0)} on the account, ${num(XF.carried_positions || 0, 0)} carried in simulation` : `${nOpen} markets`}</span></div>
          <div class="ls"><span class="l" style="width:${lsum ? (XL / lsum * 100).toFixed(1) : 50}%"><b>Long</b>${money(XL, 0)}</span><span class="s"><b>Short</b>${money(XS, 0)}</span></div>
          <dl class="dk-dl"><div><dt>Net</dt><dd>${signed$(XF ? XF.net : R0.net, 0)}</dd></div><div><dt>Gross</dt><dd>${money(XF ? XF.gross : R0.gross, 0)}${XF ? ` <i>account ${money(XF.account_gross, 0)}</i>` : ""}</dd></div>
            ${XF ? `<div><dt>Leverage, full stack</dt><dd>${isNum(XF.leverage) ? XF.leverage.toFixed(2) + "x" : DASH} <i>gross ÷ full-stack value · account ${isNum(R0.leverage) ? R0.leverage.toFixed(2) + "x" : DASH}</i></dd></div>` : ""}
            <div><dt>Largest position</dt><dd>${(R0.top || [])[0] ? `${esc(R0.top[0].coin)} ${money(R0.top[0].value, 0)} <i>${A.equity ? (R0.top[0].value / A.equity * 100).toFixed(1) + "% of equity" : ""}</i>` : DASH}</dd></div>
            <div><dt>Maintenance margin</dt><dd>${isNum(A.maintenance) ? money(A.maintenance, 0) : DASH} <i>${isNum(A.maintenance) && A.equity ? "equity is " + (A.equity / Math.max(1, A.maintenance)).toFixed(1) + "x this" : ""}</i></dd></div>
            <div><dt>Nearest liquidation</dt><dd>${posUnknown || !Array.isArray(R0.liquidation) ? DASH : liq && liq.dist < 1 ? `${esc(liq.coin)} <i>${(liq.dist * 100).toFixed(0)}% away</i>` : '<i>none within 100%</i>'}</dd></div></dl></section>
        <section class="hud panel"><div class="panel-head"><h2>Activity</h2><span class="hint">${esc(P1)}</span></div>
          <div class="actbars">${act.map((b) => `<span title="${hh(b[0])} · ${b[1]} fills · $${Math.round(b[2]).toLocaleString("en-US")} traded" class="${b[1] ? "" : "z"}" style="height:${b[1] ? Math.max(6, b[2] / amax * 100).toFixed(1) : 2}%"></span>`).join("")}</div>
          <div class="act-x"><span>${act.length ? hh(act[0][0]) : ""}</span><span>now</span></div>
          <dl class="dk-dl"><div><dt>Fills</dt><dd>${num(afills, 0)}</dd></div><div><dt>Traded</dt><dd>${money(avol, 0)}</dd></div>
            <div><dt>Cost, ${esc(P1)}</dt><dd>${isNum(cost1) ? cost1.toFixed(1) + " bp fees" : DASH}${isNum((D.slippage || {}).mean_bp) ? ` <i>slippage ${D.slippage.mean_bp.toFixed(1)} bp ${esc(PT)}</i>` : ""}</dd></div></dl></section>
      </div>
      <section class="hud panel"><div class="panel-head"><h2>The stack's parts</h2><a class="hint" href="#/strategies">how each one works</a></div><div id="dk-engine">${DESK_ST ? engineHtml(DESK_ST, DESK_PAPERS) : '<div class="small muted">Loading…</div>'}</div>
        ${!real && E.shadow_legs ? `<p class="small muted eng-note">${engineNote(E, FULL, S.view)}</p>` : ""}</section>`;
  } else if (S.tab === "positions") {
    const iso = (W.since || "");
    // A.closed is the list the dial counts (from the tracking start, at the reset's prices after a reset); every period filters it the same way
    const cl = (A.closed || []).filter((c) => (c.closed || "") >= iso && (S.outcome === "all" || (S.outcome === "win" ? c.pnl > 0 : c.pnl < 0)) && (!S.q || String(c.coin).toLowerCase().includes(S.q.toLowerCase())));
    const sorted = [...cl].sort(S.sortClosed === "best" ? (a, b) => b.pnl - a.pnl : S.sortClosed === "worst" ? (a, b) => a.pnl - b.pnl : (a, b) => (b.closed || "").localeCompare(a.closed || ""));
    const nC = 25 * (S.more.closed || 1);
    const sum = cl.length ? `<span><b>${cl.length}</b> positions</span><span><b>${Math.round((cl.filter((c) => c.pnl > 0).length / cl.length) * 100)}%</b> won</span><span>${signed$(cl.reduce((a, c) => a + c.pnl, 0))} net</span>` : '<span class="muted">Nothing matches.</span>';
    const op = [...((FS ? FS.open : A.open) || [])].sort((a, b) => (b.upnl || 0) - (a.upnl || 0)), nO = 15 * (S.more.open || 1);
    const opSum = posUnknown ? null : op.reduce((a, p) => a + (p.upnl || 0), 0);
    const opNote = posUnknown ? `<div class="dk-alert warn" id="dk-pos-unknown">The account's open positions could not be read just now${FS ? ": only the carried legs are listed" : ""}. Their count, open P&L and exposure are shown as –.</div>` : "";
    body = `<section class="hud panel"><div class="panel-head"><h2>Open positions</h2><span class="hint">${FS ? `Full stack · ${nOpen} on the account, ${num(FS.legs, 0)} carried in simulation · ${signed$(opSum)} open` : esc(acctName)} · best to worst open P&L${A.rebased ? ` · counted ${esc(PT)}` : ""}</span></div>${opNote}${openTable(op.slice(0, nO), false, posUnknown ? "Not known: the open positions could not be read just now." : undefined)}${moreBtn("open", Math.min(nO, op.length), op.length)}</section>
      <section class="hud panel" id="desk-closed"><div class="panel-head"><h2>Closed positions</h2><span class="hint">${esc(PL)} · net of fees</span></div>
        <div class="filters"><div class="seg">${[["all", "All"], ["win", "Wins"], ["loss", "Losses"]].map(([v, l]) => `<button data-outcome="${v}" class="${S.outcome === v ? "on" : ""}">${l}</button>`).join("")}</div>
          <div class="seg">${[["new", "Newest"], ["best", "Best"], ["worst", "Worst"]].map(([v, l]) => `<button data-sortc="${v}" class="${S.sortClosed === v ? "on" : ""}">${l}</button>`).join("")}</div>
          <input id="dk-q" placeholder="Coin" value="${esc(S.q)}" autocomplete="off" inputmode="search"></div>
        <div class="closed-sum">${sum}</div>${closedTable(sorted.slice(0, nC))}${moreBtn("closed", Math.min(nC, sorted.length), sorted.length)}</section>
      <section class="hud panel"><div class="panel-head"><h2>Download for accounting</h2><span class="hint">${esc(acctName)} · every record since the account began, at original entries · CSV for Excel</span></div>
        ${A.conversions ? `<p class="small muted" style="margin:0 0 10px">Not counted as trading: ${num(A.conversions.fills, 0)} spot sales that turned ${money(A.conversions.notional, 0)} of tokens into dollars (last ${zt(A.conversions.last)}), fee ${money(A.conversions.fees)}. They are in the "Every fill" file.</p>` : ""}
        <div class="actions">${["closed", "fills", "funding"].map((k) => `<a class="button ghost" href="/export/${k}.csv?account=${real ? "mainnet" : "testnet"}" download>${{ closed: "Closed positions", fills: "Every fill", funding: "Funding payments" }[k]}</a>`).join("")}</div></section>`;
  } else if (S.tab === "risk") {
    const R = D.risk || {}, X = A.execution || {}, SL = D.slippage || {};
    const meter = (v, max, label, sub) => { const f = isNum(v) && max ? Math.min(1, Math.max(0, v / max)) : 0, tone = f < 0.5 ? "ok" : f < 0.8 ? "warn" : "bad";
      return `<div class="meter-card"><div class="mc-top"><span>${label}</span><b>${isNum(v) ? (v * 100).toFixed(2) + "%" : DASH}</b></div><div class="meter ${tone}"><span style="width:${(f * 100).toFixed(1)}%"></span></div><i>${sub}</i></div>`; };
    const lev = R.leverage, levTone = !isNum(lev) || !real ? "" : lev < 1.5 ? "up" : lev < 2 ? "" : "down";
    body = `<section class="hud panel"><div class="panel-head"><h2>Distance to the stops</h2><span class="hint">${real ? "the real-money limits" : "measured against the real-money limits; this account runs to its stack's own"}</span></div>
        <div class="meters">${meter(R.drawdown, R.max_dd, "Drawdown from peak", `the stop closes everything at ${isNum(R.max_dd) ? (R.max_dd * 100).toFixed(0) : "10"}%`)}${meter(isNum(R.day) ? Math.max(0, -R.day) : null, R.max_day, `Loss, ${esc(periodLabel(A, "1d", "last 24 h"))}`, `a rolling 24 hours, not a calendar day · the stop closes everything at a ${isNum(R.max_day) ? (R.max_day * 100).toFixed(0) : "3"}% day${isNum(R.day) && R.day > 0 ? " · the account is up " + (R.day * 100).toFixed(2) + "% over it" : ""}`)}</div></section>
      <section class="hud panel"><div class="panel-head"><h2>Exposure</h2><span class="hint">${num(R.positions, 0)} perp positions</span></div>
        <div class="hero-row risk-row"><div><span>Leverage</span><b class="${levTone}">${isNum(lev) ? lev.toFixed(2) + "x" : DASH}</b><i>gross ÷ equity · ${!real && R.gear ? `running at ${num(R.gear, 0)}x the stack's base size (your setting); real money is capped at 2x` : "the cap is 2x"}</i></div><div><span>Gross</span><b>${money(R.gross, 0)}</b></div><div><span>Net</span><b>${signed$(R.net, 0)}</b><i>long ${money(R.longs, 0)} · short ${money(R.shorts, 0)}</i></div><div><span>Margin used</span><b>${money(R.margin_used, 0)}</b><i>${isNum(R.margin_used) && R.equity ? `${(R.margin_used / R.equity * 100).toFixed(1)}% of equity${isNum(R.available) ? ` · ${money(R.available, 0)} available` : ""}` : ""}</i></div></div>
        <h3 style="margin:16px 0 8px">Largest positions</h3><div class="conc">${(R.top || []).map((p) => `<div class="conc-row"><b>${esc(p.coin)}</b> <span class="dir open ${p.side}">${p.side}</span><span class="conc-bar"><span class="${p.side}" style="width:${((p.share || 0) * 100).toFixed(1)}%"></span></span><span class="conc-v">${money(p.value, 0)} <i>${isNum(p.share) ? Math.round(p.share * 100) + "%" : ""}</i></span></div>`).join("") || (posUnknown ? '<div class="empty">Not known: the open positions could not be read just now.</div>' : '<div class="empty">No open positions.</div>')}</div>
        <p class="small muted" style="margin:8px 0 0">The real-money cap is 5% of equity in one coin.</p></section>
      <section class="hud panel"><div class="panel-head"><h2>Nearest liquidation</h2><span class="hint">how far the price must move against a position before the exchange closes it</span></div>
        ${table([{ h: "Position", f: (r) => `<b>${esc(r.coin)}</b> <span class="dir open ${r.side}">${r.side}</span>` }, { h: "Mark", n: 1, f: (r) => fpx(r.mark) }, { h: "Liquidation", n: 1, f: (r) => fpx(r.liq) }, { h: "Distance", n: 1, f: (r) => `<b class="${r.dist < 0.15 ? "down" : r.dist < 0.3 ? "" : "up"}">${(r.dist * 100).toFixed(1)}%</b>` }], R.liquidation || [], { empty: posUnknown ? "Not known: the open positions could not be read just now." : "No liquidation prices: positions are well covered or the account is flat." })}</section>
      <section class="hud panel"><div class="panel-head"><h2>Liquidity</h2><span class="hint">each position against its market's order book, within 0.9% of the price</span></div><div id="dk-liq">${real ? '<div class="empty" id="dk-liq-mainnet">Not read for the mainnet account: this check reads the testnet\'s order books. Mainnet\'s books are on Go live, under Mainnet liquidity.</div>' : '<div class="small muted">Reading the order books…</div>'}</div></section>
      <section class="hud panel"><div class="panel-head"><h2>Execution costs</h2><span class="hint">${esc(PT)} · what trading actually costs</span></div>
        <div class="hero-row risk-row"><div><span>Fees</span><b>${isNum(X.fee_bp) ? X.fee_bp.toFixed(2) + " bp" : DASH}</b><i>of traded value</i></div><div><span>Slippage vs mid</span><b>${isNum(SL.mean_bp) ? SL.mean_bp.toFixed(2) + " bp" : DASH}</b><i>${SL.n ? `average of ${SL.n} orders` : real ? "measured on mainnet from its first week" : "not recorded yet"}</i></div><div><span>Took liquidity</span><b>${isNum(X.taker_share) ? Math.round(X.taker_share * 100) + "%" : DASH}</b><i>of fills paid the taker fee</i></div><div><span>Traded</span><b>${money(X.notional, 0)}</b><i>${num(X.fills || 0, 0)} fills · avg ${money(X.avg_fill_usd, 0)}</i></div></div>
        <p class="small muted" style="margin:10px 0 0">When real money starts, its first week is compared with these numbers: if real costs run well above them, shares stay small until they come down.</p></section>`;
  } else if (S.tab === "books") {
    const P = D.paper || {};
    const key = S.rankBy === "win" ? (b) => (b.stats || {}).win_rate ?? -1 : (b) => ((b.stats || {}).realized || 0) + (b.upnl || 0);
    const ranked = [...(P.books || [])].sort((a, b) => key(b) - key(a));
    const maxAbs = Math.max(1, ...ranked.map((b) => Math.abs(((b.stats || {}).realized || 0) + (b.upnl || 0))));
    const board = `<section class="hud panel"><div class="panel-head"><h2>Model books, best to worst</h2><div class="seg">${[["pnl", "By P&L"], ["win", "By win rate"]].map(([v, l]) => `<button data-rank="${v}" class="${S.rankBy === v ? "on" : ""}">${l}</button>`).join("")}</div></div>
      <p class="small muted" style="margin:0 0 10px">Each stack as a simulated $10,000 book at real prices, no orders. P&L here is trade P&L: realized on closed positions plus open P&L now; funding and fees are in each book's equity. Tap a book for its closed positions.</p>
      <div class="board">${ranked.map((b, i) => { const s = b.stats || {}, tot = (s.realized || 0) + (b.upnl || 0);
        return `<button class="board-row ${S.book === b.book ? "on" : ""}" data-book="${esc(b.book)}"><span class="rank">${i + 1}</span>
          ${ring(s.win_rate, 46, 5)}
          <span class="bn"><b>${esc(b.book)}</b><i>${num(s.closed || 0, 0)} closed · ${num(s.wins || 0, 0)} won${s.closed ? " · PF " + pf(s.profit_factor) : ""}</i></span>
          <span class="bv"><span>trade P&L</span>${signed$(tot, 0)}</span>
          <span class="bbar"><span class="${tot >= 0 ? "pos" : "neg"}" style="width:${Math.min(100, (Math.abs(tot) / maxAbs) * 100).toFixed(1)}%"></span></span></button>`; }).join("")}</div></section>`;
    const fl = (D.closed || []).filter((c) => S.book === "all" || c.book === S.book), nB = 25 * (S.more.bclosed || 1);
    const ps = P.stats || {};
    body = board + `<section class="hud panel" id="desk-closed"><div class="panel-head"><h2>${S.book === "all" ? "All model books" : esc(S.book)}: closed positions</h2>${S.book !== "all" ? '<button class="ghost small" data-book="all">Show all books</button>' : `<span class="hint">${num(ps.closed || 0, 0)} closed · ${isNum(ps.win_rate) ? Math.round(ps.win_rate * 100) + "% won" : ""}</span>`}</div>${closedTable(fl.slice(0, nB), S.book === "all")}${moreBtn("bclosed", Math.min(nB, fl.length), fl.length)}</section>`;
  } else {
    const all = (D.strategies || []).filter((s) => isNum(s.win_rate) && s.days >= 3);
    const ranked = all.sort(S.stratBy === "win" ? (a, b) => b.win_rate - a.win_rate || b.total - a.total : (a, b) => b.total - a.total);
    const nS = 30 * (S.more.strat || 1);
    body = `<section class="hud panel"><div class="panel-head"><h2>Strategies, best to worst</h2><div class="seg">${[["ret", "By return"], ["win", "By winning days"]].map(([v, l]) => `<button data-strat="${v}" class="${S.stratBy === v ? "on" : ""}">${l}</button>`).join("")}</div></div>
      <p class="small muted" style="margin:0 0 10px">Every strategy scored forward each day in simulation, no orders. The ring is its share of days that made money.</p>
      <div class="strat-list">${ranked.slice(0, nS).map((s, i) => `<div class="strat"><span class="rank">${i + 1}</span>${ring(s.win_rate, 48, 5)}<div class="sn"><b>${esc(s.name)}</b><i>${s.up} of ${s.up + s.down} days up · worst day ${pct(s.worst)}</i></div><div class="sv">${pct(s.total)}<i>max DD ${pct(s.max_dd, 2, false)}</i></div></div>`).join("")}</div>${moreBtn("strat", Math.min(nS, ranked.length), ranked.length)}</section>`;
  }
  view.innerHTML = `<div class="desk">${head("Trading desk", real ? "The real-money account, read straight from Hyperliquid." : "The live account, read straight from Hyperliquid.")}${hero}${tabBar}${body}</div>`;
  // The paper book at mainnet prices with modelled costs, at the account's starting size: what the same stack would have done on mainnet.
  // P&L view only, and only for periods that start at the reset, where both lines count from the same moment.
  const mainnetLine = (mode) => {
    // at the account's starting value and gear, like the full-stack line beside it (the paper book trades the stack's base size)
    const C = D.compare || {}, base = A.baseline_equity, g = (FS && FS.gear) || 1;
    if (real || mode !== "pnl" || !fsOk || !FW.from_reset || !C.ok || !(C.curve || []).length || !isNum(base)) return [];
    const p = C.curve.map((x) => [x[0], x[1] * base * g]);
    return p.length > 1 ? [{ name: `Paper at mainnet prices, at the account's size${g !== 1 ? ` and ${num(g, 0)}x` : ""}`, points: p, color: "#5ab0ff" }] : [];
  };
  if (S.tab === "live") {
    const mode0 = S.cmode || "pnl", mode = mode0 === "bench" ? "value" : mode0;
    let pts = (CV[mode] || []).slice();
    const acctPts = pts, fsPts = fsOk ? (((FS.curves || {})[S.win] || {}).pnl || []) : [];
    if (fsOk && mode0 !== "bench") pts = mode === "pnl" ? fsPts.slice() : fsPts.map((p) => [p[0], FS.equity - (FW.total - p[1])]);   // value then = value now less what was made since
    const chartH = window.innerWidth < 860 ? 200 : 280;
    if (mode0 === "bench") {
      const B = D.benchmark || {}, t0 = pts.length ? pts[0][0] : 0;
      const acc = pts.length > 1 ? pts.map((p) => [p[0], p[1] / pts[0][1] - 1]) : [];
      let btc = (B.btc || []).filter((p) => p[0] >= t0);
      btc = btc.length > 1 ? btc.map((p) => [p[0], p[1] / btc[0][1] - 1]) : [];
      lineChart($("#desk-curve"), [...(acc.length ? [{ name: "Account", points: acc, color: ACID }] : []), ...(btc.length ? [{ name: "BTC", points: btc, color: "#f7a531" }] : [])],
        { height: chartH, base: 0, fmt: (v) => (v * 100).toFixed(2) + "%", empty: "No history for this period yet." });
    } else
      lineChart($("#desk-curve"), fsOk ? [...(pts.length > 1 ? [{ name: mode === "pnl" ? "Full stack P&L" : "Full-stack value", points: pts, color: mode === "pnl" && pts[pts.length - 1][1] < 0 ? "#ff4f5e" : ACID }] : []), ...(acctPts.length > 1 ? [{ name: mode === "pnl" ? "Account only" : "Account value", points: acctPts, color: "#8a927f" }] : []), ...mainnetLine(mode)]
        : pts.length > 1 ? [{ name: mode === "pnl" ? "P&L" : "Account value", points: pts, color: mode === "pnl" && pts[pts.length - 1][1] < 0 ? "#ff4f5e" : ACID }] : [],
        { height: chartH, area: true, base: mode === "pnl" ? 0 : undefined, fmt: (v) => (mode === "pnl" ? money(v, Math.abs(v) < 1000 ? 2 : 0) : equity(v, 0)), empty: "The curve starts with the next reading, within a minute." });
    view.querySelectorAll("[data-cmode]").forEach((b) => (b.onclick = () => { S.cmode = b.dataset.cmode; pages.desk(undefined, true); }));
    const pm = $("#dk-map"); if (pm) { if (posUnknown) pm.innerHTML = '<div class="empty">The open positions could not be read just now.</div>'; else positionMap(pm, opens); }
    if (!DESK_ST || Date.now() - DESK_ST_AT > 60000) Promise.all([api("/api/strategies"), api("/api/papers").catch(() => null)]).then(([s, p]) => { DESK_ST = s; DESK_PAPERS = p || DESK_PAPERS; DESK_ST_AT = Date.now(); const e = $("#dk-engine"); if (e) e.innerHTML = engineHtml(s, DESK_PAPERS); }).catch(() => {});
  }
  if (S.tab === "risk" && !real) api("/api/liquidity").then((L) => {
    const el = $("#dk-liq"); if (!el) return;
    if (!L.ok) { el.innerHTML = `<div class="empty">${esc(L.error || "Order books unreadable right now.")}</div>`; return; }
    const thin = L.rows.filter((r) => isNum(r.exit_share) && r.exit_share < 1), n = (S.more.liq || 0) ? L.rows.length : 12;
    el.innerHTML = `<div class="hero-row risk-row"><div><span>Closable in one order</span><b>${isNum(L.covered) ? Math.round(L.covered * 100) + "%" : DASH}</b><i>of position value, at these books</i></div>
        <div><span>Thin markets</span><b>${thin.length}</b><i>positions larger than their book</i></div>
        <div><span>Typical spread</span><b>${isNum(L.median_spread_bp) ? L.median_spread_bp.toFixed(0) + " bp" : DASH}</b><i>median across positions</i></div>
        <div><span>Would fit at</span><b>${[1, 2, 3, 4, 5].map((g) => `${g}x ${isNum(L.fits[g]) ? Math.round(L.fits[g] * 100) + "%" : "–"}`).slice(0, 5).join(" · ")}</b><i>share of value closable in one order, by size multiplier</i></div></div>
      ${table([{ h: "Position", f: (r) => `<b>${esc(r.coin)}</b> <span class="dir open ${r.side}">${r.side}</span>` }, { h: "Size", n: 1, f: (r) => money(r.value, 0), sort: (r) => r.value },
        { h: "Spread", n: 1, f: (r) => (isNum(r.spread_bp) ? r.spread_bp.toFixed(0) + " bp" : DASH), sort: (r) => r.spread_bp ?? 1e9 },
        { h: "Book to close", n: 1, f: (r) => (isNum(r.exit_usd) ? money(r.exit_usd, 0) : `<span class="faint">${esc(r.error || "–")}</span>`), sort: (r) => r.exit_usd ?? -1 },
        { h: "Closable now", n: 1, f: (r) => (isNum(r.exit_share) ? `<b class="${r.exit_share >= 1 ? "up" : r.exit_share >= 0.5 ? "" : "down"}">${Math.round(r.exit_share * 100)}%</b>` : DASH), sort: (r) => r.exit_share ?? -1 }], L.rows.slice(0, n))}
      ${L.rows.length > n ? `<button class="ghost small more-btn" data-liqmore>Show all ${L.rows.length}</button>` : ""}`;
    const mb = el.querySelector("[data-liqmore]"); if (mb) mb.onclick = () => { S.more.liq = 1; pages.desk(undefined, true); };
  }).catch(() => { const el = $("#dk-liq"); if (el) el.innerHTML = '<div class="empty">Order books unreadable right now.</div>'; });
  countUp(view);
  DESK_FIRST = false;
  const again = () => pages.desk(undefined, true);             // a tab, a period or a filter: redraw from what is loaded
  view.querySelectorAll("[data-dtab]").forEach((b) => (b.onclick = () => { S.tab = b.dataset.dtab; S.more = {}; again(); }));
  view.querySelectorAll("[data-win]").forEach((b) => (b.onclick = () => { S.win = b.dataset.win; again(); }));
  view.querySelectorAll("[data-view]").forEach((b) => (b.onclick = () => { S.view = b.dataset.view; setDeskView(S.view); again(); }));
  // why each carried leg is carried (no book, not listed, isolated, priced far from mainnet): the testnet page's own reading, fetched when wanted
  if (FS && S.tab === "positions" && Date.now() - DESK_WHY_AT > 120000) {
    DESK_WHY_AT = Date.now();
    api("/api/testnet/markets").then((M) => {
      if (!M.ok) return;
      (M.rows || []).forEach((r) => { if (r.where === "simulated" && r.why) DESK_WHY[r.coin] = r.why; });
      if (route().page === "desk" && UI.desk.tab === "positions" && !busy()) again();
    }).catch(() => { });
  }
  view.querySelectorAll("[data-more]").forEach((b) => (b.onclick = () => { S.more[b.dataset.more] = (S.more[b.dataset.more] || 1) + 1; again(); }));
  view.querySelectorAll("[data-outcome]").forEach((b) => (b.onclick = () => { S.outcome = b.dataset.outcome; S.more.closed = 1; again(); }));
  view.querySelectorAll("[data-sortc]").forEach((b) => (b.onclick = () => { S.sortClosed = b.dataset.sortc; again(); }));
  view.querySelectorAll("[data-rank]").forEach((b) => (b.onclick = () => { S.rankBy = b.dataset.rank; again(); }));
  view.querySelectorAll("[data-strat]").forEach((b) => (b.onclick = () => { S.stratBy = b.dataset.strat; again(); }));
  view.querySelectorAll("[data-book]").forEach((b) => (b.onclick = () => { S.book = S.book === b.dataset.book ? "all" : b.dataset.book; S.more.bclosed = 1; again().then(() => { const c = $("#desk-closed"); if (c && S.book !== "all") c.scrollIntoView({ behavior: "smooth", block: "start" }); }); }));
  const q = $("#dk-q"); if (q) { let tq; q.oninput = () => { clearTimeout(tq); tq = setTimeout(() => { S.q = q.value.trim(); again().then(() => { const n = $("#dk-q"); if (n) { n.focus(); n.setSelectionRange(n.value.length, n.value.length); } }); }, 300); }; }
};

/* ------------------------------------------------------------------------------------------ portfolio: accounts and the builder (HL_EDGE 86) */
UI.pf = UI.pf || { picks: null, method: "erc", capital: 5000, cap: 0.4, showVariants: false };
let PF = null;
const pfMean = (a) => a.reduce((x, y) => x + y, 0) / a.length;
const pfStd = (a) => { const m = pfMean(a); return Math.sqrt(a.reduce((x, y) => x + (y - m) ** 2, 0) / Math.max(1, a.length - 1)); };
function pfCorr(a, b) { const ma = pfMean(a), mb = pfMean(b); let n = 0, da = 0, db = 0; for (let i = 0; i < a.length; i++) { n += (a[i] - ma) * (b[i] - mb); da += (a[i] - ma) ** 2; db += (b[i] - mb) ** 2; } return da && db ? n / Math.sqrt(da * db) : 0; }
function pfAlign(names) {
  // a day counts when at least 60 % of the picks have a record; a pick with no record that day counts as flat (not yet running)
  const R = PF.returns, has = (n, i) => R.series[n] && R.series[n][i] !== null && R.series[n][i] !== undefined;
  const need = Math.max(1, Math.ceil(names.length * 0.6)), idx = R.dates.map((_, i) => i).filter((i) => names.filter((n) => has(n, i)).length >= need);
  const full = idx.filter((i) => names.every((n) => has(n, i))).length;
  return { dates: idx.map((i) => R.dates[i]), full, cols: Object.fromEntries(names.map((n) => [n, idx.map((i) => (has(n, i) ? R.series[n][i] : 0))])) };
}
function pfStats(r) {
  if (r.length < 2) return { days: r.length };
  let eq = 1, pk = 1, dd = 0; for (const x of r) { eq *= 1 + x; pk = Math.max(pk, eq); dd = Math.max(dd, 1 - eq / pk); }
  const m = pfMean(r), sd = pfStd(r);
  return { days: r.length, total: eq - 1, ann: m * 365, vol: sd * Math.sqrt(365), sharpe: sd ? (m / sd) * Math.sqrt(365) : null, maxdd: dd, up: r.filter((x) => x > 0).length / r.length };
}
/* Short records lie: correlations are pulled towards their average and returns towards zero, harder the fewer days there are. */
function pfModel(names, cols) {
  const T = cols[names[0]].length, n = names.length, sd = names.map((k) => pfStd(cols[k]) || 1e-6);
  const C = names.map((a) => names.map((b) => (a === b ? 1 : pfCorr(cols[a], cols[b]))));
  let avg = 0, c = 0; for (let i = 0; i < n; i++) for (let j = i + 1; j < n; j++) { avg += C[i][j]; c++; } avg = c ? avg / c : 0;
  const delta = Math.min(0.9, Math.max(0.3, 1 - T / 60));
  const S = names.map((_, i) => names.map((_, j) => (i === j ? sd[i] ** 2 : ((1 - delta) * C[i][j] + delta * avg) * sd[i] * sd[j])));
  const mu = names.map((k) => pfMean(cols[k]) * (T / (T + 90)));
  return { S, mu, sd, delta, avgCorr: avg, T };
}
const mv = (S, w) => S.map((row) => row.reduce((x, s, j) => x + s * w[j], 0));
const dot = (a, b) => a.reduce((x, v, i) => x + v * b[i], 0);
function project(w, cap) {                                    // long only, sums to one, nothing above the cap
  let v = w.map((x) => Math.max(0, x)); if (v.every((x) => x === 0)) v = w.map(() => 1);
  for (let k = 0; k < 50; k++) { const s = v.reduce((a, b) => a + b, 0); v = v.map((x) => x / s); const over = v.filter((x) => x > cap + 1e-12).length; if (!over) break;
    const free = v.map((x) => x < cap - 1e-12), excess = v.reduce((a, x) => a + Math.max(0, x - cap), 0), fs = v.reduce((a, x, i) => a + (free[i] ? x : 0), 0);
    v = v.map((x, i) => (x > cap ? cap : free[i] && fs > 0 ? x + (excess * x) / fs : x)); }
  const s = v.reduce((a, b) => a + b, 0); return v.map((x) => x / s);
}
function pfWeights(names, cols, method, cap) {
  const n = names.length, md = pfModel(names, cols), { S, mu, sd } = md;
  cap = n * cap < 1 ? 1 / n : cap;
  let w = names.map(() => 1 / n);
  if (method === "eq") return { w: project(w, cap), md };
  if (method === "iv") return { w: project(sd.map((s) => 1 / s), cap), md };
  if (method === "erc") {                                    // each strategy contributes the same share of the mix's risk
    w = project(sd.map((s) => 1 / s), cap);
    for (let k = 0; k < 300; k++) { const Sw = mv(S, w), vp = dot(w, Sw); w = project(w.map((x, i) => x * Math.sqrt((vp / n) / Math.max(1e-18, x * Sw[i]))), cap); }
    return { w, md };
  }
  if (method === "minvar") {
    const scale = 1 / Math.max(...S.map((r, i) => r[i]));
    for (let k = 0; k < 600; k++) { const g = mv(S, w); w = project(w.map((x, i) => x - 0.5 * scale * g[i]), cap); }
    return { w, md };
  }
  if (method === "sharpe") {                                 // best return per unit of risk, on shrunk returns
    if (mu.every((m) => m <= 0)) return { w: project(sd.map((s) => 1 / s), cap), md, note: "no pick has a positive shrunk return: risk-balanced instead" };
    for (let k = 0; k < 800; k++) { const Sw = mv(S, w), vp = dot(w, Sw), sp = Math.sqrt(vp), r = dot(w, mu);
      const g = mu.map((m, i) => m / sp - (r * Sw[i]) / (vp * sp)); const step = 0.02 * sp / (Math.max(...g.map(Math.abs)) || 1); w = project(w.map((x, i) => x + step * g[i]), cap); }
    return { w, md };
  }
  return { w: project(w, cap), md };
}
function pfSuggest() {
  const R = PF.returns, M = R.meta || {};
  const base = Object.keys(R.series).filter((n) => !(M[n] || {}).variant && R.series[n].filter((v) => v !== null).length >= 5);
  const sh = (n) => { const r = R.series[n].filter((v) => v !== null); const s = pfStd(r); return s ? (pfMean(r) / s) * (r.length / (r.length + 30)) : -9; };
  const ranked = base.sort((a, b) => sh(b) - sh(a)), picks = [];
  for (const n of ranked) { if (picks.length >= 6) break; if (sh(n) <= 0) break; const al = pfAlign([...picks, n]); if (al.dates.length < 4) continue; if (picks.every((p) => Math.abs(pfCorr(al.cols[p], al.cols[n])) < 0.7)) picks.push(n); }
  return picks;
}
function pfLivePreset() {
  const L = PF.live_stack || {}, R = PF.returns.series, out = {};
  Object.entries(L).forEach(([k, v]) => { if (R[k] && v > 0) out[k] = v; });
  return out;
}
function rng(seed) { return () => { seed |= 0; seed = (seed + 0x6d2b79f5) | 0; let t = Math.imul(seed ^ (seed >>> 15), 1 | seed); t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t; return ((t ^ (t >>> 14)) >>> 0) / 4294967296; }; }
function pfMonteCarlo(r, days = 365, paths = 1000) {        // the record replayed in random order, many times: a range, not a forecast
  const rand = rng(12345), finals = [], dds = [], band = Array.from({ length: Math.floor(days / 7) + 1 }, () => []);
  for (let p = 0; p < paths; p++) { let eq = 1, pk = 1, dd = 0; band[0].push(0);
    for (let d = 1; d <= days; d++) { eq *= 1 + r[Math.floor(rand() * r.length)]; pk = Math.max(pk, eq); dd = Math.max(dd, 1 - eq / pk); if (d % 7 === 0) band[d / 7].push(eq - 1); }
    finals.push(eq - 1); dds.push(dd); }
  const q = (a, x) => { const s = [...a].sort((u, v) => u - v); return s[Math.min(s.length - 1, Math.floor(x * s.length))]; };
  return { p5: q(finals, 0.05), p50: q(finals, 0.5), p95: q(finals, 0.95), dd50: q(dds, 0.5), dd95: q(dds, 0.95), stop: dds.filter((x) => x >= 0.1).length / paths, loss: finals.filter((x) => x < 0).length / paths,
    fan: band.map((b, i) => ({ t: i * 7, p5: q(b, 0.05), p50: q(b, 0.5), p95: q(b, 0.95) })) };
}
function heatmap(names, cols) {
  const n = names.length, cell = Math.max(22, Math.min(44, Math.floor(420 / Math.max(1, n)))), lab = 128, W = lab + n * cell + 8, H = n * cell + 96;
  const col = (c) => (c >= 0 ? `rgba(214,251,62,${(0.12 + 0.75 * c).toFixed(2)})` : `rgba(255,107,107,${(0.12 + 0.75 * -c).toFixed(2)})`);
  let g = "";
  names.forEach((a, i) => names.forEach((b, j) => { const c = i === j ? 1 : pfCorr(cols[a], cols[b]);
    g += `<rect x="${lab + j * cell}" y="${i * cell}" width="${cell - 2}" height="${cell - 2}" rx="4" fill="${col(c)}"><title>${esc(a)} × ${esc(b)}: ${c.toFixed(2)}</title></rect>${cell >= 30 ? `<text x="${lab + j * cell + cell / 2 - 1}" y="${i * cell + cell / 2 + 3}" text-anchor="middle" class="hm-v">${c.toFixed(1)}</text>` : ""}`; }));
  names.forEach((a, i) => { g += `<text x="${lab - 8}" y="${i * cell + cell / 2 + 4}" text-anchor="end" class="hm-l">${esc(a.length > 18 ? a.slice(0, 17) + "…" : a)}</text>`; });
  names.forEach((a, j) => { g += `<text transform="translate(${lab + j * cell + cell / 2},${n * cell + 8}) rotate(50)" class="hm-l">${esc(a.length > 14 ? a.slice(0, 13) + "…" : a)}</text>`; });
  return `<svg class="heatmap" viewBox="0 0 ${W} ${H}" role="img" aria-label="Correlation between the picked strategies">${g}</svg>`;
}
function scatter(points, mix) {                               // risk against return: up and to the left is better
  const all = [...points, mix].filter((p) => isNum(p.x) && isNum(p.y)); if (all.length < 2) return "";
  const W = 640, H = 300, L = 54, B = 34, xs = all.map((p) => p.x), ys = all.map((p) => p.y);
  const x0 = 0, x1 = Math.max(...xs) * 1.12 || 1, y0 = Math.min(0, ...ys) * 1.15, y1 = Math.max(0, ...ys) * 1.15 || 1;
  const X = (v) => L + ((v - x0) / (x1 - x0)) * (W - L - 16), Y = (v) => 12 + (1 - (v - y0) / (y1 - y0)) * (H - B - 12);
  let g = `<line x1="${L}" x2="${W - 16}" y1="${Y(0)}" y2="${Y(0)}" class="sc-zero"/>`;
  for (const t of niceTicks(y0, y1, 4)) g += `<text x="${L - 6}" y="${Y(t) + 4}" text-anchor="end" class="sc-t">${(t * 100).toFixed(0)}%</text>`;
  for (const t of niceTicks(x0, x1, 4)) g += `<text x="${X(t)}" y="${H - 12}" text-anchor="middle" class="sc-t">${(t * 100).toFixed(0)}%</text>`;
  points.forEach((p) => { if (isNum(p.x) && isNum(p.y)) g += `<circle cx="${X(p.x)}" cy="${Y(p.y)}" r="${4 + 10 * (p.w || 0)}" class="sc-dot"><title>${esc(p.name)}: ${(p.y * 100).toFixed(1)}% a year at ${(p.x * 100).toFixed(1)}% volatility, ${Math.round((p.w || 0) * 100)}% of the mix</title></circle><text x="${X(p.x) + 8}" y="${Y(p.y) - 6}" class="sc-l">${esc(p.name.length > 16 ? p.name.slice(0, 15) + "…" : p.name)}</text>`; });
  if (isNum(mix.x) && isNum(mix.y)) g += `<circle cx="${X(mix.x)}" cy="${Y(mix.y)}" r="9" class="sc-mix"><title>Your mix</title></circle><text x="${X(mix.x) + 12}" y="${Y(mix.y) + 4}" class="sc-ml">Your mix</text>`;
  return `<svg class="scatter" viewBox="0 0 ${W} ${H}" role="img" aria-label="Risk against return for each pick and the mix">${g}<text x="${W - 16}" y="${H - 1}" text-anchor="end" class="sc-ax">volatility a year →</text><text x="4" y="10" class="sc-ax">return a year ↑</text></svg>`;
}
pages.portfolio = async (arg, local) => {
  if (!local || !PF) PF = await api("/api/portfolio");
  const S = UI.pf, R = PF.returns || { dates: [], series: {}, meta: {} }, M = R.meta || {};
  if (!S.picks) { const lp = pfLivePreset(); S.picks = Object.keys(lp).length >= 2 ? Object.keys(lp) : pfSuggest(); S.preset = Object.keys(lp).length >= 2 ? "live" : "suggest"; }
  S.picks = S.picks.filter((n) => R.series[n]);
  const acc = PF.accounts || [], vsum = (v) => acc.filter((a) => a.venue === v && isNum(a.equity)).reduce((x, a) => x + a.equity, 0);
  const accCards = acc.map((a) => `<div class="acc-card ${a.venue}">
      <div class="acc-top"><span class="pill ${a.venue === "mainnet" ? "money-live" : "money-tn"}">${a.venue === "mainnet" ? "REAL MONEY" : "TESTNET"}</span><span class="pill ${a.status === "live" || a.status === "armed" ? "ok" : "muted"}">${esc(a.status)}</span></div>
      <b class="acc-name">${esc(a.name)}</b><div class="small muted">runs ${esc(a.stack || "no stack")}${a.cap_usd ? ` · cap ${money(a.cap_usd, 0)}` : ""}${a.address_short ? ` · ${esc(a.address_short)}` : ""}</div>
      ${a.ok ? `<div class="acc-eq">${equity(a.equity)}</div><div class="acc-row"><span>P&L ${esc(trackLabel(a.since).replace(/^S/, "s"))}</span>${signed$(a.net)}</div><div class="acc-row"><span>Win rate</span><b>${isNum(a.win_rate) ? Math.round(a.win_rate * 100) + "% of " + a.closed : DASH}</b></div><div class="acc-row"><span>Open</span><b>${a.open === null ? DASH : num(a.open || 0, 0)} · ${signed$(a.upnl)}</b></div>${a.history && a.history.length > 1 ? spark(a.history.filter((p) => p[1] > 1)) : ""}`
        : `<div class="small muted" style="margin-top:10px">${esc(a.error || (a.address_short ? "not readable yet" : "no address yet: enter it on Go live"))}</div>`}
      <div class="small faint" style="margin-top:8px">${esc(a.note || "")}</div>
      ${!a.fixed && !VIEWER ? act("portfolio", { value: "remove_account", target: a.id }, "Remove", "ghost small") : ""}</div>`).join("");
  const addForm = VIEWER ? "" : `<details class="acc-add"><summary>Add an account to watch</summary><div class="acc-form">
      <input id="pa-name" placeholder="Name, e.g. Carry account" maxlength="40"><select id="pa-venue"><option value="mainnet">Mainnet (real money)</option><option value="testnet">Testnet</option></select>
      <input id="pa-addr" placeholder="0x… account address" autocomplete="off"><select id="pa-stack">${(PF.stacks || []).map((s) => `<option>${esc(s)}</option>`).join("")}</select>
      <input id="pa-cap" type="number" min="0" step="100" placeholder="Capital cap, $"><button id="pa-save">Add</button></div>
      <p class="small muted">Added accounts are watched: read from the exchange, no orders. Running a stack on another account is a separate step you approve, like the mainnet pilot.</p></details>`;
  // ---- builder
  const names = S.picks, al = names.length ? pfAlign(names) : { dates: [], cols: {} }, enough = al.dates.length >= 3 && names.length >= 1;
  const res = enough ? pfWeights(names, al.cols, S.method, S.cap) : { w: [], md: {} }, w = res.w, md = res.md;
  const port = enough ? al.dates.map((_, i) => names.reduce((x, n, k) => x + w[k] * al.cols[n][i], 0)) : [];
  const ps = pfStats(port), singles = enough ? names.map((n) => pfStats(al.cols[n])) : [];
  const divRatio = enough && ps.vol ? names.reduce((x, n, k) => x + w[k] * (singles[k].vol || 0), 0) / ps.vol : null;
  const rc = enough && names.length > 1 ? (() => { const Sw = mv(md.S, w), vp = dot(w, Sw); return w.map((x, i) => (vp ? (x * Sw[i]) / vp : 0)); })() : names.map(() => 1);
  const mc = enough && port.length >= 10 ? pfMonteCarlo(port) : null;
  const all = Object.keys(R.series).sort((a, b) => ((M[a] || {}).variant - (M[b] || {}).variant) || a.localeCompare(b));
  const chip = (n) => `<button class="chip ${names.includes(n) ? "on" : ""}" data-pick="${esc(n)}" title="${esc((M[n] || {}).what || "")}">${esc(n)}</button>`;
  const METHODS = [["erc", "Risk-balanced", "Each pick adds the same share of the mix's risk, allowing for how they move together."], ["minvar", "Lowest risk", "The calmest mix the picks allow."],
    ["sharpe", "Best risk-adjusted", "Most return per unit of risk, on returns shrunk towards zero because the records are short."], ["eq", "Equal", "The same money in each."], ["iv", "Calmer gets more", "Money in inverse proportion to each pick's swings."]];
  const mInfo = METHODS.find((m) => m[0] === S.method) || METHODS[0];
  const picker = `<div class="pf-pick">
      <div class="small muted" style="margin-bottom:6px">Start from</div>
      <div class="actions" style="margin-bottom:12px"><button class="ghost small ${S.preset === "live" ? "on-outline" : ""}" data-preset="live">The live stack</button><button class="ghost small ${S.preset === "suggest" ? "on-outline" : ""}" data-preset="suggest">Suggest a mix</button><button class="ghost small" data-preset="clear">Clear</button></div>
      <div class="small muted" style="margin-bottom:6px">Strategies · tap to add or remove</div><div class="chips">${all.filter((n) => !(M[n] || {}).variant).map(chip).join("")}</div>
      <button class="ghost small" data-variants style="margin-top:8px">${S.showVariants ? "Hide" : "Show"} sizing variants (${all.filter((n) => (M[n] || {}).variant).length})</button>${S.showVariants ? `<div class="chips" style="margin-top:8px">${all.filter((n) => (M[n] || {}).variant).map(chip).join("")}</div>` : ""}
      <div class="small muted" style="margin:14px 0 6px">Most in any one strategy: <b id="pf-capv">${Math.round(S.cap * 100)}%</b></div><input id="pf-cap" type="range" min="10" max="100" step="5" value="${Math.round(S.cap * 100)}" style="width:100%">
      <div class="small muted" style="margin:12px 0 6px">Capital</div><input id="pf-capital" type="number" min="100" step="100" value="${S.capital}" style="width:100%"></div>`;
  const kp = (label, v, sub) => `<div><span>${label}</span><b>${v}</b>${sub ? `<i>${sub}</i>` : ""}</div>`;
  const short = ps.days < 30;
  const results = !names.length ? '<div class="empty">Pick strategies, or start from the live stack.</div>' : !enough ? `<div class="empty">These picks share only ${al.dates.length} days of record: pick strategies with longer histories.</div>` : `
      ${res.note ? `<div class="callout warn" style="margin-bottom:10px">${esc(res.note)}</div>` : ""}
      <div class="hero-row pf-kpis">${kp("Return so far", pct(ps.total), al.full < ps.days ? `${ps.days} days, ${al.full} with every pick` : `${ps.days} shared days`)}${kp("Volatility", pct(ps.vol, 1, false), "a year")}${kp("Worst drawdown", pct(-ps.maxdd), "so far")}${kp("Diversification", isNum(divRatio) ? divRatio.toFixed(2) + "x" : DASH, `average correlation ${(md.avgCorr ?? 0).toFixed(2)}`)}${kp("Yearly pace", `<span class="${short ? "faint" : ""}">${pct(ps.ann, 1, !short)}</span>`, short ? "too few days to trust" : "if these days repeated")}${kp("Sharpe", `<span class="${short ? "faint" : ""}">${isNum(ps.sharpe) ? ps.sharpe.toFixed(2) : DASH}</span>`, short ? `needs 30+ days; ${ps.days} so far` : "return per unit of risk")}</div>
      <h3 style="margin:16px 0 4px">Allocation of ${money(S.capital, 0)}</h3><div class="small muted" style="margin-bottom:8px">${esc(mInfo[2])} The thin bar is each pick's share of the mix's risk.</div>
      <div class="alloc">${names.map((n, k) => ({ n, w: w[k], rc: rc[k], s: singles[k] })).sort((a, b) => b.w - a.w).map((x) => `<div class="alloc-row"><b>${esc(x.n)}</b><span class="alloc-bar"><span style="width:${(x.w * 100).toFixed(1)}%"></span><em style="width:${(Math.max(0, x.rc) * 100).toFixed(1)}%"></em></span><span class="alloc-v">${money(S.capital * x.w, 0)} <i>${(x.w * 100).toFixed(1)}%</i></span><span class="alloc-s small muted">${pct(x.s.total)} so far · vol ${pct(x.s.vol, 0, false)} · ${Math.round(Math.max(0, x.rc) * 100)}% of the risk</span></div>`).join("")}</div>
      <h3 style="margin:18px 0 8px">Risk against return</h3>${scatter(names.map((n, k) => ({ name: n, x: singles[k].vol, y: singles[k].ann, w: w[k] })), { x: ps.vol, y: ps.ann })}
      <h3 style="margin:18px 0 8px">Growth: the mix against its parts</h3><div id="pf-curve"></div>
      <h3 style="margin:18px 0 4px">A year of these days, replayed 1,000 times</h3>${!mc ? `<div class="empty">Needs at least 10 days of record; these picks have ${ps.days}. With fewer days the replay can only repeat a handful of good or bad days and would mislead.</div>` : `<div class="small muted" style="margin-bottom:8px">The ${ps.days} days of record drawn in random order for a year, a thousand times. It shows the spread a mix like this produces, not a forecast: with so few days it can only be as good as those days.</div>
      <div class="hero-row pf-kpis">${kp("Middle outcome", pct(mc.p50, 1), "half did better")}${kp("Bad year (1 in 20)", pct(mc.p5, 1), "")}${kp("Good year (1 in 20)", pct(mc.p95, 1), "")}${kp("Typical worst drawdown", pct(-mc.dd50, 1), `1 in 20: ${pct(-mc.dd95, 1)}`)}${kp("Hit the 10% stop", `<b class="${mc.stop > 0.2 ? "down" : ""}">${Math.round(mc.stop * 100)}%</b>`, "of the replays")}${kp("Year ended down", Math.round(mc.loss * 100) + "%", "of the replays")}</div>
      <div id="pf-fan"></div>`}
      ${names.length > 1 ? `<h3 style="margin:18px 0 8px">How the picks move together</h3><div class="small muted" style="margin-bottom:8px">Green moves together, red moves opposite. Low or opposite pairs make the mix steadier than any one of them.</div>${heatmap(names, al.cols)}` : ""}
      ${VIEWER ? "" : `<div class="actions" style="margin-top:16px"><input id="pf-name" placeholder="Plan name" maxlength="50"><button id="pf-save">Save plan</button></div>`}`;
  const planList = (PF.plans || []).slice().reverse().map((p) => `<div class="plan"><b>${esc(p.name)}</b><span class="small muted">${money(p.capital, 0)} · ${Object.keys(p.weights).length} strategies · ${esc((METHODS.find((m) => m[0] === p.method) || [0, p.method])[1])} · ${esc(String(p.created).slice(0, 10))}</span><span class="small">${Object.entries(p.weights).sort((a, b) => b[1] - a[1]).slice(0, 5).map(([n, x]) => `${esc(n)} ${(x * 100).toFixed(0)}%`).join(" · ")}</span><div class="actions"><button class="ghost small" data-load="${esc(p.id)}">Load</button>${VIEWER ? "" : act("portfolio", { value: "remove_plan", target: p.id }, "Delete", "ghost small")}</div></div>`).join("");
  view.innerHTML = head("Portfolio", "Your accounts, and a lab for combining strategies. Nothing on this page trades.") +
    `<section class="panel pf-explain"><div class="pf-ex-grid">
       <div><b>Accounts</b><span>Every account APEX runs or watches, with its live results. The testnet account runs <b>${esc(PF.live_stack_name || "stack_combo")}</b> now; the mainnet pilot will run the same stack once you connect and arm it. See exactly what that is on <a href="#/golive">Go live → What real money will run</a>.</span></div>
       <div><b>Builder</b><span>A what-if lab. Pick strategies and it shows how they would combine, from each one's own daily record: the money split, how they move together, the swings, and a year replayed a thousand ways. It changes nothing that is running. A plan you like can be saved and, once registered and approved, run on an account.</span></div>
       <div><b>Strategies vs the live stack</b><span>The chips are every strategy scored on paper each day. "The live stack" loads the ones running now at their real shares, so you can see how the live book behaves as a mix and try changes safely.</span></div></div></section>
     <div class="acc-totals"><span>Real money <b>${equity(vsum("mainnet"))}</b></span><span>Testnet <b>${equity(vsum("testnet"))}</b></span><span class="muted small">kept apart: testnet is demo money</span></div>
     <div class="acc-grid">${accCards}</div>${addForm}
     <section class="hud panel pf-builder"><div class="panel-head"><h2>Portfolio builder</h2><div class="seg pf-methods">${METHODS.map(([k, l]) => `<button data-method="${k}" class="${S.method === k ? "on" : ""}">${l}</button>`).join("")}</div></div>
       <p class="small muted" style="margin:0 0 12px">${R.dates.length} days of record so far (${esc(R.dates[0] || "")} to ${esc(R.dates[R.dates.length - 1] || "")}). Short records flatter some strategies and punish others, so the builder pulls correlations towards their average and returns towards zero, and the weight of a strategy's own numbers grows as its record does.</p>
       <div class="pf-grid">${picker}<div class="pf-out">${results}</div></div></section>
     ${planList ? `<section class="hud panel"><div class="panel-head"><h2>Saved plans</h2><span class="hint">drafts: a plan runs only after it is registered and you approve it</span></div><div class="plans">${planList}</div></section>` : ""}`;
  if (enough) {
    let eq = 1; const pts = al.dates.map((d, i) => [Date.parse(d + "T00:00:00Z"), (eq *= 1 + port[i]) - 1]);
    const ser = [{ name: "Your mix", points: pts, color: ACID }], partCols = ["#3fe0d0", "#c08cff", "#ffb224", "#ff6fae", "#7fb2ff", "#ff7a59"];
    names.slice(0, 6).forEach((n, k) => { let e = 1; ser.push({ name: n, points: al.dates.map((d, i) => [Date.parse(d + "T00:00:00Z"), (e *= 1 + al.cols[n][i]) - 1]), color: partCols[k % partCols.length] }); });
    lineChart($("#pf-curve"), ser, { height: 220, fmt: (v) => (v * 100).toFixed(2) + "%" });
    if (mc) { const now = Date.now(), f = mc.fan;
    lineChart($("#pf-fan"), [{ name: "Good year (95th)", points: f.map((x) => [now + x.t * 864e5, x.p95]), color: "#7aa7ff" }, { name: "Middle", points: f.map((x) => [now + x.t * 864e5, x.p50]), color: ACID }, { name: "Bad year (5th)", points: f.map((x) => [now + x.t * 864e5, x.p5]), color: "#ff6b6b" }], { height: 220, fmt: (v) => (v * 100).toFixed(1) + "%" }); }
  }
  const again = () => pages.portfolio(undefined, true);
  view.querySelectorAll("[data-pick]").forEach((b) => (b.onclick = () => { const n = b.dataset.pick; S.picks = S.picks.includes(n) ? S.picks.filter((x) => x !== n) : [...S.picks, n]; S.preset = null; again(); }));
  view.querySelectorAll("[data-method]").forEach((b) => (b.onclick = () => { S.method = b.dataset.method; again(); }));
  view.querySelectorAll("[data-preset]").forEach((b) => (b.onclick = () => { const k = b.dataset.preset; S.picks = k === "live" ? Object.keys(pfLivePreset()) : k === "suggest" ? pfSuggest() : []; S.preset = k === "clear" ? null : k; again(); }));
  view.querySelectorAll("[data-load]").forEach((b) => (b.onclick = () => { const p = (PF.plans || []).find((x) => x.id === b.dataset.load); if (p) { S.picks = Object.keys(p.weights); S.method = p.method || S.method; S.capital = p.capital || S.capital; S.preset = null; again(); window.scrollTo({ top: $(".pf-builder").offsetTop - 70, behavior: "smooth" }); } }));
  const vb = view.querySelector("[data-variants]"); if (vb) vb.onclick = () => { S.showVariants = !S.showVariants; again(); };
  const cp = $("#pf-cap"); if (cp) { cp.oninput = () => { $("#pf-capv").textContent = cp.value + "%"; }; cp.onchange = () => { S.cap = Number(cp.value) / 100; again(); }; }
  const cap = $("#pf-capital"); if (cap) cap.onchange = () => { S.capital = Math.max(100, Number(cap.value) || 5000); again(); };
  const sv = $("#pf-save"); if (sv) sv.onclick = () => control("portfolio", { value: "save_plan", target: { name: $("#pf-name").value.trim() || "Plan", capital: S.capital, method: S.method,
    weights: Object.fromEntries(names.map((n, k) => [n, +w[k].toFixed(4)])), stats: { total: ps.total, vol: ps.vol, sharpe: ps.sharpe, maxdd: ps.maxdd, days: ps.days, mc_p50: mc && mc.p50, mc_stop: mc && mc.stop } } }).then((r) => { if (r && r.ok) { PF = null; pages.portfolio(); } });
  const pa = $("#pa-save"); if (pa) pa.onclick = () => control("portfolio", { value: "add_account", target: { name: $("#pa-name").value.trim(), venue: $("#pa-venue").value, address: $("#pa-addr").value.trim(), stack: $("#pa-stack").value, cap_usd: Number($("#pa-cap").value) || null } }).then((r) => { if (r && r.ok) { PF = null; pages.portfolio(); } });
};

/* ------------------------------------------------------------------------------------------ router and refresh */
function route() {
  const parts = location.hash.replace(/^#\/?/, "").split("/");
  const page = parts[0] || "overview";
  const arg = parts.slice(1).map(decodeURIComponent).join("/");
  return { page: pages[page] ? page : "overview", arg };
}
/* ------------------------------------------------------------------------------------------ sections (APEX 2.0, 2026-11-20)
   The side menu shows five sections; each section's pages are tabs across the top of the page. Every old address still works. */
function sections() {
  return [
    { key: "home", label: "Home", pages: [["overview", "Overview"]] },
    { key: "trade", label: "Trade", pages: [["desk", "Desk"], ["testnet", "Testnet account"], ["portfolio", "Portfolio"]] },
    { key: "strategies", label: "Strategies", pages: [["strategies", "All strategies"], ["runners", "Runners"], ["forward", "Forward tests"], ["papers", "Paper scoring"], ["statarb", "Stat arb"], ["research", "Registry"], ["books", "Legacy fund"]] },
    { key: "treasury", label: "Treasury", pages: [["golive", "Go live"]] },
    { key: "system", label: "System", pages: [["services", "Jobs"], ["phones", "Alerts"], ["logs", "Logs"], ["audit", "Control log"], ["docs", "Docs"], ["guide", "Guide"]]
      .filter(([k]) => !(typeof VIEWER !== "undefined" && VIEWER && k === "phones")) },
  ];
}
function sectionOf(page) {
  const p = page === "runner" ? "runners" : page;
  return sections().find((s) => s.pages.some(([k]) => k === p)) || sections()[0];
}
function subtabs(page) {
  const sec = sectionOf(page), p = page === "runner" ? "runners" : page;
  if (sec.pages.length < 2) return "";
  return `<nav class="subtabs" aria-label="${esc(sec.label)} pages">` + sec.pages.map(([k, l]) =>
    `<a href="#/${k}"${k === p ? ' class="on" aria-current="page"' : ""}>${esc(l)}</a>`).join("") + "</nav>";
}
let rendering = false, lastKey = "";
async function render() {
  const { page, arg } = route();
  const key = page + "|" + arg;
  const sec = sectionOf(page).key;
  $$(".rail a[data-nav]").forEach((a) => a.classList.toggle("on", a.dataset.nav === sec));
  const st = document.getElementById("subtabs"); if (st) st.innerHTML = subtabs(page);   // outside #view, so a page that redraws itself keeps them
  document.body.dataset.section = { statarb: "research", papers: "research", forward: "research", research: "research", services: "system", phones: "system", logs: "system", docs: "system", audit: "system", guide: "system" }[page] || "trading";
  if (rendering) return;
  rendering = true;
  const y = key === lastKey ? window.scrollY : 0;
  try {
    if (key !== lastKey) view.innerHTML = '<div class="empty">Loading…</div>';
    await pages[page](arg || undefined);
    if (key === lastKey) window.scrollTo(0, y); else { window.scrollTo(0, 0); view.focus({ preventScroll: true }); view.classList.remove("enter"); void view.offsetWidth; view.classList.add("enter"); setTimeout(() => view.classList.remove("enter"), 400); }
    lastKey = key;
  } catch (e) {
    view.innerHTML = head("Could not load this page", esc(e.message)) + `<button class="ghost" data-goto="reload">Reload</button>`;
    lastKey = key;
  } finally { rendering = false; }
}
function busy() {
  const a = document.activeElement;
  return $("#confirm").open || (a && /INPUT|SELECT|TEXTAREA/.test(a.tagName)) || window.getSelection().toString().length > 0;
}
const REFRESH = { portfolio: 0, desk: 15, phones: 0, golive: 30, strategies: 60, guide: 0, statarb: 60, overview: 15, runners: 20, runner: 20, testnet: 20, books: 30, papers: 120, forward: 60, research: 0, services: 20, logs: 0, docs: 0, audit: 15 };
let ticks = 0;
async function refreshNow() { await refreshStrip(); if (!busy()) render(); }
setInterval(async () => {
  if (document.hidden) return;
  ticks += 5;
  if (ticks % 15 === 0) await refreshStrip();
  const { page } = route(), every = REFRESH[page];
  if (every && ticks % every === 0 && !busy()) render();
}, 5000);
setInterval(clock, 10000);
// The server says which build of the app it is serving (/api/ping app_build, when it has one). When that changes while this page is
// open, the page loads the new one, once: a page left open on a phone kept running the old script after an update.
// The page's own build: <meta name="apex-build"> when the server writes one; otherwise the first build /api/ping names.
let APP_BUILD = (() => { const m = document.querySelector('meta[name="apex-build"]'); return m && m.content ? String(m.content) : null; })();
// Has this tab already reloaded for build b? Remembered in sessionStorage, or in the tab's window.name where storage is blocked (private
// browsing, some phones): it survives the reload and nothing else reads it. With neither, the page never reloads by itself, because nothing
// could stop a loop (2026-11-18 review: storage that throws reloaded the page on every check when the reload brought back a kept old copy).
function reloadedFor(b) {
  const k = "apex.reloaded", v = String(b);
  try { const d = sessionStorage.getItem(k); sessionStorage.setItem(k, v); return { done: d === v, kept: sessionStorage.getItem(k) === v }; } catch (e) { }
  try {
    const name = String(window.name || ""), m = /(?:^|;)apex\.reloaded=([^;]*)/.exec(name), d = m ? decodeURIComponent(m[1]) : null;
    window.name = name.replace(/(?:^|;)apex\.reloaded=[^;]*/, "") + ";" + k + "=" + encodeURIComponent(v);
    return { done: d === v, kept: String(window.name).indexOf(k + "=" + encodeURIComponent(v)) >= 0 };
  } catch (e) { }
  return { done: true, kept: false };
}
async function checkBuild() {
  try {
    const r = await fetch("/api/ping", { cache: "no-store" });
    const pj = await r.json();
    // 2026-11-18: a new version on disk is not running until the app is stopped and started (double-clicking the .bat again only reopens
    // the page), and twice that left the owner looking at old figures. Say so, plainly, until it is restarted.
    try {                                                                  // the banner must never stop the build check below
      let bn = document.getElementById("build-banner");
      if (pj.code_changed_since_start) {
        if (!bn) { bn = document.createElement("div"); bn.id = "build-banner"; bn.className = "build-banner"; document.body.prepend(bn); }
        bn.innerHTML = 'A newer version of the Control Center is on this PC but not running yet. Press <b>Stop app</b> in the side bar, then start <b>APEX Control Center.bat</b> again.';
      } else if (bn) bn.remove();
    } catch (e) { }
    const b = pj.app_build;                                                // optional: a server that does not say has nothing to compare
    if (b === undefined || b === null || b === "") return;
    if (APP_BUILD === null) { APP_BUILD = String(b); return; }
    if (String(b) === APP_BUILD || busy()) return;
    APP_BUILD = String(b);
    const R = reloadedFor(b);
    if (!R.done && R.kept) location.reload();                              // once for this build, whatever comes back
  } catch (e) { }
}
checkBuild();
setInterval(() => { if (!document.hidden) checkBuild(); }, 30000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) checkBuild(); });
window.addEventListener("hashchange", render);
let resizeT;
window.addEventListener("resize", () => { clearTimeout(resizeT); resizeT = setTimeout(() => { if (!busy()) render(); }, 300); });
$("#btn-stop").onclick = async () => {
  const ok = await confirmDialog({ title: "Stop the Control Center", level: "safe", effect: "Stops this app's server. The runners, loops and scheduled tasks are not touched. Start it again with APEX Control Center.bat.", ok: "Stop app" });
  if (ok === null) return;
  await post("/api/shutdown", {});
  document.body.innerHTML = '<div style="display:grid;place-items:center;height:100vh;color:#8b98aa;font:15px Segoe UI,system-ui">The Control Center is stopped. Start it again with APEX Control Center.bat.</div>';
};
/* ------------------------------------------------------------------------------------------ navigation: slide in and out */
const NAV_KEY = "apex.nav", narrow = window.matchMedia("(max-width: 860px)");
function navPref(v) { try { if (v === undefined) return localStorage.getItem(NAV_KEY); localStorage.setItem(NAV_KEY, v); } catch (e) { return null; } }
function navSync() {
  const open = narrow.matches ? document.body.classList.contains("nav-open") : !document.body.classList.contains("nav-mini");
  $("#btn-nav").setAttribute("aria-expanded", String(open));
  $("#scrim").hidden = !(narrow.matches && open);
  const mini = !narrow.matches && document.body.classList.contains("nav-mini");
  $$(".rail a[data-nav]").forEach((a) => { if (mini) a.title = a.textContent.trim(); else a.removeAttribute("title"); });
}
function navToggle(force) {
  if (narrow.matches) document.body.classList.toggle("nav-open", force);
  else { const mini = document.body.classList.toggle("nav-mini", force === undefined ? undefined : !force); navPref(mini ? "mini" : "full"); }
  navSync();
}
function navClose() { if (narrow.matches && document.body.classList.contains("nav-open")) { document.body.classList.remove("nav-open"); navSync(); $("#btn-nav").focus(); } }
if (navPref() === "mini") document.body.classList.add("nav-mini");
$("#btn-nav").onclick = () => navToggle();
$("#scrim").onclick = navClose;
$$(".rail a").forEach((a) => a.addEventListener("click", () => { if (narrow.matches) setTimeout(navClose, 60); }));
narrow.addEventListener("change", () => { document.body.classList.remove("nav-open"); navSync(); });
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") navClose();
  if (e.key === "[" && !e.ctrlKey && !e.metaKey && !e.altKey && !busy()) { e.preventDefault(); navToggle(); }
});
if (VIEWER) {
  const st = $("#strip-state");
  st.insertAdjacentHTML("afterend", `<span class="pill muted view-badge" title="This link can look at everything and change nothing">View only${WHO ? " · " + esc(WHO) : ""}</span>`);
  const stop = $("#btn-stop"); if (stop) stop.remove();
  $$('.rail a[data-nav="phones"]').forEach((a) => a.remove());
}
const REMOTE = !["127.0.0.1", "localhost"].includes(location.hostname);
if (REMOTE) { const stop = $("#btn-stop"); if (stop) stop.remove(); }       // stopping the server from a phone would cut the phone off
$("#strip-state").addEventListener("click", () => { const s = $("#strip"); s.classList.toggle("open"); $("#strip-state").setAttribute("aria-expanded", String(s.classList.contains("open"))); });   // every width (2026-11-20): the service list stays folded until asked for
$("#strip-state").setAttribute("role", "button"); $("#strip-state").tabIndex = 0;
$("#strip-state").addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); $("#strip-state").click(); } });
(() => {
  const tabs = [["overview", "Home", "home"], ["desk", "Trade", "trade"], ["strategies", "Strategies", "strategies"], ["golive", "Treasury", "treasury"]];
  const icon = (k) => ($(`.rail a[data-nav="${k}"] svg`) || {}).outerHTML || "";
  const bar = document.createElement("nav");
  bar.className = "tabbar"; bar.setAttribute("aria-label", "Main sections");
  bar.innerHTML = tabs.map(([k, l, sk]) => `<a href="#/${k}" data-tab="${sk}">${icon(sk)}<span>${l}</span></a>`).join("") +
    `<button type="button" data-tab="more" aria-controls="rail"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><circle cx="5" cy="12" r="1.6"/><circle cx="12" cy="12" r="1.6"/><circle cx="19" cy="12" r="1.6"/></svg><span>More</span></button>`;
  document.body.appendChild(bar);
  bar.querySelector('[data-tab="more"]').onclick = () => navToggle(true);
  const mark = () => { const sk = sectionOf(route().page).key; bar.querySelectorAll("[data-tab]").forEach((a) => a.classList.toggle("on", a.dataset.tab === sk || (a.dataset.tab === "more" && !tabs.some(([, , k]) => k === sk)))); };
  window.addEventListener("hashchange", () => { mark(); $("#strip").classList.remove("open"); });
  mark();
})();
navSync();
clock();
refreshStrip().then(render);

// Audit A18 / W63 E8: strip ?t=<token> from the address bar once the page has loaded (the token lives in the page and the HttpOnly
// cookie). Unconditional: the web-app manifest's start_url no longer carries the token (server.py), so nothing depends on it staying.
try {
  if (typeof location !== "undefined" && typeof history !== "undefined" && history.replaceState && /[?&]t=/.test(location.search || "")) {
    const sp = new URLSearchParams(location.search);
    sp.delete("t");
    const q = sp.toString();
    history.replaceState(null, "", location.pathname + (q ? "?" + q : "") + (location.hash || ""));
  }
} catch (_) {}

// app-shell cache: the page opens at once from the copy kept on this device (static/sw.js). Not on the PC itself, which is local.
// The app shell (sw.js) served this page from the phone's kept copy because the PC was slow, and the PC's page has since arrived and differs:
// load it, once for that version, as checkBuild does for a new build.
if ("serviceWorker" in navigator) navigator.serviceWorker.addEventListener("message", (e) => {
  const m = e.data || {};
  if (m.type !== "apex-page-updated" || busy()) return;
  const R = reloadedFor("page:" + (m.id || ""));
  if (!R.done && R.kept) location.reload();
});
if ("serviceWorker" in navigator && location.protocol === "https:") {
  window.addEventListener("load", () => navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(() => {}));
}
