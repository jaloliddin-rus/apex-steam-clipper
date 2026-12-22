from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_MEDIA_BACKEND", "ffmpeg")

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QApplication, QMessageBox

import apex_clipper.gui as gui_mod
from apex_clipper.config import AppConfig, config_path, load_config
from apex_clipper.steam import _enumerate_dxgi_adapters, detect_video_devices


class V5FeatureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication(sys.argv)

    def test_dxgi_adapter_enumeration_and_device_list(self) -> None:
        if sys.platform == "win32":
            adapters = _enumerate_dxgi_adapters()
            for idx, name, vendor_id in adapters:
                self.assertGreaterEqual(idx, 0)
                self.assertTrue(name)
                self.assertNotIn("microsoft basic", name.lower())
                self.assertGreater(vendor_id, 0)
        devs = detect_video_devices()
        keys = [k for k, _ in devs]
        self.assertIn("auto", keys)
        self.assertIn("cpu", keys)

    def test_player_keeps_quiet_volume_and_mute_across_restarts(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"APPDATA": tmp}),
            patch.object(gui_mod, "list_steam_accounts", return_value=[]),
            patch.object(gui_mod, "set_autostart_enabled"),
        ):
            win = gui_mod.MainWindow(AppConfig(recordings_dir=tmp, output_dir=tmp), start_worker=False)
            try:
                win.vol_slider.setValue(3)
                self.assertAlmostEqual(win.audio.volume(), 0.03)
                win.btn_mute.click()
                win._save_settings()
                saved = load_config(config_path())
                self.assertTrue(saved.player_muted)
                self.assertEqual(saved.player_volume, 3)
            finally:
                win.shutdown_for_quit()

            reopened = gui_mod.MainWindow(load_config(), start_worker=False, defer_initial_load=True)
            try:
                self.assertEqual(reopened.audio.volume(), 0)
                self.assertEqual(reopened.btn_mute.text(), "Unmute")
                reopened.btn_mute.click()
                self.assertEqual(reopened.vol_slider.value(), 3)
                self.assertAlmostEqual(reopened.audio.volume(), 0.03)
            finally:
                reopened.shutdown_for_quit()
            self.assertFalse(load_config().player_muted)

    def test_player_poster_tracks_cached_and_new_gallery_images(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(gui_mod, "list_steam_accounts", return_value=[]),
            patch.object(gui_mod.MainWindow, "_enqueue_thumbs"),
            patch.object(gui_mod.QMediaPlayer, "setSource"),
        ):
            root = Path(tmp)
            first = root / "first.mp4"
            first.touch()
            thumbs = root / ".thumbs"
            thumbs.mkdir()
            frame = QPixmap(96, 54)
            frame.fill(Qt.GlobalColor.red)
            self.assertTrue(frame.save(str(thumbs / "first.jpeg")))
            win = gui_mod.MainWindow(AppConfig(recordings_dir=tmp, output_dir=tmp), start_worker=False)
            try:
                self.assertIs(win.player_stack.currentWidget(), win.clip_poster)
                self.assertEqual(win.clip_poster.pixmap().size(), frame.size())
                second = root / "second.mp4"
                second.touch()
                win._on_clip_saved(str(second))
                win.clip_list.setCurrentItem(win._clip_items[str(second)])
                self.assertTrue(win.clip_poster.pixmap().isNull())
                second_thumb = str(thumbs / "second.jpeg")
                frame.fill(Qt.GlobalColor.blue)
                self.assertTrue(frame.save(second_thumb))
                win._on_thumb_ready(win._thumb_epoch - 1, str(second), second_thumb, 1.0)
                win._on_thumb_ready(win._thumb_epoch, str(first), str(thumbs / "first.jpeg"), 1.0)
                self.assertTrue(win.clip_poster.pixmap().isNull())
                win._on_thumb_ready(win._thumb_epoch, str(second), second_thumb, 1.0)
                self.assertGreater(win.clip_poster.pixmap().toImage().pixelColor(0, 0).blue(), 240)
                first.unlink()
                second.unlink()
                win.refresh_clips()
                self.assertTrue(win.clip_poster.pixmap().isNull())
            finally:
                win.shutdown_for_quit()

    def test_turbo_disables_fps_spinbox_and_step_buttons(self) -> None:
        orig_save = gui_mod.save_config
        orig_auto = gui_mod.set_autostart_enabled
        gui_mod.save_config = lambda cfg, path=None: Path("dummy")
        gui_mod.set_autostart_enabled = lambda enabled, reg_name="ApexClipper": None
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                cfg = AppConfig(recordings_dir=tmpdir, output_dir=tmpdir)
                win = gui_mod.MainWindow(cfg, start_worker=False)
                self.assertTrue(win.sp_fps.isEnabled())
                self.assertTrue(all(b.isEnabled() for b in win._fps_step_btns))
                win.cmb_speed.setCurrentIndex(win.cmb_speed.findData("turbo"))
                self.assertFalse(win.sp_fps.isEnabled())
                self.assertFalse(win.cmb_workers.isEnabled())
                self.assertTrue(all(not b.isEnabled() for b in win._fps_step_btns))
                win.cmb_speed.setCurrentIndex(win.cmb_speed.findData("accurate"))
                self.assertTrue(win.sp_fps.isEnabled())
                self.assertTrue(all(b.isEnabled() for b in win._fps_step_btns))
                win.close()
        finally:
            gui_mod.save_config = orig_save
            gui_mod.set_autostart_enabled = orig_auto

    def test_delete_selected_sessions_blocks_recent_and_scanning(self) -> None:
        orig_save = gui_mod.save_config
        orig_auto = gui_mod.set_autostart_enabled
        orig_warn = QMessageBox.warning
        gui_mod.save_config = lambda cfg, path=None: Path("dummy")
        gui_mod.set_autostart_enabled = lambda enabled, reg_name="ApexClipper": None
        warnings: list[tuple[str, str]] = []
        QMessageBox.warning = staticmethod(lambda _p, title, text: warnings.append((title, text)))
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                sess_dir = root / "video" / "bg_1172470_20261217_060000"
                sess_dir.mkdir(parents=True)
                (sess_dir / "init-stream0.m4s").write_bytes(b"init")
                (sess_dir / "chunk-stream0-00001.m4s").write_bytes(b"chunk")
                cfg = AppConfig(recordings_dir=str(root), output_dir=str(root / "out"))
                win = gui_mod.MainWindow(cfg, start_worker=False)
                self.assertEqual(win.session_table.rowCount(), 1)
                win.session_table.item(0, 0).setCheckState(Qt.CheckState.Checked)

                # Freshly created folder (<60s old) must be blocked as active recording
                win._delete_selected_sessions()
                self.assertTrue(sess_dir.exists())
                self.assertTrue(any("Active Recording" in t for t, _ in warnings), warnings)

                # Active scan must also block deletion
                warnings.clear()
                win._is_scanning = True
                win._delete_selected_sessions()
                self.assertTrue(any("Deletion Blocked" in t for t, _ in warnings), warnings)
                win.close()
        finally:
            gui_mod.save_config = orig_save
            gui_mod.set_autostart_enabled = orig_auto
            QMessageBox.warning = orig_warn


if __name__ == "__main__":
    unittest.main()
