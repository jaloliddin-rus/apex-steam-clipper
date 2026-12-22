from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
import ctypes
from ctypes import wintypes
import logging
import os
from pathlib import Path
import re
import sys
import tempfile

from apex_clipper.config import config_path, is_reparse_point, is_unc_or_device_path
from apex_clipper.hardware import HardwareProfile

logger = logging.getLogger("apex_clipper")

_MAX_VDF_BYTES = 32 * 1024 * 1024
_MAX_VDF_DEPTH = 64
_MAX_BACKUPS_PER_ACCOUNT = 10
_KERNEL32 = None

APEX_APP_ID = "1172470"
STEAM_ID64_BASE = 76561197960265728

# Mode values verified in SteamUI.dll (EGRMode) and steamui JS bundle
MODE_OFF = 0
MODE_BACKGROUND = 1
MODE_MANUAL = 2

MODE_LABELS: dict[int, str] = {
    MODE_OFF: "Off (Do not record)",
    MODE_BACKGROUND: "Record in Background (Required for Auto-Watch)",
    MODE_MANUAL: "Record Manually",
}

QUALITY_PRESETS: tuple[tuple[str, str], ...] = (
    ("preset_low", "Low (Smaller files)"),
    ("preset_medium", "Medium (Balanced)"),
    ("preset_default", "High (Steam Default)"),
    ("preset_ultra", "Ultra (Largest files)"),
)
VALID_QUALITY_KEYS = frozenset(k for k, _ in QUALITY_PRESETS)

VIDEO_MAX_HEIGHTS: tuple[tuple[int, str], ...] = (
    (0, "Auto (Native game resolution)"),
    (480, "480p"),
    (720, "720p"),
    (1080, "1080p"),
    (1200, "1200p"),
    (1440, "1440p"),
    (2160, "2160p (4K)"),
)
VALID_HEIGHTS = frozenset(h for h, _ in VIDEO_MAX_HEIGHTS)

# Video kbps for each preset as (minimum height, kbps), read from Steam's own UI script.
_STEAM_VIDEO_KBPS: dict[str, tuple[tuple[int, int], ...]] = {
    "preset_low": ((2160, 19000), (1440, 11000), (1080, 6000), (0, 3750)),
    "preset_medium": ((2160, 28500), (1440, 16500), (1080, 9000), (0, 5600)),
    "preset_default": ((2160, 38000), (1440, 22000), (1080, 12000), (0, 7500)),
    "preset_ultra": ((2160, 50000), (1440, 32000), (1080, 24000), (0, 12000)),
}
_AUDIO_GB_PER_HOUR = 0.1

MAX_FPS_OPTIONS: tuple[int, ...] = (30, 60)

# Audio source enum verified in SteamUI.dll (EGRAudio)
AUDIO_GAME_ONLY = 0
AUDIO_ALL_SYSTEM = 1
AUDIO_SELECT_APPS = 2

AUDIO_OPTIONS: tuple[tuple[int, str], ...] = (
    (AUDIO_GAME_ONLY, "Game audio only (Steam Default)"),
    (AUDIO_ALL_SYSTEM, "All system audio (Game + Discord/apps)"),
    (AUDIO_SELECT_APPS, "Game + selected programs (configured in Steam)"),
)

# Export clip codec enum verified in SteamUI.dll (EExportCodec)
EXPORT_CODEC_DEFAULT = 0
EXPORT_CODEC_H264 = 1
EXPORT_CODEC_H265 = 2

EXPORT_CODEC_OPTIONS: tuple[tuple[int, str], ...] = (
    (EXPORT_CODEC_DEFAULT, "Default (Match recording)"),
    (EXPORT_CODEC_H264, "H.264 (Widest compatibility)"),
    (EXPORT_CODEC_H265, "H.265 / HEVC (Smaller files)"),
)

# Key in localconfig.vdf -> field of SteamGameRecordingSettings, for all settings that the player can change in the app
_FIELD_OF_KEY: dict[str, str] = {
    "BackgroundRecordMode": "mode",
    "BackgroundMaxKeep": "background_minutes",
    "VideoBitRate": "video_bitrate",
    "VideoMaxHeight": "video_max_height",
    "MaxFPS": "max_fps",
    "BackgroundRecordPath": "background_record_path",
    "Recording_Audio_Option": "audio_option",
    "Audio_Mic": "record_mic",
    "ForceMicMono": "force_mic_mono",
    "AutomaticGainControl": "mic_agc",
    "ExportCodec": "export_codec",
    "HardwareVideoEncode": "hardware_encode",
    "EnableVideoH265": "enable_h265",
}

MIN_BACKGROUND_MINUTES = 5
MAX_BACKGROUND_MINUTES = 9999
DEFAULT_BACKGROUND_MINUTES = 120
MAX_RECOMMENDED_MINUTES = 480

# Processes that own localconfig.vdf in memory (SteamService.exe stays running and is excluded).
STEAM_BLOCKING_PROCESSES = frozenset({"steam.exe", "steamwebhelper.exe"})


class SteamRunningError(RuntimeError):
    """Raised when attempting to modify Steam configuration while Steam is running or holds the file."""


class VdfParseError(ValueError):
    """Raised when a Steam VDF file cannot be safely parsed."""


@dataclass
class SteamAccount:
    account_id: str
    localconfig_path: Path
    default_recordings_dir: Path
    account_name: str = ""
    persona_name: str = ""
    auto_login: bool = False
    most_recent: bool = False
    is_active: bool = False
    timestamp: int = 0

    @property
    def display_label(self) -> str:
        if self.account_name and self.persona_name and self.persona_name.lower() != self.account_name.lower():
            base = f'{self.account_name} ("{self.persona_name}")'
        elif self.account_name:
            base = self.account_name
        elif self.persona_name:
            base = self.persona_name
        else:
            base = f"Account {self.account_id}"
        suffix = " — Active" if self.is_active else ""
        return f"{base} [{self.account_id}]{suffix}"


