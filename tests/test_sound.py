"""The sound check with a made-up sound output. The real one is never opened in tests."""
import io
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import wave

os.environ.setdefault("QT_MEDIA_BACKEND", "ffmpeg")

from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from apex_clipper import gui, sound
from apex_clipper.config import AppConfig
from apex_clipper.steam_config import SteamAccount
from tests import real_clock_error, real_play_alarm, real_play_silence, real_screen_is_free

WRONG = 2**32 * 0.01  # 497 days ahead


class FakeWindows:
    """Every sound object of Windows in one: hands out time stamps, and starts from the right time at the shortest period."""

    def __init__(self) -> None:
        self.ahead, self.periods, self.frames = WRONG, [], 480

    def get(self, number: int, *_args) -> "FakeWindows":
        return self

    def call(self, number: int, *args) -> None:
        if number == 18:  # GetSharedModeEnginePeriod
            for ref, value in zip(args[1:], (480, 48, 144, 480)):
                ref._obj.value = value
        elif number == 20:  # InitializeSharedAudioStream
            self.periods.append(args[1].value)
            self.ahead = 0.0 if args[1].value == 144 else self.ahead
        elif number == 5:  # GetNextPacketSize
            args[0]._obj.value = self.frames
        elif number == 3 and len(args) == 5:  # GetBuffer of the recorder
            args[4]._obj.value = int((time.perf_counter() + self.ahead) * 1e7)


class FakeOutput:
    def __init__(self) -> None:
        self.id = "headphones"
        self.in_use = True
        self.error = 0.004
        self.repair_works = True
        self.checks = 0
        self.repairs = 0

    def output_state(self) -> tuple[str, bool]:
        return self.id, self.in_use and bool(self.id)

    def clock_error(self) -> float:
        self.checks += 1
        return self.error if self.id == "headphones" else 0.004

    def play_silence(self) -> None:
        self.repairs += 1
        if self.repair_works:
            self.error = 0.004


def use(test: unittest.TestCase, output: FakeOutput) -> None:
    for name in ("output_state", "clock_error", "play_silence"):
        test.enterContext(patch.object(sound, name, getattr(output, name)))


class SoundWatcherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.output = FakeOutput()
        use(self, self.output)
        self.real_apex_open = sound.apex_is_open
        self.game_open = self.enterContext(patch.object(sound, "apex_is_open", return_value=False))
        self.free = self.enterContext(patch.object(sound, "screen_is_free", return_value=True))
        self.watcher = sound.SoundWatcher(lambda: "")
        self.states: list[str] = []
        self.watcher.checked.connect(lambda state, _time: self.states.append(state))

    def tick(self, now: float, *, playing: bool = False) -> str:
        self.watcher._tick(now, playing)
        return self.states[-1]

    def next_report(self, *, ask: bool = True) -> str:
        """Let the real thread check now, and wait for its result."""
        app = QApplication.instance() or QApplication([])
        known, end = len(self.states), time.monotonic() + 4
        if ask:
            self.watcher.check_now()
        while len(self.states) == known:
            self.assertLess(time.monotonic(), end, f"no report after {self.states}")
            app.processEvents()
            time.sleep(0.01)
        return self.states[-1]

    def test_fault_that_starts_when_a_game_closes_is_repaired_before_the_next_game(self) -> None:
        self.output.in_use = False  # only the game plays sound
        self.assertEqual(self.tick(0), "ok")
        self.assertEqual(self.tick(100, playing=True), "ok")
        checks = self.output.checks
        for now in range(105, 300, 5):
            self.tick(now, playing=True)
        self.assertEqual(self.output.checks, checks)  # the game is left alone after the one look at its start

        self.output.error = WRONG
        self.assertEqual(self.tick(300), "repaired")
        self.assertEqual(self.output.repairs, 1)
        self.output.in_use = True
        self.assertEqual(self.tick(360), "ok")
        self.assertEqual(self.tick(400, playing=True), "ok")

    def test_checks_every_minute_but_only_when_something_used_the_output(self) -> None:
        for now in range(0, 121, 5):
            self.tick(now)
        self.assertEqual(self.output.checks, 3)
        self.output.in_use = False  # used until now, so one more look is due
        for now in range(125, 4000, 5):
            self.tick(now)
        self.assertEqual(self.output.checks, 4)
        self.output.in_use, self.output.error = True, WRONG
        self.assertEqual(self.tick(4000), "repaired")

    def test_checks_at_once_when_a_game_closes_that_steam_does_not_record(self) -> None:
        self.tick(0)
        self.output.in_use, self.output.error = False, WRONG
        self.assertEqual(self.tick(5), "repaired")

    def test_fault_is_reported_even_if_windows_refuses_the_repair(self) -> None:
        self.output.error = WRONG
        with patch.object(sound, "play_silence", side_effect=OSError("a program does not let go of the format")) as repair:
            self.assertEqual([self.tick(now) for now in range(0, 60, 5)], ["bad"] * 12)
        repair.assert_called_once()

    def test_only_one_repair_while_a_program_fills_the_screen_and_more_after_it(self) -> None:
        self.output.error, self.output.repair_works, self.free.return_value = WRONG, False, False
        self.assertEqual([self.tick(now) for now in (0, 5, 70, 140)], ["bad"] * 4)
        self.assertEqual(self.output.repairs, 1)
        self.output.repair_works = self.free.return_value = True
        self.assertEqual(self.tick(145), "repaired")

    def test_repair_that_worked_gives_no_alarm_when_the_look_after_it_fails(self) -> None:
        self.output.error, self.game_open.return_value = WRONG, True
        with patch.object(sound, "clock_error", side_effect=[WRONG, OSError("busy")]), self.assertRaises(OSError):
            self.tick(0)
        self.watcher._report("unknown", 0)  # what the thread makes of it
        self.assertEqual(self.tick(5), "ok")
        self.assertEqual(self.output.repairs, 1)
        self.assertEqual(self.tick(40, playing=True), "bad_now")  # but it is not forgotten that it came too late

    def test_failed_repair_turns_green_only_when_the_headphones_are_plugged_in_again(self) -> None:
        self.output.error, self.output.repair_works = WRONG, False
        self.assertEqual(self.tick(0), "bad")
        for now in range(5, 60, 5):
            self.assertEqual(self.tick(now), "bad")
        self.assertEqual(self.output.repairs, 1)  # tried again only once a minute
        self.tick(60)
        self.assertEqual(self.output.repairs, 2)
        self.watcher.check_now()
        self.tick(62)
        self.assertEqual(self.output.repairs, 3)

        self.output.id = ""  # unplugged, nothing else to play on
        self.assertEqual(self.tick(65), "waiting")
        self.output.id = "monitor"  # Windows switches to another output for a moment
        self.assertEqual(self.tick(70), "waiting")
        self.output.id, self.output.error = "headphones", 0.004
        self.assertEqual(self.tick(75), "ok")
        self.tick(100, playing=True)
        self.watcher.report_silence()  # a quiet start: no reason to doubt headphones that were just plugged in
        self.assertEqual(self.tick(230, playing=True), "ok")

    def test_headphones_in_another_socket_count_as_a_new_output_after_15_seconds(self) -> None:
        self.output.error, self.output.repair_works = WRONG, False
        for start in (0, 100):  # the 15 seconds count anew each time
            self.output.id = "headphones"
            self.assertEqual(self.tick(start), "bad")
            self.output.id = "headphones in another socket"
            self.assertEqual([self.tick(start + sec) for sec in (5, 10, 15)], ["waiting"] * 3)
            self.assertEqual(self.tick(start + 20), "ok")

    def test_still_wrong_after_plugging_in_again_is_bad(self) -> None:
        self.output.error, self.output.repair_works = WRONG, False
        self.tick(0)
        self.output.id = ""
        self.tick(5)
        self.output.id = "headphones"
        self.assertEqual(self.tick(10), "bad")

    def test_wrong_when_a_recording_starts_stays_wrong_until_the_game_is_closed(self) -> None:
        self.tick(0)
        self.output.error = WRONG
        self.assertEqual(self.tick(30, playing=True), "bad_now")
        self.output.error = 0.004
        self.watcher.check_now()
        self.assertEqual(self.tick(35, playing=True), "bad_now")  # Steam does not notice a later change
        self.assertEqual(self.output.repairs, 0)  # never touched during a game
        self.output.error = WRONG
        self.assertEqual(self.tick(60), "repaired")

    def test_look_at_the_start_of_a_recording_is_repeated_until_it_works(self) -> None:
        self.tick(0)
        with patch.object(sound, "clock_error", side_effect=OSError("busy")), self.assertRaises(OSError):
            self.tick(30, playing=True)
        self.watcher._report("unknown", 30)  # what the thread makes of it
        self.output.error = WRONG
        self.assertEqual(self.tick(35, playing=True), "bad_now")

    def test_closing_apex_and_starting_it_again_after_the_alarm_works_without_a_new_alarm(self) -> None:
        self.tick(0)
        self.output.error = WRONG
        self.assertEqual(self.tick(30, playing=True), "bad_now")
        self.assertEqual(self.tick(60), "repaired")  # green, so the player starts Apex right away
        self.assertEqual(self.tick(80, playing=True), "ok")

    def test_repair_while_a_game_is_already_open_comes_too_late_for_it(self) -> None:
        self.output.error, self.game_open.return_value = WRONG, True
        self.assertEqual(self.tick(0), "repaired")
        self.assertEqual(self.tick(40, playing=True), "bad_now")
        self.game_open.return_value = False
        self.assertEqual(self.tick(100), "ok")
        self.assertEqual(self.tick(200, playing=True), "ok")

    def test_repair_while_apex_is_open_covers_slow_launch_and_clears_after_game(self) -> None:
        self.output.error, self.game_open.return_value = WRONG, True
        self.assertEqual(self.tick(0), "repaired")
        self.assertEqual(self.tick(100, playing=True), "bad_now")  # Apex took > 60 s to launch
        self.game_open.return_value = False
        self.assertEqual(self.tick(150), "ok")
        self.assertEqual(self.tick(170, playing=True), "ok")  # still < 180 s after repair, but new clean launch

    def test_repair_while_apex_is_open_clears_when_apex_closes_without_recording(self) -> None:
        self.output.error, self.game_open.return_value = WRONG, True
        self.assertEqual(self.tick(0), "repaired")
        self.game_open.return_value = False
        self.tick(20)  # no new state emitted yet while output is still in use, but _apex_was_open is cleared
        self.assertEqual(self.tick(40, playing=True), "ok")

    def test_quiet_game_is_no_fault_unless_the_time_stamps_are_wrong_too(self) -> None:
        self.tick(0)
        self.tick(10, playing=True)
        self.watcher.report_silence()
        self.assertEqual(self.tick(150, playing=True), "ok")  # for example a muted menu
        checks = self.output.checks
        self.tick(155, playing=True)
        self.assertEqual(self.output.checks, checks)  # one look per report
        self.output.error = WRONG
        self.watcher.report_silence()
        self.assertEqual(self.tick(600, playing=True), "bad_now")

    def test_silence_soon_after_a_repair_means_that_it_came_too_late(self) -> None:
        self.output.error = WRONG  # and Steam does not say that a game is open
        self.assertEqual(self.tick(0), "repaired")
        self.assertEqual(self.tick(40, playing=True), "ok")
        self.watcher.report_silence()
        self.assertEqual(self.tick(200, playing=True), "bad_now")

        self.output.error = WRONG
        self.assertEqual(self.tick(1000), "repaired")
        self.tick(1040, playing=True)
        self.watcher.report_silence()  # a quiet moment much later
        self.assertEqual(self.tick(3000, playing=True), "ok")

    def test_no_output_and_a_new_output(self) -> None:
        self.output.id = ""
        self.assertEqual(self.tick(0), "no_output")
        self.output.id = "headphones"
        self.assertEqual(self.tick(5), "ok")
        self.output.id = "monitor"
        checks = self.output.checks
        self.assertEqual(self.tick(10), "ok")
        self.assertEqual(self.output.checks, checks + 1)
        self.output.id = ""
        self.assertEqual(self.tick(15), "no_output")
        self.output.id = "monitor"  # the same one again
        self.assertEqual(self.tick(20), "ok")
        self.watcher.check_now()
        self.tick(25)
        self.tick(30)
        self.assertEqual(self.output.checks, checks + 3)  # one click, one check

    def test_only_a_time_far_ahead_is_a_fault(self) -> None:
        for error in (0.4, -0.4, 3600.0, -200_000.0):  # slow wireless headphones, programs that act as headphones
            with self.subTest(error=error):
                self.output.error = error
                self.watcher.check_now()
                self.assertEqual(self.tick(0), "ok")
        self.assertEqual(self.output.repairs, 0)

    def test_thread_reports_problems_goes_on_and_stops(self) -> None:
        self.addCleanup(self.watcher.stop)
        with patch.object(sound, "clock_error", side_effect=OSError("busy")):
            self.watcher.start()
            self.assertEqual(self.next_report(ask=False), "unknown")
        self.assertEqual(self.next_report(), "ok")
        with patch.object(sound, "output_state", side_effect=ValueError("a mistake in the app")):
            self.assertEqual(self.next_report(), "unknown")  # never stay green without a check
        self.assertEqual(self.next_report(), "ok")

        self.output.error, self.output.repair_works = WRONG, False
        self.assertEqual(self.next_report(), "bad")
        with patch.object(sound, "clock_error", side_effect=OSError("unplugged in the middle of a check")):
            self.assertEqual(self.next_report(), "bad")
        self.output.id = "monitor"
        self.assertEqual(self.next_report(), "waiting")  # and not green: the headphones are still unplugged
        self.watcher.stop()
        self.assertFalse(self.watcher._thread.is_alive())

    def test_recording_is_recognized_by_its_folder(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())) / "video" / "bg_1172470_20261222_200000"
        folder.mkdir(parents=True)
        self.output.error = WRONG
        for age, state, repairs in ((5, "bad_now", 0), (15, "repaired", 1)):  # Steam writes every 3 seconds
            with self.subTest(age=age):
                os.utime(folder, (time.time() - age,) * 2)
                watcher = sound.SoundWatcher(lambda: str(folder.parents[1]))
                watcher.checked.connect(lambda state, _time: self.states.append(state))
                watcher.start()
                self.addCleanup(watcher.stop)
                self.assertEqual(self.next_report(ask=False), state)
                watcher.stop()
                self.assertEqual(self.output.repairs, repairs)

    def test_alarm_is_a_short_sound_that_can_be_heard(self) -> None:
        with patch.object(sound.winsound, "PlaySound") as play:
            real_play_alarm()
        self.assertTrue(play.call_args.args[1] & sound.winsound.SND_MEMORY)
        with wave.open(io.BytesIO(play.call_args.args[0])) as wav:
            seconds = wav.getnframes() / wav.getframerate()
            samples = memoryview(wav.readframes(wav.getnframes())).cast("h")
        self.assertTrue(0.5 < seconds < 1.5)
        self.assertTrue(8000 < max(samples) < 20000)

    def test_what_the_check_and_the_repair_ask_windows_for(self) -> None:
        windows = FakeWindows()
        with patch.object(sound, "_output"), patch.object(sound, "_open", return_value=windows):
            self.assertAlmostEqual(real_clock_error(), WRONG, delta=60)
            self.assertEqual(windows.periods, [])  # looking alone changes nothing
            real_play_silence()
            self.assertEqual(windows.periods, [144])
            self.assertAlmostEqual(real_clock_error(), 0, delta=60)
            windows.frames = 0
            with self.assertRaises(OSError):  # no time stamps are no proof that all is well
                real_clock_error()

    def test_what_windows_and_steam_say_about_games_in_front(self) -> None:
        for number, free in ((1, False), (2, False), (3, False), (4, False), (5, True), (6, True), (7, True)):
            shell = Mock(SHQueryUserNotificationState=lambda ref: setattr(ref._obj, "value", number) or 0)
            with self.subTest(number=number), patch.object(sound.ctypes, "WinDLL", return_value=shell):
                self.assertEqual(real_screen_is_free(), free)
        with patch.object(sound.winreg, "OpenKey"), patch.object(sound.winreg, "QueryValueEx") as value:
            for app_id in (1172470, 431960, 0):  # Apex, a wallpaper program from Steam that is always open, nothing
                value.return_value = (app_id, 4)
                self.assertEqual(self.real_apex_open(), app_id == 1172470)


class SoundWindowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app = QApplication.instance() or QApplication([])
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.free = self.enterContext(patch.object(gui, "screen_is_free", return_value=True))
        self.alarm_threads: list[threading.Thread] = []
        self.alarm = self.enterContext(patch.object(gui, "play_alarm"))
        self.alarm.side_effect = lambda: self.alarm_threads.append(threading.current_thread())
        self.toast = self.enterContext(patch.object(QSystemTrayIcon, "showMessage"))
        self.enterContext(patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True))
        cfg = AppConfig(recordings_dir=root, output_dir=str(Path(root) / "clips"), tray_hint_shown=True)
        self.win = gui.MainWindow(cfg, start_worker=False)
        self.addCleanup(self.win.shutdown_for_quit)
        self.dialog = self.win.sound_dialog

    def report(self, state: str) -> None:
        self.win.sound.checked.emit(state, "20:01")

    def alarms(self) -> int:
        time.sleep(0.02)  # the alarm plays in its own thread
        return self.alarm.call_count

    def test_button_and_window_show_the_state(self) -> None:
        self.assertEqual((self.win.btn_sound.text(), self.win.btn_sound.objectName()), ("Sound: ?", "WatchToggleOff"))
        self.report("ok")
        self.assertEqual((self.win.btn_sound.text(), self.win.btn_sound.objectName()), ("Sound OK", "WatchToggleOn"))
        self.assertFalse(self.dialog.isVisible())
        self.win.btn_sound.click()
        self.assertTrue(self.dialog.isVisible())
        self.assertEqual(self.dialog.lbl_headline.text(), "Sound OK")
        self.assertEqual(self.dialog.lbl_checked.text(), "Updated: 20:01")
        self.assertTrue(self.dialog.btn_settings.isHidden())
        for state in ("ok", "repaired", "bad", "waiting", "bad_now", "no_output", "unknown"):  # all the watcher reports
            with patch.object(gui, "_repolish") as repolish:
                self.report(state)
            kind, button, headline, text = gui._SOUND_TEXTS[state]
            self.assertEqual((self.win.btn_sound.text(), self.dialog.lbl_headline.text()), (button, headline))
            self.assertEqual(self.dialog.lbl_text.text(), text)
            self.assertEqual(self.win.btn_sound.objectName(), gui._SOUND_BUTTON_STYLES[kind])
            repolish.assert_any_call(self.dialog.lbl_headline)  # or it keeps the old color
        self.assertEqual(self.alarms(), 2)

    def test_window_keeps_the_size_the_player_gave_it(self) -> None:
        self.report("bad")
        self.dialog.resize(700, 500)
        self.report("bad")
        self.assertEqual((self.dialog.width(), self.dialog.height()), (700, 500))

    def test_app_starts_the_check_with_its_folder_and_stops_it(self) -> None:
        with (
            patch.object(gui.WatcherWorker, "start"),
            patch.object(sound.SoundWatcher, "start") as start,
            patch.object(sound.SoundWatcher, "stop") as stop,
        ):
            win = gui.MainWindow(self.win.cfg)
            start.assert_called_once()
            win.cfg = AppConfig(recordings_dir="chosen later")
            self.assertEqual(win.sound._recordings_dir(), "chosen later")
            win.shutdown_for_quit()
            stop.assert_called_once()

    def test_failed_repair_gives_one_alarm_and_the_steps_and_turns_green(self) -> None:
        self.report("bad")
        self.report("bad")
        self.assertEqual(self.alarms(), 1)
        self.assertNotIn(threading.main_thread(), self.alarm_threads)  # the window must not freeze meanwhile
        self.assertEqual(self.toast.call_count, 1)
        self.assertTrue(self.dialog.isVisible())
        self.assertTrue(self.dialog.testAttribute(gui.Qt.WidgetAttribute.WA_ShowWithoutActivating))
        self.assertIn("Unplug your headphones", self.dialog.lbl_text.text())
        self.assertEqual(self.win.btn_sound.objectName(), "DangerBtn")
        self.report("waiting")
        self.assertIn("plug your headphones in again", self.dialog.lbl_headline.text())
        self.report("ok")
        self.assertEqual(self.dialog.lbl_headline.text(), "Sound OK")
        self.assertEqual(self.dialog.lbl_headline.property("steamState"), "ok")
        self.report("bad")  # it can happen again another day
        self.assertEqual(self.alarms(), 2)

    def test_no_window_over_a_game_or_a_film_but_soon_after_it(self) -> None:
        for in_front in ("film", "game"):
            with self.subTest(in_front):
                self.alarm.reset_mock()
                self.report("ok")
                self.free.return_value, self.win.sound.recording = in_front != "film", in_front == "game"
                self.report("bad")
                self.report("unknown")  # one failed check must not cancel the alarm that is still to come
                self.report("bad")
                self.assertEqual(self.alarms(), 0)
                self.assertFalse(self.dialog.isVisible())
                self.free.return_value, self.win.sound.recording = True, False
                self.report("bad")
                self.assertEqual(self.alarms(), 1)
                self.assertTrue(self.dialog.isVisible())

                self.dialog.close()
                self.report("bad_now")
                self.free.return_value, self.win.sound.recording = in_front != "film", in_front == "game"
                self.report("ok")
                self.assertFalse(self.dialog.isVisible())
                self.free.return_value, self.win.sound.recording = True, False

    def test_steps_come_again_when_they_are_needed_again(self) -> None:
        self.report("bad")
        self.dialog.close()
        self.report("unknown")
        self.report("bad")
        self.assertFalse(self.dialog.isVisible())  # the same fault, the player has seen the steps
        self.assertEqual(self.alarms(), 1)
        self.report("bad_now")  # he played all the same, heard the alarm and closed the game
        self.report("bad")
        self.assertTrue(self.dialog.isVisible())
        self.assertEqual(self.alarms(), 3)
        self.dialog.close()
        self.report("waiting")
        self.report("bad")  # plugging in again did not help
        self.assertTrue(self.dialog.isVisible())

    def test_window_appears_although_windows_hid_it_with_the_minimized_app(self) -> None:
        self.win.btn_sound.click()
        with patch.object(self.dialog, "hide") as hide:  # Qt still thinks that the window is open
            self.report("bad")
        hide.assert_called_once()

    def test_during_a_game_only_the_alarm_and_the_good_news_after_it(self) -> None:
        self.report("ok")
        self.report("bad_now")
        self.report("bad_now")
        self.assertEqual(self.alarms(), 1)
        self.assertFalse(self.dialog.isVisible())
        self.assertEqual(self.win.btn_sound.objectName(), "DangerBtn")
        self.assertIn("Close the game", self.toast.call_args.args[1])
        self.report("no_output")  # unplugged for a moment
        self.report("repaired")
        self.assertTrue(self.dialog.isVisible())
        self.assertIn("You can start Apex", self.dialog.lbl_text.text())
        self.assertEqual(self.alarms(), 1)
        self.dialog.close()
        self.report("ok")
        self.assertFalse(self.dialog.isVisible())  # good news only once

    def test_silence_during_a_game_reaches_the_sound_check(self) -> None:
        with patch.object(self.win.sound, "report_silence") as silence:
            self.win.worker.warning_raised.emit("no_sound_now", "No sound for 2 minutes.")
            silence.assert_called_once()
            self.assertEqual(self.toast.call_args.args[1], "No sound for 2 minutes.")
            self.assertEqual(self.win.lbl_notice.text(), "No sound for 2 minutes.")
            self.win.worker.warning_raised.emit("no_sound", "The new clips may be silent.")
            silence.assert_called_once()
        self.assertEqual(self.win.lbl_notice.text(), "The new clips may be silent.")
        self.assertEqual(self.alarms(), 0)

    def test_game_audio_only_is_never_shown_as_ok(self) -> None:
        settings = gui.SteamGameRecordingSettings(audio_option=gui.AUDIO_GAME_ONLY)
        self.enterContext(patch.object(gui, "read_game_recording_settings", return_value=settings))
        self.enterContext(patch.object(gui, "check_steam_write_ready", return_value=(False, "steam_running")))
        account = SteamAccount("1", Path("localconfig.vdf"), Path("gamerecordings"))
        self.enterContext(patch.object(gui, "list_steam_accounts", return_value=[account]))
        for mode in (gui.MODE_BACKGROUND, gui.MODE_MANUAL):
            with self.subTest(mode=mode):
                settings.mode, settings.audio_option = mode, gui.AUDIO_GAME_ONLY
                win = gui.MainWindow(self.win.cfg, start_worker=False, defer_initial_load=True)  # started in the tray
                self.addCleanup(win.shutdown_for_quit)
                for state in ("ok", "bad_now", "ok"):  # alarm in a game, and the player waits for the window
                    win.sound.checked.emit(state, "20:01")
                dialog = win.sound_dialog
                self.assertTrue(dialog.isVisible())
                self.assertEqual((win.btn_sound.text(), win.btn_sound.objectName()), ("Check sound", "WarnBtn"))
                dialog.btn_settings.click()
                self.assertFalse(dialog.isVisible())
                self.assertTrue(win.isVisible())
                self.assertEqual(win.tabs.currentIndex(), 2)
                self.assertTrue(win.cmb_steam_audio.isVisible())

                win.btn_sound.click()
                self.assertEqual(dialog.lbl_headline.text(), "Apex sound may be missing")
                settings.audio_option = 1  # changed in Steam while the window is open
                dialog.btn_check.click()
                self.assertEqual((win.btn_sound.text(), dialog.lbl_headline.text()), ("Sound OK", "Sound OK"))
                self.assertTrue(dialog.btn_settings.isHidden())
                win.hide()

    def test_check_now_button_and_tray_message_lead_to_the_check(self) -> None:
        with patch.object(sound.SoundWatcher, "check_now") as check:
            win = gui.MainWindow(self.win.cfg, start_worker=False)
            self.addCleanup(win.shutdown_for_quit)
            win.sound_dialog.btn_check.click()
            check.assert_called_once()
        self.report("bad_now")
        self.win.tray.messageClicked.emit()
        self.assertTrue(self.dialog.isVisible())
        self.win.hide()


if __name__ == "__main__":
    unittest.main()
