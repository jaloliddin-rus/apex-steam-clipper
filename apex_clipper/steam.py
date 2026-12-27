from __future__ import annotations

from dataclasses import dataclass, field
import itertools
import logging
import math
import os
from pathlib import Path
import queue
import re
import struct
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from typing import Callable, Iterator

import imageio_ffmpeg
import numpy as np

from apex_clipper.config import is_reparse_point, is_unc_or_device_path

logger = logging.getLogger("apex_clipper")
APEX_APP_ID = "1172470"
_CHUNK_RE = re.compile(r"^chunk-stream([01])-(\d+)\.m4s$")
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_DIM_RE = re.compile(r"Video:.*?,\s*(\d{2,5})x(\d{2,5})(?:\s|,|\[)")
_PTS_RE = re.compile(r"pts_time:([0-9.]+)")
_SHOWINFO_RE = re.compile(r"\bn:\s*(\d+)\b.*?\bpts_time:([0-9.]+)")
# FFmpeg gets no console window, and lets other programs go first.
_BACKGROUND = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
_PROC_LOCK = threading.Lock()
_ACTIVE_PROCS: set[subprocess.Popen] = set()
_D3D11_AUTO_FAILED = False
_AUDIO_KBPS_RE = re.compile(r"Audio:.*?(\d+) kb/s")
# Steam writes about 26,000 bytes of audio per second. Pure silence is only container overhead (about 5,300).
_SILENT_AUDIO_BYTES_PER_SEC = 10_000


class _ChunkReadError(RuntimeError):
    """Raised when reading .m4s chunk bytes from disk fails (not a GPU decode error)."""


class SessionDeletedError(_ChunkReadError):
    """Raised when Steam deleted the whole recording before or while it was scanned."""

    def __init__(self) -> None:
        super().__init__("Steam already deleted this recording")


def _register_proc(proc: subprocess.Popen) -> None:
    with _PROC_LOCK:
        _ACTIVE_PROCS.add(proc)


def _unregister_proc(proc: subprocess.Popen) -> None:
    with _PROC_LOCK:
        _ACTIVE_PROCS.discard(proc)


def terminate_active_ffmpeg(*, force_kill: bool = False) -> None:
    """Immediately terminate all active FFmpeg child processes for prompt cancel/shutdown."""
    with _PROC_LOCK:
        procs = list(_ACTIVE_PROCS)
    for proc in procs:
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
    if force_kill:
        for proc in procs:
            if proc.poll() is None:
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                except OSError:
                    pass


@dataclass(frozen=True)
class SteamSession:
    folder: Path
    session_id: str
    app_id: str
    width: int
    height: int
    seg_duration: float
    video_init: Path
    video_chunks: list[tuple[int, Path]]
    audio_init: Path | None
    audio_chunks: dict[int, Path]
    kind: str = "background"  # "background" | "clip"
    chunk_durations: tuple[float, ...] = ()
    mpd_has_dims: bool = True
    cached_size_bytes: int = -1
    audio_bytes: dict[int, int] = field(default_factory=dict)  # audio chunk number -> file size

    @property
    def deleted_head_sec(self) -> float:
        """Seconds Steam already deleted from the start of this recording (its background buffer was full)."""
        if self.kind == "clip" or not self.video_chunks:
            return 0.0
        return max(0, self.video_chunks[0][0] - 1) * self.seg_duration

    def _is_silent_chunk(self, num: int) -> bool:
        return self.audio_bytes[num] < _SILENT_AUDIO_BYTES_PER_SEC * self.seg_duration

    @property
    def no_sound(self) -> bool:
        """True when Steam recorded mostly silence (e.g. game sound dropped, with at most occasional mic audio)."""
        silent = sum(self._is_silent_chunk(num) for num in self.audio_bytes)
        return silent > 0 and silent >= 0.7 * len(self.audio_bytes)

    @property
    def silent_tail_sec(self) -> float:
        """Length of the mostly-silent stretch at the end of the recording (tolerates occasional mic bursts)."""
        silent = 0
        loud_run = 0
        best = 0
        for total, num in enumerate(sorted(self.audio_bytes, reverse=True), start=1):
            if self._is_silent_chunk(num):
                silent += 1
                loud_run = 0
                if silent >= 0.7 * total:
                    best = total
            else:
                loud_run += 1
                if loud_run * self.seg_duration >= 15.0:
                    break
        return best * self.seg_duration

    def chunk_start_sec(self, idx: int) -> float:
        idx = max(0, min(idx, len(self.video_chunks)))
        if not self.chunk_durations:
            return idx * self.seg_duration
        n_known = min(idx, len(self.chunk_durations))
        total = sum(self.chunk_durations[:n_known])
        if idx > n_known:
            total += (idx - n_known) * self.seg_duration
        return total

    def chunk_index_for_time(self, t_sec: float, *, ceil_end: bool = False) -> int:
        total_chunks = len(self.video_chunks)
        if total_chunks <= 1:
            return 0
        if not self.chunk_durations:
            if ceil_end:
                return min(total_chunks - 1, max(0, int(math.ceil(t_sec / self.seg_duration)) - 1))
            return min(total_chunks - 1, max(0, int(math.floor(t_sec / self.seg_duration))))
        if t_sec <= 0.0:
            return 0
        acc = 0.0
        for i in range(total_chunks):
            d = self.chunk_durations[i] if i < len(self.chunk_durations) else self.seg_duration
            nxt = acc + d
            if ceil_end:
                if nxt >= t_sec - 1e-6:
                    return i
            else:
                if nxt > t_sec + 1e-6:
                    return i
            acc = nxt
        return total_chunks - 1

    @property
    def duration_sec(self) -> float:
        return self.chunk_start_sec(len(self.video_chunks))

    @property
    def size_mb(self) -> float:
        if self.cached_size_bytes >= 0:
            return self.cached_size_bytes / (1024 * 1024)
        total = 0
        for _, p in self.video_chunks:
            try:
                total += p.stat().st_size
            except OSError:
                pass
        return total / (1024 * 1024)

    @property
    def last_chunk_num(self) -> int:
        return self.video_chunks[-1][0] if self.video_chunks else -1

    @property
    def latest_mtime(self) -> float:
        mtimes: list[float] = []
        for p in (self.folder, self.video_chunks[-1][1] if self.video_chunks else None, self.folder / "session.mpd"):
            if p is None:
                continue
            try:
                mtimes.append(p.stat().st_mtime)
            except OSError:
                pass
        return max(mtimes, default=0.0)

    @property
    def is_deleted(self) -> bool:
        """True once the recording is gone. Steam deletes the oldest chunks first, so the newest one goes last."""
        return not (self.video_init.exists() and self.video_chunks[-1][1].exists())

    @property
    def is_growing(self) -> bool:
        """True while Steam is still adding chunks (unlike latest_mtime, deleting old chunks does not count)."""
        num, last = self.video_chunks[-1]
        if last.with_name(f"chunk-stream0-{num + 1:05d}.m4s").exists():
            return True
        try:
            return time.time() - last.stat().st_mtime < 15.0
        except OSError:
            return False


def _local_tag(elem: ET.Element) -> str:
    return elem.tag.split("}")[-1]


