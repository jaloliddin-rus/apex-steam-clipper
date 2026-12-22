"""Scan now, Stop, a new recording comes first, older copies of a clip, the header and the Sessions tab."""
from __future__ import annotations

import _winapi
from contextlib import ExitStack
from dataclasses import replace
from datetime import timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_MEDIA_BACKEND", "ffmpeg")

from PySide6.QtCore import QFile, QPoint, Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QFontDatabase
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QCheckBox, QMessageBox, QPushButton, QSystemTrayIcon, QWidget

from apex_clipper import cli, clip_info, gui, worker
from apex_clipper.cache import SessionCache
from apex_clipper.clip_info import recording_label
from apex_clipper.config import AppConfig
from apex_clipper.detector import ClipWindow, Event
from apex_clipper.steam import SteamSession, discover_sessions_in_path, parse_session
from tests import test_scan_progress as scans
from tests.test_scan_progress import SID, SID2, FakeDetector

LEFT = Qt.MouseButton.LeftButton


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
        self.assertEqual([msg for _, msg in self.batches], [
            "Scan stopped, no clips saved.", "No highlights found in 1 recording.",
            "Scan stopped, no clips saved. Start it again to finish it.",
        ])

    def test_scan_now_is_only_named_for_what_it_scans(self) -> None:
        scanned, saved_in_steam = self.record(), self.record(sid="clip_1172470_20260103_010000")
        w = self.worker()
        self.manual(w, FakeDetector(), scanned)
        self.record(sid=SID2)  # Auto-Watch waits for its turn
        stop = FakeDetector(hook=lambda sec: sec == 40 and w.cancel_current_scan())
        for sess, again in ((scanned, True), (saved_in_steam, False)):  # Scan now takes neither of them
            self.manual(w, stop, sess, force=again)
            self.assertEqual(self.batches[-1][1], (
                "Scan stopped, no clips saved. Start it again to finish it. "
                "Auto-Watch leaves recordings that are not scanned yet alone for now. Click Scan now to scan them."
            ))
        self.scan_now(w, FakeDetector())
        self.assertEqual(self.entry(SID2)[0], 60)

    def test_request_during_the_look_of_auto_watch_comes_first(self) -> None:
        self.record()
        w = self.worker()
        real = worker.discover_sessions

        def look(*args, **kwargs):
            w.request_scan_new()
            return real(*args, **kwargs)

        det = FakeDetector()
        with patch.object(worker, "discover_sessions", look):
            self.auto(w, det)
        self.assertEqual((det.seconds, self.batches), ([], []))
        self.assertTrue(w._requested_new)  # this is what the thread does next
        w.request_scan_sessions([self.record()])
        w.cancel_current_scan()
        self.assertEqual((w._requested_new, w._requested_sessions), (False, []))

    def test_header_does_not_count_down_to_a_scan_that_was_stopped(self) -> None:
        waiting = ("Looking for new clips in 120 s", "Waiting for your next Apex game")
        sess = self.record(age=60.0)  # the game has ended a minute ago
        w = self.worker()

        def header() -> str:
            now = time.time()
            with patch.object(time, "time", return_value=now):
                os.utime(sess.folder, (now - 60.0, now - 60.0))
                os.utime(sess.folder / "session.mpd", (now - 60.0, now - 60.0))
                self.auto(w, FakeDetector())
            return self.states[-1][1]

        self.assertEqual(header(), waiting[0])
        self.manual(w, FakeDetector(hook=lambda sec: sec == 40 and w.cancel_current_scan()), sess)
        self.assertEqual(header(), waiting[1])
        w.set_paused(True)
        w.set_paused(False)  # now Auto-Watch scans it after all
        self.assertEqual(header(), waiting[0])

    def test_header_gets_the_next_status_even_if_it_is_the_same_as_before_the_stop(self) -> None:
        w = self.worker()
        w._emit_idle_status()
        w.cancel_current_scan()  # the window says "Stopping the scan..." now
        w._emit_idle_status()
        self.assertEqual(self.states, [("watching", "Waiting for your next Apex game")] * 2)

    def test_closing_the_app_is_not_a_stop(self) -> None:
        w = self.worker()
        self.manual(w, FakeDetector(hook=lambda sec: sec == 40 and w.stop()), self.record())
        self.assertEqual((w._cancelled_auto_chunks, self.batches), ({}, []))


