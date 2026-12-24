import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import desktop_app
import posting
from tests.support import app_environment, make_app

NOW = datetime(2026, 12, 24, 3, 0, tzinfo=timezone.utc)


class IntervalTests(unittest.TestCase):
    def test_blocks_until_exactly_24_hours(self):
        early = (NOW - timedelta(hours=23, minutes=59)).isoformat()
        self.assertEqual(posting.interval_remaining("프리베네", early, NOW), timedelta(minutes=1))
        exact = (NOW - timedelta(hours=24)).isoformat()
        self.assertIsNone(posting.interval_remaining("프리베네", exact, NOW))

    def test_other_sites_and_bad_timestamps_never_block(self):
        self.assertIsNone(posting.interval_remaining("오락실", NOW.isoformat(), NOW))
        future = (NOW + timedelta(hours=1)).isoformat()
        for value in (None, "", "broken", "2026-12-24T03:00:00", future):
            self.assertIsNone(posting.interval_remaining("프리베네", value, NOW), value)


class RepostLabelTests(unittest.TestCase):
    def test_label_shows_time_and_remainder(self):
        last = (NOW - timedelta(hours=20, minutes=30)).isoformat()
        local = (NOW + timedelta(hours=3, minutes=30)).astimezone()
        self.assertEqual(desktop_app.repost_availability("프리베네", last, NOW),
                         f"{local:%m-%d %H:%M} (3시간 30분 남음)")

    def test_label_when_available_or_not_applicable(self):
        old = (NOW - timedelta(hours=25)).isoformat()
        self.assertEqual(desktop_app.repost_availability("프리베네", old, NOW), "지금 가능")
        self.assertEqual(desktop_app.repost_availability("프리베네", None, NOW), "")
        self.assertEqual(desktop_app.repost_availability("오락실", old, NOW), "")


class RejectionTests(unittest.TestCase):
    def test_interval_messages(self):
        for text in ("24시간 이내에는 다시 글을 쓸 수 없습니다.",
                     "너무 빠른 시간내에 게시물을 연속해서 올릴 수 없습니다."):
            self.assertIsInstance(posting.classify_rejection("프리베네", text),
                                  posting.PostIntervalNotElapsed, text)

    def test_captcha_message(self):
        self.assertIsInstance(
            posting.classify_rejection("프리베네", "자동등록방지 숫자가 틀렸습니다."),
            posting.ChallengeSkipped)

    def test_point_message_never_repeats_the_balance(self):
        text = "보유하신 포인트(57)가 없거나 모자라 글쓰기(-210)가 불가합니다."
        result = posting.classify_rejection("린프리", text)
        self.assertIsInstance(result, posting.LinfreeInsufficientPoints)
        self.assertNotIn("57", str(result))

    def test_success_and_unknown_messages_are_not_rejections(self):
        for text in ("", "글이 등록되었습니다. 24시간 이후 다시 작성 가능합니다.",
                     "작성하신 글은 10분 후에 표시됩니다.", "안녕하세요", "100포인트가 적립되었습니다."):
            self.assertIsNone(posting.classify_rejection("프리베네", text), text)


class AttendanceRecordTests(unittest.TestCase):
    def test_record_is_per_korean_day_and_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text(json.dumps({
                "account": posting._linfree_account_key("me"),
                "attended_at": "2026-12-23T15:30:00+00:00"}), encoding="utf-8")  # 00:30 KST
            self.assertIsNotNone(posting._linfree_attended_at(path, "me", NOW))
            self.assertIsNone(posting._linfree_attended_at(path, "other", NOW))
            self.assertIsNone(posting._linfree_attended_at(path, "me", NOW + timedelta(days=1)))
            path.write_text("[]", encoding="utf-8")
            self.assertIsNone(posting._linfree_attended_at(path, "me", NOW))


class StubPage:
    url = "https://example.invalid/"

    def is_closed(self):
        return False


