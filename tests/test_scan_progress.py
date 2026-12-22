"""Scans save as they go, and footage that Steam deletes is never lost without a word."""
from __future__ import annotations

import contextlib
from dataclasses import replace
import errno
import io
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import PropertyMock, patch

import imageio_ffmpeg
import numpy as np

from apex_clipper import cli
from apex_clipper.cache import SessionCache
from apex_clipper.config import AppConfig
from apex_clipper.detector import ClipWindow, Event
from apex_clipper.steam import (
    SessionDeletedError,
    SteamSession,
    discover_sessions,
    export_clip,
    grab_region,
    iter_cropped_frames,
    parse_session,
    probe_mp4_duration_fast,
)
from apex_clipper.worker import WatcherWorker

SID = "bg_1172470_20260101_010000"
SID2 = "bg_1172470_20260102_010000"
ROI = (0.34, 0.645, 0.66, 0.800)
_tmp: tempfile.TemporaryDirectory


def setUpModule() -> None:
    """Make a 3 minute recording (60 chunks of 3 s). The brightness of the picture tells the second it was recorded at."""
    global _tmp
    _tmp = tempfile.TemporaryDirectory()
    subprocess.run(
        [
            imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error",
            "-f", "lavfi", "-i", "color=black:s=128x72:r=2:d=180,geq=lum='56+floor(T)':cb=128:cr=128",
            "-f", "lavfi", "-i", "anoisesrc=r=48000:d=180:a=0.5",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "4", "-threads", "1", "-bf", "0",
            "-g", "6", "-keyint_min", "6", "-sc_threshold", "0", "-pix_fmt", "yuv420p", "-c:a", "aac", "-aac_coder", "fast", "-b:a", "128k",
            "-f", "dash", "-seg_duration", "3", "-use_template", "1", "-use_timeline", "0",
            "-init_seg_name", "init-stream$RepresentationID$.m4s",
            "-media_seg_name", "chunk-stream$RepresentationID$-$Number%05d$.m4s", "session.mpd",
        ],
        check=True, cwd=_tmp.name,
    )


def tearDownModule() -> None:
    _tmp.cleanup()


def recorded_second(frame) -> int:
    return round(float(frame.mean()) * 219 / 255 + 0.4) - 40


def fast_frames(session, _roi, *, start_index, end_index, **_kwargs):
    """What iter_cropped_frames gives for the test recording at 1 fps, without starting FFmpeg."""
    for i in range(start_index, end_index):
        num, path = session.video_chunks[i]
        if path.exists():
            for k in range(3):
                yield session.chunk_start_sec(i) + k, np.full((2, 2, 3), ((num - 1) * 3 + k + 40) * 255 / 219), 0


class FakeDetector:
    """Shows each banner for 3 seconds, at the second it was really recorded at."""

    frames_seen = frames_ocr = frames_template_skipped = frames_static_skipped = 0

    def __init__(self, *banners: tuple[int, str], hook=None) -> None:
        self.banners = banners
        self.hook = hook
        self.seconds: list[int] = []
        self._prev_gray_by_stream: dict = {}

    def detect_frame(self, t_sec, frame, tag="", stream_id=0):
        second = recorded_second(frame)
        self.seconds.append(second)
        if self.hook:
            self.hook(second)
        return [Event(t_sec, kind, f"{kind} {at}", 1.0) for at, kind in self.banners if at <= second < at + 3]


