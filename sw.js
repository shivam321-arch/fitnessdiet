// FitMentor service worker: shows water reminders (web push). No offline caching.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));

self.addEventListener('push', e => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (err) { d = { body: e.data && e.data.text() }; }
  const title = d.title || '💧 Paani ka time!';
  e.waitUntil(self.registration.showNotification(title, {
    body: d.body || 'Ek glass paani pi lo.',
    tag: d.tag || 'water',
    renotify: true,
    icon: '/icon-192.png',
    badge: '/badge-96.png',
    data: { url: d.url || '/#home' },
    actions: [{ action: 'drank', title: '✅ Pi liya' }, { action: 'later', title: 'Later' }]
  }));
});

self.addEventListener('notificationclick', e => {
  e.notification.close();
  if (e.action === 'later') return;
  const drank = e.action === 'drank';
  e.waitUntil((async () => {
    const all = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    const mine = all.find(c => new URL(c.url).origin === self.location.origin);
    if (mine) {
      await mine.focus();
      if (drank) mine.postMessage({ drank: 1 });
      return;
    }
    await self.clients.openWindow(drank ? '/?drank=1' : '/');
  })());
});
