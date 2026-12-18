import json
import tempfile
import unittest
from pathlib import Path

import posting
import run_log
from run_log import RunLogger, latest_run_dir, prune_run_logs, sanitize, sanitize_html, sanitize_text, sanitize_url


class LinfreeDisabledPlanTests(unittest.TestCase):
    def test_linfree_disabled_by_default(self):
        self.assertFalse(posting.LINFREE_ENABLED)
        plan = posting.posting_site_plan()
        self.assertEqual(plan, ["프리베네", "프리월드", "UAMI7", "투데이존", "오락실"])
        self.assertNotIn("린프리", plan)
        # Even a (hypothetically) eligible balance does not re-enable it.
        self.assertEqual(posting.posting_site_plan(True), plan)

    def test_reenabled_conditional_plan_preserved(self):
        self.assertEqual(
            posting.posting_site_plan(True, linfree_enabled=True),
            ["프리베네", "프리월드", "린프리", "투데이존", "오락실"])
        self.assertEqual(
            posting.posting_site_plan(False, linfree_enabled=True),
            ["프리베네", "프리월드", "UAMI7", "투데이존", "오락실"])
        self.assertEqual(
            posting.posting_site_plan(None, linfree_enabled=True),
            ["프리베네", "프리월드", "린프리", "투데이존", "오락실"])


class DesktopQueueTests(unittest.TestCase):
    """Queue helpers are pure; desktop_app import needs GUI/browser stubs
    in this environment, provided by the test runner wrapper."""

    @classmethod
    def setUpClass(cls):
        import desktop_app
        cls.app = desktop_app

    def _results(self, **statuses):
        base = {name: {"status": "미등록", "url": ""}
                for name, _ in self.app.SITES}
        for name, status in statuses.items():
            base[name] = {"status": status, "url": ""}
        return base

    def test_default_queue_excludes_linfree_includes_uami7(self):
        targets = self.app.default_posting_targets(self._results())
        self.assertEqual(targets, ["프리베네", "프리월드", "UAMI7", "투데이존", "오락실"])

    def test_default_queue_skips_already_posted(self):
        targets = self.app.default_posting_targets(
            self._results(프리베네="게시 성공", UAMI7="실패: x"))
        self.assertEqual(targets, ["프리월드", "UAMI7", "투데이존", "오락실"])

    def test_retry_and_selected_never_queue_disabled_linfree(self):
        results = self._results(린프리="실패: x", UAMI7="실패: y")
        self.assertEqual(self.app.retry_posting_targets(results), ["UAMI7"])
        self.assertEqual(
            self.app.selected_posting_targets(["린프리", "UAMI7"]), ["UAMI7"])
        self.assertEqual(self.app.selected_posting_targets(["린프리"]), [])

    def test_reenabled_queue_keeps_conditional_logic(self):
        targets = self.app.default_posting_targets(
            self._results(), linfree_enabled=True)
        self.assertEqual(targets, ["프리베네", "프리월드", "린프리", "투데이존", "오락실"])
        targets = self.app.default_posting_targets(
            self._results(린프리="출석 완료 · 게시 불가 (포인트 기준 미달)"),
            linfree_enabled=True)
        self.assertIn("UAMI7", targets)
        self.assertEqual(
            self.app.selected_posting_targets(["린프리"], linfree_enabled=True),
            ["린프리"])


