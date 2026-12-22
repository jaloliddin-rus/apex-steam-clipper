from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
import threading

from apex_clipper.detector import ClipWindow
from apex_clipper.steam import SteamSession

CACHE_FILENAME = ".clipper_state.json"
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


class SessionCache:
    """Persistent per-session scan cache (backwards-compatible with legacy {sid: int} files)."""

    def __init__(self, output_dir: Path) -> None:
        self.output_dir = Path(output_dir)
        self.path = self.output_dir / CACHE_FILENAME
        self._entries: dict[str, CachedSession] = {}
        self.load()

    def load(self) -> None:
        with _CACHE_LOCK:
            self._entries.clear()
            if not self.path.exists():
                return
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                return
            if not isinstance(raw, dict):
                return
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
                            if isinstance(event, dict) and "time_sec" in event and "kind" in event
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

    def save(self) -> None:
        with _CACHE_LOCK:
            self.output_dir.mkdir(parents=True, exist_ok=True)
            payload = {sid: asdict(entry) for sid, entry in sorted(self._entries.items())}
            fd, tmp_name = tempfile.mkstemp(prefix=f".{self.path.name}.", suffix=".tmp", dir=str(self.output_dir))
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(payload, indent=2))
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp_path, self.path)
            except Exception:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise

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
            for p in clip_paths:
                if p is None:
                    continue
                try:
                    rel = p.resolve().relative_to(out_root).as_posix()
                except (OSError, ValueError):
                    rel = p.name
                if rel not in files:
                    files.append(rel)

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
        with _CACHE_LOCK:
            self._entries.clear()
            if self.path.exists():
                try:
                    self.path.unlink()
                except OSError:
                    pass
