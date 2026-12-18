import unittest
from unittest.mock import patch

import posting
from tests.test_posting import FakePage


class LinfreePlanTests(unittest.TestCase):
    def test_threshold_is_210(self):
        self.assertEqual(posting.LINFREE_POST_THRESHOLD, 210)
        self.assertTrue(posting.linfree_can_post(210))
        self.assertFalse(posting.linfree_can_post(209))
        self.assertFalse(posting.linfree_can_post(None))

    def test_plan_has_five_sites_with_linfree_when_eligible(self):
        plan = posting.posting_site_plan(True, linfree_enabled=True)
        self.assertEqual(plan, ["프리베네", "프리월드", "린프리", "투데이존", "오락실"])
        self.assertNotIn("UAMI7", plan)

    def test_plan_swaps_in_uami7_when_ineligible(self):
        plan = posting.posting_site_plan(False, linfree_enabled=True)
        self.assertEqual(plan, ["프리베네", "프리월드", "UAMI7", "투데이존", "오락실"])
        self.assertEqual(len(plan), 5)

    def test_attendance_only_below_threshold_does_not_raise(self):
        page = FakePage()
        page.point_text = "로그아웃 MP(Member Point) 100"
        logs = []
        result = posting.linfree_attendance_only(page, "testuser", logs.append)
        self.assertFalse(result)
        self.assertEqual(page.clicked, 1)
        # No cooldown wait and no exact balance in logs.
        self.assertEqual(sum(page.waits), 1200 + 700)
        self.assertFalse(any("100P" in item for item in logs))

    def test_attendance_only_at_threshold_reports_eligible(self):
        page = FakePage()
        logs = []
        result = posting.linfree_attendance_only(page, "testuser", logs.append)
        self.assertTrue(result)
        self.assertEqual(sum(page.waits), 1200 + 700)


class FakeLocator:
    def __init__(self, scope, kind):
        self.scope = scope
        self.kind = kind
        self.first = self

    def count(self):
        return 1

    def nth(self, index):
        return self

    def is_visible(self):
        return True

    def is_enabled(self):
        return self.scope.enabled

    def fill(self, value, timeout=None):
        self.scope.filled = value

    def click(self, timeout=None):
        if self.kind == "send":
            self.scope.history.append(self.scope.filled)
            self.scope.filled = ""
        elif self.kind == "checkbox":
            self.scope.checked = True

    def inner_text(self, timeout=None):
        return "\n".join(self.scope.history)

    def select_option(self, label=None, timeout=None):
        self.scope.selected = label

    def evaluate(self, script):
        return self.scope.selected or ""


class FakeChatScope:
    def __init__(self):
        self.enabled = True
        self.filled = ""
        self.history = []
        self.selected = None
        self.checked = False

    def get_by_placeholder(self, text):
        return FakeLocator(self, "input")

    def get_by_label(self, text):
        return FakeLocator(self, "input")

    def get_by_role(self, role, name=None, exact=False):
        return FakeLocator(self, "send" if role == "button" else "input")

    def locator(self, selector):
        if selector == "body":
            return FakeLocator(self, "body")
        if "checkbox" in selector:
            return FakeLocator(self, "checkbox")
        return FakeLocator(self, "send" if "전송" in selector else "input")


class FakeChatPage:
    def __init__(self, scope):
        self.scope = scope
        self.frames = []
        self.waits = []

    def frame_locator(self, selector):
        scope = self.scope

        class FrameLocator:
            first = scope

            def nth(self, index):
                return scope

        return FrameLocator()

    def locator(self, selector):
        return FakeLocator(self.scope, "iframe")

    def wait_for_timeout(self, milliseconds):
        self.waits.append(milliseconds)


class Uami7ChatTests(unittest.TestCase):
    def test_sends_three_greetings_and_verifies_history(self):
        scope = FakeChatScope()
        page = FakeChatPage(scope)
        logs = []
        self.assertTrue(posting._uami7_send_chat_greetings(page, logs.append))
        self.assertEqual(scope.history, list(posting.UAMI7_CHAT_MESSAGES))
        self.assertEqual(len(scope.history), 3)

    def test_missing_chat_raises(self):
        class EmptyScope(FakeChatScope):
            def get_by_placeholder(self, text):
                loc = FakeLocator(self, "input")
                loc.count = lambda: 0
                return loc

        page = FakeChatPage(EmptyScope())
        page.frames = []
        with self.assertRaisesRegex(RuntimeError, "채팅창"):
            posting._uami7_send_chat_greetings(page, lambda m: None)


class Uami7CategoryTests(unittest.TestCase):
    def test_selects_etc_category(self):
        scope = FakeChatScope()

        class CategoryPage:
            def get_by_label(self, text):
                return FakeLocator(scope, "select")

            def get_by_role(self, role, name=None):
                return FakeLocator(scope, "select")

            def locator(self, selector):
                return FakeLocator(scope, "select")

        logs = []
        self.assertTrue(posting._select_uami7_category(CategoryPage(), log=logs.append))
        self.assertEqual(scope.selected, "기타")


class DryRunTests(unittest.TestCase):
    def test_dry_run_fills_but_never_submits(self):
        page = FakeChatPage(FakeChatScope())
        page.url = "https://uami7.net/bbs/board.php?bo_table=manu5_51"
        page.goto = lambda url, **kwargs: None
        submit = unittest.mock.Mock()
        with patch.object(posting, "_uami7_send_chat_greetings", return_value=True) as chat, \
             patch.object(posting, "_find_write_page", return_value=page), \
             patch.object(posting, "_select_uami7_category", return_value=True), \
             patch.object(posting, "_fill_first", return_value=True), \
             patch.object(posting, "_fill_body", return_value=True), \
             patch.object(posting, "_verify_body_filled", return_value=True), \
             patch.object(posting, "_attach_image", return_value=True), \
             patch.object(posting, "_captcha_visible", return_value=False), \
             patch.object(posting, "_submit_button", return_value=submit):
            result = posting.publish_one(
                page, "UAMI7", posting.BOARD_URLS["UAMI7"],
                posting.PROMO_TITLE, posting.PROMO_BODY, "gs.jpg",
                checkpoint=lambda *a: True, log=lambda m: None, dry_run=True,
            )
        chat.assert_called_once()  # greetings really sent even in dry-run
        submit.click.assert_not_called()
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["url"], "")
        self.assertTrue(result["image_attached"])


class AutoCheckboxTests(unittest.TestCase):
    def test_clicks_visible_turnstile_checkbox(self):
        scope = FakeChatScope()
        page = FakeChatPage(scope)
        page.locator = lambda selector: FakeLocator(scope, "checkbox")
        logs = []
        self.assertTrue(posting.try_auto_challenge_checkbox(page, log=logs.append))
        self.assertTrue(scope.checked)


if __name__ == "__main__":
    unittest.main()
