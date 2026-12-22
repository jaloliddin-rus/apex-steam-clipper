"""Names of clips and recordings, and what the player reads instead of them."""
from datetime import timedelta, timezone
import unittest
from unittest.mock import patch

from apex_clipper import clip_info
from apex_clipper.clip_info import event_label, parse_clip_name, recording_label, recording_start, when_text


class ClipInfoTests(unittest.TestCase):
    def test_names_tell_place_and_events(self):
        for name, recording, start, counts, title, score in (
            ("apex_20261221_220611_c02499_46m10s_wipe_2knocks_elim.mp4", "20261221_220611", 7494.0,
             {"squad_wipe": 1, "knock": 2, "elimination": 1}, "Squad wipe + 2 knocks + elim", 11),
            ("apex_20261218_224654_100m03s_3knocks_3elims_2assists", "20261218_224654", 6003.0,
             {"knock": 3, "elimination": 3, "assist": 2}, "3 knocks + 3 elims + 2 assists", 14),
            ("apex_20261217_143012_2_00m16s_2wipe_new.mp4", "20261217_143012_2", 16.0, {"squad_wipe": 2}, "2 squad wipes", 8),
            ("apex_20261217_143012_00m16s_2wipe_new2.mp4", "20261217_143012", 16.0, {"squad_wipe": 2}, "2 squad wipes", 8),
            ("apex_20261217_143012_00m16s_assist.mp4", "20261217_143012", 16.0, {"assist": 1}, "Assist", 1),
            ("apex_20261217_143012_00m16s_highlight.mp4", "20261217_143012", 16.0, {}, "Highlight", 0),
        ):
            with self.subTest(name=name):
                info = parse_clip_name(name)
                self.assertEqual((info.recording, info.start_sec, info.counts), (recording, start, counts))
                self.assertEqual((info.title, info.score), (title, score))

    def test_other_files_are_not_understood(self):
        for name in ("my own.mp4", "apex_20261217_143012.mp4", "apex_20261217_00m16s_knock.mp4", ".apex_20261217_143012_00m16s_knock.1.2.part"):
            self.assertIsNone(parse_clip_name(name))

    def test_times_are_shown_in_local_time(self):
        class InDubai(clip_info.datetime):
            def astimezone(self, tz=None):
                return super().astimezone(tz or timezone(timedelta(hours=4)))

        with patch.object(clip_info, "datetime", InDubai):
            self.assertEqual(recording_label("bg_1172470_20261221_220611"), "22 Dec, 02:06")
            self.assertEqual(recording_label("2026-12-21_22-06-11"), "22 Dec, 02:06")
            self.assertEqual(when_text(parse_clip_name("apex_20261221_220611_c02499_46m10s_knock.mp4").start), "22 Dec, 04:11")
            self.assertEqual(when_text(parse_clip_name("apex_20261231_235000_10m30s_knock.mp4").start), "1 Jan, 04:00")

    def test_names_without_a_real_time(self):
        self.assertEqual(recording_label("session"), "session")
        self.assertIsNone(recording_start("bg_1172470_20269921_220611"))
        self.assertIsNone(parse_clip_name("apex_20269921_220611_00m16s_knock.mp4").start)

    def test_event_labels(self):
        self.assertEqual([event_label(k) for k in ("squad_wipe", "elimination", "other")], ["Squad wipe", "Elim", "Other"])


if __name__ == "__main__":
    unittest.main()
