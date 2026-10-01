// Bump CACHE_NAME whenever cached static assets change.
const CACHE_NAME = 'treegigs-v21';
const ASSETS = ['/static/css/style.css?v=20', '/static/img/logo.png'];

self.addEventListener('install', (event) => {
  self.skipWaiting();
  event.waitUntil(caches.open(CACHE_NAME).then(c => c.addAll(ASSETS).catch(() => {})));
});

self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(keys.filter(k => k !== CACHE_NAME).map(k => caches.delete(k)));
    await self.clients.claim();
  })());
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  const url = new URL(req.url);
  // Only cache our own static GET assets. Pages, form posts, uploads and
  // payment redirects always go to the network so nobody sees stale or
  // someone else's logged-in data.
  if (req.method !== 'GET' || url.origin !== self.location.origin || !url.pathname.startsWith('/static/')) {
    return;
  }
  event.respondWith(
    caches.match(req).then(hit => hit || fetch(req).then(r => {
      if (r.ok) {
        const copy = r.clone();
        caches.open(CACHE_NAME).then(c => c.put(req, copy));
      }
      return r;
    }))
  );
});
