/* eslint-disable no-restricted-globals */
importScripts('/static/tunnel-dc-protocol.js');

self.addEventListener('install', function (event) {
  event.waitUntil(self.skipWaiting());
});

var tunnelPrefix = '';
var scopeReady = false;
/** Window client id of the bootstrap shell (holds RTCPeerConnection). */
var bridgeClientId = '';

function syncPrefixFromScope() {
  try {
    var p = new URL(self.registration.scope).pathname.replace(/\/$/, '');
    if (p) {
      tunnelPrefix = p;
      scopeReady = true;
    }
  } catch (_) {
    /* ignore */
  }
}

self.addEventListener('activate', function (event) {
  event.waitUntil(
    self.clients.claim().then(function () {
      syncPrefixFromScope();
    }),
  );
});

self.addEventListener('message', function (event) {
  var data = event.data;
  if (!data || typeof data !== 'object') return;
  if (data.type === 'egdesk-tunnel-init') {
    if (data.tunnelPrefix) {
      tunnelPrefix = data.tunnelPrefix;
      scopeReady = Boolean(tunnelPrefix);
    }
    event.source && event.source.postMessage({ type: 'egdesk-tunnel-init-ack' });
    return;
  }
  if (data.type === 'egdesk-bridge-host' && event.source && event.source.id) {
    bridgeClientId = event.source.id;
    syncPrefixFromScope();
    event.source.postMessage({ type: 'egdesk-bridge-host-ack' });
  }
});

function pathUnderTunnel(url) {
  if (!tunnelPrefix) return false;
  var p = new URL(url).pathname;
  return p === tunnelPrefix || p.startsWith(tunnelPrefix + '/');
}

function shouldBypass(url) {
  var u = new URL(url);
  if (u.searchParams.get('egdesk_transport') === 'legacy') return true;
  if (u.pathname.indexOf('/webrtc-bootstrap') >= 0) return true;
  if (u.pathname.endsWith('/egdesk-tunnel-sw.js')) return true;
  if (u.pathname.indexOf('/static/') === 0) return true;
  return false;
}

function tunnelPathFromUrl(url) {
  var u = new URL(url);
  var p = u.pathname;
  if (!tunnelPrefix || p.length < tunnelPrefix.length) return '/';
  var rest = p.slice(tunnelPrefix.length) || '/';
  if (!rest.startsWith('/')) rest = '/' + rest;
  var q = u.search || '';
  return rest + q;
}

async function pickBridgeClient() {
  if (bridgeClientId) {
    var pinned = await self.clients.get(bridgeClientId);
    if (pinned && pinned.url && pathUnderTunnel(pinned.url)) {
      return pinned;
    }
  }
  var clients = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
  var under = clients.filter(function (c) {
    return c.url && pathUnderTunnel(c.url);
  });
  if (!under.length) return null;
  var top = under.find(function (c) {
    return c.frameType === 'top-level';
  });
  return top || under[0];
}

async function bridgeFetch(request) {
  var controller = await pickBridgeClient();
  if (!controller) {
    return new Response('Tunnel bridge not ready', { status: 503, statusText: 'No bridge' });
  }

  return new Promise(function (resolve, reject) {
    var channel = new MessageChannel();
    var done = false;
    var timer = setTimeout(function () {
      if (done) return;
      done = true;
      reject(new Error('bridge timeout'));
    }, 300000);

    channel.port1.onmessage = function (ev) {
      var msg = ev.data;
      if (!msg || done) return;
      if (msg.type === 'egdesk-fetch-response') {
        done = true;
        clearTimeout(timer);
        var headers = new Headers(msg.headers || {});
        resolve(
          new Response(msg.body, {
            status: msg.status || 200,
            headers: headers,
          }),
        );
      } else if (msg.type === 'egdesk-fetch-error') {
        done = true;
        clearTimeout(timer);
        reject(new Error(msg.message || 'fetch failed'));
      }
    };

    var headers = {};
    request.headers.forEach(function (v, k) {
      headers[k] = v;
    });

    var bodyPromise =
      request.method !== 'GET' && request.method !== 'HEAD'
        ? request.arrayBuffer()
        : Promise.resolve(null);
    bodyPromise
      .then(function (bodyBuf) {
        controller.postMessage(
          {
            type: 'egdesk-fetch',
            path: tunnelPathFromUrl(request.url),
            method: request.method,
            headers: headers,
            body: bodyBuf,
          },
          [channel.port2],
        );
      })
      .catch(reject);
  });
}

self.addEventListener('fetch', function (event) {
  if (!scopeReady || !pathUnderTunnel(event.request.url)) return;
  if (shouldBypass(event.request.url)) return;
  if (event.request.method === 'OPTIONS') return;
  event.respondWith(
    bridgeFetch(event.request).catch(function (err) {
      return new Response(String(err && err.message ? err.message : err), {
        status: 502,
      });
    }),
  );
});