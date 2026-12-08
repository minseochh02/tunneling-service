"""
Bandwidth optimization utilities for the EGDesk tunneling gateway.

1. SSE-safe, binary-aware HTTP GZip ASGI middleware (`TunnelGZipMiddleware`) so
   HTML/JS/CSS/JSON responses from hosted projects and gateway routers are
   compressed before leaving Render.
2. Backwards-compatible `EGB1` binary WebSocket framing + gzip payload
   compression to eliminate +33% base64 inflation on binary uploads and cut
   text/JSON WebSocket egress by 70-90%.
3. Stripping of noisy Cloudflare/Render edge headers before forwarding requests
   over WebSocket.
4. Bounded in-memory bandwidth telemetry to surface top tunnels/paths in Render
   logs.
"""

from __future__ import annotations

import base64
import gzip
import json
import struct
import time
import zlib
from typing import Any, Callable

EGB1_MAGIC = b"EGB1"
EGB1_HEADER_STRUCT = struct.Struct(">I")

# Minimum payload size to bother gzip-compressing
GZIP_MIN_BYTES = 1024
# Maximum decompressed response body accepted from a tunnel client (32 MiB)
MAX_DECOMPRESSED_BODY_BYTES = 32 * 1024 * 1024

# MIME prefixes/types that are already compressed or streaming (skip HTTP gzip)
_INCOMPRESSIBLE_MIME_PREFIXES = (
    "image/",
    "audio/",
    "video/",
    "font/",
    "multipart/",
)
_INCOMPRESSIBLE_MIME_EXACT = frozenset(
    {
        "text/event-stream",
        "application/zip",
        "application/gzip",
        "application/x-gzip",
        "application/x-bzip2",
        "application/x-xz",
        "application/zstd",
        "application/br",
        "application/pdf",
        "application/octet-stream",
        "application/wasm",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    }
)

# Noisy edge/CDN/hop-by-hop/client-hint headers not needed by local EGDesk / Next.js apps
STRIP_EDGE_REQUEST_HEADERS = frozenset(
    {
        # Hop-by-hop headers (desktop tunnel-http-forward.ts strips these anyway)
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "expect",
        # Cloudflare / Render / AWS edge metadata
        "cf-ray",
        "cf-visitor",
        "cf-ipcountry",
        "cf-ew-via",
        "cf-worker",
        "cf-region",
        "cf-region-code",
        "cf-postal-code",
        "cf-timezone",
        "cdn-loop",
        "render-proxy-ttl",
        "x-render-origin-server",
        "x-render-routing",
        "x-request-start",
        "x-request-id",
        "x-amzn-trace-id",
        "x-forwarded-port",
        "x-forwarded-scheme",
        "nel",
        "report-to",
        "priority",
        # Browser client-hint / prefetch noise
        "dnt",
        "pragma",
        "upgrade-insecure-requests",
        "sec-purpose",
        "purpose",
        "x-purpose",
        "x-moz",
        "sec-ch-ua",
        "sec-ch-ua-mobile",
        "sec-ch-ua-platform",
        "sec-ch-ua-full-version",
        "sec-ch-ua-full-version-list",
        "sec-ch-ua-arch",
        "sec-ch-ua-bitness",
        "sec-ch-ua-model",
        "sec-ch-ua-platform-version",
    }
)


def is_compressible_content_type(content_type: str | None) -> bool:
    """Return True if a MIME type is likely to benefit from gzip compression."""
    if not content_type:
        return True
    mime = content_type.split(";", 1)[0].strip().lower()
    if not mime:
        return True
    if mime == "image/svg+xml":
        return True
    if mime in _INCOMPRESSIBLE_MIME_EXACT:
        return False
    for prefix in _INCOMPRESSIBLE_MIME_PREFIXES:
        if mime.startswith(prefix):
            return False
    return True


def strip_edge_request_headers(headers: dict[str, str]) -> dict[str, str]:
    """Remove noisy CDN/Render proxy headers before forwarding over WebSocket."""
    return {
        k: v
        for k, v in headers.items()
        if k.lower() not in STRIP_EDGE_REQUEST_HEADERS
    }


