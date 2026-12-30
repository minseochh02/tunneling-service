"""
DART (금융감독원 전자공시, OpenDART) — executed on the tunnel gateway.

OPENDART_API_KEY lives on Render only. Desktop calls via callPublicDataGateway only.
Guide: https://opendart.fss.or.kr/guide/main.do
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import sqlite3
import tempfile
import time
import unicodedata
import zipfile
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from html import unescape
from typing import Any

import httpx
from defusedxml.ElementTree import fromstring, iterparse
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from gateway_security import egdesk_api_key_is_registered

API_ROOT = "https://opendart.fss.or.kr/api"
SOURCE_LABEL = "금융감독원 전자공시 (OpenDART)"
KST = timezone(timedelta(hours=9))
TIMEOUT = httpx.Timeout(25.0, connect=10.0)
FIRST_YEAR = 2015  # OpenDART has statement and shareholder data from this business year on

CACHE_SECONDS = 30 * 60
CACHE_ENTRIES = 200
DOCUMENT_CACHE_ENTRIES = 4
MAX_ZIP_BYTES = 120 * 1024 * 1024
MAX_DOCUMENT_CHARS = 50_000
DEFAULT_DOCUMENT_CHARS = 15_000

CORP_LIST_SECONDS = 24 * 60 * 60
CORP_LIST_RETRY_SECONDS = 10 * 60
MAX_CANDIDATES = 20
MAX_NUMBER_CHECKS = 10

REPORTS = {"annual": "11011", "q1": "11013", "half": "11012", "q3": "11014"}
REPORT_LABELS = {"annual": "사업보고서", "q1": "1분기보고서", "half": "반기보고서", "q3": "3분기보고서"}
BASIS_LABELS = {"CFS": "연결", "OFS": "별도"}
STATEMENTS = {"BS": "재무상태표", "IS": "손익계산서", "CIS": "포괄손익계산서", "CF": "현금흐름표", "SCE": "자본변동표"}
FILING_TYPES = {
    "A": "정기공시",
    "B": "주요사항보고",
    "C": "발행공시",
    "D": "지분공시",
    "E": "기타공시",
    "F": "외부감사관련",
    "G": "펀드공시",
    "H": "자산유동화",
    "I": "거래소공시",
    "J": "공정위공시",
}
MARKETS = {"Y": "유가증권시장", "K": "코스닥", "N": "코넥스", "E": "비상장·기타"}

# (key, standard account ids, account names used when the company has no standard id)
KEY_FIGURES = [
    ("revenue", {"ifrs-full_Revenue", "ifrs_Revenue"}, {"매출액", "영업수익", "수익(매출액)", "매출"}),
    ("operatingIncome", {"dart_OperatingIncomeLoss"}, {"영업이익", "영업이익(손실)", "영업손실"}),
    ("netIncome", {"ifrs-full_ProfitLoss", "ifrs_ProfitLoss"}, {"당기순이익", "당기순이익(손실)", "당기순손실"}),
    ("totalAssets", {"ifrs-full_Assets", "ifrs_Assets"}, {"자산총계"}),
    ("totalLiabilities", {"ifrs-full_Liabilities", "ifrs_Liabilities"}, {"부채총계"}),
    ("totalEquity", {"ifrs-full_Equity", "ifrs_Equity"}, {"자본총계"}),
]
INCOME_KEYS = {"revenue", "operatingIncome", "netIncome"}

NO_STATEMENTS_HINT = (
    "OpenDART의 재무제표 API는 상장사와 사업보고서를 내는 주요 비상장사만 제공합니다. "
    "외부감사만 받는 비상장사는 dart_filings(type F)로 감사보고서를 찾아 dart_document로 원문에서 수치를 확인하세요."
)

PURPOSE = "금융감독원 전자공시(DART, OpenDART 공식 API). "
WHO = {
    "companyName": {"type": "string", "description": "회사명. 같은 이름이 여럿이면 후보 목록을 돌려줍니다"},
    "businessNumber": {"type": "string", "description": "사업자등록번호 10자리. companyName과 함께 넣으면 DART 등록번호와 대조합니다"},
    "corpCode": {"type": "string", "description": "DART 고유번호 8자리. 알면 가장 정확합니다"},
    "stockCode": {"type": "string", "description": "종목코드 6자리 (상장사)"},
}
PERIOD = {
    "year": {"type": "integer", "description": "사업연도 (2015년 이후). 비우면 가장 최근 연간 자료"},
    "report": {"type": "string", "enum": list(REPORTS), "description": "annual=사업보고서(기본), q1, half, q3. annual이 아니면 year 필수"},
}

DART_TOOLS = [
    {
        "name": "dart_company",
        "description": PURPOSE + "회사 찾기와 기업개황 (대표자, 사업자번호, 법인번호, 주소, 설립일, 결산월, 상장 구분).",
        "inputSchema": {"type": "object", "properties": WHO},
    },
    {
        "name": "dart_financials",
        "description": PURPOSE + "정기보고서의 재무제표 (재무상태표, 손익, 현금흐름, 3개년)와 핵심 수치. " + NO_STATEMENTS_HINT,
        "inputSchema": {
            "type": "object",
            "properties": {
                **WHO,
                **PERIOD,
                "basis": {"type": "string", "enum": ["CFS", "OFS"], "description": "CFS=연결, OFS=별도. 비우면 연결, 없으면 별도"},
                "statement": {"type": "string", "enum": list(STATEMENTS), "description": "하나만 볼 때. 비우면 자본변동표(SCE)를 뺀 전부"},
            },
        },
    },
    {
        "name": "dart_shareholders",
        "description": PURPOSE + "정기보고서의 최대주주·특수관계인 지분과 5% 이상 대량보유 보고.",
        "inputSchema": {"type": "object", "properties": {**WHO, **PERIOD}},
    },
    {
        "name": "dart_filings",
        "description": PURPOSE + "공시 목록과 원문 링크, 접수번호. 기본 최근 3년.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **WHO,
                "type": {
                    "type": "string",
                    "enum": list(FILING_TYPES),
                    "description": ", ".join(f"{k}={v}" for k, v in FILING_TYPES.items()) + ". F에 감사보고서가 있습니다",
                },
                "startDate": {"type": "string", "description": "YYYYMMDD"},
                "endDate": {"type": "string", "description": "YYYYMMDD"},
                "page": {"type": "integer"},
                "display": {"type": "integer", "description": "기본 20, 최대 100"},
            },
        },
    },
    {
        "name": "dart_document",
        "description": PURPOSE
        + "공시 원문을 글로 읽기. receiptNo는 dart_filings 결과에 있습니다. 길면 nextOffset으로 이어 읽고, "
        "find에 낱말(예: 매출액)을 넣으면 그 주변만 돌려줍니다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "receiptNo": {"type": "string", "description": "접수번호 14자리"},
                "find": {"type": "string", "description": "원문에서 찾을 말"},
                "offset": {"type": "integer", "description": "읽기 시작할 글자 위치"},
                "maxChars": {"type": "integer", "description": f"기본 {DEFAULT_DOCUMENT_CHARS}, 최대 {MAX_DOCUMENT_CHARS}"},
            },
            "required": ["receiptNo"],
        },
    },
]

dart_router = APIRouter(prefix="/dart", tags=["DART"])


class DartError(RuntimeError):
    pass


def _api_key() -> str:
    return (os.getenv("OPENDART_API_KEY") or "").strip()


def mcp_ok(data: Any) -> JSONResponse:
    return JSONResponse(
        {"success": True, "result": {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}]}}
    )


def mcp_err(message: str, status: int = 500) -> JSONResponse:
    return JSONResponse({"success": False, "error": message}, status_code=status)


# --- Calling OpenDART -------------------------------------------------------

STATUS_MESSAGES = {
    "010": "OPENDART_API_KEY가 등록되지 않은 인증키입니다. Render 설정값을 확인하세요.",
    "011": "OpenDART 인증키가 사용 중지되었습니다. opendart.fss.or.kr에서 상태를 확인하세요.",
    "012": "OpenDART 인증키에 등록되지 않은 IP입니다. Render 서버의 Outbound IP를 인증키에 등록하세요.",
    "020": "OpenDART 요청 한도를 넘었습니다 (모든 사용자가 함께 쓰는 한도). 내일 다시 시도하세요.",
    "800": "OpenDART가 점검 중입니다.",
    "901": "OpenDART 인증키의 개인정보 보유기간이 끝났습니다. opendart.fss.or.kr에서 갱신하세요.",
}

_slots = asyncio.Semaphore(6)
_cache: OrderedDict[tuple, tuple[float, dict[str, Any]]] = OrderedDict()
_documents: OrderedDict[str, str] = OrderedDict()


def check_status(status: str, message: str) -> bool:
    """True when there is data, False when DART has none. Anything else is an error."""
    if status == "000":
        return True
    if status in ("013", "014"):
        return False
    raise DartError(STATUS_MESSAGES.get(status) or f"OpenDART 오류 ({status or '코드 없음'}): {message or '설명 없음'}")


async def _get(path: str, params: dict[str, Any]) -> httpx.Response:
    key = _api_key()
    if not key:
        raise DartError("OPENDART_API_KEY is not set on tunneling-service. Get a key at https://opendart.fss.or.kr")
    try:
        async with _slots, httpx.AsyncClient(follow_redirects=False, timeout=TIMEOUT) as client:
            response = await client.get(f"{API_ROOT}/{path}", params={"crtfc_key": key, **params})
    except httpx.HTTPError as exc:
        # The exception text can hold the address, and the address holds the key.
        raise DartError(f"OpenDART가 응답하지 않습니다 ({type(exc).__name__}).") from None
    if response.status_code != 200:
        raise DartError(f"OpenDART HTTP {response.status_code}")
    return response


async def get_json(path: str, **params: Any) -> dict[str, Any] | None:
    """The reply, or None when DART says it has no such data."""
    cache_key = (path, *sorted((name, str(value)) for name, value in params.items()))
    hit = _cache.get(cache_key)
    if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
        reply = hit[1]
    else:
        response = await _get(path, params)
        try:
            reply = response.json()
        except ValueError:
            reply = None
        if not isinstance(reply, dict):
            raise DartError("OpenDART가 읽을 수 없는 응답을 보냈습니다.")
        has_data = check_status(str(reply.get("status") or ""), str(reply.get("message") or ""))
        if not has_data:
            reply = {}
        _cache[cache_key] = (time.monotonic(), reply)
        _cache.move_to_end(cache_key)
        while len(_cache) > CACHE_ENTRIES:
            _cache.popitem(last=False)
    return reply or None


async def get_zip(path: str, **params: Any) -> bytes | None:
    """File endpoints answer with a zip, or with a small XML that says why there is none."""
    content = (await _get(path, params)).content
    if content[:2] == b"PK":
        return content
    try:
        root = fromstring(content)
        status, message = root.findtext("status") or "", root.findtext("message") or ""
    except Exception:
        raise DartError("OpenDART가 읽을 수 없는 응답을 보냈습니다.") from None
    check_status(status, message)
    return None


def _open_zip(content: bytes) -> zipfile.ZipFile:
    archive = zipfile.ZipFile(io.BytesIO(content))
    if sum(info.file_size for info in archive.infolist()) > MAX_ZIP_BYTES:
        raise DartError("공시 원문이 너무 큽니다. 원문 링크에서 확인하세요.")
    return archive


# --- Company list: name or stock code to the 8-digit DART code -----------------
# About 100,000 companies. Kept in a file, not in memory, because this server also carries every tunnel.

_corp_db = os.path.join(tempfile.gettempdir(), f"egdesk-dart-corps-{os.getpid()}.sqlite")
_corp_lock = asyncio.Lock()
_corp_loaded_at: float | None = None
_corp_tried_at: float | None = None


def normalize_name(raw: Any) -> str:
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(raw or ""))).lower()
    return re.sub(r"주식회사|유한회사|유한책임회사|\((?:주|유)\)", "", text)


def build_corp_db(content: bytes, target: str) -> int:
    fresh = f"{target}.new"
    if os.path.exists(fresh):
        os.remove(fresh)

    def rows(stream: Any):
        root = None
        for event, node in iterparse(stream, events=("start", "end")):
            if root is None:
                root = node
            if event == "start" or node.tag != "list":
                continue
            code, name = (node.findtext("corp_code") or "").strip(), (node.findtext("corp_name") or "").strip()
            stock, changed = (node.findtext("stock_code") or "").strip(), (node.findtext("modify_date") or "").strip()
            root.clear()  # keeps memory flat over the whole list
            if code and name:
                yield code, name, normalize_name(name), stock, changed

    db = sqlite3.connect(fresh)
    try:
        db.execute("CREATE TABLE corps (code TEXT PRIMARY KEY, name TEXT, norm TEXT, stock TEXT, changed TEXT)")
        with _open_zip(content) as archive, archive.open(archive.namelist()[0]) as stream:
            db.executemany("INSERT OR REPLACE INTO corps VALUES (?, ?, ?, ?, ?)", rows(stream))
        db.execute("CREATE INDEX corps_norm ON corps (norm)")
        db.execute("CREATE INDEX corps_stock ON corps (stock)")
        db.commit()
        count = db.execute("SELECT COUNT(*) FROM corps").fetchone()[0]
    finally:
        db.close()
    if not count:
        os.remove(fresh)
        raise DartError("OpenDART 회사 목록이 비어 있습니다.")
    os.replace(fresh, target)
    return count


async def ensure_corp_list() -> None:
    global _corp_loaded_at, _corp_tried_at
    async with _corp_lock:
        now = time.monotonic()
        loaded = _corp_loaded_at is not None and os.path.exists(_corp_db)
        if loaded and now - _corp_loaded_at < CORP_LIST_SECONDS:
            return
        if loaded and _corp_tried_at is not None and now - _corp_tried_at < CORP_LIST_RETRY_SECONDS:
            return
        _corp_tried_at = now
        try:
            content = await get_zip("corpCode.xml")
            if not content:
                raise DartError("OpenDART 회사 목록을 받지 못했습니다.")
            count = await asyncio.to_thread(build_corp_db, content, _corp_db)
        except Exception as exc:
            if loaded:  # yesterday's list is better than none
                print(f"⚠️ DART company list not refreshed: {exc}")
                return
            raise
        _corp_loaded_at = now
        print(f"📈 DART company list loaded: {count}")


def _query_corps(sql: str, args: tuple) -> list[dict[str, str]]:
    db = sqlite3.connect(_corp_db)
    try:
        found = db.execute(f"SELECT code, name, stock, changed FROM corps {sql}", args).fetchall()
    finally:
        db.close()
    return [{"corpCode": code, "corpName": name, "stockCode": stock} for code, name, stock, _ in found]


async def find_corps(sql: str, *args: Any) -> list[dict[str, str]]:
    await ensure_corp_list()
    return await asyncio.to_thread(_query_corps, sql, args)


async def corps_by_name(name: str) -> tuple[list[dict[str, str]], bool]:
    """Companies with exactly this name, or else those that contain it. The flag says which."""
    norm = normalize_name(name)
    if len(norm) < 2:
        raise DartError("회사명을 두 글자 이상 넣으세요.")
    exact = await find_corps("WHERE norm = ? ORDER BY stock = '', changed DESC LIMIT ?", norm, MAX_CANDIDATES)
    if exact:
        return exact, True
    escaped = re.sub(r"([\\%_])", r"\\\1", norm)
    return (
        await find_corps(
            "WHERE norm LIKE ? ESCAPE '\\' ORDER BY stock = '', length(norm), changed DESC LIMIT ?",
            f"%{escaped}%",
            MAX_CANDIDATES,
        ),
        False,
    )


# --- Company -------------------------------------------------------------------


def _date(raw: Any) -> str:
    digits = re.sub(r"\D", "", str(raw or ""))
    return f"{digits[:4]}-{digits[4:6]}-{digits[6:]}" if len(digits) == 8 else ""


def _text(raw: Any) -> str:
    text = str(raw if raw is not None else "").strip()
    return "" if text == "-" else text


def _number(raw: Any) -> int | float | None:
    text = str(raw if raw is not None else "").replace(",", "").strip()
    if re.fullmatch(r"\(\d+(\.\d+)?\)", text):
        text = f"-{text[1:-1]}"
    if not re.fullmatch(r"-?\d+(\.\d+)?", text):
        return None
    return float(text) if "." in text else int(text)


def _digits(raw: Any) -> str:
    return re.sub(r"\D", "", str(raw or ""))


async def fetch_profile(corp_code: str) -> dict[str, Any] | None:
    row = await get_json("company.json", corp_code=corp_code)
    if not row:
        return None
    return {
        "corpCode": corp_code,
        "corpName": _text(row.get("corp_name")),
        "corpNameEng": _text(row.get("corp_name_eng")),
        "stockCode": _text(row.get("stock_code")),
        "market": MARKETS.get(_text(row.get("corp_cls")), _text(row.get("corp_cls"))),
        "representative": _text(row.get("ceo_nm")),
        "businessNumber": _digits(row.get("bizr_no")),
        "corpNumber": _digits(row.get("jurir_no")),
        "address": _text(row.get("adres")),
        "homepage": _text(row.get("hm_url")),
        "phone": _text(row.get("phn_no")),
        "industryCode": _text(row.get("induty_code")),
        "established": _date(row.get("est_dt")),
        "fiscalMonth": _text(row.get("acc_mt")),
    }


def _choice(candidates: list[dict[str, Any]], hint: str) -> dict[str, Any]:
    return {"source": SOURCE_LABEL, "found": False, "candidates": candidates, "hint": hint}


async def resolve_company(args: dict) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """(company profile, None), or (None, an answer that lets the caller choose). Never guesses."""
    corp_code, stock = _digits(args.get("corpCode")), str(args.get("stockCode") or "").strip().upper()
    name, number = str(args.get("companyName") or "").strip(), _digits(args.get("businessNumber"))

    if args.get("corpCode"):
        if len(corp_code) != 8:
            raise DartError("corpCode는 8자리입니다.")
        profile = await fetch_profile(corp_code)
        return (profile, None) if profile else (None, _choice([], "이 고유번호의 회사가 DART에 없습니다."))
    if stock:
        candidates, exact = await find_corps("WHERE stock = ?", stock), True
    elif name:
        candidates, exact = await corps_by_name(name)
    else:
        raise DartError("companyName, corpCode, stockCode 중 하나가 필요합니다. DART는 사업자번호만으로 찾을 수 없습니다.")

    if not candidates:
        return None, _choice(
            [],
            "DART에 이 이름의 회사가 없습니다. 공시 의무가 없는 회사는 DART에 나오지 않습니다. 등록된 정식 상호로도 찾아보세요.",
        )

    if len(number) == 10:
        checked = await asyncio.gather(*(fetch_profile(row["corpCode"]) for row in candidates[:MAX_NUMBER_CHECKS]))
        profiles = [profile for profile in checked if profile]
        for profile in profiles:
            if profile["businessNumber"] == number:
                return {**profile, "businessNumberMatches": True}, None
        return None, _choice(
            profiles or candidates,
            "이름은 비슷하지만 사업자번호가 같은 회사가 없습니다. 다른 회사이거나 다른 사업장 번호일 수 있으니 "
            "주소와 대표자를 확인하고 corpCode로 다시 조회하세요.",
        )

    if exact and len(candidates) == 1:
        profile = await fetch_profile(candidates[0]["corpCode"])
        if profile:
            return profile, None
    return None, _choice(
        candidates,
        "같은 이름의 회사가 여럿입니다. corpCode로 고르거나 사업자번호를 함께 넣으세요."
        if exact
        else "정확히 같은 이름은 없고 비슷한 이름만 있습니다. 맞는 회사를 corpCode로 고르세요.",
    )


def _company_summary(profile: dict[str, Any]) -> dict[str, Any]:
    keys = ("corpCode", "corpName", "stockCode", "market", "businessNumber", "businessNumberMatches")
    return {key: profile[key] for key in keys if key in profile}


# --- Periods ---------------------------------------------------------------------


def report_periods(args: dict, now: datetime | None = None) -> tuple[str, list[int]]:
    """The report and the business years to try, newest first."""
    report = str(args.get("report") or "annual").strip()
    if report not in REPORTS:
        raise DartError(f"report는 {', '.join(REPORTS)} 중 하나입니다.")
    this_year = (now or datetime.now(KST)).year
    if args.get("year") in (None, ""):
        if report != "annual":
            raise DartError("분기·반기 보고서는 year가 필요합니다.")
        return report, [this_year - 1, this_year - 2]  # last year's report comes out around March
    try:
        year = int(args["year"])
    except (TypeError, ValueError):
        raise DartError("year는 숫자 4자리입니다.") from None
    if not FIRST_YEAR <= year <= this_year:
        raise DartError(f"year는 {FIRST_YEAR}년부터 {this_year}년까지입니다.")
    return report, [year]


def viewer_url(receipt_no: Any) -> str:
    digits = _digits(receipt_no)
    return f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={digits}" if len(digits) == 14 else ""


# --- Statements ------------------------------------------------------------------


def _account(row: dict[str, Any]) -> dict[str, Any]:
    standard = _text(row.get("account_id"))
    out = {
        "statement": _text(row.get("sj_div")),
        "account": _text(row.get("account_nm")),
        "accountId": "" if standard.startswith("-") else standard,
        "current": _number(row.get("thstrm_amount")),
        "previous": _number(row.get("frmtrm_amount")),
        "beforePrevious": _number(row.get("bfefrmtrm_amount")),
    }
    # In quarterly income statements the plain amounts cover three months; these run from the start of the year.
    for key, field in (
        ("currentCumulative", "thstrm_add_amount"),
        ("previousQuarter", "frmtrm_q_amount"),
        ("previousCumulative", "frmtrm_add_amount"),
    ):
        value = _number(row.get(field))
        if value is not None:
            out[key] = value
    if _text(row.get("account_detail")):
        out["detail"] = _text(row.get("account_detail"))
    return out


def key_figures(items: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, ids, names in KEY_FIGURES:
        wanted = ("IS", "CIS") if key in INCOME_KEYS else ("BS",)
        rows = [item for item in items if item["statement"] in wanted]
        row = next((item for item in rows if item["accountId"] in ids), None) or next(
            (item for item in rows if re.sub(r"\s", "", item["account"]) in names), None
        )
        if row:
            out[key] = {name: value for name, value in row.items() if name not in ("statement", "accountId", "detail")}
    return out


async def financials(args: dict) -> dict[str, Any]:
    report, years = report_periods(args)
    basis = str(args.get("basis") or "").strip().upper()
    if basis and basis not in BASIS_LABELS:
        raise DartError("basis는 CFS(연결) 또는 OFS(별도)입니다.")
    statement = str(args.get("statement") or "").strip().upper()
    if statement and statement not in STATEMENTS:
        raise DartError(f"statement는 {', '.join(STATEMENTS)} 중 하나입니다.")
    profile, choice = await resolve_company(args)
    if not profile:
        return choice or {}

    for year in years:
        for division in [basis] if basis else ["CFS", "OFS"]:
            reply = await get_json(
                "fnlttSinglAcntAll.json",
                corp_code=profile["corpCode"],
                bsns_year=year,
                reprt_code=REPORTS[report],
                fs_div=division,
            )
            rows = (reply or {}).get("list") or []
            if not rows:
                continue
            items = [_account(row) for row in rows]
            first = rows[0]
            return {
                "source": SOURCE_LABEL,
                "found": True,
                "company": _company_summary(profile),
                "year": year,
                "report": report,
                "reportLabel": REPORT_LABELS[report],
                "basis": division,
                "basisLabel": BASIS_LABELS[division],
                "currency": _text(first.get("currency")) or "KRW",
                "periods": {
                    "current": _text(first.get("thstrm_nm")),
                    "previous": _text(first.get("frmtrm_nm")),
                    "beforePrevious": _text(first.get("bfefrmtrm_nm")),
                },
                "keyFigures": key_figures(items),
                "items": [i for i in items if (i["statement"] == statement if statement else i["statement"] != "SCE")],
                "receiptNo": _text(first.get("rcept_no")),
                "url": viewer_url(first.get("rcept_no")),
            }
    return {
        "source": SOURCE_LABEL,
        "found": False,
        "company": _company_summary(profile),
        "yearsTried": years,
        "report": report,
        "hint": NO_STATEMENTS_HINT,
    }


# --- Shareholders ------------------------------------------------------------------


async def shareholders(args: dict) -> dict[str, Any]:
    report, years = report_periods(args)
    profile, choice = await resolve_company(args)
    if not profile:
        return choice or {}

    largest: list[dict[str, Any]] = []
    found_year, receipt = None, ""
    for year in years:
        reply = await get_json(
            "hyslrSttus.json", corp_code=profile["corpCode"], bsns_year=year, reprt_code=REPORTS[report]
        )
        rows = (reply or {}).get("list") or []
        if rows:
            found_year, receipt = year, _text(rows[0].get("rcept_no"))
            largest = [
                {
                    "name": _text(row.get("nm")),
                    "relation": _text(row.get("relate")),
                    "stockKind": _text(row.get("stock_knd")),
                    "sharesStart": _number(row.get("bsis_posesn_stock_co")),
                    "ratioStart": _number(row.get("bsis_posesn_stock_qota_rt")),
                    "sharesEnd": _number(row.get("trmend_posesn_stock_co")),
                    "ratioEnd": _number(row.get("trmend_posesn_stock_qota_rt")),
                }
                for row in rows
            ]
            break

    out: dict[str, Any] = {
        "source": SOURCE_LABEL,
        "company": _company_summary(profile),
        "year": found_year,
        "report": report,
        "reportLabel": REPORT_LABELS[report],
        "largestShareholders": largest,
        "receiptNo": receipt,
        "url": viewer_url(receipt),
    }
    try:
        reply = await get_json("majorstock.json", corp_code=profile["corpCode"])
        latest: dict[str, dict[str, Any]] = {}
        for row in sorted((reply or {}).get("list") or [], key=lambda r: _digits(r.get("rcept_dt")), reverse=True):
            latest.setdefault(
                _text(row.get("repror")),
                {
                    "name": _text(row.get("repror")),
                    "shares": _number(row.get("stkqy")),
                    "ratio": _number(row.get("stkrt")),
                    "reported": _date(row.get("rcept_dt")),
                    "reason": _text(row.get("report_resn")),
                    "url": viewer_url(row.get("rcept_no")),
                },
            )
        out["largeHolders"] = list(latest.values())[:20]
    except DartError as exc:
        if not largest:
            raise
        out["largeHolders"] = []
        out["errors"] = [f"대량보유 보고: {exc}"]
    out["found"] = bool(largest or out["largeHolders"])
    if not out["found"]:
        out["hint"] = (
            "이 기간의 주주 자료가 OpenDART에 없습니다. 사업보고서를 내지 않는 비상장사는 "
            "dart_filings(type F)로 감사보고서를 찾아 dart_document에서 find=주주로 확인하세요."
        )
    elif out["largeHolders"]:
        out["note"] = "대량보유는 보고자별 마지막 보고 기준이며 현재 지분과 다를 수 있습니다."
    return out


# --- Filings -------------------------------------------------------------------------


def _day(raw: Any, fallback: datetime) -> str:
    digits = _digits(raw)
    if not digits:
        return fallback.strftime("%Y%m%d")
    try:
        return datetime.strptime(digits, "%Y%m%d").strftime("%Y%m%d")
    except ValueError:
        raise DartError("날짜는 YYYYMMDD입니다.") from None


def _int(raw: Any, fallback: int, low: int, high: int) -> int:
    try:
        return min(high, max(low, int(raw)))
    except (TypeError, ValueError):
        return fallback


async def filings(args: dict) -> dict[str, Any]:
    kind = str(args.get("type") or "").strip().upper()
    if kind and kind not in FILING_TYPES:
        raise DartError(f"type은 {', '.join(FILING_TYPES)} 중 하나입니다.")
    today = datetime.now(KST)
    end = _day(args.get("endDate"), today)
    start = _day(args.get("startDate"), datetime.strptime(end, "%Y%m%d") - timedelta(days=3 * 365))
    if start > end:
        raise DartError("startDate가 endDate보다 늦습니다.")
    page, display = _int(args.get("page"), 1, 1, 10_000), _int(args.get("display"), 20, 1, 100)
    profile, choice = await resolve_company(args)
    if not profile:
        return choice or {}

    params = {"corp_code": profile["corpCode"], "bgn_de": start, "end_de": end, "page_no": page, "page_count": display}
    if kind:
        params["pblntf_ty"] = kind
    reply = await get_json("list.json", **params) or {}
    items = [
        {
            "title": _text(row.get("report_nm")),
            "filer": _text(row.get("flr_nm")),
            "filed": _date(row.get("rcept_dt")),
            "receiptNo": _text(row.get("rcept_no")),
            "url": viewer_url(row.get("rcept_no")),
        }
        for row in reply.get("list") or []
    ]
    out = {
        "source": SOURCE_LABEL,
        "found": bool(items),
        "company": _company_summary(profile),
        "period": f"{_date(start)} ~ {_date(end)}",
        "type": FILING_TYPES.get(kind, "전체"),
        "page": page,
        "totalCount": _number(reply.get("total_count")) or len(items),
        "totalPages": _number(reply.get("total_page")) or (1 if items else 0),
        "items": items,
    }
    if not items:
        out["hint"] = "이 기간에 공시가 없습니다. startDate를 더 앞으로 잡아 보세요."
    return out


# --- Original documents ----------------------------------------------------------------


def _decode(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "cp949"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("cp949", errors="replace")


def document_text(markup: str) -> str:
    """Readable text: one line per paragraph or table row, cells split by ' | '.

    DART files are often not valid XML, so no parser. One small step at a time, so that
    a long report does not hold up the tunnels that share this process.
    """
    out: list[str] = []
    # Notes for DART's own system. Left alone when the closing tag is missing, or the rest would vanish.
    hidden = [tag for tag in ("STYLE", "SCRIPT", "SUMMARY") if f"</{tag}" in markup or f"</{tag.lower()}" in markup]
    skipping, in_cell = "", False
    for position, piece in enumerate(markup.split("<")):
        match = re.match(r"(/?)([A-Za-z][\w:-]*)", piece) if position else None
        if position and not match and piece[:1] not in ("!", "?"):
            if not skipping:
                out.append("<" + piece)  # a real "less than" sign
            continue
        closing, tag = (bool(match.group(1)), match.group(2).upper()) if match else (False, "")
        body = piece.partition(">")[2] if position else piece
        if skipping:
            if closing and tag == skipping:
                skipping = ""
            else:
                continue
        elif tag in hidden and not closing and not piece.partition(">")[0].endswith("/"):
            skipping = tag
            continue
        if tag in ("TD", "TH", "TE", "TU"):
            in_cell = not closing
            out.append(" | " if closing else "")
        elif in_cell and tag in ("P", "BR", "DIV"):
            out.append(" ")  # a paragraph inside a table cell stays on the row's line
        elif tag in ("P", "TR", "TITLE", "TABLE", "BR", "DIV", "LI", "PGBRK", "COVER-TITLE", "H1", "H2", "H3"):
            out.append("\n" if closing or tag in ("TR", "TABLE", "BR", "PGBRK") else "")
        # The files wrap long paragraphs; only tags end a line.
        out.append(re.sub(r"\s+", " ", unescape(body)))
    lines = []
    for line in "".join(out).split("\n"):
        line = re.sub(r"(?:\s*\|\s*)+$", "", re.sub(r"[ \u00a0]+", " ", line)).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def read_document(content: bytes) -> str:
    parts = []
    with _open_zip(content) as archive:
        # The report itself has the shortest name; attached audit reports add a number to it.
        for name in sorted(archive.namelist(), key=lambda n: (len(n), n)):
            if name.lower().endswith((".xml", ".html", ".htm")):
                text = document_text(_decode(archive.read(name)))
                if text:
                    parts.append(f"=== {name} ===\n{text}" if len(archive.namelist()) > 1 else text)
    return "\n\n".join(parts)


async def document(args: dict) -> dict[str, Any]:
    receipt = _digits(args.get("receiptNo"))
    if len(receipt) != 14:
        raise DartError("receiptNo는 14자리입니다. dart_filings 결과에 있습니다.")
    text = _documents.get(receipt)
    if text is None:
        content = await get_zip("document.xml", rcept_no=receipt)
        text = await asyncio.to_thread(read_document, content) if content else ""
        if text:
            _documents[receipt] = text
            while len(_documents) > DOCUMENT_CACHE_ENTRIES:
                _documents.popitem(last=False)
    out: dict[str, Any] = {"source": SOURCE_LABEL, "receiptNo": receipt, "url": viewer_url(receipt), "found": bool(text)}
    if not text:
        return {**out, "hint": "OpenDART에 이 공시의 원문 파일이 없습니다. 링크에서 확인하세요."}

    out["totalChars"] = len(text)
    limit = _int(args.get("maxChars"), DEFAULT_DOCUMENT_CHARS, 500, MAX_DOCUMENT_CHARS)
    offset = _int(args.get("offset"), 0, 0, len(text))
    find = str(args.get("find") or "").strip()
    if not find:
        end = min(len(text), offset + limit)
        out.update(offset=offset, text=text[offset:end])
        if end < len(text):
            out["nextOffset"] = end
        return out

    # Spaces are often put inside Korean headings ("매 출 액"), so allow them between letters.
    pattern = re.compile(r"[ \u3000]*".join(re.escape(letter) for letter in re.sub(r"\s", "", find)), re.IGNORECASE)
    matches, used, last_end = [], 0, offset
    count = 0
    for hit in pattern.finditer(text, offset):
        count += 1
        if hit.start() < last_end and matches:
            continue
        start, end = max(offset, hit.start() - 300), min(len(text), hit.end() + 700)
        if used + end - start > limit and matches:
            out["nextOffset"] = hit.start()
            break
        matches.append({"offset": start, "text": text[start:end]})
        used, last_end = used + end - start, end
    out.update(find=find, matchCount=count, matches=matches)
    if not matches:
        out["hint"] = "원문에서 찾지 못했습니다. 다른 낱말로 찾거나 find 없이 읽어 보세요."
    return out


# --- Tool calls ------------------------------------------------------------------------


async def company(args: dict) -> dict[str, Any]:
    profile, choice = await resolve_company(args)
    return {"source": SOURCE_LABEL, "found": True, "company": profile} if profile else choice or {}


HANDLERS = {
    "dart_company": company,
    "dart_financials": financials,
    "dart_shareholders": shareholders,
    "dart_filings": filings,
    "dart_document": document,
}


async def execute_tool(name: str, args: dict | None) -> Any:
    handler = HANDLERS.get(name)
    if not handler:
        raise DartError(f"Unknown tool: {name}")
    reply = await handler(args or {})
    if "candidates" in reply:  # so that the question can be asked again for the chosen company
        reply["request"] = {key: value for key, value in (args or {}).items() if key not in WHO}
    return reply


async def handle_dart_http(method: str, path: str, body: dict | None) -> JSONResponse:
    clean = path.strip("/")
    if method == "GET" and clean == "tools":
        return JSONResponse(DART_TOOLS)
    if method == "POST" and clean == "tools/call":
        tool = (body or {}).get("tool")
        if not tool:
            return mcp_err('Missing "tool" parameter', 400)
        try:
            return mcp_ok(await execute_tool(str(tool), (body or {}).get("arguments") or {}))
        except Exception as exc:
            print(f"❌ DART tool {tool}: {exc}")
            return mcp_err(str(exc), 500)
    return mcp_err("DART MCP endpoint not found", 404)


@dart_router.get("/tools")
async def list_tools():
    if not _api_key():
        return mcp_err("OPENDART_API_KEY is not set on tunneling-service", 503)
    return JSONResponse(DART_TOOLS)


@dart_router.post("/tools/call")
async def call_tool(request: Request):
    api_key = request.headers.get("X-Api-Key")
    if not api_key or not egdesk_api_key_is_registered(api_key):
        return mcp_err("Missing or invalid X-Api-Key (EGDesk tunnel key required)", 401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    return await handle_dart_http("POST", "tools/call", body)