def _parse_mpd_details(mpd_path: Path) -> tuple[int, int, float, tuple[float, ...], bool]:
    width, height, seg_dur = 1920, 1080, 3.0
    chunk_durs: tuple[float, ...] = ()
    has_dims = False
    if not mpd_path.exists() or is_reparse_point(mpd_path):
        return width, height, seg_dur, chunk_durs, has_dims
    try:
        max_bytes = 2 * 1024 * 1024
        with open(mpd_path, "rb") as fh:
            raw_bytes = fh.read(max_bytes + 1)
        if len(raw_bytes) > max_bytes:
            logger.warning("Skipping oversized session.mpd: %s", mpd_path)
            return width, height, seg_dur, chunk_durs, has_dims
        text = raw_bytes.decode("utf-8-sig", errors="replace")
        if "<!doctype" in text.lower():
            logger.warning("Rejected DOCTYPE in session.mpd: %s", mpd_path)
            return width, height, seg_dur, chunk_durs, has_dims
        root = ET.fromstring(text)

        # Collect non-nested AdaptationSets directly under Period (or root) to avoid O(N^2) traversal
        adapt_sets: list[ET.Element] = []
        for child in root:
            tag = _local_tag(child)
            if tag == "AdaptationSet":
                adapt_sets.append(child)
            elif tag == "Period":
                for sub in child:
                    if _local_tag(sub) == "AdaptationSet":
                        adapt_sets.append(sub)
        containers = adapt_sets if adapt_sets else [root]
        for aset in containers:
            aset_mime = aset.attrib.get("mimeType", "").lower()
            aset_ctype = aset.attrib.get("contentType", "").lower()
            reps = [el for el in aset if _local_tag(el) == "Representation"]
            is_video = (
                "video" in aset_ctype
                or aset_mime.startswith("video/")
                or any(r.attrib.get("mimeType", "").lower().startswith("video/") for r in reps)
            )
            if not is_video:
                continue

            cand_w = aset.attrib.get("width")
            cand_h = aset.attrib.get("height")
            for rep in reps:
                rmime = rep.attrib.get("mimeType", "").lower()
                if rmime and not rmime.startswith("video/"):
                    continue
                if "width" in rep.attrib:
                    cand_w = rep.attrib["width"]
                if "height" in rep.attrib:
                    cand_h = rep.attrib["height"]
            if cand_w is not None and cand_h is not None:
                pw, ph = int(cand_w), int(cand_h)
                if 16 <= pw <= 16384 and 16 <= ph <= 16384:
                    width, height = pw, ph
                    has_dims = True

            seg_templates: list[ET.Element] = [el for el in aset if _local_tag(el) == "SegmentTemplate"]
            for rep in reps:
                seg_templates.extend(el for el in rep if _local_tag(el) == "SegmentTemplate")

            for st in seg_templates:
                ts_raw = st.attrib.get("timescale")
                ts = float(ts_raw) if ts_raw is not None else 1000000.0
                if not math.isfinite(ts) or ts <= 0:
                    continue
                cand_dur: float | None = None
                if "duration" in st.attrib:
                    dur = float(st.attrib["duration"])
                    if math.isfinite(dur) and dur > 0:
                        cand_dur = dur / ts
                else:
                    timeline_durs: list[float] = []
                    for child in st:
                        if _local_tag(child) != "SegmentTimeline":
                            continue
                        for s_el in child:
                            if _local_tag(s_el) != "S" or "d" not in s_el.attrib:
                                continue
                            d_val = float(s_el.attrib["d"])
                            if not math.isfinite(d_val) or d_val <= 0:
                                continue
                            sec = d_val / ts
                            if not (0.05 <= sec <= 120.0):
                                continue
                            rep_cnt = 0
                            if "r" in s_el.attrib:
                                try:
                                    rep_cnt = max(0, min(50000 - len(timeline_durs), int(s_el.attrib["r"])))
                                except ValueError:
                                    rep_cnt = 0
                            timeline_durs.extend([sec] * (1 + rep_cnt))
                            if len(timeline_durs) >= 50000:
                                break
                    if timeline_durs:
                        chunk_durs = tuple(timeline_durs)
                        cand_dur = timeline_durs[0]
                if cand_dur is not None and math.isfinite(cand_dur) and 0.1 <= cand_dur <= 60.0:
                    seg_dur = cand_dur
                    break
            break
    except Exception as exc:
        logger.warning("Failed to parse %s: %s", mpd_path, exc)
    return width, height, seg_dur, chunk_durs, has_dims


def _parse_mpd_meta(mpd_path: Path) -> tuple[int, int, float]:
    width, height, seg_dur, _durs, _has_dims = _parse_mpd_details(mpd_path)
    return width, height, seg_dur


def parse_session(folder: Path, session_id: str | None = None) -> SteamSession | None:
    """Parse a folder containing session.mpd and .m4s chunks (or a clip_* wrapper folder)."""
    folder = Path(folder)
    if not folder.is_dir():
        return None

    # Allow passing a Steam clip_* folder directly by descending into video/bg_* or video/fg_*
    video_dir = folder
    if not (video_dir / "init-stream0.m4s").exists():
        if not (folder.name.startswith("clip_") or (folder / "clip.pb").exists()):
            return None
        mpds = sorted(list(folder.glob("video/bg_*/session.mpd")) + list(folder.glob("video/fg_*/session.mpd")))
        if not mpds:
            return None
        video_dir = mpds[0].parent

    v_init = video_dir / "init-stream0.m4s"
    try:
        if not v_init.is_file() or v_init.stat().st_size <= 0:
            return None
    except OSError:
        return None

    v_chunks: list[tuple[int, Path]] = []
    a_chunks: dict[int, Path] = {}
    audio_bytes: dict[int, int] = {}
    total_bytes = 0
    try:
        total_bytes += v_init.stat().st_size
    except OSError:
        pass
    try:
        with os.scandir(video_dir) as entries:
            for entry in entries:
                if not entry.is_file():
                    continue
                m = _CHUNK_RE.match(entry.name)
                if not m:
                    continue
                try:
                    size = entry.stat().st_size
                except OSError:
                    size = 0
                total_bytes += size
                stream_id, num = m.group(1), int(m.group(2))
                if stream_id == "0":
                    v_chunks.append((num, Path(entry.path)))
                else:
                    a_chunks[num] = Path(entry.path)
                    if size > 0:
                        audio_bytes[num] = size
    except OSError:
        return None

    if not v_chunks:
        return None
    v_chunks.sort(key=lambda x: x[0])

    a_init_path = video_dir / "init-stream1.m4s"
    a_init = a_init_path if a_init_path.exists() and a_chunks else None

    width, height, seg_dur, chunk_durs, has_dims = _parse_mpd_details(video_dir / "session.mpd")
    sid = session_id or folder.name
    m_app = re.search(r"(?:bg|fg|clip)_(\d+)_", sid)
    app_id = m_app.group(1) if m_app else APEX_APP_ID
    kind = "clip" if sid.startswith("clip_") else "background"

    return SteamSession(
        folder=video_dir,
        session_id=sid,
        app_id=app_id,
        width=width,
        height=height,
        seg_duration=seg_dur,
        video_init=v_init,
        video_chunks=v_chunks,
        audio_init=a_init,
        audio_chunks=a_chunks,
        kind=kind,
        chunk_durations=chunk_durs,
        mpd_has_dims=has_dims,
        cached_size_bytes=total_bytes,
        audio_bytes=audio_bytes,
    )


def discover_sessions(recordings_dir: Path, app_id: str = APEX_APP_ID) -> list[SteamSession]:
    """Find all non-empty Steam background (bg_*) and manual (fg_*) recording folders for app_id."""
    video_root = Path(recordings_dir) / "video"
    if not video_root.is_dir():
        return []
    sessions: list[SteamSession] = []
    entries = sorted(list(video_root.glob(f"bg_{app_id}_*")) + list(video_root.glob(f"fg_{app_id}_*")))
    for entry in entries:
        sess = parse_session(entry)
        if sess is not None:
            sessions.append(sess)
    return sessions


def discover_sessions_in_path(path: Path, app_id: str = APEX_APP_ID) -> list[SteamSession]:
    """Discover all Apex sessions (background, manual, and saved clips) inside a Steam root or folder."""
    path = Path(path)
    if not path.is_dir():
        return []

    single = parse_session(path)
    if single is not None:
        return [single]

    found: dict[str, SteamSession] = {}
    search_patterns = [
        (path / "video", f"bg_{app_id}_*"),
        (path / "video", f"fg_{app_id}_*"),
        (path / "clips", f"clip_{app_id}_*"),
        (path, f"bg_{app_id}_*"),
        (path, f"fg_{app_id}_*"),
        (path, f"clip_{app_id}_*"),
    ]
    for base, pat in search_patterns:
        if not base.is_dir():
            continue
        for entry in base.glob(pat):
            sess = parse_session(entry)
            if sess is not None and sess.session_id not in found:
                found[sess.session_id] = sess

    return sorted(found.values(), key=lambda s: s.latest_mtime, reverse=True)