# ---------- 2. A game comes first ----------
class NewRecordingTests(ScanCase):
    STOPPED = "Scan stopped because a new recording started, 1 clip saved. "
    LATER = "Auto-Watch scans the rest after the game."
    AGAIN = "Start the scan again after the game."
    passed = 0.0  # seconds since the start of the scan
    games = 0

    @property
    def other_game(self) -> Path:
        """Every second one is recorded by hand: Steam calls these fg_ and not bg_."""
        return self.root / "video" / f"{'bf'[self.games % 2]}g_42_2026010{5 + self.games}_010000"

    def steam_writes(self) -> None:
        """Steam records another game."""
        self.other_game.mkdir(exist_ok=True)
        os.utime(self.other_game, (time.time(), time.time()))

    def game_ends(self) -> None:
        old = time.time() - 3600.0
        os.utime(self.other_game, (old, old))
        self.games += 1

    def scan(
        self, w: worker.WatcherWorker, *sessions: SteamSession, writes: range = range(0), next_game: int = -1, force: bool = False
    ) -> FakeDetector:
        """A manual scan. Every second of the recording takes a second. In some of them Steam writes, in one another game starts."""
        start, self.passed = time.time(), 0.0

        def hook(sec: int) -> None:
            self.passed += 1.0
            if sec == next_game:
                self.game_ends()
            if sec in writes:
                self.steam_writes()

        det = FakeDetector((12, "knock"), hook=hook)
        with patch.object(time, "monotonic", lambda: self.passed), patch.object(time, "time", lambda: start + self.passed):
            self.manual(w, det, *sessions, force=force)
        return det

    def test_manual_scan_stops_and_auto_watch_does_the_rest_later(self) -> None:
        sessions = self.record(), self.record(sid=SID2)
        w = self.worker()
        det = self.scan(w, *sessions, writes=range(36, 180))
        self.assertEqual(det.seconds[-1], 39)  # it looks every 5 seconds
        self.assertEqual(self.batches, [(1, self.STOPPED + self.LATER)])
        recorded = ("game_active", "A game is being recorded. Auto-Watch looks for new clips after it.")
        self.assertEqual(self.states[-1], recorded)
        self.auto(w, FakeDetector())
        self.assertEqual(self.states[-1], recorded)
        self.assertEqual(self.entry()[0], 10)
        self.game_ends()
        self.auto(w, FakeDetector())
        self.assertEqual((self.entry()[0], self.entry(SID2)[0]), (60, 60))

    def test_game_that_runs_already_does_not_stop_it_but_the_next_one_does(self) -> None:
        sess = self.record()
        self.steam_writes()
        self.scan(self.worker(), sess, writes=range(180))
        self.assertEqual(self.batches, [(1, "1 new clip saved.")])
        for sec in (0, 60):  # right after the click, or later
            with self.subTest(sec=sec):
                self.steam_writes()
                det = self.scan(self.worker(), sess, writes=range(180), next_game=sec, force=True)
                self.assertEqual(det.seconds[-1], sec + 4)
                self.assertIn("a new recording started", self.batches[0][1])

    def test_paused_scan_stops_too(self) -> None:
        w = self.worker()
        w.clip_saved.connect(lambda *_: w.pause_current_scan())

        def sleep(_sec: float) -> None:  # only a paused scan sleeps
            self.passed += 1.0
            self.steam_writes()

        with patch.object(time, "sleep", sleep):
            self.scan(w, self.record())
        self.assertEqual(self.batches, [(1, self.STOPPED + self.LATER)])

    def test_promises_only_what_auto_watch_will_do(self) -> None:
        sess, writes = self.record(), range(40, 180)
        w = self.worker()
        w.set_paused(True)
        self.scan(w, sess, writes=writes)
        self.assertEqual(self.batches, [(1, self.STOPPED + self.AGAIN)])  # Auto-Watch is off
        self.assertEqual(self.states[-1], ("paused", "Auto-Watch is off"))
        self.game_ends()
        w.set_paused(False)
        self.manual(w, FakeDetector(), sess)
        self.scan(w, sess, writes=writes, force=True)
        self.assertEqual(self.batches[2:], [(1, self.STOPPED + self.AGAIN)])  # it counts as scanned already
        self.game_ends()
        elsewhere = self.root / "elsewhere"
        (self.root / "video" / SID).rename(elsewhere)
        self.scan(w, parse_session(elsewhere, SID2), writes=writes)
        self.assertEqual(self.batches[3:], [(1, self.STOPPED + self.AGAIN)])  # not in the watched folder

    def test_scan_that_was_stopped_before_is_finished_later(self) -> None:
        w = self.worker()
        sess = self.record()
        self.manual(w, FakeDetector(hook=lambda sec: sec == 5 and w.cancel_current_scan()), sess)
        self.scan(w, sess, writes=range(40, 180))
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

    def older(self, name: str, seconds: float = 9.0, folder: Path | None = None, events: tuple[float, ...] = ()) -> Path:
        """A clip from before. events: when something happens in it, if that is known."""
        path = write_clip((folder or self.folder) / f"{self.CLIP}{name}.mp4", seconds)
        cache = SessionCache(self.out)
        cache.clip_events[path.relative_to(self.out).as_posix()] = [(sec, "knock") for sec in events]
        cache.save()
        return path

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
            self.older("00m04s_2elims", 60.0, events=(15.0, 28.0)),  # everything that happens in it is in the new clip
            self.older("00m20s_elim", 8.0),
            self.older("c00006_00m03s_assist"),  # chunk 6 starts at 15 s
            self.older("00m16s_3knocks", folder=self.out),  # version 0.1.0 had no folder for each recording
        ]
        stay = [
            self.older("00m04s_3elims", 60.0, events=(15.0, 28.0, 45.0)),
            self.older("00m15s_2wipe", 30.0),
            self.older("00m30s_2knocks"),
            self.older("00m40s_knock"),
            self.older("00m15s_2knocks - Copy"),
            self.older("00m15s_2knocks_edit"),
            self.older("00m15s_knock_elim", folder=self.out),  # the same name
            write_clip(self.folder / "apex_20260102_010000_00m15s_2knocks.mp4", 9.0),  # another recording
            write_clip(self.folder / "my own.mp4", 9.0),
            write_clip(self.folder / f"{self.CLIP}00m15s_2elims.mov", 9.0),
        ]
        broken = self.folder / f"{self.CLIP}00m15s_elim.mp4"
        broken.write_bytes(b"not a video")
        link = self.older("00m15s_2assists")
        w = self.worker()
        with patch.object(worker, "is_reparse_point", side_effect=lambda path: path == link):
            self.manual(w, FakeDetector((21, "knock"), (30, "elimination")), self.record())  # its clip shows 15 to 33 s
        self.assertEqual([path.name for path in gone if path.exists()], [])
        self.assertEqual([path.name for path in (*stay, broken, link) if not path.exists()], [])
        new = f"{self.CLIP}00m15s_knock_elim.mp4"
        self.assertEqual([told[0] for told in self.told], [new, new])  # first the new clip, then what it replaces
        self.assertEqual(sorted(self.told[1][1]), sorted(map(str, gone)))
        self.assertEqual(self.batches, [(1, "1 new clip saved. 6 older copies went to the Recycle Bin.")])

    def test_what_counts_as_shown_by_a_new_clip(self) -> None:
        sess = self.record()
        new = self.older("00m17s_knock_elim", 18.0)  # it really shows 15 to 33 s
        window = ClipWindow(15.0, 33.0, [Event(16.0, "knock", "", 1.0), Event(32.0, "elimination", "", 1.0)])
        for name, seconds, events, goes in (
            # An event has to be a second away from both ends. The clip can be much longer.
            ("00m16s_wipe", 60.0, (1.0, 17.0), True), ("00m16s_wipe", 60.0, (0.9,), False), ("00m16s_wipe", 60.0, (17.1,), False),
            ("00m16s_wipe", 60.0, (5.0, 40.0), False),
            # 14.6 s is 15 s in the name too, and then the file begins at 12 s.
            ("00m15s_wipe", 60.0, (4.0, 17.0), True), ("00m15s_wipe", 60.0, (3.9,), False), ("00m15s_wipe", 60.0, (17.1,), False),
            # Not known when something happens: all but the first 3 seconds must be there.
            ("00m13s_wipe", 21.0, (), True), ("00m12s_wipe", 18.0, (), False), ("00m15s_wipe", 18.0, (), True),
            ("00m15s_wipe", 18.02, (), False), ("00m30s_wipe", 3.0, (), True), ("00m30s_wipe", 3.02, (), False),
        ):
            with self.subTest(name=name, seconds=seconds, events=events):
                old = self.older(name, seconds, events=events)
                w = self.worker()
                older = w._older_clips(SessionCache(self.out), sess, 0, "accurate")
                moved = w._replace_older_clips(older, [], sess, window, new)
                self.assertEqual((moved, old.exists()), ([old] if goes else [], not goes))
                self.assertEqual(old in older, not goes)

    def test_clip_stays_if_the_new_scan_misses_something_that_happens_in_it(self) -> None:
        fight = (21, "knock"), (28, "elimination"), (36, "squad_wipe")
        self.manual(self.worker(), FakeDetector(*fight), self.record())
        self.manual(self.worker(), FakeDetector(*fight[:2]), self.record(), force=True)
        self.assertEqual(self.clips(), {"00m15s_wipe_knock_elim": 24, "00m15s_knock_elim": 18})
        self.assertEqual(self.batches, [(1, "1 clip saved.")])

    def test_clip_stays_if_the_new_scan_shows_something_but_does_not_know_it(self) -> None:
        """Else a third scan with shorter clips would lose it: the second clip does not know that it shows the knock."""
        fight = (22, "knock"), (24, "elimination")
        self.manual(self.worker(), FakeDetector(*fight), self.record())
        old = "00m16s_knock_elim"
        self.manual(self.worker(), FakeDetector(fight[1]), self.record(), force=True)
        self.assertEqual(self.clips(), {old: 12, "00m18s_elim": 9})  # the new one goes from 18 to 27 s
        self.cfg.pre_sec = 3.0
        self.manual(self.worker(), FakeDetector(fight[1]), self.record(), force=True)
        self.assertIn(old, self.clips())
        self.manual(self.worker(), FakeDetector((22, "assist"), fight[1]), self.record(), force=True)  # another label is enough
        self.assertNotIn(old, self.clips())

    def test_something_new_beside_a_missed_knock_does_not_count_for_it(self) -> None:
        """Else the assist would count for the knock, and the elimination for the assist."""
        self.manual(self.worker(), FakeDetector((23, "knock"), (27, "assist")), self.record())
        self.cfg.pre_sec = 5.0  # the new clip begins at 21 s, so it shows the knock without knowing it
        self.manual(self.worker(), FakeDetector((27, "assist"), (30, "elimination")), self.record(), force=True)
        self.assertEqual(self.clips(), {"00m17s_knock_assist": 15, "00m22s_elim_assist": 12})
        clip = self.folder / f"{self.CLIP}00m17s_knock_assist.mp4"
        for old, new, there in (((19, 22), (21, 24), True), ((21, 24), (19, 22), True), ((19, 22), (22, 27), False)):
            with self.subTest(old=old, new=new):  # Turbo sees the same event up to 3 seconds later
                self.assertEqual(worker._is_all_there([(sec, sec) for sec in old], True, [(clip, 0, 60, list(new))]), there)

    def test_clip_with_the_same_name_but_other_knocks_in_it_is_not_overwritten(self) -> None:
        """Each scan misses other knocks, but all clips start at the same second and show "2 knocks"."""
        self.cfg.merge_gap = 25.0
        name = "00m06s_2knocks"

        def scan(*knocks: int) -> dict[str, float]:
            self.manual(self.worker(), FakeDetector(*((sec, "knock") for sec in knocks)), self.record(), force=True)
            return self.clips()

        self.assertEqual(scan(12, 28), {name: 27})
        both = {name: 27, f"{name}_new": 18}
        self.assertEqual(scan(12, 20), both)
        self.assertEqual(self.marks(), {name: [(6.0, "knock"), (22.0, "knock")], f"{name}_new": [(6.0, "knock"), (14.0, "knock")]})
        self.assertEqual(scan(12, 28), both)
        self.assertEqual(scan(12, 20), both)
        self.assertEqual(scan(12, 36), both | {f"{name}_new2": 33})
        self.assertEqual(scan(12, 22), {name: 27, f"{name}_new2": 33, f"{name}_new3": 21})  # it can be the knock at 20 s
        self.assertEqual(scan(12, 20, 28, 36), {"00m06s_4knocks": 33})
        self.assertEqual(self.batches, [(1, "1 clip saved. 3 older copies went to the Recycle Bin.")])

    def test_other_scan_speed_leaves_no_second_copy(self) -> None:
        """Turbo sees each event up to 3 seconds later, so one can be where Accurate saw the next one."""
        accurate, turbo = ("accurate", (12, 16, 20)), ("turbo", (12, 18, 21))
        for number, (mode, seconds) in enumerate((accurate, turbo, turbo, accurate)):
            with self.subTest(number=number):
                self.cfg.speed_mode = mode
                self.manual(self.worker(), FakeDetector(*zip(seconds, ("knock", "elimination", "squad_wipe"))), self.record(), force=True)
                self.assertEqual(len(self.clips()), 1)

    def test_clip_with_the_same_name_stays_only_if_it_is_longer_and_nobody_knows_what_is_in_it(self) -> None:
        for seconds, clips in ((9.0, {"00m15s_knock": 9}), (12.0, {"00m15s_knock": 12, "00m15s_knock_new": 9})):
            with self.subTest(seconds=seconds):  # as long means the same piece of video, for example after a failed scan
                shutil.rmtree(self.folder, ignore_errors=True)
                self.older("00m15s_knock", seconds)
                self.manual(self.worker(), FakeDetector((21, "knock")), self.record(), force=True)
                self.assertEqual(self.clips(), clips)

    def test_clip_that_was_saved_without_its_start_stays(self) -> None:
        """Its file begins later than its name says, so everything in it seems to happen too early."""
        self.record()
        self.delete(1, 6)  # up to 18 s
        rest = parse_session(self.root / "video" / SID)
        self.manual(self.worker(), FakeDetector((23, "knock"), (28, "squad_wipe")), rest)
        self.assertEqual(self.marks(), {"00m17s_wipe_knock": [(5.0, "knock"), (10.0, "squad_wipe")]})
        self.manual(self.worker(), FakeDetector((24, "knock"), (24, "assist")), rest, force=True)  # its clip ends at 27 s
        self.assertEqual(self.clips(), {"00m17s_wipe_knock": 15, "00m18s_knock_assist": 9})

    def test_new_clip_that_the_player_deletes_shows_nothing(self) -> None:
        self.cfg.merge_gap = 20.0
        self.manual(self.worker(), FakeDetector((12, "squad_wipe"), (30, "knock")), self.record())
        self.cfg.merge_gap = 9.0
        w = self.worker()
        first = self.folder / f"{self.CLIP}00m06s_wipe.mp4"
        w.clip_saved.connect(lambda path, _marks: path != str(first) and first.unlink())  # before the second one is there
        self.manual(w, FakeDetector((12, "squad_wipe"), (30, "knock")), self.record(), force=True)
        self.assertEqual(set(self.clips()), {"00m06s_wipe_knock", "00m24s_knock"})

    def test_clip_with_two_fights_stays_until_both_are_saved_again(self) -> None:
        fights = (12, "knock"), (20, "knock"), (28, "knock"), (46, "squad_wipe")
        self.cfg.merge_gap = 20.0
        self.manual(self.worker(), FakeDetector(*fights), self.record())
        old, new = "00m06s_wipe_3knocks", {"00m06s_3knocks": 27, "00m40s_wipe": 12}
        self.cfg.merge_gap = 9.0
        w = self.worker()
        w.clip_saved.connect(lambda *_: w.cancel_current_scan())
        self.manual(w, FakeDetector(*fights), self.record(), force=True)
        self.assertEqual(self.clips(), {old: 45, "00m06s_3knocks": 27})
        self.manual(self.worker(), FakeDetector(*fights), self.record(), force=True)
        self.assertEqual(self.clips(), new)
        first, second = (f"{self.CLIP}{name}.mp4" for name in new)
        self.assertEqual(self.told, [(first,), (second,), (second, [str(self.folder / f"{self.CLIP}{old}.mp4")])])

    def test_shorter_clips_replace_the_longer_ones(self) -> None:
        fights = FakeDetector((20, "knock"), (62, "squad_wipe"), (103, "elimination"), (145, "knock"))
        self.cfg.pre_sec, self.cfg.post_sec = 15.0, 8.0
        self.manual(self.worker(), fights, self.record(1, 60))
        self.cfg.pre_sec, self.cfg.post_sec = 5.0, 3.0
        self.manual(self.worker(), fights, self.record(1, 60), force=True)
        self.assertEqual(self.clips(), {"00m15s_knock": 9, "00m57s_wipe": 9, "01m38s_elim": 12, "02m20s_knock": 12})
        self.assertEqual(self.batches, [(4, "4 clips saved. 4 older copies went to the Recycle Bin.")])

    def test_copy_of_a_fight_goes_also_if_the_scan_was_interrupted_in_it(self) -> None:
        self.cfg.pre_sec = 15.0
        self.manual(self.worker(), FakeDetector((57, "knock")), self.record(1, 40))
        SessionCache(self.out).clear()
        self.cfg.pre_sec = 12.0
        w = self.worker()
        self.auto(w, FakeDetector((57, "knock"), hook=lambda sec: sec == 70 and w.cancel_current_scan()))
        self.assertEqual((self.entry()[0], self.clips()), (18, {"00m42s_knock": 18}))  # it goes on at 54 s
        self.auto(self.worker(), FakeDetector((57, "knock")))
        self.assertEqual(self.clips(), {"00m45s_knock": 15})

    def test_event_times_of_new_clips_are_kept_if_the_scan_is_stopped(self) -> None:
        self.manual(self.worker(), FakeDetector((6, "knock"), (18, "knock")), self.record())
        for again, kind, name in ((True, "squad_wipe", "00m00s_wipe"), (False, "elimination", "00m00s_elim")):
            with self.subTest(again=again):
                if not again:
                    SessionCache(self.out).clear()
                scanned = SessionCache(self.out).get(SID)
                w = self.worker()
                w.clip_saved.connect(lambda *_: w.cancel_current_scan())  # before this part of the recording is done
                self.manual(w, FakeDetector((6, kind), (18, "knock")), self.record(), force=again)
                self.assertEqual(self.clips(), {name: 9, "00m12s_knock": 9})  # the older copy is in the Recycle Bin
                self.assertEqual(self.marks()[name], [(6.0, kind)])
                self.assertEqual(SessionCache(self.out).get(SID), scanned)

    def test_history_that_is_forgotten_during_a_scan_stays_forgotten(self) -> None:
        self.manual(self.worker(), FakeDetector(), self.record(sid=SID2))
        w = self.worker()
        w.clip_saved.connect(lambda *_: SessionCache(self.out).clear())  # the question was open when Auto-Watch began
        self.record()
        self.auto(w, FakeDetector((12, "knock"), hook=lambda sec: sec == 40 and w.cancel_current_scan()))
        self.assertEqual((self.entry()[0], SessionCache(self.out).get(SID2)), (10, None))

    def test_clip_of_the_same_scan_is_never_an_older_copy(self) -> None:
        sess = self.record()
        first = self.older("00m15s_knock")
        w = self.worker()
        older = w._older_clips(SessionCache(self.out), sess, 0, "accurate")
        self.assertIn(first, older)
        window = ClipWindow(15.0, 24.0, [])
        self.assertEqual(w._replace_older_clips(older, [], sess, window, first), [])  # this scan has written it again
        self.assertEqual(w._replace_older_clips(older, [], sess, window, self.older("00m14s_wipe")), [])
        self.assertTrue(first.exists())

    def test_clip_whose_start_steam_deleted_replaces_nothing(self) -> None:
        self.record()
        self.delete(1, 6)  # up to 18 s
        old = [self.older("00m17s_2knocks", 8.0), self.older("00m18s_wipe", 6.0)]
        for _ in range(2):  # the second time there is a clip with this name already
            self.manual(self.worker(), FakeDetector((21, "knock")), parse_session(self.root / "video" / SID), force=True)
            self.assertEqual([clip.exists() for clip in old], [True, True])
        self.assertEqual(self.clips()["00m15s_knock"], 6)

    def test_start_that_steam_deletes_during_the_scan(self) -> None:
        old = self.older("00m18s_2knocks", 6.0)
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
        old = write_clip(real / self.folder.name / f"{self.CLIP}00m15s_2knocks.mp4", 9.0)
        loose = write_clip(real / f"{self.CLIP}00m15s_2knocks.mp4", 9.0)
        _winapi.CreateJunction(str(real), str(self.out))
        self.addCleanup(os.rmdir, self.out)
        self.manual(self.worker(), FakeDetector((21, "knock")), self.record())
        self.assertTrue(old.exists() and loose.exists())
        self.assertEqual(self.batches, [(1, "1 new clip saved.")])


