"use strict";
// Rings for iris-app. A push carries no text (its service must not learn any), so the words
// are asked for over the tailnet; without the tailnet the notification just says to look.

const SHELL = ["/", "/app.js", "/style.css", "/manifest.json", "/icon.png"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open("shell").then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

// The page itself, so that opening it off the tailnet says so instead of failing to load.
self.addEventListener("fetch", (event) => {
  const path = new URL(event.request.url).pathname;
  if (event.request.method !== "GET" || !SHELL.includes(path)) return;
  event.respondWith((async () => {
    const cache = await caches.open("shell");
    try {
      const reply = await fetch(event.request, { signal: AbortSignal.timeout(4000) });
      if (reply.ok) await cache.put(path, reply.clone());
      if (reply.status < 500) return reply;
      return await cache.match(path) || reply;
    } catch {
      return await cache.match(path) || Response.error();
    }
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
