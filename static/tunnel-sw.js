/* eslint-disable no-restricted-globals */
importScripts('/static/tunnel-dc-protocol.js');

self.addEventListener('install', function (event) {
  event.waitUntil(self.skipWaiting());
});

var tunnelPrefix = '';
var scopeReady = false;
/** Window client id of the bootstrap shell (holds RTCPeerConnection). */
var bridgeClientId = '';
/** True when the shell reports an open RTCDataChannel. */
var bridgeDcOpen = false;

/** Max wait for shell → DC reply before falling back to network. */
var BRIDGE_REPLY_MS = 12000;
var BRIDGE_REPLY_POST_MS = 120000;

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
    bridgeDcOpen = false;
    syncPrefixFromScope();
    event.source.postMessage({ type: 'egdesk-bridge-host-ack' });
    return;
  }
  if (data.type === 'egdesk-bridge-dc') {
    if (event.source && bridgeClientId && event.source.id === bridgeClientId) {
      bridgeDcOpen = Boolean(data.open);
    }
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

/** Reload / top-level document navigation → let network serve a fresh bootstrap shell. */
async function isTopLevelDocumentNavigation(event) {
  if (event.request.mode !== 'navigate') {
    return false;
  }
  if (event.request.destination && event.request.destination !== 'document') {
    return false;
  }
  if (!event.clientId) {
    return true;
  }
  var client = await self.clients.get(event.clientId);
  if (!client) {
    return true;
  }
  return client.frameType !== 'nested';
}

async function pickBridgeClient() {
  if (bridgeClientId) {
    var pinned = await self.clients.get(bridgeClientId);
    if (pinned && pinned.url && pathUnderTunnel(pinned.url)) {
      return pinned;
    }
  }
  return null;
}

async function bridgeIsLive() {
  if (!bridgeClientId || !bridgeDcOpen) {
    return false;
  }
  var client = await pickBridgeClient();
  return Boolean(client);
}

function networkFetch(request) {
  return fetch(request);
}

function bridgeFetch(request, timeoutMs) {
  return new Promise(function (resolve, reject) {
    pickBridgeClient()
      .then(function (controller) {
        if (!controller) {
          reject(new Error('no bridge client'));
          return;
        }

        var channel = new MessageChannel();
        var done = false;

        function finish(err, response) {
          if (done) return;
          done = true;
          clearTimeout(timer);
          try {
            channel.port1.close();
          } catch (_) {
            /* ignore */
          }
          if (err) reject(err);
          else resolve(response);
        }

        var timer = setTimeout(function () {
          console.warn(
            '[egdesk-sw] bridge timeout',
            request.method,
            tunnelPathFromUrl(request.url),
            timeoutMs + 'ms',
          );
          finish(new Error('bridge timeout'));
        }, timeoutMs);

        channel.port1.onmessage = function (ev) {
          var msg = ev.data;
          if (!msg || done) return;
          if (msg.type === 'egdesk-fetch-response') {
            var headers = new Headers(msg.headers || {});
            finish(null, new Response(msg.body, { status: msg.status || 200, headers: headers }));
          } else if (msg.type === 'egdesk-fetch-error') {
            console.warn(
              '[egdesk-sw] bridge error',
              request.method,
              tunnelPathFromUrl(request.url),
              msg.message || 'fetch failed',
              msg.bridgeReqId || '',
            );
            finish(new Error(msg.message || 'fetch failed'));
          }
        };

        channel.port1.onmessageerror = function () {
          finish(new Error('bridge port error'));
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
            if (done) return;
            var bridgeReqId =
              'sw_' +
              Math.random().toString(36).slice(2) +
              Date.now().toString(36);
            var tunnelPath = tunnelPathFromUrl(request.url);
            var bodyLen = bodyBuf ? bodyBuf.byteLength : 0;
            console.log(
              '[egdesk-sw] bridge',
              bridgeReqId,
              request.method,
              tunnelPath,
              'body_len=' + bodyLen,
            );
            controller.postMessage(
              {
                type: 'egdesk-fetch',
                bridgeReqId: bridgeReqId,
                path: tunnelPath,
                method: request.method,
                headers: headers,
                body: bodyBuf,
              },
              [channel.port2],
            );
          })
          .catch(function (err) {
            finish(err);
          });
      })
      .catch(reject);
  });
}

async function handleTunnelFetch(event) {
  if (await isTopLevelDocumentNavigation(event)) {
    bridgeDcOpen = false;
    return networkFetch(event.request);
  }

  if (!(await bridgeIsLive())) {
    return networkFetch(event.request);
  }

  var bridgeMs =
    event.request.method === 'GET' || event.request.method === 'HEAD'
      ? BRIDGE_REPLY_MS
      : BRIDGE_REPLY_POST_MS;
  try {
    return await bridgeFetch(event.request, bridgeMs);
  } catch (_) {
    return networkFetch(event.request);
  }
}

self.addEventListener('fetch', function (event) {
  if (!scopeReady || !pathUnderTunnel(event.request.url)) return;
  if (shouldBypass(event.request.url)) return;
  if (event.request.method === 'OPTIONS') return;
  event.respondWith(handleTunnelFetch(event));
});