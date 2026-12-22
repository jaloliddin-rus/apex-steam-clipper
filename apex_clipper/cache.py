from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
import logging
from pathlib import Path
import threading

from apex_clipper.clip_info import CHUNK_SEC, parse_clip_name
from apex_clipper.config import write_text_atomic
from apex_clipper.detector import ClipWindow
from apex_clipper.steam import SteamSession

logger = logging.getLogger("apex_clipper")
CACHE_FILENAME = ".clipper_state.json"
STARS_FILENAME = "starred_clips.json"
_CLIP_EVENTS = "clip_events"  # stands in the file next to the recordings
_CACHE_LOCK = threading.RLock()


@dataclass
class CachedSession:
    session_id: str
    last_chunk_num: int
    total_chunks: int = 0
    scanned_at: str = ""
    speed_mode: str = "accurate"
    clip_count: int = 0
    events: list[dict] = field(default_factory=list)
    clip_files: list[str] = field(default_factory=list)


def _read_clip_events(raw: object) -> dict[str, list[tuple[float, str]]]:
    events: dict[str, list[tuple[float, str]]] = {}
    for file, marks in raw.items() if isinstance(raw, dict) else ():
        try:
            events[file] = [(float(sec), str(kind)) for sec, kind in marks]
        except (TypeError, ValueError):
            continue
    return events


