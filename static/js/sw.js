/*
 * MediSlot service worker.
 *
 * Scope: "/" (served from /sw.js by core.views.service_worker).
 *
 * Privacy rule: NO patient, clinician, admin, login, OTP, record or PDF
 * response is ever cached. Only public static assets (CSS/JS/icons) are
 * cached, and only as a network-first fallback so the app can still render
 * its offline notice. Booking and verification always require the network.
 */
"use strict";

var CACHE_NAME = "medislot-shell-v1";
var STATIC_ASSETS = [
  "/static/css/app.css",
  "/static/js/app.js",
  "/static/icons/icon-192.png",
  "/static/icons/icon-512.png",
  "/static/icons/apple-touch-icon.png"
];

var OFFLINE_HTML =
  "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">" +
  "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">" +
  "<title>Offline - MediSlot</title>" +
  "<style>body{margin:0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;" +
  "background:#f6f8f8;color:#0f172a;display:grid;place-items:center;min-height:100vh;padding:24px}" +
  ".box{max-width:420px;background:#fff;border:1px solid #dbe4e3;border-radius:16px;" +
  "padding:28px;text-align:center;box-shadow:0 20px 40px -24px rgba(15,23,42,.35)}" +
  "h1{font-size:1.25rem;margin:0 0 8px}p{margin:0 0 18px;color:#5b6b73;line-height:1.55}" +
  "button{font:inherit;font-weight:650;padding:10px 18px;border:0;border-radius:10px;" +
  "background:#0f766e;color:#fff;cursor:pointer}</style></head>" +
  "<body><div class=\"box\"><h1>You're offline</h1>" +
  "<p>MediSlot needs an internet connection to book appointments, verify codes and load records. " +
  "Your saved data is not stored on this device.</p>" +
  "<button type=\"button\" onclick=\"location.reload()\">Try again</button></div></body></html>";

self.addEventListener("install", function (event) {
  event.waitUntil(
    caches.open(CACHE_NAME).then(function (cache) {
      return Promise.all(
        STATIC_ASSETS.map(function (url) {
          return cache.add(new Request(url, { cache: "reload" })).catch(function () {});
        })
      );
    }).then(function () {
      return self.skipWaiting();
    })
  );
});

self.addEventListener("activate", function (event) {
  event.waitUntil(
    caches.keys().then(function (keys) {
      return Promise.all(
        keys.map(function (key) {
          if (key !== CACHE_NAME && key.indexOf("medislot-") === 0) {
            return caches.delete(key);
          }
          return null;
        })
      );
    }).then(function () {
      return self.clients.claim();
    })
  );
});

self.addEventListener("fetch", function (event) {
  var request = event.request;
  if (request.method !== "GET") return;

  var url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  // App pages: always hit the network. Never cache HTML or clinical pages.
  if (request.mode === "navigate") {
    event.respondWith(
      fetch(request).catch(function () {
        return new Response(OFFLINE_HTML, {
          status: 503,
          statusText: "Offline",
          headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" }
        });
      })
    );
    return;
  }

  // Public static assets: network-first, cached copy only as offline fallback.
  if (url.pathname.indexOf("/static/") === 0) {
    event.respondWith(
      fetch(request).then(function (response) {
        if (response && response.ok) {
          var copy = response.clone();
          caches.open(CACHE_NAME).then(function (cache) {
            cache.put(request, copy);
          }).catch(function () {});
        }
        return response;
      }).catch(function () {
        return caches.match(request).then(function (cached) {
          return cached || new Response("", { status: 504, statusText: "Offline" });
        });
      })
    );
    return;
  }

  // Everything else (records, PDFs, admin, OTP, auth): plain network, no cache.
});
