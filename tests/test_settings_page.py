"""The Settings tab: when Save and Apply are lit, what they write, and the look of the app."""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_MEDIA_BACKEND", "ffmpeg")

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QAccessible, QFontDatabase
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractSpinBox, QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QLabel, QLineEdit
from PySide6.QtWidgets import QMessageBox, QPushButton, QStyle, QStyleOptionComboBox, QToolButton, QWidget

from apex_clipper import __version__, gui, steam_config as sc
from apex_clipper.cache import CACHE_FILENAME, SessionCache
from apex_clipper.config import AppConfig, load_config
from apex_clipper.hardware import HardwareProfile
from tests.test_steam_config_and_setup import SAMPLE_LOCALCONFIG_NO_GR, SAMPLE_LOCALCONFIG_WITH_GR

YES, NO = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
SWITCH_ON = ('"1172470"\n\t\t\t{\n\t\t\t\t"enabled"\t\t"0"', '"1172470"\n\t\t\t{\n\t\t\t\t"enabled"\t\t"1"')
APEX_ON = SAMPLE_LOCALCONFIG_WITH_GR.replace(*SWITCH_ON)
STREAM = '\t"GameStream"\n\t{\n\t\t"HardwareVideoEncode"\t\t"%s"\n\t\t"EnableVideoH265"\t\t"%s"\n\t}\n'


def with_stream(text: str, encode: str, h265: str) -> str:
    return text.replace('\t"apps"\n', STREAM % (encode, h265) + '\t"apps"\n')


def change(widget: QWidget):
    """Change a field. Returns what puts the old value back."""
    if isinstance(widget, QLineEdit):
        old = widget.text()
        widget.setText(old + "x")
        return lambda: widget.setText(old)
    if isinstance(widget, QComboBox):
        row = widget.currentIndex()
        widget.setCurrentIndex((row + 1) % widget.count())
        return lambda: widget.setCurrentIndex(row)
    if isinstance(widget, QCheckBox):
        widget.click()
        return widget.click
    widget.stepUp()
    return widget.stepDown


class SteamFileTests(unittest.TestCase):
    """What is written into localconfig.vdf."""

    def test_only_the_changed_value_is_written_and_every_other_byte_stays(self) -> None:
        last = '\t\t"Audio_Mic"\t\t"1"\n'
        for field, value, old, new in (
            ("background_minutes", 240, '"120min"', '"240min"'),
            ("mode", sc.MODE_MANUAL, '"BackgroundRecordMode"\t\t"1"', '"BackgroundRecordMode"\t\t"2"'),
            ("video_max_height", 0, '"VideoMaxHeight"\t\t"1080"', '"VideoMaxHeight"\t\t"0"'),
            ("video_bitrate", "preset_ultra", '"preset_low"', '"preset_ultra"'),  # Apex's own quality, not the one of other games
            ("background_record_path", "", '\t\t"BackgroundRecordPath"\t\t"D:\\\\Recordings"\n', ""),
            ("record_mic", False, last, '\t\t"Audio_Mic"\t\t"0"\n'),
            # Keys that are not in the file yet
            ("audio_option", sc.AUDIO_ALL_SYSTEM, last, last + '\t\t"Recording_Audio_Option"\t\t"1"\n'),
            ("max_fps", 30, last, last + '\t\t"MaxFPS"\t\t"30"\n'),
            ("force_mic_mono", True, last, last + '\t\t"ForceMicMono"\t\t"1"\n'),
            ("mic_agc", False, last, last + '\t\t"AutomaticGainControl"\t\t"0"\n'),
            ("export_codec", sc.EXPORT_CODEC_H264, last, last + '\t\t"ExportCodec"\t\t"1"\n'),
            ("enable_h265", False, "\t}\n}\n", '\t}\n\t"GameStream"\n\t{\n\t\t"EnableVideoH265"\t\t"0"\n\t}\n}\n'),
            ("hardware_encode", False, "\t}\n}\n", '\t}\n\t"GameStream"\n\t{\n\t\t"HardwareVideoEncode"\t\t"0"\n\t}\n}\n'),
        ):
            for eol in ("\n", "\r\n"):
                with self.subTest(field=field, eol=eol):
                    before, old_eol, new_eol = (text.replace("\n", eol) for text in (SAMPLE_LOCALCONFIG_WITH_GR, old, new))
                    self.assertEqual(before.count(old_eol), 1)
                    in_file = sc.read_game_recording_from_text(before)
                    wanted = replace(in_file, **{field: value})
                    self.assertEqual(sc.changed_recording_fields(in_file, wanted), {field})
                    after = sc.apply_game_recording_to_vdf_text(before, wanted, changed_fields={field})
                    self.assertEqual(after, before.replace(old_eol, new_eol))

    def test_apex_box_alone_changes_only_that_value(self) -> None:
        settings = sc.SteamGameRecordingSettings()  # nothing of it may be written
        after = sc.apply_game_recording_to_vdf_text(
            SAMPLE_LOCALCONFIG_WITH_GR, settings, changed_fields=set(), clear_apex_disable=True
        )
        self.assertEqual(after, APEX_ON)
        after = sc.apply_game_recording_to_vdf_text(SAMPLE_LOCALCONFIG_WITH_GR, settings, changed_fields=set())
        self.assertEqual(after, SAMPLE_LOCALCONFIG_WITH_GR)

    def test_new_section_holds_only_what_was_changed(self) -> None:
        in_file = sc.read_game_recording_from_text(SAMPLE_LOCALCONFIG_NO_GR)
        wanted = replace(in_file, mode=sc.MODE_BACKGROUND)
        fields = sc.changed_recording_fields(in_file, wanted)
        after = sc.apply_game_recording_to_vdf_text(SAMPLE_LOCALCONFIG_NO_GR, wanted, changed_fields=fields)
        section = '\t"GameRecording"\n\t{\n\t\t"BackgroundRecordMode"\t\t"1"\n\t}\n'
        self.assertEqual(after, SAMPLE_LOCALCONFIG_NO_GR.removesuffix("}\n") + section + "}\n")

    def test_own_values_of_apex_stay_as_they_are_written_unless_they_are_changed(self) -> None:
        text = APEX_ON.replace('"preset_low"', '"preset_low "\n\t\t\t\t"minutes"\t\t"3 MIN"')
        in_file = sc.read_game_recording_from_text(text)
        self.assertEqual((in_file.video_bitrate, in_file.background_minutes), ("preset_low", 5))
        for field, value, old, new in (
            ("max_fps", 30, '\t\t"Audio_Mic"\t\t"1"\n', '\t\t"Audio_Mic"\t\t"1"\n\t\t"MaxFPS"\t\t"30"\n'),
            ("background_minutes", 90, '"3 MIN"', '"90min"'),
            ("video_bitrate", "preset_ultra", '"preset_low "', '"preset_ultra"'),
        ):
            with self.subTest(field=field):
                after = sc.apply_game_recording_to_vdf_text(text, replace(in_file, **{field: value}), changed_fields={field})
                self.assertEqual(after, text.replace(old, new))

    def test_values_that_the_app_would_not_write_do_not_block_other_changes(self) -> None:
        text = APEX_ON.replace('"D:\\\\Recordings"', '"\\\\\\\\nas\\\\Recordings"').replace('"preset_low"', '"12 Mbit/s"')
        in_file = sc.read_game_recording_from_text(text)
        self.assertEqual((in_file.background_record_path, in_file.video_bitrate), ("\\\\nas\\Recordings", "12 Mbit/s"))
        wanted = replace(in_file, background_minutes=240)
        after = sc.apply_game_recording_to_vdf_text(text, wanted, changed_fields={"background_minutes"})
        self.assertEqual(after, text.replace('"120min"', '"240min"'))
        for field in ("background_record_path", "video_bitrate"):
            with self.subTest(field=field), self.assertRaises(sc.VdfParseError):
                sc.apply_game_recording_to_vdf_text(text, in_file, changed_fields={field})

    def test_h265_counts_only_with_gpu_encoding(self) -> None:
        settings = sc.SteamGameRecordingSettings
        cpu_with_h265_left_on = settings(hardware_encode=False, enable_h265=True)
        cpu, gpu_h264, gpu_h265 = settings(hardware_encode=False, enable_h265=False), settings(enable_h265=False), settings()
        for before, after, fields in (
            (cpu_with_h265_left_on, cpu, set()),  # the page shows H.264 then, and that is no change
            (cpu_with_h265_left_on, gpu_h264, {"hardware_encode", "enable_h265"}),  # or Steam would take H.265
            (cpu_with_h265_left_on, gpu_h265, {"hardware_encode"}),
            (gpu_h265, cpu, {"hardware_encode", "enable_h265"}),
            (gpu_h264, cpu, {"hardware_encode"}),
        ):
            with self.subTest(before=before, after=after):
                self.assertEqual(sc.changed_recording_fields(before, after), fields)
        text = with_stream(APEX_ON, "0", "1")
        wanted = replace(sc.read_game_recording_from_text(text), background_minutes=240)
        after = sc.apply_game_recording_to_vdf_text(text, wanted, changed_fields={"background_minutes"})
        self.assertEqual(after, text.replace('"120min"', '"240min"'))

    def test_edit_that_misses_the_change_or_touches_something_else_is_refused(self) -> None:
        real_plan = sc._plan_section_splices
        wanted = replace(sc.read_game_recording_from_text(APEX_ON), background_minutes=240)
        for what, keys in (
            ("missed", []),
            ("other value too", [("BackgroundMaxKeep", "240min"), ("Audio_Mic", "0")]),
        ):
            def plan(text, eol, name, node, _keys):
                return real_plan(text, eol, name, node, keys if name == "GameRecording" else [])

            with self.subTest(what), patch.object(sc, "_plan_section_splices", plan), self.assertRaises(sc.VdfParseError):
                sc.apply_game_recording_to_vdf_text(APEX_ON, wanted, changed_fields={"background_minutes"})
        with patch.object(sc, "_plan_section_splices", lambda *args: ([], "")), self.assertRaises(sc.VdfParseError):
            in_file = sc.read_game_recording_from_text(SAMPLE_LOCALCONFIG_WITH_GR)
            verify = sc.read_game_recording_from_text
            with patch.object(sc, "read_game_recording_from_text", side_effect=[in_file, verify(APEX_ON)]):
                sc.apply_game_recording_to_vdf_text(SAMPLE_LOCALCONFIG_WITH_GR, in_file, changed_fields=set())


