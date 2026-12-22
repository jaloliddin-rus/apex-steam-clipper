import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from apex_clipper.cache import SessionCache, StarredClips
from apex_clipper.detector import ClipWindow, Event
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


class ClipEventsTests(unittest.TestCase):
    SID = "bg_1172470_20261220_002509"
    FOLDER = "2026-12-20_00-25-09/"

    def setUp(self):
        self.out = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def old_history(self, events, files):
        """What version 0.1.1 wrote: event times only for the whole recording."""
        entry = {"last_chunk_num": 3287, "events": [{"time_sec": t, "kind": k} for t, k in events], "clip_files": files}
        (self.out / ".clipper_state.json").write_text(json.dumps({self.SID: entry}), encoding="utf-8")

    def test_events_of_old_clips_are_worked_out_from_their_names(self):
        first = self.FOLDER + "apex_20261220_002509_c00893_00m16s_knock.mp4"
        second = self.FOLDER + "apex_20261220_002509_c00933_02m16s_wipe_2knocks.mp4"
        wrong = self.FOLDER + "apex_20261220_002509_c01014_06m20s_knock.mp4"  # there is an elimination at that time
        foreign = "my own.mp4"
        self.old_history(
            [(31.0, "knock"), (151.0, "knock"), (176.5, "knock"), (180.0, "squad_wipe"), (395.0, "elimination"), ("x", "knock")],
            [second, first, wrong, foreign],
        )
        self.assertEqual(
            SessionCache(self.out).clip_events,
            {first: [(16.0, "knock")], second: [(16.0, "knock"), (41.5, "knock"), (45.0, "squad_wipe")]},
        )

    def test_events_are_not_guessed_if_the_names_count_from_another_start(self):
        """A version between 0.1.1 and this one counted the names from the real start, and the events from what was left."""
        without_number = self.FOLDER + "apex_20261220_002509_00m16s_knock.mp4"
        with_number = self.FOLDER + "apex_20261220_002509_c00893_00m16s_knock.mp4"
        for file, total, known in ((without_number, 3287, True), (without_number, 2400, False), (with_number, 2400, True)):
            with self.subTest(file=file, total=total):
                self.old_history([(31.0, "knock")], [file])
                path = self.out / ".clipper_state.json"
                history = json.loads(path.read_text(encoding="utf-8"))
                history[self.SID]["total_chunks"] = total  # fewer than the number of the last one: Steam deleted the first ones
                path.write_text(json.dumps(history), encoding="utf-8")
                self.assertEqual(SessionCache(self.out).clip_events, {file: [(16.0, "knock")]} if known else {})

    def test_events_are_not_worked_out_again_after_a_new_scan(self):
        """A new scan counts from what Steam has left by then, so its events could look like those of an old clip."""
        clip = self.FOLDER + "apex_20261220_002509_00m38s_knock.mp4"
        self.old_history([(23.0, "knock")], [clip])  # Steam had deleted the first 30 s, so it really is at 53 s
        self.assertEqual(SessionCache(self.out).clip_events, {})
        SessionCache(self.out).save()
        path = self.out / ".clipper_state.json"
        history = json.loads(path.read_text(encoding="utf-8"))
        history[self.SID]["events"].append({"time_sec": 47.0, "kind": "knock"})
        path.write_text(json.dumps(history), encoding="utf-8")
        self.assertEqual(SessionCache(self.out).clip_events, {})

    def test_events_are_worked_out_again_if_an_old_version_was_used_in_between(self):
        clip = self.FOLDER + "apex_20261220_002509_00m16s_knock.mp4"
        self.old_history([(31.0, "knock")], [clip])
        path = self.out / ".clipper_state.json"
        history = json.loads(path.read_text(encoding="utf-8"))
        history["clip_events"] = {"session_id": "clip_events", "last_chunk_num": -1, "events": [], "clip_files": []}
        path.write_text(json.dumps(history), encoding="utf-8")  # the old version took the list for a recording
        self.assertEqual(SessionCache(self.out).clip_events, {clip: [(16.0, "knock")]})

    def test_events_of_clips_outlive_their_recording(self):
        clip = self.FOLDER + "apex_20261220_002509_00m16s_knock.mp4"
        for forget in (lambda c: c.remove(self.SID), lambda c: c.clear()):
            self.old_history([(31.0, "knock")], [clip])
            cache = SessionCache(self.out)
            forget(cache)
            again = SessionCache(self.out)
            self.assertEqual((again.get(self.SID), again.clip_events), (None, {clip: [(16.0, "knock")]}))

    def test_events_are_stored_when_a_clip_is_recorded(self):
        session = SessionCacheTests()._create_session(self.out / "recordings")
        win = ClipWindow(12.0, 38.0, [Event(27.4, "knock", "", 1.0), Event(30.0, "elimination", "", 1.0), Event(9.0, "knock", "", 1.0)])
        cache = SessionCache(self.out)
        cache.record(session, speed_mode="accurate", windows=[win, win], clip_paths=[self.out / "s" / "a.mp4", None])
        self.assertEqual(SessionCache(self.out).clip_events, {"s/a.mp4": [(15.4, "knock"), (18.0, "elimination")]})

    def test_damaged_events_are_left_out(self):
        good = {"a.mp4": [[16.0, "knock"]]}
        for bad in ({"b.mp4": 5}, {"b.mp4": [[1]]}, {"b.mp4": [["x", "knock"]]}, {"b.mp4": None}):
            (self.out / ".clipper_state.json").write_text(json.dumps({"clip_events": good | bad}), encoding="utf-8")
            self.assertEqual(SessionCache(self.out).clip_events, {"a.mp4": [(16.0, "knock")]})
        (self.out / ".clipper_state.json").write_text(json.dumps({"clip_events": [1]}), encoding="utf-8")
        self.assertEqual(SessionCache(self.out).clip_events, {})

    def test_new_clips_folder_takes_the_history_over(self):
        session = SessionCacheTests()._create_session(self.out / "recordings")
        old, new = self.out / "old", self.out / "new"
        old.mkdir(), new.mkdir()
        (old / ".clipper_state.json").write_text('{"a": 10, "b": 20, "clip_events": {"x.mp4": [[1, "knock"]]}}', encoding="utf-8")
        (new / ".clipper_state.json").write_text('{"b": 30, "c": 5}', encoding="utf-8")
        SessionCache(new).take_over(old)
        cache = SessionCache(new)
        self.assertEqual([cache.last_chunk(sid) for sid in "abc"], [10, 30, 5])
        self.assertEqual(cache.clip_events, {"x.mp4": [(1.0, "knock")]})
        self.assertEqual(cache.status(session), "new")

    def test_events_are_not_taken_over_for_another_clip_with_the_same_name(self):
        """The player goes back to a folder that he used before. Steam deleted something in the meantime."""
        old, new = self.out / "old", self.out / "new"
        files = {"moved.mp4": (None, b"12"), "copied.mp4": (b"12", b"12"), "other.mp4": (b"1", b"12"), "stays.mp4": (b"1", None)}
        for folder, i in ((old, 0), (new, 1)):
            folder.mkdir()
            for name, contents in files.items():
                if contents[i] is not None:
                    (folder / name).write_bytes(contents[i])
        history = {"clip_events": {name: [[1, "knock"]] for name in files}}
        (old / ".clipper_state.json").write_text(json.dumps(history), encoding="utf-8")
        SessionCache(new).take_over(old)
        self.assertEqual(sorted(SessionCache(new).clip_events), ["copied.mp4", "moved.mp4", "stays.mp4"])