@dataclass
class SteamGameRecordingSettings:
    mode: int = MODE_OFF  # 0=Off, 1=Background, 2=Manual
    background_minutes: int = DEFAULT_BACKGROUND_MINUTES
    video_bitrate: str = "preset_default"
    video_max_height: int = 0
    max_fps: int = 60
    background_record_path: str = ""  # empty means Steam default userdata/<id>/gamerecordings
    # Verified GameStream codec/encoder settings (SteamUI.dll defaults: both 1)
    hardware_encode: bool = True
    enable_h265: bool = True  # True=H.265/HEVC (requires hardware_encode), False=H.264
    # Verified GameRecording audio & export settings (SteamUI.dll defaults: 0, False, False, True, 0)
    audio_option: int = AUDIO_GAME_ONLY
    record_mic: bool = False
    force_mic_mono: bool = False
    mic_agc: bool = True
    export_codec: int = EXPORT_CODEC_DEFAULT
    # Per-game Apex Legends (1172470) metadata
    apex_per_game_disabled: bool = False
    apex_per_game_bitrate: str = ""
    has_section: bool = False

    def effective_recordings_dir(self, account: SteamAccount) -> Path:
        raw = self.background_record_path.strip()
        if raw:
            return Path(raw)
        return account.default_recordings_dir

    @property
    def effective_codec_label(self) -> str:
        return "H.265" if (self.hardware_encode and self.enable_h265) else "H.264"

    @property
    def is_recording_apex_in_background(self) -> bool:
        return self.mode == MODE_BACKGROUND and not self.apex_per_game_disabled

    def mode_short_label(self) -> str:
        if self.mode == MODE_BACKGROUND:
            if self.apex_per_game_disabled:
                return "Background ON (Apex disabled per-game)"
            return "Background ON"
        if self.mode == MODE_MANUAL:
            return "Manual Only"
        return "OFF"

    def quality_short_label(self) -> str:
        for key, label in QUALITY_PRESETS:
            if key == self.video_bitrate:
                return label.split(" ", 1)[0]
        return self.video_bitrate or "High"

    def height_short_label(self) -> str:
        return "Auto" if self.video_max_height <= 0 else f"{self.video_max_height}p"

    def audio_short_label(self) -> str:
        return dict(AUDIO_OPTIONS)[self.audio_option].split(" (", 1)[0]


def changed_recording_fields(before: SteamGameRecordingSettings, after: SteamGameRecordingSettings) -> set[str]:
    """Names of the settings that have to be written to get from before to after."""
    fields = {name for name in _FIELD_OF_KEY.values() if getattr(before, name) != getattr(after, name)}
    if not before.hardware_encode and not after.hardware_encode:
        fields.discard("enable_h265")  # H.265 needs the GPU, so without it this value says nothing
    return fields


# ---------- Hardware-Based Steam Recommendation ----------


def recording_gb_per_hour(quality: str, height: int) -> float:
    """Disk space one hour of recording needs at this quality preset and video height."""
    kbps = next(rate for min_height, rate in _STEAM_VIDEO_KBPS[quality] if height >= min_height)
    return kbps * 3600 / 8 / 1_000_000 + _AUDIO_GB_PER_HOUR


def disk_use_label(gb: float) -> str:
    return f"about {gb:.0f} GB" if gb >= 1 else "under 1 GB"


def recommend_steam_recording_settings(
    hw: HardwareProfile,
    *,
    existing: SteamGameRecordingSettings | None = None,
) -> tuple[SteamGameRecordingSettings, str]:
    """Recommend optimal Steam Game Recording settings strictly from the user's detected hardware."""
    tier = hw.gpu_tier
    free_gb = hw.free_disk_gb

    hw_encode = hw.has_hardware_encoder
    # Use H.265/HEVC on modern discrete or >=2 GB VRAM GPUs with hardware encoders; H.264 on entry/CPU systems
    use_h265 = hw_encode and (tier in ("high", "mid") or hw.gpu_vram_mb >= 2048)

    # Max height based on physical screen short edge AND GPU capability (handles portrait monitors cleanly)
    scr_h = (
        min(hw.screen_width, hw.screen_height)
        if (hw.screen_width > 0 and hw.screen_height > 0)
        else (hw.screen_height or 1080)
    )
    if scr_h <= 720:
        max_height = 0  # Native <=720p
    elif scr_h <= 1080:
        max_height = 0 if hw.has_hardware_gpu else 720
    else:
        # 1440p / 4K monitor
        if tier == "high" and hw.cpu_threads >= 8 and hw.ram_gb >= 16 and (free_gb is None or free_gb >= 100):
            max_height = 1440
        elif tier in ("high", "mid") or (hw.has_hardware_gpu and hw.gpu_vram_mb >= 2048 and hw.cpu_threads >= 6):
            max_height = 1080
        else:
            max_height = 720

    # Frame rate based on GPU, CPU, and monitor refresh rate
    if hw.screen_refresh_hz > 0 and hw.screen_refresh_hz < 50:
        max_fps = 30
    elif hw.has_hardware_gpu and (tier in ("high", "mid") or hw.cpu_threads >= 6):
        max_fps = 60
    else:
        max_fps = 30

    # Quality preset based on GPU tier and free disk space
    if free_gb is not None and free_gb < 40:
        bitrate = "preset_low"
    elif tier == "high" and (free_gb is None or free_gb >= 120):
        bitrate = "preset_default"  # High
    elif tier in ("high", "mid") and (free_gb is None or free_gb >= 50):
        bitrate = "preset_medium"
    else:
        bitrate = "preset_low"

    # Background length: Steam shares it between all Apex sessions of an evening, so take the longest one
    # that needs at most 10% of the free space.
    gb_per_hour = recording_gb_per_hour(bitrate, max_height or scr_h)
    if free_gb is not None:
        fits = int(free_gb * 0.10 / gb_per_hour * 60)
        minutes = min(MAX_RECOMMENDED_MINUTES, max(15, fits - fits % (30 if fits >= 60 else 15)))
    else:
        minutes = 120 if tier == "high" else 60
    if existing is not None and existing.background_minutes > minutes:
        # Never shorten the player's own length, unless it would fill more than half of the free space
        if free_gb is None or existing.background_minutes / 60 * gb_per_hour <= free_gb / 2:
            minutes = existing.background_minutes

    # Steam's "Game audio only" can miss Apex sound
    audio = AUDIO_ALL_SYSTEM
    if existing is not None and existing.audio_option == AUDIO_SELECT_APPS:
        audio = AUDIO_SELECT_APPS

    rec = SteamGameRecordingSettings(
        mode=MODE_BACKGROUND,
        background_minutes=minutes,
        video_bitrate=bitrate,
        video_max_height=max_height,
        max_fps=max_fps,
        background_record_path=existing.background_record_path if existing is not None else "",
        hardware_encode=hw_encode,
        enable_h265=use_h265,
        audio_option=audio,
        record_mic=existing.record_mic if existing is not None else False,
        force_mic_mono=existing.force_mic_mono if existing is not None else False,
        mic_agc=existing.mic_agc if existing is not None else True,
        export_codec=existing.export_codec if existing is not None else EXPORT_CODEC_DEFAULT,
        apex_per_game_disabled=existing.apex_per_game_disabled if existing is not None else False,
        apex_per_game_bitrate=existing.apex_per_game_bitrate if existing is not None else "",
        has_section=existing.has_section if existing is not None else False,
    )

    h_label = "Auto (native)" if max_height == 0 else f"{max_height}p"
    codec_label = "H.265 (GPU)" if (hw_encode and use_h265) else ("H.264 (GPU)" if hw_encode else "H.264 (CPU)")
    audio_label = rec.audio_short_label()
    if audio == AUDIO_ALL_SYSTEM:
        audio_label += " (also records Discord and music)"
    reason = (
        f"Recommended: {minutes} min ({disk_use_label(minutes / 60 * gb_per_hour)}) · {rec.quality_short_label()} · "
        f"{h_label} · {max_fps} fps · {codec_label} · {audio_label}"
    )
    return rec, reason


