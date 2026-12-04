import unittest

from updater import _latest_promo_release, _version_tuple


class UpdaterVersionTests(unittest.TestCase):
    def test_version_tuple(self):
        self.assertGreater(_version_tuple("1.1.12"), _version_tuple("1.1.9"))

    def test_latest_release_uses_semver_not_api_order(self):
        releases = [
            {"tag_name": "promo-v1.1.1", "id": 1},
            {"tag_name": "other-v9.9.9", "id": 2},
            {"tag_name": "promo-v1.1.10", "id": 3},
            {"tag_name": "promo-v1.1.2", "id": 4},
        ]
        version, release = _latest_promo_release(releases)
        self.assertEqual(version, "1.1.10")
        self.assertEqual(release["id"], 3)

    def test_ignores_malformed_promo_tags(self):
        self.assertIsNone(_latest_promo_release([{"tag_name": "promo-vbad"}]))


if __name__ == "__main__":
    unittest.main()
