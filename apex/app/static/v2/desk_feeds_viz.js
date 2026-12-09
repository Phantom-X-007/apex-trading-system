/* APEX Control Center v26.10.1 · Wave 62 A17 — Liquidation & rate desks (window.ApexDeskFeeds). Read-only.

   Renders the five Lane B read-only status feeds (#543, the #530 envelope) as one panel group on Risk › Desks:
     O4 manipulation radar   GET /api/desk/o4_alert
     O2 liquidation map      GET /api/desk/o2_liq_map_engine
     O1 shadow log           GET /api/desk/o1_liquidation_shadow
     O3 oracle lag           GET /api/desk/o3_oracle_lag
     R1 rate map + R2 book   GET /api/desk/r1_rate_map (R2 is its own block inside that answer)

   Strict invariants:
     - Pure: it is handed what app.js already read ({body, at, err, errAt} per feed) and returns escaped HTML. It never fetches,
       posts, stores or arms anything, and it draws no button, input or form.
     - Fail closed: only an envelope with status OK and reason OK, for the feed it names, that is still inside its own stale_after_s
       (counting the time since the browser read it), is drawn green. Everything else reads UNKNOWN, NO FEED, NOT PERMITTED or
       READING with its reason and age, never green, and an UNKNOWN answer's figures are never drawn.
     - Viewer isolation: on a view-only link owner_detail is ignored even if an answer carried it (the server drops it already).
     - Every dynamic string goes through esc(). CSP 'self': no inline handler, no eval, no remote URL. Works in a Node VM. */
