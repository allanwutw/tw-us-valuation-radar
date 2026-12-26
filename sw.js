/* Valuation Radar service worker.
   - data/*.json: network-first (cache only as offline fallback), so a
     daily data deploy is never masked by a stale cached copy.
   - App shell: cache-first for instant open, refreshed in the
     background; bump CACHE whenever the shell changes so activate
     purges the previous version.
   Relative paths keep it working under the GitHub Pages subpath. */
const CACHE = 'valuation-radar-v10';
const SHELL = ['./', './index.html', './manifest.webmanifest',
               './icon-192.png', './icon-512.png'];
self.addEventListener('install', event => {
  event.waitUntil(caches.open(CACHE)
    .then(cache => cache.addAll(SHELL).catch(() => {}))
    .then(() => self.skipWaiting()));
});
self.addEventListener('activate', event => {
  event.waitUntil(caches.keys()
    .then(keys => Promise.all(keys.filter(k => k !== CACHE)
      .map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});
self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);
  if (event.request.method !== 'GET') return;
  if (url.origin !== self.location.origin) return;
  const isData = /\/data\/[^/]+\.json$/.test(url.pathname);
  if (isData) {
    // Network-first. Store under the query-less URL so the offline
    // fallback is the most recent copy, not a cache-busted variant.
    const cacheKey = new URL(url.pathname, self.location.origin).href;
    event.respondWith(caches.open(CACHE).then(async cache => {
      try {
        const response = await fetch(event.request.url, {cache: 'no-store'});
        if (response && response.ok) {
          await cache.put(cacheKey, response.clone());
        }
        return response;
      } catch (err) {
        const cached = await cache.match(cacheKey);
        if (cached) return cached;
        throw err;
      }
    }));
    return;
  }
  // Shell / static assets: cache-first, background revalidate so the
  // next open picks up a new deploy even without a CACHE bump.
  event.respondWith(caches.open(CACHE).then(async cache => {
    const cached = await cache.match(event.request, {ignoreSearch: true});
    const network = fetch(event.request).then(response => {
      if (response && response.ok) cache.put(event.request, response.clone());
      return response;
    }).catch(() => cached);
    if (cached) {
      event.waitUntil(network.catch(() => {}));
      return cached;
    }
    return network;
  }));
});
