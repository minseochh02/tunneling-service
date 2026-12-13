import unittest

from tunnel_webrtc_backhaul import (
    CAP_BACKHAUL,
    CAP_SIGNALING,
    GATEWAY_PEER_ID,
    pack_webrtc_signal_envelope,
    parse_webrtc_signal_payload,
)


class TestTunnelWebRtcWire(unittest.TestCase):
    def test_capabilities_tokens(self) -> None:
        self.assertEqual(CAP_SIGNALING, "tunnel_webrtc_signaling")
        self.assertEqual(CAP_BACKHAUL, "tunnel_webrtc_backhaul")

    def test_pack_parse_signal_envelope(self) -> None:
        signal = {
            "type": "offer",
            "fromDeviceId": "device_a",
            "toDeviceId": GATEWAY_PEER_ID,
            "sdp": {"type": "offer", "sdp": "v=0"},
        }
        env = pack_webrtc_signal_envelope(signal)
        parsed = parse_webrtc_signal_payload(env)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["type"], "offer")
        self.assertEqual(parsed["fromDeviceId"], "device_a")

    def test_legacy_unknown_ws_type_ignored(self) -> None:
        self.assertIsNone(parse_webrtc_signal_payload({"type": "pong"}))


if __name__ == "__main__":
    unittest.main()