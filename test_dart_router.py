"""Unit tests for the DART router. No network: httpx is replaced by canned replies."""

import asyncio
import io
import json
import os
import tempfile
import time
import unittest
import zipfile
from datetime import datetime
from unittest.mock import patch

import httpx

import dart_router as dart
from dart_document import document_text
from dart_router import KST, execute_tool, handle_dart_http, normalize_name, report_periods

KEY = "secret-dart-key"
CORPS = [
    ("00126380", "삼성전자", "005930"),
    ("00000001", "한빛산업", " "),
    ("00000002", "(주)한빛산업", " "),
    ("00000003", "대한정밀", " "),
]
NUMBERS = {"00126380": "1248100998", "00000001": "1111111111", "00000002": "2222222222", "00000003": "3333333333"}


def zipped(**files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name.replace("__", "."), data)
    return buffer.getvalue()


def corp_zip():
    rows = "".join(
        f"<list><corp_code>{c}</corp_code><corp_name>{n}</corp_name><stock_code>{s}</stock_code>"
        "<modify_date>20260101</modify_date></list>"
        for c, n, s in CORPS
    )
    return zipped(CORPCODE__xml=f'<?xml version="1.0" encoding="UTF-8"?><result>{rows}</result>')


def line(statement, name, account_id="-표준계정코드 미사용-", **amounts):
    return {
        "rcept_no": "20260310000001", "sj_div": statement, "account_nm": name, "account_id": account_id,
        "account_detail": "-", "thstrm_nm": "제 57 기", "frmtrm_nm": "제 56 기", "currency": "KRW",
        "thstrm_amount": "1000", "frmtrm_amount": "(900)", "bfefrmtrm_amount": "", **amounts,
    }  # fmt: skip


class RouterCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.replies, self.calls = {}, []
        case = self

        class Client:
            def __init__(self, **_):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

            async def get(self, url, params):
                path = url.rsplit("/", 1)[1]
                case.calls.append((path, params))
                return case.answer(path, params)

        dart._cache.clear()
        dart._documents.clear()
        for item in (
            patch.dict(os.environ, {"OPENDART_API_KEY": KEY}),
            patch.object(dart.httpx, "AsyncClient", Client),
            patch.object(dart, "_corp_db", os.path.join(folder.name, "corps.sqlite")),
            patch.object(dart, "_corp_loaded_at", None),
            patch.object(dart, "_corp_tried_at", None),
            patch.object(dart, "_corp_lock", asyncio.Lock()),
            patch.object(dart, "_slots", asyncio.Semaphore(6)),
            patch.object(dart, "_document_slot", asyncio.Semaphore(1)),
        ):
            item.start()
            self.addCleanup(item.stop)

    def answer(self, path, params):
        reply = self.replies.get(path)
        if callable(reply):
            reply = reply(params)
        if isinstance(reply, Exception):
            raise reply
        if reply is None and path == "corpCode.xml":
            reply = corp_zip()
        if reply is None and path == "company.json":
            code = params["corp_code"]
            name = next((n for c, n, _ in CORPS if c == code), None)
            reply = {"status": "000", "corp_name": name, "bizr_no": NUMBERS.get(code), "corp_cls": "E", "ceo_nm": "홍길동"}
        if reply is None:
            reply = {"status": "013", "message": "조회된 데이타가 없습니다."}
        content = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
        return httpx.Response(200, content=content)

    def run_tool(self, name, **args):
        return asyncio.run(execute_tool(name, args))

    def paths(self):
        return [path for path, _ in self.calls]


