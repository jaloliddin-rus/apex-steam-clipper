"""Safe surroundings for every test, also for a single module: no real settings, no real Steam folder, no windows."""
import atexit
import os
from pathlib import Path
import tempfile
import winreg

_folder = tempfile.TemporaryDirectory(prefix="apex_clipper_tests_", ignore_cleanup_errors=True)
atexit.register(_folder.cleanup)
os.environ["APPDATA"] = _folder.name
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from apex_clipper import config, steam_config  # noqa: E402  (after the settings above)

_open_key = winreg.OpenKey


def _open_harmless_key(key, sub_key, *args, **kwargs):
    if "Valve" in str(sub_key) or sub_key == config.REG_RUN_PATH:  # Steam, and what starts with Windows
        raise FileNotFoundError(f"Not in tests: {sub_key}")
    return _open_key(key, sub_key, *args, **kwargs)


winreg.OpenKey = _open_harmless_key
steam_config.find_steam_path = lambda: None  # it also looks in C:\Program Files
config._default_videos_dir = lambda: Path(_folder.name) / "Videos"
