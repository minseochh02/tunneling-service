"""
K-Startup (창업진흥원) 지원사업 공고 — executed on the tunnel gateway.

DATA_GO_KR_API_KEY lives here. Never on EGDesk desktop or customer apps.
Apply for dataset 15125364 on the same data.go.kr account key.
Docs: https://www.data.go.kr/data/15125364/openapi.do
"""

from __future__ import annotations

import json
import os
import re
from datetime import date
from typing import Any
from urllib.parse import quote, unquote

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from gateway_security import egdesk_api_key_is_registered

# Portal 활용신청 (2026+): kisedKstartupService02 / getAnnouncementInformation02
KSTARTUP_BASE = "https://apis.data.go.kr/B552735/kisedKstartupService02"
ANNOUNCE_OP = "getAnnouncementInformation02"
KSTARTUP_APPLY_URL = "https://www.data.go.kr/data/15125364/openapi.do"
DETAIL_URL = "https://www.k-startup.go.kr/web/contents/bizpbanc-ongoing.do?schM=view&pbancSn={sn}"

MAX_PER_PAGE = 100
MAX_GET_PAGES = 5
TIMEOUT = 45.0

KSTARTUP_PURPOSE = (
    "K-Startup 창업 지원사업 공고 (data.go.kr 15125364). "
    "Use for 창업·스타트업 모집 공고 from k-startup.go.kr — not 기업마당 Bizinfo (ministry grants), "
    "not 나라장터 (KONEPS/BidNotice), not 사업자 진위확인 (Bizverify). "
    "상호/사업자번호로 회사를 검증할 수 없습니다."
)

KSTARTUP_TOOLS = [
    {
        "name": "kstartup_search",
        "description": (
            KSTARTUP_PURPOSE
            + " 공고 목록 조회. query는 공고명·주관기관·분야 클라이언트 필터."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "공고명 (API LIKE)"},
                "region": {"type": "string", "description": "지원 지역 (API LIKE)"},
                "supportCategory": {"type": "string", "description": "지원사업 분류"},
                "recruitmentInProgress": {
                    "type": "boolean",
                    "description": "true면 rcrt_prgs_yn=Y",
                },
                "integratedOnly": {
                    "type": "boolean",
                    "description": "true면 통합공고만 (intg_pbanc_yn=Y)",
                },
                "query": {
                    "type": "string",
                    "description": "공고명·기관·분야 부분일치 (클라이언트 필터, 회사명 금지)",
                },
                "page": {"type": "integer"},
                "perPage": {"type": "integer"},
            },
        },
    },
    {
        "name": "kstartup_open",
        "description": (
            KSTARTUP_PURPOSE
            + " 현재 접수 가능한 공고만 반환하고 마감일 오름차순 정렬. 창업 지원사업 조회 시 우선 사용."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "region": {"type": "string"},
                "supportCategory": {"type": "string"},
                "integratedOnly": {"type": "boolean"},
                "query": {"type": "string"},
                "page": {"type": "integer"},
                "perPage": {"type": "integer"},
            },
        },
    },
    {
        "name": "kstartup_get",
        "description": (
            KSTARTUP_PURPOSE
            + " 공고 일련번호(pbancSn)로 한 건 조회. 최대 5페이지×100건 스캔."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {
                    "type": "string",
                    "description": "공고 일련번호 (pbancSn)",
                },
            },
            "required": ["id"],
        },
    },
]

kstartup_router = APIRouter(prefix="/kstartup", tags=["KStartup"])


def _service_key() -> str:
    raw = (os.getenv("DATA_GO_KR_API_KEY") or os.getenv("DATA_GO_KR_SERVICE_KEY") or "").strip()
    if "%" in raw:
        return unquote(raw)
    return raw


def mcp_ok(data: Any) -> JSONResponse:
    return JSONResponse(
        {
            "success": True,
            "result": {
                "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}]
            },
        }
    )


def mcp_err(message: str, status: int = 500) -> JSONResponse:
    return JSONResponse({"success": False, "error": message}, status_code=status)