# ---------- 4. to 6. The window ----------
class InDubai(clip_info.datetime):
    def astimezone(self, tz=None):
        return super().astimezone(tz or timezone(timedelta(hours=4)))


def session(sid: str, minutes: float, size_mb: float, folder: Path = Path("gone")) -> SteamSession:
    chunks = range(1, round(minutes * 20) + 1)
    return SteamSession(
        folder=folder, session_id=sid, app_id="1172470", width=1920, height=1080, seg_duration=3.0,
        video_init=Path("init"), video_chunks=[(n, Path(f"v{n}")) for n in chunks], audio_init=None, audio_chunks={},
        kind="clip" if sid.startswith("clip_") else "background", cached_size_bytes=round(size_mb * 1024 * 1024),
    )


class WindowCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        stack = self.enterContext(ExitStack())
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        stack.enter_context(patch.object(gui, "list_steam_accounts", return_value=[]))
        stack.enter_context(patch.object(gui.MainWindow, "_enqueue_thumbs"))
        stack.enter_context(patch.object(gui.QMediaPlayer, "setSource"))
        stack.enter_context(patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True))
        self.toast = stack.enter_context(patch.object(QSystemTrayIcon, "showMessage"))
        self.warning = stack.enter_context(patch.object(QMessageBox, "warning"))
        self.listing = stack.enter_context(patch.object(gui, "discover_sessions_in_path", wraps=discover_sessions_in_path))
        self.rec, self.clips = self.root / "rec", self.root / "clips"
        (self.rec / "video").mkdir(parents=True)
        self.clips.mkdir()

    def window(self, **kwargs) -> gui.MainWindow:
        cfg = AppConfig(recordings_dir=str(self.rec), output_dir=str(self.clips), tray_hint_shown=True)
        win = gui.MainWindow(cfg, start_worker=False, **kwargs)
        self.addCleanup(win.shutdown_for_quit)
        self.addCleanup(win.hide)
        self.listing.reset_mock()
        return win

    def record(self, sid: str, chunks: int = 2) -> Path:
        """A recording that Steam finished an hour ago, or a clip that was saved in Steam."""
        folder = self.rec / ("clips" if sid.startswith("clip_") else "video") / sid
        folder.mkdir(parents=True, exist_ok=True)
        for name in ("init-stream0.m4s", *(f"chunk-stream0-{n:05d}.m4s" for n in range(1, chunks + 1))):
            (folder / name).write_bytes(b"x")
        for path in (*folder.iterdir(), folder):
            os.utime(path, (time.time() - 3600,) * 2)
        return folder

    def history(self, **scanned: dict) -> None:
        (self.clips / ".clipper_state.json").write_text(json.dumps(scanned), encoding="utf-8")

    def active(self, win: gui.MainWindow) -> None:
        win.show()
        win.activateWindow()
        self.assertTrue(QTest.qWaitForWindowActive(win, 60_000))

    def click_tab(self, win: gui.MainWindow, index: int) -> None:
        bar = win.tabs.tabBar()
        QTest.mouseClick(bar, LEFT, pos=bar.tabRect(index).center())
        self.assertEqual(win.tabs.currentIndex(), index)

    def tray_action(self, win: gui.MainWindow, text: str):
        return next(action for action in win.tray.contextMenu().actions() if action.text() == text)

    def use_real_font(self) -> None:
        """Hidden windows have no fonts, so texts would have the wrong width."""
        for name in ("segoeui.ttf", "seguisb.ttf", "segoeuib.ttf"):
            font = QFontDatabase.addApplicationFont(str(Path(os.environ["WINDIR"]) / "Fonts" / name))
            self.assertGreaterEqual(font, 0)
            self.addCleanup(QFontDatabase.removeApplicationFont, font)
        self.addCleanup(self.app.setStyleSheet, "")


