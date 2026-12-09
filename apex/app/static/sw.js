/* APEX app shell cache. The page always comes from the PC when the PC answers, so an update to the app shows at the next open (the
   page names the current app.js?v=...; a kept page pinned the old one). The copy kept on the phone is used only when the PC cannot be
   reached in time. Versioned scripts and styles (app.js?v=...) never change, so they are kept until a new version replaces them. Live
   data (/api/...), exports and the track record pack are never cached: they always come from the PC.

   After an update the PC is preferred even when it is slow (2026-11-18 review). Why: a kept copy is an old page, and an old page asks
   for the old app.js?v=..., so serving it because the PC took more than a few seconds pins the old app for that whole visit. Right after
   an update a slow answer is far more likely (the PC restarting the app, a first build of the desk) than a phone that is offline, and an
   offline phone still gets the kept copy at once, since its fetch fails rather than hangs. So:
   - for UPDATE_WINDOW_MS after this worker took over (a new sw.js) or after the PC served a page different from the kept one, the page
     waits up to PAGE_WAIT_UPDATED_MS for the PC instead of PAGE_WAIT_MS;
   - when the kept copy was served and the PC's page then arrives and differs, every open page is told (app.js reloads once for it);
   - /static/app.js and app.css asked for without ?v= come from the PC first: only a versioned address is known never to change.
   Never kept (2026-11-18 review, hardened 2026-11-22 M-02): /reports/ pages, tokenized (?t=) navigations, and authenticated HTML carrying
   <meta name="apex-token"> are never stored in Cache Storage (offline: the "can't reach the PC" page). A 401 or 403 from the PC (a link
   that was revoked) deletes any kept entry ignoring query parameters so no ?t= variant survives. */
const SHELL = "apex-shell-v26-10-1";
const PAGE_WAIT_MS = 6000;               // a PC that has not answered by then is treated as unreachable for this open
const PAGE_WAIT_UPDATED_MS = 30000;      // ... unless the app was just updated: then the PC's page is worth the wait
const UPDATE_WINDOW_MS = 10 * 60 * 1000;
let updatedAt = 0;                       // when this worker took over or saw the PC serve a changed page

// Wave 45-A (art: Wave 54-56, all 30 /static/art artworks: 7 heroes, 11 cards, 6 Wave 56 environments, 6 Wave 56 glass plates): the 20 V2 scripts and styles the unified terminal loads besides app.js / app.css. The page names them as /v2/<file>?v=<mtime>,
// which only exists in Cache Storage after a first online visit; so a phone that installs the app and then goes offline lacked them. They
// are kept at install under their plain path (never a query string, never /api/, never a ?t= link), best effort: a file the PC does not
// answer 200 for is skipped and still arrives on the next online visit. An offline request for /v2/<file>?v=<mtime> with no exact kept copy
// falls back to the plain-path copy below. The list is the same 20 stems the code check in the fetch handler already treats as the app's code.
const V2_PRECACHE = [
  "/v2/admin_console.js", "/v2/alert_triage.js", "/v2/arsenal_viz.js", "/v2/atelier_gallery.js", "/v2/atelier_os.css",
  "/v2/chart.js", "/v2/cockpit_viz.js", "/v2/depth.js", "/v2/desk_feeds_viz.js", "/v2/edition_studio.js", "/v2/frontier_os.css", "/v2/frontier_viz.js",
  "/v2/intel_workbench.js", "/v2/live.css", "/v2/live.js", "/v2/predictions_viz.js", "/v2/pro_widgets.js", "/v2/sim_studio.js",
  "/v2/liquidation.css", "/v2/liquidation.js",
  "/v2/terminal.css", "/v2/ticker_tape.js", "/v2/venue_hub.js", "/v2/war_room_viz.js", "/v2/wow_skin.css",
  "/static/art/hero-home-horizon.png", "/static/art/hero-strategies-constellation.png", "/static/art/hero-trading-execution.png",
  "/static/art/hero-risk-aegis.png", "/static/art/hero-capital-vault.png", "/static/art/hero-golive-launch.png",
  "/static/art/hero-command-obsidian.png", "/static/art/card-basis-carry.png", "/static/art/card-top-profit-vault.png",
  "/static/art/card-options-vol.png", "/static/art/card-gold-mt5-monolith.png", "/static/art/card-mev-flashloan-reactor.png",
  "/static/art/card-defi-clmm.png", "/static/art/card-prediction-weather.png", "/static/art/card-global-venues-orbit.png",
  "/static/art/card-war-room-radar.png", "/static/art/card-neural-radar-terrain.png", "/static/art/card-intafaced-mm.png",
  "/static/art/bg-env-command.png", "/static/art/bg-env-alpha.png", "/static/art/bg-env-execution.png",
  "/static/art/bg-env-aegis.png", "/static/art/bg-env-treasury.png", "/static/art/bg-env-orbital.png",
  "/static/art/art-glass-caustics-card.png", "/static/art/art-venue-liquidity-mesh.png", "/static/art/art-capital-custody-monolith.png",
  "/static/art/art-alpha-basis-prism.png", "/static/art/art-mev-quantum-core.png", "/static/art/art-risk-aegis-chamber.png",
];
const INTERNAL_ART_RX = /^\/static\/art\//;
const STATIC_ASSET_RX = /(?:\.(?:css|js|png|jpe?g|webp|svg|woff2|ico)|\/manifest\.json)$/i;
const V2_TERMINAL_PRECACHE = V2_PRECACHE.filter((p) => !INTERNAL_ART_RX.test(p));
let swEdition = /(?:^|[?&])edition=terminal(?:&|$)/i.test(String((typeof location !== "undefined" && location && (location.search || location.href)) || "")) ? "terminal" : "full";
const isTerminalSw = () => swEdition === "terminal";
const precacheable = (p) => typeof p === "string" && (/^\/v2\/[a-z0-9_]+\.(js|css)$/.test(p) || /^\/static\/art\/[a-z0-9-]+\.png$/.test(p));       // a plain static path: no query, no /api/
async function precacheShell() {
  try {
    const cache = await caches.open(SHELL);
    const list = (isTerminalSw() ? V2_TERMINAL_PRECACHE : V2_PRECACHE).filter(precacheable);
    await Promise.all(list.map(async (p) => {
      try {
        const res = await fetch(p);
        if (res && res.ok && !res.redirected && res.type === "basic") await cache.put(p, res.clone());
      } catch (e) { }
    }));
  } catch (e) { }
}
async function purgeInternalArtCache() {
  try {
    const cache = await caches.open(SHELL);
    if (typeof cache.keys !== "function") return;
    for (const k of await cache.keys()) {
      const ku = new URL(typeof k === "string" ? k : k.url);
      if (INTERNAL_ART_RX.test(ku.pathname)) await cache.delete(k);
    }
  } catch (e) { }
}
function headerVal(req, name) {
  try {
    const h = req && req.headers;
    if (!h) return "";
    const lo = name.toLowerCase();
    if (typeof h.get === "function") return String(h.get(name) || h.get(lo) || "");
    if (typeof h === "object") {
      for (const k of Object.keys(h)) if (String(k).toLowerCase() === lo) return String(h[k] || "");
    }
  } catch (e) { }
  return "";
}
const hasAuthHeader = (req) => Boolean(headerVal(req, "X-APEX-Token") || headerVal(req, "Authorization"));
const isTerminalRequest = (req) => isTerminalSw() || headerVal(req, "X-APEX-Edition").trim().toLowerCase() === "terminal";
const isHtmlResponse = (res) => {
  try {
    const h = res && res.headers;
    if (!h) return false;
    const ct = typeof h.get === "function" ? String(h.get("content-type") || "") : String(h["content-type"] || h["Content-Type"] || "");
    return /text\/html/i.test(ct);
  } catch (e) { return false; }
};

