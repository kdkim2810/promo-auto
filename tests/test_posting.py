import unittest

import posting


class FakeRow:
    def inner_text(self, timeout=None):
        return "13:01 100 P 지급 완료."


class FakeLink:
    def get_attribute(self, name):
        if name == "href":
            return "https://linfree.net/bbs/profile.php?mb_id=testuser"
        return None

    def locator(self, selector):
        return FakeRow()


class FakeLinks:
    def __init__(self, page):
        self.page = page

    def count(self):
        return 1 if self.page.attended else 0

    def nth(self, index):
        return FakeLink()


class FakeResponse:
    status = 200


class FakeResponseContext:
    value = FakeResponse()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeButton:
    def __init__(self, page):
        self.page = page
        self.first = self

    def count(self):
        return 1

    def is_visible(self):
        return True

    def is_enabled(self):
        return True

    def click(self, timeout=None):
        self.page.attended = True


class FakePage:
    def __init__(self, attended=False):
        self.attended = attended
        self.waits = []
        self.visited = []
        self.button = FakeButton(self)

    def goto(self, url, **kwargs):
        self.visited.append(url)

    def wait_for_timeout(self, milliseconds):
        self.waits.append(milliseconds)

    def wait_for_load_state(self, *args, **kwargs):
        pass

    def is_closed(self):
        return False

    def locator(self, selector):
        if selector == 'a[href*="/bbs/profile.php?mb_id="]':
            return FakeLinks(self)
        if selector == "#btn_submit":
            return self.button
        raise AssertionError(f"Unexpected selector: {selector}")

    def expect_response(self, *args, **kwargs):
        return FakeResponseContext()


class LinfreeAttendanceTests(unittest.TestCase):
    def test_requires_saved_username_before_navigation(self):
        page = FakePage()
        with self.assertRaisesRegex(RuntimeError, "계정 아이디"):
            posting._linfree_attendance(page, "", lambda message: None)
        self.assertEqual(page.visited, [])

    def test_clicks_attendance_and_waits_full_settlement_window(self):
        page = FakePage(attended=False)
        logs = []
        posting._linfree_attendance(page, "testuser", logs.append, wait_seconds=75)
        self.assertTrue(page.attended)
        self.assertEqual(page.visited[0], posting.LINFREE_ATTENDANCE_URL)
        self.assertGreaterEqual(sum(page.waits), 75_000)
        self.assertTrue(any("포인트 반영 대기 75초" in item for item in logs))

    def test_existing_attendance_still_waits_before_posting(self):
        page = FakePage(attended=True)
        logs = []
        posting._linfree_attendance(page, "testuser", logs.append, wait_seconds=75)
        self.assertEqual(page.button.page.attended, True)
        self.assertGreaterEqual(sum(page.waits), 75_000)
        self.assertTrue(any("오늘 출석 및 100P 지급 내역 확인됨" in item for item in logs))


if __name__ == "__main__":
    unittest.main()