class SessionsTabTests(WindowCase):
    A, B, C = "bg_1172470_20261221_220611", "fg_1172470_20261221_010328", "clip_1172470_20261220_221725"
    D, E = "bg_1172470_20261219_190000", "bg_1172470_20261218_190000"

    def rows(self, win: gui.MainWindow) -> list[list[str]]:
        table = win.session_table
        return [[table.item(row, col).text() for col in range(5)] for row in range(table.rowCount())]

    def test_table_says_everything_in_plain_words_and_local_time(self) -> None:
        found = [session(self.A, 120, 7.8 * 1024), session(self.B, 45, 1023), session(self.C, 0.75, 12.4),
                 session(self.D, 59.6, 1024), session(self.E, 86, 58)]
        self.history(**{self.B: {"last_chunk_num": 3, "clip_count": 2}, self.C: {"last_chunk_num": 15, "clip_count": 12},
                        self.D: {"last_chunk_num": 1192, "clip_count": 1}, self.E: {"last_chunk_num": 1720}})
        self.listing.side_effect = lambda _path: found
        with patch.object(clip_info, "datetime", InDubai):
            win = self.window()
        table = win.session_table
        self.assertEqual([table.horizontalHeaderItem(col).text() for col in range(6)],
                         ["Session", "Type", "Length", "Size", "Status", "Notes"])
        self.assertEqual(self.rows(win), [
            ["22 Dec, 02:06", "Background", "2 h 0 min", "7.8 GB", "Not scanned"],
            ["21 Dec, 05:03", "Manual", "45 min", "1023 MB", "Partly scanned"],
            ["21 Dec, 02:17", "Saved Clip", "45 s", "12 MB", "Scanned, 12 clips"],
            ["19 Dec, 23:00", "Background", "1 h 0 min", "1.0 GB", "Scanned, 1 clip"],
            ["18 Dec, 23:00", "Background", "1 h 26 min", "58 MB", "Scanned, no clips"],
        ])
        self.assertEqual([table.item(row, col).toolTip() for row, col in ((0, 0), (1, 3), (2, 4), (0, 5))],
                         [self.A, self.B, self.C, self.A])

        colors = [table.item(row, 4).foreground().color() for row in range(3)]
        self.assertEqual(colors, [QColor("#94a3b8"), QColor("#f59e0b"), QColor("#22c55e")])
        self.addCleanup(self.app.setStyleSheet, "")
        win.btn_theme.click()
        colors = [table.item(row, 4).foreground().color() for row in range(3)]
        self.assertEqual(colors, [QColor("#64748b"), QColor("#a16207"), QColor("#15803d")])

    def test_opening_the_tab_lists_the_folder_once_and_keeps_the_ticks(self) -> None:
        self.record(self.A)
        win = self.window()
        win.show()
        win.session_table.item(0, 0).setCheckState(Qt.CheckState.Checked)
        self.record(self.B)
        self.click_tab(win, 1)
        self.listing.assert_called_once()
        self.assertEqual(win.session_table.rowCount(), 2)
        self.assertEqual([sess.session_id for sess in win._selected_sessions()], [self.A])

        for hidden in (False, True):
            self.click_tab(win, 0)
            for where in ("from the Clips tab", "with the tab open already"):
                with self.subTest(where, hidden=hidden):
                    win.setHidden(hidden)
                    self.listing.reset_mock()
                    self.tray_action(win, "Open Sessions").trigger()
                    self.listing.assert_called_once()
                    self.assertEqual((win.isVisible(), win.tabs.currentIndex()), (True, 1))

    def test_window_from_the_tray_shows_what_was_recorded_in_the_meantime(self) -> None:
        self.record(self.A)
        win = self.window()
        win.show()
        self.click_tab(win, 1)
        win.close()
        self.assertFalse(win.isVisible())
        self.record(self.B)
        self.tray_action(win, "Open Apex Clipper").trigger()
        self.assertEqual(win.session_table.rowCount(), 2)

    def test_table_has_the_keys_when_the_tab_opens(self) -> None:
        self.record(self.A)
        win = self.window()
        self.active(win)
        self.click_tab(win, 1)
        self.assertIs(self.app.focusWidget(), win.session_table)
        for key in (Qt.Key.Key_Down, Qt.Key.Key_Space):
            QTest.keyClick(win.session_table, key)
        self.assertEqual(win.btn_scan_selected.text(), "Scan Selected (1)")
        bar = win.tabs.tabBar()
        win.tabs.setCurrentIndex(0)
        bar.setFocus()
        for index in (1, 2):  # with the arrow keys through the tabs
            QTest.keyClick(bar, Qt.Key.Key_Right)
            self.assertEqual((win.tabs.currentIndex(), self.app.focusWidget()), (index, bar))

    def test_table_has_the_keys_when_the_tray_opens_the_tab_for_the_first_time(self) -> None:
        self.record(self.A)
        win = self.window(defer_initial_load=True)
        self.tray_action(win, "Open Sessions").trigger()
        self.assertTrue(QTest.qWaitForWindowActive(win, 60_000))
        self.assertIs(self.app.focusWidget(), win.session_table)

    def test_tab_key_leaves_the_table(self) -> None:
        self.record(self.A)
        win = self.window()
        self.active(win)
        self.click_tab(win, 1)
        for key, shift in ((Qt.Key.Key_Tab, Qt.KeyboardModifier.NoModifier), (Qt.Key.Key_Backtab, Qt.KeyboardModifier.ShiftModifier)):
            win.session_table.setFocus()
            QTest.keyClick(win.session_table, key, shift)
            self.assertIsNot(self.app.focusWidget(), win.session_table)

    def test_first_opening_from_the_tray_lists_the_folder_once(self) -> None:
        self.record(self.A)
        win = self.window(defer_initial_load=True)
        self.tray_action(win, "Open Sessions").trigger()
        self.listing.assert_called_once()
        self.assertTrue(win.isVisible())
        self.assertEqual((win.tabs.currentIndex(), win.session_table.rowCount()), (1, 1))

    def test_message_in_place_of_an_empty_table(self) -> None:
        win = self.window()
        win.show()
        self.click_tab(win, 1)
        self.assertFalse(win.session_table.isVisible())
        self.assertIn("No Apex recordings in this folder", win.no_sessions_label.text())
        self.assertIn("Choose Folder", win.no_sessions_label.text())
        self.assertEqual(win.session_feedback.text(), "")  # nothing to click on
        win._session_source_dir = str(self.root / "gone")
        win.refresh_sessions()
        self.assertIn("This folder was not found", win.no_sessions_label.text())
        win._session_source_dir = str(self.rec)
        self.record(self.A)
        win.refresh_sessions()
        self.assertTrue(win.session_table.isVisible())
        self.assertFalse(win.no_sessions_label.isVisible())
        self.assertIn("Click a row", win.session_feedback.text())
        win._session_source_dir = str(self.root / "gone")
        win.refresh_sessions()
        self.assertEqual(win.session_feedback.text(), "")
        win.session_feedback.setText("Moved 1 recording to the Recycle Bin.")
        win.refresh_sessions()
        self.assertEqual(win.session_feedback.text(), "Moved 1 recording to the Recycle Bin.")

    def test_steps_are_only_shown_until_there_are_clips(self) -> None:
        self.record(self.A)
        win = self.window()
        win.show()
        self.click_tab(win, 1)
        self.assertTrue(win.step_bar.isVisible())
        (self.clips / "apex_20261221_220611_00m10s_knock.mp4").write_bytes(b"x")
        win.refresh_clips()
        win.worker.batch_finished.emit(1, ["Knock"], "1 new clip saved.")
        self.assertFalse(win.step_bar.isVisible())
        self.assertFalse(self.window().step_bar.isVisibleTo(None))

    def test_everything_fits_into_the_smallest_window(self) -> None:
        self.use_real_font()
        self.record(self.A)
        (self.clips / "apex_20261221_220611_00m10s_knock.mp4").write_bytes(b"x")
        win = self.window()
        win.setMinimumSize(820, 500)
        win.show()
        self.click_tab(win, 1)
        for style in (gui.DARK_STYLESHEET, gui.LIGHT_STYLESHEET):
            self.app.setStyleSheet(style)
            for sound in ("ok", "game_only", "bad", "unknown"):
                win._sound_state = sound
                win._show_sound_state()
                win.btn_pause.setText("Auto-Watch: OFF")
                win.btn_scan_selected.setText("Scan Selected (12)")
                win.resize(820, 500)
                self.app.processEvents()
                self.assertEqual(win.width(), 820)
                boxes: list[tuple[QWidget, QPoint]] = []
                for box in (*win.findChildren(QPushButton), *win.findChildren(QCheckBox)):
                    if box.isVisible():
                        self.assertGreaterEqual(box.width(), box.sizeHint().width(), box.text())
                        self.assertLessEqual(box.mapTo(win, QPoint(box.width(), 0)).x(), 820, box.text())
                        boxes.append((box, box.mapTo(win, QPoint(0, 0))))
                self.assertGreaterEqual(len(boxes), 14)
                for i, (a, pos_a) in enumerate(boxes):
                    for b, pos_b in boxes[i + 1 :]:
                        apart = pos_a.x() + a.width() <= pos_b.x() or pos_b.x() + b.width() <= pos_a.x() or (
                            pos_a.y() + a.height() <= pos_b.y() or pos_b.y() + b.height() <= pos_a.y())
                        self.assertTrue(apart, (a.text(), b.text()))
                for status in ("Waiting for your next Apex game", "Looking for new clips in 180 s", "Auto-Watch is off",
                               "A game is being recorded.", "Recordings folder not found."):
                    self.assertLessEqual(win.status_label.fontMetrics().horizontalAdvance(status), win.status_label.width(), status)