def latest_any_recording_mtime(recordings_dir: Path) -> float:
    """Return the newest modification timestamp across ALL Steam bg_* and fg_* recording folders (O(folders))."""
    video_root = Path(recordings_dir) / "video"
    if not video_root.is_dir():
        return 0.0
    newest = 0.0
    try:
        for entry in os.scandir(video_root):
            if not entry.is_dir() or not (entry.name.startswith("bg_") or entry.name.startswith("fg_")):
                continue
            try:
                newest = max(newest, entry.stat().st_mtime)
                mpd = Path(entry.path) / "session.mpd"
                if mpd.exists():
                    newest = max(newest, mpd.stat().st_mtime)
                else:
                    init0 = Path(entry.path) / "init-stream0.m4s"
                    if init0.exists():
                        newest = max(newest, init0.stat().st_mtime)
            except OSError:
                continue
    except OSError:
        pass
    return newest


def recordings_fingerprint(recordings_dir: Path, cache_path: Path | None = None) -> tuple:
    """Return a cheap O(folders) fingerprint so idle polling avoids scanning thousands of .m4s chunks."""
    video_root = Path(recordings_dir) / "video"
    folder_sigs: list[tuple[str, int, int]] = []
    if video_root.is_dir():
        try:
            with os.scandir(video_root) as entries:
                for entry in entries:
                    if not entry.is_dir() or not (entry.name.startswith("bg_") or entry.name.startswith("fg_")):
                        continue
                    try:
                        dir_ns = entry.stat().st_mtime_ns
                        mpd = Path(entry.path) / "session.mpd"
                        mpd_ns = mpd.stat().st_mtime_ns if mpd.exists() else 0
                        folder_sigs.append((entry.name, dir_ns, mpd_ns))
                    except OSError:
                        continue
        except OSError:
            pass
    folder_sigs.sort()
    cache_sig: tuple[bool, int, int] = (False, 0, 0)
    if cache_path is not None:
        try:
            st = Path(cache_path).stat()
            cache_sig = (True, st.st_mtime_ns, st.st_size)
        except OSError:
            cache_sig = (False, 0, 0)
    return (tuple(folder_sigs), cache_sig)


@dataclass
class FolderValidationResult:
    status: str  # "valid_apex" | "valid_empty" | "subfolder" | "warning" | "invalid"
    headline: str
    detail: str
    apex_sessions: int = 0
    other_game_sessions: int = 0
    has_video_dir: bool = False
    has_clips_dir: bool = False
    has_timelines_dir: bool = False
    has_gamerecording_pb: bool = False
    has_session_mpd: bool = False
    suggested_root: str = ""


def _looks_like_steam_recordings_root(folder: Path) -> bool:
    if not folder.is_dir():
        return False
    if (folder / "gamerecording.pb").is_file():
        return True
    has_video = (folder / "video").is_dir()
    has_timelines = (folder / "timelines").is_dir()
    has_clips = (folder / "clips").is_dir()
    if has_video and (has_timelines or has_clips):
        return True
    if has_video:
        try:
            for entry in os.scandir(folder / "video"):
                if entry.is_dir() and (entry.name.startswith("bg_") or entry.name.startswith("fg_")):
                    return True
        except OSError:
            pass
    return False


def validate_recordings_folder(path_str: str, app_id: str = APEX_APP_ID) -> FolderValidationResult:
    """Validate whether a user-chosen directory looks like a Steam Game Recording root folder."""
    raw = str(path_str or "").strip()
    if not raw:
        return FolderValidationResult(
            status="invalid",
            headline="No folder selected.",
            detail="Choose the folder where Steam saves Game Recording files.",
        )
    if is_unc_or_device_path(raw):
        return FolderValidationResult(
            status="invalid",
            headline="Network (UNC) or device paths are not supported.",
            detail="Pick a local drive folder (for example, D:\\Recordings).",
        )

    p = Path(raw)
    if not p.exists():
        return FolderValidationResult(
            status="invalid",
            headline="This folder does not exist.",
            detail="Pick an existing folder, or verify the drive and path spelling.",
        )
    if not p.is_dir():
        return FolderValidationResult(
            status="invalid",
            headline="Selected path is a file, not a folder.",
            detail="Choose the Steam recordings folder itself (not a file inside it).",
        )

    # Catch common mistake: user picked video/, clips/, timelines/, or a single bg_*/fg_*/clip_* folder inside a Steam root
    name_low = p.name.lower()
    if name_low in ("video", "clips", "timelines") and _looks_like_steam_recordings_root(p.parent):
        return FolderValidationResult(
            status="subfolder",
            headline=f"You picked the '{p.name}' subfolder instead of the main Steam recordings folder.",
            detail=f"Click 'Use Parent Folder' to select ({p.parent}) so Apex Clipper can watch all recordings and clips.",
            has_video_dir=(p / "video").is_dir(),
            has_clips_dir=(p / "clips").is_dir(),
            has_timelines_dir=(p / "timelines").is_dir(),
            has_gamerecording_pb=(p / "gamerecording.pb").is_file(),
            suggested_root=str(p.parent),
        )
    if (
        (name_low.startswith(("bg_", "fg_", "clip_")) or (p / "session.mpd").is_file())
        and p.parent.name.lower() in ("video", "clips")
        and _looks_like_steam_recordings_root(p.parent.parent)
    ):
        root = p.parent.parent
        return FolderValidationResult(
            status="subfolder",
            headline="You picked a single recording folder instead of the main Steam recordings folder.",
            detail=f"Click 'Use Parent Folder' to select ({root}) so Auto-Watch detects all future sessions.",
            has_video_dir=(p / "video").is_dir(),
            has_clips_dir=(p / "clips").is_dir(),
            has_timelines_dir=(p / "timelines").is_dir(),
            has_gamerecording_pb=(p / "gamerecording.pb").is_file(),
            has_session_mpd=(p / "session.mpd").is_file(),
            suggested_root=str(root),
        )

    has_video = (p / "video").is_dir()
    has_clips = (p / "clips").is_dir()
    has_timelines = (p / "timelines").is_dir()
    has_pb = (p / "gamerecording.pb").is_file()
    has_mpd = False
    apex_count = 0
    other_count = 0

    if has_video:
        try:
            for entry in os.scandir(p / "video"):
                if not entry.is_dir():
                    continue
                if not (entry.name.startswith("bg_") or entry.name.startswith("fg_")):
                    continue
                ep = Path(entry.path)
                mpd_ok = (ep / "session.mpd").is_file()
                if mpd_ok:
                    has_mpd = True
                if not (mpd_ok or (ep / "init-stream0.m4s").is_file()):
                    continue
                if entry.name.startswith(f"bg_{app_id}_") or entry.name.startswith(f"fg_{app_id}_"):
                    apex_count += 1
                else:
                    other_count += 1
        except OSError:
            pass

    if has_clips:
        try:
            for entry in os.scandir(p / "clips"):
                if not entry.is_dir() or not entry.name.startswith("clip_"):
                    continue
                ep = Path(entry.path)
                mpds = list(ep.glob("video/bg_*/session.mpd")) + list(ep.glob("video/fg_*/session.mpd"))
                if mpds:
                    has_mpd = True
                elif not (ep / "clip.pb").is_file():
                    continue
                if entry.name.startswith(f"clip_{app_id}_"):
                    apex_count += 1
                else:
                    other_count += 1
        except OSError:
            pass

    if apex_count > 0:
        extra = f" Also found {other_count} recording(s) from other Steam games." if other_count else ""
        return FolderValidationResult(
            status="valid_apex",
            headline=f"Valid Steam recordings folder — found {apex_count} Apex Legends recording(s).",
            detail=f"Apex Clipper is ready to scan and watch this folder.{extra}",
            apex_sessions=apex_count,
            other_game_sessions=other_count,
            has_video_dir=has_video,
            has_clips_dir=has_clips,
            has_timelines_dir=has_timelines,
            has_gamerecording_pb=has_pb,
            has_session_mpd=has_mpd,
        )

    if has_pb or (has_video and (has_timelines or has_clips or other_count > 0)) or (has_clips and other_count > 0):
        extra = f" Found {other_count} recording(s) from other games." if other_count else ""
        return FolderValidationResult(
            status="valid_empty",
            headline="Valid Steam recordings folder (no Apex Legends recordings yet).",
            detail=(
                f"This looks like a real Steam Game Recording folder.{extra} "
                "New Apex Legends sessions will appear here automatically after you play."
            ),
            apex_sessions=0,
            other_game_sessions=other_count,
            has_video_dir=has_video,
            has_clips_dir=has_clips,
            has_timelines_dir=has_timelines,
            has_gamerecording_pb=has_pb,
            has_session_mpd=has_mpd,
        )

    single = parse_session(p)
    if single is not None:
        return FolderValidationResult(
            status="valid_apex",
            headline="Single recording folder detected (1 session).",
            detail="You can scan this recording, though for Auto-Watch it is best to pick your main Steam recordings root folder.",
            apex_sessions=1 if single.app_id == app_id else 0,
            other_game_sessions=0 if single.app_id == app_id else 1,
            has_session_mpd=(single.folder / "session.mpd").is_file(),
        )

    return FolderValidationResult(
        status="warning",
        headline="This folder does not look like a Steam recordings folder.",
        detail=(
            "None of Steam's expected files (video/, timelines/, gamerecording.pb) were found here. "
            "Check Steam -> Settings -> Game Recording for your recordings folder, or continue if you plan to set Steam to use this folder."
        ),
        has_video_dir=has_video,
        has_clips_dir=has_clips,
        has_timelines_dir=has_timelines,
        has_gamerecording_pb=has_pb,
        has_session_mpd=has_mpd,
    )


