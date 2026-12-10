/*
 * Screens web player: service worker.
 *
 * The player stores the videos itself (player.js) and normally plays them
 * straight from there. This is for a start with no network, and for a screen
 * that won't play a stored file directly.
 *
 * - Videos (/media/, /uploaded/, /splash/): served from the cache when the
 *   player has stored them, including range requests (video elements ask for
 *   byte ranges). Otherwise from the network.
 * - The player's own files (/tv/): network first, cache as the fallback, so
 *   an update arrives on the next load but a reload still works with no
 *   network, or with a server that errors or doesn't answer.
 * - Everything else (/api/ etc.) is left alone.
 */
'use strict';

var MEDIA_CACHE = 'screens-media-v1';
var SHELL_CACHE = 'screens-shell-v1';
var SHELL_FILES = ['./', './index.html', './mp4.js', './player.js'];
var SHELL_WAIT_MS = 5000;    // how long the server gets before the saved copy is used
var SHELL_LATE_MS = 30000;   // how long a late answer is still waited for, to save it

self.addEventListener('install', function (event) {
  self.skipWaiting();
  event.waitUntil(caches.open(SHELL_CACHE).then(function (c) { return c.addAll(SHELL_FILES); }).catch(function () {}));
});

self.addEventListener('activate', function (event) {
  event.waitUntil(self.clients.claim());
});

function isMedia(url) {
  return url.pathname.indexOf('/media/') === 0 ||
         url.pathname.indexOf('/uploaded/') === 0 ||
         url.pathname.indexOf('/splash/') === 0;
}

self.addEventListener('fetch', function (event) {
  var req = event.request;
  if (req.method !== 'GET') return;
  var url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (isMedia(url)) {
    event.respondWith(serveMedia(req));
  } else if (url.pathname.indexOf('/tv/') === 0) {
    event.respondWith(serveShell(event));
  }
});

function cacheKey(url) {
  var u = new URL(url);
  u.hash = '';
  return u.href;
}

function serveMedia(req) {
  var key = cacheKey(req.url);
  return caches.open(MEDIA_CACHE).then(function (cache) {
    return cache.match(key).then(function (hit) {
      // Tell the player, so it can report whether videos come from here.
      // (A download by the player itself isn't a video being played.)
      if (req.destination === 'video') {
        self.clients.matchAll().then(function (list) {
          list.forEach(function (c) { c.postMessage({ type: 'media', stored: !!hit }); });
        });
      }
      return hit ? fromCache(hit, req.headers.get('range')) : fetch(req);
    });
  });
}

/** Answer a (possibly ranged) request from a cached full response. */
function fromCache(hit, range) {
  return hit.blob().then(function (blob) {
    var type = hit.headers.get('Content-Type') || 'video/mp4';
    var size = blob.size;
    if (!range) {
      return new Response(blob, {
        status: 200,
        headers: { 'Content-Type': type, 'Content-Length': String(size), 'Accept-Ranges': 'bytes' }
      });
    }
    var m = /bytes=(\d*)-(\d*)/.exec(range);
    var start = m && m[1] ? parseInt(m[1], 10) : 0;
    var end = m && m[2] ? parseInt(m[2], 10) : size - 1;
    if (m && !m[1] && m[2]) { start = Math.max(0, size - parseInt(m[2], 10)); end = size - 1; } // suffix range
    end = Math.min(end, size - 1);
    if (start > end || start >= size) {
      return new Response('', { status: 416, headers: { 'Content-Range': 'bytes */' + size } });
    }
    return new Response(blob.slice(start, end + 1), {
      status: 206,
      headers: {
        'Content-Type': type,
        'Content-Length': String(end - start + 1),
        'Content-Range': 'bytes ' + start + '-' + end + '/' + size,
        'Accept-Ranges': 'bytes'
      }
    });
  });
}

function serveShell(event) {
  var req = event.request;
  var net = fetchShell(req);
  // Keep going after a slow start, so the new copy is there for the next load.
  event.waitUntil(new Promise(function (done) {
    setTimeout(done, SHELL_LATE_MS);
    net.then(done, done);
  }));
  return new Promise(function (resolve, reject) {
    setTimeout(function () { reject(new Error('no answer yet')); }, SHELL_WAIT_MS);
    net.then(function (res) {
      // 429 is what Cloud Run sends when it has no room for the request.
      if (res.status >= 500 || res.status === 429) reject(new Error('server error'));
      else resolve(res);
    }, reject);
  }).catch(function () {
    return savedShell(req).then(function (hit) { return hit || net; });
  });
}

/** The server's answer. A good one is saved, once all of it has arrived. */
function fetchShell(req) {
  return fetch(req).then(function (res) {
    if (!res.ok) return res;
    var copy = res.clone();
    return res.clone().blob().then(function () {
      caches.open(SHELL_CACHE).then(function (c) { return c.put(req, copy); }).catch(function () {});
      return res;
    });
  });
}

/** This file as it was last time. Any /tv/ address is the same page. */
function savedShell(req) {
  return caches.match(req).then(function (hit) {
    return hit || (req.destination === 'document' ? caches.match('./index.html') : undefined);
  });
}
