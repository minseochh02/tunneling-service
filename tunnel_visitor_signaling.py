"""
Browser ↔ provider WebRTC signaling relay (no aiortc on gateway).
Visitors connect via WSS; provider uses existing /tunnel/connect WSS.
"""

from __future__ import annotations

import json
import os
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

from fastapi import WebSocket

from tunnel_webrtc_backhaul import CAP_SIGNALING, pack_webrtc_signal_envelope, parse_webrtc_signal_payload

CAP_VISITOR_SIGNALING = "tunnel_visitor_signaling"

VISITOR_PEER_PREFIX = "visitor:"


def visitor_peer_id(session_id: str) -> str:
    sid = (session_id or "").strip()
    if not sid:
        sid = secrets.token_urlsafe(16)
    return f"{VISITOR_PEER_PREFIX}{sid}"


def ice_servers_public() -> list[dict[str, Any]]:
    servers: list[dict[str, Any]] = []
    stun = (
        os.getenv("MESH_TURN_URLS")
        or os.getenv("TURN_URLS")
        or "stun:stun.l.google.com:19302"
    ).strip()
    turn_user = (os.getenv("MESH_TURN_USERNAME") or os.getenv("TURN_USERNAME") or "").strip()
    turn_cred = (os.getenv("MESH_TURN_CREDENTIAL") or os.getenv("TURN_CREDENTIAL") or "").strip()
    for part in stun.split(","):
        url = part.strip()
        if not url:
            continue
        if url.startswith("turn:") or url.startswith("turns:"):
            entry: dict[str, Any] = {"urls": url}
            if turn_user:
                entry["username"] = turn_user
            if turn_cred:
                entry["credential"] = turn_cred
            servers.append(entry)
        else:
            servers.append({"urls": url})
    if not servers:
        servers.append({"urls": "stun:stun.l.google.com:19302"})
    return servers


def gateway_visitor_capabilities() -> list[str]:
    return ["body_gzip", "ws_binary_frame", CAP_VISITOR_SIGNALING, CAP_SIGNALING]


@dataclass
class VisitorSession:
    tunnel_id: str
    session_id: str
    visitor_peer: str
    created_at: float = field(default_factory=time.time)
    websocket: Any = None


# visitor_session_id -> VisitorSession
visitor_sessions: dict[str, VisitorSession] = {}
# id(websocket) -> session_id
visitor_ws_index: dict[int, str] = {}


def create_visitor_session(tunnel_id: str) -> VisitorSession:
    session_id = f"vis_{uuid.uuid4().hex}"
    peer = visitor_peer_id(session_id)
    sess = VisitorSession(tunnel_id=tunnel_id, session_id=session_id, visitor_peer=peer)
    visitor_sessions[session_id] = sess
    return sess


def bind_visitor_websocket(session_id: str, websocket: WebSocket) -> Optional[VisitorSession]:
    sess = visitor_sessions.get(session_id)
    if sess is None:
        return None
    old = sess.websocket
    if old is not None and old is not websocket:
        visitor_ws_index.pop(id(old), None)
    sess.websocket = websocket
    visitor_ws_index[id(websocket)] = session_id
    return sess


def drop_visitor_websocket(websocket: WebSocket) -> None:
    session_id = visitor_ws_index.pop(id(websocket), None)
    if not session_id:
        return
    sess = visitor_sessions.get(session_id)
    if sess and sess.websocket is websocket:
        sess.websocket = None


def get_session_for_ws(websocket: WebSocket) -> Optional[VisitorSession]:
    session_id = visitor_ws_index.get(id(websocket))
    if not session_id:
        return None
    return visitor_sessions.get(session_id)


def build_bootstrap_payload(
    *,
    tunnel_id: str,
    session: VisitorSession,
    provider_device_id: str,
    request_host: str,
    tunnel_path: str,
    legacy_https_proxy: bool = True,
) -> dict[str, Any]:
    scheme = "wss"
    ws_url = f"{scheme}://{request_host}/tunnel/visitor/signal?tunnel_id={tunnel_id}&session={session.session_id}"
    return {
        "protocol_version": 1,
        "tunnel_id": tunnel_id,
        "visitor_session_id": session.session_id,
        "visitor_peer_id": session.visitor_peer,
        "provider_device_id": provider_device_id,
        "tunnel_path": tunnel_path,
        "signaling": {
            "websocket_url": ws_url,
            "subprotocol": "egdesk-tunnel-signal-v1",
        },
        "ice_servers": ice_servers_public(),
        "capabilities": ["body_base64", "body_gzip", "dc_binary_frame", "sse_by_accept"],
        "legacy_https_proxy": legacy_https_proxy,
    }


def _valid_signal_pair(
    signal: dict,
    *,
    tunnel_id: str,
    provider_device_id: str,
    visitor_peer: str,
) -> bool:
    from_id = str(signal.get("fromDeviceId") or "")
    to_id = str(signal.get("toDeviceId") or "")
    if from_id == visitor_peer and to_id == provider_device_id:
        return True
    if from_id == provider_device_id and to_id == visitor_peer:
        return True
    return False


async def relay_visitor_signal_to_provider(
    tunnel_id: str,
    signal: dict,
    provider_device_id: str,
    visitor_peer: str,
    send_provider_json,
) -> bool:
    if not _valid_signal_pair(
        signal,
        tunnel_id=tunnel_id,
        provider_device_id=provider_device_id,
        visitor_peer=visitor_peer,
    ):
        print(
            f"⚠️ visitor relay drop (peer mismatch) tunnel={tunnel_id} "
            f"from={signal.get('fromDeviceId')!r} to={signal.get('toDeviceId')!r}"
        )
        return False
    envelope = pack_webrtc_signal_envelope(signal)
    return await send_provider_json(envelope)


async def relay_provider_signal_to_visitor(
    tunnel_id: str,
    signal: dict,
    send_visitor_json,
) -> bool:
    to_id = str(signal.get("toDeviceId") or "")
    if not to_id.startswith(VISITOR_PEER_PREFIX):
        return False
    sess = None
    for s in visitor_sessions.values():
        if s.tunnel_id == tunnel_id and s.visitor_peer == to_id:
            sess = s
            break
    if sess is None or sess.websocket is None:
        print(f"⚠️ visitor relay: no socket for {to_id} tunnel={tunnel_id}")
        return False
    envelope = pack_webrtc_signal_envelope(signal)
    return await send_visitor_json(sess.websocket, envelope)


def parse_visitor_signal_message(raw: dict) -> Optional[dict]:
    return parse_webrtc_signal_payload(raw)