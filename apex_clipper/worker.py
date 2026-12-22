from __future__ import annotations

import errno
import gc
import logging
import os
from pathlib import Path
import threading
import time

from PySide6.QtCore import QThread, Signal

from apex_clipper.cache import CACHE_FILENAME, SessionCache
from apex_clipper.cli import scan_and_record, scan_session
from apex_clipper.config import AppConfig
from apex_clipper.detector import ClipWindow
from apex_clipper.steam import (
    APEX_APP_ID,
    SessionDeletedError,
    SteamSession,
    discover_sessions,
    latest_any_recording_mtime,
    parse_session,
    recordings_fingerprint,
    terminate_active_ffmpeg,
)

logger = logging.getLogger("apex_clipper")


def _failure_cause(exc: Exception) -> str:
    """Name the likely cause of a failed scan in plain words."""
    root = exc.__cause__ or exc
    if getattr(root, "errno", None) == errno.ENOSPC or "No space left" in str(root):
        return "the disk is full"
    if isinstance(root, PermissionError):
        return "a file is in use or Windows blocked access to it"
    if isinstance(root, FileNotFoundError):  # missing recording files are handled before, so this is the clips folder
        return "the clips folder was not found"
    text = getattr(root, "strerror", None) or str(exc).strip() or type(exc).__name__
    return text.splitlines()[0].rstrip(".")


def _failure_text(errors: list[Exception]) -> str:
    what = "1 recording" if len(errors) == 1 else f"{len(errors)} recordings"
    return f"Could not save clips from {what}: {_failure_cause(errors[0])}."


def _missing_note(lost_clips: int, deleted: int) -> str:
    note = f" {lost_clips} highlight(s) could not be saved because Steam had already deleted them." if lost_clips else ""
    return note + (f" Skipped {deleted} recording(s) that Steam had already deleted." if deleted else "")


def _plain_duration(sec: float) -> str:
    hours, minutes = divmod(int(round(sec / 60)), 60)
    return f"{hours} h {minutes} min" if hours else f"{minutes} min"


