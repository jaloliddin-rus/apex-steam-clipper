import unittest

import numpy as np

from apex_clipper.detector import (
    APEX_FEED_ROI_NORM,
    SPECTATE_STRIP_NORM,
    ApexDetector,
    ClipWindow,
    Event,
    classify_banner_text,
    is_spectating,
    merge_events,
)


def tag(*events: Event) -> str:
    return "+".join(w.summary_tag() for w in merge_events(list(events), duration_sec=1000.0))


def knock(t: float, name: str, x: int = -1) -> Event:
    return Event(t, "knock", f"KNOCKED DOWN {name} +150", 0.9, x)


def assist(t: float, name: str, x: int = -1, word: str = "KNOCKED DOWN") -> Event:
    return Event(t, "assist", f"ASSIST, {word} {name} +1OO", 0.9, x)


class AssistTextTests(unittest.TestCase):
    def test_assist_lines_and_their_cut_off_forms(self):
        for text in (
            "ASSIST, KNOCKED DOWN NOVAFOX + 1OO",
            "ASS1STKN0CKEDD0WNNOVAFOX+100",
            "ASSISIKNOCKEDDOWN[QUIL]NOVAFOX+IDO",
            "ASSIST. KNOCEODO NOVAFOX+100",
            "ASSIST, RE-KNOCKED NOVAFOX",
            "ASSIST,ELIMINATION [QUIL] NOVAFOX",
            "ASSIST, ELIMINATED NOVAFOX",
            "ASSIST, KILLED NOVAFOX",
            "SSISTKNOCKEDDOWNNOVAFOX+1OO",
            "SIST, KNOCKED DOWN NOVAFOX",
            "IST,KNOCKED DOWN NOVAFOX",
            "ST.KNOCKEDDOWNNOVAFOX",
            "SSIST,ELIMINATED NOVAFOX",
            "SSIST, RE-KNOCKED NOVAFOX",
        ):
            self.assertEqual(classify_banner_text(text), "assist", text)

    def test_scan_area_holds_the_whole_word_assist(self):
        # The longest assist banner in real 1080p recordings starts 594 px from the left
        self.assertLess(APEX_FEED_ROI_NORM[0] * 1920, 590)

    def test_own_banners_and_rejected_lines_stay_as_they_were(self):
        self.assertEqual(classify_banner_text("KNOCKED DOWN ASSISTQUEEN +150"), "knock")
        self.assertEqual(classify_banner_text("KNOCKED DOWN FROST +150"), "knock")
        self.assertEqual(classify_banner_text("GHOST KNOCKED DOWN NOVAFOX"), "knock")
        self.assertEqual(classify_banner_text("ELIMINATED NOVAFOX"), "elimination")
        self.assertEqual(classify_banner_text("SQUADWIPE+100"), "squad_wipe")
        for text in (
            "KILLS / ASSISTS / KNOCKS",
            "ASSISTS 3",
            "ASSIST, KNOCKED DOWN BY NOVAFOX",
            "KNOCKED DOWN BY NOVAFOX",
            "ELIMINATED BY NOVAFOX",
            "SQUAD ELIMINATED",
            "KNOCKDOWN SHIELD",
            "SPECTATING NOVAFOX",
        ):
            self.assertIsNone(classify_banner_text(text), text)

    def test_assists_come_last_in_the_label(self):
        def label(*kinds: str) -> str:
            return ClipWindow(0.0, 1.0, [Event(0.0, k, "", 0.9) for k in kinds]).summary_tag()

        self.assertEqual(label("assist"), "assist")
        self.assertEqual(label("assist", "assist"), "2assists")
        self.assertEqual(label("assist", "elimination", "knock", "assist", "squad_wipe"), "wipe_knock_elim_2assists")