# ---------- Windows Process, File-Lock & Registry Helpers ----------


def _get_kernel32():
    global _KERNEL32
    if _KERNEL32 is None:
        _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True, winmode=0x00000800)
    return _KERNEL32


def is_steam_running() -> bool:
    """Return True if steam.exe or steamwebhelper.exe is running (fails closed if snapshot fails)."""
    if sys.platform != "win32":
        return False

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    TH32CS_SNAPPROCESS = 0x00000002
    ERROR_NO_MORE_FILES = 18
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    k32 = _get_kernel32()
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    k32.Process32FirstW.restype = wintypes.BOOL
    k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    k32.Process32NextW.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        # Fail closed: never claim Steam is closed if the OS process list could not be queried
        return True

    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if not k32.Process32FirstW(snap, ctypes.byref(entry)):
            return True
        while True:
            if entry.szExeFile.lower() in STEAM_BLOCKING_PROCESSES:
                return True
            if not k32.Process32NextW(snap, ctypes.byref(entry)):
                return ctypes.get_last_error() != ERROR_NO_MORE_FILES
    finally:
        k32.CloseHandle(snap)


def probe_localconfig_access(path: Path) -> str:
    """Return 'ready' | 'file_busy' | 'read_only' | 'unavailable' for localconfig.vdf."""
    p = Path(path)
    if not p.is_file() or is_reparse_point(p):
        return "unavailable"
    if sys.platform != "win32":
        return "ready" if os.access(p, os.R_OK | os.W_OK) else "read_only"

    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    OPEN_EXISTING = 3
    FILE_ATTRIBUTE_NORMAL = 0x80
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    ERROR_FILE_NOT_FOUND = 2
    ERROR_PATH_NOT_FOUND = 3
    ERROR_ACCESS_DENIED = 5
    ERROR_SHARING_VIOLATION = 32
    ERROR_LOCK_VIOLATION = 33

    k32 = _get_kernel32()
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    # dwShareMode = 0 requests exclusive access; fails with sharing violation if Steam still holds the file
    handle = k32.CreateFileW(
        str(p),
        GENERIC_READ | GENERIC_WRITE,
        0,
        None,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if not handle or handle == INVALID_HANDLE_VALUE:
        err = ctypes.get_last_error()
        if err in (ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND):
            return "unavailable"
        if err == ERROR_ACCESS_DENIED:
            return "read_only"
        if err in (ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION):
            return "file_busy"
        return "file_busy"
    k32.CloseHandle(handle)
    return "ready"


def is_localconfig_unlocked(path: Path) -> bool:
    """Return True only when localconfig.vdf exists, is writable, and no other process holds an open handle."""
    return probe_localconfig_access(path) == "ready"


def check_steam_write_ready(localconfig_path: Path | None) -> tuple[bool, str]:
    """Return (can_write, state_key) where state_key is 'ready' | 'steam_running' | 'file_busy' | 'read_only' | 'unavailable'."""
    if localconfig_path is None:
        return False, "unavailable"
    p = Path(localconfig_path)
    if not p.is_file() or is_reparse_point(p):
        return False, "unavailable"
    if is_steam_running():
        return False, "steam_running"
    access = probe_localconfig_access(p)
    return (access == "ready"), access


def _read_steam_registry() -> dict[str, object]:
    """Read Steam path, ActiveUser, and AutoLoginUser from Windows Registry (read-only)."""
    info: dict[str, object] = {}
    if sys.platform != "win32":
        return info
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", 0, winreg.KEY_READ) as key:
            for name in ("SteamPath", "SteamExe", "AutoLoginUser"):
                try:
                    val, _ = winreg.QueryValueEx(key, name)
                    if val:
                        info[name] = str(val)
                except OSError:
                    pass
    except OSError:
        pass

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam\ActiveProcess", 0, winreg.KEY_READ
        ) as key:
            for name in ("ActiveUser", "pid"):
                try:
                    val, _ = winreg.QueryValueEx(key, name)
                    info[name] = int(val)
                except (OSError, TypeError, ValueError):
                    pass
    except OSError:
        pass

    if "SteamPath" not in info:
        for reg_path in (r"SOFTWARE\WOW6432Node\Valve\Steam", r"SOFTWARE\Valve\Steam"):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, reg_path, 0, winreg.KEY_READ) as key:
                    val, _ = winreg.QueryValueEx(key, "InstallPath")
                    if val:
                        info["SteamPath"] = str(val)
                        break
            except OSError:
                pass

    return info


