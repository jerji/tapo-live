// Minimal service worker: network-first for same-origin GETs (so a deploy is picked up
// immediately), cache fallback only when offline. Never touches /api/ (stream, WS, SSE).
const CACHE = 'tapolive-shell-v1';

self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));

self.addEventListener('fetch', e => {
  const url = new URL(e.request.url);
  if (e.request.method !== 'GET' || url.origin !== location.origin) return;
  if (url.pathname.startsWith('/api/') || url.pathname === '/sw.js') return;
  e.respondWith(
    fetch(e.request).then(r => {
      if (r.ok) {
        const cp = r.clone();
        caches.open(CACHE).then(c => c.put(e.request, cp)).catch(() => {});
      }
      return r;
    }).catch(() => caches.match(e.request).then(r =>
      r || (e.request.mode === 'navigate' ? caches.match('/') : undefined)
    ))
  );
});
