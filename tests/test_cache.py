import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from apex_clipper.cache import SessionCache
from apex_clipper.steam import discover_sessions_in_path


class SessionCacheTests(unittest.TestCase):
    def _create_session(self, root: Path):
        session_dir = root / "video" / "bg_1172470_20261217_064500"
        session_dir.mkdir(parents=True)
        (session_dir / "init-stream0.m4s").write_bytes(b"init")
        (session_dir / "chunk-stream0-0.m4s").write_bytes(b"chunk")
        (session_dir / "session.mpd").write_text("<MPD/>", encoding="utf-8")
        return discover_sessions_in_path(root)[0]

    def test_new_recorded_and_removed_status(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            session = self._create_session(root / "recordings")
            cache = SessionCache(root / "output")

            self.assertEqual(cache.status(session), "new")
            cache.record(session, speed_mode="accurate", windows=[], clip_paths=[])
            self.assertEqual(cache.status(session), "cached")
            self.assertEqual(cache.last_chunk(session.session_id), 0)

            cache.remove(session.session_id)
            self.assertEqual(cache.status(session), "new")

    def test_history_that_cannot_be_read_for_a_moment_is_not_lost(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            session = self._create_session(root)
            (root / ".clipper_state.json").write_text('{"older session": 17}', encoding="utf-8")
            cache = SessionCache(root)
            with patch.object(Path, "read_text", side_effect=PermissionError("open in another program")):
                cache.record(session, speed_mode="accurate", windows=[], clip_paths=[])
            again = SessionCache(root)
            self.assertEqual((again.last_chunk("older session"), again.status(session)), (17, "cached"))

    def test_resaving_legacy_events_omits_recognized_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_path = root / ".clipper_state.json"
            event = {"time_sec": 8, "kind": "knock", "text": "KNOCKED DOWN ExamplePlayer"}
            cache_path.write_text(json.dumps({"session": {"events": [event]}}), encoding="utf-8")
            cache = SessionCache(root)
            cache.save()
            entry = json.loads(cache_path.read_text(encoding="utf-8"))["session"]
            self.assertEqual(entry["events"], [{"time_sec": 8, "kind": "knock"}])

    def test_load_migrates_legacy_chunk_cache(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir)
            (output / ".clipper_state.json").write_text(
                json.dumps({"bg_1172470_20261217_064500": 17}),
                encoding="utf-8",
            )

            cache = SessionCache(output)

            self.assertEqual(cache.last_chunk("bg_1172470_20261217_064500"), 17)


if __name__ == "__main__":
    unittest.main()
