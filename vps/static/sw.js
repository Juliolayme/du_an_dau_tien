// Service worker: chỉ cache giao diện tĩnh. API và video luôn đi thẳng ra mạng.
// __VERSION__ do web_app.py thay bằng mã băm của các file tĩnh, nên đổi giao diện là có cache mới.
const CACHE = 'bigo-__VERSION__';
const ASSETS = ['/', '/offline.html', '/manifest.webmanifest', '/icons/icon-180.png', '/icons/icon-192.png'];

self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE)
    .then(c => c.addAll(ASSETS.map(u => new Request(u, {cache: 'reload'}))))
    .then(() => self.skipWaiting()));
});

self.addEventListener('activate', e => {
  e.waitUntil(caches.keys()
    .then(keys => Promise.all(keys.filter(k => k.startsWith('bigo-') && k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener('fetch', e => {
  const url = new URL(e.request.url);
  if (e.request.method !== 'GET' || url.origin !== location.origin || url.pathname.startsWith('/api/')) return;
  if (ASSETS.includes(url.pathname)) {
    e.respondWith(caches.open(CACHE).then(c => c.match(url.pathname)).then(r => r || fetch(e.request)));
  } else if (e.request.mode === 'navigate') {
    e.respondWith(fetch(e.request).catch(() => caches.match('/offline.html')));
  }
});

self.addEventListener('push', e => {
  let d = {};
  try { d = e.data.json(); } catch (_) {}
  // iOS huỷ đăng ký nếu nhận push mà không hiện thông báo, nên luôn phải hiện
  e.waitUntil(self.registration.showNotification(d.title || 'Bigo Recorder', {
    body: d.body || '', tag: d.tag, icon: '/icons/icon-192.png', data: {tab: d.tab || 'overview'},
  }));
});

self.addEventListener('notificationclick', e => {
  e.notification.close();
  const tab = String(e.notification.data?.tab || 'overview').replace(/[^a-z]/g, '');
  e.waitUntil((async () => {
    const wins = await self.clients.matchAll({type: 'window', includeUncontrolled: true});
    if (!wins.length) return self.clients.openWindow('/#' + tab);
    wins[0].postMessage({tab});
    return wins[0].focus();
  })());
});
