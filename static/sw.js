const CACHE_VERSION = "dk-car-hub-v20270101-1";
const STATIC_CACHE = `${CACHE_VERSION}-static`;
const PAGES_CACHE = `${CACHE_VERSION}-pages`;

// Only precache assets that are guaranteed to exist with 200 OK
const STATIC_ASSETS = [
  "/static/manifest.json",
  "/static/icons/icon-192.png?v=4"
];

function isCatalogOrSellPage(url) {
  return url.pathname === "/cars" || url.pathname === "/sell";
}

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(STATIC_CACHE)
      .then((cache) =>
        Promise.allSettled(
          STATIC_ASSETS.map((asset) =>
            fetch(asset, { cache: "no-store" }).then((res) => {
              if (res && res.ok) return cache.put(asset, res);
              return null;
            })
          )
        )
      )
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
  if (url.pathname === "/sw.js" || url.pathname.endsWith("/sw.js")) return false;
  return /\.(png|jpe?g|webp|gif|svg|ico|css|js|woff2?|json)$/i.test(url.pathname);
}

self.addEventListener("fetch", (event) => {
  const { request } = event;

  // Never intercept non-GET requests (forms, admin actions, /track-buyer)
  if (request.method !== "GET") {
    return;
  }

  const url = new URL(request.url);
  if (url.origin !== self.location.origin) {
    return;
  }

  const isHtmlNav =
    request.mode === "navigate" || request.headers.get("accept")?.includes("text/html");

  // Network-first for HTML navigations so auth/admin state and fresh listings stay accurate
  if (isHtmlNav) {
    event.respondWith(
      (async () => {
        try {
          const networkResponse = await fetch(request);
          // Do not cache authenticated/admin query views in PAGES_CACHE
          const hasAdminParam = url.searchParams.has("admin");
          if (
            networkResponse &&
            networkResponse.ok &&
            !hasAdminParam &&
            isCatalogOrSellPage(url)
          ) {
            const cache = await caches.open(PAGES_CACHE);
            cache.put(request, networkResponse.clone()).catch(() => {});
          }
          return networkResponse;
        } catch (_) {
          if (!url.searchParams.has("admin") && isCatalogOrSellPage(url)) {
            const pageCache = await caches.open(PAGES_CACHE);
            const cached = await pageCache.match(request);
            if (cached) return cached;
          }
          return new Response("Offline — please reconnect to view latest listings.", {
            status: 503,
            statusText: "Service Unavailable",
            headers: { "Content-Type": "text/plain; charset=utf-8" }
          });
        }
      })()
    );
    return;
  }

  // Stale-while-revalidate for same-origin static assets (ignoreSearch for ?v=4 cache-busting)
  if (isStaticAsset(request)) {
    event.respondWith(
      (async () => {
        const cache = await caches.open(STATIC_CACHE);
        const cached = await cache.match(request, { ignoreSearch: true });

        const networkFetch = fetch(request)
          .then((response) => {
            if (response && response.ok) {
              cache.put(request, response.clone()).catch(() => {});
            }
            return response;
          })
          .catch(() => null);

        if (cached) {
          event.waitUntil(networkFetch);
          return cached;
        }

        const networkResponse = await networkFetch;
        return (
          networkResponse ||
          new Response("", { status: 504, statusText: "Gateway Timeout" })
        );
      })()
    );
    return;
  }

  // Safe network passthrough with fallback
  event.respondWith(
    fetch(request).catch(async () => {
      const cached = await caches.match(request);
      return (
        cached ||
        new Response("", { status: 503, statusText: "Service Unavailable" })
      );
    })
  );
});
