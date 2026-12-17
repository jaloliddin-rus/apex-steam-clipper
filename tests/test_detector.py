import unittest

from apex_clipper.detector import ApexDetector, Event, classify_banner_text, merge_events


class DetectorTests(unittest.TestCase):
    def test_banner_regexes_classify_and_reject_expected_lines(self):
        self.assertEqual(classify_banner_text("KNOCKED DOWN"), "knock")
        self.assertEqual(classify_banner_text("RE-KNOCKED"), "knock")
        self.assertEqual(classify_banner_text("ELIMINATED"), "elimination")
        self.assertEqual(classify_banner_text("SQUAD WIPE"), "squad_wipe")
        self.assertIsNone(classify_banner_text("ELIMINATED BY AN ENEMY"))
        self.assertIsNone(classify_banner_text("LOW AMMO"))

    def test_merge_ocr_lines_groups_side_by_side_boxes(self):
        boxes = [
            ([[10, 10], [38, 10], [38, 22], [10, 22]], "KNOCKED", 0.9),
            ([[42, 10], [66, 10], [66, 22], [42, 22]], "DOWN", 0.8),
            ([[10, 50], [45, 50], [45, 62], [10, 62]], "ELIMINATED", 0.7),
        ]

        merged = ApexDetector._merge_ocr_lines(boxes, 0.55)
        self.assertEqual([line for line, _score in merged], ["KNOCKED DOWN", "ELIMINATED"])
        self.assertAlmostEqual(merged[0][1], 0.85)
        self.assertAlmostEqual(merged[1][1], 0.7)

    def test_merge_events_deduplicates_and_merges_windows(self):
        events = [
            Event(30.0, "elimination", "ELIMINATED Rival", 0.9),
            Event(8.0, "knock", "KNOCKED DOWN Rival", 0.8),
            Event(5.0, "knock", "KNOCKED DOWN Rival", 0.8),
            Event(90.0, "squad_wipe", "SQUAD WIPE", 0.95),
        ]

        windows = merge_events(
            events,
            duration_sec=100.0,
            merge_gap=25.0,
            pre_sec=10.0,
            post_sec=5.0,
            dedupe_sec=4.0,
        )

        self.assertEqual(len(windows), 2)
        self.assertEqual((windows[0].start_sec, windows[0].end_sec), (0.0, 35.0))
        self.assertEqual([event.time_sec for event in windows[0].events], [5.0, 30.0])
        self.assertEqual((windows[1].start_sec, windows[1].end_sec), (80.0, 95.0))

    def test_merge_events_fuzzy_dedupes_noisy_ocr_same_knock(self):
        # Noisy OCR variants of a 3-knock fight (synthetic player names)
        noisy_cached = [
            Event(32.0, "knock", "KNOCKEDDOWNFALCON+150", 0.85),
            Event(33.0, "knock", "KNOCKEDDOWN BALCON +150", 0.86),
            Event(46.0, "knock", "KNOCKEDDOWNCIHO 150公", 0.79),
            Event(47.0, "knock", "KNOCKEDDOWNCIPHE+150", 0.84),
            Event(57.0, "knock", "RE-KNOCKED CIPHER", 0.87),
        ]
        wins = merge_events(noisy_cached, duration_sec=63.0)
        self.assertEqual(len(wins), 1)
        self.assertEqual(wins[0].summary_tag(), "3knocks")

        # Fade-in partial OCR variants
        noisy_fadein = [
            Event(17.0, "knock", "KNOCKEDDOWNALCON+150个", 0.82),
            Event(18.0, "knock", "KNOCKED DOWN FALCON+150", 0.88),
            Event(31.0, "knock", "KNOCKED DOWNCIP +150个", 0.79),
            Event(32.0, "knock", "KNOCKED DOWN CIPH_+150", 0.84),
            Event(43.0, "knock", "RE-KNOCKED CIPH_R", 0.84),
            Event(44.0, "knock", "RE-KNOCKEDCIPHER", 0.87),
        ]
        wins2 = merge_events(noisy_fadein, duration_sec=48.0)
        self.assertEqual(len(wins2), 1)
        self.assertEqual(wins2[0].summary_tag(), "3knocks")

        # Distinct rapid knocks within 4s must still stay separate
        rapid_distinct = [
            Event(10.0, "knock", "KNOCKED DOWN WraithMain", 0.9),
            Event(12.0, "knock", "KNOCKED DOWN OctaneGod", 0.9),
        ]
        wins3 = merge_events(rapid_distinct, duration_sec=60.0)
        self.assertEqual(len(wins3), 1)
        self.assertEqual(wins3[0].summary_tag(), "2knocks")


if __name__ == "__main__":
    unittest.main()
