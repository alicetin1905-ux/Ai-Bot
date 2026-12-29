"use strict";
// Alleen de pagina zelf wordt bewaard, zodat de app ook zonder internet opent.
// Koersen en botstatus gaan hier nooit doorheen: die mogen niet ongemerkt verouderen.
const CACHE = "ai-bot-app-2";
const FILES = ["./", "dashboard.js", "manifest.webmanifest", "icons/app-192.png"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(FILES)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", (event) => event.waitUntil(
  caches.keys().then((keys) => Promise.all(keys.filter((key) => key !== CACHE).map((key) => caches.delete(key))))
    .then(() => self.clients.claim())));
self.addEventListener("fetch", (event) => {
  const { request } = event;
  if (request.method !== "GET" || new URL(request.url).origin !== self.location.origin) return;
  // Eerst het netwerk, zodat updates direct doorkomen.
  event.respondWith(fetch(request).then((response) => {
    if (response.ok) {
      const copy = response.clone();
      event.waitUntil(caches.open(CACHE).then((cache) => cache.put(request, copy)));
    }
    return response;
  }).catch(async () => (await caches.match(request, { ignoreSearch: true })) ?? Response.error()));
});
