import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import updater

REPO = updater.REPOSITORY
PAYLOAD = b"MZ" + b"x" * 4094


def make_manifest(version="9.0.0", **changes):
    item = {
        "schema": 1, "channel": "stable", "kind": "onefile", "version": version,
        "url": f"https://github.com/{REPO}/releases/download/promo-v{version}/promo-auto.exe",
        "sha256": hashlib.sha256(PAYLOAD).hexdigest(), "size": len(PAYLOAD),
    }
    item.update(changes)
    return item


class Response(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *args): self.close()


class UpdaterTests(unittest.TestCase):
    def test_numeric_version_order_and_validation(self):
        self.assertGreater(updater.version_tuple("1.1.12"), updater.version_tuple("1.1.9"))
        for bad in ("1.1", "../2.0.0", "1.2.3-beta", None):
            with self.assertRaises(ValueError): updater.version_tuple(bad)

    def test_latest_release_uses_numeric_order(self):
        releases = [
            {"tag_name": "promo-v1.1.9", "id": 1},
            {"tag_name": "other-v9.9.9", "id": 2},
            {"tag_name": "promo-v1.1.12", "id": 3},
            {"tag_name": "promo-v1.1.10", "id": 4},
        ]
        version, release = updater.latest_promo_release(releases)
        self.assertEqual(version, "1.1.12")
        self.assertEqual(release["id"], 3)

    def test_manifest_rejects_wrong_url_hash_size_and_channel(self):
        valid = make_manifest()
        self.assertEqual(updater.validate_manifest(valid, "9.0.0")["version"], "9.0.0")
        for changes in (
            {"url": "https://evil.example/promo-auto.exe"}, {"sha256": "x" * 64},
            {"size": True}, {"size": 0}, {"channel": "testing"}, {"version": "8.0.0"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                updater.validate_manifest({**valid, **changes}, "9.0.0")

    def test_child_environment_resets_pyinstaller(self):
        env = updater.child_env("C:/temp/promo")
        self.assertEqual(env["PYINSTALLER_RESET_ENVIRONMENT"], "1")
        self.assertEqual(env["PROMO_AUTO_SKIP_UPDATE"], "1")
        self.assertEqual(env["PROMO_AUTO_DATA_DIR"], "C:/temp/promo")
        self.assertNotIn("PROMO_AUTO_UPDATE_ACK", env)

    def test_download_checks_size_hash_and_pe_header(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "candidate.exe"
            with patch.object(updater, "open_url", return_value=Response(PAYLOAD)):
                updater.download(make_manifest(), target)
            self.assertEqual(target.read_bytes(), PAYLOAD)
            with patch.object(updater, "open_url", return_value=Response(PAYLOAD)):
                with self.assertRaises(ValueError):
                    updater.download(make_manifest(sha256="0" * 64), Path(folder) / "bad.exe")

    def test_download_reports_byte_progress(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "candidate.exe"
            progress = []
            with patch.object(updater, "open_url", return_value=Response(PAYLOAD)):
                updater.download(make_manifest(), target, progress_callback=lambda *args: progress.append(args))
            self.assertTrue(progress)
            self.assertEqual(progress[-1], ("download", len(PAYLOAD), len(PAYLOAD)))

    def test_failed_release_is_not_retried(self):
        with tempfile.TemporaryDirectory() as folder:
            appdir = Path(folder)
            (appdir / "update-state.json").write_text(
                json.dumps({"failed_version": "9.0.0"}), encoding="utf-8"
            )
            release = {"tag_name": "promo-v9.0.0", "assets": [
                {"name": "update.json", "browser_download_url": "https://github.com/update.json"}
            ]}
            with patch.object(updater, "APP_DIR", appdir), patch.object(updater, "open_url") as open_mock:
                open_mock.side_effect = [
                    Response(json.dumps([release]).encode()),
                    Response(json.dumps(make_manifest()).encode()),
                ]
                self.assertIsNone(updater.prepare_update(Path(folder) / "app.exe"))
                self.assertEqual(open_mock.call_count, 2)


if __name__ == "__main__":
    unittest.main()
