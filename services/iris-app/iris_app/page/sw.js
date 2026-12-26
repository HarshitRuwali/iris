"use strict";
// Rings for iris-app. A push carries no text (its service must not learn any), so the words
// are asked for over the tailnet; without the tailnet the notification just says to look.

const VERSION = "@VERSION@"; // changes with any file of the page
const SHELL = ["/", "/app.js", "/style.css", "/manifest.json", "/icon.png"];

self.addEventListener("install", (event) => {
  const files = SHELL.map((path) => new Request(path, { cache: "reload" }));
  event.waitUntil(caches.open(VERSION).then((c) => c.addAll(files)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", (event) => event.waitUntil((async () => {
  for (const name of await caches.keys()) if (name !== VERSION) await caches.delete(name);
  await self.clients.claim();
})()));

// The page opens from the phone's own copy, at once and also off the tailnet (it then says
// so). A new version comes with a new worker; the page starts again when it has taken over.
self.addEventListener("fetch", (event) => {
  const path = new URL(event.request.url).pathname;
  if (event.request.method !== "GET" || !SHELL.includes(path)) return;
  event.respondWith((async () => {
    const cache = await caches.open(VERSION);
    const kept = await cache.match(path);
    if (kept) return kept;
    const reply = await fetch(event.request);
    if (reply.ok) event.waitUntil(cache.put(path, reply.clone()));
    return reply;
  })());
});

self.addEventListener("push", (event) => event.waitUntil((async () => {
  let title = "Iris has something for you";
  let tag = "iris"; // one notification of each kind: a finished job does not hide a question
  let body = "";
  try {
    const reply = await fetch("/v1/notice", { signal: AbortSignal.timeout(5000) });
    if (reply.ok) {
      const notice = await reply.json();
      title = notice.title || title;
      tag = notice.tag || tag;
      if (notice.waiting && tag !== "ask") body = `${notice.waiting} waiting for your yes`;
    }
  } catch { /* off the tailnet: the general words do */ }
  await self.registration.showNotification(title, { body, tag, renotify: true, icon: "/icon.png" });
})()));

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil((async () => {
    const [open] = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    return open ? open.focus() : self.clients.openWindow("/");
  })());
});
