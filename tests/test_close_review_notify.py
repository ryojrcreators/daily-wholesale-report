"""要確認ケースのChatwork通知（1回のみ）。実通信なし。"""
import os
import unittest
from unittest.mock import Mock, patch

with patch.dict(os.environ, {n: "test" for n in (
    "LOGIN_ID_1", "LOGIN_PASS_1", "LOGIN_ID_2", "LOGIN_PASS_2",
    "YAHOO_CLIENT_ID", "YAHOO_CLIENT_SECRET", "GOOGLE_CREDENTIALS",
    "RAKUTEN_LISTING_SPREADSHEET_ID",
)}):
    import case_orders_auto_close as co

REVIEW = {"case_id": "1", "case_type": "Close (Permanent)", "product": "X", "sku": "a-vari01", "message": "要確認: test"}


class ReviewNotifyTest(unittest.TestCase):
    def run_notify(self, existing, dry_run=False):
        ws = Mock(); ws.get_all_values.return_value = [["h"] * 4] + existing
        ss = Mock(); ss.worksheet.return_value = ws
        with patch.object(co, "CW_TOKEN_REVIEW", "t"), \
                patch.object(co.requests, "post", return_value=Mock(status_code=200, text="")) as post:
            co.notify_review_cases(ss, [REVIEW], "now", dry_run)
        return post, ws

    def test_first_time_notifies_and_records(self):
        post, ws = self.run_notify([])
        post.assert_called_once()
        self.assertIn("[To:2618849]", post.call_args.kwargs["data"]["body"])
        ws.append_rows.assert_called_once()

    def test_already_reported_is_not_resent(self):
        post, ws = self.run_notify([["d", "1", "a-vari01", "m"]])
        post.assert_not_called()
        ws.append_rows.assert_not_called()

    def test_dry_run_does_nothing(self):
        post, _ = self.run_notify([], dry_run=True)
        post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
