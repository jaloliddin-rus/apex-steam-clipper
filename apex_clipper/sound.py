"""Makes sure that Steam can record the sound output, and repairs the one fault known to prevent it.

Windows sometimes stamps the sound of USB headphones with a time 497 days ahead (2^32 x 10 ms). Steam then throws that
sound away and records silence until the game is closed. The fault usually starts when a game closes, so it must be
found and repaired before the next game starts.

The check only compares time stamps. It plays silence, never looks at the sound itself, and keeps no device names.
"""
from __future__ import annotations

import ctypes
from ctypes import POINTER, byref, c_int, c_int64, c_uint32, c_uint64, c_void_p
import io
import logging
import math
from pathlib import Path
import statistics
import struct
import threading
import time
from typing import Callable
import uuid
import wave
import winreg
import winsound

from PySide6.QtCore import QObject, Signal

from apex_clipper.steam import APEX_APP_ID, latest_any_recording_mtime

logger = logging.getLogger("apex_clipper")

_ONE_DAY = 86_400.0  # a time stamp this far ahead is the known fault; anything smaller is normal delay
_CHECK_SEC = 60.0
_REPLUG_SEC = 15.0
_NOT_FOUND = -2147023728  # 0x80070490: there is no sound output

_ALL_CONTEXTS = 23
_LOOPBACK = 0x00020000  # receive what is being played, the way Steam records system sound
_SILENT = 2
_STAMP_UNRELIABLE = 4

_OLE32 = ctypes.OleDLL("ole32", winmode=0x00000800)
_OLE32.CoTaskMemFree.argtypes = [c_void_p]
_OLE32.CoTaskMemFree.restype = None
_KERNEL32 = ctypes.WinDLL("kernel32", winmode=0x00000800)


def _guid(text: str) -> ctypes.Array:
    return (ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID(text).bytes_le)


_CLSID_DEVICES = _guid("BCDE0395-E52F-467C-8E3D-C4579291692E")
_IID_DEVICES = _guid("A95664D2-9614-4F35-A746-DE8DB63617E6")
_IID_SESSIONS = _guid("77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F")
_IID_CLIENT3 = _guid("7ED4EE07-8E67-4CD4-8C1A-2B7A5987AD42")
_IID_PLAY = _guid("F294ACFC-3146-4483-A7BF-ADDCA7C260E2")
_IID_RECORD = _guid("C8ADBD64-E71E-48A0-A4DE-185C395CD317")


class _Com:
    """A Windows COM object. Its methods are called by their number in the interface; a failed call raises OSError."""

    def __init__(self) -> None:
        self.ptr = c_void_p()

    def call(self, number: int, *args) -> None:
        method = ctypes.cast(self.ptr, POINTER(POINTER(c_void_p)))[0][number]
        types = [type(a) if isinstance(a, (c_int, c_int64, c_uint32)) else c_void_p for a in args]
        ctypes.WINFUNCTYPE(ctypes.HRESULT, c_void_p, *types)(method)(self.ptr, *args)

    def get(self, number: int, *args) -> _Com:
        """Call a method that hands out another object in its last parameter."""
        other = _Com()
        self.call(number, *args, byref(other.ptr))
        return other

    def __del__(self) -> None:
        if self.ptr:
            self.call(2)  # Release


def _output() -> _Com:
    """The sound output that Windows uses by default. Steam records the same one."""
    _OLE32.CoInitializeEx(None, 0)  # needed once per thread, harmless when repeated
    devices = _Com()
    _OLE32.CoCreateInstance(_CLSID_DEVICES, None, _ALL_CONTEXTS, _IID_DEVICES, byref(devices.ptr))
    return devices.get(4, c_int(0), c_int(0))  # GetDefaultAudioEndpoint


def _open(output: _Com, interface: ctypes.Array) -> _Com:
    return output.get(3, interface, c_uint32(_ALL_CONTEXTS), None)  # Activate


