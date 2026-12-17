from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest

import imageio_ffmpeg
import numpy as np

from apex_clipper.steam import export_clip, parse_session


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
