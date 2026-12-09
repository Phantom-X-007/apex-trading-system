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
  const shown = (value) => value == null ? "—" : esc(value);
  const count = (value) => value == null ? "—" : esc(integer.format(value));
  const usd = (value) => value == null ? "—" : "$" + esc(value);
  const location = (row) => esc(chains[row.chain] || row.chain);
  const bot = (row) => esc(names[row.bot] || row.bot);
  const block = (row) => row.block == null ? "—" : esc(integer.format(BigInt(row.block)));
  const empty = (title, text) => '<div class="liq-empty"><i aria-hidden="true"></i><strong>' +
    title + '</strong><p>' + text + '</p></div>';
  const facts = (pairs) => '<dl class="liq-facts">' + pairs.map(([key, value]) =>
    '<div><dt>' + key + '</dt><dd>' + value + '</dd></div>').join("") + '</dl>';

  function screening(rows) {
    if (!rows.length) return empty("Waiting for a shadow capture",
      "Completed scans, auction hints and named refusals will stream here as the adapter imports them.");
    return '<ol class="liq-feed" aria-label="Latest screening events">' + rows.map((row) => {
      const event = { scan: "Scan", hint: "Oracle hint", auction: "Auction received", refusal: "Refused" }[row.event] || "Scan";
      const refusals = (row.refusals || []).map((code) => '<code>' + esc(code) + '</code>').join("");
      const agreement = row.agreement === true ? count(row.providers) + " agreed" :
        row.agreement === false ? "Disagreed" : count(row.providers);
      const checks = row.event === "auction" || row.event === "hint" ?
        [[row.chain === "solana" ? "Slot" : "Block", block(row)], ["Latency", row.latency_ms == null ? "—" : shown(row.latency_ms) + " ms"]] :
        [[row.chain === "solana" ? "Slot" : "Block", block(row)], ["Scanned", count(row.scanned)],
         ["Unreadable", count(row.unreadable)], ["Liquidatable", count(row.liquidatable)], ["Providers", agreement],
         ["Latency", row.latency_ms == null ? "—" : shown(row.latency_ms) + " ms"]];
      return '<li><div class="liq-row-head"><strong>' + bot(row) + '</strong><span>' + location(row) +
        '</span><b>' + event + '</b><time>' + utc.format(row.at_ms) + ' UTC</time></div>' +
        facts(checks) + (refusals ? '<div class="liq-refusals">' + refusals + '</div>' : "") + '</li>';
    }).join("") + '</ol>';
  }

  function trades(rows) {
    if (!rows.length) return empty("No would-take trades recorded",
      "When a shadow simulation records a would-take trade, its repay amount, costs, bid and simulated net will appear here.");
    return '<ol class="liq-trades">' + rows.map((row) => {
      const outcome = row.outcome;
      const verdict = !outcome ? "Awaiting outcome" : {
        observed: "Liquidation observed", would_win: "Would have won", would_lose: "Would have lost",
      }[outcome.verdict];
      return '<li><div class="liq-row-head"><strong>' + bot(row) + '</strong><span>' + location(row) +
        '</span><time>' + utc.format(row.at_ms) + ' UTC</time></div><div class="liq-trade-pair"><b>' +
        shown(row.debt) + ' → ' + shown(row.collateral) + '</b><strong>' + usd(row.net_usd) + '</strong></div>' +
        facts([["Borrower", shown(row.borrower)], [row.chain === "solana" ? "Slot" : "Block", block(row)],
          ["Repay", shown(row.repay) + (row.repay_unit === "raw" ? " raw units" : "")],
          ["Gross", usd(row.gross_usd)], ["Gas", row.gas_usd == null && row.gas_units != null ?
            count(BigInt(row.gas_units)) + " gas units" : usd(row.gas_usd)],
          ["Bid assumption", usd(row.bid_usd)], ["Simulation agreement", row.simulation_agreement === true ? "Agreed" : "—"],
          ["Outcome", verdict], ["Liquidator", shown(outcome?.liquidator)], ["Outcome block / slot", outcome ? block(outcome) : "—"]]) + '</li>';
    }).join("") + '</ol>';
  }

  function chart(points, totals) {
    if (!points.length) return empty("Awaiting simulated P&L",
      "The chart and per-bot totals will populate when the ledger records its first simulated net result.");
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
      '<div class="liq-live-grid">' +
      panel("Screening feed", screening(scans)) +
      panel("Shadow P&L", '<p class="liq-note">Cumulative simulated net · retained ledger window · USD</p>' +
        chart(data?.pnl || [], data?.totals || {}) + capture(data?.capture)) + '</div>' +
      panel("Would-take trades", trades(opportunities));
  }

  const shell = () => '<div class="liq-desk"><header class="liq-hero"><div class="liq-hero-content">' +
    '<p class="liq-kicker">LIQUIDATION &amp; ORACLE DESK</p><h1>Liquidation engine</h1>' +
    '<p>Watch lending markets move from borrower screening to simulated liquidation, including Chainlink oracle auctions.</p>' +
    '<span class="liq-badge">SHADOW · NOT LIVE · NO FUNDS</span></div></header>' +
    '<div id="liq-live">' + live(null, false) + '</div>' + explainer() + '</div>';

  return { shell, renderFeed: live, path: "/api/live/liquidation_shadow" };
})();
