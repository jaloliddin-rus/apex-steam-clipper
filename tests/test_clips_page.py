"""The Clips page: cards, stars, order and filters, event marks, pictures, seek bar, keys, deleting and the empty page."""
from contextlib import ExitStack
from datetime import datetime, timedelta
from functools import cache
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_MEDIA_BACKEND", "ffmpeg")

import imageio_ffmpeg
from PySide6.QtCore import QEvent, QFile, QPoint, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QHelpEvent, QImage
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit, QMessageBox, QPushButton, QSpinBox, QStyle, QStyleOptionSlider, QSystemTrayIcon

from apex_clipper import clip_widgets, gui, steam
from apex_clipper.cache import StarredClips
from apex_clipper.clip_info import recording_label, recording_start, when_text
from apex_clipper.config import AppConfig

LEFT = Qt.MouseButton.LeftButton
PATH = Qt.ItemDataRole.UserRole
State = QMediaPlayer.PlaybackState
NEW, OLD = "2026-12-21_22-06-11", "2026-12-20_20-00-00"  # two sessions


def ffmpeg(*args: str) -> None:
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-v", "error", *args], check=True, timeout=120)


@cache
def video() -> Path:
    """12 seconds with sound. The picture gets brighter all the time."""
    folder = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(folder.cleanup)
    path = Path(folder.name) / "video.mp4"
    ffmpeg("-f", "lavfi", "-i", "nullsrc=s=64x64:r=25:d=12,geq=lum=16+15*T:cb=128:cr=128",
           "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=48000", "-t", "12", "-c:v", "libx264", "-threads", "1",
           "-g", "25", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path))
    return path


def second_in(picture: QImage) -> float:
    """Which second of the video this is."""
    return round(picture.pixelColor(20, 20).lightness() * 219 / 255 / 15, 1) if not picture.isNull() else -1.0


def contrast(a: str | QColor, b: str | QColor) -> float:
    def light(color):
        parts = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in QColor(color).getRgbF()[:3]]
        return 0.2126 * parts[0] + 0.7152 * parts[1] + 0.0722 * parts[2]

    dark, bright = sorted((light(a), light(b)))
    return (bright + 0.05) / (dark + 0.05)


class PageTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        stack.enter_context(patch.dict(os.environ, {"APPDATA": str(self.root / "appdata")}))
        stack.enter_context(patch.object(gui, "list_steam_accounts", return_value=[]))
        stack.enter_context(patch.object(QSystemTrayIcon, "showMessage"))
        self.warning = stack.enter_context(patch.object(QMessageBox, "warning"))
        self.question = stack.enter_context(
            patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes)
        )
        self.clips = self.root / "clips"
        self.thumbs = self.clips / ".thumbs"
        self.thumbs.mkdir(parents=True)
        self.lengths, self.silent = {}, {}

    def add(self, name, folder="", *, length=None, silent=False, mtime=1_700_000_000, playable=False):
        """A clip in the clips folder. Without playable the file holds nothing useful."""
        path = self.clips / folder / name
        path.parent.mkdir(exist_ok=True)
        if playable:
            shutil.copyfile(video(), path)
            length = 12.0
        else:
            path.write_bytes(b"x" * 1024)
        os.utime(path, (mtime, mtime))
        if length is not None:
            key = path.relative_to(self.clips).as_posix()
            self.lengths[key], self.silent[key] = length, silent
            (self.thumbs / "durations.json").write_text(json.dumps(self.lengths), encoding="utf-8")
            (self.thumbs / "no_sound.json").write_text(json.dumps(self.silent), encoding="utf-8")
        return path

    def many(self, count, **kwargs):
        """Clips of one session, the newest one last."""
        return [self.add(f"apex_20261221_220611_{i:02d}m00s_knock.mp4", NEW, **kwargs) for i in range(count)]

    def window(self, *, pictures=False, show=True, **settings):
        if not pictures:
            self.enterContext(patch.object(gui.MainWindow, "_enqueue_thumbs"))
        cfg = AppConfig(recordings_dir=str(self.root), output_dir=str(self.clips), player_muted=True, **settings)
        win = gui.MainWindow(cfg, start_worker=False, defer_initial_load=not show)
        win.setStyleSheet(gui.DARK_STYLESHEET)  # not for the whole app: that takes seconds with the windows of other tests
        win.player.setAudioOutput(None)  # plays the clips, but never opens the PC's real sound output
        self.addCleanup(win.shutdown_for_quit)
        self.addCleanup(win.hide)
        if show:
            self.show(win)
        return win

    def show(self, win):
        win.resize(1140, 690)
        win.show()
        win.activateWindow()
        self.assertTrue(QTest.qWaitForWindowActive(win, 60_000))

    def wait_for(self, check):
        end = time.monotonic() + 60  # FFmpeg lets other programs go first, so on a busy PC pictures take their time
        while not check():
            self.assertLess(time.monotonic(), end, "timed out")
            self.app.processEvents()
            time.sleep(0.005)

    def wait_until_it_plays(self, win):
        self.wait_for(lambda: win.player.playbackState() == State.PlayingState and win.player.position() > 0)

    def names(self, win):
        return [Path(win.clip_list.item(row).data(PATH)).name for row in range(win.clip_list.count())]

    def item(self, win, path):
        return win._clip_items[str(path)]

    def rect(self, win, path):
        return win.clip_list.visualItemRect(self.item(win, path))

    def click(self, win, path, pos=None):
        QTest.mouseClick(win.clip_list.viewport(), LEFT, pos=pos or self.rect(win, path).center())

    def star(self, win, path):
        return win.clip_list.star_rect(self.rect(win, path))

    def choose(self, win, text):
        button = next(b for b in win.clip_filter.buttons() if b.text() == text)
        QTest.mouseClick(button, LEFT)

    def spy(self, target, name, **kwargs):
        return self.enterContext(patch.object(target, name, **kwargs))


