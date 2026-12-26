"""Shared by the 나라장터 routers: 7-day request windows, newest-first paging, and error replies."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable

# The 나라장터 APIs answer error 07 when one request covers more days than this.
API_WINDOW_DAYS = 7
# One search needs several requests, so cap how many run at once on this shared server.
api_slots = asyncio.Semaphore(8)

FetchPage = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


def split_range(begin: str, end: str) -> list[tuple[str, str]]:
    """Split a YYYYMMDD or YYYYMMDDHHMM range into windows the APIs accept, newest first."""
    first = datetime.strptime(begin[:8], "%Y%m%d")
    last = datetime.strptime(end[:8], "%Y%m%d")
    day_start, day_end = ("0000", "2359") if len(begin) > 8 else ("", "")
    windows = []
    while last >= first:
        start = max(first, last - timedelta(days=API_WINDOW_DAYS - 1))
        windows.append(
            (
                begin if start == first else f"{start:%Y%m%d}{day_start}",
                end if not windows else f"{last:%Y%m%d}{day_end}",
            )
        )
        last = start - timedelta(days=1)
    return windows


async def fetch_newest(
    fetch: FetchPage,
    params: dict[str, Any],
    range_keys: tuple[str, str],
    *,
    skip: int,
    count: int,
    page_size: int,
) -> tuple[int, list[dict[str, Any]]]:
    """Total matches and `count` rows after `skip`, newest first. The APIs list oldest first."""
    begin_key, end_key = range_keys
    queries = [
        {**params, begin_key: begin, end_key: end, "numOfRows": page_size}
        for begin, end in split_range(params[begin_key], params[end_key])
    ]
    first_pages = await asyncio.gather(*(fetch({**query, "pageNo": 1}) for query in queries))
    items: list[dict[str, Any]] = []
    for query, first_page in zip(queries, first_pages):
        total = first_page["totalCount"]
        if skip >= total:
            skip -= total
            continue
        stop = total - skip
        start = max(0, stop - (count - len(items)))
        skip = 0
        numbers = range(start // page_size + 1, (stop - 1) // page_size + 2)
        later = await asyncio.gather(*(fetch({**query, "pageNo": n}) for n in numbers if n > 1))
        pages = [first_page, *later] if numbers[0] == 1 else later
        rows = [row for page in pages for row in page["items"]]
        offset = (numbers[0] - 1) * page_size
        items.extend(reversed(rows[start - offset : stop - offset]))
        if len(items) >= count:
            break
    return sum(page["totalCount"] for page in first_pages), items


def reply_header(envelope: dict[str, Any]) -> dict[str, Any]:
    """Header of a reply that has no body. Raises when the reply is not one we know.

    Errors arrive under another key: {"nkoneps.com.response.ResponseError": {"header": ...}}.
    """
    for value in envelope.values():
        if isinstance(value, dict) and isinstance(value.get("header"), dict):
            header = value["header"]
            if str(header.get("resultCode") or "") == "03":  # no data
                return {}
            return {**header, "resultCode": header.get("resultCode") or "unknown"}
    keys = ", ".join(map(str, envelope))[:200]
    raise RuntimeError(f"나라장터 API 응답 형식을 알 수 없습니다 (keys: {keys})")
