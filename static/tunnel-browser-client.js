/**
 * EGDesk tunnel browser client — WebRTC DC to provider, signaling via gateway WSS.
 */
(function () {
  const root = document.getElementById('egdesk-tunnel-root');
  if (!root) return;

  const tunnelId = root.dataset.tunnelId || '';
  const tunnelPath = root.dataset.tunnelPath || '/';
  const bootstrapUrl = root.dataset.bootstrapUrl || '';

  const loaderEl = document.getElementById('egdesk-tunnel-loader');
  const titleEl = document.getElementById('egdesk-tunnel-title');
  const statusEl = document.getElementById('egdesk-tunnel-status');
  const stepsEl = document.getElementById('egdesk-tunnel-steps');
  const errorActionsEl = document.getElementById('egdesk-tunnel-error-actions');
  const contentEl = document.getElementById('egdesk-tunnel-content');

  const STEP_ORDER = ['bootstrap', 'webrtc', 'fetch'];

  function setStep(activeKey, detail, title) {
    if (title && titleEl) titleEl.textContent = title;
    if (statusEl && detail) statusEl.textContent = detail;
    if (stepsEl) {
      const items = stepsEl.querySelectorAll('li[data-step]');
      let passed = true;
      for (let i = 0; i < items.length; i++) {
        const key = items[i].getAttribute('data-step');
        items[i].classList.remove('egdesk-step--active', 'egdesk-step--done');
        if (key === activeKey) {
          items[i].classList.add('egdesk-step--active');
          passed = false;
        } else if (passed) {
          items[i].classList.add('egdesk-step--done');
        }
      }
    }
    console.log('[egdesk-tunnel]', activeKey, detail || '');
  }

  function legacyUrl() {
    const sep = tunnelPath.indexOf('?') >= 0 ? '&' : '?';
    return tunnelPath + sep + 'egdesk_transport=legacy';
  }

  function showError(title, detail) {
    if (loaderEl) {
      loaderEl.classList.add('egdesk-loader--error');
      loaderEl.setAttribute('aria-busy', 'false');
    }
    if (titleEl) titleEl.textContent = title;
    if (statusEl) statusEl.textContent = detail;
    if (errorActionsEl) {
      errorActionsEl.hidden = false;
      errorActionsEl.innerHTML =
        '<a href="' +
        legacyUrl() +
        '">Use standard tunnel loading</a>';
    }
  }

  function finishLoading() {
    if (loaderEl) {
      loaderEl.classList.add('egdesk-loader--done');
      const spinner = loaderEl.querySelector('.egdesk-spinner');
      if (spinner) spinner.textContent = '✓';
      setTimeout(function () {
        loaderEl.classList.add('egdesk-loader--hidden');
        loaderEl.setAttribute('aria-busy', 'false');
      }, 400);
    }
    if (contentEl) {
      contentEl.hidden = false;
      contentEl.classList.add('egdesk-content--visible');
    }
  }

  function randomId() {
    return Math.random().toString(36).slice(2) + Date.now().toString(36);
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

  async function connectWebRtc(bootstrap) {
    const pc = new RTCPeerConnection({ iceServers: bootstrap.ice_servers || [] });
    const dc = pc.createDataChannel('egdesk-tunnel', { ordered: true });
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
        showError('Connection interrupted', msg.message || msg.code || 'Relay error');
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

    await new Promise((resolve, reject) => {
      const t = setTimeout(() => reject(new Error('Secure link timed out')), 120000);
      dc.onopen = () => {
        clearTimeout(t);
        resolve();
      };
      pc.onconnectionstatechange = () => {
        if (pc.connectionState === 'failed') {
          clearTimeout(t);
          reject(new Error('Peer connection failed'));
        }
      };
    });

    ws.onclose = () => pc.close();

    return { pc, dc, ws, visitorPeer };
  }

  function dcSendJson(dc, obj) {
    dc.send(JSON.stringify(obj));
  }

  function decodeTunnelBody(msg) {
    var body = msg.body || '';
    if (!body || msg.body_encoding !== 'base64') {
      return body;
    }
    var bin = atob(body);
    var bytes = new Uint8Array(bin.length);
    for (var i = 0; i < bin.length; i++) {
      bytes[i] = bin.charCodeAt(i);
    }
    return new TextDecoder().decode(bytes);
  }

  function fetchOverDc(dc, method, path, headers) {
    const requestId = 'br_' + randomId();
    return new Promise((resolve, reject) => {
      const chunks = [];
      let done = false;
      const timer = setTimeout(() => {
        if (!done) reject(new Error('Application request timed out'));
      }, 300000);

      const onMessage = (ev) => {
        let msg;
        try {
          msg = JSON.parse(typeof ev.data === 'string' ? ev.data : '');
        } catch {
          return;
        }
        if (msg.type === 'response' && msg.request_id === requestId) {
          clearTimeout(timer);
          done = true;
          dc.removeEventListener('message', onMessage);
          resolve({
            type: 'response',
            request_id: requestId,
            status_code: msg.status_code,
            headers: msg.headers || {},
            body: decodeTunnelBody(msg),
          });
        } else if (msg.type === 'stream_chunk' && msg.request_id === requestId) {
          if (msg.body) chunks.push(msg.body);
        } else if (msg.type === 'stream_end' && msg.request_id === requestId) {
          clearTimeout(timer);
          done = true;
          dc.removeEventListener('message', onMessage);
          resolve({
            type: 'response',
            request_id: requestId,
            status_code: msg.status_code || 200,
            headers: msg.headers || {},
            body: chunks.join(''),
          });
        }
      };
      dc.addEventListener('message', onMessage);

      var reqHeaders = headers || { Accept: 'text/html,application/xhtml+xml,*/*' };
      if (tunnelId) {
        reqHeaders['x-forwarded-host'] = window.location.host;
      }
      dcSendJson(dc, {
        type: 'request',
        request_id: requestId,
        method: method,
        path: path,
        headers: reqHeaders,
        tunnel_id: tunnelId || undefined,
      });
    });
  }

  function renderErrorResponse(resp) {
    finishLoading();
    if (!contentEl) return;
    contentEl.innerHTML =
      '<div style="padding:2rem;font-family:system-ui,sans-serif;max-width:32rem;margin:2rem auto">' +
      '<h1 style="font-size:1.1rem;margin:0 0 .5rem">Application returned HTTP ' +
      resp.status_code +
      '</h1>' +
      '<p style="color:#5c6b7f;font-size:.9rem">The secure link worked, but the page could not be loaded.</p>' +
      '<p><a href="' +
      legacyUrl() +
      '">Try standard tunnel loading</a></p></div>';
  }

  function renderResponse(resp) {
    const ct = (resp.headers && (resp.headers['content-type'] || resp.headers['Content-Type'])) || '';
    var body = resp.body || '';
    if (resp.status_code >= 400) {
      renderErrorResponse(resp);
      return;
    }
    finishLoading();
    if (ct.includes('text/html') && contentEl) {
      const iframe = document.createElement('iframe');
      iframe.title = 'Hosted application';
      iframe.sandbox = 'allow-scripts allow-same-origin allow-forms allow-popups';
      contentEl.innerHTML = '';
      contentEl.appendChild(iframe);
      iframe.srcdoc = body;
    } else if (contentEl) {
      contentEl.textContent = body;
    }
  }

  (async function main() {
    try {
      setStep('bootstrap', 'Checking tunnel and your workspace…', 'Connecting');
      const bootstrap = await loadBootstrap();
      setStep('webrtc', 'Negotiating an encrypted direct link…', 'Securing channel');
      const { dc } = await connectWebRtc(bootstrap);
      setStep('fetch', 'Requesting your application…', 'Loading');
      const resp = await fetchOverDc(dc, 'GET', tunnelPath, {
        Accept: 'text/html,application/xhtml+xml,*/*',
      });
      STEP_ORDER.forEach(function (k) {
        const el = stepsEl && stepsEl.querySelector('[data-step="' + k + '"]');
        if (el) {
          el.classList.remove('egdesk-step--active');
          el.classList.add('egdesk-step--done');
        }
      });
      renderResponse(resp);
    } catch (err) {
      showError(
        'Could not connect',
        err && err.message ? err.message : 'An unexpected error occurred.',
      );
    }
  })();
})();