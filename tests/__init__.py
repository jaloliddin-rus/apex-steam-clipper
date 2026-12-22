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

from PySide6.QtCore import QFile  # noqa: E402  (after the settings above)

from apex_clipper import config, sound, steam_config  # noqa: E402

_open_key = winreg.OpenKey


def _open_harmless_key(key, sub_key, *args, **kwargs):
    if "Valve" in str(sub_key) or sub_key == config.REG_RUN_PATH:  # Steam, and what starts with Windows
        raise FileNotFoundError(f"Not in tests: {sub_key}")
    return _open_key(key, sub_key, *args, **kwargs)


winreg.OpenKey = _open_harmless_key
steam_config.find_steam_path = lambda: None  # it also looks in C:\Program Files


def _no_real_sound(*args, **kwargs):
    raise OSError("Not in tests: the real sound output")


real_play_alarm, real_clock_error, real_play_silence = sound.play_alarm, sound.clock_error, sound.play_silence
real_screen_is_free = sound.screen_is_free
for _name in ("output_state", "clock_error", "play_silence", "play_alarm"):
    setattr(sound, _name, _no_real_sound)
sound.screen_is_free = lambda: True  # whatever is on the real screen
config._default_videos_dir = lambda: Path(_folder.name) / "Videos"


def _delete_instead(path: str) -> bool:
    """Files from tests must not end up in the real Recycle Bin. Like the real one, it refuses open files."""
    try:
        Path(path).unlink()
    except OSError:
        return False
    return True


QFile.moveToTrash = staticmethod(_delete_instead)
