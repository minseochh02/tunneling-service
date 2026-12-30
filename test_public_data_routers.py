"""Unit tests for Bizinfo periods and BidNotice error replies."""

import unittest
from datetime import date, timedelta
from unittest.mock import patch

import httpx

import bidnotice_router
import koneps_router
from bidnotice_router import lookup_notices, parse_page, parse_ymd, search_notices
from bizinfo_router import parse_period
from g2b_windows import split_range
from koneps_router import lookup_vendor, search_contracts


class BizinfoPeriodTests(unittest.TestCase):
    def test_reads_both_date_formats(self):
        for raw in ("20990101 ~ 20990131", "2099-01-01 ~ 2099-01-31"):
            with self.subTest(raw=raw):
                period = parse_period(raw)
                self.assertEqual(period["period"], raw)
                self.assertEqual(period["openFrom"], "20990101")
                self.assertEqual(period["openUntil"], "20990131")
                self.assertTrue(period["isOpen"])

    def test_past_period_is_closed(self):
        self.assertFalse(parse_period("2020-01-01 ~ 2020-01-31")["isOpen"])

    def test_text_period_has_no_dates(self):
        period = parse_period("예산 소진시까지")
        self.assertIsNone(period["openUntil"])
        self.assertIsNone(period["isOpen"])


class BidNoticeReplyTests(unittest.TestCase):
    def test_wrapped_error_is_raised(self):
        reply = {
            "nkoneps.com.response.ResponseError": {
                "header": {"resultCode": "08", "resultMsg": "필수값 입력 에러"}
            }
        }
        with self.assertRaisesRegex(RuntimeError, "08.*필수값 입력 에러"):
            parse_page(reply, "goods")

    def test_unknown_reply_is_raised(self):
        with self.assertRaisesRegex(RuntimeError, "somethingElse"):
            parse_page({"somethingElse": "x"}, "goods")

    def test_no_data_is_empty(self):
        wrapped = {"nkoneps.com.response.ResponseError": {"header": {"resultCode": "03", "resultMsg": "NODATA"}}}
        normal = {"response": {"header": {"resultCode": "00"}, "body": {"items": [], "numOfRows": 10, "totalCount": 0}}}
        for reply in (wrapped, normal):
            self.assertEqual(parse_page(reply, "goods")["items"], [])

    def test_rows_are_returned(self):
        reply = {
            "response": {
                "header": {"resultCode": "00"},
                "body": {"items": [{"bidNtceNo": "R26", "bidNtceNm": "공고"}], "numOfRows": 10, "totalCount": 1},
            }
        }
        self.assertEqual(parse_page(reply, "goods")["items"][0]["title"], "공고")


