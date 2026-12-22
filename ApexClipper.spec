# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all, collect_dynamic_libs

ro_datas, ro_bins, ro_hidden = collect_all("rapidocr_onnxruntime")
ort_bins = collect_dynamic_libs("onnxruntime")
ff_datas, ff_bins, ff_hidden = collect_all("imageio_ffmpeg")

a = Analysis(
    ["run_app.py"],
    pathex=[],
    binaries=ro_bins + ort_bins + ff_bins,
    datas=ro_datas + ff_datas + [
        ("apex_clipper/assets/icon.png", "apex_clipper/assets"),
        ("apex_clipper/assets/icon.ico", "apex_clipper/assets"),
        ("apex_clipper/assets/check_white.png", "apex_clipper/assets"),
        ("apex_clipper/assets/combo_arrow_dark.png", "apex_clipper/assets"),
        ("apex_clipper/assets/combo_arrow_light.png", "apex_clipper/assets"),
        ("apex_clipper/assets/templates", "apex_clipper/assets/templates"),
    ],
    hiddenimports=ro_hidden + ff_hidden,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "PySide6.QtWebEngineCore",
        "PySide6.QtWebEngineWidgets",
        "PySide6.QtPdf",
        "PySide6.Qt3DCore",
        "onnxruntime.transformers",
        "onnxruntime.quantization",
        "onnxruntime.tools",
    ],
    noarchive=False,
)

# Trim unused binaries/plugins, translations, and stale Conda UCRT stubs (~110+ MB saved)
_DROP_BIN_PREFIXES = (
    "opencv_videoio_ffmpeg",
    "opengl32sw.dll",
    "qpdf.dll",
    "qt6pdf.dll",
    "qtvirtualkeyboardplugin.dll",
    "qt6virtualkeyboard.dll",
    "qt6quick.dll",
    "qt6qml",
    "qt6opengl.dll",
    "qt6svg.dll",
    "qdirect2d.dll",
    "windowsmediaplugin.dll",
    "_avif",
    "ucrtbase.dll",
    "api-ms-win-",
    "qtiff.dll",
    "qwebp.dll",
    "qgif.dll",
    "qicns.dll",
    "qtga.dll",
    "qwbmp.dll",
    "qsvg",
    "qminimal.dll",
    "qoffscreen.dll",
    "qtuiotouchplugin.dll",
    "qopensslbackend.dll",
    "qschannelbackend.dll",
    "qcertonlybackend.dll",
    "libcrypto-3",
    "libssl-3",
)


def _keep_binary(entry) -> bool:
    name = entry[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    return not any(name.startswith(pref) for pref in _DROP_BIN_PREFIXES)


def _keep_data(entry) -> bool:
    rel = entry[0].replace("\\", "/").lower()
    if "pyside6/translations/" in rel:
        return False
    if rel.endswith("ch_ppocr_mobile_v2.0_cls_infer.onnx"):
        return False
    return True


a.binaries = [b for b in a.binaries if _keep_binary(b)]
a.datas = [d for d in a.datas if _keep_data(d)]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="ApexClipper",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon="apex_clipper/assets/icon.ico",
    version="version_info.txt",
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="ApexClipper",
)
