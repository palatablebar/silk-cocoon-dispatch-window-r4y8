"""Unit tests for cocoon_intent_lexer."""

from __future__ import annotations

import unittest

from silk_cocoon_recall.cocoon_intent_lexer import (
    CocoonSeason,
    lex_procurement_intent,
    normalize_fullwidth,
)


class TestCocoonIntentLexer(unittest.TestCase):
    """Standalone tests for silk procurement intent parsing and validation."""

    def test_parses_fullwidth_chinese_procurement_request(self) -> None:
        raw = (
            "急需春茧 上车茧率＞＝９０％ 解舒率＞＝７５％ 含水率＜＝１２．５％ "
            "湖州南浔站 ZJ-NX-01 调往 杭州万事利丝厂 120包 双宫茧 高洁净"
        )
        intent = lex_procurement_intent(raw)
        self.assertTrue(intent.is_valid)
        self.assertEqual(intent.season, CocoonSeason.SPRING)
        self.assertAlmostEqual(intent.min_reelable_rate, 0.90, places=6)
        self.assertAlmostEqual(intent.min_unwinding_rate, 0.75, places=6)
        self.assertAlmostEqual(intent.max_moisture_pct, 12.5, places=4)
        self.assertEqual(intent.station_codes, ("ZJ-NX-01",))
        self.assertEqual(intent.destination_mill, "杭州万事利丝厂")
        self.assertEqual(intent.target_bales, 120)
        self.assertIn("双宫茧", intent.process_keywords)
        self.assertIn("高洁净", intent.process_keywords)
        self.assertEqual(len(intent.sericin_preference), 6)

    def test_normalizes_decimal_and_percentage_consistently(self) -> None:
        intent = lex_procurement_intent(
            "秋茧 上车茧率>=0.88 解舒率>=74% 含水率<=13.2% 南充 80包"
        )
        self.assertTrue(intent.is_valid)
        self.assertEqual(intent.season, CocoonSeason.AUTUMN)
        self.assertAlmostEqual(intent.min_reelable_rate, 0.88, places=6)
        self.assertAlmostEqual(intent.min_unwinding_rate, 0.74, places=6)
        self.assertAlmostEqual(intent.max_moisture_pct, 13.2, places=4)
        self.assertEqual(intent.station_codes, ("SC-NC-04",))

    def test_rejects_empty_and_out_of_range_rates(self) -> None:
        empty_intent = lex_procurement_intent("   \t\n  ")
        self.assertFalse(empty_intent.is_valid)
        self.assertEqual(empty_intent.error_code, "EMPTY_INTENT")

        bad_rate = lex_procurement_intent("春茧 上车茧率>=1.35 含水率<=12.0% 50包")
        self.assertFalse(bad_rate.is_valid)
        self.assertEqual(bad_rate.error_code, "INVALID_CONSTRAINT")

    def test_rejects_negative_bale_target(self) -> None:
        bad_bales = lex_procurement_intent("春茧 上车茧率>=85% 含水率<=13% -20包")
        self.assertFalse(bad_bales.is_valid)
        self.assertEqual(bad_bales.error_code, "INVALID_CONSTRAINT")

    def test_structured_dict_input_and_sericin_override(self) -> None:
        custom_vec = [0.95, 0.91, 0.90, 0.89, 0.88, 0.93]
        intent = lex_procurement_intent(
            {
                "request_id": "REQ-CUSTOM-77",
                "season": "LATE_AUTUMN",
                "min_reelable_rate": 0.91,
                "min_unwinding_rate": 0.78,
                "max_moisture_pct": 12.0,
                "station_codes": ["js-dt-06"],
                "destination_mill": "苏州鼎盛丝厂",
                "target_bales": 45,
                "sericin_preference": custom_vec,
            }
        )
        self.assertTrue(intent.is_valid)
        self.assertEqual(intent.request_id, "REQ-CUSTOM-77")
        self.assertEqual(intent.season, CocoonSeason.LATE_AUTUMN)
        self.assertEqual(intent.station_codes, ("JS-DT-06",))
        self.assertEqual(intent.sericin_preference, tuple(custom_vec))

    def test_normalize_fullwidth_helper(self) -> None:
        self.assertEqual(normalize_fullwidth("９０．５％　＞＝　８５％"), "90.5% >= 85%")

    def test_rejects_excessive_moisture_and_bad_sericin_dim(self) -> None:
        bad_moist = lex_procurement_intent("春茧 含水率<=65% 40包")
        self.assertFalse(bad_moist.is_valid)
        self.assertEqual(bad_moist.error_code, "INVALID_CONSTRAINT")

        bad_vec = lex_procurement_intent({"season": "SPRING", "sericin_preference": [0.9, 0.8]})
        self.assertFalse(bad_vec.is_valid)
        self.assertEqual(bad_vec.error_code, "INVALID_CONSTRAINT")


if __name__ == "__main__":
    unittest.main()
