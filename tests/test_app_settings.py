import json
import tempfile
import unittest
from pathlib import Path

from desktop_app import load_image_setting, save_image_setting


class ImageSettingTests(unittest.TestCase):
    def test_missing_settings_uses_legacy_default(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "settings.json"
            fallback = str(Path(folder) / "old-promo.jpg")
            self.assertEqual(load_image_setting(target, fallback), fallback)

    def test_selected_image_path_persists_and_loads(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "settings.json"
            selected = Path(folder) / "selected promo.jpg"
            save_image_setting(target, selected)
            self.assertEqual(load_image_setting(target), str(selected.resolve()))
            data = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(data["schema"], 1)

    def test_corrupt_settings_falls_back_without_crashing(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "settings.json"
            target.write_text("{broken", encoding="utf-8")
            self.assertEqual(load_image_setting(target, "fallback.jpg"), "fallback.jpg")


if __name__ == "__main__":
    unittest.main()
