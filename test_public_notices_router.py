"""Unit tests for the public notices router. No network: httpx is replaced by canned replies."""

import json
import os
import unittest
from datetime import datetime
from unittest.mock import patch

import httpx

import public_notices_router as notices
from public_notices_router import KST, SOURCES, execute_tool, normalize, parse_reply

KEY = "secret+key/=="


def d2b_xml(*rows, total=None):
    items = "".join("<item>" + "".join(f"<{k}>{v}</{k}>" for k, v in row.items()) + "</item>" for row in rows)
    return (
        "<response><header><resultCode>00</resultCode><resultMsg>NORMAL SERVICE.</resultMsg></header>"
        f"<body><items>{items}</items><totalCount>{len(rows) if total is None else total}</totalCount></body></response>"
    )


class ReplyTests(unittest.TestCase):
    d2b = SOURCES["d2b-bids"]

    def test_xml_and_json_shapes(self):
        shapes = {
            "xml": d2b_xml({"a": "1"}, {"a": "2"}),
            "items.item": json.dumps({"response": {"body": {"items": {"item": [{"a": "1"}, {"a": "2"}]}, "totalCount": 2}}}),
            "items list": json.dumps({"response": {"body": {"items": [{"a": "1"}, {"a": "2"}], "totalCount": 2}}}),
            "list of item": json.dumps(
                {"response": [{"header": {"resultCode": "00"}}, {"body": {"items": [{"item": {"a": "1"}}, {"item": {"a": "2"}}], "totalCount": "2"}}]}
            ),
            "upper case": "<R><BODY><ITEMS><ITEM><a>1</a></ITEM><ITEM><a>2</a></ITEM></ITEMS><TOTAL_COUNT>2</TOTAL_COUNT></BODY></R>",
        }
        for name, text in shapes.items():
            with self.subTest(name):
                self.assertEqual(parse_reply(self.d2b, 200, text), {"totalCount": 2, "items": [{"a": "1"}, {"a": "2"}]})

    def test_no_data_is_empty(self):
        for text in (
            d2b_xml(),
            '{"response":{"header":{"resultCode":"03","resultMsg":"NODATA_ERROR"},"body":""}}',
            '{"response":{"header":{"resultCode":"0000","resultMsg":"정상"},"body":{"items":"","totalCount":0}}}',
        ):
            self.assertEqual(parse_reply(self.d2b, 200, text)["items"], [])

    def test_errors_are_not_reported_as_no_notices(self):
        refusal = "<OpenAPI_ServiceResponse><cmmMsgHeader><errMsg>SERVICE ERROR</errMsg><returnReasonCode>{}</returnReasonCode></cmmMsgHeader></OpenAPI_ServiceResponse>"
        for status, text, expected in (
            (200, refusal.format(22), "호출 한도"),
            (429, "API token quota exceeded", "호출 한도"),
            (200, refusal.format(30), "인증키를 거부"),
            (403, "Forbidden", "인증키를 거부"),
            (500, "Unexpected errors", "HTTP 500"),
            (200, "<html><body>점검중", "읽을 수 없는"),
            (200, '{"response":{"header":{"resultCode":"10","resultMsg":"INVALID_REQUEST_PARAMETER_ERROR"}}}', "10"),
            (200, '{"somethingElse":"x"}', "형식을 알 수 없습니다"),
        ):
            with self.subTest(expected=expected, status=status), self.assertRaisesRegex(RuntimeError, expected):
                parse_reply(self.d2b, status, text)


