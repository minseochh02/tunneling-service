from custom_domain_path import (
    inject_canonical_visitor_origin_headers,
    inject_custom_domain_project_path,
    resolve_custom_domain_forward_path,
    strip_tunnel_path_prefix,
    visitor_gateway_path,
)
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, Response, Cookie
from starlette.websockets import WebSocketState
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
import asyncio
import json
import logging
import uuid
import os
import hashlib
import secrets
import time
import httpx
from datetime import datetime, timedelta
from urllib.parse import quote
from dotenv import load_dotenv
from supabase import create_client, Client
from sheet_sync_router import sheet_sync_router
from bizinfo_router import bizinfo_router, handle_bizinfo_http
from bizverify_router import bizverify_router, handle_bizverify_http
from nps_router import nps_router, handle_nps_http
from koneps_router import koneps_router, handle_koneps_http
from bidnotice_router import bidnotice_router, handle_bidnotice_http
from smpp_router import smpp_router, handle_smpp_http
from kstartup_router import kstartup_router, handle_kstartup_http
from public_notices_router import notices_router, handle_notices_http
from dart_router import dart_router, handle_dart_http
from unipass_router import unipass_router
from fedex_router import fedex_router
from fedex_ship_router import fedex_ship_router
from visitor_auth_router import handle_visitor_auth_http
from visitor_auth_byo_gateway import (
    log_visitor_callback_path_only,
    should_forward_byo_callback_to_desktop,
    visitor_auth_handled_on_gateway,
)
from deploy_handover import (
    HANDOVER_CLOSE_CODE,
    HANDOVER_CLOSE_REASON,
    INSTANCE_PATH,
    instance_info,
    keep_checks_out_of_access_log,
    wait_for_tunnel,
    watch_for_newer_instance,
)
from tunnel_offline_response import byo_tunnel_offline_response, tunnel_offline_response
from hosting_access import (
    forget_hosting_state,
    hosting_blocked_state,
    hosting_payment_required_response,
    is_hosted_site_path,
    site_paused_response,
)
from supabase_auth_config import update_auth_redirect_allowlist
from gateway_security import (
    constant_time_equals,
    extract_trusted_client_ip,
    is_mobile_device_signed_ingest_path,
    normalize_mobile_ingest_tunnel_path,
    is_valid_tunnel_identifier,
    lookup_mcp_server_by_key_or_name,
    sanitize_tunnel_identifier,
    verify_tunnel_connect_challenge_response,
    verify_tunnel_public_data_api_key,
)
from stream_request import is_stream_request, legacy_path_is_sse
from tunnel_bandwidth import (
    BandwidthTracker,
    TunnelGZipMiddleware,
    decode_egb1_frame,
    decode_tunnel_body_bytes,
    encode_egb1_frame,
    encode_gzip_base64_body,
    strip_edge_request_headers,
)
from tunnel_webrtc_backhaul import (
    AIORTC_AVAILABLE,
    CAP_BACKHAUL,
    CAP_SIGNALING,
    TunnelWebRtcGateway,
    parse_webrtc_signal_payload,
)
from tunnel_visitor_signaling import (
    CAP_VISITOR_SIGNALING,
    VISITOR_SIGNAL_PING_SECONDS,
    bind_visitor_websocket,
    build_bootstrap_payload,
    resolve_ice_servers_public,
    create_visitor_session,
    drop_visitor_websocket,
    gateway_visitor_capabilities,
    get_session_for_ws,
    is_visitor_keepalive_message,
    relay_provider_signal_to_visitor,
    relay_visitor_signal_to_provider,
    visitor_sessions,
)

# Load environment variables
load_dotenv()

# Bump when changing WS close logging (grep Render logs for this string to verify deploy).
TUNNEL_WS_LOG_BUILD = "2026-12-30-deploy-handover-v1"
TUNNEL_HEARTBEAT_INTERVAL_SECONDS = max(
    15.0, float(os.getenv("TUNNEL_HEARTBEAT_INTERVAL_SECONDS", "45"))
)
_uvicorn_log = logging.getLogger("uvicorn.error")


def _emit_tunnel_ws(msg: str, *args: object) -> None:
    """Mirror uvicorn's `INFO:     ...` lines so Render log UI shows tunnel diagnostics."""
    text = msg % args if args else msg
    _uvicorn_log.info("%s", text)
    print(f"INFO:     {text}", flush=True)

# Initialize Supabase client (Zero-Trust Cloud Security P0:
# Prefer least-privilege SUPABASE_TUNNEL_GATEWAY_KEY over SUPABASE_SERVICE_ROLE_KEY;
# only fall back to SUPABASE_ANON_KEY if neither is set, since RLS blocks anon reads on mcp_servers)
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_TUNNEL_GATEWAY_KEY = os.getenv("SUPABASE_TUNNEL_GATEWAY_KEY")
SUPABASE_ANON_KEY = os.getenv("SUPABASE_ANON_KEY")
SUPABASE_SERVICE_ROLE_KEY = (
    SUPABASE_TUNNEL_GATEWAY_KEY
    or os.getenv("SUPABASE_SERVICE_ROLE_KEY")
    or SUPABASE_ANON_KEY
)
RENDER_API_KEY = os.getenv("RENDER_API_KEY")
RENDER_SERVICE_ID = os.getenv("RENDER_SERVICE_ID")
# Max seconds to wait for a tunnel client response before returning 504 to the browser.
# Default 1 hour — long MCP/API work must not be cut off at 60s. Set <= 0 for no gateway timeout.
_DEFAULT_TUNNEL_REQUEST_TIMEOUT = "3600"
_raw_tunnel_timeout = os.getenv("TUNNEL_REQUEST_TIMEOUT_SECONDS", _DEFAULT_TUNNEL_REQUEST_TIMEOUT)
TUNNEL_REQUEST_TIMEOUT_SECONDS = float(_raw_tunnel_timeout)
TUNNEL_REQUEST_TIMEOUT_ENABLED = TUNNEL_REQUEST_TIMEOUT_SECONDS > 0
# When true, send body_encoding=base64 for binary/non-UTF-8 bodies — only to clients
# that advertised the body_base64 capability in their WS hello.
# Default on so staging/prod can exercise the path; set TUNNEL_BODY_BASE64_ENABLED=false to disable.
TUNNEL_BODY_BASE64_ENABLED = os.getenv("TUNNEL_BODY_BASE64_ENABLED", "true").lower() in (
    "1",
    "true",
    "yes",
)


class _LazySupabaseClient:
    """Allow importing main.py in unit tests without SUPABASE_URL set in the environment."""

    def __init__(self) -> None:
        self._client: Client | None = None

    def _resolve(self) -> Client:
        if self._client is None:
            url = os.getenv("SUPABASE_URL") or SUPABASE_URL
            key = (
                os.getenv("SUPABASE_TUNNEL_GATEWAY_KEY")
                or os.getenv("SUPABASE_SERVICE_ROLE_KEY")
                or os.getenv("SUPABASE_ANON_KEY")
                or SUPABASE_SERVICE_ROLE_KEY
            )
            if not url or not key:
                raise ValueError(
                    "SUPABASE_URL and SUPABASE_TUNNEL_GATEWAY_KEY (or SUPABASE_ANON_KEY) must be set in environment variables"
                )
            self._client = create_client(url, key)
        return self._client

    def __getattr__(self, name: str):
        return getattr(self._resolve(), name)


supabase: Client = (
    create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)
    if (SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY)
    else _LazySupabaseClient()  # type: ignore[assignment]
)

app = FastAPI()


@app.on_event("startup")
async def _tunnel_ws_logging_startup() -> None:
    _emit_tunnel_ws("tunnel_ws_build=%s", TUNNEL_WS_LOG_BUILD)


_deploy_watch_task: asyncio.Task | None = None


@app.on_event("startup")
async def _deploy_handover_startup() -> None:
    global _deploy_watch_task
    keep_checks_out_of_access_log()
    _deploy_watch_task = asyncio.create_task(
        watch_for_newer_instance(_hand_over_tunnels, _emit_tunnel_ws)
    )


@app.on_event("shutdown")
async def _deploy_handover_shutdown() -> None:
    if _deploy_watch_task:
        _deploy_watch_task.cancel()


@app.get(INSTANCE_PATH)
async def tunnel_instance() -> JSONResponse:
    return JSONResponse(content=instance_info(), headers={"Cache-Control": "no-store"})


# After your app is created, include the router

app.include_router(sheet_sync_router)
app.include_router(bizinfo_router)
app.include_router(bizverify_router)
app.include_router(nps_router)
app.include_router(koneps_router)
app.include_router(bidnotice_router)
app.include_router(smpp_router)
app.include_router(kstartup_router)
app.include_router(notices_router)
app.include_router(dart_router)
app.include_router(unipass_router)
app.include_router(fedex_router)
app.include_router(fedex_ship_router)

# Configure CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",  # Next.js dev server
        "http://localhost:3001",
        "https://egdesk.cloud",  # Production custom domain
        "https://www.egdesk.cloud",  # Production with www
        "https://egdesk-website.vercel.app",  # Vercel production
        "https://egdesk-website-git-main-minseochhs-projects.vercel.app",  # Vercel preview
    ],
    allow_credentials=True,
    allow_methods=["*"],  # Allow all methods (GET, POST, PUT, DELETE, etc.)
    allow_headers=["*"],  # Allow all headers including Authorization
    expose_headers=["Set-Cookie"],  # Allow browser to see Set-Cookie header
)

# Compress HTTP responses (HTML/JS/CSS/JSON) while keeping SSE/streaming & binary untouched.
bandwidth_tracker = BandwidthTracker(log_fn=_emit_tunnel_ws)
app.add_middleware(
    TunnelGZipMiddleware,
    minimum_size=1024,
    tracker=bandwidth_tracker,
)

# Store active tunnel connections
active_tunnels = {}  # {tunnel_id: websocket}
# tunnel_api_keys = {}  # REMOVED: Now stored in Supabase 'mcp_servers' table
pending_requests = {}  # {request_id: asyncio.Future}
pending_request_tunnels: dict[str, str] = {}  # request_id -> tunnel_id
# request_id -> the WebSocket the request was sent over (so a replaced socket's in-flight
# requests can be failed without touching the replacement socket's requests).
pending_request_sockets: dict[str, WebSocket] = {}
streaming_requests = {}  # {request_id: asyncio.Queue} for SSE streaming
streaming_request_tunnels: dict[str, str] = {}  # request_id -> tunnel_id

# Throttle rapid retryable WebSocket connect attempts (legacy clients ignore code fields).
_tunnel_ws_retry_gate: dict[str, float] = {}
_TUNNEL_WS_MIN_RETRY_INTERVAL_SEC = float(os.getenv("TUNNEL_WS_MIN_RETRY_INTERVAL_SEC", "2"))

_DEVICE_DENY_CACHE: set[str] = set()
_DEVICE_DENY_CACHE_AT: float = 0.0
_TUNNEL_DEVICE_DENY_CACHE_SEC = 15.0
_TUNNEL_DEVICE_DENYLIST_ENV = {
    d.strip()
    for d in (os.getenv("TUNNEL_DEVICE_DENYLIST") or "").split(",")
    if d.strip()
}


def _is_tunnel_device_denied(device_id: str | None) -> bool:
    """Admin denylist (Supabase + optional env) — cheap cache under connect storms."""
    device_id = (device_id or "").strip()
    if not device_id:
        return False
    if device_id in _TUNNEL_DEVICE_DENYLIST_ENV:
        return True
    global _DEVICE_DENY_CACHE, _DEVICE_DENY_CACHE_AT
    now = time.time()
    if now - _DEVICE_DENY_CACHE_AT >= _TUNNEL_DEVICE_DENY_CACHE_SEC:
        try:
            result = supabase.table("tunnel_device_denies").select("device_id").execute()
            _DEVICE_DENY_CACHE = {
                (row.get("device_id") or "").strip()
                for row in (result.data or [])
                if (row.get("device_id") or "").strip()
            }
        except Exception as exc:
            print(f"⚠️ tunnel_device_denies lookup failed: {exc}")
        _DEVICE_DENY_CACHE_AT = now
    return device_id in _DEVICE_DENY_CACHE


def fail_pending_requests_for_tunnel(
    tunnel_id: str,
    reason: str = "tunnel_disconnect",
    websocket: WebSocket | None = None,
) -> int:
    """
    When the desktop WebSocket drops mid-request, the client may finish locally but
    fail to send the response frame. Fail open HTTP waits so browsers do not hang until
    the gateway hour timeout.

    With `websocket`, only requests that were sent over that specific socket are failed.
    Used when a socket is replaced by a newer one for the same tunnel id: the requests
    in flight on the old socket can never be answered, but the new socket's requests
    must be left alone.
    """
    to_fail = [
        rid
        for rid, tid in list(pending_request_tunnels.items())
        if tid == tunnel_id
        and (websocket is None or pending_request_sockets.get(rid) is websocket)
    ]
    count = 0
    for rid in to_fail:
        fut = pending_requests.pop(rid, None)
        pending_request_tunnels.pop(rid, None)
        pending_request_sockets.pop(rid, None)
        if fut and not fut.done():
            fut.set_result(
                {
                    "status_code": 503,
                    "headers": {"content-type": "application/json"},
                    "body": json.dumps(
                        {
                            "error": reason,
                            "retryable": True,
                            "request_id": rid,
                            "message": (
                                "Tunnel connection dropped before the response was delivered. "
                                "Please retry the request."
                            ),
                            "tunnel_id": tunnel_id,
                        }
                    ),
                }
            )
            count += 1
    if count:
        print(f"⚠️ Failed {count} pending HTTP request(s) for tunnel '{tunnel_id}' ({reason})")
    return count
# Capabilities advertised by the desktop client via WS hello (e.g. {"body_base64"}).
tunnel_capabilities: dict[str, set[str]] = {}
# WebRTC backhaul sessions (optional; legacy clients use WSS only).
tunnel_webrtc_sessions: dict[str, TunnelWebRtcGateway] = {}


def _claim_active_tunnel(tunnel_id: str, websocket: WebSocket) -> bool:
    """Make this live socket routable under tunnel_id. True if the map changed."""
    if active_tunnels.get(tunnel_id) is websocket:
        return False
    active_tunnels[tunnel_id] = websocket
    return True


def _release_active_tunnel(tunnel_id: str, websocket: WebSocket) -> bool:
    """Drop routing only if this socket still owns the name.

    Reconnects replace the dict entry, then the old handler's finally used to
    delete by name and evict the live socket. HTTP then 404s while heartbeats
    keep succeeding because the WS loop never re-checks the map.
    """
    if active_tunnels.get(tunnel_id) is not websocket:
        return False
    del active_tunnels[tunnel_id]
    if tunnel_id in tunnel_public_flags:
        del tunnel_public_flags[tunnel_id]
    tunnel_capabilities.pop(tunnel_id, None)
    return True


_HOP_BY_HOP_RESPONSE = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "content-length",
    }
)


def _sanitize_tunnel_response_headers(
    headers: dict | None, body_len: int, method: str
) -> dict:
    """
    Desktop client sends a fully buffered body over WS; drop chunked/keep-alive headers
    and set Content-Length so browsers do not wait for a chunk terminator forever.
    """
    src = headers or {}
    origin_content_length = src.get("content-length") or src.get("Content-Length")
    out: dict = {}
    for key, value in src.items():
        lower = key.lower()
        if lower in _HOP_BY_HOP_RESPONSE or lower.startswith("proxy-"):
            continue
        out[key] = value
    if method.upper() == "HEAD":
        if origin_content_length:
            out["content-length"] = str(origin_content_length)
    else:
        out["content-length"] = str(body_len)
    return out


def _decode_tunnel_response_body(
    body: str | None,
    body_encoding: str | None,
    raw_body_bytes: bytes | None = None,
) -> bytes:
    """Decode desktop client WS response body (EGB1 binary, gzip+base64, base64, or UTF-8)."""
    return decode_tunnel_body_bytes(body, body_encoding, raw_body_bytes=raw_body_bytes)


def _encode_tunnel_request_body(
    raw: bytes,
    content_type: str,
    tunnel_id: str,
) -> tuple[str | None, str | None]:
    """
    Encode a request body for a JSON WS frame (fallback when binary framing isn't used).
    Returns (body_str, body_encoding) where body_encoding is 'gzip+base64', 'base64', or None.
    """
    if not raw:
        return None, None

    import base64

    caps = tunnel_capabilities.get(tunnel_id) or set()
    if "body_gzip" in caps:
        gz = encode_gzip_base64_body(raw, content_type)
        if gz is not None:
            return gz

    ct = (content_type or "").lower()
    is_textish = (
        ct.startswith("application/json")
        or ct.startswith("text/")
        or ct.startswith("application/x-www-form-urlencoded")
        or "charset=utf-8" in ct
    )
    is_binaryish = (
        ct.startswith("multipart/")
        or ct.startswith("application/octet-stream")
        or ct.startswith("image/")
        or ct.startswith("audio/")
        or ct.startswith("video/")
        or ct.startswith("font/")
        or (bool(ct) and not is_textish)
    )
    can_base64 = TUNNEL_BODY_BASE64_ENABLED and "body_base64" in caps

    if can_base64 and is_binaryish:
        return base64.b64encode(raw).decode("ascii"), "base64"

    # Prefer UTF-8 when possible; fall back to base64 only when the client supports it.
    try:
        return raw.decode("utf-8"), None
    except UnicodeDecodeError:
        if can_base64:
            return base64.b64encode(raw).decode("ascii"), "base64"
        # Legacy clients: lossy decode so something still arrives (may corrupt binary).
        return raw.decode("utf-8", errors="replace"), None


async def _process_tunnel_client_message(data: dict, tunnel_id: str) -> None:
    """Handle response / stream frames from desktop (WebSocket or WebRTC DC)."""
    msg_type = data.get("type")
    if msg_type == "response":
        request_id = data.get("request_id")
        resp_len = (
            len(data["_raw_body_bytes"])
            if data.get("_raw_body_bytes") is not None
            else len(data.get("body") or "")
        )
        print(
            f"📥 Received response for request {request_id}: status {data.get('status_code')}, "
            f"body size: {resp_len} bytes"
        )
        if request_id in pending_requests:
            print(f"✅ Resolving pending request {request_id}")
            pending_requests[request_id].set_result(data)
        elif request_id in streaming_requests:
            print(f"✅ Forwarding non-stream response ({data.get('status_code')}) to SSE waiter {request_id}")
            await streaming_requests[request_id].put({"_non_stream_response": data})
        else:
            print(f"⚠️  Received response for unknown request: {request_id}")
    elif msg_type == "stream_chunk":
        request_id = data.get("request_id")
        if request_id in streaming_requests:
            print(f"📦 Received stream chunk for {request_id}: {len(data.get('body', ''))} bytes")
            await streaming_requests[request_id].put(data)
        else:
            print(f"⚠️  Received stream chunk for unknown request: {request_id}")
    elif msg_type == "stream_end":
        request_id = data.get("request_id")
        print(f"🏁 Received stream_end for {request_id}")
        if request_id in streaming_requests:
            await streaming_requests[request_id].put(None)


async def _close_tunnel_webrtc_gateway(tunnel_id: str) -> None:
    gw = tunnel_webrtc_sessions.pop(tunnel_id, None)
    if gw is not None:
        await gw.close()


async def _ensure_tunnel_webrtc_gateway(
    tunnel_id: str,
    websocket: WebSocket,
    device_id: str,
) -> TunnelWebRtcGateway | None:
    if not AIORTC_AVAILABLE or not device_id or device_id == "-":
        return None
    existing = tunnel_webrtc_sessions.get(tunnel_id)
    if existing is not None:
        same_socket = existing.websocket_id == id(websocket)
        same_device = existing.device_id == device_id
        if same_socket and same_device:
            return existing
        print(
            f"🔀 Replacing WebRTC backhaul session for {tunnel_id} "
            f"(socket={same_socket}, device={same_device})"
        )
        await existing.close()
        tunnel_webrtc_sessions.pop(tunnel_id, None)

    async def send_ws_json(payload: dict) -> bool:
        return await _ws_send_json(websocket, payload)

    async def on_client_message(payload: dict) -> None:
        await _process_tunnel_client_message(payload, tunnel_id)

    gw = TunnelWebRtcGateway(
        tunnel_id,
        device_id,
        send_ws_json,
        on_client_message,
        _encode_tunnel_request_body,
        websocket_id=id(websocket),
    )
    tunnel_webrtc_sessions[tunnel_id] = gw
    print(
        f"🔀 WebRTC backhaul session ready for {tunnel_id} (device={device_id}); "
        "legacy WSS path remains until DC opens"
    )
    return gw


def _gateway_connected_capabilities() -> list[str]:
    caps = gateway_visitor_capabilities()
    # Legacy gateway↔desktop aiortc backhaul (deprecated; browser↔provider is target).
    if AIORTC_AVAILABLE:
        caps.extend([CAP_BACKHAUL])
    return list(dict.fromkeys(caps))


async def _send_tunnel_sideband_frame(
    tunnel_id: str,
    websocket: WebSocket,
    payload: dict,
) -> None:
    """Control frames (e.g. stream_cancel): prefer WebRTC DC when open, else legacy WSS."""
    gw = tunnel_webrtc_sessions.get(tunnel_id)
    if gw is not None and await gw.send_ws_json_message(payload):
        return
    try:
        if websocket.client_state == WebSocketState.CONNECTED:
            await websocket.send_json(payload)
    except (WebSocketDisconnect, RuntimeError):
        pass


