import tempfile
import unittest
from pathlib import Path

from apex_clipper.steam import _parse_mpd_meta, discover_sessions_in_path


class SteamTests(unittest.TestCase):
    def test_parse_mpd_video_dimensions_and_segment_duration(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            mpd = Path(temp_dir) / "session.mpd"
            mpd.write_text(
                '<MPD><Period><AdaptationSet contentType="video">'
                '<Representation width="1280" height="720">'
                '<SegmentTemplate timescale="1000" duration="4000"/>'
                "</Representation></AdaptationSet></Period></MPD>",
                encoding="utf-8",
            )

            self.assertEqual(_parse_mpd_meta(mpd), (1280, 720, 4.0))

    def test_parse_mpd_rejects_doctype_and_uses_defaults(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            mpd = Path(temp_dir) / "session.mpd"
            mpd.write_text(
                '<!DOCTYPE MPD [<!ENTITY x "x">]><MPD>&x;</MPD>',
                encoding="utf-8",
            )

            self.assertEqual(_parse_mpd_meta(mpd), (1920, 1080, 3.0))

    def test_discover_sessions_finds_fg_recording_folder(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            recordings = Path(temp_dir)
            session_dir = recordings / "video" / "fg_1172470_20261217_064500"
            session_dir.mkdir(parents=True)
            (session_dir / "init-stream0.m4s").write_bytes(b"init")
            (session_dir / "chunk-stream0-0.m4s").write_bytes(b"chunk")
            (session_dir / "session.mpd").write_text(
                '<MPD><Period><AdaptationSet mimeType="video/mp4">'
                '<Representation width="1920" height="1080">'
                '<SegmentTemplate timescale="1000" duration="3000"/>'
                "</Representation></AdaptationSet></Period></MPD>",
                encoding="utf-8",
            )

            sessions = discover_sessions_in_path(recordings)

            self.assertEqual(len(sessions), 1)
            self.assertEqual(sessions[0].session_id, session_dir.name)
            self.assertEqual(sessions[0].video_chunks[0][0], 0)


if __name__ == "__main__":
    unittest.main()
