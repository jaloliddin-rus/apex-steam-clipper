"""Scan now, Stop, and a new recording comes first."""
from __future__ import annotations

import os
import shutil
import time
import unittest
from unittest.mock import patch

from apex_clipper import cli, worker
from apex_clipper.cache import SessionCache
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


if __name__ == "__main__":
    unittest.main()
