from __future__ import annotations

import gc
import logging
from pathlib import Path
import threading
import time

from PySide6.QtCore import QThread, Signal

from apex_clipper.cache import CACHE_FILENAME, SessionCache
from apex_clipper.cli import scan_session
from apex_clipper.config import AppConfig
from apex_clipper.detector import ClipWindow
from apex_clipper.steam import (
    APEX_APP_ID,
    SteamSession,
    discover_sessions,
    latest_any_recording_mtime,
    parse_session,
    recordings_fingerprint,
    terminate_active_ffmpeg,
)

logger = logging.getLogger("apex_clipper")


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
        self._last_idle_fp = None
        self._wake_event.set()

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self._paused = paused
            scanning = self._scanning
            if not paused:
                self._cancelled_auto_chunks.clear()
                self._failed_auto_chunks.clear()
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
                self.error_occurred.emit(str(exc))
                self._emit_status("error", f"Error: {exc}")

            try:
                poll_sec = max(2.0, float(cfg.poll_sec))
            except (TypeError, ValueError):
                poll_sec = 10.0
            self._wake_event.wait(timeout=poll_sec)
            self._wake_event.clear()

    def _scan_explicit_sessions(
        self,
        cfg: AppConfig,
        sessions: list[SteamSession],
        *,
        force_rescan: bool,
    ) -> None:
        output_dir = Path(cfg.output_dir)
        cache = SessionCache(output_dir)
        self._cancel_scan_event.clear()
        self._scan_pause_event.clear()
        with self._lock:
            self._scanning = True
            self._active_scan_status = ""
        self.scanning_changed.emit(True)

        saved_tags: list[str] = []
        skipped_cached = 0
        scanned_count = 0
        cancelled = False
        error_msg = ""
        detector = None

        try:
            from apex_clipper.detector import ApexDetector

            detector = ApexDetector(allow_hardware_probe=cfg.allow_hardware_detection)
            for idx, orig_sess in enumerate(sessions, start=1):
                if self._stop_event.is_set() or self._cancel_scan_event.is_set():
                    cancelled = True
                    break

                sess = parse_session(orig_sess.folder) or orig_sess
                st = cache.status(sess)
                if not force_rescan and st == "cached":
                    skipped_cached += 1
                    continue

                start_idx = 0
                min_event_sec = 0.0
                if not force_rescan and st == "partial":
                    last_done = cache.last_chunk(sess.session_id)
                    first_new = next(
                        (i for i, (num, _) in enumerate(sess.video_chunks) if num > last_done),
                        len(sess.video_chunks),
                    )
                    min_event_sec = sess.chunk_start_sec(first_new)
                    start_idx = max(0, first_new - 10)

                def on_prog(cur: float, tot: float, hits: int, sid: str = sess.session_id, i: int = idx) -> None:
                    pct = min(100, int(round(100.0 * cur / max(1.0, tot))))
                    self.progress_changed.emit(
                        pct,
                        f"[{i}/{len(sessions)}] {sid}: {pct}% ({hits} raw hits)",
                    )

                def on_clip(win: ClipWindow, path: Path) -> None:
                    saved_tags.append(win.summary_tag())
                    self.clip_saved.emit(str(path))

                status_txt = f"Scanning {sess.session_id} ({idx}/{len(sessions)})..."
                scan_stop = threading.Event()
                with self._lock:
                    self._active_scan_status = status_txt
                    self._active_stop_event = scan_stop
                self._emit_status("scanning", status_txt)
                self.progress_changed.emit(0, f"[{idx}/{len(sessions)}] {sess.session_id}: starting...")
                detector._prev_gray_by_stream.clear()
                res = scan_session(
                    sess,
                    output_dir,
                    detector,
                    fps=cfg.fps,
                    pre_sec=cfg.pre_sec,
                    post_sec=cfg.post_sec,
                    merge_gap=cfg.merge_gap,
                    start_chunk_index=start_idx,
                    min_event_sec=min_event_sec,
                    dry_run=False,
                    speed_mode=cfg.speed_mode,
                    decode_device=cfg.decode_device,
                    workers=cfg.decode_workers,
                    allow_hardware_probe=cfg.allow_hardware_detection,
                    should_abort=lambda: self._stop_event.is_set() or self._cancel_scan_event.is_set(),
                    abort_check_sec=0.5,
                    pause_event=self._scan_pause_event,
                    stop_event=scan_stop,
                    on_progress=on_prog,
                    on_clip_saved=on_clip,
                )
                if res is None:
                    cancelled = True
                    break
                scanned_count += 1
                cache.record(
                    sess,
                    speed_mode=cfg.speed_mode,
                    windows=[w for w, _ in res],
                    clip_paths=[p for _, p in res],
                )
        except Exception as exc:
            error_msg = str(exc)
            logger.exception("Explicit session scan failed")
            self.error_occurred.emit(error_msg)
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

        if error_msg:
            msg = f"Scan stopped with an error ({len(saved_tags)} clip(s) saved): {error_msg}"
        elif cancelled:
            msg = f"Scan cancelled ({len(saved_tags)} clip(s) saved before stop)."
        elif scanned_count == 0 and skipped_cached > 0:
            msg = f"Skipped {skipped_cached} already-cached session(s). Check 'Force re-scan cached' to scan again."
        elif len(saved_tags) > 0:
            msg = f"Scan complete — saved {len(saved_tags)} clip(s) from {scanned_count} session(s)."
        else:
            msg = f"Scan complete — 0 highlights found across {scanned_count} session(s)."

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
        if self._waiting_for_recording_idle(recordings_dir, cfg.idle_sec):
            return
        output_dir = Path(cfg.output_dir)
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

        pending = [sess for sess in discover_sessions(recordings_dir, app_id=APEX_APP_ID) if _is_eligible(sess)]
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
        abort_reason = ""
        failed_count = 0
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

                last_done = cache.last_chunk(sess.session_id)
                start_idx = 0
                min_event_sec = 0.0
                if last_done >= 0:
                    first_new = next(
                        (i for i, (num, _) in enumerate(sess.video_chunks) if num > last_done),
                        len(sess.video_chunks),
                    )
                    min_event_sec = sess.chunk_start_sec(first_new)
                    start_idx = max(0, first_new - 10)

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

                def on_prog(cur: float, tot: float, hits: int, sid: str = sess.session_id) -> None:
                    pct = min(100, int(round(100.0 * cur / max(1.0, tot))))
                    self.progress_changed.emit(pct, f"Auto-scanning {sid}: {pct}% ({hits} hits)")

                def on_clip(win: ClipWindow, path: Path) -> None:
                    saved_tags.append(win.summary_tag())
                    self.clip_saved.emit(str(path))

                status_txt = f"Auto-scanning {sess.session_id}..."
                with self._lock:
                    self._active_scan_status = status_txt
                    self._active_stop_event = scan_stop
                self._emit_status("scanning", status_txt)
                self.progress_changed.emit(0, f"Auto-scanning {sess.session_id}...")
                detector._prev_gray_by_stream.clear()
                try:
                    res = scan_session(
                        sess,
                        output_dir,
                        detector,
                        fps=cfg.fps,
                        pre_sec=cfg.pre_sec,
                        post_sec=cfg.post_sec,
                        merge_gap=cfg.merge_gap,
                        start_chunk_index=start_idx,
                        min_event_sec=min_event_sec,
                        dry_run=False,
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
                    )
                except Exception as exc:
                    failed_count += 1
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
                    if new_cnt == 1:
                        self.error_occurred.emit(f"Auto-scan failed on {sess.session_id}: {exc}")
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
                    break

                with self._lock:
                    self._failed_auto_chunks.pop(sess.session_id, None)
                cache.record(
                    sess,
                    speed_mode=cfg.speed_mode,
                    windows=[w for w, _ in res],
                    clip_paths=[p for _, p in res],
                )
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

        if not abort_reason:
            if failed_count:
                msg = (
                    f"Auto-scan finished {len(pending) - failed_count} of {len(pending)} sessions. "
                    f"{failed_count} failed. Saved {len(saved_tags)} clip(s)."
                )
            elif saved_tags:
                msg = f"Auto-scan saved {len(saved_tags)} new clip(s)."
            else:
                msg = "Auto-scan finished — 0 highlights found."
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
            self._emit_status("game_active", "Auto-scan paused — new game recording detected")

    def _emit_idle_status(self) -> None:
        with self._lock:
            rec_dir = Path(self._cfg.recordings_dir)
            paused = self._paused
        if paused:
            self._emit_status("paused", "Watcher paused by user")
        elif not rec_dir.is_dir():
            self._emit_status("game_active", "Recordings folder not found — set it in Settings")
        else:
            self._emit_status("watching", "Watching for finished Apex sessions")