class SettingsPageCase(unittest.TestCase):
    """A window with temporary folders, made-up hardware, and Steam closed. Messages are answered with No."""

    def setUp(self) -> None:
        self.app = QApplication.instance() or QApplication([])
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        self.enterContext(patch.dict(os.environ, {"APPDATA": str(self.root / "appdata")}))
        self.steam_runs = self.enterContext(patch.object(sc, "is_steam_running", return_value=False))
        self.enterContext(patch.object(gui, "is_steam_running", self.steam_runs))
        self.accounts: list[sc.SteamAccount] = []
        self.enterContext(patch.object(gui, "list_steam_accounts", side_effect=lambda: list(self.accounts)))
        self.enterContext(patch.object(gui, "detect_hardware", return_value=HardwareProfile()))
        self.enterContext(patch.object(gui, "detect_video_devices", return_value=[("auto", "Auto"), ("cpu", "CPU")]))
        self.windows_start = self.enterContext(patch.object(gui, "is_autostart_enabled", return_value=False))
        self.set_windows_start = self.enterContext(patch.object(gui, "set_autostart_enabled"))
        self.question = self.enterContext(patch.object(QMessageBox, "question", return_value=NO))
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))
        self.recordings = self.root / "Recordings"
        for name in ("video", "timelines", "clips"):
            (self.recordings / name).mkdir(parents=True)
        self.clips = self.root / "clips"

    def add_account(
        self, text: str = APEX_ON, number: str = "10000001", *, active: bool = True, records_to: Path | None = None
    ) -> Path:
        """Steam's file of an account. Steam records into the folder that the app watches, if nothing else is said."""
        folder = self.root / "Steam" / number
        folder.mkdir(parents=True)
        file = folder / "localconfig.vdf"
        file.write_bytes(text.replace("D:\\\\Recordings", str(records_to or self.recordings).replace("\\", "\\\\")).encode())
        self.accounts.append(sc.SteamAccount(number, file, folder / "gamerecordings", account_name=f"player{number[-1]}", is_active=active))
        return file

    def window(self, *, tab: int = 2, **settings) -> gui.MainWindow:
        cfg = AppConfig(**{"recordings_dir": str(self.recordings), "output_dir": str(self.clips), "tray_hint_shown": True} | settings)
        win = gui.MainWindow(cfg, start_worker=False)
        self.addCleanup(win.shutdown_for_quit)
        self.addCleanup(win.hide)
        win.show()
        win.tabs.setCurrentIndex(tab)
        return win

    def add_clip(self) -> None:
        clip = self.clips / "2026-12-21_22-06-11" / "apex_20261221_220611_00m30s_knock.mp4"
        clip.parent.mkdir(parents=True)
        clip.write_bytes(b"x")
        self.enterContext(patch.object(gui.MainWindow, "_enqueue_thumbs"))

    def status(self, win: gui.MainWindow) -> tuple[str, bool]:
        return win.settings_status.text(), bool(win.settings_status.property("warn"))


