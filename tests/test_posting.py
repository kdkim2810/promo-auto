import unittest
from datetime import datetime
from unittest.mock import patch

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


class FakeDateField:
    first = None

    def __init__(self, page):
        self.page = page
        self.first = self

    def count(self):
        return 1

    def get_attribute(self, name):
        return self.page.board_date if name == "value" else None


class FakeResponse:
    status = 200


class FakeResponseContext:
    value = FakeResponse()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeButton:
    def __init__(self, page, mark_attended=True):
        self.page = page
        self.first = self
        self.mark_attended = mark_attended

    def count(self):
        return 1

    def nth(self, index):
        return self

    def is_visible(self):
        return True

    def is_enabled(self):
        return True

    def get_attribute(self, name):
        return None

    def click(self, timeout=None):
        self.page.clicked += 1
        self.page.clicked_url = self.page.visited[-1] if self.page.visited else None
        if self.mark_attended:
            self.page.attended = True


class FakeForm:
    def __init__(self, page):
        self.page = page

    def count(self):
        return 1

    def locator(self, selector):
        if selector == "#btn_submit":
            return self.page.button
        raise AssertionError(f"Unexpected form selector: {selector}")


class FakePage:
    def __init__(self, attended=False, board_date=None, mark_attended=True):
        self.attended = attended
        self.board_date = board_date or datetime.now().strftime("%Y-%m-%d")
        self.waits = []
        self.clock = 0.0
        self.visited = []
        self.clicked = 0
        self.clicked_url = None
        self.button = FakeButton(self, mark_attended=mark_attended)

    def goto(self, url, **kwargs):
        self.visited.append(url)

    def wait_for_timeout(self, milliseconds):
        self.waits.append(milliseconds)
        self.clock += milliseconds / 1000.0

    def wait_for_load_state(self, *args, **kwargs):
        pass

    def is_closed(self):
        return False

    def locator(self, selector):
        if selector == "body":
            return FakeBody("로그아웃")
        if selector == "#selectdate":
            return FakeDateField(self)
        if selector == 'a[href*="profile.php?mb_id="]':
            return FakeLinks(self)
        if selector == 'form#fwrite[action*="write_update.php"]':
            return FakeForm(self)
        if selector in ('button#btn_submit[type="submit"]', "#btn_submit"):
            return self.button
        raise AssertionError(f"Unexpected selector: {selector}")

    def expect_response(self, *args, **kwargs):
        return FakeResponseContext()


