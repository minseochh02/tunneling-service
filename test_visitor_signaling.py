import unittest

from tunnel_visitor_signaling import (
    VISITOR_SIGNAL_PING_SECONDS,
    create_visitor_session,
    is_visitor_keepalive_message,
    visitor_sessions,
)


class TestVisitorSignalingKeepalive(unittest.TestCase):
    def test_ping_interval_is_short_enough_for_idle_proxies(self) -> None:
        self.assertGreaterEqual(VISITOR_SIGNAL_PING_SECONDS, 10.0)
        self.assertLessEqual(VISITOR_SIGNAL_PING_SECONDS, 30.0)

    def test_keepalive_messages(self) -> None:
        self.assertTrue(is_visitor_keepalive_message({"type": "ping"}))
        self.assertTrue(is_visitor_keepalive_message({"type": "pong"}))
        self.assertFalse(is_visitor_keepalive_message({"type": "webrtc_signal"}))
        self.assertFalse(is_visitor_keepalive_message("ping"))
        self.assertFalse(is_visitor_keepalive_message(None))

    def test_missing_session_can_be_replaced(self) -> None:
        first = create_visitor_session("tun_test")
        visitor_sessions.pop(first.session_id, None)
        second = create_visitor_session("tun_test")
        self.assertNotEqual(first.session_id, second.session_id)
        self.assertEqual(second.tunnel_id, "tun_test")
        visitor_sessions.pop(second.session_id, None)


if __name__ == "__main__":
    unittest.main()