const bodyOf = async (r) => { try { if (!r) return null; const c = typeof r.clone === "function" ? r.clone() : r; return typeof c.text === "function" ? await c.text() : (typeof c.body === "string" ? c.body : null); } catch (e) { return null; } };
const hasAuthTokenMeta = (html) => typeof html === "string" && /<meta\b[^>]*\bname\s*=\s*["']?apex-token["']?/i.test(html);
const offline = () => new Response("<!doctype html><meta name=color-scheme content=dark><body style='background:#060706;color:#e8ecdf;font:15px system-ui;display:grid;place-items:center;height:100vh;margin:0'>APEX can't reach the PC right now. Check the PC is on and try again.", { headers: { "Content-Type": "text/html; charset=utf-8" } });

self.addEventListener("install", (e) => {
  self.skipWaiting();
  if (e && typeof e.waitUntil === "function") e.waitUntil(precacheShell());
});
self.addEventListener("activate", (e) => e.waitUntil((async () => {
  updatedAt = Date.now();
  for (const k of await caches.keys()) if (k !== SHELL) await caches.delete(k);
  await self.clients.claim();
})()));

async function forget(req) {                                       // the PC refused this address: no kept copy (or ?t= variant) may be shown again
  try { const cache = await caches.open(SHELL); await cache.delete(req, { ignoreSearch: true, ignoreVary: true }); } catch (e) { }
}

// Wave 40-E: a newer ?v=<mtime> copy of a file replaces the older copies of the same file, so Cache Storage holds one copy per file
// instead of growing by one with every release. Only versioned addresses are pruned; a cache without keys() is left as it is.
async function pruneOlderVersions(cache, req) {
  try {
    const url = new URL(req.url);
    if (!url.searchParams.has("v") || typeof cache.keys !== "function") return;
    for (const k of await cache.keys()) {
      const ku = new URL(typeof k === "string" ? k : k.url);
      if (ku.origin === url.origin && ku.pathname === url.pathname && ku.search !== url.search && ku.searchParams.has("v")) await cache.delete(k);
    }
  } catch (e) { }
}

async function tellPages(id) {
  try { for (const c of await self.clients.matchAll({ type: "window" })) c.postMessage({ type: "apex-page-updated", id }); } catch (e) { }
}

self.addEventListener("message", (e) => {
  const d = e && e.data;
  if (!d || d.type !== "apex-edition") return;
  const next = String(d.edition || "").toLowerCase() === "terminal" ? "terminal" : "full";
  swEdition = next;
  if (next === "terminal") {
    const p = purgeInternalArtCache();
    if (e && typeof e.waitUntil === "function") e.waitUntil(p);
  }
});

self.addEventListener("fetch", (e) => {
  const req = e.request;
  if (req.method !== "GET") return;
  if (hasAuthHeader(req)) return;                                  // Wave 57: bypass SW cache completely for authenticated requests
  const url = new URL(req.url);
  if (url.origin !== location.origin || url.pathname.startsWith("/api/") || url.pathname.startsWith("/export/") || url.pathname === "/track_record.html") return;   // the investor pack: always the PC's newest
  if (url.pathname.startsWith("/reports/")) {                    // never kept; a refusal also clears any old copy of it
    e.respondWith(fetch(req).then(async (res) => { if (res.status === 401 || res.status === 403) await forget(req); return res; }).catch(() => offline()));
    return;
  }
  if (req.mode === "navigate") {                                   // the page: from the PC first; tokenized or authenticated HTML is never cached
    e.respondWith((async () => {
      const cache = await caches.open(SHELL);
      const hasTokenParam = url.searchParams.has("t");
      const kept = hasTokenParam ? null : await cache.match(req, { ignoreVary: true });
      const keptBody = kept ? bodyOf(kept) : Promise.resolve(null);
      let changed = null;
      const fresh = fetch(req).then(async (res) => {
        if (res.status === 401 || res.status === 403) await forget(req);
        else if (res.ok && !res.redirected && res.type === "basic") {
          const [was, now] = await Promise.all([keptBody, bodyOf(res)]);
          if (hasTokenParam || now === null || hasAuthTokenMeta(now)) {
            await forget(req);
          } else {
            if (was !== null && now !== null && was !== now) { updatedAt = Date.now(); changed = String(now.length) + ":" + updatedAt; }
            await cache.put(req, res.clone());
          }
        }
        return res;
      }).catch(() => null);
      const wait = Date.now() - updatedAt < UPDATE_WINDOW_MS ? PAGE_WAIT_UPDATED_MS : PAGE_WAIT_MS;
      const first = await Promise.race([fresh, new Promise((done) => setTimeout(() => done(undefined), wait))]);
      if (first) return first;                                     // the PC answered (whatever it said): never the kept copy
      if (kept) {                                                  // the PC is slow or out of reach: the kept copy now, the PC's page when it lands
        e.waitUntil(fresh.then((res) => (res && changed ? tellPages(changed) : null)));
        return kept;
      }
      return (await fresh) || offline();
    })());
    return;
  }
  if ((url.pathname.startsWith("/static/") || url.pathname.startsWith("/v2/")) && STATIC_ASSET_RX.test(url.pathname)) {
    const termReq = isTerminalRequest(req);
    if (termReq && INTERNAL_ART_RX.test(url.pathname)) return;     // Wave 57: TERMINAL never reads or caches internal PRIME/MM artworks
    const code = (/^\/static\/app\.(js|css)$/.test(url.pathname) || /^\/v2\/(app|live|chart|depth|terminal|wow_skin|ticker_tape|pro_widgets|cockpit_viz|sim_studio|war_room_viz|admin_console|arsenal_viz|atelier_gallery|atelier_os|venue_hub|predictions_viz|frontier_viz|intel_workbench|alert_triage|edition_studio|frontier_os|liquidation|desk_feeds_viz)\.(js|css)$/.test(url.pathname)) && !url.searchParams.has("v");
    const allowList = termReq ? V2_TERMINAL_PRECACHE : V2_PRECACHE;
    e.respondWith((async () => {
      const cache = await caches.open(SHELL);
      if (code) {                                                  // the app's own code at an address that can change: the PC first
        try {
          const res = await fetch(req);
          if (res.ok && !res.redirected && res.type === "basic" && !isHtmlResponse(res)) cache.put(req, res.clone());
          else if (res.status === 401 || res.status === 403) await forget(req);
          return res;
        } catch (err) {
          const kept = await cache.match(req);
          if (kept) return kept;
          throw err;
        }
      }
      const kept = await cache.match(req);                         // versioned scripts, styles, fonts, icons: kept copy first
      if (kept) return kept;
      let res;
      try { res = await fetch(req); } catch (err) {
        const pre = allowList.includes(url.pathname) ? await cache.match(url.origin + url.pathname) : null;   // offline: the install-time copy of the same file
        if (pre) return pre;
        throw err;
      }
      if (res.ok && !res.redirected && res.type === "basic" && !isHtmlResponse(res)) Promise.resolve(cache.put(req, res.clone())).then(() => pruneOlderVersions(cache, req)).catch(() => {});
      else if (res.status === 401 || res.status === 403) await forget(req);
      return res;
    })());
  }
});