class CardTests(PageTestCase):
    def test_card_holds_title_local_time_length_and_sound(self):
        clip = self.add("apex_20261221_220611_c02499_46m10s_wipe_2knocks_elim.mp4", NEW, length=44.9, silent=True)
        own = self.add("my best game.mp4")
        win = self.window()
        start = recording_start("20261221_220611") + timedelta(seconds=2498 * 3)
        self.assertEqual(self.item(win, clip).text(), f"Squad wipe + 2 knocks + elim, {when_text(start)}, 0:44, No sound")
        self.assertEqual(
            self.item(win, own).text(), f"my best game, {when_text(datetime.fromtimestamp(1_700_000_000))}"
        )
        self.assertEqual(self.item(win, own).toolTip(), "my best game.mp4\n0.0 MB")
        self.assertEqual(self.item(win, own).data(PATH), str(own))

    def test_length_tag_and_star_are_painted_in_both_themes(self):
        silent = self.add("apex_20261221_220611_10m00s_wipe.mp4", NEW, length=44, silent=True)
        plain = self.add("apex_20261221_220611_05m00s_knock.mp4", NEW)
        win = self.window()
        win._on_star_clicked(self.item(win, silent))
        for sheet, colors in ((gui.DARK_STYLESHEET, clip_widgets._DARK), (gui.LIGHT_STYLESHEET, clip_widgets._LIGHT)):
            win.setStyleSheet(sheet)
            image = win.clip_list.viewport().grab().toImage()

            def seen(path, area):
                card = self.rect(win, path)
                return {
                    image.pixelColor(card.x() + x, card.y() + y).name()
                    for x in range(area[0], area[2]) for y in range(area[1], area[3])
                }

            length, tag = (105, 60, 139, 84), (145, 60, 220, 86)
            self.assertIn("#ffffff", seen(silent, length))
            self.assertNotIn("#ffffff", seen(plain, length))
            self.assertIn(colors["tag edge"], seen(silent, tag))
            self.assertNotIn(colors["tag edge"], seen(plain, tag))
            self.assertEqual(image.pixelColor(self.star(win, silent).center()).name(), colors["gold"])
            self.assertNotIn(colors["gold"], {image.pixelColor(p).name() for p in [self.star(win, plain).center()]})

            back = seen(plain, (150, 80, 160, 86)) | seen(silent, (250, 80, 260, 86))  # one of the two is selected
            self.assertEqual(len(back), 2)
            for color in back:
                self.assertGreater(contrast(win.clip_list.palette().text().color(), color), 7)
                self.assertGreater(contrast(colors["muted"], color), 4.5)
            self.assertGreater(contrast(colors["tag text"], colors["tag"]), 4.5)

    def test_long_titles_are_cut_after_the_second_line(self):
        font = QFont()
        width = QFontMetrics(font).horizontalAdvance("3 knocks + 12 ")
        two_lines = clip_widgets._CardPainter._two_lines
        self.assertEqual(two_lines("Knock", font, width), ["Knock"])
        first, second = two_lines("3 knocks + 12 elims", font, width)
        self.assertEqual((first.strip(), second), ("3\u00a0knocks +", "12\u00a0elims"))  # a number stays with its word
        for title in ("A long name with many short words in it, and then some more", "one_word_without_any_space" * 3):
            lines = two_lines(title, font, width)
            self.assertEqual(len(lines), 2)
            self.assertTrue(lines[1].endswith("…"))
            self.assertLessEqual(max(QFontMetrics(font).horizontalAdvance(line.strip()) for line in lines), width)

    def test_title_with_emoji_is_broken_between_two_words(self):
        font = QFont()
        first = "\U0001f525" * 6 + " my best squad"
        width = QFontMetrics(font).horizontalAdvance(first) + 3
        lines = clip_widgets._CardPainter._two_lines(f"{first} wipe ever", font, width)
        self.assertEqual([line.strip() for line in lines], [first, "wipe ever"])

    def test_titles_have_room_in_the_smallest_window(self):
        clip = self.many(9)[-1]
        win = self.window()
        win.resize(820, 500)
        self.app.processEvents()
        self.assertEqual(win.width(), 820)
        self.assertGreaterEqual(self.star(win, clip).left() - self.rect(win, clip).left(), 270)  # picture and title
        self.assertGreater(win.seek_slider.width(), 400)

    def test_pictures_are_read_only_for_visible_cards_and_only_as_large_as_a_card(self):
        picture = QImage(1280, 720, QImage.Format.Format_RGB32)
        picture.fill(Qt.GlobalColor.red)
        for clip in self.many(60, length=20):
            picture.save(str(self.thumbs / f"{NEW}__{clip.stem}.jpeg"))
        read = {}
        real = clip_widgets._card_picture
        self.spy(clip_widgets, "_card_picture", side_effect=lambda *args: read.setdefault(args, real(*args)))
        win = self.window()
        win.grab()
        self.assertTrue(4 <= len(read) <= 8, len(read))
        self.assertEqual({pixmap.size() for pixmap in read.values()}, {QSize(128, 72)})
        self.assertEqual(real(next(iter(read))[0], 2.0).size(), QSize(256, 144))  # a screen with twice as many pixels
        self.assertEqual(win.clip_poster.pixmap().size(), QSize(1280, 720))


class StarTests(PageTestCase):
    def test_click_on_a_star_changes_only_the_star(self):
        other, selected = self.many(2)
        win = self.window()
        play, selection = self.spy(win.player, "play"), []
        win.clip_list.currentItemChanged.connect(lambda *_: selection.append(1))
        for path in (other, selected):
            self.click(win, path, self.star(win, path).center())
            self.assertIn("Starred", self.item(win, path).text())
            self.assertIn(f"{NEW}/{path.name}", StarredClips(self.clips))
        QTest.mouseDClick(win.clip_list.viewport(), LEFT, pos=self.star(win, other).center())  # off and on again
        self.assertIn("Starred", self.item(win, other).text())
        self.click(win, other, self.star(win, other).center())
        self.assertNotIn("Starred", self.item(win, other).text())
        self.assertNotIn(f"{NEW}/{other.name}", StarredClips(self.clips))
        self.assertEqual((win._current_clip, selection), (selected, []))
        play.assert_not_called()

        again = self.window()
        self.assertEqual([self.item(again, path).starred for path in (other, selected)], [False, True])

    def test_click_beside_a_star_selects_and_plays(self):
        other, _selected = self.many(2)
        win = self.window()
        play = self.spy(win.player, "play")
        self.click(win, other, self.star(win, other).bottomLeft() + QPoint(-1, 0))
        self.assertEqual(win._current_clip, other)
        self.assertFalse(self.item(win, other).starred)
        play.assert_called()

    def test_mouse_that_leaves_the_star_changes_nothing(self):
        clip = self.many(1)[0]
        win = self.window()
        view = win.clip_list.viewport()
        QTest.mousePress(view, LEFT, pos=self.star(win, clip).center())
        QTest.mouseRelease(view, LEFT, pos=self.rect(win, clip).center())
        self.assertFalse(self.item(win, clip).starred)

    def test_star_that_cannot_be_saved(self):
        clip = self.many(1)[0]
        win = self.window()
        self.spy(StarredClips, "set_starred", side_effect=OSError("the disk is full"))
        self.click(win, clip, self.star(win, clip).center())
        self.assertIn("the disk is full", self.warning.call_args.args[2])
        self.assertFalse(self.item(win, clip).starred)

    def test_star_is_saved_although_another_program_reads_the_list_for_a_moment(self):
        clip, other = self.many(2)
        StarredClips(self.clips).set_starred(f"{NEW}/{other.name}", True)
        win = self.window()
        in_use = open(self.clips / "starred_clips.json", "rb")  # Windows replaces no open file
        self.addCleanup(in_use.close)
        self.spy(gui.time, "sleep", side_effect=lambda _sec: in_use.close())
        self.click(win, clip, self.star(win, clip).center())
        self.assertTrue(in_use.closed)
        self.warning.assert_not_called()
        self.assertTrue(self.item(win, clip).starred)
        self.assertIn(f"{NEW}/{clip.name}", StarredClips(self.clips))

    def test_card_stays_when_its_star_is_taken_away(self):
        clips = self.many(3)
        win = self.window()
        for path in clips[:2]:
            self.click(win, path, self.star(win, path).center())
        self.choose(win, "Starred")
        self.assertEqual(win.clip_count_label.text(), "Clips (2 of 3)")
        self.click(win, clips[0], self.star(win, clips[0]).center())
        self.assertEqual(self.names(win), [clips[1].name, clips[0].name])
        self.choose(win, "Starred")
        self.assertEqual(self.names(win), [clips[1].name])