def find_steam_path() -> Path | None:
    """Locate the local Steam installation directory."""
    reg = _read_steam_registry()
    candidates: list[Path] = []
    if reg.get("SteamPath"):
        candidates.append(Path(str(reg["SteamPath"])))
    if reg.get("SteamExe"):
        candidates.append(Path(str(reg["SteamExe"])).parent)
    candidates.append(Path(r"C:\Program Files (x86)\Steam"))
    candidates.append(Path(r"C:\Program Files\Steam"))
    for cand in candidates:
        if cand.is_dir() and (cand / "userdata").is_dir():
            return cand
    return None


# ---------- Valve KeyValues (VDF) Tokenizer & Surgical Editor ----------


@dataclass
class _VdfToken:
    kind: str  # "STRING", "LBRACE", "RBRACE"
    value: str
    start: int
    end: int


@dataclass
class _VdfEntry:
    key: str
    key_start: int
    key_end: int
    value: str | None = None
    val_start: int = -1
    val_end: int = -1
    children: list[_VdfEntry] | None = None
    brace_open: int = -1
    brace_close: int = -1


def _escape_vdf(val: str) -> str:
    if "\x00" in val:
        raise VdfParseError("NUL byte is not allowed in Steam VDF values.")
    return val.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "").replace("\n", "\\n")


def _read_vdf_text_checked(path: Path, *, strict_utf8: bool) -> str:
    """Read a VDF file preserving original CRLF/LF line endings and enforcing a safe size cap."""
    p = Path(path)
    if is_reparse_point(p):
        raise VdfParseError(f"Refusing to read symbolic link or junction: {p}")
    with open(p, "rb") as fh:
        raw = fh.read(_MAX_VDF_BYTES + 1)
    if len(raw) > _MAX_VDF_BYTES:
        raise VdfParseError(f"VDF file exceeds safe size limit ({_MAX_VDF_BYTES // (1024 * 1024)} MB): {p}")
    try:
        return raw.decode("utf-8" if strict_utf8 else "utf-8", errors="strict" if strict_utf8 else "replace")
    except UnicodeDecodeError as exc:
        raise VdfParseError(
            "localconfig.vdf contains non-UTF-8 bytes that cannot be safely rewritten. "
            "Edit Steam Game Recording settings directly inside Steam instead."
        ) from exc


def _tokenize_vdf(text: str) -> list[_VdfToken]:
    tokens: list[_VdfToken] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch in " \t\r\n\ufeff":
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            nl = text.find("\n", i + 2)
            i = n if nl < 0 else nl + 1
            continue
        if ch == "{":
            tokens.append(_VdfToken("LBRACE", "{", i, i + 1))
            i += 1
            continue
        if ch == "}":
            tokens.append(_VdfToken("RBRACE", "}", i, i + 1))
            i += 1
            continue
        if ch == '"':
            start = i
            i += 1
            buf: list[str] = []
            closed = False
            while i < n:
                c = text[i]
                if c == "\\":
                    if i + 1 < n:
                        nxt = text[i + 1]
                        if nxt == '"':
                            buf.append('"')
                        elif nxt == "\\":
                            buf.append("\\")
                        elif nxt == "n":
                            buf.append("\n")
                        elif nxt == "t":
                            buf.append("\t")
                        else:
                            buf.append("\\" + nxt)
                        i += 2
                        continue
                    buf.append("\\")
                    i += 1
                    continue
                if c == '"':
                    i += 1
                    closed = True
                    break
                buf.append(c)
                i += 1
            if not closed:
                raise VdfParseError(f"Unterminated VDF string at offset {start}")
            tokens.append(_VdfToken("STRING", "".join(buf), start, i))
            continue

        start = i
        while i < n and text[i] not in ' \t\r\n{}"':
            i += 1
        tokens.append(_VdfToken("STRING", text[start:i], start, i))
    return tokens


def _parse_vdf_block(
    tokens: list[_VdfToken],
    idx: int,
    *,
    expect_rbrace: bool,
    depth: int = 0,
) -> tuple[list[_VdfEntry], int, int]:
    if depth > _MAX_VDF_DEPTH:
        raise VdfParseError(f"VDF nesting depth exceeded safe limit ({_MAX_VDF_DEPTH})")
    entries: list[_VdfEntry] = []
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if tok.kind == "RBRACE":
            if expect_rbrace:
                return entries, idx + 1, tok.start
            raise VdfParseError(f"Unexpected '}}' at offset {tok.start}")
        if tok.kind != "STRING":
            raise VdfParseError(f"Expected key string at offset {tok.start}")
        key_tok = tok
        idx += 1
        if idx >= n:
            raise VdfParseError(f"Unexpected EOF after key at offset {key_tok.start}")
        nxt = tokens[idx]
        if nxt.kind == "LBRACE":
            brace_open = nxt.start
            children, idx, brace_close = _parse_vdf_block(tokens, idx + 1, expect_rbrace=True, depth=depth + 1)
            entries.append(
                _VdfEntry(
                    key=key_tok.value,
                    key_start=key_tok.start,
                    key_end=key_tok.end,
                    children=children,
                    brace_open=brace_open,
                    brace_close=brace_close,
                )
            )
        elif nxt.kind == "STRING":
            entries.append(
                _VdfEntry(
                    key=key_tok.value,
                    key_start=key_tok.start,
                    key_end=key_tok.end,
                    value=nxt.value,
                    val_start=nxt.start,
                    val_end=nxt.end,
                )
            )
            idx += 1
        else:
            raise VdfParseError(f"Unexpected '}}' after key at offset {key_tok.start}")

    if expect_rbrace:
        raise VdfParseError("Unexpected EOF while waiting for '}'")
    return entries, idx, -1