def gunzip_bounded(data: bytes, max_bytes: int = MAX_DECOMPRESSED_BODY_BYTES) -> bytes:
    """Decompress gzip bytes while enforcing a strict output byte cap (zip-bomb guard)."""
    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = bytearray()
    chunk_size = 64 * 1024
    mv = memoryview(data)
    offset = 0
    while offset < len(mv):
        chunk = dec.decompress(mv[offset : offset + chunk_size], max_bytes - len(out) + 1)
        out.extend(chunk)
        if len(out) > max_bytes:
            raise ValueError(f"Decompressed payload exceeds cap ({max_bytes} bytes)")
        offset += chunk_size
    tail = dec.flush(max_bytes - len(out) + 1)
    out.extend(tail)
    if len(out) > max_bytes:
        raise ValueError(f"Decompressed payload exceeds cap ({max_bytes} bytes)")
    return bytes(out)


def encode_egb1_frame(
    meta: dict[str, Any],
    raw_body: bytes,
    content_type: str = "",
    *,
    compress_level: int = 6,
) -> tuple[bytes, str]:
    """
    Pack metadata + body into an EGB1 binary WebSocket frame.
    Format: b"EGB1" + uint32_be(header_len) + utf8_json_header + body_bytes.
    Returns (frame_bytes, body_encoding) where body_encoding is 'gzip' or 'raw'.
    """
    payload = raw_body
    body_encoding = "raw"
    if len(raw_body) >= GZIP_MIN_BYTES and is_compressible_content_type(content_type):
        compressed = gzip.compress(raw_body, compresslevel=compress_level)
        if len(compressed) < int(len(raw_body) * 0.92):
            payload = compressed
            body_encoding = "gzip"

    header_dict = dict(meta)
    header_dict.pop("body", None)
    header_dict["body_encoding"] = body_encoding
    header_bytes = json.dumps(header_dict, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    frame = (
        EGB1_MAGIC
        + EGB1_HEADER_STRUCT.pack(len(header_bytes))
        + header_bytes
        + payload
    )
    return frame, body_encoding


def decode_egb1_frame(frame: bytes, max_body_bytes: int = MAX_DECOMPRESSED_BODY_BYTES) -> dict[str, Any]:
    """
    Unpack an EGB1 binary WebSocket frame back into a dict matching the legacy
    JSON frame shape, with `_raw_body_bytes` populated for zero-copy decoding.
    """
    if len(frame) < 8 or frame[:4] != EGB1_MAGIC:
        raise ValueError("Not a valid EGB1 binary frame")
    (header_len,) = EGB1_HEADER_STRUCT.unpack_from(frame, 4)
    header_end = 8 + header_len
    if header_end > len(frame):
        raise ValueError("Truncated EGB1 binary frame header")
    meta = json.loads(frame[8:header_end].decode("utf-8"))
    if not isinstance(meta, dict):
        raise ValueError("EGB1 header must be a JSON object")
    raw_payload = frame[header_end:]
    body_encoding = (meta.get("body_encoding") or "raw").lower()
    if body_encoding == "gzip":
        decoded_bytes = gunzip_bounded(raw_payload, max_bytes=max_body_bytes)
    elif body_encoding == "raw":
        decoded_bytes = raw_payload
    else:
        raise ValueError(f"Unsupported EGB1 body_encoding: {body_encoding}")
    meta["_raw_body_bytes"] = decoded_bytes
    return meta


def encode_gzip_base64_body(
    raw: bytes,
    content_type: str = "",
    *,
    compress_level: int = 6,
) -> tuple[str, str] | None:
    """
    Compress raw bytes with gzip and base64-encode if it saves >= 15% over raw size.
    Returns (b64_str, "gzip+base64") or None when compression isn't worthwhile.
    """
    if len(raw) < GZIP_MIN_BYTES or not is_compressible_content_type(content_type):
        return None
    compressed = gzip.compress(raw, compresslevel=compress_level)
    b64 = base64.b64encode(compressed).decode("ascii")
    if len(b64) < int(len(raw) * 0.85):
        return b64, "gzip+base64"
    return None


def decode_tunnel_body_bytes(
    body: str | None,
    body_encoding: str | None,
    raw_body_bytes: bytes | None = None,
    max_body_bytes: int = MAX_DECOMPRESSED_BODY_BYTES,
) -> bytes:
    """Decode desktop client WS response body (binary frame, gzip+base64, base64, or UTF-8)."""
    if raw_body_bytes is not None:
        return raw_body_bytes
    if not body:
        return b""
    enc = (body_encoding or "").lower()
    if enc == "gzip+base64":
        return gunzip_bounded(base64.b64decode(body), max_bytes=max_body_bytes)
    if enc == "base64":
        return base64.b64decode(body)
    return body.encode("utf-8")


class BandwidthTracker:
    """Bounded in-memory tracker for WS & HTTP egress bytes to spot top bandwidth drivers."""

    def __init__(
        self,
        *,
        summary_interval_sec: float = 300.0,
        large_ws_threshold_bytes: int = 256 * 1024,
        max_keys: int = 200,
        log_fn: Callable[[str], None] | None = None,
    ) -> None:
        self.summary_interval_sec = summary_interval_sec
        self.large_ws_threshold_bytes = large_ws_threshold_bytes
        self.max_keys = max_keys
        self._log = log_fn or (lambda msg: print(msg, flush=True))
        self._last_summary_ts = time.monotonic()
        self.ws_wire_bytes = 0
        self.ws_raw_bytes = 0
        self.http_wire_bytes = 0
        self.http_raw_bytes = 0
        self._by_tunnel: dict[str, int] = {}
        self._by_path: dict[str, int] = {}

    def _bump(self, bucket: dict[str, int], key: str, delta: int) -> None:
        if key in bucket:
            bucket[key] += delta
        elif len(bucket) < self.max_keys:
            bucket[key] = delta
        else:
            # Evict smallest entry to keep memory strictly bounded
            smallest_k = min(bucket, key=bucket.get)  # type: ignore[arg-type]
            if delta > bucket[smallest_k]:
                del bucket[smallest_k]
                bucket[key] = delta

    def record_ws_egress(
        self,
        *,
        tunnel_id: str,
        method: str,
        path: str,
        raw_bytes: int,
        wire_bytes: int,
        encoding: str,
    ) -> None:
        self.ws_raw_bytes += raw_bytes
        self.ws_wire_bytes += wire_bytes
        self._bump(self._by_tunnel, tunnel_id or "unknown", wire_bytes)
        short_path = (path or "/").split("?", 1)[0][:80]
        self._bump(self._by_path, f"{method.upper()} {short_path}", wire_bytes)

        if wire_bytes >= self.large_ws_threshold_bytes or raw_bytes >= self.large_ws_threshold_bytes:
            saved_pct = (
                round((1.0 - wire_bytes / raw_bytes) * 100.0, 1)
                if raw_bytes > 0
                else 0.0
            )
            self._log(
                f"📊 [bandwidth-large-ws] tunnel={tunnel_id} {method.upper()} {short_path} "
                f"raw={raw_bytes}B wire={wire_bytes}B enc={encoding} saved={saved_pct}%"
            )
        self._maybe_emit_summary()

    def record_http_egress(self, *, raw_bytes: int, wire_bytes: int) -> None:
        self.http_raw_bytes += raw_bytes
        self.http_wire_bytes += wire_bytes
        self._maybe_emit_summary()

    def _maybe_emit_summary(self) -> None:
        now = time.monotonic()
        if now - self._last_summary_ts < self.summary_interval_sec:
            return
        if self.ws_wire_bytes == 0 and self.http_wire_bytes == 0:
            self._last_summary_ts = now
            return
        self._last_summary_ts = now
        top_tunnels = sorted(self._by_tunnel.items(), key=lambda kv: kv[1], reverse=True)[:5]
        top_paths = sorted(self._by_path.items(), key=lambda kv: kv[1], reverse=True)[:5]
        ws_saved = max(0, self.ws_raw_bytes - self.ws_wire_bytes)
        http_saved = max(0, self.http_raw_bytes - self.http_wire_bytes)
        self._log(
            f"📊 [bandwidth-summary] ws_wire={self.ws_wire_bytes / 1_048_576:.2f}MB "
            f"(saved={ws_saved / 1_048_576:.2f}MB) "
            f"http_wire={self.http_wire_bytes / 1_048_576:.2f}MB "
            f"(saved={http_saved / 1_048_576:.2f}MB) "
            f"top_tunnels={[(k, round(v / 1_048_576, 2)) for k, v in top_tunnels]} "
            f"top_ws_paths={[(k, round(v / 1_048_576, 2)) for k, v in top_paths]}"
        )


class TunnelGZipMiddleware:
    """
    SSE-safe, binary-aware ASGI GZip middleware.

    Compresses single-chunk (non-streaming) HTTP responses >= `minimum_size`
    when the client accepts `gzip`, skipping `text/event-stream`, already-encoded
    responses, and incompressible binary MIME types.
    """

    def __init__(
        self,
        app: Any,
        *,
        minimum_size: int = GZIP_MIN_BYTES,
        compresslevel: int = 6,
        tracker: BandwidthTracker | None = None,
    ) -> None:
        self.app = app
        self.minimum_size = minimum_size
        self.compresslevel = compresslevel
        self.tracker = tracker

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        # Check Accept-Encoding for gzip
        accept_encoding = ""
        for k, v in scope.get("headers") or ():
            if k.lower() == b"accept-encoding":
                accept_encoding = v.decode("latin-1", errors="ignore").lower()
                break
        if "gzip" not in accept_encoding:
            await self.app(scope, receive, send)
            return

        if scope.get("method", "").upper() == "HEAD":
            await self.app(scope, receive, send)
            return

        start_message: dict[str, Any] | None = None
        passthrough = False

        async def send_wrapper(message: dict[str, Any]) -> None:
            nonlocal start_message, passthrough

            if passthrough:
                await send(message)
                return

            msg_type = message.get("type")
            if msg_type == "http.response.start":
                status = int(message.get("status", 200))
                headers = list(message.get("headers") or ())
                content_type = ""
                has_encoding = False
                content_length: int | None = None
                for hk, hv in headers:
                    hkl = hk.lower()
                    if hkl == b"content-type":
                        content_type = hv.decode("latin-1", errors="ignore")
                    elif hkl == b"content-encoding":
                        has_encoding = True
                    elif hkl == b"content-length":
                        try:
                            content_length = int(hv.decode("latin-1").strip())
                        except ValueError:
                            content_length = None

                if (
                    status < 200
                    or status in (204, 304)
                    or has_encoding
                    or not is_compressible_content_type(content_type)
                    or (content_length is not None and content_length < self.minimum_size)
                ):
                    passthrough = True
                    await send(message)
                    return

                start_message = message
                return

            if msg_type == "http.response.body":
                body = message.get("body") or b""
                more_body = bool(message.get("more_body", False))

                # Streaming response (e.g. StreamingResponse / SSE): pass through immediately
                if more_body or start_message is None:
                    passthrough = True
                    if start_message is not None:
                        await send(start_message)
                        start_message = None
                    await send(message)
                    return

                raw_len = len(body)
                if raw_len < self.minimum_size:
                    await send(start_message)
                    await send(message)
                    if self.tracker is not None:
                        self.tracker.record_http_egress(raw_bytes=raw_len, wire_bytes=raw_len)
                    return

                compressed = gzip.compress(body, compresslevel=self.compresslevel)
                if len(compressed) >= raw_len:
                    await send(start_message)
                    await send(message)
                    if self.tracker is not None:
                        self.tracker.record_http_egress(raw_bytes=raw_len, wire_bytes=raw_len)
                    return

                # Update headers: replace content-length, add content-encoding & vary
                new_headers: list[tuple[bytes, bytes]] = []
                vary_values: list[str] = []
                for hk, hv in start_message.get("headers") or ():
                    hkl = hk.lower()
                    if hkl == b"content-length":
                        continue
                    if hkl == b"vary":
                        vary_values.append(hv.decode("latin-1", errors="ignore"))
                        continue
                    new_headers.append((hk, hv))

                new_headers.append((b"content-encoding", b"gzip"))
                new_headers.append((b"content-length", str(len(compressed)).encode("ascii")))
                if not any("accept-encoding" in v.lower() for v in vary_values):
                    vary_values.append("Accept-Encoding")
                new_headers.append((b"vary", ", ".join(vary_values).encode("latin-1")))

                updated_start = dict(start_message)
                updated_start["headers"] = new_headers
                await send(updated_start)
                await send({"type": "http.response.body", "body": compressed, "more_body": False})
                if self.tracker is not None:
                    self.tracker.record_http_egress(raw_bytes=raw_len, wire_bytes=len(compressed))
                return

            await send(message)

        await self.app(scope, receive, send_wrapper)
