from __future__ import annotations

import argparse
from dataclasses import replace
from functools import partial
import logging
import math
from pathlib import Path
import re
import threading
import time
from typing import Callable

from apex_clipper.cache import SessionCache
from apex_clipper.config import AppConfig, _clamp_float, _clamp_int, is_reparse_point, load_config
from apex_clipper.detector import (
    APEX_FEED_ROI_NORM,
    SPECTATE_STRIP_NORM,
    ApexDetector,
    ClipWindow,
    Event,
    is_spectating,
    merge_events,
)
from apex_clipper.steam import (
    APEX_APP_ID,
    SessionDeletedError,
    SteamSession,
    clip_names,
    discover_sessions,
    export_clip,
    grab_region,
    iter_cropped_frames,
    latest_any_recording_mtime,
    parse_session,
    probe_mp4_duration_fast,
)

logger = logging.getLogger("apex_clipper")
# Scans run in blocks of about 10 minutes of video. Finished fights are saved and recorded after every block.
_BLOCK_CHUNKS = 200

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


def _clip_filename(session: SteamSession, start_sec: float, tag: str) -> str:
    # Strip leading bg_1172470_, fg_1172470_, or clip_1172470_ for cleaner names
    short_id = session.session_id
    for prefix in (f"bg_{APEX_APP_ID}_", f"fg_{APEX_APP_ID}_", f"clip_{APEX_APP_ID}_"):
        if short_id.startswith(prefix):
            short_id = short_id[len(prefix):]
    short_id = re.sub(r"[^A-Za-z0-9_\-]", "_", short_id) or "session"
    # Count from the real start of the recording, so the name stays the same after Steam deletes old chunks.
    idx = session.chunk_index_for_time(start_sec)
    start_sec += (session.video_chunks[idx][0] - 1) * session.seg_duration - session.chunk_start_sec(idx)
    return f"apex_{short_id}_{_fmt_ts(max(0.0, start_sec))}_{tag}.mp4"


def _is_spectated(session: SteamSession, t_sec: float) -> bool:
    """True if the player was watching a teammate at this time (unreadable video counts as the player's own)."""
    strip = grab_region(session, t_sec, SPECTATE_STRIP_NORM)
    return strip is not None and is_spectating(strip)


