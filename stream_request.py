"""Shared HTTP stream (SSE) request detection for the tunnel gateway."""

from __future__ import annotations

import re
from typing import Any, Mapping

_STREAM_SEGMENT_RE = re.compile(r"(?:^|/)(?:sse|stream)/?$")


def is_stream_request(method: str, path: str, headers: Mapping[str, Any] | None = None) -> bool:
    """True when the request should use tunnel stream_chunk semantics (not buffered response)."""
    if (method or "").upper() != "GET":
        return False
    headers = headers or {}
    accept = ""
    if hasattr(headers, "get"):
        accept = str(headers.get("accept") or headers.get("Accept") or "").lower()
    else:
        for key, value in headers.items():
            if str(key).lower() == "accept":
                accept = str(value).lower()
                break
    if "text/event-stream" in accept:
        return True
    path_only = (path or "").split("?", 1)[0]
    return bool(_STREAM_SEGMENT_RE.search(path_only))


def legacy_path_is_sse(method: str, path: str) -> bool:
    """Pre-sse_by_accept client compatibility: substring /sse in path."""
    return method == "GET" and ("/sse" in path or path.endswith("/sse"))