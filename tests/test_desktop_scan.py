import os
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from apex_clipper import cli
from apex_clipper.cache import SessionCache
from apex_clipper.config import AppConfig
from apex_clipper.detector import Event
from apex_clipper.steam import SteamSession
from apex_clipper.worker import WatcherWorker


def make_session(root: Path) -> SteamSession:
    # Only what a scan looks for on disk: the init file and chunks that Steam finished writing long ago.
    (root / "init-stream0.m4s").write_bytes(b"init")
    (root / "session.mpd").write_text(
        '<MPD><Period><AdaptationSet contentType="video"><Representation width="1920" height="1080">'
        '<SegmentTemplate timescale="1000" duration="1000"/></Representation></AdaptationSet></Period></MPD>',
        encoding="utf-8",
    )
    for i in range(1, 33):
        chunk = root / f"chunk-stream0-{i}.m4s"
        chunk.touch()
        os.utime(chunk, (1_700_000_000, 1_700_000_000))
    return SteamSession(
        folder=root,
        session_id="bg_1172470_20260101_010000",
        app_id="1172470",
        width=1920,
        height=1080,
        seg_duration=1.0,
        video_init=root / "init-stream0.m4s",
        video_chunks=[(i, root / f"chunk-stream0-{i}.m4s") for i in range(1, 33)],
        audio_init=None,
        audio_chunks={},
    )


class DesktopScanTests(unittest.TestCase):
    def test_manual_scan_exports_or_cancels_with_one_or_two_decoders(self):
        for workers in (1, 2):
            for cancel in (False, True):
                with self.subTest(workers=workers, cancel=cancel), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    session = make_session(root)
                    cfg = AppConfig(recordings_dir=tmp, output_dir=tmp, decode_workers=workers, decode_device="cpu")
                    worker = WatcherWorker(cfg)
                    summaries = []
                    worker.batch_finished.connect(lambda count, tags, msg: summaries.append((count, msg)))
                    detector = Mock(frames_seen=0, frames_ocr=0, frames_template_skipped=0, frames_static_skipped=0)

                    def detect(t_sec, frame, **kwargs):
                        if cancel:
                            worker.cancel_current_scan()
                        return [Event(t_sec, "knock", "KNOCKED DOWN", 1.0)]

                    def save_clip(session, start, end, output, *, cancel_event):
                        self.assertFalse(cancel_event.is_set())
                        self.assertEqual(output.parent, root / "2026-01-01_01-00-00")
                        output.parent.mkdir(parents=True, exist_ok=True)
                        output.touch()
                        return output

                    detector.detect_frame.side_effect = detect
                    with (
                        patch("apex_clipper.detector.ApexDetector", return_value=detector),
                        patch("apex_clipper.steam.imageio_ffmpeg.get_ffmpeg_exe", return_value="test-ffmpeg"),
                        patch("apex_clipper.steam._run_ffmpeg_stream", return_value=[(0.0, object())]) as decode,
                        patch("apex_clipper.cli.grab_region", return_value=None),
                        patch("apex_clipper.cli.export_clip", side_effect=save_clip) as export,
                        patch("apex_clipper.worker.terminate_active_ffmpeg"),
                    ):
                        worker._scan_explicit_sessions(cfg, [session], force_rescan=False)

                    cache = SessionCache(root)
                    if cancel:
                        export.assert_not_called()
                        self.assertIsNone(cache.get(session.session_id))
                        self.assertIn("cancelled", summaries[0][1])
                    else:
                        self.assertEqual(decode.call_count, workers)
                        export.assert_called_once()
                        self.assertEqual(cache.last_chunk(session.session_id), 32)
                        self.assertEqual(summaries[0][0], 1)

    def test_active_game_defers_discovery_and_cooldown_expires_with_unchanged_folders(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = AppConfig(recordings_dir=tmp, output_dir=tmp)
            worker = WatcherWorker(cfg)
            active = root / "video" / "bg_42_20260101_010000"
            active.mkdir(parents=True)
            now = time.time()
            with (
                patch("apex_clipper.worker.time.time", return_value=now) as clock,
                patch("apex_clipper.worker.discover_sessions", return_value=[]) as discover,
            ):
                worker._scan_pending_background(cfg)
                (active / "chunk-stream0-1.m4s").touch()
                worker._scan_pending_background(cfg)
                discover.assert_not_called()
                clock.return_value = now + cfg.idle_sec + 1
                worker._scan_pending_background(cfg)
                worker._scan_pending_background(cfg)
                discover.assert_called_once()

    def test_command_line_watch_once_defers_discovery_until_all_games_are_idle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = time.time() - 300
            apex = root / "video" / "bg_1172470_20260101_010000"
            apex.mkdir(parents=True)
            for name in ("init-stream0.m4s", "chunk-stream0-1.m4s"):
                path = apex / name
                path.write_bytes(b"test")
                os.utime(path, (old, old))
            os.utime(apex, (old, old))
            other_game = root / "video" / "fg_42_20260101_020000"
            other_game.mkdir()
            cfg = AppConfig(recordings_dir=tmp, output_dir=str(root / "clips"))
            with (
                patch.object(cli, "load_config", return_value=cfg),
                patch.object(cli, "discover_sessions", wraps=cli.discover_sessions) as discover,
                patch.object(cli, "ApexDetector"),
                patch.object(cli, "scan_session", return_value=[]) as scan,
            ):
                self.assertEqual(cli.main(["watch", "--once"]), 0)
                discover.assert_not_called()
                scan.assert_not_called()
                os.utime(other_game, (old, old))
                self.assertEqual(cli.main(["watch", "--once"]), 0)
                discover.assert_called_once()
                scan.assert_called_once()
                self.assertEqual(scan.call_args.args[0].session_id, apex.name)

    def test_recording_that_starts_during_discovery_blocks_background_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(recordings_dir=tmp, output_dir=tmp)
            worker = WatcherWorker(cfg)
            with (
                patch("apex_clipper.worker.latest_any_recording_mtime", side_effect=[0, time.time()]),
                patch("apex_clipper.worker.discover_sessions", return_value=[make_session(Path(tmp))]),
                patch("apex_clipper.worker.scan_session") as scan,
            ):
                worker._scan_pending_background(cfg)
                scan.assert_not_called()

    def test_auto_scan_reports_failed_and_mixed_batches(self):
        for all_failed in (True, False):
            with self.subTest(all_failed=all_failed), tempfile.TemporaryDirectory() as tmp:
                first = make_session(Path(tmp))
                second = replace(first, session_id="bg_1172470_20260101_020000")
                cfg = AppConfig(recordings_dir=tmp, output_dir=tmp)
                worker = WatcherWorker(cfg)
                messages = []
                worker.batch_finished.connect(lambda count, tags, msg: messages.append(msg))
                outcomes = [OSError("failed reading recording"), OSError("failed reading recording") if all_failed else []]
                with (
                    patch("apex_clipper.worker.discover_sessions", return_value=[first, second]),
                    patch("apex_clipper.detector.ApexDetector"),
                    patch("apex_clipper.worker.scan_session", side_effect=outcomes),
                ):
                    worker._scan_pending_background(cfg)
                failures = 2 if all_failed else 1
                self.assertIn(f"{failures} failed", messages[0])
                self.assertIn(f"{2 - failures} of 2 sessions", messages[0])
                self.assertNotIn("0 highlights found", messages[0])