def _shows_the_same(older: Path, known: list[tuple[float, str]], marks: list[tuple[float, str]], length: float) -> bool:
    """Can a new clip be written over this older one, which begins at the same second? known: what happens in the older one."""
    if not known:  # nobody can tell, but if it is as long too, it is the same piece of video
        return abs(probe_mp4_duration_fast(older) - length) < 1.0
    return len(known) == len(marks) and all(abs(a - b) <= 0.5 for (a, _), (b, _) in zip(sorted(known), sorted(marks)))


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
    on_clip_lost: Callable[[ClipWindow], None] | None = None,
    on_checkpoint: Callable[[int, list[tuple[ClipWindow, Path | None]]], None] | None = None,
    older_marks: Callable[[Path], list[tuple[float, str]]] | None = None,
) -> list[tuple[ClipWindow, Path | None]] | None:
    """Scan video_chunks[start_chunk_index:] and save a clip of every fight. Returns None if it was interrupted.

    After every block, on_checkpoint gets the last chunk that never needs scanning again and the block's results.
    older_marks tells what happens in a clip that is there already, as in ClipWindow.marks.
    Raises SessionDeletedError if Steam deletes the whole recording in the meantime.
    """
    t0 = time.perf_counter()
    events: list[Event] = []  # raw hits of fights that are not finished yet
    raw_hits = 0
    results: list[tuple[ClipWindow, Path | None]] = []
    lost = 0
    chunks_to_scan = max(1, len(session.video_chunks) - start_chunk_index)
    scan_dur_sec = max(0.1, session.duration_sec - session.chunk_start_sec(start_chunk_index))
    expected_frames = max(1.0, float(chunks_to_scan) if speed_mode == "turbo" else scan_dur_sec * fps)
    next_progress_pct = 15.0
    last_abort_check = time.monotonic()
    last_ui_progress = 0.0
    stop_ev = stop_event if stop_event is not None else threading.Event()

    merge = partial(
        merge_events,
        duration_sec=session.duration_sec,
        merge_gap=merge_gap,
        pre_sec=pre_sec,
        post_sec=post_sec,
    )
    fight_gap = max(merge_gap, pre_sec + post_sec)
    total_chunks = len(session.video_chunks)
    first_num = session.video_chunks[start_chunk_index][0]
    done_through = first_num - 1

    def interrupted() -> bool:
        return (should_abort is not None and should_abort()) or stop_ev.is_set()

    logger.info(
        "Scan started: %s, chunks %d to %d (%s)",
        session.session_id,
        first_num,
        session.last_chunk_num,
        speed_mode,
    )
    for block_start in range(start_chunk_index, total_chunks, _BLOCK_CHUNKS):
        block_end = min(total_chunks, block_start + _BLOCK_CHUNKS)
        frames_processed = expected_frames * (block_start - start_chunk_index) / chunks_to_scan
        detector._prev_gray_by_stream.clear()
        gen = iter_cropped_frames(
            session,
            APEX_FEED_ROI_NORM,
            fps=fps,
            start_index=block_start,
            end_index=block_end,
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
                    on_progress(scan_dur_sec * (pct / 100.0), max(1.0, scan_dur_sec), raw_hits)
                if pct >= next_progress_pct and session.duration_sec >= 120.0:
                    print(
                        f"  [{session.session_id}] {pct:.0f}% | ocr={detector.frames_ocr} | raw_hits={raw_hits}",
                        flush=True,
                    )
                    next_progress_pct += 15.0
                hits = detector.detect_frame(t_sec, crop, tag=session.session_id, stream_id=stream_id)
                raw_hits += len(hits)
                events.extend(hits)
        finally:
            gen.close()

        if interrupted():
            return None
        if session.is_deleted:
            raise SessionDeletedError

        windows = merge(events)
        through = session.video_chunks[block_end - 1][0]
        more_to_come = block_end < total_chunks or session.is_growing
        if more_to_come and windows and windows[-1].events[-1].time_sec + fight_gap >= session.chunk_start_sec(block_end):
            # This fight may still go on, so leave all of it to the next block (or the next scan).
            first_sec = windows.pop().events[0].time_sec
            events = [ev for ev in events if ev.time_sec >= first_sec]
            resume_idx = max(start_chunk_index, session.chunk_index_for_time(first_sec) - 1)
            through = session.video_chunks[resume_idx][0] - 1
        else:
            events = []

        own_windows: list[ClipWindow] = []
        for win in windows:
            own_events: list[Event] = []
            for ev in win.events:
                if interrupted():  # every check takes about half a second
                    return None
                if not _is_spectated(session, ev.time_sec):
                    own_events.append(ev)
            own_windows += merge(own_events) if len(own_events) < len(win.events) else [win]

        block_results: list[tuple[ClipWindow, Path | None]] = []
        for win in own_windows:
            while pause_event is not None and pause_event.is_set():
                if interrupted():
                    return None
                time.sleep(0.15)
            if interrupted():
                return None
            ev_desc = ", ".join(f"{e.kind}@{e.time_sec:.1f}s" for e in win.events)
            if dry_run:
                print(f"  [dry-run] {win.start_sec:.1f}s..{win.end_sec:.1f}s ({win.end_sec - win.start_sec:.1f}s): {ev_desc}")
                block_results.append((win, None))
                continue

            session_dir = output_dir / session_output_folder_name(session)
            if session_dir.exists() and is_reparse_point(session_dir):
                raise OSError(f"Refusing to export into a symlink or junction folder: {session_dir}")
            # Below 0 when Steam deleted the first seconds before the fight (or the recording starts with it).
            wanted_start = win.events[0].time_sec - pre_sec
            out_path = session_dir / _clip_filename(session, wanted_start, win.summary_tag())
            if not session.video_chunks[session.chunk_index_for_time(win.events[-1].time_sec)][1].exists():
                lost += 1
                print(f"  lost {out_path.name}: Steam already deleted this part of the recording | {ev_desc}", flush=True)
                logger.info("Lost %s: Steam already deleted this part of the recording", out_path.name)
                if on_clip_lost is not None:
                    on_clip_lost(win)
                continue
            too_late = wanted_start < 0 < session.deleted_head_sec
            first = session.chunk_index_for_time(win.start_sec)
            if older_marks is not None and not too_late:
                # The same number of knocks does not mean the same knocks. A clip that shows other ones is not overwritten.
                marks = replace(win, start_sec=session.chunk_start_sec(first)).marks
                last = session.chunk_index_for_time(win.end_sec, ceil_end=True)
                length = session.chunk_start_sec(last + 1) - session.chunk_start_sec(first)
                out_path = next(p for p in clip_names(out_path) if not p.exists() or _shows_the_same(p, older_marks(p), marks, length))
            # An older file with this name is kept if Steam has deleted the first seconds since then.
            existed = out_path.exists()
            there = next((i for i in range(first, total_chunks) if existed or session.video_chunks[i][1].exists()), first)
            if too_late and existed:
                exported: Path | None = out_path
                file_start = max(-session.deleted_head_sec, wanted_start // session.seg_duration * session.seg_duration)
            else:
                exported = export_clip(session, win.start_sec, win.end_sec, out_path, cancel_event=stop_event)
                file_start = session.chunk_start_sec(there)
            if exported is None:
                return None
            win = replace(win, start_sec=file_start, cut=not existed and (too_late or there > first), kept=too_late and existed)
            size_mb = exported.stat().st_size / (1024 * 1024)
            print(
                f"  saved {session_dir.name}/{exported.name} ({win.end_sec - win.start_sec:.1f}s, {size_mb:.1f} MB) | {ev_desc}"
            )
            if on_clip_saved is not None:
                on_clip_saved(win, exported)
            block_results.append((win, exported))

        results += block_results
        if on_checkpoint is not None and through > done_through:
            on_checkpoint(through, block_results)
            done_through = through

    if on_progress is not None:
        on_progress(scan_dur_sec, max(1.0, scan_dur_sec), raw_hits)
    dt = time.perf_counter() - t0
    print(
        f"[{session.session_id}] {session.duration_sec / 60:.1f} min ({speed_mode}, {len(session.video_chunks)} chunks) "
        f"scanned in {dt:.1f}s (frames={detector.frames_seen}, ocr={detector.frames_ocr}, "
        f"tpl_skip={detector.frames_template_skipped}, static_skip={detector.frames_static_skipped}) "
        f"-> {len(results)} clip(s)",
        flush=True,
    )
    logger.info(
        "Scan finished: %s, %d chunks, %d events, %d clips, %d lost clips, %.0f s",
        session.session_id,
        total_chunks - start_chunk_index,
        sum(len(win.events) for win, _ in results),
        len(results),
        lost,
        dt,
    )
    return results


def scan_and_record(
    session: SteamSession,
    cache: SessionCache,
    output_dir: Path,
    detector: ApexDetector,
    *,
    force: bool = False,
    record: bool = True,
    speed_mode: str,
    **options,
) -> list[tuple[ClipWindow, Path | None]] | None:
    """Scan the part of a session that is not scanned yet (everything with force) and record each finished block."""
    # Stopping a forced re-scan half-way must not make a finished session look unscanned: record it once at the end.
    at_end = force and cache.get(session.session_id) is not None
    done_through: int | None = None

    def save(through: int, results: list[tuple[ClipWindow, Path | None]]) -> None:
        cache.record(
            session,
            speed_mode=speed_mode,
            windows=[w for w, _ in results],
            clip_paths=[p for _, p in results],
            through_chunk_num=through,
        )

    def on_checkpoint(through: int, results: list[tuple[ClipWindow, Path | None]]) -> None:
        nonlocal done_through
        done_through = through
        if not at_end:
            save(through, results)

    res = scan_session(
        session,
        output_dir,
        detector,
        start_chunk_index=0 if force else cache.resume_index(session),
        speed_mode=speed_mode,
        on_checkpoint=on_checkpoint if record else None,
        older_marks=lambda path: cache.clip_events.get(f"{path.parent.name}/{path.name}", []),
        **options,
    )
    if at_end and res is not None and done_through is not None:
        cache.remove(session.session_id)  # everything was scanned again, so do not add to the old entry
        save(done_through, res)
    return res


def _scan_options(args: argparse.Namespace, cfg: AppConfig) -> dict:
    return {
        "fps": _clamp_float(args.fps, cfg.fps, 0.25, 10.0),
        "pre_sec": _clamp_float(args.pre, cfg.pre_sec, 1.0, 300.0),
        "post_sec": _clamp_float(args.post, cfg.post_sec, 1.0, 120.0),
        "merge_gap": _clamp_float(args.merge_gap, cfg.merge_gap, 1.0, 300.0),
        "speed_mode": args.speed,
        "decode_device": args.device,
        "workers": _clamp_int(args.workers, cfg.decode_workers, 0, 8),
        "allow_hardware_probe": cfg.allow_hardware_detection,
    }


def _run_scan(args: argparse.Namespace) -> int:
    cfg = load_config()
    options = _scan_options(args, cfg)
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
    failed = 0
    detector = ApexDetector(
        debug_dir=Path(args.debug_dir) if args.debug_dir else None,
        allow_hardware_probe=cfg.allow_hardware_detection,
    )
    for sess in sessions:
        st = cache.status(sess)
        if not args.force and not args.dry_run and st == "cached":
            print(f"[{sess.session_id}] already cached (up to chunk {cache.last_chunk(sess.session_id)}); skipping.")
            continue

        try:
            res = scan_and_record(
                sess,
                cache,
                output_dir,
                detector,
                force=args.force or args.dry_run,
                record=not args.dry_run and not args.target,
                dry_run=args.dry_run,
                **options,
            )
        except Exception as exc:
            print(f"[{sess.session_id}] failed: {exc}", flush=True)
            failed += 1
            continue
        if res is not None:
            total_clips += len(res)

    print(f"Done. Total clips: {total_clips}" + (f" ({failed} recording(s) failed)" if failed else ""))
    return 1 if failed else 0


def _run_watch(args: argparse.Namespace) -> int:
    cfg = load_config()
    options = _scan_options(args, cfg)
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
    failed: dict[str, tuple[int, float]] = {}  # session_id -> (failures in a row, time of the next try)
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
                    if cache.status(sess) != "cached" and time.monotonic() >= failed.get(sess.session_id, (0, 0.0))[1]
                ]
                if pending and not should_abort():
                    detector = ApexDetector(
                        debug_dir=Path(args.debug_dir) if args.debug_dir else None,
                        allow_hardware_probe=cfg.allow_hardware_detection,
                    )
                    for sess in pending:
                        try:
                            res = scan_and_record(
                                sess,
                                cache,
                                output_dir,
                                detector,
                                should_abort=should_abort,
                                **options,
                            )
                        except Exception as exc:
                            tries = failed.get(sess.session_id, (0, 0.0))[0] + 1
                            wait_min = min(30, 2 ** (tries - 1))
                            failed[sess.session_id] = (tries, time.monotonic() + 60 * wait_min)
                            print(f"[{sess.session_id}] failed: {exc}. Next try in {wait_min} min.", flush=True)
                            continue
                        if res is None:
                            break
                        failed.pop(sess.session_id, None)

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