class StarredClipsTests(unittest.TestCase):
    def setUp(self):
        self.out = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_stars_are_kept_in_the_clips_folder(self):
        stars = StarredClips(self.out)
        self.assertNotIn("s/a.mp4", stars)
        stars.set_starred("s/a.mp4", True)
        stars.set_starred("b.mp4", True)
        stars.set_starred("b.mp4", False)
        self.assertIn("s/a.mp4", stars)
        again = StarredClips(self.out)
        self.assertTrue("s/a.mp4" in again and "b.mp4" not in again)

    def test_stars_that_cannot_be_read_for_a_moment_are_not_lost(self):
        StarredClips(self.out).set_starred("a.mp4", True)
        locked = patch.object(Path, "read_text", side_effect=PermissionError("open in another program"))
        with locked:
            stars = StarredClips(self.out)
            self.assertRaises(OSError, stars.set_starred, "b.mp4", True)
        self.assertNotIn("b.mp4", stars)
        stars.set_starred("b.mp4", True)
        self.assertTrue(all(f in StarredClips(self.out) for f in ("a.mp4", "b.mp4")))

    def test_damaged_list_counts_as_empty(self):
        for text in ("{", "{}", "[1, null]"):
            (self.out / "starred_clips.json").write_text(text, encoding="utf-8")
            self.assertNotIn("a.mp4", StarredClips(self.out))


if __name__ == "__main__":
    unittest.main()
