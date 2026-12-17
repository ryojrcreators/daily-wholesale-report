"""楽天のバリエーションSKU（-vari01）から商品管理番号（-vari）を導く。外部通信なし。"""
import os
import unittest
from unittest.mock import patch

with patch.dict(os.environ, {n: "test" for n in (
    "LOGIN_ID_1", "LOGIN_PASS_1", "LOGIN_ID_2", "LOGIN_PASS_2",
    "YAHOO_CLIENT_ID", "YAHOO_CLIENT_SECRET", "GOOGLE_CREDENTIALS",
    "RAKUTEN_LISTING_SPREADSHEET_ID",
)}):
    import case_orders_auto_close as co


class VariationParentTest(unittest.TestCase):
    def test_parent(self):
        self.assertEqual(co.rakuten_variation_parent("my20230527-vari01"), "my20230527-vari")
        self.assertEqual(co.rakuten_variation_parent("my20230527-vari12"), "my20230527-vari")

    def test_not_variation(self):
        for sku in ("my20230527", "my20230527-3", "my20230527-vari", "23005345"):
            self.assertIsNone(co.rakuten_variation_parent(sku))



class SetSiblingTest(unittest.TestCase):
    def test_siblings(self):
        got = co.set_sibling_codes("my20232456-2")
        self.assertEqual(got, ["my20232456", "my20232456-3", "my20232456-4", "my20232456-5", "my20232456-6"])
        self.assertNotIn("my20232456-2", got)

    def test_base_code(self):
        self.assertEqual(co.set_sibling_codes("my20232456")[:2], ["my20232456-2", "my20232456-3"])

    def test_vari_has_no_siblings(self):
        self.assertEqual(co.set_sibling_codes("my20230527-vari01"), [])


if __name__ == "__main__":
    unittest.main()
