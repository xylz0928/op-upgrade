import unittest

from app.notify import run_report
from app.engine import result_label


class NotifyReportTest(unittest.TestCase):
    def test_result_label_omits_zero_code(self):
        self.assertEqual("成功", result_label(0, "成功"))
        self.assertEqual("1 传输失败", result_label(1, "传输失败"))

    def test_success_count_and_success_items_are_unambiguous(self):
        run = {
            "id": "abc", "stage": "publish", "name": "publish(cron)",
            "created_at": "2026-12-26T03:30:08+08:00",
            "results": [
                {"id": "x86_Official", "code": 0, "msg": "published"},
                {"id": "MT7981", "code": 0, "msg": "skipped"},
                {"id": "x86_LEDE", "code": 0, "msg": "skipped"},
            ],
            "summary": {"duration_s": 3},
        }
        subject, markdown, html = run_report(run, "zh")
        self.assertIn("成功 3 项 / 失败 0 项", subject)
        self.assertIn("`x86_Official` **成功**", markdown)
        self.assertNotIn("0 成功", markdown)
        self.assertNotIn("0 成功", html)

    def test_failure_keeps_result_code(self):
        run = {"id": "abc", "stage": "snapshot",
               "results": [{"id": "router", "code": 1, "msg": "timeout"}],
               "summary": {"duration_s": 1}}
        subject, markdown, html = run_report(run, "en")
        self.assertIn("0 succeeded / 1 failed", subject)
        self.assertIn("**1 transfer failed**", markdown)
        self.assertIn("1 transfer failed", html)


if __name__ == "__main__":
    unittest.main()
