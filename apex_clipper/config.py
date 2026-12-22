from __future__ import annotations

import ctypes
from dataclasses import asdict, dataclass, field
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
from pathlib import Path
import sys
import threading
import threading

APP_NAME = "ApexClipper"
REG_RUN_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
logger = logging.getLogger("apex_clipper")


def is_unc_or_device_path(path_or_str: str | Path | None) -> bool:
    """Return True if a path string or resolved target is a UNC network share or Windows device path."""
    raw = str(path_or_str or "").strip()
    if not raw:
        return False
    norm = raw.replace("/", "\\")
    if norm.startswith("\\\\"):
        return True
    try:
        resolved = str(Path(raw).resolve()).replace("/", "\\")
        if resolved.startswith("\\\\"):
            return True
    except OSError:
        pass
    return False


def is_reparse_point(path: Path) -> bool:
    """Return True if path is a symlink or Windows NTFS junction (mount point)."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    is_junc = getattr(path, "is_junction", None)
    if callable(is_junc):
        try:
            if is_junc():
                return True
        except OSError:
            return True
    return False


def _default_videos_dir() -> Path:
    """Resolve Windows KnownFolder Videos path (supports OneDrive Known Folder Move & custom drives)."""
    if sys.platform == "win32":
        try:
            class _GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", ctypes.c_uint32),
                    ("Data2", ctypes.c_uint16),
                    ("Data3", ctypes.c_uint16),
                    ("Data4", ctypes.c_ubyte * 8),
                ]

            # FOLDERID_Videos = {18989B1D-99B5-455B-841C-AB7C74E4DDFC}
            folder_id = _GUID(
                0x18989B1D,
                0x99B5,
                0x455B,
                (ctypes.c_ubyte * 8)(0x84, 0x1C, 0xAB, 0x7C, 0x74, 0xE4, 0xDD, 0xFC),
            )
            shell32 = ctypes.WinDLL("shell32", winmode=0x00000800)
            ole32 = ctypes.WinDLL("ole32", winmode=0x00000800)
            shell32.SHGetKnownFolderPath.argtypes = [
                ctypes.POINTER(_GUID),
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_wchar_p),
            ]
            shell32.SHGetKnownFolderPath.restype = ctypes.c_long
            ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
            ole32.CoTaskMemFree.restype = None

            out_ptr = ctypes.c_wchar_p()
            hr = shell32.SHGetKnownFolderPath(ctypes.byref(folder_id), 0, None, ctypes.byref(out_ptr))
            if hr == 0 and out_ptr.value:
                try:
                    cand = Path(out_ptr.value)
                    if not is_unc_or_device_path(cand):
                        return cand
                finally:
                    ole32.CoTaskMemFree(out_ptr)
        except Exception:
            pass
    return Path.home() / "Videos"


def default_recordings_dir() -> str:
    """Auto-detect Steam's configured recordings folder, else userdata gamerecordings, else Videos."""
    try:
        from apex_clipper.steam_config import detect_preferred_steam_recordings_dir

        steam_dir = detect_preferred_steam_recordings_dir()
        if steam_dir is not None and not is_unc_or_device_path(steam_dir):
            if steam_dir.is_dir() or (steam_dir.anchor and Path(steam_dir.anchor).exists()):
                return str(steam_dir)
    except Exception:
        pass
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", 0, winreg.KEY_READ) as key:
                steam_path, _ = winreg.QueryValueEx(key, "SteamPath")
            userdata = Path(str(steam_path)) / "userdata"
            if userdata.is_dir():
                for candidate in sorted(userdata.glob("*/gamerecordings")):
                    if candidate.is_dir():
                        return str(candidate)
        except OSError:
            pass
    return str(_default_videos_dir())


def default_output_dir(recordings_dir: str | None = None) -> str:
    """Place exported clips in <recordings_dir>\\auto_clips for custom folders, else Videos\\ApexClipper."""
    rec = (recordings_dir or default_recordings_dir()).strip()
    rec_path = Path(rec)
    low = rec.lower()
    is_steam_userdata = (
        rec_path.name.lower() == "gamerecordings"
        and rec_path.parent.name.isdigit()
        and rec_path.parent.parent.name.lower() == "userdata"
    )
    in_program_or_steam = (
        "program files" in low
        or "\\steam\\userdata\\" in low
        or "/steam/userdata/" in low
        or is_steam_userdata
    )
    if rec and not in_program_or_steam and rec_path.is_dir():
        return str(rec_path / "auto_clips")
    return str(_default_videos_dir() / APP_NAME)


