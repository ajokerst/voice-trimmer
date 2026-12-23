// service-worker.js
const CACHE_NAME = "voice-trimmer-shell-v10";
const SHELL_ASSETS = [
  "/",
  "/static/styles.css",
  "/static/app.js",
  "/static/db.js",
  "/static/uploader.js",
  "/static/manifest.json",
  "/static/icons/icon.svg",
  "/static/icons/icon-192.png",
  "/static/icons/icon-512.png",
  "/static/icons/icon-maskable-192.png",
  "/static/icons/icon-maskable-512.png",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(SHELL_ASSETS)).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

// Network-first for the app shell, cache only as an offline fallback.
// The previous cache-first strategy meant a shipped fix to app.js / index.html
// was never picked up by an installed PWA until the cache name changed AND the
// old worker was replaced, so users kept running stale JS.
self.addEventListener("fetch", (event) => {
  if (event.request.method !== "GET") return;
  const url = new URL(event.request.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.indexOf("/api/") === 0) return;
  // A page navigation (loading "/" itself) is the only request this offline
  // fallback makes sense for. Falling back to the cached shell for EVERY
  // failed request -- including styles.css, app.js, manifest.json -- meant a
  // single blocked or dropped sub-resource request (an auth gateway in front
  // of the app, a flaky network, anything returning non-2xx) silently handed
  // the browser HTML in place of that file. A <link rel="stylesheet"> that
  // receives HTML doesn't error, it just applies zero rules, and a <script
  // src> that receives HTML throws instead of running -- both look exactly
  // like "the page loaded but is completely broken" with no obvious cause.
  const isNavigation = event.request.mode === "navigate" || event.request.destination === "document";
  event.respondWith(
    fetch(event.request)
      .then((response) => {
        if (response && response.ok) {
          const copy = response.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(event.request, copy)).catch(() => {});
        }
        return response;
      })
      .catch(() => caches.match(event.request).then((cached) => cached || (isNavigation ? caches.match("/") : undefined)))
  );
});

self.addEventListener("message", (event) => {
  if (event.data && event.data.type === "notify") {
    self.registration.showNotification(event.data.title, {
      body: event.data.body,
      tag: event.data.tag || "voice-trimmer",
    });
  }
});
