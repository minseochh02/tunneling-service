/**
 * EGDesk tunnel browser client — WebRTC DC to provider, signaling via gateway WSS.
 */
(function () {
  const root = document.getElementById('egdesk-tunnel-root');
  if (!root) return;

  const tunnelId = root.dataset.tunnelId || '';
  const tunnelPath = root.dataset.tunnelPath || '/';
  const bootstrapUrl = root.dataset.bootstrapUrl || '';

  const statusEl = document.getElementById('egdesk-tunnel-status');
  const contentEl = document.getElementById('egdesk-tunnel-content');

  function setStatus(text) {
    if (statusEl) statusEl.textContent = text;
    console.log('[egdesk-tunnel]', text);
  }

  function randomId() {
    return Math.random().toString(36).slice(2) + Date.now().toString(36);
  }

  async function loadBootstrap() {
    const res = await fetch(bootstrapUrl, { credentials: 'include' });
    if (!res.ok) {
      throw new Error('bootstrap ' + res.status);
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
      ws.onerror = () => reject(new Error('ws error'));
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
        setStatus('relay error: ' + (msg.message || msg.code));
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
      const t = setTimeout(() => reject(new Error('dc timeout')), 120000);
      dc.onopen = () => {
        clearTimeout(t);
        resolve();
      };
      pc.onconnectionstatechange = () => {
        if (pc.connectionState === 'failed') {
          clearTimeout(t);
          reject(new Error('pc failed'));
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
        if (!done) reject(new Error('request timeout'));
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

  function renderResponse(resp) {
    const ct = (resp.headers && (resp.headers['content-type'] || resp.headers['Content-Type'])) || '';
    var body = resp.body || '';
    if (resp.status_code >= 400) {
      contentEl.textContent = 'HTTP ' + resp.status_code + '\n' + body;
      return;
    }
    if (ct.includes('text/html') && contentEl) {
      const iframe = document.createElement('iframe');
      iframe.style.width = '100%';
      iframe.style.height = '80vh';
      iframe.style.border = '0';
      iframe.sandbox = 'allow-scripts allow-same-origin allow-forms allow-popups';
      contentEl.innerHTML = '';
      contentEl.appendChild(iframe);
      iframe.srcdoc = body;
    } else {
      contentEl.textContent = body;
    }
  }

  (async function main() {
    try {
      setStatus('Loading bootstrap…');
      const bootstrap = await loadBootstrap();
      setStatus('Connecting WebRTC…');
      const { dc } = await connectWebRtc(bootstrap);
      setStatus('Data channel open — fetching ' + tunnelPath);
      const resp = await fetchOverDc(dc, 'GET', tunnelPath, {
        Accept: 'text/html,application/xhtml+xml,*/*',
      });
      setStatus('Loaded (HTTP ' + resp.status_code + ')');
      renderResponse(resp);
    } catch (err) {
      setStatus('Failed: ' + (err && err.message ? err.message : String(err)));
      if (contentEl) {
        contentEl.innerHTML =
          '<p>Tunnel WebRTC connection failed. <a href="' +
          tunnelPath +
          '?egdesk_transport=legacy">Try legacy transport</a></p>';
      }
    }
  })();
})();