class ScanTestCase(unittest.TestCase):
    LAST = 60  # chunks in a finished recording

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.out = self.root / "out"
        self.cfg = AppConfig(
            recordings_dir=str(self.root), output_dir=str(self.out), decode_workers=1, decode_device="cpu",
            pre_sec=6.0, post_sec=3.0, merge_gap=9.0, idle_sec=180.0,
        )
        self.printed = io.StringIO()
        out = contextlib.redirect_stdout(self.printed)
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)
        for name, value in (
            ("_BLOCK_CHUNKS", 10),  # 30 seconds
            ("iter_cropped_frames", fast_frames),
            ("grab_region", lambda *_args: None),
        ):
            patcher = patch.object(cli, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def record(self, first: int = 1, last: int = 0, sid: str = SID, *, age: float = 3600.0) -> SteamSession:
        """Let "Steam" write these chunks, the last of them age seconds ago."""
        last = last or self.LAST
        folder = self.root / "video" / sid
        folder.mkdir(parents=True, exist_ok=True)
        names = ["session.mpd", "init-stream0.m4s", "init-stream1.m4s"]
        names += [f"chunk-stream{s}-{n:05d}.m4s" for s in "01" for n in range(first, last + 1)]
        for name in names:
            if not (folder / name).exists():
                os.link(Path(_tmp.name) / name, folder / name)  # much faster than copying
        when = time.time() - age
        for path in (folder / "session.mpd", folder / names[-1].replace("stream1", "stream0"), folder):
            os.utime(path, (when, when))
        return parse_session(folder)

    def delete(self, first: int, last: int, sid: str = SID) -> None:
        folder = self.root / "video" / sid
        times = folder.stat()
        for n in range(first, last + 1):
            for s in "01":
                (folder / f"chunk-stream{s}-{n:05d}.m4s").unlink(missing_ok=True)
        os.utime(folder, (times.st_atime, times.st_mtime))

    def worker(self) -> WatcherWorker:
        w = WatcherWorker(self.cfg)
        self.batches: list[tuple[int, str]] = []
        self.errors: list[str] = []
        self.warnings: list[tuple[str, str]] = []
        self.states: list[tuple[str, str]] = []
        w.batch_finished.connect(lambda n, _tags, msg: self.batches.append((n, msg)))
        w.error_occurred.connect(self.errors.append)
        w.warning_raised.connect(lambda kind, msg: self.warnings.append((kind, msg)))
        w.status_changed.connect(lambda key, msg: self.states.append((key, msg)))
        return w

    def manual(self, w: WatcherWorker, det: FakeDetector, *sessions: SteamSession, force: bool = False) -> None:
        with patch("apex_clipper.detector.ApexDetector", return_value=det):
            w._scan_explicit_sessions(self.cfg, list(sessions), force_rescan=force)

    def auto(self, w: WatcherWorker, det: FakeDetector) -> None:
        with patch("apex_clipper.detector.ApexDetector", return_value=det):
            w._scan_pending_background(self.cfg)

    def clips(self) -> dict[str, float]:
        return {p.stem.split("_", 3)[3]: round(probe_mp4_duration_fast(p)) for p in sorted(self.out.rglob("*.mp4"))}

    def marks(self) -> dict[str, list[tuple[float, str]]]:
        """What happens in each clip, and when."""
        return {Path(file).stem.split("_", 3)[3]: marks for file, marks in SessionCache(self.out).clip_events.items()}

    def entry(self, sid: str = SID) -> tuple[int, list[tuple[float, str]], int]:
        e = SessionCache(self.out).get(sid)
        return e.last_chunk_num, [(ev["time_sec"], ev["kind"]) for ev in e.events], len(e.clip_files)


class SaveAsItGoesTests(ScanTestCase):
    BANNERS = ((12, "knock"), (57, "knock"), (63, "elimination"), (129, "squad_wipe"))  # one fight crosses 60 s
    CLIPS = {"00m06s_knock": 9, "00m51s_knock_elim": 15, "02m03s_wipe": 9}

    def test_blocks_give_the_same_clips_as_one_piece(self) -> None:
        sess = self.record()
        self.manual(self.worker(), FakeDetector(*self.BANNERS), sess)
        self.assertEqual(self.clips(), self.CLIPS)
        self.assertEqual(self.entry(), (60, [(12.0, "knock"), (57.0, "knock"), (63.0, "elimination"), (129.0, "squad_wipe")], 3))
        shutil.rmtree(self.out)
        with patch.object(cli, "_BLOCK_CHUNKS", 1000), patch.object(cli, "iter_cropped_frames", iter_cropped_frames):
            self.manual(self.worker(), FakeDetector(*self.BANNERS), sess)
        self.assertEqual(self.clips(), self.CLIPS)

    def test_events_that_belong_together_across_a_border_are_one_fight(self) -> None:
        for pre, merge_gap, name in ((6.0, 5.0, "00m15s_knock_elim"), (3.0, 9.0, "00m18s_knock_elim")):
            with self.subTest(merge_gap=merge_gap):  # exactly 9 s apart, once by clip timing and once by merge gap
                self.cfg.pre_sec, self.cfg.merge_gap = pre, merge_gap
                self.manual(self.worker(), FakeDetector((21, "knock"), (30, "elimination")), self.record(), force=True)
                self.assertIn(name, self.clips())

    def test_stopping_keeps_finished_fights_and_the_next_scan_goes_on_after_them(self) -> None:
        self.record()
        w = self.worker()
        det = FakeDetector(*self.BANNERS)
        det.hook = lambda second: second == 70 and w.cancel_current_scan()
        self.manual(w, det, parse_session(self.root / "video" / SID))
        self.assertEqual(self.batches[0][0], 1)
        self.assertTrue(self.batches[0][1].startswith("Scan stopped, 1 clip saved."))
        self.assertEqual(self.clips(), {"00m06s_knock": 9})
        # The knock at 57 s is in chunk 20, so the fight that was still open starts again one chunk before it.
        self.assertEqual(self.entry(), (18, [(12.0, "knock")], 1))

        det = FakeDetector(*self.BANNERS)
        w = self.worker()
        self.auto(w, det)
        self.assertEqual(det.seconds[0], 54)
        self.assertEqual(self.clips(), self.CLIPS)
        self.assertEqual(self.entry()[0], 60)
        self.assertEqual(len(self.entry()[1]), 4)
        self.assertEqual(self.batches, [(2, "2 new clips saved.")])

    def test_stopping_in_a_block_without_fights_does_not_mark_it_as_scanned(self) -> None:
        w = self.worker()
        self.manual(w, FakeDetector(hook=lambda second: second == 40 and w.cancel_current_scan()), self.record())
        self.assertEqual(self.entry(), (10, [], 0))

    def test_fight_at_the_end_of_a_growing_recording_waits_for_the_next_scan(self) -> None:
        banners = ((21, "knock"), (57, "knock"), (63, "elimination"))
        sess = self.record(1, 20, age=1.0)
        self.manual(self.worker(), FakeDetector(*banners), sess)
        self.assertEqual(self.clips(), {"00m15s_knock": 9})
        self.assertEqual(self.entry()[0], 18)
        self.assertIn("The last fight may still be going on", self.batches[0][1])
        self.record(21, 40)
        self.auto(self.worker(), FakeDetector(*banners))
        self.assertEqual(self.clips(), {"00m15s_knock": 9, "00m51s_knock_elim": 15})
        self.assertEqual(self.entry()[0], 40)

    def test_recording_that_grew_during_the_scan_keeps_its_last_fight_open(self) -> None:
        sess = self.record(1, 20)
        self.record(21, 22)
        result = cli.scan_session(
            sess, self.out, FakeDetector((57, "knock")), fps=1.0, pre_sec=6.0, post_sec=3.0, merge_gap=9.0,
            decode_device="cpu", workers=1,
        )
        self.assertEqual(result, [])

    def test_forced_rescan_is_recorded_once_at_the_end(self) -> None:
        sess = self.record()
        self.manual(self.worker(), FakeDetector(*self.BANNERS), sess)
        before = self.entry()
        w = self.worker()
        det = FakeDetector(*self.BANNERS)
        det.hook = lambda second: second == 100 and w.cancel_current_scan()
        self.manual(w, det, sess, force=True)
        self.assertEqual(self.entry(), before)
        with patch.object(SessionCache, "record", autospec=True, side_effect=SessionCache.record) as record:
            self.manual(self.worker(), FakeDetector(*self.BANNERS), sess, force=True)
        self.assertEqual(record.call_count, 1)
        self.assertEqual(self.entry(), before)
        self.assertEqual(self.clips(), self.CLIPS)

    def test_forced_rescan_of_a_recording_that_grew_lists_every_event_once(self) -> None:
        self.manual(self.worker(), FakeDetector(*self.BANNERS), self.record(1, 40))
        self.manual(self.worker(), FakeDetector(*self.BANNERS), self.record(), force=True)
        self.assertEqual(self.entry(), (60, [(12.0, "knock"), (57.0, "knock"), (63.0, "elimination"), (129.0, "squad_wipe")], 3))

    def test_progress_is_smooth_over_the_whole_session(self) -> None:
        sess = self.record()
        seen: list[float] = []
        with patch.object(cli.time, "monotonic", side_effect=range(0, 10_000)):
            cli.scan_session(
                sess, self.out, FakeDetector(), fps=1.0, pre_sec=6.0, post_sec=3.0, merge_gap=9.0,
                decode_device="cpu", workers=1, on_progress=lambda cur, tot, _hits: seen.append(100 * cur / tot),
            )
        self.assertEqual(seen, sorted(seen))
        self.assertLess(max(b - a for a, b in zip(seen, seen[1:])), 2.0)
        self.assertEqual(seen[-1], 100.0)


class DeletedFootageTests(ScanTestCase):
    def scan(self, sess: SteamSession, det: FakeDetector, **kwargs):
        return cli.scan_session(
            sess, self.out, det, fps=1.0, pre_sec=6.0, post_sec=3.0, merge_gap=9.0, decode_device="cpu", workers=1, **kwargs
        )

    def test_times_stay_right_when_chunks_are_missing(self) -> None:
        for gone in ((11, 12), (15, 16), (20, 20), (11, 20)):
            with self.subTest(gone=gone):
                sess = self.record()
                self.delete(*gone)
                times = {t: recorded_second(f) for t, f, _ in iter_cropped_frames(
                    sess, ROI, start_index=10, end_index=20, decode_device="cpu", workers=1)}
                missing = range((gone[0] - 1) * 3, gone[1] * 3)
                self.assertEqual({t for t, s in times.items() if t == s}, set(range(30, 60)) - set(missing))

    def test_other_read_errors_still_fail(self) -> None:
        sess = self.record()
        real = Path.read_bytes

        def locked(path: Path) -> bytes:
            if path.name == "chunk-stream0-00005.m4s":
                raise PermissionError(errno.EACCES, "Permission denied")
            return real(path)

        with (
            patch.object(cli, "iter_cropped_frames", iter_cropped_frames),
            patch.object(Path, "read_bytes", locked),
            self.assertRaises(RuntimeError),
        ):
            self.scan(sess, FakeDetector())

    def test_recording_deleted_before_the_scan_is_an_error_of_its_own(self) -> None:
        sess = self.record()
        shutil.rmtree(sess.folder)
        with patch.object(cli, "iter_cropped_frames", iter_cropped_frames), self.assertRaises(SessionDeletedError):
            self.scan(sess, FakeDetector())

    def test_clip_without_its_first_seconds_is_saved_and_a_lost_one_is_counted(self) -> None:
        sess = self.record()
        lost: list[ClipWindow] = []
        det = FakeDetector((4, "knock"), (14, "knock"), (18, "elimination"), (99, "squad_wipe"))
        det.hook = lambda sec: sec == 29 and self.delete(1, 5)  # up to 15 s, after it was scanned
        results = self.scan(sess, det, on_clip_lost=lost.append)
        self.assertEqual([[ev.time_sec for ev in w.events] for w in lost], [[4.0]])
        self.assertEqual(self.clips(), {"00m08s_knock_elim": 6, "01m33s_wipe": 9})
        self.assertEqual(len(results), 2)

    def test_manual_scan_reports_lost_clips_and_deleted_recordings(self) -> None:
        first, second, third = self.record(), self.record(sid=SID2), self.record(sid="bg_1172470_20260103_010000")
        shutil.rmtree(second.folder)
        w = self.worker()

        def steam_deletes(sec: int) -> None:
            if sec == 25:
                self.delete(1, 6)
            elif sec == 26 and third.folder.exists() and len(det.seconds) > 180:
                shutil.rmtree(third.folder)

        det = FakeDetector((9, "knock"), (99, "knock"), hook=steam_deletes)
        self.manual(w, det, first, second, third)
        self.assertEqual(self.clips(), {"01m33s_knock": 9})
        count, msg = self.batches[0]
        self.assertEqual(count, 1)
        self.assertIn("1 highlight could not be saved", msg)
        self.assertIn("Steam deleted 2 recordings before the scan was finished", msg)
        self.assertIsNone(SessionCache(self.out).get(SID2))
        self.assertIsNone(SessionCache(self.out).get(third.session_id))
        self.assertEqual(self.errors, [])

        self.manual(w, det, second)
        self.assertNotIn("No highlights", self.batches[1][1])
        self.assertIn("Steam deleted 1 recording", self.batches[1][1])

    def test_recording_deleted_during_the_auto_scan_is_a_warning_and_not_a_failure(self) -> None:
        sess = self.record()
        w = self.worker()
        self.auto(w, FakeDetector((9, "knock"), hook=lambda sec: sec == 40 and shutil.rmtree(sess.folder)))
        self.auto(w, FakeDetector())
        self.assertEqual(self.clips(), {"00m03s_knock": 9})
        self.assertEqual(self.entry()[0], 10)
        note = "Steam deleted 1 recording before the scan was finished."
        self.assertEqual(self.batches, [(1, f"1 new clip saved. {note}")])
        self.assertEqual((self.errors, self.states[-1][0]), ([], "watching"))
        self.assertEqual([kind for kind, _ in self.warnings], ["lost_footage"])

        sess = self.record(sid=SID2)
        self.manual(w, FakeDetector((9, "knock"), hook=lambda sec: sec == 40 and shutil.rmtree(sess.folder)), sess)
        self.assertEqual(self.batches[1:], [(1, f"1 new clip saved. {note}")])


class EventTimesInClipsTests(ScanTestCase):
    def saved(self, det: FakeDetector, sess: SteamSession, *, force: bool = False) -> list[tuple[str, list, bool]]:
        """Scan, and return (time in the name, marks, cut) of every clip as the window gets to know them."""
        w = self.worker()
        told: list[tuple[str, list]] = []
        w.clip_saved.connect(lambda path, marks: told.append((Path(path).stem.split("_")[3], marks)))
        windows: list[ClipWindow] = []
        real = SessionCache.record

        def record(cache, session, **kwargs) -> None:
            windows.extend(kwargs["windows"])
            real(cache, session, **kwargs)

        with patch.object(SessionCache, "record", record):
            self.manual(w, det, sess, force=force)
        return [(name, marks, win.cut) for (name, marks), win in zip(told, windows, strict=True)]

    def picture_at(self, name: str, sec: float) -> int:
        """The second of the recording that the clip shows at this time."""
        path = next(self.out.rglob(f"*_{name}_*.mp4"))
        raw = subprocess.run(
            [imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-i", str(path), "-ss", str(sec), "-frames:v", "1",
             "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"], check=True, capture_output=True, timeout=30,
        ).stdout
        return recorded_second(np.frombuffer(raw, np.uint8))

    def test_event_times_fit_the_picture(self) -> None:
        det = ((13, "knock"), (19, "elimination"), (100, "squad_wipe"))
        saved = self.saved(FakeDetector(*det), self.record())
        self.assertEqual(saved, [
            ("00m07s", [(7.0, "knock"), (13.0, "elimination")], False),  # the clip starts with a chunk, here at 6 s
            ("01m34s", [(7.0, "squad_wipe")], False),
        ])
        self.assertEqual([self.picture_at(name, marks[0][0]) for name, marks, _ in saved], [13, 100])
        self.assertEqual(self.marks(), {"00m07s_knock_elim": saved[0][1], "01m34s_wipe": saved[1][1]})

    def test_event_times_fit_when_steam_deleted_the_start(self) -> None:
        self.record()
        self.delete(1, 20)  # up to 60 s
        saved = self.saved(FakeDetector((63, "knock"), (100, "knock")), parse_session(self.root / "video" / SID))
        self.assertEqual(saved, [("00m57s", [(3.0, "knock")], True), ("01m34s", [(7.0, "knock")], False)])
        self.assertEqual([self.picture_at(name, marks[0][0]) for name, marks, _ in saved], [63, 100])

    def test_event_times_of_a_clip_without_its_start_stay_right_when_it_is_scanned_again(self) -> None:
        self.record()
        self.delete(1, 20)  # up to 60 s
        det = FakeDetector((63, "knock"), (70, "squad_wipe"))
        rest = parse_session(self.root / "video" / SID)
        first = self.saved(det, rest)
        self.assertEqual(first, [("00m57s", [(3.0, "knock"), (10.0, "squad_wipe")], True)])
        for forget in (False, True):  # the file is left as it is, so its event times are right as they are
            with self.subTest(forget=forget):
                if forget:
                    SessionCache(self.out).clear()
                again = self.saved(det, rest, force=not forget)
                self.assertEqual([told[:2] for told in again], [told[:2] for told in first])
                self.assertEqual(self.marks(), {"00m57s_wipe_knock": first[0][1]})
        self.assertEqual(self.picture_at("00m57s", 10.0), 70)

    def test_event_times_fit_when_steam_deletes_the_start_of_a_clip_during_the_scan(self) -> None:
        det = FakeDetector((14, "knock"), (18, "elimination"), hook=lambda sec: sec == 29 and self.delete(1, 5))
        saved = self.saved(det, self.record())  # the knock at 14 s is not in the clip any more
        self.assertEqual(saved, [("00m08s", [(3.0, "elimination")], True)])
        self.assertEqual(self.picture_at("00m08s", 3.0), 18)

    def test_event_times_of_a_clip_that_is_kept_because_it_is_more_complete(self) -> None:
        det = ((22, "knock"), (100, "knock"))
        first = self.saved(FakeDetector(*det), self.record())
        self.assertEqual(first[0], ("00m16s", [(7.0, "knock")], False))
        during = FakeDetector(*det, hook=lambda sec: sec == 29 and self.delete(1, 6))
        self.assertEqual(self.saved(during, self.record(), force=True), first)
        self.record()
        self.delete(1, 6)  # up to 18 s
        self.assertEqual(self.saved(FakeDetector(*det), parse_session(self.root / "video" / SID), force=True), first)
        self.assertEqual(self.picture_at("00m16s", 7.0), 22)


class ClipFileTests(ScanTestCase):
    def test_same_moment_keeps_its_name_after_steam_deleted_the_start(self) -> None:
        det = ((21, "knock"), (99, "knock"))
        self.manual(self.worker(), FakeDetector(*det), self.record())
        names = {"00m15s_knock": 9, "01m33s_knock": 9}
        self.assertEqual(self.clips(), names)
        steam_deletes = FakeDetector(*det, hook=lambda sec: sec == 29 and self.delete(1, 6))
        self.manual(self.worker(), steam_deletes, self.record(), force=True)
        self.assertEqual(self.clips(), names)
        self.record()
        self.delete(1, 6)  # now the recording starts at 18 s, so the first clip could only be made shorter
        self.manual(self.worker(), FakeDetector(*det), parse_session(self.root / "video" / SID), force=True)
        self.assertEqual(self.clips(), names)

    def test_locked_old_clip_is_kept_or_the_new_one_gets_its_own_name(self) -> None:
        sess = self.record()
        target = self.out / "clip.mp4"
        self.assertEqual(export_clip(sess, 9.0, 21.0, target), target)
        with open(target, "rb"):
            self.assertEqual(export_clip(sess, 9.0, 21.0, target), target)
            new = [export_clip(sess, 9.0, end, target).name for end in (30.0, 30.0, 24.0)]
        self.assertEqual(new, ["clip_new.mp4", "clip_new.mp4", "clip_new2.mp4"])  # an older one is never overwritten then
        lengths = {p.name: round(probe_mp4_duration_fast(p)) for p in self.out.iterdir()}
        self.assertEqual(lengths, {"clip.mp4": 12, "clip_new.mp4": 21, "clip_new2.mp4": 15})

    def test_saved_steam_clip_keeps_its_own_id(self) -> None:
        inner = self.record().folder
        clip_dir = self.root / "clips" / "clip_1172470_20260101_020000"
        (clip_dir / "video").mkdir(parents=True)
        shutil.move(inner, clip_dir / "video" / SID)
        self.manual(self.worker(), FakeDetector((20, "knock")), parse_session(clip_dir))
        cache = SessionCache(self.out)
        self.assertEqual(cache.last_chunk(clip_dir.name), 60)
        self.assertIsNone(cache.get(SID))
        self.assertTrue((self.out / "2026-01-01_02-00-00").is_dir())

    def test_teammate_knocks_seen_while_spectating_are_left_out(self) -> None:
        sess = self.record()
        strip = grab_region(sess, 50.0, (0.0, 0.5, 1.0, 1.0))
        self.assertEqual((strip.shape, recorded_second(strip)), ((36, 128, 3), 50))
        self.delete(60, 60)
        self.assertIsNone(grab_region(sess, 178.0, (0.0, 0.5, 1.0, 1.0)))
        sess = self.record()
        # Dead from 40 s to 60 s: the fight falls apart into two, and one of the later fights is only the teammate's.
        det = ((36, "knock"), (42, "knock"), (51, "knock"), (60, "elimination"), (120, "knock"))
        with (
            patch.object(cli, "grab_region", grab_region),
            patch.object(cli, "is_spectating", side_effect=lambda s: recorded_second(s) in (42, 51, 120)),
        ):
            self.manual(self.worker(), FakeDetector(*det), sess)
        self.assertEqual(self.clips(), {"00m30s_knock": 9, "00m54s_elim": 9})
        self.assertEqual(self.entry()[1], [(36.0, "knock"), (60.0, "elimination")])

    def test_closing_the_app_does_not_wait_for_the_teammate_checks(self) -> None:
        w = self.worker()
        checked: list[float] = []

        def grab(_session, t_sec, _roi) -> None:
            checked.append(t_sec)
            w.stop()

        with patch.object(cli, "grab_region", grab):
            self.manual(w, FakeDetector((3, "knock"), (11, "elimination"), (19, "squad_wipe")), self.record())
        self.assertEqual(checked, [3.0])
        self.assertEqual(self.clips(), {})


class FailureTests(ScanTestCase):
    LAST = 20

    @contextlib.contextmanager
    def failing_export(self, exc: Exception, sid: str = SID):
        real = cli.export_clip

        def export(session, *args, **kwargs):
            if session.session_id == sid:
                raise exc
            return real(session, *args, **kwargs)

        with patch.object(cli, "export_clip", side_effect=export):
            yield

    @staticmethod
    def try_again_now(w: WatcherWorker) -> None:
        for sid, (num, tries, _) in list(w._failed_auto_chunks.items()):
            w._failed_auto_chunks[sid] = (num, tries, 0.0)

    def test_manual_scan_goes_on_after_a_failed_session(self) -> None:
        sessions = self.record(), self.record(sid=SID2)
        w = self.worker()
        with self.failing_export(PermissionError(errno.EACCES, "Access is denied", "x.part")):
            self.manual(w, FakeDetector((20, "knock")), *sessions)
        self.assertIsNone(SessionCache(self.out).get(SID))
        self.assertEqual(self.entry(SID2)[0], 20)
        self.assertIn("1 of 2 recordings failed", self.batches[0][1])
        text = "Could not save clips from 1 recording: a file is in use or Windows blocked access to it."
        self.assertEqual(self.errors, [text])
        self.assertEqual(self.states[-1], ("error", text))
        self.manual(w, FakeDetector((20, "knock")), sessions[0])
        self.assertEqual(self.states[-1][0], "watching")

    def test_auto_scan_failure_is_told_once_and_stays_visible(self) -> None:
        self.record()
        self.record(sid=SID2)
        w = self.worker()
        full = OSError(errno.ENOSPC, "No space left on device")
        with patch.object(cli, "export_clip", side_effect=full):
            self.auto(w, FakeDetector((20, "knock")))
            text = "Could not save clips from 2 recordings: the disk is full."
            self.assertEqual(self.errors, [text])
            self.assertEqual(self.states[-1], ("error", text))
            self.auto(w, FakeDetector((20, "knock")))  # too early for another try
            self.try_again_now(w)
            self.auto(w, FakeDetector((20, "knock")))
        self.assertEqual(len(self.batches), 2)
        self.assertEqual(self.errors, [text])
        self.assertEqual(self.states[-1], ("error", text))
        w.update_config(self.cfg)
        self.auto(w, FakeDetector((20, "knock")))
        self.assertEqual(self.states[-1][0], "watching")

    def test_failed_recording_is_tried_until_it_works_and_never_forgotten(self) -> None:
        self.record()
        w = self.worker()
        clock = [0.0]
        tries = []
        with patch.object(time, "monotonic", lambda: clock[0]):
            with self.failing_export(OSError(errno.ENOSPC, "No space left on device")):
                for minute in range(100):
                    clock[0] = 60.0 * minute
                    before = len(self.batches)
                    self.auto(w, FakeDetector((20, "knock")))
                    if len(self.batches) > before:
                        tries.append(minute)
            self.assertEqual(tries, [0, 1, 6, 36, 66, 96])
            text = "Could not save clips from 1 recording: the disk is full."
            self.assertEqual(self.errors, [text])
            self.record(sid=SID2)
            self.auto(w, FakeDetector((20, "knock")))  # another recording works, but the first one is still not saved
            self.assertEqual((self.entry(SID2)[0], self.states[-1]), (20, ("error", text)))
            clock[0] += 1800.0
            self.auto(w, FakeDetector((20, "knock")))
        self.assertEqual((self.entry()[0], self.states[-1][0]), (20, "watching"))

    def test_failed_recording_that_is_gone_or_stopped_does_not_cause_a_new_listing_on_every_poll(self) -> None:
        w = self.worker()
        for stopped in (True, False):
            with self.subTest(stopped=stopped):
                sess = self.record(sid=SID if stopped else SID2)
                with self.failing_export(OSError(errno.ENOSPC, "No space left on device"), sess.session_id):
                    self.auto(w, FakeDetector((20, "knock")))
                self.try_again_now(w)
                if stopped:
                    self.auto(w, FakeDetector((20, "knock"), hook=lambda sec: sec == 25 and w.cancel_current_scan()))
                else:
                    shutil.rmtree(sess.folder)
                with patch("apex_clipper.worker.discover_sessions", wraps=discover_sessions) as listing:
                    for _ in range(3):
                        self.auto(w, FakeDetector((20, "knock")))
                self.assertEqual(listing.call_count, 1)
        self.assertEqual(self.clips(), {})

    def test_clips_folder_without_write_permission_fails_at_once(self) -> None:
        sess = self.record()
        w = self.worker()
        self.manual(w, FakeDetector((20, "knock")), sess)
        everyone = "*S-1-1-0"
        subprocess.run(["icacls", self.out, "/deny", f"{everyone}:(OI)(CI)(WD,AD)"], check=True, capture_output=True)
        self.addCleanup(subprocess.run, ["icacls", self.out, "/remove:d", everyone], check=True, capture_output=True)
        with patch.object(tempfile, "TMP_MAX", 5):  # it is 2,147,483,647: tempfile would try for hours
            self.manual(w, FakeDetector((20, "knock")), sess, force=True)  # cannot save the clip
            self.manual(w, FakeDetector(), self.record(sid=SID2))  # cannot save the scan history
        text = "Could not save clips from 1 recording: a file is in use or Windows blocked access to it."
        self.assertEqual(self.errors, [text, text])

    def test_causes_are_named_in_plain_words(self) -> None:
        for exc, cause in (
            (FileNotFoundError(errno.ENOENT, "The system cannot find the path specified", "E:\\clips"), "the clips folder was not found"),
            (FileNotFoundError("C:\\app\\rec.onnx does not exists."), "C:\\app\\rec.onnx does not exists"),
            (RuntimeError("FFmpeg decode failed (rc=1, hwaccel=[]): [in#0 @ 0001]"), "the video could not be read or copied (details are in the log)"),
        ):
            with patch("apex_clipper.detector.ApexDetector", side_effect=exc):  # the scan cannot even start
                self.worker()._scan_explicit_sessions(self.cfg, [self.record(), self.record(sid=SID2)], force_rescan=False)
            self.assertEqual(self.batches, [(0, f"Scan finished, no new clips saved. 2 of 2 recordings failed: {cause}.")])

    def test_changed_settings_or_a_restart_of_auto_watch_clear_the_failure(self) -> None:
        self.record()
        w = self.worker()
        for clear in (lambda: w.update_config(self.cfg), lambda: (w.set_paused(True), w.set_paused(False))):
            with self.failing_export(OSError("broken")):
                self.auto(w, FakeDetector((20, "knock")))
            self.assertEqual(self.states[-1][0], "error")
            clear()
            w._emit_idle_status()
            self.assertEqual(self.states[-1][0], "watching")

    def test_new_recording_interrupts_but_saved_clips_are_announced(self) -> None:
        self.record()
        w = self.worker()

        def game_starts(sec: int) -> None:
            if sec == 29:
                self.delete(1, 3)
            elif sec == 40:
                (self.root / "video" / "bg_42_20260105_010000").mkdir()

        clock = [0.0]

        def monotonic() -> float:
            clock[0] += 1.0
            return clock[0]

        with patch.object(cli.time, "monotonic", side_effect=monotonic):
            with self.assertLogs("apex_clipper", "INFO") as logs:
                self.auto(w, FakeDetector((3, "knock"), (15, "knock"), (50, "knock"), hook=game_starts))
        self.assertEqual(self.batches, [(
            1, "Scan stopped because a new recording started, 1 clip saved. Auto-Watch scans the rest after the game. "
               "1 highlight could not be saved because Steam had already deleted it.",
        )])
        self.assertEqual(self.states[-1][0], "game_active")
        self.assertEqual(self.entry()[0], 10)
        self.assertTrue(any("Scan interrupted (game_active)" in line and "chunk 10" in line for line in logs.output))
        self.assertTrue(any("Lost apex_20260101_010000_00m00s_knock.mp4" in line for line in logs.output))

    def test_command_line_goes_on_after_a_failed_session(self) -> None:
        self.record()
        self.record(sid=SID2)
        sleeps: list[float] = []

        def stop_after_two_polls(sec: float) -> None:
            sleeps.append(sec)
            if len(sleeps) == 2:
                raise KeyboardInterrupt

        det = FakeDetector((20, "knock"))
        with (
            patch.object(cli, "load_config", return_value=self.cfg),
            patch.object(cli, "ApexDetector", return_value=det),
            patch.object(cli.time, "sleep", side_effect=stop_after_two_polls),
        ):
            with self.failing_export(OSError("broken")):
                self.assertEqual(cli.main(["watch"]), 0)
                self.assertEqual(self.printed.getvalue().count(f"[{SID}] failed: broken. Next try in 1 min."), 1)
                self.assertEqual(self.entry(SID2)[0], 20)
                self.assertEqual(cli.main(["scan"]), 1)
            self.assertEqual(cli.main(["scan"]), 0)
        self.assertEqual(self.entry()[0], 20)

    def test_dry_run_saves_and_records_nothing(self) -> None:
        self.record()
        with patch.object(cli, "load_config", return_value=self.cfg), patch.object(
            cli, "ApexDetector", return_value=FakeDetector((20, "knock"))
        ):
            for expected in ({}, {"00m14s_knock": 12}):  # before and after a real scan
                self.printed.truncate(0)
                self.assertEqual(cli.main(["scan", "--dry-run"]), 0)
                self.assertEqual(self.printed.getvalue().count("[dry-run]"), 1)
                self.assertEqual(self.clips(), expected)
                self.assertEqual(SessionCache(self.out).last_chunk(SID), 20 if expected else -1)
                self.assertEqual(cli.main(["scan"]), 0)


class WarningTests(ScanTestCase):
    LAST = 20

    def test_deleted_start_is_reported_once_with_lengths(self) -> None:
        sess = self.record(31, 60)
        w = self.worker()
        self.manual(w, FakeDetector((100, "knock")), sess)
        self.assertEqual(self.warnings, [(
            "lost_footage",
            "Your session was 3 min long, but Steam had already deleted the first 2 min. "
            "Set a longer recording length in Settings to keep the whole session.",
        )])
        self.manual(w, FakeDetector((100, "knock")), sess, force=True)
        self.assertEqual(len(self.warnings), 1)

    def test_small_or_already_scanned_gaps_are_not_reported(self) -> None:
        w = self.worker()
        self.manual(w, FakeDetector(), self.record(1, 40))
        self.record(last=60)
        self.delete(1, 45)  # 5 chunks were never scanned: 15 s
        self.manual(w, FakeDetector(), parse_session(self.root / "video" / SID))
        self.assertEqual(self.entry()[0], 60)
        self.assertEqual(self.warnings, [])

    def test_whole_recording_deleted_before_its_scan(self) -> None:
        w = self.worker()
        for sid in (SID, SID2, "bg_1172470_20260103_010000", "bg_1172470_20260104_010000"):
            sess = self.record(last=30, sid=sid)
        cache = SessionCache(self.out)
        cache.record(parse_session(self.root / "video" / SID), speed_mode="accurate", windows=[], clip_paths=[])
        cache.record(sess, speed_mode="accurate", windows=[], clip_paths=[], through_chunk_num=10)
        w.forget_sessions([SID2])
        game = self.root / "video" / "bg_42_20260105_010000"
        game.mkdir()  # another game is recording all the time
        w._scan_pending_background(self.cfg)
        w._scan_pending_background(replace(self.cfg, recordings_dir=str(self.root / "other")))
        (self.root / "other" / "video").mkdir(parents=True)
        w._scan_pending_background(replace(self.cfg, recordings_dir=str(self.root / "other")))
        w._scan_pending_background(self.cfg)
        self.assertEqual(self.warnings, [])
        for folder in (self.root / "video").glob("bg_1172470_*"):
            shutil.rmtree(folder)
        w._scan_pending_background(self.cfg)
        w._scan_pending_background(self.cfg)
        self.assertEqual(sorted(self.warnings), [
            ("lost_footage", "Steam deleted a whole recording (2 min) before it could be scanned. "
                             "Set a longer recording length in Settings to prevent this."),
            ("lost_footage", "Steam deleted the last 1 min of a recording before it could be scanned. "
                             "Set a longer recording length in Settings to prevent this."),
        ])

    def test_recording_without_sound_is_reported_while_playing_and_after_a_scan(self) -> None:
        sess = self.record(age=1.0)
        w = self.worker()
        with patch.object(SteamSession, "silent_tail_sec", new_callable=PropertyMock, return_value=60.0) as silent:
            w._scan_pending_background(self.cfg)
            self.assertEqual(self.warnings, [])
            silent.return_value = 120.0
            with patch("apex_clipper.worker.parse_session", wraps=parse_session) as listing:
                w._scan_pending_background(self.cfg)
                listing.assert_not_called()  # at most one look per minute
            self.record(1, 50, sid="bg_1172470_20251231_010000")  # an old silent recording is not "recording now"
            w._next_sound_check = 0.0
            w._scan_pending_background(self.cfg)
            w._next_sound_check = 0.0
            w._scan_pending_background(self.cfg)
        self.assertEqual([kind for kind, _ in self.warnings], ["no_sound_now"])
        self.assertIn("Steam had recorded no sound for 2 minutes", self.warnings[0][1])
        self.assertLess(len(self.warnings[0][1]), 256)  # Windows cuts a longer notification
        with patch.object(SteamSession, "no_sound", new_callable=PropertyMock, return_value=True):
            self.manual(w, FakeDetector((20, "knock")), sess)
            self.assertEqual(len(self.warnings), 1)
            w = self.worker()
            self.manual(w, FakeDetector(), self.record(sid=SID2))
            self.assertEqual(self.warnings, [])  # no clips, nothing to warn about
            self.manual(w, FakeDetector((20, "knock")), sess, force=True)
        self.assertEqual([kind for kind, _ in self.warnings], ["no_sound"])
        self.assertIn("the new clips may be silent", self.warnings[0][1])
        self.assertLess(len(self.warnings[0][1]), 256)


if __name__ == "__main__":
    unittest.main()
