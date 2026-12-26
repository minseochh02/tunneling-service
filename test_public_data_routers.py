"""Unit tests for Bizinfo periods and BidNotice error replies."""

import unittest

from bidnotice_router import parse_page
from bizinfo_router import parse_period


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


if __name__ == "__main__":
    unittest.main()
