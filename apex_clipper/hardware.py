from __future__ import annotations

from dataclasses import dataclass
import ctypes
from ctypes import wintypes
from functools import lru_cache
import logging
import os
from pathlib import Path
import platform
import re
import shutil
import sys

logger = logging.getLogger("apex_clipper")

_SKIP_ADAPTER_TOKENS = ("microsoft basic", "virtual", "parsec", "idd", "remote display")
_INTEGRATED_GPU_TOKENS = (
    "uhd graphics",
    "hd graphics",
    "iris",
    "radeon(tm) graphics",
    "arc(tm) graphics",
    "arc(tm) 130",
    "arc(tm) 140",
    "vega ",
)
_INTEGRATED_GPU_RE = re.compile(r"\bradeon(?:\(tm\))?\s+[678]\d0m\b", re.IGNORECASE)
_NO_HW_ENCODER_TOKENS = (
    "gt 1030",
    "mx110",
    "mx130",
    "mx150",
    "mx230",
    "mx250",
    "mx330",
    "mx350",
    "mx450",
    "rx 6400",
    "rx 6500",
)
_DXGI_ADAPTER_FLAG_SOFTWARE = 0x2
_DXGI_ERROR_NOT_FOUND = 0x887A0002


def _looks_like_integrated_gpu(name: str) -> bool:
    low = (name or "").lower()
    return any(tok in low for tok in _INTEGRATED_GPU_TOKENS) or bool(_INTEGRATED_GPU_RE.search(name or ""))


@dataclass(frozen=True)
class GpuAdapterInfo:
    index: int
    name: str
    vendor_id: int
    dedicated_vram_mb: int
    is_discrete: bool


@dataclass(frozen=True)
class HardwareProfile:
    gpu_name: str = ""
    gpu_vendor_id: int = 0
    gpu_vram_mb: int = 0
    gpu_adapter_index: int = -1
    has_hardware_gpu: bool = False
    is_discrete_gpu: bool = False
    cpu_name: str = ""
    cpu_threads: int = 4
    ram_gb: float = 8.0
    screen_width: int = 1920
    screen_height: int = 1080
    screen_refresh_hz: int = 60
    free_disk_gb: float | None = None

    @property
    def has_hardware_encoder(self) -> bool:
        """Return False for CPU-only PCs and discrete GPUs known to lack hardware video encoders."""
        if not self.has_hardware_gpu:
            return False
        low = (self.gpu_name or "").lower()
        return not any(tok in low for tok in _NO_HW_ENCODER_TOKENS)

    @property
    def gpu_tier(self) -> str:
        """Classify graphics capability: 'high', 'mid', 'entry', or 'cpu_only'."""
        if not self.has_hardware_gpu:
            return "cpu_only"
        if self.is_discrete_gpu and not _looks_like_integrated_gpu(self.gpu_name) and self.gpu_vram_mb >= 7500:
            return "high"
        if self.is_discrete_gpu and not _looks_like_integrated_gpu(self.gpu_name) and self.gpu_vram_mb >= 3500:
            return "mid"
        return "entry"

    def short_summary(self) -> str:
        parts: list[str] = []
        if self.has_hardware_gpu and self.gpu_name:
            if self.gpu_vram_mb >= 1024:
                vram_gb = round(self.gpu_vram_mb / 1024.0)
                parts.append(f"{self.gpu_name} ({vram_gb} GB VRAM)")
            else:
                parts.append(self.gpu_name)
        else:
            parts.append("No dedicated GPU detected")
        parts.append(f"{self.cpu_threads} CPU threads")
        if self.ram_gb > 0:
            parts.append(f"{int(round(self.ram_gb))} GB RAM")
        if self.screen_width > 0 and self.screen_height > 0:
            hz = f" @ {self.screen_refresh_hz} Hz" if self.screen_refresh_hz > 0 else ""
            parts.append(f"{self.screen_width}×{self.screen_height}{hz}")
        if self.free_disk_gb is not None:
            parts.append(f"{int(round(self.free_disk_gb))} GB free")
        return " · ".join(parts)