class SaveButtonTests(SettingsPageCase):
    def test_lit_only_while_a_field_differs_from_what_is_saved(self) -> None:
        win = self.window(pre_sec=15.5)
        self.assertEqual(win.sp_pre.value(), 16)
        self.assertFalse(win.btn_save_settings.isEnabled())
        for name in (
            "ed_rec_dir", "ed_out_dir", "sp_pre", "sp_post", "sp_merge", "sp_idle", "sp_fps", "cmb_speed", "cmb_device",
            "cmb_workers", "cb_autostart", "cb_notify", "cb_min_tray", "cb_allow_hw_detect",
        ):
            with self.subTest(name):
                back = change(getattr(win, name))
                self.assertTrue(win.btn_save_settings.isEnabled())
                back()
                self.assertFalse(win.btn_save_settings.isEnabled())
        QTest.keyClicks(win.ed_out_dir, " ")  # a space at the end is no other folder
        self.assertFalse(win.btn_save_settings.isEnabled())

    def test_off_again_after_saving_and_the_page_shows_what_was_saved(self) -> None:
        win = self.window()
        win.sp_pre.stepUp()
        win.sp_fps.stepUp()
        QTest.mouseClick(win.btn_save_settings, Qt.MouseButton.LeftButton)
        self.assertFalse(win.btn_save_settings.isEnabled())
        self.assertEqual(self.status(win), ("App settings saved.", False))
        saved = load_config()
        self.assertEqual((saved.pre_sec, saved.fps, saved.post_sec), (16.0, 1.5, 8.0))
        self.assertIs(win.worker._cfg, win.cfg)  # Auto-Watch works with it too
        win.sp_pre.stepDown()
        self.assertTrue(win.btn_save_settings.isEnabled())  # 15 was right before, now 16 is saved
        self.assertEqual(win.settings_status.text(), "")

        win.ed_out_dir.clear()
        win.btn_save_settings.click()
        self.assertEqual(win.ed_out_dir.text(), str(self.recordings / "auto_clips"))
        self.assertEqual(load_config().output_dir, win.ed_out_dir.text())

    def test_taking_the_hardware_permission_back_is_saved_at_once(self) -> None:
        win = self.window(allow_hardware_detection=True, decode_device="d3d11va:0")
        self.assertFalse(win.btn_save_settings.isEnabled())
        win.cb_allow_hw_detect.click()
        self.assertFalse(win.btn_save_settings.isEnabled())
        saved = load_config()
        self.assertEqual((saved.allow_hardware_detection, saved.decode_device), (False, "auto"))
        win.cb_allow_hw_detect.click()
        self.assertTrue(win.btn_save_settings.isEnabled())

    def test_start_with_windows_is_written_only_if_the_player_changed_the_box(self) -> None:
        self.windows_start.return_value = True
        win = self.window()
        self.assertTrue(win.cb_autostart.isChecked())
        win.sp_pre.stepUp()
        win.btn_save_settings.click()
        self.question.return_value = YES
        win.btn_reset_defaults.click()
        self.assertEqual(self.question.call_args.args[-1], NO)  # so that a second press of the space bar does no harm
        self.assertEqual(win.sp_pre.value(), 15)
        self.assertEqual(load_config().pre_sec, 15.0)
        self.assertTrue(win.cb_autostart.isChecked())
        self.set_windows_start.assert_not_called()

        win.cb_autostart.click()
        win.btn_save_settings.click()
        self.set_windows_start.assert_called_once_with(False)
        win.sp_pre.stepUp()
        win.btn_save_settings.click()
        self.set_windows_start.assert_called_once()

        self.set_windows_start.side_effect = OSError("blocked")
        win.cb_autostart.click()
        self.windows_start.return_value = False
        win.btn_save_settings.click()
        self.assertFalse(win.cb_autostart.isChecked())
        self.assertFalse(win.btn_save_settings.isEnabled())
        self.assertEqual(self.status(win), ("App settings saved, but not the start with Windows.", True))

    def test_reset_tells_that_it_switches_notifications_on(self) -> None:
        win = self.window(notify_on_clips=False)
        self.question.return_value = YES
        win.btn_reset_defaults.click()
        self.assertTrue(load_config().notify_on_clips)
        for text in (self.question.call_args.args[2], win.btn_reset_defaults.toolTip()):
            self.assertIn("notification", text)


class FolderTests(SettingsPageCase):
    def save_with(self, win: gui.MainWindow, folder: Path | str) -> str:
        win.ed_rec_dir.setText(str(folder))
        win.btn_save_settings.click()
        return win.cfg.recordings_dir

    def test_wrong_recordings_folder_is_not_saved(self) -> None:
        win = self.window()
        win.sp_pre.stepUp()
        for folder, reason in ((self.root / "missing", "does not exist"), ("//server/share", "not supported")):
            with self.subTest(folder=folder):
                self.warning.reset_mock()
                self.assertEqual(self.save_with(win, folder), str(self.recordings))
                self.assertIn(reason, self.warning.call_args.args[2])
                self.assertIn("Nothing was saved", self.warning.call_args.args[2])
                self.assertEqual(win.cfg.pre_sec, 15.0)
                self.assertEqual(win.settings_status.text(), "")
                self.assertTrue(win.btn_save_settings.isEnabled())
        self.assertFalse((self.root / "appdata" / "ApexClipper" / "config.json").exists())
        self.question.assert_not_called()

    def test_main_folder_is_offered_instead_of_a_folder_inside_it(self) -> None:
        other = self.root / "Other"
        for name in ("video", "timelines"):
            (other / name).mkdir(parents=True)
        win = self.window()
        self.assertEqual(self.save_with(win, other / "video"), str(self.recordings))  # answered with No
        self.assertIn(str(other), self.question.call_args.args[2])
        self.question.return_value = YES
        self.assertEqual(self.save_with(win, other / "video"), str(other))
        self.assertEqual(win.ed_rec_dir.text(), str(other))
        self.assertEqual(win.ed_session_dir.text(), str(other))
        self.assertFalse(win.btn_save_settings.isEnabled())

    def test_folder_that_does_not_look_right_is_used_only_after_a_question(self) -> None:
        empty = self.root / "Empty"
        empty.mkdir()
        win = self.window()
        self.assertEqual(self.save_with(win, empty), str(self.recordings))
        self.question.return_value = YES
        self.assertEqual(self.save_with(win, empty), str(empty))
        self.assertEqual(self.question.call_count, 2)
        self.assertEqual(self.save_with(win, self.recordings), str(self.recordings))  # a good one needs no question
        self.assertEqual(self.question.call_count, 2)

    def test_other_settings_can_be_saved_while_the_drive_is_unplugged(self) -> None:
        win = self.window(recordings_dir=str(self.root / "unplugged"))
        win.sp_pre.stepUp()
        win.btn_save_settings.click()
        self.assertEqual(load_config().pre_sec, 16.0)
        self.warning.assert_not_called()
        self.question.assert_not_called()

    def test_setup_guide_does_not_ask_twice(self) -> None:
        empty = self.root / "Empty"
        empty.mkdir()
        win = self.window()

        def accept(dialog: gui.FirstRunSetupDialog) -> QDialog.DialogCode:
            dialog.ed_folder.setText(str(empty))
            self.assertIn("does not look like", dialog.val_headline.text())  # the player sees it there
            return QDialog.DialogCode.Accepted

        with patch.object(gui.FirstRunSetupDialog, "exec", accept):
            win.btn_run_setup.click()
        self.question.assert_not_called()
        self.assertEqual(load_config().recordings_dir, str(empty))
        self.assertEqual(self.status(win), ("Updated from Setup Guide.", False))

    def test_choosing_the_same_folder_again_is_no_change(self) -> None:
        self.add_account()
        win = self.window()
        with patch.object(QFileDialog, "getExistingDirectory", return_value=self.recordings.as_posix()):  # as Qt writes it
            for field in (win.ed_rec_dir, win.ed_steam_rec_dir):
                browse = next(b for b in field.parent().findChildren(QPushButton) if b.text() == "Browse...")
                browse.click()
                self.assertEqual(field.text(), str(self.recordings))
        self.assertFalse(win.btn_save_settings.isEnabled())
        self.assertFalse(win.btn_steam_apply.isEnabled())

    def test_new_clips_folder_takes_the_scan_history_with_it(self) -> None:
        self.clips.mkdir()
        (self.clips / CACHE_FILENAME).write_text(json.dumps({"bg_1172470_20261221_220611": 48}), encoding="utf-8")
        win = self.window()
        new = self.root / "new" / "clips"
        win.ed_out_dir.setText(str(new))
        win.btn_save_settings.click()
        self.assertEqual(load_config().output_dir, str(new))
        self.assertEqual(SessionCache(new).last_chunk("bg_1172470_20261221_220611"), 48)

        with patch.object(SessionCache, "take_over") as take_over:
            win.sp_pre.stepUp()
            win.btn_save_settings.click()
        take_over.assert_not_called()

    def test_clips_folder_is_not_changed_while_a_scan_saves_into_it(self) -> None:
        win = self.window()
        new = self.root / "new"
        for seconds, (owner, flag) in enumerate(((win, "_scan_pending"), (win, "_is_scanning"), (win.worker, "_scanning")), 20):
            with self.subTest(flag), patch.object(owner, flag, True):
                self.warning.reset_mock()
                win.sp_pre.setValue(seconds)
                win.ed_out_dir.setText(str(new))
                win.btn_save_settings.click()
                self.assertIn("A scan is running", self.warning.call_args.args[2])
                self.assertNotEqual(win.cfg.pre_sec, seconds)
                self.assertFalse(new.exists())
                win.ed_out_dir.setText(str(self.clips) + "\\")  # the old folder again, and that is no change
                win.btn_save_settings.click()
                self.assertEqual(load_config().pre_sec, seconds)
                self.warning.assert_called_once()
        win.ed_out_dir.setText(str(new))
        win.btn_save_settings.click()
        self.assertEqual(load_config().output_dir, str(new))

    def test_save_tells_where_the_clips_are_that_the_app_no_longer_shows(self) -> None:
        self.add_clip()
        win = self.window()
        for folder, clips_after, text in (
            (self.clips.as_posix().upper(), 1, "App settings saved."),  # the same folder
            (str(self.root / "new"), 0, f"App settings saved. The clips that you already have stay in {self.clips.as_posix().upper()}."),
            (str(self.root / "third"), 0, "App settings saved."),
        ):
            with self.subTest(folder=folder):
                win.ed_out_dir.setText(folder)
                win.btn_save_settings.click()
                self.assertEqual((win.clip_list.count(), self.status(win)), (clips_after, (text, False)))

    def test_save_does_not_say_that_clips_stay_where_they_no_longer_are(self) -> None:
        self.add_clip()
        win = self.window()
        new = self.root / "moved by the player"
        self.clips.rename(new)
        win.ed_out_dir.setText(str(new))
        win.btn_save_settings.click()
        self.assertEqual((win.clip_list.count(), self.status(win)), (1, ("App settings saved.", False)))

    def test_clips_folder_that_cannot_be_written_is_not_saved(self) -> None:
        (self.root / "file").write_bytes(b"x")
        win = self.window()
        for folder, reason in ((str(self.root / "file" / "clips"), "cannot save anything"), ("//server/share", "not supported")):
            with self.subTest(folder=folder):
                self.warning.reset_mock()
                win.ed_out_dir.setText(folder)
                win.btn_save_settings.click()
                self.assertIn(reason, self.warning.call_args.args[2])
                self.assertIn("Nothing was saved", self.warning.call_args.args[2])
                self.assertEqual(win.cfg.output_dir, str(self.clips))
                self.assertTrue(win.btn_save_settings.isEnabled())
        self.assertFalse((self.root / "appdata" / "ApexClipper" / "config.json").exists())