class LinfreeAttendanceTests(unittest.TestCase):
    def test_linfree_uses_one_minute_wait_plus_small_settlement_buffer(self):
        import inspect
        signature = inspect.signature(posting._linfree_attendance)
        self.assertEqual(signature.parameters["wait_seconds"].default, 60)
        self.assertEqual(signature.parameters["settle_buffer_seconds"].default, 5)

    def test_missing_image_is_reported_without_blocking_post(self):
        logs = []
        self.assertFalse(posting._attach_image(None, "", "테스트 사이트", log=logs.append))
        self.assertTrue(any("이미지 업로드 안함" in item for item in logs))

    def test_requires_saved_username_before_navigation(self):
        page = FakePage()
        with self.assertRaisesRegex(RuntimeError, "계정 아이디"):
            posting._linfree_attendance(page, "", lambda message: None)
        self.assertEqual(page.visited, [])

    def test_rejects_attendance_page_for_another_date(self):
        page = FakePage(board_date="2026-12-03")
        with self.assertRaisesRegex(RuntimeError, "날짜가 오늘"):
            posting._linfree_attendance(page, "testuser", lambda message: None, wait_seconds=0)
        self.assertEqual(page.clicked, 0)

    def test_clicks_attendance_and_waits_full_settlement_window(self):
        page = FakePage(attended=False)
        logs = []
        with patch("posting.time.monotonic", side_effect=lambda: page.clock):
            newly_attended = posting._linfree_attendance(page, "testuser", logs.append, wait_seconds=75)
        self.assertTrue(newly_attended)
        self.assertEqual(page.clicked, 1)
        self.assertTrue(page.visited[0].startswith(posting.LINFREE_ATTENDANCE_SEARCH_URL + "?"))
        self.assertIn(posting.LINFREE_ATTENDANCE_URL, page.visited)
        self.assertEqual(page.clicked_url, posting.LINFREE_ATTENDANCE_URL)
        self.assertIn("stx=testuser", page.visited[0])
        self.assertIn("year=", page.visited[0])
        self.assertIn("month=", page.visited[0])
        self.assertIn("day=", page.visited[0])
        self.assertGreaterEqual(sum(page.waits), 75_000)
        self.assertTrue(any("본인 계정 100P 지급 확인" in item for item in logs))
        self.assertTrue(any("최소 75초 + 안정화 대기 완료" in item for item in logs))

    def test_existing_attendance_without_timestamp_waits_full_window(self):
        import json
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            state_path = Path(folder) / "linfree-attendance-state.json"
            page = FakePage(attended=True)
            logs = []
            with patch("posting.time.monotonic", side_effect=lambda: page.clock):
                newly_attended = posting._linfree_attendance(
                    page, "testuser", logs.append, wait_seconds=60,
                    settle_buffer_seconds=5, state_path=state_path
                )
            self.assertFalse(newly_attended)
            self.assertEqual(page.clicked, 0)
            self.assertGreaterEqual(sum(page.waits), 60_000)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertTrue(state["settled"])
            self.assertTrue(any("완료 시각 미확인" in item for item in logs))


    def test_legacy_attendance_state_is_not_trusted(self):
        import json
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            state_path = Path(folder) / "linfree-attendance-state.json"
            state_path.write_text(json.dumps({
                "schema": 2, "username": "testuser",
                "date": datetime.now().strftime("%Y-%m-%d"),
                "confirmed_at": 1, "settled": True
            }), encoding="utf-8")
            page = FakePage(attended=True)
            with patch("posting.time.monotonic", side_effect=lambda: page.clock):
                posting._linfree_attendance(
                    page, "testuser", lambda message: None,
                    wait_seconds=60, settle_buffer_seconds=0, state_path=state_path
                )
            self.assertEqual(page.clicked, 0)
            self.assertGreaterEqual(sum(page.waits), 60_000)
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["schema"], 3)

    def test_does_not_post_if_attendance_credit_cannot_be_verified(self):
        page = FakePage(attended=False, mark_attended=False)
        with self.assertRaisesRegex(RuntimeError, "100P 지급 내역을 확인하지 못했습니다"):
            posting._linfree_attendance(page, "testuser", lambda message: None, wait_seconds=0)
        self.assertEqual(page.clicked, 1)

    def test_completed_attendance_wait_is_persisted_and_skipped_on_retry(self):
        import json
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            state_path = Path(folder) / "linfree-attendance-state.json"
            page = FakePage(attended=True)
            logs = []
            with patch("posting.time.monotonic", side_effect=lambda: page.clock):
                posting._linfree_attendance(
                    page, "testuser", logs.append, wait_seconds=0,
                    settle_buffer_seconds=0, state_path=state_path
                )
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertTrue(state["settled"])
            retry = FakePage(attended=True)
            retry_logs = []
            posting._linfree_attendance(
                retry, "testuser", retry_logs.append, wait_seconds=60,
                settle_buffer_seconds=5, state_path=state_path
            )
            self.assertLess(sum(retry.waits), 6000)
            self.assertTrue(any("추가 대기 생략" in item for item in retry_logs))



class FakeBody:
    def __init__(self, text):
        self.text = text

    def inner_text(self, timeout=None):
        return self.text


class FakeCaptchaPage:
    def __init__(self, text=""):
        self.body = FakeBody(text)
        self.frames = []

    def locator(self, selector):
        if selector == "body":
            return self.body
        raise AssertionError(f"Unexpected selector: {selector}")


class LinfreePointParsingTests(unittest.TestCase):
    class Page:
        def __init__(self, text):
            self.text = text
        def locator(self, selector):
            return FakeBody(self.text)

    def test_reads_member_point_balance_from_login_header(self):
        self.assertEqual(
            posting._linfree_current_points(self.Page("로그아웃 MP(Member Point) 200 마이페이지")),
            200
        )

    def test_reads_formatted_member_point_balance(self):
        self.assertEqual(
            posting._linfree_current_points(self.Page("MP ( Member Point ) : 1,200")),
            1200
        )

    def test_reads_zero_balance_from_signed_in_account_header(self):
        self.assertEqual(posting._linfree_current_points(self.Page("로그아웃 포인트 0 정보수정")), 0)

    def test_reads_formatted_points_from_signed_in_account_header(self):
        self.assertEqual(posting._linfree_current_points(self.Page("로그아웃 포인트 1,200 정보수정")), 1200)

    def test_reads_point_label_in_account_header_even_when_attendance_link_precedes_it(self):
        self.assertEqual(posting._linfree_current_points(self.Page("로그아웃 출석부 포인트 0 정보수정")), 0)

    def test_does_not_confuse_attendance_board_label_with_member_balance(self):
        self.assertIsNone(posting._linfree_current_points(self.Page("출석부 포인트 0")))

    def test_does_not_guess_from_unlabelled_point_text(self):
        self.assertIsNone(posting._linfree_current_points(self.Page("포인트 1,200")))

    def test_unknown_balance_is_not_guessed(self):
        self.assertIsNone(posting._linfree_current_points(self.Page("로그인 마이페이지")))


