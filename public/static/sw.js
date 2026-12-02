/* Retired: the service worker now lives at /sw.js. Old installs that registered
   this file clean up their caches and unregister themselves. */
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(keys.filter((k) => k.startsWith('treegigs-v')).map((k) => caches.delete(k)));
    await self.registration.unregister();
  })());
});
