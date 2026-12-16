/**
 * EGDesk tunnel DC protocol v2 — multiplexed HTTP over RTCDataChannel.
 * Shared by the page bridge and service worker (importScripts).
 */
(function (root) {
  var MAGIC = 'ET2';
  var CHUNK_MIN = 16 * 1024;
  var CHUNK_MAX = 64 * 1024;
  var CHUNK_DEFAULT = 32 * 1024;
  var BUFFERED_LOW_WATER = 256 * 1024;
  var BUFFERED_HIGH_WATER = 512 * 1024;

  function utf8Encode(str) {
    return new TextEncoder().encode(str);
  }

  function utf8Decode(buf) {
    return new TextDecoder().decode(buf);
  }

  function writeU16(be, offset, val) {
    be.setUint16(offset, val, false);
  }

  function toUint8Array(payload) {
    if (!payload) return new Uint8Array(0);
    if (payload instanceof Uint8Array) return payload;
    if (payload instanceof ArrayBuffer) return new Uint8Array(payload);
    if (ArrayBuffer.isView(payload)) {
      return new Uint8Array(payload.buffer, payload.byteOffset, payload.byteLength);
    }
    return new Uint8Array(0);
  }

  function packChunkFrame(metaJson, payload) {
    var meta = utf8Encode(metaJson);
    if (meta.length > 65535) throw new Error('chunk meta too large');
    var pay = toUint8Array(payload);
    var payLen = pay.byteLength;
    var out = new Uint8Array(7 + meta.length + payLen);
    out[0] = 69;
    out[1] = 84;
    out[2] = 50;
    out[3] = 1;
    out[4] = 0;
    var dv = new DataView(out.buffer);
    writeU16(dv, 5, meta.length);
    out.set(meta, 7);
    if (payLen) out.set(pay, 7 + meta.length);
    return out.buffer;
  }

  function unpackChunkFrame(buf) {
    var u8 = new Uint8Array(buf);
    if (u8.length < 7 || u8[0] !== 69 || u8[1] !== 84 || u8[2] !== 50 || u8[3] !== 1) return null;
    var metaLen = new DataView(buf).getUint16(5, false);
    if (7 + metaLen > u8.length) return null;
    var meta = utf8Decode(u8.subarray(7, 7 + metaLen));
    var payload = u8.subarray(7 + metaLen);
    return { meta: JSON.parse(meta), payload: payload };
  }

  var DC_LABEL_API = 'egdesk-api';
  var DC_LABEL_ASSETS = 'egdesk-assets';
  /** Single-channel visitors; must match desktop answerer until multi-DC EGDesk ships. */
  var DC_LABEL_LEGACY = 'egdesk-tunnel';

  /**
   * Pick visitor SCTP lane: API (mutating + /api/*) vs assets (/_next/static, file extensions).
   * @returns {string} DC label
   */
  var STREAM_SEGMENT_RE = /(?:^|\/)(?:sse|stream)\/?$/;

  /** Detect SSE / streaming HTTP requests for WebRTC DC streaming. */
  function isStreamHttpRequest(method, path, headers) {
    var m = (method || 'GET').toUpperCase();
    if (m !== 'GET' && m !== 'HEAD') return false;
    var accept = '';
    if (headers) {
      accept = (
        headers.accept ||
        headers.Accept ||
        headers['accept'] ||
        ''
      ).toLowerCase();
    }
    if (accept.indexOf('text/event-stream') >= 0) return true;
    var pathOnly = (path || '').split('?')[0];
    return STREAM_SEGMENT_RE.test(pathOnly);
  }

  function pickTunnelDcLabel(method, path) {
    var m = (method || 'GET').toUpperCase();
    if (m !== 'GET' && m !== 'HEAD') {
      return DC_LABEL_API;
    }
    var p = (path || '').split('?')[0];
    if (/\/api\//.test(p)) {
      return DC_LABEL_API;
    }
    if (p.indexOf('__') >= 0) {
      return DC_LABEL_API;
    }
    if (p.indexOf('/_next/static/') >= 0) {
      return DC_LABEL_ASSETS;
    }
    if (/\.(woff2?|js|css|map|png|jpe?g|webp|svg|gif|ico)(\?|$)/i.test(p)) {
      return DC_LABEL_ASSETS;
    }
    return DC_LABEL_API;
  }

  function egdeskTrace(requestId, hop, detail) {
    var extra = detail ? ' ' + String(detail) : '';
    console.log('[egdesk-trace] request_id=' + requestId + ' hop=' + hop + ' t=' + Date.now() + extra);
  }

  function waitDcDrain(dc) {
    return new Promise(function (resolve) {
      if (!dc || dc.bufferedAmount <= BUFFERED_LOW_WATER) {
        resolve();
        return;
      }
      var tick = function () {
        if (dc.bufferedAmount <= BUFFERED_LOW_WATER) {
          resolve();
          return;
        }
        if (dc.readyState !== 'open') {
          resolve();
          return;
        }
        setTimeout(tick, 10);
      };
      tick();
    });
  }

  function TunnelDcMux(dc) {
    this.dc = dc;
    this.pending = Object.create(null);
    this.inboundReq = Object.create(null);
    this.chunkSize = CHUNK_DEFAULT;
  }

  TunnelDcMux.prototype._tryCompleteBuffered = function (id, p) {
    if (!p || p.streaming || !p.metaReceived) return false;
    var expected = p.bodyLength || 0;
    if (expected === 0) {
      if (!p.endReceived) return false;
      return this._finalizeBuffered(id, p, new Uint8Array(0));
    }
    if (p.receivedBytes < expected) return false;
    var ordered = [];
    if (p.finSeq >= 0) {
      for (var i = 0; i <= p.finSeq; i++) {
        if (!p.chunksBySeq[i]) return false;
        ordered.push(p.chunksBySeq[i]);
      }
    } else if (p.hasSeqChunks) {
      var seqKeys = Object.keys(p.chunksBySeq).map(Number).sort(function (a, b) {
        return a - b;
      });
      for (var k = 0; k < seqKeys.length; k++) {
        if (seqKeys[k] !== k) return false;
        ordered.push(p.chunksBySeq[k]);
      }
    } else {
      ordered = p.chunks;
    }
    return this._finalizeBuffered(id, p, concatChunks(ordered));
  };

  TunnelDcMux.prototype._finalizeBuffered = function (id, p, body) {
    if (p.dcWatch) clearInterval(p.dcWatch);
    if (p.timer) clearTimeout(p.timer);
    delete this.pending[id];
    egdeskTrace(id, 'dc_response_complete', 'status=' + (p.status || 200) + ' body_bytes=' + body.byteLength);
    p.resolve({
      status_code: p.status || 200,
      headers: p.headers || {},
      body: body,
    });
    return true;
  };

  TunnelDcMux.prototype._emitToWaiter = function (id, evt) {
    var p = this.pending[id];
    if (!p) return;
    if (evt.type === 'response_meta') {
      p.status = evt.status_code;
      p.headers = evt.headers || {};
      p.bodyLength = evt.body_length || 0;
      p.metaReceived = true;
      this._tryCompleteBuffered(id, p);
    } else if (evt.type === 'response_start') {
      p.status = evt.status_code;
      p.headers = evt.headers || {};
      p.streaming = true;
      if (p.timer) {
        clearTimeout(p.timer);
        p.timer = null;
      }
      if (p.onStreamStart) {
        p.onStreamStart({ status_code: p.status, headers: p.headers });
      }
    } else if (evt.type === 'response_chunk') {
      if (p.streaming) {
        if (p.onStreamChunk) p.onStreamChunk(evt.payload);
      } else {
        var seq = typeof evt.seq === 'number' ? evt.seq : -1;
        if (seq >= 0) {
          p.hasSeqChunks = true;
          if (!p.chunksBySeq[seq]) {
            p.chunksBySeq[seq] = evt.payload;
            p.receivedBytes += evt.payload.byteLength;
          }
          if (evt.fin) {
            p.finSeq = seq;
            p.endReceived = true;
          }
        } else {
          p.chunks.push(evt.payload);
          p.receivedBytes += evt.payload.byteLength;
          if (evt.fin) {
            p.endReceived = true;
          }
        }
        this._tryCompleteBuffered(id, p);
      }
    } else if (evt.type === 'response_end') {
      if (p.streaming) {
        if (p.dcWatch) clearInterval(p.dcWatch);
        if (p.timer) clearTimeout(p.timer);
        delete this.pending[id];
        if (p.onStreamEnd) p.onStreamEnd();
        egdeskTrace(id, 'dc_stream_end', 'status=' + (p.status || 200));
        p.resolve({
          status_code: p.status || 200,
          headers: p.headers || {},
          streaming: true,
        });
        return;
      }
      p.endReceived = true;
      this._tryCompleteBuffered(id, p);
    } else if (evt.type === 'error') {
      if (p.dcWatch) clearInterval(p.dcWatch);
      clearTimeout(p.timer);
      delete this.pending[id];
      p.reject(new Error(evt.message || 'tunnel error'));
    }
  };

  TunnelDcMux.prototype.handleMessage = function (data) {
    if (typeof data === 'string') {
      var msg;
      try {
        msg = JSON.parse(data);
      } catch {
        return;
      }
      if (!msg || msg.v !== 2) return;
      if (
        msg.type === 'response_meta' ||
        msg.type === 'response_start' ||
        msg.type === 'response_end' ||
        msg.type === 'error'
      ) {
        this._emitToWaiter(msg.request_id, msg);
      }
      return;
    }
    if (data instanceof ArrayBuffer) {
      var unpacked = unpackChunkFrame(data);
      if (!unpacked) return;
      var m = unpacked.meta;
      if (m.dir === 'res') {
        this._emitToWaiter(m.id, {
          type: 'response_chunk',
          payload: unpacked.payload,
          seq: typeof m.seq === 'number' ? m.seq : -1,
          fin: Boolean(m.fin),
        });
      }
    }
  };

  function concatChunks(chunks) {
    var total = 0;
    for (var i = 0; i < chunks.length; i++) total += chunks[i].byteLength;
    var out = new Uint8Array(total);
    var off = 0;
    for (var j = 0; j < chunks.length; j++) {
      out.set(new Uint8Array(chunks[j]), off);
      off += chunks[j].byteLength;
    }
    return out;
  }

  TunnelDcMux.prototype.rejectAllPending = function (reason) {
    var msg = reason || 'data channel closed';
    var ids = Object.keys(this.pending);
    for (var i = 0; i < ids.length; i++) {
      var id = ids[i];
      var p = this.pending[id];
      if (!p) continue;
      if (p.dcWatch) clearInterval(p.dcWatch);
      clearTimeout(p.timer);
      delete this.pending[id];
      egdeskTrace(id, 'dc_rejected', 'reason=' + msg);
      p.reject(new Error(msg));
    }
  };

  function rejectPending(self, id, p, reason, errMsg) {
    if (!p) return;
    if (p.dcWatch) clearInterval(p.dcWatch);
    clearTimeout(p.timer);
    delete self.pending[id];
    egdeskTrace(id, 'dc_rejected', 'reason=' + reason);
    p.reject(new Error(errMsg || reason));
  }

  TunnelDcMux.prototype.cancelStream = function (requestId) {
    var dc = this.dc;
    if (!dc || dc.readyState !== 'open' || !requestId) return;
    try {
      dc.send(JSON.stringify({ v: 2, type: 'stream_cancel', request_id: requestId }));
    } catch (_) {
      /* ignore */
    }
  };

  TunnelDcMux.prototype.httpFetch = function (spec) {
    var self = this;
    var id = spec.request_id || 'br_' + Math.random().toString(36).slice(2) + Date.now().toString(36);
    var dc = this.dc;
    var method = (spec.method || 'GET').toUpperCase();
    var streaming = Boolean(spec.streaming);
    var defaultTimeout = method === 'GET' || method === 'HEAD' ? 11000 : 118000;
    var timeoutMs =
      typeof spec.timeoutMs === 'number' && spec.timeoutMs > 0 ? spec.timeoutMs : defaultTimeout;
    return new Promise(function (resolve, reject) {
      if (!dc || dc.readyState !== 'open') {
        egdeskTrace(id, 'dc_rejected', 'reason=not_open state=' + (dc ? dc.readyState : 'none'));
        reject(new Error('data channel not open'));
        return;
      }

      var timer = setTimeout(function () {
        var p = self.pending[id];
        if (streaming && p && p.streaming) {
          return;
        }
        console.warn('[egdesk-dc] request timeout', id, method, spec.path || '/', timeoutMs + 'ms');
        rejectPending(self, id, p, 'request_timeout', 'request timeout');
      }, timeoutMs);
      var pending = {
        resolve: resolve,
        reject: reject,
        timer: timer,
        chunks: [],
        chunksBySeq: Object.create(null),
        hasSeqChunks: false,
        receivedBytes: 0,
        metaReceived: false,
        bodyLength: 0,
        endReceived: false,
        finSeq: -1,
        streaming: streaming,
        onStreamStart: spec.onStreamStart,
        onStreamChunk: spec.onStreamChunk,
        onStreamEnd: spec.onStreamEnd,
        dcWatch: null,
      };
      self.pending[id] = pending;

      pending.dcWatch = setInterval(function () {
        if (!dc || dc.readyState !== 'open') {
          rejectPending(self, id, self.pending[id], 'dc_closed_while_pending', 'data channel closed');
        }
      }, 400);

      var bodyLen = 0;
      if (spec.body) {
        if (spec.body.byteLength !== undefined) bodyLen = spec.body.byteLength;
        else if (spec.body instanceof ArrayBuffer) bodyLen = spec.body.byteLength;
      }

      // Split ?query into query_params (matching gateway WSS request shape) so desktop
      // coding-request-router.ts preserves query parameters (?_rsc=..., ?tab=..., etc.)
      // instead of stripping them in validateAndNormalizeProjectSubPath.
      var rawPath = spec.path || '/';
      var qIdx = rawPath.indexOf('?');
      var cleanPath = qIdx >= 0 ? rawPath.slice(0, qIdx) || '/' : rawPath;
      var queryParams = undefined;
      if (qIdx >= 0) {
        var sp = new URLSearchParams(rawPath.slice(qIdx + 1));
        var qp = {};
        var hasQp = false;
        sp.forEach(function (val, key) {
          qp[key] = val;
          hasQp = true;
        });
        if (hasQp) {
          queryParams = qp;
        }
      }

      var meta = {
        v: 2,
        type: 'request',
        request_id: id,
        method: (spec.method || 'GET').toUpperCase(),
        path: cleanPath,
        query_params: queryParams,
        headers: spec.headers || {},
        tunnel_id: spec.tunnel_id,
        body_length: bodyLen,
      };

      console.log(
        '[egdesk-dc] request',
        id,
        meta.method,
        meta.path,
        'body_length=' + bodyLen,
      );

      try {
        dc.send(JSON.stringify(meta));
        egdeskTrace(id, 'dc_sent', meta.method + ' ' + (meta.path || '/'));
      } catch (sendErr) {
        var sendMsg = sendErr && sendErr.message ? sendErr.message : String(sendErr);
        rejectPending(self, id, pending, 'send_failed', sendMsg);
        return;
      }

      var body = spec.body;
      if (!bodyLen) return;

      (async function sendBody() {
        var u8 = body instanceof Uint8Array ? body : new Uint8Array(body);
        var seq = 0;
        for (var off = 0; off < u8.length; off += self.chunkSize) {
          await waitDcDrain(dc);
          if (dc.readyState !== 'open') {
            rejectPending(self, id, self.pending[id], 'dc_closed_during_body', 'dc closed');
            return;
          }
          var end = Math.min(off + self.chunkSize, u8.length);
          var slice = u8.subarray(off, end);
          var fin = end >= u8.length;
          var chunkMeta = JSON.stringify({
            id: id,
            seq: seq++,
            dir: 'req',
            fin: fin,
          });
          dc.send(packChunkFrame(chunkMeta, slice));
        }
      })().catch(function (err) {
        console.warn('[egdesk-dc] request body send failed', id, err && err.message ? err.message : err);
        rejectPending(self, id, self.pending[id], 'body_send_failed', err && err.message ? err.message : 'body send failed');
      });
    });
  };

  TunnelDcMux.prototype.attach = function () {
    var self = this;
    this._onMessage = function (ev) {
      self.handleMessage(ev.data);
    };
    this.dc.addEventListener('message', this._onMessage);
    this._onClose = function () {
      var n = Object.keys(self.pending).length;
      if (n) {
        console.warn('[egdesk-dc] channel closed — rejecting ' + n + ' pending request(s)');
      }
      self.rejectAllPending('data channel closed');
    };
    this._onError = function () {
      console.warn('[egdesk-dc] channel error — rejecting pending request(s)');
      self.rejectAllPending('data channel error');
    };
    this.dc.addEventListener('close', this._onClose);
    this.dc.addEventListener('error', this._onError);
  };

  TunnelDcMux.prototype.detach = function () {
    if (this._onMessage) this.dc.removeEventListener('message', this._onMessage);
    if (this._onClose) this.dc.removeEventListener('close', this._onClose);
    if (this._onError) this.dc.removeEventListener('error', this._onError);
    this.rejectAllPending('mux detached');
  };

  root.TunnelDcProtocol = {
    egdeskTrace: egdeskTrace,
    DC_LABEL_API: DC_LABEL_API,
    DC_LABEL_ASSETS: DC_LABEL_ASSETS,
    DC_LABEL_LEGACY: DC_LABEL_LEGACY,
    pickTunnelDcLabel: pickTunnelDcLabel,
    isStreamHttpRequest: isStreamHttpRequest,
    MAGIC: MAGIC,
    CHUNK_MIN: CHUNK_MIN,
    CHUNK_MAX: CHUNK_MAX,
    CHUNK_DEFAULT: CHUNK_DEFAULT,
    BUFFERED_LOW_WATER: BUFFERED_LOW_WATER,
    packChunkFrame: packChunkFrame,
    unpackChunkFrame: unpackChunkFrame,
    waitDcDrain: waitDcDrain,
    concatChunks: concatChunks,
    TunnelDcMux: TunnelDcMux,
  };
})(typeof self !== 'undefined' ? self : globalThis);