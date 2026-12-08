"""Unit tests for prepreg_req_parser."""

from __future__ import annotations

import unittest

from resin_prepreg_recall.prepreg_req_parser import (
    PrepregRequestParserService,
    PrepregSpecRequest,
    is_null_sentinel,
    to_halfwidth_text,
)


class TestPrepregReqParser(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = PrepregRequestParserService()

    def test_clean_structured_and_free_text_parse(self) -> None:
        req = PrepregSpecRequest(
            request_id="REQ-01",
            raw_query="机翼蒙皮 T800S 环氧预浸料 树脂35% 180℃热压罐",
            station_code="007",
            required_rolls=10,
        )
        parsed = self.svc.parse(req)
        self.assertTrue(parsed.is_valid)
        self.assertEqual(parsed.fiber_grade, "T800")
        self.assertEqual(parsed.modulus_gpa, 294.0)
        self.assertAlmostEqual(parsed.resin_content_pct or 0.0, 35.0)
        self.assertAlmostEqual(parsed.cure_temp_c or 0.0, 180.0)
        self.assertEqual(parsed.layup_process, "autoclave")
        self.assertEqual(parsed.station_code, "007")

    def test_fullwidth_and_fahrenheit_normalization(self) -> None:
        req = PrepregSpecRequest(
            request_id="REQ-02",
            raw_query="Ｔ７００ 树脂３８％ 整流罩",
            fiber_modulus="Ｔ７００",
            resin_content="３８％",
            cure_temp="302F",
            station_code="001",
            required_rolls=4,
        )
        parsed = self.svc.parse(req)
        self.assertTrue(parsed.is_valid)
        self.assertEqual(parsed.fiber_grade, "T700")
        self.assertAlmostEqual(parsed.resin_content_pct or 0.0, 38.0)
        self.assertAlmostEqual(parsed.cure_temp_c or 0.0, 150.0)
        self.assertEqual(to_halfwidth_text("１８０℃"), "180C")

    def test_null_sentinels_never_coerce_to_zero(self) -> None:
        self.assertTrue(is_null_sentinel("未知"))
        self.assertTrue(is_null_sentinel("N/A"))
        self.assertTrue(is_null_sentinel("--"))
        req = PrepregSpecRequest(
            request_id="REQ-03",
            raw_query="主承力梁预浸料",
            fiber_modulus="未知",
            resin_content="N/A",
            cure_temp="--",
            station_code="002",
            required_rolls=5,
        )
        parsed = self.svc.parse(req)
        self.assertFalse(parsed.is_valid)
        self.assertIsNone(parsed.resin_content_pct)
        self.assertIsNone(parsed.cure_temp_c)
        self.assertIn("resin_content", parsed.sentinel_fields)
        self.assertIn("cure_temp", parsed.sentinel_fields)
        self.assertIn("fiber_modulus", parsed.sentinel_fields)

    def test_leading_zero_station_code_preserved(self) -> None:
        req = PrepregSpecRequest(
            request_id="REQ-04",
            raw_query="T300 40% 120C 真空袋",
            station_code="0009",
            required_rolls=3,
        )
        parsed = self.svc.parse(req)
        self.assertTrue(parsed.is_valid)
        self.assertEqual(parsed.station_code, "0009")
        self.assertEqual(parsed.layup_process, "oven_bag")

    def test_out_of_range_resin_and_cure_temp_rejected(self) -> None:
        bad_resin = self.svc.parse(
            PrepregSpecRequest(
                request_id="REQ-05A",
                fiber_modulus="T800",
                resin_content="92%",
                cure_temp="180C",
                required_rolls=2,
            )
        )
        self.assertFalse(bad_resin.is_valid)
        self.assertEqual(bad_resin.rejection_code, "ERR_RESIN_OUT_OF_RANGE")

        bad_temp = self.svc.parse(
            PrepregSpecRequest(
                request_id="REQ-05B",
                fiber_modulus="T800",
                resin_content="35%",
                cure_temp="420C",
                required_rolls=2,
            )
        )
        self.assertFalse(bad_temp.is_valid)
        self.assertEqual(bad_temp.rejection_code, "ERR_CURE_TEMP_OUT_OF_RANGE")

    def test_zero_or_negative_roll_request_rejected(self) -> None:
        req = PrepregSpecRequest(
            request_id="REQ-06",
            fiber_modulus="T800",
            resin_content=35.0,
            cure_temp=180.0,
            required_rolls=0,
        )
        parsed = self.svc.parse(req)
        self.assertFalse(parsed.is_valid)
        self.assertEqual(parsed.rejection_code, "ERR_INVALID_ROLL_COUNT")


if __name__ == "__main__":
    unittest.main()