async def _send_tunnel_request_frame(
    websocket: WebSocket,
    *,
    tunnel_id: str,
    request_meta: dict,
    raw_body: bytes,
    content_type: str,
) -> tuple[int, str]:
    """
    Send an inbound HTTP request over the tunnel WebSocket using the most
    bandwidth-efficient encoding supported by the connected desktop client.
    Returns (wire_bytes, encoding_label).
    """
    webrtc = tunnel_webrtc_sessions.get(tunnel_id)
    if webrtc is not None and webrtc.is_open():
        try:
            wire_bytes, enc_label = await webrtc.send_tunnel_request(
                request_meta,
                raw_body,
                content_type,
            )
            bandwidth_tracker.record_ws_egress(
                tunnel_id=tunnel_id,
                method=str(request_meta.get("method") or "GET"),
                path=str(request_meta.get("path") or "/"),
                raw_bytes=len(raw_body),
                wire_bytes=wire_bytes,
                encoding=f"webrtc:{enc_label}",
            )
            return wire_bytes, f"webrtc:{enc_label}"
        except Exception as exc:
            print(
                f"⚠️ WebRTC request send failed for {tunnel_id}, falling back to WSS: {exc}",
            )

    caps = tunnel_capabilities.get(tunnel_id) or set()
    if raw_body and "ws_binary_frame" in caps:
        frame, body_enc = encode_egb1_frame(request_meta, raw_body, content_type)
        await websocket.send_bytes(frame)
        enc_label = f"egb1:{body_enc}"
        wire_bytes = len(frame)
    else:
        body_str, body_encoding = _encode_tunnel_request_body(
            raw_body,
            content_type,
            tunnel_id,
        )
        payload = dict(request_meta)
        if body_str is not None:
            payload["body"] = body_str
        if body_encoding:
            payload["body_encoding"] = body_encoding
        text = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        await websocket.send_text(text)
        enc_label = body_encoding or "utf8"
        wire_bytes = len(text.encode("utf-8"))

    bandwidth_tracker.record_ws_egress(
        tunnel_id=tunnel_id,
        method=str(request_meta.get("method") or "GET"),
        path=str(request_meta.get("path") or "/"),
        raw_bytes=len(raw_body),
        wire_bytes=wire_bytes,
        encoding=enc_label,
    )
    return wire_bytes, enc_label


def _ensure_active_tunnel(tunnel_id: str, websocket: WebSocket) -> None:
    """Re-bind a still-open socket if reconnect cleanup evicted it.

    Only fills an empty slot. Never steal the name from a newer socket.
    """
    current = active_tunnels.get(tunnel_id)
    if current is websocket or current is not None:
        return
    active_tunnels[tunnel_id] = websocket
    print(f"🔧 Re-bound live tunnel '{tunnel_id}' into active_tunnels")


async def _ws_send_json(websocket: WebSocket, payload: dict) -> bool:
    """Send JSON; False if the client already closed. Never raise disconnect."""
    try:
        if websocket.client_state != WebSocketState.CONNECTED:
            return False
        await websocket.send_json(payload)
        return True
    except (WebSocketDisconnect, RuntimeError):
        return False


def _ws_close_reason_text(reason: object | None) -> str:
    if reason is None:
        return "(none)"
    if isinstance(reason, bytes):
        return reason.decode("utf-8", errors="replace") or "(none)"
    text = str(reason).strip()
    return text or "(none)"


def _format_ws_close(
    code: int | None,
    reason: object | None = None,
    *,
    initiator: str | None = None,
) -> str:
    """Human-readable close frame for Render log correlation (1001/1006/etc.)."""
    parts = [f"code={code if code is not None else '?'}"]
    parts.append(f"reason={_ws_close_reason_text(reason)}")
    if initiator:
        parts.append(f"initiator={initiator}")
    return " ".join(parts)


def _log_tunnel_ws_close(
    tunnel_id: str,
    phase: str,
    code: int | None,
    reason: object | None = None,
    *,
    initiator: str = "unknown",
    extra: str | None = None,
) -> None:
    detail = _format_ws_close(code, reason, initiator=initiator)
    suffix = f" {extra}" if extra else ""
    _emit_tunnel_ws(
        "tunnel_ws_session_end tunnel=%s phase=%s %s%s",
        tunnel_id,
        phase,
        detail,
        suffix,
    )


async def _ws_close(
    websocket: WebSocket,
    *,
    code: int = 1000,
    reason: str | None = None,
    log_label: str | None = None,
) -> None:
    try:
        if websocket.client_state == WebSocketState.CONNECTED:
            label = log_label or "handshake"
            _emit_tunnel_ws(
                "tunnel_ws_server_close label=%s %s",
                label,
                _format_ws_close(code, reason, initiator="server"),
            )
            await websocket.close(code=code, reason=reason or "")
    except Exception:
        pass


# Per-socket takeover signal. Never close a Starlette WebSocket from another
# handler — that leaves the old receive loop with
# 'WebSocket is not connected. Need to call "accept" first.'
tunnel_takeover: dict[int, asyncio.Event] = {}
# Who owns each live tunnel socket, so a takeover log can name both sides.
# id(websocket) -> {"device_id": str, "ip": str | None, "since": float}
tunnel_session_meta: dict[int, dict] = {}


def _register_tunnel_session(websocket: WebSocket) -> asyncio.Event:
    event = asyncio.Event()
    tunnel_takeover[id(websocket)] = event
    return event


def _signal_tunnel_takeover(old_ws: WebSocket | None) -> None:
    if old_ws is None:
        return
    event = tunnel_takeover.get(id(old_ws))
    if event:
        event.set()


def _forget_tunnel_session(websocket: WebSocket) -> None:
    tunnel_takeover.pop(id(websocket), None)


# Set once a newer deploy answers the public address. This instance then takes no tunnels.
_handed_over = False


def _hand_over_tunnels() -> None:
    global _handed_over
    _handed_over = True
    for event in list(tunnel_takeover.values()):
        event.set()


def _replaced_close_frame() -> tuple[int, str]:
    if _handed_over:
        return HANDOVER_CLOSE_CODE, HANDOVER_CLOSE_REASON
    return 1000, "replaced_by_new_session"


def _session_replaced(tunnel_id: str, websocket: WebSocket, takeover: asyncio.Event) -> bool:
    return _handed_over or takeover.is_set() or active_tunnels.get(tunnel_id) is not websocket


async def _receive_until_takeover(
    websocket: WebSocket, takeover: asyncio.Event
) -> tuple[dict | None, str | None, tuple[int | None, str | None] | None]:
    """Wait for JSON text or EGB1 binary frame, or takeover. Third value is (close_code, close_reason)."""
    receive_task = asyncio.create_task(websocket.receive())
    takeover_task = asyncio.create_task(takeover.wait())
    done, pending = await asyncio.wait(
        {receive_task, takeover_task},
        return_when=asyncio.FIRST_COMPLETED,
    )
    for task in pending:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    if takeover.is_set():
        return None, "replaced", None
    if receive_task not in done:
        return None, "replaced", None

    try:
        raw_msg = receive_task.result()
        msg_type = raw_msg.get("type")
        if msg_type == "websocket.disconnect":
            code = raw_msg.get("code")
            reason = raw_msg.get("reason") or ""
            _emit_tunnel_ws(
                "tunnel_ws_client_disconnect %s",
                _format_ws_close(code, reason, initiator="client"),
            )
            return None, "disconnected", (code, reason)
        if raw_msg.get("bytes") is not None:
            return decode_egb1_frame(raw_msg["bytes"]), None, None
        text = raw_msg.get("text")
        if text is not None:
            return json.loads(text), None, None
        return None, "invalid_json:empty_frame", None
    except (json.JSONDecodeError, ValueError) as exc:
        return None, f"invalid_json:{exc}", None
    except WebSocketDisconnect as exc:
        _emit_tunnel_ws(
            "tunnel_ws_client_disconnect %s",
            _format_ws_close(exc.code, exc.reason, initiator="client"),
        )
        return None, "disconnected", (exc.code, exc.reason or "")
    except RuntimeError as exc:
        # Abrupt drop (proxy LB, TCP reset) often surfaces here without a close frame.
        _emit_tunnel_ws(
            "tunnel_ws_client_disconnect %s",
            _format_ws_close(1006, str(exc), initiator="client"),
        )
        return None, "disconnected", (1006, str(exc))
    except Exception as exc:
        return None, f"error:{exc}", None

# Session storage for authenticated iframe access
# {session_token: {user_id, user_email, tunnel_id, created_at, expires_at}}
iframe_sessions = {}

# Public access flags — per-project access control
# Populated from mcp_servers.description when tunnel connects
# Format: {tunnel_id: {"__default__": bool, "project_name": bool, ...}}
tunnel_public_flags = {}  # {tunnel_id: {str: bool}}

# Custom-domain routing cache. Maps hostnames to tunnel IDs to avoid hitting
# Supabase on every request for user domains like www.example.com.
domain_route_cache = {}  # {domain: (tunnel_id, timestamp)}
DOMAIN_ROUTE_CACHE_TTL_SECONDS = 300

TUNNEL_DESC_CACHE_TTL_SECONDS = float(os.getenv("TUNNEL_DESC_CACHE_TTL_SECONDS", "30"))
_tunnel_desc_cache: dict[str, tuple[float, dict]] = {}  # tunnel_id -> (ts, parsed description)


def get_tunnel_description(tunnel_id: str) -> dict:
    """Cached mcp_servers.description parse — hot path for custom-domain routing."""
    now = time.time()
    hit = _tunnel_desc_cache.get(tunnel_id)
    if hit and now - hit[0] < TUNNEL_DESC_CACHE_TTL_SECONDS:
        return hit[1]
    rows = lookup_mcp_server_by_key_or_name(supabase, tunnel_id, "description")
    desc = parse_description_json(rows[0].get("description")) if rows else {}
    _tunnel_desc_cache[tunnel_id] = (now, desc)
    return desc


def invalidate_tunnel_description(tunnel_id: str) -> None:
    _tunnel_desc_cache.pop(tunnel_id, None)


async def get_tunnel_description_async(tunnel_id: str) -> dict:
    return await asyncio.to_thread(get_tunnel_description, tunnel_id)
PRIMARY_DOMAINS = {
    "tunneling-service.onrender.com",
    "tunneling-service-dev.onrender.com",
    "domains.egdesk.cloud",
    "egdesk.cloud",
    "www.egdesk.cloud",
    "localhost",
    "127.0.0.1",
}

def verify_ip_ownership(client_ip: str, stored_ip_hash: str, stored_salt: str = None) -> bool:
    """
    LEGACY: Verify that the client IP matches the stored owner IP.
    Supports both legacy (plain IP) and new (hashed IP with salt) formats.
    This is kept for backward compatibility with servers that don't have owner_user_id.
    """
    if not stored_ip_hash or not client_ip or client_ip == "unknown":
        return False
    if not stored_salt:
        # Legacy: direct comparison
        return constant_time_equals(stored_ip_hash, client_ip)
    else:
        # New: hash the client IP with the stored salt and compare
        combined = (client_ip + stored_salt).encode('utf-8')
        computed_hash = hashlib.sha256(combined).hexdigest()
        return constant_time_equals(computed_hash, stored_ip_hash)


def get_user_from_auth_header(request: Request) -> tuple[str | None, str | None]:
    """
    Extract user ID and email from Authorization header.
    Returns (user_id, user_email) or (None, None) if not authenticated.
    """
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        return None, None
    
    token = auth_header.replace("Bearer ", "")
    try:
        user_response = supabase.auth.get_user(token)
        if user_response and user_response.user:
            return user_response.user.id, user_response.user.email
    except Exception as e:
        print(f"⚠️ Failed to get user from token: {e}")
    
    return None, None


def get_client_ip(request: Request) -> str:
    """Extract trusted client IP from request headers behind Render/Cloudflare proxy."""
    client_host = request.client.host if request.client else None
    return extract_trusted_client_ip(request.headers, client_host)


def normalize_host(host: str | None) -> str:
    """Normalize a Host header value to a lowercase hostname without port."""
    return (host or "").lower().split(":")[0].strip().rstrip(".")


def parse_description_json(raw_description) -> dict:
    """Parse mcp_servers.description while tolerating legacy plain text values."""
    if isinstance(raw_description, dict):
        return raw_description
    if not raw_description:
        return {}
    if not isinstance(raw_description, str):
        return {}
    try:
        parsed = json.loads(raw_description)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _is_generic_register_description(value) -> bool:
    if value is None or value == "":
        return True
    if not isinstance(value, str):
        return False
    return value.strip().lower().startswith("mcp server:")


def _has_rich_description_metadata(desc: dict) -> bool:
    for key in (
        "custom_domains",
        "domain_project_map",
        "domain_device_map",
        "api_key",
        "project_access",
        "public_access",
    ):
        val = desc.get(key)
        if val is None:
            continue
        if isinstance(val, (list, dict)) and len(val) == 0:
            continue
        return True
    return False


def resolve_description_for_update(existing_raw, incoming):
    """Return description for UPDATE, or None to omit field (preserve custom_domains JSON)."""
    existing = parse_description_json(existing_raw)
    if _has_rich_description_metadata(existing) and _is_generic_register_description(incoming):
        return None
    if incoming is None or incoming == "":
        return None
    return incoming


def extract_project_from_path(path: str) -> str | None:
    """Extract project name from a /p/{project_name}/... path."""
    if path.startswith("p/"):
        parts = path.split("/", 2)
        if len(parts) >= 2 and parts[1]:
            return parts[1]
    return None


def is_project_public(tunnel_id: str, project_name: str | None = None) -> bool:
    """Check if a specific project (or the tunnel default) is public."""
    flags = tunnel_public_flags.get(tunnel_id)
    if flags is None:
        return False
    # Backward compat: old code stored a bare bool
    if isinstance(flags, bool):
        return flags
    if project_name:
        # Per-project flag takes priority, fall back to tunnel default
        if project_name in flags:
            return flags[project_name]
        # Case-insensitive fallback
        lower = project_name.lower()
        for key, val in flags.items():
            if key != "__default__" and key.lower() == lower:
                return val
    return flags.get("__default__", False)


def load_flags_from_description(desc_json: dict) -> dict:
    """Build a flags dict from a parsed description JSON."""
    default_public = bool(desc_json.get("public_access", False))
    project_access = desc_json.get("project_access") or {}
    return {"__default__": default_public, **{k: bool(v) for k, v in project_access.items()}}


def clear_domain_route_cache(domain: str | None = None):
    if domain:
        domain_route_cache.pop(domain, None)
    else:
        domain_route_cache.clear()


def is_synthetic_owner_permission_id(permission_id) -> bool:
    """True when permission_id is the owner sentinel from session_exchange(), not a DB UUID."""
    return isinstance(permission_id, str) and permission_id.startswith("owner-")


def track_connection_session(
    *,
    server_id: str,
    user_id: str,
    permission_id: str,
    session_token: str | None = None,
) -> None:
    """
    Best-effort analytics/revocation bookkeeping for permission-based sessions.
    Skips owner sentinel IDs (not valid UUIDs in mcp_connection_sessions.permission_id).
    Never raises — connection tracking must not block request serving.
    """
    if is_synthetic_owner_permission_id(permission_id):
        return

    try:
        existing_session = (
            supabase.table("mcp_connection_sessions")
            .select("*")
            .eq("permission_id", permission_id)
            .eq("status", "active")
            .execute()
        )

        if existing_session.data and len(existing_session.data) > 0:
            session_id = existing_session.data[0]["id"]
            supabase.table("mcp_connection_sessions").update({
                "last_activity_at": datetime.utcnow().isoformat(),
                "requests_count": existing_session.data[0]["requests_count"] + 1,
            }).eq("id", session_id).execute()
        else:
            token_value = session_token or secrets.token_urlsafe(32)
            supabase.table("mcp_connection_sessions").insert({
                "server_id": server_id,
                "user_id": user_id,
                "permission_id": permission_id,
                "session_token": token_value[:16] + "...",
                "status": "active",
                "connected_at": datetime.utcnow().isoformat(),
                "last_activity_at": datetime.utcnow().isoformat(),
                "requests_count": 1,
            }).execute()
    except Exception as e:
        print(f"⚠️ Failed to update connection session tracking: {e}")


def _resolve_domain_to_tunnel_uncached(domain: str) -> tuple[str | None, str]:
    """Blocking Supabase work for custom-domain → tunnel_id (run in a worker thread)."""
    claim_key = fetch_custom_domain_claim_server_key(domain)
    if claim_key:
        return claim_key, "claim"

    candidates: list[dict] = []
    try:
        result = supabase.table("mcp_servers") \
            .select("server_key, name, description, owner_device_id") \
            .ilike("description", f"%{domain}%") \
            .execute()

        for row in result.data or []:
            desc = parse_description_json(row.get("description"))
            custom_domains = desc.get("custom_domains") or []
            normalized_domains = {normalize_host(str(item)) for item in custom_domains}
            if domain not in normalized_domains:
                continue
            tunnel_id = row.get("server_key") or row.get("name")
            if not tunnel_id:
                continue
            updated_at = str(desc.get("custom_domain_updated_at") or "")
            candidates.append(
                {
                    "tunnel_id": tunnel_id,
                    "owner_device_id": (row.get("owner_device_id") or "").strip(),
                    "updated_at": updated_at,
                    "server_key_len": len(str(tunnel_id)),
                }
            )
    except Exception as e:
        print(f"❌ Domain lookup failed for {domain}: {e}")
        return None, "error"

    if not candidates:
        return None, "none"

    def candidate_score(entry: dict) -> tuple:
        tid = entry["tunnel_id"]
        lease_score = 0
        try:
            lease = (
                supabase.table("tunnel_providers")
                .select("provider_device_id, lease_expires_at")
                .eq("tunnel_name", tid)
                .limit(1)
                .execute()
            )
            lease_row = (lease.data or [None])[0]
            if lease_row:
                provider = (lease_row.get("provider_device_id") or "").strip()
                owner = entry.get("owner_device_id") or ""
                if provider and (provider == owner or provider):
                    lease_score = 2 if provider == owner else 1
        except Exception:
            lease_score = 0
        return (
            -lease_score,
            entry["server_key_len"],
            entry["updated_at"],
            tid,
        )

    candidates.sort(key=candidate_score)
    return candidates[0]["tunnel_id"], "legacy"


async def resolve_domain_to_tunnel(domain: str) -> str | None:
    """Resolve a configured custom domain to a tunnel/server key."""
    domain = normalize_host(domain)
    if not domain or domain in PRIMARY_DOMAINS:
        return None

    cached = domain_route_cache.get(domain)
    if cached:
        tunnel_id, timestamp = cached
        if time.time() - timestamp < DOMAIN_ROUTE_CACHE_TTL_SECONDS:
            return tunnel_id
        domain_route_cache.pop(domain, None)

    tunnel_id, source = await asyncio.to_thread(_resolve_domain_to_tunnel_uncached, domain)
    if not tunnel_id:
        return None

    domain_route_cache[domain] = (tunnel_id, time.time())
    if source == "claim":
        print(f"🌐 Custom domain resolved via claim: {domain} → tunnel_id='{tunnel_id}'")
    elif source == "legacy":
        print(f"🌐 Custom domain resolved (legacy): {domain} → tunnel_id='{tunnel_id}'")
    return tunnel_id


def normalize_custom_domains(domains) -> list[str]:
    """Normalize and de-duplicate custom domain hostnames from API input."""
    normalized = []
    for domain in domains or []:
        host = normalize_host(str(domain).replace("https://", "").replace("http://", "").split("/")[0])
        if not host or host in PRIMARY_DOMAINS or "." not in host:
            continue
        if host not in normalized:
            normalized.append(host)
    return normalized


def fetch_custom_domain_claim_server_key(host: str) -> str | None:
    """Authoritative domain → tunnel mapping when custom_domain_claims is deployed."""
    normalized = normalize_host(str(host or "").strip())
    if not normalized:
        return None
    try:
        table_result = (
            supabase.table("custom_domain_claims")
            .select("server_key")
            .eq("host", normalized)
            .limit(1)
            .execute()
        )
        row = (table_result.data or [None])[0]
        if row and row.get("server_key"):
            return str(row["server_key"]).strip()
    except Exception as exc:
        message = str(exc)
        if "custom_domain_claims" not in message and "does not exist" not in message:
            print(f"⚠️ custom_domain_claims lookup failed for {normalized}: {exc}")
    try:
        response = supabase.rpc("custom_domain_claim_owner", {"p_host": normalized}).execute()
        data = response.data
        if isinstance(data, str) and data.strip():
            return data.strip()
    except Exception as exc:
        message = str(exc)
        if "custom_domain_claim_owner" not in message and "PGRST202" not in message:
            print(f"⚠️ custom_domain_claim_owner lookup failed for {normalized}: {exc}")
    return None


def rpc_add_custom_domain(
    server_key: str,
    host: str,
    device_id: str | None = None,
    device_label: str | None = None,
) -> dict:
    params = {
        "p_server_key": server_key,
        "p_host": host,
    }
    if device_id:
        params["p_device_id"] = device_id
    if device_label:
        params["p_device_label"] = device_label
    response = supabase.rpc("add_custom_domain", params).execute()
    return response.data if isinstance(response.data, dict) else {"success": True}


def rpc_remove_custom_domain(server_key: str, host: str) -> dict:
    response = supabase.rpc(
        "remove_custom_domain",
        {"p_server_key": server_key, "p_host": host},
    ).execute()
    return response.data if isinstance(response.data, dict) else {"success": True}


