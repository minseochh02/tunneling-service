"""
WebRTC data-channel backhaul for tunnel desktop ↔ gateway (signal over WSS).
Wire format matches egdesk tunnel-webrtc-backhaul.ts / mesh-signaling-wire.ts.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

GATEWAY_PEER_ID = "tunnel-gateway"
SIGNAL_WS_TYPE = "webrtc_signal"

# Capability tokens (must match egdesk tunnel-client hello + connected frames).
CAP_SIGNALING = "tunnel_webrtc_signaling"
CAP_BACKHAUL = "tunnel_webrtc_backhaul"

try:
    from aiortc import RTCIceCandidate, RTCPeerConnection, RTCSessionDescription
    from aiortc.rtcconfiguration import RTCConfiguration, RTCIceServer

    AIORTC_AVAILABLE = True
except ImportError:  # pragma: no cover - optional until requirements install
    AIORTC_AVAILABLE = False
    RTCIceCandidate = None  # type: ignore
    RTCPeerConnection = None  # type: ignore
    RTCSessionDescription = None  # type: ignore
    RTCConfiguration = None  # type: ignore
    RTCIceServer = None  # type: ignore

SendWsJson = Callable[[dict], Awaitable[bool]]
OnClientMessage = Callable[[dict], Awaitable[None]]
EncodeRequestBody = Callable[[bytes, str, str], tuple[Optional[str], Optional[str]]]


def pack_webrtc_signal_envelope(signal: dict) -> dict:
    return {"type": SIGNAL_WS_TYPE, "signal": signal}


def parse_webrtc_signal_payload(message: dict) -> Optional[dict]:
    if not isinstance(message, dict):
        return None
    if message.get("type") != SIGNAL_WS_TYPE:
        return None
    signal = message.get("signal")
    if not isinstance(signal, dict):
        return None
    return signal


def _parse_signal(signal: dict) -> Optional[dict]:
    sig_type = signal.get("type")
    if sig_type not in ("offer", "answer", "ice", "hangup"):
        return None
    from_id = signal.get("fromDeviceId")
    to_id = signal.get("toDeviceId")
    if not isinstance(from_id, str) or not isinstance(to_id, str):
        return None
    if not from_id.strip() or not to_id.strip():
        return None
    return signal


def ice_configuration() -> Any:
    servers: list[Any] = []
    stun = (os.getenv("MESH_TURN_URLS") or os.getenv("TURN_URLS") or "stun:stun.l.google.com:19302").strip()
    turn_user = (os.getenv("MESH_TURN_USERNAME") or os.getenv("TURN_USERNAME") or "").strip()
    turn_cred = (os.getenv("MESH_TURN_CREDENTIAL") or os.getenv("TURN_CREDENTIAL") or "").strip()
    for part in stun.split(","):
        url = part.strip()
        if not url:
            continue
        if url.startswith("turn:") or url.startswith("turns:"):
            servers.append(RTCIceServer(urls=url, username=turn_user or None, credential=turn_cred or None))
        else:
            servers.append(RTCIceServer(urls=url))
    if not servers:
        servers.append(RTCIceServer(urls="stun:stun.l.google.com:19302"))
    return RTCConfiguration(iceServers=servers)


class TunnelWebRtcGateway:
    """One RTCPeerConnection per live tunnel WebSocket (gateway answers desktop offer)."""

    def __init__(
        self,
        tunnel_id: str,
        device_id: str,
        send_ws_json: SendWsJson,
        on_client_message: OnClientMessage,
        encode_request_body: EncodeRequestBody,
        *,
        websocket_id: int,
    ):
        self.tunnel_id = tunnel_id
        self.device_id = device_id
        self.websocket_id = websocket_id
        self._send_ws_json = send_ws_json
        self._on_client_message = on_client_message
        self._encode_request_body = encode_request_body
        self._pc: Any = None
        self._dc: Any = None
        self._lock = asyncio.Lock()
        self._pending_ice: list[dict] = []

    def is_open(self) -> bool:
        return self._dc is not None and getattr(self._dc, "readyState", "") == "open"

    async def close(self) -> None:
        async with self._lock:
            dc = self._dc
            pc = self._pc
            self._dc = None
            self._pc = None
            self._pending_ice.clear()
        if dc is not None:
            try:
                dc.close()
            except Exception:
                pass
        if pc is not None:
            try:
                await pc.close()
            except Exception:
                pass

    async def handle_ws_signal(self, raw_signal: dict) -> None:
        if not AIORTC_AVAILABLE:
            return
        signal = _parse_signal(raw_signal)
        if signal is None:
            print(f"⚠️ tunnel/webrtc ignored unparsable signal tunnel={self.tunnel_id}")
            return
        if signal.get("toDeviceId") != GATEWAY_PEER_ID:
            print(
                f"⚠️ tunnel/webrtc drop (toDeviceId) tunnel={self.tunnel_id} "
                f"got={signal.get('toDeviceId')!r} type={signal.get('type')}"
            )
            return
        if signal.get("fromDeviceId") != self.device_id:
            print(
                f"⚠️ tunnel/webrtc drop (fromDeviceId) tunnel={self.tunnel_id} "
                f"expected={self.device_id!r} got={signal.get('fromDeviceId')!r} type={signal.get('type')}"
            )
            return

        sig_type = signal["type"]
        if sig_type in ("offer", "answer", "ice"):
            print(
                f"📡 tunnel/webrtc signal {sig_type} tunnel={self.tunnel_id} "
                f"device={self.device_id} ws_id={self.websocket_id}"
            )
        if sig_type == "hangup":
            await self.close()
            return
        if sig_type == "offer":
            await self._handle_offer(signal)
            return
        if sig_type == "answer":
            return
        if sig_type == "ice":
            await self._add_ice(signal.get("candidate"))

    async def send_tunnel_request(
        self,
        request_meta: dict,
        raw_body: bytes,
        content_type: str,
    ) -> tuple[int, str]:
        if not self.is_open():
            raise RuntimeError("WebRTC data channel not open")
        body_str, body_encoding = self._encode_request_body(raw_body, content_type, self.tunnel_id)
        payload = dict(request_meta)
        if body_str is not None:
            payload["body"] = body_str
        if body_encoding:
            payload["body_encoding"] = body_encoding
        text = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        self._dc.send(text)
        return len(text.encode("utf-8")), body_encoding or "utf8"

    async def send_ws_json_message(self, payload: dict) -> bool:
        if self.is_open():
            text = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
            self._dc.send(text)
            return True
        return False

    async def _emit_signal(self, signal: dict) -> None:
        signal = {
            **signal,
            "fromDeviceId": GATEWAY_PEER_ID,
            "toDeviceId": self.device_id,
        }
        ok = await self._send_ws_json(pack_webrtc_signal_envelope(signal))
        if not ok:
            print(
                f"⚠️ tunnel/webrtc failed to send {signal.get('type')} on WSS "
                f"tunnel={self.tunnel_id} device={self.device_id} ws_id={self.websocket_id}"
            )
        elif signal.get("type") == "answer":
            print(
                f"✅ tunnel/webrtc sent answer on WSS tunnel={self.tunnel_id} "
                f"device={self.device_id} ws_id={self.websocket_id}"
            )

    async def _handle_offer(self, signal: dict) -> None:
        sdp = signal.get("sdp")
        if not isinstance(sdp, dict) or sdp.get("type") != "offer":
            return
        sdp_text = sdp.get("sdp")
        if not isinstance(sdp_text, str):
            print(f"⚠️ tunnel/webrtc offer missing sdp text tunnel={self.tunnel_id}")
            return

        try:
            async with self._lock:
                await self.close()
                pc = RTCPeerConnection(configuration=ice_configuration())
                self._pc = pc

                @pc.on("datachannel")
                def on_datachannel(channel: Any) -> None:
                    self._dc = channel

                    @channel.on("message")
                    def on_message(message: Any) -> None:
                        if isinstance(message, bytes):
                            try:
                                message = message.decode("utf-8")
                            except Exception:
                                return
                        if not isinstance(message, str):
                            return
                        asyncio.create_task(self._on_dc_text(message))

                @pc.on("icecandidate")
                def on_icecandidate(event: Any) -> None:
                    if event.candidate is None:
                        return
                    cand = event.candidate
                    asyncio.create_task(
                        self._emit_signal(
                            {
                                "type": "ice",
                                "candidate": {
                                    "candidate": cand.candidate,
                                    "sdpMid": cand.sdpMid,
                                    "sdpMLineIndex": cand.sdpMLineIndex,
                                },
                            }
                        )
                    )

                await pc.setRemoteDescription(
                    RTCSessionDescription(sdp=sdp_text, type="offer"),
                )
                answer = await pc.createAnswer()
                await pc.setLocalDescription(answer)
                local = pc.localDescription
                if local is None:
                    return
                await self._emit_signal(
                    {
                        "type": "answer",
                        "sdp": {"type": local.type, "sdp": local.sdp},
                    }
                )
                for ice in self._pending_ice:
                    await self._add_ice(ice)
                self._pending_ice.clear()
        except Exception as err:
            print(f"❌ tunnel/webrtc offer failed tunnel={self.tunnel_id}: {err}")
            logger.exception("tunnel/webrtc offer failed tunnel=%s", self.tunnel_id)

    async def _add_ice(self, candidate: Any) -> None:
        if candidate is None:
            return
        if not isinstance(candidate, dict):
            return
        pc = self._pc
        if pc is None or pc.remoteDescription is None:
            self._pending_ice.append(candidate)
            return
        cand_line = candidate.get("candidate")
        if not isinstance(cand_line, str) or not cand_line.strip():
            return
        try:
            ice = RTCIceCandidate(
                candidate=cand_line,
                sdpMid=candidate.get("sdpMid"),
                sdpMLineIndex=candidate.get("sdpMLineIndex"),
            )
            await pc.addIceCandidate(ice)
        except Exception as err:
            logger.warning("tunnel/webrtc addIce failed tunnel=%s: %s", self.tunnel_id, err)

    async def _on_dc_text(self, text: str) -> None:
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return
        if isinstance(data, dict):
            await self._on_client_message(data)