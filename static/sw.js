const CACHE_VERSION = "dk-car-hub-v20261226-2";
const STATIC_CACHE = `${CACHE_VERSION}-static`;
const PAGES_CACHE = `${CACHE_VERSION}-pages`;
const STATIC_ASSETS = [
  "/static/logo.png",
  "/static/manifest.json"
];

function isCatalogOrSellPage(url) {
  return url.pathname === "/cars" || url.pathname === "/sell";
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

  // Stale-while-revalidate for /cars and /sell so repeat clicks are instant
  if (isHtmlNav && url.origin === self.location.origin && isCatalogOrSellPage(url)) {
    event.respondWith(
      caches.open(PAGES_CACHE).then(async (cache) => {
        const cached = await cache.match(request);
        const networkPromise = fetch(request)
          .then((response) => {
            if (response && response.ok) {
              cache.put(request, response.clone());
            }
            return response;
          })
          .catch(() => null);

        return cached || (await networkPromise) || (await cache.match("/cars")) || Response.error();
      })
    );
    return;
  }

  // Network-first for other HTML navigations
  if (isHtmlNav) {
    event.respondWith(
      fetch(request).catch(() => caches.match(request))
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