_DISPLAY_CLASS_REG = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
_SKIP_ADAPTER_TOKENS = ("microsoft basic", "virtual", "parsec", "idd", "remote display")
_DXGI_ADAPTER_FLAG_SOFTWARE = 0x2
_DXGI_ERROR_NOT_FOUND = 0x887A0002


def _enumerate_dxgi_adapters() -> list[tuple[int, str, int]]:
    """Enumerate live Windows DXGI adapters so GPU indices match FFmpeg d3d11va adapter order."""
    if sys.platform != "win32":
        return []
    import ctypes

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_uint32),
            ("Data2", ctypes.c_uint16),
            ("Data3", ctypes.c_uint16),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class LUID(ctypes.Structure):
        _fields_ = [("LowPart", ctypes.c_uint32), ("HighPart", ctypes.c_int32)]

    class DXGI_ADAPTER_DESC1(ctypes.Structure):
        _fields_ = [
            ("Description", ctypes.c_wchar * 128),
            ("VendorId", ctypes.c_uint32),
            ("DeviceId", ctypes.c_uint32),
            ("SubSysId", ctypes.c_uint32),
            ("Revision", ctypes.c_uint32),
            ("DedicatedVideoMemory", ctypes.c_size_t),
            ("DedicatedSystemMemory", ctypes.c_size_t),
            ("SharedSystemMemory", ctypes.c_size_t),
            ("AdapterLuid", LUID),
            ("Flags", ctypes.c_uint32),
        ]

    iid_factory1 = GUID(
        0x770AAE78,
        0xF26F,
        0x4DBA,
        (ctypes.c_ubyte * 8)(0xA8, 0x29, 0x25, 0x3C, 0x83, 0xD1, 0xB3, 0x87),
    )

    adapters: list[tuple[int, str, int]] = []
    factory = ctypes.c_void_p()
    try:
        dxgi = ctypes.WinDLL("dxgi", winmode=0x00000800)
        create_fn = dxgi.CreateDXGIFactory1
        create_fn.argtypes = [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
        create_fn.restype = ctypes.c_uint32
        hr = create_fn(ctypes.byref(iid_factory1), ctypes.byref(factory))
        if hr != 0 or not factory.value:
            return []

        vtbl = ctypes.cast(factory, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        # IUnknown: 0=QI, 1=AddRef, 2=Release; IDXGIFactory1::EnumAdapters1 is vtable slot 12
        release_factory = ctypes.WINFUNCTYPE(ctypes.c_uint32, ctypes.c_void_p)(vtbl[2])
        enum_adapters1 = ctypes.WINFUNCTYPE(
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_void_p),
        )(vtbl[12])

        try:
            for idx in range(16):
                adapter = ctypes.c_void_p()
                hr_a = enum_adapters1(factory, idx, ctypes.byref(adapter))
                if hr_a == _DXGI_ERROR_NOT_FOUND or hr_a != 0 or not adapter.value:
                    break
                a_vtbl = ctypes.cast(adapter, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
                release_adapter = ctypes.WINFUNCTYPE(ctypes.c_uint32, ctypes.c_void_p)(a_vtbl[2])
                # IDXGIAdapter1::GetDesc1 is vtable slot 10
                get_desc1 = ctypes.WINFUNCTYPE(
                    ctypes.c_uint32,
                    ctypes.c_void_p,
                    ctypes.POINTER(DXGI_ADAPTER_DESC1),
                )(a_vtbl[10])
                try:
                    desc = DXGI_ADAPTER_DESC1()
                    if get_desc1(adapter, ctypes.byref(desc)) == 0:
                        name = str(desc.Description).strip()
                        low = name.lower()
                        is_sw = bool(desc.Flags & _DXGI_ADAPTER_FLAG_SOFTWARE)
                        if name and not is_sw and not any(tok in low for tok in _SKIP_ADAPTER_TOKENS):
                            adapters.append((idx, name, int(desc.VendorId)))
                finally:
                    release_adapter(adapter)
        finally:
            release_factory(factory)
    except Exception as exc:
        logger.warning("DXGI adapter enumeration failed, falling back to registry: %s", exc)
        return []
    return adapters


def detect_video_devices(*, allow_hardware_probe: bool = False) -> list[tuple[str, str]]:
    """Return ordered (device_key, display_label) choices for Windows video decoding."""
    devices: list[tuple[str, str]] = [
        ("auto", "Auto — Best available GPU (D3D11) with CPU fallback"),
    ]
    if not allow_hardware_probe:
        devices.extend([
            ("cuda", "NVIDIA CUDA / NVDEC (GeForce GPUs)"),
            ("qsv", "Intel Quick Sync (Intel iGPU / Arc)"),
            ("cpu", "CPU Only (Software decode — troubleshooting)"),
        ])
        return devices
    dxgi_adapters = _enumerate_dxgi_adapters()
    if dxgi_adapters:
        vendors: set[int] = set()
        for idx, name, vendor_id in dxgi_adapters:
            vendors.add(vendor_id)
            devices.append((f"d3d11va:{idx}", f"GPU {idx}: {name} (Direct3D 11)"))
        if 0x10DE in vendors:
            devices.append(("cuda", "NVIDIA CUDA / NVDEC (GeForce GPUs)"))
        if 0x8086 in vendors:
            devices.append(("qsv", "Intel Quick Sync (Intel iGPU / Arc)"))
    else:
        if sys.platform == "win32":
            import winreg

            seen: set[str] = set()
            gpu_idx = 0
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _DISPLAY_CLASS_REG) as base:
                    for i in range(16):
                        sub = f"{i:04d}"
                        try:
                            with winreg.OpenKey(base, sub) as k:
                                desc, _ = winreg.QueryValueEx(k, "DriverDesc")
                        except OSError:
                            continue
                        name = str(desc).strip()
                        low = name.lower()
                        if not name or name in seen or any(tok in low for tok in _SKIP_ADAPTER_TOKENS):
                            continue
                        seen.add(name)
                        devices.append((f"d3d11va:{gpu_idx}", f"GPU {gpu_idx}: {name} (Direct3D 11)"))
                        gpu_idx += 1
            except OSError:
                pass
        devices.extend([
            ("cuda", "NVIDIA CUDA / NVDEC (GeForce GPUs)"),
            ("qsv", "Intel Quick Sync (Intel iGPU / Arc)"),
        ])

    devices.append(("cpu", "CPU Only (Software decode — troubleshooting)"))
    return devices


def _hwaccel_args(decode_device: str) -> list[str]:
    dev = (decode_device or "auto").strip().lower()
    if dev == "cpu":
        return []
    if dev == "auto" or dev == "d3d11va":
        return ["-hwaccel", "d3d11va"]
    if dev.startswith("d3d11va:"):
        idx = dev.split(":", 1)[1].strip()
        if idx.isdigit():
            return ["-hwaccel", "d3d11va", "-hwaccel_device", idx]
        return ["-hwaccel", "d3d11va"]
    if dev == "cuda":
        return ["-hwaccel", "cuda"]
    if dev == "qsv":
        return ["-hwaccel", "qsv"]
    return ["-hwaccel", "d3d11va"]


def _run_ffmpeg_stream(
    ffmpeg_exe: str,
    session: SteamSession,
    chunk_slice: list[tuple[int, Path]],
    crop_rect: tuple[int, int, int, int],
    fps: float,
    hwaccel_extra: list[str],
    *,
    speed_mode: str = "accurate",
    external_stop: Callable[[], bool],
    scale_w: int | None = None,
) -> Iterator[tuple[float, np.ndarray]]:
    x, y, w, h = crop_rect
    out_w = scale_w if (scale_w is not None and scale_w > 0) else w
    scale_filter = f",scale={out_w}:{h}" if out_w != w else ""
    turbo = speed_mode == "turbo"
    cmd = [ffmpeg_exe, "-hide_banner", "-loglevel", "info" if turbo else "error"]
    if turbo:
        cmd += ["-skip_frame", "nokey"]
    if hwaccel_extra:
        cmd += hwaccel_extra
    cmd += ["-protocol_whitelist", "pipe", "-i", "pipe:0"]
    if turbo:
        cmd += ["-fps_mode", "vfr", "-vf", f"crop={w}:{h}:{x}:{y}{scale_filter},showinfo"]
    else:
        cmd += ["-vf", f"fps={fps},crop={w}:{h}:{x}:{y}{scale_filter}"]
    cmd += ["-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"]

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=_BACKGROUND,
    )
    _register_proc(proc)
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

    stop_event = threading.Event()
    feed_errors: list[OSError] = []
    missing_head = 0  # chunks at the start of the slice that Steam deleted before we could read them

    def _should_stop() -> bool:
        return stop_event.is_set() or external_stop()

    def _feed() -> None:
        nonlocal missing_head
        try:
            if not _should_stop():
                try:
                    init_bytes = session.video_init.read_bytes()
                except OSError as exc:
                    feed_errors.append(exc)
                    return
                proc.stdin.write(init_bytes)
            for i, (_, ch_path) in enumerate(chunk_slice):
                if _should_stop():
                    break
                try:
                    chunk_bytes = ch_path.read_bytes()
                except FileNotFoundError:
                    # Later gaps need no care: the fps filter fills them by timestamp.
                    if i == missing_head:
                        missing_head += 1
                    continue
                except OSError as exc:
                    feed_errors.append(exc)
                    return
                proc.stdin.write(chunk_bytes)
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    feeder = threading.Thread(target=_feed, daemon=True)
    feeder.start()

    # Drain stderr in a background thread so FFmpeg can never deadlock on a full stderr pipe
    err_chunks: list[bytes] = []
    pts_q: queue.Queue[tuple[int | None, float]] = queue.Queue()

    def _drain_err() -> None:
        try:
            for raw_line in proc.stderr:
                if sum(len(c) for c in err_chunks) < 8192:
                    err_chunks.append(raw_line)
                if turbo and b"pts_time:" in raw_line:
                    txt_line = raw_line.decode("utf-8", errors="ignore")
                    m_full = _SHOWINFO_RE.search(txt_line)
                    if m_full:
                        pts_q.put((int(m_full.group(1)), float(m_full.group(2))))
                    else:
                        m = _PTS_RE.search(txt_line)
                        if m:
                            pts_q.put((None, float(m.group(1))))
        except OSError:
            pass

    err_thread = threading.Thread(target=_drain_err, daemon=True)
    err_thread.start()

    frame_bytes = out_w * h * 3
    idx = 0
    first_pts: float | None = None
    finished_normally = False
    try:
        while not _should_stop():
            buf = proc.stdout.read(frame_bytes)
            if len(buf) < frame_bytes:
                break
            frame = np.frombuffer(buf, dtype=np.uint8).reshape((h, out_w, 3))
            if turbo:
                pts_val: float | None = None
                try:
                    while True:
                        frame_n, cand_pts = pts_q.get(timeout=0.5)
                        if frame_n is not None and frame_n < idx:
                            continue
                        pts_val = cand_pts
                        break
                except queue.Empty:
                    pts_val = None
                if pts_val is not None:
                    if first_pts is None:
                        first_pts = pts_val
                    rel_t = max(0.0, pts_val - first_pts)
                else:
                    rel_t = idx * session.seg_duration
            else:
                rel_t = idx / fps
            yield missing_head * session.seg_duration + rel_t, frame
            idx += 1
        finished_normally = not _should_stop()
    finally:
        stop_event.set()
        if not finished_normally and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        try:
            proc.stdout.close()
        except OSError:
            pass
        try:
            rc = proc.wait(timeout=3.0 if finished_normally else 2.0)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            rc = proc.wait()
        _unregister_proc(proc)
        feeder.join(timeout=2.0)
        err_thread.join(timeout=2.0)
        err = b"".join(err_chunks).decode("utf-8", errors="replace").strip()
        if feed_errors and finished_normally:
            if isinstance(feed_errors[0], FileNotFoundError):  # only the init file: missing chunks are skipped
                raise SessionDeletedError
            raise _ChunkReadError(f"Chunk read failed: {feed_errors[0]}") from feed_errors[0]
        if finished_normally and rc != 0 and missing_head < len(chunk_slice):
            raise RuntimeError(f"FFmpeg decode failed (rc={rc}, hwaccel={hwaccel_extra}): {err[:300]}")


