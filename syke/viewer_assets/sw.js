// Syke PWA Service Worker — Zero-plaintext Web Push wake-ups for paired devices.
// Never caches sensitive blobs or keys; only wakes the PWA and displays a quiet notification.

self.addEventListener("install", () => {
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("push", (event) => {
  const show = (async () => {
    const clients = await self.clients.matchAll({
      type: "window",
      includeUncontrolled: true,
    });
    for (const client of clients) {
      try {
        client.postMessage({ type: "syke_push_wakeup", ts: Date.now() });
      } catch {}
    }
    await self.registration.showNotification("Syke", {
      body: "New reply or saved page ready from your machine.",
      icon: "./apple-touch-icon.png",
      badge: "./apple-touch-icon.png",
      tag: "syke-update",
      renotify: true,
      data: { url: "./#/ask" },
    });
  })();
  event.waitUntil(show);
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const targetUrl =
    (event.notification && event.notification.data && event.notification.data.url) || "./#/ask";
  event.waitUntil(
    self.clients
      .matchAll({ type: "window", includeUncontrolled: true })
      .then((clientList) => {
        for (const client of clientList) {
          if ("focus" in client) {
            try {
              client.postMessage({ type: "syke_push_open", ts: Date.now() });
            } catch {}
            return client.focus();
          }
        }
        if (self.clients.openWindow) {
          return self.clients.openWindow(targetUrl);
        }
        return undefined;
      })
  );
});
