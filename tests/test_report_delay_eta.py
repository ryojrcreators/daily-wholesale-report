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

    def test_empty(self):
        self.assertIsNone(rd.parse_eta(""))


if __name__ == "__main__":
    unittest.main()
