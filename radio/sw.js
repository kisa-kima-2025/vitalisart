/* Радио Вита: помощник приложения.
   Держит оболочку плеера, чтобы радио быстро открывалось с главного экрана.
   Страница и плейлист всегда берутся свежими из сети (кэш только если сети нет),
   музыка, спектры и счётчики проходят мимо кэша. */
const CACHE = 'vita-shell-2';
const SHELL = ['./', 'logo.jpg', 'jingle.jpg', 'icons/app-192.png', 'icons/app-512.png'];

self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', e => {
  e.waitUntil(caches.keys()
    .then(keys => Promise.all(keys.filter(k => k.startsWith('vita-') && k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener('fetch', e => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== location.origin) return;                       // n8n, шрифты, метрика: мимо
  if (!url.pathname.startsWith('/radio/')) return;
  if (url.pathname.startsWith('/radio/admin')) return;              // админка всегда из сети
  if (/\.(mp3|bin)$/i.test(url.pathname) || req.headers.has('range')) return;  // звук и спектр: мимо кэша

  if (req.mode === 'navigate' || url.pathname.endsWith('/playlist.json')) {
    // сначала сеть, кэш только без интернета
    e.respondWith(fetch(req).then(r => {
      if (r.ok && req.mode === 'navigate' && /^\/radio\/(index\.html)?$/.test(url.pathname)) { const c = r.clone(); caches.open(CACHE).then(x => x.put('./', c)); }
      return r;
    }).catch(() => caches.match(req.mode === 'navigate' ? './' : req)));
    return;
  }
  if (/\.(jpe?g|png|webp|svg)$/i.test(url.pathname)) {
    // картинки: из кэша сразу, в фоне обновляем
    e.respondWith(caches.open(CACHE).then(async c => {
      const hit = await c.match(req);
      const net = fetch(req).then(r => { if (r.ok) c.put(req, r.clone()); return r; }).catch(() => hit);
      return hit || net;
    }));
  }
});