class DeleteQuestionTests(WindowCase):
    SIDS = [f"bg_1172470_202612{day}_220611" for day in range(10, 17)]

    def ask(self, win: gui.MainWindow, count: int, key: Qt.Key | None = None) -> str:
        """Tick the first recordings, click Delete Selected, press a key in the question, and return its text."""
        for row in range(win.session_table.rowCount()):
            win.session_table.item(row, 0).setCheckState(Qt.CheckState.Checked if row < count else Qt.CheckState.Unchecked)
        texts = []

        def answer() -> None:
            box = self.app.activeModalWidget()
            texts.append(box.text())
            QTest.keyClick(box, key)

        QTimer.singleShot(0, answer)
        win.btn_delete_sessions.click()
        return texts[0]

    def test_question_shows_what_would_be_lost_and_enter_means_no(self) -> None:
        folders = [self.record(sid) for sid in self.SIDS]
        self.history(**{self.SIDS[0]: {"last_chunk_num": 2}, self.SIDS[1]: {"last_chunk_num": 1}})
        found = [session(sid, minutes, 500, folder) for sid, folder, minutes in zip(self.SIDS, folders, (0.1, 0.1, 45, 5, 5, 5, 5))]
        self.listing.side_effect = lambda _path: found
        win = self.window()
        win.show()
        size = lambda _folder: (int(1.5 * 1024**3), 1.0)  # noqa: E731
        with (
            patch.object(gui.MainWindow, "_session_folder_size_and_mtime", side_effect=size),
            patch.object(QFile, "moveToTrash") as trash,
        ):
            text = self.ask(win, 3, Qt.Key.Key_Return)
            day = [recording_label(sid) for sid in self.SIDS]
            self.assertIn(
                "Move 3 recordings to the Recycle Bin?\n\n"
                f"{day[0]}  –  6 s, 1.5 GB\n"
                f"{day[1]}  –  6 s, 1.5 GB  –  NOT SCANNED YET\n"
                f"{day[2]}  –  45 min, 1.5 GB  –  NOT SCANNED YET\n\n"
                "Highlights from recordings that are not scanned yet will be lost.\n\n"
                "Total size: 4.5 GB\n", text)

            text = self.ask(win, 1, Qt.Key.Key_Return)
            self.assertIn("Move 1 recording to the Recycle Bin?", text)
            self.assertNotIn("SCANNED", text)
            self.assertNotIn("lost", text)

            text = self.ask(win, 7, Qt.Key.Key_Return)
            self.assertIn(f"{day[4]}  –  5 min, 1.5 GB  –  NOT SCANNED YET\nand 2 more\n", text)
            self.assertNotIn(day[5], text)
        trash.assert_not_called()

    def test_yes_deletes_and_says_so(self) -> None:
        folder = self.record(self.SIDS[0])
        win = self.window()
        win.show()
        with patch.object(QFile, "moveToTrash", return_value=True) as trash:
            self.ask(win, 1, Qt.Key.Key_Y)
        trash.assert_called_once_with(str(folder))
        self.assertEqual(win.session_feedback.text(), "Moved 1 recording to the Recycle Bin. The clips that Apex Clipper made are kept.")

    def test_question_is_about_the_recording_as_it_is_now(self) -> None:
        self.record(self.SIDS[0])
        self.history(**{self.SIDS[0]: {"last_chunk_num": 2}})
        win = self.window()
        win.show()
        self.record(self.SIDS[0], chunks=40)  # the table still says: 6 s, scanned
        text = self.ask(win, 1, Qt.Key.Key_Return)
        self.assertIn("  –  2 min, 0 MB  –  NOT SCANNED YET\n", text)

    def test_question_says_which_clips_are_kept(self) -> None:
        self.record(self.SIDS[0])
        win = self.window()
        win.show()
        from_steam = "The ticked clips that you saved in Steam are not."
        text = self.ask(win, 1, Qt.Key.Key_Return)
        self.assertTrue(text.endswith("The clips that Apex Clipper made are kept."), text)
        self.record("clip_1172470_20261217_220611")
        win.refresh_sessions()
        text = self.ask(win, 2, Qt.Key.Key_Return)
        self.assertTrue(text.endswith(f"The clips that Apex Clipper made are kept. {from_steam}"), text)

    def test_recording_that_may_still_run_is_named_by_its_local_time(self) -> None:
        folder = self.record(self.SIDS[0])
        os.utime(folder)
        win = self.window()
        win.session_table.item(0, 0).setCheckState(Qt.CheckState.Checked)
        win.btn_delete_sessions.click()
        self.assertIn(recording_label(self.SIDS[0]), self.warning.call_args.args[2])
        self.assertNotIn(self.SIDS[0], self.warning.call_args.args[2])


