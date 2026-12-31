"""
Public bid, plan, contract and grant notices from many agencies — executed on the tunnel gateway.

DATA_GO_KR_API_KEY and SMES24_API_TOKEN live here, never on EGDesk desktop or customer apps. Every source
below except 중소벤처24 is a data.go.kr dataset approved on the first key, described as data in SOURCES and read by one shared fetcher.
Field and parameter names come from https://www.data.go.kr/data/<dataset>/openapi.do?format=md
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any
from xml.etree.ElementTree import Element, ParseError

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from g2b_windows import api_slots, fetch_newest
from gateway_security import egdesk_api_key_is_registered, safe_xml_fromstring
from kstartup_router import _service_key, mcp_err, mcp_ok

API_ROOT = "https://apis.data.go.kr/"
KST = timezone(timedelta(hours=9))
# EGDesk gives up after 60 seconds, but some agencies need longer (국고보조금 title searches take 17 seconds to over 45).
# The search answers within ANSWER_SECONDS; a slow request goes on, and its reply is saved for the next try.
ANSWER_SECONDS = 50.0
TIMEOUT = httpx.Timeout(240.0, connect=10.0)
MAX_ROWS = 100
MAX_DAYS = 92
G2B_MAX_DAYS = 31
# Several of these APIs allow only 100 calls a day for all EGDesk users together,
# so the same question within this time is answered from memory.
CACHE_SECONDS = 30 * 60
CACHE_ENTRIES = 200

CATEGORY_LABELS = {
    "goods": "물품",
    "service": "용역",
    "construction": "공사",
    "foreign": "외자",
    "etc": "기타",
    "domestic": "국내",
    "facility": "시설",
    "overseas": "국외",
    "local": "내자",
}


@dataclass(frozen=True)
class Dates:
    """How one API takes its search period."""

    kind: str  # ymd, g2b, iso, ym, months, year or none
    begin: str = ""
    end: str = ""
    # Days before and after today searched when no dates are given.
    default: tuple[int, int] = (13, 0)
    basis: str = "공고일"


@dataclass(frozen=True)
class Op:
    path: str
    # Our name -> API field, or several fields of which the first filled one is used.
    fields: dict[str, Any]
    dates: Dates | None = None  # when it differs from the source's
    title_param: str = ""
    agency_param: str = ""
    params: dict[str, str] = field(default_factory=dict)
    detail: str = ""
    detail_keys: tuple[str, ...] = ()
    oldest_first: bool = False  # the API lists oldest first, so the newest are on its last page


@dataclass(frozen=True)
class Source:
    group: str
    label: str
    agency: str
    kind: str
    dataset: int
    daily_calls: int | None  # None when the agency does not publish it
    base: str  # under API_ROOT, or a full address
    dates: Dates
    ops: dict[str, Op]
    params: dict[str, str] = field(default_factory=dict)
    key_param: str = "serviceKey"
    page_param: str = "pageNo"
    rows_param: str = "numOfRows"
    max_rows: int = MAX_ROWS
    paged: bool = True  # False when one reply holds the whole period
    key_env: str = ""  # when the key is not the data.go.kr one
    page_url: str = ""  # when it is not the data.go.kr page
    text_limit: int = 0  # cuts long texts, which stay whole under includeRaw


D2B_BID = {
    "number": "pblancNo",
    "round": "pblancOdr",
    "agency": "ornt",
    "posted": "pblancDate",
    "registrationDeadline": ("bidPartcptRegistClosDt", "bidRegistClosDt"),
    "deadline": "biddocPresentnClosDt",
    "opening": "opengDt",
    "method": "cntrctMth",
    "type": "busiDivs",
    "status": "pblancSe",
}
D2B_NEGOTIATION = {
    "number": "pblancNo",
    "round": "pblancOdr",
    "agency": "ornt",
    "deadline": "prqudoPresentnClosDt",
    "opening": "opengDt",
    "amount": "budgetAmount",
    "method": "bidMth",
    "type": "busiDivs",
    "status": "progrsSttus",
}
D2B_PLAN = {
    "agency": "ornt",
    "orderMonth": "orderPrearngeMt",
    "amount": "budgetAmount",
    "method": "cntrctMth",
    "status": "progrsSttus",
}
D2B_RESULT = {
    "number": "pblancNo",
    "round": "pblancOdr",
    "agency": "ornt",
    "opening": ("opengDt", "opengDate"),
    "method": "cntrctMth",
    "status": "bidResult",
}
D2B_CONTRACT = {
    "title": "cntrctNm",
    "number": "cntrctNo",
    "agency": "ornt",
    "posted": "cntrctDate",
    "amount": "cntrctAmnt",
    "winner": "cntrctEntrpsNm",
    "method": "cntrctMth",
    "type": "cntrctDivs",
    "status": "cntrctSttus",
}
G2B_SPEC = {
    "title": "prdctClsfcNoNm",
    "number": "bfSpecRgstNo",
    "agency": ("rlDminsttNm", "orderInsttNm"),
    "posted": ("rgstDt", "rcptDt"),
    "deadline": "opninRgstClseDt",
    "amount": "asignBdgtAmt",
    "type": "bsnsDivNm",
    "contact": "ofclTelNo",
    "url": "specDocFileUrl1",
}
G2B_PLAN = {
    "title": "bizNm",
    "number": "orderPlanUntyNo",
    "agency": "orderInsttNm",
    "posted": "nticeDt",
    "amount": "sumOrderAmt",
    "method": "cntrctMthdNm",
    "type": "bsnsDivNm",
    "contact": "telNo",
}
G2B_AWARD = {
    "title": "bidNtceNm",
    "number": "bidNtceNo",
    "round": "bidNtceOrd",
    "agency": "dminsttNm",
    "posted": ("rgstDt", "fnlSucsfDate"),
    "opening": "rlOpengDt",
    "amount": "sucsfbidAmt",
    "winner": "bidwinnrNm",
}
G2B_PRIVATE = {
    "title": "ntceNm",
    "number": "bidNtceNo",
    "round": "bidNtceOrd",
    "agency": "ntceInsttNm",
    "posted": "nticeDt",
    "deadline": "bidClseDt",
    "opening": "opengDt",
    "amount": ("asignBdgtAmt", "refAmt"),
    "method": "cntrctMthdNm",
    "status": "ntceDivNm",
    "contact": "ofclTelNo",
    "url": "ntceSpecDocUrl1",
}
G2B_PROCESS = {
    "title": ("bidNtceNm", "bfSpecBizNm", "orderBizNm"),
    "number": "bidNtceNo",
    "round": "bidNtceOrd",
    "agency": ("bidDminsttNm", "bfSpecDminsttNm", "orderInsttNm"),
    "posted": "bidNtceDt",
    "method": "cntrctCnclsMthdNm",
    "winner": "bidwinrInfoList",
    "contracts": "cntrctInfoList",
    "specNumber": "bfSpecRgstNo",
    "planNumber": "orderPlanNo",
}
KWATER_BID = {
    "title": "tndrPblancNm",
    "number": "tndrPbanno",
    "posted": "tndrPblancDe",
    "deadline": "tndrPblancEnddt",
    "amount": "tndrPlnprc",
    "method": "ctrmthdCdNm",
    "type": "cntrctDivNm",
    "status": "tndrStat",
    "contact": "intnChargerNm",
}
KWATER_RESULT = {
    "title": "tndrPblancNm",
    "number": "tndrPbanno",
    "posted": "tndrPblancDe",
    "opening": "cardPrcsDt",
    "amount": "scsbidAmt",
    "winner": "entrpsNm",
    "method": "ctrmthdNm",
    "type": "cntrctDivNm",
    "status": "cntrctPrgstsNm",
}
KWATER_SPEC = {
    "title": "tndrKndnm",
    "posted": "othbcStrtDe",
    "deadline": "othbcClosDe",
    "amount": "ordgAmt",
    "type": "cntrctDivNm",
    "contact": "bsnsChargerTelno",
}

G2B_DATES = Dates("g2b", "inqryBgnDt", "inqryEndDt", (6, 0), "등록일")
JSON_TYPE = {"type": "json"}
MONTHS = Dates("months", "searchDt", default=(0, 0), basis="공고월")
D2B = "1690000/"
G2B_SUFFIX = {"goods": "Thng", "service": "Servc", "construction": "Cnstwk", "foreign": "Frgcpt"}


def _g2b_ops(prefix: str, fields: dict[str, Any], title_param: str, agency_param: str, **extra: Any) -> dict[str, Op]:
    return {
        category: Op(f"{prefix}{suffix}PPSSrch", fields, title_param=title_param, agency_param=agency_param, **extra)
        for category, suffix in G2B_SUFFIX.items()
    }


# Left out because the published data stopped: 해외 방산 입찰정보 15158420 (2019, and it ignores the dates asked for),
# 수자원공사 발주계획 15102588 (nothing in the months of 2022-2026 tried on 2026-12-29).
SOURCES: dict[str, Source] = {
    # 방위사업청 국방전자조달 (D2B)
    "d2b-bids": Source(
        "defense", "D2B 입찰공고", "방위사업청", "bid", 15158416, 100, D2B + "BidPblancInfoService",
        Dates("ymd", "anmtDateBegin", "anmtDateEnd"),
        {
            "domestic": Op(
                "getDmstcCmpetBidPblancList", {**D2B_BID, "title": "bidNm", "amount": "bsicExpt"}, title_param="bidNm",
                detail="getDmstcCmpetBidPblancDetail",
                detail_keys=("demandYear", "orntCode", "dcsNo", "pblancNo", "pblancOdr"),
            ),
            "facility": Op(
                "getFcltyCmpetBidPblancList", {**D2B_BID, "title": "cntrwkNm", "amount": "baseAmnt"},
                title_param="cntrwkNm",
                detail="getFcltyCmpetBidPblancDetail",
                detail_keys=("pblancYear", "pblancSeCode", "pblancNo", "pblancOdr", "cntrwkNo", "orntCode"),
            ),
            "overseas": Op(
                "getOutnatnCmpetBidPblancList", {**D2B_BID, "title": "bsnsNm"},
                detail="getOutnatnCmpetBidPblancDetail",
                detail_keys=("pblancYear", "pblancNo", "pblancOdr", "dcsNo", "groupNo"),
            ),
        },
    ),
    "d2b-negotiations": Source(
        "defense", "D2B 공개수의 협상계획", "방위사업청", "bid", 15158416, 100, D2B + "BidPblancInfoService",
        Dates("ymd", "prqudoPresentnClosDateBegin", "prqudoPresentnClosDateEnd", (0, 30), "견적서 제출마감일"),
        {
            "domestic": Op(
                "getDmstcOthbcVltrnNtatPlanList", {**D2B_NEGOTIATION, "title": "othbcNtatNm"},
                title_param="othbcNtatNm",
                detail="getDmstcOthbcVltrnNtatPlanDetail",
                detail_keys=("demandYear", "orntCode", "dcsNo", "iemNo", "pblancNo", "pblancOdr", "ntatPlanDate"),
            ),
            "facility": Op(
                "getFcltyOthbcVltrnNtatPlanList", {**D2B_NEGOTIATION, "title": "cntrwkNm"}, title_param="othbcNtatNm",
                detail="getFcltyOthbcVltrnNtatPlanDetail",
                detail_keys=("orntCode", "cntrwkNo", "ntatPlanDate", "pblancNo", "pblancOdr"),
            ),
        },
    ),
    "d2b-plans": Source(
        "defense", "D2B 조달계획", "방위사업청", "plan", 15158418, 100, D2B + "PrcurePlanInfoService",
        Dates("ymd", "orderPrearngeMtBegin", "orderPrearngeMtEnd", (0, 90), "발주예정월"),
        {
            "domestic": Op(
                "getDmstcPrcurePlanList", {**D2B_PLAN, "title": "reprsntPrdlstNm", "number": "dcsNo"},
                title_param="reprsntPrdlstNm",
            ),
            "facility": Op(
                "getFcltyPrcurePlanList", {**D2B_PLAN, "title": "cntrwkNm", "number": "cntrwkNo"},
                title_param="cntrwkNm",
            ),
            "overseas": Op(
                "getOutnatnPrcurePlanList", {**D2B_PLAN, "title": "prdlstNm", "number": "prcureDemandNo"},
                dates=Dates("year", "demandYear", basis="요구년도"),
            ),
        },
    ),
    "d2b-results": Source(
        "defense", "D2B 입찰결과", "방위사업청", "result", 15158417, 100, D2B + "BidResultInfoService",
        Dates("ymd", "opengDateBegin", "opengDateEnd", basis="개찰일"),
        {
            "domestic": Op("getDmstcCmpetBidResultList", {**D2B_RESULT, "title": "bidNm"}, title_param="bidNm"),
            "facility": Op("getFcltyCmpetBidResultList", {**D2B_RESULT, "title": "cntrwkNm"}, title_param="cntrwkNm"),
            "overseas": Op("getOutnatnCmpetBidResultList", {**D2B_RESULT, "title": "bsnsNm"}, title_param="bsnsNm"),
        },
    ),
    "d2b-contracts": Source(
        "defense", "D2B 계약정보", "방위사업청", "contract", 15158419, 100, D2B + "CntrctInfoService",
        Dates("ymd", "cntrctDateBegin", "cntrctDateEnd", basis="계약일"),
        {
            "domestic": Op("getDmstcCntrctInfoList", D2B_CONTRACT, title_param="cntrctNm", oldest_first=True),
            "facility": Op("getFcltyCntrctInfoList", D2B_CONTRACT, title_param="cntrctNm", oldest_first=True),
            "overseas": Op("getOutnatnCntrctInfoList", D2B_CONTRACT),
        },
    ),
    "d2b-agencies": Source(
        "defense", "D2B 발주기관 코드", "방위사업청", "code", 15158489, 100, D2B + "CodeInqireService",
        Dates("none", basis=""),
        {"": Op("getOrntCodeList", {"title": "codeNm", "number": "code"}, title_param="codeNm")},
    ),
    # 조달청 나라장터
    "g2b-specs": Source(
        "procurement", "나라장터 사전규격", "조달청", "spec", 15129437, 1000, "1230000/ao/HrcspSsstndrdInfoService",
        G2B_DATES,
        _g2b_ops("getPublicPrcureThngInfo", G2B_SPEC, "prdctClsfcNoNm", "dminsttNm", params={"inqryDiv": "1"}),
        JSON_TYPE,
    ),
    "g2b-plans": Source(
        "procurement", "나라장터 발주계획", "조달청", "plan", 15129462, 1000, "1230000/ao/OrderPlanSttusService",
        Dates("g2b", "inqryBgnDt", "inqryEndDt", (6, 0), "게시일"),
        _g2b_ops("getOrderPlanSttusList", G2B_PLAN, "bizNm", "orderInsttNm"),
        JSON_TYPE,
    ),
    "g2b-private": Source(
        "procurement", "누리장터 민간입찰공고", "조달청", "bid", 15129456, 1000, "1230000/ao/PrvtBidNtceService",
        G2B_DATES,
        {
            category: Op(
                f"getPrvtBidPblancListInfo{suffix}PPSSrch", G2B_PRIVATE, title_param="bidNtceNm",
                agency_param="ntceInsttNm", params={"inqryDiv": "1"},
            )
            for category, suffix in {"goods": "Thng", "service": "Servc", "construction": "Cnstwk", "etc": "Etc"}.items()
        },
        JSON_TYPE,
    ),
    "g2b-awards": Source(
        "procurement", "나라장터 낙찰정보", "조달청", "result", 15129397, 1000, "1230000/as/ScsbidInfoService",
        G2B_DATES,
        _g2b_ops("getScsbidListSttus", G2B_AWARD, "bidNtceNm", "dminsttNm", params={"inqryDiv": "1"}),
        JSON_TYPE,
    ),
    "g2b-process": Source(
        "procurement", "나라장터 계약과정", "조달청", "process", 15129459, 1000,
        "1230000/ao/CntrctProcssIntgOpenService",
        Dates("none", basis="입찰공고번호 (noticeNo)"),
        {
            category: Op(f"getCntrctProcssIntgOpen{suffix}", G2B_PROCESS, params={"inqryDiv": "1"})
            for category, suffix in G2B_SUFFIX.items()
        },
        JSON_TYPE,
    ),
    # 공공기관 자체 입찰
    "kwater-bids": Source(
        "corporations", "수자원공사 입찰공고", "한국수자원공사", "bid", 15101635, 10000, "B500001/ebid/tndr3",
        MONTHS,
        {
            "goods": Op("gdsList", KWATER_BID),
            "service": Op("servcList", KWATER_BID),
            "construction": Op("cntrwkList", KWATER_BID),
            "local": Op("dmscptList", KWATER_BID),
        },
        {"_type": "json"},
    ),
    "kwater-specs": Source(
        "corporations", "수자원공사 사전규격", "한국수자원공사", "spec", 15101628, 10000, "B500001/ebid/stndrd3",
        MONTHS,
        {"goods": Op("gdsList", KWATER_SPEC), "service": Op("servcList", KWATER_SPEC)},
        {"_type": "json"},
    ),
    "kwater-results": Source(
        "corporations", "수자원공사 입찰결과", "한국수자원공사", "result", 15101635, 10000, "B500001/ebid/tndr3",
        MONTHS,
        {
            category: Op("rstList", KWATER_RESULT, params={"cntrctDivCd": code})
            for category, code in {"goods": "4", "service": "2", "construction": "1", "local": "3"}.items()
        },
        {"_type": "json"},
    ),
    "lh-bids": Source(
        "corporations", "LH 입찰공고", "한국토지주택공사", "bid", 15159012, 1000, "B552555/OpenBidInfoList",
        Dates("ymd", "tndrbidRegDtStart", "tndrbidRegDtEnd"),
        {
            "": Op(
                "getOpenBidInfo",
                {
                    "title": "bidnmKor",
                    "number": "bidNum",
                    "round": "bidDegree",
                    "posted": "tndrbidRegDt",
                    "deadline": "tndrdocAcptEndDtm",
                    "opening": "openDtm",
                    "amount": ("presmtPrc", "fdmtlAmt"),
                    "method": "tndrCtrctMedCd",
                    "type": "cstrtnJobGbNm",
                    "status": "bidProgrsStatus",
                },
                oldest_first=True,
            )
        },
    ),
    "lh-specs": Source(
        "corporations", "LH 사전규격", "한국토지주택공사", "spec", 15159011, 1000, "B552555/OpenAdvcinfoReqList",
        Dates("ymd", "opinionRegEndDtmStart", "opinionRegEndDtmEnd", (0, 30), "의견등록 마감일"),
        {
            "": Op(
                "getOpenAdvcinfoReqList",
                {
                    "title": ("inadvcStddztNm", "gdsnm"),
                    "deadline": "opinionRegEndDtm",
                    "amount": "assignBudgetAmt",
                    "type": "cstrtnJobGbNm",
                    "contact": "chpsnTelNum",
                },
            )
        },
    ),
    "lh-plans": Source(
        "corporations", "LH 발주계획", "한국토지주택공사", "plan", 15159013, 1000, "B552555/OpenOrdergPlanLis",
        Dates("ym", "orderExpectYmStart", "orderExpectYmEnd", (0, 90), "발주예정월"),
        {
            "": Op(
                "getOpenOrdergPlanLis",
                {
                    "title": "bsnsNm",
                    "posted": "aprvlDt",
                    "orderYear": "orderExpectYr",
                    "orderMonth": "orderExpectMonth",
                    "amount": "cstrtnSumAmt",
                    "method": "odrplanCtrctMedNm",
                    "type": "cstrtnJobGbNm",
                    "contact": "odrplanChpsnTelNum",
                },
            )
        },
    ),
    "kospo-bids": Source(
        "corporations", "남부발전 입찰공고", "한국남부발전", "bid", 15125329, 10000, "B552520/BidsInfo",
        Dates("ymd", "strSdate", "strEdate"),
        {
            "": Op(
                "getDataService",
                {
                    "title": "title",
                    "number": "announceno",
                    "posted": "annday3",
                    "deadline": ("subedt3", "deadl2", "appledt3", "rauedt4"),
                    "opening": "execdt2",
                    "amount": ("estprc12", "estprc3", "estbas3", "startprc4"),
                    "type": "category",
                    "contact": "ofcphn",
                },
            )
        },
    ),
    "kdhc-bids": Source(
        "corporations", "지역난방공사 입찰정보", "한국지역난방공사", "bid", 15157869, 1000, "B550373/kdhcbidding2",
        Dates("ymd", "startDate", "endDate", basis="조회일"),
        {
            "": Op(
                "bidding2",
                {
                    "title": "caseNm",
                    "number": "bidAnnoNo",
                    "round": "bidChasu",
                    "posted": "regiDt",
                    "opening": "bidDt",
                    "type": "bidGbn",
                    "status": "status",
                },
            )
        },
    ),
    "koica-bids": Source(
        "corporations", "KOICA 입찰공고", "한국국제협력단", "bid", 15158380, 10000, "B260003/PrcureService",
        Dates("year", "P_YEAR", basis="연도"),
        {
            "": Op(
                "getBidPblancInfoList",
                {
                    "title": "BID_NM",
                    "number": "PBLANC_NO",
                    "round": "PBLANC_ODR",
                    "amount": "BID_LMT_AMOUNT",
                    "method": "CNTRCT_MTH_NM",
                    "type": "PRCURE_SE_NM",
                    "status": "BID_PROGRS_STTUS_NM",
                    "url": "BID_POP_OUT_URL",
                },
                oldest_first=True,
            )
        },
        page_param="P_PAGE_NO", rows_param="P_PAGE_SIZE",
    ),
    "koica-plans": Source(
        "corporations", "KOICA 발주계획", "한국국제협력단", "plan", 15158380, 10000, "B260003/PrcureService",
        Dates("year", "P_YEAR", basis="연도"),
        {
            "": Op(
                "getOrprPlanInfoList",
                {
                    "title": "BSNS_NM",
                    "department": "DEPT_NM",
                    "orderMonth": "ORPR_ERA_YM",
                    "amount": "BID_LMT_AMOUNT",
                    "country": "RECIPCONTY_NM",
                    "summary": "BID_SCOPE_CN",
                },
            )
        },
        page_param="P_PAGE_NO", rows_param="P_PAGE_SIZE",
    ),
    "koica-contracts": Source(
        "corporations", "KOICA 수의계약", "한국국제협력단", "contract", 15158380, 10000, "B260003/PrcureService",
        Dates("year", "P_YEAR", basis="연도"),
        {
            "": Op(
                "getVltrnCntrctList",
                {
                    "title": "CNTRCT_NM",
                    "number": "CNTRCT_NO",
                    "posted": "CNTRCT_DE",
                    "amount": "CNTRCT_AMOUNT",
                    "winner": "ENTRPS_NM",
                    "method": "CNTRCT_MTH_CD_NM",
                    "type": "PRCURE_SE_CD_NM",
                    "url": "CONT_POP_OUT_URL",
                },
                oldest_first=True,
            )
        },
        page_param="P_PAGE_NO", rows_param="P_PAGE_SIZE",
    ),
    # 지원사업·공모
    "msit-calls": Source(
        "grants", "과기정통부 사업공고", "과학기술정보통신부", "grant", 15074634, 10000, "1721000/msitannouncementinfo",
        Dates("none", basis="최신순"),
        {
            "": Op(
                "businessAnnouncMentList",
                {
                    "title": "subject",
                    "department": "deptName",
                    "posted": "pressDt",
                    "contact": "managerTel",
                    "url": "viewUrl",
                },
            )
        },
        {"returnType": "json"}, key_param="ServiceKey",
        max_rows=10,  # it sends 10 whatever is asked
    ),
    "subsidies": Source(
        "grants", "국고보조금 공모사업", "보조금통합포털", "grant", 15156853, 10000, "1051000/MoefOpenAPI2025",
        Dates("year", "bsnsyear", basis="사업연도"),
        {
            "": Op(
                "T_OPD_ASBS_PBNS_UNITY",
                {
                    "title": ("PBLANC_NM", "DDTLBZ_NM", "DTLBZ_NM"),
                    "agency": "JRSD_NM",
                    "department": "DLVPL_NM",
                    "posted": "PBLANC_BEGIN_DE",
                    "start": "RCEPT_BEGIN_DE",
                    "deadline": ("RCEPT_END_DE", "PBLANC_END_DE"),
                    "amount": "SPORT_BGAMT",
                    "target": "SPORT_TRGET_CN",
                    "summary": "SPORT_CN_DC",
                    "url": ("PBLANC_POPUP_URL", "BSNS_POPUP_URL"),
                },
                title_param="pblanc_nm", agency_param="jrsd_nm",
            )
        },
        {"resultType": "json"},
    ),
    "mss-calls": Source(
        "grants", "중소벤처기업부 사업공고", "중소벤처기업부", "grant", 15113297, 100, "1421000/mssBizService_v2",
        Dates("iso", "startDate", "endDate", (30, 0), "등록일"),
        {
            "": Op(
                "getbizList_v2",
                {
                    "title": "title",
                    "number": "itemId",
                    "department": "writerPosition",
                    "start": "applicationStartDate",
                    "deadline": "applicationEndDate",
                    "contact": "writerPhone",
                    "url": "viewUrl",
                },
            )
        },
    ),
    "sme-distribution": Source(
        "grants", "중소기업 판로 지원사업", "한국중소벤처기업유통원", "grant", 15163956, 100, "B555280/sprtBizInfos1",
        Dates("year", "sprtBizYr", basis="사업연도"),
        {
            "": Op(
                "getSprtBizInfos1",
                {
                    "title": "sprtBizNm",
                    "number": "sprtBizCd",
                    "department": "operInstNm",
                    "start": "rcritBgngYmd",
                    "deadline": "rcritEndYmd",
                    "target": "sprtBizTrgtNm",
                    "region": "sprtBizCtpvNm",
                    "type": "sprtBizTyNm",
                    "status": "progrsSttusNm",
                    "summary": "sprtBizPurpose",
                    "url": "sprtBizUrl",
                },
                oldest_first=True,
            )
        },
    ),
    "kospo-support": Source(
        "grants", "남부발전 중소기업지원 공모", "한국남부발전", "grant", 15125344, 10000, "B552520/RndContest",
        Dates("ymd", "strSdate", "strEdate", (30, 0), "조회일"),
        {
            "": Op(
                "getDataService",
                {
                    "title": ("title", "biznm"),
                    "number": "cid",
                    "posted": "regdate",
                    "start": "sdate",
                    "deadline": "edate",
                },
            )
        },
    ),
    # The token comes from the agency itself: portal.smes.go.kr > 고객지원 > 데이터 개방 > 인증키 신청.
    "smes24-calls": Source(
        "grants", "중소벤처24 통합 공고", "중소기업기술정보진흥원", "grant", 15113191, None,
        "https://portal.smes.go.kr/ione-gw/api/pblanc",
        Dates("ymd", "strDt", "endDt", (30, 0), "조회일"),
        {
            "": Op(
                "list",
                {
                    "title": ("pblancNm", "detailBsnsNm"),
                    "number": "pblancSeq",
                    "agency": "sportInsttNm",
                    "department": "refrncDept",
                    "system": "cntcInsttNm",
                    "posted": "creatDt",
                    "start": "pblancBgnDt",
                    "deadline": "pblancEndDt",
                    "type": ("sportType", "bizType"),
                    "region": "areaNm",
                    "companySize": "cmpScale",
                    "companyAge": "ablbiz",
                    "target": "sportTrget",
                    "summary": ("policyCnts", "sportCnts"),
                    "contact": "refrncTel",
                    "url": ("pblancDtlUrl", "reqstLinkInfo"),
                },
            )
        },
        {"html": "no"}, key_param="token", paged=False, key_env="SMES24_API_TOKEN",
        page_url="https://portal.smes.go.kr/home/cs/opndata/UI_USR_L_210/supportBusinessInfoApi",
        text_limit=400,
    ),
}

# Readable names for the D2B detail answers.
DETAIL_LABELS = {
    "pblancSe": "공고구분", "pblancNo": "공고번호", "pblancOdr": "공고차수", "pblancDate": "공고일자",
    "pblancYear": "공고년도", "demandYear": "요구년도", "pblictInstt": "게재기관", "ornt": "발주기관",
    "bidNm": "입찰명", "cntrwkNm": "공사명", "bsnsNm": "사업명", "othbcNtatNm": "공개협상명",
    "dcsNo": "판단번호", "cntrwkNo": "공사번호", "g2bPblancNo": "G2B공고번호", "g2bPblancOdr": "G2B공고차수",
    "excutTy": "집행유형", "bidStle": "입찰형태", "ntatStle": "협상형태", "bidMedia": "입찰매체",
    "cntrctMth": "계약방법", "bidMth": "총액제/단가제", "cntrctKnd": "계약종류", "sucbidrDecsnMth": "낙찰자결정방법",
    "budgetAmount": "예산금액", "totAmount": "총금액", "amnt": "총금액", "estmPrce": "추정가격",
    "bsisPreparPc": "기초예비가격", "scsbidLwltRt": "낙찰하한율", "asessRtLwlt": "사정률하한",
    "asessRtUplmt": "사정률상한", "bidPartcptRegistClosDt": "입찰참가등록마감", "bidRegistClosDt": "입찰등록마감",
    "bidPartcptReqstClosDt": "입찰참가신청마감", "biddocPresentnClosDt": "입찰서제출마감",
    "prqudoPresentnClosDt": "견적서제출마감", "prdctnAbltyPresentnClosDt": "생산능력제출마감",
    "preaudtClosDt": "사전심사마감", "opengDt": "개찰일시", "bidPlace": "입찰장소", "ntatPlace": "협상장소",
    "othbcNtatPlace": "공개협상장소", "bsnsDcMeetngDt": "사업설명회일시", "bsnsDcMeetngPlace": "사업설명회장소",
    "sptDcMeetngDt": "현장설명회일시", "sptDcMeetngPlace": "현장설명회장소", "lcnsLmttList": "면허제한",
    "areaLmttList": "지역제한", "industClList": "산업분류", "prdlstCode": "품목코드", "prdlstNm": "품목명",
    "prdlstCo": "품목수", "copertnOutsrcFlflMthd": "공동도급이행방식", "orgnlbudgtDedt": "본조납기",
    "ntndbtDedt": "국채납기", "lc": "위치", "scale": "규모", "cntrwkSe": "공사구분", "cntrwkPd": "공사기간",
    "cntrwkSumry": "공사개요", "chargerNm": "담당자", "chargerCttpc": "담당자연락처",
    "anucNumb": "입찰공고번호", "anucTypeNm": "공고형태", "bidNameKor": "공고명(국문)", "bidNameEng": "공고명(영문)",
    "bidFrom": "입찰기간 시작", "bidTo": "입찰기간 종료", "orderOrgan": "발주기관", "orgPlaceNm": "국가",
    "regionNm": "권역", "prctName": "품목", "prctDivsNm": "품목구분", "prctQnty": "대표품목수량",
    "totQnty": "총수량", "unitNm": "단위", "currUnitNm": "화폐", "wtSectCodeNm": "무기체계대분류",
    "wtSectSubCodeNm": "무기체계중분류", "wtSectSubcCodeNm": "무기체계소분류", "oriUrl": "원문 URL",
    "charName": "담당자", "infoCharTelno": "담당자연락처", "note": "비고",
}  # fmt: skip

GROUPS = {
    "defense": (
        "notices_defense",
        "방위사업청 국방전자조달(D2B) 입찰공고, 공개수의, 조달계획, 입찰결과, 계약. "
        "하루 호출 한도가 기능별 100회로 매우 적으니 같은 검색을 반복하지 마세요.",
    ),
    "procurement": (
        "notices_procurement",
        "나라장터 사전규격, 발주계획, 낙찰정보, 계약과정과 누리장터 민간입찰. "
        "일반 입찰공고는 bidnotice_*, 체결된 계약은 koneps_*를 쓰세요. 기간은 최대 31일.",
    ),
    "corporations": (
        "notices_corporations",
        "나라장터가 아닌 자체 전자조달의 공고: 수자원공사, LH, 남부발전, 지역난방공사, KOICA.",
    ),
    "grants": (
        "notices_grants",
        "부처·기관 지원사업 공모: 과학기술정보통신부(R&D·AI), 국고보조금, 중소벤처기업부, 유통원, 남부발전, "
        "중소벤처24(SMTECH·IRIS 등 여러 기관 공고 통합). "
        "기업마당은 bizinfo_*, 창업은 kstartup_*를 쓰세요.",
    ),
}
GROUP_OF_TOOL = {tool: group for group, (tool, _) in GROUPS.items()}


def _search_tool(group: str) -> dict[str, Any]:
    name, purpose = GROUPS[group]
    sources = {key: source for key, source in SOURCES.items() if source.group == group}
    listing = "; ".join(
        f"{key}={source.label}" + (f" [{source.dates.basis} 기준]" if source.dates.basis else "")
        for key, source in sources.items()
    )
    properties: dict[str, Any] = {
        "source": {"type": "string", "enum": list(sources), "description": listing},
        "title": {"type": "string", "description": "공고명·사업명 키워드"},
        "agency": {"type": "string", "description": "발주·소관기관명"},
        "startDate": {"type": "string", "description": "YYYYMMDD. 비우면 자료별 기본 기간"},
        "endDate": {"type": "string", "description": "YYYYMMDD"},
        "openOnly": {"type": "boolean", "description": "마감된 공고 제외, 마감일순. 마감일이 없는 자료는 남깁니다"},
        "page": {"type": "integer"},
        "display": {"type": "integer", "description": "분류당 결과 수 (기본 20, 최대 100)"},
        "includeRaw": {"type": "boolean", "description": "기관이 준 원본 항목 전체 포함"},
    }
    categories = list(dict.fromkeys(key for source in sources.values() for key in source.ops if key))
    if categories:
        labels = ", ".join(f"{key}={CATEGORY_LABELS[key]}" for key in categories)
        properties["category"] = {
            "type": "string",
            "enum": categories,
            "description": f"{labels}. 비우면 해당 자료의 모든 분류를 조회",
        }
    if group == "procurement":
        properties["noticeNo"] = {"type": "string", "description": "입찰공고번호. g2b-process에 필수"}
    return {
        "name": name,
        "description": purpose + " 결과가 없다고 공고가 없다는 증거는 아닙니다.",
        "inputSchema": {"type": "object", "properties": properties, "required": ["source"]},
    }


NOTICES_TOOLS = [
    {
        "name": "notices_sources",
        "description": "notices_* 도구의 자료 목록: 기관, 분류, 날짜 기준, 하루 호출 한도. API를 호출하지 않습니다.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    *(_search_tool(group) for group in GROUPS),
    {
        "name": "notices_detail",
        "description": (
            "D2B 공고 상세 (면허·지역제한, 추정가격, 설명회, 담당자 등). "
            "notices_defense 결과 항목의 ref를 그대로 넣으세요. 하루 100회 한도."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"ref": {"type": "object", "description": "검색 결과 항목의 ref"}},
            "required": ["ref"],
        },
    },
]

notices_router = APIRouter(prefix="/notices", tags=["PublicNotices"])


# ---------------------------------------------------------------- reading answers


def _norm_key(key: str) -> str:
    return key.replace("_", "").lower()


def _xml_to_data(node: Element) -> Any:
    children = list(node)
    if not children:
        return (node.text or "").strip()
    data: dict[str, Any] = {}
    for child in children:
        value = _xml_to_data(child)
        if child.tag not in data:
            data[child.tag] = value
        elif isinstance(data[child.tag], list):
            data[child.tag].append(value)
        else:
            data[child.tag] = [data[child.tag], value]
    return data


def _find(data: Any, *names: str) -> str:
    """First filled plain value stored under one of these keys, at any depth."""
    if isinstance(data, list):
        for value in data:
            if found := _find(value, *names):
                return found
        return ""
    if not isinstance(data, dict):
        return ""
    for key, value in data.items():
        if _norm_key(key) in names and not isinstance(value, (dict, list)) and value not in (None, ""):
            return str(value).strip()
    return _find([value for key, value in data.items() if _norm_key(key) not in ("item", "items")], *names)


def _rows(data: Any) -> list[dict[str, Any]]:
    """Every record under an `item` key, or a plain `items` list."""
    if isinstance(data, list):
        return [row for value in data for row in _rows(value)]
    if not isinstance(data, dict):
        return []
    rows: list[dict[str, Any]] = []
    for key, value in data.items():
        if _norm_key(key) == "item":
            rows += [row for row in (value if isinstance(value, list) else [value]) if isinstance(row, dict)]
        elif nested := _rows(value):
            rows += nested
        elif _norm_key(key) in ("items", "data") and isinstance(value, list):
            rows += [row for row in value if isinstance(row, dict)]
    return rows


def _limit_error(source: Source) -> RuntimeError:
    if source.daily_calls is None:
        return RuntimeError(f"{source.label}: 호출 한도를 넘었습니다. 나중에 다시 시도하세요.")
    return RuntimeError(
        f"{source.label}: 오늘 호출 한도({source.daily_calls:,}회)를 모두 썼습니다. 내일 다시 시도하세요."
    )


def _access_error(source: Source) -> RuntimeError:
    if source.key_env:
        return RuntimeError(f"{source.label}: 기관이 인증키를 거부했습니다. 인증키 확인: {source.page_url}")
    return RuntimeError(
        f"{source.label}: data.go.kr가 인증키를 거부했습니다. 승인 직후에는 최대 하루가 걸릴 수 있습니다. "
        f"활용신청 확인: https://www.data.go.kr/data/{source.dataset}/openapi.do"
    )


class RangeError(RuntimeError):
    """The API refused the period as too long."""


def parse_reply(source: Source, status: int, text: str) -> dict[str, Any]:
    raw = (text or "").lstrip("\ufeff \t\r\n")
    if raw[:1] in ("{", "["):
        # 보조금통합포털 leaves XML wrappers inside its JSON texts.
        raw = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", raw, flags=re.S)
    data: Any = None
    try:
        data = json.loads(raw) if raw[:1] in ("{", "[") else _xml_to_data(safe_xml_fromstring(raw))
    except (json.JSONDecodeError, ParseError):
        pass

    # Refusals by the data.go.kr gateway itself.
    reason = _find(data, "returnreasoncode")
    refusal = f"{reason} {_find(data, 'returnauthmsg')} {_find(data, 'errmsg')}" if data else raw[:200]
    if status == 429 or reason == "22" or "LIMITED_NUMBER" in refusal or "quota" in refusal.lower():
        raise _limit_error(source)
    if status in (401, 403) or reason in ("20", "30", "31", "32") or "SERVICE_KEY" in refusal:
        raise _access_error(source)
    if status >= 400 or reason:
        raise RuntimeError(f"{source.label} API 오류 (HTTP {status}): {refusal.strip()[:160]}")
    if not isinstance(data, (dict, list)):
        raise RuntimeError(f"{source.label} API가 읽을 수 없는 응답을 보냈습니다.")

    rows = _rows(data)
    code, message = _find(data, "resultcode", "resultcd"), _find(data, "resultmsg")
    no_data = code in ("03", "3", "INFO-200") or "NODATA" in re.sub(r"[\s_]", "", message.upper())
    fine = not code or not code.strip("0") or re.search(r"NORMAL|SUCCESS|^OK$|정상|성공", message, re.I)
    if not rows and not no_data and not fine:
        kind = RangeError if code == "07" else RuntimeError
        raise kind(f"{source.label} API 오류 ({code}): {message or '설명 없음'}")
    # A failure can arrive in a shape with no code at all; do not report that as "no notices".
    if not rows and not code and not _find(data, "totalcount", "totalcnt"):
        raise RuntimeError(f"{source.label} API 응답 형식을 알 수 없습니다.")
    total = _find(data, "totalcount", "totalcnt")
    return {"totalCount": int(total) if total.isdigit() else len(rows), "items": rows}


_cache: OrderedDict[tuple, tuple[float, dict[str, Any]]] = OrderedDict()


_pending: dict[tuple, asyncio.Task] = {}
# One slow agency must not hold up the others.
_agency_slots: dict[str, asyncio.Semaphore] = {}


def _slots(source: Source) -> asyncio.Semaphore:
    if source.agency == "조달청":
        return api_slots
    return _agency_slots.setdefault(source.agency, asyncio.Semaphore(6))


async def _request(source: Source, path: str, params: dict[str, Any], cache_key: tuple) -> dict[str, Any]:
    key = (os.getenv(source.key_env) or "").strip() if source.key_env else _service_key()
    if not key:
        raise RuntimeError(f"{source.label}: {source.key_env or 'DATA_GO_KR_API_KEY'} is not set on tunneling-service.")
    root = "" if source.base.startswith("https://") else API_ROOT
    async with _slots(source), httpx.AsyncClient(follow_redirects=False, timeout=TIMEOUT) as client:
        for last_try in (False, True):
            try:
                response = await client.get(f"{root}{source.base}/{path}", params={source.key_param: key, **params})
                break
            except httpx.HTTPError as exc:
                if isinstance(exc, httpx.ConnectTimeout) and not last_try:
                    continue  # it never arrived, so it does not count toward the daily limit
                # The exception text can hold the address, and the address holds the key.
                raise RuntimeError(f"{source.label} API가 응답하지 않습니다 ({type(exc).__name__}).") from None
    reply = parse_reply(source, response.status_code, response.text)
    _cache[cache_key] = (time.monotonic(), reply)
    _cache.move_to_end(cache_key)
    while len(_cache) > CACHE_ENTRIES:
        _cache.popitem(last=False)
    return reply


async def call_api(source: Source, path: str, params: dict[str, Any]) -> dict[str, Any]:
    cache_key = (source.base, path, *sorted((name, str(value)) for name, value in params.items()))
    hit = _cache.get(cache_key)
    if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1]
    task = _pending.get(cache_key)
    if not task:
        task = _pending[cache_key] = asyncio.create_task(_request(source, path, params, cache_key))

        def finished(done: asyncio.Task) -> None:
            _pending.pop(cache_key, None)
            if not done.cancelled():
                done.exception()  # nobody may be waiting any more

        task.add_done_callback(finished)
    return await asyncio.shield(task)  # the request goes on when the search stops waiting


async def _in_time(source: Source, work: Any) -> Any:
    try:
        return await asyncio.wait_for(work, ANSWER_SECONDS)
    except asyncio.TimeoutError:
        raise RuntimeError(
            f"{source.label} API가 느려 아직 답을 기다리는 중입니다. "
            "1~2분 뒤 같은 검색을 그대로 한 번 더 하면 저장된 답을 받을 수 있습니다."
        ) from None


# ---------------------------------------------------------------- one record


def _when(raw: Any) -> str:
    """Dates as 2026-12-29 or 2026-12-29 14:00, and months as 2026-12. Other text stays as it is."""
    text = str(raw or "").strip()
    digits = re.sub(r"\D", "", text)
    for length, given, shown in ((12, "%Y%m%d%H%M", "%Y-%m-%d %H:%M"), (8, "%Y%m%d", "%Y-%m-%d"), (6, "%Y%m", "%Y-%m")):
        if len(digits) >= length:
            try:
                return datetime.strptime(digits[:length], given).strftime(shown)
            except ValueError:
                continue
    return text


def _amount(raw: Any) -> int | None:
    try:
        value = round(float(re.sub(r"[,\s원]", "", str(raw))))
    except (ValueError, OverflowError):
        return None
    return value or None


def _url(raw: Any) -> str:
    text = str(raw or "").strip().replace("&amp;", "&")
    if text.startswith("www."):
        text = f"https://{text}"
    return text if re.match(r"https?://", text, re.I) else ""


def _is_open(item: dict[str, Any], now: datetime) -> bool | None:
    status = item.get("status", "")
    if "취소" in status:
        return False
    if item.get("deadline", "9999") < item.get("start", ""):
        return None  # a typing mistake at the agency, such as last year's number in January
    deadlines = [
        value if len(value) > 10 else f"{value} 23:59"
        for value in (item.get("registrationDeadline", ""), item.get("deadline", ""))
        if re.match(r"\d{4}-\d\d-\d\d", value)
    ]
    if deadlines:
        return min(deadlines) >= now.strftime("%Y-%m-%d %H:%M")
    return False if re.search(r"마감|종료|유찰|낙찰|완료|개찰", status) else None


DATE_FIELDS = {"posted", "start", "registrationDeadline", "deadline", "opening"}


def normalize(source_id: str, category: str, row: dict[str, Any], now: datetime) -> dict[str, Any]:
    source = SOURCES[source_id]
    op = source.ops[category]
    values = {_norm_key(key): value for key, value in row.items() if not isinstance(value, (dict, list))}

    def pick(names: Any) -> str:
        for name in (names,) if isinstance(names, str) else names:
            value = str(values.get(_norm_key(name)) or "").strip()
            if value and value != "-":
                return value
        return ""

    item: dict[str, Any] = {"title": "", "agency": source.agency}
    for name, api_names in op.fields.items():
        value: Any = pick(api_names)
        if name in DATE_FIELDS:
            value = _when(value)
        elif name == "amount":
            value = _amount(value)
        elif name == "url":
            value = _url(value)
        elif source.text_limit and len(value) > source.text_limit:
            value = value[: source.text_limit].rstrip() + "…"
        if value not in ("", None):
            item[name] = value
    if "orderYear" in item:
        item["orderMonth"] = f"{item.pop('orderYear')}-{str(item.get('orderMonth', '')).zfill(2)}"
    elif "orderMonth" in item:
        item["orderMonth"] = _when(item["orderMonth"])[:7]
    item["title"] = item["title"] or item.get("number", "")  # overseas D2B contracts have no name
    if category:
        item["category"] = CATEGORY_LABELS[category]
    if source.kind in ("bid", "spec", "grant"):
        item["isOpen"] = _is_open(item, now)
    if op.detail:
        item["ref"] = {"source": source_id, "category": category, **{key: pick(key) for key in op.detail_keys}}
    return item


# ---------------------------------------------------------------- searching


def _parse_day(raw: Any, name: str) -> date | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(re.sub(r"\D", "", text), "%Y%m%d").date()
    except ValueError:
        raise RuntimeError(f"{name}는 YYYYMMDD 형식이어야 합니다: {text[:20]}") from None


def _number(raw: Any, default: int, highest: int) -> int:
    try:
        return max(1, min(int(raw), highest))
    except (TypeError, ValueError):
        return default


def _period(rule: Dates, args: dict, today: date) -> tuple[date, date]:
    start, end = _parse_day(args.get("startDate"), "startDate"), _parse_day(args.get("endDate"), "endDate")
    before, after = rule.default
    limit = G2B_MAX_DAYS if rule.kind == "g2b" else MAX_DAYS
    if start is None and end is None:
        start, end = today - timedelta(days=before), today + timedelta(days=after)
    elif end is None:
        end = min(max(start, today + timedelta(days=after)), start + timedelta(days=limit - 1))
    elif start is None:
        start = end - timedelta(days=before + after)
    if end < start:
        start, end = end, start
    if rule.kind not in ("year", "none") and (end - start).days + 1 > limit:
        raise RuntimeError(f"조회기간은 최대 {limit}일입니다. startDate/endDate를 줄이세요.")
    return start, end


def _add_months(day: date, months: int) -> date:
    index = day.year * 12 + day.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def _queries(source_id: str, category: str, rule: Dates, start: date, end: date) -> list[dict[str, str]]:
    """Request parameters for the period. Month-by-month APIs need one request for each month."""
    if rule.kind == "none":
        return [{}]
    if rule.kind == "year":
        return [{rule.begin: str(end.year)}]
    if rule.kind == "months":
        count = (end.year - start.year) * 12 + end.month - start.month + 1
        return [{rule.begin: f"{_add_months(end, -back):%Y%m}"} for back in range(count)]
    form = {"ymd": "%Y%m%d", "iso": "%Y-%m-%d", "ym": "%Y%m", "g2b": "%Y%m%d"}[rule.kind]
    tails = ("0000", "2359") if rule.kind == "g2b" else ("", "")
    query = {rule.begin: f"{start:{form}}{tails[0]}", rule.end: f"{end:{form}}{tails[1]}"}
    if (source_id, category) == ("d2b-bids", "overseas"):
        # This one insists on opening dates, which come after the notice date.
        query |= {"opengDateBegin": f"{start:%Y%m%d}", "opengDateEnd": f"{end + timedelta(days=90):%Y%m%d}"}
    return [query]


async def _fetch_list(fetch, query: dict, page_param: str, rows_param: str, page_size: int, op: Op, skip: int, count: int):
    """Total matches and `count` rows after `skip`, newest first where the API's order is known."""

    async def page(number: int) -> dict[str, Any]:
        return await fetch({**query, page_param: number, rows_param: page_size})

    first = await page(1)
    total = first["totalCount"]
    if total <= len(first["items"]):  # everything fits in one page, so the order can be put right here
        rows = first["items"][::-1] if op.oldest_first else list(first["items"])
        names = op.fields.get("posted", ())
        names = (names,) if isinstance(names, str) else names
        rows.sort(key=lambda row: next((str(row[name]) for name in names if row.get(name)), ""), reverse=True)
        return total, rows[skip : skip + count]
    if op.oldest_first:
        start, stop = max(0, total - skip - count), max(0, total - skip)
    else:
        start, stop = min(skip, total), min(skip + count, total)
    if start >= stop:
        return total, []
    numbers = range(start // page_size + 1, (stop - 1) // page_size + 2)
    replies = await asyncio.gather(*(page(number) for number in numbers if number > 1))
    replies = [first, *replies] if numbers[0] == 1 else replies
    # Each page keeps its own place, also when the API sends fewer rows than asked.
    rows = [
        row
        for number, reply in zip(numbers, replies)
        for place, row in enumerate(reply["items"], (number - 1) * page_size)
        if start <= place < stop
    ]
    return total, rows[::-1] if op.oldest_first else rows


# 발주계획 also limits the order months in one request, and the limit is not published.
# Tried from wide to narrow; the last one that worked is tried first next time.
_order_months = [6, 2, 1, 0]


async def _fetch_order_plans(fetch, end: date, start: date) -> tuple[int, list[dict[str, Any]], str]:
    for months in list(_order_months):
        last = _add_months(end, months)
        try:
            total, rows = await fetch({"orderBgnYm": f"{start:%Y%m}", "orderEndYm": f"{last:%Y%m}"})
        except RangeError:
            if months == _order_months[-1]:
                raise
            continue
        while _order_months[0] > months:
            _order_months.pop(0)
        return total, rows, f", 발주월 {start:%Y-%m} ~ {last:%Y-%m}"
    raise AssertionError("unreachable")


def _contains(item: dict[str, Any], names: tuple[str, ...], wanted: str) -> bool:
    text = " ".join(str(item.get(name, "")) for name in names).lower()
    return all(word in text for word in wanted.lower().split())


async def _search_one(source_id: str, category: str, args: dict, now: datetime) -> dict[str, Any]:
    source = SOURCES[source_id]
    op = source.ops[category]
    rule = op.dates or source.dates
    start, end = _period(rule, args, now.date())
    title, agency = str(args.get("title") or "").strip(), str(args.get("agency") or "").strip()
    page, display = _number(args.get("page"), 1, 10_000), _number(args.get("display"), 20, MAX_ROWS)

    params = {**source.params, **op.params}
    here: list[tuple[tuple[str, ...], str]] = []  # filters the API cannot apply
    for wanted, param, names in (
        (title, op.title_param, ("title",)),
        (agency, op.agency_param, ("agency", "department")),
    ):
        if wanted and param:
            params[param] = wanted
        elif wanted:
            here.append((names, wanted))
    if source_id == "g2b-process":
        params["bidNtceNo"] = str(args["noticeNo"]).strip()

    open_only = bool(args.get("openOnly")) and source.kind in ("bid", "spec", "grant")
    filtering = bool(here) or open_only
    size = MAX_ROWS if filtering else display
    skip = (page - 1) * size
    queries = _queries(source_id, category, rule, start, end)
    order_note = ""

    async def fetch(query: dict[str, Any]) -> dict[str, Any]:
        return await call_api(source, op.path, {**params, **query})

    async def fetch_page(query: dict[str, Any]) -> dict[str, Any]:
        if source.paged:
            return await fetch(query)
        paging = (source.page_param, source.rows_param)
        return await fetch({name: value for name, value in query.items() if name not in paging})

    if rule.kind == "g2b":
        async def fetch_g2b(more: dict[str, str]) -> tuple[int, list[dict[str, Any]]]:
            return await fetch_newest(
                fetch, {**queries[0], **more}, (rule.begin, rule.end), skip=skip, count=size, page_size=MAX_ROWS
            )

        if source_id == "g2b-plans":
            total, rows, order_note = await _fetch_order_plans(fetch_g2b, end, start)
        else:
            total, rows = await fetch_g2b({})
    else:
        # As many rows as one call gives: the calls are what is limited.
        lists = await asyncio.gather(
            *(
                _fetch_list(fetch_page, query, source.page_param, source.rows_param, source.max_rows, op, skip, size)
                for query in queries
            )
        )
        total = sum(count for count, _ in lists)
        rows = [row for _, part in lists for row in part]

    items = []
    for row in rows:
        item = normalize(source_id, category, row, now)
        if open_only and item["isOpen"] is False:
            continue
        if all(_contains(item, names, wanted) for names, wanted in here):
            items.append({**item, "raw": {k: v for k, v in row.items() if v}} if args.get("includeRaw") else item)
    period = {
        "none": "",
        "year": str(end.year),
        "months": f"{start:%Y-%m} ~ {end:%Y-%m}",
        "ym": f"{start:%Y-%m} ~ {end:%Y-%m}",
    }.get(rule.kind, f"{start} ~ {end}")
    return {
        "total": total,
        "read": len(rows),
        "items": items,
        "filtering": filtering,
        "display": display,
        "period": f"{rule.basis} {period}".strip() + order_note,
    }


async def search(group: str, args: dict) -> dict[str, Any]:
    source_id = str(args.get("source") or "").strip()
    allowed = [key for key, source in SOURCES.items() if source.group == group]
    if source_id not in allowed:
        raise RuntimeError(f"source는 다음 중 하나여야 합니다: {', '.join(allowed)}")
    source = SOURCES[source_id]
    if source_id == "g2b-process" and not str(args.get("noticeNo") or "").strip():
        raise RuntimeError("나라장터 계약과정은 noticeNo(입찰공고번호)가 필요합니다.")

    category = str(args.get("category") or "").strip()
    if category and category not in source.ops and "" not in source.ops:
        raise RuntimeError(f"{source.label}의 category는 다음 중 하나여야 합니다: {', '.join(source.ops)}")
    categories = [category] if category in source.ops else list(source.ops)

    now = datetime.now(KST)
    replies = await asyncio.gather(
        *(_in_time(source, _search_one(source_id, key, args, now)) for key in categories), return_exceptions=True
    )
    errors = [reply for reply in replies if isinstance(reply, BaseException)]
    if len(errors) == len(replies):
        raise errors[0]
    parts = [reply for reply in replies if not isinstance(reply, BaseException)]
    items = [item for part in parts for item in part["items"]]
    if args.get("openOnly"):
        items.sort(key=lambda item: item.get("deadline") or "9999")
    else:
        # Python keeps the agency's own order for records with equal or no dates.
        items.sort(key=lambda item: item.get("posted") or item.get("opening") or "", reverse=True)

    notes = []
    matched = len(items)
    if parts[0]["filtering"]:
        items = items[: parts[0]["display"]]
        if matched > len(items):
            notes.append(f"조건에 맞는 {matched}건 중 {len(items)}건만 표시했습니다. display를 늘리세요.")
        read, total = sum(part["read"] for part in parts), sum(part["total"] for part in parts)
        if read < total:
            notes.append(f"전체 {total:,}건 중 {read:,}건만 읽고 조건을 적용했습니다. page를 늘리면 다음 건을 읽습니다.")
        if args.get("openOnly") and any(item.get("isOpen") is None for item in items):
            notes.append("마감일이 제공되지 않은 공고가 포함되어 있습니다.")
    if source_id == "subsidies" and not str(args.get("title") or "").strip():
        notes.append("title 없이 찾으면 공모가 아닌 보조사업까지 모두 나옵니다. title 키워드를 넣으세요.")
    if category and category not in source.ops:
        notes.append(f"{source.label}은 분류 검색이 없어 전체를 조회했습니다.")
    if not items:
        notes.append("조건에 맞는 자료가 없습니다. 공고가 없다는 증거는 아니니 기간이나 검색어를 넓히세요.")
    return {
        "source": source_id,
        "sourceLabel": source.label,
        "kind": source.kind,
        "period": " / ".join(dict.fromkeys(part["period"] for part in parts)),
        "page": _number(args.get("page"), 1, 10_000),
        "total": sum(part["total"] for part in parts),
        "count": len(items),
        "items": items,
        "errors": [str(error) for error in errors],
        "hint": " ".join(notes) or None,
    }


async def get_detail(args: dict) -> dict[str, Any]:
    ref = args.get("ref")
    if not isinstance(ref, dict):
        raise RuntimeError("notices_defense 결과 항목의 ref가 필요합니다.")
    source = SOURCES.get(str(ref.get("source") or ""))
    op = source.ops.get(str(ref.get("category") or "")) if source else None
    if not op or not op.detail:
        raise RuntimeError("이 자료는 상세 조회가 없습니다.")
    missing = [key for key in op.detail_keys if not str(ref.get(key) or "").strip()]
    if missing:
        raise RuntimeError(f"ref에 {', '.join(missing)} 값이 없습니다. 검색 결과의 ref를 그대로 넣으세요.")
    reply = await _in_time(source, call_api(source, op.detail, {key: str(ref[key]).strip() for key in op.detail_keys}))
    fields = [
        {"name": name, "label": DETAIL_LABELS.get(name, name), "value": str(value)}
        for row in reply["items"][:1]
        for name, value in row.items()
        if value not in (None, "") and not isinstance(value, (dict, list))
    ]
    return {"found": bool(fields), "sourceLabel": source.label, "fields": fields}


def list_sources() -> dict[str, Any]:
    return {
        "sources": [
            {
                "source": key,
                "tool": GROUPS[source.group][0],
                "label": source.label,
                "agency": source.agency,
                "kind": source.kind,
                "categories": [name for name in source.ops if name],
                "dateBasis": source.dates.basis,
                "dailyCallsPerFunction": source.daily_calls,
                "page": source.page_url or f"https://www.data.go.kr/data/{source.dataset}/openapi.do",
            }
            for key, source in SOURCES.items()
        ]
    }


# ---------------------------------------------------------------- HTTP


async def execute_tool(name: str, args: dict | None) -> Any:
    args = args or {}
    if name == "notices_sources":
        return list_sources()
    if name == "notices_detail":
        return await get_detail(args)
    if name in GROUP_OF_TOOL:
        return await search(GROUP_OF_TOOL[name], args)
    raise RuntimeError(f"Unknown tool: {name}")


async def handle_notices_http(method: str, path: str, body: dict | None) -> JSONResponse:
    clean = path.strip("/")
    if method == "GET" and clean == "tools":
        return JSONResponse(NOTICES_TOOLS)
    if method == "POST" and clean == "tools/call":
        tool = (body or {}).get("tool")
        if not tool:
            return mcp_err('Missing "tool" parameter', 400)
        try:
            return mcp_ok(await execute_tool(str(tool), (body or {}).get("arguments") or {}))
        except Exception as exc:
            print(f"❌ Notices tool {tool}: {exc}")
            return mcp_err(str(exc), 500)
    return mcp_err("Notices MCP endpoint not found", 404)


@notices_router.get("/tools")
async def list_tools():
    return JSONResponse(NOTICES_TOOLS)


@notices_router.post("/tools/call")
async def call_tool(request: Request):
    api_key = request.headers.get("X-Api-Key")
    if not api_key or not egdesk_api_key_is_registered(api_key):
        return mcp_err("Missing or invalid X-Api-Key (EGDesk tunnel key required)", 401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    return await handle_notices_http("POST", "tools/call", body)
