from __future__ import annotations

import argparse
import ctypes
import getpass
import hashlib
import logging
import os
from pathlib import Path
import sys

# numpy needs only one thread here, and each further one reserves memory. This must be set before numpy is loaded.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
# Force Qt 6's bundled FFmpeg multimedia backend BEFORE QApplication so HEVC clips play natively
os.environ.setdefault("QT_MEDIA_BACKEND", "ffmpeg")

from PySide6.QtCore import QLockFile, QTimer, QUrl
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QDialog, QSystemTrayIcon

from apex_clipper import __version__
from apex_clipper.config import (
    apply_hardware_defaults_to_config,
    config_path,
    default_output_dir,
    is_reparse_point,
    is_unc_or_device_path,
    load_config,
    save_config,
    setup_logging,
)
from apex_clipper.gui import DARK_STYLESHEET, LIGHT_STYLESHEET, FirstRunSetupDialog, MainWindow

_USER_SEED = f"{os.environ.get('USERDOMAIN', '')}\\{getpass.getuser() or 'user'}|{config_path().parent}"
_USER_HASH = hashlib.sha256(_USER_SEED.encode("utf-8", errors="replace")).hexdigest()[:16]
INSTANCE_KEY = f"ApexClipperSingleInstance_v3_{_USER_HASH}"
logger = logging.getLogger("apex_clipper")


def _notify_existing_instance() -> bool:
    sock = QLocalSocket()
    sock.connectToServer(INSTANCE_KEY)
    if sock.waitForConnected(250):
        sock.write(b"SHOW")
        sock.flush()
        sock.waitForBytesWritten(250)
        sock.disconnectFromServer()
        return True
    return False


def _start_instance_server(window: MainWindow) -> QLocalServer:
    QLocalServer.removeServer(INSTANCE_KEY)
    server = QLocalServer(window)
    server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    if not server.listen(INSTANCE_KEY):
        logger.warning("QLocalServer failed to listen on %s: %s", INSTANCE_KEY, server.errorString())

    def _on_conn() -> None:
        while server.hasPendingConnections():
            conn = server.nextPendingConnection()
            if conn is None:
                continue
            conn.waitForReadyRead(150)
            payload = bytes(conn.read(16)).strip()
            conn.close()
            conn.deleteLater()
            if payload == b"SHOW":
                window.restore_window()

    server.newConnection.connect(_on_conn)
    return server


def main(argv: list[str] | None = None) -> int:
    log_file = setup_logging()
    logger.info(
        "Starting ApexClipper v%s (frozen=%s, config=%s, log=%s)",
        __version__,
        getattr(sys, "frozen", False),
        config_path(),
        log_file,
    )
    parser = argparse.ArgumentParser(prog="ApexClipper")
    parser.add_argument("--minimized", action="store_true", help="Start minimized in the Windows system tray")
    parser.add_argument("--smoke-test", default=None, help="Internal verification mode: write log and exit")
    parser.add_argument("--smoke-clip", default=None, help="Optional MP4 clip to verify playback during smoke test")
    args = parser.parse_args(argv)

    if args.smoke_test and os.environ.get("APEX_CLIPPER_ALLOW_SMOKE") != "1":
        logger.warning("Blocked --smoke-test without APEX_CLIPPER_ALLOW_SMOKE=1")
        return 2
    if args.smoke_test:
        smoke_p = Path(args.smoke_test)
        if is_unc_or_device_path(smoke_p) or (smoke_p.exists() and is_reparse_point(smoke_p)):
            logger.warning("Blocked unsafe --smoke-test target path")
            return 2

    if sys.platform == "win32":
        try:
            ctypes.WinDLL("shell32", winmode=0x00000800).SetCurrentProcessExplicitAppUserModelID(
                "ApexClipper.Desktop.App"
            )
        except Exception:
            pass

    app = QApplication(sys.argv)
    app.setApplicationName("ApexClipper")
    app.setApplicationVersion(__version__)
    app.setQuitOnLastWindowClosed(False)
    cfg = load_config()
    app.setStyleSheet(LIGHT_STYLESHEET if cfg.theme == "light" else DARK_STYLESHEET)

    lock_file: QLockFile | None = None
    if not args.smoke_test:
        cfg_dir = config_path().parent
        cfg_dir.mkdir(parents=True, exist_ok=True)
        lock_file = QLockFile(str(cfg_dir / "apex_clipper.lock"))
        lock_file.setStaleLockTime(0)
        if not lock_file.tryLock(100):
            _notify_existing_instance()
            return 0

    start_in_tray = args.minimized and QSystemTrayIcon.isSystemTrayAvailable()
    if not args.smoke_test and not start_in_tray and not cfg.first_run_completed:
        setup_dlg = FirstRunSetupDialog(
            cfg.recordings_dir,
            is_first_run=True,
            initial_allow_hw=cfg.allow_hardware_detection,
        )
        if setup_dlg.exec() == QDialog.DialogCode.Accepted:
            chosen = setup_dlg.selected_dir()
            if chosen:
                cfg.recordings_dir = chosen
                cfg.output_dir = default_output_dir(chosen)
            cfg.allow_hardware_detection = setup_dlg.allow_hardware_detection()
            if cfg.allow_hardware_detection:
                apply_hardware_defaults_to_config(cfg)
        cfg.first_run_completed = True
        save_config(cfg)

    window = MainWindow(
        cfg,
        start_worker=not bool(args.smoke_test),
        defer_initial_load=bool(start_in_tray and not args.smoke_test),
    )
    _server = None if args.smoke_test else _start_instance_server(window)
    window.set_instance_server(_server)
    app.aboutToQuit.connect(window.shutdown_for_quit)

    if args.smoke_test:
        import imageio_ffmpeg
        from apex_clipper.detector import ApexDetector
        from apex_clipper.steam import detect_video_devices

        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        det = ApexDetector(allow_hardware_probe=cfg.allow_hardware_detection)
        det.ensure_ocr()
        devs = detect_video_devices(allow_hardware_probe=cfg.allow_hardware_detection)
        clip_ok = "skipped"
        if args.smoke_clip and Path(args.smoke_clip).exists():
            window.player.setSource(QUrl.fromLocalFile(args.smoke_clip))

        def _finish_smoke() -> None:
            nonlocal clip_ok
            if args.smoke_clip and Path(args.smoke_clip).exists():
                clip_ok = (
                    f"duration_ms={window.player.duration()} "
                    f"error={window.player.error()} ({window.player.errorString()})"
                )
            lines = [
                "SMOKE TEST OK",
                f"version={__version__}",
                f"frozen={getattr(sys, 'frozen', False)}",
                f"ffmpeg={ffmpeg_exe}",
                f"ffmpeg_exists={Path(ffmpeg_exe).exists()}",
                f"templates_loaded={len(det._templates)}",
                f"devices_detected={len(devs)}",
                f"detector_ocr_ready={det._ocr is not None}",
                f"tray_visible={window.tray.isVisible()}",
                f"clip_check={clip_ok}",
            ]
            Path(args.smoke_test).write_text("\n".join(lines) + "\n", encoding="utf-8")
            window.quit_app()

        QTimer.singleShot(1800, _finish_smoke)
        return app.exec()

    if not start_in_tray:
        window.show()

    try:
        return app.exec()
    finally:
        if lock_file is not None:
            lock_file.unlock()


if __name__ == "__main__":
    raise SystemExit(main())
