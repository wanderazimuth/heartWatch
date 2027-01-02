// Keeps the page and the last data it loaded, so the installed app opens without a connection.
// Network first: online it's always the live Pi; the saved copy is only used when the Pi can't be
// reached. Saved copies carry X-HeartWatch-Saved (when they were fetched) so the page can say so.
// Bump when /api data changes shape: a saved copy from before would break the new page.
const CACHE = "heartwatch-7";
const SAVED = ["/", "/api/series", "/api/workouts", "/api/settings", "/api/events", "/api/week", "/api/pvt", "/api/zombie"];
const WAIT_MS = 6000;  // weak signal, or Tailscale still waking up: show the saved copy after this

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(["/manifest.webmanifest", "/icon-192.png", "/icon-512.png"])));
  self.skipWaiting();
});

self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys()
    .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});

async function save(cache, path, r) {
  const headers = new Headers(r.headers);
  headers.set("X-HeartWatch-Saved", new Date().toISOString());
  await cache.put(path, new Response(await r.blob(), { status: r.status, headers }));
}

async function networkFirst(e, path) {
  const cache = await caches.open(CACHE);
  const live = fetch(e.request);
  // Kept even when it comes too late to show; the page tries again on its own (goLive).
  e.waitUntil(live.then((r) => r.ok && save(cache, path, r.clone())).catch(() => {}));
  try {
    return await Promise.race([live,
      new Promise((_, no) => setTimeout(() => no(new Error("timed out")), WAIT_MS))]);
  } catch {
    return (await cache.match(path)) || live;
  }
}

self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin) return;
  // Carwatch is served under this address too (piServer): saving its page as "/" would put it in
  // HeartWatch's place offline.
  if (url.pathname === "/cars" || url.pathname.startsWith("/cars/")) return;
  // Only the plain views: a settings preview (?max_hr=...) isn't worth keeping.
  if (SAVED.includes(url.pathname) && !url.search) return e.respondWith(networkFirst(e, url.pathname));
  if (e.request.mode === "navigate") return e.respondWith(networkFirst(e, "/"));
  e.respondWith(caches.match(e.request).then((hit) => hit || fetch(e.request)));
});
