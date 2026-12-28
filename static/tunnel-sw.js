/* eslint-disable no-restricted-globals */
importScripts('/static/tunnel-dc-protocol.js');

self.addEventListener('install', function (event) {
  event.waitUntil(self.skipWaiting());
});

var tunnelPrefix = '';
var scopeReady = false;
var swTunnelId = '';
var swDefaultProject = '';
/** Window client id of the bootstrap shell (holds RTCPeerConnection). */
var bridgeClientId = '';
/** Shell-reported DC state (hint only; bridge still attempted when client exists). */
var bridgeDcOpen = false;
/** Shell is rebuilding signaling / WebRTC; hold fetches instead of failing immediately. */
var bridgeReconnecting = false;

/** Max wait for shell → DC reply before failing the fetch (not Render proxy). */
var BRIDGE_REPLY_MS = 12000;
var BRIDGE_REPLY_POST_MS = 120000;
/** Boot grace: WebRTC shell may still be registering bridge-host after SW activate. */
var BRIDGE_HOST_GRACE_MS = 5000;
/** Wait for the shell to restore the data channel after a drop. */
var BRIDGE_RECONNECT_WAIT_MS = 20000;

/** Content-hashed immutable Next prod static chunks — safe to cache across reloads. */
var NEXT_STATIC_CACHE = 'egdesk-tunnel-next-static-v2';

