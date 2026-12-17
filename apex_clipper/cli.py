from __future__ import annotations

import argparse
import math
from pathlib import Path
import re
import threading
import time
from typing import Callable

from apex_clipper.cache import SessionCache
from apex_clipper.config import _clamp_float, _clamp_int, is_reparse_point, load_config
from apex_clipper.detector import APEX_FEED_ROI_NORM, ApexDetector, ClipWindow, merge_events
from apex_clipper.steam import (
    APEX_APP_ID,
    SteamSession,
    discover_sessions,
    export_clip,
    iter_cropped_frames,
    latest_any_recording_mtime,
    parse_session,
)


_SESSION_FOLDER_TS_RE = re.compile(
    r"^(?:bg|fg|clip)_\d+_(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})(?:_(.+))?$"
)
_BARE_TS_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})(?:_(.+))?$")
_WIN_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)


def _fmt_ts(sec: float) -> str:
    m, s = divmod(int(round(sec)), 60)
    return f"{m:02d}m{s:02d}s"


def session_output_folder_name(session: SteamSession) -> str:
    """Return a readable, safe subfolder name inside output_dir for a recording session."""
    sid = (session.session_id or "").strip()
    m = _SESSION_FOLDER_TS_RE.match(sid) or _BARE_TS_RE.match(sid)
    if m:
        y, mo, d, hh, mm, ss, extra = m.groups()
        base = f"{y}-{mo}-{d}_{hh}-{mm}-{ss}"
        if extra:
            clean_extra = re.sub(r"[^A-Za-z0-9_\-]", "_", extra).strip("._")
            if clean_extra:
                return f"{base}_{clean_extra}"
        return base
    cleaned = re.sub(r"[^A-Za-z0-9_\-]", "_", sid).strip("._")
    if not cleaned or cleaned.lower() in _WIN_RESERVED_NAMES:
        return "session"
    return cleaned


def _clip_filename(session: SteamSession, win: ClipWindow) -> str:
    # Strip leading bg_1172470_, fg_1172470_, or clip_1172470_ for cleaner names
    short_id = session.session_id
    for prefix in (f"bg_{APEX_APP_ID}_", f"fg_{APEX_APP_ID}_", f"clip_{APEX_APP_ID}_"):
        if short_id.startswith(prefix):
            short_id = short_id[len(prefix):]
    short_id = re.sub(r"[^A-Za-z0-9_\-]", "_", short_id) or "session"
    if session.video_chunks and session.video_chunks[0][0] > 1:
        start_idx = session.chunk_index_for_time(win.start_sec, ceil_end=False)
        start_chunk_num = session.video_chunks[start_idx][0]
        return f"apex_{short_id}_c{start_chunk_num:05d}_{_fmt_ts(win.start_sec)}_{win.summary_tag()}.mp4"
    return f"apex_{short_id}_{_fmt_ts(win.start_sec)}_{win.summary_tag()}.mp4"


