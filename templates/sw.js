/* Tree Gigs service worker — rendered by Flask at /sw.js (root scope).
   The cache name changes on every deploy, so old files are cleaned up automatically.
   Pages are NEVER cached (they can contain personal data); only static files are. */
const CACHE = 'tg-{{ version }}';
const OFFLINE_URL = '/offline';
const PRECACHE = [
  OFFLINE_URL,
  '{{ url_for("static", filename="css/style.css", v=version) }}',
  '{{ url_for("static", filename="js/app.js", v=version) }}',
  '/static/img/logo.png',
  '/static/img/icon-192.png'
];

self.addEventListener('install', (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.addAll(PRECACHE)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k)));
    await self.clients.claim();
  })());
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;                       // never touch form posts
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;        // map tiles etc. go straight to network

  if (req.mode === 'navigate') {                          // pages: network only, offline fallback
    event.respondWith(fetch(req).catch(() => caches.match(OFFLINE_URL)));
    return;
  }

  if (url.pathname.startsWith('/static/')) {              // static: cache first
    event.respondWith(
      caches.match(req).then((hit) => hit || fetch(req).then((res) => {
        if (res.ok) {
          const copy = res.clone();
          caches.open(CACHE).then((c) => c.put(req, copy));
        }
        return res;
      }))
    );
  }
});