function syncPrefixFromScope() {
  try {
    var m = (self.location && self.location.pathname || '').match(/^\/t\/([^/]+)\//);
    if (m && m[1]) {
      swTunnelId = decodeURIComponent(m[1]);
    }
    var p = new URL(self.registration.scope).pathname.replace(/\/$/, '');
    tunnelPrefix = p || '/';
    scopeReady = true;
  } catch (_) {
    /* ignore */
  }
}

// Restore tunnelPrefix / scopeReady immediately when the browser wakes a terminated SW.
syncPrefixFromScope();

function notifyClientsSwActivated() {
  return self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(function (clients) {
    clients.forEach(function (c) {
      if (c.url && pathUnderTunnel(c.url) && c.frameType === 'top-level') {
        c.postMessage({ type: 'egdesk-sw-activate' });
      }
    });
  });
}

self.addEventListener('activate', function (event) {
  event.waitUntil(
    caches
      .keys()
      .then(function (keys) {
        return Promise.all(
          keys
            .filter(function (k) {
              return k.indexOf('egdesk-tunnel-next-static-') === 0 && k !== NEXT_STATIC_CACHE;
            })
            .map(function (k) {
              return caches.delete(k);
            }),
        );
      })
      .catch(function () {
        /* ignore */
      })
      .then(function () {
        return self.clients.claim();
      })
      .then(function () {
        syncPrefixFromScope();
        bridgeClientId = '';
        bridgeDcOpen = false;
        bridgeReconnecting = false;
        return notifyClientsSwActivated();
      }),
  );
});

self.addEventListener('message', function (event) {
  var data = event.data;
  if (!data || typeof data !== 'object') return;
  if (data.type === 'egdesk-tunnel-init') {
    if (typeof data.tunnelPrefix === 'string') {
      var norm = data.tunnelPrefix.replace(/\/$/, '');
      tunnelPrefix = norm || '/';
      scopeReady = true;
    }
    if (data.tunnelId) {
      swTunnelId = String(data.tunnelId);
    }
    if (typeof data.defaultProject === 'string' && data.defaultProject.trim()) {
      swDefaultProject = data.defaultProject.trim();
    }
    event.source && event.source.postMessage({ type: 'egdesk-tunnel-init-ack' });
    return;
  }
  if (data.type === 'egdesk-bridge-host' && event.source && event.source.id) {
    var replaced = bridgeClientId && bridgeClientId !== event.source.id;
    bridgeClientId = event.source.id;
    if (replaced) {
      bridgeDcOpen = false;
      bridgeReconnecting = false;
    }
    syncPrefixFromScope();
    console.log('[egdesk-sw] bridge-host registered client=' + bridgeClientId);
    event.source.postMessage({ type: 'egdesk-bridge-host-ack' });
    return;
  }
  if (data.type === 'egdesk-bridge-dc') {
    if (event.source && event.source.id) {
      if (!bridgeClientId && data.open) {
        bridgeClientId = event.source.id;
        bridgeDcOpen = true;
        bridgeReconnecting = Boolean(data.reconnecting);
        syncPrefixFromScope();
        console.log('[egdesk-sw] bridge-host self-healed from dc heartbeat client=' + bridgeClientId);
      } else if (bridgeClientId && event.source.id === bridgeClientId) {
        bridgeDcOpen = Boolean(data.open);
        bridgeReconnecting = Boolean(data.reconnecting);
      }
    }
  }
});

function pathUnderTunnel(url) {
  if (!scopeReady || !tunnelPrefix) return false;
  var u = new URL(url);
  if (self.location && u.origin !== self.location.origin) return false;
  if (tunnelPrefix === '/') return true;
  var p = u.pathname;
  return p === tunnelPrefix || p.startsWith(tunnelPrefix + '/');
}

function shouldBypass(url) {
  var u = new URL(url);
  if (u.searchParams.get('egdesk_transport') === 'legacy') return true;
  if (u.pathname.indexOf('/webrtc-bootstrap') >= 0) return true;
  if (u.pathname.endsWith('/egdesk-tunnel-sw.js')) return true;
  if (u.pathname.indexOf('/static/') === 0) return true;
  // Gateway-handled OAuth bounce / callback routes must hit Render directly, never the WebRTC bridge.
  if (u.pathname.indexOf('/visitor-auth/') >= 0) return true;
  return false;
}

function tunnelPathFromUrl(url) {
  var u = new URL(url);
  var p = u.pathname;
  var rest = p;
  if (tunnelPrefix && tunnelPrefix !== '/') {
    if (p.length < tunnelPrefix.length) return '/';
    rest = p.slice(tunnelPrefix.length) || '/';
  } else {
    if (swTunnelId) {
      var tPrefix = '/t/' + swTunnelId;
      if (p === tPrefix) {
        rest = '/';
      } else if (p.startsWith(tPrefix + '/')) {
        rest = p.slice(tPrefix.length) || '/';
      }
    }
    if (!rest.startsWith('/')) rest = '/' + rest;
    // Mirror custom_domain_path.inject_custom_domain_project_path:
    // on root-scope custom domains, prefix bare paths (e.g. /_next/static/..., /api/...)
    // with /p/{defaultProject} so desktop routes them to the hosted project instead of MCP 403.
    var pm = rest.match(/^\/p\/([^/]+)/);
    if (pm && pm[1] && !swDefaultProject) {
      swDefaultProject = pm[1];
    } else if (
      swDefaultProject &&
      !rest.startsWith('/p/') &&
      rest !== '/p' &&
      !rest.startsWith('/visitor-auth/') &&
      !rest.startsWith('/t/')
    ) {
      rest = '/p/' + swDefaultProject + (rest === '/' ? '' : rest);
    }
  }
  if (!rest.startsWith('/')) rest = '/' + rest;
  var q = u.search || '';
  return rest + q;
}

/** Next @egdesk/next-api-plugin MCP proxies — must use WebRTC bridge, never Render HTTP. */
function isEgdeskMcpProxyPath(tunnelPath) {
  if (!tunnelPath || typeof tunnelPath !== 'string') return false;
  var pathOnly = tunnelPath.split('?')[0];
  return pathOnly.indexOf('__') >= 0 && pathOnly.indexOf('_proxy') >= 0;
}

/** Safe to fall back to gateway WSS when browser↔provider DC bridge is down. */
function isNextStaticTunnelPath(tunnelPath) {
  if (!tunnelPath || typeof tunnelPath !== 'string') return false;
  var pathOnly = tunnelPath.split('?')[0];
  return pathOnly.indexOf('/_next/static/') >= 0;
}

function isStaticLegacyFallbackPath(tunnelPath) {
  if (!tunnelPath || typeof tunnelPath !== 'string') return false;
  var pathOnly = tunnelPath.split('?')[0].toLowerCase();
  if (pathOnly.indexOf('/_next/static/') >= 0) return true;
  if (pathOnly.indexOf('/_next/image') >= 0) return true;
  if (pathOnly.indexOf('/static/') >= 0) return true;
  if (/\.(js|css|map|woff2?|ttf|ico|png|jpe?g|webp|svg|gif)(\?|$)/.test(pathOnly)) return true;
  return false;
}

/**
 * SSE / long-poll detection (used for WebRTC DC streaming and fallback).
 * Matches tunnel-stream-request.ts / TunnelDcProtocol.isStreamHttpRequest.
 */
function isSseStreamRequest(request, tunnelPath) {
  if (isEgdeskMcpProxyPath(tunnelPath)) {
    return false;
  }
  var headers = {};
  request.headers.forEach(function (v, k) {
    headers[k] = v;
  });
  var Proto = self.TunnelDcProtocol;
  if (Proto && Proto.isStreamHttpRequest) {
    return Proto.isStreamHttpRequest(request.method, tunnelPath, headers);
  }
  return false;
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

/**
 * Only the bootstrap shell (egdesk-bridge-host) may answer egdesk-fetch.
 * Do not fall back to arbitrary top-level tunnel tabs — they may be bridged
 * app HTML without tunnel-browser-client.js.
 */
async function pickBridgeClient() {
  if (!bridgeClientId) {
    return null;
  }
  var pinned = await self.clients.get(bridgeClientId);
  if (pinned && pinned.url && pathUnderTunnel(pinned.url)) {
    return pinned;
  }
  console.warn('[egdesk-sw] bridge host client gone — clearing pin', bridgeClientId);
  bridgeClientId = '';
  bridgeDcOpen = false;
  bridgeReconnecting = false;
  return null;
}

async function waitForBridgeDcOpen(timeoutMs) {
  var step = 100;
  var waited = 0;
  while (waited <= timeoutMs) {
    if (bridgeDcOpen) {
      return true;
    }
    if (!bridgeClientId && waited >= BRIDGE_HOST_GRACE_MS) {
      return false;
    }
    await delayMs(step);
    waited += step;
  }
  return Boolean(bridgeDcOpen);
}

function delayMs(ms) {
  return new Promise(function (resolve) {
    setTimeout(resolve, ms);
  });
}

/** Poll for shell bridge-host registration (avoids 0ms fail-fast during WebRTC bootstrap). */
async function pickBridgeClientWithGrace() {
  var step = 50;
  var waited = 0;
  var prompted = false;
  while (waited <= BRIDGE_HOST_GRACE_MS) {
    var client = await pickBridgeClient();
    if (client) {
      if (waited > 0) {
        console.log('[egdesk-sw] bridge host ready after ' + waited + 'ms wait');
      }
      return client;
    }
    if (!prompted) {
      prompted = true;
      syncPrefixFromScope();
      void notifyClientsSwActivated();
    }
    if (waited >= BRIDGE_HOST_GRACE_MS) {
      break;
    }
    await delayMs(step);
    waited += step;
  }
  return null;
}

function networkFetch(request) {
  return fetch(request);
}

function egdeskTrace(requestId, hop, detail) {
  var extra = detail ? ' ' + String(detail) : '';
  console.log('[egdesk-trace] request_id=' + requestId + ' hop=' + hop + ' t=' + Date.now() + extra);
}

function bridgeFailureResponse(request, err, reason) {
  var msg = err && err.message ? err.message : String(err);
  return new Response(
    JSON.stringify({
      error: 'egdesk_tunnel_bridge_failed',
      reason: reason || 'bridge_error',
      message: msg,
      path: tunnelPathFromUrl(request.url),
    }),
    {
      status: 502,
      headers: { 'content-type': 'application/json' },
    },
  );
}

function noBridgeHostResponse(request, detail) {
  var tunnelPath = tunnelPathFromUrl(request.url);
  void notifyClientsSwActivated();
  return new Response(
    JSON.stringify({
      error: 'egdesk_tunnel_bridge_failed',
      reason: 'no_bridge_host',
      message:
        detail ||
        'WebRTC bootstrap shell is not registered. Reload this tunnel tab (hard refresh).',
      reload_shell: true,
      path: tunnelPath,
    }),
    {
      status: 502,
      headers: {
        'content-type': 'application/json',
        'X-Egdesk-Reload-Shell': '1',
      },
    },
  );
}

function proxyRequiresWebrtcResponse(tunnelPath, reason) {
  console.warn('[egdesk-sw] __*_proxy blocked from Render fallback', tunnelPath, reason);
  return new Response(
    JSON.stringify({
      error: 'egdesk_tunnel_proxy_requires_webrtc',
      reason: reason || 'bridge_not_ready',
      message:
        'This MCP proxy request must be served over the WebRTC data channel (reload the tunnel tab if the bridge died). It cannot fall back to the public tunnel without an API key.',
      path: tunnelPath,
    }),
    {
      status: 502,
      headers: { 'content-type': 'application/json' },
    },
  );
}

function bridgeFetch(request, timeoutMs) {
  return new Promise(function (resolve, reject) {
    if (!bridgeClientId) {
      reject(new Error('no_bridge_host'));
      return;
    }
    pickBridgeClient()
      .then(function (controller) {
        if (!controller) {
          reject(new Error('no_bridge_host'));
          return;
        }

        var channel = new MessageChannel();
        var settled = false;
        var portClosed = false;
        var streaming = false;
        var streamController = null;
        var streamChunkQueue = [];
        var streamEndPending = false;
        var bridgeReqId = '';

        function chunkToUint8(body) {
          if (!body) return null;
          if (body instanceof Uint8Array) return body;
          if (body instanceof ArrayBuffer) return new Uint8Array(body);
          return new Uint8Array(body);
        }

        function flushStreamQueue() {
          if (!streamController) return;
          while (streamChunkQueue.length) {
            var queued = streamChunkQueue.shift();
            try {
              streamController.enqueue(queued);
            } catch (_) {
              streamChunkQueue.length = 0;
              break;
            }
          }
          if (streamEndPending) {
            try {
              streamController.close();
            } catch (_) {
              /* ignore */
            }
            streamEndPending = false;
            closePort();
          }
        }

        function enqueueStreamChunk(body) {
          var chunk = chunkToUint8(body);
          if (!chunk || !chunk.byteLength) return;
          if (!streamController) {
            streamChunkQueue.push(chunk);
            return;
          }
          try {
            streamController.enqueue(chunk);
          } catch (_) {
            /* stream closed */
          }
        }

        function closePort() {
          if (portClosed) return;
          portClosed = true;
          clearTimeout(timer);
          try {
            channel.port1.close();
          } catch (_) {
            /* ignore */
          }
        }

        function deliverResponse(response) {
          if (settled) return;
          settled = true;
          resolve(response);
        }

        function finishError(err) {
          closePort();
          if (!settled) reject(err);
        }

        var timer = setTimeout(function () {
          if (streaming) return;
          console.warn(
            '[egdesk-sw] bridge timeout',
            request.method,
            tunnelPathFromUrl(request.url),
            timeoutMs + 'ms',
            'bridge_dc_open=' + bridgeDcOpen,
          );
          finishError(new Error('bridge timeout'));
        }, timeoutMs);

        channel.port1.onmessage = function (ev) {
          var msg = ev.data;
          if (!msg || portClosed) return;
          if (msg.type === 'egdesk-fetch-stream-start') {
            streaming = true;
            clearTimeout(timer);
            var streamHeaders = new Headers(msg.headers || {});
            egdeskTrace(
              msg.bridgeReqId || bridgeReqId,
              'sw_stream_start',
              'status=' + (msg.status || 200),
            );
            var readable = new ReadableStream({
              start: function (ctrl) {
                streamController = ctrl;
                flushStreamQueue();
              },
              cancel: function () {
                try {
                  controller.postMessage({
                    type: 'egdesk-stream-cancel',
                    bridgeReqId: msg.bridgeReqId || bridgeReqId,
                  });
                } catch (_) {
                  /* ignore */
                }
              },
            });
            deliverResponse(
              new Response(readable, { status: msg.status || 200, headers: streamHeaders }),
            );
          } else if (msg.type === 'egdesk-fetch-stream-chunk') {
            enqueueStreamChunk(msg.body);
          } else if (msg.type === 'egdesk-fetch-stream-end') {
            egdeskTrace(msg.bridgeReqId || bridgeReqId, 'sw_stream_end', 'ok');
            if (streamController) {
              try {
                streamController.close();
              } catch (_) {
                /* ignore */
              }
              closePort();
            } else {
              streamEndPending = true;
            }
          } else if (msg.type === 'egdesk-fetch-response') {
            var headers = new Headers(msg.headers || {});
            egdeskTrace(
              msg.bridgeReqId || bridgeReqId,
              'sw_response_complete',
              'status=' + (msg.status || 200),
            );
            deliverResponse(new Response(msg.body, { status: msg.status || 200, headers: headers }));
            closePort();
          } else if (msg.type === 'egdesk-fetch-error') {
            egdeskTrace(
              msg.bridgeReqId || '',
              'sw_response_complete',
              'error=' + (msg.message || 'fetch failed'),
            );
            console.warn(
              '[egdesk-sw] bridge error',
              request.method,
              tunnelPathFromUrl(request.url),
              msg.message || 'fetch failed',
              msg.bridgeReqId || '',
            );
            if (streamController) {
              try {
                streamController.error(new Error(msg.message || 'fetch failed'));
              } catch (_) {
                /* ignore */
              }
            }
            finishError(new Error(msg.message || 'fetch failed'));
          }
        };

        channel.port1.onmessageerror = function () {
          finishError(new Error('bridge port error'));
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
            if (portClosed) return;
            bridgeReqId =
              'sw_' +
              Math.random().toString(36).slice(2) +
              Date.now().toString(36);
            var tunnelPath = tunnelPathFromUrl(request.url);
            var bodyLen = bodyBuf ? bodyBuf.byteLength : 0;
            var swReceivedAt = Date.now();
            egdeskTrace(bridgeReqId, 'sw_received', request.method + ' ' + tunnelPath);
            console.log(
              '[egdesk-sw] bridge',
              bridgeReqId,
              request.method,
              tunnelPath,
              'body_len=' + bodyLen,
              'bridge_dc_open=' + bridgeDcOpen,
            );
            controller.postMessage(
              {
                type: 'egdesk-fetch',
                bridgeReqId: bridgeReqId,
                path: tunnelPath,
                method: request.method,
                headers: headers,
                body: bodyBuf,
                sw_received_at: swReceivedAt,
              },
              [channel.port2],
            );
          })
          .catch(function (err) {
            finishError(err);
          });
      })
      .catch(reject);
  });
}

async function cachedOrBridgeFetch(request, timeoutMs) {
  var tunnelPath = tunnelPathFromUrl(request.url);
  if (request.method === 'GET' && isNextStaticTunnelPath(tunnelPath)) {
    try {
      var cache = await caches.open(NEXT_STATIC_CACHE);
      var hit = await cache.match(request);
      if (hit) {
        return hit;
      }
    } catch (_) {
      /* Cache API unavailable */
    }
  }

  var response = await bridgeFetch(request, timeoutMs);
  if (
    request.method === 'GET' &&
    isNextStaticTunnelPath(tunnelPath) &&
    response &&
    response.ok
  ) {
    // Only cache immutable production chunks — never cache Next.js dev chunks
    // (which send Cache-Control: no-cache, must-revalidate and change across restarts).
    var cc = (response.headers.get('cache-control') || '').toLowerCase();
    if (cc.indexOf('immutable') >= 0) {
      try {
        var cacheStore = await caches.open(NEXT_STATIC_CACHE);
        await cacheStore.put(request, response.clone());
      } catch (_) {
        /* ignore quota / opaque errors */
      }
    }
  }
  return response;
}

async function handleTunnelFetch(event) {
  var tunnelPath = tunnelPathFromUrl(event.request.url);

  if (await isTopLevelDocumentNavigation(event)) {
    // Only drop the pinned shell if the pinned shell tab itself is reloading/navigating away.
    if (bridgeClientId && event.clientId && event.clientId === bridgeClientId) {
      bridgeClientId = '';
      bridgeDcOpen = false;
      bridgeReconnecting = false;
    }
    return networkFetch(event.request);
  }

  var bridgeClient = await pickBridgeClientWithGrace();
  if (!bridgeClient) {
    if (isEgdeskMcpProxyPath(tunnelPath)) {
      return proxyRequiresWebrtcResponse(tunnelPath, 'no_bridge_host');
    }
    if (isStaticLegacyFallbackPath(tunnelPath) || isSseStreamRequest(event.request, tunnelPath)) {
      console.warn(
        '[egdesk-sw] static/SSE → gateway WSS fallback (no bridge host)',
        event.request.method,
        tunnelPath,
      );
      return networkFetch(event.request);
    }
    console.warn(
      '[egdesk-sw] no_bridge_host (fail-fast)',
      event.request.method,
      tunnelPath,
      'bridge_dc_open=' + bridgeDcOpen,
    );
    return noBridgeHostResponse(event.request);
  }

  if (!bridgeDcOpen) {
    console.warn(
      '[egdesk-sw] waiting for bridge reconnect',
      event.request.method,
      tunnelPath,
      'bridge_dc_open=' + bridgeDcOpen,
      'reconnecting=' + bridgeReconnecting,
    );
    await waitForBridgeDcOpen(BRIDGE_RECONNECT_WAIT_MS);
  }

  if (!bridgeDcOpen) {
    console.warn(
      '[egdesk-sw] bridge attempt without dc_open hint (SW may have restarted)',
      event.request.method,
      tunnelPath,
    );
  }

  var bridgeMs =
    event.request.method === 'GET' || event.request.method === 'HEAD'
      ? BRIDGE_REPLY_MS
      : BRIDGE_REPLY_POST_MS;
  try {
    return await cachedOrBridgeFetch(event.request, bridgeMs);
  } catch (err) {
    var errMsg = err && err.message ? err.message : String(err);
    if (errMsg === 'no_bridge_host') {
      return noBridgeHostResponse(event.request);
    }
    console.warn(
      '[egdesk-sw] bridge failed',
      event.request.method,
      tunnelPath,
      errMsg,
    );
    if (isEgdeskMcpProxyPath(tunnelPath)) {
      return bridgeFailureResponse(event.request, err, 'proxy_bridge_failed');
    }
    if (isStaticLegacyFallbackPath(tunnelPath)) {
      console.warn(
        '[egdesk-sw] static asset → gateway WSS fallback',
        event.request.method,
        tunnelPath,
      );
      return networkFetch(event.request);
    }
    if (isSseStreamRequest(event.request, tunnelPath)) {
      console.warn(
        '[egdesk-sw] SSE → gateway WSS fallback after bridge error',
        event.request.method,
        tunnelPath,
      );
      return networkFetch(event.request);
    }
    console.warn('[egdesk-sw] bridge failed — not proxying to Render', event.request.method, tunnelPath);
    return bridgeFailureResponse(event.request, err);
  }
}

self.addEventListener('fetch', function (event) {
  if (!scopeReady || !pathUnderTunnel(event.request.url)) return;
  if (shouldBypass(event.request.url)) return;
  if (event.request.method === 'OPTIONS') return;
  // Let top-level document navigations bypass the SW completely so Chromium sends
  // native Sec-Fetch-Dest: document (instead of empty) and receives the WebRTC shell.
  if (event.request.mode === 'navigate' && event.request.destination === 'document') {
    if (bridgeClientId && event.clientId && event.clientId === bridgeClientId) {
      bridgeClientId = '';
      bridgeDcOpen = false;
      bridgeReconnecting = false;
    }
    return;
  }
  event.respondWith(handleTunnelFetch(event));
});