def enumerate_dxgi_adapters_detailed() -> list[GpuAdapterInfo]:
    """Enumerate Windows DXGI hardware adapters with exact VRAM and index matching FFmpeg d3d11va."""
    if sys.platform != "win32":
        return []

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_uint32),
            ("Data2", ctypes.c_uint16),
            ("Data3", ctypes.c_uint16),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class LUID(ctypes.Structure):
        _fields_ = [("LowPart", ctypes.c_uint32), ("HighPart", ctypes.c_int32)]

    class DXGI_ADAPTER_DESC1(ctypes.Structure):
        _fields_ = [
            ("Description", ctypes.c_wchar * 128),
            ("VendorId", ctypes.c_uint32),
            ("DeviceId", ctypes.c_uint32),
            ("SubSysId", ctypes.c_uint32),
            ("Revision", ctypes.c_uint32),
            ("DedicatedVideoMemory", ctypes.c_size_t),
            ("DedicatedSystemMemory", ctypes.c_size_t),
            ("SharedSystemMemory", ctypes.c_size_t),
            ("AdapterLuid", LUID),
            ("Flags", ctypes.c_uint32),
        ]

    iid_factory1 = GUID(
        0x770AAE78,
        0xF26F,
        0x4DBA,
        (ctypes.c_ubyte * 8)(0xA8, 0x29, 0x25, 0x3C, 0x83, 0xD1, 0xB3, 0x87),
    )

    adapters: list[GpuAdapterInfo] = []
    factory = ctypes.c_void_p()
    try:
        dxgi = ctypes.WinDLL("dxgi", winmode=0x00000800)
        create_fn = dxgi.CreateDXGIFactory1
        create_fn.argtypes = [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
        create_fn.restype = ctypes.c_uint32
        hr = create_fn(ctypes.byref(iid_factory1), ctypes.byref(factory))
        if hr != 0 or not factory.value:
            return []

        vtbl = ctypes.cast(factory, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        release_factory = ctypes.WINFUNCTYPE(ctypes.c_uint32, ctypes.c_void_p)(vtbl[2])
        enum_adapters1 = ctypes.WINFUNCTYPE(
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_void_p),
        )(vtbl[12])

        try:
            for idx in range(16):
                adapter = ctypes.c_void_p()
                hr_a = enum_adapters1(factory, idx, ctypes.byref(adapter))
                if hr_a == _DXGI_ERROR_NOT_FOUND or hr_a != 0 or not adapter.value:
                    break
                a_vtbl = ctypes.cast(adapter, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
                release_adapter = ctypes.WINFUNCTYPE(ctypes.c_uint32, ctypes.c_void_p)(a_vtbl[2])
                get_desc1 = ctypes.WINFUNCTYPE(
                    ctypes.c_uint32,
                    ctypes.c_void_p,
                    ctypes.POINTER(DXGI_ADAPTER_DESC1),
                )(a_vtbl[10])
                try:
                    desc = DXGI_ADAPTER_DESC1()
                    if get_desc1(adapter, ctypes.byref(desc)) == 0:
                        name = str(desc.Description).strip()
                        low = name.lower()
                        is_sw = bool(desc.Flags & _DXGI_ADAPTER_FLAG_SOFTWARE)
                        if not name or is_sw or any(tok in low for tok in _SKIP_ADAPTER_TOKENS):
                            continue
                        vram_mb = int(desc.DedicatedVideoMemory // (1024 * 1024))
                        vendor = int(desc.VendorId)
                        looks_igpu = _looks_like_integrated_gpu(name)
                        is_discrete = (vram_mb >= 1536) and not looks_igpu
                        adapters.append(
                            GpuAdapterInfo(
                                index=idx,
                                name=name,
                                vendor_id=vendor,
                                dedicated_vram_mb=vram_mb,
                                is_discrete=is_discrete,
                            )
                        )
                finally:
                    release_adapter(adapter)
        finally:
            release_factory(factory)
    except Exception as exc:
        logger.debug("Detailed DXGI enumeration failed: %s", exc)
        return []
    return adapters


def _detect_cpu_name() -> str:
    # Privacy: CPU brand string is unused for hardware tuning; skip HKLM Registry read
    return ""


def _detect_ram_gb() -> float:
    if sys.platform == "win32":
        class _MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", wintypes.DWORD),
                ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_uint64),
                ("ullAvailPhys", ctypes.c_uint64),
                ("ullTotalPageFile", ctypes.c_uint64),
                ("ullAvailPageFile", ctypes.c_uint64),
                ("ullTotalVirtual", ctypes.c_uint64),
                ("ullAvailVirtual", ctypes.c_uint64),
                ("ullAvailExtendedVirtual", ctypes.c_uint64),
            ]

        try:
            ms = _MEMORYSTATUSEX()
            ms.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            k32 = ctypes.WinDLL("kernel32", winmode=0x00000800)
            if k32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                return round(ms.ullTotalPhys / (1024 ** 3), 1)
        except Exception:
            pass
    return 8.0


def _detect_primary_display() -> tuple[int, int, int]:
    """Return physical (width, height, refresh_hz) of the primary display, unaffected by DPI scaling."""
    if sys.platform == "win32":
        class _DEVMODEW(ctypes.Structure):
            _fields_ = [
                ("dmDeviceName", wintypes.WCHAR * 32),
                ("dmSpecVersion", wintypes.WORD),
                ("dmDriverVersion", wintypes.WORD),
                ("dmSize", wintypes.WORD),
                ("dmDriverExtra", wintypes.WORD),
                ("dmFields", wintypes.DWORD),
                ("dmPositionX", wintypes.LONG),
                ("dmPositionY", wintypes.LONG),
                ("dmDisplayOrientation", wintypes.DWORD),
                ("dmDisplayFixedOutput", wintypes.DWORD),
                ("dmColor", ctypes.c_short),
                ("dmDuplex", ctypes.c_short),
                ("dmYResolution", ctypes.c_short),
                ("dmTTOption", ctypes.c_short),
                ("dmCollate", ctypes.c_short),
                ("dmFormName", wintypes.WCHAR * 32),
                ("dmLogPixels", wintypes.WORD),
                ("dmBitsPerPel", wintypes.DWORD),
                ("dmPelsWidth", wintypes.DWORD),
                ("dmPelsHeight", wintypes.DWORD),
                ("dmDisplayFlags", wintypes.DWORD),
                ("dmDisplayFrequency", wintypes.DWORD),
                ("dmICMMethod", wintypes.DWORD),
                ("dmICMIntent", wintypes.DWORD),
                ("dmMediaType", wintypes.DWORD),
                ("dmDitherType", wintypes.DWORD),
                ("dmReserved1", wintypes.DWORD),
                ("dmReserved2", wintypes.DWORD),
                ("dmPanningWidth", wintypes.DWORD),
                ("dmPanningHeight", wintypes.DWORD),
            ]

        class _DISPLAY_DEVICEW(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("DeviceName", wintypes.WCHAR * 32),
                ("DeviceString", wintypes.WCHAR * 128),
                ("StateFlags", wintypes.DWORD),
                ("DeviceID", wintypes.WCHAR * 128),
                ("DeviceKey", wintypes.WCHAR * 128),
            ]

        ENUM_CURRENT_SETTINGS = 0xFFFFFFFF
        DISPLAY_DEVICE_ACTIVE = 0x00000001
        try:
            u32 = ctypes.WinDLL("user32", winmode=0x00000800)
            u32.EnumDisplayDevicesW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(_DISPLAY_DEVICEW), wintypes.DWORD]
            u32.EnumDisplayDevicesW.restype = wintypes.BOOL
            u32.EnumDisplaySettingsW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(_DEVMODEW)]
            u32.EnumDisplaySettingsW.restype = wintypes.BOOL

            candidates: list[tuple[int, int, int]] = []
            for idx in range(16):
                dd = _DISPLAY_DEVICEW()
                dd.cb = ctypes.sizeof(_DISPLAY_DEVICEW)
                if not u32.EnumDisplayDevicesW(None, idx, ctypes.byref(dd), 0):
                    break
                if not (dd.StateFlags & DISPLAY_DEVICE_ACTIVE):
                    continue
                dm = _DEVMODEW()
                dm.dmSize = ctypes.sizeof(_DEVMODEW)
                if u32.EnumDisplaySettingsW(dd.DeviceName, ENUM_CURRENT_SETTINGS, ctypes.byref(dm)):
                    w = int(dm.dmPelsWidth)
                    h = int(dm.dmPelsHeight)
                    hz = int(dm.dmDisplayFrequency)
                    if w > 0 and h > 0:
                        # Normalize portrait displays so long_edge x short_edge reflects landscape gaming size
                        candidates.append((max(w, h), min(w, h), hz))

            if candidates:
                # Pick highest-refresh gaming monitor (tie-break by pixel count)
                return max(candidates, key=lambda d: (d[2], d[0] * d[1]))

            dm = _DEVMODEW()
            dm.dmSize = ctypes.sizeof(_DEVMODEW)
            if u32.EnumDisplaySettingsW(None, ENUM_CURRENT_SETTINGS, ctypes.byref(dm)):
                w = int(dm.dmPelsWidth)
                h = int(dm.dmPelsHeight)
                hz = int(dm.dmDisplayFrequency)
                if w > 0 and h > 0:
                    return max(w, h), min(w, h), hz
        except Exception:
            pass
    return 1920, 1080, 60


