"""Unit tests for the public notices router. No network: httpx is replaced by canned replies."""

import asyncio
import json
import os
import unittest
from datetime import datetime, timedelta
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
    d2b = SOURCES["d2b-bids"]
    now = datetime(2026, 12, 29, 15, 0, tzinfo=KST)

    def test_open_uses_the_earliest_deadline(self):
        row = {"bidNm": "정비", "bidPartcptRegistClosDt": "202612291000", "biddocPresentnClosDt": "202612301000"}
        item = normalize("d2b-bids", "domestic", row, self.now)
        self.assertFalse(item["isOpen"])
        self.assertEqual(item["deadline"], "2026-12-30 10:00")
        self.assertTrue(normalize("d2b-bids", "domestic", {"biddocPresentnClosDt": "20261229"}, self.now)["isOpen"])
        self.assertIsNone(normalize("msit-calls", "", {"subject": "공고"}, self.now)["isOpen"])

    def test_amounts_months_and_links(self):
        self.assertEqual(normalize("kwater-bids", "goods", {"tndrPlnprc": "1,250"}, self.now)["amount"], 1250)
        lh = normalize("lh-plans", "", {"orderExpectYr": "2027", "orderExpectMonth": "3"}, self.now)
        self.assertEqual(lh["orderMonth"], "2027-03")
        self.assertNotIn("url", normalize("koica-bids", "", {"BID_POP_OUT_URL": "javascript:alert(1)"}, self.now))
        self.assertEqual(normalize("mss-calls", "", {"viewUrl": "https://a.kr/?x=1&amp;y=2"}, self.now)["url"], "https://a.kr/?x=1&y=2")

    def test_deadline_before_the_start_is_a_typing_mistake(self):
        row = {"title": "모집", "applicationStartDate": "2026-12-29", "applicationEndDate": "2026-01-18"}
        self.assertIsNone(normalize("mss-calls", "", row, self.now)["isOpen"])

    def test_contract_without_a_name_shows_its_number(self):
        self.assertEqual(normalize("d2b-contracts", "overseas", {"cntrctNo": "KD64"}, self.now)["title"], "KD64")

    def test_xml_wrappers_inside_json_are_removed(self):
        text = json.dumps({"response": {"body": {"items": {"item": [{"a": "<![CDATA[[\"x\"]\n]]>"}]}, "totalCount": 1}}})
        self.assertEqual(parse_reply(self.d2b, 200, text)["items"], [{"a": '["x"]\n'}])

    def test_every_source_has_a_title(self):
        for name, source in SOURCES.items():
            for category, op in source.ops.items():
                self.assertIn("title", op.fields, f"{name}/{category}")


class SearchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.requests = []
        self.answer = lambda path, params: d2b_xml()
        notices._cache.clear()
        notices._pending.clear()
        notices._agency_slots.clear()

        async def get(_client, url, params=None):
            self.requests.append((url.removeprefix(notices.API_ROOT), dict(params)))
            reply = self.answer(url.rsplit("/", 1)[-1], params)
            if asyncio.iscoroutine(reply):
                reply = await reply
            if isinstance(reply, Exception):
                raise reply
            return httpx.Response(200, text=reply)

        for patcher in (patch.object(httpx.AsyncClient, "get", get), patch.dict(os.environ, {"DATA_GO_KR_API_KEY": KEY, "SMES24_API_TOKEN": "smes-token"})):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_every_source_can_be_searched(self):
        for name, source in SOURCES.items():
            with self.subTest(name):
                tool = notices.GROUPS[source.group][0]
                result = await execute_tool(tool, {"source": name, "noticeNo": "R26", "title": "x", "agency": "y"})
                self.assertEqual((result["items"], result["errors"]), ([], []))
        for url, params in self.requests:
            key = params.get("serviceKey") or params.get("ServiceKey") or params.get("token")
            self.assertEqual(key, "smes-token" if "smes.go.kr" in url else KEY)

    async def test_smes24_gives_the_whole_period_in_one_reply(self):
        rows = [
            {"pblancNm": f"공고 {n}", "creatDt": f"2026-12-{n:02} 09:00:00", "sportInsttNm": "기관", "policyCnts": "가" * 900}
            for n in range(1, 31)
        ]
        self.answer = lambda *_: json.dumps({"resultCd": "0", "data": rows, "resultMsg": "정상적으로 조회되었습니다."})
        args = {"source": "smes24-calls", "startDate": "20261201", "endDate": "20261230", "display": 2}
        first = await execute_tool("notices_grants", args)
        second = await execute_tool("notices_grants", {**args, "page": 2})
        titles = [item["title"] for item in first["items"] + second["items"]]
        self.assertEqual(titles, ["공고 30", "공고 29", "공고 28", "공고 27"])
        self.assertEqual((first["total"], first["items"][0]["agency"]), (30, "기관"))
        self.assertEqual(len(first["items"][0]["summary"]), 401)
        url = "https://portal.smes.go.kr/ione-gw/api/pblanc/list"
        params = {"token": "smes-token", "html": "no", "strDt": "20261201", "endDt": "20261230"}
        self.assertEqual(self.requests, [(url, params)])

    async def test_smes24_refusals_are_explained(self):
        for code, message in (("9", "인증키 오류. 허용되지 않은 인증키입니다."), ("14", "허용되지 않은 IP 접근입니다.")):
            self.answer = lambda *_: json.dumps({"resultCd": code, "data": [], "resultMsg": message})
            with self.subTest(code), self.assertRaisesRegex(RuntimeError, message):
                await execute_tool("notices_grants", {"source": "smes24-calls"})
        with patch.dict(os.environ, {"SMES24_API_TOKEN": ""}), self.assertRaisesRegex(RuntimeError, "SMES24_API_TOKEN is not set"):
            await execute_tool("notices_grants", {"source": "smes24-calls"})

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

    async def test_slow_reply_is_kept_for_the_next_try(self):
        async def slow():
            await asyncio.sleep(0.1)
            return d2b_xml({"title": "느린 공고"})

        self.answer = lambda *_: slow()
        args = {"source": "mss-calls"}
        with patch.object(notices, "ANSWER_SECONDS", 0.02):
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError, "아직 답을 기다리는 중"):
                    await execute_tool("notices_grants", args)
            await asyncio.sleep(0.15)
            result = await execute_tool("notices_grants", args)
        self.assertEqual([item["title"] for item in result["items"]], ["느린 공고"])
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(notices._pending, {})

    async def test_failed_connection_is_tried_once_more(self):
        replies = [httpx.ConnectTimeout("x"), d2b_xml({"title": "공고"})]
        self.answer = lambda *_: replies.pop(0)
        result = await execute_tool("notices_grants", {"source": "mss-calls"})
        self.assertEqual(result["count"], 1)
        self.answer = lambda *_: httpx.ReadTimeout("x")
        with self.assertRaisesRegex(RuntimeError, "ReadTimeout"):
            await execute_tool("notices_grants", {"source": "mss-calls", "display": 3, "endDate": "20261201"})
        self.assertEqual(len(self.requests), 3)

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
        self.assertEqual({item["title"] for item in result["items"]}, {"AI 드론 과제 공고"})
        self.assertIn("전체 9,742건 중", result["hint"])
        self.assertEqual([params["pageNo"] for _, params in self.requests], list(range(1, 11)))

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

    async def test_newest_come_first_when_the_api_lists_oldest_first(self):
        def answer(_path, params):
            numbers = range((params["pageNo"] - 1) * 100 + 1, min(params["pageNo"] * 100, 250) + 1)
            return d2b_xml(*({"bidnmKor": n, "tndrbidRegDt": "20261229"} for n in numbers), total=250)

        self.answer = answer
        for page, expected in ((1, ["250", "249", "248"]), (17, ["202", "201", "200"]), (84, ["1"]), (85, [])):
            result = await execute_tool("notices_corporations", {"source": "lh-bids", "display": 3, "page": page})
            self.assertEqual([item["title"] for item in result["items"]], expected)
        self.assertEqual(len(self.requests), 3)

    async def test_one_page_is_sorted_here(self):
        self.answer = lambda *_: d2b_xml(
            {"caseNm": "이전", "regiDt": "20261218"}, {"caseNm": "최신", "regiDt": "20261229"}, {"caseNm": "중간", "regiDt": "20261220"}
        )
        titles = []
        for page in (1, 2):
            result = await execute_tool("notices_corporations", {"source": "kdhc-bids", "display": 2, "page": page})
            titles += [item["title"] for item in result["items"]]
        self.assertEqual(titles, ["최신", "중간", "이전"])

    async def test_order_plans_ask_for_fewer_months_when_refused(self):
        def answer(_path, params):
            if int(params["orderEndYm"]) > 202701:
                return '{"nkoneps.com.response.ResponseError":{"header":{"resultCode":"07","resultMsg":"입력범위값 초과 에러"}}}'
            return '{"response":{"header":{"resultCode":"00"},"body":{"items":[{"bizNm":"계획"}],"totalCount":1}}}'

        self.answer = answer
        args = {"source": "g2b-plans", "category": "service", "startDate": "20261229", "endDate": "20261229"}
        with patch.object(notices, "_order_months", [6, 2, 1, 0]):
            result = await execute_tool("notices_procurement", args)
            self.assertEqual([item["title"] for item in result["items"]], ["계획"])
            self.assertIn("발주월 2026-12 ~ 2027-01", result["period"])
            self.assertEqual(len(self.requests), 3)
            await execute_tool("notices_procurement", {**args, "title": "x"})
            self.assertEqual(len(self.requests), 4)

    async def test_start_alone_searches_up_to_today(self):
        today = datetime.now(KST).date()
        start = today - timedelta(days=20)
        result = await execute_tool("notices_procurement", {"source": "g2b-awards", "category": "service", "startDate": f"{start:%Y%m%d}"})
        self.assertIn(f"{start} ~ {today}", result["period"])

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