def rpc_move_custom_domain(host: str, from_key: str, to_key: str) -> dict:
    response = supabase.rpc(
        "move_custom_domain",
        {"p_host": host, "p_from_key": from_key, "p_to_key": to_key},
    ).execute()
    return response.data if isinstance(response.data, dict) else {"success": True}


def parse_domain_rpc_error(exc: Exception) -> tuple[str | None, str]:
    message = str(exc)
    if "custom_domain_claimed:" in message:
        parts = message.split("custom_domain_claimed:", 1)[-1].split(":")
        if len(parts) >= 2:
            return parts[0].strip(), parts[1].strip()
    return None, message


async def add_custom_domain_to_render(domain: str) -> dict:
    """Register a custom domain on the Render service so Render can issue SSL."""
    if not RENDER_API_KEY or not RENDER_SERVICE_ID:
        return {"domain": domain, "success": False, "skipped": True, "error": "RENDER_API_KEY or RENDER_SERVICE_ID is not configured"}

    url = f"https://api.render.com/v1/services/{RENDER_SERVICE_ID}/custom-domains"
    headers = {
        "Authorization": f"Bearer {RENDER_API_KEY}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(url, headers=headers, json={"name": domain})

        body = None
        try:
            body = response.json()
        except Exception:
            body = response.text

        # Render may return a conflict/client error if the domain already exists.
        # Treat text containing "already" as non-fatal so retries are idempotent.
        if response.status_code in (200, 201, 202):
            return {"domain": domain, "success": True, "status_code": response.status_code, "response": body}
        if response.status_code in (400, 409) and "already" in str(body).lower():
            return {"domain": domain, "success": True, "already_exists": True, "status_code": response.status_code, "response": body}

        return {"domain": domain, "success": False, "status_code": response.status_code, "error": body}
    except Exception as e:
        return {"domain": domain, "success": False, "error": str(e)}


async def remove_custom_domain_from_render(domain: str) -> dict:
    """Remove a custom domain from the Render service (SSL + routing)."""
    if not RENDER_API_KEY or not RENDER_SERVICE_ID:
        return {"domain": domain, "success": False, "skipped": True, "error": "RENDER_API_KEY or RENDER_SERVICE_ID is not configured"}

    encoded_domain = quote(domain, safe="")
    url = f"https://api.render.com/v1/services/{RENDER_SERVICE_ID}/custom-domains/{encoded_domain}"
    headers = {
        "Authorization": f"Bearer {RENDER_API_KEY}",
        "Accept": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.delete(url, headers=headers)

        body = None
        try:
            body = response.json()
        except Exception:
            body = response.text

        # 204 = deleted; 404 = already gone (idempotent success)
        if response.status_code in (200, 202, 204):
            return {"domain": domain, "success": True, "status_code": response.status_code, "response": body}
        if response.status_code == 404:
            return {"domain": domain, "success": True, "already_removed": True, "status_code": response.status_code, "response": body}

        return {"domain": domain, "success": False, "status_code": response.status_code, "error": body}
    except Exception as e:
        return {"domain": domain, "success": False, "error": str(e)}


def merge_custom_domains_description(raw_description, domains: list[str]) -> str:
    desc = parse_description_json(raw_description)
    existing = desc.get("custom_domains") or []
    merged = []
    for domain in [*existing, *domains]:
        host = normalize_host(str(domain))
        if host and host not in merged:
            merged.append(host)
    desc["custom_domains"] = merged
    desc["custom_domain_updated_at"] = datetime.utcnow().isoformat()
    return json.dumps(desc)


def remove_custom_domains_description(raw_description, domains: list[str]) -> str:
    """Remove domains from custom_domains and domain_project_map in mcp_servers.description."""
    desc = parse_description_json(raw_description)
    remove_set = {normalize_host(str(d)) for d in domains if d}
    remove_set.discard("")

    existing = desc.get("custom_domains") or []
    desc["custom_domains"] = [
        host for host in (normalize_host(str(d)) for d in existing) if host and host not in remove_set
    ]

    singular = normalize_host(str(desc.get("custom_domain") or ""))
    if singular and singular in remove_set:
        desc.pop("custom_domain", None)

    domain_project_map = desc.get("domain_project_map") or {}
    if isinstance(domain_project_map, dict):
        for host in remove_set:
            domain_project_map.pop(host, None)
        desc["domain_project_map"] = domain_project_map
        desc["domain_project_map_updated_at"] = datetime.utcnow().isoformat()

    domain_device_map = desc.get("domain_device_map") or {}
    if isinstance(domain_device_map, dict):
        for host in remove_set:
            domain_device_map.pop(host, None)
        desc["domain_device_map"] = domain_device_map
        desc["domain_device_map_updated_at"] = datetime.utcnow().isoformat()

    desc["custom_domain_updated_at"] = datetime.utcnow().isoformat()
    return json.dumps(desc)


def verify_ownership(request: Request, server_data: dict) -> tuple[bool, str | None]:
    """
    Verify server ownership using User ID (preferred) or IP (legacy fallback).
    Returns (is_owner, error_message).
    
    Priority:
    1. User ID verification (if owner_user_id is set and user is authenticated)
    2. IP verification (legacy fallback for servers without owner_user_id)
    """
    # Try User ID verification first (preferred method)
    user_id, user_email = get_user_from_auth_header(request)
    stored_owner_id = server_data.get("owner_user_id")
    
    if stored_owner_id:
        # Server has User ID-based ownership
        if not user_id:
            return False, "Authentication required. Please include a valid Bearer token."
        if user_id == stored_owner_id:
            print(f"✅ Ownership verified via User ID for {user_email}")
            return True, None
        else:
            return False, "You are not the owner of this server"
    
    # Fallback to IP verification for legacy servers (no owner_user_id)
    client_ip = get_client_ip(request)
    stored_ip_hash = server_data.get("owner_ip")
    stored_salt = server_data.get("owner_ip_salt")
    
    if verify_ip_ownership(client_ip, stored_ip_hash, stored_salt):
        print(f"✅ Ownership verified via IP (legacy) for {client_ip}")
        return True, None
    
    return False, "Your IP does not match the server owner's IP. If you're the owner, please re-register to update ownership."

def _tunnel_static_js_response(filename: str, *, service_worker_allowed: str | None = None) -> Response:
    import pathlib

    here = pathlib.Path(__file__).resolve().parent
    js_path = here / "static" / filename
    if not js_path.is_file():
        return JSONResponse(status_code=404, content={"error": "not_found"})
    headers = {"cache-control": "public, max-age=300"}
    if service_worker_allowed:
        headers["service-worker-allowed"] = service_worker_allowed
    return Response(
        content=js_path.read_text(encoding="utf-8"),
        media_type="application/javascript",
        headers=headers,
    )


async def try_serve_tunnel_gateway_path(
    path: str, request: Request, *, tunnel_id: str | None = None
) -> Response | None:
    """Serve WebRTC shell assets on custom domains (not registered on the FastAPI app router)."""
    import re

    norm = (path or "").lstrip("/")
    if norm == "static/tunnel-dc-protocol.js":
        return _tunnel_static_js_response("tunnel-dc-protocol.js")
    if norm == "static/tunnel-browser-client.js":
        return _tunnel_static_js_response("tunnel-browser-client.js")
    m_sw = re.match(r"^t/([^/]+)/egdesk-tunnel-sw\.js$", norm)
    if m_sw:
        tid = m_sw.group(1)
        if tunnel_id and tid != tunnel_id:
            return JSONResponse(status_code=404, content={"error": "not_found"})
        return _tunnel_static_js_response(
            "tunnel-sw.js",
            service_worker_allowed="/",
        )
    m_boot = re.match(r"^t/([^/]+)/webrtc-bootstrap$", norm)
    if m_boot and request.method == "GET":
        tid = m_boot.group(1)
        if tunnel_id and tid != tunnel_id:
            return JSONResponse(status_code=404, content={"error": "not_found"})
        return await tunnel_webrtc_bootstrap(
            tid, request, session=request.query_params.get("session")
        )
    return None


async def route_custom_domain_request(path: str, request: Request):
    """Route a request whose Host header is a configured custom domain."""
    host = normalize_host(request.headers.get("host"))

    if not host or host in PRIMARY_DOMAINS:
        return None

    tunnel_id = await resolve_domain_to_tunnel(host)
    if not tunnel_id:
        return JSONResponse(
            status_code=404,
            content={"error": f"Domain '{host}' is not configured"},
        )

    gateway_asset = await try_serve_tunnel_gateway_path(path, request, tunnel_id=tunnel_id)
    if gateway_asset is not None:
        return gateway_asset

    # Visitor OAuth runs on the gateway — must work when the desktop tunnel is offline.
    # Also accept /t/{id}/visitor-auth/... on a custom domain; the host already names the tunnel.
    gateway_path = visitor_gateway_path(path, tunnel_id)
    if gateway_path:
        if should_forward_byo_callback_to_desktop(gateway_path, request):
            log_visitor_callback_path_only("/visitor-auth/callback", tunnel_id, request.method)
            if not await wait_for_tunnel(tunnel_id, active_tunnels):
                return byo_tunnel_offline_response(request)
            return await _handle_tunnel_request(tunnel_id, gateway_path, request)
        if visitor_auth_handled_on_gateway(gateway_path, request):
            print(f"🔐 Visitor auth (custom domain {host}): {request.method} /{gateway_path} → tunnel {tunnel_id}")
            return await handle_visitor_auth_http(tunnel_id, gateway_path, request, supabase)

    if not await wait_for_tunnel(tunnel_id, active_tunnels):
        print(f"❌ Custom domain '{host}' resolved to tunnel '{tunnel_id}', but it is not in active_tunnels. Active tunnels: {list(active_tunnels.keys())}")
        return tunnel_offline_response(request, tunnel_id=tunnel_id, host=host)

    if await hosting_blocked_state(supabase, tunnel_id, served=True):
        return site_paused_response(request)

    # Refresh per-project access flags from DB for custom domain requests
    # (in-memory flags may be stale if access mode changed after tunnel connected)
    domain_project_map: dict = {}
    try:
        desc = await get_tunnel_description_async(tunnel_id)
        tunnel_public_flags[tunnel_id] = load_flags_from_description(desc)
        domain_project_map = desc.get("domain_project_map") or {}
    except Exception as e:
        print(f"⚠️ Could not load access flags for {tunnel_id}: {e}")

    # A custom domain's path (e.g. "/dashboard") never carries a "/p/{project}/" prefix
    # the way direct tunnel URLs do, so extract_project_from_path() alone can never resolve
    # which project this domain serves — it would always fall back to the tunnel-wide
    # default and ignore whatever per-project public/private toggle the user actually set.
    # domain_project_map (synced from the local domain→project mapping) is the real source
    # of truth here; only fall back to path-extraction if this domain has no mapping saved.
    mapped_project = domain_project_map.get(host)
    forward_path, request_project = resolve_custom_domain_forward_path(
        path, mapped_project, tunnel_id
    )
    if not request_project:
        request_project = extract_project_from_path(path)
    is_public = is_project_public(tunnel_id, request_project)

    # ============================================
    # Custom domain session exchange callback
    # When egdesk.cloud redirects back with ?__egdesk_session=<token>,
    # validate the session, set a cookie on this custom domain, and redirect to clean URL.
    # ============================================
    session_param = request.query_params.get("__egdesk_session")
    if session_param and session_param in iframe_sessions:
        session_data = iframe_sessions[session_param]
        # Verify session belongs to this tunnel
        if session_data.get("tunnel_id") == tunnel_id:
            # Build the clean redirect URL (strip __egdesk_session param)
            from urllib.parse import urlencode, parse_qs, urlparse
            raw_host = request.headers.get("host", host)
            scheme = "https"
            clean_path = f"/{path}" if path else "/"
            # Preserve other query params
            other_params = {k: v for k, v in request.query_params.items() if k != "__egdesk_session"}
            qs = f"?{urlencode(other_params)}" if other_params else ""
            clean_url = f"{scheme}://{raw_host}{clean_path}{qs}"

            from fastapi.responses import RedirectResponse
            response = RedirectResponse(url=clean_url, status_code=302)
            response.set_cookie(
                key=f"egdesk_session_{tunnel_id}",
                value=session_param,
                httponly=True,
                secure=True,
                samesite="lax",  # Lax is fine for same-domain navigation
                max_age=86400,  # 24 hours
                domain=host,    # Set on the custom domain
                path="/",
            )
            print(f"🍪 Custom domain session set for {host} → tunnel {tunnel_id}")
            return response

    # ============================================
    # Private custom domain auth gate
    # If the tunnel is private and the request has no valid session cookie,
    # redirect browser visitors to egdesk.cloud/auth/tunnel-login to authenticate.
    # ============================================
    if not is_public:
        session_cookie_name = f"egdesk_session_{tunnel_id}"
        session_token = request.cookies.get(session_cookie_name)
        has_valid_session = (
            session_token
            and session_token in iframe_sessions
            and iframe_sessions[session_token].get("tunnel_id") == tunnel_id
        )

        # Check session expiry
        if has_valid_session:
            expires_at = datetime.fromisoformat(iframe_sessions[session_token]["expires_at"])
            if datetime.utcnow() > expires_at:
                del iframe_sessions[session_token]
                has_valid_session = False

        if not has_valid_session:
            # Check for API key or Bearer token (non-browser clients)
            api_key_header = request.headers.get("X-Api-Key")
            auth_header = request.headers.get("Authorization")
            if api_key_header or auth_header:
                # Let tunnel_request handle API key / Bearer auth as normal
                pass
            else:
                # Browser visitor with no auth → redirect to egdesk.cloud login
                accept_header = request.headers.get("accept", "")
                if "text/html" in accept_header:
                    from urllib.parse import quote
                    raw_host = request.headers.get("host", host)
                    redirect_url = f"https://{raw_host}/{path}" if path else f"https://{raw_host}/"
                    login_url = f"https://egdesk.cloud/auth/tunnel-login?redirect={quote(redirect_url)}&tunnel_id={tunnel_id}"
                    print(f"🔒 Private custom domain {host}: redirecting browser to {login_url}")
                    from fastapi.responses import RedirectResponse
                    return RedirectResponse(url=login_url, status_code=302)

    display_path = forward_path or path or ""
    if mapped_project and forward_path != path:
        print(
            f"🌐 Custom domain request: {host}/{path or ''} → "
            f"{tunnel_id} (injected p/{mapped_project}/ → {display_path})"
        )
    else:
        print(f"🌐 Custom domain request: {host}/{display_path} → {tunnel_id}")
    # Pass the domain-resolved project through so the inner handler's own public/private
    # check agrees with the one just performed above, instead of re-deriving (and failing
    # to derive) the project name from the path a second time.
    return await _handle_tunnel_request(tunnel_id, forward_path, request, project_override=request_project)


@app.middleware("http")
async def custom_domain_middleware(request: Request, call_next):
    """Route custom-domain HTTP traffic before explicit service endpoints can shadow it."""
    host = normalize_host(request.headers.get("host"))
    fwd_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    is_loopback = host in ("localhost", "127.0.0.1", "::1", "[::1]")
    if (
        not is_loopback
        and fwd_proto == "http"
        and os.getenv("TUNNEL_REQUIRE_HTTPS", "1") != "0"
    ):
        https_url = str(request.url.replace(scheme="https"))
        return Response(status_code=301, headers={"Location": https_url})

    if host and host not in PRIMARY_DOMAINS:
        path = request.url.path.lstrip("/")
        custom_domain_response = await route_custom_domain_request(path, request)
        if custom_domain_response is not None:
            if not is_loopback and (fwd_proto == "https" or request.url.scheme == "https"):
                custom_domain_response.headers.setdefault(
                    "Strict-Transport-Security", "max-age=63072000; includeSubDomains"
                )
            return custom_domain_response

    response = await call_next(request)
    if not is_loopback and (fwd_proto == "https" or request.url.scheme == "https"):
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=63072000; includeSubDomains"
        )
    return response


@app.get("/")
async def root(request: Request):
    custom_domain_response = await route_custom_domain_request("", request)
    if custom_domain_response is not None:
        return custom_domain_response

    return {
        "service": "Tunnel Service",
        "active_tunnels": len(active_tunnels),
        "tunnel_ids": list(active_tunnels.keys()),
        "instructions": "Connect client via WebSocket to /tunnel/connect",
        "bizinfo": {
            "tools": "/bizinfo/tools",
            "call": "/bizinfo/tools/call",
            "tunnel": "/t/{tunnelId}/bizinfo/tools/call",
        },
        "nps": {
            "tools": "/nps/tools",
            "call": "/nps/tools/call",
            "tunnel": "/t/{tunnelId}/nps/tools/call",
        },
        "koneps": {
            "tools": "/koneps/tools",
            "call": "/koneps/tools/call",
            "tunnel": "/t/{tunnelId}/koneps/tools/call",
        },
        "bidnotice": {
            "tools": "/bidnotice/tools",
            "call": "/bidnotice/tools/call",
            "tunnel": "/t/{tunnelId}/bidnotice/tools/call",
        },
        "kstartup": {
            "tools": "/kstartup/tools",
            "call": "/kstartup/tools/call",
            "tunnel": "/t/{tunnelId}/kstartup/tools/call",
        },
        "notices": {
            "tools": "/notices/tools",
            "call": "/notices/tools/call",
            "tunnel": "/t/{tunnelId}/notices/tools/call",
        },
        "dart": {
            "tools": "/dart/tools",
            "call": "/dart/tools/call",
            "tunnel": "/t/{tunnelId}/dart/tools/call",
        },
        "smpp": {
            "tools": "/smpp/tools",
            "call": "/smpp/tools/call",
            "tunnel": "/t/{tunnelId}/smpp/tools/call",
        },
        "unipass": {
            "cargo": "/unipass/cargo?bl={blNo}",
            "fxrt": "/unipass/fxrt?date=YYYYMMDD&imex=2&curr=USD",
            "imp_pay": "/unipass/imp-pay?impDclrNo={no}",
            "imp_rlse": "/unipass/imp-rlse?impDclrNo={no}",
            "keys": {
                "cargo": "UNIPASS_CARGO_KEY",
                "fxrt": "UNIPASS_FXRT_KEY",
                "imp_pay": "UNIPASS_IMP_PAY_KEY",
                "imp_pay_path": "UNIPASS_IMP_PAY_PATH (optional, default API049 taxMgPayYnAndPayDtInfoQry/retrieveTaxMgPayYnAndPayDt)",
                "imp_rlse": "UNIPASS_IMP_RLSE_KEY",
                "imp_rlse_path": "UNIPASS_IMP_RLSE_PATH (optional, default API048 impCmdtSnarRlseDclrQry/retrieveImpCmdtSnarRlseDclr)",
            },
        },
        "fedex": {
            "track": "/fedex/track?trackingNumber={no}",
            "ship_validate": "POST /fedex/ship/validate",
            "ship_rate": "POST /fedex/ship/rate",
            "ship_batch": "POST /fedex/ship/batch",
            "label_pdf": "/fedex/labels/{label_id}",
            "keys": {
                "client_id": "FEDEX_CLIENT_ID",
                "client_secret": "FEDEX_CLIENT_SECRET",
                "account_number": "FEDEX_ACCOUNT_NUMBER (required for ship/rate)",
                "api_base": "FEDEX_API_BASE_URL (optional)",
                "production": "FEDEX_USE_PRODUCTION=true for apis.fedex.com (else sandbox)",
                "locale": "FEDEX_LOCALE (optional, default en_US)",
                "label_dir": "FEDEX_LABEL_DIR (PDF + idempotency storage)",
                "public_base": "PUBLIC_BASE_URL (label links in batch response)",
            },
        },
    }

@app.get("/custom-domains/route-status")
async def custom_domain_route_status(request: Request, host: str = None):
    """Resolve custom domain → tunnel_id and whether that tunnel is live on this gateway."""
    normalized = normalize_host(str(host or "").strip())
    if not normalized or normalized in PRIMARY_DOMAINS:
        return JSONResponse(status_code=400, content={"error": "valid host query param required"})

    user_id, _user_email = get_user_from_auth_header(request)
    if not user_id:
        return JSONResponse(status_code=401, content={"error": "Authentication required"})

    tunnel_id = await resolve_domain_to_tunnel(normalized)
    claim_server_key = fetch_custom_domain_claim_server_key(normalized)
    live = bool(tunnel_id and tunnel_id in active_tunnels)
    return {
        "host": normalized,
        "tunnel_id": tunnel_id,
        "claim_server_key": claim_server_key,
        "live_on_gateway": live,
    }


def _verify_row_owner_device(
    server_data: dict,
    device_id: str | None,
) -> tuple[bool, str | None]:
    """Reject cross-device writes when mcp_servers.owner_device_id is set."""
    row_device = (server_data.get("owner_device_id") or "").strip()
    connect_device = (device_id or "").strip()
    if row_device and connect_device != row_device:
        return False, "This tunnel id is registered to another device on your account."
    return True, None


@app.post("/custom-domains/register")
async def register_custom_domains(request: Request):
    """Register custom domains for a tunnel and ask Render to provision SSL."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": "Invalid JSON body"})

    server_key = sanitize_tunnel_identifier(str(body.get("server_key") or ""))
    domains = normalize_custom_domains(body.get("domains") or [])
    transfer = body.get("transfer") is True

    if not server_key:
        return JSONResponse(status_code=400, content={"error": "valid server_key is required"})
    if not domains:
        return JSONResponse(status_code=400, content={"error": "At least one valid domain is required"})

    try:
        rows = lookup_mcp_server_by_key_or_name(supabase, server_key, "*")
        server_data = rows[0] if rows else None
        if not server_data:
            return JSONResponse(status_code=404, content={"error": f"Server '{server_key}' not found"})

        is_owner, ownership_error = verify_ownership(request, server_data)
        if not is_owner:
            return JSONResponse(status_code=403, content={"error": ownership_error or "Forbidden"})

        body_device = str(body.get("device_id") or body.get("owner_device_id") or "").strip() or None
        device_ok, device_err = _verify_row_owner_device(server_data, body_device)
        if not device_ok:
            return JSONResponse(status_code=403, content={"error": device_err or "Forbidden"})

        # Asked for right after paying, so don't answer from before the payment.
        forget_hosting_state(server_key)
        blocked = await hosting_blocked_state(supabase, server_key, served=False)
        if blocked:
            return hosting_payment_required_response(blocked)

        body_label = str(body.get("device_label") or "").strip() or None
        domain_results = []
        for domain in domains:
            claim_owner = fetch_custom_domain_claim_server_key(domain)
            if claim_owner and claim_owner != server_key:
                if not transfer:
                    return JSONResponse(
                        status_code=409,
                        content={
                            "success": False,
                            "error": "domain_already_claimed",
                            "host": domain,
                            "server_key": server_key,
                            "claim_server_key": claim_owner,
                            "message": (
                                f"Domain '{domain}' is already bound to tunnel '{claim_owner}'. "
                                "Set transfer=true to move it explicitly."
                            ),
                        },
                    )
                try:
                    moved = rpc_move_custom_domain(domain, claim_owner, server_key)
                    domain_results.append({"host": domain, "moved": True, "from": claim_owner, "result": moved})
                except Exception as move_error:
                    host, err_msg = parse_domain_rpc_error(move_error)
                    return JSONResponse(
                        status_code=409,
                        content={
                            "success": False,
                            "error": "domain_transfer_failed",
                            "host": domain,
                            "message": err_msg,
                        },
                    )
            else:
                try:
                    added = rpc_add_custom_domain(
                        server_key,
                        domain,
                        device_id=body_device,
                        device_label=body_label,
                    )
                    domain_results.append({"host": domain, "added": added})
                except Exception as add_error:
                    err_text = str(add_error)
                    if "PGRST202" in err_text or "add_custom_domain" in err_text and "Could not find" in err_text:
                        updated_description = merge_custom_domains_description(
                            server_data.get("description"),
                            [domain],
                        )
                        supabase.table("mcp_servers").update(
                            {"description": updated_description}
                        ).eq("id", server_data["id"]).execute()
                        domain_results.append({"host": domain, "legacy_merge": True})
                        continue
                    claimed_host, err_msg = parse_domain_rpc_error(add_error)
                    status = 409 if "custom_domain_claimed" in err_text else 500
                    payload = {
                        "success": False,
                        "error": "domain_add_failed",
                        "host": domain,
                        "message": err_msg,
                    }
                    if claimed_host:
                        payload["claim_server_key"] = claimed_host
                    return JSONResponse(status_code=status, content=payload)

        for domain in domains:
            clear_domain_route_cache(domain)
        invalidate_tunnel_description(server_key)

        # Register all domains (bare + www) with Render for SSL certs
        render_results = []
        for domain in domains:
            result = await add_custom_domain_to_render(domain)
            render_results.append(result)

        auth_allowlist = {"updated": False, "patterns": []}
        try:
            auth_allowlist = await update_auth_redirect_allowlist(domains)
        except Exception as allow_error:
            print(f"⚠️ Custom domain Auth allow list update failed: {allow_error}")
            auth_allowlist = {"updated": False, "patterns": [], "error": str(allow_error)}

        return {
            "success": True,
            "server_key": server_data.get("server_key"),
            "domains": domains,
            "domain_results": domain_results,
            "render_configured": all(item.get("success") for item in render_results),
            "render_results": render_results,
            "auth_allowlist": auth_allowlist,
        }
    except Exception as e:
        print(f"❌ Failed to register custom domains: {e}")
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.post("/custom-domains/deregister")
async def deregister_custom_domains(request: Request):
    """Remove custom domains from a tunnel and delete them from Render."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": "Invalid JSON body"})

    server_key = sanitize_tunnel_identifier(str(body.get("server_key") or ""))
    domains = normalize_custom_domains(body.get("domains") or [])

    if not server_key:
        return JSONResponse(status_code=400, content={"error": "valid server_key is required"})
    if not domains:
        return JSONResponse(status_code=400, content={"error": "At least one valid domain is required"})

    try:
        rows = lookup_mcp_server_by_key_or_name(supabase, server_key, "*")
        server_data = rows[0] if rows else None
        if not server_data:
            return JSONResponse(status_code=404, content={"error": f"Server '{server_key}' not found"})

        is_owner, ownership_error = verify_ownership(request, server_data)
        if not is_owner:
            return JSONResponse(status_code=403, content={"error": ownership_error or "Forbidden"})

        for domain in domains:
            try:
                rpc_remove_custom_domain(server_key, domain)
            except Exception as remove_error:
                print(f"⚠️ remove_custom_domain RPC failed for {domain}: {remove_error}")
                updated_description = remove_custom_domains_description(server_data.get("description"), [domain])
                supabase.table("mcp_servers").update({"description": updated_description}).eq("id", server_data["id"]).execute()

        for domain in domains:
            clear_domain_route_cache(domain)
        invalidate_tunnel_description(server_key)

        render_results = []
        for domain in domains:
            result = await remove_custom_domain_from_render(domain)
            render_results.append(result)

        auth_allowlist = {"updated": False, "patterns": []}
        try:
            auth_allowlist = await update_auth_redirect_allowlist(domains, remove=True)
        except Exception as allow_error:
            print(f"⚠️ Custom domain Auth allow list removal failed: {allow_error}")
            auth_allowlist = {"updated": False, "patterns": [], "error": str(allow_error)}

        return {
            "success": True,
            "server_key": server_data.get("server_key"),
            "domains": domains,
            "render_removed": all(item.get("success") for item in render_results),
            "render_results": render_results,
            "auth_allowlist": auth_allowlist,
        }
    except Exception as e:
        print(f"❌ Failed to deregister custom domains: {e}")
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.post("/register")
async def register_mcp(request: Request):
    """Register MCP server - User ID-based ownership (with IP fallback for legacy)"""
    try:
        # Parse request body
        body = await request.json()
        name = body.get("name")
        server_key = body.get("server_key")
        description = body.get("description")
        connection_url = body.get("connection_url")
        max_concurrent_connections = body.get("max_concurrent_connections", 10)
        owner_email = body.get("owner_email")  # Optional: auto-add as invited user
        owner_device_id = (body.get("owner_device_id") or body.get("device_id") or "").strip() or None
        
        if not name or not server_key:
            return JSONResponse(
                status_code=400,
                content={
                    "success": False,
                    "error": "Missing required fields",
                    "message": "Both name and server_key are required"
                }
            )
        if not is_valid_tunnel_identifier(str(server_key)):
            return JSONResponse(
                status_code=400,
                content={
                    "success": False,
                    "error": "Invalid server_key",
                    "message": "server_key must contain only alphanumeric characters, dots, underscores, or hyphens"
                }
            )
        
        # Extract user from auth header (preferred ownership method)
        user_id, user_email = get_user_from_auth_header(request)
        
        # Get client IP (fallback for legacy, also for logging)
        client_ip = get_client_ip(request)
        
        # Use authenticated user's email if owner_email not provided
        if not owner_email and user_email:
            owner_email = user_email
        
        # Check if server_key is already taken
        existing = supabase.table("mcp_servers").select("id, name, server_key, owner_user_id, owner_device_id, owner_ip, owner_ip_salt, created_at").eq("server_key", server_key).execute()
        
        if existing.data and len(existing.data) > 0:
            existing_record = existing.data[0]
            existing_owner_id = existing_record.get("owner_user_id")
            existing_ip_hash = existing_record.get("owner_ip")
            existing_salt = existing_record.get("owner_ip_salt")
            
            # Check ownership: User ID first, then IP fallback
            is_owner = False
            ownership_method = None
            
            # Method 1: User ID verification (preferred)
            if existing_owner_id and user_id:
                if user_id == existing_owner_id:
                    is_owner = True
                    ownership_method = "user_id"
                    print(f"✅ Re-registration ownership verified via User ID: {user_email}")
            
            # Method 2: IP verification (legacy fallback - only if no owner_user_id set)
            if not is_owner and not existing_owner_id:
                if verify_ip_ownership(client_ip, existing_ip_hash, existing_salt):
                    is_owner = True
                    ownership_method = "ip_legacy"
                    print(f"✅ Re-registration ownership verified via IP (legacy): {client_ip}")
            
            if is_owner:
                existing_device_id = (existing_record.get("owner_device_id") or "").strip()
                if (
                    existing_device_id
                    and owner_device_id
                    and existing_device_id != owner_device_id
                ):
                    return JSONResponse(
                        status_code=409,
                        content={
                            "success": False,
                            "error": "tunnel_key_bound_to_other_device",
                            "message": (
                                f"Tunnel id '{server_key}' is already registered on another device "
                                "for your account."
                            ),
                            "existing_record": {
                                "id": existing_record.get("id"),
                                "name": existing_record.get("name"),
                                "server_key": existing_record.get("server_key"),
                                "registered_at": existing_record.get("created_at"),
                                "owner_device_id": existing_device_id,
                            },
                        },
                    )

                # Owner verified - update the record
                resolved_description = resolve_description_for_update(
                    existing_record.get("description"),
                    description,
                )
                update_data = {
                    "name": name,
                    "connection_url": connection_url,
                    "max_concurrent_connections": max_concurrent_connections,
                    "updated_at": datetime.now().isoformat(),
                    "status": "active"
                }
                if resolved_description is not None:
                    update_data["description"] = resolved_description
                if owner_device_id:
                    update_data["owner_device_id"] = owner_device_id
                
                # Upgrade legacy IP-only servers to User ID ownership
                if ownership_method == "ip_legacy" and user_id:
                    update_data["owner_user_id"] = user_id
                    print(f"⬆️ Upgrading server '{server_key}' from IP to User ID ownership")
                
                update_result = supabase.table("mcp_servers").update(update_data).eq("server_key", server_key).execute()
                
                if update_result.data:
                    updated_data = update_result.data[0]
                    server_id = updated_data.get("id")
                    
                    # Auto-add owner permission if email was provided
                    owner_permission_added = False
                    if owner_email and server_id:
                        try:
                            existing_perm = supabase.table("mcp_server_permissions").select("id").eq("server_id", server_id).eq("allowed_email", owner_email.lower()).execute()
                            
                            if not existing_perm.data or len(existing_perm.data) == 0:
                                perm_result = supabase.table("mcp_server_permissions").insert({
                                    "server_id": server_id,
                                    "allowed_email": owner_email.lower(),
                                    "status": "active",
                                    "access_level": "admin",
                                    "granted_at": datetime.now().isoformat(),
                                    "activated_at": datetime.now().isoformat(),
                                    "notes": "Auto-granted: Server owner (re-registration)"
                                }).execute()
                                
                                if perm_result.data:
                                    owner_permission_added = True
                                    print(f"✅ Auto-added owner permission for {owner_email} (re-registration)")
                            else:
                                owner_permission_added = True
                                print(f"ℹ️ Owner permission already exists for {owner_email}")
                        except Exception as perm_error:
                            print(f"⚠️ Warning: Failed to handle owner permission on re-registration: {perm_error}")
                    
                    return JSONResponse(
                        status_code=200,
                        content={
                            "success": True,
                            "message": f"MCP server '{name}' re-registered successfully",
                            "name": updated_data.get("name"),
                            "id": updated_data.get("id"),
                            "server_key": updated_data.get("server_key"),
                            "created_at": updated_data.get("created_at"),
                            "is_reregistration": True,
                            "owner_permission_added": owner_permission_added,
                            "ownership_upgraded": ownership_method == "ip_legacy" and user_id is not None
                        }
                    )
            else:
                # Not the owner - server key taken by someone else
                return JSONResponse(
                    status_code=409,
                    content={
                        "success": False,
                        "error": "Server key already exists",
                        "message": f"Server key '{server_key}' is already registered by another user",
                        "existing_record": {
                            "name": existing_record.get("name"),
                            "server_key": existing_record.get("server_key"),
                            "registered_at": existing_record.get("created_at")
                        }
                    }
                )
        
        # Server key doesn't exist - create new registration (one row per device when owner_device_id is set)
        if user_id and owner_device_id:
            existing_device_row = (
                supabase.table("mcp_servers")
                .select("id, name, server_key, owner_device_id")
                .eq("owner_user_id", user_id)
                .eq("owner_device_id", owner_device_id)
                .execute()
            )
            if existing_device_row.data and len(existing_device_row.data) > 0:
                bound = existing_device_row.data[0]
                bound_key = (bound.get("server_key") or "").strip()
                if bound_key and bound_key != server_key:
                    return JSONResponse(
                        status_code=409,
                        content={
                            "success": False,
                            "error": "Device already has a registered server",
                            "message": f"This device already owns tunnel '{bound_key}'. Register that key or use a new device id.",
                            "existing_server": {
                                "name": bound.get("name"),
                                "server_key": bound_key,
                                "id": bound.get("id"),
                            },
                        },
                    )

        insert_row = {
            "owner_user_id": user_id,
            "name": name,
            "description": description,
            "server_key": server_key,
            "connection_url": connection_url,
            "max_concurrent_connections": max_concurrent_connections,
            "status": "active",
        }
        if owner_device_id:
            insert_row["owner_device_id"] = owner_device_id

        result = supabase.table("mcp_servers").insert(insert_row).execute()
        
        if result.data and len(result.data) > 0:
            registered_data = result.data[0]
            server_id = registered_data.get("id")
            
            # Auto-add owner permission if email was provided
            owner_permission_added = False
            if owner_email and server_id:
                try:
                    perm_result = supabase.table("mcp_server_permissions").insert({
                        "server_id": server_id,
                        "allowed_email": owner_email.lower(),
                        "status": "active",
                        "access_level": "admin",
                        "granted_at": datetime.now().isoformat(),
                        "activated_at": datetime.now().isoformat(),
                        "notes": "Auto-granted: Server owner"
                    }).execute()
                    
                    if perm_result.data:
                        owner_permission_added = True
                        print(f"✅ Auto-added owner permission for {owner_email}")
                except Exception as perm_error:
                    print(f"⚠️ Warning: Failed to auto-add owner permission: {perm_error}")
            
            return JSONResponse(
                status_code=201,
                content={
                    "success": True,
                    "message": "MCP server registered successfully",
                    "name": registered_data.get("name"),
                    "id": registered_data.get("id"),
                    "server_key": registered_data.get("server_key"),
                    "created_at": registered_data.get("created_at"),
                    "is_reregistration": False,
                    "owner_permission_added": owner_permission_added
                }
            )
        else:
            return JSONResponse(
                status_code=500,
                content={
                    "success": False,
                    "error": "Database error",
                    "message": "Failed to register MCP server"
                }
            )
            
    except json.JSONDecodeError:
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "error": "Invalid JSON",
                "message": "Invalid JSON in request body"
            }
        )
    except Exception as e:
        print(f"❌ Registration error: {e}")
        return JSONResponse(
            status_code=500,
            content={
                "success": False,
                "error": "Internal server error",
                "message": str(e)
            }
        )


