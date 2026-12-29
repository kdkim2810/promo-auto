"""Real browser against simulated sites. No request leaves the process."""
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import desktop_app
import posting
from tests.support import (BROWSER, SPEED, FastTime, SiteSimulator,
                           app_environment, make_app)

HOSTS = {name: posting.urlparse(url).hostname for name, url in posting.BOARD_URLS.items()}


@unittest.skipUnless(BROWSER, "No Edge or Chromium installed here")
class SiteSimulationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        cls.playwright = sync_playwright().start()
        cls.addClassCleanup(cls.playwright.stop)
        # Unresolvable hosts and no proxy: even browser preconnects stay local.
        cls.browser = cls.playwright.chromium.launch(
            executable_path=BROWSER,
            args=["--no-sandbox", "--no-proxy-server",
                  "--host-resolver-rules=MAP * ~NOTFOUND"])
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        self.sites = SiteSimulator()
        self.context = self.browser.new_context()
        self.addCleanup(self.context.close)
        self.context.route("**/*", self.sites.handle)
        self.page = self.context.new_page()
        original_wait = type(self.page).wait_for_timeout
        credentials = {f"{name}:{key}": value for name in posting.BOARD_URLS
                       for key, value in (("username", "tester"), ("password", "correct-password"))}
        for item in (
            patch.object(type(self.page), "wait_for_timeout",
                         lambda page, ms: original_wait(page, ms / SPEED)),
            patch.object(posting, "time", FastTime),
            patch.object(desktop_app, "time", FastTime),
            patch.object(posting, "_uami7_send_chat_greetings", return_value=True),
            patch.object(posting, "_select_uami7_category", return_value=True),
            app_environment(self.tmp, credentials),
        ):
            item.__enter__()
            self.addCleanup(item.__exit__, None, None, None)
        self.app = make_app(self.tmp)
        self.page.on("dialog", self.app.handle_dialog)
        self.codes = []
        self.app.captcha_checkpoint = self.enter_code

    def enter_code(self, site, stage, url):
        """Stand in for the operator: type the next scripted code, or cancel."""
        self.app.prompts.append((site, stage))
        code = self.codes.pop(0) if self.codes else None
        if code is None:
            return False
        self.page.locator('input[name="captcha_key"]').fill(code)
        return True

    def run_app(self, *names, dry_run=False):
        command = "post_selected" if names else "post_all"
        self.assertTrue(self.app.run_posting(
            self.page, command, list(names), dry_run, lambda: False))
        run = max((self.tmp / "logs").glob("run-*"), key=lambda p: p.stat().st_mtime_ns)
        self.log = (run / "run.log").read_text(encoding="utf-8")
        self.events = [json.loads(line) for line in
                       (run / "events.jsonl").read_text(encoding="utf-8").splitlines()]
        self.summary = json.loads((run / "summary.json").read_text(encoding="utf-8"))["sites"]

    def status(self, name):
        return self.app.post_results[name]["status"]

    def test_login_success_then_post(self):
        self.run_app("투데이존")
        self.assertTrue(self.status("투데이존").startswith("게시 성공"))
        self.assertIn("todayzo.net", self.sites.logged_in)

    def test_login_rejected_is_logged_with_cause(self):
        self.sites.password = "changed-on-site"
        self.run_app("투데이존")
        self.assertTrue(self.status("투데이존").startswith("실패"))
        self.assertEqual(self.summary["투데이존"]["failure_step"], "로그인")
        self.assertIn("계정정보 거부", self.log)
        self.assertNotIn("correct-password", self.log)
        self.assertEqual(self.sites.posts, [])

    def test_interval_refusal_after_submit_is_skipped_not_uncertain(self):
        self.sites.reject["freebene.com"] = "24시간 이내에는 다시 글을 쓸 수 없습니다."
        self.run_app("프리베네")
        self.assertIn("게시 간격 제한", self.status("프리베네"))
        self.assertEqual(self.summary["프리베네"]["failure_step"], "검증")
        self.assertEqual(len(self.sites.posts), 1)

    def test_interval_refusal_on_write_button(self):
        self.sites.write_alert["freebene.com"] = "24시간 이내에는 다시 글을 쓸 수 없습니다."
        self.run_app("프리베네")
        self.assertIn("게시 간격 제한", self.status("프리베네"))
        self.assertEqual(self.summary["프리베네"]["failure_step"], "글쓰기 화면")

    def test_operator_code_is_submitted(self):
        self.sites.captcha["freebene.com"] = "1234"
        self.codes = ["1234"]
        self.run_app("프리베네")
        self.assertTrue(self.status("프리베네").startswith("게시 성공"))
        self.assertEqual(self.app.prompts, [("프리베네", "등록 전 문자열 입력")])

    def test_cancelled_code_skips_without_submitting(self):
        for name in ("프리베네", "투데이존"):
            self.sites.captcha[HOSTS[name]] = "1234"
        self.run_app("프리베네", "투데이존")
        for name in ("프리베네", "투데이존"):
            self.assertTrue(self.status(name).startswith("건너뜀"), self.status(name))
            self.assertEqual(self.summary[name]["failure_step"], "보안코드")
        self.assertEqual([site for site, _ in self.app.prompts], ["프리베네", "투데이존"])
        self.assertEqual(self.sites.posts, [])

    def test_blank_code_is_asked_again_and_never_submitted(self):
        self.sites.captcha["todayzo.net"] = "1234"
        self.codes = ["", ""]
        self.run_app("투데이존")
        self.assertTrue(self.status("투데이존").startswith("건너뜀"))
        self.assertEqual(self.sites.posts, [])

    def test_wrong_code_asks_again_then_skips(self):
        self.sites.captcha["freebene.com"] = "1234"
        self.codes = ["0", "1", "2", "3"]
        self.run_app("프리베네")
        self.assertTrue(self.status("프리베네").startswith("건너뜀"), self.status("프리베네"))
        self.assertEqual([code for _, code in self.sites.posts], ["0", "1", "2"])

    def test_freebene_retyped_code_succeeds(self):
        self.sites.captcha["freebene.com"] = "1234"
        for silent in (False, True):
            self.sites.silent_captcha = silent
            self.sites.posts.clear()
            self.codes = ["0", "1234"]
            self.run_app("프리베네")
            self.assertTrue(self.status("프리베네").startswith("게시 성공"))
            self.assertEqual([code for _, code in self.sites.posts], ["0", "1234"])
            self.assertIn("보안코드 재입력", self.app.prompts[-1][1])
            self.app.post_results = self.app._empty_results()

    def test_freebene_failed_retries_are_replaced_by_linfree(self):
        self.sites.captcha["freebene.com"] = "1234"
        self.sites.silent_captcha = True
        self.codes = ["0", "1", "2", "3"]
        self.run_app()
        self.assertEqual([code for host, code in self.sites.posts
                          if host == "freebene.com"], ["0", "1", "2"])
        self.assertTrue(self.status("프리베네").startswith("건너뜀"), self.status("프리베네"))
        self.assertEqual(self.sites.published, [
            "free-world.xyz", "uami7.net", "todayzo.net", "oraksil.cc", "linfree.net"])

    def test_linfree_attends_before_posting_even_with_enough_points(self):
        self.run_app("린프리")
        self.assertEqual(self.status("린프리"), "게시 성공")
        self.assertEqual(self.sites.attendance_posts, 1)
        self.assertIn("이미지 단계 생략", self.log)

    def test_linfree_already_attended_elsewhere(self):
        self.sites.attended = True
        self.run_app("린프리")
        self.assertEqual(self.status("린프리"), "게시 성공")
        self.assertEqual(self.sites.attendance_posts, 0)

    def test_linfree_insufficient_points(self):
        self.sites.points = 57
        self.run_app("린프리")
        self.assertIn("포인트 기준 미달", self.status("린프리"))
        self.assertEqual(self.summary["린프리"]["failure_step"], "출석")
        self.assertEqual(self.sites.posts, [])
        # Run folder names carry the clock time, which can contain any digits.
        text = re.sub(r"\d{8}-\d{6}(-[0-9a-f]{6})?", "", self.log.replace(self.tmp.name, ""))
        self.assertNotIn("157", text)

    def test_full_run_replaces_blocked_freebene(self):
        self.sites.captcha["freebene.com"] = "1234"
        self.run_app()
        self.assertEqual(self.sites.published, [
            "free-world.xyz", "uami7.net", "todayzo.net", "oraksil.cc", "linfree.net"])
        finished = [e for e in self.events if e["event"] == "run_finished"][0]
        self.assertEqual(finished["posted_count"], 5)
        self.assertTrue(any(e["event"] == "fallback_started" for e in self.events))

    def test_dry_run_submits_nothing(self):
        self.sites.captcha["freebene.com"] = "1234"
        self.sites.write_alert["oraksil.cc"] = "글쓰기 권한이 없습니다."
        self.run_app(dry_run=True)
        self.assertEqual(self.sites.posts, [])
        self.assertEqual(self.sites.attendance_posts, 0)
        self.assertEqual(self.app.prompts, [])
        self.assertEqual(self.app.post_results, self.app._empty_results())
        self.assertEqual(self.summary["프리베네"]["status"], "드라이런 완료 (제출 안 함)")
        self.assertIn("작성 불가", self.summary["오락실"]["status"])


if __name__ == "__main__":
    unittest.main()
