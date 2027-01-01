"""
Hosting is the only paid part of EGDesk, so only hosted sites are checked here.

The tunnel also carries MCP, the public-data tools, the phone scanner and mobile messages. Those are
free and must never go through this check.

The rules live in the database (hosting_access in supabase/migrations/*_hosting_billing.sql). A site is
served while its plan is paid for or overdue; a day served while overdue is recorded there as unpaid.
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any

from tunnel_offline_response import wants_html_response

SERVED_STATES = frozenset({"active", "overdue"})
CACHE_TTL_SECONDS = 60
# After a failed lookup, wait before asking again so a database fault isn't made worse.
RETRY_AFTER_ERROR_SECONDS = 15
LOOKUP_TIMEOUT_SECONDS = 3

# tunnel_id -> (use until, state, whether today was recorded as served)
_cache: dict[str, tuple[float, str, bool]] = {}
_locks: dict[str, asyncio.Lock] = {}


def hosting_payment_enforced() -> bool:
    """Off until HOSTING_PAYMENT_ENFORCED=true: decisions are only logged and nothing is billed."""
    return (os.getenv("HOSTING_PAYMENT_ENFORCED") or "").strip().lower() in ("1", "true", "yes")


def is_hosted_site_path(path: str | None) -> bool:
    """/p/{project}/... is a site from the owner's computer. Everything else on the tunnel is free."""
    return (path or "").lstrip("/").lower().startswith("p/")


def forget_hosting_state(tunnel_id: str) -> None:
    _cache.pop(tunnel_id, None)


async def _hosting_state(supabase: Any, tunnel_id: str, served: bool) -> str | None:
    """None when the database can't say and there is no earlier answer."""

    def cached() -> str | None:
        hit = _cache.get(tunnel_id)
        if hit and time.monotonic() < hit[0] and (hit[2] or not served):
            return hit[1]
        return None

    state = cached()
    if state is not None:
        return state or None

    async with _locks.setdefault(tunnel_id, asyncio.Lock()):
        state = cached()
        if state is not None:
            return state or None
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(
                    lambda: supabase.rpc(
                        "hosting_access", {"p_tunnel": tunnel_id, "p_served": served}
                    ).execute()
                ),
                LOOKUP_TIMEOUT_SECONDS,
            )
            state = str(result.data)
            _cache[tunnel_id] = (time.monotonic() + CACHE_TTL_SECONDS, state, served)
            return state
        except Exception as e:
            previous = _cache.get(tunnel_id)
            state = previous[1] if previous else ""
            print(f"⚠️ Hosting plan lookup failed for {tunnel_id}, using '{state or 'allow'}': {e!r}")
            _cache[tunnel_id] = (time.monotonic() + RETRY_AFTER_ERROR_SECONDS, state, True)
            return state or None


async def hosting_blocked_state(supabase: Any, tunnel_id: str, *, served: bool) -> str | None:
    """
    The plan state that blocks this tunnel's sites, or None when they may be served.
    A database fault never takes a site down.
    """
    enforced = hosting_payment_enforced()
    state = await _hosting_state(supabase, tunnel_id, served and enforced)
    if state is None or state in SERVED_STATES:
        return None
    if not enforced:
        print(f"💳 Hosting plan '{state}' for {tunnel_id}: would be blocked (not enforced)")
        return None
    return state


_PAUSED_HTML = """<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="robots" content="noindex">
  <title>사이트 일시 중지 · Site paused</title>
  <style>
    :root { color-scheme: light dark; }
    body {
      font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
      background: #f4f4f5; color: #18181b;
    }
    .card {
      max-width: 28rem; padding: 1.75rem 2rem; margin: 1rem;
      background: #fff; border: 1px solid #e4e4e7; border-radius: 12px;
    }
    @media (prefers-color-scheme: dark) {
      body { background: #09090b; color: #fafafa; }
      .card { background: #18181b; border-color: #3f3f46; }
    }
    h1 { font-size: 1.25rem; margin: 0 0 .75rem; font-weight: 600; }
    p { margin: 0 0 .75rem; line-height: 1.5; }
  </style>
</head>
<body>
  <main class="card">
    <h1>이 사이트는 현재 일시 중지되었습니다</h1>
    <p>사이트 운영자라면 EGDesk의 호스팅 화면을 확인해 주세요.</p>
    <p lang="en">This site is paused. If you run it, open the Hosting page in EGDesk.</p>
  </main>
</body>
</html>"""


def site_paused_response(request: Any):
    """Visitors aren't told why. 503 keeps the site in search results while it is paused."""
    from fastapi.responses import HTMLResponse, JSONResponse

    headers = {"Retry-After": "3600", "Cache-Control": "no-store"}
    if wants_html_response(request):
        return HTMLResponse(content=_PAUSED_HTML, status_code=503, headers=headers)
    return JSONResponse(
        status_code=503,
        content={"error": "site_paused", "message": "This site is paused."},
        headers=headers,
    )


def hosting_payment_required_response(state: str):
    """For the owner's own app."""
    from fastapi.responses import JSONResponse

    return JSONResponse(
        status_code=402,
        content={
            "success": False,
            "error": "hosting_payment_required",
            "state": state,
            "message": "Connecting a domain needs a hosting plan. Open Hosting in EGDesk to pay.",
        },
    )