def _parse_vdf_entries(text: str) -> list[_VdfEntry]:
    tokens = _tokenize_vdf(text)
    entries, _, _ = _parse_vdf_block(tokens, 0, expect_rbrace=False)
    return entries


def _find_child(entries: list[_VdfEntry] | None, key: str) -> _VdfEntry | None:
    if not entries:
        return None
    target = key.lower()
    for e in entries:
        if e.key.lower() == target:
            return e
    return None


def _find_all_children(entries: list[_VdfEntry] | None, key: str) -> list[_VdfEntry]:
    if not entries:
        return []
    target = key.lower()
    return [e for e in entries if e.key.lower() == target]


def _apex_own_values(gr: _VdfEntry | None) -> dict[str, _VdfEntry]:
    """Settings Steam stores for Apex alone. Steam uses them instead of the general ones."""
    per_game = _find_child(gr.children if gr is not None else None, "PerGameSettings")
    apex = _find_child(per_game.children if per_game is not None else None, APEX_APP_ID)
    entries = (apex.children if apex is not None else None) or []
    own = {e.key.lower(): e for e in reversed(entries) if e.value is not None}
    if "minutes" in own and not re.fullmatch(r"\s*\d+\s*(?:min)?\s*", own["minutes"].value, re.IGNORECASE):
        del own["minutes"]  # "infinite" already keeps everything
    return own


def _parse_minutes(raw: str | None) -> int:
    if not raw:
        return DEFAULT_BACKGROUND_MINUTES
    m = re.match(r"^\s*(\d+)\s*(?:min)?\s*$", str(raw), re.IGNORECASE)
    if not m:
        return DEFAULT_BACKGROUND_MINUTES
    return max(MIN_BACKGROUND_MINUTES, min(MAX_BACKGROUND_MINUTES, int(m.group(1))))


def _parse_int(raw: str | None, default: int) -> int:
    if raw is None:
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        return default


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None:
        return default
    s = str(raw).strip().lower()
    if s in ("1", "true"):
        return True
    if s in ("0", "false"):
        return False
    return default


def read_game_recording_from_text(text: str) -> SteamGameRecordingSettings:
    """Parse Steam GameRecording + GameStream codec settings from localconfig.vdf text."""
    entries = _parse_vdf_entries(text)
    root = _find_child(entries, "UserLocalConfigStore")
    if root is None or root.children is None:
        return SteamGameRecordingSettings()

    # GameStream sibling block (HardwareVideoEncode & EnableVideoH265)
    gs = _find_child(root.children, "GameStream")
    gs_children = gs.children if (gs is not None and gs.children is not None) else None

    def _get_gs(k: str) -> str | None:
        child = _find_child(gs_children, k)
        return child.value if (child is not None and child.value is not None) else None

    hw_encode = _parse_bool(_get_gs("HardwareVideoEncode"), True)
    enable_h265 = _parse_bool(_get_gs("EnableVideoH265"), True)

    gr = _find_child(root.children, "GameRecording")
    if gr is None or gr.children is None:
        return SteamGameRecordingSettings(
            hardware_encode=hw_encode,
            enable_h265=enable_h265,
            has_section=False,
        )

    def _get(k: str) -> str | None:
        child = _find_child(gr.children, k)
        return child.value if (child is not None and child.value is not None) else None

    mode = _parse_int(_get("BackgroundRecordMode"), MODE_OFF)
    if mode not in (MODE_OFF, MODE_BACKGROUND, MODE_MANUAL):
        mode = MODE_OFF

    minutes = _parse_minutes(_get("BackgroundMaxKeep"))
    bitrate = (_get("VideoBitRate") or "preset_default").strip() or "preset_default"
    max_height = max(0, _parse_int(_get("VideoMaxHeight"), 0))
    max_fps = _parse_int(_get("MaxFPS"), 60)
    if max_fps <= 0:
        max_fps = 60
    rec_path = (_get("BackgroundRecordPath") or "").strip()

    audio_option = _parse_int(_get("Recording_Audio_Option"), AUDIO_GAME_ONLY)
    if audio_option not in (AUDIO_GAME_ONLY, AUDIO_ALL_SYSTEM, AUDIO_SELECT_APPS):
        audio_option = AUDIO_GAME_ONLY
    record_mic = _parse_bool(_get("Audio_Mic"), False)
    force_mic_mono = _parse_bool(_get("ForceMicMono"), False)
    mic_agc = _parse_bool(_get("AutomaticGainControl"), True)

    export_codec = _parse_int(_get("ExportCodec"), EXPORT_CODEC_DEFAULT)
    if export_codec not in (EXPORT_CODEC_DEFAULT, EXPORT_CODEC_H264, EXPORT_CODEC_H265):
        export_codec = EXPORT_CODEC_DEFAULT

    own = {key: entry.value.strip() for key, entry in _apex_own_values(gr).items()}
    apex_disabled = own.get("enabled") == "0"
    apex_bitrate = own.get("video_bitrate", "")
    if apex_bitrate:
        bitrate = apex_bitrate
    if "minutes" in own:
        minutes = _parse_minutes(own["minutes"])

    return SteamGameRecordingSettings(
        mode=mode,
        background_minutes=minutes,
        video_bitrate=bitrate,
        video_max_height=max_height,
        max_fps=max_fps,
        background_record_path=rec_path,
        hardware_encode=hw_encode,
        enable_h265=enable_h265,
        audio_option=audio_option,
        record_mic=record_mic,
        force_mic_mono=force_mic_mono,
        mic_agc=mic_agc,
        export_codec=export_codec,
        apex_per_game_disabled=apex_disabled,
        apex_per_game_bitrate=apex_bitrate,
        has_section=True,
    )


def read_game_recording_settings(localconfig_path: Path) -> SteamGameRecordingSettings:
    text = _read_vdf_text_checked(Path(localconfig_path), strict_utf8=False)
    return read_game_recording_from_text(text)