class SameBannerTests(unittest.TestCase):
    def test_same_place_is_one_banner_even_if_the_name_is_misread(self):
        self.assertEqual(tag(knock(15, "NOVAFOX77", 189), knock(16, "QLTREE5T", 189), knock(17, "4", 188)), "knock")
        elims = [Event(t, "elimination", f"ELIMINATED{n}", 0.9, 288) for t, n in ((21, "IUWERS41"), (22, "NOVAFOX"))]
        self.assertEqual(tag(*elims), "elim")
        self.assertEqual(tag(assist(15, "NOVAFOX", 200), assist(16, "IUWERS41", 201)), "assist")

    def test_two_players_three_seconds_apart_with_an_unreadable_second_name(self):
        self.assertEqual(tag(knock(16, "NOVAFOX", 202), knock(17, "NOVAFOX", 203), knock(20, "", 227)), "2knocks")

    def test_name_decides_when_a_position_is_unknown_or_moved(self):
        self.assertEqual(tag(knock(16, "NOVAFOX", 202), knock(17, "")), "knock")
        self.assertEqual(tag(knock(16, "NOVAFOX", 202), knock(17, "BRAMBLETOE")), "2knocks")
        self.assertEqual(tag(knock(16, "NOVAFOX", 202), Event(18, "knock", "RE-KNOCKED NOVAFOX", 0.9, 240)), "knock")

    def test_position_found_in_a_later_frame_is_used(self):
        frames = (knock(15, "NOVAFOX"), knock(16, "NOVAFOX", 202), knock(17, "NOVAFOX"), knock(18, "IUWERS41", 202))
        self.assertEqual(tag(*frames), "knock")

    def test_knock_and_elimination_at_the_same_place_are_two_banners(self):
        elim = Event(17, "elimination", "ELIMINATED [QUIL] FROST", 0.9, 202)
        self.assertEqual(tag(knock(15, "NOVAFOX", 202), elim), "knock_elim")

    def test_same_place_long_after_is_a_new_banner(self):
        self.assertEqual(tag(knock(16, "NOVAFOX", 202), knock(22, "QUILLON", 202)), "2knocks")

    def test_assist_word_lost_in_one_frame_is_still_one_assist(self):
        lost = knock(15, "[QUIL] NOVAFOX", 146)
        self.assertEqual(tag(lost, assist(16, "[QUIL] NOVAFOX", 145)), "assist")
        self.assertEqual(tag(assist(14, "[QUIL] NOVAFOX", 145), lost, assist(16, "IUWERS41", 146)), "assist")
        self.assertEqual(tag(assist(14, "[QUIL] NOVAFOX", 145), lost), "assist")
        self.assertEqual(tag(lost, assist(16, "[QUIL] NOVAFOX", 145), assist(17, "[QUIL] NOVAFOX")), "assist")

    def test_own_knock_next_to_an_assist_is_kept(self):
        self.assertEqual(tag(knock(15, "NOVAFOX", 202), assist(17, "QUILLON", 240)), "knock_assist")
        # A teammate finishes the player you knocked
        self.assertEqual(tag(knock(15, "NOVAFOX", 202), assist(17, "NOVAFOX", 300, "ELIMINATION")), "knock_assist")

    def test_misread_assist_points_do_not_make_two_names_alike(self):
        self.assertEqual(tag(assist(15, "KV", 280), assist(17, "VEK", 270)), "2assists")

    def test_the_word_elimination_does_not_make_two_names_alike(self):
        elims = assist(15, "KV", 280, "ELIMINATION"), assist(17, "QUILLON", 240, "ELIMINATION")
        self.assertEqual(tag(*elims), "2assists")


class KeywordPositionTests(unittest.TestCase):
    def test_position_comes_from_the_template_of_the_word_that_was_read(self):
        det = ApexDetector()
        for name, text, kind, x in (
            ("knocked_down", "KNOCKED DOWN NOVAFOX +150", "knock", 220),
            ("re_knocked", "RE-KNOCKED NOVAFOX", "knock", 220),
            ("eliminated", "ELIMINATED KILLJOY", "elimination", 220),
            ("killed", "KILLED NOVAFOX", "elimination", 220),
            ("squad_wipe", "SQUADWIPE+100", "squad_wipe", 220),
            ("knocked_down", "ASSIST, KNOCKED DOWN NOVAFOX +100", "assist", 220),
            # The word is not found in the picture: better no position than a wrong one
            ("eliminated", "KNOCKED DOWN NOVAFOX +150", "knock", -1),
        ):
            tpl = det._templates[name]
            crop = np.zeros((168, 806, 3), np.uint8)
            crop[71 : 71 + tpl.shape[0], 220 : 220 + tpl.shape[1]] = tpl[:, :, None]
            box = [[220, 71], [500, 71], [500, 95], [220, 95]]
            det._ocr = lambda _img, text=text: ([[box, text, 0.9]], None)
            det._prev_gray_by_stream.clear()
            events = det.detect_frame(1.0, crop)
            self.assertEqual([(e.kind, e.x) for e in events], [(kind, x)], text)


def spectate_strip(frame_h: int = 1080, frame_w: int = 1920, color=(255, 44, 14), bar: bool = True) -> np.ndarray:
    """The checked part of a frame with game picture, name plate with a colored top edge, black bar."""
    s = frame_h / 1080.0
    top = int(SPECTATE_STRIP_NORM[1] * frame_h) & ~1
    frame = np.zeros((frame_h, frame_w, 3), np.uint8)
    frame[top:] = np.random.default_rng(1).integers(60, 200, (frame_h - top, frame_w, 3), dtype=np.uint8)
    if bar:
        frame[round(1016 * s) :] = 0
    if color is not None:
        left, right = round(frame_w / 2 - 165 * s), round(frame_w / 2 + 165 * s)
        frame[round(970 * s) : round(1016 * s), left:right] = 8
        frame[round(970 * s) : round(977 * s), left:right] = color[::-1]
    return frame[top:]


class SpectatingTests(unittest.TestCase):
    def test_name_plate_on_the_black_bar_means_spectating(self):
        for color in ((255, 44, 14), (130, 173, 16), (230, 150, 30), (38, 176, 173)):
            self.assertTrue(is_spectating(spectate_strip(color=color)), color)

    def test_works_for_other_screen_sizes(self):
        for h, w in ((720, 1280), (1440, 2560), (2160, 3840), (1080, 2560), (1440, 3440)):
            self.assertTrue(is_spectating(spectate_strip(h, w)), (h, w))
            self.assertFalse(is_spectating(spectate_strip(h, w, color=None)), (h, w))

    def test_own_play_is_never_spectating(self):
        # Inventory, map, champion and death screens: black bar, no plate
        self.assertFalse(is_spectating(spectate_strip(color=None)))
        self.assertFalse(is_spectating(spectate_strip(color=(150, 150, 150))))
        # Very dark scene
        self.assertFalse(is_spectating(np.zeros((119, 1920, 3), np.uint8)))
        # Colored line without the bar
        self.assertFalse(is_spectating(spectate_strip(bar=False)))
        # The plate's place is only partly one color
        broken = spectate_strip()
        broken[:, 960:] = spectate_strip(color=None)[:, 960:]
        self.assertFalse(is_spectating(broken))


if __name__ == "__main__":
    unittest.main()
