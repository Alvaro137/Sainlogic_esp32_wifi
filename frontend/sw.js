const CACHE_NAME = "meteo-pwa-v6";
const STATIC_ASSETS = [
  "/meteo/",
  "/meteo/analisis",
  "/meteo/static/styles.css",
  "/meteo/static/app.js",
  "/meteo/static/analisis.js",
  "/meteo/static/favicon.ico",
  "/meteo/static/icon-192.png",
  "/meteo/static/icon-512.png",
  "/meteo/static/icon.svg",
  "/meteo/manifest.json"
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(STATIC_ASSETS)).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.map((k) => (k !== CACHE_NAME ? caches.delete(k) : null)))
    ).then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);

  // Los endpoints /api/* se consultan siempre en vivo
  if (url.pathname.includes("/api/")) {
    return;
  }

  // Navegación HTML: Network-First para reflejar cambios al instante, con fallback a caché offline
  if (event.request.mode === "navigate" || url.pathname === "/meteo/" || url.pathname === "/meteo/analisis") {
    event.respondWith(
      fetch(event.request)
        .then((response) => {
          if (response && response.ok) {
            const copy = response.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(event.request, copy));
          }
          return response;
        })
        .catch(() => caches.match(event.request))
    );
    return;
  }

  // Estáticos: Cache-First (subir CACHE_NAME al cambiar styles.css / *.js)
  event.respondWith(
    caches.match(event.request).then((cached) => cached || fetch(event.request))
  );
});