class CompanyTests(RouterCase):
    def test_name_variants(self):
        for raw in ("주식회사 한빛 산업", "㈜한빛산업", "(주) 한빛산업", "한빛산업"):
            self.assertEqual(normalize_name(raw), "한빛산업")

    def test_single_exact_name(self):
        company = self.run_tool("dart_company", companyName="주식회사 대한정밀")["company"]
        self.assertEqual((company["corpCode"], company["representative"]), ("00000003", "홍길동"))
        self.assertNotIn("businessNumberMatches", company)

    def test_same_name_asks_instead_of_guessing(self):
        reply = self.run_tool("dart_financials", companyName="한빛산업", year=2024)
        self.assertFalse(reply["found"])
        self.assertEqual(reply["request"], {"year": 2024})
        self.assertEqual({row["corpCode"] for row in reply["candidates"]}, {"00000001", "00000002"})
        self.assertNotIn("fnlttSinglAcntAll.json", self.paths())

    def test_business_number_picks_the_company(self):
        company = self.run_tool("dart_company", companyName="한빛산업", businessNumber="222-22-22222")["company"]
        self.assertEqual((company["corpCode"], company["businessNumberMatches"]), ("00000002", True))

    def test_other_business_number_is_not_accepted(self):
        reply = self.run_tool("dart_company", companyName="대한정밀", businessNumber="999-99-99999")
        self.assertFalse(reply["found"])
        self.assertEqual(reply["candidates"][0]["businessNumber"], "3333333333")

    def test_part_of_a_name_only_suggests(self):
        reply = self.run_tool("dart_company", companyName="대한정")
        self.assertEqual([row["corpCode"] for row in reply["candidates"]], ["00000003"])
        self.assertEqual(self.run_tool("dart_company", companyName="50%_")["candidates"], [])

    def test_stock_code_and_missing_arguments(self):
        self.assertEqual(self.run_tool("dart_company", stockCode="005930")["company"]["corpName"], "삼성전자")
        for args in ({}, {"businessNumber": "1248100998"}, {"corpCode": "12"}):
            with self.subTest(args), self.assertRaises(RuntimeError):
                self.run_tool("dart_company", **args)

    def test_company_list_is_loaded_once_and_kept_when_refresh_fails(self):
        async def work():
            await asyncio.gather(*(execute_tool("dart_company", {"companyName": "대한정밀"}) for _ in range(3)))
            self.assertEqual(self.paths().count("corpCode.xml"), 1)
            self.replies["corpCode.xml"] = httpx.ReadTimeout("x")
            dart._corp_tried_at = None  # a day later
            with patch.object(dart, "CORP_LIST_SECONDS", 0):
                return [await execute_tool("dart_company", {"companyName": "대한정밀"}) for _ in range(2)]

        self.assertTrue(all(reply["found"] for reply in asyncio.run(work())))
        self.assertEqual(self.paths().count("corpCode.xml"), 2)


class ErrorTests(RouterCase):
    def test_refusals_are_not_reported_as_no_data(self):
        for status, expected in (("010", "인증키"), ("012", "IP"), ("020", "한도"), ("901", "갱신"), ("999", "999")):
            dart._cache.clear()
            self.replies["company.json"] = {"status": status, "message": "m"}
            with self.subTest(status), self.assertRaisesRegex(RuntimeError, expected):
                self.run_tool("dart_company", corpCode="00126380")

    def test_company_list_refusal_arrives_as_xml(self):
        self.replies["corpCode.xml"] = "<result><status>020</status><message>한도</message></result>".encode()
        with self.assertRaisesRegex(RuntimeError, "한도"):
            self.run_tool("dart_company", companyName="대한정밀")

    def test_the_key_never_reaches_the_answer(self):
        self.replies["company.json"] = httpx.ConnectError(f"https://x/?crtfc_key={KEY}")
        reply = asyncio.run(
            handle_dart_http("POST", "tools/call", {"tool": "dart_company", "arguments": {"corpCode": "00126380"}})
        )
        self.assertEqual(reply.status_code, 500)
        self.assertNotIn(KEY, reply.body.decode())

    def test_missing_key(self):
        with patch.dict(os.environ, {"OPENDART_API_KEY": ""}), self.assertRaisesRegex(RuntimeError, "OPENDART_API_KEY"):
            self.run_tool("dart_company", corpCode="00126380")