def free_disk_space_gb(target_path: str | Path | None) -> float | None:
    """Return free disk space in GB for target_path (walking up to nearest existing parent)."""
    if not target_path:
        return None
    p = Path(target_path)
    try:
        while not p.exists() and p != p.parent:
            p = p.parent
        if not p.exists():
            return None
        usage = shutil.disk_usage(p)
        return round(usage.free / (1024 ** 3), 1)
    except OSError:
        return None


@lru_cache(maxsize=1)
def _detect_base_hardware() -> HardwareProfile:
    adapters = enumerate_dxgi_adapters_detailed()
    best: GpuAdapterInfo | None = None
    if adapters:
        # Prefer discrete GPU with highest dedicated VRAM; ties preserve lower DXGI index
        best = max(adapters, key=lambda a: (1 if a.is_discrete else 0, a.dedicated_vram_mb, -a.index))

    w, h, hz = _detect_primary_display()
    return HardwareProfile(
        gpu_name=best.name if best else "",
        gpu_vendor_id=best.vendor_id if best else 0,
        gpu_vram_mb=best.dedicated_vram_mb if best else 0,
        gpu_adapter_index=best.index if best else -1,
        has_hardware_gpu=best is not None,
        is_discrete_gpu=best.is_discrete if best else False,
        cpu_name=_detect_cpu_name(),
        cpu_threads=max(1, int(os.cpu_count() or 4)),
        ram_gb=_detect_ram_gb(),
        screen_width=w,
        screen_height=h,
        screen_refresh_hz=hz,
        free_disk_gb=None,
    )


