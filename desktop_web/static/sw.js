const CACHE_NAME = 'sahambot-pwa-v1';
const STATIC_ASSETS = [
  '/static/vendor/tailwindcss.js',
  '/static/vendor/lucide.min.js',
  '/static/vendor/lightweight-charts.standalone.production.js',
  '/static/vendor/qrcode.min.js',
  '/static/styles.css',
  '/icon.png',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(STATIC_ASSETS)).catch(() => {})
  );
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    )
  );
  self.clients.claim();
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.pathname.startsWith('/api/')) {
    // Selalu network-first untuk data pasar & portofolio agar tidak menyajikan angka basi
    event.respondWith(
      fetch(req).catch(() =>
        new Response(
          JSON.stringify({ ok: false, detail: 'Offline — sambungkan ke server SahamBot di PC/Tailscale.' }),
          { status: 503, headers: { 'Content-Type': 'application/json' } }
        )
      )
    );
    return;
  }
  if (url.pathname.startsWith('/static/vendor/') || url.pathname === '/icon.png' || url.pathname === '/icon-512.png') {
    event.respondWith(
      caches.match(req).then((cached) => cached || fetch(req).then((res) => {
        if (res && res.ok) {
          const clone = res.clone();
          caches.open(CACHE_NAME).then((c) => c.put(req, clone)).catch(() => {});
        }
        return res;
      }))
    );
    return;
  }
  event.respondWith(
    fetch(req).catch(() => caches.match(req))
  );
});
