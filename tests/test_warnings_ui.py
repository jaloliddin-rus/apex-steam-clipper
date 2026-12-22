import json
import os
from contextlib import ExitStack
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_MEDIA_BACKEND", "ffmpeg")

import imageio_ffmpeg
from PySide6.QtCore import QFile, Qt
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton, QSystemTrayIcon

from apex_clipper import gui
from apex_clipper.config import AppConfig
from apex_clipper.steam import SteamSession

PLAYING = QMediaPlayer.PlaybackState.PlayingState


def make_clip(path, audio):
    subprocess.run(
        [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=64x64:r=25:d=6",
         "-f", "lavfi", "-i", audio, "-t", "6", "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p",
         "-c:a", "aac", str(path)],
        check=True, timeout=120,
    )


def make_session(session_id, first_chunk=1, audio_size=80_000):
    chunks = range(first_chunk, first_chunk + 40)
    return SteamSession(
        folder=Path(session_id), session_id=session_id, app_id="1172470", width=1920, height=1080, seg_duration=3.0,
        video_init=Path("init"), video_chunks=[(n, Path(f"v{n}")) for n in chunks],
        audio_init=Path("init"), audio_chunks={n: Path(f"a{n}") for n in chunks},
        cached_size_bytes=1000, audio_bytes={n: audio_size for n in chunks},
    )


class WarningsUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.source = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        make_clip(cls.source / "loud.mp4", "sine=frequency=660:sample_rate=48000")
        make_clip(cls.source / "silent.mp4", "anullsrc=r=48000:cl=stereo")

    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        stack.enter_context(patch.dict(os.environ, {"APPDATA": str(self.root / "appdata")}))
        stack.enter_context(patch.object(gui, "list_steam_accounts", return_value=[]))
        stack.enter_context(patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True))
        self.toast = stack.enter_context(patch.object(QSystemTrayIcon, "showMessage"))
        self.dialog = stack.enter_context(patch.object(QMessageBox, "warning"))
        self.clips = self.root / "clips"
        self.clips.mkdir()

    def window(self, **kwargs):
        cfg = AppConfig(recordings_dir=str(self.root), output_dir=str(self.clips), player_muted=True, tray_hint_shown=True)
        win = gui.MainWindow(cfg, start_worker=False, **kwargs)
        win.player.setAudioOutput(None)  # plays the clips, but never opens the PC's real sound output
        self.addCleanup(win.shutdown_for_quit)
        self.addCleanup(win.hide)
        return win

    def add_clip(self, kind, name):
        shutil.copyfile(self.source / f"{kind}.mp4", self.clips / name)
        return self.clips / name

    def replace(self, clip):
        """What a scan does when it saves the same clip again."""
        part = clip.with_suffix(".part")
        shutil.copyfile(clip, part)
        os.replace(part, clip)

    def wait_for(self, check):
        end = time.monotonic() + 10
        while not check():
            self.assertLess(time.monotonic(), end, "timed out")
            self.app.processEvents()
            time.sleep(0.01)

    # ---------- Warnings and failures ----------
    def test_warning_reaches_a_hidden_player_and_stays_until_dismissed(self):
        win = self.window(defer_initial_load=True)
        win.cfg.notify_on_clips = False
        win._tray_message_opens_clips = True  # From an earlier "clips saved" message.
        win.tabs.setCurrentIndex(1)
        win.worker.warning_raised.emit("no_sound", "No sound in your recording.")
        self.assertEqual(self.toast.call_args.args[1], "No sound in your recording.")
        win.tray.messageClicked.emit()
        self.assertTrue(win.isVisible())
        self.assertEqual(win.tabs.currentIndex(), 1)
        self.assertTrue(win.notice_bar.isVisible())

        win.worker.warning_raised.emit("lost_footage", "Steam deleted 2 h.")
        win.worker.warning_raised.emit("lost_footage", "Steam deleted 20 min.")  # must not hide the bigger loss
        win.worker.warning_raised.emit("no_sound", "Still no sound.")
        self.assertEqual(self.toast.call_count, 4)
        self.assertEqual(win.lbl_notice.text(), "Steam deleted 2 h.\nSteam deleted 20 min.\nStill no sound.")
        win.worker.warning_raised.emit("lost_footage", "Steam deleted 1 h.")
        self.assertEqual(win.lbl_notice.text(), "(+1 older)\nSteam deleted 20 min.\nStill no sound.\nSteam deleted 1 h.")
        settings, dismiss = win.notice_bar.findChildren(QPushButton)
        settings.click()
        self.assertEqual(win.tabs.currentIndex(), 2)
        self.assertTrue(win.notice_bar.isVisible())

        dismiss.click()
        self.assertFalse(win.notice_bar.isVisible())
        win.worker.warning_raised.emit("no_sound", "No sound again.")
        self.assertEqual(win.lbl_notice.text(), "No sound again.")
        self.dialog.assert_not_called()

    def test_error_is_a_dialog_when_visible_and_a_tray_message_when_hidden(self):
        win = self.window(defer_initial_load=True)
        win.worker.error_occurred.emit("Disk full.")
        self.assertEqual(self.toast.call_args.args[1], "Disk full.")
        self.dialog.assert_not_called()
        win.show()
        win.worker.error_occurred.emit("Disk full.")
        self.dialog.assert_called_once()
        self.toast.assert_called_once()

    # ---------- Player lock ----------
    def test_selected_clip_can_be_replaced_until_it_plays_and_after_a_scan_starts(self):
        clip = self.add_clip("loud", "a.mp4")
        win = self.window()
        win.show()
        self.assertEqual(win._current_clip, clip)
        # The background check of the clip's length and sound also opens it for a moment.
        self.wait_for(lambda: win._clip_durations and not win._thumb_inflight)
        self.assertEqual(win.time_label.text(), "00:00 / 00:06")
        self.replace(clip)

        win.btn_play.click()
        self.wait_for(lambda: win.player.playbackState() == PLAYING and win.player.position() > 0)
        with self.assertRaises(PermissionError):
            self.replace(clip)
        win.btn_play.click()  # Paused in the middle: a scan must not take the clip away.
        win.worker.scanning_changed.emit(True)
        self.assertFalse(win.player.source().isEmpty())

        win.player.stop()  # Same state as after watching it to the end.
        win.worker.scanning_changed.emit(True)
        self.replace(clip)
        self.assertEqual(win.time_label.text(), "00:00 / 00:06")
        win.btn_play.click()
        self.wait_for(lambda: win.player.playbackState() == PLAYING)

        win.close()  # Closing to the tray also releases the clip.
        self.replace(clip)
        win.restore_window()
        win.btn_play.click()
        self.wait_for(lambda: win.player.playbackState() == PLAYING)

    def test_error_in_the_last_moment_does_not_hold_up_the_closing(self):
        win = self.window()
        win.show()

        def run(worker):  # a recording has failed, and then the player quits
            worker._wake_event.wait(60)
            worker.error_occurred.emit("The disk is full.")

        with patch.object(gui.WatcherWorker, "run", run):
            win.worker.start()
            win.shutdown_for_quit()
        self.dialog.assert_not_called()

    def test_clicked_clip_plays_and_seek_before_first_play_is_kept(self):
        first = self.add_clip("loud", "a.mp4")
        second = self.add_clip("loud", "b.mp4")
        os.utime(first, (1_700_000_000, 1_700_000_000))
        thumbs = self.clips / ".thumbs"
        thumbs.mkdir()
        (thumbs / "durations.json").write_text('{"a.mp4": 6.0, "b.mp4": 6.0}', encoding="utf-8")
        win = self.window()
        win.show()
        self.assertEqual(win._current_clip, second)
        self.assertEqual(win.time_label.text(), "00:00 / 00:06")
        win._seek_relative(5000)
        self.assertEqual(win.time_label.text(), "00:05 / 00:06")
        win.btn_play.click()
        self.wait_for(lambda: win.player.playbackState() == PLAYING)
        self.assertGreaterEqual(win.player.position(), 5000)

        win.clip_list.setCurrentItem(win._clip_items[str(first)])
        self.wait_for(lambda: win.player.playbackState() == PLAYING)
        self.assertEqual(Path(win.player.source().toLocalFile()), first)
        self.assertLess(win.player.position(), 5000)
        self.wait_for(lambda: not win._thumb_inflight)
        self.replace(second)

    # ---------- No sound badge ----------
    def test_silent_clips_are_marked_stored_and_reloaded(self):
        silent = self.add_clip("silent", "silent.mp4")
        loud = self.add_clip("loud", "loud.mp4")
        os.utime(loud, (1_700_000_000, 1_700_000_000))
        thumbs = self.clips / ".thumbs"
        thumbs.mkdir()
        # A folder from an older version: the lengths are known, the sound is not.
        (thumbs / "durations.json").write_text('{"silent.mp4": 6.0, "loud.mp4": 6.0}', encoding="utf-8")
        for name in ("silent", "loud"):
            (thumbs / f"{name}.jpg").write_bytes(b"x")
        win = self.window()
        self.assertEqual(win._clip_durations, {"silent.mp4": 6.0, "loud.mp4": 6.0})
        self.wait_for(lambda: len(win._clip_no_sound) == 2)
        self.assertIn("No sound", win._clip_items[str(silent)].text())
        self.assertNotIn("No sound", win._clip_items[str(loud)].text())
        self.assertIn("No sound", win.now_playing_label._full_text)

        fresh = self.add_clip("silent", "fresh.mp4")
        win._on_clip_saved(str(fresh))
        self.wait_for(lambda: len(win._clip_no_sound) == 3)
        self.assertIn("No sound", win._clip_items[str(fresh)].text())
        win.shutdown_for_quit()
        stored = json.loads((thumbs / "no_sound.json").read_text(encoding="utf-8"))
        self.assertEqual(stored, {"silent.mp4": True, "loud.mp4": False, "fresh.mp4": True})

        with patch.object(gui.MainWindow, "_enqueue_thumbs") as enqueue:
            again = self.window()
        enqueue.assert_not_called()
        self.assertIn("No sound", again._clip_items[str(silent)].text())
        self.assertNotIn("No sound", again._clip_items[str(loud)].text())

    def test_clip_that_was_replaced_is_checked_again(self):
        clip = self.add_clip("loud", "a.mp4")
        win = self.window()
        self.wait_for(lambda: win._clip_no_sound and not win._thumb_inflight)
        self.add_clip("silent", "a.mp4")
        win._on_clip_saved(str(clip))
        self.wait_for(lambda: "No sound" in win._clip_items[str(clip)].text())

    # ---------- Sessions table ----------
    def test_session_notes_show_only_when_needed(self):
        good = make_session("bg_1172470_20261221_220611")
        cut = make_session("bg_1172470_20261220_200000", first_chunk=1669, audio_size=16_000)
        with patch.object(gui, "discover_sessions_in_path", return_value=[good]) as discover:
            win = self.window()
            self.assertTrue(win.session_table.isColumnHidden(5))
            discover.return_value = [good, cut]
            win.refresh_sessions()
        self.assertFalse(win.session_table.isColumnHidden(5))
        self.assertEqual(win.session_table.item(0, 5).text(), "")
        self.assertEqual(win.session_table.item(1, 5).text(), "No sound, first 1 h 23 min deleted")
        self.assertIn("deleted by Steam", win.session_table.item(1, 5).toolTip())

    def test_deleting_sessions_tells_the_watcher(self):
        name = "bg_1172470_20261217_060000"
        folder = self.root / "video" / name
        folder.mkdir(parents=True)
        old = time.time() - 600
        for file in ("init-stream0.m4s", "chunk-stream0-00001.m4s"):
            (folder / file).write_bytes(b"x")
            os.utime(folder / file, (old, old))
        os.utime(folder, (old, old))
        win = self.window()
        win.session_table.item(0, 0).setCheckState(Qt.CheckState.Checked)
        with (
            patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
            patch.object(win.worker, "forget_sessions") as forget,
            # Told before the folder is gone, or the watcher could report it as lost footage.
            patch.object(QFile, "moveToTrash", side_effect=lambda _path: forget.called) as trash,
        ):
            win._delete_selected_sessions()
        trash.assert_called_once()
        forget.assert_called_once_with([name])
        self.assertIn("Moved 1 recording", win.session_feedback.text())


if __name__ == "__main__":
    unittest.main()
