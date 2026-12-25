const VERSION = "5.0.0";
const CACHE = "king-static-" + VERSION;
const V = "?v=" + VERSION;
const ASSETS = [
  "/static/css/app.css" + V, "/static/js/vendor/lucide-icons.min.js" + V,
  "/static/js/app.js" + V, "/static/js/shell.js" + V, "/static/js/feedback.js" + V,
  "/static/js/cook.js" + V, "/static/js/guided_cook.js" + V, "/static/js/shopping.js" + V,
  "/static/manifest.webmanifest" + V,
  "/static/fonts/nunito-latin-var.woff2",
  "/static/icons/favicon.svg" + V,
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE).then((cache) => cache.addAll(ASSETS))
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) => Promise.all(
      keys.filter((key) => key !== CACHE).map((key) => caches.delete(key))
    ))
  );
  self.clients.claim();
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (
    event.request.method === "GET"
    && event.request.mode === "navigate"
    && url.origin === self.location.origin
    && url.pathname === "/shopping"
  ) {
    event.respondWith(
      fetch(event.request).then((response) => {
        if (response.ok) {
          const copy = response.clone();
          caches.open(CACHE).then((cache) => cache.put("/shopping", copy));
        }
        return response;
      }).catch(() => caches.match("/shopping"))
    );
    return;
  }
  if (
    event.request.method !== "GET"
    || url.origin !== self.location.origin
    || !url.pathname.startsWith("/static/")
  ) return;
  event.respondWith(
    caches.match(event.request).then((cached) => (
      cached || fetch(event.request).then((response) => {
        if (response.ok) {
          const copy = response.clone();
          caches.open(CACHE).then((cache) => cache.put(event.request, copy));
        }
        return response;
      })
    ))
  );
});
