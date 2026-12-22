"""The whole way from a Steam recording to the finished clips. Only the recording is made up, the rest is the real app."""
from __future__ import annotations

import contextlib
import io
import itertools
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import cv2
import imageio_ffmpeg
import numpy as np
from PySide6.QtCore import Qt

from apex_clipper import cli, config
from apex_clipper.cache import SessionCache
from apex_clipper.detector import ApexDetector
from apex_clipper.worker import WatcherWorker
from tests.test_audio_export import decode_audio, ffmpeg

SID = "bg_1172470_20260101_010000"
CHUNKS, SECONDS = 18, 54
# Second -> banner, each for 3 seconds. At 22 s it says "ASSIST, KNOCKED DOWN", at 32 s the player is spectating.
BANNERS = {8: "knocked_down", 12: "eliminated", 22: "knocked_down", 32: "re_knocked", 46: "squad_wipe"}
ASSIST, SPECTATED = 22, 32
FIGHT_CLIP, ASSIST_CLIP, WIPE_CLIP = (
    f"apex_20260101_010000_{name}.mp4" for name in ("00m03s_knock_elim", "00m17s_assist", "00m41s_wipe")
)
_tmp: tempfile.TemporaryDirectory


def picture(sec: int, words: dict[str, np.ndarray]) -> np.ndarray:
    """What is on the screen at this second. The brightness of the top left corner tells the second."""
    frame = np.full((720, 1280, 3), 40, np.uint8)
    x = 380 + 90 * (sec % 5)
    frame[:, x : x + 40] = 80  # something moves, so the app looks at every second of a banner
    frame[:64, :64] = 4 * sec + 1
    for at, name in BANNERS.items():
        if at <= sec < at + 3:
            word = cv2.resize(words[name], None, fx=2 / 3, fy=2 / 3, interpolation=cv2.INTER_AREA)
            h, w = word.shape
            place = frame[510 : 510 + h, 600 : 600 + w]
            np.maximum(place, word[:, :, None], out=place)
            if at == ASSIST:
                cv2.putText(frame, "ASSIST,", (512, 510 + h - 2), cv2.FONT_HERSHEY_DUPLEX, 0.6, (240, 240, 240), 1, cv2.LINE_AA)
            if at == SPECTATED:  # black bar and the name plate with its red edge
                frame[678:] = 0
                frame[647:678, 530:750] = 8
                frame[647:652, 530:750] = (14, 44, 255)
    return frame


def setUpModule() -> None:
    """Record 54 seconds like Steam does: 3 second chunks of picture and sound. The tone also tells the second."""
    global _tmp
    _tmp = tempfile.TemporaryDirectory()
    words = ApexDetector._load_templates()
    subprocess.run(
        [
            imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error",
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", "1280x720", "-framerate", "1", "-i", "pipe:0",
            "-f", "lavfi", "-i", f"aevalsrc=0.3*sin(2*PI*(400+40*floor(t))*t)+0.1*random(0):s=48000:d={SECONDS}",
            "-r", "5", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "12", "-bf", "0",
            "-g", "15", "-keyint_min", "15", "-sc_threshold", "0", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
            "-f", "dash", "-seg_duration", "3", "-use_template", "1", "-use_timeline", "0",
            "-init_seg_name", "init-stream$RepresentationID$.m4s",
            "-media_seg_name", "chunk-stream$RepresentationID$-$Number%05d$.m4s", "session.mpd",
        ],
        input=b"".join(picture(sec, words).tobytes() for sec in range(SECONDS)), check=True, cwd=_tmp.name,
    )


def tearDownModule() -> None:
    _tmp.cleanup()


def recorded_seconds(clip: Path) -> tuple[list[int], list[int]]:
    """For every second of a clip: when its picture and when its sound were recorded."""
    corner = ffmpeg("-i", str(clip), "-vf", "fps=1,crop=64:64:0:0,scale=1:1", "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1")
    pictures = np.frombuffer(corner, np.uint8).reshape(-1, 3).mean(axis=1)
    sound = decode_audio(clip)  # 8000 values per second; look at 0.2 s to 0.8 s of each
    parts = [sound[at + 1600 : at + 6400] for at in range(0, len(sound) - 6400, 8000)]
    tones = [np.abs(np.fft.rfft(part)).argmax() * 8000 / len(part) for part in parts]
    return [round(float(p) / 4) for p in pictures], [round((float(t) - 400) / 40) for t in tones]


class FullScanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.out = self.root / "clips"
        self.cfg = config.AppConfig(
            recordings_dir=str(self.root), output_dir=str(self.out), decode_device="cpu",
            pre_sec=5.0, post_sec=2.0, merge_gap=6.0,
        )

    def record(self, first: int, last: int) -> None:
        """Let "Steam" write these chunks. The game ended an hour ago."""
        folder = self.root / "video" / SID
        folder.mkdir(parents=True, exist_ok=True)
        chunks = [f"chunk-stream{s}-{n:05d}.m4s" for s in "01" for n in range(first, last + 1)]
        for name in ["session.mpd", "init-stream0.m4s", "init-stream1.m4s", *chunks]:
            if not (folder / name).exists():
                os.link(Path(_tmp.name) / name, folder / name)
        for path in (*folder.iterdir(), folder):
            self.set_age(path, 3600)

    @staticmethod
    def set_age(path: Path, sec: float) -> None:
        os.utime(path, (time.time() - sec,) * 2)

    def watcher(self) -> WatcherWorker:
        """Auto-Watch as after a fresh start of the app. It fills self.saved, self.messages and self.states."""
        w = WatcherWorker(self.cfg)
        self.saved: list[str] = []
        self.messages: list[str] = []
        self.states: list[str] = []
        now = Qt.ConnectionType.DirectConnection
        w.clip_saved.connect(lambda path: self.saved.append(Path(path).name), now)
        w.batch_finished.connect(lambda _count, _tags, msg: self.messages.append(msg), now)
        w.warning_raised.connect(lambda _kind, msg: self.messages.append(msg), now)
        w.status_changed.connect(lambda key, _msg: self.states.append(key), now)
        return w

    def scan_record(self) -> tuple[int, list[tuple[float, str]], list[str]]:
        entry = SessionCache(self.out).get(SID)
        events = [(ev["time_sec"], ev["kind"]) for ev in entry.events]
        return entry.last_chunk_num, events, [Path(f).name for f in entry.clip_files]

    def assert_covers(self, name: str, first: int, end: int) -> None:
        """The clip shows and plays exactly these seconds of the recording."""
        expected = list(range(first, end))
        self.assertEqual(recorded_seconds(self.out / "2026-01-01_01-00-00" / name), (expected, expected))

    def test_auto_watch_saves_every_fight_once_and_later_only_the_new_one(self) -> None:
        self.record(1, 14)
        self.watcher()._scan_pending_background(self.cfg)
        self.assertEqual(self.saved, [FIGHT_CLIP, ASSIST_CLIP])
        self.assertEqual(self.messages, ["Auto-scan saved 2 new clip(s)."])
        events = [(8.0, "knock"), (12.0, "elimination"), (22.0, "assist")]
        self.assertEqual(self.scan_record(), (14, events, [FIGHT_CLIP, ASSIST_CLIP]))
        self.assert_covers(FIGHT_CLIP, 3, 15)
        self.assert_covers(ASSIST_CLIP, 15, 24)

        files = {path: path.stat().st_mtime_ns for path in self.out.rglob("*.*")}
        self.watcher()._scan_pending_background(self.cfg)
        self.assertEqual((self.saved, self.messages), ([], []))  # every scan ends with a message, so there was none
        self.assertEqual({path: path.stat().st_mtime_ns for path in self.out.rglob("*.*")}, files)

        self.record(15, CHUNKS)
        self.watcher()._scan_pending_background(self.cfg)
        self.assertEqual((self.saved, self.messages), ([WIPE_CLIP], ["Auto-scan saved 1 new clip(s)."]))
        self.assertEqual(self.scan_record(), (18, [*events, (46.0, "squad_wipe")], [FIGHT_CLIP, ASSIST_CLIP, WIPE_CLIP]))
        self.assert_covers(WIPE_CLIP, 39, 48)
        for path in files.keys() - {SessionCache(self.out).path}:
            self.assertEqual(path.stat().st_mtime_ns, files[path], path.name)

    def test_turbo_mode_in_the_running_watcher(self) -> None:
        self.record(1, CHUNKS)
        self.cfg.speed_mode = "turbo"
        w = self.watcher()
        w.batch_finished.connect(lambda *_: w.stop(), Qt.ConnectionType.DirectConnection)
        w.start()
        finished = w.wait(30_000)
        w.stop()
        w.wait()
        self.assertTrue(finished)
        self.assertEqual(self.messages, ["Auto-scan saved 3 new clip(s)."])
        # Turbo looks only at the first picture of every chunk, so a banner is seen up to 3 seconds late.
        events = [(9.0, "knock"), (12.0, "elimination"), (24.0, "assist"), (48.0, "squad_wipe")]
        last_chunk, found, files = self.scan_record()
        self.assertEqual((last_chunk, found), (18, events))
        self.assert_covers(files[-1], 42, 51)

    def test_auto_watch_stops_when_a_game_records_and_goes_on_later(self) -> None:
        self.record(1, CHUNKS)
        other = self.root / "video" / "bg_42_20260102_010000"
        other.mkdir()
        (other / "session.mpd").touch()
        self.set_age(other / "session.mpd", 3600)
        self.set_age(other, 3600)
        with (
            patch.object(cli, "_BLOCK_CHUNKS", 7),
            patch.object(time, "monotonic", side_effect=itertools.count()),  # a second passes at every look at the clock
        ):
            # Steam writes in the folder of another game as soon as the first clip is saved.
            for changed, clip, done in ((other, FIGHT_CLIP, 7), (other / "session.mpd", ASSIST_CLIP, 14)):
                w = self.watcher()
                w.clip_saved.connect(lambda _path: self.set_age(changed, 0))
                w._scan_pending_background(self.cfg)
                w._scan_pending_background(self.cfg)  # the game still runs, so this must not even start a scan
                self.assertEqual((self.saved, self.states), ([clip], ["scanning", "game_active", "game_active"]))
                self.assertEqual(self.scan_record()[0], done)
                self.set_age(changed, 3600)


class StartWithWindowsTests(unittest.TestCase):
    def test_exact_startup_command(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="Apex Clipper "))).resolve()
        with patch.object(sys, "frozen", True, create=True), patch.object(sys, "executable", str(root / "ApexClipper.exe")):
            self.assertEqual(config._startup_command(), f'"{root}\\ApexClipper.exe" --minimized')
        script = Path(__file__).resolve().parents[1] / "run_app.py"
        self.assertTrue(script.is_file())
        with patch.object(sys, "executable", str(root / "python.exe")):
            self.assertEqual(config._startup_command(), f'"{root}\\python.exe" -I "{script}" --minimized')
            (root / "pythonw.exe").touch()  # starts without a console window
            self.assertEqual(config._startup_command(), f'"{root}\\pythonw.exe" -I "{script}" --minimized')


if __name__ == "__main__":
    unittest.main()