def _line_bounds(text: str, start: int, end: int) -> tuple[int, int]:
    """Return full line bounds covering [start, end) including leading indent and trailing newline."""
    ls = start
    while ls > 0 and text[ls - 1] in " \t":
        ls -= 1
    le = end
    n = len(text)
    while le < n and text[le] in " \t":
        le += 1
    if le < n and text[le] == "\r":
        le += 1
    if le < n and text[le] == "\n":
        le += 1
    return ls, le


def _indent_insert_pos(text: str, brace_close: int) -> tuple[int, bool]:
    """Find offset right before the closing brace's line indentation."""
    pos = brace_close
    while pos > 0 and text[pos - 1] in " \t":
        pos -= 1
    needs_nl = pos > 0 and text[pos - 1] not in "\r\n"
    return pos, needs_nl


def _plan_section_splices(
    text: str,
    eol: str,
    section_name: str,
    section_node: _VdfEntry | None,
    desired_keys: list[tuple[str, str | None]],
) -> tuple[list[tuple[int, int, str]], str]:
    """Build non-overlapping splices for an existing block, or formatted block text to insert at root."""
    if not desired_keys:
        return [], ""
    if section_node is None or section_node.children is None:
        lines = [f'\t"{section_name}"{eol}', f"\t{{{eol}"]
        for key, val in desired_keys:
            if val is not None:
                lines.append(f'\t\t"{key}"\t\t"{_escape_vdf(val)}"{eol}')
        lines.append(f"\t}}{eol}")
        return [], "".join(lines)

    splices: list[tuple[int, int, str]] = []
    to_insert: list[str] = []
    ins_pos, needs_nl = _indent_insert_pos(text, section_node.brace_close)

    def _delete_span(entry: _VdfEntry) -> tuple[int, int]:
        ls, le = _line_bounds(text, entry.key_start, entry.val_end)
        # If the closing brace shares the same line, only remove the key/value tokens so splices never overlap
        if le > ins_pos or ls < section_node.brace_open + 1:
            return entry.key_start, entry.val_end
        return ls, le

    for key, val in desired_keys:
        matches = [m for m in _find_all_children(section_node.children, key) if m.value is not None]
        if val is None:
            for m in matches:
                ls, le = _delete_span(m)
                splices.append((ls, le, ""))
        elif matches:
            # Update the first occurrence and remove any stale duplicate sibling keys
            splices.append((matches[0].val_start, matches[0].val_end, f'"{_escape_vdf(val)}"'))
            for dup in matches[1:]:
                ls, le = _delete_span(dup)
                splices.append((ls, le, ""))
        else:
            to_insert.append(f'\t\t"{key}"\t\t"{_escape_vdf(val)}"{eol}')

    if to_insert:
        prefix = eol if needs_nl else ""
        splices.append((ins_pos, ins_pos, prefix + "".join(to_insert)))

    return splices, ""


