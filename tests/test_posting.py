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
        self.point_text = "로그아웃 MP(Member Point) 210"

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
            return FakeBody(self.point_text)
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
    def test_attendance_click_is_followed_by_homepage_200p_check_and_75s_wait(self):
        page = FakePage()
        logs = []
        with patch("posting.time.monotonic", side_effect=lambda: page.clock):
            result = posting._linfree_attendance(page, "testuser", logs.append)
        self.assertTrue(result)
        self.assertEqual(page.clicked, 1)
        self.assertEqual(page.clicked_url, posting.LINFREE_ATTENDANCE_URL)
        self.assertIn("https://linfree.net/", page.visited[-1])
        self.assertGreaterEqual(sum(page.waits), 75_000)
        self.assertTrue(any("기준 210P 이상 확인" in item for item in logs))
        self.assertFalse(any("210P 확인(기준" in item for item in logs))

    def test_attendance_is_rejected_when_homepage_balance_is_not_200p(self):
        page = FakePage()
        page.point_text = "로그아웃 MP(Member Point) 100"
        with self.assertRaises(posting.LinfreeInsufficientPoints) as ctx:
            posting._linfree_attendance(page, "testuser", lambda message: None)
        # Exact balance must never appear in the error/log text.
        self.assertNotIn("100P", str(ctx.exception))
        self.assertIn("210P", str(ctx.exception))
        self.assertEqual(page.clicked, 1)
        self.assertIn("https://linfree.net/", page.visited[-1])
        self.assertEqual(sum(page.waits), 1200 + 700)

    def test_requires_saved_username_before_navigation(self):
        page = FakePage()
        with self.assertRaisesRegex(RuntimeError, "계정 아이디"):
            posting._linfree_attendance(page, "", lambda message: None)
        self.assertEqual(page.visited, [])

    def test_existing_210p_skips_attendance_and_cooldown(self):
        page = FakePage()
        logs = []
        result = posting._linfree_prepare_for_post(page, "", logs.append)
        self.assertFalse(result)
        self.assertEqual(page.visited, ["https://linfree.net/"])
        self.assertEqual(sum(page.waits), 800)
        self.assertTrue(any("출석 및 대기 생략" in item for item in logs))

    def test_existing_200p_runs_attendance_under_new_threshold(self):
        page = FakePage()
        page.point_text = "로그아웃 MP(Member Point) 200"
        logs = []
        with patch("posting._linfree_attendance", return_value=True) as attendance:
            result = posting._linfree_prepare_for_post(page, "testuser", logs.append)
        self.assertTrue(result)
        attendance.assert_called_once()
        self.assertTrue(any("기준 210P 미달" in item for item in logs))
        self.assertFalse(any("200P" in item for item in logs))

    def test_existing_250p_skips_attendance(self):
        page = FakePage()
        page.point_text = "로그아웃 MP(Member Point) 250"
        with patch("posting._linfree_attendance") as attendance:
            result = posting._linfree_prepare_for_post(page, "", lambda message: None)
        self.assertFalse(result)
        attendance.assert_not_called()

    def test_balance_below_200p_runs_attendance(self):
        page = FakePage()
        page.point_text = "로그아웃 MP(Member Point) 100"
        logs = []
        with patch("posting._linfree_attendance", return_value=True) as attendance:
            result = posting._linfree_prepare_for_post(page, "testuser", logs.append)
        self.assertTrue(result)
        attendance.assert_called_once()
        self.assertTrue(any("기준 210P 미달" in item for item in logs))
        self.assertFalse(any("100P" in item for item in logs))

    def test_missing_image_is_reported_without_blocking_post(self):
        logs = []
        self.assertFalse(posting._attach_image(None, "", "테스트 사이트", log=logs.append))
        self.assertTrue(any("이미지 업로드 안함" in item for item in logs))


class FakeBody:
    def __init__(self, text):
        self.text = text

    def inner_text(self, timeout=None):
        return self.text


class FakeCaptchaPage:
    def __init__(self, text="", title="", url=""):
        self.body = FakeBody(text)
        self.frames = []
        self._title = title
        self.url = url

    def title(self):
        return self._title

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

    def test_freebene_string_entry_prompt_is_detected_as_manual_challenge(self):
        page = FakeCaptchaPage("게시글 작성 표시된 문자를 입력하세요")
        self.assertTrue(posting._captcha_visible(page))
        self.assertFalse(posting._captcha_satisfied(page))

    def test_freebene_human_verification_interstitial_is_detected(self):
        page = FakeCaptchaPage(
            "계속하기 전에 보안 검사를 완료하세요 "
            "이 단계는 사용자가 봇이 아님을 확인하여 계정을 보호합니다 시작",
            title="사용자가 인간인지 확인",
            url="https://freebene.com/etc/write",
        )
        self.assertTrue(posting._captcha_visible(page))
        self.assertFalse(posting._captcha_satisfied(page))

    def test_freebene_human_check_is_detected_from_title_when_body_text_is_missing(self):
        page = FakeCaptchaPage(
            "", title="사용자가 인간인지 확인",
            url="https://freebene.com/etc/write",
        )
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



class SiteSpecificBodyTests(unittest.TestCase):
    def test_todayzone_uses_only_the_discord_link_as_body(self):
        self.assertEqual(
            posting._site_specific_body("투데이존", posting.PROMO_BODY),
            "디스코드 바로가기: https://discord.gg/VkWqG93gzW"
        )

    def test_freebene_replaces_unsupported_emoji_with_similar_symbols(self):
        converted = posting._site_specific_body("프리베네", posting.PROMO_BODY)
        self.assertIn("※ 기본 설정", converted)
        self.assertIn("✧ 계정 활성화", converted)
        self.assertIn("▤ 초보자 군영", converted)
        self.assertIn("★ 빠른 성장", converted)
        self.assertIn("▶ 디스코드 바로가기", converted)
        self.assertNotIn("📌", converted)
        self.assertNotIn("🎁", converted)
        self.assertNotIn("📜", converted)

    def test_other_sites_keep_the_original_body(self):
        self.assertEqual(posting._site_specific_body("린프리", posting.PROMO_BODY), posting.PROMO_BODY)

    def test_body_normalization_ignores_editor_whitespace_only(self):
        self.assertEqual(
            posting._normalize_body_text("  디스코드\n 바로가기  "),
            "디스코드 바로가기"
        )


class FreeWorldUploadRetryTests(unittest.TestCase):
    def test_upload_is_attempted_once_when_first_image_appears_after_ten_seconds(self):
        attempts = []
        waits = []
        visible = [True]
        result = posting._freeworld_upload_with_retry(
            lambda: attempts.append("upload"),
            waits.append,
            lambda: visible[0],
        )
        self.assertTrue(result)
        self.assertEqual(attempts, ["upload"])
        self.assertEqual(waits, [10000])

    def test_retries_same_upload_once_only_when_image_is_still_missing(self):
        attempts = []
        waits = []
        states = iter([False, True])
        result = posting._freeworld_upload_with_retry(
            lambda: attempts.append("same-input"),
            waits.append,
            lambda: next(states),
        )
        self.assertTrue(result)
        self.assertEqual(attempts, ["same-input", "same-input"])
        self.assertEqual(waits, [10000, 10000])

    def test_stops_after_second_ten_second_check_without_third_upload(self):
        attempts = []
        waits = []
        result = posting._freeworld_upload_with_retry(
            lambda: attempts.append("same-input"),
            waits.append,
            lambda: False,
        )
        self.assertFalse(result)
        self.assertEqual(attempts, ["same-input", "same-input"])
        self.assertEqual(waits, [10000, 10000])