class BidNoticeAddressTests(unittest.IsolatedAsyncioTestCase):
    OP = "getBidPblancListInfoServcPPSSrch"
    NEW = f"/1230000/ad/BidPublicInfoService02/{OP}02"
    OLD = f"/1230000/ad/BidPublicInfoService/{OP}"

    def use(self, refused):
        self.paths = []

        def answer(request):
            self.paths.append(request.url.path)
            if request.url.path in refused:
                return httpx.Response(403, text="SERVICE_KEY_IS_NOT_REGISTERED_ERROR")
            row = {"bidNtceNo": "R26", "bidNtceNm": "공고"}
            body = {"items": [row], "numOfRows": 10, "totalCount": 1}
            return httpx.Response(200, json={"response": {"header": {"resultCode": "00"}, "body": body}})

        real_client = httpx.AsyncClient
        transport = httpx.MockTransport(answer)
        for patcher in (
            patch.object(bidnotice_router.httpx, "AsyncClient", lambda **kw: real_client(transport=transport, **kw)),
            patch.object(bidnotice_router, "_service_key", lambda: "test"),
            patch.object(bidnotice_router, "_use_old_until", 0.0),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def search(self):
        return await bidnotice_router.bidnotice_get(self.OP, {}, "service")

    async def test_new_address_is_used(self):
        self.use(refused=())
        self.assertEqual((await self.search())["items"][0]["noticeNo"], "R26")
        self.assertEqual(self.paths, [self.NEW])

    async def test_old_address_answers_while_the_new_one_refuses_the_key(self):
        self.use(refused=(self.NEW,))
        for _ in range(2):
            self.assertEqual((await self.search())["items"][0]["noticeNo"], "R26")
        self.assertEqual(self.paths, [self.NEW, self.OLD, self.OLD])

    async def test_both_refused_says_what_to_request(self):
        self.use(refused=(self.NEW, self.OLD))
        with self.assertRaisesRegex(RuntimeError, "변경신청"):
            await self.search()


class FakeBidApi:
    """Lists `per_day` notices a day, oldest first, and rejects more than 7 days like the real API."""

    def __init__(self, per_day=3):
        self.per_day = per_day
        self.calls = 0

    async def get(self, op, extra, category):
        self.calls += 1
        first = parse_ymd(extra.get("inqryBgnDt") or extra["inqryBgnDate"])
        last = parse_ymd(extra.get("inqryEndDt") or extra["inqryEndDate"])
        days = (last - first).days + 1
        if days > 7:
            raise RuntimeError("07")
        rows = [
            {"noticeNo": f"{category}-{first + timedelta(days=d)}-{n}", "noticeDate": f"{first + timedelta(days=d)} {n:03}", "isOpen": True,
             "signedDate": f"{first + timedelta(days=d)}", "corps": [{"name": f"업체{d}-{n}", "businessNumber": ""}]}
            for d in range(days)
            for n in range(self.per_day)
        ]
        size = extra["numOfRows"]
        offset = (extra["pageNo"] - 1) * size
        return {"page": extra["pageNo"], "display": size, "totalCount": len(rows), "items": rows[offset : offset + size]}


class BidNoticeRangeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.api = FakeBidApi()
        patcher = patch.object(bidnotice_router, "bidnotice_get", self.api.get)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_split_range_covers_every_day_once(self):
        for length in (1, 7, 8, 31):
            with self.subTest(length=length):
                end = date(2026, 12, 26)
                start = end - timedelta(days=length - 1)
                windows = split_range(f"{start:%Y%m%d}0930", f"{end:%Y%m%d}1800")
                self.assertEqual(windows[-1][0], f"{start:%Y%m%d}0930")
                self.assertEqual(windows[0][1], f"{end:%Y%m%d}1800")
                days = []
                for begin, stop in windows:
                    a, b = parse_ymd(begin), parse_ymd(stop)
                    self.assertLessEqual((b - a).days + 1, 7)
                    days += [a + timedelta(days=i) for i in range((b - a).days + 1)]
                self.assertEqual(sorted(days), [start + timedelta(days=i) for i in range(length)])

    async def test_pages_run_newest_first_without_gaps(self):
        args = {"startDate": "20261126", "endDate": "20261226", "display": 10}
        seen = []
        for page in range(1, 12):
            result = await search_notices({**args, "page": page})
            self.assertEqual(result["totalCount"], 93)
            seen += [row["noticeDate"] for row in result["items"]]
        self.assertEqual(len(seen), 93)
        self.assertEqual(len(set(seen)), 93)
        self.assertEqual(seen, sorted(seen, reverse=True))

    async def test_swapped_dates_still_work(self):
        result = await search_notices({"startDate": "20261226", "endDate": "20261220"})
        self.assertEqual(result["totalCount"], 21)

    async def test_lookup_returns_the_newest_across_categories(self):
        result = await lookup_notices({"title": "x", "startDate": "20261126", "endDate": "20261226", "display": 20})
        self.assertEqual(result["matchCount"], 20)
        self.assertTrue(result["items"][0]["noticeDate"].startswith("2026-12-26"))
        self.assertLessEqual(self.api.calls, 35)


class ContractTests(unittest.IsolatedAsyncioTestCase):
    period = {"startDate": "20261126", "endDate": "20261226"}

    def use_api(self, per_day):
        self.api = FakeBidApi(per_day)
        patcher = patch.object(koneps_router, "koneps_get", self.api.get)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_wrapped_error_is_raised(self):
        reply = {"nkoneps.com.response.ResponseError": {"header": {"resultCode": "07", "resultMsg": "초과"}}}
        with self.assertRaisesRegex(RuntimeError, "07.*초과"):
            koneps_router.parse_page(reply, "goods")

    async def test_search_spans_a_month(self):
        self.use_api(3)
        result = await search_contracts({**self.period, "display": 5})
        self.assertEqual(result["totalCount"], 93)
        self.assertEqual([row["signedDate"] for row in result["items"]], ["2026-12-26"] * 3 + ["2026-12-25"] * 2)

    async def test_lookup_reports_partial_coverage(self):
        self.use_api(50)
        result = await lookup_vendor({**self.period, "companyName": "없는회사"})
        self.assertFalse(result["found"])
        self.assertEqual(result["scannedCount"], 2000)
        self.assertEqual(result["contractsInPeriod"], 6200)
        self.assertIn("6,200건 중 최근 2,000건", result["hint"])
        self.assertLessEqual(self.api.calls, 48)

    async def test_lookup_finds_vendor(self):
        self.use_api(1)
        result = await lookup_vendor({**self.period, "companyName": "업체6-0"})
        self.assertTrue(result["found"])
        self.assertEqual(result["scannedCount"], result["contractsInPeriod"])
        self.assertIsNone(result["hint"])


if __name__ == "__main__":
    unittest.main()