@app.post("/register/confirm-selection")
async def confirm_mcp_server_selection(request: Request):
    """Link a legacy MCP server row to a device (does not delete other devices' tunnels)."""
    try:
        user_id, user_email = get_user_from_auth_header(request)
        if not user_id:
            return JSONResponse(
                status_code=401,
                content={
                    "success": False,
                    "error": "Unauthorized",
                    "message": "Authentication required",
                },
            )

        body = await request.json()
        server_key = (body.get("server_key") or "").strip().lower()
        owner_device_id = (body.get("owner_device_id") or body.get("device_id") or "").strip() or None
        if not server_key:
            return JSONResponse(
                status_code=400,
                content={
                    "success": False,
                    "error": "Missing required fields",
                    "message": "server_key is required",
                },
            )

        keeper_result = (
            supabase.table("mcp_servers")
            .select("id, name, server_key, owner_device_id, created_at")
            .eq("owner_user_id", user_id)
            .eq("server_key", server_key)
            .execute()
        )
        keeper_rows = keeper_result.data or []
        keeper = keeper_rows[0] if keeper_rows else None
        if not keeper:
            return JSONResponse(
                status_code=404,
                content={
                    "success": False,
                    "error": "Server not found",
                    "message": f"No owned MCP server found with key '{server_key}'",
                },
            )

        existing_device = (keeper.get("owner_device_id") or "").strip()
        if owner_device_id:
            if existing_device and existing_device != owner_device_id:
                return JSONResponse(
                    status_code=409,
                    content={
                        "success": False,
                        "error": "device_mismatch",
                        "message": "That tunnel is already linked to another device on this account.",
                    },
                )
            if not existing_device:
                supabase.table("mcp_servers").update(
                    {
                        "owner_device_id": owner_device_id,
                        "updated_at": datetime.now().isoformat(),
                    }
                ).eq("id", keeper.get("id")).execute()

        return JSONResponse(
            status_code=200,
            content={
                "success": True,
                "message": "MCP server linked to this device",
                "server_key": keeper.get("server_key"),
                "server_name": keeper.get("name"),
                "server_id": keeper.get("id"),
                "deleted_count": 0,
                "deleted_keys": [],
            },
        )
    except json.JSONDecodeError:
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "error": "Invalid JSON",
                "message": "Invalid JSON in request body",
            },
        )
    except Exception as e:
        print(f"❌ Confirm MCP server selection error: {e}")
        return JSONResponse(
            status_code=500,
            content={
                "success": False,
                "error": "Internal server error",
                "message": str(e),
            },
        )

@app.post("/permissions")
async def add_permissions(request: Request):
    """Add allowed email(s) to server - User ID or IP-based authentication"""
    try:
        # Parse request body
        body = await request.json()
        server_key = body.get("server_key")
        emails = body.get("emails", [])
        access_level = body.get("access_level", "read_write")
        expires_at = body.get("expires_at")
        notes = body.get("notes")
        
        if not server_key or not emails:
            return JSONResponse(
                status_code=400,
                content={
                    "success": False,
                    "error": "Missing required fields",
                    "message": "server_key and emails are required"
                }
            )
        
        # Verify server exists
        server = supabase.table("mcp_servers").select("*").eq("server_key", server_key).single().execute()
        
        if not server.data:
            return JSONResponse(
                status_code=404,
                content={
                    "success": False,
                    "error": "Server not found",
                    "message": f"Server '{server_key}' does not exist"
                }
            )
        
        # Verify ownership (User ID first, then IP fallback)
        is_owner, error_message = verify_ownership(request, server.data)
        
        if not is_owner:
            return JSONResponse(
                status_code=403,
                content={
                    "success": False,
                    "error": "Permission denied",
                    "message": error_message
                }
            )
        
        # Get granter info for audit
        user_id, user_email = get_user_from_auth_header(request)
        
        # Add permissions for each email
        permissions_to_add = []
        for email in emails:
            permissions_to_add.append({
                "server_id": server.data["id"],
                "allowed_email": email.lower(),
                "status": "pending",
                "access_level": access_level,
                "granted_by_user_id": user_id,  # Track who granted (if authenticated)
                "expires_at": expires_at,
                "notes": notes
            })
        
        result = supabase.table("mcp_server_permissions").insert(permissions_to_add).execute()
        
        if result.data:
            return JSONResponse(
                status_code=201,
                content={
                    "success": True,
                    "message": f"Added {len(result.data)} permission(s)",
                    "added": len(result.data),
                    "permissions": result.data
                }
            )
        else:
            return JSONResponse(
                status_code=500,
                content={
                    "success": False,
                    "error": "Database error",
                    "message": "Failed to add permissions"
                }
            )
            
    except json.JSONDecodeError:
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "error": "Invalid JSON",
                "message": "Invalid JSON in request body"
            }
        )
    except Exception as e:
        print(f"❌ Add permissions error: {e}")
        return JSONResponse(
            status_code=500,
            content={
                "success": False,
                "error": "Internal server error",
                "message": str(e)
            }
        )

@app.get("/permissions/{server_key}")
async def get_permissions(server_key: str, request: Request):
    """Get all permissions for a server - User ID or IP-based authentication"""
    try:
        # Verify server exists
        server = supabase.table("mcp_servers").select("*").eq("server_key", server_key).single().execute()
        
        if not server.data:
            return JSONResponse(
                status_code=404,
                content={
                    "success": False,
                    "error": "Server not found",
                    "message": f"Server '{server_key}' does not exist"
                }
            )
        
        # Verify ownership (User ID first, then IP fallback)
        is_owner, error_message = verify_ownership(request, server.data)
        
        if not is_owner:
            return JSONResponse(
                status_code=403,
                content={
                    "success": False,
                    "error": "Permission denied",
                    "message": error_message
                }
            )
        
        # Get all permissions for this server
        permissions = supabase.table("mcp_server_permissions").select("*").eq("server_id", server.data["id"]).execute()
        
        return JSONResponse(
            status_code=200,
            content={
                "success": True,
                "server_key": server_key,
                "permissions": permissions.data or []
            }
        )
        
    except Exception as e:
        print(f"❌ Get permissions error: {e}")
        return JSONResponse(
            status_code=500,
            content={
                "success": False,
                "error": "Internal server error",
                "message": str(e)
            }
        )

