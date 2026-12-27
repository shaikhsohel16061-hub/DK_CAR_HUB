const CACHE_VERSION = "dk-car-hub-v20261227-1";
const STATIC_CACHE = `${CACHE_VERSION}-static`;
const PAGES_CACHE = `${CACHE_VERSION}-pages`;
const STATIC_ASSETS = [
  "/static/logo.png",
  "/static/manifest.json"
];

function isCatalogOrSellPage(url) {
  return url.pathname === "/cars" || url.pathname === "/sell";
}

function hasSessionCookie() {
  return typeof document !== "undefined" && document.cookie.includes("session=");
}

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(STATIC_CACHE)
      .then((cache) => cache.addAll(STATIC_ASSETS).catch(() => {}))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys
            .filter((key) => !key.startsWith(CACHE_VERSION))
            .map((key) => caches.delete(key))
        )
      )
      .then(() => self.clients.claim())
  );
});

function isStaticAsset(request) {
  if (request.method !== "GET") return false;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return false;
  if (!url.pathname.startsWith("/static/")) return false;
  if (url.pathname.startsWith("/static/sw.js")) return false;
  return /\.(png|jpe?g|webp|gif|svg|ico|css|js|woff2?|json)$/i.test(url.pathname);
}

self.addEventListener("fetch", (event) => {
  const { request } = event;

  // Never intercept non-GET requests (forms, admin actions, /track-buyer)
  if (request.method !== "GET") {
    return;
  }

  const url = new URL(request.url);
  const isHtmlNav =
    request.mode === "navigate" || request.headers.get("accept")?.includes("text/html");

  // Network-first for HTML navigations so auth/admin state and fresh listings stay accurate
  if (isHtmlNav && url.origin === self.location.origin) {
    event.respondWith(
      (async () => {
        try {
          const networkResponse = await fetch(request);
          if (networkResponse && networkResponse.ok && isCatalogOrSellPage(url) && !hasSessionCookie()) {
            const cache = await caches.open(PAGES_CACHE);
            cache.put(request, networkResponse.clone()).catch(() => {});
          }
          return networkResponse;
        } catch (_) {
          if (isCatalogOrSellPage(url) && !hasSessionCookie()) {
            const cached = await caches.match(request);
            if (cached) return cached;
          }
          return new Response("Offline — please reconnect to view latest listings.", {
            status: 503,
            headers: { "Content-Type": "text/plain; charset=utf-8" }
          });
        }
      })()
    );
    return;
  }

  // Stale-while-revalidate for static assets
  if (isStaticAsset(request)) {
    event.respondWith(
      caches.open(STATIC_CACHE).then((cache) =>
        cache.match(request).then((cached) => {
          const networkFetch = fetch(request)
            .then((response) => {
              if (response && response.ok) {
                cache.put(request, response.clone());
              }
              return response;
            })
            .catch(() => cached);

          return cached || networkFetch;
        })
      )
    );
    return;
  }

  // Default network passthrough
  event.respondWith(fetch(request));
});