def _probe_session_dimensions(ffmpeg_exe: str, session: SteamSession) -> tuple[int, int] | None:
    """Probe actual video dimensions from init + first chunk when session.mpd lacked valid dims."""
    if not session.video_chunks:
        return None
    try:
        payload = session.video_init.read_bytes() + session.video_chunks[0][1].read_bytes()
    except OSError:
        return None
    cmd = [ffmpeg_exe, "-hide_banner", "-protocol_whitelist", "pipe", "-i", "pipe:0"]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=_BACKGROUND,
    )
    _register_proc(proc)
    try:
        _out, err_bytes = proc.communicate(input=payload, timeout=15)
    except (subprocess.TimeoutExpired, OSError):
        try:
            proc.kill()
            proc.communicate(timeout=2)
        except OSError:
            pass
        return None
    finally:
        _unregister_proc(proc)
    err = (err_bytes or b"").decode("utf-8", errors="replace")
    m = _DIM_RE.search(err)
    if not m:
        return None
    w, h = int(m.group(1)), int(m.group(2))
    if 16 <= w <= 16384 and 16 <= h <= 16384:
        return w, h
    return None


def _decode_slice(
    ffmpeg_exe: str,
    session: SteamSession,
    chunk_slice: list[tuple[int, Path]],
    crop_rect: tuple[int, int, int, int],
    fps: float,
    decode_device: str,
    speed_mode: str,
    should_stop: Callable[[], bool],
    *,
    scale_w: int | None = None,
) -> Iterator[tuple[float, np.ndarray]]:
    global _D3D11_AUTO_FAILED
    if should_stop():
        return
    dev_low = (decode_device or "auto").strip().lower()
    with _PROC_LOCK:
        skip_auto_gpu = (dev_low == "auto") and _D3D11_AUTO_FAILED
    extra = [] if skip_auto_gpu else _hwaccel_args(decode_device)
    if extra:
        yielded = 0
        try:
            for item in _run_ffmpeg_stream(
                ffmpeg_exe,
                session,
                chunk_slice,
                crop_rect,
                fps,
                extra,
                speed_mode=speed_mode,
                external_stop=should_stop,
                scale_w=scale_w,
            ):
                yielded += 1
                yield item
            return
        except _ChunkReadError:
            raise
        except RuntimeError as exc:
            if should_stop():
                return
            if yielded > 0:
                raise
            if dev_low == "auto":
                with _PROC_LOCK:
                    _D3D11_AUTO_FAILED = True
            logger.warning("GPU decode (%s) failed, falling back to CPU: %s", decode_device, exc)
    if should_stop():
        return
    yield from _run_ffmpeg_stream(
        ffmpeg_exe,
        session,
        chunk_slice,
        crop_rect,
        fps,
        [],
        speed_mode=speed_mode,
        external_stop=should_stop,
        scale_w=scale_w,
    )