def missing_key_error() -> RuntimeError:
    return RuntimeError(
        "DATA_GO_KR_API_KEY is not set on tunneling-service. "
        f"Apply at {KSTARTUP_APPLY_URL} "
        "with 서비스 URL https://tunneling-service.onrender.com/"
    )


def clamp_per_page(value: Any, default: int = 20) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    return max(1, min(n, MAX_PER_PAGE))


def clamp_page(value: Any, default: int = 1) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    return max(1, n)


def _pick(rec: dict, keys: tuple[str, ...]) -> str:
    for k in keys:
        v = rec.get(k)
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


def _norm_date(raw: str) -> str:
    text = re.sub(r"\s+", " ", (raw or "")).strip()
    m = re.search(r"(\d{4})[.\-/\s]+(\d{1,2})[.\-/\s]+(\d{1,2})", text)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", text)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return text


def _is_open(rec: dict, today: date | None = None) -> bool:
    today = today or date.today()
    prgs = _pick(rec, ("rcrt_prgs_yn", "pbanc_prgs_yn")).upper()
    if prgs == "N":
        return False
    end_raw = _pick(rec, ("pbanc_rcpt_end_dt", "pbanc_end_dt", "rcpt_end_dt"))
    end = _norm_date(end_raw)
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", end)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3))) >= today
        except ValueError:
            return True
    return True


def _detail_url(rec: dict, sn: str) -> str:
    url = _pick(rec, ("biz_aply_url", "detl_pg_url", "pbanc_url", "pblancUrl", "url"))
    if url and "k-startup.go.kr" in url.lower():
        return url
    return DETAIL_URL.format(sn=quote(str(sn), safe=""))


def normalize_announcement(rec: dict, today: date | None = None) -> dict | None:
    sn = _pick(rec, ("pbanc_sn", "biz_pbanc_sn", "pbancSn"))
    if not sn:
        return None
    title = _pick(rec, ("biz_pbanc_nm", "pbanc_nm", "pbancNm"))
    agency = _pick(rec, ("pbanc_ntrp_nm", "sprv_inst", "biz_prch_dprt_nm"))
    category = _pick(rec, ("supt_biz_clsfc", "intg_pbanc_biz_nm", "biz_enyy"))
    region = _pick(rec, ("supt_regin", "supt_regn"))
    start = _norm_date(_pick(rec, ("pbanc_rcpt_bgng_dt", "rcpt_bgng_dt", "pbanc_bgng_dt")))
    end = _norm_date(_pick(rec, ("pbanc_rcpt_end_dt", "pbanc_end_dt", "rcpt_end_dt")))
    rcrt = _pick(rec, ("rcrt_prgs_yn", "pbanc_prgs_yn")).upper()
    recruitment_in_progress = rcrt != "N" if rcrt else None
    return {
        "id": sn,
        "title": title,
        "agency": agency,
        "category": category,
        "region": region,
        "startDate": start or None,
        "endDate": end or None,
        "recruitmentInProgress": recruitment_in_progress,
        "isOpen": _is_open(rec, today),
        "detailUrl": _detail_url(rec, sn),
        "target": _pick(rec, ("aply_trgt", "aply_trgt_ctnt")) or None,
        "integratedAnnouncement": (_pick(rec, ("intg_pbanc_yn",)) or None),
    }


def _raw_container(payload: Any) -> list | None:
    if not isinstance(payload, dict):
        return None
    if any(k in payload for k in ("error", "errMsg", "reqErr", "errorMessage")):
        return None
    if isinstance(payload.get("data"), list):
        return payload["data"]
    if isinstance(payload.get("items"), list):
        return payload["items"]
    resp = payload.get("response")
    if isinstance(resp, dict):
        header = resp.get("header")
        if isinstance(header, dict):
            rc = str(header.get("resultCode", "")).strip()
            if rc and rc not in ("00", "0"):
                return None
        body = resp.get("body")
        if isinstance(body, dict):
            items = body.get("items")
            if isinstance(items, dict):
                item = items.get("item")
                if isinstance(item, list):
                    return item
                if isinstance(item, dict):
                    return [item]
                if item is None:
                    return []
            if isinstance(items, list):
                return items
    return None


