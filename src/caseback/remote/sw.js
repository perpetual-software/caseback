'use strict';

// Static-shell-only Service Worker. Never intercepts or caches /api/* responses.
const CACHE_PREFIX = 'caseback-remote-';
const CACHE = 'caseback-remote-shell-v7';
const SHELL = [
  '/',
  '/app.css',
  '/app.js',
  '/manifest.webmanifest',
  '/icon-180.png',
  '/icon-192.png',
  '/icon-512.png',
  '/icon-maskable-512.png',
];

self.addEventListener('install', event => {
  event.waitUntil(
    caches.open(CACHE).then(cache => cache.addAll(SHELL)).then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys()
      .then(keys =>
        Promise.all(
          keys
            .filter(k => k.startsWith(CACHE_PREFIX) && k !== CACHE)
            .map(k => caches.delete(k))
        )
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', event => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith('/api/')) return;
  if (req.mode !== 'navigate' && !SHELL.includes(url.pathname)) return;

  // Network-first so updates arrive immediately, falling back to cached shell when offline/502.
  const isRootNav = req.mode === 'navigate' && url.pathname === '/';
  const cacheKey = isRootNav ? '/' : url.pathname;
  const cacheable = SHELL.includes(cacheKey);
  const netReq = isRootNav ? new Request('/', {cache: 'no-store'}) : req;
  event.respondWith(
    fetch(netReq)
      .then(response => {
        if (response.ok && cacheable) {
          const copy = response.clone();
          caches.open(CACHE).then(cache => cache.put(cacheKey, copy)).catch(() => {});
          return response;
        }
        if (response.status >= 500) {
          const fallback = req.mode === 'navigate' ? '/' : url.pathname;
          return caches.match(fallback).then(cached => cached || response);
        }
        return response;
      })
      .catch(() =>
        caches.match(req.mode === 'navigate' ? '/' : url.pathname).then(c => c || Response.error())
      )
  );
});