def scan_session(
    session: SteamSession,
    output_dir: Path,
    detector: ApexDetector,
    *,
    fps: float,
    pre_sec: float,
    post_sec: float,
    merge_gap: float,
    start_chunk_index: int = 0,
    min_event_sec: float = 0.0,
    dry_run: bool = False,
    speed_mode: str = "accurate",
    decode_device: str = "auto",
    workers: int = 0,
    allow_hardware_probe: bool = False,
    should_abort: Callable[[], bool] | None = None,
    abort_check_sec: float = 5.0,
    pause_event: threading.Event | None = None,
    stop_event: threading.Event | None = None,
    on_progress: Callable[[float, float, int], None] | None = None,
    on_clip_saved: Callable[[ClipWindow, Path], None] | None = None,
) -> list[tuple[ClipWindow, Path | None]] | None:
    t0 = time.perf_counter()
    events = []
    chunks_to_scan = max(1, len(session.video_chunks) - start_chunk_index)
    scan_dur_sec = max(0.1, session.duration_sec - session.chunk_start_sec(start_chunk_index))
    expected_frames = max(1.0, float(chunks_to_scan) if speed_mode == "turbo" else scan_dur_sec * fps)
    frames_processed = 0
    next_progress_pct = 15.0
    last_abort_check = time.monotonic()
    last_ui_progress = 0.0
    stop_ev = stop_event if stop_event is not None else threading.Event()

    gen = iter_cropped_frames(
        session,
        APEX_FEED_ROI_NORM,
        fps=fps,
        start_index=start_chunk_index,
        decode_device=decode_device,
        speed_mode=speed_mode,
        workers=workers,
        allow_hardware_probe=allow_hardware_probe,
        stop_event=stop_ev,
    )
    try:
        for t_sec, crop, stream_id in gen:
            last_pause_abort = 0.0
            while pause_event is not None and pause_event.is_set():
                if stop_ev.is_set():
                    return None
                now_p = time.monotonic()
                if should_abort is not None and (now_p - last_pause_abort) >= 0.5:
                    last_pause_abort = now_p
                    if should_abort():
                        stop_ev.set()
                        return None
                time.sleep(0.15)
            frames_processed += 1
            now_mono = time.monotonic()
            if should_abort is not None and (now_mono - last_abort_check) >= abort_check_sec:
                last_abort_check = now_mono
                if should_abort():
                    stop_ev.set()
                    print(
                        f"  [{session.session_id}] paused: active game recording detected; will resume once idle.",
                        flush=True,
                    )
                    return None
            pct = min(99.0, 100.0 * frames_processed / expected_frames)
            if on_progress is not None and (now_mono - last_ui_progress) >= 0.35:
                last_ui_progress = now_mono
                on_progress(scan_dur_sec * (pct / 100.0), max(1.0, scan_dur_sec), len(events))
            if pct >= next_progress_pct and session.duration_sec >= 120.0:
                print(
                    f"  [{session.session_id}] {pct:.0f}% | ocr={detector.frames_ocr} | raw_hits={len(events)}",
                    flush=True,
                )
                next_progress_pct += 15.0
            events.extend(detector.detect_frame(t_sec, crop, tag=session.session_id, stream_id=stream_id))
    finally:
        gen.close()

    if (should_abort is not None and should_abort()) or (stop_event is not None and stop_event.is_set()):
        return None

    if on_progress is not None:
        on_progress(scan_dur_sec, max(1.0, scan_dur_sec), len(events))

    windows = merge_events(
        events,
        duration_sec=session.duration_sec,
        merge_gap=merge_gap,
        pre_sec=pre_sec,
        post_sec=post_sec,
    )
    if min_event_sec > 0.0:
        windows = [w for w in windows if any(ev.time_sec >= min_event_sec for ev in w.events)]
    dt = time.perf_counter() - t0
    print(
        f"[{session.session_id}] {session.duration_sec / 60:.1f} min ({speed_mode}, {len(session.video_chunks)} chunks) "
        f"scanned in {dt:.1f}s (frames={detector.frames_seen}, ocr={detector.frames_ocr}, "
        f"tpl_skip={detector.frames_template_skipped}, static_skip={detector.frames_static_skipped}) "
        f"-> {len(windows)} clip(s)",
        flush=True,
    )

    results: list[tuple[ClipWindow, Path | None]] = []
    for win in windows:
        while pause_event is not None and pause_event.is_set():
            if (should_abort is not None and should_abort()) or (stop_event is not None and stop_event.is_set()):
                return None
            time.sleep(0.15)
        if (should_abort is not None and should_abort()) or (stop_event is not None and stop_event.is_set()):
            return None
        ev_desc = ", ".join(f"{e.kind}@{e.time_sec:.1f}s" for e in win.events)
        if dry_run:
            print(f"  [dry-run] {win.start_sec:.1f}s..{win.end_sec:.1f}s ({win.end_sec - win.start_sec:.1f}s): {ev_desc}")
            results.append((win, None))
            continue

        session_dir = output_dir / session_output_folder_name(session)
        if session_dir.exists() and is_reparse_point(session_dir):
            raise OSError(f"Refusing to export into a symlink or junction folder: {session_dir}")
        out_path = session_dir / _clip_filename(session, win)
        exported = export_clip(session, win.start_sec, win.end_sec, out_path, cancel_event=stop_event)
        if exported is None:
            return None
        size_mb = exported.stat().st_size / (1024 * 1024)
        print(
            f"  saved {session_dir.name}/{exported.name} ({win.end_sec - win.start_sec:.1f}s, {size_mb:.1f} MB) | {ev_desc}"
        )
        if on_clip_saved is not None:
            on_clip_saved(win, exported)
        results.append((win, exported))

    return results


