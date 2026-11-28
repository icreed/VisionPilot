/* VisionPilot service worker.
 *
 * Caches the application shell only. It never stores API responses: they are authenticated,
 * per-user and often sensitive (events, camera media, device state), so every API call goes
 * to the network. Cross-origin requests and non-GET requests are not touched at all.
 *
 * Push (feature.push): the handler shows a notification from the encrypted JSON payload
 * (title, body, url, tag). The payload carries no media and no tokens. The link is accepted only
 * when it is a path on this origin, and opening it loads the event through the signed-in app, so
 * nothing authenticated is ever cached or embedded in a notification.
 */
const CACHE = 'vp-shell-v1';
const SHELL = ['/offline.html', '/manifest.webmanifest', '/icons/icon.svg'];

self.addEventListener('install', (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(SHELL)));
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener('fetch', (event) => {
  const request = event.request;
  if (request.method !== 'GET') return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return; // the API lives on another origin
  if (url.pathname.startsWith('/api/')) return; // never cache authenticated data

  if (request.mode === 'navigate') {
    // Network first. Pages are rendered per user, so only the offline fallback is cached.
    event.respondWith(fetch(request).catch(() => caches.match('/offline.html')));
    return;
  }
  // Static build assets are content hashed and public.
  if (url.pathname.startsWith('/_next/static/') || url.pathname.startsWith('/icons/')) {
    event.respondWith(
      caches.match(request).then(
        (hit) =>
          hit ||
          fetch(request).then((response) => {
            if (response.ok) {
              const copy = response.clone();
              caches.open(CACHE).then((cache) => cache.put(request, copy));
            }
            return response;
          }),
      ),
    );
  }
});

self.addEventListener('push', (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch (_) {
    data = {};
  }
  event.waitUntil(
    self.registration.showNotification(data.title || 'VisionPilot', {
      body: data.body || '',
      icon: '/icons/icon.svg',
      tag: typeof data.tag === 'string' ? data.tag : undefined,
      data: {
        url:
          typeof data.url === 'string' && data.url.startsWith('/') && !data.url.startsWith('//')
            ? data.url
            : '/events',
      },
    }),
  );
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const target = (event.notification.data && event.notification.data.url) || '/events';
  event.waitUntil(self.clients.openWindow(target));
});
