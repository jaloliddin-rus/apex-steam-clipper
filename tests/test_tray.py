import os
from contextlib import ExitStack
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication, QMessageBox, QSystemTrayIcon

from apex_clipper import gui
from apex_clipper.config import AppConfig, load_config


class TrayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.dict(os.environ, {"APPDATA": str(self.root)}))
        stack.enter_context(patch.object(gui, "list_steam_accounts", return_value=[]))
        self.available = stack.enter_context(patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True))
        self.supported = stack.enter_context(patch.object(QSystemTrayIcon, "supportsMessages", return_value=True))
        self.toast = stack.enter_context(patch.object(QSystemTrayIcon, "showMessage"))
        self.dialog = stack.enter_context(patch.object(QMessageBox, "information"))
        stack.enter_context(patch.object(gui.MainWindow, "_enqueue_thumbs"))
        stack.enter_context(patch.object(gui.QMediaPlayer, "setSource"))

    def window(self, cfg=None):
        if cfg is None:
            cfg = AppConfig(recordings_dir=str(self.root), output_dir=str(self.root))
        win = gui.MainWindow(cfg, start_worker=False, defer_initial_load=True)
        self.addCleanup(win.shutdown_for_quit)
        self.addCleanup(win.hide)
        return win

    def test_window_comes_back_as_large_as_it_was(self):
        for show, maximized in ((gui.MainWindow.showMaximized, True), (gui.MainWindow.show, False)):
            for hide in (gui.MainWindow.close, gui.MainWindow.showMinimized, lambda win: None):  # it can be open already
                with self.subTest(maximized=maximized, hide=hide):
                    win = self.window()
                    show(win)
                    hide(win)
                    win.restore_window()
                    self.assertEqual((win.isVisible(), win.isMinimized(), win.isMaximized()), (True, False, maximized))

    def test_first_visible_close_explains_tray_and_remembers_across_restarts(self):
        win = self.window()
        win.cfg.notify_on_clips = False
        win.close()
        self.toast.assert_not_called()
        win.show()
        win.tabs.setCurrentIndex(1)
        win.close()
        self.assertFalse(win.isVisible())
        self.toast.assert_called_once()
        message = self.toast.call_args.args[1]
        self.assertIn("clock", message)
        self.assertIn("Quit", message)
        win.tray.messageClicked.emit()
        self.assertTrue(win.isVisible())
        self.assertEqual(win.tabs.currentIndex(), 1)
        win.close()
        reopened = self.window(load_config())
        reopened.show()
        reopened.close()
        self.toast.assert_called_once()
        self.assertTrue(load_config().tray_hint_shown)

    def test_close_that_quits_does_not_consume_hint(self):
        for enabled, available in [(False, True), (True, False)]:
            with self.subTest(enabled=enabled, available=available):
                self.available.return_value = available
                win = self.window()
                win.cfg.minimize_to_tray = enabled
                win.show()
                with patch.object(win, "quit_app") as quit_app:
                    win.close()
                quit_app.assert_called_once()
                self.assertFalse(win.cfg.tray_hint_shown)
        self.toast.assert_not_called()
        self.dialog.assert_not_called()

    def test_unavailable_tray_can_appear_later_and_use_dialog_fallback(self):
        self.available.return_value = False
        win = self.window()
        self.assertTrue(win.tray.isVisible())  # Registered even before the taskbar appears.
        win.show()
        self.available.return_value = True
        self.supported.return_value = False
        win.close()
        self.dialog.assert_called_once()
        self.toast.assert_not_called()
        self.assertTrue(load_config().tray_hint_shown)
        self.assertFalse(win.isVisible())

    def test_clip_message_selects_newest_while_regular_refresh_preserves_selection(self):
        old = self.root / "old.mp4"
        new = self.root / "new.mp4"
        old.touch()
        new.touch()
        os.utime(old, (1_700_000_000, 1_700_000_000))
        os.utime(new, (1_700_000_100, 1_700_000_100))
        win = self.window()
        win.show()
        win.tabs.setCurrentIndex(1)
        win.clip_list.setCurrentRow(1)
        win.refresh_clips()
        self.assertEqual(win._current_clip, old)
        win._on_batch_finished(1, ["knock"], "Saved one clip.")
        win.tray.messageClicked.emit()
        self.assertEqual(win.tabs.currentIndex(), 0)
        self.assertEqual(win._current_clip, new)
