from __future__ import annotations

import errno
import gc
import logging
import os
from pathlib import Path
import re
import threading
import time

from PySide6.QtCore import QFile, QThread, Signal

from apex_clipper.cache import CACHE_FILENAME, SessionCache
from apex_clipper.cli import scan_and_record, session_output_folder_name
from apex_clipper.clip_info import ClipInfo, parse_clip_name, recording_label
from apex_clipper.config import AppConfig, is_reparse_point
from apex_clipper.detector import ClipWindow
from apex_clipper.steam import (
    APEX_APP_ID,
    SessionDeletedError,
    SteamSession,
    discover_sessions,
    latest_any_recording_mtime,
    parse_session,
    probe_mp4_duration_fast,
    recordings_fingerprint,
    terminate_active_ffmpeg,
)

logger = logging.getLogger("apex_clipper")
_NO_FOLDER = "Recordings folder not found. Steam makes it when it records, or choose another one in Settings."
# The names that the app gives its clips. A clip that the player copied, edited or renamed never counts as an older copy.
_OWN_NAME_RE = re.compile(r"apex_[\w-]+?_\d+m\d\ds(?:_\d*(?:wipe|knock|elim|assist)s?)+(?:_new\d*)?\.mp4")
# The times in these two count from the start of the recording, as in the names.
# The clips that were there before a scan: file -> (recording, earliest and latest time of each event in the clip,
# False if the app does not know when something happens in it: then it is one event that takes the whole clip,
# True if that scan is known to have had the other speed).
_OlderClips = dict[Path, tuple[str, list[tuple[float, float]], bool, bool]]
# A clip that this scan has saved: (file, from when to when it shows everything, times of the events that were recognized)
_NewClip = tuple[Path, float, float, list[float]]


def _failure_cause(exc: Exception) -> str:
    """Name the likely cause of a failed scan in plain words."""
    root = exc.__cause__ or exc
    if getattr(root, "errno", None) == errno.ENOSPC or "No space left" in str(root):
        return "the disk is full"
    if isinstance(root, PermissionError):
        return "a file is in use or Windows blocked access to it"
    if isinstance(root, FileNotFoundError) and root.filename:  # missing recording files are handled before
        return "the clips folder was not found"
    if str(exc).startswith("FFmpeg"):
        return "the video could not be read or copied (details are in the log)"
    text = getattr(root, "strerror", None) or str(exc).strip() or type(exc).__name__
    return text.splitlines()[0].rstrip(".")


def _failure_text(errors: list[Exception]) -> str:
    what = "1 recording" if len(errors) == 1 else f"{len(errors)} recordings"
    return f"Could not save clips from {what}: {_failure_cause(errors[0])}."


def _plain_count(n: int, what: str) -> str:
    """For example: no clips, 1 clip, 12 clips"""
    return f"{n or 'no'} {what}{'' if n == 1 else 's'}"


def _plain_duration(sec: float) -> str:
    if round(sec) < 60:
        return f"{round(sec)} s"
    hours, minutes = divmod(int(round(sec / 60)), 60)
    return f"{hours} h {minutes} min" if hours else f"{minutes} min"


def _result_text(saved: int, what: str, lost: int, scanned: int, total: int, errors: list[Exception]) -> str:
    """How a scan ended that was not stopped. what: "clip" or "new clip"."""
    clips = _plain_count(saved, what)
    if errors:
        failed = f"{len(errors)} of {_plain_count(total, 'recording')} failed: {_failure_cause(errors[0])}."
        return f"Scan finished, {clips} saved. {failed}"
    if saved or lost:
        return f"{clips} saved.".capitalize()
    return f"No highlights found in {_plain_count(scanned, 'recording')}." if scanned else "Nothing was scanned."


def _notes(replaced: int, lost: int, deleted: int) -> str:
    """What else the player has to know after a scan."""
    text = ""
    if replaced:
        text += f" {replaced} older {'copy' if replaced == 1 else 'copies'} went to the Recycle Bin."
    if lost:
        them = "it" if lost == 1 else "them"
        text += f" {_plain_count(lost, 'highlight')} could not be saved because Steam had already deleted {them}."
    if deleted:
        text += f" Steam deleted {_plain_count(deleted, 'recording')} before the scan was finished."
    return text


def _scan_label(sess: SteamSession, number: int, total: int) -> str:
    """For example: 22 Dec, 02:06 (1 of 3)"""
    label = recording_label(sess.session_id)
    return f"{label} ({number} of {total})" if total > 1 else label


def _own_clip(path: Path) -> tuple[ClipInfo, float] | None:
    """What the name of a clip says, and its length. None if the app did not name the file or cannot read it."""
    info = parse_clip_name(path.name) if _OWN_NAME_RE.fullmatch(path.name) else None
    length = probe_mp4_duration_fast(path) if info else 0.0
    return (info, length) if length > 0 else None


