/* Liquidation and OEV shadow telemetry. All live numbers come from the read-only ledger. */
window.ApexLiquidation = (() => {
  const names = { aave: "Aave v3", morpho: "Morpho Blue", compound: "Compound v3",
    kamino: "Kamino", svr: "SVR · MEV-Share", atlas: "Atlas" };
  const chains = { 1: "Ethereum", 8453: "Base", 42161: "Arbitrum", solana: "Solana", unknown: "Chain unavailable" };
  const colors = { total: "#d6fb3e", aave: "#b5a1ff", morpho: "#55d8ff", compound: "#52e1a2",
    kamino: "#ff9679", svr: "#f5c766", atlas: "#ec98da" };
  const integer = new Intl.NumberFormat("en");
  const utc = new Intl.DateTimeFormat("en-GB", {
    timeZone: "UTC", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  });
  const utcFull = new Intl.DateTimeFormat("en-GB", {
    timeZone: "UTC", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit",
  });
  // Absent values say so in words; the tab never shows a bare dash.
  const count = (value) => value == null ? "not reported" : esc(integer.format(value));
  const usd = (value) => value == null ? "not reported" : "$" + esc(value);
  const location = (row) => esc(chains[row.chain] || row.chain);
  const bot = (row) => esc(names[row.bot] || row.bot);
  const block = (row) => row.block == null ? "not reported" : esc(integer.format(BigInt(row.block)));
  const empty = (title, text) => '<div class="liq-empty"><i aria-hidden="true"></i><strong>' +
    title + '</strong><p>' + text + '</p></div>';
  const facts = (pairs) => '<dl class="liq-facts">' + pairs.map(([key, value]) =>
    '<div><dt>' + key + '</dt><dd>' + value + '</dd></div>').join("") + '</dl>';

  const DISPLAY = 60;
  const order = ["aave", "morpho", "compound", "kamino", "svr", "atlas"];
  const eventNames = { scan: "Scan", hint: "Oracle hint", auction: "Auction received", refusal: "Refused" };
  const plural = { scan: "scans", hint: "oracle hints", auction: "auctions", refusal: "refusals" };
  const state = { filter: "all", open: new Set(), last: null, book: {} };
  // Every status code is shown as its plain sentence from the server's dictionary, code in small mono after it.
  const describe = (code) => state.book[code] ||
    { sentence: "Unrecognised status " + code, severity: "warn", known: false };
  const severity = (entry) => ["info", "warn", "error"].includes(entry.severity) ? entry.severity : "warn";
  const reasons = (codes) => codes?.length ? '<ul class="liq-reasons">' + codes.map((code) => {
    const entry = describe(code);
    return '<li class="liq-sev-' + severity(entry) + '">' + esc(entry.sentence) + ' <code>' + esc(code) + '</code></li>';
  }).join("") + '</ul>' : "";
  const ago = (ms) => ms < 0 ? "just now" : ms < 60000 ? Math.round(ms / 1000) + " s ago" :
    ms < 7200000 ? Math.round(ms / 60000) + " min ago" : Math.round(ms / 3600000) + " h ago";
  const every = (ms) => ms < 60000 ? Math.round(ms / 1000) + " s" : Math.round(ms / 60000) + " min";
  const slot = (row) => row.chain === "solana" ? "Slot" : "Block";
  const qty = (value) => esc(integer.format(BigInt(value)));
  const short = (value) => esc(value.length > 14 ? value.slice(0, 6) + "…" + value.slice(-4) : value);
  const lag = (ms) => esc(Math.abs(ms) >= 1000 ? (ms / 1000).toFixed(1) + " s" : ms + " ms");
  const has = (value) => value != null && value !== "";
  // A fact is listed only when the ledger row carries it. Absent evidence is omitted, never shown as a dash.
  const present = (pairs) => pairs.filter(([, value]) => has(value));

  function details(row) {
    if (row.event === "auction") return present([
      ["DAppControl", has(row.dapp_control) ? '<code>' + short(row.dapp_control) + '</code>' : null],
      ["Feed", has(row.feed) || has(row.pair) ? esc(row.pair || row.feed) :
        has(row.aggregator) ? '<code>' + short(row.aggregator) + '</code>' : null],
      ["Auction", has(row.source_id) ? '<code>' + esc(row.source_id.slice(0, 8)) + '</code>' : null],
      ["Deadline block", has(row.deadline_block) ? qty(row.deadline_block) : null],
      ["Receipt lag", has(row.receipt_lag_ms) ? lag(row.receipt_lag_ms) + ' <small>vs report</small>' : null],
      ["Parse", row.parsed === true ? "Parsed" : row.parsed === false ? "Parse failed" : null],
    ]);
    if (row.event === "hint") return present([
      ["Feed", has(row.feed) ? esc(row.feed) : null],
      ["Pair", has(row.pair) ? esc(row.pair) : null],
      ["State block", has(row.block) ? qty(row.block) : null],
      ["Block target", has(row.target_block) ? qty(row.target_block) +
        (has(row.max_target_block) && row.max_target_block !== row.target_block ? "–" + qty(row.max_target_block) : "") : null],
      ["Decode", has(row.latency_ms) ? esc(row.latency_ms) + " ms" : null],
      ["Receipt lag", has(row.receipt_lag_ms) ? lag(row.receipt_lag_ms) + ' <small>vs report</small>' : null],
    ]);
    const agreement = row.agreement === true ? count(row.providers) + " agreed" :
      row.agreement === false ? "Disagreed" : has(row.providers) ? count(row.providers) : null;
    return present([
      [slot(row), has(row.block) ? qty(row.block) : null], ["Scanned", has(row.scanned) ? count(row.scanned) : null],
      ["Unreadable", has(row.unreadable) ? count(row.unreadable) : null],
      ["Liquidatable", has(row.liquidatable) ? count(row.liquidatable) : null], ["Providers", agreement],
      ["Latency", has(row.latency_ms) ? esc(row.latency_ms) + " ms" : null],
    ]);
  }

  function member(row) {
    const parts = row.event === "auction" ? [location(row), has(row.source_id) && '<code>' + esc(row.source_id.slice(0, 8)) + '</code>',
      has(row.deadline_block) && "deadline " + qty(row.deadline_block), has(row.receipt_lag_ms) && "lag " + lag(row.receipt_lag_ms)] :
      row.event === "hint" ? [esc(row.pair || row.feed || ""), has(row.target_block) && "target " + qty(row.target_block),
        has(row.latency_ms) && "decode " + esc(row.latency_ms) + " ms"] :
      [location(row), has(row.block) && slot(row).toLowerCase() + " " + qty(row.block),
        has(row.scanned) && count(row.scanned) + " scanned", has(row.liquidatable) && count(row.liquidatable) + " liquidatable",
        (row.refusals || []).map((code) => esc(describe(code).sentence) + ' <code>' + esc(code) + '</code>').join(" · ")];
    return '<li><time>' + utc.format(row.at_ms) + '</time>' + parts.filter(Boolean).map((part) => '<span>' + part + '</span>').join("") + '</li>';
  }

  function entry(group) {
    const row = group.rows[0] || {};
    const refusals = reasons(row.refusals);
    const facts_ = details(row);
    const burst = group.count > 1;
    const key = esc(group.key || "");
    const where = (group.chains || []).map((chain) => esc(chains[chain] || chain)).join(" · ");
    return '<li><div class="liq-row-head"><strong>' + bot(group) + '</strong><span>' + where + '</span><b>' +
      (eventNames[group.event] || "Scan") + '</b>' + (burst ? '<em class="liq-count">×' + count(group.count) + '</em>' : "") +
      '<time>' + utc.format(group.last_ms) + ' UTC</time></div>' +
      (facts_.length ? facts(facts_) : "") + refusals +
      (burst ? '<details class="liq-burst" data-liq-key="' + key + '"' + (state.open.has(group.key) ? " open" : "") + '><summary>' +
        count(group.count) + ' ' + (plural[group.event] || "events") + ' since ' + utc.format(group.first_ms) + ' UTC' +
        (group.rows.length < group.count ? ' · newest ' + count(group.rows.length) + ' listed' : "") + '</summary><ol>' +
        group.rows.map(member).join("") + '</ol></details>' : "") + '</li>';
  }

  function screening(groups) {
    const bots = order.filter((name) => groups.some((group) => group.bot === name));
    const filter = bots.includes(state.filter) ? state.filter : "all";
    const chips = groups.length ? '<div class="liq-chips" role="group" aria-label="Filter the screening feed by bot">' +
      ["all", ...bots].map((name) => '<button type="button" class="liq-chip" data-liq-filter="' + name + '" aria-pressed="' +
        (name === filter) + '">' + (name === "all" ? "All bots" : esc(names[name])) + '</button>').join("") + '</div>' : "";
    const shown_ = groups.filter((group) => filter === "all" || group.bot === filter).slice(0, DISPLAY);
    if (!shown_.length) return empty("Waiting for a shadow capture",
      "Completed scans, auction hints and named refusals will stream here as the adapter imports them.");
    return chips + '<ol class="liq-feed" aria-label="Latest screening events">' + shown_.map(entry).join("") + '</ol>';
  }

  // Why there is no trade, from ledger counts only.
  function noTrade(totals) {
    const found = (totals?.liquidatable_by || []).reduce((sum, item) => sum + item.count, 0);
    return found ? count(found) + " liquidatable borrower" + (found === 1 ? "" : "s") + " found · no simulation recorded" :
      "no borrower crossed the liquidation line in this window";
  }

  function noPnl(totals) {
    const where = (totals?.liquidatable_by || []).map((item) => bot(item) + " · " + location(item) + " " + count(item.count));
    const found = (totals?.liquidatable_by || []).reduce((sum, item) => sum + item.count, 0);
    const scans = totals?.liquidatable_scans || 0;
    if (found || scans) return empty("No simulated trades yet",
      "Scanners flagged " + count(found) + " liquidatable borrower" + (found === 1 ? "" : "s") + " in the latest scans" +
      (where.length ? " (" + where.join(", ") + ")" : "") + ", and " + count(scans) + " scan" + (scans === 1 ? "" : "s") +
      " in this window found at least one. " + count(totals?.would_take || 0) +
      " simulations were recorded, so there is no P&amp;L to chart yet.");
    if (totals?.scanned != null) return empty("No simulated trades yet",
      "No borrower crossed the liquidation line in this window (" + count(totals.scanned) + " borrowers checked across " +
      count(totals.lender_chains) + " lender-chains), so nothing was simulated.");
    return empty("No simulated trades yet",
      "No lender scan has reported a borrower count in this window, so nothing could be simulated. See Fleet health above.");
  }

  function health(data) {
    const fleet = data?.fleet;
    if (!fleet?.rows) return "";
    const rank = { red: 0, amber: 1, green: 2 };
    const label = { red: "Not working", amber: "Partial", green: "Working" };
    const rows = [...fleet.rows].sort((a, b) => (rank[a.state] ?? 1) - (rank[b.state] ?? 1) ||
      order.indexOf(a.bot) - order.indexOf(b.bot));
    const tally = ["green", "amber", "red"].filter((name) => fleet.states?.[name])
      .map((name) => count(fleet.states[name]) + " " + label[name].toLowerCase()).join(" · ");
    const source = fleet.dominant_red_cause === "provider" ? '<p class="liq-source-note">Using free public data providers — ' +
      'several chains are refused by them; paid providers fix this.</p>' : "";
    const unknown = Object.entries(fleet.unknown_codes || {});
    const diagnostics = '<p class="liq-diagnostics">Status codes in window: ' + count(fleet.codes_seen || 0) + ' · ' +
      (unknown.length ? count(unknown.length) + ' unrecognised: ' + unknown.map(([code, n]) => '<code>' + esc(code) +
        '</code> ×' + count(n)).join(", ") : "all recognised") + '</p>';
    return '<section class="liq-card liq-health" aria-labelledby="liq-health-title"><div class="liq-health-head">' +
      '<h2 id="liq-health-title">Fleet health</h2>' + (tally ? '<p>' + tally + '</p>' : "") + '</div>' + source +
      '<ol class="liq-health-list">' + rows.map((row) => {
        const state = rank[row.state] == null ? "amber" : row.state;
        const seen = row.last_ms ? "seen " + ago(data.as_of_ms - row.last_ms) : "not seen in window";
        return '<li class="liq-h liq-h-' + state + '"><div class="liq-row-head"><strong>' + bot(row) + '</strong><span>' +
          location(row) + '</span><b class="liq-h-state">' + label[state] + '</b><time>' + esc(seen) +
          (row.interval_ms ? ' · usually every ' + esc(every(row.interval_ms)) : "") + '</time></div>' +
          '<p class="liq-h-reason">' + esc(row.reason) + (row.code ? ' <code>' + esc(row.code) + '</code>' : "") + '</p>' +
          (state === "green" ? "" : '<p class="liq-h-fix"><span>Fix</span>' + esc(row.fix) + '</p>') +
          (row.codes?.length ? '<div class="liq-h-also"><span>Also seen</span>' + reasons(row.codes) + '</div>' : "") +
          '</li>';
      }).join("") + '</ol>' + diagnostics + '</section>';
  }

  function counters(data) {
    const totals = data?.screening_totals;
    if (!totals) return "";
    const span = totals.window_start_ms && totals.window_end_ms ? Math.max(1, Math.round((totals.window_end_ms - totals.window_start_ms) / 60000)) : null;
    const none = "None yet";
    const net = has(data?.totals?.total);
    const tiles = [
      ["Scans in window", count(totals.scans), span ? "last " + (span >= 120 ? Math.round(span / 60) + " h" : span + " min") + " retained" : "no scan retained yet"],
      ["Borrowers checked", totals.scanned == null ? none : count(totals.scanned), totals.lender_chains ?
        "latest scan · " + count(totals.lender_chains) + " lender-chains" : "no lender scan has reported a count"],
      ["Liquidatable now", totals.liquidatable == null ? none : count(totals.liquidatable), totals.liquidatable == null ?
        "no lender scan has reported a count" : "latest scan per lender-chain"],
      ["Auctions seen", count(totals.auctions), "Atlas"], ["Hints seen", count(totals.hints), "SVR · MEV-Share"],
      ["Would-take trades", count(totals.would_take), totals.would_take ? "simulated" : "no simulation recorded in window"],
      ["Simulated net", net ? usd(data.totals.total) : "No trade yet", net ? "USD · retained window" : noTrade(totals)],
    ];
    return '<dl class="liq-counters" aria-label="Live ledger counters">' + tiles.map(([label, value, note]) => '<div><dt>' + label +
      '</dt><dd>' + value + '</dd>' + (note ? '<small>' + note + '</small>' : "") + '</div>').join("") + '</dl>';
  }

  function trades(rows, totals) {
    const found = (totals?.liquidatable_by || []).reduce((sum, item) => sum + item.count, 0);
    if (!rows.length) return empty("No would-take trades recorded", (found ? "The latest scans found " + count(found) +
      " liquidatable borrower" + (found === 1 ? "" : "s") + ", but no shadow simulation was recorded for them in this window. " :
      "No borrower crossed the liquidation line in this window. ") +
      "When a simulation records a would-take trade, its repay amount, costs, bid and simulated net will appear here.");
    return '<ol class="liq-trades">' + rows.map((row) => {
      const outcome = row.outcome;
      const verdict = !outcome ? "Awaiting outcome" : {
        observed: "Liquidation observed", would_win: "Would have won", would_lose: "Would have lost",
      }[outcome.verdict];
      return '<li><div class="liq-row-head"><strong>' + bot(row) + '</strong><span>' + location(row) +
        '</span><time>' + utc.format(row.at_ms) + ' UTC</time></div><div class="liq-trade-pair"><b>' +
        (has(row.debt) ? esc(row.debt) : "Debt asset not reported") + ' → ' + (has(row.collateral) ? esc(row.collateral) : "collateral not reported") + '</b><strong>' + usd(row.net_usd) + '</strong></div>' +
        facts(present([["Borrower", has(row.borrower) ? esc(row.borrower) : null],
          [row.chain === "solana" ? "Slot" : "Block", has(row.block) ? block(row) : null],
          ["Repay", has(row.repay) ? esc(row.repay) + (row.repay_unit === "raw" ? " raw units" : "") : null],
          ["Gross", has(row.gross_usd) ? usd(row.gross_usd) : null], ["Gas", has(row.gas_usd) ? usd(row.gas_usd) :
            has(row.gas_units) ? count(BigInt(row.gas_units)) + " gas units" : null],
          ["Bid assumption", has(row.bid_usd) ? usd(row.bid_usd) : null],
          ["Simulation agreement", row.simulation_agreement === true ? "Two providers agreed" : null],
          ["Outcome", verdict], ["Liquidator", has(outcome?.liquidator) ? esc(outcome.liquidator) : null],
          ["Outcome block / slot", has(outcome?.block) ? block(outcome) : null]])) + '</li>';
    }).join("") + '</ol>';
  }

  function chart(points, totals, screening) {
    if (!points.length) return noPnl(screening);
    const first = points[0].at_ms, last = points.at(-1).at_ms;
    let lo = 0, hi = 0;
    for (const point of points) {
      lo = Math.min(lo, Number(point.total_usd), Number(point.bot_usd));
      hi = Math.max(hi, Number(point.total_usd), Number(point.bot_usd));
    }
    const x = (at) => last === first ? 508 : 12 + 496 * (at - first) / (last - first);
    const y = (value) => 152 - 134 * (Number(value) - lo) / (hi - lo || 1);
    const keys = Object.keys(totals).sort((a, b) => (a === "total") - (b === "total"));
    const lines = keys.map((key) => {
      const matching = key === "total" ? points : points.filter((point) => point.bot === key);
      let previous = y(0);
      let path = "M12 " + previous;
      for (const point of matching) {
        const step = y(key === "total" ? point.total_usd : point.bot_usd);
        path += " H" + x(point.at_ms) + " V" + step;
        previous = step;
      }
      path += " H508";
      return '<path d="' + path + '" fill="none" stroke="' + colors[key] +
        '" stroke-width="' + (key === "total" ? "3" : "1.5") + '" vector-effect="non-scaling-stroke"/>' +
        '<circle cx="508" cy="' + previous + '" r="3" fill="' + colors[key] + '"/>';
    }).join("");
    return '<div class="liq-chart-value">' + usd(totals.total) + '</div>' +
      '<svg class="liq-chart" viewBox="0 0 520 166" role="img" aria-label="Cumulative simulated net in USD for the retained ledger window">' +
      '<line x1="12" x2="508" y1="' + y(0) + '" y2="' + y(0) + '" class="liq-zero"/>' + lines + '</svg>' +
      '<div class="liq-chart-axis"><span>' + utcFull.format(first) + '</span><span>' +
      utcFull.format(last) + ' UTC</span></div>' +
      facts(keys.filter((key) => key !== "total").map((key) => [names[key], usd(totals[key])]));
  }

  function capture(row) {
    if (!row) return '<p class="liq-capture">Capture rate appears when a completed on-chain comparison window is recorded.</p>';
    return '<div class="liq-capture"><strong>' + count(row.detected) + ' / ' + count(row.actual) +
      '</strong> real liquidations detected · ' + bot(row) + ' · ' + location(row) + '<small>' +
      utcFull.format(row.window_start_ms) + ' → ' + utcFull.format(row.window_end_ms) + ' UTC' +
      (row.actual ? ' · ' + (row.detected / row.actual * 100).toFixed(1) + '%' : '') + '</small></div>';
  }

  const fleet = [
    ["Aave v3", "Ethereum · Base · Arbitrum", "Borrower health, sizing, EVM simulation", "#830 · #832 · #833 · #846"],
    ["Morpho Blue", "Ethereum · Base", "Market discovery, sizing, EVM simulation", "#834 · #841 · #842"],
    ["Compound v3", "Ethereum · Base · Arbitrum", "Comet discovery, sizing, EVM simulation", "#847 · #848 · #849"],
    ["Kamino", "Solana", "Obligation scan, v0 transaction simulation", "#844 · #845 · #850"],
    ["SVR MEV-Share", "Ethereum", "Hint listener, evaluator, backrun bundles", "#835 · #839 · #846"],
    ["Atlas", "Base · Arbitrum", "Auction listener, solver, fork replay", "#838 · #843 · #852 · #853"],
  ];
  const routes = [
    ["Aave · Ethereum", "809,876 gas"], ["Aave · Base", "817,259 gas"],
    ["Aave · Arbitrum", "914,241 gas"], ["Morpho · Base", "557,163 gas"],
    ["Morpho · Ethereum", "1,374,319 gas"], ["Kamino · Solana", "1,104 bytes"],
  ];
  const census = [["Aave v3 · Ethereum", 37.1], ["Morpho · Base", 28.8], ["Compound v3 · Ethereum", 5.3],
    ["Morpho · Ethereum", 4.5], ["Fluid · Ethereum", 4.4], ["Spark · Ethereum", 2.4], ["All others", 4.0]];
  const flow = (steps, animated = false) => '<ol class="liq-flow' + (animated ? ' liq-pipeline' : '') + '">' +
    steps.map((step) => '<li>' + step + '</li>').join("") + '</ol>';
  const panel = (title, body) => '<section class="liq-card"><h2>' + title + '</h2>' + body + '</section>';

  function explainer() {
    return '<div class="liq-section-head"><p class="liq-kicker">THE ENGINE</p><h2>How it works</h2></div>' +
      panel("From block to decision", flow(["Block / slot", "Scan borrowers", "Check health", "Size + simulate", "Bundle / bid"], true) +
        '<p class="liq-note">The diagram shows the intended pipeline. The shadow ledger records each stage only when the source emits evidence.</p>') +
      '<div class="liq-split">' +
      panel("Fleet build snapshot", '<p class="liq-note">9 December 2026 · disarmed at this build milestone</p><div class="liq-fleet">' +
        fleet.map(([name, where, detail, prs]) => '<article><b>' + name + '</b><span>' + where +
          '</span><p>' + detail + '</p><small>' + prs + '</small></article>').join("") + '</div>') +
      panel("The flash-loan cycle", flow(["Borrow", "Liquidate", "Swap collateral", "Repay", "Check profit"]) +
        '<p class="liq-note">Recorded route simulations · the Kamino figure is transaction size at the health check.</p>' + facts(routes)) +
      panel("90-day liquidation census", '<p class="liq-note">10 September – 8 December 2026 · gross bonus across covered lenders</p>' +
        '<div class="liq-census">' + census.map(([label, value]) => '<div><span>' + label + '</span><b>$' +
          value.toFixed(1) + 'M</b><meter min="0" max="40" value="' + value + '" aria-label="' + label +
          ' gross bonus in millions of US dollars"></meter></div>').join("") + '</div>') +
      panel("Two oracle auction routes", '<h3>Ethereum · Flashbots MEV-Share</h3>' +
        flow(["Price hint", "Evaluate", "Backrun bundle", "Builder"]) + '<h3>Base &amp; Arbitrum · Atlas</h3>' +
        flow(["Auction", "Solver operation", "Settle", "Pay bid"]) +
        '<p class="liq-note">Bids are modeled as a cost against the same trade’s profit.</p>') +
      '</div>' + panel("Safety guards", facts([
        ["Provider agreement", "Pin chain state and refuse conflicting reads."],
        ["Atomic repayment", "The profit check can revert the whole transaction."],
        ["Simulation first", "Refuse reverts, quote shortfalls and uneconomic routes."],
        ["Bid caps", "Bound bids by profit and configured limits."],
        ["Duplicate protection", "Journal candidate identifiers before sending."],
        ["Disarmed defaults", "Separate signing roles and honor HALT."],
      ]));
  }

  function live(data, failed) {
    state.last = [data, failed];
    state.book = data?.code_book || {};
    const scans = data?.scans || [], opportunities = data?.opportunities || [];
    const last = scans[0]?.at_ms;
    const recent = last && Date.now() - last < 120000;
    const status = failed ? "Feed unavailable" : data?.read_error ? "Ledger read incomplete" :
      !data ? "Connecting" : recent ? "Receiving shadow scans" : last ? "Last capture retained" : "Awaiting data";
    const notice = failed ? '<p class="liq-note">The app will retry the read-only feed automatically.</p>' :
      data?.invalid_rows ? '<p class="liq-note">' + count(data.invalid_rows) + ' invalid ledger rows excluded.</p>' : "";
    return '<div class="liq-section-head"><p class="liq-kicker">LIVE MONITOR</p><h2>Screening and simulated trades</h2>' +
      '<p class="liq-status' + (recent && !failed ? ' liq-status-active' : '') + '" role="status">' + status +
      (last ? ' · latest ' + utcFull.format(last) + ' UTC' : '') + '</p>' + notice + '</div>' +
      health(data) + counters(data) + '<div class="liq-live-grid">' +
      panel("Screening feed", screening(data?.screening_groups || [])) +
      panel("Shadow P&L", '<p class="liq-note">Cumulative simulated net · retained ledger window · USD</p>' +
        chart(data?.pnl || [], data?.totals || {}, data?.screening_totals) + capture(data?.capture)) + '</div>' +
      panel("Would-take trades", trades(opportunities, data?.screening_totals));
  }

  const shell = () => '<div class="liq-desk"><header class="liq-hero"><div class="liq-hero-content">' +
    '<p class="liq-kicker">LIQUIDATION &amp; ORACLE DESK</p><h1>Liquidation engine</h1>' +
    '<p>Watch lending markets move from borrower screening to simulated liquidation, including Chainlink oracle auctions.</p>' +
    '<span class="liq-badge">SHADOW · NOT LIVE · NO FUNDS</span></div></header>' +
    '<div id="liq-live">' + live(null, false) + '</div>' + explainer() + '</div>';

  // Filter chips and burst drawers keep their state across the five-second refresh.
  function rerender() {
    const panel_ = document.getElementById("liq-live");
    if (!panel_ || !state.last) return;
    const feed = panel_.querySelector(".liq-feed"), offset = feed?.scrollTop || 0;
    const html = live(...state.last);
    panel_.innerHTML = html;
    panel_.liquidationHtml = html;
    const next = panel_.querySelector(".liq-feed");
    if (next && offset) next.scrollTop = offset;
  }
  if (typeof document !== "undefined" && document.addEventListener) {
    document.addEventListener("click", (event) => {
      const chip = event.target?.closest?.("[data-liq-filter]");
      if (!chip) return;
      state.filter = chip.getAttribute("data-liq-filter");
      const feed = document.querySelector("#liq-live .liq-feed");
      if (feed) feed.scrollTop = 0;
      rerender();
    });
    document.addEventListener("toggle", (event) => {
      const drawer = event.target;
      const key = drawer?.matches?.("details[data-liq-key]") ? drawer.getAttribute("data-liq-key") : null;
      if (!key) return;
      if (drawer.open) state.open.add(key); else state.open.delete(key);
    }, true);
  }

  return { shell, renderFeed: live, path: "/api/live/liquidation_shadow" };
})();