@app.patch("/permissions/{permission_id}")
async def update_permission(permission_id: str, request: Request):
    """Update a permission - User ID or IP-based authentication"""
    try:
        # Get permission and associated server for ownership verification
        permission = supabase.table("mcp_server_permissions").select("*, mcp_servers!inner(owner_user_id, owner_ip, owner_ip_salt)").eq("id", permission_id).single().execute()
        
        if not permission.data:
            return JSONResponse(
                status_code=404,
                content={
                    "success": False,
                    "error": "Permission not found",
                    "message": f"Permission '{permission_id}' does not exist"
                }
            )
        
        # Verify ownership (User ID first, then IP fallback)
        server_data = permission.data["mcp_servers"]
        is_owner, error_message = verify_ownership(request, server_data)
        
        if not is_owner:
            return JSONResponse(
                status_code=403,
                content={
                    "success": False,
                    "error": "Permission denied",
                    "message": error_message
                }
            )
        
        # Parse update fields
        body = await request.json()
        update_fields = {}
        
        if "access_level" in body:
            update_fields["access_level"] = body["access_level"]
        if "expires_at" in body:
            update_fields["expires_at"] = body["expires_at"]
        if "notes" in body:
            update_fields["notes"] = body["notes"]
        if "status" in body:
            update_fields["status"] = body["status"]
            if body["status"] == "revoked":
                update_fields["revoked_at"] = datetime.now().isoformat()
        
        if not update_fields:
            return JSONResponse(
                status_code=400,
                content={
                    "success": False,
                    "error": "No update fields",
                    "message": "No fields to update"
                }
            )
        
        # Update permission
        result = supabase.table("mcp_server_permissions").update(update_fields).eq("id", permission_id).execute()
        
        if result.data:
            return JSONResponse(
                status_code=200,
                content={
                    "success": True,
                    "message": "Permission updated",
                    "permission": result.data[0]
                }
            )
        else:
            return JSONResponse(
                status_code=500,
                content={
                    "success": False,
                    "error": "Database error",
                    "message": "Failed to update permission"
                }
            )
            
    except json.JSONDecodeError:
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "error": "Invalid JSON",
                "message": "Invalid JSON in request body"
            }
        )
    except Exception as e:
        print(f"❌ Update permission error: {e}")
        return JSONResponse(
            status_code=500,
            content={
                "success": False,
                "error": "Internal server error",
                "message": str(e)
            }
        )

@app.delete("/permissions/{permission_id}")
async def delete_permission(permission_id: str, request: Request):
    """Revoke a permission - User ID or IP-based authentication"""
    try:
        # Get permission and associated server for ownership verification
        permission = supabase.table("mcp_server_permissions").select("*, mcp_servers!inner(owner_user_id, owner_ip, owner_ip_salt)").eq("id", permission_id).single().execute()
        
        if not permission.data:
            return JSONResponse(
                status_code=404,
                content={
                    "success": False,
                    "error": "Permission not found",
                    "message": f"Permission '{permission_id}' does not exist"
                }
            )
        
        # Verify ownership (User ID first, then IP fallback)
        server_data = permission.data["mcp_servers"]
        is_owner, error_message = verify_ownership(request, server_data)
        
        if not is_owner:
            return JSONResponse(
                status_code=403,
                content={
                    "success": False,
                    "error": "Permission denied",
                    "message": error_message
                }
            )
        
        # Soft delete: mark as revoked instead of actually deleting
        result = supabase.table("mcp_server_permissions").update({
            "status": "revoked",
            "revoked_at": datetime.now().isoformat()
        }).eq("id", permission_id).execute()
        
        if result.data:
            # Also terminate any active sessions for this permission
            supabase.table("mcp_connection_sessions").update({
                "status": "terminated",
                "disconnected_at": datetime.now().isoformat()
            }).eq("permission_id", permission_id).eq("status", "active").execute()
            
            return JSONResponse(
                status_code=200,
                content={
                    "success": True,
                    "message": "Permission revoked and active sessions terminated"
                }
            )
        else:
            return JSONResponse(
                status_code=500,
                content={
                    "success": False,
                    "error": "Database error",
                    "message": "Failed to revoke permission"
                }
            )
            
    except Exception as e:
        print(f"❌ Delete permission error: {e}")
        return JSONResponse(
            status_code=500,
            content={
                "success": False,
                "error": "Internal server error",
                "message": str(e)
            }
        )

def _parse_iso_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        normalized = value.replace("Z", "+00:00")
        return datetime.fromisoformat(normalized)
    except Exception:
        return None


def _is_missing_lease_row(exc: Exception) -> bool:
    """postgrest maybe_single() raises on zero rows instead of returning None."""
    message = str(exc).lower()
    return (
        "204" in message
        or "missing response" in message
        or "0 rows" in message
        or "no rows" in message
        or "pgrst116" in message
        or "cannot coerce the result to a single json object" in message
    )


def _tunnel_ws_connect_throttled(tunnel_name: str | None, device_id: str | None) -> bool:
    key = f"{(tunnel_name or '').strip()}|{(device_id or '').strip()}"
    if not key or key == "|":
        return False
    now = time.time()
    last = _tunnel_ws_retry_gate.get(key)
    if last is not None and now - last < _TUNNEL_WS_MIN_RETRY_INTERVAL_SEC:
        return True
    _tunnel_ws_retry_gate[key] = now
    return False


def _tunnel_ws_error(message: str, code: str, retryable: bool) -> dict:
    return {
        "type": "error",
        "message": message,
        "code": code,
        "retryable": retryable,
    }


def _lease_connect_error(message: str) -> dict:
    """Map internal lease check failures to client-safe messages (no legacy regex triggers)."""
    lower = (message or "").lower()
    if "lookup failed" in lower:
        return _tunnel_ws_error(
            "Tunnel provider routing lookup failed.",
            "lease_lookup_failed",
            True,
        )
    if "retry claim" in lower or "expired for another" in lower:
        return _tunnel_ws_error(
            "Tunnel provider assignment expired on another device — reclaim on this device.",
            "lease_expired_retry_claim",
            True,
        )
    if "held by another" in lower:
        return _tunnel_ws_error(
            "Another device is the active tunnel provider for this server.",
            "lease_held_by_other",
            False,
        )
    if "invalid tunnel provider lease" in lower:
        return _tunnel_ws_error(
            "Tunnel provider assignment is invalid — reclaim on this device.",
            "lease_expired_retry_claim",
            True,
        )
    return _tunnel_ws_error(
        "Tunnel provider assignment was rejected.",
        "unknown",
        False,
    )


def _verify_tunnel_provider_lease(
    owner_user_id: str | None,
    tunnel_name: str,
    device_id: str | None,
) -> tuple[bool, str | None]:
    """
    When device_id is supplied, enforce Supabase tunnel_providers lease.
    Legacy clients without device_id keep last-writer-wins behavior.
    """
    if not device_id:
        return True, None

    device_id = device_id.strip()
    tunnel_name = tunnel_name.strip()
    if not device_id or not tunnel_name or not owner_user_id:
        return False, "device_id and registered server required for lease enforcement"

    try:
        result = (
            supabase.table("tunnel_providers")
            .select("provider_device_id, lease_expires_at")
            .eq("owner_user_id", owner_user_id)
            .eq("tunnel_name", tunnel_name)
            .maybe_single()
            .execute()
        )
    except Exception as exc:
        message = str(exc).lower()
        if "tunnel_providers" in message and ("does not exist" in message or "relation" in message):
            print(f"⚠️  tunnel_providers table missing — skipping lease enforcement for {tunnel_name}")
            return True, None
        if _is_missing_lease_row(exc):
            print(f"⚠️  No tunnel lease row for {tunnel_name} — allowing connect")
            return True, None
        print(f"⚠️  Lease lookup failed for {tunnel_name}: {exc}")
        return False, "Tunnel provider lease lookup failed"

    row = result.data if result else None
    if not row:
        print(f"⚠️  No tunnel lease row for {tunnel_name} — allowing connect")
        return True, None

    holder = (row.get("provider_device_id") or "").strip()
    expires_at = _parse_iso_timestamp(row.get("lease_expires_at"))
    now = datetime.now(expires_at.tzinfo if expires_at and expires_at.tzinfo else None)

    if not holder:
        return False, "Invalid tunnel provider lease"

    if expires_at and expires_at <= now:
        if holder != device_id:
            return False, "Tunnel provider lease expired for another device — retry claim"
        return True, None

    if holder != device_id:
        # DB lease can outlive the holder's WebSocket (gateway restart, crash). Allow
        # a new device to connect when this tunnel id has no live socket here.
        if tunnel_name not in active_tunnels:
            print(
                f"⚠️  Lease holder '{holder}' has no live socket for '{tunnel_name}' "
                f"— allowing connect from '{device_id}'"
            )
            return True, None
        return False, f"Tunnel '{tunnel_name}' lease held by another device"

    return True, None


@app.websocket("/tunnel/connect")
async def tunnel_connect(websocket: WebSocket, name: str = None, device_id: str = None):
    """Client connects here to establish tunnel"""
    connect_device_early = (device_id or "").strip()
    if connect_device_early and _is_tunnel_device_denied(connect_device_early):
        _emit_tunnel_ws(
            "tunnel_ws_device_denied build=%s device_id=%s name=%s",
            TUNNEL_WS_LOG_BUILD,
            connect_device_early,
            sanitize_tunnel_identifier(name) or "?",
        )
        await websocket.close(code=1008, reason="device_disabled")
        return

    ws_session = {
        "phase": "connecting",
        "code": None,
        "reason": None,
        "initiator": "unknown",
    }

    def _remember_ws_close(
        code: int | None,
        reason: object | None = None,
        *,
        initiator: str,
        phase: str | None = None,
    ) -> None:
        ws_session["code"] = code
        ws_session["reason"] = _ws_close_reason_text(reason)
        ws_session["initiator"] = initiator
        if phase:
            ws_session["phase"] = phase

    async def _reject_handshake(tunnel_label: str, reject_reason: str) -> None:
        _remember_ws_close(1000, reject_reason, initiator="server", phase="handshake")
        await _ws_close(websocket, reason=reject_reason, log_label=tunnel_label)
        _log_tunnel_ws_close(
            tunnel_label,
            "handshake",
            1000,
            reject_reason,
            initiator="server",
        )

    _emit_tunnel_ws(
        "tunnel_ws_handler_enter build=%s name=%s device_id=%s",
        TUNNEL_WS_LOG_BUILD,
        sanitize_tunnel_identifier(name) or "?",
        (device_id or "").strip() or "-",
    )

    await websocket.accept()
    ws_session["phase"] = "accepted"
    _emit_tunnel_ws(
        "tunnel_ws_accept path=/tunnel/connect name=%s device_id=%s",
        sanitize_tunnel_identifier(name) or "?",
        (device_id or "").strip() or "-",
    )

    if _handed_over:
        # Accepted first, so EGDesk sees a restart and retries at once instead of backing off.
        await _ws_close(
            websocket, code=HANDOVER_CLOSE_CODE, reason=HANDOVER_CLOSE_REASON, log_label=name
        )
        return

    # Validate and sanitize server name as tunnel identifier
    safe_name = sanitize_tunnel_identifier(name)
    if not safe_name:
        await _ws_send_json(
            websocket,
            _tunnel_ws_error(
                "Valid server name is required as query parameter",
                "invalid_args",
                False,
            ),
        )
        await _reject_handshake("?", "invalid_args")
        return
    name = safe_name
    
    # Check if server is registered in mcp_servers table (check by server_key or name)
    rows = lookup_mcp_server_by_key_or_name(
        supabase,
        name,
        "id, name, server_key, status, owner_user_id, owner_device_id, description",
    )
    
    if not rows:
        await _ws_send_json(
            websocket,
            _tunnel_ws_error(
                f"Server '{name}' is missing from the MCP catalog. Complete registration first.",
                "not_registered",
                True,
            ),
        )
        await _reject_handshake(name, "not_registered")
        return
    
    server_data = rows[0]

    # Phase 4: Optional signed challenge-response authentication on `/tunnel/connect`.
    # Enable strict enforcement via TUNNEL_REQUIRE_WS_CHALLENGE_AUTH=1 once all clients upgrade.
    if os.getenv("TUNNEL_REQUIRE_WS_CHALLENGE_AUTH", "0") == "1":
        desc_raw = server_data.get("description")
        desc_obj: dict = {}
        if isinstance(desc_raw, dict):
            desc_obj = desc_raw
        elif isinstance(desc_raw, str):
            try:
                desc_obj = json.loads(desc_raw)
            except Exception:
                desc_obj = {}
        expected_api_key = desc_obj.get("api_key") if isinstance(desc_obj.get("api_key"), str) else None
        expected_pub_spki = (
            desc_obj.get("host_public_key_spki")
            if isinstance(desc_obj.get("host_public_key_spki"), str)
            else None
        )
        challenge_nonce = secrets.token_urlsafe(32)
        challenge_ts = datetime.now().isoformat()
        await _ws_send_json(
            websocket,
            {
                "type": "auth_challenge",
                "nonce": challenge_nonce,
                "timestamp": challenge_ts,
            },
        )
        try:
            auth_raw = await asyncio.wait_for(websocket.receive_text(), timeout=10.0)
            auth_msg = json.loads(auth_raw)
        except Exception:
            await _ws_send_json(
                websocket,
                _tunnel_ws_error("Tunnel auth challenge timed out or malformed", "auth_challenge_failed", False),
            )
            await _reject_handshake(name, "auth_challenge_failed")
            return
        ok_auth, auth_method, auth_reason = verify_tunnel_connect_challenge_response(
            tunnel_name=name,
            device_id=(device_id or "").strip(),
            nonce=challenge_nonce,
            timestamp=challenge_ts,
            response_payload=auth_msg,
            expected_api_key=expected_api_key,
            expected_public_key_spki=expected_pub_spki,
        )
        if not ok_auth:
            await _ws_send_json(
                websocket,
                _tunnel_ws_error(
                    f"Tunnel auth challenge rejected ({auth_reason})",
                    "auth_challenge_failed",
                    False,
                ),
            )
            await _reject_handshake(name, f"auth_challenge_failed:{auth_reason}")
            return
        _emit_tunnel_ws(
            "tunnel_ws_auth_challenge_ok name=%s device_id=%s method=%s",
            name,
            (device_id or "").strip() or "-",
            auth_method,
        )

    # Check optional Bearer token or X-Api-Key on the WebSocket handshake
    ws_headers = {
        k.decode("latin-1").lower(): v.decode("latin-1")
        for k, v in (websocket.scope.get("headers") or [])
    }
    ws_query = websocket.query_params
    ws_auth_header = ws_headers.get("authorization") or ""
    ws_bearer = (
        ws_auth_header[7:].strip()
        if ws_auth_header.lower().startswith("bearer ")
        else (ws_query.get("token") or "").strip()
    )
    ws_api_key = (ws_headers.get("x-api-key") or ws_query.get("api_key") or "").strip()

    desc_initial = parse_description_json(server_data.get("description"))
    stored_api_key = desc_initial.get("api_key")
    owner_user_id = (server_data.get("owner_user_id") or "").strip()
    ws_authenticated = False

    if ws_bearer:
        try:
            user_resp = supabase.auth.get_user(ws_bearer)
            if user_resp and user_resp.user and str(user_resp.user.id) == owner_user_id:
                ws_authenticated = True
            else:
                await _ws_send_json(
                    websocket,
                    _tunnel_ws_error(
                        "WebSocket Bearer token is invalid or does not belong to the server owner.",
                        "unauthorized",
                        False,
                    ),
                )
                await _reject_handshake(name, "unauthorized_bearer")
                return
        except Exception:
            await _ws_send_json(
                websocket,
                _tunnel_ws_error(
                    "WebSocket Bearer token verification failed.",
                    "unauthorized",
                    False,
                ),
            )
            await _reject_handshake(name, "unauthorized_bearer_verify_failed")
            return

    if ws_api_key:
        if stored_api_key and constant_time_equals(stored_api_key, ws_api_key):
            ws_authenticated = True
        else:
            await _ws_send_json(
                websocket,
                _tunnel_ws_error(
                    "Invalid tunnel API key.",
                    "unauthorized",
                    False,
                ),
            )
            await _reject_handshake(name, "unauthorized_api_key")
            return

    connect_device = (device_id or "").strip()
    owner_device = (server_data.get("owner_device_id") or "").strip()
    if owner_device and connect_device != owner_device and not ws_authenticated:
        await _ws_send_json(
            websocket,
            _tunnel_ws_error(
                "This tunnel id is registered to another device on your account.",
                "device_tunnel_mismatch",
                False,
            ),
        )
        await _reject_handshake(name, "device_tunnel_mismatch")
        return
    if owner_device and connect_device == owner_device:
        ws_authenticated = True

    lease_ok, lease_error = _verify_tunnel_provider_lease(
        server_data.get("owner_user_id"),
        name,
        device_id,
    )
    if not lease_ok:
        payload = _lease_connect_error(lease_error or "Tunnel provider lease rejected")
        if payload.get("retryable") and _tunnel_ws_connect_throttled(name, device_id):
            payload = _tunnel_ws_error(
                "Connection attempts throttled — wait briefly and retry.",
                str(payload.get("code") or "lease_lookup_failed"),
                True,
            )
        await _ws_send_json(websocket, payload)
        await _reject_handshake(name, str(payload.get("code") or "lease_rejected"))
        return
    
    # Check if server is active
    if server_data.get("status") != "active":
        await _ws_send_json(
            websocket,
            _tunnel_ws_error(
                f"Server '{name}' cannot accept tunnel connections (status: {server_data.get('status')}).",
                "not_active",
                False,
            ),
        )
        await _reject_handshake(name, "not_active")
        return
    
    # Log connection info for debugging using trusted proxy IP extraction
    client_ip = None
    if websocket.scope.get("client"):
        client_ip = websocket.scope["client"][0]
    resolved_ip = extract_trusted_client_ip(ws_headers, client_ip)
    
    print(f"🔌 Tunnel connection from IP: {resolved_ip} for server '{name}'")
    
    # Use the requested name (slug) as the tunnel_id for consistency with HTTP routes
    # even if the server_key in DB was accidentally overwritten with a UUID.
    tunnel_id = name
    
    takeover = _register_tunnel_session(websocket)
    old_ws = active_tunnels.get(tunnel_id)
    new_device = (device_id or "").strip() or "-"
    tunnel_session_meta[id(websocket)] = {
        "device_id": new_device,
        "ip": resolved_ip,
        "since": time.time(),
    }
    _claim_active_tunnel(tunnel_id, websocket)
    if old_ws is not None and old_ws is not websocket:
        _signal_tunnel_takeover(old_ws)
        old_meta = tunnel_session_meta.get(id(old_ws), {})
        old_age = time.time() - old_meta.get("since", time.time())
        same_device = (
            old_meta.get("device_id") not in (None, "-") and old_meta.get("device_id") == new_device
        )
        print(
            f"⚠️  Replacing existing tunnel: {tunnel_id} "
            f"old(device={old_meta.get('device_id', '?')}, ip={old_meta.get('ip', '?')}, age={old_age:.1f}s) "
            f"-> new(device={new_device}, ip={resolved_ip})"
            + (
                " SAME_DEVICE: two EGDesk/egdesk-host processes on one device are dialing this tunnel id"
                if same_device
                else ""
            )
        )

    # Load per-project access flags from mcp_servers.description
    try:
        desc_raw = server_data.get("description", "{}")
        desc_json = json.loads(desc_raw) if desc_raw else {}
        flags = load_flags_from_description(desc_json)
        tunnel_public_flags[tunnel_id] = flags
        public_projects = [k for k, v in flags.items() if v and k != "__default__"]
        if flags.get("__default__"):
            print(f"🌍 Tunnel {tunnel_id} default is public")
        if public_projects:
            print(f"🌍 Tunnel {tunnel_id} public projects: {public_projects}")
        if not flags.get("__default__") and not public_projects:
            print(f"🔒 Tunnel {tunnel_id} is fully private — auth required")
    except Exception as e:
        print(f"⚠️ Could not read access flags for {tunnel_id}: {e}")
        tunnel_public_flags[tunnel_id] = {"__default__": False}

    print(f"✓ Tunnel established: {tunnel_id} (display name: {server_data.get('name')})")

    heartbeat_task = None
    try:
        # Confirm this socket first. Closing the predecessor before this send
        # races: the old handler is often mid-send_json("connected") and
        # uvicorn then reports an unhandled ASGI ClientDisconnected.
        sent = await _ws_send_json(websocket, {
            "type": "connected",
            "tunnel_id": tunnel_id,
            "public_url": f"https://tunneling-service.onrender.com/t/{tunnel_id}/",
            "capabilities": _gateway_connected_capabilities(),
        })
        if not sent:
            _remember_ws_close(None, None, initiator="client", phase="pre_connected_ack")
            return

        async def heartbeat():
            """Send periodic pings to detect connection health"""
            try:
                while True:
                    await asyncio.sleep(TUNNEL_HEARTBEAT_INTERVAL_SECONDS)
                    if _session_replaced(tunnel_id, websocket, takeover):
                        break
                    try:
                        _ensure_active_tunnel(tunnel_id, websocket)
                        if not await _ws_send_json(websocket, {"type": "ping", "timestamp": datetime.now().isoformat()}):
                            _remember_ws_close(None, None, initiator="client", phase="heartbeat_send")
                            break
                    except Exception as e:
                        print(f"💔 Heartbeat failed for {tunnel_id}: {e}")
                        break
            except asyncio.CancelledError:
                pass

        heartbeat_task = asyncio.create_task(heartbeat())

        # Listen for responses from client
        while True:
            if _session_replaced(tunnel_id, websocket, takeover):
                print(f"🔌 Tunnel {tunnel_id} replaced — closing this socket")
                close_code, close_reason = _replaced_close_frame()
                _remember_ws_close(close_code, close_reason, initiator="server", phase="replaced")
                await _ws_close(
                    websocket,
                    code=close_code,
                    reason=close_reason,
                    log_label=tunnel_id,
                )
                break

            data, receive_status, client_close = await _receive_until_takeover(websocket, takeover)
            if receive_status and receive_status.startswith("invalid_json"):
                print(f"⚠️ Invalid JSON received: {receive_status}")
                continue
            if receive_status == "replaced" or _session_replaced(tunnel_id, websocket, takeover):
                print(f"🔌 Tunnel {tunnel_id} replaced — closing this socket")
                close_code, close_reason = _replaced_close_frame()
                _remember_ws_close(close_code, close_reason, initiator="server", phase="replaced")
                await _ws_close(
                    websocket,
                    code=close_code,
                    reason=close_reason,
                    log_label=tunnel_id,
                )
                break
            if receive_status == "disconnected":
                close_code, close_reason = client_close or (None, None)
                _remember_ws_close(close_code, close_reason, initiator="client", phase="receive_loop")
                break
            if receive_status or data is None:
                print(f"❌ Unexpected WebSocket error: {receive_status}")
                _remember_ws_close(1011, receive_status, initiator="server", phase="receive_error")
                break

            print(f"📨 WebSocket message received: type={data.get('type')}, request_id={data.get('request_id')}")

            if data.get("type") == "webrtc_signal":
                signal = parse_webrtc_signal_payload(data)
                if signal:
                    to_id = str(signal.get("toDeviceId") or "")
                    from_id = str(signal.get("fromDeviceId") or "")
                    if to_id.startswith("visitor:"):
                        async def _send_vis(ws_target, payload: dict) -> bool:
                            return await _ws_send_json(ws_target, payload)

                        await relay_provider_signal_to_visitor(
                            tunnel_id,
                            signal,
                            _send_vis,
                        )
                        continue
                    dev = str(
                        tunnel_session_meta.get(id(websocket), {}).get("device_id", "-")
                    )
                    if from_id.startswith("visitor:"):
                        continue

                    if (
                        to_id == "tunnel-gateway"
                        and AIORTC_AVAILABLE
                        and CAP_BACKHAUL in (tunnel_capabilities.get(tunnel_id) or set())
                    ):
                        gw = await _ensure_tunnel_webrtc_gateway(
                            tunnel_id, websocket, dev
                        )
                        if gw is not None:
                            await gw.handle_ws_signal(signal)
                else:
                    print(f"⚠️ Ignored malformed webrtc_signal for tunnel {tunnel_id}")
                continue

            if data["type"] == "response":
                await _process_tunnel_client_message(data, tunnel_id)

            elif data["type"] == "stream_chunk":
                await _process_tunnel_client_message(data, tunnel_id)

            elif data["type"] == "stream_end":
                await _process_tunnel_client_message(data, tunnel_id)

            elif data.get("type") == "hello":
                # Desktop client advertises protocol version + capabilities (e.g. body_base64).
                caps_raw = data.get("capabilities") or []
                caps = {str(c) for c in caps_raw if c}
                tunnel_capabilities[tunnel_id] = caps
                print(
                    f"🤝 Hello from {tunnel_id}: protocol_version={data.get('protocol_version')} "
                    f"capabilities={sorted(caps)}"
                )
                if CAP_BACKHAUL in caps and AIORTC_AVAILABLE:
                    dev = tunnel_session_meta.get(id(websocket), {}).get("device_id", "-")
                    await _ensure_tunnel_webrtc_gateway(tunnel_id, websocket, str(dev))

            elif data.get("type") == "register_api_key":
                # Zero-Trust Cloud Security (P0):
                # Do not persist plaintext local API keys in Supabase (`mcp_servers.description.api_key`).
                print(
                    f"🛡️ Ignored deprecated register_api_key frame for tunnel: {tunnel_id} "
                    "(local PC enforces caller authentication directly)"
                )

            elif data["type"] == "pong":
                # Client responded to ping - connection is healthy
                _ensure_active_tunnel(tunnel_id, websocket)
                print(f"💓 Heartbeat acknowledged for {tunnel_id}")

            elif data["type"] == "ping":
                # Client sent a ping - respond with pong
                _ensure_active_tunnel(tunnel_id, websocket)
                print(f"💓 Heartbeat received from {tunnel_id}, responding with pong")
                if not await _ws_send_json(websocket, {"type": "pong", "timestamp": data.get("timestamp", datetime.now().isoformat())}):
                    _remember_ws_close(None, None, initiator="client", phase="pong_reply")
                    break

    except WebSocketDisconnect as exc:
        _remember_ws_close(exc.code, exc.reason, initiator="client", phase="handler")
        print(
            f"✗ Tunnel disconnected: {tunnel_id} "
            f"{_format_ws_close(exc.code, exc.reason, initiator='client')}"
        )
    except asyncio.CancelledError:
        _remember_ws_close(1001, "server_shutdown", initiator="server", phase=ws_session["phase"])
        raise
    except Exception as e:
        _remember_ws_close(1011, str(e), initiator="server", phase="handler_error")
        print(f"✗ Tunnel error for {tunnel_id}: {e}")
    finally:
        if ws_session["code"] is None and websocket.client_state == WebSocketState.DISCONNECTED:
            _remember_ws_close(1006, "no_close_frame_recorded", initiator="client", phase=ws_session["phase"])
        _log_tunnel_ws_close(
            tunnel_id,
            ws_session["phase"],
            ws_session["code"],
            ws_session["reason"],
            initiator=ws_session["initiator"],
        )
        # Clean up — only if this socket still owns the name
        if heartbeat_task:
            heartbeat_task.cancel()
        _forget_tunnel_session(websocket)
        released = _release_active_tunnel(tunnel_id, websocket)

        if released:
            dead_streams = [
                rid for rid, tid in list(streaming_request_tunnels.items()) if tid == tunnel_id
            ]
            for req_id in dead_streams:
                queue = streaming_requests.pop(req_id, None)
                streaming_request_tunnels.pop(req_id, None)
                if queue is not None:
                    queue.put_nowait(None)

        if released:
            await _close_tunnel_webrtc_gateway(tunnel_id)
            fail_pending_requests_for_tunnel(tunnel_id)
            print(f"🧹 Cleaned up tunnel: {tunnel_id}")
        else:
            # A newer socket owns the name, but requests already sent over THIS socket can
            # never be answered (its client was told to close). Fail them now instead of
            # leaving visitors hanging until the gateway timeout.
            failed = fail_pending_requests_for_tunnel(
                tunnel_id, reason="tunnel_replaced", websocket=websocket
            )
            print(
                f"🧹 Skipped cleanup for {tunnel_id} — a newer socket owns the name "
                f"(failed {failed} in-flight request(s) from the replaced socket)"
            )
        tunnel_session_meta.pop(id(websocket), None)