def apply_hardware_defaults_to_config(cfg: AppConfig) -> AppConfig:
    """Apply hardware-recommended scan/detection defaults ONLY when cfg.allow_hardware_detection is True."""
    if not cfg.allow_hardware_detection:
        return cfg
    try:
        from apex_clipper.hardware import detect_hardware, recommend_app_defaults

        rec = recommend_app_defaults(detect_hardware())
        cfg.speed_mode = str(rec["speed_mode"])
        cfg.decode_device = str(rec["decode_device"])
        cfg.decode_workers = int(rec["decode_workers"])
        cfg.fps = float(rec["fps"])
    except Exception as exc:
        logger.debug("Hardware default detection skipped: %s", exc)
    return cfg


def _clamp_float(val, default: float, lo: float, hi: float) -> float:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(f):
        return default
    return max(lo, min(hi, f))


def _clamp_int(val, default: int, lo: int, hi: int) -> int:
    try:
        i = int(val)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(lo, min(hi, i))


@dataclass
class AppConfig:
    recordings_dir: str = field(default_factory=default_recordings_dir)
    output_dir: str = field(default_factory=default_output_dir)
    fps: float = 1.0
    pre_sec: float = 15.0
    post_sec: float = 8.0
    merge_gap: float = 25.0
    idle_sec: float = 180.0
    poll_sec: float = 10.0
    speed_mode: str = "accurate"     # "accurate" | "turbo"
    decode_device: str = "auto"      # "auto" | "d3d11va:<idx>" | "cuda" | "qsv" | "cpu"
    decode_workers: int = 0          # 0 = Auto (hardware-matched if permitted, else standard 2)
    notify_on_clips: bool = True
    minimize_to_tray: bool = True
    theme: str = "dark"  # "dark" | "light"
    first_run_completed: bool = False
    allow_hardware_detection: bool = False
    auto_watch_paused: bool = False
    player_volume: int = 80  # Last audible level, retained while muted.
    player_muted: bool = False
    tray_hint_shown: bool = False


def config_path() -> Path:
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / APP_NAME / "config.json"
    return Path.home() / ".apex_clipper" / "config.json"


def log_dir() -> Path:
    return config_path().parent / "logs"


