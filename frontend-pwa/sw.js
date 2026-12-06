/* Service Worker do CaixaNaMao PWA (Issue #53 / Issue #64 / ADR-009 / ADR-010) */

const CACHE_NAME = "caixanamao-pwa-v2";
const APP_SHELL = [
  "./",
  "./index.html",
  "./styles.css",
  "./manifest.json",
  "./icons/icon-192.svg",
  "./icons/icon-512.svg",
  "./js/db.js",
  "./js/oauth.js",
  "./js/api.js",
  "./js/mock_backend.js",
  "./js/app.js",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(APP_SHELL))
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys
            .filter((key) => key !== CACHE_NAME)
            .map((key) => caches.delete(key))
        )
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const { request } = event;

  if (request.method !== "GET") {
    return;
  }

  const url = new URL(request.url);

  if (request.mode === "navigate") {
    // Nunca servir cache stale em callbacks OAuth 2.0 (?code=...&state=... ou ?error=...)
    const isOAuthCallback =
      url.searchParams.has("code") ||
      url.searchParams.has("state") ||
      url.searchParams.has("error");
    if (isOAuthCallback) {
      event.respondWith(fetch(request, { cache: "no-store" }));
      return;
    }

    event.respondWith(
      caches.match("./index.html").then((cached) => {
        if (cached) return cached;
        return fetch(request).catch(() => caches.match("./"));
      })
    );
    return;
  }

  const mesmoOrigem = url.origin === self.location.origin;
  const isApiPath =
    url.pathname.startsWith("/auth") ||
    url.pathname.startsWith("/audit") ||
    url.pathname.startsWith("/pedidos") ||
    url.pathname.startsWith("/produtos") ||
    url.pathname.startsWith("/estoque") ||
    url.pathname.startsWith("/admin") ||
    url.pathname === "/health";

  if (mesmoOrigem && !isApiPath) {
    event.respondWith(
      caches.match(request).then((cached) => {
        if (cached) return cached;
        return fetch(request).then((response) => {
          if (response && response.ok) {
            const copy = response.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(request, copy));
          }
          return response;
        });
      })
    );
    return;
  }

  event.respondWith(
    fetch(request).catch(
      () =>
        new Response(
          JSON.stringify({
            detail: "Sem conexão de rede (offline).",
            offline: true,
          }),
          {
            status: 503,
            headers: { "Content-Type": "application/json" },
          }
        )
    )
  );
});