class _Stream:
    """A stream on the sound output that all programs can share. It plays silence, or receives sound with loopback."""

    def __init__(self, output: _Com, *, loopback: bool = False, shortest: bool = False) -> None:
        self.client = _open(output, _IID_CLIENT3)
        sound_format = c_void_p()
        self.client.call(8, byref(sound_format))  # GetMixFormat
        try:
            if not shortest:
                flags = c_uint32(_LOOPBACK if loopback else 0)
                self.client.call(3, c_int(0), flags, c_int64(2_000_000), c_int64(0), sound_format, None)  # Initialize, 0.2 s
            else:
                periods = [c_uint32() for _ in range(4)]  # normal, step, shortest, longest
                self.client.call(18, sound_format, *map(byref, periods))  # GetSharedModeEnginePeriod
                self.client.call(20, c_uint32(0), periods[2], sound_format, None)  # InitializeSharedAudioStream
        finally:
            _OLE32.CoTaskMemFree(sound_format)
        self.buffer = self.client.get(14, _IID_RECORD if loopback else _IID_PLAY)  # GetService
        self.size = c_uint32()
        self.client.call(4, byref(self.size))  # GetBufferSize

    def start(self) -> None:
        self.client.call(10)

    def stop(self) -> None:
        self.client.call(11)

    def fill_with_silence(self) -> None:
        waiting, data = c_uint32(), c_void_p()
        self.client.call(6, byref(waiting))  # GetCurrentPadding
        free = c_uint32(self.size.value - waiting.value)
        if free.value:
            self.buffer.call(3, free, byref(data))  # GetBuffer
            self.buffer.call(4, free, c_uint32(_SILENT))  # ReleaseBuffer

    def next_stamp_error(self) -> float | None:
        """Seconds that the next received packet is ahead of the PC's clock. None if no usable packet is there yet."""
        frames, flags = c_uint32(), c_uint32()
        data, position, stamp = c_void_p(), c_uint64(), c_uint64()
        self.buffer.call(5, byref(frames))  # GetNextPacketSize
        if not frames.value:
            return None
        self.buffer.call(3, byref(data), byref(frames), byref(flags), byref(position), byref(stamp))  # GetBuffer
        self.buffer.call(4, frames)  # ReleaseBuffer
        if flags.value & _STAMP_UNRELIABLE:
            return None
        ticks, per_second = c_int64(), c_int64()
        _KERNEL32.QueryPerformanceCounter(byref(ticks))
        _KERNEL32.QueryPerformanceFrequency(byref(per_second))
        return stamp.value / 1e7 - ticks.value / per_second.value


def output_state() -> tuple[str, bool]:
    """Windows' id of the sound output ("" if there is none), and whether any program is using it right now."""
    try:
        output = _output()
    except OSError as exc:
        if exc.winerror == _NOT_FOUND:
            return "", False
        raise
    raw_id = c_void_p()
    output.call(5, byref(raw_id))  # GetId
    try:
        output_id = ctypes.wstring_at(raw_id)
    finally:
        _OLE32.CoTaskMemFree(raw_id)
    sessions = _open(output, _IID_SESSIONS).get(5)  # GetSessionEnumerator
    count = c_int()
    sessions.call(3, byref(count))  # GetCount
    for i in range(count.value):
        state = c_int()
        sessions.get(4, c_int(i)).call(3, byref(state))  # GetSession, GetState
        if state.value == 1:
            return output_id, True
    return output_id, False


def clock_error() -> float:
    """Seconds that the time stamps of the sound output are ahead of the PC's clock. Takes about a tenth of a second."""
    output = _output()
    player, recorder = _Stream(output), _Stream(output, loopback=True)
    player.fill_with_silence()
    recorder.start()
    player.start()
    errors: list[float] = []
    deadline = time.monotonic() + 0.5
    while len(errors) < 5 and time.monotonic() < deadline:
        player.fill_with_silence()
        error = recorder.next_stamp_error()
        if error is None:
            time.sleep(0.005)
        else:
            errors.append(error)
    player.stop()
    recorder.stop()
    if not errors:
        raise OSError("The sound output sent no packets")
    return statistics.median(errors)


def play_silence() -> None:
    """Play half a second of silence with the shortest period.

    When the period changes, Windows sets the output up again, and its time stamps start from the right time.
    """
    stream = _Stream(_output(), shortest=True)
    stream.fill_with_silence()
    stream.start()
    end = time.monotonic() + 0.5
    while time.monotonic() < end:
        stream.fill_with_silence()
        time.sleep(0.002)
    stream.stop()