class SteamSettingsTests(SettingsPageCase):
    def test_apply_is_lit_only_while_something_differs_from_steams_file(self) -> None:
        self.add_account()
        win = self.window()
        self.assertFalse(win.btn_steam_apply.isEnabled())
        for name in (
            "cmb_steam_mode", "sp_steam_minutes", "cmb_steam_audio", "cmb_steam_quality", "cmb_steam_height", "cmb_steam_fps",
            "cb_steam_hw_encode", "cmb_steam_codec", "cb_steam_mic", "cb_steam_mic_mono", "cb_steam_mic_agc",
            "ed_steam_rec_dir",
        ):
            with self.subTest(name):
                back = change(getattr(win, name))
                self.assertTrue(win.btn_steam_apply.isEnabled())
                self.assertTrue(win._steam_form_dirty)
                back()
                self.assertFalse(win.btn_steam_apply.isEnabled())
                self.assertFalse(win._steam_form_dirty)
        win.sp_steam_minutes.stepUp()
        for running, lit in ((True, False), (False, True)):
            self.steam_runs.return_value = running
            win._poll_steam_live_status()
            self.assertEqual(win.btn_steam_apply.isEnabled(), lit)
        self.assertFalse(win.btn_save_settings.isEnabled())

    def test_nothing_is_lit_after_loading_whatever_the_file_says(self) -> None:
        for text in (
            APEX_ON,
            SAMPLE_LOCALCONFIG_NO_GR,
            with_stream(APEX_ON, "0", "1"),
            APEX_ON.replace("120min", "2min").replace('"1080"', '"900"').replace("preset_low", "custom_rate"),
            APEX_ON.replace('"Audio_Mic"', '"MaxFPS"\t\t"120"\n\t\t"Recording_Audio_Option"\t\t"7"\n\t\t"Audio_Mic"'),
        ):
            with self.subTest(text=text):
                self.accounts.clear()
                self.add_account(text, str(10000001 + self._subtest_number()))
                win = self.window()
                self.assertEqual(win._last_steam_gate_state, "ready")
                self.assertEqual(win._steam_changes(), set())
                self.assertFalse(win.btn_steam_apply.isEnabled())

    def _subtest_number(self) -> int:
        self._number = getattr(self, "_number", 0) + 1
        return self._number

    def test_apply_writes_only_what_the_player_changed(self) -> None:
        text = with_stream(APEX_ON, "0", "1").replace("\n", "\r\n")
        file = self.add_account(text, records_to=self.root / "unplugged")
        before = file.read_bytes()
        win = self.window()
        win.sp_steam_minutes.setValue(240)
        QTest.mouseClick(win.btn_steam_apply, Qt.MouseButton.LeftButton)
        self.assertEqual(file.read_bytes(), before.replace(b'"120min"', b'"240min"'))
        self.assertIn("Saved to Steam config", win.lbl_steam_feedback.text())
        self.assertFalse(win.btn_steam_apply.isEnabled())
        self.question.assert_not_called()  # whether to create the missing folder: it was not changed

    def test_values_that_steam_changed_meanwhile_are_kept(self) -> None:
        file = self.add_account()
        self.steam_runs.return_value = True
        win = self.window()
        win.sp_steam_minutes.setValue(240)
        changed_in_steam = file.read_bytes().replace(b'"1080"', b'"1440"')
        file.write_bytes(changed_in_steam)
        self.steam_runs.return_value = False
        win._poll_steam_live_status()
        self.assertEqual(win.sp_steam_minutes.value(), 240)
        win.btn_steam_apply.click()
        self.assertEqual(file.read_bytes(), changed_in_steam.replace(b'"120min"', b'"240min"'))
        self.assertEqual(win.cmb_steam_height.currentData(), 1440)

    def test_page_follows_steams_file_again_after_a_change_was_taken_back(self) -> None:
        file = self.add_account()
        win = self.window()
        change(win.sp_steam_minutes)()
        file.write_bytes(file.read_bytes().replace(b'"120min"', b'"480min"'))
        win._poll_steam_live_status()
        self.assertEqual(win.sp_steam_minutes.value(), 480)

    def test_page_is_read_again_if_the_file_changed_before_the_change_was_taken_back(self) -> None:
        file = self.add_account()
        win = self.window()
        take_back = change(win.sp_steam_minutes)
        file.write_bytes(file.read_bytes().replace(b'"120min"', b'"480min"'))
        win._poll_steam_live_status()
        self.assertEqual(win.sp_steam_minutes.value(), 135)
        take_back()
        win._poll_steam_live_status()
        self.assertEqual(win.sp_steam_minutes.value(), 480)
        self.assertIn("480 min", win.lbl_steam_status.text())

    def test_apply_is_looked_at_again_when_steams_file_changes(self) -> None:
        file = self.add_account(SAMPLE_LOCALCONFIG_WITH_GR)
        apex_off = file.read_bytes()
        win = self.window()
        for text, lit in ((apex_off.decode().replace(*SWITCH_ON).encode(), False), (apex_off, True)):
            file.write_bytes(text)
            os.utime(file, ns=(0, 1_000_000_000 * (1 + lit)))  # both have the same size
            win._poll_steam_live_status()
            self.assertEqual(win.btn_steam_apply.isEnabled(), lit)

    def test_box_that_records_apex_again(self) -> None:
        file = self.add_account(SAMPLE_LOCALCONFIG_WITH_GR)
        before = file.read_bytes().decode()
        win = self.window()
        box = win.cb_steam_reenable_apex
        self.assertTrue(box.isVisible() and box.isChecked())
        self.assertTrue(win.btn_steam_apply.isEnabled())
        box.click()
        self.assertFalse(win.btn_steam_apply.isEnabled())
        win.tabs.setCurrentIndex(0)
        win.tabs.setCurrentIndex(2)
        self.assertFalse(box.isChecked())  # the player's No is kept
        box.click()
        win.cmb_steam_mode.setCurrentIndex(win.cmb_steam_mode.findData(sc.MODE_OFF))
        self.assertEqual(win._steam_page()[1], False)  # grey now
        win.cmb_steam_mode.setCurrentIndex(win.cmb_steam_mode.findData(sc.MODE_BACKGROUND))
        win.btn_steam_apply.click()
        self.assertEqual(file.read_bytes().decode(), before.replace(*SWITCH_ON))
        self.assertTrue(box.isHidden())
        self.assertFalse(win.btn_steam_apply.isEnabled())

    def test_apex_stays_switched_off_if_the_player_unticks_the_box(self) -> None:
        file = self.add_account(SAMPLE_LOCALCONFIG_WITH_GR)
        before = file.read_bytes()
        win = self.window()
        win.cb_steam_reenable_apex.click()
        win.sp_steam_minutes.setValue(240)
        win.btn_steam_apply.click()
        self.assertEqual(file.read_bytes(), before.replace(b'"120min"', b'"240min"'))

    def test_waiting_h265_belongs_to_one_account(self) -> None:
        self.add_account()
        self.add_account(with_stream(APEX_ON, "1", "0"), "10000002", active=False)
        win = self.window()
        win.cb_steam_hw_encode.click()  # H.265 waits until the GPU is ticked again
        self.question.return_value = YES
        win.cmb_steam_account.setCurrentIndex(1)
        self.assertEqual(win.cmb_steam_codec.currentData(), "h264")
        self.assertFalse(win.btn_steam_apply.isEnabled())

    def test_h265_comes_back_when_gpu_encoding_is_ticked_again(self) -> None:
        self.add_account()
        win = self.window()
        codec = win.cmb_steam_codec
        win.cb_steam_hw_encode.click()
        self.assertEqual((codec.currentData(), codec.isEnabled()), ("h264", False))
        win.cb_steam_hw_encode.click()
        self.assertEqual((codec.currentData(), codec.isEnabled()), ("h265", True))
        codec.setCurrentIndex(codec.findData("h264"))
        win.cb_steam_hw_encode.click()
        win.cb_steam_hw_encode.click()
        self.assertEqual(codec.currentData(), "h264")  # the player's choice

    def test_recommended_values_for_a_new_steam_count_as_changed(self) -> None:
        file = self.add_account(SAMPLE_LOCALCONFIG_NO_GR)
        win = self.window(allow_hardware_detection=True)
        self.assertTrue(win.btn_steam_apply.isEnabled())
        self.assertFalse(win._steam_form_dirty)
        win.sp_pre.stepUp()
        win.btn_save_settings.click()
        self.assertEqual(self.status(win), ("App settings saved.", False))  # the player changed nothing of Steam
        self.assertFalse([label.text() for label in win.steam_card.findChildren(QLabel) if "that you changed" in label.text()])
        shown = win._steam_page()[0]
        win.btn_steam_apply.click()
        self.assertEqual(replace(sc.read_game_recording_settings(file), has_section=False), shown)
        self.assertFalse(win.btn_steam_apply.isEnabled())
        self.assertIn("Recording Mode is Off, so your games are not recorded", win.lbl_steam_feedback.text())
        win.cmb_steam_mode.setCurrentIndex(win.cmb_steam_mode.findData(sc.MODE_BACKGROUND))
        win.btn_steam_apply.click()
        self.assertIn("Saved to Steam config", win.lbl_steam_feedback.text())
        self.assertNotIn("Off", win.lbl_steam_feedback.text())

    def test_recommend_button_says_whether_there_is_something_to_apply(self) -> None:
        self.add_account()
        win = self.window()
        self.question.return_value = YES  # allows the hardware check, and that is saved at once
        win.btn_steam_recommend.click()
        self.assertTrue(load_config().allow_hardware_detection)
        self.assertFalse(win.btn_save_settings.isEnabled())
        self.assertIn("click Apply", win.lbl_steam_feedback.text())
        self.assertTrue(win.btn_steam_apply.isEnabled())
        win.btn_steam_apply.click()
        win.btn_steam_recommend.click()
        self.assertIn("already set like this", win.lbl_steam_feedback.text())
        self.assertFalse(win.btn_steam_apply.isEnabled())

    def test_save_reminds_of_steam_changes_that_are_not_applied(self) -> None:
        self.add_account()
        self.steam_runs.return_value = True
        win = self.window()
        win.sp_steam_minutes.stepUp()
        win.sp_pre.stepUp()
        win.btn_save_settings.click()
        text, warn = self.status(win)
        self.assertTrue(warn)
        self.assertIn("not applied yet. Close Steam first", text)
        self.assertTrue(win._steam_form_dirty)
        win.sp_steam_minutes.stepUp()
        self.assertEqual(win.settings_status.text(), "")

        self.steam_runs.return_value = False
        win._poll_steam_live_status()
        win.sp_pre.stepUp()
        win.btn_save_settings.click()
        text, warn = self.status(win)
        self.assertTrue(warn)
        self.assertIn("not applied yet. Click 'Apply", text)
        win.btn_steam_apply.click()
        self.assertEqual(win.settings_status.text(), "")
        win.sp_pre.stepUp()
        win.btn_save_settings.click()
        self.assertEqual(self.status(win), ("App settings saved.", False))

        for state, advice in (("file_busy", " Close Steam first, then click 'Apply to Steam Config'."), ("read_only", "")):
            with self.subTest(state), patch.object(gui, "check_steam_write_ready", return_value=(False, state)):
                win.sp_steam_minutes.stepUp()
                win.sp_pre.stepUp()
                win.btn_save_settings.click()
                self.assertFalse(win.btn_steam_apply.isEnabled())
                self.assertEqual(self.status(win), ("App settings saved. Your Steam changes are not applied yet." + advice, True))

    def test_waiting_changes_are_thrown_away_only_after_a_question(self) -> None:
        self.add_account()
        self.add_account(number="10000002", active=False)
        win = self.window()
        account, minutes = win.cmb_steam_account, win.sp_steam_minutes
        minutes.setValue(300)
        win.sp_pre.stepUp()
        win.btn_save_settings.click()
        reminder = self.status(win)
        account.setCurrentIndex(1)  # answered with No
        self.assertEqual(self.question.call_args.args[-1], NO)
        self.assertEqual((account.currentIndex(), minutes.value(), self.status(win)), (0, 300, reminder))
        self.question.return_value = YES
        account.setCurrentIndex(1)
        self.assertEqual((account.currentIndex(), minutes.value(), win.settings_status.text()), (1, 120, ""))
        self.assertEqual(self.question.call_count, 2)

        minutes.setValue(240)
        self.question.return_value = NO
        win.sound_dialog.btn_settings.click()  # shows the active account
        self.app.processEvents()
        self.assertEqual((self.question.call_count, account.currentIndex(), minutes.value()), (3, 1, 240))
        minutes.setValue(120)
        account.setCurrentIndex(0)  # nothing is lost now
        self.assertEqual((self.question.call_count, account.currentIndex()), (3, 0))

    def test_waiting_changes_never_go_into_the_file_of_another_account(self) -> None:
        gone = self.add_account()
        other = self.add_account(number="10000002", active=False)
        win = self.window()
        win.sp_steam_minutes.setValue(300)
        del self.accounts[0]  # its file is missing for a moment
        before = gone.read_bytes(), other.read_bytes()
        win.tabs.setCurrentIndex(0)
        win.tabs.setCurrentIndex(2)
        self.assertEqual((win._selected_steam_account().account_id, win.sp_steam_minutes.value()), ("10000002", 120))
        self.assertFalse(win.btn_steam_apply.isEnabled())
        win.btn_steam_apply.click()
        self.assertEqual((gone.read_bytes(), other.read_bytes()), before)

    def test_another_account_in_steam_is_noticed(self) -> None:
        """The app may run for days, and the sound button and the yellow bar must never speak of the wrong account."""
        self.add_account(APEX_ON.replace('"Audio_Mic"', '"Recording_Audio_Option"\t\t"1"\n\t\t"Audio_Mic"'))
        self.add_account(SAMPLE_LOCALCONFIG_NO_GR, "10000002", active=False)  # does not record
        self.add_account(number="10000003", active=False)  # records game audio only
        win = self.window(tab=0)
        win._on_sound_checked("ok", "12:00:00")
        look = lambda: (win.btn_sound.text(), win.steam_banner.isVisible())  # noqa: E731
        self.assertEqual(look(), ("Sound OK", False))
        for number, seen in ((2, ("Check sound", False)), (1, ("Sound OK", True))):
            self.accounts.insert(0, self.accounts.pop(number + (number == 1)))  # the active one comes first
            win.close()
            win.restore_window()
            self.app.processEvents()
            self.assertEqual(look(), seen)
        self.assertIn("player2", win.lbl_steam_banner.text())

        win.steam_banner.findChildren(QPushButton)[0].click()  # Configure Steam Recording...
        self.assertEqual((win.tabs.currentIndex(), win._selected_steam_account().account_id), (2, "10000002"))

    def test_watched_folder_is_the_one_in_steams_file_also_if_the_page_shows_an_older_one(self) -> None:
        old, new = self.root / "Old", self.root / "New"
        for number, watched in enumerate((old, new), 10000001):
            with self.subTest(watched=watched.name):
                self.accounts.clear()
                file = self.add_account(number=str(number), records_to=old)
                win = self.window(recordings_dir=str(watched))
                win.sp_steam_minutes.stepUp()
                file.write_bytes(file.read_bytes().replace(b"\\\\Old", b"\\\\New"))  # changed in Steam
                win._poll_steam_live_status()
                win.btn_steam_apply.click()
                self.assertEqual(sc.read_game_recording_settings(file).background_record_path, str(new))
                self.assertEqual(win.cfg.recordings_dir, str(new))

    def test_new_steam_folder_is_created_only_after_a_question(self) -> None:
        file = self.add_account()
        before = file.read_bytes()
        win = self.window()
        new = self.root / "not_there_yet"
        win.ed_steam_rec_dir.setText(str(new))
        win.btn_steam_apply.click()  # answered with No
        self.assertEqual((file.read_bytes(), new.exists()), (before, False))
        self.question.return_value = YES
        win.btn_steam_apply.click()
        self.assertTrue(new.is_dir())
        self.assertEqual(sc.read_game_recording_settings(file).background_record_path, str(new))
        self.assertEqual(win.cfg.recordings_dir, str(new))

    def test_app_does_not_follow_steam_into_a_network_folder(self) -> None:
        file = self.add_account(APEX_ON.replace("D:\\\\Recordings", "\\\\\\\\nas\\\\Recordings"))
        self.assertEqual(sc.read_game_recording_settings(file).background_record_path, "\\\\nas\\Recordings")
        self.enterContext(patch.object(gui, "discover_sessions_in_path", return_value=[]))  # never looks into the network
        win = self.window()
        win.sp_steam_minutes.stepUp()
        win.btn_steam_apply.click()
        self.assertEqual(sc.read_game_recording_settings(file).background_minutes, 135)
        self.assertEqual((win.cfg.recordings_dir, win.ed_rec_dir.text()), (str(self.recordings), str(self.recordings)))
        text, warn = self.status(win)
        self.assertTrue(warn)
        self.assertIn("network folder", text)

    def test_watched_folder_follows_only_the_active_account_and_nothing_else_is_saved(self) -> None:
        steam_folder = self.root / "SteamA"
        self.add_account(records_to=steam_folder)
        self.add_account(number="10000002", active=False, records_to=self.root / "SteamB")
        win = self.window()
        win.cmb_steam_account.setCurrentIndex(1)
        self.assertTrue(win.cb_sync_clipper_dir.isHidden())
        win.sp_steam_minutes.stepUp()
        win.btn_steam_apply.click()
        self.assertEqual(win.cfg.recordings_dir, str(self.recordings))

        win.cmb_steam_account.setCurrentIndex(0)
        self.assertTrue(win.cb_sync_clipper_dir.isVisible())
        win.cb_sync_clipper_dir.click()  # the player does not want it
        win.sp_steam_minutes.stepUp()
        win.btn_steam_apply.click()
        self.assertEqual(win.cfg.recordings_dir, str(self.recordings))
        win.cb_sync_clipper_dir.click()
        win.sp_pre.stepUp()
        win.sp_steam_minutes.stepUp()
        win.btn_steam_apply.click()
        self.assertEqual(win.ed_rec_dir.text(), str(steam_folder))
        self.assertEqual(win.ed_session_dir.text(), str(steam_folder))
        self.assertEqual(self.status(win), ("Apex Clipper folder synced with Steam.", False))
        saved = load_config()
        self.assertEqual((saved.recordings_dir, saved.pre_sec), (str(steam_folder), 15.0))
        self.assertTrue(win.btn_save_settings.isEnabled())  # for the 16 seconds
        win.sp_pre.stepDown()
        self.assertFalse(win.btn_save_settings.isEnabled())
        self.question.assert_not_called()

    def test_running_programs_are_only_looked_at_while_the_settings_tab_is_open(self) -> None:
        self.add_account()
        win = self.window(tab=0)
        for tab in (0, 1):
            win.tabs.setCurrentIndex(tab)
            win._save_settings()
            win.refresh_steam_recording_status()
        self.assertFalse(win._steam_watch_timer.isActive())
        self.steam_runs.assert_not_called()
        win.tabs.setCurrentIndex(2)
        self.steam_runs.assert_called()
        self.assertTrue(win._steam_watch_timer.isActive())
        for hide, show in ((win.hide, win.show), (win.showMinimized, win.showNormal)):
            hide()
            self.app.sendEvent(win, QEvent(QEvent.Type.WindowStateChange))
            self.steam_runs.reset_mock()
            win.refresh_steam_recording_status()
            self.assertFalse(win._steam_watch_timer.isActive())
            self.steam_runs.assert_not_called()
            show()
            self.app.sendEvent(win, QEvent(QEvent.Type.WindowStateChange))
            self.assertTrue(win._steam_watch_timer.isActive())

    def test_sound_check_leads_to_the_audio_source_of_the_active_account(self) -> None:
        self.add_account()
        self.add_account(number="10000002", active=False)
        win = self.window(tab=0)
        win.resize(820, 500)
        win.cmb_steam_account.setCurrentIndex(1)
        self.assertFalse(win.steam_advanced_box.isAncestorOf(win.cmb_steam_audio))
        self.assertNotIn("Audio", win.btn_steam_advanced.text())
        win.sound_dialog.btn_settings.click()
        self.app.processEvents()
        self.assertEqual(win.tabs.currentIndex(), 2)
        self.assertFalse(win.btn_steam_advanced.isChecked())
        self.assertEqual(win._selected_steam_account(), self.accounts[0])
        self.assertIs(win.focusWidget(), win.cmb_steam_audio)
        view = win.settings_scroll.viewport()
        top = win.cmb_steam_audio.mapTo(view, win.cmb_steam_audio.rect().topLeft())
        bottom = win.cmb_steam_audio.mapTo(view, win.cmb_steam_audio.rect().bottomRight())
        self.assertTrue(view.rect().contains(top) and view.rect().contains(bottom), (top, bottom, view.rect()))