def _is_all_there(
    events: list[tuple[float, float]], known: bool, new_clips: list[_NewClip], other_speed: bool = False
) -> bool:
    """Is everything that happens in an older clip in the new ones, and has the scan recognized it again?

    What a new clip shows without knowing it would be lost with the next repeated scan. So each event needs one of its own
    in the new clips: another one right beside it does not count.
    """
    there = [new for new in new_clips if new[0].exists()]  # the player may have deleted one
    if not known:
        return all(any(start <= early and late <= end for _, start, end, _ in there) for early, late in events)
    left = sorted((sec, start, end) for _, start, end, found in there for sec in found)
    missing = sorted(events)
    # First what is at the same second, then what is close. But Turbo looks only every 3 seconds and sees an event later,
    # so if just one of the two scans was a Turbo scan, the same second does not mean the same event.
    for reach in (4.0,) if other_speed else (0.5, 4.0):
        for early, late in list(missing):
            same = next((e for e in left if early - reach <= e[0] <= late + reach and e[1] <= early and late <= e[2]), None)
            if same:
                left.remove(same)
                missing.remove((early, late))
    return not missing


class WatcherWorker(QThread):
    """Background watcher and explicit session scanner running cleanly off the Qt UI thread."""

    status_changed = Signal(str, str)        # (state_key, message)
    progress_changed = Signal(int, str)      # (percent 0..100 or -1 to hide, detail)
    scanning_changed = Signal(bool)          # True while a scan is actively running
    scan_paused_changed = Signal(bool)       # True while an active scan is paused
    clip_saved = Signal(str, list)           # (exported mp4 path, what happens in it: ClipWindow.marks)
    copies_replaced = Signal(str, list)      # (new clip, older clips of the same fight that are in the Recycle Bin now)
    batch_finished = Signal(int, list, str)  # (number of saved clips, their titles, message for the player)
    error_occurred = Signal(str)
    warning_raised = Signal(str, str)        # (kind: "no_sound_now" | "no_sound" | "lost_footage", plain message)

    def __init__(self, cfg: AppConfig, parent=None) -> None:
        super().__init__(parent)
        self._lock = threading.Lock()
        self._cfg = cfg
        self._paused = False
        self._scanning = False
        self._active_scan_status = ""
        self._last_emitted_status: tuple[str, str] | None = None
        self._last_idle_fp: tuple | None = None
        self._cancelled_auto_chunks: dict[str, int] = {}
        self._stopped_at = 0.0  # when the player last stopped a scan
        # session_id -> (last_chunk_num, fail_count, next_retry_monotonic)
        self._failed_auto_chunks: dict[str, tuple[int, int, float]] = {}
        self._failure_msg = ""  # stays on screen until the failed scans succeed or the settings change
        self._warned: set[tuple[str, str]] = set()  # (warning kind, session_id)
        # Apex recordings in the watched folder: session_id -> (last chunk number seen, chunk length in seconds)
        self._seen: dict[str, tuple[int, float]] = {}
        self._seen_dir: Path | None = None
        self._forgotten: set[str] = set()
        self._next_sound_check = 0.0
        self._active_stop_event: threading.Event | None = None
        self._stop_event = threading.Event()
        self._cancel_scan_event = threading.Event()
        self._scan_pause_event = threading.Event()
        self._wake_event = threading.Event()
        self._requested_sessions: list[SteamSession] = []
        self._requested_force = False
        self._requested_new = False

    def _emit_status(self, state_key: str, message: str) -> None:
        key = (state_key, message)
        if key != self._last_emitted_status:
            self._last_emitted_status = key
            self.status_changed.emit(state_key, message)

    def update_config(self, cfg: AppConfig) -> None:
        with self._lock:
            self._cfg = cfg
            self._failed_auto_chunks.clear()
            self._failure_msg = ""
        self._last_idle_fp = None
        self._wake_event.set()

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self._paused = paused
            scanning = self._scanning
            if not paused:
                self._cancelled_auto_chunks.clear()
                self._stopped_at = 0.0
                self._failed_auto_chunks.clear()
                self._failure_msg = ""
        self._last_idle_fp = None
        self._wake_event.set()
        if not scanning:
            self._emit_idle_status()

    def is_paused(self) -> bool:
        with self._lock:
            return self._paused

    def request_scan_sessions(self, sessions: list[SteamSession], *, force_rescan: bool = False) -> None:
        if not sessions:
            return
        with self._lock:
            self._requested_sessions = list(sessions)
            self._requested_force = force_rescan
        self._cancel_scan_event.clear()
        self._scan_pause_event.clear()
        self._wake_event.set()

    def request_scan_new(self) -> None:
        """Scan all recordings in the watched folder that are not scanned completely."""
        with self._lock:
            self._requested_new = True
        self._cancel_scan_event.clear()
        self._scan_pause_event.clear()
        self._wake_event.set()

    def pause_current_scan(self) -> None:
        with self._lock:
            if not self._scanning:
                return
            self._scan_pause_event.set()
        self.scan_paused_changed.emit(True)
        self._emit_status("paused", "Scan paused. Click Resume Scan to go on.")

    def resume_current_scan(self) -> None:
        with self._lock:
            if not self._scanning:
                return
            status_txt = self._active_scan_status or "Scanning..."
            self._scan_pause_event.clear()
        self.scan_paused_changed.emit(False)
        self._emit_status("scanning", status_txt)

    def toggle_pause_scan(self) -> None:
        if self._scan_pause_event.is_set():
            self.resume_current_scan()
        else:
            self.pause_current_scan()

    def is_scan_paused(self) -> bool:
        return self._scan_pause_event.is_set()

    def is_scanning(self) -> bool:
        with self._lock:
            return self._scanning

    def cancel_current_scan(self) -> None:
        self._cancel_scan_event.set()
        self._scan_pause_event.clear()
        with self._lock:
            active_stop = self._active_stop_event
            self._requested_sessions, self._requested_new = [], False  # asked for a moment before Auto-Watch began
        self._last_emitted_status = None  # the window shows "Stopping the scan..." now, so it needs the next status in any case
        # Signal scan stop BEFORE terminating FFmpeg so GPU->CPU fallback does not trigger on cancel
        if active_stop is not None:
            active_stop.set()
        self.scan_paused_changed.emit(False)
        terminate_active_ffmpeg()

    def stop(self) -> None:
        self._stop_event.set()
        self._cancel_scan_event.set()
        self._scan_pause_event.clear()
        with self._lock:
            active_stop = self._active_stop_event
        if active_stop is not None:
            active_stop.set()
        self._wake_event.set()
        terminate_active_ffmpeg(force_kill=True)

    def forget_sessions(self, session_ids: list[str]) -> None:
        """The player deleted these recordings on purpose, so never report them as lost footage."""
        self._forgotten.update(session_ids)

    def _snapshot(self) -> tuple[AppConfig, bool, list[SteamSession], bool, bool]:
        with self._lock:
            cfg = self._cfg
            paused = self._paused
            req = self._requested_sessions
            force = self._requested_force
            scan_new = self._requested_new
            self._requested_sessions = []
            self._requested_force = False
            self._requested_new = False
            return cfg, paused, req, force, scan_new

    def run(self) -> None:
        self._emit_idle_status()
        while not self._stop_event.is_set():
            cfg, paused, req_sessions, force, scan_new = self._snapshot()
            try:
                if req_sessions:
                    self._scan_explicit_sessions(cfg, req_sessions, force_rescan=force)
                    self._last_idle_fp = None
                elif scan_new:
                    self._scan_new_recordings(cfg)
                    self._last_idle_fp = None
                elif paused:
                    self._emit_idle_status()
                    # Sleep with zero CPU wakeups while paused until user unpauses, requests scan, or stops
                    self._wake_event.wait()
                    self._wake_event.clear()
                    continue
                else:
                    self._scan_pending_background(cfg)
            except Exception as exc:
                self.scanning_changed.emit(False)
                self.progress_changed.emit(-1, "")
                if self._last_emitted_status != ("error", f"Error: {exc}"):  # not again on every poll
                    self.error_occurred.emit(str(exc))
                self._emit_status("error", f"Error: {exc}")

            try:
                poll_sec = max(2.0, float(cfg.poll_sec))
            except (TypeError, ValueError):
                poll_sec = 10.0
            self._wake_event.wait(timeout=poll_sec)
            self._wake_event.clear()

    def _warn(self, kind: str, session_id: str, message: str) -> None:
        """Warn the player, but only once per session and kind."""
        key = (kind.removesuffix("_now"), session_id)
        if key not in self._warned:
            self._warned.add(key)
            logger.info("Warning (%s) for %s: %s", kind, session_id, message)
            self.warning_raised.emit(kind, message)

    def _warn_deleted_start(self, sess: SteamSession, last_done: int) -> None:
        gone_sec = sess.deleted_head_sec - max(0, last_done) * sess.seg_duration
        if gone_sec < 60.0:
            return
        gone = _plain_duration(gone_sec)
        self._warn(
            "lost_footage",
            sess.session_id,
            f"Your session was {_plain_duration(sess.last_chunk_num * sess.seg_duration)} long, but Steam had already "
            f"deleted {f'the first {gone}' if last_done <= 0 else f'{gone} of it before it could be scanned'}. "
            "Set a longer recording length in Settings to keep the whole session.",
        )

    def _watch_recordings(self, recordings_dir: Path, output_dir: Path) -> None:
        """Notice recordings that disappear before they were scanned, and recordings without sound.

        Runs on every poll, also during a game, so it only reads folder names. The recording that is being
        written is listed once a minute.
        """
        video_root = recordings_dir / "video"
        if recordings_dir != self._seen_dir:
            self._seen.clear()
            self._seen_dir = recordings_dir
        try:
            names = {n for n in os.listdir(video_root) if n.startswith((f"bg_{APEX_APP_ID}_", f"fg_{APEX_APP_ID}_"))}
        except OSError:
            return

        to_list = names - self._seen.keys()
        now = time.monotonic()
        if names and now >= self._next_sound_check:
            self._next_sound_check = now + 60.0
            newest = max(names, key=lambda n: n[3:])  # bg_ and fg_ names both go on with the start time
            try:
                if time.time() - (video_root / newest).stat().st_mtime < 15.0:
                    to_list.add(newest)
            except OSError:
                pass
        for name in to_list:
            sess = parse_session(video_root / name)
            if sess is None:
                continue
            self._seen[name] = (sess.last_chunk_num, sess.seg_duration)
            if sess.silent_tail_sec >= 120.0 and sess.is_growing:
                self._warn(
                    "no_sound_now",
                    name,
                    f"At {time.strftime('%H:%M')} Steam had recorded no sound for 2 minutes. If you could hear Apex, "
                    "close it, wait until Apex Clipper shows Sound OK, and start Apex again. "
                    "If it happens again, choose All system audio as the Audio Source in Settings.",
                )

        gone = self._seen.keys() - names
        cache = SessionCache(output_dir) if gone else None
        for name in gone:
            last_num, seg_sec = self._seen.pop(name)
            done = max(0, cache.last_chunk(name))
            if name in self._forgotten or (last_num - done) * seg_sec < 60.0:
                continue
            length = _plain_duration((last_num - done) * seg_sec)
            what = f"the last {length} of a recording" if done else f"a whole recording ({length})"
            logger.info("Recording %s is gone: %d of %d chunks scanned", name, done, last_num)
            self.warning_raised.emit(
                "lost_footage",
                f"Steam deleted {what} before it could be scanned. "
                "Set a longer recording length in Settings to prevent this.",
            )

    def _scan_one(
        self,
        cfg: AppConfig,
        cache: SessionCache,
        detector,
        sess: SteamSession,
        *,
        force: bool,
        label: str,
        scan_stop: threading.Event,
        should_abort,
        saved_titles: list[str],
        lost_clips: list[ClipWindow],
        replaced: list[Path],
    ) -> list | None:
        """Scan one session. None means interrupted; the fights finished before that stay saved and recorded."""
        status_txt = f"Scanning {label}"
        older = self._older_clips(cache, sess, 0 if force else cache.resume_index(sess), cfg.speed_mode)
        new_clips: list[_NewClip] = []

        def on_prog(cur: float, tot: float, _hits: int) -> None:
            pct = min(100, int(round(100.0 * cur / max(1.0, tot))))
            self.progress_changed.emit(pct, f"{label}  {pct}%")

        def on_clip(win: ClipWindow, path: Path) -> None:
            info = parse_clip_name(path.name)
            saved_titles.append(info.title if info else win.summary_tag())
            key = f"{path.parent.name}/{path.name}"
            marks = cache.clip_events.get(key, []) if win.kept else win.marks
            self.clip_saved.emit(str(path), marks)
            # Not only with record(): a scan that is stopped may never get there, and the older clip with its marks goes now.
            cache.load()
            if marks:
                cache.clip_events[key] = marks
            cache.save()
            moved = self._replace_older_clips(older, new_clips, sess, win, path)
            if moved:
                replaced.extend(moved)
                self.copies_replaced.emit(str(path), [str(old) for old in moved])

        with self._lock:
            self._active_scan_status = status_txt
            self._active_stop_event = scan_stop
        self._emit_status("scanning", status_txt)
        self.progress_changed.emit(0, f"{label}  starting...")
        self._warn_deleted_start(sess, cache.last_chunk(sess.session_id))
        saved_before = len(saved_titles)
        res = scan_and_record(
            sess,
            cache,
            Path(cfg.output_dir),
            detector,
            force=force,
            fps=cfg.fps,
            pre_sec=cfg.pre_sec,
            post_sec=cfg.post_sec,
            merge_gap=cfg.merge_gap,
            speed_mode=cfg.speed_mode,
            decode_device=cfg.decode_device,
            workers=cfg.decode_workers,
            allow_hardware_probe=cfg.allow_hardware_detection,
            should_abort=should_abort,
            abort_check_sec=0.5,
            pause_event=self._scan_pause_event,
            stop_event=scan_stop,
            on_progress=on_prog,
            on_clip_saved=on_clip,
            on_clip_lost=lost_clips.append,
        )
        if sess.no_sound and len(saved_titles) > saved_before:
            self._warn(
                "no_sound",
                sess.session_id,
                "Steam recorded little or no sound in this session, so the new clips may be silent. "
                "Before you play again, make sure that Apex Clipper shows Sound OK.",
            )
        if res is not None:
            with self._lock:
                self._failed_auto_chunks.pop(sess.session_id, None)
        return res

    def _older_clips(self, cache: SessionCache, sess: SteamSession, first_idx: int, speed_mode: str) -> _OlderClips:
        """The clips that are there before a scan. Only from the part that it scans (again)."""
        out, seg = cache.output_dir, sess.seg_duration
        begin = (sess.video_chunks[0][0] - 1) * seg
        from_sec = (sess.video_chunks[first_idx][0] - 1) * seg
        last = cache.get(sess.session_id)
        other_speed = last.clip_files if last and last.speed_mode != speed_mode else []
        older: _OlderClips = {}
        for folder in (out, out / session_output_folder_name(sess)):  # version 0.1.0 used no subfolders
            if is_reparse_point(folder):
                break  # never leave the clips folder
            for path in folder.glob("apex_*.mp4"):
                clip = None if is_reparse_point(path) else _own_clip(path)
                if clip is None:
                    continue
                info, length = clip
                # The name is rounded to a second, so the file may begin one chunk earlier than it says.
                early, late = (sec // seg * seg for sec in (info.start_sec - 0.5, info.start_sec))
                if late < begin:
                    continue  # Steam has deleted its start, maybe before it was saved: then it begins later than its name says
                key = path.relative_to(out).as_posix()
                marks = cache.clip_events.get(key, ())
                events = [(early + sec, late + sec) for sec, _kind in marks]
                if not events:  # not known: it can be anywhere but in the first 3 s, the shortest time before an event
                    events = [(early + 4.0, late + length - 1.0)]
                if events[0][0] >= from_sec:
                    older[path] = info.recording, events, bool(marks), key in other_speed
        return older

    def _replace_older_clips(
        self, older: _OlderClips, new_clips: list[_NewClip], sess: SteamSession, win: ClipWindow, new: Path
    ) -> list[Path]:
        """Move older clips to the Recycle Bin once everything that happens in them is in the new clips of this scan.

        This new clip is added to new_clips. Returns what was moved.
        """
        for path in [path for path in older if path.name == new.name]:
            del older[path]  # this scan has just written it again
        clip = _own_clip(new)
        first_num, first_chunk = sess.video_chunks[sess.chunk_index_for_time(win.start_sec)]
        if clip is None or win.cut or win.start_sec < 0 or not first_chunk.exists():
            return []  # Steam has deleted the start of this fight, so an older clip of it is better
        info, length = clip
        begin = (first_num - 1) * sess.seg_duration
        # An event right at the edge would not really be in it.
        new_clips.append((new, begin + 1.0, begin + length - 1.0, [begin + sec for sec, _kind in win.marks]))
        moved: list[Path] = []
        for path, (recording, events, known, other_speed) in list(older.items()):
            if recording != info.recording or not _is_all_there(events, known, new_clips, other_speed):
                continue
            del older[path]
            if self._move_to_recycle_bin(path):
                logger.info("%s went to the Recycle Bin, because %s is saved now", path, new.name)
                moved.append(path)
            else:
                logger.warning("%s could not be moved to the Recycle Bin, so it stays next to %s", path, new.name)
        return moved

    def _move_to_recycle_bin(self, path: Path) -> bool:
        for wait in (0.0, 0.2, 0.3, 0.5):  # it may be open for a moment
            if self._stop_event.wait(wait):
                return False
            if QFile.moveToTrash(str(path)):
                return True
        return False

    def _unscanned(self, cfg: AppConfig, cache: SessionCache) -> list[SteamSession]:
        """All recordings in the watched folder that are not scanned completely."""
        found = discover_sessions(Path(cfg.recordings_dir), app_id=APEX_APP_ID)
        return [sess for sess in found if cache.status(sess) != "cached"]

    def _stopped_text(self, cfg: AppConfig, cache: SessionCache, saved: int, not_done: set[str] = frozenset()) -> str:
        """The player stopped a scan, so Auto-Watch must not start it again. not_done: what a scan of his own has left."""
        left = self._unscanned(cfg, cache)
        self._skip_stopped(left)
        text = f"Scan stopped, {_plain_count(saved, 'clip')} saved."
        what, them = "the rest", "it"
        if not_done - {sess.session_id for sess in left}:  # Scan now does not take these
            text += " Start it again to finish it."
            what, them = "recordings that are not scanned yet", "them"
        if left and not self.is_paused():
            text += f" Auto-Watch leaves {what} alone for now. Click Scan now to scan {them}."
        return text

    def _skip_stopped(self, sessions: list[SteamSession]) -> None:
        """The player stopped these scans, so leave the recordings alone until they get new footage."""
        self._stopped_at = time.time()
        with self._lock:
            for sess in sessions:
                self._cancelled_auto_chunks[sess.session_id] = sess.last_chunk_num
                self._failed_auto_chunks.pop(sess.session_id, None)

    def _set_failure(self, errors: list[Exception], *, scanned: int, notify: bool = True) -> None:
        if errors:
            self._failure_msg = _failure_text(errors)
            if notify:
                self.error_occurred.emit(self._failure_msg)
        elif scanned and not self._failed_auto_chunks:
            self._failure_msg = ""

    def _scan_new_recordings(self, cfg: AppConfig) -> None:
        sessions = self._unscanned(cfg, SessionCache(Path(cfg.output_dir)))
        if sessions:
            self._scan_explicit_sessions(cfg, sessions, force_rescan=False)
        else:
            found = Path(cfg.recordings_dir).is_dir()
            self.batch_finished.emit(0, [], f"No new recordings in {cfg.recordings_dir}." if found else _NO_FOLDER)

    def _scan_explicit_sessions(
        self,
        cfg: AppConfig,
        sessions: list[SteamSession],
        *,
        force_rescan: bool,
    ) -> None:
        cache = SessionCache(Path(cfg.output_dir))
        recordings_dir = Path(cfg.recordings_dir)
        self._cancel_scan_event.clear()
        self._scan_pause_event.clear()
        with self._lock:
            self._scanning = True
            self._active_scan_status = ""
            for sess in sessions:  # stopped before, but wanted now
                self._cancelled_auto_chunks.pop(sess.session_id, None)
        self.scanning_changed.emit(True)

        saved_titles: list[str] = []
        skipped_cached = 0
        scanned_count = 0
        deleted_count = 0
        lost_clips: list[ClipWindow] = []
        replaced: list[Path] = []
        open_fight = False
        rest: list[SteamSession] = []  # not finished when the scan was stopped
        errors: list[Exception] = []
        detector = None
        scan_stop = threading.Event()
        # Steam makes a new folder for every recording. One that runs already does not stop the scan: the player wants it so.
        video_root = recordings_dir / "video"
        there_before = set(video_root.glob("[bf]g_*"))
        next_look = 0.0

        def should_abort() -> bool:
            nonlocal next_look
            if self._stop_event.is_set() or self._cancel_scan_event.is_set():
                return True
            if time.monotonic() >= next_look:
                next_look = time.monotonic() + 5.0
                if set(video_root.glob("[bf]g_*")) - there_before:
                    scan_stop.set()
                    terminate_active_ffmpeg()
            return scan_stop.is_set()

        try:
            from apex_clipper.detector import ApexDetector

            detector = ApexDetector(allow_hardware_probe=cfg.allow_hardware_detection)
            for idx, orig_sess in enumerate(sessions, start=1):
                if should_abort():
                    rest = sessions[idx - 1 :]
                    break

                sess = parse_session(orig_sess.folder, orig_sess.session_id)
                if sess is None:
                    deleted_count += 1
                    continue
                if not force_rescan and cache.status(sess) == "cached":
                    skipped_cached += 1
                    continue

                try:
                    res = self._scan_one(
                        cfg,
                        cache,
                        detector,
                        sess,
                        force=force_rescan,
                        label=_scan_label(sess, idx, len(sessions)),
                        scan_stop=scan_stop,
                        should_abort=should_abort,
                        saved_titles=saved_titles,
                        lost_clips=lost_clips,
                        replaced=replaced,
                    )
                except SessionDeletedError:
                    deleted_count += 1
                    continue
                except Exception as exc:
                    logger.exception("Scan failed for %s", sess.session_id)
                    errors.append(exc)
                    continue
                if res is None:
                    rest = sessions[idx - 1 :]
                    logger.info(
                        "Scan interrupted (%s): %s is scanned through chunk %d",
                        "app closing" if self._stop_event.is_set()
                        else "stopped by the player" if self._cancel_scan_event.is_set()
                        else "new recording",
                        sess.session_id,
                        cache.last_chunk(sess.session_id),
                    )
                    break
                scanned_count += 1
                open_fight = open_fight or cache.status(sess) != "cached"
        except Exception as exc:
            logger.exception("Explicit session scan failed")
            errors += [exc] * (len(sessions) - scanned_count - skipped_cached - deleted_count - len(errors))  # all others
        finally:
            stopped = self._cancel_scan_event.is_set()
            with self._lock:
                self._scanning = False
                self._active_scan_status = ""
                self._active_stop_event = None
            detector = None
            gc.collect()
            self._scan_pause_event.clear()
            self.scan_paused_changed.emit(False)
            self.progress_changed.emit(-1, "")
            self.scanning_changed.emit(False)

        if self._stop_event.is_set():
            return
        self._set_failure(errors, scanned=scanned_count)
        saved = len(saved_titles)
        not_done = {sess.session_id for sess in rest if force_rescan or cache.status(sess) != "cached"}
        if stopped:
            msg = self._stopped_text(cfg, cache, saved, not_done)
        elif rest:  # a new recording started
            goes_on = not self.is_paused() and not_done <= {sess.session_id for sess in self._unscanned(cfg, cache)}
            msg = f"Scan stopped because a new recording started, {_plain_count(saved, 'clip')} saved. " + (
                "Auto-Watch scans the rest after the game." if goes_on else "Start the scan again after the game."
            )
        elif skipped_cached and not (scanned_count or errors):
            msg = "Everything you picked is scanned already. Tick Scan again to scan it once more."
        else:
            what = "clip" if force_rescan else "new clip"
            msg = _result_text(saved, what, len(lost_clips), scanned_count, len(sessions), errors)
        if open_fight:
            msg += " The last fight may still be going on, so the next scan will save it."
        msg += _notes(len(replaced), len(lost_clips), deleted_count)

        self.batch_finished.emit(saved, saved_titles, msg)
        if self.is_paused() or not self._waiting_for_recording_idle(recordings_dir, cfg.idle_sec):
            self._emit_idle_status()

    def _waiting_for_recording_idle(self, recordings_dir: Path, idle_sec: float) -> bool:
        newest = latest_any_recording_mtime(recordings_dir)
        elapsed = time.time() - newest
        if elapsed >= idle_sec:
            return False
        self._last_idle_fp = None
        if elapsed < 15.0:
            self._emit_status("game_active", "A game is being recorded. Auto-Watch looks for new clips after it.")
        elif newest < self._stopped_at:
            self._emit_idle_status()  # what was recorded is left alone now, so no scan comes after the waiting time
        else:
            remaining = max(1, int(round(idle_sec - elapsed)))
            self._emit_status("game_active", f"Looking for new clips in {remaining} s")
        return True

    def _scan_pending_background(self, cfg: AppConfig) -> None:
        recordings_dir = Path(cfg.recordings_dir)
        if not recordings_dir.is_dir():
            self._last_idle_fp = None
            self._emit_status("game_active", _NO_FOLDER)
            return
        output_dir = Path(cfg.output_dir)
        self._watch_recordings(recordings_dir, output_dir)
        if self._waiting_for_recording_idle(recordings_dir, cfg.idle_sec):
            return
        now_mono = time.monotonic()
        with self._lock:
            cancelled_map = dict(self._cancelled_auto_chunks)
            failed_map = dict(self._failed_auto_chunks)

        retry_due = any(now_mono >= retry_at for _, _, retry_at in failed_map.values())
        fp = recordings_fingerprint(recordings_dir, output_dir / CACHE_FILENAME)
        if fp == self._last_idle_fp and not retry_due:
            self._emit_idle_status()
            return

        cache = SessionCache(output_dir)

        def _is_eligible(sess: SteamSession) -> bool:
            if sess.last_chunk_num <= cancelled_map.get(sess.session_id, -1):
                return False
            fail_info = failed_map.get(sess.session_id)
            if fail_info is not None:
                fail_chunk, _, retry_at = fail_info
                if sess.last_chunk_num <= fail_chunk and now_mono < retry_at:
                    return False
            return True

        found = discover_sessions(recordings_dir, app_id=APEX_APP_ID)
        self._seen.update({sess.session_id: (sess.last_chunk_num, sess.seg_duration) for sess in found})
        unscanned = [sess for sess in found if cache.status(sess) != "cached"]
        pending = [sess for sess in unscanned if _is_eligible(sess)]
        # Forget failures of recordings that are gone or scanned by now, or every poll would list all files again.
        with self._lock:
            for sid in self._failed_auto_chunks.keys() - {sess.session_id for sess in unscanned}:
                del self._failed_auto_chunks[sid]
        self._last_idle_fp = fp
        if not pending:
            self._emit_idle_status()
            return

        # Another game may have started recording during discovery, or the player has asked for a scan.
        if self._waiting_for_recording_idle(recordings_dir, cfg.idle_sec) or self._requested_new or self._requested_sessions:
            return

        self._cancel_scan_event.clear()
        self._scan_pause_event.clear()
        with self._lock:
            self._scanning = True
            self._active_scan_status = ""
        self.scanning_changed.emit(True)
        saved_titles: list[str] = []
        lost_clips: list[ClipWindow] = []
        replaced: list[Path] = []
        abort_reason = ""
        errors: list[Exception] = []
        new_failure = False
        deleted_count = 0
        scanned_count = 0
        detector = None

        try:
            from apex_clipper.detector import ApexDetector

            detector = ApexDetector(allow_hardware_probe=cfg.allow_hardware_detection)
            for idx, sess in enumerate(pending, start=1):
                if self._stop_event.is_set():
                    abort_reason = "stop"
                    break
                if self._cancel_scan_event.is_set():
                    break

                reason_holder = {"kind": ""}
                last_mtime_check = [0.0]
                scan_stop = threading.Event()

                def should_abort() -> bool:
                    if self._stop_event.is_set():
                        reason_holder["kind"] = "stop"
                        return True
                    if self._cancel_scan_event.is_set():
                        reason_holder["kind"] = "cancel"
                        return True
                    if self.is_paused():
                        reason_holder["kind"] = "paused"
                        return True
                    now_m = time.monotonic()
                    if (now_m - last_mtime_check[0]) >= 5.0:
                        last_mtime_check[0] = now_m
                        if (time.time() - latest_any_recording_mtime(recordings_dir)) < cfg.idle_sec:
                            reason_holder["kind"] = "game_active"
                            scan_stop.set()
                            terminate_active_ffmpeg()
                            return True
                    return False

                try:
                    res = self._scan_one(
                        cfg,
                        cache,
                        detector,
                        sess,
                        force=False,
                        label=_scan_label(sess, idx, len(pending)),
                        scan_stop=scan_stop,
                        should_abort=should_abort,
                        saved_titles=saved_titles,
                        lost_clips=lost_clips,
                        replaced=replaced,
                    )
                except SessionDeletedError:
                    deleted_count += 1  # _watch_recordings tells the player on the next poll
                    continue
                except Exception as exc:
                    errors.append(exc)
                    logger.warning("Auto-scan failed for %s: %s", sess.session_id, exc)
                    prev_chunk, prev_cnt, _ = failed_map.get(sess.session_id, (-1, 0, 0.0))
                    new_cnt = (prev_cnt + 1) if sess.last_chunk_num <= prev_chunk else 1
                    backoff = {1: 60.0, 2: 300.0}.get(new_cnt, 1800.0)  # never give up: 1, 5, then every 30 minutes
                    with self._lock:
                        self._failed_auto_chunks[sess.session_id] = (
                            sess.last_chunk_num,
                            new_cnt,
                            time.monotonic() + backoff,
                        )
                    new_failure = new_failure or new_cnt == 1
                    continue

                if res is None:
                    abort_reason = reason_holder["kind"] or (
                        "stop" if self._stop_event.is_set()
                        else "cancel" if self._cancel_scan_event.is_set()
                        else "paused" if self.is_paused()
                        else "game_active"
                    )
                    logger.info(
                        "Scan interrupted (%s): %s is scanned through chunk %d",
                        abort_reason,
                        sess.session_id,
                        cache.last_chunk(sess.session_id),
                    )
                    break

                scanned_count += 1
        finally:
            if self._cancel_scan_event.is_set() and not self._stop_event.is_set():
                abort_reason = "cancel"
            self._last_idle_fp = None
            with self._lock:
                self._scanning = False
                self._active_scan_status = ""
                self._active_stop_event = None
            detector = None
            gc.collect()
            self._scan_pause_event.clear()
            self.scan_paused_changed.emit(False)
            self.progress_changed.emit(-1, "")
            self.scanning_changed.emit(False)

        self._set_failure(errors, scanned=scanned_count, notify=new_failure)
        if abort_reason == "stop":
            return
        saved = len(saved_titles)
        notes = _notes(len(replaced), len(lost_clips), deleted_count)
        if abort_reason == "cancel":
            msg = self._stopped_text(cfg, cache, saved)
        elif abort_reason == "paused":
            msg = f"Scan stopped because Auto-Watch was turned off, {_plain_count(saved, 'clip')} saved."
        elif abort_reason == "game_active":
            msg = (
                f"Scan stopped because a new recording started, {_plain_count(saved, 'clip')} saved. "
                "Auto-Watch scans the rest after the game."
            )
        else:
            msg = _result_text(saved, "new clip", len(lost_clips), scanned_count, len(pending), errors)
        if abort_reason != "game_active" or saved or notes:
            self.batch_finished.emit(saved, saved_titles, msg + notes)
        if abort_reason == "game_active":
            self._emit_status("game_active", "A new recording started. The scan goes on after it.")
        else:
            self._emit_idle_status()

    def _emit_idle_status(self) -> None:
        with self._lock:
            rec_dir = Path(self._cfg.recordings_dir)
            paused = self._paused
        if paused:
            self._emit_status("paused", "Auto-Watch is off")
        elif not rec_dir.is_dir():
            self._emit_status("game_active", _NO_FOLDER)
        elif self._failure_msg:
            self._emit_status("error", self._failure_msg)
        else:
            self._emit_status("watching", "Waiting for your next Apex game")