class ImageConfirmDiscoveryTests(unittest.TestCase):
    class Control:
        def __init__(self, label="", left=0, bottom=0):
            self.label = label
            self.left = left
            self.bottom = bottom
            self.first = self
        def count(self):
            return 1
        def is_visible(self):
            return True
        def is_enabled(self):
            return True
        def inner_text(self, timeout=None):
            return self.label
        def get_attribute(self, name):
            return None
        def evaluate(self, script):
            return {"top": self.bottom - 20, "left": self.left, "bottom": self.bottom, "dialogTop": 0, "dialogBottom": 410, "clickable": True}

    class Controls:
        def __init__(self, items):
            self.items = items
        def count(self):
            return len(self.items)
        def nth(self, index):
            return self.items[index]

    class Frame:
        def __init__(self, controls, body_text="내 PC 사진 넣기 사진 추가 1장 / 최대 12장 사진"):
            self.controls = controls
            self.body_text = body_text
        def locator(self, selector):
            if selector == "body":
                return ImageConfirmDiscoveryTests.Body(self.body_text)
            if selector in ("button", '[onclick]', "img.button"):
                return self.controls
            return ImageConfirmDiscoveryTests.Controls([])

    class Body:
        def __init__(self, text="내 PC 사진 넣기 사진 추가 1장 / 최대 12장 사진"):
            self.text = text
        def inner_text(self, timeout=None):
            return self.text

    class Page:
        def __init__(self, frames, body_text="내 PC 사진 넣기 사진 추가 1장 / 최대 12장 사진"):
            self.frames = frames
            self.body_text = body_text
        def is_closed(self):
            return False
        def locator(self, selector):
            if selector == "body":
                return ImageConfirmDiscoveryTests.Body(self.body_text)
            return ImageConfirmDiscoveryTests.Controls([])

    class Context:
        def __init__(self, pages):
            self.pages = pages

    def test_detects_open_uploader_dialog_before_more_toolbar_clicks(self):
        page = self.Page([self.Frame(self.Controls([]))])
        self.assertTrue(posting._uploader_dialog_visible(self.Context([page])))

    def test_empty_uploader_dialog_is_not_treated_as_selected_photo(self):
        page = self.Page(
            [self.Frame(self.Controls([]), "내 PC 사진 넣기 사진 추가 0장 / 최대 12장 사진")],
        )
        self.assertEqual(posting._uploader_selected_image_count(self.Context([page])), 0)

    def test_selected_photo_count_is_read_before_confirmation(self):
        page = self.Page([self.Frame(self.Controls([]))])
        self.assertEqual(posting._uploader_selected_image_count(self.Context([page])), 1)

    def test_finds_exact_confirm_button_in_separate_uploader_page(self):
        post_page = self.Page([self.Frame(self.Controls([]))])
        confirm = self.Control("확인")
        uploader_page = self.Page([self.Frame(self.Controls([self.Control("사진 추가"), confirm]))])
        found_page, found_control = posting._find_image_confirm(
            self.Context([post_page, uploader_page])
        )
        self.assertIs(found_page, uploader_page)
        self.assertIs(found_control, confirm)

    def test_finds_image_confirmation_without_asset_url_dependency(self):
        post_page = self.Page([self.Frame(self.Controls([]))])
        confirm_image = self.Control("", left=940, bottom=410)
        cancel_image = self.Control("", left=1000, bottom=410)
        toolbar_image = self.Control("", left=720, bottom=160)
        uploader_page = self.Page([self.Frame(self.Controls([toolbar_image, cancel_image, confirm_image]))])
        found_page, found_control = posting._find_image_confirm(
            self.Context([post_page, uploader_page])
        )
        self.assertIs(found_page, uploader_page)
        self.assertIs(found_control, confirm_image)


class CaptchaStateTests(unittest.TestCase):
    def test_no_challenge_is_ready_to_submit(self):
        page = FakeCaptchaPage("게시글 작성")
        self.assertFalse(posting._captcha_visible(page))
        self.assertTrue(posting._captcha_satisfied(page))

    def test_visible_auto_registration_challenge_is_not_assumed_passed(self):
        page = FakeCaptchaPage("자동등록방지 확인 중")
        self.assertTrue(posting._captcha_visible(page))
        self.assertFalse(posting._captcha_satisfied(page))

    def test_uncertain_submission_is_distinct_from_pre_submit_failure(self):
        self.assertTrue(issubclass(posting.PostSubmissionUncertain, RuntimeError))


