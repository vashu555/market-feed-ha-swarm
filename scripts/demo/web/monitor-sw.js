// Service worker for the HA Lab Monitor: shows the push notifications the panel sends.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", e => e.waitUntil(self.clients.claim()));

self.addEventListener("push", e => {
  let m = {title: "HA Lab", body: "Something changed in the HA lab."};
  try { if (e.data) m = Object.assign(m, e.data.json()); } catch (_) { /* keep the default text */ }
  e.waitUntil(self.registration.showNotification(m.title, {
    body: m.body, tag: m.tag || "ha-lab", renotify: true, requireInteraction: /new problem/i.test(m.title),
    data: {url: m.url || "/monitor"}, timestamp: m.t ? m.t * 1000 : Date.now(),
  }));
});

self.addEventListener("notificationclick", e => {
  e.notification.close();
  const url = new URL(e.notification.data && e.notification.data.url || "/monitor", self.location.origin).href;
  e.waitUntil(clients.matchAll({type: "window", includeUncontrolled: true}).then(list => {
    for (const c of list) if (c.url.startsWith(self.location.origin + "/monitor")) { c.navigate(url); return c.focus(); }
    return clients.openWindow(url);
  }));
});
