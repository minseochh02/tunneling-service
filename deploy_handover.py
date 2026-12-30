"""
Hands tunnels over to the next gateway instance during a deploy.

Render moves visitors to the new instance as soon as it is healthy, but only stops the
old one 60 seconds later. An EGDesk WebSocket opened before the deploy stays on the old
instance for that minute, so the new instance answers visitors with "not available".

The old instance therefore keeps asking the service's public address who answers there.
Once that is a newer instance, it closes its tunnel sockets, and EGDesk reconnects to
the new one within about a second. A just-started instance holds visitors for that long.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from typing import Any, Awaitable, Callable, Container

import httpx

INSTANCE_PATH = "/tunnel/instance"
# 1012 "service restart" is what uvicorn sends on shutdown. EGDesk reconnects right away.
HANDOVER_CLOSE_CODE = 1012
HANDOVER_CLOSE_REASON = "gateway_replaced_by_new_deploy"

POLL_SECONDS = 3.0
CONFIRM_SECONDS = 0.5
# How long after start a missing tunnel is assumed to be on its way over.
ARRIVAL_WINDOW_SECONDS = 120.0
ARRIVAL_WAIT_SECONDS = 20.0

INSTANCE_ID = os.getenv("RENDER_INSTANCE_ID") or uuid.uuid4().hex
STARTED_AT = time.time()
_started_monotonic = time.monotonic()

Log = Callable[[str], None]
FetchInstance = Callable[[], Awaitable[Any]]


def instance_info() -> dict[str, Any]:
    return {"instance_id": INSTANCE_ID, "started_at": STARTED_AT}


def is_newer_instance(info: Any) -> bool:
    """True when `info` describes another instance that started after this one."""
    if not isinstance(info, dict):
        return False
    other, started_at = info.get("instance_id"), info.get("started_at")
    return (
        isinstance(other, str)
        and bool(other)
        and other != INSTANCE_ID
        and isinstance(started_at, (int, float))
        and started_at > STARTED_AT
    )


def public_instance_url() -> str | None:
    """Set by Render on every web service. None elsewhere, which turns the watch off."""
    base = (os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    return f"{base}{INSTANCE_PATH}" if base else None


async def _fetch_public_instance(url: str) -> Any:
    # A new connection each time: a kept-alive one could stay attached to this instance.
    async with httpx.AsyncClient(timeout=5.0) as client:
        response = await client.get(url, params={"t": uuid.uuid4().hex})
        return response.json() if response.status_code == 200 else None


async def watch_for_newer_instance(
    on_replaced: Callable[[], None],
    log: Log,
    *,
    fetch: FetchInstance | None = None,
    poll_seconds: float = POLL_SECONDS,
    confirm_seconds: float = CONFIRM_SECONDS,
) -> None:
    """Call `on_replaced` once, when a newer instance answers twice in a row."""
    if fetch is None:
        url = public_instance_url()
        if url is None:
            return
        fetch = lambda: _fetch_public_instance(url)  # noqa: E731

    async def newer_answers() -> bool:
        try:
            return is_newer_instance(await fetch())
        except Exception:
            return False  # The address is briefly unreachable; the next round asks again.

    while True:
        await asyncio.sleep(poll_seconds)
        if not await newer_answers():
            continue
        await asyncio.sleep(confirm_seconds)
        if await newer_answers():
            log("deploy_handover newer instance is live, moving tunnels to it")
            on_replaced()
            return


async def wait_for_tunnel(
    tunnel_id: str,
    live_tunnels: Container[str],
    *,
    wait_seconds: float = ARRIVAL_WAIT_SECONDS,
) -> bool:
    """Whether the tunnel is connected here, giving it time to arrive after a deploy."""
    window_left = ARRIVAL_WINDOW_SECONDS - (time.monotonic() - _started_monotonic)
    deadline = time.monotonic() + min(wait_seconds, window_left)
    while tunnel_id not in live_tunnels:
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.1)
    return True


class _SkipInstanceChecks(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return INSTANCE_PATH not in record.getMessage()


def keep_checks_out_of_access_log() -> None:
    logging.getLogger("uvicorn.access").addFilter(_SkipInstanceChecks())
