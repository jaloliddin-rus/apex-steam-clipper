from __future__ import annotations

import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_MEDIA_BACKEND", "ffmpeg")

from PySide6.QtWidgets import QApplication, QDialog

import apex_clipper.gui as gui_mod
import apex_clipper.hardware as hw_mod
import apex_clipper.steam_config as sc
from apex_clipper.cache import SessionCache
from apex_clipper.config import AppConfig, default_output_dir, is_unc_or_device_path, load_config, save_config
from apex_clipper.detector import ApexDetector, ClipWindow, Event
from apex_clipper.steam import (
    SteamSession,
    _parse_mpd_details,
    detect_video_devices,
    probe_mp4_duration_fast,
    recordings_fingerprint,
    validate_recordings_folder,
)


class AuditRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication(sys.argv)

    def test_run_app_imports_under_isolated_mode(self) -> None:
        root = Path(__file__).resolve().parent.parent
        res = subprocess.run(
            [sys.executable, "-I", str(root / "run_app.py"), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_detector_lazy_ocr_and_rapidocr_flags(self) -> None:
        det = ApexDetector()
        self.assertIsNone(det._ocr)
        self.assertGreaterEqual(len(det._templates), 5)
        ocr = det.ensure_ocr()
        self.assertIsNotNone(ocr)
        self.assertFalse(getattr(ocr, "use_angle_cls", True))
        det_op = getattr(getattr(ocr, "text_detector", None), "preprocess_op", None)
        if det_op is not None and hasattr(det_op, "limit_type"):
            self.assertEqual(det_op.limit_type, "max")

    def test_ocr_thread_count_requires_hardware_permission(self) -> None:
        with patch("apex_clipper.detector.os") as system:
            system.cpu_count.return_value = 16
            detector = ApexDetector()
            detector.ensure_ocr()
            system.cpu_count.assert_not_called()
            self.assertEqual(detector._ocr_threads, 2)

            tuned = ApexDetector(allow_hardware_probe=True)
            system.cpu_count.assert_called_once_with()
            self.assertEqual(tuned._ocr_threads, 4)

    def test_cache_omits_opponent_text_and_handles_corrupt_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            cache = SessionCache(out)
            sess = SteamSession(
                folder=out,
                session_id="bg_1172470_20261217_120000",
                app_id="1172470",
                width=1920,
                height=1080,
                seg_duration=3.0,
                video_init=out / "init-stream0.m4s",
                video_chunks=[(1, out / "chunk-stream0-1.m4s")],
                audio_init=None,
                audio_chunks={},
            )
            win = ClipWindow(
                start_sec=0.0,
                end_sec=20.0,
                events=[Event(12.3, "knock", "KNOCKED DOWN SecretPlayerName", 0.9)],
            )
            cache.record(sess, speed_mode="accurate", windows=[win], clip_paths=[])
            raw_text = (out / ".clipper_state.json").read_text(encoding="utf-8")
            self.assertNotIn("SecretPlayerName", raw_text)
            self.assertNotIn('"text"', raw_text)

            # Corrupt entries & booleans must not crash load()
            (out / ".clipper_state.json").write_text(
                json.dumps(
                    {
                        "bool_entry": True,
                        "bad_dict": {"last_chunk_num": "not_an_int"},
                        "good_legacy": 42,
                    }
                ),
                encoding="utf-8",
            )
            cache2 = SessionCache(out)
            self.assertEqual(cache2.last_chunk("bool_entry"), -1)
            self.assertEqual(cache2.last_chunk("bad_dict"), -1)
            self.assertEqual(cache2.last_chunk("good_legacy"), 42)

    def test_mpd_utf8_bom_and_variable_segment_timeline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mpd = Path(tmp) / "session.mpd"
            xml = (
                "\ufeff<MPD><Period><AdaptationSet contentType='video'>"
                "<Representation width='1280' height='720'>"
                "<SegmentTemplate timescale='1000'>"
                "<SegmentTimeline>"
                "<S d='2000' r='1'/>"
                "<S d='5000'/>"
                "</SegmentTimeline>"
                "</SegmentTemplate>"
                "</Representation></AdaptationSet></Period></MPD>"
            )
            mpd.write_text(xml, encoding="utf-8")
            w, h, seg_dur, durs, has_dims = _parse_mpd_details(mpd)
            self.assertEqual((w, h), (1280, 720))
            self.assertTrue(has_dims)
            self.assertAlmostEqual(seg_dur, 2.0)
            self.assertEqual(durs, (2.0, 2.0, 5.0))

            sess = SteamSession(
                folder=Path(tmp),
                session_id="bg_1172470_20261217_120000",
                app_id="1172470",
                width=w,
                height=h,
                seg_duration=seg_dur,
                video_init=Path(tmp) / "init-stream0.m4s",
                video_chunks=[(i, Path(tmp) / f"chunk-stream0-{i}.m4s") for i in range(3)],
                audio_init=None,
                audio_chunks={},
                chunk_durations=durs,
                mpd_has_dims=has_dims,
            )
            self.assertAlmostEqual(sess.duration_sec, 9.0)
            self.assertAlmostEqual(sess.chunk_start_sec(2), 4.0)
            self.assertEqual(sess.chunk_index_for_time(4.5), 2)

    def test_unc_blocking_and_subfolder_checklist_accuracy(self) -> None:
        self.assertTrue(is_unc_or_device_path(r"\\server\share\clips"))
        self.assertTrue(is_unc_or_device_path("//server/share/clips"))
        self.assertTrue(is_unc_or_device_path(r"\\?\UNC\server\share"))
        self.assertEqual(validate_recordings_folder("//server/share").status, "invalid")
        self.assertEqual(validate_recordings_folder(r"\\server\share").status, "invalid")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "SteamRec"
            (root / "video").mkdir(parents=True)
            (root / "gamerecording.pb").write_bytes(b"pb")
            res = validate_recordings_folder(str(root / "video"))
            self.assertEqual(res.status, "subfolder")
            # Checklist must reflect the selected subfolder (video/), NOT false checkmarks from parent
            self.assertFalse(res.has_video_dir)
            self.assertFalse(res.has_gamerecording_pb)

            # FirstRunSetupDialog must disable Save when status == subfolder
            orig_list = gui_mod.list_steam_accounts
            gui_mod.list_steam_accounts = lambda steam_path=None: []
            try:
                dlg = gui_mod.FirstRunSetupDialog(str(root / "video"), is_first_run=True)
                self.assertFalse(dlg.btn_save.isEnabled())
                dlg.close()
            finally:
                gui_mod.list_steam_accounts = orig_list

    def test_vdf_crlf_preservation_duplicate_keys_inline_brace_and_validation(self) -> None:
        crlf_vdf = (
            '"UserLocalConfigStore"\r\n'
            '{\r\n'
            '\t"GameRecording"\r\n'
            '\t{\r\n'
            '\t\t"BackgroundRecordMode"\t\t"0"\r\n'
            '\t\t"BackgroundRecordMode"\t\t"2"\r\n'
            '\t\t"BackgroundRecordPath"\t\t"D:\\\\Old" }\r\n'
            '}\r\n'
        )
        cfg = sc.SteamGameRecordingSettings(mode=sc.MODE_BACKGROUND, background_minutes=60, background_record_path="")
        updated = sc.apply_game_recording_to_vdf_text(crlf_vdf, cfg)
        self.assertIn("\r\n", updated)
        # All duplicate BackgroundRecordMode entries collapsed to one updated entry
        self.assertEqual(updated.count("BackgroundRecordMode"), 1)
        reparsed = sc.read_game_recording_from_text(updated)
        self.assertEqual(reparsed.mode, sc.MODE_BACKGROUND)
        self.assertEqual(reparsed.background_record_path, "")

        # Reject NUL byte, quotes, UNC path, and deep nesting
        for bad_path in ('D:\\Rec\x00evil', '"D:\\Rec"', "//server/share"):
            with self.assertRaises(sc.VdfParseError):
                sc.apply_game_recording_to_vdf_text(
                    crlf_vdf,
                    sc.SteamGameRecordingSettings(mode=sc.MODE_BACKGROUND, background_record_path=bad_path),
                )

        deep_vdf = '"UserLocalConfigStore" ' + ('{ "a" ' * 70) + '"v"' + (' }' * 70)
        with self.assertRaises(sc.VdfParseError):
            sc.read_game_recording_from_text(deep_vdf)

    def test_vdf_write_preserves_crlf_rejects_bad_utf8_and_prunes_backups(self) -> None:
        orig_ready = sc.check_steam_write_ready
        sc.check_steam_write_ready = lambda _p: (True, "ready")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                bdir = tp / "backups"
                bdir.mkdir()
                old_full_copy = bdir / "localconfig_10000001_20260101_010000.vdf.bak"
                other_account = bdir / "recording_settings_20000002_20260101_010000.vdf.bak"
                for path in (old_full_copy, other_account):
                    path.touch()
                    os.utime(path, (1, 1))
                lc = tp / "localconfig.vdf"
                crlf_raw = '"UserLocalConfigStore"\r\n{\r\n\t"Broadcast"\r\n\t{\r\n\t\t"Permissions"\t\t"1"\r\n\t}\r\n}\r\n'
                lc.write_bytes(crlf_raw.encode("utf-8"))
                acc = sc.SteamAccount(account_id="10000001", localconfig_path=lc, default_recordings_dir=tp / "gr")

                # Perform 12 rapid writes -> must keep unique backups and prune to 10
                for mins in range(30, 42):
                    sc.write_game_recording_settings(
                        acc,
                        sc.SteamGameRecordingSettings(mode=sc.MODE_BACKGROUND, background_minutes=mins),
                        backup_dir=bdir,
                    )
                self.assertIn(b"\r\n", lc.read_bytes())
                self.assertEqual(len(list(bdir.glob("recording_settings_10000001_*.vdf.bak"))), 10)
                self.assertTrue(old_full_copy.exists() and other_account.exists())  # only the player deletes these

                # Non-UTF-8 bytes in localconfig.vdf must raise VdfParseError cleanly
                lc.write_bytes(b'"UserLocalConfigStore"\r\n{\r\n\t"Bad"\t\t"\xff\xfe"\r\n}\r\n')
                with self.assertRaises(sc.VdfParseError):
                    sc.write_game_recording_settings(
                        acc,
                        sc.SteamGameRecordingSettings(mode=sc.MODE_BACKGROUND, background_minutes=60),
                        backup_dir=bdir,
                    )
        finally:
            sc.check_steam_write_ready = orig_ready

    def test_config_rejects_unc_and_persists_auto_watch_paused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "recordings_dir": "//attacker/share/rec",
                        "output_dir": r"\\attacker\share\out",
                        "auto_watch_paused": True,
                    }
                ),
                encoding="utf-8",
            )
            loaded = load_config(cfg_file)
            self.assertFalse(is_unc_or_device_path(loaded.recordings_dir))
            self.assertFalse(is_unc_or_device_path(loaded.output_dir))
            self.assertTrue(loaded.auto_watch_paused)

            save_config(loaded, cfg_file)
            self.assertTrue(load_config(cfg_file).auto_watch_paused)

    def test_gui_rolling_tag_regex_setup_guide_preserves_custom_and_light_qss(self) -> None:
        # Rolling-buffer _c00123_ filenames must match _TAG_RE
        m = gui_mod._TAG_RE.match("apex_20261217_120000_c00123_01m15s_2knocks_1elim")
        self.assertIsNotNone(m)
        assert m is not None
        self.assertEqual(m.group(4), "2knocks_1elim")

        # Light stylesheet must include checkmark icon & :disabled rules
        self.assertIn("check_white.png", gui_mod.LIGHT_STYLESHEET)
        self.assertIn("QCheckBox:disabled", gui_mod.LIGHT_STYLESHEET)
        self.assertIn("QLineEdit:disabled", gui_mod.LIGHT_STYLESHEET)

        # Default detect_video_devices() must be fail-closed (no hardware probe)
        devs = detect_video_devices()
        self.assertFalse(any(k.startswith("d3d11va:") for k, _ in devs))

        # _run_setup_guide turning on hardware detection must NOT wipe custom pre_sec/post_sec/notify_on_clips
        orig_list = gui_mod.list_steam_accounts
        orig_save = gui_mod.save_config
        orig_auto = gui_mod.set_autostart_enabled
        orig_exec = gui_mod.FirstRunSetupDialog.exec
        orig_sel = gui_mod.FirstRunSetupDialog.selected_dir
        orig_hw = gui_mod.FirstRunSetupDialog.allow_hardware_detection
        gui_mod.list_steam_accounts = lambda steam_path=None: []
        gui_mod.save_config = lambda cfg, path=None: Path("dummy")
        gui_mod.set_autostart_enabled = lambda enabled, reg_name="ApexClipper": None
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cfg = AppConfig(
                    recordings_dir=tmp,
                    output_dir=tmp,
                    pre_sec=33.0,
                    post_sec=19.0,
                    notify_on_clips=False,
                    first_run_completed=True,
                    allow_hardware_detection=False,
                )
                win = gui_mod.MainWindow(cfg, start_worker=False)
                gui_mod.FirstRunSetupDialog.exec = lambda self: QDialog.DialogCode.Accepted
                gui_mod.FirstRunSetupDialog.selected_dir = lambda self: tmp
                gui_mod.FirstRunSetupDialog.allow_hardware_detection = lambda self: True
                win._run_setup_guide()
                self.assertEqual(win.cfg.pre_sec, 33.0)
                self.assertEqual(win.cfg.post_sec, 19.0)
                self.assertFalse(win.cfg.notify_on_clips)
                self.assertTrue(win.cfg.allow_hardware_detection)

                # Revoking hardware permission resets d3d11va:* to auto
                win.cmb_device.addItem("GPU 0", "d3d11va:0")
                win.cmb_device.setCurrentIndex(win.cmb_device.findData("d3d11va:0"))
                win.cb_allow_hw_detect.setChecked(False)
                self.assertEqual(win.cfg.decode_device, "auto")
                win.close()
        finally:
            gui_mod.list_steam_accounts = orig_list
            gui_mod.save_config = orig_save
            gui_mod.set_autostart_enabled = orig_auto
            gui_mod.FirstRunSetupDialog.exec = orig_exec
            gui_mod.FirstRunSetupDialog.selected_dir = orig_sel
            gui_mod.FirstRunSetupDialog.allow_hardware_detection = orig_hw

    def test_probe_mp4_duration_fast_v0_and_v1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Minimal valid MP4 with mvhd version 0 (timescale=1000, duration=32500 -> 32.5s)
            mvhd_v0 = bytes([0, 0, 0, 0]) + (b"\x00" * 8) + struct.pack(">II", 1000, 32500) + (b"\x00" * 4)
            mvhd_box0 = struct.pack(">I4s", 8 + len(mvhd_v0), b"mvhd") + mvhd_v0
            moov_box0 = struct.pack(">I4s", 8 + len(mvhd_box0), b"moov") + mvhd_box0
            ftyp_box = struct.pack(">I4s", 16, b"ftyp") + b"isom\x00\x00\x00\x00"
            p0 = Path(tmp) / "v0.mp4"
            p0.write_bytes(ftyp_box + moov_box0)
            self.assertAlmostEqual(probe_mp4_duration_fast(p0), 32.5, places=3)

            # Minimal valid MP4 with mvhd version 1 (timescale=90000, duration=4050000 -> 45.0s)
            mvhd_v1 = bytes([1, 0, 0, 0]) + (b"\x00" * 16) + struct.pack(">IQ", 90000, 4050000) + (b"\x00" * 4)
            mvhd_box1 = struct.pack(">I4s", 8 + len(mvhd_v1), b"mvhd") + mvhd_v1
            moov_box1 = struct.pack(">I4s", 8 + len(mvhd_box1), b"moov") + mvhd_box1
            p1 = Path(tmp) / "v1.mp4"
            p1.write_bytes(ftyp_box + moov_box1)
            self.assertAlmostEqual(probe_mp4_duration_fast(p1), 45.0, places=3)

    def test_recordings_fingerprint_and_cached_size_mb(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sess_dir = root / "video" / "bg_1172470_20261217_120000"
            sess_dir.mkdir(parents=True)
            mpd = sess_dir / "session.mpd"
            mpd.write_text("<MPD/>", encoding="utf-8")
            cache_p = root / ".clipper_state.json"

            fp1 = recordings_fingerprint(root, cache_p)
            fp2 = recordings_fingerprint(root, cache_p)
            self.assertEqual(fp1, fp2)

            # Updating cache file changes fingerprint
            cache_p.write_text("{}", encoding="utf-8")
            fp3 = recordings_fingerprint(root, cache_p)
            self.assertNotEqual(fp1, fp3)

            sess = SteamSession(
                folder=sess_dir,
                session_id="bg_1172470_20261217_120000",
                app_id="1172470",
                width=1920,
                height=1080,
                seg_duration=3.0,
                video_init=sess_dir / "init-stream0.m4s",
                video_chunks=[],
                audio_init=None,
                audio_chunks={},
                cached_size_bytes=5 * 1024 * 1024,
            )
            self.assertAlmostEqual(sess.size_mb, 5.0, places=3)

    def test_modern_igpu_and_no_encoder_gpu_recommendations(self) -> None:
        # AMD 780M / Intel Arc Graphics with 4 GB UMA VRAM must stay entry tier (not discrete mid/high)
        amd_apu = hw_mod.HardwareProfile(
            gpu_name="AMD Radeon(TM) 780M Graphics",
            gpu_vendor_id=0x1002,
            gpu_vram_mb=4096,
            has_hardware_gpu=True,
            is_discrete_gpu=True,  # even if flagged True, gpu_tier checks _looks_like_integrated_gpu
        )
        self.assertTrue(hw_mod._looks_like_integrated_gpu(amd_apu.gpu_name))
        self.assertEqual(amd_apu.gpu_tier, "entry")

        intel_igpu = hw_mod.HardwareProfile(
            gpu_name="Intel(R) Arc(TM) Graphics",
            gpu_vendor_id=0x8086,
            gpu_vram_mb=4096,
            has_hardware_gpu=True,
            is_discrete_gpu=False,
        )
        self.assertTrue(hw_mod._looks_like_integrated_gpu(intel_igpu.gpu_name))
        self.assertEqual(intel_igpu.gpu_tier, "entry")

        # Discrete GPUs without hardware video encoders must NOT get hardware_encode or H.265
        for no_enc_name in ("AMD Radeon RX 6400", "NVIDIA GeForce GT 1030", "NVIDIA GeForce MX350"):
            hw = hw_mod.HardwareProfile(
                gpu_name=no_enc_name,
                gpu_vram_mb=4096,
                has_hardware_gpu=True,
                is_discrete_gpu=True,
                cpu_threads=8,
                ram_gb=16.0,
            )
            self.assertFalse(hw.has_hardware_encoder, no_enc_name)
            st, _ = sc.recommend_steam_recording_settings(hw)
            self.assertFalse(st.hardware_encode, no_enc_name)
            self.assertFalse(st.enable_h265, no_enc_name)

    def test_custom_steam_userdata_output_dir_and_deferred_gui_load(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            custom_steam_gr = Path(tmp) / "Valve" / "userdata" / "10000001" / "gamerecordings"
            custom_steam_gr.mkdir(parents=True)
            out = default_output_dir(str(custom_steam_gr))
            self.assertNotIn("userdata", out.lower())

            # Deferred initial load skips refresh_clips/refresh_sessions until shown, and _on_clip_saved adds incrementally
            orig_list = gui_mod.list_steam_accounts
            gui_mod.list_steam_accounts = lambda steam_path=None: []
            try:
                out_dir = Path(tmp) / "clips"
                out_dir.mkdir()
                clip_p = out_dir / "apex_20261217_120000_00m10s_knock.mp4"
                clip_p.write_bytes(b"\x00" * 1024)
                cfg = AppConfig(recordings_dir=tmp, output_dir=str(out_dir), first_run_completed=True)
                win = gui_mod.MainWindow(cfg, start_worker=False, defer_initial_load=True)
                self.assertFalse(win._initial_ui_loaded)
                self.assertEqual(win.clip_list.count(), 0)

                # Once marked loaded, _on_clip_saved inserts the new clip incrementally
                win._initial_ui_loaded = True
                win._on_clip_saved(str(clip_p))
                self.assertEqual(win.clip_list.count(), 1)
                self.assertIn(str(clip_p), win._clip_items)
                win.close()
            finally:
                gui_mod.list_steam_accounts = orig_list


if __name__ == "__main__":
    unittest.main()
