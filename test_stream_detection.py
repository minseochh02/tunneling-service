import unittest

from stream_request import is_stream_request, legacy_path_is_sse


class TestStreamDetection(unittest.TestCase):
    def test_dispatch_and_realtime_stream_paths(self):
        self.assertTrue(is_stream_request("GET", "p/SheetBot/api/user/dispatch/stream", {}))
        self.assertTrue(is_stream_request("GET", "p/SheetBot/api/realtime/stream", {}))

    def test_sse_path_segment(self):
        self.assertTrue(is_stream_request("GET", "p/SheetBot/api/user/sse", {}))
        self.assertFalse(is_stream_request("GET", "p/SheetBot/assets/ssets.js", {}))

    def test_accept_header(self):
        self.assertTrue(
            is_stream_request("GET", "p/SheetBot/api/x", {"accept": "text/event-stream"})
        )

    def test_post_rejected(self):
        self.assertFalse(is_stream_request("POST", "p/SheetBot/api/user/sse", {}))

    def test_legacy_sse_substring(self):
        self.assertTrue(legacy_path_is_sse("GET", "p/SheetBot/api/user/sse"))
        self.assertFalse(legacy_path_is_sse("GET", "p/SheetBot/api/user/dispatch/stream"))


if __name__ == "__main__":
    unittest.main()