def _total_count(payload: Any) -> int:
    if not isinstance(payload, dict):
        return 0
    for src in (payload, (payload.get("response") or {}).get("body") or {}):
        if not isinstance(src, dict):
            continue
        for k in ("totalCount", "matchCount"):
            v = src.get(k)
            if isinstance(v, int):
                return v
            if isinstance(v, str) and v.isdigit():
                return int(v)
    return 0


def _build_cond_params(args: dict) -> dict[str, str]:
    cond: dict[str, str] = {}
    title = str(args.get("title") or "").strip()
    if title:
        cond["cond[biz_pbanc_nm::LIKE]"] = title
    region = str(args.get("region") or "").strip()
    if region:
        cond["cond[supt_regin::LIKE]"] = region
    category = str(args.get("supportCategory") or "").strip()
    if category:
        cond["cond[supt_biz_clsfc::LIKE]"] = category
    if args.get("integratedOnly") is True:
        cond["cond[intg_pbanc_yn::EQ]"] = "Y"
    rip = args.get("recruitmentInProgress")
    if rip is True:
        cond["cond[rcrt_prgs_yn::EQ]"] = "Y"
    elif rip is False:
        cond["cond[rcrt_prgs_yn::EQ]"] = "N"
    return cond


def _matches_query(item: dict, query: str) -> bool:
    q = query.strip().lower()
    if not q:
        return True
    hay = " ".join(
        filter(
            None,
            [
                item.get("title"),
                item.get("agency"),
                item.get("category"),
                item.get("region"),
                item.get("target"),
            ],
        )
    ).lower()
    return q in hay


def _api_error_message(payload: Any, text: str) -> str | None:
    if isinstance(payload, dict):
        svc = payload.get("OpenAPI_ServiceResponse")
        if isinstance(svc, dict):
            header = svc.get("cmmMsgHeader") or svc.get("header")
            if isinstance(header, dict):
                auth = str(header.get("returnAuthMsg") or header.get("errMsg") or "").strip()
                code = str(header.get("returnReasonCode") or "").strip()
                if auth or code:
                    detail = auth + (f" ({code})" if code else "")
                    return (
                        f"K-Startup API error: {detail}. "
                        "Use kisedKstartupService02 + dataset 15125364 활용신청 on DATA_GO_KR_API_KEY."
                    )
    if text.startswith("<") and ("returnAuthMsg" in text or "SERVICE_KEY" in text):
        return (
            "K-Startup service key rejected or dataset 15125364 not approved. "
            "Check DATA_GO_KR_API_KEY on Render."
        )
    return None


async def _fetch_page(
    client: httpx.AsyncClient,
    key: str,
    page: int,
    per_page: int,
    extra: dict[str, str] | None = None,
) -> tuple[list[dict], int]:
    params: dict[str, Any] = {
        "serviceKey": key,
        "page": page,
        "perPage": per_page,
        "returnType": "json",
    }
    if extra:
        params.update(extra)
    url = f"{KSTARTUP_BASE}/{ANNOUNCE_OP}"
    resp = await client.get(url, params=params, timeout=TIMEOUT)
    text = resp.text.lstrip("\ufeff \t\r\n")
    if resp.status_code >= 400:
        raise RuntimeError(f"K-Startup HTTP {resp.status_code}: {text[:240]}")
    if text.startswith("<") and "returnAuthMsg" not in text:
        raise RuntimeError("K-Startup returned unexpected XML/HTML")
    try:
        payload = json.loads(text) if not text.startswith("<") else None
    except json.JSONDecodeError as exc:
        raise RuntimeError("K-Startup non-JSON response") from exc
    err = _api_error_message(payload, text)
    if err:
        raise RuntimeError(err)
    if payload is None:
        raise RuntimeError("K-Startup XML error envelope")
    raw = _raw_container(payload)
    if raw is None:
        raise RuntimeError("Unrecognized K-Startup API envelope")
    records = [r for r in raw if isinstance(r, dict)]
    return records, _total_count(payload)