class ForgetHistoryTests(WindowCase):
    SID = "bg_1172470_20261221_220611"

    def setUp(self) -> None:
        super().setUp()
        self.record(self.SID)
        self.history(**{self.SID: {"last_chunk_num": 2, "clip_count": 3}})

    def forget(self, win: gui.MainWindow, answer=QMessageBox.StandardButton.Yes) -> str:
        with patch.object(QMessageBox, "question", return_value=answer) as question:
            win.btn_clear_cache.click()
        return question.call_args.args[2]

    def test_forgets_and_auto_watch_scans_everything_again(self) -> None:
        win = self.window()
        win.worker._cancelled_auto_chunks[self.SID] = 2  # stopped before
        self.assertEqual(win.btn_clear_cache.text(), "Forget scan history")
        text = self.forget(win, QMessageBox.StandardButton.No)
        self.assertIn("Your clips are kept", text)
        self.assertIn("count as not scanned again", text)
        self.assertIn("If a fight is saved again, its older copy goes to the Recycle Bin", text)
        self.assertIn("Auto-Watch is on, so it scans them all again by itself", text)
        self.assertEqual(win.session_table.item(0, 4).text(), "Scanned, 3 clips")
        self.forget(win)
        self.assertEqual(win.session_table.item(0, 4).text(), "Not scanned")
        self.assertEqual(win.session_feedback.text(), "All recordings count as not scanned now.")
        self.assertEqual(win.worker._cancelled_auto_chunks, {})

    def test_does_not_speak_of_auto_watch_if_it_is_off(self) -> None:
        win = self.window()
        win.btn_pause.click()
        self.assertNotIn("Auto-Watch", self.forget(win))
        self.assertEqual(win.session_table.item(0, 4).text(), "Not scanned")
        self.assertTrue(win.worker.is_paused())

    def test_says_so_if_the_history_cannot_be_changed(self) -> None:
        win = self.window()
        with patch.object(SessionCache, "clear", side_effect=OSError("The disk is write-protected")):
            self.forget(win)
        self.assertIn("The disk is write-protected", self.warning.call_args.args[2])
        self.assertEqual(win.session_table.item(0, 4).text(), "Scanned, 3 clips")
        self.assertNotIn("not scanned", win.session_feedback.text())


