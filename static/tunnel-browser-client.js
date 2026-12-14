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

  async function loadBootstrap() {
    const res = await fetch(bootstrapUrl, { credentials: 'include' });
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
    ws.send(JSON.stringify({ type: 'webrtc_signal', signal: signal }));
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

  async function connectWebRtc(bootstrap, dcLabels) {
    const pc = new RTCPeerConnection({ iceServers: bootstrap.ice_servers || [] });
    const apiDc = pc.createDataChannel(dcLabels.api, { ordered: true });
    const assetsDc = pc.createDataChannel(dcLabels.assets, { ordered: true });
    const visitorPeer = bootstrap.visitor_peer_id;
    const providerDevice = bootstrap.provider_device_id;

    const ws = new WebSocket(bootstrap.signaling.websocket_url);
    await waitWsOpen(ws);

    pc.onicecandidate = (ev) => {
      if (!ev.candidate) return;
      sendSignal(ws, {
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

    ws.onmessage = (ev) => {
      let msg;
      try {
        msg = JSON.parse(ev.data);
      } catch {
        return;
      }
      if (msg.type === 'relay_error') {
        showError(msg.message || msg.code || 'Relay error');
        return;
      }
      if (msg.type !== 'webrtc_signal' || !msg.signal) return;
      const sig = msg.signal;
      if (sig.toDeviceId !== visitorPeer) return;
      (async () => {
        if (sig.type === 'answer' && sig.sdp) {
          await pc.setRemoteDescription(sig.sdp);
        } else if (sig.type === 'ice' && sig.candidate) {
          try {
            await pc.addIceCandidate(sig.candidate);
          } catch (e) {
            console.warn('addIceCandidate', e);
          }
        }
      })();
    };

    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);
    sendSignal(ws, {
      type: 'offer',
      fromDeviceId: visitorPeer,
      toDeviceId: providerDevice,
      sdp: { type: offer.type, sdp: offer.sdp },
    });

    await Promise.all([waitDcOpen(apiDc, 120000), waitDcOpen(assetsDc, 120000)]);

    ws.onclose = () => pc.close();

    return { apiDc, assetsDc, pc };
  }

  function postToSw(worker, payload) {
    if (!worker) return;
    try {
      worker.postMessage(payload);
    } catch (_) {
      /* ignore */
    }
  }

  function notifySwDcState(worker, open) {
    postToSw(worker, { type: 'egdesk-bridge-dc', open: !!open });
  }

  function wireDcSwLifecycle(worker, dc, pc) {
    const markClosed = () => {
      const apiOpen =
        shellSession.apiDc && shellSession.apiDc.readyState === 'open';
      notifySwDcState(worker, apiOpen);
    };
    dc.addEventListener('close', markClosed);
    dc.addEventListener('error', markClosed);
    pc.addEventListener('connectionstatechange', () => {
      if (pc.connectionState === 'failed' || pc.connectionState === 'closed') {
        markClosed();
      }
    });
    window.addEventListener('pagehide', markClosed);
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

  function initSwBridge(reg, muxByLabel, pickTunnelDcLabel) {
    const prefix = tunnelPrefix.endsWith('/') ? tunnelPrefix.slice(0, -1) : tunnelPrefix;

    function bindWorker(worker) {
      worker.postMessage({ type: 'egdesk-tunnel-init', tunnelPrefix: prefix });
    }

    if (reg.active) {
      bindWorker(reg.active);
    }
    reg.addEventListener('controllerchange', () => {
      if (reg.active) bindWorker(reg.active);
    });

    navigator.serviceWorker.addEventListener('message', async (ev) => {
      const data = ev.data;
      if (!data || typeof data !== 'object') return;

      if (data.type === 'egdesk-sw-activate') {
        if (shellSession.apiDc && shellSession.apiDc.readyState === 'open') {
          void shellSession.reregisterSwBridge();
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
      const reqPath = data.path || '/';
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

      try {
        const resp = await mux.httpFetch({
          request_id: bridgeReqId || undefined,
          method: method,
          path: reqPath,
          headers: headers,
          body: bodyBuf || undefined,
          tunnel_id: tunnelId || undefined,
        });
        console.log(
          '[egdesk-bridge] ok',
          bridgeReqId,
          method,
          reqPath,
          resp.status_code,
          Date.now() - t0 + 'ms',
        );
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
    return tunnelPrefix.endsWith('/') ? tunnelPrefix.slice(0, -1) : tunnelPrefix;
  }

  async function waitForSwControl(reg) {
    await navigator.serviceWorker.ready;
    if (!navigator.serviceWorker.controller) {
      await new Promise((resolve) => {
        const onChange = () => {
          if (navigator.serviceWorker.controller) {
            navigator.serviceWorker.removeEventListener('controllerchange', onChange);
            resolve();
          }
        };
        navigator.serviceWorker.addEventListener('controllerchange', onChange);
      });
    }
    const worker = navigator.serviceWorker.controller || reg.active;
    if (!worker) {
      throw new Error('Service worker did not become active');
    }
    worker.postMessage({ type: 'egdesk-tunnel-init', tunnelPrefix: normalizePrefix() });
    await new Promise((resolve, reject) => {
      const t = setTimeout(() => reject(new Error('Service worker init timed out')), 15000);
      const onMsg = (ev) => {
        if (ev.data && ev.data.type === 'egdesk-bridge-host-ack') {
          clearTimeout(t);
          navigator.serviceWorker.removeEventListener('message', onMsg);
          resolve();
        }
      };
      navigator.serviceWorker.addEventListener('message', onMsg);
      worker.postMessage({ type: 'egdesk-bridge-host' });
    });
  }

  const shellSession = {
    apiDc: null,
    assetsDc: null,
    pc: null,
    reg: null,
    async reregisterSwBridge() {
      const worker = navigator.serviceWorker.controller || this.reg?.active;
      if (!worker || !this.apiDc || this.apiDc.readyState !== 'open') return;
      worker.postMessage({ type: 'egdesk-tunnel-init', tunnelPrefix: normalizePrefix() });
      worker.postMessage({ type: 'egdesk-bridge-host' });
      notifySwDcState(worker, true);
      console.log('[egdesk-bridge] re-registered shell with service worker after SW activate');
    },
  };

  (async function main() {
    try {
      const Proto = window.TunnelDcProtocol;
      if (!Proto || !Proto.TunnelDcMux) {
        throw new Error('Tunnel protocol script failed to load');
      }

      const dcLabels = {
        api: Proto.DC_LABEL_API || 'egdesk-api',
        assets: Proto.DC_LABEL_ASSETS || 'egdesk-assets',
      };

      const bootstrap = await loadBootstrap();
      const reg = await registerServiceWorker();
      const { apiDc, assetsDc, pc } = await connectWebRtc(bootstrap, dcLabels);
      shellSession.apiDc = apiDc;
      shellSession.assetsDc = assetsDc;
      shellSession.pc = pc;
      shellSession.reg = reg;

      const muxApi = new Proto.TunnelDcMux(apiDc);
      const muxAssets = new Proto.TunnelDcMux(assetsDc);
      muxApi.attach();
      muxAssets.attach();
      const muxByLabel = {};
      muxByLabel[dcLabels.api] = muxApi;
      muxByLabel[dcLabels.assets] = muxAssets;

      initSwBridge(reg, muxByLabel, Proto.pickTunnelDcLabel);
      await waitForSwControl(reg);

      const swWorker = navigator.serviceWorker.controller || reg.active;
      wireDcSwLifecycle(swWorker, apiDc, pc);
      wireDcSwLifecycle(swWorker, assetsDc, pc);
      notifySwDcState(swWorker, apiDc.readyState === 'open');

      if (shellSession._dcHeartbeat) {
        clearInterval(shellSession._dcHeartbeat);
      }
      shellSession._dcHeartbeat = setInterval(function () {
        if (!shellSession.apiDc || shellSession.apiDc.readyState !== 'open') return;
        var worker = navigator.serviceWorker.controller || shellSession.reg?.active;
        notifySwDcState(worker, true);
      }, 3000);

      hideProgress();

      const target = absoluteTunnelUrl(tunnelPath);
      let frameHost = document.getElementById('egdesk-tunnel-content');
      if (!frameHost) {
        frameHost = document.createElement('div');
        frameHost.id = 'egdesk-tunnel-content';
        document.body.appendChild(frameHost);
      }
      const iframe = document.createElement('iframe');
      iframe.title = 'Hosted application';
      iframe.sandbox = 'allow-scripts allow-same-origin allow-forms allow-popups allow-downloads';
      iframe.style.cssText = 'width:100%;height:100vh;border:0;display:block';
      frameHost.innerHTML = '';
      frameHost.appendChild(iframe);
      iframe.src = target;
    } catch (err) {
      showError(err && err.message ? err.message : 'Unexpected error');
    }
  })();
})();