def iter_cropped_frames(
    session: SteamSession,
    roi_norm: tuple[float, float, float, float],
    fps: float = 1.0,
    start_index: int = 0,
    end_index: int | None = None,
    hwaccel: bool = True,
    *,
    decode_device: str | None = None,
    speed_mode: str = "accurate",
    workers: int = 0,
    allow_hardware_probe: bool = False,
    stop_event: threading.Event | None = None,
) -> Iterator[tuple[float, np.ndarray, int]]:
    """Decode cropped BGR frames from session.video_chunks[start_index:end_index].

    Yields (session_time_sec, bgr_frame, stream_id).
    Uses parallel decode streams on long recordings (>=32 chunks) in accurate mode.
    """
    chunk_slice = session.video_chunks[start_index:end_index]
    if not chunk_slice:
        return

    dev = decode_device if decode_device is not None else ("auto" if hwaccel else "cpu")
    hw_profile = None
    if workers > 0:
        eff_workers = workers
    elif allow_hardware_probe:
        try:
            from apex_clipper.hardware import detect_hardware, recommend_auto_decode_workers

            hw_profile = detect_hardware()
            eff_workers = recommend_auto_decode_workers(hw_profile, dev)
        except Exception:
            eff_workers = 2
    else:
        eff_workers = 2

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    vid_w, vid_h = session.width, session.height
    if not session.mpd_has_dims:
        probed = _probe_session_dimensions(ffmpeg_exe, session)
        if probed is not None:
            vid_w, vid_h = probed

    # Cap auto workers on 4K recordings with <6 GB VRAM to prevent D3D11VA DPB memory pressure
    if workers == 0 and vid_h >= 2160 and hw_profile is not None and hw_profile.gpu_vram_mb < 6000:
        eff_workers = min(eff_workers, 2)

    nx1, ny1, nx2, ny2 = roi_norm
    y = max(0, int(round(ny1 * vid_h)))
    h = min(vid_h - y, int(round((ny2 - ny1) * vid_h)))
    aspect = vid_w / float(max(1, vid_h))
    scale_w: int | None = None
    if aspect < 1.50:
        # Native 4:3 / 5:4 stretched recordings compress HUD horizontally; crop in native coords and restore 16:9 width
        x = max(0, int(round(nx1 * vid_w)))
        w = min(vid_w - x, int(round((nx2 - nx1) * vid_w)))
        w -= w % 2
        h -= h % 2
        scale_w = int(round(w * (16.0 / 9.0) / max(0.5, aspect)))
        scale_w -= scale_w % 2
    else:
        # Anchor horizontally around W/2 using 16:9 height-relative width so ultrawide monitors don't distort glyphs
        ref_w_16_9 = vid_h * (16.0 / 9.0)
        crop_w = int(round((nx2 - nx1) * ref_w_16_9))
        cx = vid_w / 2.0
        x = max(0, int(round(cx - crop_w / 2.0)))
        w = min(vid_w - x, crop_w)
        w -= w % 2
        h -= h % 2
    if w <= 0 or h <= 0:
        raise ValueError(f"Invalid crop dimensions: {(x, y, w, h)}")

    base_offset = session.chunk_start_sec(start_index)
    crop_rect = (x, y, w, h)

    # Parallelize long accurate scans across contiguous chunk slices for faster decode
    use_workers = min(eff_workers, max(1, len(chunk_slice) // 16)) if (speed_mode != "turbo" and len(chunk_slice) >= 32) else 1
    decoder_stop = threading.Event()

    def should_stop() -> bool:
        return decoder_stop.is_set() or (stop_event is not None and stop_event.is_set())

    if use_workers <= 1:
        for rel_t, frame in _decode_slice(
            ffmpeg_exe, session, chunk_slice, crop_rect, fps, dev, speed_mode, should_stop, scale_w=scale_w
        ):
            yield base_offset + rel_t, frame, 0
        return

    worker_errors: list[BaseException] = []
    err_lock = threading.Lock()
    q: queue.Queue[tuple[float, np.ndarray, int] | None] = queue.Queue(maxsize=32)
    per = (len(chunk_slice) + use_workers - 1) // use_workers
    threads: list[threading.Thread] = []

    def _worker_fn(wid: int, sub_start: int, sub_chunks: list[tuple[int, Path]]) -> None:
        sub_offset = session.chunk_start_sec(start_index + sub_start)
        try:
            for rel_t, frame in _decode_slice(
                ffmpeg_exe, session, sub_chunks, crop_rect, fps, dev, speed_mode, should_stop, scale_w=scale_w
            ):
                while not should_stop():
                    try:
                        q.put((sub_offset + rel_t, frame, wid), timeout=0.2)
                        break
                    except queue.Full:
                        continue
                if should_stop():
                    break
        except Exception as exc:
            with err_lock:
                worker_errors.append(exc)
            decoder_stop.set()
        finally:
            while True:
                try:
                    q.put(None, timeout=0.2)
                    break
                except queue.Full:
                    if should_stop():
                        try:
                            q.get_nowait()
                        except queue.Empty:
                            pass

    for wid in range(use_workers):
        s_idx = wid * per
        sub = chunk_slice[s_idx : s_idx + per]
        if not sub:
            continue
        t = threading.Thread(target=_worker_fn, args=(wid, s_idx, sub), daemon=True)
        t.start()
        threads.append(t)

    active = len(threads)
    try:
        while active > 0:
            if should_stop():
                break
            try:
                item = q.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:
                active -= 1
                continue
            yield item
    finally:
        decoder_stop.set()
        for t in threads:
            t.join(timeout=3.0)
        if worker_errors and not (stop_event is not None and stop_event.is_set()):
            raise worker_errors[0]


def grab_region(
    session: SteamSession,
    t_sec: float,
    roi_norm: tuple[float, float, float, float],
) -> np.ndarray | None:
    """Return one region of the full frame at t_sec, or None if it cannot be read."""
    idx = session.chunk_index_for_time(t_sec)
    x1, x2 = (int(roi_norm[i] * session.width) & ~1 for i in (0, 2))
    y1, y2 = (int(roi_norm[i] * session.height) & ~1 for i in (1, 3))
    try:
        frames = list(
            _run_ffmpeg_stream(
                imageio_ffmpeg.get_ffmpeg_exe(),
                session,
                [session.video_chunks[idx]],
                (x1, y1, x2 - x1, y2 - y1),
                1.0,
                [],
                external_stop=lambda: False,
            )
        )
    except (OSError, RuntimeError):
        return None
    rel_t = t_sec - session.chunk_start_sec(idx)
    return min(frames, key=lambda f: abs(f[0] - rel_t))[1] if frames else None


def clip_names(path: Path) -> Iterator[Path]:
    """This path, then <name>_new.mp4, <name>_new2.mp4 and so on, for a clip that must not replace an older one."""
    yield path
    stem = re.sub(r"_new\d*$", "", path.stem)
    for n in itertools.count(1):
        yield path.with_name(f"{stem}_new{n if n > 1 else ''}.mp4")


def export_clip(
    session: SteamSession,
    start_sec: float,
    end_sec: float,
    output_path: Path,
    *,
    cancel_event: threading.Event | None = None,
) -> Path | None:
    """Losslessly cut [start_sec, end_sec] from Steam .m4s chunks into an MP4 file.

    Chunks that Steam deleted in the meantime are left out. The returned path has another name (see clip_names)
    if an older, different clip with that name is open in a player.
    """
    total_chunks = len(session.video_chunks)
    if total_chunks == 0:
        raise ValueError(f"Session has no video chunks: {session.folder}")
    if cancel_event is not None and cancel_event.is_set():
        return None

    raw_out = Path(output_path)
    if raw_out.parent.exists() and is_reparse_point(raw_out.parent):
        raise OSError(f"Refusing to export into a symlink or junction folder: {raw_out.parent}")
    created_parent = not raw_out.parent.exists()
    raw_out.parent.mkdir(parents=True, exist_ok=True)
    if is_reparse_point(raw_out.parent):
        raise OSError(f"Refusing to export into a symlink or junction folder: {raw_out.parent}")
    if raw_out.exists() and is_reparse_point(raw_out):
        raise OSError(f"Refusing to overwrite symlink or junction: {raw_out}")
    output_path = raw_out.resolve()

    start_idx = session.chunk_index_for_time(start_sec, ceil_end=False)
    end_idx = session.chunk_index_for_time(end_sec, ceil_end=True)
    if end_idx < start_idx:
        end_idx = start_idx

    selected = session.video_chunks[start_idx : end_idx + 1]
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    # Non-.mp4 temp suffix prevents clip scanning from picking up in-progress exports on Windows
    part_path = output_path.with_name(f".{output_path.stem}.{os.getpid()}.{threading.get_ident()}.part")

    try:
        if cancel_event is not None and cancel_event.is_set():
            return None
        part_path.touch()  # fails at once if the folder cannot be written, while tempfile would try for hours
        with tempfile.TemporaryDirectory(prefix=".apex_tmp_", dir=str(output_path.parent)) as td:
            v_tmp = (Path(td) / "v.mp4").resolve()
            present: list[int] = []
            with open(v_tmp, "wb") as out_v:
                out_v.write(session.video_init.read_bytes())
                for num, ch_path in selected:
                    if cancel_event is not None and cancel_event.is_set():
                        return None
                    try:
                        out_v.write(ch_path.read_bytes())
                    except FileNotFoundError:
                        continue
                    present.append(num)
            if not present:
                raise FileNotFoundError(f"Steam already deleted this part of {session.session_id}")
            if len(present) < len(selected) and output_path.exists():
                return output_path  # the clip saved earlier is more complete

            audio_parts = [session.audio_chunks[num] for num in present if num in session.audio_chunks]
            if session.audio_init is not None and len(audio_parts) != len(selected):
                logger.warning("Missing audio fragments in %s; keeping available audio for %s", session.session_id, output_path.name)
            cmd = [ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "file", "-copyts", "-i", str(v_tmp)]
            if session.audio_init is not None and audio_parts:
                a_tmp = (Path(td) / "a.mp4").resolve()
                with open(a_tmp, "wb") as out_a:
                    out_a.write(session.audio_init.read_bytes())
                    # Each fragment carries its original decode time; keep those gaps during stream copy.
                    for audio_part in audio_parts:
                        if cancel_event is not None and cancel_event.is_set():
                            return None
                        try:
                            out_a.write(audio_part.read_bytes())
                        except FileNotFoundError:
                            continue
                cmd += ["-protocol_whitelist", "file", "-i", str(a_tmp), "-map", "0:v:0", "-map", "1:a:0"]
            else:
                cmd += ["-map", "0:v:0", "-map", "0:a?"]

            cmd += [
                "-c", "copy",
                "-avoid_negative_ts", "make_zero",
                "-movflags", "+faststart",
                "-f", "mp4",
                str(part_path),
            ]
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=_BACKGROUND,
            )
            _register_proc(proc)
            try:
                _out, err = proc.communicate(timeout=300)
            except subprocess.TimeoutExpired:
                proc.kill()
                _out, err = proc.communicate()
                raise RuntimeError("FFmpeg export timed out after 300s")
            finally:
                _unregister_proc(proc)

            if cancel_event is not None and cancel_event.is_set():
                return None
            if proc.returncode != 0 or not part_path.exists() or part_path.stat().st_size == 0:
                raise RuntimeError(f"FFmpeg export failed (rc={proc.returncode}): {(err or '').strip()}")
            try:
                os.replace(part_path, output_path)
            except PermissionError:
                # Windows refuses this while the old clip is open, for example in the app's own player.
                if not output_path.exists():
                    raise
                size = part_path.stat().st_size
                output_path = next(p for p in clip_names(output_path) if not p.exists() or p.stat().st_size == size)
                if not output_path.exists():
                    os.replace(part_path, output_path)
    finally:
        part_path.unlink(missing_ok=True)
        if created_parent and not output_path.exists():
            try:
                output_path.parent.rmdir()
            except OSError:
                pass

    return output_path


def probe_mp4_duration_fast(mp4_path: Path) -> float:
    """Parse MP4 duration directly from the ISO-BMFF moov/mvhd box in pure Python (zero FFmpeg spawn)."""
    try:
        with open(mp4_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            file_size = fh.tell()
            pos = 0
            moov_start = -1
            moov_end = -1
            # Walk top-level MP4 boxes to locate moov (handles +faststart and trailing moov)
            for _ in range(128):
                if pos + 8 > file_size:
                    break
                fh.seek(pos)
                hdr = fh.read(8)
                if len(hdr) < 8:
                    break
                size, box_type = struct.unpack(">I4s", hdr)
                hdr_len = 8
                if size == 1:
                    ext = fh.read(8)
                    if len(ext) < 8:
                        break
                    size = struct.unpack(">Q", ext)[0]
                    hdr_len = 16
                elif size == 0:
                    size = file_size - pos
                if size < hdr_len or pos + size > file_size:
                    break
                if box_type == b"moov":
                    moov_start = pos + hdr_len
                    moov_end = pos + size
                    break
                pos += size
            if moov_start < 0:
                return 0.0

            cur = moov_start
            for _ in range(128):
                if cur + 8 > moov_end:
                    break
                fh.seek(cur)
                hdr = fh.read(8)
                if len(hdr) < 8:
                    break
                size, box_type = struct.unpack(">I4s", hdr)
                hdr_len = 8
                if size == 1:
                    ext = fh.read(8)
                    if len(ext) < 8:
                        break
                    size = struct.unpack(">Q", ext)[0]
                    hdr_len = 16
                elif size == 0:
                    size = moov_end - cur
                if size < hdr_len or cur + size > moov_end:
                    break
                if box_type == b"mvhd":
                    body = fh.read(min(36, size - hdr_len))
                    if len(body) < 20:
                        return 0.0
                    version = body[0]
                    if version == 0 and len(body) >= 20:
                        timescale, duration = struct.unpack(">II", body[12:20])
                    elif version == 1 and len(body) >= 32:
                        timescale, duration = struct.unpack(">IQ", body[20:32])
                    else:
                        return 0.0
                    if timescale > 0 and duration > 0:
                        sec = float(duration) / float(timescale)
                        return sec if math.isfinite(sec) and sec > 0 else 0.0
                    return 0.0
                cur += size
    except OSError:
        return 0.0
    return 0.0


def _ffmpeg_info(mp4_path: Path) -> str:
    """Return what FFmpeg prints about a clip, or an empty text if it cannot be read.

    Not in _ACTIVE_PROCS: Stop Scan would end it, and then a silent clip would count as one with sound for good.
    """
    try:
        proc = subprocess.Popen(
            [imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-protocol_whitelist", "file", "-i", str(Path(mp4_path).resolve())],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_BACKGROUND,
        )
    except OSError:
        return ""
    try:
        return proc.communicate(timeout=20)[1] or ""
    except (subprocess.TimeoutExpired, OSError):
        try:
            proc.kill()
            proc.communicate(timeout=2)
        except OSError:
            pass
        return ""


def probe_duration_sec(mp4_path: Path) -> float:
    """Return video duration in seconds (fast pure-Python MP4 header parse, FFmpeg fallback)."""
    fast = probe_mp4_duration_fast(Path(mp4_path))
    if fast > 0.0:
        return fast
    m = _DURATION_RE.search(_ffmpeg_info(mp4_path))
    if not m:
        return 0.0
    h, mins, secs = int(m.group(1)), int(m.group(2)), float(m.group(3))
    return h * 3600.0 + mins * 60.0 + secs


def probe_no_sound(mp4_path: Path) -> bool:
    """Return True if an exported clip's sound track is silence or sparse mic-only audio (normal game AAC is ~128 kb/s)."""
    m = _AUDIO_KBPS_RE.search(_ffmpeg_info(mp4_path))
    return m is not None and int(m.group(1)) < 45


def export_share_clip(
    src_path: Path,
    output_path: Path,
    *,
    max_mb: float = 15.5,
    cancel_event: threading.Event | None = None,
    on_proc: Callable[[subprocess.Popen | None], None] | None = None,
) -> Path | None:
    """Convert any MP4 clip to a WhatsApp- and Discord-friendly H.264 MP4 under max_mb (MiB).

    Does not register in _ACTIVE_PROCS so Stop Scan never aborts it; callers pass on_proc to cancel on exit.
    """
    if cancel_event is not None and cancel_event.is_set():
        return None
    raw_src = Path(src_path)
    raw_out = Path(output_path)
    if is_unc_or_device_path(raw_src) or is_unc_or_device_path(raw_out):
        raise OSError("Network (UNC) or device paths are not supported.")
    if is_reparse_point(raw_src) or not raw_src.is_file():
        raise FileNotFoundError(f"Source clip not found or unsafe: {raw_src}")
    if raw_out.parent.exists() and is_reparse_point(raw_out.parent):
        raise OSError(f"Refusing to export into a symlink or junction folder: {raw_out.parent}")
    resolved_src = raw_src.resolve()
    if is_unc_or_device_path(resolved_src):
        raise OSError("Network (UNC) or device paths are not supported.")

    created_parent = not raw_out.parent.exists()
    raw_out.parent.mkdir(parents=True, exist_ok=True)
    if is_reparse_point(raw_out.parent):
        raise OSError(f"Refusing to export into a symlink or junction folder: {raw_out.parent}")
    if raw_out.exists() and is_reparse_point(raw_out):
        raise OSError(f"Refusing to overwrite symlink or junction: {raw_out}")
    resolved_out = raw_out.resolve()
    if is_unc_or_device_path(resolved_out):
        raise OSError("Network (UNC) or device paths are not supported.")

    dur = probe_duration_sec(resolved_src)
    if dur <= 0.0:
        dur = 30.0
    target_bytes = int(max_mb * 1024 * 1024 * 0.94)
    total_kbps = int(target_bytes * 8 / max(1.0, dur) / 1000)
    audio_kbps = 96 if total_kbps < 1800 else 128
    video_kbps = max(250, min(6000, total_kbps - audio_kbps))
    max_w, max_h = (1920, 1080) if video_kbps >= 2800 else (1280, 720)
    vf = f"scale='min({max_w},iw)':'min({max_h},ih)':force_original_aspect_ratio=decrease:force_divisible_by=2,format=yuv420p"

    cmd = [
        imageio_ffmpeg.get_ffmpeg_exe(),
        "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
        "-protocol_whitelist", "file",
        "-i", str(resolved_src),
        "-map", "0:v:0", "-map", "0:a:0?",
        "-vf", vf,
    ]
    if video_kbps < 1800:
        cmd += ["-r", "30"]
    cmd += [
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-profile:v", "high",
        "-level:v", "4.1",
        "-b:v", f"{video_kbps}k",
        "-maxrate", f"{int(video_kbps * 1.15)}k",
        "-bufsize", f"{int(video_kbps * 2)}k",
        "-color_range", "tv",
        "-colorspace", "bt709",
        "-color_primaries", "bt709",
        "-color_trc", "bt709",
        "-c:a", "aac",
        "-ac", "2",
        "-ar", "48000",
        "-b:a", f"{audio_kbps}k",
        "-movflags", "+faststart",
        "-f", "mp4",
    ]
    part_path = resolved_out.with_name(f".{resolved_out.stem}.{os.getpid()}.{threading.get_ident()}.part")
    cmd.append(str(part_path))

    proc: subprocess.Popen | None = None
    try:
        if cancel_event is not None and cancel_event.is_set():
            return None
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_BACKGROUND,
        )
        if on_proc is not None:
            on_proc(proc)
        try:
            _out, err = proc.communicate(timeout=300)
        except subprocess.TimeoutExpired:
            proc.kill()
            _out, err = proc.communicate()
            raise RuntimeError("FFmpeg share conversion timed out after 300s")
        if cancel_event is not None and cancel_event.is_set():
            return None
        if proc.returncode != 0 or not part_path.exists() or part_path.stat().st_size == 0:
            raise RuntimeError(f"FFmpeg share conversion failed (rc={proc.returncode}): {(err or '').strip()[:300]}")
        os.replace(part_path, resolved_out)
    finally:
        if on_proc is not None:
            on_proc(None)
        part_path.unlink(missing_ok=True)
        if created_parent and not resolved_out.exists():
            try:
                resolved_out.parent.rmdir()
            except OSError:
                pass
    return resolved_out


def extract_thumbnail(mp4_path: Path, thumb_path: Path, seek_sec: float = 15.0) -> Path | None:
    """Save one picture of the clip as a JPEG file, 1280 px wide or as wide as the video if that is less."""
    mp4_path = Path(mp4_path)
    thumb_path = Path(thumb_path)
    if is_reparse_point(thumb_path.parent) or is_reparse_point(thumb_path):
        return None
    if thumb_path.exists() and thumb_path.stat().st_size > 0:
        return thumb_path
    try:
        resolved_mp4 = mp4_path.resolve()
        thumb_path.parent.mkdir(parents=True, exist_ok=True)
        if is_reparse_point(thumb_path.parent):
            return None
        resolved_thumb = thumb_path.resolve()
    except OSError:
        return None
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    tmp_thumb = resolved_thumb.with_name(f".{resolved_thumb.stem}.{os.getpid()}.{threading.get_ident()}.tmp.jpg")

    for t in (seek_sec, 1.0, 0.0):
        cmd = [
            ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error",
            "-protocol_whitelist", "file",
            "-ss", f"{t:.2f}", "-i", str(resolved_mp4),
            "-frames:v", "1", "-vf", "scale='min(1280,iw)':-2", "-q:v", "4",
            "-f", "mjpeg",
            str(tmp_thumb),
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=_BACKGROUND,
            )
        except OSError:
            tmp_thumb.unlink(missing_ok=True)
            return None
        try:  # not in _ACTIVE_PROCS: Stop Scan would end it, and then the start of the clip would be its picture for good
            proc.communicate(timeout=30)
        except (subprocess.TimeoutExpired, OSError):
            try:
                proc.kill()
                proc.communicate(timeout=2)
            except OSError:
                pass
            tmp_thumb.unlink(missing_ok=True)
            return None
        if proc.returncode == 0 and tmp_thumb.exists() and tmp_thumb.stat().st_size > 0:
            os.replace(tmp_thumb, resolved_thumb)
            return resolved_thumb
        tmp_thumb.unlink(missing_ok=True)
    return None