class HeaderTests(WindowCase):
    def test_last_result_is_shown_with_its_time(self) -> None:
        win = self.window()
        win.resize(820, 500)
        win.show()
        self.assertFalse(win.last_result_label.isVisible())
        message = "Scan stopped because a new recording started, 3 clips saved. Auto-Watch scans the rest after the game."
        win.worker.batch_finished.emit(3, ["Squad wipe + 2 knocks", "Knock", "Elim", "Assist"], message)
        self.app.processEvents()
        self.assertTrue(win.last_result_label.isVisible())
        self.assertRegex(win.last_result_label.toolTip(), rf"^\d\d:\d\d  {message}$")
        self.assertTrue(win.last_result_label.text().endswith("…"))
        self.assertEqual(win.session_feedback.text(), message)
        self.assertEqual(win.btn_watch_new_clips.text(), "Watch 3 Clips →")  # not "new": it may be a repeated scan
        self.assertEqual(self.toast.call_args.args[1], "3 clips saved (Squad wipe + 2 knocks, Knock, Elim). Click to watch.")

    def test_sessions_tab_says_that_the_scan_is_paused(self) -> None:
        win = self.window()
        win.worker.scanning_changed.emit(True)
        for paused, text in ((True, "Scan paused."), (False, "Scanning...")):
            win.worker.scan_paused_changed.emit(paused)
            self.assertEqual(win.session_feedback.text(), text)
        win.worker.scan_paused_changed.emit(True)
        win.btn_stop_scan.click()
        self.assertEqual(win.session_feedback.text(), "Stopping the scan...")

    def test_button_for_new_clips_goes_away_once_the_clips_page_is_open(self) -> None:
        win = self.window()
        win.show()
        self.click_tab(win, 1)
        win.worker.batch_finished.emit(1, ["Knock"], "1 new clip saved.")
        self.assertTrue(win.btn_watch_new_clips.isVisible())
        self.click_tab(win, 0)
        self.click_tab(win, 1)
        self.assertFalse(win.btn_watch_new_clips.isVisible())

    def test_scan_now_cannot_be_clicked_twice(self) -> None:
        win = self.window()
        win.show()
        with patch.object(win.worker, "request_scan_new") as request:
            QTest.mouseClick(win.btn_scan_now, LEFT)
            QTest.mouseClick(win.btn_scan_now, LEFT)
        request.assert_called_once_with()
        win.worker.batch_finished.emit(0, [], "No new recordings.")
        self.assertTrue(win.btn_scan_now.isEnabled())

    def test_second_click_of_a_double_click_hits_nothing(self) -> None:
        self.use_real_font()
        self.app.setStyleSheet(gui.DARK_STYLESHEET)
        win = self.window()
        win.show()
        for width in (820, 1140):
            win.resize(width, 690)
            self.app.processEvents()
            place = win.btn_scan_now.mapTo(win, win.btn_scan_now.rect().center())
            self.assertIs(win.childAt(place), win.btn_scan_now)
            win.worker.scanning_changed.emit(True)
            self.app.processEvents()
            self.assertNotIsInstance(win.childAt(place), QPushButton)
            win.worker.scanning_changed.emit(False)

    def test_keys_stay_with_the_page_after_a_click_in_the_header(self) -> None:
        (self.clips / "apex_20261221_220611_00m10s_knock.mp4").write_bytes(b"x")
        win = self.window()
        self.active(win)
        win.clip_list.setFocus()
        for button in (win.btn_scan_now, win.btn_pause, win.btn_pause):
            QTest.mouseClick(button, LEFT)
            self.assertIs(self.app.focusWidget(), win.clip_list)
        win.worker.scanning_changed.emit(True)
        for button in (win.btn_pause_scan, win.btn_stop_scan):
            QTest.mouseClick(button, LEFT)
            self.assertIs(self.app.focusWidget(), win.clip_list)
        win.worker.scanning_changed.emit(False)

        win.btn_scan_now.setFocus()
        win.btn_scan_now.click()  # what Space does
        self.assertFalse(win.btn_scan_now.isEnabled())
        self.assertNotIsInstance(self.app.focusWidget(), QPushButton)  # else a second Space would click that one

        self.click_tab(win, 1)
        win.worker.batch_finished.emit(1, ["Knock"], "1 new clip saved.")
        QTest.mouseClick(win.btn_watch_new_clips, LEFT)
        self.assertIs(self.app.focusWidget(), win.clip_list)

    def test_scan_closes_the_clip_that_was_watched_before(self) -> None:
        win = self.window()
        win.show()
        paused = gui.QMediaPlayer.PlaybackState.PausedState
        with (
            patch.object(gui.QMediaPlayer, "source", return_value=QUrl.fromLocalFile("clip.mp4")),
            patch.object(gui.QMediaPlayer, "playbackState", return_value=paused),
            patch.object(win, "_release_player") as release,
        ):
            win.worker.scanning_changed.emit(True)
            release.assert_not_called()  # the player is looking at it
            self.click_tab(win, 1)
            win.worker.scanning_changed.emit(True)
            release.assert_called_once_with()


