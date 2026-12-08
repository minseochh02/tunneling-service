import asyncio
import gzip
import json
import unittest

from tunnel_bandwidth import (
    BandwidthTracker,
    EGB1_MAGIC,
    TunnelGZipMiddleware,
    decode_egb1_frame,
    decode_tunnel_body_bytes,
    encode_egb1_frame,
    encode_gzip_base64_body,
    strip_edge_request_headers,
)


class TunnelBandwidthTests(unittest.TestCase):
    def test_egb1_roundtrip_compresses_json(self) -> None:
        raw = json.dumps({"rows": [{"id": i, "name": f"item-{i}"} for i in range(200)]}).encode("utf-8")
        frame, enc = encode_egb1_frame(
            {"type": "request", "request_id": "req-1", "method": "POST", "path": "/api/sync"},
            raw,
            "application/json",
        )
        self.assertEqual(enc, "gzip")
        self.assertTrue(frame.startswith(EGB1_MAGIC))
        self.assertLess(len(frame), len(raw) // 3)

        decoded = decode_egb1_frame(frame)
        self.assertEqual(decoded["request_id"], "req-1")
        self.assertEqual(decoded["body_encoding"], "gzip")
        self.assertEqual(decoded["_raw_body_bytes"], raw)

    def test_egb1_binary_skips_gzip_and_avoids_base64(self) -> None:
        png_bytes = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 20
        frame, enc = encode_egb1_frame(
            {"type": "response", "request_id": "req-2", "status_code": 200},
            png_bytes,
            "image/png",
        )
        self.assertEqual(enc, "raw")
        # Wire size should be header + raw bytes (much smaller than +33% base64)
        self.assertLess(len(frame), len(png_bytes) + 200)

        decoded = decode_egb1_frame(frame)
        self.assertEqual(decoded["_raw_body_bytes"], png_bytes)

    def test_egb1_zip_bomb_guard(self) -> None:
        raw = b"A" * 100_000
        frame, enc = encode_egb1_frame({"type": "response", "request_id": "req-3"}, raw, "text/plain")
        self.assertEqual(enc, "gzip")
        with self.assertRaises(ValueError):
            decode_egb1_frame(frame, max_body_bytes=4096)

    def test_gzip_base64_fallback_and_decode(self) -> None:
        raw = ("hello world " * 300).encode("utf-8")
        res = encode_gzip_base64_body(raw, "text/plain")
        self.assertIsNotNone(res)
        b64, enc = res  # type: ignore[misc]
        self.assertEqual(enc, "gzip+base64")
        self.assertEqual(decode_tunnel_body_bytes(b64, enc), raw)

    def test_strip_edge_request_headers(self) -> None:
        headers = {
            "Authorization": "Bearer secret",
            "Cookie": "sid=abc",
            "X-Forwarded-Host": "sheetbot.cloud",
            "CF-Ray": "12345-ICN",
            "render-proxy-ttl": "4",
            "sec-ch-ua-arch": '"arm"',
            "x-egdesk-caller-id": "caller-1",
        }
        cleaned = strip_edge_request_headers(headers)
        self.assertIn("Authorization", cleaned)
        self.assertIn("Cookie", cleaned)
        self.assertIn("X-Forwarded-Host", cleaned)
        self.assertIn("x-egdesk-caller-id", cleaned)
        self.assertNotIn("CF-Ray", cleaned)
        self.assertNotIn("render-proxy-ttl", cleaned)
        self.assertNotIn("sec-ch-ua-arch", cleaned)

    def test_bandwidth_tracker_logs_large_ws(self) -> None:
        logs: list[str] = []
        tracker = BandwidthTracker(
            large_ws_threshold_bytes=1024,
            summary_interval_sec=3600,
            log_fn=logs.append,
        )
        tracker.record_ws_egress(
            tunnel_id="my-tunnel",
            method="POST",
            path="/api/upload?token=secret",
            raw_bytes=10_000,
            wire_bytes=2_000,
            encoding="egb1:gzip",
        )
        self.assertEqual(len(logs), 1)
        self.assertIn("bandwidth-large-ws", logs[0])
        self.assertIn("saved=80.0%", logs[0])
        self.assertNotIn("token=secret", logs[0])

    def test_http_gzip_middleware_compresses_json(self) -> None:
        payload = json.dumps({"items": ["abcdefghij"] * 200}).encode("utf-8")

        async def app(scope, receive, send):
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(payload)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": payload, "more_body": False})

        mw = TunnelGZipMiddleware(app, minimum_size=512)
        sent: list[dict] = []

        async def capture(msg):
            sent.append(msg)

        async def run():
            scope = {
                "type": "http",
                "method": "GET",
                "headers": [(b"accept-encoding", b"gzip, deflate, br")],
            }
            await mw(scope, None, capture)

        asyncio.run(run())
        self.assertEqual(len(sent), 2)
        hdrs = {k.lower(): v for k, v in sent[0]["headers"]}
        self.assertEqual(hdrs[b"content-encoding"], b"gzip")
        self.assertIn(b"Accept-Encoding", hdrs[b"vary"])
        self.assertEqual(gzip.decompress(sent[1]["body"]), payload)
        self.assertLess(len(sent[1]["body"]), len(payload) // 3)

    def test_http_gzip_middleware_skips_sse_and_png(self) -> None:
        async def sse_app(scope, receive, send):
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"text/event-stream")],
                }
            )
            await send({"type": "http.response.body", "body": b"data: hi\n\n", "more_body": True})
            await send({"type": "http.response.body", "body": b"", "more_body": False})

        mw = TunnelGZipMiddleware(sse_app, minimum_size=1)
        sent: list[dict] = []

        async def capture(msg):
            sent.append(msg)

        async def run():
            scope = {"type": "http", "method": "GET", "headers": [(b"accept-encoding", b"gzip")]}
            await mw(scope, None, capture)

        asyncio.run(run())
        hdrs = {k.lower(): v for k, v in sent[0]["headers"]}
        self.assertNotIn(b"content-encoding", hdrs)
        self.assertEqual(sent[1]["body"], b"data: hi\n\n")


if __name__ == "__main__":
    unittest.main()