def apply_game_recording_to_vdf_text(
    text: str,
    settings: SteamGameRecordingSettings,
    *,
    changed_fields: set[str] | None = None,
    clear_apex_disable: bool = False,
) -> str:
    """Surgically update only GameRecording and GameStream blocks in localconfig.vdf text.

    changed_fields: the settings to write (default: all of them), see changed_recording_fields.
    Every byte outside the edited values/blocks stays identical.
    """
    eol = "\r\n" if "\r\n" in text else "\n"
    entries = _parse_vdf_entries(text)
    root = _find_child(entries, "UserLocalConfigStore")
    if root is None or root.children is None:
        raise VdfParseError("Missing UserLocalConfigStore root section in localconfig.vdf")

    before = read_game_recording_from_text(text)
    if changed_fields is None:
        changed_fields = set(_FIELD_OF_KEY.values())
    settings = replace(before, **{name: getattr(settings, name) for name in changed_fields})

    mode = settings.mode if settings.mode in (MODE_OFF, MODE_BACKGROUND, MODE_MANUAL) else MODE_OFF
    minutes = max(MIN_BACKGROUND_MINUTES, min(MAX_BACKGROUND_MINUTES, int(settings.background_minutes)))
    bitrate = settings.video_bitrate.strip() or "preset_default"
    if (
        "video_bitrate" in changed_fields
        and bitrate not in VALID_QUALITY_KEYS
        and not re.fullmatch(r"[A-Za-z0-9_]{1,40}", bitrate)
    ):
        raise VdfParseError(f"Unsupported Steam video quality preset: {bitrate!r}")
    max_height = max(0, int(settings.video_max_height))
    max_fps = int(settings.max_fps) if int(settings.max_fps) > 0 else 60
    rec_path = settings.background_record_path.strip()
    if rec_path and "background_record_path" in changed_fields:
        if any(ord(c) < 0x20 for c in rec_path) or '"' in rec_path:
            raise VdfParseError("Steam recordings folder path cannot contain quotes or control characters.")
        if is_unc_or_device_path(rec_path):
            raise VdfParseError("Network (UNC) or device paths are not supported for Steam recordings.")

    hw_encode = bool(settings.hardware_encode)
    enable_h265 = bool(settings.enable_h265) and (hw_encode or "enable_h265" not in changed_fields)

    audio_opt = (
        int(settings.audio_option)
        if int(settings.audio_option) in (AUDIO_GAME_ONLY, AUDIO_ALL_SYSTEM, AUDIO_SELECT_APPS)
        else AUDIO_GAME_ONLY
    )
    record_mic = bool(settings.record_mic)
    force_mic_mono = bool(settings.force_mic_mono)
    mic_agc = bool(settings.mic_agc)
    export_codec = (
        int(settings.export_codec)
        if int(settings.export_codec) in (EXPORT_CODEC_DEFAULT, EXPORT_CODEC_H264, EXPORT_CODEC_H265)
        else EXPORT_CODEC_DEFAULT
    )

    gr_keys: list[tuple[str, str | None]] = [
        ("BackgroundRecordMode", str(mode)),
        ("BackgroundMaxKeep", f"{minutes}min"),
        ("VideoBitRate", bitrate),
        ("VideoMaxHeight", str(max_height)),
        ("MaxFPS", str(max_fps)),
        ("BackgroundRecordPath", rec_path if rec_path else None),
        ("Recording_Audio_Option", str(audio_opt)),
        ("Audio_Mic", "1" if record_mic else "0"),
        ("ForceMicMono", "1" if force_mic_mono else "0"),
        ("AutomaticGainControl", "1" if mic_agc else "0"),
        ("ExportCodec", str(export_codec)),
    ]
    gs_keys: list[tuple[str, str | None]] = [
        ("HardwareVideoEncode", "1" if hw_encode else "0"),
        ("EnableVideoH265", "1" if enable_h265 else "0"),
    ]
    gr_keys = [item for item in gr_keys if _FIELD_OF_KEY[item[0]] in changed_fields]
    gs_keys = [item for item in gs_keys if _FIELD_OF_KEY[item[0]] in changed_fields]

    gr = _find_child(root.children, "GameRecording")
    gs = _find_child(root.children, "GameStream")

    splices: list[tuple[int, int, str]] = []
    root_insert_blocks: list[str] = []

    # Where Apex has its own value, change that one and leave the general one to the other games.
    own = _apex_own_values(gr)
    if "video_bitrate" in changed_fields and "video_bitrate" in own and own["video_bitrate"].value.strip():
        splices.append((own["video_bitrate"].val_start, own["video_bitrate"].val_end, f'"{bitrate}"'))
        gr_keys = [item for item in gr_keys if item[0] != "VideoBitRate"]
    if "background_minutes" in changed_fields and "minutes" in own:
        unit = "min" if own["minutes"].value.strip().lower().endswith("min") else ""
        splices.append((own["minutes"].val_start, own["minutes"].val_end, f'"{minutes}{unit}"'))
        gr_keys = [item for item in gr_keys if item[0] != "BackgroundMaxKeep"]

    gr_splices, gr_block = _plan_section_splices(text, eol, "GameRecording", gr, gr_keys)
    splices.extend(gr_splices)
    if gr_block:
        root_insert_blocks.append(gr_block)

    if clear_apex_disable and "enabled" in own and own["enabled"].value.strip() == "0":
        splices.append((own["enabled"].val_start, own["enabled"].val_end, '"1"'))

    gs_splices, gs_block = _plan_section_splices(text, eol, "GameStream", gs, gs_keys)
    splices.extend(gs_splices)
    if gs_block:
        root_insert_blocks.append(gs_block)

    if root_insert_blocks:
        ins_pos, needs_nl = _indent_insert_pos(text, root.brace_close)
        prefix = eol if needs_nl else ""
        splices.append((ins_pos, ins_pos, prefix + "".join(root_insert_blocks)))

    # Guard against overlapping splice spans before mutating text
    asc = sorted(splices, key=lambda s: (s[0], s[1]))
    for idx in range(1, len(asc)):
        if asc[idx][0] < asc[idx - 1][1]:
            raise VdfParseError("Overlapping VDF edit ranges detected; aborting to keep localconfig.vdf intact.")

    updated = text
    for start, end, repl in reversed(asc):
        updated = updated[:start] + repl + updated[end:]

    # Read it again before returning: the changed values must be as wanted, and all others as before
    verified = read_game_recording_from_text(updated)
    if (
        verified.mode != mode
        or verified.background_minutes != minutes
        or verified.video_bitrate != bitrate
        or verified.video_max_height != max_height
        or verified.max_fps != max_fps
        or verified.background_record_path != rec_path
        or verified.hardware_encode != hw_encode
        or verified.enable_h265 != enable_h265
        or verified.audio_option != audio_opt
        or verified.record_mic != record_mic
        or verified.force_mic_mono != force_mic_mono
        or verified.mic_agc != mic_agc
        or verified.export_codec != export_codec
        or verified.apex_per_game_disabled != (before.apex_per_game_disabled and not clear_apex_disable)
    ):
        raise VdfParseError("Post-edit VDF verification mismatch; aborting write to keep localconfig.vdf safe.")

    return updated


def recording_sections_only(text: str) -> str:
    """Return just the recording sections of localconfig.vdf. The rest is private: logins, friends, game tickets."""
    root = _find_child(_parse_vdf_entries(text), "UserLocalConfigStore")
    eol = "\r\n" if "\r\n" in text else "\n"
    sections = [
        f"\t{text[e.key_start:e.brace_close + 1]}{eol}"
        for e in root.children
        if e.children is not None and e.key.lower() in ("gamerecording", "gamestream")
    ]
    return (
        f"// Only the recording settings. Do not copy this file over localconfig.vdf.{eol}"
        f'"UserLocalConfigStore"{eol}{{{eol}{"".join(sections)}}}{eol}'
    )


def steam_backup_dir() -> Path:
    return config_path().parent / "steam_backups"


def _prune_account_backups(bdir: Path, account_id: str, keep: int = _MAX_BACKUPS_PER_ACCOUNT) -> None:
    try:
        matches = sorted(
            bdir.glob(f"recording_settings_{account_id}_*.vdf.bak"),
            key=lambda p: p.stat().st_mtime_ns,
            reverse=True,
        )
        for old in matches[keep:]:
            if not is_reparse_point(old):
                old.unlink(missing_ok=True)
    except OSError:
        pass


