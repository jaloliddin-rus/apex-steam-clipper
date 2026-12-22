"""The real window with the real scanning thread: what happens where the Clips page, scanning and the settings meet.

Only the recording and what is seen in it are made up.
"""
from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path
import shutil
import threading
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_MEDIA_BACKEND", "ffmpeg")

from PySide6.QtCore import QFile, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox, QSystemTrayIcon

from apex_clipper import gui
from apex_clipper.cache import StarredClips
from apex_clipper.config import load_config
from tests import test_scan_progress as scans
from tests.test_scan_progress import SID, SID2, FakeDetector

LEFT = Qt.MouseButton.LeftButton
CLIP = "2026-01-01_01-00-00/apex_20260101_010000_00m15s_knock_elim.mp4"


class TogetherTests(scans.ScanTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        scans.setUpModule()
        cls.addClassCleanup(scans.tearDownModule)
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, {"APPDATA": str(self.root / "appdata")}))
        self.enterContext(patch.object(gui, "list_steam_accounts", return_value=[]))
        self.enterContext(patch.object(gui.MainWindow, "_enqueue_thumbs"))
        self.toast = self.enterContext(patch.object(QSystemTrayIcon, "showMessage"))
        self.enterContext(patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True))
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))
        self.question = self.enterContext(patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes))
        self.go_on = threading.Event()
        self.det = FakeDetector((21, "knock"), (24, "elimination"))
        self.enterContext(patch("apex_clipper.detector.ApexDetector", return_value=self.det))
        self.record()

    def hold_at_40(self) -> None:
        """The scan waits at second 40, until go_on is set."""
        self.det.hook = lambda sec: sec == 40 and self.go_on.wait(60)

    def window(self, *, auto_watch: bool) -> gui.MainWindow:
        win = gui.MainWindow(replace(self.cfg, auto_watch_paused=not auto_watch), start_worker=False)
        self.addCleanup(win.shutdown_for_quit)
        self.addCleanup(self.go_on.set)
        win.show()
        win.worker.start()
        return win

    def wait_for(self, check) -> None:
        end = time.monotonic() + 60
        while not check():
            self.assertLess(time.monotonic(), end, "timed out")
            self.app.processEvents()
            time.sleep(0.01)

    def result(self, win: gui.MainWindow) -> str:
        """Wait for the end of a scan. Returns what the header says about it."""
        self.wait_for(lambda: win.last_result_label.isVisible())
        win.last_result_label.setVisible(False)
        return win.last_result_label.toolTip().split("  ", 1)[1]

    def auto_watch_looks_again(self, win: gui.MainWindow) -> None:
        for _ in range(3):
            win.worker._wake_event.set()
            self.wait_for(lambda: not win.worker._wake_event.is_set())
            time.sleep(0.2)
            self.app.processEvents()

    # ---------- From a click to the result ----------
    def test_scan_selected_and_scan_again(self) -> None:
        self.record(sid=SID2)
        win = self.window(auto_watch=False)
        win.tabs.setCurrentIndex(1)
        table = win.session_table
        row = [sess.session_id for sess in win._discovered_sessions].index(SID)
        self.assertFalse(win.btn_scan_selected.isEnabled())
        QTest.mouseClick(table.viewport(), LEFT, pos=table.visualItemRect(table.item(row, 1)).center())
        self.assertEqual(win.btn_scan_selected.text(), "Scan Selected (1)")
        QTest.mouseClick(win.btn_scan_selected, LEFT)
        self.assertFalse(win.btn_scan_selected.isEnabled() or win.btn_scan_now.isEnabled() or win.btn_delete_sessions.isEnabled())
        self.assertEqual(self.result(win), "1 new clip saved.")
        self.assertEqual([table.item(r, 4).text() for r in (row, 1 - row)], ["Scanned, 1 clip", "Not scanned"])

        seen = len(self.det.seconds)
        QTest.mouseClick(win.btn_scan_selected, LEFT)
        self.assertEqual(self.result(win), "Everything you picked is scanned already. Tick Scan again to scan it once more.")
        self.assertEqual(len(self.det.seconds), seen)
        win.cb_force_rescan.click()
        QTest.mouseClick(win.btn_scan_selected, LEFT)
        self.assertEqual(self.result(win), "1 clip saved.")
        self.assertEqual(len(self.det.seconds), 2 * seen)

    def test_choose_folder(self) -> None:
        other = self.root / "other"
        shutil.copytree(self.root / "video", other / "video")
        win = self.window(auto_watch=False)
        win.tabs.setCurrentIndex(1)
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(other)):
            win._choose_session_folder()
        self.assertEqual((win.ed_session_dir.text(), win.session_table.rowCount()), (str(other), 1))
        self.assertEqual(win.session_feedback.text(), "Found 1 Apex recording in this folder.")

    # ---------- Pause, Stop and the Auto-Watch switch ----------
    def test_pause_and_resume(self) -> None:
        self.hold_at_40()
        win = self.window(auto_watch=False)
        win.btn_scan_now.click()
        self.wait_for(lambda: self.det.seconds[-1:] == [40] and win.btn_pause_scan.isVisible())
        QTest.mouseClick(win.btn_pause_scan, LEFT)
        self.app.processEvents()
        self.assertEqual((win.btn_pause_scan.text(), win.session_feedback.text()), ("Resume Scan", "Scan paused."))
        self.go_on.set()
        time.sleep(0.5)
        seen = len(self.det.seconds)
        time.sleep(0.5)
        self.assertEqual(len(self.det.seconds), seen)
        QTest.mouseClick(win.btn_pause_scan, LEFT)
        self.assertEqual(self.result(win), "1 new clip saved.")
        self.assertEqual((win.btn_pause_scan.text(), self.entry()[0]), ("Pause Scan", 60))

    def test_stop_works_in_every_scan_and_is_kept_when_settings_are_saved(self) -> None:
        self.hold_at_40()
        win = self.window(auto_watch=True)
        for _ in range(2):
            seen = len(self.det.seconds)
            self.wait_for(lambda: len(self.det.seconds) > seen and self.det.seconds[-1] == 40 and win.btn_stop_scan.isVisible())
            self.assertTrue(win.btn_stop_scan.isEnabled() and win.btn_pause_scan.isEnabled())
            QTest.mouseClick(win.btn_stop_scan, LEFT)
            self.go_on.set()
            self.assertIn("Scan stopped", self.result(win))
            seen = len(self.det.seconds)
            win.tabs.setCurrentIndex(2)
            win.cb_notify.click()
            win.btn_save_settings.click()
            self.auto_watch_looks_again(win)
            self.assertEqual(len(self.det.seconds), seen)
            self.go_on.clear()
            win.btn_scan_now.click()

    def test_auto_watch_switched_off_during_its_scan(self) -> None:
        self.hold_at_40()
        win = self.window(auto_watch=True)
        self.wait_for(lambda: self.det.seconds[-1:] == [40])
        win.btn_pause.click()
        self.go_on.set()
        self.assertIn("Auto-Watch was turned off", self.result(win))
        self.assertEqual((win.status_label.toolTip(), load_config().auto_watch_paused), ("Auto-Watch is off", True))
        self.assertLess(self.entry()[0], 60)
        win.btn_pause.click()
        self.result(win)
        self.assertEqual((self.entry()[0], load_config().auto_watch_paused), (60, False))

    # ---------- Clips that are saved again ----------
    def test_star_and_selection_go_to_the_new_clip(self) -> None:
        self.det.banners = ((21, "knock"), (24, "assist"))
        win = self.window(auto_watch=True)
        self.result(win)
        win._on_star_clicked(win.clip_list.item(0))
        self.det.banners = ((21, "knock"), (24, "elimination"))
        win.tabs.setCurrentIndex(1)
        win.btn_clear_cache.click()  # Auto-Watch scans everything again
        self.assertEqual(self.result(win), "1 new clip saved. 1 older copy went to the Recycle Bin.")
        self.assertEqual([key for key in (self.out / CLIP,) if str(key) in win._clip_items], [win._current_clip])
        self.assertEqual((win.clip_list.count(), win.clip_list.item(0).starred), (1, True))
        self.assertIn(CLIP, StarredClips(self.out))
        self.assertEqual(win.seek_slider._marks, [(6.0, "knock"), (9.0, "elimination")])

    # ---------- Other folders ----------
    def test_new_clips_folder(self) -> None:
        win = self.window(auto_watch=True)
        self.result(win)
        seen = len(self.det.seconds)
        new = self.root / "new clips"
        own = new / "session" / "my own.mp4"
        own.parent.mkdir(parents=True)
        own.write_bytes(b"x")
        win.tabs.setCurrentIndex(2)
        win.ed_out_dir.setText(str(new))
        win.btn_save_settings.click()
        self.auto_watch_looks_again(win)
        self.assertEqual(len(self.det.seconds), seen)  # nothing is scanned a second time
        win._on_star_clicked(win._clip_items[str(own)])
        self.assertIn("session/my own.mp4", StarredClips(new))
        self.assertNotIn("session/my own.mp4", StarredClips(self.out))

    def test_new_recordings_folder(self) -> None:
        win = self.window(auto_watch=False)
        other = self.root / "other"
        (other / "timelines").mkdir(parents=True)
        shutil.move(self.root / "video", other / "video")
        win.tabs.setCurrentIndex(2)
        win.ed_rec_dir.setText(str(other))
        win.btn_save_settings.click()
        win.tabs.setCurrentIndex(1)
        self.assertEqual(win.session_table.item(0, 4).text(), "Not scanned")
        win.btn_scan_now.click()
        self.assertEqual(self.result(win), "1 new clip saved.")
        self.assertEqual(win.session_table.item(0, 4).text(), "Scanned, 1 clip")

    # ---------- While the delete question is open ----------
    def test_scan_or_new_footage_during_the_delete_question(self) -> None:
        win = self.window(auto_watch=False)
        win.tabs.setCurrentIndex(1)
        folder = self.root / "video" / SID

        def scan_starts(*_args) -> QMessageBox.StandardButton:
            win._is_scanning = True
            return QMessageBox.StandardButton.Yes

        def steam_goes_on(*_args) -> QMessageBox.StandardButton:
            os.utime(folder)
            return QMessageBox.StandardButton.Yes

        for path in (*folder.iterdir(), folder):
            os.utime(path, (time.time() - 3600,) * 2)
        for answer, text in ((scan_starts, "A scan started"), (steam_goes_on, "Steam is recording it again")):
            with self.subTest(text), patch.object(QFile, "moveToTrash") as trash:
                win._is_scanning = False
                win._set_all_session_checks(True)
                self.question.side_effect = answer
                win.btn_delete_sessions.click()
                trash.assert_not_called()
                self.assertIn(text, self.warning.call_args.args[2])

    def test_look_is_remembered(self) -> None:
        win = self.window(auto_watch=False)
        self.addCleanup(self.app.setStyleSheet, self.app.styleSheet())
        for theme, button in (("light", "Dark"), ("dark", "Light")):
            win.btn_theme.click()
            self.assertEqual((load_config().theme, win.btn_theme.text()), (theme, button))


if __name__ == "__main__":
    unittest.main()
