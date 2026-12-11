/* Keep the application and its last usable response available offline. */
"use strict";

const CACHE_NAME = "mission-control-v2";
const SNAPSHOT_URL = "/api/mission/snapshot";
const DASHBOARD_URL = "/api/mission/dashboard";
const APP_FILES = ["./", "index.html", "app.js", "style.css", "manifest.webmanifest", "sw.js",
  "icon.svg", "dashboard.js", "demo.html"];

self.addEventListener("install", event => {
  event.waitUntil(caches.open(CACHE_NAME).then(cache => cache.addAll(APP_FILES))
    .then(() => self.skipWaiting()));
});

self.addEventListener("activate", event => {
  event.waitUntil(self.clients.claim());
});

async function offlineCopy(response) {
  const headers = new Headers(response.headers);
  headers.set("X-Mission-Offline", "1");
  return new Response(await response.blob(), { status: 200, headers });
}

async function networkData(request, key) {
  const cache = await caches.open(CACHE_NAME);
  try {
    const response = await fetch(request);
    if (!response.ok) return response;
    const copy = response.clone();
    try {
      const body = await copy.clone().json();
      if (key === SNAPSHOT_URL || body.as_of) await cache.put(key, copy);
    } catch {
      // Keep the previously saved response if validation or cache storage fails.
    }
    return response;
  } catch {
    const saved = await cache.match(key);
    return saved ? offlineCopy(saved) : Response.error();
  }
}

self.addEventListener("fetch", event => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET" || url.origin !== self.location.origin) return;
  if (url.pathname === DASHBOARD_URL || url.pathname === SNAPSHOT_URL) {
    event.respondWith(networkData(event.request, url.pathname));
    return;
  }
  event.respondWith(caches.open(CACHE_NAME).then(async cache => {
    const saved = await cache.match(event.request, { ignoreSearch: event.request.mode === "navigate" });
    return saved || fetch(event.request);
  }));
});

// The screens API has its own browser snapshot store. Retire the previous dashboard response.
self.addEventListener("activate", event => {
  event.waitUntil(caches.open(CACHE_NAME).then(cache => cache.delete(DASHBOARD_URL)));
});

// Refresh the cached dashboard script when this service worker updates.
APP_FILES[APP_FILES.indexOf("dashboard.js")] =
  new Request(new URL("dashboard.js", self.location.href), { cache: "reload" });
// Refresh dashboard entry pages so installed copies also expose the prior-art screen.
for (const page of ["./", "index.html", "demo.html"]) {
  APP_FILES[APP_FILES.indexOf(page)] =
    new Request(new URL(page, self.location.href), { cache: "reload" });
}
APP_FILES.push("prior-art.html", "prior-art.js", "prior-art.css",
  "welcome.html", "welcome.js", "help.js", "help_test.html");

// Route Fix-it requests straight to the loopback server.
APP_FILES[APP_FILES.indexOf("sw.js")] =
  new Request(new URL("sw.js", self.location.href), { cache: "reload" });

// Keep Conductor status live, including after installing an updated dashboard.
self.addEventListener("activate", event => {
  event.waitUntil(caches.open(CACHE_NAME).then(cache => cache.delete("/api/mission/conductor")));
});

// Refresh the shared version header and each page that loads it.
for (const page of ["versions.js", "welcome.html", "prior-art.html"]) {
  const entry = new Request(new URL(page, self.location.href), { cache: "reload" });
  const index = APP_FILES.indexOf(page);
  if (index < 0) APP_FILES.push(entry);
  else APP_FILES[index] = entry;
}

// Refresh dashboard.js for installed dashboards when panel support ships.
// The install handler above reloads it when this worker changes.