def write_game_recording_settings(
    account: SteamAccount,
    settings: SteamGameRecordingSettings,
    *,
    changed_fields: set[str] | None = None,
    clear_apex_disable: bool = False,
    backup_dir: Path | None = None,
) -> Path:
    """Safely back up and atomically update localconfig.vdf ONLY when Steam is closed and releases the file.

    Returns the path to the created backup file.
    """
    src = Path(account.localconfig_path)
    acc_id = str(account.account_id).strip()
    if not re.fullmatch(r"\d+", acc_id):
        raise VdfParseError("Invalid Steam account identifier.")

    ready, reason = check_steam_write_ready(src)
    if not ready:
        if reason == "unavailable":
            raise FileNotFoundError(f"Steam config file not found: {src}")
        if reason == "read_only":
            raise PermissionError(f"Steam config file is read-only or access was denied: {src}")
        if reason == "file_busy":
            raise SteamRunningError(
                "Steam is still finishing shutdown and holding localconfig.vdf open. Wait a moment until it unlocks."
            )
        raise SteamRunningError(
            "Steam is currently running. Completely exit Steam (including the system tray icon) before applying changes."
        )

    before_stat = src.stat()
    raw = _read_vdf_text_checked(src, strict_utf8=True)
    updated = apply_game_recording_to_vdf_text(
        raw, settings, changed_fields=changed_fields, clear_apex_disable=clear_apex_disable
    )

    # Create unique timestamped backup exclusively (never clobbers same-second backups or follows symlinks).
    # Not named localconfig: copying it over the real file would wipe everything else in there.
    backup = recording_sections_only(raw)
    bdir = backup_dir or steam_backup_dir()
    bdir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup_path: Path | None = None
    for seq in range(100):
        suffix = "" if seq == 0 else f"_{seq}"
        cand = bdir / f"recording_settings_{acc_id}_{ts}{suffix}.vdf.bak"
        try:
            with open(cand, "xb") as dst_fh:
                dst_fh.write(backup.encode("utf-8"))
            backup_path = cand
            break
        except FileExistsError:
            continue
    if backup_path is None:
        raise OSError("Could not create a unique backup file.")

    _prune_account_backups(bdir, acc_id)

    fd, tmp_name = tempfile.mkstemp(prefix=".localconfig_", suffix=".tmp", dir=str(src.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(updated)
            fh.flush()
            os.fsync(fh.fileno())

        # Steam can reopen or change this file while the candidate is being flushed.
        after_stat = src.stat()
        if (after_stat.st_mtime_ns != before_stat.st_mtime_ns or after_stat.st_size != before_stat.st_size
                or _read_vdf_text_checked(src, strict_utf8=True) != raw):
            raise SteamRunningError("localconfig.vdf changed on disk before writing. Refresh and try again.")
        ready, _ = check_steam_write_ready(src)
        if not ready:
            raise SteamRunningError("Steam started or locked localconfig.vdf before writing. No changes were saved.")
        os.replace(tmp_path, src)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    logger.info("Updated Steam GameRecording settings (backup saved: %s)", backup_path.name)
    return backup_path


# ---------- Account Discovery ----------


def _parse_loginusers(steam_path: Path) -> dict[str, dict[str, str]]:
    login_vdf = steam_path / "config" / "loginusers.vdf"
    if not login_vdf.is_file() or is_reparse_point(login_vdf):
        return {}
    try:
        entries = _parse_vdf_entries(_read_vdf_text_checked(login_vdf, strict_utf8=False))
    except (VdfParseError, OSError) as exc:
        logger.warning("Could not parse loginusers.vdf: %s", exc)
        return {}

    users_root = _find_child(entries, "users")
    if users_root is None or users_root.children is None:
        return {}

    out: dict[str, dict[str, str]] = {}
    for user_entry in users_root.children:
        if user_entry.children is None:
            continue
        try:
            sid64 = int(user_entry.key)
            acc_id = str(sid64 - STEAM_ID64_BASE) if sid64 > STEAM_ID64_BASE else str(sid64)
        except ValueError:
            continue
        meta: dict[str, str] = {}
        for child in user_entry.children:
            if child.value is not None:
                meta[child.key.lower()] = child.value
        out[acc_id] = meta
    return out


def list_steam_accounts(steam_path: Path | None = None) -> list[SteamAccount]:
    """Discover local Steam accounts (sorted with active / most-recent first)."""
    root = steam_path or find_steam_path()
    if root is None:
        return []
    userdata = root / "userdata"
    if not userdata.is_dir():
        return []

    login_meta = _parse_loginusers(root)
    reg = _read_steam_registry() if steam_path is None else {}
    active_uid = str(reg.get("ActiveUser", 0) or 0)
    auto_login_user = str(reg.get("AutoLoginUser", "") or "").strip().lower()

    accounts: list[SteamAccount] = []
    for entry in sorted(userdata.iterdir()):
        if not entry.is_dir() or not entry.name.isdigit():
            continue
        acc_id = entry.name
        lc = entry / "config" / "localconfig.vdf"
        if not lc.is_file():
            continue
        meta = login_meta.get(acc_id, {})
        acc_name = meta.get("accountname", "")
        persona = meta.get("personaname", "")
        auto_login = meta.get("autologin", "0") == "1"
        most_recent = meta.get("mostrecent", "0") == "1"
        ts = _parse_int(meta.get("timestamp"), 0)
        is_active = (active_uid != "0" and acc_id == active_uid) or (
            active_uid == "0" and bool(auto_login_user) and acc_name.lower() == auto_login_user
        )
        accounts.append(
            SteamAccount(
                account_id=acc_id,
                localconfig_path=lc,
                default_recordings_dir=entry / "gamerecordings",
                account_name=acc_name,
                persona_name=persona,
                auto_login=auto_login,
                most_recent=most_recent,
                is_active=is_active,
                timestamp=ts,
            )
        )

    def _sort_key(a: SteamAccount) -> tuple[int, int, int, int, float]:
        try:
            mtime = a.localconfig_path.stat().st_mtime
        except OSError:
            mtime = 0.0
        return (
            1 if a.is_active else 0,
            1 if a.auto_login else 0,
            1 if a.most_recent else 0,
            a.timestamp,
            mtime,
        )

    accounts.sort(key=_sort_key, reverse=True)
    if accounts and not any(a.is_active for a in accounts):
        accounts[0].is_active = True
    return accounts


def detect_preferred_steam_recordings_dir(steam_path: Path | None = None) -> Path | None:
    """Return the active/most-recent Steam account's configured recordings folder if present."""
    accounts = list_steam_accounts(steam_path=steam_path)
    if not accounts:
        return None
    primary = accounts[0]
    try:
        gr = read_game_recording_settings(primary.localconfig_path)
        eff = gr.effective_recordings_dir(primary)
        if eff.is_dir():
            return eff
        if gr.background_record_path.strip():
            return eff
    except Exception as exc:
        logger.debug("Failed reading primary Steam GameRecording config: %s", exc)
    if primary.default_recordings_dir.is_dir():
        return primary.default_recordings_dir
    return None