class OrderAndFilterTests(PageTestCase):
    def setUp(self):
        super().setUp()
        # The file dates say the opposite of the times at which the clips were played.
        self.wipe = self.add("apex_20261221_220611_c02499_46m10s_wipe.mp4", NEW, length=30, mtime=1_700_000_000)
        self.knocks = self.add("apex_20261221_220611_10m00s_2knocks_elim.mp4", NEW, length=50.1, mtime=1_700_000_100)
        self.old_knocks = self.add("apex_20261220_200000_10m00s_2knocks_elim.mp4", OLD, length=50.4, mtime=1_700_000_200)
        self.elim = self.add("apex_20261220_200000_05m00s_elim.mp4", OLD, mtime=1_700_000_300)
        self.own = self.add("mine.mp4", mtime=1_700_000_400)

    def test_order(self):
        win = self.window()
        order = {
            "Newest": [self.wipe, self.knocks, self.old_knocks, self.elim, self.own],
            "Best": [self.knocks, self.old_knocks, self.wipe, self.elim, self.own],
            # The first two are both shown as 0:50, so the newer one comes first. The last two are unknown.
            "Longest": [self.knocks, self.old_knocks, self.wipe, self.elim, self.own],
        }
        self.assertEqual([win.cmb_clip_sort.itemText(i) for i in range(win.cmb_clip_sort.count())], list(order))
        for text, clips in order.items():
            win.cmb_clip_sort.setCurrentText(text)
            self.assertEqual(self.names(win), [clip.name for clip in clips], text)
        self.assertEqual(win._current_clip, self.wipe)

    def test_own_videos_with_file_dates_that_windows_cannot_read(self):
        no_date = self.add("no date.mp4", mtime=0)  # some programs write this when they know no date
        older = self.add("older.mp4", mtime=-86_400 * 365)
        win = self.window()
        self.assertEqual(self.names(win)[-3:], [self.own.name, no_date.name, older.name])
        self.assertEqual(self.item(win, no_date).text(), f"no date, {when_text(datetime.fromtimestamp(0))}")

    def test_filters_work_together_with_the_session_list(self):
        win = self.window()
        shown = lambda: (self.names(win), win.clip_count_label.text())  # noqa: E731
        self.assertEqual(shown()[1], "Clips (5)")
        self.choose(win, "Wipes")
        self.assertEqual(shown(), ([self.wipe.name], "Clips (1 of 5)"))
        self.choose(win, "2+ knocks")
        self.assertEqual(shown(), ([self.knocks.name, self.old_knocks.name], "Clips (2 of 5)"))
        win.cmb_clip_session.setCurrentIndex(win.cmb_clip_session.findData(OLD))
        self.assertEqual(shown(), ([self.old_knocks.name], "Clips (1 of 5)"))
        self.choose(win, "All")
        self.assertEqual(shown(), ([self.old_knocks.name, self.elim.name], "Clips (2 of 5)"))
        self.assertEqual([b.isChecked() for b in win.clip_filter.buttons()], [True, False, False, False])

    def test_filter_that_is_on_looks_different_in_both_themes(self):
        win = self.window()
        for sheet in (gui.DARK_STYLESHEET, gui.LIGHT_STYLESHEET):
            win.setStyleSheet(sheet)
            on, off = (button.grab().toImage().pixelColor(5, 14) for button in win.clip_filter.buttons()[:2])
            self.assertGreater(contrast(on, off), 1.8)
            self.assertGreater(contrast("#ffffff", on), 4.5)  # the text on it

    def test_session_list_shows_local_times_newest_first(self):
        self.add("a.mp4", "zz my folder")
        win = self.window()
        self.assertEqual(
            [win.cmb_clip_session.itemText(i) for i in range(win.cmb_clip_session.count())],
            ["All sessions (6)", f"{recording_label(NEW)} (2)", f"{recording_label(OLD)} (2)", "zz my folder (1)", "Main folder (1)"],
        )

    def test_new_clip_goes_to_its_place_and_the_selection_stays(self):
        win = self.window()
        win._select_clip(self.item(win, self.old_knocks))
        play, stop, selection = self.spy(win.player, "play"), self.spy(win.player, "stop"), []
        win.clip_list.currentItemChanged.connect(lambda *_: selection.append(1))
        between = self.add("apex_20261220_200000_08m00s_knock.mp4", OLD, mtime=1_700_000_900)
        win._on_clip_saved(str(between), [])
        self.assertEqual(self.names(win)[2:5], [self.old_knocks.name, between.name, self.elim.name])
        self.assertEqual(win.clip_count_label.text(), "Clips (6)")
        self.assertEqual(win.cmb_clip_session.itemText(2), f"{recording_label(OLD)} (3)")

        win._on_clip_saved(str(between), [])  # saved again
        self.assertEqual((win.clip_list.count(), win.clip_count_label.text()), (6, "Clips (6)"))
        self.assertEqual(win.clip_list.currentItem(), self.item(win, self.old_knocks))
        self.assertEqual((win._current_clip, selection), (self.old_knocks, []))
        play.assert_not_called(), stop.assert_not_called()

        self.choose(win, "2+ knocks")
        win.cmb_clip_sort.setCurrentText("Best")
        best = self.add("apex_20261220_200000_30m00s_4knocks.mp4", OLD)
        other = self.add("apex_20261220_200000_40m00s_knock.mp4", OLD)
        for path in (best, other):
            win._on_clip_saved(str(path), [])
        self.assertEqual(self.names(win), [best.name, self.knocks.name, self.old_knocks.name])
        self.assertEqual(win.clip_count_label.text(), "Clips (3 of 8)")
        self.assertEqual(win._current_clip, self.old_knocks)

    def test_clip_moves_when_its_length_becomes_known(self):
        win = self.window()
        win.cmb_clip_sort.setCurrentText("Longest")
        selection = []
        win.clip_list.currentItemChanged.connect(lambda *_: selection.append(1))
        win._on_thumb_ready(win._thumb_epoch, str(self.own), "", 40.0)
        self.assertEqual(self.names(win)[2:4], [self.own.name, self.wipe.name])
        win._on_thumb_ready(win._thumb_epoch, str(self.wipe), "", 60.0)
        self.assertEqual(self.names(win)[0], self.wipe.name)
        self.assertEqual((win._current_clip, selection), (self.wipe, []))
        self.assertEqual(win.clip_list.currentItem(), self.item(win, self.wipe))

    def test_new_clips_do_not_push_the_visible_cards_away(self):
        clips = self.many(20)
        win = self.window()
        bar = win.clip_list.verticalScrollBar()
        win._on_clip_saved(str(self.add("apex_20261222_220611_00m10s_knock.mp4", NEW)), [])
        self.assertEqual((self.names(win)[0], bar.value()), ("apex_20261222_220611_00m10s_knock.mp4", 0))  # it shows up
        for offset in range(700, 1000, 13):
            bar.setValue(offset)
            before = {path: self.rect(win, path).y() for path in clips}
            win._on_clip_saved(str(self.add(f"apex_20261222_220611_{offset}m00s_knock.mp4", NEW)), [])  # above them
            self.assertEqual({path: self.rect(win, path).y() for path in clips}, before)

    def test_a_card_that_moves_away_does_not_take_the_view_with_it(self):
        clips = self.many(20)
        win = self.window()
        win.cmb_clip_sort.setCurrentText("Longest")
        win.clip_list.verticalScrollBar().setValue(812)
        top = Path(win.clip_list.itemAt(20, 10).data(PATH))
        before = {path: self.rect(win, path).y() for path in clips if self.rect(win, path).y() > self.rect(win, top).y()}
        win._on_thumb_ready(win._thumb_epoch, str(top), "", 90.0)
        self.assertEqual(self.names(win)[0], top.name)
        self.assertEqual({path: self.rect(win, path).y() for path in before}, before)

    def test_another_order_or_filter_starts_at_the_top(self):
        self.many(20)
        win = self.window()
        for row, change in enumerate((
            lambda: win.cmb_clip_sort.setCurrentText("Best"),
            lambda: self.choose(win, "All"),
            lambda: win.cmb_clip_session.setCurrentIndex(1),
        ), start=10):
            win._select_clip(win.clip_list.item(row))
            selected = win._current_clip
            self.assertGreater(win.clip_list.verticalScrollBar().value(), 0)
            change()
            self.assertEqual(win.clip_list.verticalScrollBar().value(), 0)
            self.assertEqual(win._current_clip, selected)

    def test_message_about_new_clips_leads_to_the_one_saved_last(self):
        os.utime(self.elim, (1_700_009_000, 1_700_009_000))  # from an older recording that was scanned just now
        win = self.window()
        self.choose(win, "Wipes")
        win.cmb_clip_sort.setCurrentText("Longest")
        win.cmb_clip_session.setCurrentIndex(1)
        win._open_clips_tab()
        self.assertEqual((win._current_clip, win.clip_count_label.text()), (self.elim, "Clips (5)"))
        self.assertEqual(self.names(win)[0], self.wipe.name)
        self.assertTrue(win.clip_filter.buttons()[0].isChecked())