def clear_hardware_cache() -> None:
    """Clear in-memory cached hardware details (called when user revokes hardware check permission)."""
    _detect_base_hardware.cache_clear()


def detect_hardware(recordings_dir: str | Path | None = None) -> HardwareProfile:
    """Detect local PC hardware specs (cached base specs + live free disk space on recordings_dir)."""
    base = _detect_base_hardware()
    free_gb = free_disk_space_gb(recordings_dir) if recordings_dir else None
    if free_gb is None:
        return base
    return HardwareProfile(
        gpu_name=base.gpu_name,
        gpu_vendor_id=base.gpu_vendor_id,
        gpu_vram_mb=base.gpu_vram_mb,
        gpu_adapter_index=base.gpu_adapter_index,
        has_hardware_gpu=base.has_hardware_gpu,
        is_discrete_gpu=base.is_discrete_gpu,
        cpu_name=base.cpu_name,
        cpu_threads=base.cpu_threads,
        ram_gb=base.ram_gb,
        screen_width=base.screen_width,
        screen_height=base.screen_height,
        screen_refresh_hz=base.screen_refresh_hz,
        free_disk_gb=free_gb,
    )


def recommend_auto_decode_workers(hw: HardwareProfile, decode_device: str = "auto") -> int:
    """Compute optimal parallel FFmpeg decode worker count for the user's real GPU/CPU/RAM."""
    dev = (decode_device or "auto").strip().lower()
    if dev == "cpu" or not hw.has_hardware_gpu:
        if hw.cpu_threads >= 16 and hw.ram_gb >= 16:
            return 4
        if hw.cpu_threads >= 8 and hw.ram_gb >= 8:
            return 2
        return 1

    # Hardware GPU decode
    if hw.gpu_tier in ("high", "mid") and hw.cpu_threads >= 8 and hw.ram_gb >= 12:
        return 4
    if hw.cpu_threads >= 4 and hw.ram_gb >= 8:
        return 2
    return 1