(function (root) {
  "use strict";

  const VERSION = "26.10.1";
  const FEEDS = Object.freeze([
    Object.freeze({ key: "o4_alert", path: "/api/desk/o4_alert" }),
    Object.freeze({ key: "o2_liq_map_engine", path: "/api/desk/o2_liq_map_engine" }),
    Object.freeze({ key: "o1_liquidation_shadow", path: "/api/desk/o1_liquidation_shadow" }),
    Object.freeze({ key: "o3_oracle_lag", path: "/api/desk/o3_oracle_lag" }),
    Object.freeze({ key: "r1_rate_map", path: "/api/desk/r1_rate_map" }),
  ]);
  const R2_NO_VERDICT = "UNREGISTERED_NO_VERDICT";
  const MAX_TABLE_ROWS = 20;

  // Plain words for the reasons the readers answer with; the raw code is always shown next to them.
  const REASON_TEXT = Object.freeze({
    MISSING: "the writer has not produced this file yet",
    STALE: "the newest file is older than its stale limit",
    STALE_IN_BROWSER: "the last good read has aged past its stale limit in this browser",
    FUTURE_TIMESTAMP: "the file is dated in the future",
    NO_TIMESTAMP: "the file carries no timestamp",
    CORRUPT: "the file could not be parsed",
    TOO_LARGE: "the file is over the 1 MiB read cap",
    NOT_REGULAR: "the source is not a regular file",
    SHAPE_INVALID: "the file has an unexpected shape",
    NOT_ARMED_LIVE_WRITER: "the gate-path file was not written in ARMED_LIVE mode",
    GATE_PATH_ENV_NOT_SET_IN_APP: "the gate path is not set in the app's environment",
    ARMED_WRITER_GATE_PATH_NOT_VISIBLE_IN_APP: "the writer reports it is armed, but the gate file is not visible to the app",
    REGISTRATION_STATE_UNRECOGNISED: "the report claims a registration state or verdict that is not recognised",
    VERDICT_CLAIM_REFUSED: "the answer claims a verdict before registration, so it is not shown",
    WRONG_FEED: "the answer names a different feed",
    MALFORMED_ANSWER: "the answer is not a status envelope",
  });

  /* ------------------------------------------------------------------ helpers */
  function esc(v) {
    return String(v === null || v === undefined ? "" : v)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }
  const isObj = (v) => !!v && typeof v === "object" && !Array.isArray(v);
  const isNum = (v) => typeof v === "number" && isFinite(v);
  const str = (v, n) => (v === null || v === undefined || typeof v === "object" ? "" : String(v).slice(0, n || 120));
  const tone = (t) => (t === "ok" || t === "warn" || t === "bad" || t === "info" ? t : "");
  function fmtAge(s) {
    if (!isNum(s)) return "age unknown";
    const a = Math.abs(s), sign = s < 0 ? "in " : "";
    const t = a < 90 ? Math.round(a) + " s" : a < 5400 ? (a / 60).toFixed(1) + " min" : a < 172800 ? (a / 3600).toFixed(1) + " h" : (a / 86400).toFixed(1) + " d";
    return s < 0 ? sign + t : t + " old";
  }
  function fmtNum(v, dp) {
    if (isNum(v)) return dp === undefined ? String(v) : v.toFixed(dp);
    const s = str(v, 40);
    return s && /^-?\d+(\.\d+)?(e-?\d+)?$/i.test(s) ? s : (s || "—");
  }
  function fmtPct(v) { const s = fmtNum(v); return s === "—" ? s : s + "%"; }
  function fmtUsd(v) {
    const s = str(v, 40);
    if (!s || !/^-?\d+(\.\d+)?$/.test(s)) return isNum(v) ? "$" + v.toLocaleString("en-US") : "—";
    const n = Number(s);
    return (n < 0 ? "−$" : "$") + Math.abs(n).toLocaleString("en-US", { maximumFractionDigits: 2 });
  }
  function reasonLine(code) {
    const c = str(code, 160) || "NO_REASON";
    const t = REASON_TEXT[c] || REASON_TEXT[c.split(":")[0]] || (/^SEAL_/.test(c) ? "the file's seal or schema did not verify" : "");
    return t ? c + " — " + t : c;
  }
  function errKind(msg, status) {
    if (status === 401 || status === 403) return "FORBIDDEN";
    const m = String(msg || "");
    if (/\bHTTP 40[13]\b|view-only|licen[cs]e|restricted|forbidden|not permitted/i.test(m)) return "FORBIDDEN";
    return "NO_FEED";
  }

  /* ------------------------------------------------------------------ feed state: the one place that may say OK */
  // src: { body, at, err, errAt, status } as app.js holds it (M(path)), or undefined before the first read.
  function feedState(key, src, now) {
    const t = isNum(now) ? now : Date.now();
    const s = isObj(src) ? src : {};
    const has = s.body !== undefined && s.body !== null;
    const lastFailed = !!s.err && (!has || !isNum(s.at) || (isNum(s.errAt) && s.errAt >= s.at));
    if (lastFailed) {
      const kind = errKind(s.err, s.status);
      return { state: kind, label: kind === "FORBIDDEN" ? "NOT PERMITTED" : "NO FEED", tone: "bad", reason: str(s.err, 160) || "read failed",
        age_s: null, stale_after_s: null, source: "", body: null };
    }
    if (!has) return { state: "READING", label: "READING", tone: "warn", reason: "first read in progress", age_s: null, stale_after_s: null, source: "", body: null };
    const b = s.body;
    if (!isObj(b) || (b.status !== "OK" && b.status !== "UNKNOWN")) {
      return { state: "NO_FEED", label: "NO FEED", tone: "bad", reason: "MALFORMED_ANSWER", age_s: null, stale_after_s: null, source: "", body: null };
    }
    if (b.feed !== undefined && b.feed !== key) {
      return { state: "NO_FEED", label: "NO FEED", tone: "bad", reason: "WRONG_FEED", age_s: null, stale_after_s: null, source: str(b.source, 80), body: null };
    }
    const sinceRead = isNum(s.at) ? Math.max(0, (t - s.at) / 1000) : 0;
    const age = isNum(b.age_s) ? b.age_s + sinceRead : null;
    const stale = isNum(b.stale_after_s) ? b.stale_after_s : null;
    const base = { age_s: age, stale_after_s: stale, source: str(b.source, 80), body: b };
    if (b.status === "OK" && b.reason === "OK" && age !== null && stale !== null && age <= stale) {
      return Object.assign({ state: "OK", label: "OK", tone: "ok", reason: "OK" }, base);
    }
    const reason = b.status === "OK" ? (age === null ? "NO_TIMESTAMP" : "STALE_IN_BROWSER") : (str(b.reason, 160) || "NO_REASON");
    // An UNKNOWN answer is never drawn from: keep the envelope fields that explain it, and drop the body for the OK-only figures.
    return Object.assign({ state: "UNKNOWN", label: "UNKNOWN", tone: "bad", reason: reason }, base, { body: null, envelope: b });
  }

  /* ------------------------------------------------------------------ small HTML builders */
  const pill = (text, t, attr) => '<span class="pill ' + tone(t) + '"' + (attr ? " " + attr : "") + ">" + esc(text) + "</span>";
  const flag = (text, t) => '<span class="dsk-flag' + (tone(t) ? " dsk-t-" + tone(t) : "") + '">' + esc(text) + "</span>";
  function rows(list) {
    const r = list.filter(Boolean);
    if (!r.length) return "";
    return '<dl class="dsk-rows">' + r.map((x) => '<div class="dsk-row"><dt>' + esc(x[0]) + '</dt><dd class="mono' + (tone(x[2]) ? " dsk-t-" + tone(x[2]) : "") + '">' +
      esc(x[1]) + "</dd></div>").join("") + "</dl>";
  }
  function table(cols, data, more) {
    if (!data.length) return "";
    const head = "<tr>" + cols.map((c) => "<th" + (c.n ? ' class="num"' : "") + ' scope="col">' + esc(c.h) + "</th>").join("") + "</tr>";
    const body = data.map((d) => "<tr>" + cols.map((c) => "<td" + (c.n ? ' class="num mono"' : "") + ">" + c.f(d) + "</td>").join("") + "</tr>").join("");
    return '<div class="dsk-tbl-wrap"><table class="dsk-tbl"><thead>' + head + "</thead><tbody>" + body + "</tbody></table></div>" +
      (more > 0 ? '<p class="dsk-note small muted">+' + esc(more) + " more not shown</p>" : "");
  }
  const flags = (list) => (list.length ? '<div class="dsk-flags">' + list.join("") + "</div>" : "");
  const note = (text, attr) => '<p class="dsk-note small muted"' + (attr ? " " + attr : "") + ">" + esc(text) + "</p>";
  const ownerBlock = (title, inner) => (inner ? '<div class="dsk-owner" data-desk-owner-detail="1"><div class="dsk-owner-h">' + esc(title) + "</div>" + inner + "</div>" : "");
  function healthRows(fs) {
    return rows([
      ["Status", fs.label, fs.tone],
      fs.state === "OK" ? null : ["Reason", reasonLine(fs.reason), "bad"],
      fs.state === "READING" || fs.state === "NO_FEED" || fs.state === "FORBIDDEN" ? null : ["Age", fmtAge(fs.age_s) + (isNum(fs.stale_after_s) ? " · stale after " + fmtAge(fs.stale_after_s).replace(" old", "") : ""), ""],
    ]);
  }

  /* ------------------------------------------------------------------ cards: each returns { id, code, title, fs, html, alert } */
  function o4Card(fs, ownerD) {
    const env = fs.body || fs.envelope || {};
    const mode = env.mode === "ARMED_LIVE" || env.mode === "SHADOW" ? env.mode : null;
    const posture = [pill(mode ? "MODE " + mode : "MODE UNKNOWN", mode === "ARMED_LIVE" ? "warn" : (mode ? "info" : "warn"), 'data-desk-o4-mode="' + esc(mode || "UNKNOWN") + '"'),
      pill(env.armed === true ? "ARMED · OBSERVED" : "ARMED NOT OBSERVED", env.armed === true ? "warn" : "", 'data-desk-o4-armed="' + (env.armed === true ? "true" : "unknown") + '"')];
    const fileRow = (label, f) => {
      if (!isObj(f)) return [label, "not reported", "warn"];
      const ok = f.status === "OK" && f.reason === "OK";
      return [label, (ok ? "OK" : "UNKNOWN · " + (str(f.reason, 80) || "NO_REASON")) + " · " + fmtAge(f.age_s), ok ? "" : "warn"];
    };
    const lp = isObj(env.last_poll) ? env.last_poll : null;
    const fileHealth = fs.state === "OK" || fs.state === "UNKNOWN" ? rows([
      fileRow("Shadow file", env.shadow),
      fileRow("Gate (live) file", env.live),
      lp ? ["Last poll", (str(lp.status, 32) || "—") + " · " + (str(lp.at_utc, 32) || "time unknown") + (isNum(lp.errors) && lp.errors ? " · " + lp.errors + " errors" : ""), isNum(lp.errors) && lp.errors ? "warn" : ""] : null,
      ["Blocks", "Opening orders only; reductions are never blocked", ""],
    ]) : "";
    let alert = "";
    if (fs.state !== "OK") {
      alert = '<div class="dsk-alert" data-desk-o4-alert="1"><span><b>O4 manipulation alert ' + esc(fs.label) + "</b> · " + esc(reasonLine(fs.reason)) +
        (fs.state === "UNKNOWN" ? " · " + esc(fmtAge(fs.age_s)) : "") + "</span>" +
        '<span class="dsk-alert-why">When the order gate reads this alert, a stale or missing alert blocks every opening order (risk reductions still pass). Treat the veto list as unknown until this reads OK.</span></div>';
    }
    let body = "";
    if (fs.state === "OK") {
      const b = fs.body, vetoed = Array.isArray(b.vetoed_tokens) ? b.vetoed_tokens : [], reasons = isObj(b.veto_reasons) ? b.veto_reasons : {};
      const watch = Array.isArray(b.watch) ? b.watch : [];
      body += rows([["Evaluated", str(b.evaluated_at_utc, 32) || "time unknown", ""], ["Input age", fmtAge(b.input_age_s), ""],
        ["Vetoed coins", String(vetoed.length), vetoed.length ? "warn" : ""], ["Watched coins", String(watch.length), ""]]);
      body += vetoed.length
        ? table([{ h: "Vetoed", f: (c) => "<b>" + esc(str(c, 24)) + "</b>" }, { h: "Reasons", f: (c) => esc((Array.isArray(reasons[c]) ? reasons[c] : []).map((r) => str(r, 48)).join(", ") || "—") }],
          vetoed.slice(0, MAX_TABLE_ROWS), vetoed.length - MAX_TABLE_ROWS)
        : note("No coin is vetoed in this fresh alert.", 'data-desk-o4-clear="1"');
      if (watch.length) body += flags(watch.slice(0, 24).map((c) => flag("WATCH " + str(c, 24), "info")));
    }
    let owner = "";
    if (ownerD) {
      const e = isObj(ownerD.env) ? ownerD.env : null, errs = Array.isArray(ownerD.last_poll_errors) ? ownerD.last_poll_errors : [];
      const coins = isObj(ownerD.coins) ? Object.keys(ownerD.coins).length : null;
      owner = ownerBlock("Owner detail", rows([
        e ? ["Arm env (this app)", e.arm_env_present === true ? "present" : "absent", ""] : null,
        e ? ["Gate path env (this app)", e.gate_path_env_present === true ? "present" : "absent", ""] : null,
        isNum(coins) ? ["Coins evaluated", String(coins), ""] : null,
        errs.length ? ["Last poll errors", errs.slice(0, 6).map((x) => (str(x && x.code, 48) || "?") + "@" + (str(x && x.source, 48) || "?")).join(", "), "warn"] : null,
      ]) + (e && e.env_scope ? note("Env scope: " + str(e.env_scope, 160)) : ""));
    }
    return { id: "o4", code: "O4", title: "Manipulation radar", fs, alert, html: alert + flags(posture) + fileHealth + body + owner };
  }

  function clusterText(c, ownerC) {
    if (!isObj(c)) return "—";
    let t = fmtPct(c.distance_pct);
    if (isObj(ownerC) && ownerC.total_notional_usd !== undefined) t += " · " + fmtUsd(ownerC.total_notional_usd);
    return t;
  }
  function o2Card(fs, ownerD) {
    let html = healthRows(fs);
    if (fs.state === "OK") {
      const b = fs.body, coins = isObj(b.coins) ? b.coins : {}, oc = ownerD && isObj(ownerD.coins) ? ownerD.coins : {};
      const counts = isObj(b.status_counts) ? b.status_counts : {}, nonFlat = Array.isArray(b.non_flat_coins) ? b.non_flat_coins : [];
      html += rows([["Snapshot", (str(b.snapshot, 64) || "—") + " · " + (str(b.snapshot_at_utc, 32) || "time unknown"), ""], ["Non-flat coins", String(nonFlat.length), nonFlat.length ? "info" : ""]]);
      html += flags(Object.keys(counts).sort().map((k) => flag(str(k, 40) + " ×" + fmtNum(counts[k]), k === "OK" ? "" : "warn")));
      const names = Object.keys(coins).sort((a, z) => {
        const ra = coins[a] && coins[a].status === "OK" ? (nonFlat.indexOf(a) >= 0 ? 0 : 1) : 2, rz = coins[z] && coins[z].status === "OK" ? (nonFlat.indexOf(z) >= 0 ? 0 : 1) : 2;
        return ra - rz || (a < z ? -1 : a > z ? 1 : 0);
      });
      const act = (v) => { const s = str(v, 40); return s ? (s === "FLAT" ? '<span class="muted">FLAT</span>' : '<span class="dsk-t-info">' + esc(s) + "</span>") : "—"; };
      html += names.length ? table([
        { h: "Coin", f: (c) => "<b>" + esc(str(c, 24)) + "</b>" },
        { h: "Status", f: (c) => { const st = str(coins[c] && coins[c].status, 80) || "UNKNOWN"; return st === "OK" ? "OK" : '<span class="dsk-t-warn">' + esc(st) + "</span>"; } },
        { h: "Magnet", f: (c) => (coins[c] && coins[c].status === "OK" ? act(coins[c].magnet_action) : "—") },
        { h: "Ride chain", f: (c) => (coins[c] && coins[c].status === "OK" ? act(coins[c].ride_chain_action) : "—") },
        { h: "O4 veto", f: (c) => (coins[c] && coins[c].status === "OK" ? (coins[c].o4_self_defence_veto === true ? '<span class="dsk-t-warn">VETO</span>' : "no") : "—") },
        { h: "Nearest long", n: 1, f: (c) => (coins[c] && coins[c].status === "OK" ? esc(clusterText(coins[c].nearest_dense_long, oc[c] && oc[c].nearest_dense_long)) : "—") },
        { h: "Nearest short", n: 1, f: (c) => (coins[c] && coins[c].status === "OK" ? esc(clusterText(coins[c].nearest_dense_short, oc[c] && oc[c].nearest_dense_short)) : "—") },
      ], names.slice(0, MAX_TABLE_ROWS), names.length - MAX_TABLE_ROWS) : note("The snapshot lists no coin.");
      html += note("Paper evidence only: no order path reads this map." + (ownerD ? " Nearest-cluster cells add the cluster notional (owner only)." : ""));
    }
    return { id: "o2", code: "O2", title: "Liquidation map", fs, html, wide: true };
  }

  const LAT_TONE = { MEASURED: "info", ASSUMED: "warn", MIXED: "warn" };
  function latFlags(lat) {
    if (!isObj(lat)) return [];
    return Object.keys(lat).sort().map((k) => flag(str(k, 32) + " " + (str(lat[k], 16) || "?"), LAT_TONE[lat[k]] || "warn"));
  }
  function o1Card(fs, ownerD) {
    let html = healthRows(fs);
    if (fs.state === "OK") {
      const b = fs.body, w = isObj(b.week) ? b.week : {}, days = Array.isArray(b.days) ? b.days : [];
      const money = ownerD && isObj(ownerD.days) ? ownerD.days : null;
      html += rows([["Generated", str(b.generated_at_utc, 32) || "time unknown", ""], ["Events logged", fmtNum(b.events_logged), ""],
        ["Tampered rows ignored", fmtNum(b.tampered_rows_ignored), isNum(b.tampered_rows_ignored) && b.tampered_rows_ignored > 0 ? "warn" : ""],
        ["7 days", fmtNum(w.events) + " events · " + fmtNum(w.won_events) + " won · " + (w.week_complete === true ? "complete" : "incomplete (" + (Array.isArray(w.days) ? w.days.length : 0) + " d)"), w.week_complete === true ? "" : "warn"],
        ownerD && ownerD.week_won_net_bonus_usd !== undefined ? ["7-day won net bonus (paper, owner)", fmtUsd(ownerD.week_won_net_bonus_usd), ""] : null]);
      const lf = latFlags(b.latency_labels);
      html += lf.length ? '<div class="dsk-sub">Latency inputs</div>' + flags(lf) : "";
      const cols = [
        { h: "UTC day", f: (d) => esc(str(d.utc_day, 10)) },
        { h: "Events", n: 1, f: (d) => esc(fmtNum(d.events)) },
        { h: "Won", n: 1, f: (d) => esc(fmtNum(d.won_events)) },
        { h: "Lost", n: 1, f: (d) => esc(isNum(d.events) && isNum(d.won_events) ? String(d.events - d.won_events) : "—") },
        { h: "Latency", f: (d) => (isObj(d.latency) ? Object.keys(d.latency).sort().map((k) => '<span class="' + (d.latency[k] === "MEASURED" ? "dsk-t-info" : "dsk-t-warn") + '">' + esc(str(k, 32) + " " + str(d.latency[k], 16)) + "</span>").join("<br>") : "—") || "—" },
      ];
      if (money) cols.push({ h: "Net bonus (paper)", n: 1, f: (d) => esc(fmtUsd(money[d.utc_day] && money[d.utc_day].net_bonus_usd)) });
      html += days.length ? table(cols, days.slice(0, 14)) : note("No day is summarised yet.");
      html += note("Won/lost is the shadow landing verdict, not a live fill. MEASURED latency inputs came from timestamps; ASSUMED ones are configured guesses.");
    }
    return { id: "o1", code: "O1", title: "Liquidation shadow log", fs, html };
  }

  function o3Card(fs, ownerD) {
    const env = fs.body || fs.envelope || {};
    const lp = isObj(env.last_poll) ? env.last_poll : null;
    let html = healthRows(fs) + (lp && fs.state !== "OK" ? rows([["Last poll (information only)", (str(lp.status, 32) || "—") + " · " + (str(lp.at_utc, 32) || "time unknown"), "warn"]]) : "");
    if (fs.state === "OK") {
      const b = fs.body, pf = isObj(b.per_feed) ? b.per_feed : {}, h = isObj(b.history) ? b.history : {}, l = isObj(b.latest_poll) ? b.latest_poll : {};
      const meta = {};
      (Array.isArray(b.feeds) ? b.feeds : []).forEach((f) => { if (isObj(f) && f.feed_key) meta[f.feed_key] = f; });
      html += rows([["Recorded", str(b.recorded_at_utc, 32) || "time unknown", ""], ["Poll status", str(b.poll_status, 32) || "—", ""],
        lp ? ["Last poll", (str(lp.status, 32) || "—") + " · " + (str(lp.at_utc, 32) || "time unknown"), ""] : null,
        ["Latest poll", fmtNum(l.total_observations) + " observations · " + fmtNum(l.actionable_count) + " actionable · " + (str(l.data_verdict, 32) || "no data verdict"), ""],
        ["History", fmtNum(h.rows_verified) + "/" + fmtNum(h.rows_read) + " rows verified · " + fmtNum(h.observations_scored) + " scored", isNum(h.rows_failed_verification) && h.rows_failed_verification > 0 ? "warn" : ""],
        isNum(b.errors) && b.errors > 0 ? ["Errors", String(b.errors), "warn"] : null]);
      const keys = Object.keys(pf).sort();
      const clock = (v) => { const c = str(v.lag_clock, 48), x = str(v.cross_clock, 48); return [c ? "lag " + c : "", x ? "cross " + x : ""].filter(Boolean).join(" · ") || "clock unlabelled"; };
      html += keys.length ? table([
        { h: "Feed", f: (k) => "<b>" + esc(str(k, 64)) + "</b>" + (meta[k] ? '<br><span class="muted">' + esc([str(meta[k].asset, 16), str(meta[k].chain, 32), str(meta[k].feed_kind, 32)].filter(Boolean).join(" · ")) + "</span>" : "") },
        { h: "Rows", n: 1, f: (k) => esc(fmtNum(pf[k].rows)) },
        { h: "p50 ms", n: 1, f: (k) => esc(fmtNum(pf[k].lag_ms_p50)) },
        { h: "p90 ms", n: 1, f: (k) => esc(fmtNum(pf[k].lag_ms_p90)) },
        { h: "p99 ms", n: 1, f: (k) => esc(fmtNum(pf[k].lag_ms_p99)) },
        { h: "Clock", f: (k) => '<span class="dsk-t-info">' + esc(clock(pf[k])) + "</span>" },
      ], keys.slice(0, MAX_TABLE_ROWS), keys.length - MAX_TABLE_ROWS) : note("No feed has a scored lag yet.");
      html += note("Lag is oracle update vs CEX print; each row names the clocks it compares. Paper shadow only.");
      if (ownerD) {
        const errs = Array.isArray(ownerD.errors) ? ownerD.errors : [];
        html += ownerBlock("Owner detail", errs.length ? rows([["Errors", errs.slice(0, 6).map((x) => (str(x && x.code, 48) || "?") + "@" + (str(x && x.source, 48) || "?")).join(", "), "warn"]]) : "");
      }
    }
    return { id: "o3", code: "O3", title: "Oracle lag", fs, html, wide: true };
  }

  function rateText(r, aprKey) {
    if (!isObj(r)) return "—";
    return [str(r.venue, 24), str(r.instrument, 48), str(r.tenor_label, 24)].filter(Boolean).join(" ") + " · " + fmtPct(r[aprKey]);
  }
  function ladder(list, aprKey) {
    const l = Array.isArray(list) ? list.filter(isObj) : [];
    return table([{ h: "Venue", f: (r) => esc(str(r.venue, 24)) }, { h: "Instrument", f: (r) => esc(str(r.instrument, 48) + (r.tenor_label ? " " + str(r.tenor_label, 24) : "")) },
      { h: "APR", n: 1, f: (r) => esc(fmtPct(r[aprKey])) }, { h: "Liquidity", n: 1, f: (r) => esc(fmtUsd(r.available_liquidity_usd)) }], l.slice(0, 10));
  }
  function r1Card(fs, ownerD) {
    let html = healthRows(fs);
    if (fs.state === "OK") {
      const b = fs.body, c = isObj(b.counts) ? b.counts : {}, v = isObj(b.quotes_by_venue) ? b.quotes_by_venue : {};
      html += rows([["As of", str(b.as_of_utc, 32) || "time unknown", ""],
        ["Rates · boxes · rejected", fmtNum(c.valid_rate_count) + " · " + fmtNum(c.valid_box_count) + " · " + fmtNum(c.rejected_count), isNum(c.rejected_count) && c.rejected_count > 0 ? "warn" : ""],
        ["Cheapest borrow", rateText(b.cheapest_borrow, "effective_borrow_apr_pct"), ""],
        ["Highest carry / lend", rateText(b.highest_carry_or_lend, "effective_lend_carry_apr_pct"), ""],
        ["Headline net spread", fmtPct(b.headline_net_spread_pct), ""],
        ["OKX funding quotes", fmtNum(b.okx_funding_quotes), ""]]);
      html += flags(Object.keys(v).sort().map((k) => flag(str(k, 24) + " ×" + fmtNum(v[k]), "")));
      if (ownerD) {
        const bl = ladder(ownerD.borrow_ladder, "effective_borrow_apr_pct"), ll = ladder(ownerD.lend_carry_ladder, "effective_lend_carry_apr_pct");
        const sg = isObj(ownerD.stress_gate) ? ownerD.stress_gate : {};
        html += ownerBlock("Owner detail", (bl ? '<div class="dsk-sub">Borrow ladder</div>' + bl : "") + (ll ? '<div class="dsk-sub">Lend / carry ladder</div>' + ll : "") +
          rows(Object.keys(sg).slice(0, 8).map((k) => ["Stress gate · " + str(k, 48), str(sg[k], 80) || String(sg[k]), ""])));
      }
    }
    return { id: "r1", code: "R1", title: "USD rate map", fs, html };
  }

  function r2Card(r1fs, r1src, ownerD, now) {
    let fs;
    const env = r1fs.body || r1fs.envelope;
    const blk = isObj(env) && isObj(env.r2) ? env.r2 : null;
    if (r1fs.state === "NO_FEED" || r1fs.state === "FORBIDDEN" || r1fs.state === "READING") fs = Object.assign({}, r1fs);
    else if (!blk) fs = { state: "UNKNOWN", label: "UNKNOWN", tone: "bad", reason: "SHAPE_INVALID", age_s: null, stale_after_s: null, body: null };
    else if (blk.verdict !== R2_NO_VERDICT) fs = { state: "UNKNOWN", label: "UNKNOWN", tone: "bad", reason: "VERDICT_CLAIM_REFUSED", age_s: null, stale_after_s: null, body: null };
    else {
      const sinceRead = isObj(r1src) && isNum(r1src.at) ? Math.max(0, ((isNum(now) ? now : Date.now()) - r1src.at) / 1000) : 0;
      const age = isNum(blk.age_s) ? blk.age_s + sinceRead : null, stale = isNum(blk.stale_after_s) ? blk.stale_after_s : null;
      const ok = blk.status === "OK" && blk.reason === "OK" && age !== null && stale !== null && age <= stale;
      fs = ok ? { state: "OK", label: "OK", tone: "ok", reason: "OK", age_s: age, stale_after_s: stale, body: blk }
        : { state: "UNKNOWN", label: "UNKNOWN", tone: "bad", reason: blk.status === "OK" ? "STALE_IN_BROWSER" : (str(blk.reason, 160) || "NO_REASON"), age_s: age, stale_after_s: stale, body: null };
    }
    let html = '<div class="dsk-verdict" data-desk-r2-verdict="none">' + pill("NO VERDICT", "warn") +
      " <span>No verdict until the R2 trial is registered in docs/HL_EDGE.md. Figures are paper telemetry.</span></div>" + healthRows(fs);
    if (fs.state === "OK") {
      const b = fs.body, d = isObj(b.dropped_records) ? b.dropped_records : {};
      html += rows([["Registration", str(b.registration_status, 48) || "—", "warn"], ["Snapshots", fmtNum(b.snapshots), ""],
        ["Window", (str(b.first_as_of_utc, 32) || "?") + " → " + (str(b.last_as_of_utc, 32) || "?"), ""],
        ["Variants", (Array.isArray(b.variants) ? b.variants.map((x) => str(x, 32)).join(", ") : "") || "—", ""]]);
      html += flags(Object.keys(d).sort().filter((k) => isNum(d[k]) && d[k] > 0).map((k) => flag("DROPPED " + str(k, 32) + " ×" + d[k], "warn")));
      if (ownerD && isObj(ownerD.r2) && isObj(ownerD.r2.variants)) {
        const vs = ownerD.r2.variants, names = Object.keys(vs).sort();
        html += ownerBlock("Owner detail · paper, not a verdict", names.length ? table([{ h: "Variant", f: (n) => esc(str(n, 32)) },
          { h: "Total P&L (paper)", n: 1, f: (n) => esc(fmtUsd(vs[n] && vs[n].total_pnl_usd)) }], names.slice(0, 8)) : "");
      }
    }
    return { id: "r2", code: "R2", title: "Rates paper book", fs, html };
  }

  /* ------------------------------------------------------------------ model + render */
  function normalizeDeskFeeds(sources, opts) {
    const o = isObj(opts) ? opts : {}, src = isObj(sources) ? sources : {};
    const viewer = o.viewer === true, now = isNum(o.now) ? o.now : Date.now();
    const st = {};
    FEEDS.forEach((f) => { st[f.key] = feedState(f.key, src[f.key], now); });
    // owner_detail is read only on an owner link, and only from an envelope that named its own feed (body when OK, envelope when UNKNOWN).
    const od = (k) => { const e = st[k].body || st[k].envelope; return viewer || !isObj(e) || !isObj(e.owner_detail) ? null : e.owner_detail; };
    const cards = [
      o4Card(st.o4_alert, od("o4_alert")),
      o1Card(st.o1_liquidation_shadow, od("o1_liquidation_shadow")),
      o2Card(st.o2_liq_map_engine, od("o2_liq_map_engine")),
      o3Card(st.o3_oracle_lag, od("o3_oracle_lag")),
      r1Card(st.r1_rate_map, od("r1_rate_map")),
      r2Card(st.r1_rate_map, src.r1_rate_map, od("r1_rate_map"), now),
    ];
    const tally = { OK: 0, UNKNOWN: 0, NO_FEED: 0, FORBIDDEN: 0, READING: 0 };
    cards.forEach((c) => { tally[c.fs.state] = (tally[c.fs.state] || 0) + 1; });
    return { version: VERSION, viewer, cards, tally, o4State: st.o4_alert.state };
  }

  function renderDesksPanel(sources, opts) {
    const o = isObj(opts) ? opts : {};
    if (String(o.edition || "").toLowerCase() === "terminal") {
      return '<div class="small muted v23-firewalled" data-desk-feeds="1" data-desk-feeds-firewalled="true">The liquidation and rate desks are an internal desk view and are not included in APEX TERMINAL.</div>';
    }
    const m = normalizeDeskFeeds(sources, o);
    const t = m.tally;
    const posture = [
      pill(t.OK + " OK", t.OK ? "ok" : "", 'data-desk-tally="ok"'),
      pill(t.UNKNOWN + " UNKNOWN", t.UNKNOWN ? "bad" : "", 'data-desk-tally="unknown"'),
      pill((t.NO_FEED + t.FORBIDDEN) + " NO FEED", t.NO_FEED + t.FORBIDDEN ? "bad" : "", 'data-desk-tally="nofeed"'),
    ];
    if (t.READING) posture.push(pill(t.READING + " READING", "warn", 'data-desk-tally="reading"'));
    const o4 = m.cards[0];
    const cardsHtml = m.cards.map((c) => {
      const fs = c.fs;
      const meta = fs.state === "OK" || fs.state === "UNKNOWN" ? (fs.source ? fs.source + " · " : "") + fmtAge(fs.age_s) : "";
      return '<article class="dsk-card' + (fs.tone === "bad" ? " is-alert" : fs.tone === "warn" ? " is-warn" : "") + (c.wide ? " is-wide" : "") + '" data-desk-card="' + esc(c.id) + '" data-desk-state="' + esc(fs.state) + '">' +
        '<div class="dsk-head"><div class="dsk-title-wrap"><span class="dsk-code">' + esc(c.code) + "</span>" +
        '<h3 class="dsk-title">' + esc(c.title) + "</h3></div>" + pill(fs.label, fs.tone, 'data-desk-state-pill="1"') + "</div>" +
        c.html +
        (meta ? '<div class="dsk-src small soft mono">' + esc(meta) + "</div>" : "") +
        "</article>";
    }).join("");
    return '<section class="card full dsk-panel" data-desk-feeds="1" tabindex="-1" data-desk-viewer="' + (m.viewer ? "true" : "false") + '" data-desk-o4="' + esc(m.o4State) + '" aria-label="Liquidation and rate desks">' +
      '<header class="dsk-header"><div class="dsk-header-title"><h2>Liquidation &amp; rate desks</h2>' +
      '<p class="small soft dsk-subtitle">O4, O2, O1, O3, R1 and R2 as their status feeds report them. Read-only: nothing here sends, cancels or arms. Only a fresh, sealed answer reads OK; anything else reads UNKNOWN or NO FEED with its reason and age.</p>' +
      "</div><div class=\"dsk-posture\" data-desk-posture=\"1\">" + posture.join("") + "</div></header>" +
      (o4.fs.state !== "OK" ? '<div class="dsk-banner" role="alert" data-desk-o4-banner="1">' + o4.alert + "</div>" : "") +
      (m.viewer ? note("View-only link: owner detail (paper P&L, ladders, per-coin metrics, environment) is not sent to this link.", 'data-desk-viewer-note="1"') : "") +
      '<div class="dsk-grid">' + cardsHtml + "</div>" +
      '<footer class="dsk-footer small muted">Sources: ' + FEEDS.map((f) => "<code>" + esc(f.path) + "</code>").join(" ") + " · Refreshed with the page; a failed read is retried after a pause.</footer>" +
      "</section>";
  }

  const api = Object.freeze({ VERSION, FEEDS, feedState, normalizeDeskFeeds, renderDesksPanel, escapeHtml: esc });
  root.ApexDeskFeeds = api;
})(typeof window !== "undefined" ? window : globalThis);