class NormalizeTests(unittest.TestCase):
    now = datetime(2026, 12, 29, 15, 0, tzinfo=KST)

    def test_open_uses_the_earliest_deadline(self):
        row = {"bidNm": "정비", "bidPartcptRegistClosDt": "202612291000", "biddocPresentnClosDt": "202612301000"}
        item = normalize("d2b-bids", "domestic", row, self.now)
        self.assertFalse(item["isOpen"])
        self.assertEqual(item["deadline"], "2026-12-30 10:00")
        self.assertTrue(normalize("d2b-bids", "domestic", {"biddocPresentnClosDt": "20261229"}, self.now)["isOpen"])
        self.assertIsNone(normalize("msit-calls", "", {"subject": "공고"}, self.now)["isOpen"])

    def test_amounts_months_and_links(self):
        self.assertEqual(normalize("kwater-plans", "goods", {"cntrwkam": "1,250"}, self.now)["amount"], 1_250_000_000)
        lh = normalize("lh-plans", "", {"orderExpectYr": "2027", "orderExpectMonth": "3"}, self.now)
        self.assertEqual(lh["orderMonth"], "2027-03")
        self.assertNotIn("url", normalize("koica-bids", "", {"BID_POP_OUT_URL": "javascript:alert(1)"}, self.now))
        self.assertEqual(normalize("mss-calls", "", {"viewUrl": "https://a.kr/?x=1&amp;y=2"}, self.now)["url"], "https://a.kr/?x=1&y=2")

    def test_every_source_has_a_title(self):
        for name, source in SOURCES.items():
            for category, op in source.ops.items():
                self.assertIn("title", op.fields, f"{name}/{category}")


class SearchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.requests = []
        self.answer = lambda path, params: d2b_xml()
        notices._cache.clear()

        async def get(_client, url, params=None):
            self.requests.append((url.removeprefix(notices.API_ROOT), dict(params)))
            reply = self.answer(url.rsplit("/", 1)[-1], params)
            if isinstance(reply, Exception):
                raise reply
            return httpx.Response(200, text=reply)

        for patcher in (patch.object(httpx.AsyncClient, "get", get), patch.dict(os.environ, {"DATA_GO_KR_API_KEY": KEY})):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_every_source_can_be_searched(self):
        for name, source in SOURCES.items():
            with self.subTest(name):
                tool = notices.GROUPS[source.group][0]
                result = await execute_tool(tool, {"source": name, "noticeNo": "R26", "title": "x", "agency": "y"})
                self.assertEqual((result["items"], result["errors"]), ([], []))
        self.assertTrue(all(params.get("serviceKey") == KEY or params.get("ServiceKey") == KEY for _, params in self.requests))

    async def test_all_categories_are_merged_and_one_failure_is_reported(self):
        def answer(path, _params):
            if "Outnatn" in path:
                return '{"response":{"header":{"resultCode":"99","resultMsg":"FAIL"}}}'
            name = "cntrwkNm" if "Fclty" in path else "bidNm"
            return d2b_xml({name: path, "pblancDate": "20261201" if "Fclty" in path else "20261202"})

        self.answer = answer
        result = await execute_tool("notices_defense", {"source": "d2b-bids"})
        self.assertEqual([item["category"] for item in result["items"]], ["국내", "시설"])
        self.assertEqual(len(result["errors"]), 1)

    async def test_failure_everywhere_is_an_error_without_the_key(self):
        self.answer = lambda *_: httpx.ConnectError(f"failed ?serviceKey={KEY}")
        with self.assertRaises(RuntimeError) as caught:
            await execute_tool("notices_defense", {"source": "d2b-bids"})
        self.assertNotIn(KEY, str(caught.exception))
        self.assertIn("ConnectError", str(caught.exception))

    async def test_same_question_is_answered_from_memory(self):
        args = {"source": "d2b-contracts", "category": "domestic", "startDate": "20261201", "endDate": "20261210"}
        await execute_tool("notices_defense", args)
        await execute_tool("notices_defense", args)
        self.assertEqual(len(self.requests), 1)
        await execute_tool("notices_defense", {**args, "title": "정비"})
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.requests[1][1]["cntrctNm"], "정비")

    async def test_filters_the_api_lacks_are_applied_here_and_say_what_was_read(self):
        self.answer = lambda *_: json.dumps(
            {"response": {"header": {"resultCode": "00"}, "body": {"totalCount": 9742, "items": [
                {"item": {"subject": "AI 드론 과제 공고"}}, {"item": {"subject": "기타 공고"}}]}}}
        )
        result = await execute_tool("notices_grants", {"source": "msit-calls", "title": "ai 과제"})
        self.assertEqual([item["title"] for item in result["items"]], ["AI 드론 과제 공고"])
        self.assertIn("9,742건 중 2건", result["hint"])
        self.assertEqual(self.requests[0][1]["numOfRows"], 99)

    async def test_g2b_period_is_split_into_weeks(self):
        self.answer = lambda *_: '{"response":{"header":{"resultCode":"00"},"body":{"items":[],"totalCount":0}}}'
        args = {"source": "g2b-specs", "category": "service", "startDate": "20261201", "endDate": "20261229"}
        await execute_tool("notices_procurement", args)
        self.assertEqual(len(self.requests), 5)
        for path, params in self.requests:
            self.assertEqual(path, "1230000/ao/HrcspSsstndrdInfoService/getPublicPrcureThngInfoServcPPSSrch")
            self.assertEqual((params["inqryDiv"], params["type"]), ("1", "json"))
        with self.assertRaisesRegex(RuntimeError, "최대 31일"):
            await execute_tool("notices_procurement", {**args, "startDate": "20261101"})

    async def test_monthly_sources_ask_for_each_month(self):
        await execute_tool(
            "notices_corporations",
            {"source": "kwater-bids", "category": "service", "startDate": "20261120", "endDate": "20270105"},
        )
        self.assertEqual([params["searchDt"] for _, params in self.requests], ["202701", "202612", "202611"])

    async def test_open_only_sorts_by_deadline_and_keeps_undated(self):
        self.answer = lambda *_: d2b_xml(
            {"title": "늦음", "applicationEndDate": "2099-02-01"}, {"title": "지남", "applicationEndDate": "2020-01-01"},
            {"title": "미정"}, {"title": "빠름", "applicationEndDate": "2099-01-01"},
        )
        result = await execute_tool("notices_grants", {"source": "mss-calls", "openOnly": True})
        self.assertEqual([item["title"] for item in result["items"]], ["빠름", "늦음", "미정"])

    async def test_detail_round_trip(self):
        row = {"bidNm": "정비", "demandYear": "2026", "orntCode": "LMR", "dcsNo": "1", "pblancNo": "LMR1", "pblancOdr": "1"}
        self.answer = lambda path, _params: d2b_xml({**row, "estmPrce": "100"} if path.endswith("Detail") else row)
        found = await execute_tool("notices_defense", {"source": "d2b-bids", "category": "domestic"})
        detail = await execute_tool("notices_detail", {"ref": found["items"][0]["ref"]})
        self.assertIn({"name": "estmPrce", "label": "추정가격", "value": "100"}, detail["fields"])
        with self.assertRaisesRegex(RuntimeError, "pblancNo"):
            await execute_tool("notices_detail", {"ref": {**found["items"][0]["ref"], "pblancNo": ""}})

    async def test_bad_input_is_explained_before_any_call(self):
        for tool, args, expected in (
            ("notices_defense", {"source": "lh-bids"}, "source는"),
            ("notices_defense", {"source": "d2b-bids", "category": "goods"}, "category는"),
            ("notices_defense", {"source": "d2b-bids", "startDate": "2026"}, "YYYYMMDD"),
            ("notices_procurement", {"source": "g2b-process"}, "noticeNo"),
            ("notices_detail", {"ref": {"source": "msit-calls", "category": ""}}, "상세 조회가 없습니다"),
        ):
            with self.subTest(expected), self.assertRaisesRegex(RuntimeError, expected):
                await execute_tool(tool, args)
        self.assertEqual(self.requests, [])


if __name__ == "__main__":
    unittest.main()