def _provider_device_for_tunnel(tunnel_id: str) -> str | None:
    ws = active_tunnels.get(tunnel_id)
    if ws is None:
        return None
    dev = (tunnel_session_meta.get(id(ws), {}).get("device_id") or "").strip()
    if dev and dev != "-":
        return dev
    return None


def _tunnel_browser_shell_html(
    tunnel_id: str,
    tunnel_path: str,
    request_host: str,
    session_id: str,
    *,
    tunnel_prefix: str | None = None,
) -> str:
    norm_host = normalize_host(request_host)
    is_custom_domain = bool(norm_host and norm_host not in PRIMARY_DOMAINS)
    if tunnel_prefix is None:
        tunnel_prefix = "/" if is_custom_domain else f"/t/{tunnel_id}"
    bootstrap_url = f"https://{request_host}/t/{tunnel_id}/webrtc-bootstrap?session={session_id}"
    protocol_url = f"https://{request_host}/static/tunnel-dc-protocol.js"
    script_url = f"https://{request_host}/static/tunnel-browser-client.js"
    sw_url = f"https://{request_host}/t/{tunnel_id}/egdesk-tunnel-sw.js"
    safe_path = tunnel_path if tunnel_path.startswith("/") else f"/{tunnel_path}"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>EGDesk</title>
  <style>
    html, body {{ height: 100%; margin: 0; background: #fff; }}
    #egdesk-tunnel-progress {{
      position: fixed; top: 0; left: 0; right: 0; height: 3px; z-index: 9999;
      background: rgba(61,139,253,.2); overflow: hidden;
      transition: opacity .2s ease;
    }}
    #egdesk-tunnel-progress.egdesk-progress--done {{ opacity: 0; pointer-events: none; }}
    #egdesk-tunnel-progress span {{
      display: block; height: 100%; width: 35%; background: #3d8bfd;
      animation: egdesk-progress 1.1s ease-in-out infinite;
    }}
    @keyframes egdesk-progress {{
      0% {{ transform: translateX(-100%); }}
      100% {{ transform: translateX(320%); }}
    }}
    #egdesk-tunnel-error {{
      display: none; position: fixed; top: 12px; left: 50%; transform: translateX(-50%);
      max-width: 28rem; padding: .65rem 1rem; font: 14px/1.4 system-ui, sans-serif;
      background: #1a1f28; color: #f4f6f9; border-radius: 8px; box-shadow: 0 8px 24px rgba(0,0,0,.2);
      z-index: 10000;
    }}
    #egdesk-tunnel-error a {{ color: #7eb6ff; }}
    #egdesk-tunnel-content iframe {{ width: 100%; height: 100vh; border: 0; display: block; }}
  </style>
</head>
<body>
  <div id="egdesk-tunnel-root"
    data-tunnel-id="{tunnel_id}"
    data-tunnel-path="{safe_path}"
    data-bootstrap-url="{bootstrap_url}"
    data-sw-url="{sw_url}"
    data-tunnel-prefix="{tunnel_prefix}"
    data-dual-dc="0"></div>
  <div id="egdesk-tunnel-progress" aria-hidden="true"><span></span></div>
  <div id="egdesk-tunnel-error" role="alert"></div>
  <div id="egdesk-tunnel-content"></div>
  <script src="{protocol_url}" defer></script>
  <script src="{script_url}" defer></script>
</body>
</html>"""


def _should_offer_webrtc_browser_shell(tunnel_id: str, path: str, request: Request) -> bool:
    if request.query_params.get("egdesk_transport") == "legacy":
        return False
    if request.method != "GET":
        return False
    accept = (request.headers.get("accept") or "").lower()
    if "text/html" not in accept and "*/*" not in accept:
        return False
    dest = (request.headers.get("sec-fetch-dest") or "").lower()
    if dest and dest not in ("document", "iframe"):
        return False
    p = (path or "").strip().lower()
    if p.startswith("visitor-auth") or p.startswith("bizinfo/"):
        return False
    if p == "webrtc-bootstrap" or p.startswith("webrtc-bootstrap/"):
        return False
    return True


@app.get("/static/tunnel-dc-protocol.js")
async def tunnel_dc_protocol_js():
    return _tunnel_static_js_response("tunnel-dc-protocol.js")


@app.get("/t/{tunnel_id}/egdesk-tunnel-sw.js")
async def tunnel_service_worker_js(tunnel_id: str):
    return _tunnel_static_js_response(
        "tunnel-sw.js",
        service_worker_allowed=f"/t/{tunnel_id}/",
    )


@app.get("/static/tunnel-browser-client.js")
async def tunnel_browser_client_js():
    return _tunnel_static_js_response("tunnel-browser-client.js")


@app.get("/t/{tunnel_id}/webrtc-bootstrap")
async def tunnel_webrtc_bootstrap(tunnel_id: str, request: Request, session: str | None = None):
    if tunnel_id not in active_tunnels:
        return JSONResponse(
            status_code=503,
            content={"error": "provider_offline", "message": "Tunnel provider is not connected"},
        )
    provider_device = _provider_device_for_tunnel(tunnel_id)
    if not provider_device:
        return JSONResponse(
            status_code=503,
            content={"error": "provider_unknown", "message": "Provider device id unavailable"},
        )
    sess = None
    force_fresh = (request.query_params.get("fresh") or "").strip() in ("1", "true", "yes")
    session_key = None if force_fresh else (session or request.cookies.get(f"egdesk_visitor_{tunnel_id}"))
    if session_key and session_key in visitor_sessions:
        sess = visitor_sessions[session_key]
        if sess.tunnel_id != tunnel_id:
            sess = None
    if sess is None:
        sess = create_visitor_session(tunnel_id)
    raw_path = request.query_params.get("path") or "/"
    host = request.headers.get("host", "tunneling-service.onrender.com")
    ice_servers = await resolve_ice_servers_public()
    payload = build_bootstrap_payload(
        tunnel_id=tunnel_id,
        session=sess,
        provider_device_id=provider_device,
        request_host=host,
        tunnel_path=raw_path,
        ice_servers=ice_servers,
    )
    response = JSONResponse(content=payload)
    norm_host = normalize_host(host)
    is_custom_domain = bool(norm_host and norm_host not in PRIMARY_DOMAINS)
    response.set_cookie(
        key=f"egdesk_visitor_{tunnel_id}",
        value=sess.session_id,
        httponly=True,
        secure=True,
        samesite="lax",
        max_age=3600,
        path="/" if is_custom_domain else f"/t/{tunnel_id}",
    )
    return response


@app.websocket("/tunnel/visitor/signal")
async def tunnel_visitor_signal(websocket: WebSocket, tunnel_id: str, session: str):
    await websocket.accept()
    sess = visitor_sessions.get(session)
    if sess is None or sess.tunnel_id != tunnel_id:
        await _ws_send_json(
            websocket,
            {"type": "relay_error", "code": "session_expired", "message": "Invalid visitor session"},
        )
        await websocket.close(code=1008)
        return
    if tunnel_id not in active_tunnels:
        await _ws_send_json(
            websocket,
            {"type": "relay_error", "code": "provider_offline", "message": "Provider offline"},
        )
        await websocket.close(code=1013)
        return
    provider_device = _provider_device_for_tunnel(tunnel_id)
    if not provider_device:
        await websocket.close(code=1011)
        return

    bind_visitor_websocket(session, websocket)
    provider_ws = active_tunnels.get(tunnel_id)
    print(
        f"🌐 Visitor signal WS tunnel={tunnel_id} session={session} peer={sess.visitor_peer}"
    )

    async def _visitor_signal_heartbeat() -> None:
        try:
            while True:
                await asyncio.sleep(VISITOR_SIGNAL_PING_SECONDS)
                if websocket.client_state != WebSocketState.CONNECTED:
                    break
                sent = await _ws_send_json(
                    websocket,
                    {"type": "ping", "timestamp": datetime.now().isoformat()},
                )
                if not sent:
                    break
        except asyncio.CancelledError:
            pass

    heartbeat_task = asyncio.create_task(_visitor_signal_heartbeat())
    try:
        while True:
            try:
                data = await websocket.receive_json()
            except WebSocketDisconnect:
                break
            if is_visitor_keepalive_message(data):
                if data.get("type") == "ping":
                    await _ws_send_json(
                        websocket,
                        {"type": "pong", "timestamp": data.get("timestamp") or datetime.now().isoformat()},
                    )
                continue
            if not isinstance(data, dict) or data.get("type") != "webrtc_signal":
                continue
            signal = parse_webrtc_signal_payload(data)
            if not signal:
                continue
            provider_ws = active_tunnels.get(tunnel_id)
            if provider_ws is None or provider_ws.client_state != WebSocketState.CONNECTED:
                await _ws_send_json(
                    websocket,
                    {"type": "relay_error", "code": "provider_offline", "message": "Provider offline"},
                )
                continue

            async def _send_provider(payload: dict) -> bool:
                return await _ws_send_json(provider_ws, payload)

            await relay_visitor_signal_to_provider(
                tunnel_id,
                signal,
                provider_device,
                sess.visitor_peer,
                _send_provider,
            )
    finally:
        heartbeat_task.cancel()
        drop_visitor_websocket(websocket)


@app.get("/t/{tunnel_id}/ping")
async def ping_server(tunnel_id: str, request: Request):
    """Health check endpoint - verifies if server is online and accessible"""
    
    print(f"🏓 Ping request for tunnel: {tunnel_id}")
    print(f"📊 Active tunnels: {list(active_tunnels.keys())}")
    
    # Extract Authorization header for authentication
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        return JSONResponse(
            status_code=401,
            content={
                "error": "Unauthorized",
                "message": "Missing or invalid Authorization header"
            }
        )
    
    # Verify token (basic check, not full permission validation for health check)
    access_token = auth_header.replace("Bearer ", "")
    try:
        user_response = supabase.auth.get_user(access_token)
        if not user_response or not user_response.user:
            return JSONResponse(
                status_code=401,
                content={
                    "error": "Unauthorized",
                    "message": "Invalid or expired access token"
                }
            )
    except Exception as e:
        return JSONResponse(
            status_code=401,
            content={
                "error": "Authentication failed",
                "message": str(e)
            }
        )
    
    # Check if tunnel exists and is connected
    if tunnel_id not in active_tunnels:
        print(f"❌ Tunnel '{tunnel_id}' not found in active tunnels")
        return JSONResponse(
            status_code=503,
            content={
                "online": False,
                "error": "Server offline or not connected",
            }
        )
    
    # Server is online
    print(f"✅ Tunnel '{tunnel_id}' is online")
    from datetime import datetime as dt
    return JSONResponse(
        status_code=200,
        content={
            "online": True,
            "server_key": tunnel_id,
            "timestamp": dt.utcnow().isoformat()
        }
    )

@app.post("/t/{tunnel_id}/auth")
async def authenticate_session(tunnel_id: str, request: Request, response: Response):
    """
    Create an authenticated session for iframe access.
    Client calls this endpoint with Bearer token, receives a secure session cookie.
    """
    # Extract Authorization header
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        return JSONResponse(
            status_code=401,
            content={
                "error": "Unauthorized",
                "message": "Missing Authorization header"
            }
        )

    # Extract token
    access_token = auth_header.replace("Bearer ", "")

    try:
        # Verify token with Supabase Auth
        user_response = supabase.auth.get_user(access_token)

        if not user_response or not user_response.user:
            return JSONResponse(
                status_code=401,
                content={
                    "error": "Unauthorized",
                    "message": "Invalid or expired access token"
                }
            )

        user = user_response.user
        user_email = user.email
        user_id = user.id

        print(f"🔐 Creating session for user: {user_email}")

        # Get server info by tunnel_id
        server = supabase.table("mcp_servers").select("*").eq("server_key", tunnel_id).single().execute()

        if not server.data:
            return JSONResponse(
                status_code=404,
                content={
                    "error": "Server not found",
                    "message": f"Server '{tunnel_id}' does not exist"
                }
            )

        server_id = server.data["id"]

        # Owners always have access (same rule as session_exchange)
        is_owner = str(server.data.get("owner_user_id")) == str(user_id)
        if is_owner:
            permission_id = f"owner-{user_id}"
        else:
            # Check if user has permission to access this server
            permission = supabase.table("mcp_server_permissions").select("*").eq("server_id", server_id).eq("allowed_email", user_email).single().execute()

            if not permission.data:
                return JSONResponse(
                    status_code=403,
                    content={
                        "error": "Forbidden",
                        "message": f"User '{user_email}' does not have permission to access this server."
                    }
                )

            # Check permission status
            perm_status = permission.data.get("status")
            if perm_status != "active" and perm_status != "pending":
                return JSONResponse(
                    status_code=403,
                    content={
                        "error": "Forbidden",
                        "message": "Your access to this server has been revoked or expired"
                    }
                )
            permission_id = permission.data["id"]

        # Create session token
        session_token = secrets.token_urlsafe(32)
        session_data = {
            "user_id": user_id,
            "user_email": user_email,
            "tunnel_id": tunnel_id,
            "server_id": server_id,
            "permission_id": permission_id,
            "created_at": datetime.utcnow().isoformat(),
            "expires_at": (datetime.utcnow() + timedelta(hours=24)).isoformat()
        }

        # Store session
        iframe_sessions[session_token] = session_data

        print(f"✅ Session created for {user_email} on tunnel {tunnel_id}")

        # Create response with session cookie
        # For cross-origin iframes, we MUST use SameSite=None + Secure=True
        # This means the website MUST be served over HTTPS (works on Vercel, not on http://localhost)
        json_response = JSONResponse(
            status_code=200,
            content={
                "success": True,
                "message": "Session created successfully",
                "expires_in": 86400
            }
        )

        # Set secure HTTP-only cookie on the response we're returning
        json_response.set_cookie(
            key=f"egdesk_session_{tunnel_id}",
            value=session_token,
            httponly=True,
            secure=True,  # Required for SameSite=None (HTTPS only)
            samesite="none",  # Required for cross-origin iframes
            max_age=86400,  # 24 hours
            path=f"/t/{tunnel_id}/"  # Scoped to this tunnel
        )

        return json_response

    except Exception as e:
        print(f"❌ Authentication error: {e}")
        return JSONResponse(
            status_code=500,
            content={
                "error": "Authentication failed",
                "message": str(e)
            }
        )

@app.post("/t/{tunnel_id}/auth/session-exchange")
async def session_exchange(tunnel_id: str, request: Request):
    """
    Exchange a Supabase access token for a tunnel session token.
    Used by egdesk.cloud/auth/tunnel-login to create a session that can be
    passed back to a custom domain via redirect.
    """
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        return JSONResponse(status_code=401, content={"error": "Missing Bearer token"})

    access_token = auth_header.replace("Bearer ", "")

    try:
        # Verify token with Supabase
        user_response = supabase.auth.get_user(access_token)
        if not user_response or not user_response.user:
            return JSONResponse(status_code=401, content={"error": "Invalid or expired token"})

        user = user_response.user
        user_email = user.email
        user_id = user.id

        # Get server info
        rows = lookup_mcp_server_by_key_or_name(supabase, tunnel_id, "*")
        if not rows:
            return JSONResponse(status_code=404, content={"error": "Server not found"})

        server_data = rows[0]
        server_id = server_data["id"]

        # Check if user is the owner (owners always have access)
        is_owner = str(server_data.get("owner_user_id")) == str(user_id)

        if not is_owner:
            # Check permissions
            permission = supabase.table("mcp_server_permissions").select("*").eq(
                "server_id", server_id
            ).eq("allowed_email", user_email).execute()

            if not permission.data:
                return JSONResponse(status_code=403, content={
                    "error": "Forbidden",
                    "message": f"User '{user_email}' does not have permission to access this server."
                })

            perm_status = permission.data[0].get("status")
            if perm_status not in ("active", "pending"):
                return JSONResponse(status_code=403, content={
                    "error": "Forbidden",
                    "message": "Your access has been revoked or expired."
                })
            permission_id = permission.data[0]["id"]
        else:
            permission_id = f"owner-{user_id}"

        # Create session
        session_token = secrets.token_urlsafe(32)
        session_data = {
            "user_id": str(user_id),
            "user_email": user_email,
            "tunnel_id": tunnel_id,
            "server_id": server_id,
            "permission_id": permission_id,
            "created_at": datetime.utcnow().isoformat(),
            "expires_at": (datetime.utcnow() + timedelta(hours=24)).isoformat(),
        }
        iframe_sessions[session_token] = session_data

        print(f"✅ Session exchange: {user_email} → tunnel {tunnel_id}")
        return JSONResponse(content={
            "success": True,
            "session_token": session_token,
            "expires_in": 86400,
        })

    except Exception as e:
        print(f"❌ Session exchange error: {e}")
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.put("/t/{tunnel_id}/access-mode")
async def set_tunnel_access_mode(tunnel_id: str, request: Request):
    """
    Set public/private access mode for a tunnel.
    Only the tunnel owner (verified via Supabase Bearer token) can change this.
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": "Invalid JSON body"})

    public_access = bool(body.get("public", False))
    project_name = body.get("project")  # Optional: per-project access mode

    # Verify the requester is the tunnel owner
    rows = lookup_mcp_server_by_key_or_name(supabase, tunnel_id, "*")
    if not rows:
        return JSONResponse(status_code=404, content={"error": "Tunnel not found"})

    server_data = rows[0]
    is_owner, err = verify_ownership(request, server_data)
    if not is_owner:
        return JSONResponse(status_code=403, content={"error": err or "Forbidden"})

    # Update description JSON in Supabase
    try:
        desc_json = {}
        try:
            desc_json = json.loads(server_data.get("description", "{}") or "{}")
        except Exception:
            pass

        if project_name:
            # Per-project access mode
            project_access = desc_json.get("project_access") or {}
            project_access[project_name] = public_access
            desc_json["project_access"] = project_access
        else:
            # Tunnel-wide default
            desc_json["public_access"] = public_access

        supabase.table("mcp_servers").update({
            "description": json.dumps(desc_json)
        }).eq("id", server_data["id"]).execute()
    except Exception as e:
        print(f"❌ Failed to update access mode in Supabase: {e}")
        return JSONResponse(status_code=500, content={"error": "Failed to persist access mode"})

    # Update in-memory flags (effective immediately for connected tunnels)
    if not isinstance(tunnel_public_flags.get(tunnel_id), dict):
        tunnel_public_flags[tunnel_id] = {"__default__": False}
    if project_name:
        tunnel_public_flags[tunnel_id][project_name] = public_access
    else:
        tunnel_public_flags[tunnel_id]["__default__"] = public_access

    target = f"project '{project_name}'" if project_name else "tunnel default"
    mode = "public" if public_access else "private"
    print(f"🔧 Tunnel {tunnel_id} {target} access mode set to {mode}")
    invalidate_tunnel_description(tunnel_id)

    return JSONResponse(content={
        "success": True, "tunnel_id": tunnel_id, "public": public_access,
        **({"project": project_name} if project_name else {}),
    })