class FinancialTests(RouterCase):
    def test_periods(self):
        now = datetime(2026, 12, 30, tzinfo=KST)
        self.assertEqual(report_periods({}, now), ("annual", [2025, 2024]))
        self.assertEqual(report_periods({"year": "2024", "report": "half"}, now), ("half", [2024]))
        for bad in ({"report": "half"}, {"year": 2014}, {"year": 2027}, {"year": "abc"}, {"report": "x"}):
            with self.subTest(bad), self.assertRaises(RuntimeError):
                report_periods(bad, now)

    def test_falls_back_to_separate_statements(self):
        rows = [
            line("BS", "자산총계", "ifrs-full_Assets", thstrm_amount="5,000"),
            line("CIS", "영업수익"),
            line("CIS", "영업이익(손실)", "dart_OperatingIncomeLoss", thstrm_amount="-70"),
            line("SCE", "자본총계", "ifrs-full_Equity", thstrm_amount="77"),
        ]
        self.replies["fnlttSinglAcntAll.json"] = lambda p: (
            {"status": "000", "list": rows} if p["fs_div"] == "OFS" else None
        )
        reply = self.run_tool("dart_financials", corpCode="00126380", year=2024)
        self.assertEqual((reply["basisLabel"], reply["year"]), ("별도", 2024))
        figures = reply["keyFigures"]
        self.assertEqual(figures["totalAssets"]["current"], 5000)
        self.assertEqual(figures["revenue"]["previous"], -900)
        self.assertIsNone(figures["revenue"]["beforePrevious"])
        self.assertEqual(figures["operatingIncome"]["current"], -70)
        self.assertNotIn("totalEquity", figures)  # only in the statement of changes, one part per row
        self.assertEqual({item["statement"] for item in reply["items"]}, {"BS", "CIS"})
        self.assertEqual(reply["items"][1]["accountId"], "")
        only = self.run_tool("dart_financials", corpCode="00126380", year=2024, statement="SCE")
        self.assertEqual(len(only["items"]), 1)

    def test_unlisted_company_is_sent_to_the_audit_report(self):
        reply = self.run_tool("dart_financials", companyName="대한정밀")
        self.assertFalse(reply["found"])
        self.assertIn("감사보고서", reply["hint"])
        self.assertEqual(self.paths().count("fnlttSinglAcntAll.json"), 4)


class ShareholderTests(RouterCase):
    def test_latest_report_per_holder(self):
        self.replies["hyslrSttus.json"] = {
            "status": "000",
            "list": [{"nm": "김대표", "relate": "본인", "trmend_posesn_stock_co": "1,000", "trmend_posesn_stock_qota_rt": "51.20"}],
        }
        self.replies["majorstock.json"] = {
            "status": "000",
            "list": [
                {"repror": "국민연금", "rcept_dt": "2025-01-02", "stkqy": "10", "stkrt": "5.1"},
                {"repror": "국민연금", "rcept_dt": "2026-01-02", "stkqy": "20", "stkrt": "6.1"},
            ],
        }
        reply = self.run_tool("dart_shareholders", corpCode="00126380", year=2025)
        self.assertEqual((reply["largestShareholders"][0]["sharesEnd"], reply["largestShareholders"][0]["ratioEnd"]), (1000, 51.2))
        self.assertEqual([(h["ratio"], h["reported"]) for h in reply["largeHolders"]], [(6.1, "2026-01-02")])

    def test_partial_and_empty(self):
        self.replies["majorstock.json"] = {"status": "800", "message": "점검"}
        with self.assertRaisesRegex(RuntimeError, "점검"):
            self.run_tool("dart_shareholders", corpCode="00126380", year=2025)
        self.replies["hyslrSttus.json"] = {"status": "000", "list": [{"nm": "김대표"}]}
        dart._cache.clear()
        self.assertIn("점검", self.run_tool("dart_shareholders", corpCode="00126380", year=2025)["errors"][0])
        self.replies.clear()
        dart._cache.clear()
        self.assertIn("감사보고서", self.run_tool("dart_shareholders", corpCode="00126380", year=2025)["hint"])


class FilingTests(RouterCase):
    def test_list(self):
        self.replies["list.json"] = {
            "status": "000", "total_count": 31, "total_page": 2,
            "list": [{"report_nm": "감사보고서 (2025.12)   ", "rcept_no": "20260401000123", "rcept_dt": "20260401", "flr_nm": "회계법인"}],
        }  # fmt: skip
        reply = self.run_tool("dart_filings", corpCode="00000003", type="F", endDate="2026-12-30", display=500)
        params = self.calls[-1][1]
        self.assertEqual((params["pblntf_ty"], params["bgn_de"], params["end_de"], params["page_count"]), ("F", "20231231", "20261230", 100))
        self.assertEqual((reply["totalCount"], reply["totalPages"]), (31, 2))
        self.assertEqual(reply["items"][0]["title"], "감사보고서 (2025.12)")
        self.assertTrue(reply["items"][0]["url"].endswith("rcpNo=20260401000123"))

    def test_bad_arguments(self):
        for args in ({"type": "Z"}, {"startDate": "2026"}, {"startDate": "20270101", "endDate": "20260101"}):
            with self.subTest(args), self.assertRaises(RuntimeError):
                self.run_tool("dart_filings", corpCode="00000003", **args)


