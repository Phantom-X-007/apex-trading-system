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
const SHELL = "apex-shell-v22-1";
const PAGE_WAIT_MS = 6000;               // a PC that has not answered by then is treated as unreachable for this open
const PAGE_WAIT_UPDATED_MS = 30000;      // ... unless the app was just updated: then the PC's page is worth the wait
const UPDATE_WINDOW_MS = 10 * 60 * 1000;
let updatedAt = 0;                       // when this worker took over or saw the PC serve a changed page

const bodyOf = async (r) => { try { if (!r) return null; const c = typeof r.clone === "function" ? r.clone() : r; return typeof c.text === "function" ? await c.text() : (typeof c.body === "string" ? c.body : null); } catch (e) { return null; } };
const hasAuthTokenMeta = (html) => typeof html === "string" && /<meta\b[^>]*\bname\s*=\s*["']?apex-token["']?/i.test(html);
const offline = () => new Response("<!doctype html><meta name=color-scheme content=dark><body style='background:#060706;color:#e8ecdf;font:15px system-ui;display:grid;place-items:center;height:100vh;margin:0'>APEX can't reach the PC right now. Check the PC is on and try again.", { headers: { "Content-Type": "text/html; charset=utf-8" } });

self.addEventListener("install", () => self.skipWaiting());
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

self.addEventListener("fetch", (e) => {
  const req = e.request;
  if (req.method !== "GET") return;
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
  if (url.pathname.startsWith("/static/") || url.pathname.startsWith("/v2/")) {
    const code = (/^\/static\/app\.(js|css)$/.test(url.pathname) || /^\/v2\/(app|live|chart|depth|terminal|wow_skin|ticker_tape|pro_widgets|cockpit_viz|sim_studio|war_room_viz|admin_console|arsenal_viz|venue_hub|predictions_viz|frontier_viz|intel_workbench|alert_triage|edition_studio|frontier_os)\.(js|css)$/.test(url.pathname)) && !url.searchParams.has("v");
    e.respondWith((async () => {
      const cache = await caches.open(SHELL);
      if (code) {                                                  // the app's own code at an address that can change: the PC first
        try {
          const res = await fetch(req);
          if (res.ok) cache.put(req, res.clone());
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
      const res = await fetch(req);
      if (res.ok) Promise.resolve(cache.put(req, res.clone())).then(() => pruneOlderVersions(cache, req)).catch(() => {});
      else if (res.status === 401 || res.status === 403) await forget(req);
      return res;
    })());
  }
});