def play_alarm() -> None:
    """Play three short beeps and return when they are over. They are made here, so the app needs no sound file."""
    rate, length = 22050, 3800
    beep = [
        int(11000 * math.sin(2 * math.pi * 880 * i / rate) * min(1.0, i / 300, (length - i) / 300)) for i in range(length)
    ]
    samples = (beep + [0] * 2200) * 3
    wav = io.BytesIO()
    with wave.open(wav, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    try:
        winsound.PlaySound(wav.getvalue(), winsound.SND_MEMORY | winsound.SND_NODEFAULT)
    except RuntimeError as exc:
        logger.warning("Could not play the alarm: %s", exc)


def screen_is_free() -> bool:
    """False while a game, a film or a presentation fills the screen. This asks Windows, not the other program."""
    state = c_int()
    result = ctypes.WinDLL("shell32", winmode=0x00000800).SHQueryUserNotificationState(byref(state))
    return result != 0 or state.value in (5, 6, 7)  # accepts notifications, quiet time, app


def apex_is_open() -> bool:
    """Steam notes in the registry which of its programs was started last. Only that note is read, never the game."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            return winreg.QueryValueEx(key, "RunningAppID")[0] == int(APEX_APP_ID)
    except OSError:
        return False


class SoundWatcher(QObject):
    """Keeps the sound output ready for the next recording: checks it between games, repairs it, and reports its state.

    States: "ok", "repaired" (was wrong, works again), "bad" (the next recording will be silent), "waiting" (the bad
    headphones are unplugged), "bad_now" (the running recording is silent), "no_output", "unknown" (could not check).
    """

    checked = Signal(str, str)  # (state, time of the check as HH:MM:SS)

    def __init__(self, recordings_dir: Callable[[], str], parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._recordings_dir = recordings_dir
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._asked = threading.Event()
        self._silence = threading.Event()
        self._state = ""
        self.recording = False
        self._output = ""  # the output that was checked last
        self._used = False  # has any program used the output since then? If not, nothing can have changed.
        self._checked_at = -math.inf
        self._repair_tried_at = -math.inf
        self._apex_was_open = False  # during that repair
        self._bad_output = ""
        self._other_since: float | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="sound-check", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def check_now(self) -> None:
        self._asked.set()
        self._wake.set()

    def report_silence(self) -> None:
        """Steam has recorded nothing but silence for 2 minutes. The game may be quiet, so this alone is no fault."""
        self._silence.set()
        self._wake.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            now = time.monotonic()
            try:
                recording = time.time() - latest_any_recording_mtime(Path(self._recordings_dir())) < 10.0
                self._tick(now, recording)
            except Exception as exc:  # whatever happened, the status must not stay green
                if self._state in ("bad", "waiting") and not self.recording:
                    self._report(self._state, now)  # for example unplugged during the check; the steps still count
                else:
                    if self._state != "unknown":
                        logger.warning("Sound check not possible: %s", exc, exc_info=not isinstance(exc, OSError))
                    self._report("unknown", now)
            self._wake.wait(5.0)
            self._wake.clear()

    def _tick(self, now: float, recording: bool) -> None:
        started, ended = recording and not self.recording, self.recording and not recording
        self.recording = recording
        asked, silence = self._asked.is_set(), self._silence.is_set()
        self._asked.clear()
        self._silence.clear()

        if recording:
            # Steam opened the output when the game started, up to 45 seconds ago. What was wrong then stays wrong.
            if started or asked or silence or self._state == "unknown":  # until one look worked
                # A repair just before came too late if Apex was already open. If Steam did not note that, the silence
                # tells it, 2 to 3 minutes after the start.
                since_repair = now - self._repair_tried_at
                too_late = since_repair < 180.0 and self._apex_was_open or since_repair < 300.0 and silence
                wrong = self._state == "bad_now" or too_late or self._clock_is_wrong()
                self._report("bad_now" if wrong else "ok", now)
            return

        if ended or (self._apex_was_open and not apex_is_open()):
            self._apex_was_open = False

        output, in_use = output_state()
        self._used = self._used or in_use
        replugging = self._state in ("bad", "waiting") and output != self._bad_output
        if replugging:
            self._repair_tried_at = -math.inf  # Steam notices new headphones by itself, so that is never too late
            # Another output, or none, in the meantime does not mean that the headphones work again.
            self._other_since = now if self._other_since is None else self._other_since
            if not output or now - self._other_since < _REPLUG_SEC:
                self._report("waiting", now)
                return
        self._other_since = None
        if not output:
            self._output = ""
            self._report("no_output", now)
            return
        # The fault can start when a program stops using the output, so look at once then. Otherwise once a minute.
        due = self._used and (not in_use or now - self._checked_at >= _CHECK_SEC)
        unsettled = self._state in ("bad", "waiting", "unknown", "bad_now")
        if not (asked or ended or due or unsettled or output != self._output):
            return
        self._output, self._used = output, in_use  # still in use: the fault can start when that ends, so look again
        if not self._clock_is_wrong():
            self._report("ok", now)
        elif (
            self._state in ("bad", "unknown")
            and not asked
            # A repair interrupts all sound for a moment, so during a film it is tried only once.
            and (now - self._repair_tried_at < _CHECK_SEC or not screen_is_free())
        ):
            self._bad_output = output
            self._report("bad", now)
        else:
            self._repair_tried_at, self._apex_was_open = now, apex_is_open()
            logger.info("Sound check: Apex is %sopen during the repair", "" if self._apex_was_open else "not ")
            if self._repair():
                self._report("repaired", now)
            else:
                self._bad_output = output
                self._report("bad", now)

    @staticmethod
    def _clock_is_wrong() -> bool:
        return clock_error() > _ONE_DAY

    def _repair(self) -> bool:
        logger.warning("Sound check: the time stamps of the sound output are wrong, trying to repair them")
        try:
            play_silence()
        except OSError as exc:  # must not hide the fault that was just found
            logger.warning("Sound check: %s", exc)
        if self._clock_is_wrong():
            logger.warning("Sound check: the repair did not work")
            return False
        logger.info("Sound check: repaired")
        return True

    def _report(self, state: str, now: float) -> None:
        if state != self._state:
            logger.info("Sound check: %s", state)
        self._state = state
        self._checked_at = now
        self.checked.emit(state, time.strftime("%H:%M:%S"))