class RunTests(unittest.TestCase):
    """Drive the real run loop with scripted per-site outcomes."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        environment = app_environment(self.tmp)
        environment.__enter__()
        self.addCleanup(environment.__exit__, None, None, None)
        self.app = make_app(self.tmp)
        self.app._sign_in = lambda page, name, home: None
        self.app._check_linfree_points = lambda page: None
        self.app.capture_page_diagnostic = lambda page, name, error: None
        self.visited = []
        self.errors = {}

    def publish(self, page, site, *args, dry_run=False, **kwargs):
        self.visited.append(site)
        if site in self.errors:
            raise self.errors[site]
        return {"url": "" if dry_run else f"https://x.invalid/{len(self.visited)}",
                "image_attached": site != "린프리", "image_supported": site != "린프리",
                "dry_run": dry_run}

    def run_app(self, command="post_all", selected=None, dry_run=False, stopped=lambda: False,
                ignore_interval=()):
        self.visited.clear()
        with patch.object(desktop_app, "publish_one", side_effect=self.publish):
            return self.app.run_posting(StubPage(), command, selected, dry_run, stopped, ignore_interval)

    def status(self, name):
        return self.app.post_results[name]["status"]

    def summary(self):
        runs = sorted((self.tmp / "logs").glob("run-*"), key=lambda p: p.stat().st_mtime_ns)
        return json.loads((runs[-1] / "summary.json").read_text(encoding="utf-8"))

    def test_five_successes_never_visit_linfree(self):
        self.assertTrue(self.run_app())
        self.assertEqual(self.visited, list(posting.PRIMARY_SITES))
        self.run_app()
        self.assertEqual(self.visited, [])

    def test_failure_is_replaced_by_linfree_once(self):
        self.errors["투데이존"] = RuntimeError("down")
        self.run_app()
        self.assertEqual(self.visited, list(posting.PRIMARY_SITES) + ["린프리"])
        self.assertEqual(self.status("린프리"), "게시 성공")
        # Five posts exist now, so retrying must not create a sixth.
        self.errors.clear()
        self.run_app("retry_failed")
        self.assertEqual(self.visited, [])

    def test_two_blocked_sites_still_use_linfree_once(self):
        self.errors["투데이존"] = self.errors["오락실"] = RuntimeError("down")
        self.run_app()
        self.assertEqual(self.visited.count("린프리"), 1)

    def test_uncertain_submission_is_not_replaced(self):
        self.errors["오락실"] = posting.PostSubmissionUncertain("?")
        self.run_app()
        self.assertNotIn("린프리", self.visited)
        self.assertEqual(self.status("오락실"), "확인 필요 (중복 방지)")

    def test_freebene_interval_skips_visit_and_falls_back(self):
        desktop_app.save_post_time(self.app.post_times_path, "프리베네",
                                   datetime.now(timezone.utc) - timedelta(hours=3))
        self.run_app()
        self.assertNotIn("프리베네", self.visited)
        self.assertEqual(self.visited[-1], "린프리")
        self.assertTrue(self.status("프리베네").startswith("건너뜀: 게시 간격 24시간 미달"))
        self.assertEqual(self.summary()["sites"]["프리베네"]["failure_step"], "간격")

    def select(self, names, answer, dry_run=False):
        """Press 선택 사이트 게시 and return the queued command, or None."""
        self.app.tree = SimpleNamespace(selection=lambda: tuple(names))
        self.app.dry_run_var = SimpleNamespace(get=lambda: dry_run)
        with patch.object(desktop_app.messagebox, "askyesno", create=True,
                          return_value=answer) as ask:
            self.app.post_selected()
        self.questions = [call.args[0] for call in ask.call_args_list]
        return None if self.app.commands.empty() else self.app.commands.get()

    def test_manual_selection_asks_before_posting_early(self):
        desktop_app.save_post_time(self.app.post_times_path, "프리베네",
                                   datetime.now(timezone.utc) - timedelta(hours=3))
        self.assertEqual(self.select(["프리베네", "오락실"], True),
                         ("post_selected", ["프리베네", "오락실"], ["프리베네"], False))
        self.assertEqual(self.questions, ["게시 간격 확인"])
        self.assertEqual(self.select(["프리베네", "오락실"], False),
                         ("post_selected", ["오락실"], [], False))
        self.assertIsNone(self.select(["프리베네"], False))
        self.assertEqual(self.select(["프리베네"], False, dry_run=True)[2], ["프리베네"])
        self.assertEqual(self.questions, [])

    def test_no_interval_question_once_24_hours_passed(self):
        desktop_app.save_post_time(self.app.post_times_path, "프리베네",
                                   datetime.now(timezone.utc) - timedelta(hours=25))
        self.select(["프리베네"], True)
        self.assertEqual(self.questions, [])

    def test_confirmed_early_post_visits_the_site(self):
        early = datetime.now(timezone.utc) - timedelta(hours=3)
        desktop_app.save_post_time(self.app.post_times_path, "프리베네", early)
        self.run_app("post_selected", ["프리베네"], ignore_interval=["프리베네"])
        self.assertEqual(self.visited, ["프리베네"])
        self.assertTrue(self.app._next_post_label("프리베네").endswith("(24시간 0분 남음)"))

    def test_success_time_survives_status_reset(self):
        self.run_app()
        self.app.post_results = self.app._empty_results()
        self.run_app()
        self.assertNotIn("프리베네", self.visited)

    def test_skipped_code_falls_back(self):
        self.errors["프리베네"] = posting.ChallengeSkipped("code")
        self.run_app()
        self.assertTrue(self.status("프리베네").startswith("건너뜀"))
        self.assertEqual(self.visited[-1], "린프리")

    def test_insufficient_points_leave_four_posts(self):
        self.errors["오락실"] = RuntimeError("down")
        self.errors["린프리"] = posting.LinfreeInsufficientPoints("기준 미달")
        self.run_app()
        self.assertEqual(desktop_app.occupied_slot_count(self.app.post_results), 4)
        self.assertIn("포인트", self.status("린프리"))

    def test_fallback_switch_off(self):
        self.errors["오락실"] = RuntimeError("down")
        with patch.object(desktop_app, "LINFREE_FALLBACK_ENABLED", False):
            self.run_app()
        self.assertNotIn("린프리", self.visited)

    def test_dry_run_leaves_saved_results_and_times_alone(self):
        self.run_app()
        before = json.dumps(self.app.post_results)
        times = self.app.post_times_path.read_text(encoding="utf-8")
        self.app.post_times_path.unlink()
        self.run_app(dry_run=True)
        self.assertEqual(self.visited, list(posting.PRIMARY_SITES))
        self.assertEqual(json.dumps(self.app.post_results), before)
        self.assertFalse(self.app.post_times_path.exists())
        self.assertTrue(times)

    def test_real_run_works_after_dry_run(self):
        self.run_app(dry_run=True)
        self.run_app()
        self.assertEqual(self.visited, list(posting.PRIMARY_SITES))

    def test_failed_repost_keeps_existing_success(self):
        self.run_app()
        url = self.app.post_results["오락실"]["url"]
        self.errors["오락실"] = RuntimeError("down")
        self.run_app("post_selected", ["오락실"])
        self.assertEqual(self.app.post_results["오락실"], {"status": "게시 성공", "url": url})

    def test_manual_selection_does_not_trigger_fallback(self):
        self.errors["오락실"] = RuntimeError("down")
        self.run_app("post_selected", ["오락실"])
        self.assertEqual(self.visited, ["오락실"])

    def test_stop_prevents_fallback(self):
        self.errors["프리베네"] = posting.RunCancelled("stop")
        self.assertFalse(self.run_app(stopped=lambda: bool(self.visited)))
        self.assertEqual(self.visited, ["프리베네"])


if __name__ == "__main__":
    unittest.main()