class ScanNowInTheWindowTests(ScanCase):
    """The real window with the real scanning thread. Only the recording and what is seen in it are made up."""

    def setUp(self) -> None:
        super().setUp()
        self.app = QApplication.instance() or QApplication([])
        self.enterContext(patch.object(gui, "list_steam_accounts", return_value=[]))
        self.enterContext(patch.object(gui.MainWindow, "_enqueue_thumbs"))
        self.enterContext(patch.object(QSystemTrayIcon, "showMessage"))
        self.go_on = threading.Event()
        self.det = FakeDetector((12, "knock"), hook=lambda sec: sec == 40 and self.go_on.wait(60))
        self.enterContext(patch("apex_clipper.detector.ApexDetector", return_value=self.det))
        self.record()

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

    def test_scan_now_from_the_click_to_the_result(self) -> None:
        win = self.window(auto_watch=False)
        result = win.last_result_label
        self.assertEqual(win.status_label.toolTip(), "Auto-Watch is off")
        QTest.mouseClick(win.btn_scan_now, LEFT)
        self.assertFalse(win.btn_scan_now.isEnabled())
        self.wait_for(lambda: self.det.seconds[-1:] == [40] and "%" in win.progress_text.toolTip())
        self.assertFalse(win.btn_scan_now.isVisible())
        self.assertEqual(win.session_feedback.text(), "Scanning...")
        when = recording_label(SID)
        self.assertEqual(win.status_label.toolTip(), f"Scanning {when}")
        self.assertRegex(win.progress_text.toolTip(), rf"^{when}  \d+%$")
        self.go_on.set()
        self.wait_for(lambda: result.isVisible())
        self.assertRegex(result.toolTip(), r"^\d\d:\d\d  1 new clip saved\.$")
        self.assertTrue(win.btn_scan_now.isVisible() and win.btn_scan_now.isEnabled())

        QTest.mouseClick(win.btn_scan_now, LEFT)
        self.wait_for(lambda: f"No new recordings in {self.root}." in result.toolTip())
        self.assertTrue(win.btn_scan_now.isEnabled())
        win.worker.update_config(replace(win.cfg, recordings_dir=str(self.root / "gone")))
        QTest.mouseClick(win.btn_scan_now, LEFT)
        self.wait_for(lambda: "Recordings folder not found." in result.toolTip())
        self.assertEqual(self.entry()[0], 60)

    def test_stop_button_stops_auto_watch_for_good(self) -> None:
        win = self.window(auto_watch=True)
        self.wait_for(lambda: self.det.seconds[-1:] == [40] and win.btn_stop_scan.isVisible())
        QTest.mouseClick(win.btn_stop_scan, LEFT)
        self.go_on.set()
        self.wait_for(lambda: win.last_result_label.isVisible())
        self.assertIn("Scan stopped, 1 clip saved. Auto-Watch leaves the rest alone", win.last_result_label.toolTip())
        seen = len(self.det.seconds)
        for _ in range(3):  # what happens every 10 seconds
            win.worker._wake_event.set()
            self.wait_for(lambda: not win.worker._wake_event.is_set())
            time.sleep(0.2)
            self.app.processEvents()
        self.assertEqual((len(self.det.seconds), win._is_scanning), (seen, False))
        self.assertEqual(win.status_label.toolTip(), "Waiting for your next Apex game")


if __name__ == "__main__":
    unittest.main()
