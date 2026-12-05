import unittest

from desktop_app import PromoAuto


class FakeBody:
    def __init__(self, text):
        self.text = text

    def inner_text(self, timeout=None):
        return self.text


class FakePage:
    def __init__(self, title, body):
        self._title = title
        self._body = body

    def title(self):
        return self._title

    def locator(self, selector):
        if selector == "body":
            return FakeBody(self._body)
        raise AssertionError(selector)


class FakeTree:
    def identify_row(self, y):
        return "프리베네"


class FakeClipboardRoot:
    def __init__(self):
        self.value = ""

    def clipboard_clear(self):
        self.value = ""

    def clipboard_append(self, value):
        self.value += value

    def update_idletasks(self):
        pass


class LoginControlPage:
    def __init__(self, controls):
        self.controls = controls

    def evaluate(self, script):
        return self.controls


class DesktopBehaviorTests(unittest.TestCase):
    def test_chat_message_text_does_not_prove_login(self):
        controls = {"logout": False, "login": True}
        self.assertEqual(PromoAuto._login_controls(LoginControlPage(controls)), controls)

    def test_actual_logout_control_proves_login(self):
        controls = {"logout": True, "login": False}
        self.assertEqual(PromoAuto._login_controls(LoginControlPage(controls)), controls)

    def test_cloudflare_interstitial_is_detected_before_login_attempt(self):
        page = FakePage("Making sure you're not a bot!", "Checking your browser")
        self.assertTrue(PromoAuto._is_access_challenge(page))

    def test_normal_site_page_is_not_misclassified_as_challenge(self):
        page = FakePage("FreeWorld", "로그아웃 자유게시판")
        self.assertFalse(PromoAuto._is_access_challenge(page))

    def test_double_click_copies_only_confirmed_post_url(self):
        class Dummy:
            tree = FakeTree()
            post_results = {"프리베네": {"status": "게시 성공", "url": "https://freebene.com/etc/123"}}
            root = FakeClipboardRoot()
            def set_status(self, value):
                self.status = value

        app = Dummy()
        PromoAuto.copy_post_url(app, type("Event", (), {"y": 10})())
        self.assertEqual(app.root.value, "https://freebene.com/etc/123")
        self.assertIn("복사", app.status)

    def test_double_click_does_not_copy_unconfirmed_url(self):
        class Dummy:
            tree = FakeTree()
            post_results = {"프리베네": {"status": "확인 필요 (중복 방지)", "url": "https://freebene.com/etc"}}
            root = FakeClipboardRoot()
            def set_status(self, value):
                self.status = value

        app = Dummy()
        PromoAuto.copy_post_url(app, type("Event", (), {"y": 10})())
        self.assertEqual(app.root.value, "")
        self.assertIn("복사하지", app.status)


if __name__ == "__main__":
    unittest.main()
