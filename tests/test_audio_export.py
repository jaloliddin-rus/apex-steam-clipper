from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import imageio_ffmpeg
import numpy as np

from apex_clipper.steam import SteamSession, _ffmpeg_info, _is_hevc_video, export_clip, parse_session, probe_duration_sec, probe_no_sound


def ffmpeg(*args: str, cwd: Path | None = None) -> bytes:
    result = subprocess.run(
        [imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", *args],
        capture_output=True, check=False, timeout=30, cwd=cwd,
    )
    if result.returncode:
        raise AssertionError(result.stderr.decode("utf-8", errors="replace"))
    return result.stdout


def generate_recording(*output_args: str) -> None:
    ffmpeg(
        "-f", "lavfi", "-i", "color=c=blue:s=64x64:r=25:d=6",
        "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=48000:duration=6",
        "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264", "-threads:v", "1",
        "-bf", "0", "-g", "25", "-c:a", "aac", *output_args, cwd=Path(output_args[-1]).parent,
    )


def decode_audio(clip: Path) -> np.ndarray:
    # Fill timestamp gaps with silence on decode, as a synchronized player would.
    pcm = ffmpeg(
        "-i", str(clip), "-map", "0:a:0", "-af", "aresample=async=1:first_pts=0",
        "-ac", "1", "-ar", "8000", "-f", "s16le", "pipe:1",
    )
    return np.frombuffer(pcm, dtype="<i2").astype(np.int32)


def peak_during(samples: np.ndarray, seconds: float) -> int:
    start = round(seconds * 8000)
    return int(np.abs(samples[start : start + 800]).max())


class AudioExportTests(unittest.TestCase):
    def test_keeps_available_audio_at_original_times(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            generate_recording("-f", "dash", "-seg_duration", "1", (root / "session.mpd").as_posix())
            # Export seconds 1..5. Remove the first and third audio fragments in that range.
            (root / "chunk-stream1-00002.m4s").unlink()
            (root / "chunk-stream1-00004.m4s").unlink()
            session = parse_session(root)
            self.assertIsNotNone(session)
            clip = root / "highlight.mp4"
            self.assertEqual(export_clip(session, 1.0, 5.0, clip), clip)
            samples = decode_audio(clip)
            self.assertEqual(peak_during(samples, 0.4), 0)
            self.assertGreater(peak_during(samples, 1.4), 1000)
            self.assertEqual(peak_during(samples, 2.4), 0)
            self.assertGreater(peak_during(samples, 3.4), 1000)

    def test_keeps_audio_stored_with_video(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            source = root / "source.mp4"
            generate_recording("-movflags", "+frag_keyframe+empty_moov+default_base_moof", str(source))
            data = source.read_bytes()
            # Split this generated fragmented MP4 at its first movie fragment.
            first_fragment = data.index(b"moof") - 4
            (root / "init-stream0.m4s").write_bytes(data[:first_fragment])
            (root / "chunk-stream0-00001.m4s").write_bytes(data[first_fragment:])
            session = parse_session(root)
            self.assertIsNotNone(session)
            clip = root / "highlight.mp4"
            self.assertEqual(export_clip(session, 0, 3.0, clip), clip)
            self.assertGreater(peak_during(decode_audio(clip), 0.4), 1000)


def _session_with_audio(sizes: list[int], seg_duration: float = 3.0) -> SteamSession:
    return SteamSession(
        folder=Path("sess"),
        session_id="bg_1172470_20261226_154210",
        app_id="1172470",
        width=1920,
        height=1080,
        seg_duration=seg_duration,
        video_init=Path("init0"),
        video_chunks=[(i + 1, Path(f"v{i + 1}")) for i in range(len(sizes))],
        audio_init=Path("init1"),
        audio_chunks={i + 1: Path(f"a{i + 1}") for i in range(len(sizes))},
        audio_bytes={i + 1: sz for i, sz in enumerate(sizes)},
    )


class SoundDetectionTests(unittest.TestCase):
    def test_no_sound_and_silent_tail_tolerate_mic_bursts(self) -> None:
        # 88% silent (16 KB) with occasional 1-2 chunk mic bursts (65 KB), like Dec 26
        mic_only: list[int] = []
        for i in range(100):
            mic_only.append(65_000 if i % 9 == 0 else 16_000)
        sess = _session_with_audio(mic_only)
        self.assertTrue(sess.no_sound)
        self.assertGreaterEqual(sess.silent_tail_sec, 120.0)

        # Working game sound: 90% loud, 10% quiet
        game_ok = [16_000 if i % 10 == 0 else 65_000 for i in range(100)]
        sess_ok = _session_with_audio(game_ok)
        self.assertFalse(sess_ok.no_sound)
        self.assertLess(sess_ok.silent_tail_sec, 15.0)

        # Silent earlier, then 15 s (5 chunks) of continuous sound at the end
        recovered = [16_000] * 50 + [65_000] * 5
        self.assertEqual(_session_with_audio(recovered).silent_tail_sec, 0.0)

    def test_probe_no_sound_flags_sparse_mic_only_audio(self) -> None:
        with patch("apex_clipper.steam._ffmpeg_info", return_value="Audio: aac (LC), 48000 Hz, stereo, fltp, 40 kb/s"):
            self.assertTrue(probe_no_sound(Path("mic_only.mp4")))
        with patch("apex_clipper.steam._ffmpeg_info", return_value="Audio: aac (LC), 48000 Hz, stereo, fltp, 45 kb/s"):
            self.assertFalse(probe_no_sound(Path("boundary.mp4")))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loud = root / "loud.mp4"
            silent = root / "silent.mp4"
            generate_recording("-c:v", "libx264", "-pix_fmt", "yuv420p", str(loud))
            ffmpeg(
                "-f", "lavfi", "-i", "color=c=blue:s=64x64:r=25:d=4",
                "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                "-t", "4", "-c:v", "libx264", "-threads:v", "1", "-pix_fmt", "yuv420p",
                "-c:a", "aac", str(silent),
            )
            self.assertFalse(probe_no_sound(loud))
            self.assertTrue(probe_no_sound(silent))


class CompatibleExportTests(unittest.TestCase):
    def test_export_clip_converts_hevc_session_to_full_quality_h264(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ffmpeg(
                "-f", "lavfi", "-i", "color=c=blue:s=320x180:r=60:d=6",
                "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=48000:duration=6",
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "log-level=error",
                "-bf", "0", "-g", "120",
                "-pix_fmt", "yuvj420p", "-color_range", "pc", "-tag:v", "hev1",
                "-c:a", "aac", "-f", "dash", "-seg_duration", "2",
                (root / "session.mpd").as_posix(),
                cwd=root,
            )
            session = parse_session(root)
            self.assertIsNotNone(session)
            self.assertTrue(_is_hevc_video(session.video_codec, session.video_init.read_bytes()))
            clip = root / "highlight.mp4"
            self.assertEqual(export_clip(session, 0.0, 6.0, clip), clip)
            info = _ffmpeg_info(clip)
            self.assertIn("h264 (High)", info)
            self.assertIn("yuv420p(tv, bt709", info)
            self.assertIn("320x180", info)
            self.assertIn("60 fps", info)
            self.assertIn("aac (LC)", info)
            self.assertAlmostEqual(probe_duration_sec(clip), 6.0, delta=0.5)
            data = clip.read_bytes()
            self.assertLess(data.index(b"moov"), data.index(b"mdat"))

    def test_export_clip_hevc_missing_audio_fragment_keeps_later_audio(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ffmpeg(
                "-f", "lavfi", "-i", "color=c=red:s=320x180:r=25:d=6",
                "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=48000:duration=6",
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "log-level=error",
                "-bf", "0", "-g", "50",
                "-pix_fmt", "yuv420p", "-tag:v", "hev1",
                "-c:a", "aac", "-f", "dash", "-seg_duration", "2",
                (root / "session.mpd").as_posix(),
                cwd=root,
            )
            (root / "chunk-stream1-00002.m4s").unlink()
            session = parse_session(root)
            self.assertIsNotNone(session)
            clip = root / "highlight.mp4"
            self.assertEqual(export_clip(session, 0.0, 6.0, clip), clip)
            info = _ffmpeg_info(clip)
            self.assertIn("h264 (High)", info)
            self.assertIn("yuv420p(tv, bt709", info)
            samples = decode_audio(clip)
            self.assertGreater(peak_during(samples, 0.4), 1000)
            self.assertEqual(peak_during(samples, 2.4), 0)
            self.assertGreater(peak_during(samples, 4.4), 1000)

    def test_is_hevc_video_detects_hevc_and_keeps_h264_lossless(self) -> None:
        self.assertFalse(_is_hevc_video("avc1.64002a", b""))
        self.assertFalse(_is_hevc_video("avc3.64002a", b""))
        self.assertTrue(_is_hevc_video("hev1.2.4.L123.B0", b""))
        self.assertTrue(_is_hevc_video("hvc1.1.6.L120.90", b""))
        self.assertTrue(_is_hevc_video("", b"....hvcC...."))
        self.assertFalse(_is_hevc_video("", b"....avcC...."))