def setup_logging(log_file: Path | None = None) -> Path:
    """Configure rotating file logging and global crash hooks so console=False errors are never lost."""
    target = log_file or (log_dir() / "apex_clipper.log")
    target.parent.mkdir(parents=True, exist_ok=True)
    root_log = logging.getLogger("apex_clipper")
    root_log.setLevel(logging.INFO)
    if not any(isinstance(h, RotatingFileHandler) and Path(h.baseFilename) == target for h in root_log.handlers):
        handler = RotatingFileHandler(target, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        root_log.addHandler(handler)

    def _sys_hook(exc_type, exc_value, exc_tb) -> None:
        root_log.critical("Unhandled exception", exc_info=(exc_type, exc_value, exc_tb))
        sys.__excepthook__(exc_type, exc_value, exc_tb)

    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        root_log.critical(
            "Unhandled thread exception in %s",
            getattr(args.thread, "name", "thread"),
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = _sys_hook
    threading.excepthook = _thread_hook
    return target


def load_config(path: Path | None = None) -> AppConfig:
    p = path or config_path()
    if not p.exists():
        return AppConfig()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            logger.warning("Ignoring non-dict config at %s", p)
            return AppConfig()
        defaults = AppConfig()
        rec_dir = str(raw.get("recordings_dir") or defaults.recordings_dir).strip() or defaults.recordings_dir
        out_dir = str(raw.get("output_dir") or defaults.output_dir).strip() or defaults.output_dir
        if is_unc_or_device_path(rec_dir):
            logger.warning("Ignoring unsupported network/device recordings_dir in config.json")
            rec_dir = defaults.recordings_dir
        if is_unc_or_device_path(out_dir):
            logger.warning("Ignoring unsupported network/device output_dir in config.json")
            out_dir = defaults.output_dir
        speed = str(raw.get("speed_mode", defaults.speed_mode)).strip().lower()
        if speed not in ("accurate", "turbo"):
            speed = defaults.speed_mode
        theme = str(raw.get("theme", defaults.theme)).strip().lower()
        if theme not in ("dark", "light"):
            theme = defaults.theme
        dev = str(raw.get("decode_device") or defaults.decode_device).strip() or defaults.decode_device
        return AppConfig(
            recordings_dir=rec_dir,
            output_dir=out_dir,
            fps=_clamp_float(raw.get("fps", defaults.fps), defaults.fps, 0.25, 10.0),
            pre_sec=_clamp_float(raw.get("pre_sec", defaults.pre_sec), defaults.pre_sec, 1.0, 300.0),
            post_sec=_clamp_float(raw.get("post_sec", defaults.post_sec), defaults.post_sec, 1.0, 120.0),
            merge_gap=_clamp_float(raw.get("merge_gap", defaults.merge_gap), defaults.merge_gap, 1.0, 300.0),
            idle_sec=_clamp_float(raw.get("idle_sec", defaults.idle_sec), defaults.idle_sec, 5.0, 3600.0),
            poll_sec=_clamp_float(raw.get("poll_sec", defaults.poll_sec), defaults.poll_sec, 2.0, 300.0),
            speed_mode=speed,
            decode_device=dev,
            decode_workers=_clamp_int(raw.get("decode_workers", defaults.decode_workers), defaults.decode_workers, 0, 8),
            notify_on_clips=bool(raw.get("notify_on_clips", defaults.notify_on_clips)),
            minimize_to_tray=bool(raw.get("minimize_to_tray", defaults.minimize_to_tray)),
            theme=theme,
            first_run_completed=bool(raw.get("first_run_completed", True)),
            allow_hardware_detection=raw.get("allow_hardware_detection") is True,
            auto_watch_paused=bool(raw.get("auto_watch_paused", False)),
            player_volume=_clamp_int(raw.get("player_volume"), defaults.player_volume, 1, 100),
            player_muted=raw.get("player_muted") is True,
            tray_hint_shown=raw.get("tray_hint_shown") is True,
        )
    except Exception as exc:
        logger.warning("Failed to load config from %s: %s", p, exc)
        return AppConfig()


def write_text_atomic(path: Path, text: str) -> None:
    """Write a small file in one step, so that a crash never leaves half of it.

    tempfile is not used: in a folder that cannot be written, it tries new names for hours on Windows.
    """
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def save_config(cfg: AppConfig, path: Path | None = None) -> Path:
    p = path or config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(p, json.dumps(asdict(cfg), indent=2))
    return p


def asset_path(*parts: str) -> Path:
    """Resolve bundled asset path in both frozen PyInstaller and dev runs."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    p = base.joinpath("apex_clipper", "assets", *parts)
    if p.exists():
        return p
    return Path(__file__).resolve().parent.joinpath("assets", *parts)


def _startup_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}" --minimized'
    python_exe = Path(sys.executable).resolve()
    pythonw = python_exe.with_name("pythonw.exe")
    exe = pythonw if pythonw.exists() else python_exe
    run_script = Path(__file__).resolve().parent.parent / "run_app.py"
    return f'"{exe}" -I "{run_script}" --minimized'


def is_autostart_enabled(reg_name: str = APP_NAME) -> bool:
    if sys.platform != "win32":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_RUN_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, reg_name)
            return str(val).strip().lower() == _startup_command().strip().lower()
    except FileNotFoundError:
        return False
    except OSError:
        return False


def set_autostart_enabled(enabled: bool, reg_name: str = APP_NAME) -> None:
    if sys.platform != "win32":
        return
    import winreg

    if enabled and is_unc_or_device_path(Path(sys.executable)):
        raise ValueError("Cannot enable Windows Startup from a network (UNC) path.")
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_RUN_PATH, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, reg_name, 0, winreg.REG_SZ, _startup_command())
        else:
            try:
                winreg.DeleteValue(key, reg_name)
            except FileNotFoundError:
                pass
