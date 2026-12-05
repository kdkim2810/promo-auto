import unittest
from desktop_app import collect_successful_post_urls


class SuccessfulPostUrlCopyTests(unittest.TestCase):
    def test_copies_only_successful_urls_in_site_order(self):
        results = {
            "오락실": {"status": "게시 성공", "url": "https://oraksil.cc/post/5"},
            "프리월드": {"status": "게시 성공", "url": "https://free-world.xyz/post/3"},
            "린프리": {"status": "실패: 출석 실패", "url": "https://linfree.net/"},
            "프리베네": {"status": "게시 성공 (이미지 업로드 안함)", "url": "https://freebene.com/post/1"},
            "투데이존": {"status": "게시 성공", "url": "https://todayzo.net/post/4"},
        }
        self.assertEqual(
            collect_successful_post_urls(results),
            "\n".join([
                "https://freebene.com/post/1",
                "https://free-world.xyz/post/3",
                "https://todayzo.net/post/4",
                "https://oraksil.cc/post/5",
            ])
        )

    def test_ignores_missing_or_invalid_urls(self):
        results = {
            "프리베네": {"status": "게시 성공", "url": ""},
            "프리월드": {"status": "게시 성공", "url": "javascript:alert(1)"},
            "린프리": {"status": "확인 필요 (중복 방지)", "url": "https://linfree.net/board"},
        }
        self.assertEqual(collect_successful_post_urls(results), "")


if __name__ == "__main__":
    unittest.main()