@app.put("/t/{tunnel_id}/domain-mapping")
async def set_tunnel_domain_mapping(tunnel_id: str, request: Request):
    """
    Sync domain -> project mappings for a tunnel.
    Used by the Electron app to ensure the remote router knows which project
    a custom domain belongs to for access control.
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": "Invalid JSON body"})

    domain = body.get("domain")
    project_name = body.get("project") # Can be None to clear mapping

    if not domain:
        return JSONResponse(status_code=400, content={"error": "domain is required"})

    # Verify ownership
    rows = lookup_mcp_server_by_key_or_name(supabase, tunnel_id, "*")
    if not rows:
        return JSONResponse(status_code=404, content={"error": "Tunnel not found"})

    server_data = rows[0]
    is_owner, err = verify_ownership(request, server_data)
    if not is_owner:
        return JSONResponse(status_code=403, content={"error": err or "Forbidden"})

    body_device = str(body.get("device_id") or body.get("owner_device_id") or "").strip() or None
    device_ok, device_err = _verify_row_owner_device(server_data, body_device)
    if not device_ok:
        return JSONResponse(status_code=403, content={"error": device_err or "Forbidden"})

    try:
        desc_json = parse_description_json(server_data.get("description"))
        domain_project_map = desc_json.get("domain_project_map") or {}
        
        # We update both the bare domain and the www variant
        variants = [domain.lower()]
        if domain.startswith("www."):
            variants.append(domain[4:].lower())
        else:
            variants.append(f"www.{domain}".lower())

        for v in variants:
            if project_name:
                domain_project_map[v] = project_name
            else:
                domain_project_map.pop(v, None)

        desc_json["domain_project_map"] = domain_project_map
        desc_json["domain_project_map_updated_at"] = datetime.utcnow().isoformat()

        device_id = body.get("device_id")
        device_label = body.get("device_label")
        domain_device_map = desc_json.get("domain_device_map") or {}
        if not isinstance(domain_device_map, dict):
            domain_device_map = {}
        if project_name and device_id:
            holder = {
                "deviceId": str(device_id).strip(),
                "label": str(device_label).strip() if device_label else None,
                "updatedAt": datetime.utcnow().isoformat(),
            }
            for v in variants:
                domain_device_map[v] = holder
            desc_json["domain_device_map"] = domain_device_map
            desc_json["domain_device_map_updated_at"] = datetime.utcnow().isoformat()
        elif not project_name:
            for v in variants:
                domain_device_map.pop(v, None)
            desc_json["domain_device_map"] = domain_device_map
            desc_json["domain_device_map_updated_at"] = datetime.utcnow().isoformat()

        supabase.table("mcp_servers").update({
            "description": json.dumps(desc_json)
        }).eq("id", server_data["id"]).execute()
        
        # Clear cache so next request sees the new mapping
        for v in variants:
            clear_domain_route_cache(v)
        invalidate_tunnel_description(tunnel_id)

        print(f"🌐 Updated domain mapping for {tunnel_id}: {domain} -> {project_name}")
        return {"success": True, "domain": domain, "project": project_name}
    except Exception as e:
        print(f"❌ Failed to update domain mapping in Supabase: {e}")
        return JSONResponse(status_code=500, content={"error": "Failed to persist domain mapping"})


@app.api_route(
    "/t/{tunnel_id}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"],
)
async def tunnel_request_trailing_slash_redirect(tunnel_id: str, request: Request):
    """`/t/{id}` without a trailing slash does not match `{path:path}` — redirect to tunnel root."""
    from fastapi.responses import RedirectResponse

    qs = request.url.query
    target = f"/t/{tunnel_id}/" + (f"?{qs}" if qs else "")
    return RedirectResponse(url=target, status_code=308)


@app.api_route("/t/{tunnel_id}/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
async def tunnel_request(tunnel_id: str, path: str, request: Request):
    """Public endpoint - forwards requests through tunnel with OAuth authentication.

    Thin wrapper with no extra params, so nothing here is attacker-controllable via
    query string. Direct /t/{tunnel_id}/... links have no custom-domain context, so
    project resolution falls back to path-extraction inside _handle_tunnel_request.
    """
    if is_hosted_site_path(path) and await hosting_blocked_state(
        supabase, tunnel_id, served=tunnel_id in active_tunnels
    ):
        return site_paused_response(request)
    return await _handle_tunnel_request(tunnel_id, path, request)


async def _handle_tunnel_request(
    tunnel_id: str,
    path: str,
    request: Request,
    project_override: str | None = None,
):
    """
    Shared implementation for tunnel_request and custom-domain routing.

    project_override lets route_custom_domain_request supply the project name it
    already resolved from domain_project_map, since custom-domain paths never carry
    a "/p/{project}/" prefix and extract_project_from_path() alone can't find it.
    This parameter must never be reachable from the public /t/{tunnel_id}/{path}
    route directly (see tunnel_request above) — only from trusted internal callers.
    """
    if path and "mobile/" in path:
        path = normalize_mobile_ingest_tunnel_path(path)

    # Handle CORS preflight
    if request.method == "OPTIONS":
        return Response(
            status_code=200,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, PATCH, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type, Accept, Authorization, X-Api-Key, X-EGDesk-Project-Id, X-EGDesk-Env",
            }
        )

    # ============================================
    # Session token from redirect callback
    # When egdesk.cloud redirects back with ?__egdesk_session=<token>,
    # validate the session, set a cookie on this tunnel path, and redirect to clean URL.
    # ============================================
    session_param = request.query_params.get("__egdesk_session")
    if session_param and session_param in iframe_sessions:
        session_data = iframe_sessions[session_param]
        if session_data.get("tunnel_id") == tunnel_id:
            from urllib.parse import urlencode
            from fastapi.responses import RedirectResponse
            raw_host = request.headers.get("host", "tunneling-service.onrender.com")
            clean_path = f"/t/{tunnel_id}/{path}" if path else f"/t/{tunnel_id}/"
            other_params = {k: v for k, v in request.query_params.items() if k != "__egdesk_session"}
            qs = f"?{urlencode(other_params)}" if other_params else ""
            clean_url = f"https://{raw_host}{clean_path}{qs}"

            response = RedirectResponse(url=clean_url, status_code=302)
            response.set_cookie(
                key=f"egdesk_session_{tunnel_id}",
                value=session_param,
                httponly=True,
                secure=True,
                samesite="lax",
                max_age=86400,
                path=f"/t/{tunnel_id}",
            )
            print(f"🍪 Tunnel path session set for /t/{tunnel_id}")
            return response

    # ============================================
    # Visitor Google OAuth
    # - BYO: GET /visitor-auth/callback?code&state → forward to desktop (below)
    # - Platform: /visitor-auth/callback/{pendingId} + tools → gateway (Supabase)
    # ============================================
    if should_forward_byo_callback_to_desktop(path, request):
        log_visitor_callback_path_only("/visitor-auth/callback", tunnel_id, request.method)
        if not await wait_for_tunnel(tunnel_id, active_tunnels):
            return byo_tunnel_offline_response(request)
        # Fall through to WebSocket forward (do not call handle_visitor_auth_http).
    elif visitor_auth_handled_on_gateway(path, request):
        if path.startswith("visitor-auth/callback"):
            log_visitor_callback_path_only(f"/{path}", tunnel_id, request.method)
        else:
            print(f"🔐 Visitor auth gateway: {request.method} /{path} for tunnel {tunnel_id}")
        return await handle_visitor_auth_http(tunnel_id, path, request, supabase)

    # ============================================
    # Browser WebRTC shell (visitor ↔ provider DC; gateway signals only)
    # ============================================
    if _should_offer_webrtc_browser_shell(tunnel_id, path, request) and tunnel_id in active_tunnels:
        from fastapi.responses import HTMLResponse

        sess = create_visitor_session(tunnel_id)
        host = request.headers.get("host", "tunneling-service.onrender.com")
        rel_path = "/" + path if path else "/"
        if request.url.query and request.query_params.get("egdesk_transport") != "legacy":
            rel_path += "?" + str(request.url.query)
        shell_host = normalize_host(host) or host
        is_custom_shell = shell_host not in PRIMARY_DOMAINS
        shell_prefix = "/" if is_custom_shell else f"/t/{tunnel_id}"
        html = _tunnel_browser_shell_html(
            tunnel_id,
            rel_path,
            host,
            sess.session_id,
            tunnel_prefix=shell_prefix,
        )
        response = HTMLResponse(content=html, status_code=200)
        response.set_cookie(
            key=f"egdesk_visitor_{tunnel_id}",
            value=sess.session_id,
            httponly=True,
            secure=True,
            samesite="lax",
            max_age=3600,
            path="/" if is_custom_shell else f"/t/{tunnel_id}",
        )
        print(f"🌐 WebRTC browser shell tunnel={tunnel_id} path=/{path} session={sess.session_id}")
        return response

    # ============================================
    # Bizinfo (기업마당) — handled on this gateway, not forwarded to EGDesk.
    # 사용신청 시스템URL is this host; crtfcKey lives in BIZINFO_CRTFC_KEY.
    # EGDesk apps still send X-Api-Key for the tunnel. Keys never on desktop.
    # ============================================
    if path == "bizinfo/tools" or path.startswith("bizinfo/tools/"):
        authorized, auth_err = verify_tunnel_public_data_api_key(
            supabase, tunnel_id, request.headers.get("X-Api-Key"), service_label="Bizinfo"
        )
        if not authorized:
            return JSONResponse(status_code=auth_err["status_code"], content=auth_err["content"])

        body = None
        if request.method == "POST":
            try:
                raw = await request.body()
                body = json.loads(raw.decode() or "{}") if raw else {}
            except Exception:
                body = {}
        print(f"🏢 Bizinfo gateway: {request.method} /{path} for tunnel {tunnel_id}")
        return await handle_bizinfo_http(request.method, path[len("bizinfo/"):], body)

    # ============================================
    # Bizverify (국세청) — handled on this gateway, not forwarded to EGDesk.
    # DATA_GO_KR_API_KEY lives on Render only.
    # ============================================
    if path == "bizverify/tools" or path.startswith("bizverify/tools/"):
        authorized, auth_err = verify_tunnel_public_data_api_key(
            supabase, tunnel_id, request.headers.get("X-Api-Key"), service_label="Bizverify"
        )
        if not authorized:
            return JSONResponse(status_code=auth_err["status_code"], content=auth_err["content"])

        body = None
        if request.method == "POST":
            try:
                raw = await request.body()
                body = json.loads(raw.decode() or "{}") if raw else {}
            except Exception:
                body = {}
        print(f"🪪 Bizverify gateway: {request.method} /{path} for tunnel {tunnel_id}")
        return await handle_bizverify_http(request.method, path[len("bizverify/"):], body)

    # ============================================
    # NPS (국민연금 가입 사업장) — handled on this gateway, not forwarded to EGDesk.
    # DATA_GO_KR_API_KEY lives on Render only. Dataset 3046071.
    # ============================================
    if path == "nps/tools" or path.startswith("nps/tools/"):
        authorized, auth_err = verify_tunnel_public_data_api_key(
            supabase, tunnel_id, request.headers.get("X-Api-Key"), service_label="NPS"
        )
        if not authorized:
            return JSONResponse(status_code=auth_err["status_code"], content=auth_err["content"])

        body = None
        if request.method == "POST":
            try:
                raw = await request.body()
                body = json.loads(raw.decode() or "{}") if raw else {}
            except Exception:
                body = {}
        print(f"📈 NPS gateway: {request.method} /{path} for tunnel {tunnel_id}")
        return await handle_nps_http(request.method, path[len("nps/"):], body)

    # ============================================
    # KONEPS (나라장터 계약정보) — handled on this gateway, not forwarded to EGDesk.
    # DATA_GO_KR_API_KEY lives on Render only. Dataset 15129427.
    # ============================================
    if path == "koneps/tools" or path.startswith("koneps/tools/"):
        authorized, auth_err = verify_tunnel_public_data_api_key(
            supabase, tunnel_id, request.headers.get("X-Api-Key"), service_label="KONEPS"
        )
        if not authorized:
            return JSONResponse(status_code=auth_err["status_code"], content=auth_err["content"])

        body = None
        if request.method == "POST":
            try:
                raw = await request.body()
                body = json.loads(raw.decode() or "{}") if raw else {}
            except Exception:
                body = {}
        print(f"🏛️ KONEPS gateway: {request.method} /{path} for tunnel {tunnel_id}")
        return await handle_koneps_http(request.method, path[len("koneps/"):], body)

    # ============================================
    # BidNotice (나라장터 입찰공고) — handled on this gateway, not forwarded to EGDesk.
    # DATA_GO_KR_API_KEY lives on Render only. Dataset 15129394.
    # ============================================
    if path == "bidnotice/tools" or path.startswith("bidnotice/tools/"):
        authorized, auth_err = verify_tunnel_public_data_api_key(
            supabase, tunnel_id, request.headers.get("X-Api-Key"), service_label="BidNotice"
        )
        if not authorized:
            return JSONResponse(status_code=auth_err["status_code"], content=auth_err["content"])

        body = None
        if request.method == "POST":
            try:
                raw = await request.body()
                body = json.loads(raw.decode() or "{}") if raw else {}
            except Exception:
                body = {}
        print(f"📢 BidNotice gateway: {request.method} /{path} for tunnel {tunnel_id}")
        return await handle_bidnotice_http(request.method, path[len("bidnotice/"):], body)

    # ============================================
    # K-Startup (창업진흥원 지원사업 공고) — handled on this gateway. Dataset 15125364.
    # ============================================
    if path == "kstartup/tools" or path.startswith("kstartup/tools/"):
        authorized, auth_err = verify_tunnel_public_data_api_key(
            supabase, tunnel_id, request.headers.get("X-Api-Key"), service_label="K-Startup"
        )
        if not authorized:
            return JSONResponse(status_code=auth_err["status_code"], content=auth_err["content"])

        body = None
        if request.method == "POST":
            try:
                raw = await request.body()
                body = json.loads(raw.decode() or "{}") if raw else {}
            except Exception:
                body = {}
        print(f"🚀 K-Startup gateway: {request.method} /{path} for tunnel {tunnel_id}")
        return await handle_kstartup_http(request.method, path[len("kstartup/"):], body)

    # ============================================
    # Public notices (D2B, 나라장터 extras, public corporations, ministry grants) — handled on this gateway.
    # ============================================
    if path == "notices/tools" or path.startswith("notices/tools/"):
        authorized, auth_err = verify_tunnel_public_data_api_key(
            supabase, tunnel_id, request.headers.get("X-Api-Key"), service_label="Notices"
        )
        if not authorized:
            return JSONResponse(status_code=auth_err["status_code"], content=auth_err["content"])

        body = None
        if request.method == "POST":
            try:
                raw = await request.body()
                body = json.loads(raw.decode() or "{}") if raw else {}
            except Exception:
                body = {}
        print(f"📑 Notices gateway: {request.method} /{path} for tunnel {tunnel_id}")
        return await handle_notices_http(request.method, path[len("notices/"):], body)

    # ============================================
    # DART (금융감독원 전자공시) — handled on this gateway. OPENDART_API_KEY lives on Render only.
    # ============================================
    if path == "dart/tools" or path.startswith("dart/tools/"):
        authorized, auth_err = verify_tunnel_public_data_api_key(
            supabase, tunnel_id, request.headers.get("X-Api-Key"), service_label="DART"
        )
        if not authorized:
            return JSONResponse(status_code=auth_err["status_code"], content=auth_err["content"])

        body = None
        if request.method == "POST":
            try:
                raw = await request.body()
                body = json.loads(raw.decode() or "{}") if raw else {}
            except Exception:
                body = {}
        print(f"📈 DART gateway: {request.method} /{path} for tunnel {tunnel_id}")
        return await handle_dart_http(request.method, path[len("dart/"):], body)

    # ============================================
    # SMPP (기술개발제품 인증현황) — handled on this gateway. Dataset 3033913.
    # ============================================
    if path == "smpp/tools" or path.startswith("smpp/tools/"):
        authorized, auth_err = verify_tunnel_public_data_api_key(
            supabase, tunnel_id, request.headers.get("X-Api-Key"), service_label="SMPP"
        )
        if not authorized:
            return JSONResponse(status_code=auth_err["status_code"], content=auth_err["content"])

        body = None
        if request.method == "POST":
            try:
                raw = await request.body()
                body = json.loads(raw.decode() or "{}") if raw else {}
            except Exception:
                body = {}
        print(f"📋 SMPP gateway: {request.method} /{path} for tunnel {tunnel_id}")
        return await handle_smpp_http(request.method, path[len("smpp/"):], body)

    # Check if tunnel exists locally
    if not await wait_for_tunnel(tunnel_id, active_tunnels):
        print(f"❌ Tunnel '{tunnel_id}' not found locally. Active local tunnels: {list(active_tunnels.keys())}")
        host = normalize_host(request.headers.get("host"))
        return tunnel_offline_response(
            request,
            tunnel_id=tunnel_id,
            host=host if host and host not in PRIMARY_DOMAINS else None,
        )

    # ============================================
    # Public access check — per-project or tunnel-wide
    # ============================================
    request_project = project_override or extract_project_from_path(path)
    is_public_tunnel = is_project_public(tunnel_id, request_project)

    # ============================================
    # Public pass-through paths (no auth required)
    # ============================================
    PUBLIC_PATHS = {
        "kakao/skill",
        "webhook/start",
        "bizinfo/tools",
        "bizinfo/tools/call",
        "bizverify/tools",
        "bizverify/tools/call",
        "nps/tools",
        "nps/tools/call",
        "koneps/tools",
        "koneps/tools/call",
        "bidnotice/tools",
        "bidnotice/tools/call",
        "kstartup/tools",
        "kstartup/tools/call",
        "notices/tools",
        "notices/tools/call",
        "dart/tools",
        "dart/tools/call",
        "smpp/tools",
        "smpp/tools/call",
    }
    # Google redirects the browser here after visitor login. This must stay
    # unauthenticated — otherwise the gateway sends users to egdesk.cloud/auth/tunnel-login.
    is_visitor_oauth_callback = (
        path == "visitor-auth/callback" or path.startswith("visitor-auth/callback/")
    )
    skip_tunnel_auth = (
        path in PUBLIC_PATHS
        or is_visitor_oauth_callback
        or is_mobile_device_signed_ingest_path(path)
    )
    if is_public_tunnel:
        target = f"project '{request_project}'" if request_project else "tunnel"
        print(f"🌍 Public {target}: {tunnel_id} — skipping auth")
        session_token = None
    elif not skip_tunnel_auth:
        # ============================================
        # Session Cookie Authentication (for iframes)
        # ============================================
        session_cookie_name = f"egdesk_session_{tunnel_id}"
        session_token = request.cookies.get(session_cookie_name)

        # Debug logging
        print(f"🍪 Looking for cookie: {session_cookie_name}")
        print(f"🍪 All cookies received: {list(request.cookies.keys())}")
        print(f"🍪 Session token found: {bool(session_token)}")
    else:
        print(f"🔓 Public path bypass: /{path} — skipping tunnel auth")
        session_token = None

    if not is_public_tunnel and not skip_tunnel_auth and session_token and session_token in iframe_sessions:
        session_data = iframe_sessions[session_token]

        # Check if session expired
        expires_at = datetime.fromisoformat(session_data["expires_at"])
        if datetime.utcnow() > expires_at:
            # Session expired - remove it
            del iframe_sessions[session_token]
            return JSONResponse(
                status_code=401,
                content={"error": "Session expired", "message": "Please re-authenticate"}
            )

        # Verify session is for this tunnel
        if session_data["tunnel_id"] != tunnel_id:
            return JSONResponse(
                status_code=403,
                content={"error": "Invalid session", "message": "Session not valid for this tunnel"}
            )

        print(f"🍪 Session auth: {session_data['user_email']} → {tunnel_id}")
        # Session is valid - skip OAuth check and proceed to forwarding
        # We'll set user_id and user_email for session tracking later
        user_id = session_data["user_id"]
        user_email = session_data["user_email"]
        server_id = session_data["server_id"]
        permission_id = session_data["permission_id"]

        # Owner sessions use a synthetic permission_id (see session_exchange) — skip DB tracking.
        track_connection_session(
            server_id=server_id,
            user_id=user_id,
            permission_id=permission_id,
            session_token=session_token,
        )

        # Skip to request forwarding (jump past OAuth/API key checks)
        pass  # Continue to request forwarding below

    # ============================================
    # API Key Authentication (Apps Script / service accounts)
    # ============================================
    elif not is_public_tunnel and not skip_tunnel_auth and (api_key_header := request.headers.get("X-Api-Key")):
        # Query Supabase for the key stored in the description JSON
        try:
            # Find server by server_key OR name (slug) to be resilient
            rows = lookup_mcp_server_by_key_or_name(supabase, tunnel_id, "description")
            stored_key = None
            if rows:
                try:
                    desc_json = json.loads(rows[0].get("description", "{}"))
                    stored_key = desc_json.get("api_key")
                except Exception:
                    pass
            
            if not constant_time_equals(stored_key, api_key_header):
                return JSONResponse(
                    status_code=401,
                    content={"error": "Unauthorized", "message": "Invalid API key"}
                )
            print(f"🔑 API key auth granted via Supabase for tunnel: {tunnel_id}")
        except Exception as e:
            print(f"⚠️ API key check failed: {e}")
            return JSONResponse(status_code=500, content={"error": "Authentication check failed"})
    elif not is_public_tunnel and not skip_tunnel_auth:
        # ============================================
        # OAuth Authentication & Authorization
        # ============================================

        # Extract token from Authorization header OR query parameter
        # Query parameter support is for iframe-based access where headers can't be set
        auth_header = request.headers.get("Authorization")
        access_token = None

        if auth_header and auth_header.startswith("Bearer "):
            # Token from header (preferred method)
            access_token = auth_header.replace("Bearer ", "")
        else:
            # Token from query parameter (for iframe embedding)
            access_token = request.query_params.get("token")

        if not access_token:
            # Redirect browser visitors to egdesk.cloud tunnel-login page
            accept_header = request.headers.get("accept", "")
            if "text/html" in accept_header:
                from fastapi.responses import RedirectResponse
                from urllib.parse import quote
                redirect_url = str(request.url)
                login_url = f"https://egdesk.cloud/auth/tunnel-login?redirect={quote(redirect_url)}&tunnel_id={tunnel_id}"
                return RedirectResponse(url=login_url, status_code=302)
            return JSONResponse(
                status_code=401,
                content={
                    "error": "Unauthorized",
                    "message": "Missing Authorization header, X-Api-Key, or token query parameter. Use Supabase OAuth or provide X-Api-Key."
                }
            )

        try:
            # Verify token with Supabase Auth
            user_response = supabase.auth.get_user(access_token)

            if not user_response or not user_response.user:
                return JSONResponse(
                    status_code=401,
                    content={
                        "error": "Unauthorized",
                        "message": "Invalid or expired access token"
                    }
                )

            user = user_response.user
            user_email = user.email
            user_id = user.id

            print(f"🔐 Authenticated user: {user_email}")

            # Get server info by tunnel_id (which is server_key)
            server = supabase.table("mcp_servers").select("*").eq("server_key", tunnel_id).single().execute()

            if not server.data:
                return JSONResponse(
                    status_code=404,
                    content={
                        "error": "Server not found",
                        "message": f"Server '{tunnel_id}' does not exist"
                    }
                )

            server_id = server.data["id"]

            # Owners always have access without an explicit permission row
            is_owner = str(server.data.get("owner_user_id")) == str(user_id)
            if is_owner:
                print(f"✅ Owner OAuth access granted for {user_email} to access {tunnel_id}")
            else:
                # Check if user has permission to access this server
                permission = supabase.table("mcp_server_permissions").select("*").eq("server_id", server_id).eq("allowed_email", user_email).single().execute()

                if not permission.data:
                    return JSONResponse(
                        status_code=403,
                        content={
                            "error": "Forbidden",
                            "message": f"User '{user_email}' does not have permission to access this server. Contact the server owner to request access."
                        }
                    )

                # Check permission status
                perm_status = permission.data.get("status")
                if perm_status == "revoked":
                    return JSONResponse(
                        status_code=403,
                        content={
                            "error": "Forbidden",
                            "message": "Your access to this server has been revoked"
                        }
                    )
                elif perm_status == "expired":
                    return JSONResponse(
                        status_code=403,
                        content={
                            "error": "Forbidden",
                            "message": "Your access to this server has expired"
                        }
                    )

                # Check expiration date
                expires_at = permission.data.get("expires_at")
                if expires_at:
                    expiry = datetime.fromisoformat(expires_at.replace('Z', '+00:00'))
                    if datetime.now(expiry.tzinfo) > expiry:
                        # Auto-expire the permission
                        supabase.table("mcp_server_permissions").update({"status": "expired"}).eq("id", permission.data["id"]).execute()
                        return JSONResponse(
                            status_code=403,
                            content={
                                "error": "Forbidden",
                                "message": "Your access to this server has expired"
                            }
                        )

                # If permission is pending, activate it on first use
                if perm_status == "pending":
                    supabase.table("mcp_server_permissions").update({
                        "status": "active",
                        "activated_at": datetime.utcnow().isoformat(),
                        "user_id": user_id
                    }).eq("id", permission.data["id"]).execute()
                    print(f"✅ Activated permission for {user_email}")

                track_connection_session(
                    server_id=server_id,
                    user_id=user_id,
                    permission_id=permission.data["id"],
                )

            print(f"✅ Authorization granted for {user_email} to access {tunnel_id}")

        except Exception as e:
            print(f"❌ Authentication error: {e}")
            return JSONResponse(
                status_code=401,
                content={
                    "error": "Authentication failed",
                    "message": str(e)
                }
            )
    
    # ============================================
    # Forward Request to Tunnel
    # ============================================

    websocket = active_tunnels[tunnel_id]
    request_id = str(uuid.uuid4())
    t0 = time.time()

    # Read request body
    body = await request.body()
    body_bytes = len(body) if body else 0
    print(
        f"📥 [tunnel-req {request_id}] gateway_received "
        f"method={request.method} path=/{path} body_bytes={body_bytes} "
        f"tunnel={tunnel_id} elapsed_ms={int((time.time() - t0) * 1000)}"
    )

    # Check if this is a coding project route (/p/{project_name}/...)
    full_path = "/" + path
    is_project_route = full_path.startswith("/p/")
    if is_project_route:
        # Extract project name for logging
        path_parts = full_path.split("/")
        if len(path_parts) >= 3:
            project_name = path_parts[2]
            project_path = "/" + "/".join(path_parts[3:]) if len(path_parts) > 3 else "/"
            print(f"🔀 Routing to coding project: {project_name} → {project_path}")

    # Prepare request data to send to client
    # Inject x-forwarded-host with the public tunnel domain so that frameworks
    # like Next.js don't reject the request due to host/origin mismatch.
    # The tunnel client's httpx will override the `host` header to localhost,
    # but x-forwarded-host takes precedence for origin validation checks.
    forwarded_headers = strip_edge_request_headers(dict(request.headers))
    forwarded_headers["x-forwarded-host"] = request.headers.get("host", "tunneling-service.onrender.com")
    if should_forward_byo_callback_to_desktop(path, request):
        forwarded_headers["x-egdesk-visitor-client-ip"] = get_client_ip(request)
    try:
        desc = await get_tunnel_description_async(tunnel_id)
        domain_project_map = desc.get("domain_project_map") or {}
        request_host = request.headers.get(
            "host", "tunneling-service.onrender.com"
        )
        # Per-project canonical only (never tunnel-wide). See inject_canonical_visitor_origin_headers.
        forwarded_headers.update(
            inject_canonical_visitor_origin_headers(
                path=path,
                request_host=request_host,
                domain_project_map=domain_project_map,
                project_override=project_override,
            )
        )
    except Exception as e:
        print(f"⚠️ Could not inject canonical visitor origin headers for {tunnel_id}: {e}")

    raw_request_body = body or b""
    request_content_type = request.headers.get("content-type", "")
    query_params_dict = dict(request.query_params)
    request_meta = {
        "type": "request",
        "request_id": request_id,
        "method": request.method,
        "path": full_path,
        "headers": forwarded_headers,
        "tunnel_id": tunnel_id,  # Include tunnel_id for base path construction
        "gateway_received_at_ms": int(t0 * 1000),
    }
    if query_params_dict:
        request_meta["query_params"] = query_params_dict

    caps = tunnel_capabilities.get(tunnel_id) or set()
    if "sse_by_accept" in caps:
        is_sse = is_stream_request(request.method, path, request.headers)
    else:
        is_sse = legacy_path_is_sse(request.method, path)

    if is_sse:
        print(f"🔵 Detected SSE request: {request.method} {path}")
        # Handle SSE streaming request
        stream_queue = asyncio.Queue()
        streaming_requests[request_id] = stream_queue
        streaming_request_tunnels[request_id] = tunnel_id

        # Send request to desktop first and wait briefly for the first frame so that
        # non-streaming rejections (e.g. 401/403 from a disabled /api/egdesk/user-data/sse
        # route) return their real HTTP status instead of a fake 200 text/event-stream.
        await _send_tunnel_request_frame(
            websocket,
            tunnel_id=tunnel_id,
            request_meta=request_meta,
            raw_body=raw_request_body,
            content_type=request_content_type,
        )
        print(f"📡 SSE stream started: {request_id}")

        first_item = None
        has_first_item = False
        try:
            first_item = await asyncio.wait_for(stream_queue.get(), timeout=2.0)
            has_first_item = True
        except asyncio.TimeoutError:
            pass

        if has_first_item and isinstance(first_item, dict) and "_non_stream_response" in first_item:
            streaming_requests.pop(request_id, None)
            streaming_request_tunnels.pop(request_id, None)
            resp_data = first_item["_non_stream_response"]
            status_code = int(resp_data.get("status_code") or 200)
            resp_headers = {
                k: v
                for k, v in (resp_data.get("headers") or {}).items()
                if k.lower() not in ("content-length", "transfer-encoding", "connection")
            }
            raw_bytes = decode_tunnel_body_bytes(
                resp_data.get("body"),
                resp_data.get("body_encoding"),
                raw_body_bytes=resp_data.get("_raw_body_bytes"),
            )
            return Response(
                content=raw_bytes,
                status_code=status_code,
                headers=resp_headers,
            )

        # Track if client disconnected
        client_disconnected = asyncio.Event()
        
        async def stream_generator():
            try:
                if has_first_item:
                    if first_item is None:
                        print(f"📡 SSE stream ended by server: {request_id}")
                        return
                    if isinstance(first_item, dict) and "body" in first_item:
                        yield first_item["body"]

                # Stream responses as they come (indefinitely until client disconnects)
                while not client_disconnected.is_set():
                    try:
                        # Wait for chunks (with timeout for keepalive)
                        chunk_data = await asyncio.wait_for(stream_queue.get(), timeout=30.0)
                        
                        if chunk_data is None:
                            # End of stream signal from client
                            print(f"📡 SSE stream ended by server: {request_id}")
                            break

                        if isinstance(chunk_data, dict) and "_non_stream_response" in chunk_data:
                            break
                        
                        # Yield the chunk body
                        if "body" in chunk_data:
                            yield chunk_data["body"]
                    
                    except asyncio.TimeoutError:
                        # Send keepalive comment to prevent connection timeout
                        yield ": keepalive\n\n"
                        
            except asyncio.CancelledError:
                # Client disconnected - this is raised when the HTTP connection closes
                print(f"🔌 SSE client disconnected: {request_id}")
                client_disconnected.set()
                
                # Notify tunnel client to stop streaming
                try:
                    await _send_tunnel_sideband_frame(
                        tunnel_id,
                        websocket,
                        {"type": "stream_cancel", "request_id": request_id},
                    )
                except Exception:
                    pass
                    
            except Exception as e:
                print(f"❌ Stream error for {request_id}: {e}")
            finally:
                streaming_requests.pop(request_id, None)
                streaming_request_tunnels.pop(request_id, None)
                print(f"🧹 Cleaned up stream: {request_id}")
        
        return StreamingResponse(
            stream_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "Access-Control-Allow-Origin": "*"
            }
        )
    
    else:
        # Handle regular request/response
        future = asyncio.Future()
        pending_requests[request_id] = future
        pending_request_tunnels[request_id] = tunnel_id
        pending_request_sockets[request_id] = websocket

        try:
            # Send request to client through WebSocket (EGB1 binary/gzip when supported)
            wire_bytes, enc_label = await _send_tunnel_request_frame(
                websocket,
                tunnel_id=tunnel_id,
                request_meta=request_meta,
                raw_body=raw_request_body,
                content_type=request_content_type,
            )
            print(
                f"📤 [tunnel-req {request_id}] gateway_send "
                f"body_bytes={body_bytes} wire_bytes={wire_bytes} encoding={enc_label} "
                f"elapsed_ms={int((time.time() - t0) * 1000)}"
            )
            if TUNNEL_REQUEST_TIMEOUT_ENABLED:
                print(
                    f"⏳ [tunnel-req {request_id}] waiting "
                    f"(timeout {TUNNEL_REQUEST_TIMEOUT_SECONDS}s)"
                )
            else:
                print(f"⏳ [tunnel-req {request_id}] waiting (no gateway timeout)")
            try:
                if TUNNEL_REQUEST_TIMEOUT_ENABLED:
                    response_data = await asyncio.wait_for(
                        future,
                        timeout=TUNNEL_REQUEST_TIMEOUT_SECONDS,
                    )
                else:
                    response_data = await future
            except asyncio.TimeoutError:
                pending_requests.pop(request_id, None)
                pending_request_tunnels.pop(request_id, None)
                pending_request_sockets.pop(request_id, None)
                print(
                    f"⏱️ [tunnel-req {request_id}] gateway_timeout "
                    f"after {TUNNEL_REQUEST_TIMEOUT_SECONDS}s tunnel={tunnel_id} path=/{path} "
                    f"elapsed_ms={int((time.time() - t0) * 1000)}"
                )
                return JSONResponse(
                    status_code=504,
                    content={
                        "error": "tunnel_timeout",
                        "retryable": True,
                        "request_id": request_id,
                        "message": (
                            f"The tunnel client for '{tunnel_id}' did not respond within "
                            f"{int(TUNNEL_REQUEST_TIMEOUT_SECONDS)} seconds. "
                            "Ensure EGDesk is running, the production tunnel is connected, "
                            "and the hosted project's production server is started."
                        ),
                        "tunnel_id": tunnel_id,
                    },
                )

            resp_body_len = (
                len(response_data["_raw_body_bytes"])
                if response_data.get("_raw_body_bytes") is not None
                else len(response_data.get("body") or "")
            )
            print(
                f"✅ [tunnel-req {request_id}] gateway_response_sent "
                f"status={response_data.get('status_code')} resp_bytes={resp_body_len} "
                f"elapsed_ms={int((time.time() - t0) * 1000)}"
            )

            # Clean up
            pending_requests.pop(request_id, None)
            pending_request_tunnels.pop(request_id, None)
            pending_request_sockets.pop(request_id, None)

            response_bytes = _decode_tunnel_response_body(
                response_data.get("body"),
                response_data.get("body_encoding"),
                raw_body_bytes=response_data.get("_raw_body_bytes"),
            )
            if request.method.upper() == "HEAD":
                response_bytes = b""

            response_headers = _sanitize_tunnel_response_headers(
                response_data.get("headers", {}),
                len(response_bytes),
                request.method,
            )
            if (
                response_bytes[:8] != b"\x89PNG\r\n\x1a\n"
                and "image/png" in (response_headers.get("content-type") or "").lower()
                and response_data.get("body_encoding") != "base64"
            ):
                print(
                    f"⚠️ [tunnel-req {request_id}] PNG response missing body_encoding=base64 "
                    f"(tunnel client too old or corrupt). tunnel={tunnel_id} path={full_path}"
                )
            response = Response(
                content=response_bytes,
                status_code=response_data.get("status_code", 200),
                headers=response_headers
            )

            # Set a cookie so subsequent requests (even without Referer) can find this tunnel.
            # This handles dev mode where client-side navigation drops the /t/{id}/p/{name} prefix.
            request_project = project_override or extract_project_from_path(path)
            if request_project:
                response.set_cookie(
                    key="__egdesk_tunnel_ctx",
                    value=f"{tunnel_id}:{request_project}",
                    httponly=True,
                    secure=True,
                    samesite="lax",
                    max_age=86400,
                    path="/",
                )

            return response

        except Exception as e:
            pending_requests.pop(request_id, None)
            pending_request_tunnels.pop(request_id, None)
            pending_request_sockets.pop(request_id, None)
            return JSONResponse(
                status_code=500,
                content={"error": str(e)}
            )

@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
async def custom_domain_request(path: str, request: Request):
    """Catch-all for custom domains. Reads Host and routes to the owning tunnel."""
    custom_domain_response = await route_custom_domain_request(path, request)
    if custom_domain_response is not None:
        return custom_domain_response

    # ============================================
    # Referer-based tunnel routing fallback
    # Next.js basePath doesn't apply to fetch() calls, so client-side code
    # may call /api/... without the /t/{id}/p/{name} prefix. Use the Referer
    # header to detect which tunnel the request belongs to and proxy it there.
    # ============================================
    host = normalize_host(request.headers.get("host"))
    if host in PRIMARY_DOMAINS:
        import re
        tunnel_id = None
        project_name = None

        # Method 1: Extract tunnel context from Referer header
        referer = request.headers.get("referer", "")
        match = re.search(r'/t/([^/]+)/p/([^/]+)', referer)
        if match:
            tunnel_id = match.group(1)
            project_name = match.group(2)

        # Method 2: Fall back to cookie (survives client-side navigation that drops the prefix)
        if not tunnel_id:
            ctx_cookie = request.cookies.get("__egdesk_tunnel_ctx")
            if ctx_cookie and ":" in ctx_cookie:
                parts = ctx_cookie.split(":", 1)
                tunnel_id = parts[0]
                project_name = parts[1]

        if tunnel_id and project_name:
            corrected_path = f"p/{project_name}/{path}"
            print(f"🔀 Auto-routing: /{path} → /t/{tunnel_id}/{corrected_path}")
            return await tunnel_request(tunnel_id, corrected_path, request)

    # Log why we couldn't route this request
    referer = request.headers.get("referer", "")
    print(f"❌ 404 catch-all: /{path} | host={host} | referer={referer[:120] if referer else '(none)'} | method={request.method}")
    return JSONResponse(status_code=404, content={"error": "Not found"})