class SanitizeTests(unittest.TestCase):
    def test_password_cookie_token_masked_in_text(self):
        text = sanitize_text(
            "password=hunter2 cookie=abc123 token: xyz "
            "Authorization: Bearer abc.def.ghi")
        self.assertNotIn("hunter2", text)
        self.assertNotIn("abc123", text)
        self.assertNotIn("xyz", text)
        self.assertNotIn("abc.def.ghi", text)
        self.assertIn("***", text)

    def test_exact_point_balance_masked_but_threshold_kept(self):
        self.assertNotIn("1,234", sanitize_text("MP(Member Point) 1,234"))
        self.assertNotIn("567", sanitize_text("포인트 잔액: 567P"))
        self.assertIn("210P", sanitize_text("포인트 기준 210P 미달"))

    def test_url_sensitive_query_masked_post_id_kept(self):
        url = sanitize_url(
            "https://example.com/bbs/board.php?bo_table=etc&wr_id=123"
            "&token=sekret&session=abc")
        self.assertIn("wr_id=123", url)
        self.assertNotIn("sekret", url)
        self.assertNotIn("session=abc", url)

    def test_dict_keys_masked_recursively(self):
        data = sanitize({"password": "x", "nested": {"api_key": "y"},
                         "site": "UAMI7", "url": "https://e.com/?token=z"})
        self.assertEqual(data["password"], "***")
        self.assertEqual(data["nested"]["api_key"], "***")
        self.assertEqual(data["site"], "UAMI7")
        self.assertNotIn("token=z", data["url"])

    def test_html_snapshot_blanks_values_and_scripts(self):
        html = sanitize_html(
            '<html><head><script>var t="sekret";</script></head><body>'
            '<input type="hidden" name="csrf" value="tok123">'
            '<input type="password" value="hunter2">'
            '<textarea>draft body</textarea>'
            '<div>MP(Member Point) 9,999</div></body></html>')
        self.assertNotIn("sekret", html)
        self.assertNotIn("tok123", html)
        self.assertNotIn("hunter2", html)
        self.assertNotIn("draft body", html)
        self.assertNotIn("9,999", html)


class RunLoggerTests(unittest.TestCase):
    def test_run_folder_files_events_and_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            logger = RunLogger(tmp, app_version="1.2.46", dry_run=True,
                               command="post_all")
            logger.text("실행 시작 password=hunter2", site="UAMI7", step="채팅")
            logger.event(site="UAMI7", step="채팅", event="chat_completed",
                         result="success", duration_ms=123,
                         url="https://uami7.net/bbs/board.php?bo_table=manu5_51&token=sekret",
                         title="우아미넷", selectors_tried=["a", "b"],
                         selector_used="a", challenge_kind="cloudflare_turnstile",
                         auto_attempt=True, manual_popup=False)
            try:
                raise RuntimeError("boom token=sekret")
            except RuntimeError as exc:
                logger.event(site="오락실", step="제출", event="site_failed",
                             result="failed", error=exc)
                logger.site_result("오락실", "실패: boom", failure_step="제출",
                                   error=exc,
                                   diagnostics={"report": "diagnostics/x.json"})
            logger.site_result("UAMI7", "게시 성공",
                               url="https://uami7.net/bbs/board.php?bo_table=manu5_51&wr_id=1")
            logger.finish("completed")

            run_dir = logger.run_dir
            self.assertTrue((run_dir / "run.log").is_file())
            self.assertTrue((run_dir / "events.jsonl").is_file())
            self.assertTrue((run_dir / "summary.json").is_file())
            self.assertTrue((run_dir / "diagnostics").is_dir())

            text = (run_dir / "run.log").read_text(encoding="utf-8")
            self.assertNotIn("hunter2", text)

            events = [json.loads(line) for line in
                      (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            first = events[0]
            for field in ("timestamp", "run_id", "app_version", "dry_run",
                          "site", "step", "event", "result", "duration_ms",
                          "url", "title", "selectors_tried", "selector_used",
                          "challenge_kind", "auto_attempt", "manual_popup",
                          "error"):
                self.assertIn(field, first)
            self.assertEqual(first["app_version"], "1.2.46")
            self.assertTrue(first["dry_run"])
            self.assertNotIn("sekret", json.dumps(events, ensure_ascii=False))
            failed = events[1]
            self.assertEqual(failed["error"]["type"], "RuntimeError")
            self.assertIn("Traceback", failed["error"]["traceback"])

            summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["result"], "completed")
            self.assertEqual(summary["sites"]["UAMI7"]["status"], "게시 성공")
            self.assertEqual(summary["sites"]["오락실"]["failure_step"], "제출")
            self.assertEqual(latest_run_dir(tmp), run_dir)

    def test_retention_keeps_newest_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            logs = Path(tmp) / "logs"
            for index in range(25):
                (logs / f"run-20260101-0000{index:02d}-aaaaaa").mkdir(parents=True)
            removed = prune_run_logs(logs, keep=20)
            self.assertEqual(len(removed), 5)
            self.assertEqual(len(list(logs.iterdir())), 20)


if __name__ == "__main__":
    unittest.main()