class ManualCaptchaPage:
    def __init__(self):
        self.waits = []
        self.frames = []
        self.url = "https://freebene.com/bbs/write.php"

    def is_closed(self):
        return False

    def wait_for_timeout(self, milliseconds):
        self.waits.append(milliseconds)

    def locator(self, selector):
        if selector == "body":
            return FakeBody("자동등록방지 확인이 필요합니다")
        raise AssertionError(f"Unexpected selector: {selector}")


class ManualCaptchaHandoffTests(unittest.TestCase):
    def test_operator_confirmation_hands_off_to_server_side_validation(self):
        page = ManualCaptchaPage()
        checkpoint_calls = []
        def checkpoint(site, stage, url):
            checkpoint_calls.append((site, stage, url))
            return True

        with patch("posting.time.monotonic", side_effect=[0, 1, 30]):
            posting._human_checkpoint(
                page, checkpoint, "프리베네", "등록 전 봇 확인",
                timeout_seconds=180, force_manual=True
            )

        self.assertEqual(len(checkpoint_calls), 1)
        self.assertIn(1200, page.waits)

    def test_linfree_handoff_is_prompted_without_long_initial_wait(self):
        page = ManualCaptchaPage()
        checkpoint_calls = []
        def checkpoint(site, stage, url):
            checkpoint_calls.append((site, stage, url))
            return True

        with patch("posting.time.monotonic", side_effect=[0, 0.05, 0.1]):
            posting._human_checkpoint(
                page, checkpoint, "린프리", "등록 전 보안문자 입력",
                timeout_seconds=240, force_manual=True, prompt_after_seconds=0
            )

        self.assertEqual(len(checkpoint_calls), 1)
        self.assertEqual(page.waits[0], 200)
        self.assertIn(1200, page.waits)



class FakePostLink:
    def __init__(self, text, href):
        self._text, self._href = text, href

    def inner_text(self, timeout=None):
        return self._text

    def get_attribute(self, name):
        return self._href if name == "href" else None


class FakePostLinks:
    def __init__(self, links):
        self.links = links

    def count(self):
        return len(self.links)

    def nth(self, index):
        return self.links[index]


class FakePostPage:
    def __init__(self, links):
        self.url = "https://oraksil.cc/bbs/board.php?bo_table=etc"
        self.links = FakePostLinks(links)

    def is_closed(self):
        return False

    def locator(self, selector):
        if selector == "body":
            return FakeBody("")
        if selector == 'a[href*="wr_id="], a[href*="/"]':
            return self.links
        raise AssertionError(selector)

    def wait_for_timeout(self, milliseconds):
        pass



class FakePostRow:
    def __init__(self, text, links):
        self.text = text
        self.links = FakePostLinks(links)

    def inner_text(self, timeout=None):
        return self.text

    def locator(self, selector):
        if selector == 'a[href*="wr_id="]':
            return self.links
        raise AssertionError(selector)


class FakePostRows:
    def __init__(self, rows):
        self.rows = rows

    def count(self):
        return len(self.rows)

    def nth(self, index):
        return self.rows[index]


class FakeOraksilRowPage(FakePostPage):
    def __init__(self, rows):
        super().__init__([])
        self.rows = FakePostRows(rows)

    def locator(self, selector):
        if selector == "body":
            return FakeBody("")
        if selector in ("tr", "tr, li, .list-item, .bo_tit, .wr_subject, .subject, .list-row, .item"):
            return self.rows
        if selector == 'a[href*="wr_id="], a[href*="/"]':
            return self.links
        raise AssertionError(selector)


class PostVerificationTests(unittest.TestCase):
    def test_finds_new_post_link_when_board_url_does_not_change(self):
        title = "Promo test title"
        page = FakePostPage([
            FakePostLink(title, "board.php?bo_table=etc&wr_id=512447")
        ])
        self.assertEqual(
            posting._verify_post(page, title, page.url, timeout_seconds=1),
            "https://oraksil.cc/bbs/board.php?bo_table=etc&wr_id=512447"
        )


    def test_finds_oraksil_post_when_title_is_on_row_but_not_link(self):
        title = "상도기원 서버 홍보"
        page = FakeOraksilRowPage([
            FakePostRow(title, [FakePostLink("", "board.php?bo_table=etc&wr_id=513492")])
        ])
        self.assertEqual(
            posting._verify_post(page, title, page.url, timeout_seconds=1),
            "https://oraksil.cc/bbs/board.php?bo_table=etc&wr_id=513492"
        )




if __name__ == "__main__":
    unittest.main()
