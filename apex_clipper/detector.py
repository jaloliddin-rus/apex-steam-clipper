from __future__ import annotations

from dataclasses import dataclass, replace
from difflib import SequenceMatcher
import os
from pathlib import Path
import re
import threading
from typing import Any

import numpy as np

from apex_clipper.config import asset_path

_OCR_INIT_LOCK = threading.Lock()
_CV2_MOD: Any = None


def _get_cv2() -> Any:
    """Lazily import OpenCV so Windows N/KN editions never crash before the GUI starts."""
    global _CV2_MOD
    if _CV2_MOD is not None:
        return _CV2_MOD
    try:
        import cv2 as _cv2

        _CV2_MOD = _cv2
        return _CV2_MOD
    except (ImportError, OSError) as exc:
        raise RuntimeError(
            "OpenCV failed to load (on Windows 10/11 N or KN editions, install Microsoft's optional "
            "Media Feature Pack in Windows Settings -> Apps -> Optional features, then restart Apex Clipper)."
        ) from exc

# Empirically calibrated on 1920x1080 Apex Legends Steam recordings (Ranked, Wildcard, Mixtape/Control):
# Covers personal center-bottom KNOCKED DOWN / RE-KNOCKED / ELIMINATED / SQUAD WIPE / KILLED banners
# while excluding LOW AMMO (y~0.57), Knockdown Shield (y~0.82), upper death banners, and top-right killfeed.
# Wide enough for the start of a long "ASSIST, KNOCKED DOWN [CLAN] NAME +100" banner.
APEX_FEED_ROI_NORM: tuple[float, float, float, float] = (0.29, 0.645, 0.71, 0.800)
_REF_W, _REF_H = 806, 168
# While you spectate, Apex draws a solid black key-hint bar along the bottom of the screen and, on top of its
# centre, a plate with the watched player's name.
SPECTATE_STRIP_NORM: tuple[float, float, float, float] = (0.0, 0.89, 1.0, 1.0)