class DocumentTests(RouterCase):
    markup = (
        "<?xml version='1.0'?><DOCUMENT><SUMMARY><EXTRACTION>내부값</EXTRACTION></SUMMARY><TITLE>손 익 계 산 서</TITLE>"
        "<TABLE><TR><TE><P>매 출 액</P></TE><TE>1,000</TE></TR><TR><TD>영업\n이익 &amp; 기타</TD><TD>70</TD></TR></TABLE>"
        "<P>비율 < 5% 이며</P><P>끝</P></DOCUMENT>"
    )
    text = "손 익 계 산 서\n매 출 액 | 1,000\n영업 이익 & 기타 | 70\n비율 < 5% 이며\n끝"

    def test_text(self):
        self.assertEqual(document_text(self.markup), self.text)
        self.assertEqual(document_text("<P>가</P><SUMMARY>나<P>다</P>"), "가\n나다")

    def test_rows_of_empty_cells_are_quick(self):
        # On 2026-12-30 such a row in a real annual report froze the whole gateway.
        row = "<TR>" + "<TD> </TD>" * 500 + "<TD>끝</TD>말</TR>"
        started = time.monotonic()
        self.assertTrue(document_text(row * 200).endswith("말"))
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(document_text("<TR><TD>가</TD><TD> </TD><TD></TD></TR>"), "가")

    def test_slow_document_is_stopped_and_the_gateway_keeps_answering(self):
        self.replies["document.xml"] = zipped(a__xml="<P>가</P>")
        with tempfile.TemporaryDirectory() as folder:
            reader = os.path.join(folder, "slow.py")
            with open(reader, "w") as file:
                file.write("while True: pass")

            async def work():
                task = asyncio.create_task(execute_tool("dart_document", {"receiptNo": "20260401000126"}))
                ticks = 0
                while not task.done():
                    await asyncio.sleep(0.01)
                    ticks += 1
                self.assertGreater(ticks, 10)
                await task

            with patch.object(dart, "DOCUMENT_READER", reader), patch.object(dart, "DOCUMENT_SECONDS", 0.5):
                with self.assertRaisesRegex(RuntimeError, "시간 안에"):
                    asyncio.run(work())

    def test_old_encoding_paging_and_search(self):
        self.replies["document.xml"] = zipped(a__xml=self.markup.encode("cp949"))
        call = {"receiptNo": "20260401000123"}
        self.assertEqual(self.run_tool("dart_document", **call)["text"], self.text)
        found = self.run_tool("dart_document", find="매출액", **call)
        self.assertEqual(found["matchCount"], 1)
        self.assertIn("1,000", found["matches"][0]["text"])
        self.assertIn("hint", self.run_tool("dart_document", find="없는말", **call))
        self.assertEqual(self.paths(), ["document.xml"])  # read once, then kept

        dart._documents["20260401000123"] = "가" * 1200
        page = self.run_tool("dart_document", maxChars=500, offset=600, **call)
        self.assertEqual((len(page["text"]), page["nextOffset"]), (500, 1100))
        self.assertNotIn("nextOffset", self.run_tool("dart_document", maxChars=500, offset=1100, **call))

    def test_attachments_missing_file_and_bad_number(self):
        self.replies["document.xml"] = zipped(b_1__xml="<P>감사</P>", b__xml="<P>본문</P>", x__jpg=b"x")
        text = self.run_tool("dart_document", receiptNo="20260401000124")["text"]
        self.assertLess(text.index("본문"), text.index("감사"))
        self.replies["document.xml"] = b"<result><status>014</status><message>x</message></result>"
        self.assertFalse(self.run_tool("dart_document", receiptNo="20260401000125")["found"])
        with self.assertRaises(RuntimeError):
            self.run_tool("dart_document", receiptNo="1")


if __name__ == "__main__":
    unittest.main()
