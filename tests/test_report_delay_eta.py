"""概要欄が日付だけのときもETAとして読めること。外部通信なし。"""
import os
import unittest
from datetime import date
from unittest.mock import patch

with patch.dict(os.environ, {n: "test" for n in (
    "LOGIN_ID_1", "LOGIN_PASS_1", "LOGIN_ID_2", "LOGIN_PASS_2", "APP_DOMAIN",
)}):
    import report_delay as rd


class BareDateEtaTest(unittest.TestCase):
    def test_bare_date(self):
        with patch.object(rd, "date") as d:
            d.today.return_value = date(2026, 12, 17)
            d.side_effect = lambda *a, **k: date(*a, **k)
            self.assertEqual(rd.parse_eta("12/18"), date(2026, 12, 18))
            self.assertEqual(rd.parse_eta(" 12/18 \n"), date(2026, 12, 18))

    def test_long_text_without_context_still_none(self):
        self.assertIsNone(rd.parse_eta("Customer called about order, nothing else, thanks. 12/18 ok maybe"))

    def test_estimated_delivery_formats(self):
        with patch.object(rd, "date") as d:
            d.today.return_value = date(2026, 12, 17)
            d.side_effect = lambda *a, **k: date(*a, **k)
            cases = {
                "Estimated delivery: 12/25": date(2026, 12, 25),
                "Estimated Delivery Date: Dec 25, 2026": date(2026, 12, 25),
                "Estimated delivery 12/22 - 12/28": date(2026, 12, 28),
                "Estimated delivery: Dec 22-28": date(2026, 12, 28),
                "Estimated delivery: Dec 22 to 28": date(2026, 12, 28),
                "Estimated delivery: December 25": date(2026, 12, 25),
            }
            for text, want in cases.items():
                self.assertEqual(rd.parse_eta(text), want, text)

    def test_excluded_order(self):
        with patch.object(rd, "EXCLUDED_ORDER_HASHES",
                          {rd.hashlib.sha256(b"000000-20260101-0000000000").hexdigest()}):
            self.assertTrue(rd.is_excluded_order(" 000000-20260101-0000000000 "))
            self.assertFalse(rd.is_excluded_order("000000-20260101-0000000001"))

    def test_empty(self):
        self.assertIsNone(rd.parse_eta(""))


if __name__ == "__main__":
    unittest.main()
