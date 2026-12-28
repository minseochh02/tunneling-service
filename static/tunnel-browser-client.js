/**
 * EGDesk tunnel browser client — WebRTC DC v2 + service worker HTTP bridge.
 */
(function () {
  const root = document.getElementById('egdesk-tunnel-root');
  if (!root) return;

  const tunnelId = root.dataset.tunnelId || '';
  const tunnelPath = root.dataset.tunnelPath || '/';
  const bootstrapUrl = root.dataset.bootstrapUrl || '';
  const swUrl = root.dataset.swUrl || '';
  const tunnelPrefix = root.dataset.tunnelPrefix || '';
  /** Dual SCTP lanes require matching multi-DC EGDesk desktop; default single `egdesk-tunnel`. */
  const dualDc = root.dataset.dualDc === '1';

  const progressEl = document.getElementById('egdesk-tunnel-progress');
  const errorEl = document.getElementById('egdesk-tunnel-error');

  function hideProgress() {
    if (progressEl) progressEl.classList.add('egdesk-progress--done');
  }

  function legacyUrl() {
    const sep = tunnelPath.indexOf('?') >= 0 ? '&' : '?';
    return tunnelPath + sep + 'egdesk_transport=legacy';
  }

  function showError(detail) {
    hideProgress();
    if (errorEl) {
      errorEl.style.display = 'block';
      errorEl.innerHTML =
        (detail || 'Connection failed') +
        ' — <a href="' +
        legacyUrl() +
        '">Use standard loading</a>';
    }
  }

  async function loadBootstrap(opts) {
    let url = bootstrapUrl;
    if (opts && opts.fresh) {
      try {
        const parsed = new URL(bootstrapUrl, window.location.origin);
        parsed.searchParams.delete('session');
        parsed.searchParams.set('fresh', '1');
        url = parsed.toString();
      } catch (_) {
        url = bootstrapUrl + (bootstrapUrl.indexOf('?') >= 0 ? '&' : '?') + 'fresh=1';
      }
    }
    const res = await fetch(url, { credentials: 'include' });
    if (!res.ok) {
      throw new Error('Could not start tunnel session (' + res.status + ')');
    }
    return res.json();
  }

  function waitWsOpen(ws) {
    return new Promise((resolve, reject) => {
      if (ws.readyState === WebSocket.OPEN) {
        resolve();
        return;
      }
      ws.onopen = () => resolve();
      ws.onerror = () => reject(new Error('Signaling connection failed'));
    });
  }

  function sendSignal(ws, signal) {
    const sock = ws || shellSession.ws;
    if (!sock || sock.readyState !== WebSocket.OPEN) return;
    sock.send(JSON.stringify({ type: 'webrtc_signal', signal: signal }));
  }

  function dcLooksOpen() {
    return !!(shellSession.apiDc && shellSession.apiDc.readyState === 'open');
  }

  function signalingLooksOpen() {
    return !!(shellSession.ws && shellSession.ws.readyState === WebSocket.OPEN);
  }

  function waitDcOpen(dc, timeoutMs) {
    return new Promise((resolve, reject) => {
      if (dc.readyState === 'open') {
        resolve();
        return;
      }
      const t = setTimeout(() => reject(new Error('Secure link timed out')), timeoutMs);
      dc.onopen = () => {
        clearTimeout(t);
        resolve();
      };
      dc.onerror = () => {
        clearTimeout(t);
        reject(new Error('Data channel failed'));
      };
    });
  }

  function attachSignalingHandlers(ws, pc, bootstrap) {
    const visitorPeer = bootstrap.visitor_peer_id;
    const pendingIce = [];
    let remoteDescSet = !!(pc && pc.remoteDescription);
    let signalChain = Promise.resolve();

    ws.onmessage = (ev) => {
      let msg;
      try {
        msg = JSON.parse(ev.data);
      } catch {
        return;
      }
      if (msg.type === 'ping') {
        if (ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: 'pong', timestamp: msg.timestamp || Date.now() }));
        }
        return;
      }
      if (msg.type === 'pong') return;
      if (msg.type === 'relay_error') {
        const code = msg.code || '';
        console.warn('[egdesk-bridge] relay_error', code, msg.message || '');
        if (code === 'session_expired' || code === 'provider_offline') {
          scheduleReconnect(code, code === 'session_expired' ? 'full' : 'signal');
          return;
        }
        if (!shellSession.bridgeReady) {
          showError(msg.message || code || 'Relay error');
        }
        return;
      }
      if (msg.type !== 'webrtc_signal' || !msg.signal) return;
      const sig = msg.signal;
      if (sig.toDeviceId !== visitorPeer) return;
      signalChain = signalChain.then(async () => {
        if (!pc || pc.signalingState === 'closed') return;
        if (sig.type === 'answer' && sig.sdp) {
          console.log('[egdesk-bridge] received answer, queued_ice=' + pendingIce.length);
          await pc.setRemoteDescription(sig.sdp);
          remoteDescSet = true;
          while (pendingIce.length) {
            const c = pendingIce.shift();
            try {
              await pc.addIceCandidate(c);
            } catch (e) {
              console.warn('addIceCandidate (queued)', e);
            }
          }
        } else if (sig.type === 'ice' && sig.candidate) {
          if (!remoteDescSet) {
            pendingIce.push(sig.candidate);
            return;
          }
          try {
            await pc.addIceCandidate(sig.candidate);
          } catch (e) {
            console.warn('addIceCandidate', e);
          }
        }
      });
    };

    ws.onclose = (ev) => {
      console.warn(
        '[egdesk-bridge] signaling ws closed code=' + ev.code + ' reason=' + (ev.reason || ''),
      );
      if (shellSession.ws === ws) {
        shellSession.ws = null;
      }
      if (shellSession.leaving || shellSession.replacingSocket) return;
      scheduleReconnect('signaling_closed', dcLooksOpen() ? 'signal' : 'full');
    };
  }

  async function openSignalingSocket(bootstrap, pc) {
    const ws = new WebSocket(bootstrap.signaling.websocket_url);
    await waitWsOpen(ws);
    console.log('[egdesk-bridge] signaling ws open, provider=' + bootstrap.provider_device_id);
    attachSignalingHandlers(ws, pc, bootstrap);
    shellSession.ws = ws;
    return ws;
  }

  async function connectWebRtc(bootstrap, dcLabels, useDualDc) {
    const pc = new RTCPeerConnection({ iceServers: bootstrap.ice_servers || [] });
    let apiDc;
    let assetsDc;
    if (useDualDc) {
      apiDc = pc.createDataChannel(dcLabels.api, { ordered: true });
      assetsDc = pc.createDataChannel(dcLabels.assets, { ordered: true });
    } else {
      const legacyLabel = dcLabels.legacy || 'egdesk-tunnel';
      apiDc = pc.createDataChannel(legacyLabel, { ordered: true });
      assetsDc = apiDc;
      console.log('[egdesk-bridge] single data channel', legacyLabel);
    }
    shellSession.pc = pc;
    shellSession.apiDc = apiDc;
    shellSession.assetsDc = assetsDc;
    const visitorPeer = bootstrap.visitor_peer_id;
    const providerDevice = bootstrap.provider_device_id;

    const ws = await openSignalingSocket(bootstrap, pc);

    pc.onicecandidate = (ev) => {
      if (!ev.candidate) return;
      sendSignal(shellSession.ws || ws, {
        type: 'ice',
        fromDeviceId: visitorPeer,
        toDeviceId: providerDevice,
        candidate: {
          candidate: ev.candidate.candidate,
          sdpMid: ev.candidate.sdpMid,
          sdpMLineIndex: ev.candidate.sdpMLineIndex,
        },
      });
    };

    pc.oniceconnectionstatechange = () => {
      const ice = pc.iceConnectionState;
      console.log('[egdesk-bridge] iceConnectionState=' + ice);
      if (shellSession.leaving || shellSession.pc !== pc) return;
      if (ice === 'connected' || ice === 'completed') {
        if (shellSession._iceRecoverTimer) {
          clearTimeout(shellSession._iceRecoverTimer);
          shellSession._iceRecoverTimer = null;
        }
        return;
      }
      if (ice === 'failed') {
        scheduleReconnect('ice_failed', 'full');
        return;
      }
      if (ice === 'disconnected') {
        if (shellSession._iceRecoverTimer) clearTimeout(shellSession._iceRecoverTimer);
        shellSession._iceRecoverTimer = setTimeout(() => {
          shellSession._iceRecoverTimer = null;
          if (shellSession.pc !== pc) return;
          const now = pc.iceConnectionState;
          if (now === 'disconnected' || now === 'failed') {
            scheduleReconnect('ice_disconnected', 'full');
          }
        }, 4000);
      }
    };
    pc.onconnectionstatechange = () => {
      console.log('[egdesk-bridge] connectionState=' + pc.connectionState);
      if (shellSession.leaving || shellSession.pc !== pc) return;
      if (pc.connectionState === 'failed') {
        scheduleReconnect('pc_failed', 'full');
      }
    };

    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);
    sendSignal(ws, {
      type: 'offer',
      fromDeviceId: visitorPeer,
      toDeviceId: providerDevice,
      sdp: { type: offer.type, sdp: offer.sdp },
    });

    if (useDualDc) {
      await Promise.all([waitDcOpen(apiDc, 120000), waitDcOpen(assetsDc, 120000)]);
    } else {
      await waitDcOpen(apiDc, 120000);
    }
    console.log('[egdesk-bridge] data channel open');

    return { apiDc, assetsDc, pc, ws, dualDc: useDualDc };
  }

  function activeSwWorker() {
    return navigator.serviceWorker.controller || shellSession.reg?.active || null;
  }

  function listenOnceBridgeHostAck(timeoutMs) {
    return new Promise((resolve, reject) => {
      const t = setTimeout(() => {
        cleanup();
        reject(new Error('Bridge host ack timed out'));
      }, timeoutMs);
      const onMsg = (ev) => {
        if (ev.data && ev.data.type === 'egdesk-bridge-host-ack') {
          cleanup();
          resolve(true);
        }
      };
      const cleanup = () => {
        clearTimeout(t);
        navigator.serviceWorker.removeEventListener('message', onMsg);
        window.removeEventListener('message', onMsg);
      };
      navigator.serviceWorker.addEventListener('message', onMsg);
      window.addEventListener('message', onMsg);
    });
  }

  function postBridgeHostToSw(worker) {
    if (!worker) {
      return Promise.resolve(false);
    }
    console.log('[egdesk-bridge] posting egdesk-bridge-host', {
      script: worker.scriptURL || '(unknown)',
    });
    const ackWait = listenOnceBridgeHostAck(8000);
    worker.postMessage({ type: 'egdesk-bridge-host' });
    return ackWait.then(
      () => true,
      () => false,
    );
  }

  function postToSw(worker, payload) {
    if (!worker) return;
    try {
      worker.postMessage(payload);
    } catch (_) {
      /* ignore */
    }
  }

  function notifySwDcState(worker, open, reconnecting) {
    postToSw(worker, {
      type: 'egdesk-bridge-dc',
      open: !!open,
      reconnecting: !!reconnecting,
    });
  }

  function wireDcSwLifecycle(dc, pc) {
    const markClosed = () => {
      const apiOpen = shellSession.apiDc && shellSession.apiDc.readyState === 'open';
      notifySwDcState(activeSwWorker(), apiOpen, shellSession.reconnecting);
      if (!shellSession.leaving && !apiOpen && shellSession.bridgeReady) {
        scheduleReconnect('dc_closed', 'full');
      }
    };
    dc.addEventListener('close', markClosed);
    dc.addEventListener('error', markClosed);
    pc.addEventListener('connectionstatechange', () => {
      if (pc.connectionState === 'failed' || pc.connectionState === 'closed') {
        markClosed();
      }
    });
    if (!shellSession._pageHideBound) {
      shellSession._pageHideBound = true;
      window.addEventListener('pagehide', () => {
        shellSession.leaving = true;
        markClosed();
      });
    }
  }

  async function registerServiceWorker() {
    if (!swUrl || !('serviceWorker' in navigator)) {
      throw new Error('Service workers are required for this tunnel');
    }
    const reg = await navigator.serviceWorker.register(swUrl, {
      scope: tunnelPrefix.endsWith('/') ? tunnelPrefix : tunnelPrefix + '/',
    });
    await navigator.serviceWorker.ready;
    return reg;
  }

  // Virtual cookie jar for WebRTC DC: Service Workers cannot read outbound Cookie
  // headers or apply inbound Set-Cookie headers on synthetic Responses.
  const COOKIE_JAR_KEY = 'egdesk_dc_cookies_v1:' + (tunnelId || window.location.host);
  let memCookieJar = Object.create(null);

  function loadCookieJar() {
    const merged = Object.create(null);
    const now = Date.now();
    for (const store of [window.localStorage, window.sessionStorage]) {
      if (!store) continue;
      try {
        const raw = store.getItem(COOKIE_JAR_KEY);
        if (!raw) continue;
        const parsed = JSON.parse(raw);
        if (!parsed || typeof parsed !== 'object') continue;
        for (const k of Object.keys(parsed)) {
          const item = parsed[k];
          if (!item || typeof item.value !== 'string') continue;
          if (typeof item.expiresAt === 'number' && item.expiresAt <= now) continue;
          merged[k] = item;
        }
      } catch (_) {
        /* storage blocked */
      }
    }
    for (const k of Object.keys(memCookieJar)) {
      const item = memCookieJar[k];
      if (!item || (typeof item.expiresAt === 'number' && item.expiresAt <= now)) {
        delete memCookieJar[k];
        continue;
      }
      merged[k] = item;
    }
    return merged;
  }

  function saveCookieJar(jar) {
    memCookieJar = jar;
    const persistent = Object.create(null);
    const session = Object.create(null);
    const now = Date.now();
    for (const k of Object.keys(jar)) {
      const item = jar[k];
      if (!item) continue;
      if (typeof item.expiresAt === 'number') {
        if (item.expiresAt <= now) continue;
        persistent[k] = item;
      } else {
        session[k] = item;
      }
    }
    try {
      window.localStorage && window.localStorage.setItem(COOKIE_JAR_KEY, JSON.stringify(persistent));
    } catch (_) {
      /* ignore */
    }
    try {
      window.sessionStorage && window.sessionStorage.setItem(COOKIE_JAR_KEY, JSON.stringify(session));
    } catch (_) {
      /* ignore */
    }
  }

  function splitSetCookieHeader(raw) {
    if (!raw) return [];
    if (Array.isArray(raw)) {
      return raw.flatMap((item) => splitSetCookieHeader(item));
    }
    const str = String(raw);
    const parts = [];
    let start = 0;
    let inExpires = false;
    for (let i = 0; i < str.length; i++) {
      const ch = str[i];
      if (ch === ';') {
        inExpires = false;
        const rest = str.slice(i + 1).trimStart();
        if (/^expires=/i.test(rest)) {
          inExpires = true;
        }
      } else if (ch === ',' && !inExpires) {
        const after = str.slice(i + 1).trimStart();
        // Start of a new cookie: token=value before any ';'
        if (/^[!#$%&'*+\-.^_`|~0-9A-Za-z]+=/.test(after)) {
          const piece = str.slice(start, i).trim();
          if (piece) parts.push(piece);
          start = i + 1;
        }
      }
    }
    const tail = str.slice(start).trim();
    if (tail) parts.push(tail);
    return parts;
  }

  function ingestSetCookies(respHeaders) {
    if (!respHeaders || typeof respHeaders !== 'object') return;
    const raw = respHeaders['set-cookie'] || respHeaders['Set-Cookie'];
    if (!raw) return;
    const list = splitSetCookieHeader(raw);
    if (!list.length) return;
    const jar = loadCookieJar();
    const now = Date.now();
    let changed = false;

    for (const entry of list) {
      const segs = entry.split(';').map((s) => s.trim()).filter(Boolean);
      if (!segs.length) continue;
      const eqIdx = segs[0].indexOf('=');
      if (eqIdx <= 0) continue;
      const name = segs[0].slice(0, eqIdx).trim();
      const value = segs[0].slice(eqIdx + 1).trim();
      if (!name) continue;

      let cookiePath = '/';
      let expiresAt = null;
      let httpOnly = false;
      let deleted = false;

      for (let i = 1; i < segs.length; i++) {
        const attr = segs[i];
        const aEq = attr.indexOf('=');
        const aKey = (aEq >= 0 ? attr.slice(0, aEq) : attr).trim().toLowerCase();
        const aVal = aEq >= 0 ? attr.slice(aEq + 1).trim() : '';
        if (aKey === 'path' && aVal) {
          cookiePath = aVal;
        } else if (aKey === 'max-age') {
          const sec = Number(aVal);
          if (!Number.isNaN(sec)) {
            if (sec <= 0) {
              deleted = true;
            } else {
              expiresAt = now + sec * 1000;
            }
          }
        } else if (aKey === 'expires' && aVal && expiresAt === null) {
          const ts = Date.parse(aVal);
          if (!Number.isNaN(ts)) {
            if (ts <= now) {
              deleted = true;
            } else {
              expiresAt = ts;
            }
          }
        } else if (aKey === 'httponly') {
          httpOnly = true;
        }
      }

      if (deleted) {
        delete jar[name];
      } else {
        jar[name] = { value: value, path: cookiePath, expiresAt: expiresAt, httpOnly: httpOnly };
      }
      changed = true;

      if (!httpOnly) {
        try {
          document.cookie = entry;
        } catch (_) {
          /* ignore */
        }
      }
    }

    if (changed) {
      saveCookieJar(jar);
    }
  }

  function cookiePathMatches(cookiePath, reqPath) {
    if (!cookiePath || cookiePath === '/') return true;
    const cleanReq = (reqPath || '/').split('?')[0];
    const cleanCookie = cookiePath.endsWith('/') && cookiePath.length > 1
      ? cookiePath.slice(0, -1)
      : cookiePath;
    if (cleanReq === cleanCookie || cleanReq.startsWith(cleanCookie + '/')) return true;
    // Also match when cookiePath includes /t/{tunnelId} prefix or strips /p/{project}
    const stripped = cleanCookie.replace(/^\/t\/[^/]+/, '') || '/';
    if (stripped === '/' || cleanReq === stripped || cleanReq.startsWith(stripped + '/')) return true;
    const projStripped = cleanReq.replace(/^\/p\/[^/]+/, '') || '/';
    if (projStripped === cleanCookie || projStripped.startsWith(cleanCookie + '/')) return true;
    return false;
  }

  function buildCookieHeaderForPath(reqPath) {
    const out = Object.create(null);
    try {
      const docCookies = document.cookie || '';
      if (docCookies) {
        for (const pair of docCookies.split(';')) {
          const idx = pair.indexOf('=');
          if (idx <= 0) continue;
          const k = pair.slice(0, idx).trim();
          const v = pair.slice(idx + 1).trim();
          if (k) out[k] = v;
        }
      }
    } catch (_) {
      /* ignore */
    }
    const jar = loadCookieJar();
    const now = Date.now();
    for (const k of Object.keys(jar)) {
      const item = jar[k];
      if (!item || (typeof item.expiresAt === 'number' && item.expiresAt <= now)) continue;
      if (cookiePathMatches(item.path, reqPath)) {
        out[k] = item.value;
      }
    }
    const keys = Object.keys(out);
    if (!keys.length) return '';
    return keys.map((k) => k + '=' + out[k]).join('; ');
  }

  function maybeRedirectTopForVisitorOAuth(reqPath, resp) {
    if (!reqPath || reqPath.indexOf('__visitor_auth_proxy') < 0) return false;
    if (!resp || resp.status_code !== 200 || !resp.body) return false;
    try {
      const text =
        typeof resp.body === 'string'
          ? resp.body
          : new TextDecoder().decode(
              resp.body instanceof Uint8Array ? resp.body : new Uint8Array(resp.body),
            );
      const parsed = JSON.parse(text);
      if (!parsed || parsed.success === false || typeof parsed.authUrl !== 'string') {
        return false;
      }
      const target = new URL(parsed.authUrl);
      if (target.protocol !== 'https:' && target.protocol !== 'http:') return false;
      if (target.origin === window.location.origin) return false;
      console.log('[egdesk-bridge] top-level OAuth redirect', target.origin);
      window.location.href = target.href;
      return true;
    } catch (_) {
      return false;
    }
  }

  function extractDefaultProject() {
    const m = (tunnelPath || '').match(/^\/p\/([^/?#]+)/);
    return m && m[1] ? m[1] : '';
  }

  function swInitPayload() {
    return {
      type: 'egdesk-tunnel-init',
      tunnelPrefix: normalizePrefix(),
      tunnelId: tunnelId,
      defaultProject: extractDefaultProject(),
    };
  }

  function initSwBridge(reg, muxByLabel, pickTunnelDcLabel) {
    function bindWorker(worker) {
      worker.postMessage(swInitPayload());
    }

    if (reg.active) {
      bindWorker(reg.active);
    }
    reg.addEventListener('controllerchange', () => {
      if (reg.active) {
        bindWorker(reg.active);
      }
      if (shellSession.apiDc && shellSession.apiDc.readyState === 'open') {
        void shellSession.reregisterSwBridge('controllerchange');
      }
    });

    navigator.serviceWorker.addEventListener('message', async (ev) => {
      const data = ev.data;
      if (!data || typeof data !== 'object') return;

      if (data.type === 'egdesk-stream-cancel') {
        const cancelId = data.bridgeReqId;
        if (cancelId) {
          for (const lane of Object.keys(muxByLabel)) {
            muxByLabel[lane].cancelStream(cancelId);
          }
        }
        return;
      }

      if (data.type === 'egdesk-sw-activate') {
        if (shellSession.apiDc && shellSession.apiDc.readyState === 'open') {
          void shellSession.reregisterSwBridge('sw-activate');
        }
        return;
      }

      if (data.type !== 'egdesk-fetch') return;
      const port = ev.ports && ev.ports[0];
      if (!port) return;

      const headers = data.headers || {};
      headers['x-forwarded-host'] = window.location.host;
      headers['x-egdesk-tunnel-bridge'] = '1';
      const bridgeReqId = data.bridgeReqId || '';
      const method = data.method || 'GET';
      const mUpper = method.toUpperCase();
      if (mUpper !== 'GET' && mUpper !== 'HEAD' && !headers['origin'] && !headers['Origin']) {
        headers['origin'] = window.location.origin;
      }
      const reqPath = data.path || '/';
      if (!headers['cookie'] && !headers['Cookie']) {
        const cookieHeader = buildCookieHeaderForPath(reqPath);
        if (cookieHeader) {
          headers['cookie'] = cookieHeader;
        }
      }
      const bodyBuf = data.body;
      const bodyLen =
        bodyBuf && bodyBuf.byteLength !== undefined ? bodyBuf.byteLength : bodyBuf ? bodyBuf.size || 0 : 0;
      const t0 = Date.now();
      const trace = window.TunnelDcProtocol && window.TunnelDcProtocol.egdeskTrace;
      if (trace) {
        var swLag =
          typeof data.sw_received_at === 'number' ? ' sw_lag_ms=' + (t0 - data.sw_received_at) : '';
        trace(bridgeReqId, 'shell_received', method + ' ' + reqPath + swLag);
      }

      const dcLabel = pickTunnelDcLabel(method, reqPath);
      const mux = muxByLabel[dcLabel] || muxByLabel['egdesk-api'];
      if (!mux) {
        port.postMessage({
          type: 'egdesk-fetch-error',
          bridgeReqId: bridgeReqId,
          message: 'tunnel mux not ready',
        });
        return;
      }

      console.log(
        '[egdesk-bridge] fetch',
        bridgeReqId,
        method,
        reqPath,
        'lane=' + dcLabel,
        'body_len=' + bodyLen,
      );

      const mU = (method || 'GET').toUpperCase();
      const dcTimeoutMs = mU === 'GET' || mU === 'HEAD' ? 11000 : 118000;
      const Proto = window.TunnelDcProtocol;
      const streamReq =
        Proto && Proto.isStreamHttpRequest && Proto.isStreamHttpRequest(method, reqPath, headers);

      try {
        if (streamReq) {
          await mux.httpFetch({
            request_id: bridgeReqId || undefined,
            method: method,
            path: reqPath,
            headers: headers,
            body: bodyBuf || undefined,
            tunnel_id: tunnelId || undefined,
            timeoutMs: dcTimeoutMs,
            streaming: true,
            onStreamStart: function (meta) {
              ingestSetCookies(meta.headers);
              port.postMessage({
                type: 'egdesk-fetch-stream-start',
                bridgeReqId: bridgeReqId,
                status: meta.status_code || 200,
                headers: meta.headers || {},
              });
            },
            onStreamChunk: function (chunk) {
              var u8 = chunk instanceof Uint8Array ? chunk : new Uint8Array(chunk);
              var copy = u8.slice();
              port.postMessage(
                {
                  type: 'egdesk-fetch-stream-chunk',
                  bridgeReqId: bridgeReqId,
                  body: copy,
                },
                [copy.buffer],
              );
            },
            onStreamEnd: function () {
              port.postMessage({
                type: 'egdesk-fetch-stream-end',
                bridgeReqId: bridgeReqId,
              });
            },
          });
          console.log('[egdesk-bridge] stream ok', bridgeReqId, method, reqPath, Date.now() - t0 + 'ms');
          return;
        }

        const resp = await mux.httpFetch({
          request_id: bridgeReqId || undefined,
          method: method,
          path: reqPath,
          headers: headers,
          body: bodyBuf || undefined,
          tunnel_id: tunnelId || undefined,
          timeoutMs: dcTimeoutMs,
        });
        ingestSetCookies(resp.headers);
        console.log(
          '[egdesk-bridge] ok',
          bridgeReqId,
          method,
          reqPath,
          resp.status_code,
          Date.now() - t0 + 'ms',
        );
        if (maybeRedirectTopForVisitorOAuth(reqPath, resp)) {
          return;
        }
        port.postMessage({
          type: 'egdesk-fetch-response',
          bridgeReqId: bridgeReqId,
          status: resp.status_code,
          headers: resp.headers || {},
          body: resp.body,
        });
      } catch (err) {
        const msg = err && err.message ? err.message : String(err);
        console.warn(
          '[egdesk-bridge] fail',
          bridgeReqId,
          method,
          reqPath,
          msg,
          Date.now() - t0 + 'ms',
        );
        port.postMessage({
          type: 'egdesk-fetch-error',
          bridgeReqId: bridgeReqId,
          message: msg,
        });
      }
    });
  }

  function absoluteTunnelUrl(pathWithQuery) {
    if (pathWithQuery.startsWith('http')) return pathWithQuery;
    const base = tunnelPrefix.endsWith('/') ? tunnelPrefix.slice(0, -1) : tunnelPrefix;
    const rest = pathWithQuery.startsWith('/') ? pathWithQuery : '/' + pathWithQuery;
    if (rest === base || rest.startsWith(base + '/')) {
      return window.location.origin + rest;
    }
    return window.location.origin + base + rest;
  }

  function normalizePrefix() {
    const p = tunnelPrefix.endsWith('/') ? tunnelPrefix.slice(0, -1) : tunnelPrefix;
    return p || '/';
  }

  const shellSession = {
    apiDc: null,
    assetsDc: null,
    pc: null,
    ws: null,
    bootstrap: null,
    dcLabels: null,
    dualDc: false,
    proto: null,
    muxByLabel: null,
    reg: null,
    pendingSwReregister: null,
    leaving: false,
    replacingSocket: false,
    reconnecting: false,
    reconnectInFlight: false,
    reconnectAttempt: 0,
    reconnectTimer: null,
    bridgeReady: false,
    _iceRecoverTimer: null,
    _dcHeartbeat: null,
    async reregisterSwBridge(reason) {
      const worker = activeSwWorker();
      if (!worker || !this.apiDc || this.apiDc.readyState !== 'open') {
        this.pendingSwReregister = reason || 'pending';
        console.warn('[egdesk-bridge] defer reregister', reason || '', 'dc_open=false');
        return false;
      }
      worker.postMessage(swInitPayload());
      const ack = await postBridgeHostToSw(worker);
      notifySwDcState(worker, true, false);
      console.log(
        '[egdesk-bridge] re-registered shell with SW',
        reason || 'unknown',
        'bridge_host_ack=' + ack,
      );
      return ack;
    },
  };

  function closeCurrentPeer() {
    const ws = shellSession.ws;
    const pc = shellSession.pc;
    shellSession.replacingSocket = true;
    shellSession.ws = null;
    shellSession.pc = null;
    shellSession.apiDc = null;
    shellSession.assetsDc = null;
    if (ws) {
      try {
        ws.close();
      } catch (_) {
        /* ignore */
      }
    }
    if (pc) {
      try {
        pc.close();
      } catch (_) {
        /* ignore */
      }
    }
    shellSession.replacingSocket = false;
  }

  function detachCurrentMuxes() {
    const muxByLabel = shellSession.muxByLabel;
    if (!muxByLabel) return;
    const seen = [];
    for (const key of Object.keys(muxByLabel)) {
      const mux = muxByLabel[key];
      if (!mux || seen.indexOf(mux) >= 0) continue;
      seen.push(mux);
      try {
        mux.detach();
      } catch (_) {
        /* ignore */
      }
    }
  }

  function attachMuxes(apiDc, assetsDc) {
    const Proto = shellSession.proto;
    const dcLabels = shellSession.dcLabels;
    const muxByLabel = shellSession.muxByLabel || {};
    detachCurrentMuxes();
    if (shellSession.dualDc) {
      const muxApi = new Proto.TunnelDcMux(apiDc);
      const muxAssets = new Proto.TunnelDcMux(assetsDc);
      muxApi.attach();
      muxAssets.attach();
      muxByLabel[dcLabels.api] = muxApi;
      muxByLabel[dcLabels.assets] = muxAssets;
    } else {
      const mux = new Proto.TunnelDcMux(apiDc);
      mux.attach();
      muxByLabel[dcLabels.api] = mux;
      muxByLabel[dcLabels.assets] = mux;
      muxByLabel[dcLabels.legacy] = mux;
    }
    shellSession.muxByLabel = muxByLabel;
    return muxByLabel;
  }

  function scheduleReconnect(reason, mode) {
    if (shellSession.leaving || !shellSession.bridgeReady) return;
    if (shellSession.reconnectInFlight || shellSession.reconnectTimer) return;
    const delay = Math.min(15000, 400 * Math.pow(2, shellSession.reconnectAttempt));
    shellSession.reconnectAttempt += 1;
    shellSession.reconnecting = true;
    notifySwDcState(activeSwWorker(), dcLooksOpen(), true);
    console.warn(
      '[egdesk-bridge] reconnect scheduled',
      reason || '',
      mode || 'full',
      delay + 'ms',
      'attempt=' + shellSession.reconnectAttempt,
    );
    shellSession.reconnectTimer = setTimeout(() => {
      shellSession.reconnectTimer = null;
      void runReconnect(mode || 'full', reason);
    }, delay);
  }

  async function reopenSignaling() {
    let bootstrap = shellSession.bootstrap;
    if (!bootstrap) {
      bootstrap = await loadBootstrap();
      shellSession.bootstrap = bootstrap;
    }
    try {
      await openSignalingSocket(bootstrap, shellSession.pc);
      return true;
    } catch (err) {
      console.warn(
        '[egdesk-bridge] signaling reopen failed',
        err && err.message ? err.message : err,
      );
      bootstrap = await loadBootstrap({ fresh: true });
      shellSession.bootstrap = bootstrap;
      return false;
    }
  }

  async function rebuildWebRtc() {
    notifySwDcState(activeSwWorker(), false, true);
    closeCurrentPeer();
    detachCurrentMuxes();
    let bootstrap;
    try {
      bootstrap = await loadBootstrap();
    } catch (_) {
      bootstrap = await loadBootstrap({ fresh: true });
    }
    if (!bootstrap || !bootstrap.signaling || !bootstrap.signaling.websocket_url) {
      bootstrap = await loadBootstrap({ fresh: true });
    }
    shellSession.bootstrap = bootstrap;
    const { apiDc, assetsDc, pc } = await connectWebRtc(
      bootstrap,
      shellSession.dcLabels,
      shellSession.dualDc,
    );
    shellSession.apiDc = apiDc;
    shellSession.assetsDc = assetsDc;
    shellSession.pc = pc;
    attachMuxes(apiDc, assetsDc);
    wireDcSwLifecycle(apiDc, pc);
    if (shellSession.dualDc && assetsDc !== apiDc) {
      wireDcSwLifecycle(assetsDc, pc);
    }
    if (shellSession.reg) {
      await ensureSwBridgeRegistration(shellSession.reg);
    } else {
      await shellSession.reregisterSwBridge('reconnect');
    }
  }

  async function runReconnect(mode, reason) {
    if (shellSession.leaving || shellSession.reconnectInFlight) return;
    shellSession.reconnectInFlight = true;
    shellSession.reconnecting = true;
    notifySwDcState(activeSwWorker(), dcLooksOpen(), true);
    try {
      if (mode === 'signal' && dcLooksOpen()) {
        const reopened = await reopenSignaling();
        if (reopened && dcLooksOpen() && signalingLooksOpen()) {
          shellSession.reconnectAttempt = 0;
          shellSession.reconnecting = false;
          notifySwDcState(activeSwWorker(), true, false);
          console.log('[egdesk-bridge] signaling restored without dropping WebRTC', reason || '');
          return;
        }
      }
      await rebuildWebRtc();
      shellSession.reconnectAttempt = 0;
      shellSession.reconnecting = false;
      notifySwDcState(activeSwWorker(), dcLooksOpen(), false);
      console.log('[egdesk-bridge] WebRTC reconnected', reason || '');
    } catch (err) {
      console.warn(
        '[egdesk-bridge] reconnect failed',
        err && err.message ? err.message : err,
      );
      shellSession.reconnectInFlight = false;
      scheduleReconnect(reason || 'reconnect_failed', 'full');
      return;
    } finally {
      shellSession.reconnectInFlight = false;
    }
  }

  function installEarlySwHooks(reg) {
    navigator.serviceWorker.addEventListener('message', (ev) => {
      if (!ev.data || ev.data.type !== 'egdesk-sw-activate') return;
      console.log('[egdesk-bridge] egdesk-sw-activate — re-register bridge-host');
      void shellSession.reregisterSwBridge('sw-activate');
    });
    reg.addEventListener('controllerchange', () => {
      if (shellSession.apiDc && shellSession.apiDc.readyState === 'open') {
        void shellSession.reregisterSwBridge('controllerchange');
      }
    });
  }

  async function waitForSwController(reg) {
    await navigator.serviceWorker.ready;
    if (!navigator.serviceWorker.controller) {
      // On Shift+Reload (hard refresh), navigator.serviceWorker.controller stays null for
      // the parent page's lifetime even though reg.active is ready (and the child iframe
      // will still be controlled by reg.active). Wait briefly for clients.claim() on first
      // install, then fall back to reg.active instead of hanging forever.
      await new Promise((resolve) => {
        let done = false;
        const finish = () => {
          if (done) return;
          done = true;
          clearTimeout(t);
          navigator.serviceWorker.removeEventListener('controllerchange', onChange);
          resolve();
        };
        const onChange = () => {
          if (navigator.serviceWorker.controller) {
            finish();
          }
        };
        const t = setTimeout(finish, reg.active ? 500 : 5000);
        navigator.serviceWorker.addEventListener('controllerchange', onChange);
      });
    }
    const worker = navigator.serviceWorker.controller || reg.active;
    if (!worker) {
      throw new Error('Service worker did not become active');
    }
    return worker;
  }

  /** DC open + bridge-host ack on the controlling SW before loading the app iframe. */
  async function ensureSwBridgeRegistration(reg) {
    if (!shellSession.apiDc || shellSession.apiDc.readyState !== 'open') {
      throw new Error('Data channel not open before SW bridge registration');
    }
    const attempts = 4;
    for (let i = 0; i < attempts; i++) {
      const worker = await waitForSwController(reg);
      worker.postMessage(swInitPayload());
      const ack = await postBridgeHostToSw(worker);
      if (ack) {
        notifySwDcState(worker, true);
        console.log('[egdesk-bridge] bridge ready for iframe', { attempt: i + 1 });
        shellSession.pendingSwReregister = null;
        return;
      }
      console.warn('[egdesk-bridge] bridge-host ack missing, retrying', { attempt: i + 1 });
      await new Promise((r) => setTimeout(r, 300));
    }
    throw new Error('Service worker bridge registration failed');
  }

  (async function main() {
    try {
      document.documentElement.setAttribute('data-egdesk-tunnel-shell', '1');
      const Proto = window.TunnelDcProtocol;
      if (!Proto || !Proto.TunnelDcMux) {
        throw new Error('Tunnel protocol script failed to load');
      }

      const dcLabels = {
        api: Proto.DC_LABEL_API || 'egdesk-api',
        assets: Proto.DC_LABEL_ASSETS || 'egdesk-assets',
        legacy: Proto.DC_LABEL_LEGACY || 'egdesk-tunnel',
      };

      const bootstrap = await loadBootstrap();
      const reg = await registerServiceWorker();
      shellSession.reg = reg;
      shellSession.proto = Proto;
      shellSession.dcLabels = dcLabels;
      shellSession.dualDc = dualDc;
      shellSession.bootstrap = bootstrap;
      shellSession.muxByLabel = {};
      installEarlySwHooks(reg);
      const earlyWorker = reg.active || navigator.serviceWorker.controller;
      if (earlyWorker) {
        earlyWorker.postMessage(swInitPayload());
      }
      const { apiDc, assetsDc, pc } = await connectWebRtc(bootstrap, dcLabels, dualDc);
      shellSession.apiDc = apiDc;
      shellSession.assetsDc = assetsDc;
      shellSession.pc = pc;

      const muxByLabel = attachMuxes(apiDc, assetsDc);

      initSwBridge(reg, muxByLabel, Proto.pickTunnelDcLabel);
      await ensureSwBridgeRegistration(reg);
      if (shellSession.pendingSwReregister) {
        await shellSession.reregisterSwBridge(shellSession.pendingSwReregister);
        shellSession.pendingSwReregister = null;
      }

      wireDcSwLifecycle(apiDc, pc);
      if (dualDc && assetsDc !== apiDc) {
        wireDcSwLifecycle(assetsDc, pc);
      }
      notifySwDcState(activeSwWorker(), apiDc.readyState === 'open', false);
      shellSession.bridgeReady = true;

      if (shellSession._dcHeartbeat) {
        clearInterval(shellSession._dcHeartbeat);
      }
      shellSession._dcHeartbeat = setInterval(function () {
        if (!shellSession.apiDc || shellSession.apiDc.readyState !== 'open') return;
        notifySwDcState(activeSwWorker(), true, shellSession.reconnecting);
      }, 3000);

      hideProgress();

      // On root-scope custom domains, keep the visitor's actual URL (e.g. /login) in the
      // iframe so Next.js dev-mode / root-basePath apps hydrate on the matching pathname;
      // tunnel-sw.js transparently prefixes /p/{defaultProject} over the WebRTC DC.
      const target =
        normalizePrefix() === '/'
          ? window.location.href
          : absoluteTunnelUrl(tunnelPath);
      let frameHost = document.getElementById('egdesk-tunnel-content');
      if (!frameHost) {
        frameHost = document.createElement('div');
        frameHost.id = 'egdesk-tunnel-content';
        document.body.appendChild(frameHost);
      }
      const iframe = document.createElement('iframe');
      iframe.title = 'Hosted application';
      iframe.sandbox =
        'allow-scripts allow-same-origin allow-forms allow-modals allow-popups allow-popups-to-escape-sandbox allow-downloads allow-top-navigation allow-top-navigation-by-user-activation';
      iframe.style.cssText = 'width:100%;height:100vh;border:0;display:block';
      frameHost.innerHTML = '';
      frameHost.appendChild(iframe);
      iframe.src = target;
    } catch (err) {
      showError(err && err.message ? err.message : 'Unexpected error');
    }
  })();
})();