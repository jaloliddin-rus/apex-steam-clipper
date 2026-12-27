from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_MEDIA_BACKEND", "ffmpeg")

from PySide6.QtWidgets import QApplication, QMessageBox

import apex_clipper.gui as gui_mod
import apex_clipper.hardware as hw_mod
import apex_clipper.steam_config as sc
from apex_clipper.config import AppConfig, load_config, save_config
from apex_clipper.steam import validate_recordings_folder

SAMPLE_LOCALCONFIG_WITH_GR = '''"UserLocalConfigStore"
{
\t"WebStorage"
\t{
\t\t"FriendGroupCollapse_10000001"\t\t"{\\"groups\\":{\\"offline\\":false,\\"outgoing\\":true}}"
\t}
\t"GameRecording"
\t{
\t\t"BackgroundRecordMode"\t\t"1"
\t\t"InstantClipKey"\t\t"Ctrl\tKEY_EQUAL"
\t\t"InstantClipDuration"\t\t"60"
\t\t"BackgroundMaxKeep"\t\t"120min"
\t\t"VideoBitRate"\t\t"preset_medium"
\t\t"VideoMaxHeight"\t\t"1080"
\t\t"BackgroundRecordPath"\t\t"D:\\\\Recordings"
\t\t"PerGameSettings"
\t\t{
\t\t\t"3405690"
\t\t\t{
\t\t\t\t"enabled"\t\t"0"
\t\t\t}
\t\t\t"1172470"
\t\t\t{
\t\t\t\t"enabled"\t\t"0"
\t\t\t\t"video_bitrate"\t\t"preset_low"
\t\t\t}
\t\t}
\t\t"Audio_Mic"\t\t"1"
\t}
\t"apps"
\t{
\t\t"1172470"
\t\t{
\t\t\t"UseSteamControllerConfig"\t\t"0"
\t\t}
\t}
}
'''

SAMPLE_LOCALCONFIG_NO_GR = '''"UserLocalConfigStore"
{
\t"Broadcast"
\t{
\t\t"Permissions"\t\t"1"
\t}
\t"apps"
\t{
\t\t"1172470"
\t\t{
\t\t\t"UseSteamControllerConfig"\t\t"0"
\t\t}
\t}
}
'''

BACKUP_NOTE = "// Only the recording settings. Do not copy this file over localconfig.vdf."

SAMPLE_LOGINUSERS = '''"users"
{
\t"76561197970265729"
\t{
\t\t"AccountName"\t\t"primary_user"
\t\t"PersonaName"\t\t"Primary Display"
\t\t"AutoLogin"\t\t"1"
\t\t"timestamp"\t\t"1797464721"
\t}
\t"76561197970265730"
\t{
\t\t"AccountName"\t\t"alt_user"
\t\t"PersonaName"\t\t"Alt Display"
\t\t"AutoLogin"\t\t"0"
\t\t"timestamp"\t\t"1797460000"
\t}
}
'''


class FirstRunAndSteamConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication(sys.argv)

    def test_first_run_flag_loading_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.json"

            # 1) Brand-new user (no config.json yet) -> first_run_completed is False
            self.assertFalse(load_config(cfg_file).first_run_completed)

            # 2) Existing legacy config.json without key -> treated as already completed (True)
            cfg_file.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
            self.assertTrue(load_config(cfg_file).first_run_completed)

            # 3) Explicit false -> honored
            cfg_file.write_text(json.dumps({"theme": "dark", "first_run_completed": False}), encoding="utf-8")
            self.assertFalse(load_config(cfg_file).first_run_completed)

            # 4) Saving persists True
            cfg = AppConfig(recordings_dir=tmp, output_dir=tmp, first_run_completed=True)
            save_config(cfg, cfg_file)
            self.assertTrue(load_config(cfg_file).first_run_completed)

    def test_validate_recordings_folder_all_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "SteamRec"
            root.mkdir()

            # Empty directory -> warning
            res_empty = validate_recordings_folder(str(root))
            self.assertEqual(res_empty.status, "warning")

            # Missing directory -> invalid
            res_missing = validate_recordings_folder(str(root / "nope"))
            self.assertEqual(res_missing.status, "invalid")

            # Valid Steam root with no Apex yet
            (root / "gamerecording.pb").write_bytes(b"pb")
            (root / "timelines").mkdir()
            other_sess = root / "video" / "bg_223850_20261216_204558"
            other_sess.mkdir(parents=True)
            (other_sess / "session.mpd").write_text("<MPD/>", encoding="utf-8")
            res_no_apex = validate_recordings_folder(str(root))
            self.assertEqual(res_no_apex.status, "valid_empty")
            self.assertEqual(res_no_apex.other_game_sessions, 1)
            self.assertTrue(res_no_apex.has_gamerecording_pb)
            self.assertTrue(res_no_apex.has_timelines_dir)

            # Add Apex recording -> valid_apex
            apex_sess = root / "video" / "bg_1172470_20261217_010000"
            apex_sess.mkdir(parents=True)
            (apex_sess / "session.mpd").write_text("<MPD/>", encoding="utf-8")
            res_apex = validate_recordings_folder(str(root))
            self.assertEqual(res_apex.status, "valid_apex")
            self.assertEqual(res_apex.apex_sessions, 1)
            self.assertTrue(res_apex.has_session_mpd)

            # Subfolder mistakes -> subfolder with suggested_root
            res_vid_sub = validate_recordings_folder(str(root / "video"))
            self.assertEqual(res_vid_sub.status, "subfolder")
            self.assertEqual(Path(res_vid_sub.suggested_root), root)

            res_sess_sub = validate_recordings_folder(str(apex_sess))
            self.assertEqual(res_sess_sub.status, "subfolder")
            self.assertEqual(Path(res_sess_sub.suggested_root), root)

    def test_vdf_read_and_surgical_edit_preserves_unrelated_data(self) -> None:
        parsed = sc.read_game_recording_from_text(SAMPLE_LOCALCONFIG_WITH_GR)
        self.assertTrue(parsed.has_section)
        self.assertEqual(parsed.mode, sc.MODE_BACKGROUND)
        self.assertEqual(parsed.background_minutes, 120)
        self.assertEqual(parsed.video_bitrate, "preset_low")  # Apex's own value, not the general preset_medium
        self.assertEqual(parsed.video_max_height, 1080)
        self.assertEqual(parsed.max_fps, 60)
        self.assertEqual(parsed.background_record_path, r"D:\Recordings")
        self.assertTrue(parsed.apex_per_game_disabled)
        self.assertEqual(parsed.apex_per_game_bitrate, "preset_low")
        self.assertFalse(parsed.is_recording_apex_in_background)

        new_cfg = sc.SteamGameRecordingSettings(
            mode=sc.MODE_BACKGROUND,
            background_minutes=90,
            video_bitrate="preset_default",
            video_max_height=1440,
            max_fps=30,
            background_record_path=r"E:\Apex Clips\Steam",
            hardware_encode=True,
            enable_h265=False,  # Explicit H.264 choice
            audio_option=sc.AUDIO_ALL_SYSTEM,
            record_mic=True,
            force_mic_mono=True,
            mic_agc=False,
            export_codec=sc.EXPORT_CODEC_H264,
        )
        updated = sc.apply_game_recording_to_vdf_text(
            SAMPLE_LOCALCONFIG_WITH_GR, new_cfg, clear_apex_disable=True
        )
        # Unrelated entries preserved verbatim (escaped JSON, literal TAB in hotkey, other game 3405690)
        self.assertIn(r'{\"groups\":{\"offline\":false,\"outgoing\":true}}', updated)
        self.assertIn('"InstantClipKey"\t\t"Ctrl\tKEY_EQUAL"', updated)
        self.assertIn('"3405690"', updated)
        self.assertIn('"UseSteamControllerConfig"\t\t"0"', updated)
        self.assertIn('"GameStream"', updated)

        reparsed = sc.read_game_recording_from_text(updated)
        self.assertEqual(reparsed.background_minutes, 90)
        self.assertEqual(reparsed.video_bitrate, "preset_default")
        self.assertEqual(reparsed.video_max_height, 1440)
        self.assertEqual(reparsed.max_fps, 30)
        self.assertEqual(reparsed.background_record_path, r"E:\Apex Clips\Steam")
        self.assertTrue(reparsed.hardware_encode)
        self.assertFalse(reparsed.enable_h265)
        self.assertEqual(reparsed.effective_codec_label, "H.264")
        self.assertEqual(reparsed.audio_option, sc.AUDIO_ALL_SYSTEM)
        self.assertTrue(reparsed.record_mic)
        self.assertTrue(reparsed.force_mic_mono)
        self.assertFalse(reparsed.mic_agc)
        self.assertEqual(reparsed.export_codec, sc.EXPORT_CODEC_H264)
        self.assertFalse(reparsed.apex_per_game_disabled)
        self.assertTrue(reparsed.is_recording_apex_in_background)

        # Clearing BackgroundRecordPath removes the line cleanly
        cleared = sc.apply_game_recording_to_vdf_text(
            updated,
            sc.SteamGameRecordingSettings(
                mode=sc.MODE_OFF,
                background_minutes=60,
                video_bitrate="preset_low",
                video_max_height=0,
                max_fps=60,
                background_record_path="",
            ),
        )
        self.assertNotIn("BackgroundRecordPath", cleared)
        reparsed_cleared = sc.read_game_recording_from_text(cleared)
        self.assertEqual(reparsed_cleared.mode, sc.MODE_OFF)
        self.assertEqual(reparsed_cleared.background_record_path, "")

    def test_values_steam_keeps_for_apex_alone_are_shown_and_changed(self) -> None:
        quality = '"video_bitrate"\t\t"preset_low"'
        cfg = sc.SteamGameRecordingSettings(
            mode=sc.MODE_BACKGROUND, background_minutes=480, video_bitrate="preset_default", background_record_path=r"D:\Recordings"
        )
        for own_minutes, seen, saved in ((None, 120, None), ("30", 30, "480"), ("30min", 30, "480min"), ("infinite", 120, "infinite")):
            with self.subTest(own_minutes=own_minutes):
                extra = f'\n\t\t\t\t"minutes"\t\t"{own_minutes}"' if own_minutes else ""
                before = SAMPLE_LOCALCONFIG_WITH_GR.replace(quality, quality + extra)
                self.assertEqual(sc.read_game_recording_from_text(before).background_minutes, seen)
                after = sc.apply_game_recording_to_vdf_text(before, cfg)
                self.assertIn('"video_bitrate"\t\t"preset_default"', after)
                self.assertIn('"VideoBitRate"\t\t"preset_medium"', after)  # other games keep the general quality
                if saved:
                    self.assertIn(f'"minutes"\t\t"{saved}"', after)
                general = "120min" if own_minutes in ("30", "30min") else "480min"
                self.assertIn(f'"BackgroundMaxKeep"\t\t"{general}"', after)

    def test_vdf_insert_new_section_when_missing(self) -> None:
        parsed = sc.read_game_recording_from_text(SAMPLE_LOCALCONFIG_NO_GR)
        self.assertFalse(parsed.has_section)
        self.assertEqual(parsed.mode, sc.MODE_OFF)

        updated = sc.apply_game_recording_to_vdf_text(
            SAMPLE_LOCALCONFIG_NO_GR,
            sc.SteamGameRecordingSettings(
                mode=sc.MODE_BACKGROUND,
                background_minutes=60,
                video_bitrate="preset_medium",
                video_max_height=1080,
                max_fps=60,
                background_record_path=r"D:\Recordings",
            ),
        )
        self.assertIn('"Broadcast"', updated)
        self.assertIn('"apps"', updated)
        reparsed = sc.read_game_recording_from_text(updated)
        self.assertTrue(reparsed.has_section)
        self.assertEqual(reparsed.mode, sc.MODE_BACKGROUND)
        self.assertEqual(reparsed.background_minutes, 60)
        self.assertEqual(reparsed.background_record_path, r"D:\Recordings")

    def test_write_safety_gate_blocks_when_steam_running_and_backs_up_when_closed(self) -> None:
        orig_running = sc.is_steam_running
        try:
            with tempfile.TemporaryDirectory() as tmp:
                lc = Path(tmp) / "localconfig.vdf"
                lc.write_text(SAMPLE_LOCALCONFIG_NO_GR, encoding="utf-8")
                bdir = Path(tmp) / "backups"
                acc = sc.SteamAccount(
                    account_id="10000001",
                    localconfig_path=lc,
                    default_recordings_dir=Path(tmp) / "gamerecordings",
                    account_name="tester",
                )
                target = sc.SteamGameRecordingSettings(mode=sc.MODE_BACKGROUND, background_minutes=45)

                # Gate MUST block when Steam is running
                sc.is_steam_running = lambda: True
                with self.assertRaises(sc.SteamRunningError):
                    sc.write_game_recording_settings(acc, target, backup_dir=bdir)
                self.assertEqual(lc.read_text(encoding="utf-8"), SAMPLE_LOCALCONFIG_NO_GR)
                self.assertFalse(bdir.exists())

                # When Steam is closed -> backup created and file updated atomically
                sc.is_steam_running = lambda: False
                backup_path = sc.write_game_recording_settings(acc, target, backup_dir=bdir)
                self.assertTrue(backup_path.is_file())
                self.assertEqual(backup_path.read_text(encoding="utf-8"), BACKUP_NOTE + '\n"UserLocalConfigStore"\n{\n}\n')  # nothing set before
                after = sc.read_game_recording_settings(lc)
                self.assertEqual(after.mode, sc.MODE_BACKGROUND)
                self.assertEqual(after.background_minutes, 45)
        finally:
            sc.is_steam_running = orig_running

    def test_backup_holds_the_recording_settings_and_no_private_steam_data(self) -> None:
        private = '\t"SharedAuth"\n\t{\n\t\t"AuthData"\t\t"secret-login"\n\t}\n\t"friends"\n\t{\n\t\t"1"\n\t\t{\n\t\t\t"name"\t\t"Some Friend"\n\t\t}\n\t}\n'
        stream = '\t"GameStream"\n\t{\n\t\t"EnableVideoH265"\t\t"0"\n\t}\n'
        for eol in ("\n", "\r\n"):
            with self.subTest(eol=eol), tempfile.TemporaryDirectory() as tmp:
                original = SAMPLE_LOCALCONFIG_WITH_GR.replace('\t"apps"\n', private + stream + '\t"apps"\n').replace("\n", eol)
                lc = Path(tmp) / "localconfig.vdf"
                lc.write_bytes(original.encode())
                acc = sc.SteamAccount("10000001", lc, Path(tmp))
                with patch.object(sc, "check_steam_write_ready", return_value=(True, "ready")):
                    backup = sc.write_game_recording_settings(
                        acc, sc.SteamGameRecordingSettings(background_minutes=45), backup_dir=Path(tmp) / "backups"
                    )
                saved = backup.read_bytes().decode()
                recording = original[original.index('\t"GameRecording"') : original.index('\t"SharedAuth"')]
                self.assertEqual(
                    saved, f'{BACKUP_NOTE}{eol}"UserLocalConfigStore"{eol}{{{eol}{recording}{stream.replace(chr(10), eol)}}}{eol}'
                )
                self.assertEqual(sc.read_game_recording_from_text(saved), sc.read_game_recording_from_text(original))
                self.assertIn("secret-login", lc.read_bytes().decode())  # the real file keeps everything
                self.assertFalse(backup.name.startswith("localconfig"))

    def test_errors_about_a_damaged_steam_file_do_not_quote_it(self) -> None:
        for damaged in ('"AuthData" { "secret-login" }', '"AuthData" { "a" "b" } "secret-login"'):
            with self.subTest(damaged=damaged), self.assertRaises(sc.VdfParseError) as caught:
                sc.read_game_recording_from_text(damaged)
            self.assertNotIn("secret-login", str(caught.exception))  # the message goes to the log

    @unittest.skipUnless(sys.platform == "win32", "Windows process list")
    def test_steam_process_list_error_blocks_edits(self) -> None:
        with patch.object(sc, "_get_kernel32") as kernel, patch.object(sc.ctypes, "get_last_error") as last:
            api = kernel.return_value
            api.CreateToolhelp32Snapshot.return_value = 42
            api.Process32FirstW.return_value = True
            api.Process32NextW.return_value = False
            last.return_value = 5  # Access denied before the list was exhausted.
            self.assertTrue(sc.is_steam_running())
            last.return_value = 18  # End of list.
            self.assertFalse(sc.is_steam_running())

    def test_steam_restart_or_config_change_during_flush_aborts_apply(self) -> None:
        for restart in (True, False):
            with self.subTest(restart=restart), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                target = root / "localconfig.vdf"
                original = SAMPLE_LOCALCONFIG_NO_GR.encode()
                target.write_bytes(original)
                acc = sc.SteamAccount("123", target, root)
                ready = True

                def change_during_flush(_fd):
                    nonlocal ready
                    if restart:
                        ready = False
                    else:
                        target.write_bytes(original + b"\r\n")

                with (
                    patch.object(sc, "check_steam_write_ready", side_effect=lambda _p: (ready, "ready" if ready else "steam_running")),
                    patch.object(sc.os, "fsync", side_effect=change_during_flush),
                    self.assertRaises(sc.SteamRunningError),
                ):
                    sc.write_game_recording_settings(acc, sc.SteamGameRecordingSettings(), backup_dir=root / "backups")
                self.assertEqual(target.read_bytes(), original if restart else original + b"\r\n")
                self.assertEqual(list(root.glob(".localconfig_*.tmp")), [])
                backup, = (root / "backups").glob("*.bak")
                self.assertEqual(backup.read_bytes().decode(), BACKUP_NOTE + '\n"UserLocalConfigStore"\n{\n}\n')

    def test_list_steam_accounts_multi_account_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            steam_root = Path(tmp)
            (steam_root / "config").mkdir()
            (steam_root / "config" / "loginusers.vdf").write_text(SAMPLE_LOGINUSERS, encoding="utf-8")

            p1 = steam_root / "userdata" / "10000001" / "config"
            p1.mkdir(parents=True)
            (p1 / "localconfig.vdf").write_text(SAMPLE_LOCALCONFIG_WITH_GR, encoding="utf-8")

            p2 = steam_root / "userdata" / "10000002" / "config"
            p2.mkdir(parents=True)
            (p2 / "localconfig.vdf").write_text(SAMPLE_LOCALCONFIG_NO_GR, encoding="utf-8")

            accounts = sc.list_steam_accounts(steam_path=steam_root)
            self.assertEqual(len(accounts), 2)
            self.assertEqual(accounts[0].account_id, "10000001")
            self.assertEqual(accounts[0].account_name, "primary_user")
            self.assertTrue(accounts[0].is_active)
            self.assertEqual(accounts[1].account_id, "10000002")

    def test_hardware_detection_permission_opt_in_blocks_probing_until_allowed(self) -> None:
        orig_detect_hw = gui_mod.detect_hardware
        orig_detect_devs = gui_mod.detect_video_devices
        orig_list = gui_mod.list_steam_accounts
        orig_q = QMessageBox.question
        orig_save = gui_mod.save_config
        orig_auto = gui_mod.set_autostart_enabled

        probe_calls = {"hw": 0, "dev_probe_true": 0}

        def _spy_hw(rec_dir=None):
            probe_calls["hw"] += 1
            return orig_detect_hw(rec_dir)

        def _spy_devs(*, allow_hardware_probe: bool = True):
            if allow_hardware_probe:
                probe_calls["dev_probe_true"] += 1
            return orig_detect_devs(allow_hardware_probe=allow_hardware_probe)

        gui_mod.detect_hardware = _spy_hw
        gui_mod.detect_video_devices = _spy_devs
        gui_mod.list_steam_accounts = lambda steam_path=None: []
        gui_mod.save_config = lambda cfg, path=None: Path("dummy")
        gui_mod.set_autostart_enabled = lambda enabled, reg_name="ApexClipper": None
        try:
            with tempfile.TemporaryDirectory() as tmp:
                # 1) FirstRunSetupDialog with default opt-in=False must NEVER probe hardware on open
                dlg = gui_mod.FirstRunSetupDialog(tmp, is_first_run=True)
                self.assertFalse(dlg.allow_hardware_detection())
                self.assertEqual(probe_calls["hw"], 0)

                # Checking the box grants permission and runs local check
                dlg.cb_allow_hw.setChecked(True)
                self.assertTrue(dlg.allow_hardware_detection())
                self.assertEqual(probe_calls["hw"], 1)
                dlg.close()

                # 2) MainWindow with allow_hardware_detection=False must NOT probe hardware at startup
                probe_calls["hw"] = 0
                probe_calls["dev_probe_true"] = 0
                cfg = AppConfig(
                    recordings_dir=tmp,
                    output_dir=tmp,
                    first_run_completed=True,
                    allow_hardware_detection=False,
                )
                win = gui_mod.MainWindow(cfg, start_worker=False)
                self.assertEqual(probe_calls["hw"], 0)
                self.assertEqual(probe_calls["dev_probe_true"], 0)
                self.assertFalse(win.cb_allow_hw_detect.isChecked())
                self.assertIn("Standard", win.cmb_workers.itemText(0))

                # Turning permission ON in Settings enables local probing and updates labels
                win.cb_allow_hw_detect.setChecked(True)
                self.assertGreater(probe_calls["hw"], 0)
                self.assertGreater(probe_calls["dev_probe_true"], 0)
                self.assertIn("Recommended for your PC", win.cmb_workers.itemText(0))
                win.close()

                # 3) Saved config.json never stores GPU/CPU hardware strings
                cfg_file = Path(tmp) / "config.json"
                save_config(AppConfig(recordings_dir=tmp, output_dir=tmp, allow_hardware_detection=True), cfg_file)
                saved_raw = cfg_file.read_text(encoding="utf-8")
                self.assertIn('"allow_hardware_detection": true', saved_raw)
                self.assertNotIn("gpu_name", saved_raw)
                self.assertNotIn("cpu_name", saved_raw)
                self.assertNotIn("ram_gb", saved_raw)
        finally:
            gui_mod.detect_hardware = orig_detect_hw
            gui_mod.detect_video_devices = orig_detect_devs
            gui_mod.list_steam_accounts = orig_list
            QMessageBox.question = orig_q
            gui_mod.save_config = orig_save
            gui_mod.set_autostart_enabled = orig_auto

    def test_advanced_settings_drawers_default_collapsed_and_toggle(self) -> None:
        orig_list = gui_mod.list_steam_accounts
        gui_mod.list_steam_accounts = lambda steam_path=None: []
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cfg = AppConfig(
                    recordings_dir=tmp,
                    output_dir=tmp,
                    first_run_completed=True,
                    allow_hardware_detection=False,
                )
                win = gui_mod.MainWindow(cfg, start_worker=False)

                # Both advanced drawers start collapsed by default
                self.assertFalse(win.btn_app_advanced.isChecked())
                self.assertTrue(win.app_advanced_box.isHidden())
                self.assertFalse(win.btn_steam_advanced.isChecked())
                self.assertTrue(win.steam_advanced_box.isHidden())
                # Quality & Steam folder are tucked inside Steam's Advanced drawer
                self.assertTrue(win.steam_advanced_box.isAncestorOf(win.cmb_steam_quality))
                self.assertTrue(win.steam_advanced_box.isAncestorOf(win.ed_steam_rec_dir))
                self.assertFalse(win.steam_advanced_box.isAncestorOf(win.cmb_steam_mode))
                self.assertFalse(win.steam_advanced_box.isAncestorOf(win.sp_steam_minutes))

                # Clicking expands and updates label; clicking again collapses
                win.btn_app_advanced.click()
                self.assertTrue(win.btn_app_advanced.isChecked())
                self.assertFalse(win.app_advanced_box.isHidden())
                self.assertIn("Hide Advanced", win.btn_app_advanced.text())

                win.btn_app_advanced.click()
                self.assertFalse(win.btn_app_advanced.isChecked())
                self.assertTrue(win.app_advanced_box.isHidden())

                win.btn_steam_advanced.click()
                self.assertTrue(win.btn_steam_advanced.isChecked())
                self.assertFalse(win.steam_advanced_box.isHidden())
                self.assertIn("Hide Advanced", win.btn_steam_advanced.text())

                win.btn_steam_advanced.click()
                self.assertFalse(win.btn_steam_advanced.isChecked())
                self.assertTrue(win.steam_advanced_box.isHidden())
                win.close()
        finally:
            gui_mod.list_steam_accounts = orig_list

    def test_first_run_setup_dialog_live_validation_and_parent_fix(self) -> None:
        orig_list = gui_mod.list_steam_accounts
        gui_mod.list_steam_accounts = lambda steam_path=None: []
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "Recordings"
                apex_dir = root / "video" / "bg_1172470_20261217_010000"
                apex_dir.mkdir(parents=True)
                (apex_dir / "session.mpd").write_text("<MPD/>", encoding="utf-8")
                (root / "timelines").mkdir()
                (root / "gamerecording.pb").write_bytes(b"pb")

                dlg = gui_mod.FirstRunSetupDialog(str(root / "does_not_exist"), is_first_run=True)
                self.assertFalse(dlg.btn_save.isEnabled())
                self.assertEqual(dlg._last_validation.status, "invalid")

                # Picking video/ subfolder shows one-click parent fix button
                dlg.ed_folder.setText(str(root / "video"))
                self.assertEqual(dlg._last_validation.status, "subfolder")
                self.assertFalse(dlg.btn_use_parent.isHidden())

                # Clicking parent fix repairs path and validates as valid_apex
                dlg.btn_use_parent.click()
                self.assertEqual(Path(dlg.selected_dir()), root)
                self.assertEqual(dlg._last_validation.status, "valid_apex")
                self.assertTrue(dlg.btn_save.isEnabled())
                self.assertTrue(dlg.chk_video.text().startswith("✓"))
                self.assertTrue(dlg.chk_pb.text().startswith("✓"))
                dlg.close()
        finally:
            gui_mod.list_steam_accounts = orig_list

    def test_light_stylesheet_sets_dark_text_on_selected_clip_items(self) -> None:
        self.assertIn("QListWidget::item:selected", gui_mod.LIGHT_STYLESHEET)
        idx = gui_mod.LIGHT_STYLESHEET.index("QListWidget::item:selected")
        block = gui_mod.LIGHT_STYLESHEET[idx : gui_mod.LIGHT_STYLESHEET.index("}", idx) + 1]
        self.assertIn("color: #111827;", block)

    def test_hardware_recommendations_scale_across_pc_tiers(self) -> None:
        # 1) High-end 1440p desktop
        high_pc = hw_mod.HardwareProfile(
            gpu_name="High GPU",
            gpu_vendor_id=0x1002,
            gpu_vram_mb=16384,
            gpu_adapter_index=0,
            has_hardware_gpu=True,
            is_discrete_gpu=True,
            cpu_threads=16,
            ram_gb=32.0,
            screen_width=2560,
            screen_height=1440,
            screen_refresh_hz=240,
            free_disk_gb=500.0,
        )
        app_high = hw_mod.recommend_app_defaults(high_pc)
        self.assertEqual(app_high["speed_mode"], "accurate")
        self.assertEqual(app_high["decode_device"], "auto")
        self.assertEqual(app_high["resolved_workers"], 4)
        self.assertEqual(app_high["fps"], 1.0)
        self.assertIn("4 workers", str(app_high["summary"]))
        st_high, _ = sc.recommend_steam_recording_settings(high_pc)
        self.assertEqual(st_high.mode, sc.MODE_BACKGROUND)
        self.assertTrue(st_high.hardware_encode)
        self.assertFalse(st_high.enable_h265)
        self.assertEqual(st_high.video_max_height, 1440)
        self.assertEqual(st_high.video_bitrate, "preset_default")
        self.assertEqual(st_high.max_fps, 60)
        self.assertEqual(st_high.background_minutes, 300)  # 10 GB per hour, 10% of 500 GB

        # 2) Mid-range 1080p dual-GPU laptop (dGPU at adapter index 1)
        mid_laptop = hw_mod.HardwareProfile(
            gpu_name="Mid Laptop GPU",
            gpu_vendor_id=0x10DE,
            gpu_vram_mb=6144,
            gpu_adapter_index=1,
            has_hardware_gpu=True,
            is_discrete_gpu=True,
            cpu_threads=8,
            ram_gb=16.0,
            screen_width=1920,
            screen_height=1080,
            screen_refresh_hz=144,
            free_disk_gb=90.0,
        )
        app_mid = hw_mod.recommend_app_defaults(mid_laptop)
        self.assertEqual(app_mid["decode_device"], "d3d11va:1")
        self.assertEqual(app_mid["resolved_workers"], 4)
        st_mid, _ = sc.recommend_steam_recording_settings(mid_laptop)
        self.assertFalse(st_mid.enable_h265)
        self.assertEqual(st_mid.video_max_height, 0)  # Native 1080p
        self.assertEqual(st_mid.video_bitrate, "preset_medium")
        self.assertEqual(st_mid.max_fps, 60)
        self.assertEqual(st_mid.background_minutes, 120)

        # 3) Budget iGPU laptop with limited disk space
        entry_laptop = hw_mod.HardwareProfile(
            gpu_name="Intel UHD Graphics",
            gpu_vendor_id=0x8086,
            gpu_vram_mb=512,
            gpu_adapter_index=0,
            has_hardware_gpu=True,
            is_discrete_gpu=False,
            cpu_threads=4,
            ram_gb=8.0,
            screen_width=1920,
            screen_height=1080,
            screen_refresh_hz=60,
            free_disk_gb=35.0,
        )
        app_entry = hw_mod.recommend_app_defaults(entry_laptop)
        self.assertEqual(app_entry["resolved_workers"], 2)
        self.assertEqual(app_entry["fps"], 0.5)
        st_entry, _ = sc.recommend_steam_recording_settings(entry_laptop)
        self.assertTrue(st_entry.hardware_encode)
        self.assertFalse(st_entry.enable_h265)  # H.264 for entry iGPU
        self.assertEqual(st_entry.video_bitrate, "preset_low")
        self.assertEqual(st_entry.max_fps, 30)
        self.assertEqual(st_entry.background_minutes, 60)

        # 4) CPU-only machine
        cpu_pc = hw_mod.HardwareProfile(
            has_hardware_gpu=False,
            is_discrete_gpu=False,
            cpu_threads=4,
            ram_gb=8.0,
            screen_width=1920,
            screen_height=1080,
            screen_refresh_hz=60,
            free_disk_gb=20.0,
        )
        app_cpu = hw_mod.recommend_app_defaults(cpu_pc)
        self.assertEqual(app_cpu["decode_device"], "cpu")
        self.assertEqual(app_cpu["speed_mode"], "turbo")
        self.assertEqual(app_cpu["resolved_workers"], 1)
        self.assertEqual(app_cpu["fps"], 0.5)
        st_cpu, _ = sc.recommend_steam_recording_settings(cpu_pc)
        self.assertFalse(st_cpu.hardware_encode)
        self.assertFalse(st_cpu.enable_h265)
        self.assertEqual(st_cpu.video_max_height, 720)
        self.assertEqual(st_cpu.max_fps, 30)
        self.assertEqual(st_cpu.background_minutes, 60)

    def test_recommended_length_uses_a_tenth_of_free_space(self) -> None:
        def rec(free_gb: float | None, **current) -> tuple[sc.SteamGameRecordingSettings, str]:
            # High (120 GB free or more) or Medium at 1440p, Low at 1080p (less than 40 GB free)
            hw = hw_mod.HardwareProfile(
                gpu_name="High GPU", gpu_vendor_id=0x1002, gpu_vram_mb=16384, has_hardware_gpu=True, is_discrete_gpu=True,
                cpu_threads=16, ram_gb=32.0, screen_width=2560, screen_height=1440, screen_refresh_hz=144, free_disk_gb=free_gb,
            )
            existing = sc.SteamGameRecordingSettings(**current) if current else None
            return sc.recommend_steam_recording_settings(hw, existing=existing)

        self.assertAlmostEqual(sc.recording_gb_per_hour("preset_medium", 1080), 4.15)
        self.assertAlmostEqual(sc.recording_gb_per_hour("preset_default", 1440), 10.0)
        for free_gb, minutes in ((2700, 480), (500, 300), (100, 60), (30, 60), (15, 30), (5, 15), (None, 120)):
            with self.subTest(free_gb=free_gb):
                self.assertEqual(rec(free_gb)[0].background_minutes, minutes)
        # A longer length of the player is kept, unless it would fill more than half of the free space
        self.assertEqual(rec(500, background_minutes=900)[0].background_minutes, 900)
        self.assertEqual(rec(500, background_minutes=1600)[0].background_minutes, 300)
        self.assertEqual(rec(None, background_minutes=240)[0].background_minutes, 240)
        self.assertEqual(rec(500, background_minutes=60)[0].background_minutes, 300)

        st, reason = rec(500, audio_option=sc.AUDIO_GAME_ONLY, export_codec=sc.EXPORT_CODEC_H264)
        self.assertEqual(st.audio_option, sc.AUDIO_ALL_SYSTEM)
        self.assertEqual(st.export_codec, sc.EXPORT_CODEC_H264)
        for part in ("300 min", "about 50 GB", "All system audio", "Discord and music"):
            self.assertIn(part, reason)
        st, reason = rec(500, audio_option=sc.AUDIO_SELECT_APPS)
        self.assertEqual(st.audio_option, sc.AUDIO_SELECT_APPS)
        self.assertNotIn("Discord", reason)

    def test_steam_card_shows_disk_use_and_warns_about_game_audio_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lc = Path(tmp) / "localconfig.vdf"
            lc.write_text(SAMPLE_LOCALCONFIG_WITH_GR.replace('\t\t\t"1172470"', '\t\t\t"1172471"'), encoding="utf-8")
            acc = sc.SteamAccount("10000001", lc, Path(tmp) / "gamerecordings", account_name="test_user")
            hw = hw_mod.HardwareProfile(
                gpu_name="High GPU", gpu_vendor_id=0x1002, gpu_vram_mb=16384, has_hardware_gpu=True, is_discrete_gpu=True,
                cpu_threads=16, ram_gb=32.0, screen_width=2560, screen_height=1440, screen_refresh_hz=144, free_disk_gb=2700.0,
            )
            with (
                patch.dict(os.environ, {"APPDATA": tmp}),
                patch.object(gui_mod, "list_steam_accounts", return_value=[acc]),
                patch.object(gui_mod, "check_steam_write_ready", return_value=(False, "steam_running")),
                patch.object(gui_mod, "detect_hardware", return_value=hw),
            ):
                win = gui_mod.MainWindow(AppConfig(recordings_dir=tmp, output_dir=tmp), start_worker=False)
                self.addCleanup(win.shutdown_for_quit)
                self.assertIn("Game audio only: Apex sound may be missing", win.lbl_steam_status.text())
                self.assertEqual(win.lbl_steam_status.property("steamState"), "warn")
                dlg = gui_mod.FirstRunSetupDialog(tmp)
                self.addCleanup(dlg.close)
                self.assertIn("Apex sound may be missing", dlg.lbl_steam_summary_note.text())
                self.assertEqual(dlg.lbl_steam_summary_badge.property("steamState"), "warn")
                self.assertEqual(win.lbl_steam_cost.text(), "about 8 GB")
                win.sp_steam_minutes.setValue(240)
                self.assertEqual(win.lbl_steam_cost.text(), "about 17 GB")
                win.cmb_steam_height.setCurrentIndex(win.cmb_steam_height.findData(1440))
                self.assertEqual(win.lbl_steam_cost.text(), "about 30 GB")
                win.cmb_steam_quality.setCurrentIndex(win.cmb_steam_quality.findData("preset_low"))
                self.assertEqual(win.lbl_steam_cost.text(), "about 20 GB")
                win.cmb_steam_height.setCurrentIndex(win.cmb_steam_height.findData(0))
                self.assertEqual(win.lbl_steam_cost.text(), "about 11 GB at 1080p")
                win.cb_allow_hw_detect.setChecked(True)  # Now the 1440p screen is known
                self.assertEqual(win.lbl_steam_cost.text(), "about 20 GB")
                win.cmb_steam_mode.setCurrentIndex(win.cmb_steam_mode.findData(sc.MODE_MANUAL))
                self.assertEqual(win.lbl_steam_cost.text(), "")

                self.assertFalse(hasattr(win, "cmb_steam_export_codec"))
                win.cmb_steam_audio.setCurrentIndex(win.cmb_steam_audio.findData(sc.AUDIO_SELECT_APPS))
                win.btn_steam_recommend.click()
                self.assertEqual(win.cmb_steam_audio.currentData(), sc.AUDIO_SELECT_APPS)
                win.cmb_steam_audio.setCurrentIndex(win.cmb_steam_audio.findData(sc.AUDIO_GAME_ONLY))
                win.btn_steam_recommend.click()
                self.assertEqual(win.sp_steam_minutes.value(), 480)
                self.assertEqual(win.lbl_steam_cost.text(), "about 80 GB")
                self.assertEqual(win.cmb_steam_audio.currentData(), sc.AUDIO_ALL_SYSTEM)
                self.assertEqual(win.cmb_steam_codec.currentData(), "h264")
                self.assertIn("Discord and music", win.lbl_steam_feedback.text())

                lc.write_text(lc.read_text(encoding="utf-8").replace('"Audio_Mic"', '"Recording_Audio_Option"\t\t"1"\n\t\t"Audio_Mic"'), encoding="utf-8")
                win.refresh_steam_recording_status()
                self.assertIn("All system audio", win.lbl_steam_status.text())
                self.assertEqual(win.lbl_steam_status.property("steamState"), "ok")

    def test_file_lock_probe_preserves_mtime_and_detects_exclusive_hold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lc = Path(tmp) / "localconfig.vdf"
            lc.write_text(SAMPLE_LOCALCONFIG_NO_GR, encoding="utf-8")
            before_mtime = lc.stat().st_mtime_ns
            self.assertTrue(sc.is_localconfig_unlocked(lc))
            self.assertEqual(lc.stat().st_mtime_ns, before_mtime)

            if sys.platform == "win32":
                import ctypes
                from ctypes import wintypes

                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                k32.CreateFileW.restype = wintypes.HANDLE
                k32.CloseHandle.argtypes = [wintypes.HANDLE]
                # Hold open with share=0 to simulate Steam flushing localconfig.vdf
                h = k32.CreateFileW(str(lc), 0xC0000000, 0, None, 3, 0x80, None)
                try:
                    self.assertFalse(sc.is_localconfig_unlocked(lc))
                finally:
                    k32.CloseHandle(h)
                self.assertTrue(sc.is_localconfig_unlocked(lc))

    def test_main_window_steam_controls_gate_and_apply(self) -> None:
        orig_list = gui_mod.list_steam_accounts
        orig_ready_gui = gui_mod.check_steam_write_ready
        orig_ready_sc = sc.check_steam_write_ready
        orig_save_cfg = gui_mod.save_config
        orig_auto = gui_mod.set_autostart_enabled
        orig_backup_dir = sc.steam_backup_dir

        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                rec_dir = tmp_path / "CustomRec"
                rec_dir.mkdir()
                lc = tmp_path / "localconfig.vdf"
                lc.write_text(
                    SAMPLE_LOCALCONFIG_NO_GR.replace(
                        '\t"apps"\n',
                        '\t"GameRecording"\n\t{\n\t\t"ExportCodec"\t\t"1"\n\t}\n\t"apps"\n',
                    ),
                    encoding="utf-8",
                )
                bdir = tmp_path / "backups"

                acc = sc.SteamAccount(
                    account_id="10000001",
                    localconfig_path=lc,
                    default_recordings_dir=tmp_path / "gamerecordings",
                    account_name="test_user",
                    is_active=True,
                )
                gate_state = {"ready": False, "reason": "steam_running"}
                gui_mod.list_steam_accounts = lambda steam_path=None: [acc]
                gui_mod.check_steam_write_ready = lambda _p: (gate_state["ready"], gate_state["reason"])
                sc.check_steam_write_ready = lambda _p: (gate_state["ready"], gate_state["reason"])
                gui_mod.save_config = lambda cfg, path=None: tmp_path / "cfg.json"
                gui_mod.set_autostart_enabled = lambda enabled, reg_name="ApexClipper": None
                sc.steam_backup_dir = lambda: bdir

                cfg = AppConfig(recordings_dir=str(tmp_path), output_dir=str(tmp_path / "out"), first_run_completed=True)
                win = gui_mod.MainWindow(cfg, start_worker=False)

                # Recheck button must be removed in favor of automatic polling
                self.assertFalse(hasattr(win, "btn_steam_recheck"))
                self.assertTrue(hasattr(win, "btn_steam_recommend"))

                # Initially Steam is running and Recording is OFF -> banner shown, Apply disabled
                self.assertFalse(win.steam_banner.isHidden())
                self.assertFalse(win.btn_steam_apply.isEnabled())
                self.assertEqual(win.lbl_steam_status.text(), "OFF")

                # Toggling Hardware Encode off forces H.264 and disables codec combo; toggling back re-enables it
                win.cb_steam_hw_encode.setChecked(False)
                self.assertFalse(win.cmb_steam_codec.isEnabled())
                self.assertEqual(win.cmb_steam_codec.currentData(), "h264")
                win.cb_steam_hw_encode.setChecked(True)
                self.assertTrue(win.cmb_steam_codec.isEnabled())

                # User edits Steam fields (including H.264 + audio + mic) while Steam is still open
                win.cmb_steam_mode.setCurrentIndex(win.cmb_steam_mode.findData(sc.MODE_BACKGROUND))
                win.sp_steam_minutes.setValue(90)
                win.cmb_steam_quality.setCurrentIndex(win.cmb_steam_quality.findData("preset_medium"))
                win.cmb_steam_height.setCurrentIndex(win.cmb_steam_height.findData(1080))
                win.cmb_steam_fps.setCurrentIndex(win.cmb_steam_fps.findData(60))
                win.cmb_steam_codec.setCurrentIndex(win.cmb_steam_codec.findData("h264"))
                win.cmb_steam_audio.setCurrentIndex(win.cmb_steam_audio.findData(sc.AUDIO_ALL_SYSTEM))
                win.cb_steam_mic.setChecked(True)
                win.cb_steam_mic_mono.setChecked(True)
                win.cb_steam_mic_agc.setChecked(False)
                win.ed_steam_rec_dir.setText(str(rec_dir))
                self.assertTrue(win._steam_form_dirty)

                # Steam exits process, but still holds file handle -> stays locked with file_busy message
                gate_state["ready"] = False
                gate_state["reason"] = "file_busy"
                win._poll_steam_live_status()
                self.assertFalse(win.btn_steam_apply.isEnabled())
                self.assertIn("localconfig.vdf", win.lbl_steam_gate.text())

                # Steam releases localconfig.vdf -> auto-poll turns gate green & enables Apply while preserving edits!
                gate_state["ready"] = True
                gate_state["reason"] = "ready"
                win._poll_steam_live_status()
                self.assertTrue(win.btn_steam_apply.isEnabled())
                self.assertEqual(win.lbl_steam_gate.property("gateState"), "ready")
                self.assertEqual(win.sp_steam_minutes.value(), 90)
                self.assertEqual(win.cmb_steam_codec.currentData(), "h264")
                self.assertEqual(win.ed_steam_rec_dir.text(), str(rec_dir))

                # Apply writes localconfig.vdf (both GameRecording and GameStream), creates backup, syncs folder, hides banner
                win.btn_steam_apply.click()
                self.assertTrue(win.steam_banner.isHidden())
                self.assertIn("Background ON", win.lbl_steam_status.text())
                self.assertIn("H.264", win.lbl_steam_status.text())
                self.assertEqual(win.cfg.recordings_dir, str(rec_dir))
                saved = sc.read_game_recording_settings(lc)
                self.assertEqual(saved.mode, sc.MODE_BACKGROUND)
                self.assertEqual(saved.background_minutes, 90)
                self.assertEqual(saved.video_bitrate, "preset_medium")
                self.assertEqual(saved.video_max_height, 1080)
                self.assertTrue(saved.hardware_encode)
                self.assertFalse(saved.enable_h265)
                self.assertEqual(saved.audio_option, sc.AUDIO_ALL_SYSTEM)
                self.assertTrue(saved.record_mic)
                self.assertTrue(saved.force_mic_mono)
                self.assertFalse(saved.mic_agc)
                self.assertEqual(saved.export_codec, sc.EXPORT_CODEC_H264)
                self.assertEqual(saved.background_record_path, str(rec_dir))
                self.assertTrue(any(bdir.glob("recording_settings_10000001_*.vdf.bak")))
                win.close()
        finally:
            gui_mod.list_steam_accounts = orig_list
            gui_mod.check_steam_write_ready = orig_ready_gui
            sc.check_steam_write_ready = orig_ready_sc
            gui_mod.save_config = orig_save_cfg
            gui_mod.set_autostart_enabled = orig_auto
            sc.steam_backup_dir = orig_backup_dir


if __name__ == "__main__":
    unittest.main()