_REJECT_RE = re.compile(
    r"SH[I1]ELD|PLAY[I1]NG\s*W[I1]TH\s*SQUAD|YOU\s*WERE|LOW\s*AMM|LOW\s*HEALTH"
    r"|SQUAD\s*EL[I1]M[I1]NAT|EL[I1]M[I1]NAT(?:ED|E[I1D0O])\s+BY|K[I1]LL(?:ED|EO|E0)\s+BY"
    r"|KN[O0]CK(?:ED|E0|EO|E[I1])\s*D[O0]WN\s+BY|SPECTAT[I1]NG|K[I1]LLCAM",
    re.IGNORECASE,
)
# "ASSIST, KNOCKED DOWN" / "ASSIST, ELIMINATION", also when the first letters were lost while the banner fades in.
_ASSIST_RE = re.compile(
    r"(?:ASS[I1]S[TI1](?!S).*?|(?<![A-Z])(?:S?S?[I1])?ST\W*)"
    r"(?=(?:RE\W*)?KN[O0]C|EL[I1]M[I1]N|K[I1]LL(?:ED|EO|E0))",
    re.IGNORECASE,
)
_SQUAD_WIPE_RE = re.compile(
    r"SQUAD\s*W[I1]PE",
    re.IGNORECASE,
)
_KNOCK_RE = re.compile(
    r"RE[\s\-]*KN[O0]CKED|KN[O0]CK(?:ED|E0|EO|E[I1])[\sI1]*D[O0]WN",
    re.IGNORECASE,
)
_ELIM_RE = re.compile(
    r"EL[I1]M[I1]NAT(?:ED|E[I1D0O])|(?:^|\b)K[I1]LL(?:ED|EO|E0)|RAT[I1]N[GC0O][S5]\s*K[I1]LL(?:ED|EO|E0)",
    re.IGNORECASE,
)
_KEYWORD_STRIP_RE = re.compile(
    r"SQUAD\s*W[I1]PE|RE[\s\-]*KN[O0]CKED|KN[O0]CK(?:ED|E0|EO|E[I1])[\sI1]*D[O0]WN"
    r"|EL[I1]M[I1]NAT(?:ED|E[I1D0O]|[I1][O0]N)|RAT[I1]N[GC0O][S5]\s*K[I1]LL(?:ED|EO|E0)|K[I1]LL(?:ED|EO|E0)",
    re.IGNORECASE,
)
# Group names are the file names of the matching banner templates.
_KEYWORD_TEMPLATE_RE = re.compile(
    r"(?P<squad_wipe>SQUAD\s*W[I1]PE)|(?P<re_knocked>RE[\s\-]*KN[O0]C)|(?P<knocked_down>KN[O0]C)"
    r"|(?P<eliminated>EL[I1]M[I1]N)|(?P<killed>K[I1]LL)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Event:
    time_sec: float
    kind: str  # "knock" | "elimination" | "squad_wipe" | "assist"
    text: str
    score: float
    x: int = -1  # left edge of the banner keyword in the normalized crop, -1 = unknown


@dataclass(frozen=True)
class ClipWindow:
    start_sec: float  # once the clip is saved: where its file really starts
    end_sec: float
    events: list[Event]
    cut: bool = False  # Steam had already deleted the first seconds of this clip
    kept: bool = False  # the older file with this name was left as it is

    @property
    def marks(self) -> list[tuple[float, str]]:
        """(seconds into the clip, kind) of every event that is in it."""
        return [(round(ev.time_sec - self.start_sec, 1), ev.kind) for ev in self.events if ev.time_sec >= self.start_sec]

    def summary_tag(self) -> str:
        counts = {"knock": 0, "elimination": 0, "squad_wipe": 0, "assist": 0}
        for ev in self.events:
            counts[ev.kind] = counts.get(ev.kind, 0) + 1
        parts: list[str] = []
        if counts["squad_wipe"]:
            parts.append(f"{counts['squad_wipe']}wipe" if counts["squad_wipe"] > 1 else "wipe")
        if counts["knock"]:
            parts.append(f"{counts['knock']}knocks" if counts["knock"] > 1 else "knock")
        if counts["elimination"]:
            parts.append(f"{counts['elimination']}elims" if counts["elimination"] > 1 else "elim")
        if counts["assist"]:
            parts.append(f"{counts['assist']}assists" if counts["assist"] > 1 else "assist")
        return "_".join(parts) or "highlight"


def classify_banner_text(text: str) -> str | None:
    """Classify a single OCR text line from the personal center-bottom feed."""
    if not text or _REJECT_RE.search(text):
        return None
    if _ASSIST_RE.search(text):
        return "assist"
    if _SQUAD_WIPE_RE.search(text):
        return "squad_wipe"
    if _KNOCK_RE.search(text):
        return "knock"
    if _ELIM_RE.search(text):
        return "elimination"
    return None


def is_spectating(strip_bgr: np.ndarray) -> bool:
    """Return True if SPECTATE_STRIP_NORM of a full frame shows the spectate screen's black bar and name plate."""
    h, w = strip_bgr.shape[:2]
    if float((strip_bgr[int(h * 0.55) :].max(axis=2) < 16).mean()) < 0.6:
        return False
    # Inventory, map, champion and death screens have the same bar, so also look for the plate's top edge:
    # a full line in one strong team colour (real frames: plate >= 157, other screens with the bar <= 55)
    half = int(h * 0.9)
    plate = strip_bgr[: int(h * 0.25), w // 2 - half : w // 2 + half].astype(np.float32)
    one_color = plate.std(axis=1).max(axis=1) < 20
    return bool((one_color & (np.ptp(plate.mean(axis=1), axis=1) > 100)).any())


class ApexDetector:
    """Fast multi-stage detector: static skip + OpenCV word template match + RapidOCR verification."""

    def __init__(
        self,
        min_score: float = 0.55,
        template_threshold: float = 0.50,
        debug_dir: Path | None = None,
        *,
        allow_hardware_probe: bool = False,
    ) -> None:
        self._ocr_threads = 2
        if allow_hardware_probe:
            self._ocr_threads = min(4, max(1, (os.cpu_count() or 4) // 2))
        self.min_score = min_score
        self.template_threshold = template_threshold
        self.debug_dir = Path(debug_dir) if debug_dir else None
        if self.debug_dir:
            self.debug_dir.mkdir(parents=True, exist_ok=True)
        # Lazy-initialized on first template-matched frame (or via ensure_ocr())
        self._ocr: Any = None
        self._templates = self._load_templates()
        self.frames_seen = 0
        self.frames_ocr = 0
        self.frames_static_skipped = 0
        self.frames_template_skipped = 0
        self._prev_gray_by_stream: dict[int, np.ndarray] = {}

    def ensure_ocr(self) -> Any:
        """Lazily create a thread-capped RapidOCR instance without angle classification or crop upscaling."""
        if self._ocr is not None:
            return self._ocr
        with _OCR_INIT_LOCK:
            if self._ocr is not None:
                return self._ocr
            _get_cv2()
            from rapidocr_onnxruntime import RapidOCR

            try:
                import onnxruntime as ort

                ort.disable_telemetry_events()
            except Exception:
                ort = None

            rapid_utils = None
            orig_sess_opts = None
            if ort is not None:
                try:
                    import rapidocr_onnxruntime.utils as rapid_utils  # type: ignore[import-not-found]

                    orig_sess_opts = getattr(rapid_utils, "SessionOptions", None)
                    if orig_sess_opts is not None:
                        def _capped_session_options():
                            opt = orig_sess_opts()
                            opt.intra_op_num_threads = self._ocr_threads
                            opt.inter_op_num_threads = 1
                            return opt

                        rapid_utils.SessionOptions = _capped_session_options
                except Exception:
                    rapid_utils = None
                    orig_sess_opts = None

            try:
                # RapidOCR 1.2.3 reads use_angle_cls (not use_cls) and defaults to det_limit_type='min',
                # which upscales small HUD crops 2x-6.6x to 2688x736. det_model_path=None avoids a KeyError in 1.2.3.
                try:
                    self._ocr = RapidOCR(
                        use_angle_cls=False,
                        det_limit_type="max",
                        det_limit_side_len=736,
                        det_model_path=None,
                    )
                except (TypeError, KeyError):
                    self._ocr = RapidOCR(use_cls=False, intra_op_num_threads=self._ocr_threads)
            finally:
                if rapid_utils is not None and orig_sess_opts is not None:
                    rapid_utils.SessionOptions = orig_sess_opts
            return self._ocr

    @staticmethod
    def _load_templates() -> dict[str, np.ndarray]:
        tpl_dir = asset_path("templates")
        if not tpl_dir.is_dir():
            return {}
        cv2 = _get_cv2()
        tpls: dict[str, np.ndarray] = {}
        for p in sorted(tpl_dir.glob("*.png")):
            try:
                raw = np.fromfile(str(p), dtype=np.uint8)
                img = cv2.imdecode(raw, cv2.IMREAD_GRAYSCALE) if raw.size else None
            except OSError:
                img = None
            if img is not None:
                tpls[p.stem] = img
        return tpls

    @staticmethod
    def _normalize_crop(frame_bgr: np.ndarray) -> np.ndarray:
        """Normalize ROI crop height to _REF_H (168px) once for consistent template matching and OCR."""
        h, w = frame_bgr.shape[:2]
        if h == _REF_H:
            return frame_bgr
        cv2 = _get_cv2()
        scale = _REF_H / float(max(1, h))
        new_w = max(1, int(round(w * scale)))
        interp = cv2.INTER_CUBIC if scale > 1.0 else cv2.INTER_AREA
        return cv2.resize(frame_bgr, (new_w, _REF_H), interpolation=interp)

    @staticmethod
    def _white_emphasis_map(frame_bgr: np.ndarray) -> np.ndarray:
        b = frame_bgr[:, :, 0].astype(np.int16)
        g = frame_bgr[:, :, 1].astype(np.int16)
        r = frame_bgr[:, :, 2].astype(np.int16)
        mn = np.minimum(np.minimum(b, g), r)
        mx = np.maximum(np.maximum(b, g), r)
        return np.clip(mn - (mx - mn) * 1.5, 0, 255).astype(np.uint8)

    def _matches_banner_template(self, frame_bgr: np.ndarray) -> bool:
        """~1.5ms OpenCV template gate against real Apex banner keywords (eliminates lobby/menu OCR)."""
        cv2 = _get_cv2()
        norm = self._normalize_crop(frame_bgr)
        wmap = self._white_emphasis_map(norm)
        # Quick bailout if very few bright white pixels exist (relaxed for HDR safety)
        if int((wmap > 110).sum()) < 80:
            return False
        mh, mw = wmap.shape[:2]
        for tpl in self._templates.values():
            if tpl.shape[0] > mh or tpl.shape[1] > mw:
                continue
            res = cv2.matchTemplate(wmap, tpl, cv2.TM_CCOEFF_NORMED)
            if float(res.max()) >= self.template_threshold:
                return True
        return False

    def _keyword_x(self, norm: np.ndarray, text: str) -> int:
        """Left edge of the banner keyword named in text. The banner is centred, so this moves only with the name."""
        m = _KEYWORD_TEMPLATE_RE.search(text)
        tpl = self._templates.get(m.lastgroup) if m else None
        if tpl is None:
            return -1
        cv2 = _get_cv2()
        res = cv2.matchTemplate(self._white_emphasis_map(norm), tpl, cv2.TM_CCOEFF_NORMED)
        _, best, _, loc = cv2.minMaxLoc(res)
        # The text is already read here, so a weaker match is enough (real frames: right place >= 0.45, wrong <= 0.39)
        return int(loc[0]) if best >= 0.42 else -1

    @staticmethod
    def _has_text_candidate(frame_bgr: np.ndarray) -> bool:
        """Fast (<0.5ms) Stage-1 gate: looks for >=5 aligned uppercase-letter-sized white glyphs."""
        cv2 = _get_cv2()
        h, w = frame_bgr.shape[:2]
        scale = h / 168.0
        b = frame_bgr[:, :, 0]
        g = frame_bgr[:, :, 1]
        r = frame_bgr[:, :, 2]
        mn = np.minimum(np.minimum(b, g), r)
        mx = np.maximum(np.maximum(b, g), r)
        # Pure bright-white text pixels (works across SDR, colorblind, and HDR)
        mask = ((mn > 185) & ((mx - mn) < 48)).astype(np.uint8)
        if int(mask.sum()) < int(120 * scale * scale):
            return False

        num_labels, _, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
        if num_labels < 6:
            return False

        min_h, max_h = max(7, int(9 * scale)), int(28 * scale)
        min_w, max_w = max(2, int(2 * scale)), int(32 * scale)
        min_area, max_area = max(10, int(14 * scale * scale)), int(420 * scale * scale)

        # Collect y-centers of glyph-sized bright white blobs
        ys = []
        for i in range(1, num_labels):
            cw = int(stats[i, cv2.CC_STAT_WIDTH])
            ch = int(stats[i, cv2.CC_STAT_HEIGHT])
            area = int(stats[i, cv2.CC_STAT_AREA])
            if min_h <= ch <= max_h and min_w <= cw <= max_w and min_area <= area <= max_area:
                cy = int(stats[i, cv2.CC_STAT_TOP]) + ch // 2
                ys.append(cy)

        if len(ys) < 5:
            return False
        ys.sort()
        band = max(10, int(18 * scale))
        left = 0
        for right, yv in enumerate(ys):
            while yv - ys[left] > band:
                left += 1
            if right - left + 1 >= 5:
                return True
        return False

    @staticmethod
    def _merge_ocr_lines(res: list, min_score: float) -> list[tuple[str, float]]:
        """Group OCR boxes on the same horizontal band left-to-right before regex classification."""
        items: list[tuple[float, float, float, str, float]] = []
        for box, txt, raw_score in res:
            score = float(raw_score)
            if score < min_score or not txt or not str(txt).strip():
                continue
            xs = [float(pt[0]) for pt in box]
            ys = [float(pt[1]) for pt in box]
            x_min = min(xs)
            y_min, y_max = min(ys), max(ys)
            y_center = 0.5 * (y_min + y_max)
            box_h = max(1.0, y_max - y_min)
            items.append((y_center, x_min, box_h, str(txt).strip(), score))

        items.sort(key=lambda t: t[0])
        lines: list[list[tuple[float, float, float, str, float]]] = []
        for item in items:
            y_c, _x, bh, _txt, _sc = item
            placed = False
            for grp in lines:
                line_y = sum(g[0] for g in grp) / len(grp)
                line_h = sum(g[2] for g in grp) / len(grp)
                if abs(y_c - line_y) <= max(14.0, 0.7 * line_h):
                    grp.append(item)
                    placed = True
                    break
            if not placed:
                lines.append([item])

        merged: list[tuple[str, float]] = []
        for grp in lines:
            grp.sort(key=lambda g: g[1])
            text = " ".join(g[3] for g in grp)
            score = sum(g[4] for g in grp) / len(grp)
            merged.append((text, score))
        return merged

    def detect_frame(
        self,
        time_sec: float,
        frame_bgr: np.ndarray,
        tag: str = "",
        stream_id: int = 0,
    ) -> list[Event]:
        cv2 = _get_cv2()
        self.frames_seen += 1
        # Localized static-frame skip (preserves small banners appearing during stationary gameplay)
        gray_small = cv2.resize(
            cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY),
            (154, 42),
            interpolation=cv2.INTER_AREA,
        )
        prev = self._prev_gray_by_stream.get(stream_id)
        if prev is not None and prev.shape == gray_small.shape:
            if int(np.count_nonzero(cv2.absdiff(gray_small, prev) > 22)) < 18:
                self.frames_static_skipped += 1
                return []
        self._prev_gray_by_stream[stream_id] = gray_small

        norm = self._normalize_crop(frame_bgr)
        if self._templates:
            if not self._matches_banner_template(norm):
                self.frames_template_skipped += 1
                return []
        elif not self._has_text_candidate(norm):
            return []

        self.frames_ocr += 1
        ocr = self.ensure_ocr()
        res, _ = ocr(norm)
        if not res:
            return []

        events: list[Event] = []
        for line_txt, score in self._merge_ocr_lines(res, self.min_score):
            kind = classify_banner_text(line_txt)
            if kind is not None:
                x = self._keyword_x(norm, line_txt)
                events.append(Event(time_sec=time_sec, kind=kind, text=line_txt, score=score, x=x))

        if events and self.debug_dir is not None:
            safe_tag = re.sub(r"[^A-Za-z0-9_\-]", "_", tag or "session")
            out_img = self.debug_dir / f"{safe_tag}_t{time_sec:07.1f}_{events[0].kind}.png"
            if not out_img.exists():
                ok, enc = cv2.imencode(".png", frame_bgr)
                if ok:
                    try:
                        out_img.write_bytes(enc.tobytes())
                    except OSError:
                        pass

        return events


def _extract_victim(ev: Event) -> str:
    victim = _KEYWORD_STRIP_RE.sub("", _ASSIST_RE.sub("", ev.text.upper()))
    # Strip trailing XP/points noise (+150, 150公, +150个, +1OO) before comparing victim names
    victim = re.sub(r"(?:\+\s*[\dIO]{2,4}|\s\d{2,4}).*$", "", victim)
    return re.sub(r"[^A-Z0-9]", "", victim)[:16]


def _same_victim(a: str, b: str) -> bool:
    if not a or not b or a == b:
        return True
    if a in b or b in a:
        return True
    return SequenceMatcher(None, a, b).ratio() >= 0.55


def _same_banner(entry: list, ev: Event, victim: str) -> bool:
    kind, entry_victim, _last_t, entry_x, _idx = entry
    both_x = ev.x >= 0 and entry_x >= 0
    if both_x and abs(ev.x - entry_x) <= 3:
        # "ASSIST," can be lost in one frame, but KNOCKED DOWN stays at the same place
        return kind == ev.kind or {kind, ev.kind} == {"knock", "assist"}
    if kind != ev.kind or (both_x and not (entry_victim and victim)):
        return False
    return _same_victim(entry_victim, victim)


def merge_events(
    events: list[Event],
    duration_sec: float,
    merge_gap: float = 25.0,
    pre_sec: float = 15.0,
    post_sec: float = 8.0,
    dedupe_sec: float = 4.0,
) -> list[ClipWindow]:
    """Deduplicate multi-frame banner hits and merge nearby or overlapping highlights into clip windows."""
    if not events:
        return []

    ordered = sorted(events, key=lambda e: e.time_sec)

    # Collapse consecutive frames of the same banner (same place or fuzzy victim) while preserving rapid multi-knocks
    deduped: list[Event] = []
    active_banners: list[list] = []  # [kind, victim, last_seen_t, x, index in deduped]
    for ev in ordered:
        v = _extract_victim(ev)
        matched = False
        for entry in active_banners:
            if (ev.time_sec - entry[2]) <= dedupe_sec and _same_banner(entry, ev, v):
                entry[2] = ev.time_sec
                if ev.x >= 0:
                    entry[3] = ev.x
                if ev.kind == "assist" and entry[0] == "knock":
                    entry[0] = "assist"
                    deduped[entry[4]] = replace(deduped[entry[4]], kind="assist")
                if len(v) > len(entry[1]):
                    entry[1] = v
                matched = True
                break
        if matched:
            continue
        deduped.append(ev)
        active_banners.append([ev.kind, v, ev.time_sec, ev.x, len(deduped) - 1])

    # Merge if events are within merge_gap OR their padded clip windows would touch/overlap
    effective_gap = max(merge_gap, pre_sec + post_sec)
    groups: list[list[Event]] = [[deduped[0]]]
    for ev in deduped[1:]:
        if ev.time_sec - groups[-1][-1].time_sec <= effective_gap:
            groups[-1].append(ev)
        else:
            groups.append([ev])

    windows: list[ClipWindow] = []
    for grp in groups:
        start = max(0.0, grp[0].time_sec - pre_sec)
        end = min(duration_sec, grp[-1].time_sec + post_sec)
        windows.append(ClipWindow(start_sec=start, end_sec=end, events=grp))
    return windows