async def fetch_announcements(
    args: dict,
    *,
    open_only: bool = False,
) -> dict:
    key = _service_key()
    if not key:
        raise missing_key_error()

    page = clamp_page(args.get("page"), 1)
    per_page = clamp_per_page(args.get("perPage") or args.get("display"), 20)
    query = str(args.get("query") or "").strip()
    cond = _build_cond_params(args)
    if open_only:
        cond.setdefault("cond[rcrt_prgs_yn::EQ]", "Y")

    today = date.today()
    async with httpx.AsyncClient(follow_redirects=False) as client:
        records, total = await _fetch_page(client, key, page, per_page, cond)

    items: list[dict] = []
    for rec in records:
        norm = normalize_announcement(rec, today)
        if not norm:
            continue
        if open_only and not norm.get("isOpen"):
            continue
        if query and not _matches_query(norm, query):
            continue
        items.append(norm)

    if open_only:
        items.sort(key=lambda x: (x.get("endDate") or "9999-99-99"))

    return {
        "total": total,
        "page": page,
        "perPage": per_page,
        "count": len(items),
        "items": items,
        "hint": None
        if items
        else (
            "No matching K-Startup 공고. Widen filters — not proof that no programs exist. "
            "Do not use 상호 as query."
        ),
    }


async def get_announcement(args: dict) -> dict:
    want = str(args.get("id") or "").strip()
    if not want:
        raise RuntimeError("공고 id(pbancSn)가 필요합니다.")

    key = _service_key()
    if not key:
        raise missing_key_error()

    today = date.today()
    per_page = MAX_PER_PAGE

    async with httpx.AsyncClient(follow_redirects=False) as client:
        for page in range(1, MAX_GET_PAGES + 1):
            records, _ = await _fetch_page(client, key, page, per_page, None)
            for rec in records:
                norm = normalize_announcement(rec, today)
                if norm and str(norm.get("id")) == want:
                    return {"found": True, "item": norm}
            if len(records) < per_page:
                break

    return {"found": False, "id": want}


async def execute_tool(name: str, args: dict | None) -> Any:
    args = args or {}
    if name == "kstartup_search":
        return await fetch_announcements(args, open_only=False)
    if name == "kstartup_open":
        return await fetch_announcements(args, open_only=True)
    if name == "kstartup_get":
        return await get_announcement(args)
    raise RuntimeError(f"Unknown tool: {name}")


async def handle_kstartup_http(method: str, path: str, body: dict | None) -> JSONResponse:
    clean = path.strip("/")
    if method == "GET" and clean == "tools":
        return JSONResponse(KSTARTUP_TOOLS)
    if method == "POST" and clean == "tools/call":
        tool = (body or {}).get("tool")
        if not tool:
            return mcp_err('Missing "tool" parameter', 400)
        try:
            return mcp_ok(await execute_tool(str(tool), (body or {}).get("arguments") or {}))
        except Exception as exc:
            print(f"❌ K-Startup tool {tool}: {exc}")
            return mcp_err(str(exc), 500)
    return mcp_err("K-Startup MCP endpoint not found", 404)


@kstartup_router.get("/tools")
async def list_tools():
    if not _service_key():
        return mcp_err("DATA_GO_KR_API_KEY is not set on tunneling-service", 503)
    return JSONResponse(KSTARTUP_TOOLS)


@kstartup_router.post("/tools/call")
async def call_tool(request: Request):
    api_key = request.headers.get("X-Api-Key")
    if not api_key or not egdesk_api_key_is_registered(api_key):
        return mcp_err("Missing or invalid X-Api-Key (EGDesk tunnel key required)", 401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    return await handle_kstartup_http("POST", "tools/call", body)