class LookTests(SettingsPageCase):
    def rule(self, sheet: str, selector: str, name: str = "background-color") -> str:
        return re.search(re.escape(selector) + r" \{[^}]*?(?<![\w-])" + name + r": (#[0-9a-f]{6});", sheet)[1]

    def contrast(self, *colors: str) -> float:
        light = []
        for color in colors:
            parts = [int(color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
            r, g, b = (c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in parts)
            light.append(0.2126 * r + 0.7152 * g + 0.0722 * b + 0.05)
        return max(light) / min(light)

    def test_red_is_readable_and_blue_means_that_something_is_going_on(self) -> None:
        for sheet, blue, back in ((gui.DARK_STYLESHEET, "#3b82f6", "#121418"), (gui.LIGHT_STYLESHEET, "#2563eb", "#f5f6f8")):
            with self.subTest(blue=blue):
                self.assertNotIn("#e63946", sheet)
                self.assertEqual(self.rule(sheet, "QPushButton#PrimaryBtn"), "#d32f3c")
                self.assertEqual(self.rule(sheet, "QSlider::handle:horizontal", "background"), "#d32f3c")
                self.assertEqual(self.rule(sheet, "QProgressBar::chunk"), blue)
                step = 'QLabel#StepPill[stepState="active"]'
                self.assertIn(f"border: 1px solid {blue};", sheet[sheet.index(step) :].split("}")[0])
                self.assertGreater(self.contrast(self.rule(sheet, step), self.rule(sheet, step, "color")), 4.5)
                for button in ("PrimaryBtn", "PrimaryBtn:hover:enabled", "SteamApplyBtn", "SteamApplyBtn:hover:enabled"):
                    self.assertGreater(self.contrast(self.rule(sheet, f"QPushButton#{button}"), "#ffffff"), 4.5, button)
                off = "QPushButton#PrimaryBtn:disabled"
                self.assertGreater(self.contrast(self.rule(sheet, off), self.rule(sheet, off, "color")), 3)
                for status in ("QLabel#SettingsStatus", 'QLabel#SettingsStatus[warn="true"]'):
                    self.assertGreater(self.contrast(self.rule(sheet, status, "color"), back), 4.5)
                self.assertEqual(self.rule(sheet, "QToolButton#InfoBtn:focus", "border-color"), blue)
        win = self.window()
        for theme, blue in (("dark", "#3b82f6"), ("light", "#2563eb")):
            win.cfg.theme = theme
            win._on_status_changed("scanning", "")
            self.assertIn(blue, win.status_dot.styleSheet())
            win._on_status_changed("watching", "")
            self.assertIn("#22c55e", win.status_dot.styleSheet())

    def test_reminder_is_really_amber(self) -> None:
        for sheet, amber, green in ((gui.DARK_STYLESHEET, "#fbbf24", "#22c55e"), (gui.LIGHT_STYLESHEET, "#b45309", "#15803d")):
            self.app.setStyleSheet(sheet)
            self.addCleanup(self.app.setStyleSheet, "")
            label = self.window().settings_status
            for warn, color in ((True, amber), (False, green)):
                label.window()._show_settings_status("text", warn=warn)
                self.assertEqual(label.palette().color(label.foregroundRole()).name(), color)

    def test_wheel_scrolls_the_page_and_never_changes_a_setting(self) -> None:
        self.add_account()
        self.add_account(number="10000002", active=False)
        win = self.window()
        win.btn_app_advanced.setChecked(True)
        win.btn_steam_advanced.setChecked(True)
        win.tabs.tabBar().setFocus()
        self.app.processEvents()
        page, bar = win.settings_scroll.widget(), win.settings_scroll.verticalScrollBar()
        before = win._app_form(), win._steam_page(), win.cmb_steam_account.currentIndex()
        fields = page.findChildren(QComboBox) + page.findChildren(QAbstractSpinBox)
        self.assertTrue(fields)
        for field in fields:
            with self.subTest(field.accessibleName()):
                win.settings_scroll.ensureWidgetVisible(field)
                self.app.processEvents()
                place, down = bar.value(), bar.value() < bar.maximum()
                over_field = QPointF(field.mapTo(win, field.rect().center()))
                QTest.wheelEvent(win.windowHandle(), over_field, QPoint(0, -120 if down else 120))
                self.assertEqual(bar.value() > place, down)
                self.assertNotEqual(bar.value(), place)
        self.assertEqual((win._app_form(), win._steam_page(), win.cmb_steam_account.currentIndex()), before)
        self.assertIs(win.focusWidget(), win.tabs.tabBar())  # or the arrow keys would change a field now

    def test_every_picture_exists_and_is_part_of_the_built_app(self) -> None:
        for sheet, theme in ((gui.DARK_STYLESHEET, "dark"), (gui.LIGHT_STYLESHEET, "light")):
            pictures = re.findall(r'url\("([^"]+)"\)', sheet)
            self.assertIn(f"combo_arrow_{theme}.png", [Path(p).name for p in pictures])
            self.assertTrue(all(Path(p).is_file() for p in pictures), pictures)
        root = Path(__file__).resolve().parent.parent
        spec = (root / "ApexClipper.spec").read_text(encoding="utf-8")
        for file in (root / "apex_clipper" / "assets").iterdir():
            self.assertIn(f'("apex_clipper/assets/{file.name}"', spec)

    def use_real_look(self) -> None:
        fonts = [QFontDatabase.addApplicationFont(f"C:/Windows/Fonts/{name}.ttf") for name in ("segoeui", "seguisb", "segoeuib")]
        self.addCleanup(lambda: [QFontDatabase.removeApplicationFont(number) for number in fonts])
        self.app.setStyleSheet(gui.DARK_STYLESHEET)
        self.addCleanup(self.app.setStyleSheet, "")

    @unittest.skipUnless(Path("C:/Windows/Fonts/segoeui.ttf").exists(), "needs the font of Windows for the real widths")
    def test_texts_that_the_hardware_check_makes_longer_are_not_cut_off(self) -> None:
        self.use_real_look()
        win = self.window()
        win.resize(820, 500)
        win.btn_app_advanced.setChecked(True)
        self.app.processEvents()
        gui.detect_video_devices.return_value = [("auto", "GPU 0: NVIDIA GeForce RTX 4070 Laptop GPU (Direct3D 11)")]
        win.cb_allow_hw_detect.click()
        self.app.processEvents()
        for box in (win.cmb_device, win.cmb_workers):
            option = QStyleOptionComboBox()
            box.initStyleOption(option)
            room = box.style().subControlRect(QStyle.ComplexControl.CC_ComboBox, option, QStyle.SubControl.SC_ComboBoxEditField, box)
            self.assertGreaterEqual(room.width(), box.fontMetrics().horizontalAdvance(box.currentText()), box.currentText())
        self.assertEqual(win.settings_scroll.horizontalScrollBar().maximum(), 0)

    @unittest.skipUnless(Path("C:/Windows/Fonts/segoeui.ttf").exists(), "needs the font of Windows for the real widths")
    def test_long_folder_in_the_status_is_not_cut_off_in_the_smallest_window(self) -> None:
        self.use_real_look()
        self.clips = self.root / "a_folder_with_a_long_name" / "and_another_one_inside_of_it" / "auto_clips"
        self.add_clip()
        win = self.window()
        win.resize(820, 500)
        win.ed_out_dir.setText(str(self.root / "new"))
        win.btn_save_settings.click()
        self.app.processEvents()
        label = win.settings_status
        self.assertIn("and_another_one_inside_of_it", label.text())
        self.assertGreaterEqual(label.width(), label.minimumSizeHint().width())  # room for the longest piece
        self.assertGreaterEqual(label.height(), label.heightForWidth(label.width()))

    @unittest.skipUnless(Path("C:/Windows/Fonts/segoeui.ttf").exists(), "needs the font of Windows for the real widths")
    def test_page_fits_into_the_smallest_window(self) -> None:
        self.use_real_look()
        self.add_account(SAMPLE_LOCALCONFIG_WITH_GR)
        self.add_account(APEX_ON.replace("120min", "1440min").replace("preset_low", "preset_medium"), "10000002", active=False)
        win = self.window()
        win.resize(820, 500)
        for account in (0, 1):  # with the box that records Apex again, and with a long status
            win.cmb_steam_account.setCurrentIndex(account)
            for opened in (False, True):
                win.btn_app_advanced.setChecked(opened)
                win.btn_steam_advanced.setChecked(opened)
                self.app.processEvents()
                self.assertEqual(win.settings_scroll.horizontalScrollBar().maximum(), 0, (account, opened))


class NamesAndTextsTests(SettingsPageCase):
    def test_screen_readers_hear_what_every_field_and_button_belongs_to(self) -> None:
        self.add_account()
        page = self.window().settings_scroll.widget()

        def heard(widget: QWidget, what: QAccessible.Text = QAccessible.Text.Name) -> str:
            return QAccessible.queryAccessibleInterface(widget).text(what)

        fields = [w for w in page.findChildren(QWidget) if isinstance(w, (QLineEdit, QAbstractSpinBox, QComboBox, QCheckBox))
                  and not isinstance(w.parent(), QAbstractSpinBox)]
        own_text = ("Record Apex again", "After Apply, Apex Clipper watches")  # these two have no "?"
        names = [heard(w) for w in fields if not heard(w).startswith(own_text)]
        settings = {(heard(w).split(": ")[0], heard(w, QAccessible.Text.Description)) for w in fields if heard(w) in names}
        self.assertEqual(settings, {(title, tip) for title, tip, _ in gui.SETTING_INFO.values()})
        self.assertIn("Microphone Recording: Force Mono", names)

        buttons = [heard(w) for w in page.findChildren(QToolButton) + page.findChildren(QPushButton)]
        for name in ("Help: Fight Merge Gap", "Decrease: Fight Merge Gap", "Increase: Fight Merge Gap",
                     "Browse: Exported Clips Folder", "Use Default: Steam Recordings Folder"):
            self.assertIn(name, buttons)
        self.assertFalse({"?", "−", "+", "Browse..."} & set(buttons))
        guide = gui.FirstRunSetupDialog(str(self.recordings))
        self.addCleanup(guide.close)
        self.assertEqual(heard(guide.ed_folder), "Steam Recordings Folder")

    def test_help_texts_use_plain_words_and_explain_the_utc_names(self) -> None:
        text = gui.SETTING_INFO["output_dir"][2]
        self.assertIn("UTC", text)
        self.assertIn("local time", text)
        self.assertIn("scan history", text)
        for key, texts in gui.SETTING_INFO.items():
            self.assertNotRegex(" ".join(texts).lower(), r"\bcache|chunk|idle cooldown", key)

    def test_texts_promise_only_what_happens(self) -> None:
        for key in ("speed_mode", "decode_device", "decode_workers", "fps"):  # nothing is chosen for the PC without the check
            text = gui.SETTING_INFO[key][2]
            self.assertIn("Default: ", text, key)
            self.assertIn("if you allow the local hardware check", text.lower(), key)
        self.assertIn("shorter than this", gui.SETTING_INFO["idle_sec"][2])  # 20 seconds are possible too

        for first_run, text in ((True, "will use standard defaults"), (False, "Your scan settings stay as they are")):
            guide = gui.FirstRunSetupDialog(str(self.recordings), is_first_run=first_run)
            self.assertIn(text, guide.lbl_hw_preview.text())

        win = self.window(speed_mode="turbo", decode_device="cpu")
        self.assertNotIn("Accurate", win.lbl_app_hw_summary.text())
        self.assertNotIn("above", win.lbl_hw_summary.text())  # only the button there fills in Steam's values
        win.cb_allow_hw_detect.click()
        self.assertIn("'Reset to Recommended'", win.lbl_app_hw_summary.text())
        self.assertNotIn("Save", win.lbl_app_hw_summary.text())  # saves the page as it is, and is off without a change

    def test_version_is_visible_in_window_title_and_settings(self) -> None:
        win = self.window()
        self.assertIn(f"v{__version__}", win.windowTitle())
        self.assertIn(f"v{__version__}", win.lbl_app_version.text())
        self.assertFalse(hasattr(win, "cmb_steam_export_codec"))


if __name__ == "__main__":
    unittest.main()