def _run_scan(args: argparse.Namespace) -> int:
    cfg = load_config()
    fps = _clamp_float(args.fps, cfg.fps, 0.25, 10.0)
    pre_sec = _clamp_float(args.pre, cfg.pre_sec, 1.0, 300.0)
    post_sec = _clamp_float(args.post, cfg.post_sec, 1.0, 120.0)
    merge_gap = _clamp_float(args.merge_gap, cfg.merge_gap, 1.0, 300.0)
    workers = _clamp_int(args.workers, cfg.decode_workers, 0, 8)
    output_dir = Path(args.output_dir)
    cache = SessionCache(output_dir)

    if args.target:
        sess = parse_session(Path(args.target))
        if sess is None:
            print(f"No valid Steam recording chunks found in: {args.target}")
            return 1
        sessions = [sess]
    else:
        sessions = discover_sessions(Path(args.recordings_dir), app_id=APEX_APP_ID)
        if not sessions:
            print(f"No Apex Legends recordings found in {Path(args.recordings_dir) / 'video'}")
            return 0

    total_clips = 0
    detector = ApexDetector(
        debug_dir=Path(args.debug_dir) if args.debug_dir else None,
        allow_hardware_probe=cfg.allow_hardware_detection,
    )
    for sess in sessions:
        st = cache.status(sess)
        if not args.force and not args.dry_run and st == "cached":
            print(f"[{sess.session_id}] already cached (up to chunk {cache.last_chunk(sess.session_id)}); skipping.")
            continue

        start_idx = 0
        min_event_sec = 0.0
        if not args.force and not args.dry_run and st == "partial":
            last_done = cache.last_chunk(sess.session_id)
            first_new = next(
                (i for i, (num, _) in enumerate(sess.video_chunks) if num > last_done),
                len(sess.video_chunks),
            )
            min_event_sec = sess.chunk_start_sec(first_new)
            start_idx = max(0, first_new - 10)

        detector._prev_gray_by_stream.clear()
        res = scan_session(
            sess,
            output_dir,
            detector,
            fps=fps,
            pre_sec=pre_sec,
            post_sec=post_sec,
            merge_gap=merge_gap,
            start_chunk_index=start_idx,
            min_event_sec=min_event_sec,
            dry_run=args.dry_run,
            speed_mode=args.speed,
            decode_device=args.device,
            workers=workers,
            allow_hardware_probe=cfg.allow_hardware_detection,
        )
        if res is not None:
            total_clips += len(res)
            if not args.dry_run and not args.target:
                cache.record(
                    sess,
                    speed_mode=args.speed,
                    windows=[w for w, _ in res],
                    clip_paths=[p for _, p in res],
                )

    print(f"Done. Total clips: {total_clips}")
    return 0


