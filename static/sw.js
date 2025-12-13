const CACHE_NAME = 'treegigs-v20';
const ASSETS = [
  '/', '/static/css/style.css?v=20',
  '/static/img/logo.png', '/static/img/bbb_logo.png'
];

self.addEventListener('install', (event) => {
  self.skipWaiting();
  event.waitUntil(caches.open(CACHE_NAME).then(c => c.addAll(ASSETS).catch(()=>{})));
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
  if (req.mode === 'navigate') {
    event.respondWith(
      fetch(req).then(r => { caches.open(CACHE_NAME).then(c => c.put(req, r.clone())); return r; })
                .catch(() => caches.match(req))
    );
  } else {
    event.respondWith(
      caches.match(req).then(hit => hit || fetch(req).then(r => { caches.open(CACHE_NAME).then(c => c.put(req, r.clone())); return r; }))
    );
  }
});