class WatcherWorker(QThread):
    """Background watcher and explicit session scanner running cleanly off the Qt UI thread."""

    status_changed = Signal(str, str)        # (state_key, message)
    progress_changed = Signal(int, str)      # (percent 0..100 or -1 to hide, detail)
    scanning_changed = Signal(bool)          # True while a scan is actively running
    scan_paused_changed = Signal(bool)       # True while an active scan is paused
    clip_saved = Signal(str)                 # exported mp4 path
    batch_finished = Signal(int, list, str)  # (new_clip_count, summary_tags, human_message)
    error_occurred = Signal(str)
    warning_raised = Signal(str, str)        # (kind: "no_sound" | "lost_footage", plain message for the player)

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
        # session_id -> (last_chunk_num, fail_count, next_retry_monotonic)
        self._failed_auto_chunks: dict[str, tuple[int, int, float]] = {}
        self._failure_msg = ""  # stays on screen until a later scan succeeds or the settings change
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
                self._failed_auto_chunks.clear()
                self._failure_msg = ""
        self._last_idle_fp = None
        self._wake_event.set()
        if not scanning:
            if paused:
                self._emit_status("paused", "Watcher paused by user")
            else:
                self._emit_status("watching", "Watching for finished Apex sessions")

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

    def pause_current_scan(self) -> None:
        with self._lock:
            if not self._scanning:
                return
            self._scan_pause_event.set()
        self.scan_paused_changed.emit(True)
        self._emit_status("paused", "Scan paused — click Resume Scan to continue")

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

    def _snapshot(self) -> tuple[AppConfig, bool, list[SteamSession], bool]:
        with self._lock:
            cfg = self._cfg
            paused = self._paused
            req = self._requested_sessions
            force = self._requested_force
            self._requested_sessions = []
            self._requested_force = False
            return cfg, paused, req, force

    def run(self) -> None:
        self._emit_status("watching", "Watching for finished Apex sessions")
        while not self._stop_event.is_set():
            cfg, paused, req_sessions, force = self._snapshot()
            try:
                if req_sessions:
                    self._scan_explicit_sessions(cfg, req_sessions, force_rescan=force)
                    self._last_idle_fp = None
                elif paused:
                    self._emit_status("paused", "Watcher paused by user")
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
        if (kind, session_id) not in self._warned:
            self._warned.add((kind, session_id))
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
                    "no_sound",
                    name,
                    "Steam is recording Apex without sound. Try plugging your headphones in again, "
                    "or restart Steam or the game.",
                )

        gone = self._seen.keys() - names
        cache = SessionCache(output_dir) if gone else None
        for name in gone:
            last_num, seg_sec = self._seen.pop(name)
            done = max(0, cache.last_chunk(name))
            if name in self._forgotten or (last_num - done) * seg_sec < 60.0:
                continue
            what = "a recording before all of it could be scanned" if done else "a whole recording before it could be scanned"
            logger.info("Recording %s is gone: %d of %d chunks scanned", name, done, last_num)
            self.warning_raised.emit(
                "lost_footage",
                f"Steam deleted {what}. Set a longer recording length in Settings to prevent this.",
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
        status_txt: str,
        scan_stop: threading.Event,
        should_abort,
        saved_tags: list[str],
        lost_clips: list[ClipWindow],
    ) -> list | None:
        """Scan one session. None means interrupted; the fights finished before that stay saved and recorded."""

        def on_prog(cur: float, tot: float, hits: int) -> None:
            pct = min(100, int(round(100.0 * cur / max(1.0, tot))))
            self.progress_changed.emit(pct, f"{label}: {pct}% ({hits} hits)")

        def on_clip(win: ClipWindow, path: Path) -> None:
            saved_tags.append(win.summary_tag())
            self.clip_saved.emit(str(path))

        with self._lock:
            self._active_scan_status = status_txt
            self._active_stop_event = scan_stop
        self._emit_status("scanning", status_txt)
        self.progress_changed.emit(0, f"{label}: starting...")
        self._warn_deleted_start(sess, cache.last_chunk(sess.session_id))
        saved_before = len(saved_tags)
        res = scan_and_record(
            scan_session,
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
        if sess.no_sound and len(saved_tags) > saved_before:
            self._warn(
                "no_sound",
                sess.session_id,
                "The new clips have no sound because Steam recorded this session without sound. Before you play again, "
                "try plugging your headphones in again, or restart Steam or the game.",
            )
        return res

    def _set_failure(self, errors: list[Exception], *, scanned: int, notify: bool = True) -> None:
        if errors:
            self._failure_msg = _failure_text(errors)
            if notify:
                self.error_occurred.emit(self._failure_msg)
        elif scanned:
            self._failure_msg = ""

    def _scan_explicit_sessions(
        self,
        cfg: AppConfig,
        sessions: list[SteamSession],
        *,
        force_rescan: bool,
    ) -> None:
        cache = SessionCache(Path(cfg.output_dir))
        self._cancel_scan_event.clear()
        self._scan_pause_event.clear()
        with self._lock:
            self._scanning = True
            self._active_scan_status = ""
        self.scanning_changed.emit(True)

        saved_tags: list[str] = []
        skipped_cached = 0
        scanned_count = 0
        deleted_count = 0
        lost_clips: list[ClipWindow] = []
        cancelled = False
        errors: list[Exception] = []
        detector = None

        try:
            from apex_clipper.detector import ApexDetector

            detector = ApexDetector(allow_hardware_probe=cfg.allow_hardware_detection)
            for idx, orig_sess in enumerate(sessions, start=1):
                if self._stop_event.is_set() or self._cancel_scan_event.is_set():
                    cancelled = True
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
                        label=f"[{idx}/{len(sessions)}] {sess.session_id}",
                        status_txt=f"Scanning {sess.session_id} ({idx}/{len(sessions)})...",
                        scan_stop=threading.Event(),
                        should_abort=lambda: self._stop_event.is_set() or self._cancel_scan_event.is_set(),
                        saved_tags=saved_tags,
                        lost_clips=lost_clips,
                    )
                except SessionDeletedError:
                    deleted_count += 1
                    continue
                except Exception as exc:
                    logger.exception("Scan failed for %s", sess.session_id)
                    errors.append(exc)
                    continue
                if res is None:
                    cancelled = True
                    logger.info(
                        "Scan interrupted (%s): %s is scanned through chunk %d",
                        "app closing" if self._stop_event.is_set() else "stopped by the player",
                        sess.session_id,
                        cache.last_chunk(sess.session_id),
                    )
                    break
                scanned_count += 1
        except Exception as exc:
            logger.exception("Explicit session scan failed")
            errors.append(exc)
        finally:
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

        self._set_failure(errors, scanned=scanned_count)
        if cancelled:
            msg = f"Scan cancelled ({len(saved_tags)} clip(s) saved before stop)."
        elif errors:
            msg = (
                f"Scan finished, but {len(errors)} of {len(sessions)} session(s) failed: {_failure_cause(errors[0])}. "
                f"Saved {len(saved_tags)} clip(s)."
            )
        elif scanned_count == 0 and skipped_cached > 0:
            msg = f"Skipped {skipped_cached} already-cached session(s). Check 'Force re-scan cached' to scan again."
        elif scanned_count == 0:
            msg = "Nothing was scanned."
        elif saved_tags or lost_clips:
            msg = f"Scan complete — saved {len(saved_tags)} clip(s) from {scanned_count} session(s)."
        else:
            msg = f"Scan complete — 0 highlights found across {scanned_count} session(s)."
        msg += _missing_note(len(lost_clips), deleted_count)

        self.batch_finished.emit(len(saved_tags), saved_tags, msg)
        self._emit_idle_status()

    def _waiting_for_recording_idle(self, recordings_dir: Path, idle_sec: float) -> bool:
        elapsed = time.time() - latest_any_recording_mtime(recordings_dir)
        if elapsed >= idle_sec:
            return False
        self._last_idle_fp = None
        if elapsed < 15.0:
            self._emit_status("game_active", "Game recording active — watcher waiting")
        else:
            remaining = max(1, int(round(idle_sec - elapsed)))
            self._emit_status("game_active", f"Waiting for idle cooldown ({remaining}s left)")
        return True

    def _scan_pending_background(self, cfg: AppConfig) -> None:
        recordings_dir = Path(cfg.recordings_dir)
        if not recordings_dir.is_dir():
            self._last_idle_fp = None
            self._emit_status("game_active", "Recordings folder not found — set it in Settings")
            return
        output_dir = Path(cfg.output_dir)
        self._watch_recordings(recordings_dir, output_dir)
        if self._waiting_for_recording_idle(recordings_dir, cfg.idle_sec):
            return
        now_mono = time.monotonic()
        with self._lock:
            cancelled_map = dict(self._cancelled_auto_chunks)
            failed_map = dict(self._failed_auto_chunks)

        retry_due = any(cnt < 3 and now_mono >= retry_at for _, cnt, retry_at in failed_map.values())
        fp = recordings_fingerprint(recordings_dir, output_dir / CACHE_FILENAME)
        if fp == self._last_idle_fp and not retry_due:
            self._emit_idle_status()
            return

        cache = SessionCache(output_dir)

        def _is_eligible(sess: SteamSession) -> bool:
            if cache.status(sess) == "cached":
                return False
            if sess.last_chunk_num <= cancelled_map.get(sess.session_id, -1):
                return False
            fail_info = failed_map.get(sess.session_id)
            if fail_info is not None:
                fail_chunk, fail_count, retry_at = fail_info
                if sess.last_chunk_num <= fail_chunk and (fail_count >= 3 or now_mono < retry_at):
                    return False
            return True

        found = discover_sessions(recordings_dir, app_id=APEX_APP_ID)
        self._seen.update({sess.session_id: (sess.last_chunk_num, sess.seg_duration) for sess in found})
        pending = [sess for sess in found if _is_eligible(sess)]
        # Forget failures of recordings that are gone or scanned by now, or every poll would list all files again.
        unscanned = {sess.session_id for sess in found if cache.status(sess) != "cached"}
        with self._lock:
            for sid in self._failed_auto_chunks.keys() - unscanned:
                del self._failed_auto_chunks[sid]
        self._last_idle_fp = fp
        if not pending:
            self._emit_idle_status()
            return

        # Another game may have started recording during discovery.
        if self._waiting_for_recording_idle(recordings_dir, cfg.idle_sec):
            return

        self._cancel_scan_event.clear()
        self._scan_pause_event.clear()
        with self._lock:
            self._scanning = True
            self._active_scan_status = ""
        self.scanning_changed.emit(True)
        saved_tags: list[str] = []
        lost_clips: list[ClipWindow] = []
        abort_reason = ""
        errors: list[Exception] = []
        new_failure = False
        deleted_count = 0
        scanned_count = 0
        detector = None

        try:
            from apex_clipper.detector import ApexDetector

            detector = ApexDetector(allow_hardware_probe=cfg.allow_hardware_detection)
            for idx, sess in enumerate(pending):
                if self._stop_event.is_set():
                    abort_reason = "stop"
                    break
                if self._cancel_scan_event.is_set():
                    abort_reason = "cancel"
                    with self._lock:
                        for rem_sess in pending[idx:]:
                            self._cancelled_auto_chunks[rem_sess.session_id] = rem_sess.last_chunk_num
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
                        label=f"Auto-scanning {sess.session_id}",
                        status_txt=f"Auto-scanning {sess.session_id}...",
                        scan_stop=scan_stop,
                        should_abort=should_abort,
                        saved_tags=saved_tags,
                        lost_clips=lost_clips,
                    )
                except SessionDeletedError:
                    deleted_count += 1  # _watch_recordings tells the player on the next poll
                    continue
                except Exception as exc:
                    errors.append(exc)
                    logger.warning("Auto-scan failed for %s: %s", sess.session_id, exc)
                    prev_chunk, prev_cnt, _ = failed_map.get(sess.session_id, (-1, 0, 0.0))
                    new_cnt = (prev_cnt + 1) if sess.last_chunk_num <= prev_chunk else 1
                    backoff = 60.0 if new_cnt == 1 else 300.0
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
                    if abort_reason == "cancel":
                        with self._lock:
                            for rem_sess in pending[idx:]:
                                self._cancelled_auto_chunks[rem_sess.session_id] = rem_sess.last_chunk_num
                    logger.info(
                        "Scan interrupted (%s): %s is scanned through chunk %d",
                        abort_reason,
                        sess.session_id,
                        cache.last_chunk(sess.session_id),
                    )
                    break

                scanned_count += 1
                with self._lock:
                    self._failed_auto_chunks.pop(sess.session_id, None)
        finally:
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
        if not abort_reason:
            if errors:
                msg = (
                    f"Auto-scan finished {scanned_count} of {len(pending)} sessions. "
                    f"{len(errors)} failed. Saved {len(saved_tags)} clip(s)."
                )
            elif saved_tags or lost_clips:
                msg = f"Auto-scan saved {len(saved_tags)} new clip(s)."
            elif scanned_count == 0:
                msg = "Nothing was scanned."
            else:
                msg = "Auto-scan finished — 0 highlights found."
            msg += _missing_note(len(lost_clips), deleted_count)
            self.batch_finished.emit(len(saved_tags), saved_tags, msg)
            self._emit_idle_status()
        elif abort_reason == "cancel":
            self.batch_finished.emit(
                len(saved_tags),
                saved_tags,
                f"Auto-scan stopped by user ({len(saved_tags)} clip(s) saved).",
            )
            self._emit_idle_status()
        elif abort_reason == "paused":
            self.batch_finished.emit(
                len(saved_tags),
                saved_tags,
                f"Auto-Watch paused ({len(saved_tags)} clip(s) saved).",
            )
            self._emit_idle_status()
        elif abort_reason == "game_active":
            if saved_tags:
                self.batch_finished.emit(
                    len(saved_tags),
                    saved_tags,
                    f"Auto-scan saved {len(saved_tags)} clip(s) before a new recording started. The rest will be scanned later.",
                )
            self._emit_status("game_active", "Auto-scan paused — new game recording detected")

    def _emit_idle_status(self) -> None:
        with self._lock:
            rec_dir = Path(self._cfg.recordings_dir)
            paused = self._paused
        if paused:
            self._emit_status("paused", "Watcher paused by user")
        elif not rec_dir.is_dir():
            self._emit_status("game_active", "Recordings folder not found — set it in Settings")
        elif self._failure_msg:
            self._emit_status("error", self._failure_msg)
        else:
            self._emit_status("watching", "Watching for finished Apex sessions")