def _run_watch(args: argparse.Namespace) -> int:
    cfg = load_config()
    fps = _clamp_float(args.fps, cfg.fps, 0.25, 10.0)
    pre_sec = _clamp_float(args.pre, cfg.pre_sec, 1.0, 300.0)
    post_sec = _clamp_float(args.post, cfg.post_sec, 1.0, 120.0)
    merge_gap = _clamp_float(args.merge_gap, cfg.merge_gap, 1.0, 300.0)
    workers = _clamp_int(args.workers, cfg.decode_workers, 0, 8)
    poll_sec = _clamp_float(args.poll_sec, cfg.poll_sec, 2.0, 300.0)
    idle_sec = _clamp_float(args.idle_sec, cfg.idle_sec, 5.0, 3600.0)
    recordings_dir = Path(args.recordings_dir)
    output_dir = Path(args.output_dir)
    print(
        f"Watching {recordings_dir / 'video'} for finished Apex Legends sessions "
        f"(poll={poll_sec}s, idle={idle_sec}s, speed={args.speed}, out={output_dir}). Press Ctrl+C to stop.",
        flush=True,
    )
    def should_abort() -> bool:
        return time.time() - latest_any_recording_mtime(recordings_dir) < idle_sec

    waiting_logged = False
    try:
        while True:
            global_idle = time.time() - latest_any_recording_mtime(recordings_dir)
            if global_idle < idle_sec:
                if not waiting_logged:
                    print(
                        f"Waiting for all Steam recordings to stay idle for {idle_sec:.0f}s "
                        f"(currently idle {max(0.0, global_idle):.0f}s)...",
                        flush=True,
                    )
                    waiting_logged = True
            else:
                waiting_logged = False
                cache = SessionCache(output_dir)
                pending = [
                    sess
                    for sess in discover_sessions(recordings_dir, app_id=APEX_APP_ID)
                    if cache.status(sess) != "cached"
                ]
                if pending and not should_abort():
                    detector = ApexDetector(
                        debug_dir=Path(args.debug_dir) if args.debug_dir else None,
                        allow_hardware_probe=cfg.allow_hardware_detection,
                    )
                    for sess in pending:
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

                        detector._prev_gray_by_stream.clear()
                        res = scan_session(
                            sess,
                            output_dir,
                            detector,
                            fps=fps,
                            pre_sec=pre_sec,
                            post_sec=post_sec,
                            merge_gap=merge_gap,
                            start_chunk_index=start_idx,
                            min_event_sec=min_event_sec,
                            dry_run=False,
                            speed_mode=args.speed,
                            decode_device=args.device,
                            workers=workers,
                            allow_hardware_probe=cfg.allow_hardware_detection,
                            should_abort=should_abort,
                        )
                        if res is None:
                            break
                        cache.record(
                            sess,
                            speed_mode=args.speed,
                            windows=[w for w, _ in res],
                            clip_paths=[p for _, p in res],
                        )

            if args.once:
                return 0
            time.sleep(poll_sec)
    except KeyboardInterrupt:
        print("\nWatcher stopped.")
        return 0


def build_parser() -> argparse.ArgumentParser:
    cfg = load_config()
    p = argparse.ArgumentParser(prog="apex_clipper", description="Apex Legends auto-clipper for Steam Game Recording")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--recordings-dir", default=cfg.recordings_dir, help="Steam gamerecordings root folder")
        sp.add_argument("--output-dir", default=cfg.output_dir, help="Folder for exported MP4 clips")
        sp.add_argument("--fps", type=float, default=cfg.fps, help="Frames per second to sample during scan")
        sp.add_argument("--pre", type=float, default=cfg.pre_sec, help="Seconds before first highlight")
        sp.add_argument("--post", type=float, default=cfg.post_sec, help="Seconds after last highlight")
        sp.add_argument("--merge-gap", type=float, default=cfg.merge_gap, help="Merge highlights within N seconds")
        sp.add_argument("--speed", choices=("accurate", "turbo"), default=cfg.speed_mode, help="Scan speed mode")
        sp.add_argument("--device", default=cfg.decode_device, help="Video decode hardware: auto, d3d11va:0, cuda, qsv, cpu")
        sp.add_argument("--workers", type=int, default=cfg.decode_workers, help="Parallel decode workers (0=auto, 1/2/4)")
        sp.add_argument("--debug-dir", default=None, help="Optional folder to save cropped PNGs of detected events")

    p_scan = sub.add_parser("scan", help="Scan Steam Apex recordings once and export highlight clips")
    add_common(p_scan)
    p_scan.add_argument("--target", default=None, help="Scan a specific recording or clip folder instead of all sessions")
    p_scan.add_argument("--force", action="store_true", help="Re-scan sessions even if already processed")
    p_scan.add_argument("--dry-run", action="store_true", help="Detect highlights without exporting MP4 files")
    p_scan.set_defaults(func=_run_scan)

    p_watch = sub.add_parser("watch", help="Idle watcher: auto-clip after Apex finishes recording")
    add_common(p_watch)
    p_watch.add_argument("--poll-sec", type=float, default=cfg.poll_sec, help="Check interval in seconds")
    p_watch.add_argument("--idle-sec", type=float, default=cfg.idle_sec, help="Wait until all recordings stop updating for N sec")
    p_watch.add_argument("--once", action="store_true", help="Run one watch pass and exit")
    p_watch.set_defaults(func=_run_watch)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))
