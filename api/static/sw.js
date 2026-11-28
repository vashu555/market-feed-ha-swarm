// Keeps the last good copy of the page in the browser. A reload while a VM is dying (or while
// Cloudflare is still sending this name to a dead connector) shows the saved page at once, and the
// page then connects to both VMs itself. Only the page "/" is handled; prices and orders are live.
const CACHE = 'market-shell-v1';

self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE).then(c => c.add('/')).catch(() => {}).then(() => self.skipWaiting()));
});
self.addEventListener('activate', e => {
  e.waitUntil(caches.keys()
    .then(keys => Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});
self.addEventListener('fetch', e => {
  const req = e.request, url = new URL(req.url);
  if (req.method !== 'GET' || url.origin !== location.origin || url.pathname !== '/') return;
  e.respondWith((async () => {
    const cache = await caches.open(CACHE);
    try {
      // Network first (always the newest page), but never wait more than 2.5 s for it.
      const ctl = new AbortController(), timer = setTimeout(() => ctl.abort(), 2500);
      const res = await fetch(req, {signal: ctl.signal, cache: 'no-store'});
      clearTimeout(timer);
      if (res.ok) { cache.put('/', res.clone()); return res; }
      return (await cache.match('/')) || res;        // e.g. Cloudflare's 502/530 while a VM dies
    } catch {
      return (await cache.match('/')) || Response.error();
    }
  })());
});
