from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_MEDIA_BACKEND", "ffmpeg")

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QApplication, QMessageBox

import apex_clipper.cli as cli_mod
import apex_clipper.gui as gui_mod
from apex_clipper.cache import SessionCache
from apex_clipper.config import AppConfig
from apex_clipper.detector import ClipWindow, Event
from apex_clipper.steam import SteamSession, export_clip


def _make_session(root: Path, session_id: str) -> SteamSession:
    return SteamSession(
        folder=root,
        session_id=session_id,
        app_id="1172470",
        width=1920,
        height=1080,
        seg_duration=3.0,
        video_init=root / "init-stream0.m4s",
        video_chunks=[(1, root / "chunk-stream0-1.m4s")],
        audio_init=None,
        audio_chunks={},
    )


class SessionFolderExportTests(unittest.TestCase):
    def test_session_output_folder_name_formats_and_sanitizes(self) -> None:
        root = Path(".")
        cases = [
            ("bg_1172470_20261217_143012", "2026-12-17_14-30-12"),
            ("fg_1172470_20261217_064500", "2026-12-17_06-45-00"),
            ("clip_1172470_20261217_143012_2", "2026-12-17_14-30-12_2"),
            ("20261217_091500", "2026-12-17_09-15-00"),
            ("my custom/session!", "my_custom_session"),
            ("..hidden", "hidden"),
            ("...", "session"),
            ("CON", "session"),
            ("nul", "session"),
        ]
        for sid, expected in cases:
            with self.subTest(sid=sid):
                self.assertEqual(cli_mod.session_output_folder_name(_make_session(root, sid)), expected)

    def test_scan_session_exports_into_session_subfolder_and_avoids_empty_folders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_dir = root / "out"
            out_dir.mkdir()
            sess = _make_session(root, "bg_1172470_20261217_143012")
            for path in (sess.video_init, sess.video_chunks[0][1]):
                path.touch()
                os.utime(path, (1_700_000_000, 1_700_000_000))
            detector = Mock(frames_seen=1, frames_ocr=0, frames_template_skipped=0, frames_static_skipped=0)

            def one_frame(*_args, **_kwargs):
                yield (1.0, object(), 0)

            # 0 highlights -> no session subfolder created
            detector.detect_frame.return_value = []
            with patch("apex_clipper.cli.iter_cropped_frames", side_effect=one_frame):
                res = cli_mod.scan_session(
                    sess, out_dir, detector, fps=1.0, pre_sec=15.0, post_sec=8.0, merge_gap=25.0
                )
            self.assertEqual(res, [])
            self.assertFalse((out_dir / "2026-12-17_14-30-12").exists())

            # dry_run with highlights -> no session subfolder created
            detector.detect_frame.return_value = [Event(1.0, "knock", "KNOCKED DOWN", 1.0)]
            with patch("apex_clipper.cli.iter_cropped_frames", side_effect=one_frame):
                res = cli_mod.scan_session(
                    sess, out_dir, detector, fps=1.0, pre_sec=15.0, post_sec=8.0, merge_gap=25.0, dry_run=True
                )
            self.assertEqual(len(res), 1)
            self.assertFalse((out_dir / "2026-12-17_14-30-12").exists())

            # Real export -> saved inside <out_dir>/2026-12-17_14-30-12/
            captured: list[Path] = []

            def fake_export(_s, _st, _en, out_path, *, cancel_event=None):
                captured.append(out_path)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(b"mp4")
                return out_path

            with (
                patch("apex_clipper.cli.iter_cropped_frames", side_effect=one_frame),
                patch("apex_clipper.cli.export_clip", side_effect=fake_export),
            ):
                res = cli_mod.scan_session(
                    sess, out_dir, detector, fps=1.0, pre_sec=15.0, post_sec=8.0, merge_gap=25.0
                )
            self.assertEqual(len(res), 1)
            self.assertEqual(captured[0].parent, out_dir / "2026-12-17_14-30-12")
            self.assertTrue(captured[0].is_file())

            # Reparse-point session folder -> refused
            with (
                patch("apex_clipper.cli.iter_cropped_frames", side_effect=one_frame),
                patch("apex_clipper.cli.is_reparse_point", return_value=True),
            ):
                with self.assertRaises(OSError):
                    cli_mod.scan_session(
                        sess, out_dir, detector, fps=1.0, pre_sec=15.0, post_sec=8.0, merge_gap=25.0
                    )

    def test_export_clip_skips_folder_on_cancel_and_cleans_up_empty_folder_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sess = _make_session(root, "bg_1172470_20261217_143012")
            cancel = threading.Event()
            cancel.set()
            target = root / "out" / "2026-12-17_14-30-12" / "clip.mp4"
            self.assertIsNone(export_clip(sess, 0.0, 3.0, target, cancel_event=cancel))
            self.assertFalse(target.parent.exists())

            # Failure during read (missing init-stream0.m4s) cleans up newly created empty session dir
            with self.assertRaises(OSError):
                export_clip(sess, 0.0, 3.0, target)
            self.assertFalse(target.parent.exists())

    def test_cache_records_relative_session_clip_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "clips"
            sess_dir = out_dir / "2026-12-17_14-30-12"
            sess_dir.mkdir(parents=True)
            clip_p = sess_dir / "apex_20261217_143012_00m10s_knock.mp4"
            clip_p.write_bytes(b"mp4")

            sess = _make_session(Path(tmp), "bg_1172470_20261217_143012")
            win = ClipWindow(0.0, 10.0, [Event(5.0, "knock", "KNOCKED DOWN", 1.0)])
            cache = SessionCache(out_dir)
            cache.record(sess, speed_mode="accurate", windows=[win], clip_paths=[clip_p])

            self.assertTrue((out_dir / ".clipper_state.json").is_file())
            self.assertFalse((sess_dir / ".clipper_state.json").exists())
            entry = cache.get(sess.session_id)
            self.assertIsNotNone(entry)
            assert entry is not None
            self.assertEqual(entry.clip_files, ["2026-12-17_14-30-12/apex_20261217_143012_00m10s_knock.mp4"])


class SessionFolderGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication(sys.argv)

    def test_clips_tab_discovers_filters_thumbnails_and_deletes_session_clips(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(gui_mod, "list_steam_accounts", return_value=[]),
            patch.object(gui_mod.MainWindow, "_enqueue_thumbs"),
            patch.object(gui_mod.QMediaPlayer, "setSource"),
        ):
            out_dir = Path(tmp) / "out"
            s1 = out_dir / "2026-12-17_14-30-12"
            s2 = out_dir / "2026-12-18_02-00-00"
            hidden_dir = out_dir / ".hidden_session"
            thumbs_dir = out_dir / ".thumbs"
            for d in (s1, s2, hidden_dir, thumbs_dir):
                d.mkdir(parents=True)

            loose_clip = out_dir / "apex_20261216_100000_00m10s_knock.mp4"
            s1_clip = s1 / "apex_20261217_143012_00m20s_elim.mp4"
            s2_clip1 = s2 / "apex_20261218_020000_00m30s_wipe.mp4"
            s2_clip2 = s2 / "apex_20261218_020000_01m00s_knock.mp4"
            ignored_hidden = hidden_dir / "ignored.mp4"
            ignored_thumb_mp4 = thumbs_dir / "ignored.mp4"
            for p, ts in (
                (loose_clip, 1_700_000_100),
                (s1_clip, 1_700_000_200),
                (s2_clip1, 1_700_000_300),
                (s2_clip2, 1_700_000_400),
                (ignored_hidden, 1_700_000_500),
                (ignored_thumb_mp4, 1_700_000_600),
            ):
                p.write_bytes(b"mp4")
                os.utime(p, (ts, ts))

            cfg = AppConfig(recordings_dir=tmp, output_dir=str(out_dir), first_run_completed=True)
            win = gui_mod.MainWindow(cfg, start_worker=False)
            try:
                # Discovers all 4 visible clips (loose + 2 sessions), skips .hidden_session and .thumbs
                self.assertEqual(win.clip_list.count(), 4)
                self.assertEqual(win.clip_count_label.text(), "Clips (4)")
                self.assertEqual(win._current_clip, s2_clip2)
                self.assertEqual(win.now_playing_label._full_text, f"{s2.name} / {s2_clip2.name}")

                # Session dropdown order: All Sessions, newest session folder, older session folder, Main Folder
                combo_data = [win.cmb_clip_session.itemData(i) for i in range(win.cmb_clip_session.count())]
                self.assertEqual(combo_data, ["__all__", "2026-12-18_02-00-00", "2026-12-17_14-30-12", ""])

                # Filter to Main Folder (data == "" must NOT be treated as falsy __all__)
                idx_main = win.cmb_clip_session.findData("")
                win.cmb_clip_session.setCurrentIndex(idx_main)
                self.assertEqual(win.clip_list.count(), 1)
                self.assertEqual(win.clip_count_label.text(), "Clips (1 of 4)")
                self.assertEqual(win._current_clip, loose_clip)
                self.assertEqual(win.now_playing_label._full_text, loose_clip.name)

                # Filter to session s1
                idx_s1 = win.cmb_clip_session.findData(s1.name)
                win.cmb_clip_session.setCurrentIndex(idx_s1)
                self.assertEqual(win.clip_list.count(), 1)
                self.assertEqual(win._current_clip, s1_clip)

                # _on_thumb_ready saves durations.json strictly in out_dir/.thumbs (NOT inside s1)
                thumb_file = win._clip_thumb_path(s1_clip, s1.name)
                self.assertEqual(thumb_file.parent, thumbs_dir)
                frame = QPixmap(64, 36)
                frame.fill(Qt.GlobalColor.green)
                self.assertTrue(frame.save(str(thumb_file)))
                win._on_thumb_ready(win._thumb_epoch, str(s1_clip), str(thumb_file), 27.5)
                win._flush_clip_durations()
                self.assertFalse((s1 / ".thumbs").exists())
                durations = json.loads((thumbs_dir / "durations.json").read_text(encoding="utf-8"))
                self.assertEqual(durations.get(f"{s1.name}/{s1_clip.name}"), 27.5)

                # _on_clip_saved for a clip in a different session updates dropdown & count without polluting s1 view
                s3 = out_dir / "2026-12-18_03-00-00"
                s3.mkdir()
                s3_clip = s3 / "apex_20261218_030000_00m15s_knock.mp4"
                s3_clip.write_bytes(b"mp4")
                os.utime(s3_clip, (1_700_000_900, 1_700_000_900))
                win._on_clip_saved(str(s3_clip))
                self.assertEqual(win.clip_list.count(), 1)
                self.assertEqual(win.clip_count_label.text(), "Clips (1 of 5)")
                self.assertGreaterEqual(win.cmb_clip_session.findData(s3.name), 0)

                # select_newest=True resets filter to All Sessions and selects newest clip
                win.refresh_clips(select_newest=True)
                self.assertEqual(win._active_clip_session_filter(), "__all__")
                self.assertEqual(win.clip_list.count(), 5)
                self.assertEqual(win._current_clip, s3_clip)

                # Delete the only clip in s1 -> removes clip, thumb, duration entry, and empty s1 folder
                win.cmb_clip_session.setCurrentIndex(win.cmb_clip_session.findData(s1.name))
                self.assertEqual(win._current_clip, s1_clip)

                def fake_trash(path_str: str) -> bool:
                    Path(path_str).unlink()
                    return True

                with (
                    patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
                    patch.object(gui_mod.QFile, "moveToTrash", side_effect=fake_trash),
                ):
                    win._delete_current_clip()

                self.assertFalse(s1_clip.exists())
                self.assertFalse(thumb_file.exists())
                self.assertFalse(s1.exists())
                # Deleted session filter falls back cleanly to All Sessions
                self.assertEqual(win._active_clip_session_filter(), "__all__")
                self.assertEqual(win.clip_list.count(), 4)
                durations_after = json.loads((thumbs_dir / "durations.json").read_text(encoding="utf-8"))
                self.assertNotIn(f"{s1.name}/{s1_clip.name}", durations_after)

                # Delete one of two clips in s2 -> keeps s2 folder because s2_clip1 remains
                win.cmb_clip_session.setCurrentIndex(win.cmb_clip_session.findData(s2.name))
                self.assertEqual(win._current_clip, s2_clip2)
                with (
                    patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
                    patch.object(gui_mod.QFile, "moveToTrash", side_effect=fake_trash),
                ):
                    win._delete_current_clip()
                self.assertFalse(s2_clip2.exists())
                self.assertTrue(s2.is_dir())
                self.assertTrue(s2_clip1.is_file())
                self.assertEqual(win._active_clip_session_filter(), s2.name)
                self.assertEqual(win.clip_list.count(), 1)
            finally:
                win.shutdown_for_quit()


if __name__ == "__main__":
    unittest.main()