class EventTests(PageTestCase):
    def test_marks_of_the_selected_clip(self):
        with_events, without = self.many(2)
        history = {"clip_events": {f"{NEW}/{with_events.name}": [[16.0, "knock"], [20.5, "squad_wipe"]]}}
        (self.clips / ".clipper_state.json").write_text(json.dumps(history), encoding="utf-8")
        win = self.window()
        self.assertEqual(win._current_clip, without)
        self.assertEqual(win.seek_slider._marks, [])
        win._select_clip(self.item(win, with_events))
        self.assertEqual(win.seek_slider._marks, [(16.0, "knock"), (20.5, "squad_wipe")])

    def test_marks_of_a_new_clip_are_known_before_the_history_has_them(self):
        clip = self.many(1)[0]
        history = {"clip_events": {f"{NEW}/{clip.name}": [[1.0, "knock"]]}}  # from an earlier scan of this recording
        (self.clips / ".clipper_state.json").write_text(json.dumps(history), encoding="utf-8")
        win = self.window(show=False)
        win.worker.clip_saved.emit(str(clip), [(7.0, "knock")])  # while the app is in the tray
        self.show(win)
        self.assertEqual(win.seek_slider._marks, [(7.0, "knock")])
        win.worker.clip_saved.emit(str(clip), [(8.0, "knock")])
        self.assertEqual(win.seek_slider._marks, [(8.0, "knock")])
        win.refresh_clips()
        self.assertEqual(win.seek_slider._marks, [(8.0, "knock")])


class PictureTests(PageTestCase):
    def picture(self, path):
        return self.thumbs / f"{NEW}__{path.stem}.jpeg"

    def test_picture_shows_what_happens_and_the_old_one_goes(self):
        clips = self.many(3, playable=True)
        history = {
            f"{NEW}/{clips[0].name}": [[3.0, "elimination"], [1.5, "knock"]],
            f"{NEW}/{clips[1].name}": [[11.8, "knock"]],  # two seconds later is after the end
        }
        (self.clips / ".clipper_state.json").write_text(json.dumps({"clip_events": history}), encoding="utf-8")
        old = [self.picture(clip).with_suffix(".jpg") for clip in clips]
        for path in old:
            path.write_bytes(b"small picture of version 0.1.1")
        win = self.window(pictures=True, pre_sec=1.0)
        self.assertTrue(win.clip_poster.pixmap().isNull())
        self.wait_for(lambda: not win._thumb_inflight)
        self.app.processEvents()
        for clip, second in zip(clips, (3.5, 11.5, 4.0)):  # the third one has no events: one second before, and three more
            image = QImage(str(self.picture(clip)))
            self.assertAlmostEqual(second_in(image), second, delta=0.15)
            self.assertEqual(image.size(), QSize(64, 64))  # never larger than the video
            self.assertEqual(self.item(win, clip).picture, str(self.picture(clip)))
        self.assertAlmostEqual(second_in(win.clip_poster.pixmap().toImage()), 4.0, delta=0.15)
        self.assertFalse(any(path.exists() for path in old))

    def test_stop_scan_does_not_disturb_the_look_at_a_clip(self):
        """Stop Scan ends the FFmpeg of the scan. The one that looks at a clip would give a wrong answer, and that stays."""
        clip = self.many(1)[0]
        ffmpeg("-i", str(video()), "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-map", "0:v", "-map", "1:a", "-t", "12",
               "-c:v", "copy", "-c:a", "aac", str(clip))
        done = threading.Event()

        def stop_all_the_time():
            while not done.wait(0.002):
                steam.terminate_active_ffmpeg(force_kill=True)

        stopping = threading.Thread(target=stop_all_the_time)
        stopping.start()
        try:
            picture = steam.extract_thumbnail(clip, self.picture(clip), seek_sec=6.0)
            silent = steam.probe_no_sound(clip)
        finally:
            done.set()
            stopping.join()
        self.assertAlmostEqual(second_in(QImage(str(picture))), 6.0, delta=0.15)
        self.assertTrue(silent)

    def test_large_videos_get_pictures_with_1280_pixels(self):
        clip = self.many(1)[0]
        ffmpeg("-f", "lavfi", "-i", "color=c=blue:s=1920x1080:r=5:d=1", "-c:v", "libx264", "-preset", "ultrafast", str(clip))
        win = self.window(pictures=True)
        self.wait_for(lambda: self.item(win, clip).picture)
        self.assertEqual(win.clip_poster.pixmap().size(), QSize(1280, 720))

    def test_old_picture_stays_if_there_is_no_new_one(self):
        clip = self.many(1, playable=True)[0]
        old = self.picture(clip).with_suffix(".jpg")
        old.write_bytes(b"small")
        self.spy(gui, "extract_thumbnail", return_value=None)
        win = self.window(pictures=True)
        self.wait_for(lambda: not win._thumb_inflight)
        self.assertTrue(old.exists())

    def test_new_length_of_a_clip_that_is_saved_again_is_never_missed(self):
        clip = self.many(1, playable=True)[0]
        QImage(64, 64, QImage.Format.Format_RGB32).save(str(self.picture(clip)))  # so everything about it is known

        def save_again(win, sec):
            self.wait_for(lambda: not win._thumb_inflight)
            ffmpeg("-i", str(video()), "-t", str(sec), "-c", "copy", str(clip))
            win._on_clip_saved(str(clip), [(1.0, "knock")])

        win = self.window(pictures=True, show=False)
        save_again(win, 5)  # while the app is in the tray
        self.show(win)
        self.wait_for(lambda: self.item(win, clip).length == "0:05")
        save_again(win, 6)
        win.refresh_clips()  # before the app has looked at the new file
        self.wait_for(lambda: self.item(win, clip).length == "0:06")
        for sec in (7, 8):
            self.choose(win, "Wipes")
            save_again(win, sec)  # while the filter hides it
            if sec == 8:
                win.shutdown_for_quit()
                win = self.window(pictures=True)
            self.choose(win, "All")
            self.wait_for(lambda: self.item(win, clip).length == f"0:0{sec}")

    def test_clip_that_is_saved_again_is_looked_at_again(self):
        clip = self.many(1)[0]  # cannot be read
        win = self.window(pictures=True)
        self.wait_for(lambda: str(clip) in win._failed_thumb_keys and not win._thumb_inflight)
        win._take_out_clip(clip)
        shutil.copyfile(video(), clip)
        win._on_clip_saved(str(clip), [(1.0, "knock")])
        self.wait_for(lambda: self.item(win, clip).picture and not win._thumb_inflight)
        self.assertEqual(self.item(win, clip).length, "0:12")
        self.assertAlmostEqual(second_in(QImage(str(self.picture(clip)))), 3.0, delta=0.15)
        ffmpeg("-i", str(video()), "-t", "5", "-c", "copy", str(clip))
        win._on_clip_saved(str(clip), [(1.0, "knock")])
        self.wait_for(lambda: self.item(win, clip).length == "0:05")


