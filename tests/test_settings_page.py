"""The Settings tab: when Save and Apply are lit, what they write, and the look of the app."""
from __future__ import annotations

from dataclasses import replace
import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_MEDIA_BACKEND", "ffmpeg")

from PySide6.QtWidgets import QMessageBox

from apex_clipper import steam_config as sc
from tests.test_steam_config_and_setup import SAMPLE_LOCALCONFIG_NO_GR, SAMPLE_LOCALCONFIG_WITH_GR

YES, NO = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
SWITCH_ON = ('"1172470"\n\t\t\t{\n\t\t\t\t"enabled"\t\t"0"', '"1172470"\n\t\t\t{\n\t\t\t\t"enabled"\t\t"1"')
APEX_ON = SAMPLE_LOCALCONFIG_WITH_GR.replace(*SWITCH_ON)
STREAM = '\t"GameStream"\n\t{\n\t\t"HardwareVideoEncode"\t\t"%s"\n\t\t"EnableVideoH265"\t\t"%s"\n\t}\n'


def with_stream(text: str, encode: str, h265: str) -> str:
    return text.replace('\t"apps"\n', STREAM % (encode, h265) + '\t"apps"\n')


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


if __name__ == "__main__":
    unittest.main()