def recommend_app_defaults(hw: HardwareProfile) -> dict[str, object]:
    """Recommend Apex Clipper detection & clipping defaults tailored to the detected PC hardware."""
    if not hw.has_hardware_gpu:
        decode_device = "cpu"
    elif hw.is_discrete_gpu and hw.gpu_adapter_index > 0:
        # On dual-GPU laptops (iGPU=0, dGPU=1), select the discrete GPU explicitly
        decode_device = f"d3d11va:{hw.gpu_adapter_index}"
    else:
        decode_device = "auto"

    # Accurate mode needs either hardware GPU decode or a strong multi-core CPU with enough RAM
    speed_mode = "accurate" if (hw.has_hardware_gpu or (hw.cpu_threads >= 8 and hw.ram_gb >= 12)) else "turbo"
    auto_workers = recommend_auto_decode_workers(hw, decode_device)

    # Sample rate (fps): 1.0 fps on mid/high or capable entry PCs; 0.5 fps on low-spec/CPU-only PCs
    # (Apex banners last ~2.5-4s, so 0.5 fps halves CPU/OCR load while still catching fights reliably)
    if hw.gpu_tier in ("high", "mid") or (hw.has_hardware_gpu and hw.cpu_threads >= 6 and hw.ram_gb >= 8):
        fps = 1.0
    else:
        fps = 0.5

    speed_lbl = "Accurate" if speed_mode == "accurate" else "Turbo"
    if decode_device == "cpu":
        dev_lbl = "CPU Only"
    elif decode_device.startswith("d3d11va:"):
        dev_lbl = f"GPU {decode_device.split(':', 1)[1]} (D3D11)"
    else:
        dev_lbl = "Auto GPU (D3D11)"
    w_lbl = f"{auto_workers} worker{'s' if auto_workers != 1 else ''}"
    summary = f"{speed_lbl} · {dev_lbl} · {w_lbl} · {fps:g} fps" if speed_mode == "accurate" else f"{speed_lbl} · {dev_lbl}"

    return {
        "decode_device": decode_device,
        "speed_mode": speed_mode,
        "decode_workers": 0,  # 0 = Auto (resolves to auto_workers at runtime)
        "resolved_workers": auto_workers,
        "fps": fps,
        "summary": summary,
    }