class SessionCache:
    """Persistent per-session scan cache (backwards-compatible with legacy {sid: int} files).

    clip_events tells what happens in each clip: clip file, as in clip_files -> (seconds into the clip, kind of event).
    It stays when a recording is deleted or forgotten, because its clips stay too.
    """

    def __init__(self, output_dir: Path) -> None:
        self.output_dir = Path(output_dir)
        self.path = self.output_dir / CACHE_FILENAME
        self._entries: dict[str, CachedSession] = {}
        self.clip_events: dict[str, list[tuple[float, str]]] = {}
        self.load()

    def load(self) -> None:
        with _CACHE_LOCK:
            if not self.path.exists():
                self._entries.clear()
                return
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                return  # keep what is known, or the next record() would forget all other sessions
            self._entries.clear()
            if not isinstance(raw, dict):
                return
            marks = raw.pop(_CLIP_EVENTS, None)
            # Versions up to 0.1.1 do not write this list, and if they find it, they turn it into a recording.
            by_old_version = not isinstance(marks, dict) or "session_id" in marks
            self.clip_events = {} if by_old_version else _read_clip_events(marks)
            for sid, val in raw.items():
                if isinstance(val, int) and not isinstance(val, bool):
                    # Migrate legacy {session_id: last_chunk_num} format cleanly
                    self._entries[str(sid)] = CachedSession(session_id=str(sid), last_chunk_num=val)
                elif isinstance(val, dict):
                    try:
                        raw_events = val.get("events", [])
                        events = [
                            {"time_sec": event["time_sec"], "kind": event["kind"]}
                            for event in (raw_events if isinstance(raw_events, list) else [])
                            if isinstance(event, dict) and isinstance(event.get("time_sec"), (int, float)) and "kind" in event
                        ]
                        raw_files = val.get("clip_files", [])
                        self._entries[str(sid)] = CachedSession(
                            session_id=str(sid),
                            last_chunk_num=int(val.get("last_chunk_num", -1)),
                            total_chunks=int(val.get("total_chunks", 0)),
                            scanned_at=str(val.get("scanned_at", "")),
                            speed_mode=str(val.get("speed_mode", "accurate")),
                            clip_count=int(val.get("clip_count", 0)),
                            events=events,
                            clip_files=[str(x) for x in raw_files] if isinstance(raw_files, list) else [],
                        )
                    except (TypeError, ValueError):
                        continue
            if by_old_version:  # only then: later scans may count from another start
                for entry in self._entries.values():
                    self._find_events_of_old_clips(entry)

    def _find_events_of_old_clips(self, entry: CachedSession) -> None:
        """Versions up to 0.1.1 kept only the event times of the whole recording, counted like the names of its clips."""
        clips = [(info.name_sec // CHUNK_SEC * CHUNK_SEC, file, info.counts)
                 for file in entry.clip_files if (info := parse_clip_name(file.rsplit("/", 1)[-1]))
                 and (info.start_sec != info.name_sec or not 0 < entry.total_chunks < entry.last_chunk_num)]
        clips.sort(key=lambda clip: clip[0])
        for i, (start, file, counts) in enumerate(clips):
            end = clips[i + 1][0] if i + 1 < len(clips) else float("inf")
            marks = [(ev["time_sec"] - start, ev["kind"]) for ev in entry.events if start <= ev["time_sec"] < end]
            if Counter(kind for _, kind in marks) == counts:  # else better none than wrong
                self.clip_events[file] = marks

    def save(self) -> None:
        with _CACHE_LOCK:
            self.output_dir.mkdir(parents=True, exist_ok=True)
            payload: dict = {sid: asdict(entry) for sid, entry in sorted(self._entries.items())}
            payload[_CLIP_EVENTS] = self.clip_events
            write_text_atomic(self.path, json.dumps(payload, indent=2))

    def get(self, session_id: str) -> CachedSession | None:
        return self._entries.get(session_id)

    def last_chunk(self, session_id: str) -> int:
        entry = self._entries.get(session_id)
        return entry.last_chunk_num if entry is not None else -1

    def resume_index(self, session: SteamSession) -> int:
        """Index of the first chunk that has not been scanned yet (0 for a new session)."""
        last_done = self.last_chunk(session.session_id)
        return next((i for i, (num, _) in enumerate(session.video_chunks) if num > last_done), len(session.video_chunks))

    def status(self, session: SteamSession) -> str:
        """Return 'new', 'partial' (new chunks appended), or 'cached'."""
        entry = self._entries.get(session.session_id)
        if entry is None:
            return "new"
        if session.last_chunk_num > entry.last_chunk_num:
            return "partial"
        return "cached"

    def record(
        self,
        session: SteamSession,
        *,
        speed_mode: str,
        windows: list[ClipWindow],
        clip_paths: list[Path | None],
        through_chunk_num: int | None = None,
    ) -> None:
        """Remember that the session is scanned through this chunk (default: all of it)."""
        through = session.last_chunk_num if through_chunk_num is None else through_chunk_num
        with _CACHE_LOCK:
            self.load()
            prev = self._entries.get(session.session_id)
            ev_list = list(prev.events) if prev and through > prev.last_chunk_num else []
            for win in windows:
                for ev in win.events:
                    # Privacy: do not persist opponent gamer tags (ev.text) on disk
                    ev_list.append({"time_sec": round(ev.time_sec, 1), "kind": ev.kind})
            files = list(prev.clip_files) if prev and through > prev.last_chunk_num else []
            try:
                out_root = self.output_dir.resolve()
            except OSError:
                out_root = self.output_dir
            for win, p in zip(windows, clip_paths):
                if p is None:
                    continue
                try:
                    rel = p.resolve().relative_to(out_root).as_posix()
                except (OSError, ValueError):
                    rel = p.name
                if rel not in files:
                    files.append(rel)
                if not win.kept:
                    self.clip_events[rel] = win.marks

            self._entries[session.session_id] = CachedSession(
                session_id=session.session_id,
                last_chunk_num=through,
                total_chunks=len(session.video_chunks),
                scanned_at=datetime.now().strftime("%Y-%m-%d %H:%M"),
                speed_mode=speed_mode,
                clip_count=len(files) if files else len(windows),
                events=ev_list,
                clip_files=files,
            )
            self.save()

    def remove(self, session_id: str) -> None:
        with _CACHE_LOCK:
            self.load()
            if session_id in self._entries:
                del self._entries[session_id]
                self.save()

    def clear(self) -> None:
        """Forget which recordings were scanned."""
        with _CACHE_LOCK:
            self.load()
            self._entries.clear()
            self.save()

    def take_over(self, other_dir: Path) -> None:
        """Learn from another clips folder what was scanned already, so that it is not scanned again for this one."""
        other = SessionCache(other_dir)
        with _CACHE_LOCK:
            self.load()
            for sid, entry in other._entries.items():
                if entry.last_chunk_num > self.last_chunk(sid):
                    self._entries[sid] = entry
            for file, marks in other.clip_events.items():
                sizes = {path.stat().st_size for path in (self.output_dir / file, other.output_dir / file) if path.exists()}
                if len(sizes) < 2:  # else both folders have a clip with this name, but not the same one
                    self.clip_events.setdefault(file, marks)
            self.save()


class StarredClips:
    """The clips that the player marked with a star, as in clip_files. The list is in the clips folder and moves with it."""

    def __init__(self, output_dir: Path) -> None:
        self.path = Path(output_dir) / STARS_FILENAME
        self._files: set[str] = set()
        try:
            self._files = self._read()
        except OSError as exc:
            logger.warning("Could not read the starred clips: %s", exc)

    def _read(self) -> set[str]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return set()
        return {file for file in raw if isinstance(file, str)} if isinstance(raw, list) else set()

    def __contains__(self, file: str) -> bool:
        return file in self._files

    def set_starred(self, file: str, starred: bool) -> None:
        """Raises OSError if the list cannot be read or written. Nothing is changed then."""
        files = self._read()  # not from memory: if the first reading failed, this would throw all stars away
        files = files | {file} if starred else files - {file}
        write_text_atomic(self.path, json.dumps(sorted(files), indent=1))
        self._files = files
