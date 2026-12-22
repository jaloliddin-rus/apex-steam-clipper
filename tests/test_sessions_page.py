"""Scan now, Stop, a new recording comes first, and older copies of a clip."""
from __future__ import annotations

import _winapi
import os
from pathlib import Path
import shutil
import struct
import threading
import time
import unittest
from unittest.mock import patch

from apex_clipper import cli, worker
from apex_clipper.cache import SessionCache
from apex_clipper.detector import ClipWindow
from apex_clipper.steam import SteamSession, parse_session
from tests import test_scan_progress as scans
from tests.test_scan_progress import SID, SID2, FakeDetector


class ScanCase(scans.ScanTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        scans.setUpModule()
        cls.addClassCleanup(scans.tearDownModule)

    def scan_now(self, w: worker.WatcherWorker, det: FakeDetector) -> None:
        with patch("apex_clipper.detector.ApexDetector", return_value=det):
            w._scan_new_recordings(self.cfg)


# ---------- 1. Stop means stop ----------
class StopTests(ScanCase):
    LEFT_ALONE = " Auto-Watch leaves the rest alone for now. Click Scan now to scan it."

    def test_auto_watch_does_not_start_a_stopped_scan_again(self) -> None:
        self.record(sid=SID2)
        w = self.worker()
        det = FakeDetector((12, "knock"), hook=lambda sec: sec == 70 and w.cancel_current_scan())
        self.manual(w, det, self.record(1, 40))
        self.assertEqual(self.batches, [(1, "Scan stopped, 1 clip saved." + self.LEFT_ALONE)])

        det = FakeDetector((12, "knock"))
        self.auto(w, det)
        self.auto(w, det)
        self.assertEqual(det.seconds, [])  # also not the other recording
        self.record(41, 60)
        self.auto(w, det)
        self.assertEqual(self.entry()[0], 60)  # new footage
        self.assertIsNone(SessionCache(self.out).get(SID2))
        self.scan_now(w, det)
        self.assertEqual(self.entry(SID2)[0], 60)

    def test_stopped_auto_watch_does_not_try_failed_recordings_again(self) -> None:
        self.record(), self.record(sid=SID2)
        w = self.worker()
        det = FakeDetector((12, "knock"))
        det.hook = lambda _sec: len(det.seconds) == 100 and w.cancel_current_scan()  # in the second recording
        real = cli.export_clip

        def export(session, *args, **kwargs):
            if session.session_id == SID:
                raise OSError("broken")
            return real(session, *args, **kwargs)

        with patch.object(cli, "export_clip", side_effect=export):
            self.auto(w, det)
        self.assertEqual(self.batches, [(1, "Scan stopped, 1 clip saved." + self.LEFT_ALONE)])
        det = FakeDetector()
        with patch.object(time, "monotonic", return_value=time.monotonic() + 7200.0):
            self.auto(w, det)
        self.assertEqual(det.seconds, [])

    def test_stop_in_the_last_moment_counts_too(self) -> None:
        for auto in (False, True):
            with self.subTest(auto=auto):
                sess = self.record(sid=SID2 if auto else SID)
                other = self.record(sid=f"bg_1172470_2026010{4 + auto}_010000")
                w = self.worker()
                w.clip_saved.connect(lambda *_: w.cancel_current_scan())
                if auto:
                    w._skip_stopped([other])
                    self.auto(w, FakeDetector((170, "knock")))
                else:
                    self.manual(w, FakeDetector((170, "knock")), sess)
                self.assertEqual(self.entry(sess.session_id)[0], 60)
                self.assertEqual(self.batches, [(1, "Scan stopped, 1 clip saved." + self.LEFT_ALONE)])
                det = FakeDetector()
                self.auto(w, det)
                self.assertEqual(det.seconds, [])
                shutil.rmtree(other.folder)

    def test_says_nothing_about_auto_watch_if_it_is_off_or_nothing_is_left(self) -> None:
        sess = self.record()
        w = self.worker()
        w.set_paused(True)
        stop = FakeDetector(hook=lambda sec: sec == 40 and w.cancel_current_scan())
        self.manual(w, stop, sess)
        w.set_paused(False)
        self.manual(w, FakeDetector(), sess)
        self.manual(w, stop, sess, force=True)  # it counts as scanned already
        self.assertEqual([msg for _, msg in self.batches],
                         ["Scan stopped, no clips saved.", "No highlights found in 1 recording.", "Scan stopped, no clips saved."])

    def test_closing_the_app_is_not_a_stop(self) -> None:
        w = self.worker()
        self.manual(w, FakeDetector(hook=lambda sec: sec == 40 and w.stop()), self.record())
        self.assertEqual((w._cancelled_auto_chunks, self.batches), ({}, []))


# ---------- 2. A game comes first ----------
class NewRecordingTests(ScanCase):
    STOPPED = "Scan stopped because a new recording started, 1 clip saved. "
    LATER = "Auto-Watch scans the rest after the game."
    AGAIN = "Start the scan again after the game."

    def steam_writes(self) -> None:
        """Steam writes in the folder of another game. Every time is later than the one before."""
        game = self.root / "video" / "bg_42_20260105_010000"
        game.mkdir(exist_ok=True)
        self.written = getattr(self, "written", time.time()) + 1.0
        os.utime(game, (self.written, self.written))

    def game_ends(self) -> None:
        old = time.time() - 3600.0
        os.utime(self.root / "video" / "bg_42_20260105_010000", (old, old))

    def scan(self, w: worker.WatcherWorker, *sessions: SteamSession, writes: tuple[int, ...], force: bool = False) -> FakeDetector:
        """A manual scan. Steam writes at these seconds of the recording, and a second passes at every look at the clock."""
        clock = [0.0]

        def monotonic() -> float:
            clock[0] += 1.0
            return clock[0]

        det = FakeDetector((12, "knock"), hook=lambda sec: sec in writes and self.steam_writes())
        with patch.object(time, "monotonic", monotonic):
            self.manual(w, det, *sessions, force=force)
        return det

    def test_manual_scan_stops_and_auto_watch_does_the_rest_later(self) -> None:
        sessions = self.record(), self.record(sid=SID2)
        w = self.worker()
        det = self.scan(w, *sessions, writes=(40, 50))
        self.assertTrue(50 <= det.seconds[-1] < 60, det.seconds[-1])
        self.assertEqual(self.batches, [(1, self.STOPPED + self.LATER)])
        self.auto(w, FakeDetector())
        self.assertEqual(self.states[-1], ("game_active", "A game is being recorded. New clips come after it."))
        self.assertEqual(self.entry()[0], 10)
        self.game_ends()
        self.auto(w, FakeDetector())
        self.assertEqual((self.entry()[0], self.entry(SID2)[0]), (60, 60))

    def test_last_write_of_a_game_that_has_ended_does_not_stop_it(self) -> None:
        self.scan(self.worker(), self.record(), writes=(40,))
        self.assertEqual(self.batches, [(1, "1 new clip saved.")])
        self.assertEqual(self.entry()[0], 60)

    def test_recording_that_runs_already_does_not_stop_it(self) -> None:
        self.record()
        self.steam_writes()
        self.scan(self.worker(), parse_session(self.root / "video" / SID), writes=tuple(range(180)))
        self.assertEqual(self.batches, [(1, "1 new clip saved.")])

    def test_paused_scan_stops_too(self) -> None:
        w = self.worker()
        w.clip_saved.connect(lambda *_: w.pause_current_scan())
        sleeps = iter(range(100))

        def sleep(_sec: float) -> None:  # only a paused scan sleeps
            if next(sleeps) < 3:
                self.steam_writes()

        with patch.object(time, "sleep", sleep):
            self.scan(w, self.record(), writes=())
        self.assertEqual(self.batches, [(1, self.STOPPED + self.LATER)])

    def test_promises_only_what_auto_watch_will_do(self) -> None:
        sess = self.record()
        w = self.worker()
        w.set_paused(True)
        self.scan(w, sess, writes=(40, 50))
        self.assertEqual(self.batches, [(1, self.STOPPED + self.AGAIN)])  # Auto-Watch is off
        self.game_ends()
        w.set_paused(False)
        self.manual(w, FakeDetector(), sess)
        self.scan(w, sess, writes=(40, 50), force=True)
        self.assertEqual(self.batches[2:], [(1, self.STOPPED + self.AGAIN)])  # it counts as scanned already
        self.game_ends()
        elsewhere = self.root / "elsewhere"
        (self.root / "video" / SID).rename(elsewhere)
        self.scan(w, parse_session(elsewhere, SID2), writes=(40, 50))
        self.assertEqual(self.batches[3:], [(1, self.STOPPED + self.AGAIN)])  # not in the watched folder

    def test_scan_that_was_stopped_before_is_finished_later(self) -> None:
        w = self.worker()
        sess = self.record()
        self.manual(w, FakeDetector(hook=lambda sec: sec == 5 and w.cancel_current_scan()), sess)
        self.scan(w, sess, writes=(40, 50))
        self.assertEqual(self.batches[1:], [(1, self.STOPPED + self.LATER)])
        self.game_ends()
        self.auto(w, FakeDetector())
        self.assertEqual(self.entry()[0], 60)


# ---------- 3. Older copies ----------
def write_clip(path: Path, seconds: float) -> Path:
    """A file that says how long it is, like an MP4 file. There is no video in it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    mvhd = struct.pack(">I4s12sII4x", 32, b"mvhd", b"", 1000, round(seconds * 1000))
    path.write_bytes(struct.pack(">I4s", 8 + len(mvhd), b"moov") + mvhd)
    return path


class OlderCopiesTests(ScanCase):
    LAST = 20
    CLIP = "apex_20260101_010000_"

    def setUp(self) -> None:
        super().setUp()
        self.folder = self.out / "2026-01-01_01-00-00"

    def older(self, name: str, seconds: float = 9.0, folder: Path | None = None) -> Path:
        return write_clip((folder or self.folder) / f"{self.CLIP}{name}.mp4", seconds)

    def worker(self) -> worker.WatcherWorker:
        w = super().worker()
        self.told: list[tuple] = []
        w.clip_saved.connect(lambda path, _marks: self.told.append((Path(path).name,)))
        w.copies_replaced.connect(lambda new, old: self.told.append((Path(new).name, old)))
        return w

    def test_only_older_copies_of_the_same_fight_go_to_the_recycle_bin(self) -> None:
        gone = [
            self.older("00m15s_2knocks"),
            self.older("00m15s_knock_new"),
            self.older("00m20s_elim", 8.0),  # 20 to 28 s, so half of it
            self.older("00m07s_wipe_2knocks_elim", 16.0),  # 7 to 23 s, so half of it
            self.older("c00006_00m03s_assist"),  # chunk 6 starts at 15 s
            self.older("00m16s_3knocks", folder=self.out),  # version 0.1.0 had no folder for each recording
        ]
        stay = [
            self.older("00m15s_2wipe", 18.4),
            self.older("00m21s_elim", 8.0),
            self.older("00m06s_wipe_elim", 16.0),
            self.older("00m24s_2knocks"),
            self.older("00m40s_knock"),
            self.older("00m15s_2knocks - Copy"),
            self.older("00m15s_2knocks_edit"),
            self.older("00m15s_knock", folder=self.out),  # the same name
            write_clip(self.folder / "apex_20260102_010000_00m15s_2knocks.mp4", 9.0),  # another recording
            write_clip(self.folder / "my own.mp4", 9.0),
            write_clip(self.folder / f"{self.CLIP}00m15s_2elims.mov", 9.0),
        ]
        broken = self.folder / f"{self.CLIP}00m15s_elim.mp4"
        broken.write_bytes(b"not a video")
        link = self.older("00m15s_2assists")
        w = self.worker()
        with patch.object(worker, "is_reparse_point", side_effect=lambda path: path == link):
            self.manual(w, FakeDetector((21, "knock")), self.record())  # its clip shows 15 to 24 s
        self.assertEqual([path.name for path in gone if path.exists()], [])
        self.assertEqual([path.name for path in (*stay, broken, link) if not path.exists()], [])
        new = f"{self.CLIP}00m15s_knock.mp4"
        self.assertEqual([told[0] for told in self.told], [new, new])  # first the new clip, then what it replaces
        self.assertEqual(sorted(self.told[1][1]), sorted(map(str, gone)))
        self.assertEqual(self.batches, [(1, "1 new clip saved. 6 older copies went to the Recycle Bin.")])

    def test_exactly_half_is_enough_and_a_moment_less_is_not(self) -> None:
        sess = self.record()
        new = self.older("00m15s_knock")
        for name, seconds, goes in (
            ("00m15s_wipe", 18.0, True), ("00m15s_wipe", 18.002, False),
            ("00m06s_wipe", 18.0, True), ("00m05s_wipe", 18.0, False),
            ("00m24s_wipe", 3.0, False), ("00m00s_wipe", 15.0, False), ("00m18s_wipe", 1.0, True),
        ):
            with self.subTest(name=name, seconds=seconds):
                old = self.older(name, seconds)
                w = self.worker()
                older = w._older_clips(self.out, sess, 0)
                moved = w._replace_older_clips(older, sess, ClipWindow(15.0, 24.0, []), new)
                self.assertEqual((moved, old.exists()), ([old] if goes else [], not goes))
                self.assertEqual(old in older, not goes)

    def test_clip_of_the_same_scan_is_never_an_older_copy(self) -> None:
        sess = self.record()
        first = self.older("00m15s_knock")
        w = self.worker()
        older = w._older_clips(self.out, sess, 0)
        self.assertIn(first, older)
        window = ClipWindow(15.0, 24.0, [])
        self.assertEqual(w._replace_older_clips(older, sess, window, first), [])  # this scan has written it again
        self.assertEqual(w._replace_older_clips(older, sess, window, self.older("00m14s_wipe")), [])
        self.assertTrue(first.exists())

    def test_clip_whose_start_steam_deleted_replaces_nothing(self) -> None:
        self.record()
        self.delete(1, 6)  # up to 18 s
        old = [self.older("00m15s_2knocks"), self.older("00m18s_wipe", 6.0)]
        for _ in range(2):  # the second time there is a clip with this name already
            self.manual(self.worker(), FakeDetector((21, "knock")), parse_session(self.root / "video" / SID), force=True)
            self.assertEqual([clip.exists() for clip in old], [True, True])
        self.assertEqual(self.clips()["00m15s_knock"], 6)

    def test_start_that_steam_deletes_during_the_scan(self) -> None:
        old = self.older("00m15s_2knocks")
        for there_already in (False, True):
            with self.subTest(there_already=there_already):
                if there_already:
                    self.older("00m15s_knock")
                det = FakeDetector((21, "knock"), hook=lambda sec: sec == 29 and self.delete(1, 6))
                self.manual(self.worker(), det, self.record(), force=True)
                self.assertTrue(old.exists())
                self.assertEqual(self.batches, [(1, "1 clip saved.")])

    def test_clips_from_the_part_that_is_not_scanned_again_stay(self) -> None:
        self.cfg.pre_sec = 6.0
        self.manual(self.worker(), FakeDetector((9, "knock")), self.record(1, 10))
        self.assertEqual(self.clips(), {"00m03s_knock": 9})
        self.cfg.pre_sec = 30.0  # now the clip of the next fight begins before the first one
        self.record()
        self.auto(self.worker(), FakeDetector((9, "knock"), (33, "elimination")))
        self.assertEqual(self.clips(), {"00m03s_knock": 9, "00m03s_elim": 33})

    def test_open_clip_stays_but_one_that_is_open_for_a_moment_goes(self) -> None:
        old = self.older("00m15s_2knocks")
        with open(old, "rb"):
            self.manual(self.worker(), FakeDetector((21, "knock")), self.record(), force=True)
        self.assertTrue(old.exists())
        self.assertEqual((len(self.told), self.batches), (1, [(1, "1 clip saved.")]))
        fh = open(old, "rb")
        moment = threading.Timer(0.4, fh.close)
        self.addCleanup(moment.join)
        w = self.worker()
        w.clip_saved.connect(lambda *_: moment.start())
        self.manual(w, FakeDetector((21, "knock")), self.record(), force=True)
        self.assertFalse(old.exists())
        self.assertEqual(self.batches, [(1, "1 clip saved. 1 older copy went to the Recycle Bin.")])

    def test_auto_watch_replaces_copies_after_the_history_was_forgotten(self) -> None:
        self.record()
        self.manual(self.worker(), FakeDetector((21, "knock")), parse_session(self.root / "video" / SID))
        SessionCache(self.out).clear()
        self.auto(self.worker(), FakeDetector((21, "knock"), (24, "elimination")))
        self.assertEqual(self.clips(), {"00m15s_knock_elim": 12})
        self.assertEqual(self.batches, [(1, "1 new clip saved. 1 older copy went to the Recycle Bin.")])

    def test_nothing_behind_a_junction_is_touched(self) -> None:
        real = self.root / "real"
        old = self.older("00m15s_2knocks", folder=real / self.folder.name)
        loose = self.older("00m15s_2knocks", folder=real)
        _winapi.CreateJunction(str(real), str(self.out))
        self.addCleanup(os.rmdir, self.out)
        self.manual(self.worker(), FakeDetector((21, "knock")), self.record())
        self.assertTrue(old.exists() and loose.exists())
        self.assertEqual(self.batches, [(1, "1 new clip saved.")])


if __name__ == "__main__":
    unittest.main()
