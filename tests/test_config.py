import json
import tempfile
import unittest
from pathlib import Path

from apex_clipper.config import AppConfig, load_config, save_config


class ConfigTests(unittest.TestCase):
    def test_theme_defaults_to_dark_and_loads_light(self):
        self.assertEqual(AppConfig().theme, "dark")

        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "config.json"
            config_path.write_text(json.dumps({"theme": "light"}), encoding="utf-8")

            self.assertEqual(load_config(config_path).theme, "light")

    def test_hardware_permission_requires_explicit_json_true(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            for value in (False, None, "false", "true", 1, ["yes"], {"allowed": True}, True):
                with self.subTest(value=value):
                    path.write_text(json.dumps({"allow_hardware_detection": value}), encoding="utf-8")
                    self.assertIs(load_config(path).allow_hardware_detection, value is True)

    def test_player_volume_defaults_and_bounds(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text("{}", encoding="utf-8")
            legacy = load_config(path)
            self.assertEqual(legacy.player_volume, 80)
            self.assertFalse(legacy.player_muted)
            for value, expected in ((-2, 1), (120, 100), ("invalid", 80)):
                with self.subTest(value=value):
                    path.write_text(json.dumps({"player_volume": value}), encoding="utf-8")
                    self.assertEqual(load_config(path).player_volume, expected)

    def test_invalid_theme_falls_back_to_dark_and_save_uses_given_path(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "config.json"
            config_path.write_text(json.dumps({"theme": "midnight"}), encoding="utf-8")
            self.assertEqual(load_config(config_path).theme, "dark")

            cfg = AppConfig(recordings_dir=temp_dir, output_dir=temp_dir, theme="light")
            save_config(cfg, config_path)
            self.assertEqual(json.loads(config_path.read_text(encoding="utf-8"))["theme"], "light")


if __name__ == "__main__":
    unittest.main()
