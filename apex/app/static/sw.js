/* APEX app shell cache. The page opens at once from the copy kept on the phone, and a fresh copy is fetched behind it for next time.
   Versioned scripts and styles (app.js?v=...) never change, so they are kept until a new version replaces them. Live data (/api/...)
   and exports are never cached: they always come from the PC. */
const SHELL = "apex-shell-v1";

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil((async () => {
  for (const k of await caches.keys()) if (k !== SHELL) await caches.delete(k);
  await self.clients.claim();
})()));

self.addEventListener("fetch", (e) => {
  const req = e.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== location.origin || url.pathname.startsWith("/api/") || url.pathname.startsWith("/export/")) return;
  if (req.mode === "navigate") {                                   // the page: kept copy now, fresh copy for next time
    e.respondWith((async () => {
      const cache = await caches.open(SHELL);
      const kept = await cache.match(req, { ignoreVary: true });
      const fresh = fetch(req).then((res) => {
        if (res.ok && !res.redirected && res.type === "basic") cache.put(req, res.clone());
        return res;
      }).catch(() => null);
      if (kept) { e.waitUntil(fresh); return kept; }
      return (await fresh) || new Response("<!doctype html><meta name=color-scheme content=dark><body style='background:#060706;color:#e8ecdf;font:15px system-ui;display:grid;place-items:center;height:100vh;margin:0'>APEX can't reach the PC right now. Check the PC is on and try again.", { headers: { "Content-Type": "text/html; charset=utf-8" } });
    })());
    return;
  }
  if (url.pathname.startsWith("/static/")) {                       // scripts, styles, icons: kept copy first
    e.respondWith((async () => {
      const cache = await caches.open(SHELL);
      const kept = await cache.match(req);
      if (kept) return kept;
      const res = await fetch(req);
      if (res.ok) cache.put(req, res.clone());
      return res;
    })());
  }
});