class SeekBarTests(PageTestCase):
    def handle(self, bar):
        option = QStyleOptionSlider()
        bar.initStyleOption(option)
        return bar.style().subControlRect(QStyle.ComplexControl.CC_Slider, option, QStyle.SubControl.SC_SliderHandle, bar)

    def place(self, bar, sec, y=None):
        """Where the mouse has to be for this second."""
        start, way = bar._way()
        return QPoint(round(start + way * sec * 1000 / bar.maximum()), bar.height() // 2 if y is None else y)

    def shown_second(self, win):
        return second_in(win.video_widget.videoSink().videoFrame().toImage())

    def drag(self, bar, *seconds, y=None):
        QTest.mousePress(bar, LEFT, pos=self.place(bar, seconds[0], y))
        self.assertTrue(self.handle(bar).contains(self.place(bar, seconds[0])))
        for sec in seconds[1:]:
            QTest.mouseMove(bar, self.place(bar, sec, y))
        QTest.mouseRelease(bar, LEFT, pos=self.place(bar, seconds[-1], y))

    def test_click_and_drag_move_the_video(self):
        self.many(1, playable=True)
        win = self.window()
        bar, player = win.seek_slider, win.player
        self.assertTrue(player.source().isEmpty())
        self.drag(bar, 1.0, 5.0, 3.0)  # the clip is not opened yet
        self.wait_for(lambda: abs(self.shown_second(win) - 3.0) < 0.15)
        self.assertEqual((player.playbackState(), win.time_label.text()[:4]), (State.PausedState, "00:0"))
        self.assertIs(win.player_stack.currentWidget(), win.video_widget)

        for seconds in ((4.0,), (2.0, 1.0)):  # paused: a click, then dragging
            self.drag(bar, *seconds)
            self.wait_for(lambda: abs(self.shown_second(win) - seconds[-1]) < 0.15)
            self.assertAlmostEqual(player.position(), seconds[-1] * 1000, delta=30)
        self.drag(bar, 2.0, 5.0, y=0)  # the outermost row of pixels, above the handle
        self.wait_for(lambda: abs(self.shown_second(win) - 5.0) < 0.15)

        win.btn_play.click()
        self.wait_until_it_plays(win)
        QTest.mousePress(bar, LEFT, pos=self.place(bar, 9.0))
        QTest.mouseMove(bar, self.place(bar, 11.5))
        player.positionChanged.emit(6000)  # it plays on, but the handle and the time stay under the mouse
        self.assertTrue(self.handle(bar).contains(self.place(bar, 11.5)))
        self.assertEqual(win.time_label.text(), "00:11 / 00:12")
        QTest.mouseRelease(bar, LEFT, pos=self.place(bar, 11.5))
        self.wait_for(lambda: player.mediaStatus() == QMediaPlayer.MediaStatus.EndOfMedia)
        self.drag(bar, 2.0)  # it has ended
        self.wait_for(lambda: abs(self.shown_second(win) - 2.0) < 0.15)
        self.assertEqual(player.playbackState(), State.PausedState)

    def test_place_is_kept_while_the_clip_is_being_opened(self):
        first, _second = self.many(2, playable=True)
        win = self.window()
        self.click(win, first)  # opens and plays it
        self.assertEqual(win.player.mediaStatus(), QMediaPlayer.MediaStatus.LoadingMedia)
        self.drag(win.seek_slider, 4.0)
        self.wait_until_it_plays(win)
        self.assertGreaterEqual(win.player.position(), 3950)

    def test_mark_is_where_the_handle_is_at_that_time(self):
        bar = clip_widgets.SeekBar()
        self.addCleanup(bar.deleteLater)
        bar.resize(300, 16)
        bar.setRange(0, 48_000)
        bar.set_marks([(0.0, "knock"), (16.0, "assist"), (27.9, "squad_wipe"), (48.0, "knock")])
        for sheet, colors in ((gui.DARK_STYLESHEET, clip_widgets._DARK), (gui.LIGHT_STYLESHEET, clip_widgets._LIGHT)):
            bar.setStyleSheet(sheet)
            for x, sec, kind in bar._marks_with_place():
                bar.setValue(round(sec * 1000))
                self.assertAlmostEqual(self.handle(bar).x() + self.handle(bar).width() / 2, x, delta=0.6)
                for value in (0, bar.maximum()):  # not played yet, and played
                    bar.setValue(value)
                    image = bar.grab().toImage()
                    color = image.pixelColor(round(x), 8)
                    self.assertEqual(color.name(), colors["gold" if kind == "squad_wipe" else "mark"])
                    if kind in ("assist", "squad_wipe"):
                        self.assertGreater(contrast(color, image.pixelColor(100, 8)) + 1.5 * (kind == "squad_wipe"), 2.5)

    def test_tooltip_near_a_mark(self):
        bar = clip_widgets.SeekBar()
        self.addCleanup(bar.deleteLater)
        bar.setStyleSheet(gui.DARK_STYLESHEET)
        bar.resize(300, 16)
        bar.setRange(0, 60_000)
        bar.set_marks([(10.0, "knock"), (27.9, "squad_wipe"), (28.5, "elimination")])
        tip = self.spy(clip_widgets, "QToolTip").showText
        for sec, text in ((28.2, "Squad wipe at 0:27\nElim at 0:28"), (10.5, "Knock at 0:10"), (18.0, "")):
            pos = self.place(bar, sec)
            QApplication.sendEvent(bar, QHelpEvent(QEvent.Type.ToolTip, pos, bar.mapToGlobal(pos)))
            self.assertEqual(tip.call_args.args[1], text)


class KeyAndMouseTests(PageTestCase):
    def press(self, key):
        QTest.keyClick(QApplication.focusWidget(), key)

    def test_space_and_arrows_reach_what_has_the_focus(self):
        self.many(2, playable=True)
        win = self.window()
        self.assertIs(QApplication.focusWidget(), win.clip_list)  # from the start
        self.press(Qt.Key.Key_Right)
        self.wait_for(lambda: win.player.playbackState() == State.PausedState)
        self.assertEqual(win.player.position(), 5000)
        self.press(Qt.Key.Key_Left)
        self.assertEqual(win.player.position(), 0)
        self.press(Qt.Key.Key_Space)
        self.wait_until_it_plays(win)
        self.press(Qt.Key.Key_Space)
        self.assertEqual(win.player.playbackState(), State.PausedState)

        paused_at = win.player.position()
        win.btn_mute.setFocus()
        self.press(Qt.Key.Key_Space)
        self.assertEqual(win.btn_mute.text(), "Mute")
        win.vol_slider.setFocus()
        volume = win.vol_slider.value()
        self.press(Qt.Key.Key_Left)
        self.assertEqual(win.vol_slider.value(), volume - 1)
        win.tabs.setCurrentIndex(2)
        win.cb_notify.setFocus()
        checked = win.cb_notify.isChecked()
        self.press(Qt.Key.Key_Space)
        self.assertNotEqual(win.cb_notify.isChecked(), checked)
        self.assertEqual((win.player.playbackState(), win.player.position()), (State.PausedState, paused_at))

    def test_when_the_player_has_the_keys(self):
        clip = self.many(1)[0]
        win = self.window()
        on = lambda: {key.isEnabled() for key in win._player_keys}  # noqa: E731
        self.assertEqual(on(), {True})
        fields = [QLineEdit(win), QSpinBox(win)]
        for widget in (win.btn_play, win.btn_theme, win.cmb_clip_sort, win.vol_slider, win.tabs.tabBar(), *fields):
            widget.show()
            widget.setFocus()
            self.assertIs(QApplication.focusWidget(), widget)
            self.assertEqual(on(), {False}, widget)
        win.clip_list.setFocus()
        win.tabs.setCurrentIndex(1)
        win.session_table.setFocus()
        self.assertEqual(on(), {False})
        win.tabs.setCurrentIndex(0)
        win.clip_list.setFocus()
        self.assertEqual(on(), {True})
        win._take_out_clip(clip)
        self.assertIsNone(win._current_clip)
        self.assertEqual(on(), {False})

    def test_mouse_on_the_page_leaves_the_keys_to_the_list(self):
        self.many(2, length=20)
        win = self.window()
        self.spy(win.player, "play")
        for widget in (win.btn_play, win.btn_mute, win.vol_slider, win.seek_slider, *win.clip_filter.buttons()):
            QTest.mouseClick(widget, LEFT)
            self.assertIs(QApplication.focusWidget(), win.clip_list, widget)
        self.assertEqual(win.clip_list.count(), 0)  # "Starred" was the last one
        self.choose(win, "All")
        QTest.mouseClick(win.cmb_clip_sort, LEFT)
        QTest.keyClick(win.cmb_clip_sort.view(), Qt.Key.Key_Down)
        QTest.keyClick(win.cmb_clip_sort.view(), Qt.Key.Key_Return)
        self.assertEqual(win.cmb_clip_sort.currentText(), "Best")
        self.assertIs(QApplication.focusWidget(), win.clip_list)
        self.assertTrue(win._player_keys[0].isEnabled())
        page = win.tabs.widget(0)
        policies = {button.text(): button.focusPolicy() for button in page.findChildren(QPushButton)}
        self.assertEqual({text for text, policy in policies.items() if policy & Qt.FocusPolicy.ClickFocus}, set())
        for text in ("Refresh", "All", "Play", "Mute", "Save for WhatsApp / Discord (H.264)", "Show in Explorer", "Open in External Player", "Delete Clip"):
            self.assertEqual(policies[text], Qt.FocusPolicy.TabFocus, text)
        self.assertEqual(win.seek_slider.focusPolicy(), Qt.FocusPolicy.NoFocus)

    def test_mouse_above_the_page_leaves_the_keys_to_the_list(self):
        self.many(1)
        win = self.window()
        play = self.spy(win.player, "play")
        win.worker.scanning_changed.emit(True)
        win._on_warning("no_sound", "Steam recorded no sound.")
        dismiss = next(button for button in win.notice_bar.findChildren(QPushButton) if button.text() == "Dismiss")
        for button in (win.btn_pause, win.btn_pause_scan, win.btn_stop_scan, dismiss):
            QTest.mouseClick(button, LEFT)
            self.assertIs(QApplication.focusWidget(), win.clip_list, button.text())
        self.assertEqual(win.btn_pause.text(), "Auto-Watch: OFF")
        self.press(Qt.Key.Key_Space)
        self.assertEqual(win.btn_pause.text(), "Auto-Watch: OFF")
        play.assert_called_once()
        above = [b for b in win.findChildren(QPushButton) if b.window() is win and not win.tabs.isAncestorOf(b)]
        self.assertEqual({b.focusPolicy() for b in above}, {Qt.FocusPolicy.TabFocus})  # the Tab key still reaches them
        self.assertTrue({win.btn_sound, win.btn_open_dir, win.btn_theme} < set(above))

    def test_list_gets_the_keys_when_the_page_opens(self):
        self.many(1)
        win = self.window()
        bar = win.tabs.tabBar()
        win.tabs.setCurrentIndex(1)
        win.worker.batch_finished.emit(1, ["knock"], "")
        QTest.mouseClick(win.btn_watch_new_clips, LEFT)
        self.assertEqual((win.tabs.currentIndex(), QApplication.focusWidget()), (0, win.clip_list))
        for tab in (1, 0):  # the Sessions page would give the keys to that button again, but it is hidden now
            QTest.mouseClick(bar, LEFT, pos=bar.tabRect(tab).center())
        self.assertEqual((win.tabs.currentIndex(), QApplication.focusWidget()), (0, win.clip_list))
        win.tabs.setCurrentIndex(1)
        bar.setFocus()
        self.press(Qt.Key.Key_Left)  # with the keyboard the tab bar keeps them
        self.assertEqual((win.tabs.currentIndex(), QApplication.focusWidget()), (0, bar))
        win.btn_open_dir.setFocus()
        win.tabs.setCurrentIndex(1)
        self.assertIs(QApplication.focusWidget(), win.btn_open_dir)

    def test_volume_slider_shows_that_it_has_the_keys(self):
        win = self.window()
        for sheet in (gui.DARK_STYLESHEET, gui.LIGHT_STYLESHEET):
            win.setStyleSheet(sheet)
            looks = []
            for widget in (win.clip_list, win.vol_slider):
                widget.setFocus()
                image = win.vol_slider.grab().toImage()
                looks.append([image.pixelColor(x, y) for x in range(image.width()) for y in range(image.height())])
            self.assertGreater(max(contrast(*colors) for colors in zip(*looks)), 3)

    def test_playing_clip_plays_on_when_the_list_is_shown_anew(self):
        clip = self.many(2, playable=True)[0]
        win = self.window()
        self.click(win, clip)
        self.wait_until_it_plays(win)
        opened = self.spy(win.player, "setSource")
        for change in (
            lambda: win.cmb_clip_sort.setCurrentText("Best"),
            lambda: self.choose(win, "All"),
            lambda: win.cmb_clip_session.setCurrentIndex(1),
            win.refresh_clips,
        ):
            change()
            self.assertEqual((win.player.playbackState(), win._current_clip), (State.PlayingState, clip))
        opened.assert_not_called()

    def test_click_on_the_selected_clip_plays_it(self):
        other, selected = self.many(2, playable=True)
        win = self.window()
        pause = self.spy(win.player, "pause", wraps=win.player.pause)
        self.click(win, selected)
        self.wait_until_it_plays(win)
        self.click(win, selected)  # plays already
        self.assertEqual(win.player.playbackState(), State.PlayingState)
        pause.assert_not_called()
        win.btn_play.click()
        self.assertEqual(win.player.playbackState(), State.PausedState)
        self.click(win, selected)
        self.assertEqual(win.player.playbackState(), State.PlayingState)

        pause.reset_mock()
        opened = self.spy(win.player, "setSource", wraps=win.player.setSource)
        self.click(win, other)
        self.wait_until_it_plays(win)
        self.assertEqual([Path(call.args[0].toLocalFile()).name for call in opened.call_args_list], ["", other.name])
        view = win.clip_list.viewport()
        QTest.mousePress(view, LEFT, pos=self.rect(win, selected).center())
        self.wait_until_it_plays(win)  # a slow click: it plays before the button is up again
        QTest.mouseRelease(view, LEFT, pos=self.rect(win, selected).center())
        self.assertEqual(win.player.playbackState(), State.PlayingState)
        pause.assert_not_called()

    def test_delete_key_works_only_in_the_list(self):
        self.many(2)
        win = self.window()
        delete = self.spy(gui.QFile, "moveToTrash", side_effect=lambda path: Path(path).unlink() or True)
        win.btn_play.setFocus()
        self.press(Qt.Key.Key_Delete)
        self.question.assert_not_called()
        win.clip_list.setFocus()
        self.press(Qt.Key.Key_Delete)
        self.question.assert_called_once()
        delete.assert_called_once()
        self.assertEqual(win.clip_list.count(), 1)


class DeleteTests(PageTestCase):
    def setUp(self):
        super().setUp()
        self.spy(QFile, "moveToTrash", side_effect=lambda path: Path(path).unlink() or True)

    def test_next_clip_is_selected_without_playing_or_jumping(self):
        clips = self.many(25, length=20)[::-1]  # as in the list
        win = self.window()
        play = self.spy(win.player, "play")
        self.spy(gui.MainWindow, "_scan_output_clips", side_effect=AssertionError("listed again"))
        for offset, row in ((0, 0), (0, 4), (333, 4), (333, 7), (450, 8)):  # also cards that are only partly visible
            clip, following = clips[row], clips[row + 1]
            win._select_clip(self.item(win, clip))
            win.clip_list.verticalScrollBar().setValue(offset)
            y = self.rect(win, clip).y()
            win.btn_delete.click()
            self.assertFalse(clip.exists())
            self.assertEqual((win._current_clip, self.rect(win, following).y()), (following, y))
            self.assertEqual(win.clip_list.currentItem(), self.item(win, following))
            clips.remove(clip)
            self.assertEqual(self.names(win), [path.name for path in clips])
            self.assertEqual(win.clip_count_label.text(), f"Clips ({len(clips)})")
        win._select_clip(self.item(win, clips[-1]))
        win.btn_delete.click()
        self.assertEqual(win._current_clip, clips[-2])  # the last one: now the one before it
        play.assert_not_called()

    def test_everything_about_the_clip_goes(self):
        clip = self.add("apex_20261221_220611_10m00s_knock.mp4", NEW, length=20, silent=True)
        other = self.add("apex_20261220_200000_10m00s_knock.mp4", OLD, length=20)
        key = f"{NEW}/{clip.name}"
        history = {"clip_events": {key: [[3.0, "knock"]]}}
        (self.clips / ".clipper_state.json").write_text(json.dumps(history), encoding="utf-8")
        pictures = [self.thumbs / f"{NEW}__{clip.stem}{ending}" for ending in (".jpeg", ".jpg")]
        for path in pictures:
            path.write_bytes(b"x")
        win = self.window()
        win._on_star_clicked(self.item(win, clip))
        win.cmb_clip_session.setCurrentIndex(1)
        self.assertEqual(self.names(win), [clip.name])
        win.btn_delete.click()
        self.assertEqual(
            self.question.call_args.args[2],
            f"Move this clip to the Recycle Bin?\n\nKnock, {when_text(recording_start(NEW) + timedelta(minutes=10))}\n{clip.name}",
        )
        self.assertEqual((self.names(win), win._current_clip), ([other.name], other))  # its session is gone too
        self.assertEqual([win.cmb_clip_session.itemText(i) for i in range(win.cmb_clip_session.count())],
                         ["All sessions (1)", f"{recording_label(OLD)} (1)"])
        self.assertNotIn(key, StarredClips(self.clips))
        self.assertFalse(any(key in known for known in (win._clip_events, win._clip_durations, win._clip_no_sound)))
        for name in ("durations.json", "no_sound.json"):
            self.assertEqual(list(json.loads((self.thumbs / name).read_text(encoding="utf-8"))), [f"{OLD}/{other.name}"])
        self.assertFalse(any(path.exists() for path in pictures))
        self.assertFalse(clip.parent.exists())
        win.btn_delete.click()
        self.assertEqual((win._current_clip, win.now_playing_label.text()), (None, "No clip selected"))
        self.assertFalse(win.btn_delete.isEnabled())
        self.assertTrue(win.empty_panel.isVisible())

    def test_clip_that_cannot_be_deleted_stays_and_can_be_played(self):
        clip = self.many(2, playable=True)[0]
        win = self.window()
        win._select_clip(self.item(win, clip))
        win.btn_play.click()
        self.wait_until_it_plays(win)
        with patch.object(QFile, "moveToTrash", return_value=False), patch.object(gui.time, "sleep"):
            win.btn_delete.click()
        self.assertIn(clip.name, self.warning.call_args.args[2])
        self.assertEqual((win._current_clip, win.clip_list.count()), (clip, 2))
        self.assertEqual((win.seek_slider.maximum(), win.btn_delete.isEnabled()), (12000, True))
        win.btn_play.click()
        self.wait_until_it_plays(win)


class ReplacedCopiesTests(PageTestCase):
    def setUp(self):
        super().setUp()
        self.other = self.add("apex_20261221_220611_30m00s_knock.mp4", NEW)
        self.old = self.add("apex_20261221_220611_10m00s_knock.mp4", NEW)
        self.new = self.clips / NEW / "apex_20261221_220611_09m58s_2knocks.mp4"
        self.old_key, self.new_key = f"{NEW}/{self.old.name}", f"{NEW}/{self.new.name}"

    def scan(self, win, *older):
        """What the scan does: save the new clip, move the older ones to the Recycle Bin, and tell the window."""
        older = older or (self.old,)
        self.add(self.new.name, NEW)
        win.worker.clip_saved.emit(str(self.new), [(3.0, "knock")])
        for path in older:
            path.unlink()
        win.worker.copies_replaced.emit(str(self.new), [str(path) for path in older])

    def test_new_clip_takes_over_star_and_selection(self):
        win = self.window()
        win.cmb_clip_sort.setCurrentText("Best")  # so the new clip is not next to the old one
        play = self.spy(win.player, "play")
        win._on_star_clicked(self.item(win, self.old))
        win._select_clip(self.item(win, self.old))
        self.scan(win)
        self.assertEqual(self.names(win), [self.new.name, self.other.name])
        self.assertEqual(win._current_clip, self.new)
        self.assertTrue(self.item(win, self.new).starred)
        stars = StarredClips(self.clips)
        self.assertEqual((self.new_key in stars, self.old_key in stars), (True, False))
        self.assertEqual((win.clip_count_label.text(), win.cmb_clip_session.count()), ("Clips (2)", 2))
        play.assert_not_called()

    def test_one_new_clip_takes_the_place_of_two(self):
        second = self.add("apex_20261221_220611_10m20s_knock.mp4", NEW)
        win = self.window()
        win._on_star_clicked(self.item(win, second))
        win._select_clip(self.item(win, second))
        self.scan(win, self.old, second)
        self.assertEqual((self.names(win), win._current_clip), ([self.other.name, self.new.name], self.new))
        self.assertEqual(win.clip_count_label.text(), "Clips (2)")
        self.assertEqual(json.loads((self.clips / "starred_clips.json").read_text(encoding="utf-8")), [self.new_key])

    def test_star_is_passed_on_although_another_program_reads_the_list_for_a_moment(self):
        win = self.window()
        win._on_star_clicked(self.item(win, self.old))
        in_use = open(self.clips / "starred_clips.json", "rb")  # Windows replaces no open file
        self.addCleanup(in_use.close)
        self.spy(gui.time, "sleep", side_effect=lambda _sec: in_use.close())
        self.scan(win)
        self.assertTrue(in_use.closed)
        self.assertTrue(self.item(win, self.new).starred)
        self.assertEqual(json.loads((self.clips / "starred_clips.json").read_text(encoding="utf-8")), [self.new_key])
        self.assertFalse(win.notice_bar.isVisible())

    def test_star_is_passed_on_although_the_list_could_not_be_read_at_the_start(self):
        StarredClips(self.clips).set_starred(self.old_key, True)
        with patch.object(StarredClips, "_read", side_effect=PermissionError("open in another program")):
            win = self.window()
        self.assertFalse(self.item(win, self.old).starred)
        self.scan(win)
        self.assertTrue(self.item(win, self.new).starred)
        self.assertEqual(json.loads((self.clips / "starred_clips.json").read_text(encoding="utf-8")), [self.new_key])

    def test_star_is_passed_on_although_the_list_cannot_be_read_in_that_moment(self):
        for key in (self.old_key, other_key := f"{NEW}/{self.other.name}"):
            StarredClips(self.clips).set_starred(key, True)
        win = self.window()
        real, busy = StarredClips._read, [PermissionError("open in another program")]

        def read(stars):
            if busy:
                raise busy.pop()
            return real(stars)

        with patch.object(StarredClips, "_read", read):
            self.scan(win)
        self.assertEqual([self.item(win, clip).starred for clip in (self.new, self.other)], [True, True])
        self.assertEqual(json.loads((self.clips / "starred_clips.json").read_text(encoding="utf-8")), [self.new_key, other_key])

    def test_star_is_passed_on_if_the_app_is_closed_in_that_moment(self):
        StarredClips(self.clips).set_starred(self.old_key, True)
        win = self.window()
        self.add(self.new.name, NEW)

        def run(worker):  # the last thing that the scan does: the window has not looked at it yet when it closes
            worker._wake_event.wait(60)
            worker.copies_replaced.emit(str(self.new), [str(self.old)])

        with patch.object(gui.WatcherWorker, "run", run):
            win.worker.start()
            win.shutdown_for_quit()
        self.assertEqual(json.loads((self.clips / "starred_clips.json").read_text(encoding="utf-8")), [self.new_key])

    def test_player_is_told_when_a_star_is_lost(self):
        StarredClips(self.clips).set_starred(self.old_key, True)
        self.spy(gui.time, "sleep")
        win = self.window(show=False)  # in the tray
        with open(self.clips / "starred_clips.json", "rb"):
            self.scan(win)
        self.show(win)
        self.assertTrue(win.notice_bar.isVisible())
        when = when_text(recording_start(NEW) + timedelta(minutes=9, seconds=58))
        self.assertIn(f"lost its star: 2 knocks, {when}.", win.lbl_notice.text())
        self.warning.assert_not_called()  # no window, there may be a game on the screen

    def test_cards_on_the_screen_stay_where_they_are(self):
        self.spy(QFile, "moveToTrash", side_effect=lambda path: Path(path).unlink() or True)
        clips = self.many(30)[::-1]  # as in the list
        win = self.window()
        bar = win.clip_list.verticalScrollBar()

        def on_screen():
            view = win.clip_list.viewport().rect()
            rects = {path: self.rect(win, path) for path in win._clip_items}
            return {path: rect.y() for path, rect in rects.items() if view.intersects(rect)}

        def replace(old, *, selected):
            win._select_clip(self.item(win, old if selected else clips[-1]), scroll=False)
            before = on_screen()
            self.old, self.new = old, old.with_name(old.name.replace("00s_knock", "02s_2knocks"))
            self.scan(win)
            self.assertEqual(on_screen(), {str(self.new) if path == str(old) else path: y for path, y in before.items()})
            self.assertEqual(win._current_clip, self.new if selected else clips[-1])

        for number, value in enumerate((bar.maximum() - 612, bar.maximum() - 50, bar.maximum())):
            bar.setValue(value)
            replace(clips[number], selected=False)  # far above
            replace(clips[number + 5], selected=True)
            replace(Path(win.clip_list.itemAt(20, 10).data(PATH)), selected=True)  # only a part of it is on the screen
        before = on_screen()
        for clip, following in ((clips[9], clips[10]), (win.clip_list.item(0).clip.path, win.clip_list.item(1).clip.path)):
            win._select_clip(self.item(win, clip), scroll=False)
            win.btn_delete.click()
            self.assertEqual((win._current_clip, on_screen()), (following, before))
        QTest.keyClick(win.clip_list, Qt.Key.Key_Down)  # but the arrow keys do scroll
        self.assertIn(str(win._current_clip), on_screen())

    def test_other_selection_and_missing_star_stay_as_they_are(self):
        win = self.window()
        self.assertEqual(win._current_clip, self.other)
        self.scan(win)
        self.assertEqual((win._current_clip, self.names(win)), (self.other, [self.other.name, self.new.name]))
        self.assertFalse(self.item(win, self.new).starred)

    def test_new_clip_appears_in_the_starred_list(self):
        win = self.window()
        win._on_star_clicked(self.item(win, self.old))
        self.choose(win, "Starred")
        self.assertEqual(self.names(win), [self.old.name])
        self.scan(win)
        self.assertEqual((self.names(win), win._current_clip), ([self.new.name], self.new))

    def test_star_is_passed_on_while_the_app_is_in_the_tray(self):
        StarredClips(self.clips).set_starred(self.old_key, True)
        win = self.window(show=False)
        self.scan(win)
        self.assertEqual(win.clip_list.count(), 0)
        stars = StarredClips(self.clips)
        self.assertEqual((self.new_key in stars, self.old_key in stars), (True, False))


class TitleAndEmptyPageTests(PageTestCase):
    def test_title_above_the_player(self):
        loud = self.add("apex_20261221_220611_10m00s_wipe_2knocks.mp4", NEW, length=20)
        silent = self.add("apex_20261221_220611_05m00s_knock.mp4", NEW, length=20, silent=True)
        win = self.window()
        when = [when_text(recording_start(NEW) + timedelta(minutes=minutes)) for minutes in (10, 5)]
        self.assertEqual(win.now_playing_label._full_text, f"Squad wipe + 2 knocks  ·  {when[0]}")
        self.assertEqual(win.now_playing_label.toolTip(), loud.name)
        win._select_clip(self.item(win, silent))
        self.assertEqual(win.now_playing_label._full_text, f"Knock  ·  {when[1]}  ·  No sound")
        self.assertEqual(win.now_playing_label.toolTip(), silent.name)

    def test_page_without_clips(self):
        for idle_sec, when in ((180.0, "about 3 minutes after you close"), (20.0, "about 1 minute after you close")):
            win = self.window(idle_sec=idle_sec)
            self.assertTrue(win.empty_panel.isVisible())
            self.assertTrue(win.empty_label.text().startswith("No clips yet."))
            self.assertIn(when, win.empty_label.text())
            self.assertIn("if Steam records it", win.empty_label.text())
        self.assertNotEqual(win.btn_empty_go_sessions.objectName(), "PrimaryBtn")
        win.btn_pause.click()
        self.assertIn("Auto-Watch is off", win.empty_label.text())
        self.assertNotIn("after you close", win.empty_label.text())
        win.btn_pause.click()
        self.assertIn(when, win.empty_label.text())
        self.assertEqual(win.btn_empty_go_sessions.text(), "Scan older recordings")
        QTest.mouseClick(win.btn_empty_go_sessions, LEFT)
        self.assertEqual(win.tabs.currentIndex(), 1)

    def test_first_clip_is_selected_but_does_not_play(self):
        win = self.window()
        play = self.spy(win.player, "play")
        clip = self.many(1)[0]
        win.worker.clip_saved.emit(str(clip), [])
        self.assertEqual((win._current_clip, win.clip_list.currentItem()), (clip, self.item(win, clip)))
        self.assertEqual((win.btn_play.isEnabled(), win.empty_panel.isVisible()), (True, False))
        play.assert_not_called()

    def test_filter_that_fits_no_clip(self):
        clip = self.many(1)[0]
        win = self.window()
        self.choose(win, "Wipes")
        self.assertTrue(win.empty_label.isVisible())
        self.assertEqual(win.empty_label.text(), "No clips fit this filter.")
        self.assertFalse(win.btn_empty_go_sessions.isVisible())
        self.assertEqual((win._current_clip, win.clip_count_label.text()), (None, "Clips (0 of 1)"))
        self.choose(win, "All")
        self.assertFalse(win.empty_panel.isVisible())
        self.assertEqual(win._current_clip, clip)

    def test_share_button_converts_into_shared_folder_and_hides_it(self):
        win = self.window()
        self.assertFalse(win.btn_share.isEnabled())
        clip = self.add("apex_20261221_220611_10m00s_wipe_2knocks.mp4", NEW, length=20)
        win.refresh_clips()
        win.resize(820, 500)
        self.app.processEvents()
        self.assertEqual(win.width(), 820)
        self.assertTrue(win.btn_share.isEnabled())
        self.assertEqual(win.btn_share.focusPolicy(), Qt.FocusPolicy.TabFocus)

        expected = self.clips / "shared" / f"{clip.stem}_h264.mp4"

        def fake_convert(src, dst, **_kwargs):
            self.assertEqual(Path(src), clip)
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(b"mp4-bytes")
            return dst

        with (
            patch.object(gui, "export_share_clip", side_effect=fake_convert),
            patch.object(gui, "_reveal_in_explorer_win32") as reveal,
        ):
            win.btn_share.click()
            end = time.monotonic() + 5
            while win._sharing and time.monotonic() < end:
                self.app.processEvents()
                time.sleep(0.01)
            self.app.processEvents()
        self.assertFalse(win._sharing)
        self.assertEqual(win.btn_share.text(), "Save for WhatsApp / Discord (H.264)")
        self.assertTrue(expected.is_file())
        reveal.assert_called_once_with(expected)
        urls = QApplication.clipboard().mimeData().urls()
        self.assertEqual([Path(u.toLocalFile()) for u in urls], [expected])
        self.addCleanup(QApplication.clipboard().clear)  # avoids PySide6 offscreen clipboard exit crash
        self.assertTrue(win.lbl_share_status._full_text.startswith("Ready ("))
        self.assertFalse(win._is_clip_in_output_tree(expected))
        win.refresh_clips()
        self.assertEqual(win.clip_list.count(), 1)


if __name__ == "__main__":
    unittest.main()
