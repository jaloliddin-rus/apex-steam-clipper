from __future__ import annotations

from collections import Counter
import ctypes
from ctypes import wintypes
from dataclasses import replace
from datetime import datetime
import json
import logging
import math
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time

from PySide6.QtCore import QEvent, QEventLoop, QFile, QMimeData, QSignalBlocker, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QCloseEvent, QColor, QFontMetrics, QGuiApplication, QIcon, QImage, QKeySequence, QPainter, QPixmap, QShortcut
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractSlider,
    QAbstractSpinBox,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QStyle,
    QSystemTrayIcon,
    QTabBar,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from apex_clipper import __version__
from apex_clipper.cache import SessionCache, StarredClips
from apex_clipper.clip_info import recording_label, recording_start
from apex_clipper.clip_widgets import DARK_RULES, LIGHT_RULES, Clip, ClipItem, ClipList, SeekBar
from apex_clipper.config import (
    AppConfig,
    apply_hardware_defaults_to_config,
    asset_path,
    default_output_dir,
    default_recordings_dir,
    is_autostart_enabled,
    is_reparse_point,
    is_unc_or_device_path,
    save_config,
    set_autostart_enabled,
    write_text_atomic,
)
from apex_clipper.hardware import clear_hardware_cache, detect_hardware, recommend_app_defaults, recommend_auto_decode_workers
from apex_clipper.sound import SoundWatcher, play_alarm, screen_is_free
from apex_clipper.steam import (
    FolderValidationResult,
    SteamSession,
    detect_video_devices,
    discover_sessions_in_path,
    export_share_clip,
    extract_thumbnail,
    probe_duration_sec,
    probe_no_sound,
    terminate_active_ffmpeg,
    validate_recordings_folder,
)
from apex_clipper.steam_config import (
    AUDIO_GAME_ONLY,
    AUDIO_OPTIONS,
    EXPORT_CODEC_DEFAULT,
    EXPORT_CODEC_OPTIONS,
    MAX_FPS_OPTIONS,
    MIN_BACKGROUND_MINUTES,
    MODE_BACKGROUND,
    MODE_LABELS,
    MODE_MANUAL,
    MODE_OFF,
    QUALITY_PRESETS,
    SteamAccount,
    SteamGameRecordingSettings,
    SteamRunningError,
    VALID_QUALITY_KEYS,
    VIDEO_MAX_HEIGHTS,
    VdfParseError,
    changed_recording_fields,
    check_steam_write_ready,
    disk_use_label,
    is_steam_running,
    list_steam_accounts,
    read_game_recording_settings,
    recommend_steam_recording_settings,
    recording_gb_per_hour,
    write_game_recording_settings,
)
from apex_clipper.worker import WatcherWorker, _plain_count, _plain_duration

logger = logging.getLogger("apex_clipper")


def _image_rule(name: str) -> str:
    path = asset_path(name)
    return f'image: url("{path.as_posix()}");' if path.exists() else ""


_CHECK_ICON_RULE = _image_rule("check_white.png")

DARK_STYLESHEET = """
QMainWindow, QDialog, QWidget {
    background-color: #121418;
    color: #e8edf5;
    font-family: "Segoe UI", sans-serif;
    font-size: 13px;
}
QFrame#HeaderBar {
    background-color: #181b22;
    border-bottom: 1px solid #262b36;
}
QFrame#HeaderBar QLabel {
    background-color: transparent;
}
QTabWidget::pane {
    border: none;
    background-color: #121418;
}
QTabBar::tab {
    background-color: #181b22;
    color: #94a3b8;
    padding: 9px 20px;
    border: none;
    border-bottom: 2px solid transparent;
    font-weight: 600;
}
QTabBar::tab:selected {
    color: #f8fafc;
    border-bottom: 2px solid #d32f3c;
}
QTabBar::tab:hover:!selected {
    color: #cbd5e1;
}
QListWidget, QTableWidget {
    background-color: #161920;
    border: 1px solid #252a34;
    border-radius: 8px;
    outline: none;
    gridline-color: #222733;
}
QHeaderView::section {
    background-color: #1b1f28;
    color: #94a3b8;
    border: none;
    border-bottom: 1px solid #262b36;
    padding: 7px 10px;
    font-weight: 600;
}
QTableWidget::item {
    padding: 6px 8px;
}
QTableWidget::item:selected {
    background-color: #262c3a;
    color: #f8fafc;
}
QListWidget::item {
    background-color: #1b1f28;
    color: #e8edf5;
    border: 1px solid #252a34;
    border-radius: 6px;
    padding: 8px;
    margin: 3px 2px;
}
QListWidget::item:selected,
QListWidget::item:selected:active,
QListWidget::item:selected:!active {
    background-color: #272d3b;
    color: #f8fafc;
    border: 1px solid #d32f3c;
}
QListWidget::item:hover:!selected {
    background-color: #202530;
}
QPushButton {
    background-color: #232834;
    color: #e8edf5;
    border: 1px solid #313847;
    border-radius: 6px;
    padding: 6px 14px;
    font-weight: 600;
}
QPushButton:hover:enabled {
    background-color: #2d3444;
    border-color: #444e63;
}
QPushButton:pressed:enabled {
    background-color: #1d222c;
}
QPushButton:disabled {
    background-color: #1a1d24;
    color: #525c70;
    border-color: #232732;
}
QPushButton#PrimaryBtn {
    background-color: #d32f3c;
    border-color: #d32f3c;
    color: #ffffff;
}
QPushButton#PrimaryBtn:hover:enabled {
    background-color: #b92834;
}
QPushButton#PrimaryBtn:disabled {
    background-color: #2f1f24;
    border-color: #43292f;
    color: #927a80;
}
QPushButton#SteamApplyBtn {
    background-color: #2563eb;
    border-color: #2563eb;
    color: #ffffff;
}
QPushButton#SteamApplyBtn:hover:enabled {
    background-color: #1d4ed8;
}
QPushButton#SteamApplyBtn:disabled {
    background-color: #1e293b;
    border-color: #283548;
    color: #64748b;
}
QLabel#SettingsStatus {
    color: #22c55e;
    font-weight: 600;
}
QLabel#SettingsStatus[warn="true"] {
    color: #fbbf24;
}
QPushButton#DangerBtn {
    background-color: #3a1d22;
    border-color: #7f2933;
    color: #fca5a5;
}
QPushButton#DangerBtn:hover:enabled {
    background-color: #52232b;
}
QPushButton#DangerBtn:disabled {
    background-color: #26181b;
    border-color: #3d2227;
    color: #6f555a;
}
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {
    background-color: #1b1f28;
    border: 1px solid #2d3444;
    border-radius: 6px;
    padding: 6px 10px;
    color: #f1f5f9;
}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus, QToolButton#InfoBtn:focus {
    border-color: #3b82f6;
}
QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled {
    background-color: #14171d;
    border-color: #222631;
    color: #5a657a;
}
QComboBox::drop-down {
    border: none;
    width: 26px;
}
QComboBox::down-arrow {
    __COMBO_ARROW__
    width: 12px;
    height: 12px;
}
QComboBox QAbstractItemView {
    background-color: #1b1f28;
    color: #f1f5f9;
    selection-background-color: #2d3444;
    border: 1px solid #313847;
}
QProgressBar {
    background-color: #232834;
    border: none;
    border-radius: 4px;
    height: 8px;
    text-align: center;
}
QProgressBar::chunk {
    background-color: #3b82f6;
    border-radius: 4px;
}
QSlider::groove:horizontal {
    height: 5px;
    background: #2b3140;
    border-radius: 2px;
}
QSlider::handle:horizontal {
    background: #d32f3c;
    width: 13px;
    height: 13px;
    margin: -4px 0;
    border-radius: 6px;
}
QSlider::sub-page:horizontal {
    background: #d32f3c;
    border-radius: 2px;
}
QSlider::handle:horizontal:disabled, QSlider::sub-page:horizontal:disabled {
    background: #475569;
}
QCheckBox {
    spacing: 8px;
    padding: 4px 0;
}
QCheckBox:disabled {
    color: #5a657a;
}
QCheckBox::indicator, QTableWidget::indicator {
    width: 15px;
    height: 15px;
    border: 1px solid #475569;
    border-radius: 3px;
    background-color: #1b1f28;
}
QCheckBox::indicator:checked, QTableWidget::indicator:checked {
    background-color: #d32f3c;
    border-color: #d32f3c;
    __CHECK_ICON__
}
QCheckBox::indicator:disabled, QTableWidget::indicator:disabled {
    background-color: #14171d;
    border-color: #2c3342;
}
QCheckBox::indicator:checked:disabled, QTableWidget::indicator:checked:disabled {
    background-color: #475569;
    border-color: #475569;
    __CHECK_ICON__
}
QToolButton#InfoBtn {
    background-color: #202530;
    color: #94a3b8;
    border: 1px solid #313847;
    border-radius: 10px;
    font-size: 11px;
    font-weight: 700;
    min-width: 20px;
    max-width: 20px;
    min-height: 20px;
    max-height: 20px;
    padding: 0px;
}
QToolButton#InfoBtn:hover {
    background-color: #2d3444;
    border-color: #d32f3c;
    color: #f8fafc;
}
QToolTip {
    background-color: #1f2430;
    color: #f1f5f9;
    border: 1px solid #3c4559;
    border-radius: 5px;
    padding: 6px 8px;
    font-size: 12px;
}
QFrame#StepBar {
    background-color: #161920;
    border: 1px solid #252a34;
    border-radius: 8px;
}
QLabel#StepPill {
    border-radius: 6px;
    padding: 5px 10px;
    font-size: 12px;
    font-weight: 600;
}
QLabel#StepPill[stepState="done"] {
    background-color: #142c22;
    border: 1px solid #22c55e;
    color: #86efac;
}
QLabel#StepPill[stepState="active"] {
    background-color: #17264a;
    border: 1px solid #3b82f6;
    color: #ffffff;
}
QLabel#StepPill[stepState="pending"] {
    background-color: #1b1f28;
    border: 1px solid #282e3b;
    color: #64748b;
}
QLabel#StepArrow {
    background-color: transparent;
    color: #475569;
    font-weight: 700;
}
QPushButton#SuccessBtn {
    background-color: #15803d;
    border-color: #22c55e;
    color: #ffffff;
}
QPushButton#SuccessBtn:hover:enabled {
    background-color: #16a34a;
}
QPushButton#WatchToggleOn {
    background-color: #152b22;
    border-color: #22c55e;
    color: #86efac;
}
QPushButton#WatchToggleOn:hover:enabled {
    background-color: #1c3a2d;
}
QPushButton#WarnBtn {
    background-color: #2b2212;
    border-color: #f59e0b;
    color: #fcd34d;
}
QPushButton#WarnBtn:hover:enabled {
    background-color: #3a2e18;
}
QPushButton#WatchToggleOff {
    background-color: #232834;
    border-color: #475569;
    color: #94a3b8;
}
QPushButton#WatchToggleOff:hover:enabled {
    background-color: #2d3444;
}
QScrollArea#SettingsScroll {
    border: none;
    background-color: transparent;
}
QPushButton#StepControlBtn {
    background-color: #30394a;
    color: #ffffff;
    border: 1px solid #59677f;
    border-radius: 6px;
    padding: 0px;
    font-size: 17px;
    font-weight: 700;
}
QPushButton#StepControlBtn:hover:enabled {
    background-color: #3b465b;
    border-color: #3b82f6;
}
QPushButton#StepControlBtn:disabled {
    background-color: #1a1d24;
    color: #475569;
    border-color: #262b36;
}
QScrollBar:vertical {
    background: #1b1f28;
    width: 12px;
    margin: 2px;
    border: none;
}
QScrollBar::handle:vertical {
    background: #4b5568;
    min-height: 28px;
    border-radius: 5px;
}
QScrollBar::handle:vertical:hover {
    background: #718096;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
    border: none;
}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
    background: transparent;
}
QFrame#SetupCard, QFrame#SteamCard {
    background-color: #161920;
    border: 1px solid #262c38;
    border-radius: 8px;
}
QWidget#FieldWrap,
QFrame#SetupCard QLabel,
QFrame#SetupCard QCheckBox,
QFrame#SteamCard QLabel,
QFrame#SteamCard QCheckBox {
    background-color: transparent;
}
QFrame#ValidationBox {
    border-radius: 8px;
    border: 1px solid #2d3444;
    background-color: #181c24;
}
QFrame#ValidationBox[valState="valid"] {
    background-color: #13281e;
    border: 1px solid #22c55e;
}
QFrame#ValidationBox[valState="info"] {
    background-color: #142234;
    border: 1px solid #38bdf8;
}
QFrame#ValidationBox[valState="warn"] {
    background-color: #2b2212;
    border: 1px solid #f59e0b;
}
QFrame#ValidationBox[valState="error"] {
    background-color: #2e171b;
    border: 1px solid #ef4444;
}
QFrame#SteamBanner {
    background-color: #2b2112;
    border-bottom: 1px solid #854d0e;
}
QLabel#SteamStatusBadge {
    border-radius: 6px;
    padding: 4px 10px;
    font-size: 12px;
    font-weight: 600;
}
QLabel#SteamStatusBadge[steamState="ok"] {
    background-color: #142c22;
    border: 1px solid #22c55e;
    color: #86efac;
}
QLabel#SteamStatusBadge[steamState="warn"] {
    background-color: #2b2212;
    border: 1px solid #f59e0b;
    color: #fcd34d;
}
QLabel#SteamStatusBadge[steamState="off"] {
    background-color: #2e171b;
    border: 1px solid #ef4444;
    color: #fca5a5;
}
QLabel#SteamStatusBadge[steamState="unknown"] {
    background-color: #1b1f28;
    border: 1px solid #313847;
    color: #94a3b8;
}
QLabel#SteamGateLabel {
    border-radius: 6px;
    padding: 7px 10px;
    font-size: 12px;
    font-weight: 600;
}
QLabel#SteamGateLabel[gateState="locked"] {
    background-color: #2b2212;
    border: 1px solid #b45309;
    color: #fde68a;
}
QLabel#SteamGateLabel[gateState="ready"] {
    background-color: #142c22;
    border: 1px solid #15803d;
    color: #86efac;
}
QLabel#SteamGateLabel[gateState="unavailable"] {
    background-color: #1b1f28;
    border: 1px solid #313847;
    color: #94a3b8;
}
QLabel#MutedHint {
    color: #94a3b8;
    font-size: 11px;
    background: transparent;
}
QPushButton#AdvancedToggleBtn {
    background-color: #181c24;
    color: #cbd5e1;
    border: 1px dashed #313847;
    border-radius: 6px;
    padding: 7px 12px;
    text-align: left;
    font-weight: 600;
}
QPushButton#AdvancedToggleBtn:hover {
    background-color: #1f2530;
    border-color: #4b5568;
    color: #f8fafc;
}
QFrame#AdvancedDrawer {
    background-color: #14171e;
    border: 1px solid #252b37;
    border-radius: 8px;
}
QFrame#AdvancedDrawer QLabel,
QFrame#AdvancedDrawer QCheckBox {
    background-color: transparent;
}
""".replace("__CHECK_ICON__", _CHECK_ICON_RULE).replace("__COMBO_ARROW__", _image_rule("combo_arrow_dark.png"))

LIGHT_STYLESHEET = """
QMainWindow, QDialog, QWidget {
    background-color: #f5f6f8;
    color: #1f2937;
    font-family: "Segoe UI", sans-serif;
    font-size: 13px;
}
QFrame#HeaderBar {
    background-color: #ffffff;
    border-bottom: 1px solid #d9dee7;
}
QFrame#HeaderBar QLabel {
    background-color: transparent;
}
QTabWidget::pane {
    border: none;
    background-color: #f5f6f8;
}
QTabBar::tab {
    background-color: #ffffff;
    color: #64748b;
    padding: 9px 20px;
    border: none;
    border-bottom: 2px solid transparent;
    font-weight: 600;
}
QTabBar::tab:selected {
    color: #111827;
    border-bottom: 2px solid #d32f3c;
}
QTabBar::tab:hover:!selected {
    color: #334155;
}
QListWidget, QTableWidget {
    background-color: #ffffff;
    border: 1px solid #d9dee7;
    border-radius: 8px;
    outline: none;
    gridline-color: #e5e7eb;
}
QHeaderView::section {
    background-color: #f0f2f5;
    color: #475569;
    border: none;
    border-bottom: 1px solid #d9dee7;
    padding: 7px 10px;
    font-weight: 600;
}
QTableWidget::item {
    padding: 6px 8px;
}
QTableWidget::item:selected,
QTableWidget::item:selected:active,
QTableWidget::item:selected:!active {
    background-color: #e5eaf2;
    color: #111827;
}
QListWidget::item {
    background-color: #f8f9fb;
    color: #1f2937;
    border: 1px solid #e1e5eb;
    border-radius: 6px;
    padding: 8px;
    margin: 3px 2px;
}
QListWidget::item:selected,
QListWidget::item:selected:active,
QListWidget::item:selected:!active {
    background-color: #fff1f2;
    color: #111827;
    border: 1px solid #d32f3c;
}
QListWidget::item:hover:!selected {
    background-color: #eef1f5;
}
QPushButton {
    background-color: #eef0f4;
    color: #1f2937;
    border: 1px solid #cbd2dc;
    border-radius: 6px;
    padding: 6px 14px;
    font-weight: 600;
}
QPushButton:hover:enabled {
    background-color: #e2e6ed;
    border-color: #aab4c2;
}
QPushButton:pressed:enabled {
    background-color: #d7dce5;
}
QPushButton:disabled {
    background-color: #f1f2f4;
    color: #9aa3b1;
    border-color: #e1e4e9;
}
QPushButton#PrimaryBtn {
    background-color: #d32f3c;
    border-color: #d32f3c;
    color: #ffffff;
}
QPushButton#PrimaryBtn:hover:enabled {
    background-color: #b92834;
}
QPushButton#PrimaryBtn:disabled {
    background-color: #f4e1e3;
    border-color: #ead0d3;
    color: #a86f75;
}
QPushButton#SteamApplyBtn {
    background-color: #2563eb;
    border-color: #2563eb;
    color: #ffffff;
}
QPushButton#SteamApplyBtn:hover:enabled {
    background-color: #1d4ed8;
}
QPushButton#SteamApplyBtn:disabled {
    background-color: #cbd5e1;
    border-color: #cbd5e1;
    color: #64748b;
}
QLabel#SettingsStatus {
    color: #15803d;
    font-weight: 600;
}
QLabel#SettingsStatus[warn="true"] {
    color: #b45309;
}
QPushButton#DangerBtn {
    background-color: #fff1f2;
    border-color: #e7a5ab;
    color: #a61b29;
}
QPushButton#DangerBtn:hover:enabled {
    background-color: #ffe0e3;
}
QPushButton#DangerBtn:disabled {
    background-color: #f8f1f2;
    border-color: #e5d2d4;
    color: #b49a9d;
}
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {
    background-color: #ffffff;
    border: 1px solid #cbd2dc;
    border-radius: 6px;
    padding: 6px 10px;
    color: #1f2937;
}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus, QToolButton#InfoBtn:focus {
    border-color: #2563eb;
}
QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled {
    background-color: #eef0f4;
    border-color: #dce1e8;
    color: #94a3b8;
}
QComboBox::drop-down {
    border: none;
    width: 26px;
}
QComboBox::down-arrow {
    __COMBO_ARROW__
    width: 12px;
    height: 12px;
}
QComboBox QAbstractItemView {
    background-color: #ffffff;
    color: #1f2937;
    selection-background-color: #e5eaf2;
    border: 1px solid #cbd2dc;
}
QProgressBar {
    background-color: #e6e9ef;
    border: none;
    border-radius: 4px;
    height: 8px;
    text-align: center;
}
QProgressBar::chunk {
    background-color: #2563eb;
    border-radius: 4px;
}
QSlider::groove:horizontal {
    height: 5px;
    background: #d5dae3;
    border-radius: 2px;
}
QSlider::handle:horizontal {
    background: #d32f3c;
    width: 13px;
    height: 13px;
    margin: -4px 0;
    border-radius: 6px;
}
QSlider::sub-page:horizontal {
    background: #d32f3c;
    border-radius: 2px;
}
QSlider::handle:horizontal:disabled, QSlider::sub-page:horizontal:disabled {
    background: #94a3b8;
}
QCheckBox {
    spacing: 8px;
    padding: 4px 0;
}
QCheckBox:disabled {
    color: #94a3b8;
}
QCheckBox::indicator, QTableWidget::indicator {
    width: 15px;
    height: 15px;
    border: 1px solid #94a3b8;
    border-radius: 3px;
    background-color: #ffffff;
}
QCheckBox::indicator:checked, QTableWidget::indicator:checked {
    background-color: #d32f3c;
    border-color: #d32f3c;
    __CHECK_ICON__
}
QCheckBox::indicator:disabled, QTableWidget::indicator:disabled {
    background-color: #eef0f4;
    border-color: #cbd5e1;
}
QCheckBox::indicator:checked:disabled, QTableWidget::indicator:checked:disabled {
    background-color: #9ca3af;
    border-color: #9ca3af;
    __CHECK_ICON__
}
QToolButton#InfoBtn {
    background-color: #eef1f5;
    color: #475569;
    border: 1px solid #cbd2dc;
    border-radius: 10px;
    font-size: 11px;
    font-weight: 700;
    min-width: 20px;
    max-width: 20px;
    min-height: 20px;
    max-height: 20px;
    padding: 0px;
}
QToolButton#InfoBtn:hover {
    background-color: #e1e6ee;
    border-color: #d32f3c;
    color: #111827;
}
QToolTip {
    background-color: #ffffff;
    color: #1f2937;
    border: 1px solid #cbd2dc;
    border-radius: 5px;
    padding: 6px 8px;
    font-size: 12px;
}
QFrame#StepBar {
    background-color: #ffffff;
    border: 1px solid #d9dee7;
    border-radius: 8px;
}
QLabel#StepPill {
    border-radius: 6px;
    padding: 5px 10px;
    font-size: 12px;
    font-weight: 600;
}
QLabel#StepPill[stepState="done"] {
    background-color: #e8f7ed;
    border: 1px solid #22a653;
    color: #176b36;
}
QLabel#StepPill[stepState="active"] {
    background-color: #e8f0fe;
    border: 1px solid #2563eb;
    color: #1d4ed8;
}
QLabel#StepPill[stepState="pending"] {
    background-color: #f1f3f6;
    border: 1px solid #d9dee7;
    color: #64748b;
}
QLabel#StepArrow {
    background-color: transparent;
    color: #64748b;
    font-weight: 700;
}
QPushButton#SuccessBtn {
    background-color: #16803c;
    border-color: #16803c;
    color: #ffffff;
}
QPushButton#SuccessBtn:hover:enabled {
    background-color: #199447;
}
QPushButton#WatchToggleOn {
    background-color: #e8f7ed;
    border-color: #86c99b;
    color: #176b36;
}
QPushButton#WatchToggleOn:hover:enabled {
    background-color: #d7f0e0;
}
QPushButton#WarnBtn {
    background-color: #fef6e4;
    border-color: #d97706;
    color: #92400e;
}
QPushButton#WarnBtn:hover:enabled {
    background-color: #fdebc4;
}
QPushButton#WatchToggleOff {
    background-color: #eef0f4;
    border-color: #cbd2dc;
    color: #475569;
}
QPushButton#WatchToggleOff:hover:enabled {
    background-color: #e2e6ed;
}
QScrollArea#SettingsScroll {
    border: none;
    background-color: transparent;
}
QPushButton#StepControlBtn {
    background-color: #ffffff;
    color: #1f2937;
    border: 1px solid #aeb8c6;
    border-radius: 6px;
    padding: 0px;
    font-size: 17px;
    font-weight: 700;
}
QPushButton#StepControlBtn:hover:enabled {
    background-color: #eef1f5;
    border-color: #2563eb;
}
QPushButton#StepControlBtn:disabled {
    background-color: #f1f2f4;
    color: #9aa3b1;
    border-color: #dce1e8;
}
QScrollBar:vertical {
    background: #edf0f4;
    width: 12px;
    margin: 2px;
    border: none;
}
QScrollBar::handle:vertical {
    background: #aab4c2;
    min-height: 28px;
    border-radius: 5px;
}
QScrollBar::handle:vertical:hover {
    background: #778499;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
    border: none;
}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
    background: transparent;
}
QFrame#SetupCard, QFrame#SteamCard {
    background-color: #ffffff;
    border: 1px solid #d9dee7;
    border-radius: 8px;
}
QWidget#FieldWrap,
QFrame#SetupCard QLabel,
QFrame#SetupCard QCheckBox,
QFrame#SteamCard QLabel,
QFrame#SteamCard QCheckBox {
    background-color: transparent;
}
QFrame#ValidationBox {
    border-radius: 8px;
    border: 1px solid #cbd2dc;
    background-color: #ffffff;
}
QFrame#ValidationBox[valState="valid"] {
    background-color: #e8f7ed;
    border: 1px solid #22a653;
}
QFrame#ValidationBox[valState="info"] {
    background-color: #e8f3fe;
    border: 1px solid #0284c7;
}
QFrame#ValidationBox[valState="warn"] {
    background-color: #fef6e4;
    border: 1px solid #d97706;
}
QFrame#ValidationBox[valState="error"] {
    background-color: #fdecec;
    border: 1px solid #dc2626;
}
QFrame#SteamBanner {
    background-color: #fef6e4;
    border-bottom: 1px solid #e6b85c;
}
QLabel#SteamStatusBadge {
    border-radius: 6px;
    padding: 4px 10px;
    font-size: 12px;
    font-weight: 600;
}
QLabel#SteamStatusBadge[steamState="ok"] {
    background-color: #e8f7ed;
    border: 1px solid #22a653;
    color: #176b36;
}
QLabel#SteamStatusBadge[steamState="warn"] {
    background-color: #fef6e4;
    border: 1px solid #d97706;
    color: #92400e;
}
QLabel#SteamStatusBadge[steamState="off"] {
    background-color: #fdecec;
    border: 1px solid #dc2626;
    color: #991b1b;
}
QLabel#SteamStatusBadge[steamState="unknown"] {
    background-color: #eef1f5;
    border: 1px solid #cbd2dc;
    color: #475569;
}
QLabel#SteamGateLabel {
    border-radius: 6px;
    padding: 7px 10px;
    font-size: 12px;
    font-weight: 600;
}
QLabel#SteamGateLabel[gateState="locked"] {
    background-color: #fef6e4;
    border: 1px solid #d97706;
    color: #92400e;
}
QLabel#SteamGateLabel[gateState="ready"] {
    background-color: #e8f7ed;
    border: 1px solid #22a653;
    color: #176b36;
}
QLabel#SteamGateLabel[gateState="unavailable"] {
    background-color: #eef1f5;
    border: 1px solid #cbd2dc;
    color: #475569;
}
QLabel#MutedHint {
    color: #64748b;
    font-size: 11px;
    background: transparent;
}
QPushButton#AdvancedToggleBtn {
    background-color: #f8f9fb;
    color: #334155;
    border: 1px dashed #cbd2dc;
    border-radius: 6px;
    padding: 7px 12px;
    text-align: left;
    font-weight: 600;
}
QPushButton#AdvancedToggleBtn:hover {
    background-color: #eef1f5;
    border-color: #94a3b8;
    color: #111827;
}
QFrame#AdvancedDrawer {
    background-color: #f8f9fb;
    border: 1px solid #d9dee7;
    border-radius: 8px;
}
QFrame#AdvancedDrawer QLabel,
QFrame#AdvancedDrawer QCheckBox {
    background-color: transparent;
}
""".replace("__CHECK_ICON__", _CHECK_ICON_RULE).replace("__COMBO_ARROW__", _image_rule("combo_arrow_light.png"))

SETTING_INFO: dict[str, tuple[str, str, str]] = {
    "recordings_dir": (
        "Steam Recordings Folder",
        "Folder where Steam saves Game Recording files.",
        "The folder where Steam stores its background recordings and clips "
        "(set in Steam -> Settings -> Game Recording).\n\n"
        "Auto-detected from your active Steam account's configuration.\n\n"
        "Change this if you moved Steam Game Recording to another drive or folder.",
    ),
    "output_dir": (
        "Exported Clips Folder",
        "Folder where Apex Clipper saves your finished MP4 highlight clips.",
        "Where your MP4 highlight clips and the scan history are saved.\n\n"
        "Each recording session gets its own subfolder (for example, 2026-12-17_14-30-12) inside this folder. "
        "The names of these folders and of the clips hold UTC time (world time), like Steam's own names. "
        "The app shows your local time.\n\n"
        "Defaults to <recordings folder>\\auto_clips (or Videos\\ApexClipper if the recordings are in "
        "Program Files or in Steam's own userdata folder).\n\n"
        "Change this if you want your clips saved on a different drive. Clips that you already have stay in the old folder. "
        "The scan history is copied from there (if the folder can be read), so that nothing is scanned a second time.",
    ),
    "speed_mode": (
        "Scan Speed Mode",
        "Choose between full accuracy or ultra-fast keyframe scanning.",
        "Controls how closely Apex Clipper checks your recordings.\n\n"
        "Default: Accurate. If you allow the local hardware check, 'Reset to Recommended' chooses what fits your PC "
        "(Turbo on low-spec CPU-only laptops).\n\n"
        "- Accurate: Uses GPU decoding + visual template matching. Best detection accuracy.\n"
        "- Turbo: Checks only 3-second video keyframes (~4x faster), great for skimming very "
        "long recordings or low-spec PCs, but can miss brief single knocks.",
    ),
    "decode_device": (
        "Processing Hardware",
        "Pick which GPU or CPU decodes video frames during scanning.",
        "Selects which graphics card (GPU) or processor (CPU) decodes video frames while scanning.\n\n"
        "Default: Auto. It uses your GPU via Direct3D 11, or the CPU if that does not work. On a PC with two GPUs, "
        "'Reset to Recommended' chooses the dedicated one if you allow the local hardware check.\n\n"
        "Change this only if you want to force a specific GPU, use your CPU, or troubleshoot a driver issue.",
    ),
    "decode_workers": (
        "Parallel Decode Workers",
        "How many parts of a recording are decoded at the same time.",
        "Sets how many parts of a recording are decoded in parallel.\n\n"
        "Default: Auto. That is 2 workers, or 1, 2, or 4 to fit your GPU, CPU threads, and RAM if you allow the "
        "local hardware check.\n\n"
        "Lower this to 1 or 2 if your PC feels sluggish during a scan. Higher values finish faster.",
    ),
    "pre_sec": (
        "Seconds Before First Knock/Kill",
        "How many seconds of gameplay to keep before the first knock or kill.",
        "How much lead-in footage to include before your first knock, elimination, squad wipe, or assist in a fight.\n\n"
        "Default: 15 seconds.\n\n"
        "Increase this if you want to see more of how you positioned before the fight started.",
    ),
    "post_sec": (
        "Seconds After Last Event",
        "How many seconds to keep after the final knock, kill, or wipe.",
        "How much footage to keep after the last knock, elimination, squad wipe, or assist in a fight.\n\n"
        "Default: 8 seconds.\n\n"
        "Increase this if you want to keep reactions, looting, or banner grabs after the fight.",
    ),
    "merge_gap": (
        "Fight Merge Gap",
        "Combines back-to-back knocks/kills into one continuous clip.",
        "If another knock, elimination, squad wipe, or assist happens within this many seconds, Apex Clipper "
        "merges them into a single clip instead of creating separate overlapping clips.\n\n"
        "Default: 25 seconds.\n\n"
        "Increase this to merge longer third-party fights into one clip. Clips that would overlap are always merged, so a value "
        "below 'seconds before' plus 'seconds after' (23 with the defaults) changes nothing.",
    ),
    "idle_sec": (
        "Wait After Game Closes",
        "How long Auto-Watch waits after recording stops before scanning.",
        "How many seconds Auto-Watch waits after Steam has stopped recording before it starts a background scan.\n\n"
        "Default: 180 seconds (3 minutes).\n\n"
        "So a break, a crash or a restart of the game that is shorter than this does not start a scan.",
    ),
    "fps": (
        "Accurate Mode Sample Rate",
        "How many frames per second Accurate Mode inspects.",
        "How many video frames per second are checked in Accurate Mode.\n\n"
        "Default: 1.0 fps. If you allow the local hardware check, 'Reset to Recommended' chooses what fits your PC "
        "(0.5 fps on entry/low-spec PCs). Both reliably catch Apex banners lasting 2.5–4 seconds.\n\n"
        "Higher values (1.5–2.0 fps) scan slower with minimal benefit; 0.5 fps reduces CPU/OCR load.",
    ),
    "autostart": (
        "Start Automatically With Windows",
        "Launches Apex Clipper quietly in the system tray when Windows starts.",
        "Starts Apex Clipper minimized in your Windows system tray whenever you log in, "
        "so Auto-Watch runs hands-free.\n\n"
        "Default: Off.\n\n"
        "Turn this on if you never want to remember to open the app before playing.",
    ),
    "notify_on_clips": (
        "Show Windows Notifications",
        "Shows a Windows toast popup when new highlight clips are saved.",
        "Displays a short Windows notification in the bottom-right corner whenever a scan saves new clips. "
        "Clicking the notification opens the app.\n\n"
        "Default: On.",
    ),
    "minimize_to_tray": (
        "Minimize to System Tray on Close",
        "Keeps Auto-Watch running in the tray when you click the X button.",
        "When turned on, clicking the window close (X) button hides the app to the system tray "
        "instead of quitting completely, so Auto-Watch keeps working.\n\n"
        "Default: On.\n\n"
        "To fully exit while this is on, right-click the tray icon and choose Quit.",
    ),
    "steam_account": (
        "Steam Account",
        "Steam stores Game Recording settings separately for each Steam account on this PC.",
        "Choose which local Steam account's settings to view or edit.\n\n"
        "Each account has its own localconfig.vdf file inside Steam's userdata folder. "
        "Editing one account does not change your other accounts.",
    ),
    "steam_mode": (
        "Steam Recording Mode",
        "Controls whether Steam records your gameplay automatically in the background.",
        "Sets Steam's Game Recording mode for the selected account:\n\n"
        "- Record in Background: Automatically records your games so Apex Clipper can scan and clip fights.\n"
        "- Record Manually: Only records when you press Steam's manual start/stop shortcut.\n"
        "- Off: Disables Steam Game Recording.\n\n"
        "Changes take effect the next time Steam starts.",
    ),
    "steam_minutes": (
        "Steam Background Recording Length",
        "How many minutes of rolling background video Steam keeps before overwriting old footage.",
        "Sets how far back Steam keeps background gameplay footage (minimum 5 minutes; Steam default is 120 minutes).\n\n"
        "All your Apex sessions share this limit. When it is full, Steam deletes the oldest footage first, "
        "so a long evening can lose its first matches before they are scanned.\n\n"
        "Longer is better if you have the disk space: 240 to 480 minutes covers a whole evening. "
        "The number next to the field shows how much space it needs.",
    ),
    "steam_quality": (
        "Steam Video Quality",
        "Controls Steam's recording bitrate preset (file size vs. sharpness).",
        "Sets Steam's recording quality preset:\n\n"
        "- Low: Smallest files.\n"
        "- Medium: Good balance of sharpness and disk space.\n"
        "- High (Steam Default): Higher bitrate.\n"
        "- Ultra: Largest files, highest detail.\n\n"
        "If Steam has a separate quality for Apex, this shows and changes that one. Other games keep theirs.",
    ),
    "steam_height": (
        "Steam Max Video Height",
        "Caps the vertical resolution Steam records at.",
        "Limits the maximum video height Steam records (for example 1080p on a 1440p monitor).\n\n"
        "Auto records at your native game resolution. Lowering this reduces file size and makes scanning faster.",
    ),
    "steam_fps": (
        "Steam Max Frame Rate",
        "Caps the recording frame rate (30 fps or 60 fps).",
        "Sets the maximum frame rate for Steam Game Recording.\n\n"
        "Default: 60 fps. Choosing 30 fps uses less GPU encoding power.",
    ),
    "steam_rec_dir": (
        "Steam Recordings Folder",
        "Where Steam saves new recordings for this account.",
        "Sets Steam's BackgroundRecordPath for this account.\n\n"
        "Leave blank (or click 'Use Default') to use Steam's default userdata\\<account>\\gamerecordings folder.\n\n"
        "Note: Changing this tells Steam where to save NEW recordings on next launch. "
        "Existing recordings stay in the old folder unless you move them manually.",
    ),
    "steam_hw_encode": (
        "GPU Hardware Video Encoding",
        "Uses your GPU's dedicated video encoder instead of the CPU.",
        "When enabled, Steam uses your graphics card's hardware encoder (NVENC / AMD AMF / Intel Quick Sync) "
        "so background recording has minimal impact on game FPS.\n\n"
        "Disabling this forces CPU software encoding and disables H.265 / HEVC.",
    ),
    "steam_codec": (
        "Recording Codec (H.264 / H.265)",
        "Video format Steam records in — Apex Clipper's fast clips use this same format.",
        "Apex Clipper copies Steam's recording straight into each MP4 without re-encoding, so your clips use the same format Steam records in:\n\n"
        "- H.265 / HEVC: Sharper picture at the same file size (requires GPU Hardware Encoding), but WhatsApp and some players do not support it.\n"
        "- H.264: Works almost everywhere (WhatsApp, Discord, phones, and browsers).\n\n"
        "The disk space depends on quality, height and length, not on the codec.\n\n"
        "To share an existing H.265 clip on WhatsApp or Discord, use the H.264 share button on the Clips page.",
    ),
    "steam_audio": (
        "Steam Audio Source",
        "Choose which audio tracks Steam records alongside gameplay.",
        "- Game audio only: Records only the game's audio (Steam default).\n"
        "- All system audio: Records game audio plus Discord, music, and other apps.\n"
        "- Game + selected programs: Records only the apps you picked in Steam's Audio settings.\n\n"
        "Recommended for Apex Legends: Choose All system audio. Steam's Game audio only "
        "option can miss Apex Legends game sound.",
    ),
    "steam_mic": (
        "Microphone Recording",
        "Include your microphone in Steam recordings (plus Mono and Auto Gain Control).",
        "- Record Microphone: Captures your mic audio in recordings.\n"
        "- Force Mono: Mixes mic input to mono (useful if your mic only records on the left channel).\n"
        "- Auto Gain Control: Automatically levels loud/quiet microphone volume.",
    ),
    "steam_export_codec": (
        "Steam Viewer Export Codec (Steam Only)",
        "Used only when exporting inside Steam's own viewer — does not affect Apex Clipper.",
        "Controls the codec Steam uses when you manually export a clip inside Steam's viewer:\n\n"
        "- Default: Matches your recording format.\n"
        "- H.264: Used only by Steam's manual export.\n"
        "- H.265 / HEVC: Used only by Steam's manual export.\n\n"
        "Apex Clipper does not use this setting. To get H.264 clips in Apex Clipper, change Recording Codec above "
        "or use the H.264 share button on the Clips page.",
    ),
    "allow_hardware_detection": (
        "Local Hardware Auto-Tuning & Privacy",
        "Optional offline hardware check to pick the best defaults for your PC.",
        "When turned on, Apex Clipper checks your GPU, CPU threads, RAM, primary screen size, and free disk space "
        "locally in memory to choose the best detection and Steam recording defaults for your PC.\n\n"
        "Privacy guarantee:\n"
        "- 100% local and offline — Apex Clipper is strictly a local clipping tool.\n"
        "- Zero data collection, zero analytics, zero network uploads.\n"
        "- Your hardware details are NEVER saved to settings, scan history, or logs.\n\n"
        "If turned off, Apex Clipper checks none of this. 'Reset to Recommended' then sets standard defaults.",
    ),
}


def _repolish(widget: QWidget) -> None:
    st = widget.style()
    if st is not None:
        st.unpolish(widget)
        st.polish(widget)
    widget.update()


class ElidingLabel(QLabel):
    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        self._full_text = text
        super().__init__(parent)
        self.setText(text)

    def setText(self, text: str) -> None:
        self._full_text = text
        self.setToolTip(text)
        self._update_elided_text()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_elided_text()

    def _update_elided_text(self) -> None:
        visible = QFontMetrics(self.font()).elidedText(
            self._full_text,
            Qt.TextElideMode.ElideRight,
            max(0, self.contentsRect().width()),
        )
        super().setText(visible)


_STATE_COLORS = {
    "watching": "#22c55e",
    "scanning": "#3b82f6",
    "game_active": "#f59e0b",
    "paused": "#64748b",
    "error": "#ef4444",
}
_SESSION_STATUS_COLORS = {  # SessionCache.status -> dark and light theme
    "cached": ("#22c55e", "#15803d"),
    "partial": ("#f59e0b", "#a16207"),
    "new": ("#94a3b8", "#64748b"),
}
_BEEPS_TEXT = "\n\nThree beeps during a game mean that Steam records it without sound."
# What the sound check found -> (kind of status, text on the button, headline, explanation)
_SOUND_TEXTS = {
    "ok": ("ok", "Sound OK", "Sound OK", "Steam can record your sound. You can start Apex." + _BEEPS_TEXT),
    "repaired": (
        "ok",
        "Sound OK",
        "Sound OK",
        "Windows had given your sound a wrong time, and then Steam records silence. "
        "Apex Clipper has repaired it. You can start Apex." + _BEEPS_TEXT,
    ),
    "game_only": (
        "warn",
        "Check sound",
        "Apex sound may be missing",
        "Steam is set to record game audio only, and that can miss Apex. "
        "Open Settings, choose All system audio as the Audio Source, and apply it while Steam is closed.",
    ),
    "bad": (
        "off",
        "No sound",
        "Your next recording will have no sound",
        "Windows gives your sound a wrong time, so Steam throws it away. Apex Clipper could not repair this by itself. "
        "Please do this before you play:\n\n"
        "1. Close your game if it is open.\n"
        "2. Unplug your headphones from the PC (the USB plug, adapter or stick).\n"
        "3. Wait 5 seconds, then plug them in again.\n\n"
        "This window turns green when the sound works. If it stays red, restart the PC.",
    ),
    "waiting": (
        "warn",
        "No sound",
        "Now plug your headphones in again",
        "Wait 5 seconds first. This window turns green when the sound works.",
    ),
    "bad_now": (
        "off",
        "No sound",
        "This recording has no sound",
        "Close the game and wait until this window turns green. Then start it again.",
    ),
    "no_output": ("unknown", "Sound: ?", "No headphones or speakers found", "Plug them in, and Apex Clipper checks them."),
    "unknown": ("unknown", "Sound: ?", "Sound not checked yet", "Apex Clipper could not check your sound yet. It keeps trying."),
}
_SOUND_BUTTON_STYLES = {"ok": "WatchToggleOn", "warn": "WarnBtn", "off": "DangerBtn", "unknown": "WatchToggleOff"}


DARK_STYLESHEET += DARK_RULES
LIGHT_STYLESHEET += LIGHT_RULES


def _is_cached_thumbnail(path: Path) -> bool:
    return not is_reparse_point(path.parent) and not is_reparse_point(path) and path.is_file()


class ClipPoster(QLabel):
    """Fit the gallery image to the player while keeping its original proportions."""

    def paintEvent(self, event) -> None:
        frame = self.pixmap()
        if frame.isNull():
            return
        size = frame.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio)
        target = QStyle.alignedRect(self.layoutDirection(), Qt.AlignmentFlag.AlignCenter, size, self.rect())
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawPixmap(target, frame, frame.rect())
        painter.end()


def _reveal_in_explorer_win32(path: Path) -> None:
    """Open Explorer and highlight path via Win32 Shell API (immune to explorer.exe comma parsing)."""
    if sys.platform != "win32":
        os.startfile(str(path.parent))  # type: ignore[attr-defined]
        return
    shell32 = ctypes.WinDLL("shell32", winmode=0x00000800)
    ole32 = ctypes.WinDLL("ole32", winmode=0x00000800)
    ole32.CoInitializeEx.argtypes = [wintypes.LPVOID, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None

    shell32.ILCreateFromPathW.argtypes = [wintypes.LPCWSTR]
    shell32.ILCreateFromPathW.restype = ctypes.c_void_p
    shell32.SHOpenFolderAndSelectItems.argtypes = [ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p, wintypes.DWORD]
    shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_long
    shell32.ILFree.argtypes = [ctypes.c_void_p]
    shell32.ILFree.restype = None

    co_hr = ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
    pidl = shell32.ILCreateFromPathW(str(path))
    if not pidl:
        if co_hr in (0, 1):
            ole32.CoUninitialize()
        raise OSError(f"Could not resolve shell item for: {path}")
    try:
        hr = shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0)
        if hr < 0:
            raise OSError(f"SHOpenFolderAndSelectItems failed (HRESULT=0x{hr & 0xFFFFFFFF:08X})")
    finally:
        shell32.ILFree(pidl)
        if co_hr in (0, 1):
            ole32.CoUninitialize()


def _fmt_ms(ms: int) -> str:
    sec = max(0, ms // 1000)
    m, s = divmod(sec, 60)
    return f"{m:02d}:{s:02d}"


class FirstRunSetupDialog(QDialog):
    """First-time welcome dialog to choose and validate the Steam Game Recording folder."""

    def __init__(
        self,
        initial_dir: str = "",
        parent: QWidget | None = None,
        *,
        is_first_run: bool = True,
        initial_allow_hw: bool = False,
    ) -> None:
        super().__init__(parent)
        self._is_first_run = is_first_run
        self._last_validation = FolderValidationResult("invalid", "", "")
        self._steam_detected_dir: str = ""

        self.setWindowTitle(
            "Welcome to Apex Clipper — Select Steam Recordings Folder"
            if is_first_run
            else "Setup Steam Recordings Folder"
        )
        self.setModal(True)
        screen = QGuiApplication.primaryScreen()
        avail = screen.availableGeometry() if screen is not None else None
        if avail is not None:
            self.setMinimumWidth(min(620, max(480, avail.width() - 40)))
            self.resize(min(680, avail.width() - 40), min(680, int(avail.height() * 0.90)))
        else:
            self.setMinimumWidth(620)
        icon_file = asset_path("icon.png")
        if icon_file.exists():
            self.setWindowIcon(QIcon(str(icon_file)))

        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 18, 22, 16)
        lay.setSpacing(10)

        title = QLabel("Welcome to Apex Clipper" if is_first_run else "Steam Recordings Folder Setup")
        title.setStyleSheet("font-size: 18px; font-weight: 700;")
        lay.addWidget(title)

        subtitle = QLabel(
            "Select the folder where Steam saves Game Recording files. "
            "Apex Clipper watches this folder to automatically find and clip your Apex Legends fights."
        )
        subtitle.setWordWrap(True)
        lay.addWidget(subtitle)

        # Folder picker row
        pick_lbl = QLabel("Steam Recordings Folder:")
        pick_lbl.setStyleSheet("font-weight: 600;")
        lay.addWidget(pick_lbl)

        pick_row = QHBoxLayout()
        pick_row.setSpacing(8)
        start_dir = (initial_dir or "").strip() or default_recordings_dir()
        self.ed_folder = QLineEdit(start_dir)
        self.ed_folder.setAccessibleName(SETTING_INFO["recordings_dir"][0])
        self.ed_folder.setPlaceholderText(r"e.g. D:\Recordings or C:\Program Files (x86)\Steam\userdata\<id>\gamerecordings")
        self.ed_folder.textChanged.connect(self._validate_now)
        self.btn_browse = QPushButton("Browse...")
        self.btn_browse.clicked.connect(self._browse)
        self.btn_use_steam = QPushButton("Use Steam's Folder")
        self.btn_use_steam.setVisible(False)
        self.btn_use_steam.clicked.connect(self._use_steam_detected_dir)
        pick_row.addWidget(self.ed_folder, 1)
        pick_row.addWidget(self.btn_browse)
        pick_row.addWidget(self.btn_use_steam)
        lay.addLayout(pick_row)

        # Scrollable middle cards so buttons stay on-screen even at 150%-200% laptop DPI
        body_scroll = QScrollArea()
        body_scroll.setObjectName("SettingsScroll")
        body_scroll.setWidgetResizable(True)
        body_scroll.setFrameShape(QFrame.Shape.NoFrame)
        body_widget = QWidget()
        body_lay = QVBoxLayout(body_widget)
        body_lay.setContentsMargins(0, 2, 4, 2)
        body_lay.setSpacing(10)

        # Live validation feedback card
        self.val_box = QFrame()
        self.val_box.setObjectName("ValidationBox")
        self.val_box.setProperty("valState", "info")
        vb_lay = QVBoxLayout(self.val_box)
        vb_lay.setContentsMargins(12, 10, 12, 10)
        vb_lay.setSpacing(6)

        self.val_headline = QLabel("")
        self.val_headline.setStyleSheet("font-weight: 700; background: transparent;")
        self.val_headline.setWordWrap(True)
        self.val_detail = QLabel("")
        self.val_detail.setStyleSheet("font-size: 12px; background: transparent;")
        self.val_detail.setWordWrap(True)
        vb_lay.addWidget(self.val_headline)
        vb_lay.addWidget(self.val_detail)

        fix_row = QHBoxLayout()
        fix_row.setContentsMargins(0, 2, 0, 0)
        self.btn_use_parent = QPushButton("Use Parent Folder")
        self.btn_use_parent.setObjectName("PrimaryBtn")
        self.btn_use_parent.setVisible(False)
        self.btn_use_parent.clicked.connect(self._apply_suggested_root)
        fix_row.addWidget(self.btn_use_parent)
        fix_row.addStretch(1)
        vb_lay.addLayout(fix_row)
        body_lay.addWidget(self.val_box)

        # Expected Steam folder contents checklist
        expect_card = QFrame()
        expect_card.setObjectName("SetupCard")
        ex_lay = QVBoxLayout(expect_card)
        ex_lay.setContentsMargins(14, 12, 14, 12)
        ex_lay.setSpacing(5)

        ex_title = QLabel("What belongs inside a valid Steam recordings folder:")
        ex_title.setStyleSheet("font-weight: 700; background: transparent;")
        ex_lay.addWidget(ex_title)

        self.chk_video = QLabel()
        self.chk_clips = QLabel()
        self.chk_timelines = QLabel()
        self.chk_pb = QLabel()
        for lbl in (self.chk_video, self.chk_clips, self.chk_timelines, self.chk_pb):
            lbl.setWordWrap(True)
            lbl.setStyleSheet("font-size: 12px; background: transparent;")
            ex_lay.addWidget(lbl)

        where_lbl = QLabel(
            "Tip: In Steam, check Steam → Settings → Game Recording → Recording Folder to see where Steam saves files."
        )
        where_lbl.setObjectName("MutedHint")
        where_lbl.setWordWrap(True)
        ex_lay.addWidget(where_lbl)
        body_lay.addWidget(expect_card)

        # Compact read-only Steam Game Recording status summary
        steam_card = QFrame()
        steam_card.setObjectName("SetupCard")
        st_lay = QHBoxLayout(steam_card)
        st_lay.setContentsMargins(14, 10, 14, 10)
        st_lay.setSpacing(10)
        self.lbl_steam_summary_badge = QLabel("")
        self.lbl_steam_summary_badge.setObjectName("SteamStatusBadge")
        self.lbl_steam_summary_note = QLabel("")
        self.lbl_steam_summary_note.setWordWrap(True)
        self.lbl_steam_summary_note.setStyleSheet("font-size: 12px; background: transparent;")
        st_lay.addWidget(self.lbl_steam_summary_badge)
        st_lay.addWidget(self.lbl_steam_summary_note, 1)
        body_lay.addWidget(steam_card)

        # Optional local hardware check permission card (strict opt-in — zero probing until allowed)
        hw_card = QFrame()
        hw_card.setObjectName("SetupCard")
        hw_lay = QVBoxLayout(hw_card)
        hw_lay.setContentsMargins(14, 10, 14, 10)
        hw_lay.setSpacing(4)

        hw_title = QLabel("Optional: Local Hardware Auto-Tuning (100% Private)")
        hw_title.setStyleSheet("font-weight: 700; background: transparent;")
        hw_lay.addWidget(hw_title)

        self.cb_allow_hw = QCheckBox(
            "Allow local hardware check (GPU, CPU, RAM, screen, disk) to auto-pick best defaults"
        )
        self.cb_allow_hw.setChecked(bool(initial_allow_hw))
        self.cb_allow_hw.toggled.connect(self._update_hw_preview)
        hw_lay.addWidget(self.cb_allow_hw)

        self.lbl_hw_preview = QLabel("")
        self.lbl_hw_preview.setWordWrap(True)
        self.lbl_hw_preview.setStyleSheet("font-size: 12px; background: transparent;")
        hw_lay.addWidget(self.lbl_hw_preview)

        privacy_note = QLabel(
            "Privacy: Apex Clipper is strictly a local clipping tool. Nothing is collected, saved, or sent anywhere — "
            "everything runs 100% offline on your PC. You can change this anytime in Settings."
        )
        privacy_note.setObjectName("MutedHint")
        privacy_note.setWordWrap(True)
        hw_lay.addWidget(privacy_note)
        body_lay.addWidget(hw_card)
        body_lay.addStretch(1)
        body_scroll.setWidget(body_widget)
        lay.addWidget(body_scroll, 1)

        # Action buttons
        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        self.btn_cancel = QPushButton("Skip for Now" if is_first_run else "Cancel")
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_save = QPushButton("Save && Continue" if is_first_run else "Use This Folder")
        self.btn_save.setObjectName("PrimaryBtn")
        self.btn_save.clicked.connect(self._on_accept)
        btn_row.addWidget(self.btn_cancel)
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_save)
        lay.addLayout(btn_row)

        self._load_steam_status()
        self._update_hw_preview()
        self._validate_now()

    def selected_dir(self) -> str:
        return self.ed_folder.text().strip()

    def allow_hardware_detection(self) -> bool:
        return self.cb_allow_hw.isChecked()

    def _update_hw_preview(self) -> None:
        if self.cb_allow_hw.isChecked():
            hw = detect_hardware(self.ed_folder.text().strip() or None)
            rec = recommend_app_defaults(hw)
            self.lbl_hw_preview.setText(
                f"Auto-tuned for your PC: {rec['summary']}  ({hw.short_summary()})"
            )
        else:
            self.lbl_hw_preview.setText(
                "Hardware check is off — Apex Clipper will use standard defaults (Accurate · Auto GPU · 2 workers · 1 fps)."
                if self._is_first_run
                else "Hardware check is off. Your scan settings stay as they are."
            )

    def _browse(self) -> None:
        start = self.ed_folder.text().strip()
        if not start or not Path(start).is_dir():
            start = str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "Select Steam Recordings Folder", start)
        if chosen:
            self.ed_folder.setText(chosen)

    def _use_steam_detected_dir(self) -> None:
        if self._steam_detected_dir:
            self.ed_folder.setText(self._steam_detected_dir)

    def _apply_suggested_root(self) -> None:
        if self._last_validation.suggested_root:
            self.ed_folder.setText(self._last_validation.suggested_root)

    def _load_steam_status(self) -> None:
        try:
            accounts = list_steam_accounts()
        except Exception:
            accounts = []
        if not accounts:
            self.lbl_steam_summary_badge.setText("Steam Not Found")
            self.lbl_steam_summary_badge.setProperty("steamState", "unknown")
            _repolish(self.lbl_steam_summary_badge)
            self.lbl_steam_summary_note.setText(
                "Could not read Steam's local config automatically. Browse to your Steam recordings folder above."
            )
            return

        primary = accounts[0]
        try:
            gr = read_game_recording_settings(primary.localconfig_path)
        except Exception:
            self.lbl_steam_summary_badge.setText("Steam Config Unreadable")
            self.lbl_steam_summary_badge.setProperty("steamState", "unknown")
            _repolish(self.lbl_steam_summary_badge)
            self.lbl_steam_summary_note.setText(f"Found Steam account {primary.account_name or primary.account_id}.")
            return

        eff_dir = gr.effective_recordings_dir(primary)
        if eff_dir.is_dir():
            self._steam_detected_dir = str(eff_dir)
            self.btn_use_steam.setToolTip(f"Use Steam's configured folder: {eff_dir}")

        who = primary.account_name or f"Account {primary.account_id}"
        if gr.is_recording_apex_in_background:
            self.lbl_steam_summary_badge.setText("Steam Recording: ON")
            game_only = gr.audio_option == AUDIO_GAME_ONLY
            self.lbl_steam_summary_badge.setProperty("steamState", "warn" if game_only else "ok")
            self.lbl_steam_summary_note.setText(
                f"{who} — Background recording active ({gr.background_minutes} min, {gr.quality_short_label()}, "
                f"{gr.height_short_label()}, {gr.audio_short_label()})."
                + (" Apex sound may be missing: choose All system audio in Settings." if game_only else "")
            )
        elif gr.mode == MODE_BACKGROUND and gr.apex_per_game_disabled:
            self.lbl_steam_summary_badge.setText("Apex Recording: Disabled")
            self.lbl_steam_summary_badge.setProperty("steamState", "warn")
            self.lbl_steam_summary_note.setText(
                f"{who} — Background recording is ON, but Apex Legends is disabled per-game. You can re-enable it in Settings."
            )
        elif gr.mode == MODE_MANUAL:
            self.lbl_steam_summary_badge.setText("Steam Recording: Manual")
            self.lbl_steam_summary_badge.setProperty("steamState", "warn")
            self.lbl_steam_summary_note.setText(
                f"{who} — Steam is set to Manual Recording. Apex Clipper then finds only what you record by hand."
            )
        else:
            self.lbl_steam_summary_badge.setText("Steam Recording: OFF")
            self.lbl_steam_summary_badge.setProperty("steamState", "off")
            self.lbl_steam_summary_note.setText(
                f"{who} — Steam Background Recording is OFF. Enable it in Steam or in Apex Clipper Settings (while Steam is closed)."
            )
        _repolish(self.lbl_steam_summary_badge)

    def _validate_now(self) -> None:
        res = validate_recordings_folder(self.ed_folder.text())
        self._last_validation = res

        state_map = {
            "valid_apex": "valid",
            "valid_empty": "info",
            "subfolder": "warn",
            "warning": "warn",
            "invalid": "error",
        }
        self.val_box.setProperty("valState", state_map.get(res.status, "info"))
        _repolish(self.val_box)
        self.val_headline.setText(res.headline)
        self.val_detail.setText(res.detail)

        show_parent_fix = res.status == "subfolder" and bool(res.suggested_root)
        self.btn_use_parent.setVisible(show_parent_fix)
        if show_parent_fix:
            self.btn_use_parent.setText(f"Use Parent Folder ({res.suggested_root})")

        cur_norm = self.ed_folder.text().strip().rstrip("\\/").lower()
        steam_norm = self._steam_detected_dir.strip().rstrip("\\/").lower()
        self.btn_use_steam.setVisible(bool(steam_norm) and cur_norm != steam_norm)

        def _mark(found: bool, text: str) -> str:
            return f"✓  {text}" if found else f"○  {text}"

        mpd_note = " (session.mpd found)" if res.has_session_mpd else " (contains bg_* or fg_* folders with session.mpd)"
        self.chk_video.setText(_mark(res.has_video_dir, f"video/ folder{mpd_note}"))
        self.chk_clips.setText(_mark(res.has_clips_dir, "clips/ folder (optional — holds saved Steam clip_* folders)"))
        self.chk_timelines.setText(_mark(res.has_timelines_dir, "timelines/ folder (Steam recording timeline data)"))
        self.chk_pb.setText(_mark(res.has_gamerecording_pb, "gamerecording.pb (Steam Game Recording index file)"))

        self.btn_save.setEnabled(res.status not in ("invalid", "subfolder"))

    def _on_accept(self) -> None:
        if self._last_validation.status in ("invalid", "subfolder"):
            return
        self.accept()


class SoundDialog(QDialog):
    """Says whether the next recording will have sound, and what to do if not. It changes by itself while it is open."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle("Apex Clipper — Sound check")
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)  # never take the keyboard from another program
        self.setMinimumWidth(440)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 16)
        lay.setSpacing(12)
        self.lbl_headline = QLabel()
        self.lbl_headline.setObjectName("SteamStatusBadge")
        self.lbl_headline.setStyleSheet("font-size: 15px;")
        self.lbl_text = QLabel()
        self.lbl_text.setWordWrap(True)
        self.lbl_checked = QLabel()
        self.lbl_checked.setObjectName("MutedHint")
        self.btn_check = QPushButton("Check now")
        self.btn_settings = QPushButton("Open Settings")
        btn_close = QPushButton("Close")
        btn_close.clicked.connect(self.close)
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(self.btn_check)
        row.addWidget(self.btn_settings)
        row.addStretch(1)
        row.addWidget(btn_close)
        for widget in (self.lbl_headline, self.lbl_text, self.lbl_checked):
            lay.addWidget(widget)
        lay.addLayout(row)

    def show_state(self, kind: str, headline: str, text: str, checked_at: str) -> None:
        self.lbl_headline.setText(headline)
        self.lbl_headline.setProperty("steamState", kind)
        _repolish(self.lbl_headline)
        self.lbl_checked.setText(f"Updated: {checked_at}" if checked_at else "")
        self.btn_settings.setVisible(headline == _SOUND_TEXTS["game_only"][2])
        if text != self.lbl_text.text():  # otherwise keep the size that the player gave the window
            self.lbl_text.setText(text)
            self.adjustSize()


class MainWindow(QMainWindow):
    _thumb_ready = Signal(int, str, str, float, bool)  # (epoch, mp4_path, thumb_path, duration_sec, no_sound)
    _share_finished = Signal(str, str, str)  # (src_path, dst_path, error_msg)

    def __init__(self, cfg: AppConfig, *, start_worker: bool = True, defer_initial_load: bool = False) -> None:
        super().__init__()
        self.cfg = cfg
        self._quitting = False
        self._shutdown_done = False
        self._deleting_clip = False
        self._sharing = False
        self._share_thread: threading.Thread | None = None
        self._share_proc: subprocess.Popen | None = None
        self._share_lock = threading.Lock()
        self._share_cancel = threading.Event()
        self._initial_ui_loaded = not defer_initial_load
        self._is_scanning = False
        self._scan_pending = False
        self._current_clip: Path | None = None
        self._seeking = False
        self._volume_save_timer = QTimer(self)
        self._volume_save_timer.setSingleShot(True)
        self._volume_save_timer.setInterval(500)
        self._volume_save_timer.timeout.connect(self._save_player_volume)
        self._clip_items: dict[str, ClipItem] = {}  # the clips in the list
        self._all_clip_entries: list[Clip] = []
        self._clip_events: dict[str, list[tuple[float, str]]] = {}
        self._stars = StarredClips(Path(cfg.output_dir))
        self._session_source_dir: str = cfg.recordings_dir
        self._discovered_sessions: list[SteamSession] = []
        self._last_checked_item_row: int | None = None
        self._info_buttons: dict[str, QToolButton] = {}
        self.step_labels: list[QLabel] = []
        self._instance_server = None
        self._suppress_autoplay: bool = False
        self._thumb_epoch: int = 0
        self._thumb_queue: queue.Queue[tuple[int, Path, Path, float | None]] = queue.Queue()
        self._thumb_inflight: set[tuple[int, Path]] = set()
        self._failed_thumb_keys: set[str] = set()
        self._clip_durations = self._load_clip_durations(self._thumbs_dir() / "durations.json")
        self._clip_no_sound = self._load_clip_no_sound(self._thumbs_dir() / "no_sound.json")
        self._pending_dur_save_dir: Path | None = None
        self._dur_save_timer = QTimer(self)
        self._dur_save_timer.setSingleShot(True)
        self._dur_save_timer.setInterval(1500)
        self._dur_save_timer.timeout.connect(self._flush_clip_durations)
        self._thumb_lock = threading.Lock()
        self._thumb_thread: threading.Thread | None = None
        self._steam_accounts: list[SteamAccount] = []
        self._steam_account_readable: bool = True
        self._steam_form_dirty: bool = False  # the player changed something that is not applied
        self._steam_file: SteamGameRecordingSettings | None = None  # Steam's file when it was read for the page
        self._steam_page_loaded: tuple[SteamGameRecordingSettings, bool] | None = None  # what the page showed then
        self._steam_page_account = ""  # the page shows the settings of this account
        self._h265_waits_for_gpu = False  # it was chosen before the player switched GPU encoding off
        self._steam_banner_dismissed: bool = False
        self._warnings: list[tuple[str, str]] = []  # (kind, message), newest last
        self._sound_state = "unknown"
        self._sound_checked_at = ""
        self._steps_shown = False  # for the fault that is there now
        self._after_alarm = False  # the player closes the game after an alarm and waits for Sound OK
        self._game_audio_only = False
        self._last_steam_file_sig: tuple[str, int, int] | None = None
        self._last_steam_gate_state: str = ""
        self._last_no_steam_poll: float = 0.0
        self._steam_watch_timer = QTimer(self)
        self._steam_watch_timer.setInterval(1200)
        self._steam_watch_timer.timeout.connect(self._poll_steam_live_status)

        self.setWindowTitle(f"Apex Clipper v{__version__}")
        screen = QGuiApplication.primaryScreen()
        avail = screen.availableGeometry() if screen is not None else None
        if avail is not None:
            min_w = min(820, max(640, avail.width() - 32))
            min_h = min(500, max(420, avail.height() - 32))
            init_w = min(1140, int(avail.width() * 0.92))
            init_h = min(690, int(avail.height() * 0.90))
            self.setMinimumSize(min_w, min_h)
            self.resize(max(min_w, init_w), max(min_h, init_h))
        else:
            self.resize(1140, 690)
            self.setMinimumSize(820, 500)

        icon_file = asset_path("icon.png")
        self.app_icon = QIcon(str(icon_file)) if icon_file.exists() else self.style().standardIcon(QStyle.StandardPixmap.SP_MediaPlay)
        self.setWindowIcon(self.app_icon)

        self._build_ui()
        self._setup_player()
        self._setup_tray()
        self._setup_shortcuts()

        self._thumb_ready.connect(self._on_thumb_ready)
        self._share_finished.connect(self._on_share_finished)

        self.worker = WatcherWorker(self.cfg, self)
        self.worker.status_changed.connect(self._on_status_changed)
        self.worker.progress_changed.connect(self._on_progress_changed)
        self.worker.scanning_changed.connect(self._on_scanning_changed)
        self.worker.scan_paused_changed.connect(self._on_scan_paused_changed)
        self.worker.clip_saved.connect(self._on_clip_saved)
        self.worker.copies_replaced.connect(self._on_copies_replaced)
        self.worker.batch_finished.connect(self._on_batch_finished)
        self.worker.error_occurred.connect(self._on_error)
        self.worker.warning_raised.connect(self._on_warning)
        if self.cfg.auto_watch_paused:
            self.worker.set_paused(True)
            self.btn_pause.setText("Auto-Watch: OFF")
            self.btn_pause.setObjectName("WatchToggleOff")
            _repolish(self.btn_pause)
            self.tray_pause_action.setText("Turn Auto-Watch ON")
        self.sound = SoundWatcher(lambda: self.cfg.recordings_dir, self)
        self.sound.checked.connect(self._on_sound_checked)
        self.sound_dialog.btn_check.clicked.connect(self.sound.check_now)
        if start_worker:
            self.worker.start()
            self.sound.start()

        if self._initial_ui_loaded:
            self.refresh_clips()
            self.refresh_sessions()
            self.refresh_steam_recording_status()

    # ---------- UI Construction ----------
    def _build_ui(self) -> None:
        root = QWidget()
        self.setCentralWidget(root)
        main_layout = QVBoxLayout(root)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # Header bar
        header = QFrame()
        header.setObjectName("HeaderBar")
        h_lay = QHBoxLayout(header)
        h_lay.setContentsMargins(16, 10, 16, 10)
        h_lay.setSpacing(8)

        self.status_dot = QLabel("●")
        self.status_dot.setStyleSheet("color: #22c55e; font-size: 14px;")
        self.status_label = ElidingLabel("Waiting for your next Apex game")
        self.status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.status_label.setStyleSheet("font-weight: 600;")
        self.last_result_label = ElidingLabel()  # how the last scan ended
        self.last_result_label.setObjectName("MutedHint")
        self.last_result_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.last_result_label.setVisible(False)

        texts = QGridLayout()
        texts.setHorizontalSpacing(8)
        texts.setVerticalSpacing(0)
        texts.setColumnStretch(1, 1)
        texts.addWidget(self.status_dot, 0, 0)
        texts.addWidget(self.status_label, 0, 1)
        texts.addWidget(self.last_result_label, 1, 1)
        h_lay.addLayout(texts, 1)

        self.btn_sound = QPushButton()
        self.btn_sound.clicked.connect(self._open_sound_dialog)
        self.sound_dialog = SoundDialog(self)
        self.sound_dialog.btn_check.clicked.connect(self._update_steam_warning_banner)
        self.sound_dialog.btn_settings.clicked.connect(self._open_audio_source_setting)
        self._show_sound_state()

        self.btn_scan_now = QPushButton("Scan now")
        self.btn_scan_now.setToolTip(
            "Scan every recording in your recordings folder that is not scanned yet. "
            "Clips that you saved in Steam are scanned in the Sessions tab."
        )
        self.btn_scan_now.clicked.connect(self._scan_now)

        self.btn_pause_scan = QPushButton("Pause Scan")
        self.btn_pause_scan.setVisible(False)
        self.btn_pause_scan.clicked.connect(self._toggle_pause_scan)

        self.btn_stop_scan = QPushButton("Stop Scan")
        self.btn_stop_scan.setObjectName("DangerBtn")
        self.btn_stop_scan.setVisible(False)
        self.btn_stop_scan.clicked.connect(self._cancel_scan)

        self.btn_pause = QPushButton("Auto-Watch: ON")
        self.btn_pause.setObjectName("WatchToggleOn")
        self.btn_pause.setToolTip(
            "Automatically scans finished Apex recordings in the background after you close the game. "
            "Click to turn Auto-Watch on or off."
        )
        self.btn_pause.clicked.connect(self._toggle_pause)

        self.btn_open_dir = QPushButton("Clips Folder")
        self.btn_open_dir.setToolTip("Open the folder with your clips.")
        self.btn_open_dir.clicked.connect(self._open_clips_folder)

        self.btn_theme = QPushButton("Light" if self.cfg.theme == "dark" else "Dark")
        self.btn_theme.setMinimumWidth(64)
        self.btn_theme.setToolTip("Switch between light and dark appearance.")
        self.btn_theme.clicked.connect(self._toggle_theme)

        # Scan now comes first: when it goes away, no other button moves under the mouse.
        for b in (self.btn_scan_now, self.btn_sound, self.btn_pause, self.btn_open_dir, self.btn_theme):
            h_lay.addWidget(b)

        main_layout.addWidget(header)

        # Progress bar strip (hidden when idle)
        self.progress_wrap = QWidget()
        p_lay = QHBoxLayout(self.progress_wrap)
        p_lay.setContentsMargins(16, 6, 16, 6)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setTextVisible(False)
        self.progress_text = ElidingLabel("")
        self.progress_text.setStyleSheet("font-size: 12px;")
        self.progress_text.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        p_lay.addWidget(self.progress_bar, 2)
        p_lay.addWidget(self.progress_text, 3)
        p_lay.addWidget(self.btn_pause_scan)
        p_lay.addWidget(self.btn_stop_scan)
        self.progress_wrap.setVisible(False)
        main_layout.addWidget(self.progress_wrap)

        # Optional warning banner when Steam Background Recording is OFF or Apex is disabled per-game
        self.steam_banner, self.lbl_steam_banner = self._make_banner(self._dismiss_steam_banner)
        main_layout.addWidget(self.steam_banner)

        # Problems found while watching (no sound, lost footage). Stays until the player dismisses it.
        self.notice_bar, self.lbl_notice = self._make_banner(self._dismiss_notice)
        main_layout.addWidget(self.notice_bar)

        # Tabs
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_clips_tab(), "Clips")
        self.tabs.addTab(self._build_sessions_tab(), "Sessions")
        self.tabs.addTab(self._build_settings_tab(), "Settings")
        self.tabs.currentChanged.connect(self._on_tab_changed)
        main_layout.addWidget(self.tabs, 1)

    def _build_clips_tab(self) -> QWidget:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(14, 12, 14, 14)

        splitter = QSplitter(Qt.Orientation.Horizontal)

        # Left: clip gallery list
        left = QWidget()
        left.setMinimumWidth(340)  # the titles stay readable in the smallest window
        l_lay = QVBoxLayout(left)
        l_lay.setContentsMargins(0, 0, 8, 0)
        l_lay.setSpacing(8)

        top_row = QHBoxLayout()
        self.clip_count_label = QLabel("Clips (0)")
        self.clip_count_label.setStyleSheet("font-weight: 700; font-size: 14px;")
        btn_refresh = QPushButton("Refresh")
        btn_refresh.clicked.connect(self.refresh_clips)
        top_row.addWidget(self.clip_count_label, 1)
        top_row.addWidget(btn_refresh)
        l_lay.addLayout(top_row)

        choice_row = QHBoxLayout()
        choice_row.setSpacing(6)
        self.cmb_clip_session = QComboBox()
        self.cmb_clip_session.setAccessibleName("Session")
        self.cmb_clip_session.addItem("All sessions (0)", "__all__")
        self.cmb_clip_session.setEnabled(False)
        self.cmb_clip_session.currentIndexChanged.connect(self._on_clip_choice_changed)
        self.cmb_clip_sort = QComboBox()
        self.cmb_clip_sort.setAccessibleName("Order of the clips")
        self.cmb_clip_sort.setToolTip("Best: squad wipes count most, then knocks, then elims and assists.")
        self.cmb_clip_sort.addItems(["Newest", "Best", "Longest"])
        self.cmb_clip_sort.currentIndexChanged.connect(self._on_clip_choice_changed)
        choice_row.addWidget(self.cmb_clip_session, 1)
        choice_row.addWidget(self.cmb_clip_sort)
        l_lay.addLayout(choice_row)

        filter_row = QHBoxLayout()
        filter_row.setSpacing(6)
        self.clip_filter = QButtonGroup(self)  # one of them is always on
        for text in ("All", "Wipes", "2+ knocks", "Starred"):
            btn = QPushButton(text)
            btn.setObjectName("ClipFilter")
            btn.setCheckable(True)
            self.clip_filter.addButton(btn)
            filter_row.addWidget(btn)
        self.btn_all_clips = self.clip_filter.buttons()[0]
        self.btn_all_clips.setChecked(True)
        self.clip_filter.buttonClicked.connect(self._on_clip_choice_changed)
        l_lay.addLayout(filter_row)

        self.clip_list = ClipList()
        self.clip_list.currentItemChanged.connect(self._on_clip_selected)
        self.clip_list.itemClicked.connect(self._on_clip_clicked)
        self.clip_list.star_clicked.connect(self._on_star_clicked)
        delete_key = QShortcut(QKeySequence(Qt.Key.Key_Delete), self.clip_list, context=Qt.ShortcutContext.WidgetShortcut)
        delete_key.activated.connect(self._delete_current_clip)
        l_lay.addWidget(self.clip_list, 1)

        self.empty_panel = QWidget()
        self.empty_panel.setObjectName("FieldWrap")  # transparent
        ep_lay = QVBoxLayout(self.empty_panel)
        ep_lay.setContentsMargins(16, 24, 16, 24)
        ep_lay.setSpacing(14)
        ep_lay.addStretch(1)

        self.empty_label = QLabel()
        self.empty_label.setStyleSheet("background: transparent;")
        self.empty_label.setWordWrap(True)
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        ep_lay.addWidget(self.empty_label)

        self.btn_empty_go_sessions = QPushButton("Scan older recordings")
        self.btn_empty_go_sessions.clicked.connect(self._open_sessions_tab)
        ep_lay.addWidget(self.btn_empty_go_sessions, alignment=Qt.AlignmentFlag.AlignCenter)
        ep_lay.addStretch(1)

        self.empty_panel.setVisible(False)
        QVBoxLayout(self.clip_list).addWidget(self.empty_panel)  # inside: if the list were hidden, it would lose the keys

        # Right: built-in video player
        right = QWidget()
        r_lay = QVBoxLayout(right)
        r_lay.setContentsMargins(8, 0, 0, 0)
        r_lay.setSpacing(10)

        self.now_playing_label = ElidingLabel("Select a clip to watch")
        self.now_playing_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.now_playing_label.setStyleSheet("font-weight: 700; font-size: 14px;")
        r_lay.addWidget(self.now_playing_label)

        video_frame = QFrame()
        video_frame.setStyleSheet("background-color: #090a0d; border: 1px solid #252a34; border-radius: 8px;")
        v_lay = QVBoxLayout(video_frame)
        v_lay.setContentsMargins(2, 2, 2, 2)
        self.player_stack = QStackedWidget()
        self.clip_poster = ClipPoster()
        self.clip_poster.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.video_widget = QVideoWidget()
        self.player_stack.addWidget(self.clip_poster)
        self.player_stack.addWidget(self.video_widget)
        v_lay.addWidget(self.player_stack)
        r_lay.addWidget(video_frame, 1)

        self.seek_slider = SeekBar()
        self.seek_slider.setAccessibleName("Place in the clip")
        self.seek_slider.setRange(0, 0)
        self.seek_slider.sliderPressed.connect(self._on_seek_start)
        self.seek_slider.sliderReleased.connect(self._on_seek_end)
        self.seek_slider.sliderMoved.connect(self._on_seek_moved)
        r_lay.addWidget(self.seek_slider)

        # Controls bar
        ctrl = QHBoxLayout()
        ctrl.setSpacing(10)
        self.btn_play = QPushButton("Play")
        self.btn_play.setMinimumWidth(78)
        self.btn_play.clicked.connect(self._toggle_play)

        self.time_label = QLabel("00:00 / 00:00")
        self.time_label.setStyleSheet("font-family: Consolas, monospace;")

        self.btn_mute = QPushButton("Unmute" if self.cfg.player_muted else "Mute")
        self.btn_mute.setMinimumWidth(58)
        self.btn_mute.setToolTip("Mute or unmute clip playback.")
        self.btn_mute.clicked.connect(self._toggle_mute)
        self.vol_slider = QSlider(Qt.Orientation.Horizontal)
        self.vol_slider.setAccessibleName("Volume")
        self.vol_slider.setRange(0, 100)
        self.vol_slider.setValue(0 if self.cfg.player_muted else self.cfg.player_volume)
        self.vol_slider.setFixedWidth(90)
        self.vol_slider.valueChanged.connect(self._on_volume_changed)

        ctrl.addWidget(self.btn_play)
        ctrl.addWidget(self.time_label)
        ctrl.addStretch(1)
        ctrl.addWidget(self.btn_mute)
        ctrl.addWidget(self.vol_slider)
        r_lay.addLayout(ctrl)

        # Share bar (WhatsApp / Discord H.264 copy)
        share_row = QHBoxLayout()
        share_row.setSpacing(10)
        self.btn_share = QPushButton("Save for WhatsApp / Discord (H.264)")
        self.btn_share.setToolTip(
            "Convert this clip to a WhatsApp- and Discord-friendly H.264 MP4 (under 16 MB), "
            "copy it to the clipboard, and show it in Explorer."
        )
        self.btn_share.clicked.connect(self._share_current_clip)
        self.lbl_share_status = ElidingLabel("")
        self.lbl_share_status.setObjectName("MutedHint")
        self.lbl_share_status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        share_row.addWidget(self.btn_share)
        share_row.addWidget(self.lbl_share_status, 1)
        r_lay.addLayout(share_row)

        # File actions bar
        actions = QHBoxLayout()
        self.btn_reveal = QPushButton("Show in Explorer")
        self.btn_reveal.clicked.connect(self._reveal_current_clip)
        self.btn_external = QPushButton("Open in External Player")
        self.btn_external.clicked.connect(self._open_external_player)
        self.btn_delete = QPushButton("Delete Clip")
        self.btn_delete.setObjectName("DangerBtn")
        self.btn_delete.clicked.connect(self._delete_current_clip)

        actions.addWidget(self.btn_reveal)
        actions.addWidget(self.btn_external)
        actions.addStretch(1)
        actions.addWidget(self.btn_delete)
        r_lay.addLayout(actions)

        splitter.addWidget(left)
        splitter.addWidget(right)
        splitter.setSizes([360, 740])
        lay.addWidget(splitter, 1)
        for widget in (*tab.findChildren(QPushButton), self.vol_slider, self.cmb_clip_session, self.cmb_clip_sort):
            widget.setFocusPolicy(Qt.FocusPolicy.TabFocus)  # a click must not take the player keys from the list
        return tab

    def _build_sessions_tab(self) -> QWidget:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        # Live 4-step workflow guide bar for beginners (until there are clips)
        self.step_bar = QFrame()
        self.step_bar.setObjectName("StepBar")
        sb_lay = QHBoxLayout(self.step_bar)
        sb_lay.setContentsMargins(12, 8, 12, 8)
        sb_lay.setSpacing(8)
        self.step_labels = []
        default_steps = [
            "1. Choose Folder",
            "2. Pick Sessions",
            "3. Scan Selected",
            "4. Watch in Clips",
        ]
        for idx, title in enumerate(default_steps):
            lbl = QLabel(title)
            lbl.setObjectName("StepPill")
            lbl.setProperty("stepState", "pending")
            self.step_labels.append(lbl)
            sb_lay.addWidget(lbl)
            if idx < len(default_steps) - 1:
                arr = QLabel("→")
                arr.setObjectName("StepArrow")
                sb_lay.addWidget(arr)
        sb_lay.addStretch(1)
        lay.addWidget(self.step_bar)

        # Folder picker bar (choosing a folder lists sessions; NEVER auto-scans)
        folder_row = QHBoxLayout()
        folder_row.setSpacing(8)
        lbl_src = QLabel("Source Folder:")
        lbl_src.setStyleSheet("font-weight: 600;")
        self.ed_session_dir = QLineEdit(self._session_source_dir)
        self.ed_session_dir.setReadOnly(True)
        btn_choose = QPushButton("Choose Folder...")
        btn_choose.clicked.connect(self._choose_session_folder)
        btn_ref = QPushButton("Refresh")
        btn_ref.clicked.connect(self.refresh_sessions)
        self.btn_clear_cache = QPushButton("Forget scan history")
        self.btn_clear_cache.setToolTip(
            "All recordings count as not scanned again. Your clips are kept. "
            "If a fight is saved again, its older copy goes to the Recycle Bin."
        )
        self.btn_clear_cache.clicked.connect(self._clear_cache)

        folder_row.addWidget(lbl_src)
        folder_row.addWidget(self.ed_session_dir, 1)
        folder_row.addWidget(btn_choose)
        folder_row.addWidget(btn_ref)
        folder_row.addWidget(self.btn_clear_cache)
        lay.addLayout(folder_row)

        # Selection & Scan actions bar
        act_row = QHBoxLayout()
        act_row.setSpacing(8)
        btn_sel_new = QPushButton("Select Unscanned")
        btn_sel_new.clicked.connect(self._select_unscanned_sessions)
        btn_sel_all = QPushButton("Select All")
        btn_sel_all.clicked.connect(lambda: self._set_all_session_checks(True))
        btn_sel_none = QPushButton("Clear")
        btn_sel_none.clicked.connect(lambda: self._set_all_session_checks(False))

        self.cb_force_rescan = QCheckBox("Scan again")
        self.cb_force_rescan.setToolTip(
            "Also scan recordings that were scanned before, for example after you changed the clip settings. "
            "Older copies of the same fight go to the Recycle Bin. Stars are kept."
        )

        self.btn_scan_selected = QPushButton("Scan Selected (0)")
        self.btn_scan_selected.setObjectName("PrimaryBtn")
        self.btn_scan_selected.setEnabled(False)
        self.btn_scan_selected.clicked.connect(self._scan_selected_sessions)
        self.btn_delete_sessions = QPushButton("Delete Selected")
        self.btn_delete_sessions.setObjectName("DangerBtn")
        self.btn_delete_sessions.setEnabled(False)
        self.btn_delete_sessions.setToolTip(
            "Move the ticked recordings to the Recycle Bin. The clips that Apex Clipper made are kept."
        )
        self.btn_delete_sessions.clicked.connect(self._delete_selected_sessions)

        act_row.addWidget(btn_sel_new)
        act_row.addWidget(btn_sel_all)
        act_row.addWidget(btn_sel_none)
        act_row.addSpacing(10)
        act_row.addWidget(self.cb_force_rescan)
        act_row.addStretch(1)
        act_row.addWidget(self.btn_scan_selected)
        act_row.addWidget(self.btn_delete_sessions)
        lay.addLayout(act_row)

        # Sessions table
        self.session_table = QTableWidget(0, 6)
        self.session_table.setHorizontalHeaderLabels(["Session", "Type", "Length", "Size", "Status", "Notes"])
        self.session_table.verticalHeader().setVisible(False)
        self.session_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.session_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.session_table.setTabKeyNavigation(False)  # else Tab never leaves the table again
        hdr = self.session_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        self.session_table.itemChanged.connect(self._on_session_item_changed)
        self.session_table.cellClicked.connect(self._on_session_cell_clicked)
        lay.addWidget(self.session_table, 1)

        self.no_sessions_label = QLabel()  # in place of an empty table
        self.no_sessions_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.no_sessions_label.setWordWrap(True)
        lay.addWidget(self.no_sessions_label, 1)

        feedback_row = QHBoxLayout()
        feedback_row.setSpacing(10)
        self.session_feedback = QLabel()
        self.session_feedback.setStyleSheet("font-size: 12px;")
        self.session_feedback.setWordWrap(True)
        self.btn_watch_new_clips = QPushButton("Watch New Clips →")
        self.btn_watch_new_clips.setObjectName("SuccessBtn")
        self.btn_watch_new_clips.setVisible(False)
        self.btn_watch_new_clips.clicked.connect(self._open_clips_tab)
        feedback_row.addWidget(self.session_feedback, 1)
        feedback_row.addWidget(self.btn_watch_new_clips)
        lay.addLayout(feedback_row)
        return tab

    def _make_info_btn(self, key: str) -> QToolButton:
        title, tip, body = SETTING_INFO[key]
        btn = QToolButton()
        btn.setText("?")
        btn.setObjectName("InfoBtn")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setToolTip(f"{tip} (Click for details)")
        btn.setAccessibleName(f"Help: {title}")
        btn.setAccessibleDescription(tip)
        btn.clicked.connect(lambda _checked=False, t=title, b=body: QMessageBox.information(self, t, b))
        self._info_buttons[key] = btn
        return btn

    def _with_info(self, item: QWidget | QHBoxLayout, key: str, *, stretch_after: bool = True) -> QWidget:
        wrap = QWidget()
        wrap.setObjectName("FieldWrap")
        row = QHBoxLayout(wrap)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        if isinstance(item, QHBoxLayout):
            row.addLayout(item, 1)
        else:
            row.addWidget(item)
        row.addWidget(self._make_info_btn(key))
        if stretch_after:
            row.addStretch(1)
        self._name_for_screen_readers(wrap, key)
        return wrap

    def _name_for_screen_readers(self, row: QWidget, key: str) -> None:
        """Let the fields and buttons of a row say which setting they belong to."""
        title, tip, _ = SETTING_INFO[key]
        fields = [w for w in row.findChildren(QWidget) if isinstance(w, (QLineEdit, QAbstractSpinBox, QComboBox, QCheckBox))]
        boxes = row.findChildren(QCheckBox)
        for field in fields:
            field.setAccessibleName(f"{title}: {field.text()}" if len(boxes) > 1 else title)
            field.setAccessibleDescription(tip)
        for btn in row.findChildren(QPushButton):
            btn.setAccessibleName(f"{btn.accessibleName() or btn.text().rstrip('.')}: {title}")

    def _make_advanced_drawer(
        self, collapsed_label: str, expanded_label: str
    ) -> tuple[QPushButton, QFrame, QFormLayout]:
        col_txt = f"▸  {collapsed_label.replace('&', '&&')}"
        exp_txt = f"▾  {expanded_label.replace('&', '&&')}"
        btn = QPushButton(col_txt)
        btn.setObjectName("AdvancedToggleBtn")
        btn.setCheckable(True)
        btn.setChecked(False)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)

        drawer = QFrame()
        drawer.setObjectName("AdvancedDrawer")
        drawer.setVisible(False)
        d_form = QFormLayout(drawer)
        d_form.setContentsMargins(14, 12, 14, 12)
        d_form.setSpacing(10)
        d_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        def _on_toggle(checked: bool) -> None:
            drawer.setVisible(checked)
            btn.setText(exp_txt if checked else col_txt)

        btn.toggled.connect(_on_toggle)
        return btn, drawer, d_form

    def _aligned_label(self, text: str, width: int) -> QLabel:
        lbl = QLabel(text)
        lbl.setMinimumWidth(width)
        lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        return lbl

    def _build_settings_tab(self) -> QWidget:
        tab = QWidget()
        outer = QVBoxLayout(tab)
        outer.setContentsMargins(20, 14, 20, 16)
        outer.setSpacing(12)

        scroll = QScrollArea()
        scroll.setObjectName("SettingsScroll")
        scroll.setWidgetResizable(True)
        self.settings_scroll = scroll
        scroll_content = QWidget()
        sc_lay = QVBoxLayout(scroll_content)
        sc_lay.setContentsMargins(4, 4, 12, 4)

        auto_tune_card = QFrame()
        auto_tune_card.setObjectName("SetupCard")
        at_lay = QVBoxLayout(auto_tune_card)
        at_lay.setContentsMargins(14, 10, 14, 10)
        at_lay.setSpacing(4)

        at_hdr = QHBoxLayout()
        at_hdr.setSpacing(8)
        self.cb_allow_hw_detect = QCheckBox(
            "Allow local hardware check to auto-tune defaults (100% offline — no data collected, saved, or sent)"
        )
        self.cb_allow_hw_detect.setStyleSheet("font-weight: 600;")
        self.cb_allow_hw_detect.setChecked(bool(self.cfg.allow_hardware_detection))
        self.cb_allow_hw_detect.toggled.connect(self._on_hw_permission_toggled)
        at_hdr.addWidget(self.cb_allow_hw_detect, 1)
        at_hdr.addWidget(self._make_info_btn("allow_hardware_detection"))
        at_lay.addLayout(at_hdr)
        self._name_for_screen_readers(auto_tune_card, "allow_hardware_detection")

        self.lbl_app_hw_summary = QLabel("")
        self.lbl_app_hw_summary.setObjectName("MutedHint")
        self.lbl_app_hw_summary.setWordWrap(True)
        at_lay.addWidget(self.lbl_app_hw_summary)
        sc_lay.addWidget(auto_tune_card)
        sc_lay.addSpacing(10)

        app_label_w = 235
        form = QFormLayout()
        form.setSpacing(11)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        # --- Basic Settings (always shown) ---
        rec_row = QHBoxLayout()
        self.ed_rec_dir = QLineEdit(self.cfg.recordings_dir)
        btn_rec = QPushButton("Browse...")
        btn_rec.clicked.connect(lambda: self._browse_dir(self.ed_rec_dir))
        rec_row.addWidget(self.ed_rec_dir, 1)
        rec_row.addWidget(btn_rec)
        form.addRow(
            self._aligned_label("Steam Recordings Folder:", app_label_w),
            self._with_info(rec_row, "recordings_dir", stretch_after=False),
        )

        out_row = QHBoxLayout()
        self.ed_out_dir = QLineEdit(self.cfg.output_dir)
        btn_out = QPushButton("Browse...")
        btn_out.clicked.connect(lambda: self._browse_dir(self.ed_out_dir))
        out_row.addWidget(self.ed_out_dir, 1)
        out_row.addWidget(btn_out)
        form.addRow(
            self._aligned_label("Exported Clips Folder:", app_label_w),
            self._with_info(out_row, "output_dir", stretch_after=False),
        )

        self.sp_pre = QSpinBox()
        self.sp_pre.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.sp_pre.setRange(3, 120)
        self.sp_pre.setSuffix(" s")
        self.sp_pre.setMaximumWidth(120)
        pre_wrap, _, _ = self._with_step_controls(self.sp_pre)
        form.addRow(
            self._aligned_label("Seconds Before First Knock/Kill:", app_label_w),
            self._with_info(pre_wrap, "pre_sec"),
        )

        self.sp_post = QSpinBox()
        self.sp_post.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.sp_post.setRange(2, 60)
        self.sp_post.setSuffix(" s")
        self.sp_post.setMaximumWidth(120)
        post_wrap, _, _ = self._with_step_controls(self.sp_post)
        form.addRow(
            self._aligned_label("Seconds After Last Event:", app_label_w),
            self._with_info(post_wrap, "post_sec"),
        )

        self.cb_autostart = QCheckBox("Start automatically with Windows (minimized to system tray)")
        form.addRow("", self._with_info(self.cb_autostart, "autostart"))

        self.cb_notify = QCheckBox("Show Windows notification when new clips are saved")
        form.addRow("", self._with_info(self.cb_notify, "notify_on_clips"))

        self.cb_min_tray = QCheckBox("Minimize to system tray when closing window")
        form.addRow("", self._with_info(self.cb_min_tray, "minimize_to_tray"))

        sc_lay.addLayout(form)
        sc_lay.addSpacing(8)

        # --- Advanced Detection & Clipping Settings (collapsed by default) ---
        self.btn_app_advanced, self.app_advanced_box, adv_form = self._make_advanced_drawer(
            "Advanced Detection & Clipping Settings  (Speed Mode, GPU/CPU, Workers, Sample Rate, Merge Gap, Wait Time)",
            "Hide Advanced Detection & Clipping Settings",
        )
        adv_label_w = app_label_w - 14

        self.cmb_speed = QComboBox()
        self.cmb_speed.addItem("Accurate — GPU + Template Filter (~1 fps, full recall)", "accurate")
        self.cmb_speed.addItem("Turbo — 3s Keyframes (~4x faster, can miss brief single knocks)", "turbo")
        self.cmb_speed.setMaximumWidth(460)
        self.cmb_speed.currentIndexChanged.connect(self._update_speed_dependent_controls)
        adv_form.addRow(
            self._aligned_label("Scan Speed Mode:", adv_label_w),
            self._with_info(self.cmb_speed, "speed_mode"),
        )

        self.cmb_device = QComboBox()
        self._populate_device_combo(self.cfg.decode_device)
        self.cmb_device.setMaximumWidth(460)
        self.cmb_device.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)  # the hardware check changes the texts
        self.cmb_device.currentIndexChanged.connect(self._update_auto_worker_label)
        adv_form.addRow(
            self._aligned_label("Processing Hardware:", adv_label_w),
            self._with_info(self.cmb_device, "decode_device"),
        )

        self.cmb_workers = QComboBox()
        self.cmb_workers.addItem("Auto (Standard — 2 workers)", 0)
        self.cmb_workers.addItem("1 worker (Lightest background load)", 1)
        self.cmb_workers.addItem("2 workers (Balanced)", 2)
        self.cmb_workers.addItem("4 workers (Fastest)", 4)
        self.cmb_workers.setMaximumWidth(360)
        self.cmb_workers.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self._update_auto_worker_label()
        self._update_app_hw_summary_label()
        self.cmb_workers.setToolTip(
            "Turbo mode ignores the parallel decode worker count; this setting applies only to Accurate mode."
        )
        adv_form.addRow(
            self._aligned_label("Parallel Decode Workers:", adv_label_w),
            self._with_info(self.cmb_workers, "decode_workers"),
        )

        self.sp_fps = QDoubleSpinBox()
        self.sp_fps.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.sp_fps.setRange(0.5, 4.0)
        self.sp_fps.setSingleStep(0.5)
        self.sp_fps.setSuffix(" fps")
        self.sp_fps.setMaximumWidth(120)
        self.sp_fps.setToolTip("Turbo mode ignores the Accurate Mode sample rate.")
        fps_wrap, fps_down, fps_up = self._with_step_controls(self.sp_fps)
        self._fps_step_btns = (fps_down, fps_up)
        adv_form.addRow(
            self._aligned_label("Accurate Mode Sample Rate:", adv_label_w),
            self._with_info(fps_wrap, "fps"),
        )

        self.sp_merge = QSpinBox()
        self.sp_merge.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.sp_merge.setRange(5, 120)
        self.sp_merge.setSuffix(" s")
        self.sp_merge.setMaximumWidth(120)
        merge_wrap, _, _ = self._with_step_controls(self.sp_merge)
        adv_form.addRow(
            self._aligned_label("Fight Merge Gap (no overlap):", adv_label_w),
            self._with_info(merge_wrap, "merge_gap"),
        )

        self.sp_idle = QSpinBox()
        self.sp_idle.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.sp_idle.setRange(20, 900)
        self.sp_idle.setSuffix(" s")
        self.sp_idle.setMaximumWidth(120)
        idle_wrap, _, _ = self._with_step_controls(self.sp_idle)
        adv_form.addRow(
            self._aligned_label("Wait After Game Closes:", adv_label_w),
            self._with_info(idle_wrap, "idle_sec"),
        )

        sc_lay.addWidget(self.btn_app_advanced)
        sc_lay.addWidget(self.app_advanced_box)

        self._apply_settings_to_ui(self.cfg, autostart=is_autostart_enabled())

        sc_lay.addSpacing(14)
        self.steam_card = self._build_steam_recording_card()
        sc_lay.addWidget(self.steam_card)
        sc_lay.addSpacing(8)
        self.lbl_app_version = QLabel(f"Apex Clipper v{__version__}")
        self.lbl_app_version.setObjectName("MutedHint")
        self.lbl_app_version.setAlignment(Qt.AlignmentFlag.AlignRight)
        sc_lay.addWidget(self.lbl_app_version)
        sc_lay.addStretch(1)
        scroll.setWidget(scroll_content)
        for field in scroll_content.findChildren(QComboBox) + scroll_content.findChildren(QAbstractSpinBox):
            # A field that comes under the mouse while the player scrolls must keep its value: the page gets the wheel
            field.wheelEvent = lambda event: event.ignore()
            field.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        outer.addWidget(scroll, 1)

        save_row = QHBoxLayout()
        save_row.setSpacing(10)
        self.btn_save_settings = QPushButton("Save App Settings")
        self.btn_save_settings.setObjectName("PrimaryBtn")
        self.btn_save_settings.setEnabled(False)
        self.btn_save_settings.clicked.connect(self._save_settings)
        self.btn_reset_defaults = QPushButton("Reset to Recommended")
        self.btn_reset_defaults.setToolTip(
            "Reset scan, timing, hardware, notification, and tray settings to the recommended values. "
            "Your folders and the start with Windows stay as they are."
        )
        self.btn_reset_defaults.clicked.connect(self._reset_settings_to_defaults)
        self.btn_run_setup = QPushButton("Run Setup Guide...")
        self.btn_run_setup.setToolTip("Open the Steam recordings folder setup & validation popup.")
        self.btn_run_setup.clicked.connect(self._run_setup_guide)
        self.settings_status = QLabel("")
        self.settings_status.setObjectName("SettingsStatus")
        self.settings_status.setWordWrap(True)
        save_row.addWidget(self.btn_save_settings)
        save_row.addWidget(self.btn_reset_defaults)
        save_row.addWidget(self.btn_run_setup)
        save_row.addWidget(self.settings_status, 1)
        outer.addLayout(save_row)
        self._saved_app_form = self._app_form()
        self._connect_app_fields()
        self._update_speed_dependent_controls()
        return tab

    def _build_steam_recording_card(self) -> QFrame:
        card = QFrame()
        card.setObjectName("SteamCard")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        hdr = QHBoxLayout()
        hdr.setSpacing(10)
        title = QLabel("Steam Game Recording")
        title.setStyleSheet("font-size: 14px; font-weight: 700; background: transparent;")
        self.lbl_steam_status = QLabel("Checking Steam...")
        self.lbl_steam_status.setObjectName("SteamStatusBadge")
        self.lbl_steam_status.setProperty("steamState", "unknown")
        self.btn_steam_recommend = QPushButton("Use Recommended for My PC")
        self.btn_steam_recommend.setToolTip(
            "Fill Steam Game Recording settings with optimal values based on your detected GPU, CPU, RAM, screen, and free disk space."
        )
        self.btn_steam_recommend.clicked.connect(self._fill_recommended_steam_settings)
        hdr.addWidget(title)
        hdr.addWidget(self.lbl_steam_status)
        hdr.addStretch(1)
        lay.addLayout(hdr)

        self.lbl_hw_summary = QLabel("")
        self.lbl_hw_summary.setObjectName("MutedHint")
        self.lbl_hw_summary.setWordWrap(True)
        hint_row = QHBoxLayout()  # not beside the status: a long one would make the page too wide for a small window
        hint_row.setSpacing(10)
        hint_row.addWidget(self.lbl_hw_summary, 1)
        hint_row.addWidget(self.btn_steam_recommend)
        lay.addLayout(hint_row)

        self.lbl_steam_gate = QLabel("")
        self.lbl_steam_gate.setObjectName("SteamGateLabel")
        self.lbl_steam_gate.setProperty("gateState", "unavailable")
        self.lbl_steam_gate.setWordWrap(True)
        lay.addWidget(self.lbl_steam_gate)

        steam_label_w = 175
        form = QFormLayout()
        form.setSpacing(10)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self._steam_basic_form = form

        # --- Bare-Minimum Basic Steam Recording Settings (always shown) ---
        self.cmb_steam_account = QComboBox()
        self.cmb_steam_account.setMaximumWidth(460)
        self.cmb_steam_account.currentIndexChanged.connect(self._on_steam_account_changed)
        self._steam_account_field = self._with_info(self.cmb_steam_account, "steam_account")
        form.addRow(
            self._aligned_label("Steam Account:", steam_label_w),
            self._steam_account_field,
        )

        self.cmb_steam_mode = QComboBox()
        for m_val in (MODE_BACKGROUND, MODE_MANUAL, MODE_OFF):
            self.cmb_steam_mode.addItem(MODE_LABELS[m_val], m_val)
        self.cmb_steam_mode.setMaximumWidth(460)
        self.cmb_steam_mode.currentIndexChanged.connect(self._update_steam_dependent_controls)
        form.addRow(
            self._aligned_label("Recording Mode:", steam_label_w),
            self._with_info(self.cmb_steam_mode, "steam_mode"),
        )

        self.sp_steam_minutes = QSpinBox()
        self.sp_steam_minutes.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.sp_steam_minutes.setRange(MIN_BACKGROUND_MINUTES, 9999)
        self.sp_steam_minutes.setSingleStep(15)
        self.sp_steam_minutes.setSuffix(" min")
        self.sp_steam_minutes.setMaximumWidth(130)
        min_wrap, min_down, min_up = self._with_step_controls(self.sp_steam_minutes)
        self._steam_min_step_btns = (min_down, min_up)
        self.lbl_steam_cost = QLabel("")
        self.lbl_steam_cost.setObjectName("MutedHint")
        self.sp_steam_minutes.valueChanged.connect(self._update_steam_cost_label)
        min_field = self._with_info(min_wrap, "steam_minutes")
        min_field.layout().insertWidget(2, self.lbl_steam_cost)
        form.addRow(self._aligned_label("Recording Length:", steam_label_w), min_field)

        self.cmb_steam_audio = QComboBox()
        for a_val, a_label in AUDIO_OPTIONS:
            self.cmb_steam_audio.addItem(a_label, a_val)
        self.cmb_steam_audio.setMaximumWidth(400)
        form.addRow(
            self._aligned_label("Audio Source:", steam_label_w),
            self._with_info(self.cmb_steam_audio, "steam_audio"),
        )

        self.cb_steam_reenable_apex = QCheckBox(
            "Record Apex again (it is switched off in Steam's settings for single games)"
        )
        self.cb_steam_reenable_apex.setVisible(False)
        form.addRow("", self.cb_steam_reenable_apex)

        lay.addLayout(form)

        # --- Advanced Steam Recording Settings (collapsed by default) ---
        self.btn_steam_advanced, self.steam_advanced_box, sadv_form = self._make_advanced_drawer(
            "Advanced Steam Recording Settings  (Quality, Resolution, FPS, H.265/H.264 Codec, Microphone, Folder)",
            "Hide Advanced Steam Recording Settings",
        )
        sadv_label_w = steam_label_w - 14

        self.cmb_steam_quality = QComboBox()
        for q_key, q_label in QUALITY_PRESETS:
            self.cmb_steam_quality.addItem(q_label, q_key)
        self.cmb_steam_quality.setMaximumWidth(300)
        self.cmb_steam_quality.currentIndexChanged.connect(self._update_steam_cost_label)
        sadv_form.addRow(
            self._aligned_label("Video Quality:", sadv_label_w),
            self._with_info(self.cmb_steam_quality, "steam_quality"),
        )

        self.cmb_steam_height = QComboBox()
        for h_val, h_label in VIDEO_MAX_HEIGHTS:
            self.cmb_steam_height.addItem(h_label, h_val)
        self.cmb_steam_height.setMaximumWidth(300)
        self.cmb_steam_height.currentIndexChanged.connect(self._update_steam_cost_label)
        sadv_form.addRow(
            self._aligned_label("Max Video Height:", sadv_label_w),
            self._with_info(self.cmb_steam_height, "steam_height"),
        )

        self.cmb_steam_fps = QComboBox()
        for fps_val in reversed(MAX_FPS_OPTIONS):
            self.cmb_steam_fps.addItem(f"{fps_val} fps", fps_val)
        self.cmb_steam_fps.setMaximumWidth(180)
        sadv_form.addRow(
            self._aligned_label("Max Frame Rate:", sadv_label_w),
            self._with_info(self.cmb_steam_fps, "steam_fps"),
        )

        self.cb_steam_hw_encode = QCheckBox("Use GPU Hardware Encoding (Recommended — lowest FPS impact)")
        self.cb_steam_hw_encode.toggled.connect(self._update_steam_dependent_controls)
        sadv_form.addRow(
            self._aligned_label("Video Encoder:", sadv_label_w),
            self._with_info(self.cb_steam_hw_encode, "steam_hw_encode"),
        )

        self.cmb_steam_codec = QComboBox()
        self.cmb_steam_codec.addItem("H.265 / HEVC (Sharper — GPU only, not for WhatsApp)", "h265")
        self.cmb_steam_codec.addItem("H.264 (Works on WhatsApp, phones, Discord)", "h264")
        self.cmb_steam_codec.setMaximumWidth(400)
        sadv_form.addRow(
            self._aligned_label("Recording Codec:", sadv_label_w),
            self._with_info(self.cmb_steam_codec, "steam_codec"),
        )

        mic_row = QHBoxLayout()
        mic_row.setSpacing(14)
        self.cb_steam_mic = QCheckBox("Record Microphone")
        self.cb_steam_mic.toggled.connect(self._update_steam_dependent_controls)
        self.cb_steam_mic_mono = QCheckBox("Force Mono")
        self.cb_steam_mic_agc = QCheckBox("Auto Gain Control")
        mic_row.addWidget(self.cb_steam_mic)
        mic_row.addWidget(self.cb_steam_mic_mono)
        mic_row.addWidget(self.cb_steam_mic_agc)
        sadv_form.addRow(
            self._aligned_label("Microphone:", sadv_label_w),
            self._with_info(mic_row, "steam_mic"),
        )

        self.cmb_steam_export_codec = QComboBox()
        for ec_val, ec_label in EXPORT_CODEC_OPTIONS:
            self.cmb_steam_export_codec.addItem(ec_label, ec_val)
        self.cmb_steam_export_codec.setMaximumWidth(320)
        sadv_form.addRow(
            self._aligned_label("Steam Viewer Export:", sadv_label_w),
            self._with_info(self.cmb_steam_export_codec, "steam_export_codec"),
        )

        srec_row = QHBoxLayout()
        self.ed_steam_rec_dir = QLineEdit()
        self.ed_steam_rec_dir.setPlaceholderText("Steam default (userdata\\<account>\\gamerecordings)")
        btn_srec_browse = QPushButton("Browse...")
        btn_srec_browse.clicked.connect(self._browse_steam_rec_dir)
        btn_srec_default = QPushButton("Use Default")
        btn_srec_default.setToolTip("Clear custom folder so Steam uses its default userdata gamerecordings folder.")
        btn_srec_default.clicked.connect(self._reset_steam_rec_dir)
        self._steam_rec_btns = (btn_srec_browse, btn_srec_default)
        srec_row.addWidget(self.ed_steam_rec_dir, 1)
        srec_row.addWidget(btn_srec_browse)
        srec_row.addWidget(btn_srec_default)
        sadv_form.addRow(
            self._aligned_label("Steam Recordings Folder:", sadv_label_w),
            self._with_info(srec_row, "steam_rec_dir", stretch_after=False),
        )

        lay.addWidget(self.btn_steam_advanced)
        lay.addWidget(self.steam_advanced_box)

        # Keep folder-sync option visible outside the Advanced drawer so Apply never silently changes watched folder
        self.cb_sync_clipper_dir = QCheckBox("After Apply, Apex Clipper watches the folder that Steam records into")
        self.cb_sync_clipper_dir.setChecked(True)
        lay.addWidget(self.cb_sync_clipper_dir)

        # Mark Steam form dirty on user changes
        for w in (
            self.cmb_steam_mode,
            self.sp_steam_minutes,
            self.cmb_steam_quality,
            self.cmb_steam_height,
            self.cmb_steam_fps,
            self.cb_steam_hw_encode,
            self.cmb_steam_codec,
            self.cmb_steam_audio,
            self.cb_steam_mic,
            self.cb_steam_mic_mono,
            self.cb_steam_mic_agc,
            self.cmb_steam_export_codec,
            self.ed_steam_rec_dir,
            self.cb_steam_reenable_apex,
        ):
            for sig_name in ("currentIndexChanged", "valueChanged", "textChanged", "toggled"):
                sig = getattr(w, sig_name, None)
                if sig is not None:
                    sig.connect(self._on_steam_field_edited)

        act_row = QHBoxLayout()
        act_row.setSpacing(10)
        self.btn_steam_apply = QPushButton("Apply to Steam Config")
        self.btn_steam_apply.setObjectName("SteamApplyBtn")
        self.btn_steam_apply.setEnabled(False)
        self.btn_steam_apply.clicked.connect(self._apply_steam_recording_settings)
        self.lbl_steam_feedback = QLabel("")
        self.lbl_steam_feedback.setWordWrap(True)
        self.lbl_steam_feedback.setStyleSheet("font-size: 12px; font-weight: 600; background: transparent;")
        act_row.addWidget(self.btn_steam_apply)
        act_row.addWidget(self.lbl_steam_feedback, 1)
        lay.addLayout(act_row)

        caveat = QLabel(
            "Safety: Only changed values are written to localconfig.vdf, only while Steam is completely closed, and after a "
            "backup of the recording settings. They take effect on next Steam launch. Changing the folder applies to new recordings "
            "(existing files are not moved)."
        )
        caveat.setObjectName("MutedHint")
        caveat.setWordWrap(True)
        lay.addWidget(caveat)

        return card

    def _with_step_controls(self, spin: QAbstractSpinBox) -> tuple[QWidget, QPushButton, QPushButton]:
        wrap = QWidget()
        wrap.setObjectName("FieldWrap")
        row = QHBoxLayout(wrap)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        btn_down = QPushButton("−")
        btn_down.setObjectName("StepControlBtn")
        btn_down.setFixedSize(30, 30)
        btn_down.setToolTip("Decrease value")
        btn_down.setAccessibleName("Decrease")
        btn_down.clicked.connect(lambda _checked=False, target=spin: target.stepDown())
        btn_up = QPushButton("+")
        btn_up.setObjectName("StepControlBtn")
        btn_up.setFixedSize(30, 30)
        btn_up.setToolTip("Increase value")
        btn_up.setAccessibleName("Increase")
        btn_up.clicked.connect(lambda _checked=False, target=spin: target.stepUp())
        row.addWidget(btn_down)
        row.addWidget(spin)
        row.addWidget(btn_up)
        return wrap, btn_down, btn_up

    def _app_form(self) -> dict[str, object]:
        """The app settings as the page shows them, with the names of AppConfig."""
        return {
            "recordings_dir": self.ed_rec_dir.text().strip(),
            "output_dir": self.ed_out_dir.text().strip(),
            "fps": float(self.sp_fps.value()),
            "pre_sec": float(self.sp_pre.value()),
            "post_sec": float(self.sp_post.value()),
            "merge_gap": float(self.sp_merge.value()),
            "idle_sec": float(self.sp_idle.value()),
            "speed_mode": str(self.cmb_speed.currentData() or "accurate"),
            "decode_device": str(self.cmb_device.currentData() or "auto"),
            "decode_workers": int(self.cmb_workers.currentData() or 0),
            "notify_on_clips": self.cb_notify.isChecked(),
            "minimize_to_tray": self.cb_min_tray.isChecked(),
            "allow_hardware_detection": self.cb_allow_hw_detect.isChecked(),
            "autostart": self.cb_autostart.isChecked(),  # not in AppConfig, but in the Registry
        }

    def _on_app_field_edited(self, *_args) -> None:
        self.settings_status.clear()
        self.btn_save_settings.setEnabled(self._app_form() != self._saved_app_form)

    def _mark_saved(self, **values: object) -> None:
        """These values are saved now, maybe without the Save button."""
        self._saved_app_form.update(values)
        self._on_app_field_edited()

    def _connect_app_fields(self) -> None:
        widgets = (
            self.cb_allow_hw_detect,
            self.ed_rec_dir,
            self.ed_out_dir,
            self.cmb_speed,
            self.cmb_device,
            self.cmb_workers,
            self.sp_pre,
            self.sp_post,
            self.sp_merge,
            self.sp_idle,
            self.sp_fps,
            self.cb_autostart,
            self.cb_notify,
            self.cb_min_tray,
        )
        for widget in widgets:
            for signal_name in ("textChanged", "currentIndexChanged", "valueChanged", "toggled"):
                signal = getattr(widget, signal_name, None)
                if signal is not None:
                    signal.connect(self._on_app_field_edited)

    def _update_speed_dependent_controls(self, _index: int = -1) -> None:
        turbo = self.cmb_speed.currentData() == "turbo"
        self.sp_fps.setEnabled(not turbo)
        for btn in getattr(self, "_fps_step_btns", ()):
            btn.setEnabled(not turbo)
        self.cmb_workers.setEnabled(not turbo)

    def _populate_device_combo(self, selected_key: str) -> None:
        allow_probe = self.cb_allow_hw_detect.isChecked()
        self.cmb_device.blockSignals(True)
        try:
            self.cmb_device.clear()
            for dev_key, dev_label in detect_video_devices(allow_hardware_probe=allow_probe):
                self.cmb_device.addItem(dev_label, dev_key)
            if self.cmb_device.findData(selected_key) < 0:
                self.cmb_device.addItem(f"Custom ({selected_key})", selected_key)
            idx = self.cmb_device.findData(selected_key)
            self.cmb_device.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            self.cmb_device.blockSignals(False)

    def _update_app_hw_summary_label(self) -> None:
        if self.cb_allow_hw_detect.isChecked():
            hw = detect_hardware(self.ed_rec_dir.text().strip() or self.cfg.recordings_dir if hasattr(self, "ed_rec_dir") else self.cfg.recordings_dir)
            rec = recommend_app_defaults(hw)
            self.lbl_app_hw_summary.setText(
                f"Recommended for your PC: {rec['summary']}  ·  Detected (only in memory): {hw.short_summary()}. "
                "Click 'Reset to Recommended' to use the recommended values."
            )
        else:
            self.lbl_app_hw_summary.setText(
                "Local hardware check is off. Tick the box to see what fits your GPU, CPU, and RAM."
            )

    def _on_hw_permission_toggled(self, checked: bool) -> None:
        cur_dev = str(self.cmb_device.currentData() or self.cfg.decode_device or "auto")
        if not checked:
            clear_hardware_cache()
            if cur_dev.lower().startswith("d3d11va:"):
                cur_dev = "auto"
            self.cfg.allow_hardware_detection = False
            self.cfg.decode_device = cur_dev
            save_config(self.cfg)
            if hasattr(self, "worker"):
                self.worker.update_config(self.cfg)
        self._populate_device_combo(cur_dev)
        if not checked:
            self._mark_saved(allow_hardware_detection=False, decode_device=cur_dev)
        self._update_auto_worker_label()
        self._update_app_hw_summary_label()
        if hasattr(self, "lbl_hw_summary"):
            self._update_hardware_summary_label(self._selected_steam_account())
            self._update_steam_cost_label()

    def _update_auto_worker_label(self, _index: int = -1) -> None:
        if self.cb_allow_hw_detect.isChecked():
            dev = str(self.cmb_device.currentData() or "auto")
            auto_w = recommend_auto_decode_workers(detect_hardware(), dev)
            self.cmb_workers.setItemText(
                0, f"Auto (Recommended for your PC — {auto_w} worker{'s' if auto_w != 1 else ''})"
            )
        else:
            self.cmb_workers.setItemText(0, "Auto (Standard — 2 workers)")

    def _setup_player(self) -> None:
        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.audio.setVolume(self.vol_slider.value() / 100.0)
        self.player.setAudioOutput(self.audio)
        self.player.setVideoOutput(self.video_widget)
        self.player.positionChanged.connect(self._on_position_changed)
        self.player.durationChanged.connect(self._on_duration_changed)
        self.player.playbackStateChanged.connect(self._on_playback_state_changed)
        self.player.mediaStatusChanged.connect(self._on_media_status_changed)
        self.player.errorOccurred.connect(self._on_player_error)

    def _setup_tray(self) -> None:
        self._tray_message_opens_clips = False
        self.tray = QSystemTrayIcon(self.app_icon, self)
        self.tray.setToolTip("Apex Clipper — Watching")

        menu = QMenu(self)
        act_open = QAction("Open Apex Clipper", self)
        act_open.triggered.connect(self.restore_window)
        act_sessions = QAction("Open Sessions", self)
        act_sessions.triggered.connect(self._open_sessions_from_tray)
        act_folder = QAction("Open Clips Folder", self)
        act_folder.triggered.connect(self._open_clips_folder)
        self.tray_pause_action = QAction("Turn Auto-Watch OFF", self)
        self.tray_pause_action.triggered.connect(self._toggle_pause)
        act_quit = QAction("Quit", self)
        act_quit.triggered.connect(self.quit_app)

        menu.addAction(act_open)
        menu.addAction(act_sessions)
        menu.addAction(act_folder)
        menu.addAction(self.tray_pause_action)
        menu.addSeparator()
        menu.addAction(act_quit)

        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.messageClicked.connect(self._on_tray_message_clicked)
        self.tray.show()  # Register the icon even if Windows Explorer is still starting.

    def _setup_shortcuts(self) -> None:
        self._player_keys = [
            QShortcut(QKeySequence(Qt.Key.Key_Space), self, self._toggle_play),
            QShortcut(QKeySequence(Qt.Key.Key_Left), self, lambda: self._seek_relative(-5000)),
            QShortcut(QKeySequence(Qt.Key.Key_Right), self, lambda: self._seek_relative(5000)),
        ]
        QApplication.instance().focusChanged.connect(self._update_player_keys)
        self.tabs.currentChanged.connect(self._update_player_keys)
        self.tabs.currentChanged.connect(self._give_keys_to_clip_list)
        for button in self.findChildren(QPushButton):
            if button.window() is self and not self.tabs.isAncestorOf(button):  # header, scan strip and yellow bars
                button.setFocusPolicy(Qt.FocusPolicy.TabFocus)  # a click must not take the keys from the page
        self.clip_list.setFocus()  # else the first button in the header would get the keys

    def _update_player_keys(self, *_args) -> None:
        """Space, Left and Right belong to the player, but not while they are needed by what has the focus."""
        needs_keys = (QAbstractButton, QComboBox, QAbstractSlider, QLineEdit, QAbstractSpinBox, QTabBar)
        for key in self._player_keys:
            key.setEnabled(
                self.tabs.currentIndex() == 0
                and self._current_clip is not None
                and not isinstance(QApplication.focusWidget(), needs_keys)
            )

    def _give_keys_to_clip_list(self, tab: int) -> None:
        """The button that opened the Clips page may be hidden now. Then Qt gives the keys to a button in the header."""
        if tab == 0 and not self.tabs.isAncestorOf(self.focusWidget()):
            self.clip_list.setFocus()

    # ---------- Window / Tray Lifecycle ----------
    def set_instance_server(self, server) -> None:
        self._instance_server = server

    def restore_window(self) -> None:
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)  # showNormal() would also end "maximized"
        self.show()
        self.raise_()
        self.activateWindow()

    def _toggle_theme(self) -> None:
        self.cfg.theme = "light" if self.cfg.theme == "dark" else "dark"
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(LIGHT_STYLESHEET if self.cfg.theme == "light" else DARK_STYLESHEET)
        self.btn_theme.setText("Dark" if self.cfg.theme == "light" else "Light")
        self._color_session_status()
        save_config(self.cfg)

    def _on_tray_message_clicked(self) -> None:
        self.restore_window()
        if self._tray_message_opens_clips:
            self._open_clips_tab()
        elif self._sound_state in ("bad", "bad_now", "waiting"):
            self._open_sound_dialog()

    def _open_sessions_tab(self) -> None:
        if self.tabs.currentIndex() == 1 and self.isVisible():
            self.refresh_sessions()
        self.tabs.setCurrentIndex(1)  # changing the tab refreshes the table too, and so does showing the window

    def _open_clips_tab(self) -> None:
        self.btn_watch_new_clips.setVisible(False)
        self.refresh_clips(select_newest=True)
        self.tabs.setCurrentIndex(0)
        self.clip_list.setFocus()  # else a button in the header would get the keys

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._initial_ui_loaded:
            self._initial_ui_loaded = True
            self.refresh_clips()
            self.refresh_sessions()
            self.refresh_steam_recording_status()
        else:
            if self.tabs.currentIndex() == 1:
                self.refresh_sessions()  # there may be new recordings since the window was closed
            QTimer.singleShot(0, self._update_steam_warning_banner)  # and another Steam account may be in use
        self._sync_steam_watch_timer()

    def hideEvent(self, event) -> None:
        self._steam_watch_timer.stop()
        super().hideEvent(event)

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            self._sync_steam_watch_timer()

    def _on_tab_changed(self, index: int) -> None:
        if index != 0 and self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        if index == 0:
            self.btn_watch_new_clips.setVisible(False)
        if index == 1 and self.isVisible():
            self.refresh_sessions()
            if not self.tabs.tabBar().hasFocus():
                self.session_table.setFocus()  # else the folder field gets the keys, and that cannot be edited
        if index == 2:
            self.refresh_steam_recording_status(reload_fields=not self._steam_form_dirty)
        self._sync_steam_watch_timer()

    def _sync_steam_watch_timer(self) -> None:
        should_run = self._settings_tab_open() and not self._quitting
        if should_run:
            if not self._steam_watch_timer.isActive():
                self._steam_watch_timer.start()
        else:
            self._steam_watch_timer.stop()

    def _open_sessions_from_tray(self) -> None:
        self._open_sessions_tab()
        self.restore_window()  # fills the table if the window was closed
        self.session_table.setFocus()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.DoubleClick,
            QSystemTrayIcon.ActivationReason.Trigger,
        ):
            self.restore_window()

    def closeEvent(self, event: QCloseEvent) -> None:
        self._steam_watch_timer.stop()
        if not self._quitting and self.cfg.minimize_to_tray and QSystemTrayIcon.isSystemTrayAvailable():
            # Release open MP4 handles and decoder buffers while hidden in the tray
            self._release_player()
            if self.isVisible() and not self.cfg.tray_hint_shown:
                self._show_tray_hint()
            self.hide()
            event.ignore()
            return
        self.quit_app()
        event.accept()

    def _show_tray_hint(self) -> None:
        title = "Apex Clipper is still running"
        message = (
            "Click the Apex Clipper icon near the Windows clock to reopen it. "
            "If it is hidden, click the arrow next to the clock. Right-click the icon and choose Quit to exit."
        )
        self._tray_message_opens_clips = False
        if QSystemTrayIcon.supportsMessages():
            self.tray.showMessage(title, message, self.app_icon, 10000)
        else:
            QMessageBox.information(self, title, message)
        self.cfg.tray_hint_shown = True
        try:
            save_config(self.cfg)
        except OSError as exc:
            logger.warning("Could not remember the system tray hint: %s", exc)

    def shutdown_for_quit(self) -> None:
        """Idempotent cleanup called both by quit_app() and QApplication.aboutToQuit."""
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self._quitting = True
        self._share_cancel.set()
        with self._share_lock:
            share_proc = self._share_proc
        if share_proc is not None and share_proc.poll() is None:
            try:
                share_proc.terminate()
            except OSError:
                pass
        if self._volume_save_timer.isActive():
            self._volume_save_timer.stop()
            self._save_player_volume()
        self._steam_watch_timer.stop()
        self.sound.stop()
        self._flush_clip_durations()
        try:
            self.player.stop()
            self.player.setSource(QUrl())
        except Exception:
            pass
        self._shutdown_worker()
        for thr in (self._thumb_thread, self._share_thread):
            if thr is not None and thr.is_alive():
                thr.join(timeout=2.0)
        if self._instance_server is not None:
            try:
                self._instance_server.close()
            except Exception:
                pass
            self._instance_server = None
        try:
            self.tray.hide()
        except Exception:
            pass

    def quit_app(self) -> None:
        if self._quitting:
            return
        self.shutdown_for_quit()
        QApplication.quit()

    def _shutdown_worker(self) -> None:
        if self.worker.isRunning():
            self.worker.stop()
            terminate_active_ffmpeg(force_kill=True)
            self.worker.wait(6000)
            QApplication.sendPostedEvents(self, QEvent.Type.MetaCall)  # its last signals: a star may have to be passed on
        else:
            terminate_active_ffmpeg(force_kill=True)

    # ---------- Sessions Tab & Cache ----------
    def _choose_session_folder(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self,
            "Choose Steam Recordings or Clip Folder",
            self._session_source_dir,
        )
        if chosen:
            self._session_source_dir = chosen
            self.ed_session_dir.setText(chosen)
            self.btn_watch_new_clips.setVisible(False)
            self.refresh_sessions()
            found = _plain_count(len(self._discovered_sessions), "Apex recording")
            self.session_feedback.setText(f"Found {found} in this folder.")

    def refresh_sessions(self) -> None:
        checked_ids = {
            self._discovered_sessions[row].session_id
            for row in range(self.session_table.rowCount())
            if self.session_table.item(row, 0) is not None
            and self.session_table.item(row, 0).checkState() == Qt.CheckState.Checked
            and row < len(self._discovered_sessions)
        }
        self.session_table.blockSignals(True)
        self.session_table.setRowCount(0)
        source = Path(self._session_source_dir)
        self._discovered_sessions = discover_sessions_in_path(source)
        cache = SessionCache(Path(self.cfg.output_dir))
        any_notes = False

        for row, sess in enumerate(self._discovered_sessions):
            self.session_table.insertRow(row)
            st = cache.status(sess)
            cached = cache.get(sess.session_id)

            c0 = QTableWidgetItem(recording_label(sess.session_id))
            c0.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsSelectable)
            c0.setCheckState(
                Qt.CheckState.Checked if sess.session_id in checked_ids else Qt.CheckState.Unchecked
            )
            c0.setData(Qt.ItemDataRole.UserRole, row)

            if sess.kind == "clip":
                kind_txt = "Saved Clip"
            elif sess.session_id.startswith("fg_"):
                kind_txt = "Manual"
            else:
                kind_txt = "Background"
            c1 = QTableWidgetItem(kind_txt)
            c2 = QTableWidgetItem(_plain_duration(sess.duration_sec))
            c3 = QTableWidgetItem(self._format_storage_size(sess.size_mb * 1024 * 1024))

            if st == "cached":
                c4 = QTableWidgetItem(f"Scanned, {_plain_count(cached.clip_count, 'clip')}")
            else:
                c4 = QTableWidgetItem("Partly scanned" if st == "partial" else "Not scanned")
            c4.setData(Qt.ItemDataRole.UserRole, st)

            notes: list[str] = []
            tips: list[str] = []
            if sess.no_sound:
                notes.append("No sound")
                tips.append("Steam recorded little or no sound in this session, so most of its clips are silent.")
            if sess.deleted_head_sec >= 60:
                lost = _plain_duration(sess.deleted_head_sec)
                notes.append(f"first {lost} deleted")
                tips.append(
                    f"The first {lost} was deleted by Steam because its recording limit was full. "
                    "A longer Recording Length in Settings keeps more."
                )
            any_notes = any_notes or bool(notes)
            c5 = QTableWidgetItem(", ".join(notes))
            c5.setToolTip("\n".join(tips))

            for col, cell in enumerate((c0, c1, c2, c3, c4, c5)):
                if not cell.toolTip():
                    cell.setToolTip(sess.session_id)  # Steam's folder name
                self.session_table.setItem(row, col, cell)

        self._color_session_status()
        self.session_table.setColumnHidden(5, not any_notes)
        self.session_table.blockSignals(False)

        found = bool(self._discovered_sessions)
        self.session_table.setVisible(found)
        self.no_sessions_label.setVisible(not found)
        hint = "Click a row to select it, then click Scan Selected."
        if self.session_feedback.text() in ("", hint):
            self.session_feedback.setText(hint if found else "")
        if source.is_dir():
            self.no_sessions_label.setText(
                "No Apex recordings in this folder.\n\n"
                "Steam has to record Apex in the background. You can check that in the Settings tab.\n"
                "If your recordings are in another folder, click Choose Folder."
            )
        else:
            self.no_sessions_label.setText(
                "This folder was not found.\n\n"
                "If it is on another drive, connect the drive and click Refresh.\n"
                "Or click Choose Folder and pick the folder where Steam keeps its recordings."
            )
        self._update_scan_selected_btn()

    def _color_session_status(self) -> None:
        for row in range(self.session_table.rowCount()):
            item = self.session_table.item(row, 4)
            dark, light = _SESSION_STATUS_COLORS[item.data(Qt.ItemDataRole.UserRole)]
            item.setForeground(QColor(light if self.cfg.theme == "light" else dark))

    def _selected_sessions(self) -> list[SteamSession]:
        picked: list[SteamSession] = []
        for row in range(self.session_table.rowCount()):
            item = self.session_table.item(row, 0)
            if item is not None and item.checkState() == Qt.CheckState.Checked:
                picked.append(self._discovered_sessions[row])
        return picked

    def _update_scan_selected_btn(self) -> None:
        count = len(self._selected_sessions())
        self.btn_scan_selected.setText(f"Scan Selected ({count})")
        busy = self._scan_pending or self._is_scanning or self.worker.is_scanning()
        self.btn_scan_now.setEnabled(not busy)
        self.btn_scan_selected.setEnabled(count > 0 and not busy)
        self.btn_delete_sessions.setEnabled(count > 0 and not busy)
        self._update_step_guide()

    def _clear_recent_check_row(self) -> None:
        self._last_checked_item_row = None

    def _on_session_item_changed(self, item: QTableWidgetItem) -> None:
        if item.column() == 0:
            self._last_checked_item_row = item.row()
            QTimer.singleShot(0, self._clear_recent_check_row)
        self._update_scan_selected_btn()

    def _on_session_cell_clicked(self, row: int, col: int) -> None:
        if col == 0 and self._last_checked_item_row == row:
            self._last_checked_item_row = None
            return
        self._last_checked_item_row = None
        item0 = self.session_table.item(row, 0)
        if item0 is None:
            return
        new_state = (
            Qt.CheckState.Unchecked
            if item0.checkState() == Qt.CheckState.Checked
            else Qt.CheckState.Checked
        )
        item0.setCheckState(new_state)

    def _update_step_guide(self) -> None:
        if len(self.step_labels) != 4:
            return
        self.step_bar.setVisible(not self._all_clip_entries)
        has_sessions = len(self._discovered_sessions) > 0
        selected_count = len(self._selected_sessions())

        if self._is_scanning:
            steps = [
                ("✓ 1. Folder Ready", "done"),
                ("✓ 2. Sessions Picked", "done"),
                ("3. Scanning...", "active"),
                ("4. Watch in Clips", "pending"),
            ]
        elif not has_sessions:
            steps = [
                ("1. Choose Folder", "active"),
                ("2. Pick Sessions", "pending"),
                ("3. Scan Selected", "pending"),
                ("4. Watch in Clips", "pending"),
            ]
        elif selected_count == 0:
            steps = [
                ("✓ 1. Folder Ready", "done"),
                ("2. Pick Sessions", "active"),
                ("3. Scan Selected", "pending"),
                ("4. Watch in Clips", "pending"),
            ]
        else:
            steps = [
                ("✓ 1. Folder Ready", "done"),
                (f"✓ 2. {selected_count} Picked", "done"),
                ("3. Click Scan Selected", "active"),
                ("4. Watch in Clips", "pending"),
            ]

        for lbl, (text, state) in zip(self.step_labels, steps):
            lbl.setText(text)
            if lbl.property("stepState") != state:
                lbl.setProperty("stepState", state)
                _repolish(lbl)

    def _select_unscanned_sessions(self) -> None:
        cache = SessionCache(Path(self.cfg.output_dir))
        self.session_table.blockSignals(True)
        for row, sess in enumerate(self._discovered_sessions):
            item = self.session_table.item(row, 0)
            if item is not None:
                is_new = cache.status(sess) != "cached"
                item.setCheckState(Qt.CheckState.Checked if is_new else Qt.CheckState.Unchecked)
        self.session_table.blockSignals(False)
        self._update_scan_selected_btn()

    def _set_all_session_checks(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self.session_table.blockSignals(True)
        for row in range(self.session_table.rowCount()):
            item = self.session_table.item(row, 0)
            if item is not None:
                item.setCheckState(state)
        self.session_table.blockSignals(False)
        self._update_scan_selected_btn()

    def _scan_selected_sessions(self) -> None:
        picked = self._selected_sessions()
        if not picked:
            return
        self.btn_watch_new_clips.setVisible(False)
        force = self.cb_force_rescan.isChecked()
        self.session_feedback.setText("Starting the scan...")
        self._scan_pending = True
        self._update_scan_selected_btn()
        self.worker.request_scan_sessions(picked, force_rescan=force)

    def _scan_now(self) -> None:
        if self.btn_scan_now.hasFocus():
            self.tabs.setFocus()  # else the next button would get the keys once this one is off
        self._scan_pending = True  # until the worker starts scanning or has found nothing
        self._update_scan_selected_btn()
        self.worker.request_scan_new()

    def _toggle_pause_scan(self) -> None:
        self.worker.toggle_pause_scan()

    def _cancel_scan(self) -> None:
        self.btn_stop_scan.setEnabled(False)
        self.btn_pause_scan.setEnabled(False)
        self.status_label.setText("Stopping the scan...")
        self.session_feedback.setText("Stopping the scan...")
        self.worker.cancel_current_scan()

    def _clear_cache(self) -> None:
        auto_watch = not self.worker.is_paused()
        reply = QMessageBox.question(
            self,
            "Forget Scan History",
            f"Forget which recordings were scanned?\n\n{self.btn_clear_cache.toolTip()}"
            + ("\n\nAuto-Watch is on, so it scans them all again by itself." if auto_watch else ""),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            SessionCache(Path(self.cfg.output_dir)).clear()
        except OSError as exc:
            QMessageBox.warning(self, "Forget Scan History", f"The scan history could not be changed:\n{exc}")
            return
        if auto_watch:
            self.worker.set_paused(False)  # also scans what the player had stopped before
        self.refresh_sessions()
        self.session_feedback.setText("All recordings count as not scanned now.")

    def _session_folder_to_delete(self, session: SteamSession) -> Path | None:
        root = Path(self._session_source_dir)
        if not root.is_dir():
            return None
        try:
            root_resolved = root.resolve(strict=True)
        except OSError:
            return None

        for candidate in (session.folder, *session.folder.parents):
            if candidate.name != session.session_id:
                continue
            if not re.fullmatch(r"(?:bg|fg|clip)_.+", candidate.name):
                return None
            if is_reparse_point(candidate) or not candidate.is_dir():
                return None
            try:
                resolved = candidate.resolve(strict=True)
            except OSError:
                return None
            if resolved == root_resolved or not resolved.is_relative_to(root_resolved):
                return None
            return candidate
        return None

    @staticmethod
    def _session_folder_size_and_mtime(folder: Path) -> tuple[int, float]:
        total_size = 0
        latest_mtime = 0.0
        pending = [folder]
        while pending:
            current = pending.pop()
            if is_reparse_point(current):
                continue
            current_stat = current.stat(follow_symlinks=False)
            latest_mtime = max(latest_mtime, current_stat.st_mtime)
            with os.scandir(current) as entries:
                for entry in entries:
                    if entry.is_symlink() or (hasattr(entry, "is_junction") and entry.is_junction()):
                        continue
                    entry_stat = entry.stat(follow_symlinks=False)
                    latest_mtime = max(latest_mtime, entry_stat.st_mtime)
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        total_size += entry_stat.st_size
        return total_size, latest_mtime

    @staticmethod
    def _format_storage_size(size_bytes: float) -> str:
        size_mb = size_bytes / (1024 * 1024)
        return f"{size_mb / 1024:.1f} GB" if size_mb >= 1024 else f"{size_mb:.0f} MB"

    def _delete_selected_sessions(self) -> None:
        if self._scan_pending or self._is_scanning or self.worker.is_scanning():
            QMessageBox.warning(
                self,
                "Deletion Blocked",
                "Session folders cannot be deleted while a scan is queued or running. Wait for the scan to finish or stop it first.",
            )
            return

        self.refresh_sessions()  # the table may be old, and the question must be right
        selected = self._selected_sessions()
        if not selected:
            return

        validated: list[tuple[SteamSession, Path, int]] = []
        recent_names: list[str] = []
        invalid_names: list[str] = []
        now = time.time()
        for session in selected:
            folder = self._session_folder_to_delete(session)
            if folder is None:
                invalid_names.append(recording_label(session.session_id))
                continue
            try:
                size_bytes, latest_mtime = self._session_folder_size_and_mtime(folder)
            except OSError:
                invalid_names.append(recording_label(session.session_id))
                continue
            latest_mtime = max(latest_mtime, session.latest_mtime)
            if now - latest_mtime < 60.0:
                recent_names.append(recording_label(session.session_id))
            else:
                validated.append((session, folder, size_bytes))

        if recent_names:
            names = "\n".join(recent_names[:5])
            if len(recent_names) > 5:
                names += "\n..."
            QMessageBox.warning(
                self,
                "Active Recording Detected",
                "Nothing was deleted. Steam wrote to these recordings in the last 60 seconds, "
                f"so they may still be running:\n\n{names}",
            )
            return
        if invalid_names:
            names = "\n".join(invalid_names[:5])
            if len(invalid_names) > 5:
                names += "\n..."
            QMessageBox.warning(
                self,
                "Deletion Refused",
                "Nothing was deleted. These are not recording folders of Steam inside the chosen folder, "
                f"or they cannot be read:\n\n{names}",
            )
            return

        cache = SessionCache(Path(self.cfg.output_dir))
        unscanned = {session.session_id for session, _, _ in validated if cache.status(session) != "cached"}
        lines = [
            f"{recording_label(session.session_id)}  –  {_plain_duration(session.duration_sec)}, "
            + self._format_storage_size(size)
            + ("  –  NOT SCANNED YET" if session.session_id in unscanned else "")
            for session, _, size in validated[:5]
        ]
        if len(validated) > 5:
            lines.append(f"and {len(validated) - 5} more")
        if unscanned:
            lines += ["", "Highlights from recordings that are not scanned yet will be lost."]
        listing = "\n".join(lines)
        total_size = sum(size for _, _, size in validated)
        reply = QMessageBox.question(
            self,
            "Delete Selected Sessions",
            f"Move {_plain_count(len(validated), 'recording')} to the Recycle Bin?\n\n"
            f"{listing}\n\n"
            f"Total size: {self._format_storage_size(total_size)}\n"
            "The clips that Apex Clipper made are kept."
            + (" The ticked clips that you saved in Steam are not." if any(s.kind == "clip" for s, _, _ in validated) else ""),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        if self._scan_pending or self._is_scanning or self.worker.is_scanning():
            QMessageBox.warning(
                self,
                "Deletion Blocked",
                "A scan started while waiting for confirmation. Deletion was cancelled.",
            )
            return

        moved_count = 0
        failures: list[str] = []
        for session, folder, _size in validated:
            label = recording_label(session.session_id)
            # Re-verify folder safety & 60s active-recording guard right before trashing (closes modal TOCTOU window)
            rechecked = self._session_folder_to_delete(session)
            if rechecked is None or rechecked != folder:
                failures.append(f"{label}: the folder has changed since the question")
                continue
            try:
                _, cur_mtime = self._session_folder_size_and_mtime(folder)
            except OSError as exc:
                failures.append(f"{label}: the folder cannot be read ({exc})")
                continue
            if time.time() - max(cur_mtime, session.latest_mtime) < 60.0:
                failures.append(f"{label}: Steam is recording it again")
                continue
            # Before the move: the watcher may notice the missing folder while the move is still running
            self.worker.forget_sessions([session.session_id])
            try:
                moved = QFile.moveToTrash(str(folder))
            except OSError as exc:
                failures.append(f"{label}: could not be moved to the Recycle Bin ({exc})")
                continue
            if not moved:
                failures.append(f"{label}: could not be moved to the Recycle Bin")
                continue
            moved_count += 1
            try:
                cache.remove(session.session_id)
            except OSError as exc:
                failures.append(f"{label}: moved, but the scan history could not be changed ({exc})")

        self.refresh_sessions()
        if failures:
            QMessageBox.warning(
                self,
                "Some Sessions Were Not Deleted",
                f"Moved {moved_count} of {_plain_count(len(validated), 'recording')} to the Recycle Bin.\n\n"
                + "\n".join(failures),
            )
        else:
            self.session_feedback.setText(
                f"Moved {_plain_count(moved_count, 'recording')} to the Recycle Bin. The clips that Apex Clipper made are kept."
            )

    # ---------- Clip Gallery & Playback ----------
    def _thumbs_dir(self) -> Path:
        return Path(self.cfg.output_dir) / ".thumbs"

    def _clip_session_key(self, mp4_path: Path) -> str:
        try:
            out_root = Path(self.cfg.output_dir).resolve()
            rel = mp4_path.resolve().relative_to(out_root)
            if len(rel.parts) == 2:
                return rel.parts[0]
        except (OSError, ValueError):
            pass
        return ""

    def _is_clip_in_output_tree(self, mp4_path: Path) -> bool:
        if mp4_path.suffix.lower() != ".mp4" or is_reparse_point(mp4_path):
            return False
        try:
            out_dir = Path(self.cfg.output_dir)
            if is_reparse_point(out_dir):
                return False
            out_root = out_dir.resolve()
            resolved = mp4_path.resolve()
            rel = resolved.relative_to(out_root)
        except (OSError, ValueError):
            return False
        if len(rel.parts) == 1:
            return not rel.parts[0].startswith(".")
        if len(rel.parts) == 2:
            if rel.parts[0].startswith(".") or rel.parts[1].startswith(".") or rel.parts[0].lower() == "shared":
                return False
            if is_reparse_point(mp4_path.parent):
                return False
            return True
        return False

    def _clip_cache_key(self, mp4_path: Path, session_key: str | None = None) -> str:
        sk = self._clip_session_key(mp4_path) if session_key is None else session_key
        return f"{sk}/{mp4_path.name}" if sk else mp4_path.name

    def _clip_thumb_path(self, mp4_path: Path, session_key: str | None = None) -> Path:
        sk = self._clip_session_key(mp4_path) if session_key is None else session_key
        # .jpg were the small pictures of version 0.1.1 and older
        fname = f"{sk}__{mp4_path.stem}.jpeg" if sk else f"{mp4_path.stem}.jpeg"
        return self._thumbs_dir() / fname

    def _scan_output_clips(self, out_dir: Path) -> list[Clip]:
        entries: list[Clip] = []
        if not out_dir.is_dir() or is_reparse_point(out_dir):
            return entries
        try:
            with os.scandir(out_dir) as top_it:
                for entry in top_it:
                    if entry.name.startswith(".") or entry.name.lower() == "shared":
                        continue
                    ep = Path(entry.path)
                    if is_reparse_point(ep):
                        continue
                    try:
                        if entry.is_file(follow_symlinks=False):
                            if not entry.name.lower().endswith(".mp4"):
                                continue
                            st = entry.stat(follow_symlinks=False)
                            entries.append(Clip(ep, st.st_size, st.st_mtime, ""))
                        elif entry.is_dir(follow_symlinks=False):
                            try:
                                with os.scandir(ep) as sub_it:
                                    for sub in sub_it:
                                        if sub.name.startswith(".") or not sub.name.lower().endswith(".mp4"):
                                            continue
                                        sp = Path(sub.path)
                                        if is_reparse_point(sp):
                                            continue
                                        try:
                                            if sub.is_file(follow_symlinks=False):
                                                st = sub.stat(follow_symlinks=False)
                                                entries.append(Clip(sp, st.st_size, st.st_mtime, entry.name))
                                        except OSError:
                                            continue
                            except OSError:
                                continue
                    except OSError:
                        continue
        except OSError as exc:
            logger.warning("Failed listing clips in %s: %s", out_dir, exc)
            return []
        return entries

    def _active_clip_session_filter(self) -> str:
        data = self.cmb_clip_session.currentData()
        return "__all__" if data is None else str(data)

    def _rebuild_clip_session_filter(self, *, reset_to_all: bool = False) -> str:
        wanted = "__all__" if reset_to_all else self._active_clip_session_filter()
        counts = Counter(clip.session for clip in self._all_clip_entries)
        loose_count = counts.pop("", 0)
        total = len(self._all_clip_entries)

        self.cmb_clip_session.blockSignals(True)
        try:
            self.cmb_clip_session.clear()
            self.cmb_clip_session.addItem(f"All sessions ({total})", "__all__")
            for sk in sorted(counts, key=lambda name: (recording_start(name) is not None, name), reverse=True):  # newest first
                self.cmb_clip_session.addItem(f"{recording_label(sk)} ({counts[sk]})", sk)
            if loose_count > 0:
                self.cmb_clip_session.addItem(f"Main folder ({loose_count})", "")
            idx = self.cmb_clip_session.findData(wanted)
            self.cmb_clip_session.setCurrentIndex(idx if idx >= 0 else 0)
            self.cmb_clip_session.setEnabled(total > 0)
        finally:
            self.cmb_clip_session.blockSignals(False)
        return self._active_clip_session_filter()

    def _on_clip_choice_changed(self) -> None:
        self._populate_clip_list()
        self.clip_list.scrollToTop()

    def _fits_filter(self, clip: Clip) -> bool:
        session = self._active_clip_session_filter()
        counts = clip.info.counts if clip.info else {}
        return session in ("__all__", clip.session) and {
            "All": True,
            "Wipes": "squad_wipe" in counts,
            "2+ knocks": counts.get("knock", 0) >= 2,
            "Starred": self._clip_cache_key(clip.path, clip.session) in self._stars,
        }[self.clip_filter.checkedButton().text()]

    def _clip_order(self, clip: Clip) -> tuple:
        """The smallest one is on top. Where two are equal, the newest comes first."""
        value = {
            "Newest": 0,
            "Best": clip.info.score if clip.info else 0,
            "Longest": int(self._clip_durations.get(self._clip_cache_key(clip.path, clip.session), 0)),  # as the card shows it
        }[self.cmb_clip_sort.currentText()]
        return -value, -clip.start, clip.path.name

    def _populate_clip_list(self, *, select_newest: bool = False) -> None:
        clips = sorted(filter(self._fits_filter, self._all_clip_entries), key=self._clip_order)
        wanted = max(clips, key=lambda clip: clip.mtime).path if select_newest and clips else self._current_clip
        self.clip_list.clear()
        self._clip_items.clear()
        for clip in clips:
            self._add_clip_item(clip)
        self._show_clip_count()
        if clips:
            self._select_clip(self._clip_items.get(str(wanted), self.clip_list.item(0)))
        else:
            self._show_no_clip()

    def _add_clip_item(self, clip: Clip) -> ClipItem:
        item = self._clip_items[str(clip.path)] = ClipItem()
        self._show_clip_facts(item, clip)
        self.clip_list.addItem(item)
        key = self._clip_cache_key(clip.path, clip.session)
        known = item.picture and key in self._clip_durations and key in self._clip_no_sound
        if not known and str(clip.path) not in self._failed_thumb_keys:
            self._find_out_more(item)
        return item

    def _find_out_more(self, item: ClipItem) -> None:
        """Length and sound. If there is no picture yet, also one from shortly after the first event."""
        clip = item.clip
        events = [sec for sec, _kind in self._clip_events.get(self._clip_cache_key(clip.path, clip.session), ())]
        picture_sec = min(events) + 2 if events else self.cfg.pre_sec + 3
        picture = self._clip_thumb_path(clip.path, clip.session)
        self._enqueue_thumbs([(clip.path, picture, None if item.picture else picture_sec)])

    def _show_clip_facts(self, item: ClipItem, clip: Clip) -> None:
        key = self._clip_cache_key(clip.path, clip.session)
        picture = self._clip_thumb_path(clip.path, clip.session)
        item.set_facts(
            clip,
            order=self._clip_order(clip),
            picture=str(picture) if _is_cached_thumbnail(picture) else "",
            length_sec=self._clip_durations.get(key, 0),
            silent=self._clip_no_sound.get(key, False),
            starred=key in self._stars,
        )

    def _select_clip(self, item: QListWidgetItem, *, scroll: bool = True) -> None:
        """Without playing it."""
        self._suppress_autoplay = True
        self.clip_list.setAutoScroll(scroll)
        try:
            self.clip_list.setCurrentItem(item)
        finally:
            self.clip_list.setAutoScroll(True)
            self._suppress_autoplay = False

    def _show_clip_count(self) -> None:
        shown, total = self.clip_list.count(), len(self._all_clip_entries)
        everything = self._active_clip_session_filter() == "__all__" and self.btn_all_clips.isChecked()
        self.clip_count_label.setText(f"Clips ({total})" if everything else f"Clips ({shown} of {total})")
        self.empty_panel.setVisible(shown == 0)
        self._show_empty_text()

    def _show_empty_text(self) -> None:
        if self._all_clip_entries:
            text = "No clips fit this filter."
        elif self.cfg.auto_watch_paused:
            text = "No clips yet.\n\nAuto-Watch is off, so clips do not appear here by themselves. You can turn it on at the top."
        else:
            minutes = max(1, round(self.cfg.idle_sec / 60))
            text = (
                f"No clips yet.\n\nThey appear here by themselves about {minutes} minute{'s' if minutes > 1 else ''} "
                "after you close the game, if Steam records it."
            )
        self.empty_label.setText(text)
        self.btn_empty_go_sessions.setVisible(not self._all_clip_entries)

    def _set_star(self, key: str, starred: bool) -> OSError | None:
        """Returns what went wrong. Nothing has changed then."""
        if (key in self._stars) == starred:
            return None
        for wait in (0.05, 0.1, 0.15, 0.0):  # another program may have the list open for a moment
            try:
                self._stars.set_starred(key, starred)
                return None
            except OSError as exc:
                error = exc
            time.sleep(wait)
        logger.warning("Could not save the star of %s: %s", key, error)
        return error

    def _on_star_clicked(self, item: ClipItem) -> None:
        error = self._set_star(self._clip_cache_key(item.clip.path, item.clip.session), not item.starred)
        if error is not None:
            QMessageBox.warning(self, "Star Not Saved", f"The star could not be saved:\n{error}")
        self._show_clip_facts(item, item.clip)

    def _take_out_clip(self, path: Path) -> None:
        """Its file is in the Recycle Bin: forget all about it. If it was selected, the next clip is now, without playing."""
        key = self._clip_cache_key(path)
        self._all_clip_entries = [clip for clip in self._all_clip_entries if clip.path != path]
        self._set_star(key, False)
        self._clip_events.pop(key, None)
        self._clip_no_sound.pop(key, None)
        if self._clip_durations.pop(key, None) is not None:
            self._save_clip_durations(self._thumbs_dir())
        picture = self._clip_thumb_path(path)
        try:
            if not is_reparse_point(picture.parent):
                picture.unlink(missing_ok=True)
                picture.with_suffix(".jpg").unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Could not delete the picture of %s: %s", key, exc)
        item = self._clip_items.pop(str(path), None)
        if item is not None:
            self._suppress_autoplay = True
            try:
                self.clip_list.take_out(item)
            finally:
                self._suppress_autoplay = False
        session = self._active_clip_session_filter()
        if self._rebuild_clip_session_filter() != session or not self._clip_items:
            self._populate_clip_list()  # this session has no clips any more, or the list is empty
        else:
            self._show_clip_count()

    def refresh_clips(self, *, select_newest: bool = False) -> None:
        self._flush_clip_durations()
        self._thumb_epoch += 1
        out_dir = Path(self.cfg.output_dir)
        self._all_clip_entries = self._scan_output_clips(out_dir)
        self._stars = StarredClips(out_dir)
        self._clip_events = SessionCache(out_dir).clip_events | self._clip_events  # new clips get into the file later
        thumbs_dir = self._thumbs_dir()
        self._clip_durations = self._load_clip_durations(thumbs_dir / "durations.json")
        self._clip_no_sound = self._load_clip_no_sound(thumbs_dir / "no_sound.json")
        if select_newest:
            self.btn_all_clips.setChecked(True)
            with QSignalBlocker(self.cmb_clip_sort):
                self.cmb_clip_sort.setCurrentIndex(0)
        self._rebuild_clip_session_filter(reset_to_all=select_newest)
        self._populate_clip_list(select_newest=select_newest)

    def _update_clip_actions_enabled(self) -> None:
        has_clip = self._current_clip is not None
        for w in (self.btn_play, self.seek_slider, self.btn_reveal, self.btn_external, self.btn_delete):
            w.setEnabled(has_clip)
        self.btn_share.setEnabled(has_clip and not self._sharing)
        self._update_player_keys()

    def _enqueue_thumbs(self, pairs: list[tuple[Path, Path, float | None]]) -> None:
        """(clip, picture file, second of the clip that it shows). None: the picture is there, only the length is missing."""
        added = False
        epoch = self._thumb_epoch
        with self._thumb_lock:
            for mp4, thumb_p, picture_sec in pairs:
                key = (epoch, mp4)
                if key not in self._thumb_inflight:
                    self._thumb_inflight.add(key)
                    self._thumb_queue.put((epoch, mp4, thumb_p, picture_sec))
                    added = True
            if added and (self._thumb_thread is None or not self._thumb_thread.is_alive()):
                self._thumb_thread = threading.Thread(target=self._thumb_worker_loop, daemon=True)
                self._thumb_thread.start()

    def _thumb_worker_loop(self) -> None:
        idle_ticks = 0
        while not self._quitting:
            try:
                epoch, mp4, thumb_p, picture_sec = self._thumb_queue.get(timeout=0.5)
                idle_ticks = 0
            except queue.Empty:
                idle_ticks += 1
                # Exit cleanly after 5s idle (restarted on demand by _enqueue_thumbs) -> 0 idle wakeups
                if idle_ticks >= 10:
                    with self._thumb_lock:
                        if self._thumb_queue.empty():
                            self._thumb_thread = None
                            return
                continue
            try:
                if self._quitting or epoch != self._thumb_epoch or not mp4.exists():
                    continue
                dur = probe_duration_sec(mp4)
                result: Path | None = thumb_p
                if picture_sec is not None:
                    last = max(0.0, dur - 0.5) if dur > 0 else picture_sec
                    result = extract_thumbnail(mp4, thumb_p, seek_sec=min(picture_sec, last))
                no_sound = probe_no_sound(mp4)
                if not self._quitting and epoch == self._thumb_epoch:
                    self._thumb_ready.emit(epoch, str(mp4), str(result) if result is not None else "", dur, no_sound)
                if picture_sec is not None and result is not None:
                    thumb_p.with_suffix(".jpg").unlink(missing_ok=True)  # the small one of an older version
            except Exception as exc:
                logger.warning("Thumbnail worker error for %s: %s", mp4, exc)
            finally:
                with self._thumb_lock:
                    self._thumb_inflight.discard((epoch, mp4))

    def _schedule_clip_durations_save(self, thumbs_dir: Path) -> None:
        self._pending_dur_save_dir = thumbs_dir
        self._dur_save_timer.start()

    def _flush_clip_durations(self) -> None:
        if self._dur_save_timer.isActive():
            self._dur_save_timer.stop()
        target_dir = self._pending_dur_save_dir
        self._pending_dur_save_dir = None
        if target_dir is not None:
            self._save_clip_durations(target_dir)

    @staticmethod
    def _read_clip_cache(path: Path) -> dict:
        if is_reparse_point(path.parent) or is_reparse_point(path):
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return raw if isinstance(raw, dict) else {}

    @classmethod
    def _load_clip_no_sound(cls, path: Path) -> dict[str, bool]:
        return {name: value for name, value in cls._read_clip_cache(path).items() if isinstance(value, bool)}

    @classmethod
    def _load_clip_durations(cls, path: Path) -> dict[str, float]:
        durations: dict[str, float] = {}
        for name, value in cls._read_clip_cache(path).items():
            try:
                duration = float(value)
            except (TypeError, ValueError):
                continue
            if isinstance(name, str) and name.lower().endswith(".mp4") and math.isfinite(duration) and duration > 0:
                durations[name] = duration
        return durations

    def _save_clip_durations(self, thumbs_dir: Path) -> None:
        self._write_clip_cache(thumbs_dir / "durations.json", self._clip_durations)
        self._write_clip_cache(thumbs_dir / "no_sound.json", self._clip_no_sound)

    @staticmethod
    def _write_clip_cache(cache_path: Path, data: dict) -> None:
        thumbs_dir = cache_path.parent
        if is_reparse_point(thumbs_dir):
            return
        if is_reparse_point(cache_path):
            return
        try:
            thumbs_dir.mkdir(parents=True, exist_ok=True)
            if is_reparse_point(thumbs_dir):
                return
            write_text_atomic(cache_path, json.dumps(data, indent=2))
        except OSError as exc:
            logger.warning("Failed to save clip details cache at %s: %s", cache_path, exc)

    def _on_thumb_ready(self, epoch: int, mp4_str: str, thumb_str: str, dur: float, no_sound: bool = False) -> None:
        if self._quitting or epoch != self._thumb_epoch:
            return
        p = Path(mp4_str)
        if not p.exists():
            return
        cache_key = self._clip_cache_key(p)
        if math.isfinite(dur) and dur > 0:
            self._clip_durations[cache_key] = dur
            self._clip_no_sound[cache_key] = no_sound
            self._schedule_clip_durations_save(self._thumbs_dir())
        elif not thumb_str:
            self._failed_thumb_keys.add(mp4_str)
        item = self._clip_items.get(mp4_str)
        if item is None:
            return
        self._show_clip_facts(item, item.clip)
        self.clip_list.put_in_place(item)  # with "Longest" it has another one now
        if self._current_clip == p:
            self._show_clip_details()
            if self.player.source().isEmpty():
                self._show_known_duration()
            self._sync_player_view()

    def _on_clip_selected(self, current: QListWidgetItem | None, _prev: QListWidgetItem | None) -> None:
        if current is None:
            return
        p = Path(current.data(Qt.ItemDataRole.UserRole))
        if not p.exists():
            self._show_no_clip()
            QTimer.singleShot(0, self.refresh_clips)
            return
        same = self._current_clip == p
        self._current_clip = p
        if not self._sharing:
            self.lbl_share_status.setText("")
        self._show_clip_details()
        if not (self._suppress_autoplay and same):
            self._release_player()  # An open clip cannot be replaced by a scan, so it is only opened when it is needed.
        self._sync_player_view()
        self._update_clip_actions_enabled()
        if not self._suppress_autoplay and self.isVisible() and self.tabs.currentIndex() == 0:
            self._toggle_play()

    def _on_clip_clicked(self, _item: QListWidgetItem) -> None:
        """For a click on the clip that was selected already. A click on another one has started it before this comes."""
        if self.player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
            self._toggle_play()

    def _show_no_clip(self) -> None:
        self._current_clip = None
        if not self._sharing:
            self.lbl_share_status.setText("")
        self._release_player()
        self._sync_player_view()
        self.now_playing_label.setText("No clip selected")
        self._update_clip_actions_enabled()

    def _show_clip_details(self) -> None:
        """Title above the player, and the marks on the seek bar."""
        item = self._clip_items[str(self._current_clip)]
        facts = [item.clip.title, item.clip.when] + ["No sound"] * item.silent
        self.now_playing_label.setText("  ·  ".join(facts))
        self.now_playing_label.setToolTip(item.clip.path.name)
        self.seek_slider.set_marks(self._clip_events.get(self._clip_cache_key(item.clip.path, item.clip.session), []))

    def _show_known_duration(self) -> None:
        dur = self._clip_durations.get(self._clip_cache_key(self._current_clip), 0.0) if self._current_clip else 0.0
        self._on_duration_changed(int(dur * 1000))

    def _release_player(self) -> None:
        """Close the clip file. Play opens it again."""
        self.player.stop()
        self.player.setSource(QUrl())
        self.seek_slider.setValue(0)
        self._show_known_duration()

    def _toggle_play(self) -> None:
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        elif self._current_clip is not None:
            self._open_clip()
            self.player.play()

    def _open_clip(self) -> None:
        if self.player.source().isEmpty():
            self.player.setSource(QUrl.fromLocalFile(str(self._current_clip)))

    def _on_media_status_changed(self, status: QMediaPlayer.MediaStatus) -> None:
        # Once a clip is open, it goes to the place where the handle was put before.
        place = self.seek_slider.value()
        if status == QMediaPlayer.MediaStatus.LoadedMedia and not self._seeking and self.player.position() != place:
            self.player.setPosition(place)

    def _sync_player_view(self) -> None:
        if self.player.playbackState() == QMediaPlayer.PlaybackState.StoppedState:
            item = self._clip_items.get(str(self._current_clip))
            # Not QPixmap(file): that would keep the pictures of the clips before in memory too.
            self.clip_poster.setPixmap(QPixmap.fromImage(QImage(item.picture if item is not None else "")))
            self.player_stack.setCurrentWidget(self.clip_poster)
        else:
            self.player_stack.setCurrentWidget(self.video_widget)

    def _on_playback_state_changed(self, state: QMediaPlayer.PlaybackState) -> None:
        self._sync_player_view()
        self.btn_play.setText("Pause" if state == QMediaPlayer.PlaybackState.PlayingState else "Play")

    def _on_position_changed(self, pos: int) -> None:
        if not self._seeking:
            self.seek_slider.setValue(pos)
            self.time_label.setText(f"{_fmt_ms(pos)} / {_fmt_ms(self.seek_slider.maximum())}")

    def _on_duration_changed(self, dur: int) -> None:
        self.seek_slider.setRange(0, dur)
        self.time_label.setText(f"{_fmt_ms(self.seek_slider.value())} / {_fmt_ms(dur)}")

    def _on_seek_start(self) -> None:
        self._seeking = True

    def _on_seek_end(self) -> None:
        self._seeking = False
        self._seek(self.seek_slider.value())

    def _on_seek_moved(self, val: int) -> None:
        self.time_label.setText(f"{_fmt_ms(val)} / {_fmt_ms(self.seek_slider.maximum())}")

    def _seek(self, ms: int) -> None:
        """Move the video. If it was not opened yet, or has ended, it stands still there."""
        stopped = (
            self.player.playbackState() == QMediaPlayer.PlaybackState.StoppedState
            and self.player.mediaStatus() != QMediaPlayer.MediaStatus.LoadingMedia
        )
        self._open_clip()
        self.player.setPosition(ms)  # does nothing while the clip is being opened: see _on_media_status_changed
        if stopped:
            self.player.pause()
        self.time_label.setText(f"{_fmt_ms(ms)} / {_fmt_ms(self.seek_slider.maximum())}")

    def _seek_relative(self, delta_ms: int) -> None:
        dur = self.seek_slider.maximum()
        if dur <= 0:
            return
        new_pos = max(0, min(dur, self.seek_slider.value() + delta_ms))
        self.seek_slider.setValue(new_pos)
        self._seek(new_pos)

    def _toggle_mute(self) -> None:
        self.vol_slider.setValue(self.cfg.player_volume if self.cfg.player_muted else 0)

    def _on_volume_changed(self, val: int) -> None:
        self.audio.setVolume(val / 100.0)
        self.cfg.player_muted = val == 0
        if val:
            self.cfg.player_volume = val
        self.btn_mute.setText("Unmute" if self.cfg.player_muted else "Mute")
        self._volume_save_timer.start()

    def _save_player_volume(self) -> None:
        try:
            save_config(self.cfg)
        except OSError as exc:
            logger.warning("Failed saving player volume: %s", exc)

    def _on_player_error(self, _err: QMediaPlayer.Error, msg: str) -> None:
        if msg:
            self.now_playing_label.setText(f"Playback error: {msg}")

    def _reveal_current_clip(self) -> None:
        target = self._current_clip
        if not target or not target.exists() or not self._is_clip_in_output_tree(target):
            return
        try:
            resolved = target.resolve()
            out_root = Path(self.cfg.output_dir).resolve()
            if not resolved.is_relative_to(out_root) or is_unc_or_device_path(resolved):
                return
            _reveal_in_explorer_win32(resolved)
        except OSError as exc:
            QMessageBox.warning(self, "Explorer Error", f"Could not reveal clip in Explorer:\n{exc}")

    def _open_external_player(self) -> None:
        target = self._current_clip
        if not target or not target.exists() or not self._is_clip_in_output_tree(target):
            return
        try:
            resolved = target.resolve()
            out_root = Path(self.cfg.output_dir).resolve()
            if (
                not resolved.is_file()
                or resolved.suffix.lower() != ".mp4"
                or not resolved.is_relative_to(out_root)
                or is_unc_or_device_path(resolved)
            ):
                return
            os.startfile(str(resolved), "open")
        except OSError as exc:
            QMessageBox.warning(self, "Open Clip Failed", f"Could not open clip in external player:\n{exc}")

    def _set_share_proc(self, proc: subprocess.Popen | None) -> None:
        with self._share_lock:
            self._share_proc = proc
        if proc is not None and (self._quitting or self._share_cancel.is_set()) and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    def _share_current_clip(self) -> None:
        if self._sharing:
            return
        target = self._current_clip
        if not target or not target.exists() or not self._is_clip_in_output_tree(target):
            return
        out_root = Path(self.cfg.output_dir)
        shared_dir = out_root / "shared"
        if (
            is_unc_or_device_path(out_root)
            or is_unc_or_device_path(shared_dir)
            or is_reparse_point(out_root)
            or (shared_dir.exists() and is_reparse_point(shared_dir))
        ):
            QMessageBox.warning(self, "Share Export Refused", "The clips folder or its shared subfolder is not safe to write into.")
            return
        dst = shared_dir / f"{target.stem}_h264.mp4"
        self._sharing = True
        self._share_cancel.clear()
        self.btn_share.setText("Converting...")
        self.lbl_share_status.setText("Converting to H.264 (under 16 MB)...")
        self._update_clip_actions_enabled()

        def _run() -> None:
            try:
                out = export_share_clip(
                    target,
                    dst,
                    max_mb=15.5,
                    cancel_event=self._share_cancel,
                    on_proc=self._set_share_proc,
                )
            except Exception as exc:
                if not self._quitting and not self._share_cancel.is_set():
                    self._share_finished.emit(str(target), "", str(exc))
                return
            if out is not None and not self._quitting and not self._share_cancel.is_set():
                self._share_finished.emit(str(target), str(out), "")

        self._share_thread = threading.Thread(target=_run, name="share-export", daemon=True)
        self._share_thread.start()

    def _on_share_finished(self, _src_str: str, dst_str: str, err: str) -> None:
        self._sharing = False
        self.btn_share.setText("Save for WhatsApp / Discord (H.264)")
        self._update_clip_actions_enabled()
        if self._quitting:
            return
        if err:
            self.lbl_share_status.setText("")
            QMessageBox.warning(self, "Share Export Failed", f"Could not create H.264 copy:\n\n{err}")
            return
        dst = Path(dst_str)
        try:
            size_mb = dst.stat().st_size / (1024 * 1024)
        except OSError:
            size_mb = 0.0
        copied = False
        try:
            mime = QMimeData()
            mime.setUrls([QUrl.fromLocalFile(str(dst))])
            cb = QApplication.clipboard()
            if cb is not None:
                cb.setMimeData(mime)
                copied = True
        except Exception as exc:
            logger.warning("Could not copy shared clip to clipboard: %s", exc)
        revealed = False
        try:
            if not is_unc_or_device_path(dst) and dst.is_file():
                _reveal_in_explorer_win32(dst)
                revealed = True
        except OSError as exc:
            logger.warning("Could not reveal shared clip in Explorer: %s", exc)
        if copied and revealed:
            where = "copied to clipboard & shown in Explorer"
        elif copied:
            where = "copied to clipboard"
        elif revealed:
            where = "shown in Explorer"
        else:
            where = f"saved to {dst.name}"
        self.lbl_share_status.setText(f"Ready ({size_mb:.1f} MB) — {where}")

    def _delete_current_clip(self) -> None:
        if self._deleting_clip:
            return
        target = self._current_clip
        if not target or not target.exists():
            return
        out_root = Path(self.cfg.output_dir).resolve()
        if is_reparse_point(target) or not target.is_file() or target.suffix.lower() != ".mp4":
            QMessageBox.warning(self, "Delete Refused", "Refusing to delete a non-MP4 or symbolic link entry.")
            return
        try:
            resolved_target = target.resolve()
            if (
                not resolved_target.is_relative_to(out_root)
                or (resolved_target.parent != out_root and (resolved_target.parent.parent != out_root or is_reparse_point(target.parent)))
            ):
                QMessageBox.warning(self, "Delete Refused", "Clip is outside the configured Exported Clips Folder.")
                return
        except OSError:
            return

        clip = self._clip_items[str(target)].clip
        reply = QMessageBox.question(
            self,
            "Delete Clip",
            f"Move this clip to the Recycle Bin?\n\n{clip.title}, {clip.when}\n{target.name}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        # Re-verify target after modal dialog pause
        try:
            resolved_target = target.resolve()
            if (
                is_reparse_point(target)
                or not resolved_target.is_relative_to(out_root)
                or (resolved_target.parent != out_root and (resolved_target.parent.parent != out_root or is_reparse_point(target.parent)))
            ):
                QMessageBox.warning(self, "Delete Refused", "Clip path changed or failed safety verification.")
                return
        except OSError:
            return

        self._deleting_clip = True
        self.btn_delete.setEnabled(False)
        try:
            src_local = self.player.source().toLocalFile()
            player_holds_target = False
            if src_local:
                try:
                    player_holds_target = Path(src_local).resolve() == resolved_target
                except OSError:
                    player_holds_target = False
            if self._current_clip == target or player_holds_target:
                self._release_player()
                QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)

            parent_dir = target.parent
            try:
                moved = not target.exists()
                for _ in range(10):
                    if not target.exists():
                        moved = True
                        break
                    if QFile.moveToTrash(str(target)):
                        moved = True
                        break
                    QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
                    time.sleep(0.1)
                if not moved:
                    QMessageBox.warning(self, "Delete Failed", f"Could not move {target.name} to Recycle Bin (file in use).")
                    return
                self._take_out_clip(target)
                if (
                    not is_reparse_point(parent_dir)
                    and parent_dir.resolve() != out_root
                    and parent_dir.resolve().parent == out_root
                ):
                    try:
                        parent_dir.rmdir()
                    except OSError:
                        pass
            except OSError as exc:
                QMessageBox.warning(self, "Delete Failed", str(exc))
        finally:
            self._deleting_clip = False
            self._update_clip_actions_enabled()

    # ---------- Settings & Worker Handlers ----------
    def _toggle_pause(self) -> None:
        paused = not self.worker.is_paused()
        self.worker.set_paused(paused)
        self.cfg.auto_watch_paused = paused
        try:
            save_config(self.cfg)
        except OSError as exc:
            logger.warning("Failed saving auto_watch_paused state: %s", exc)
        self.btn_pause.setText("Auto-Watch: OFF" if paused else "Auto-Watch: ON")
        self.btn_pause.setObjectName("WatchToggleOff" if paused else "WatchToggleOn")
        _repolish(self.btn_pause)
        self.tray_pause_action.setText("Turn Auto-Watch ON" if paused else "Turn Auto-Watch OFF")
        self._show_empty_text()

    def _open_clips_folder(self) -> None:
        raw = str(self.cfg.output_dir).strip()
        if is_unc_or_device_path(raw):
            QMessageBox.warning(self, "Invalid Folder", "Network (UNC) clip paths are not supported.")
            return
        p = Path(raw)
        try:
            p.mkdir(parents=True, exist_ok=True)
            resolved = p.resolve()
            if is_unc_or_device_path(resolved):
                QMessageBox.warning(self, "Invalid Folder", "Network (UNC) clip paths are not supported.")
                return
            os.startfile(str(resolved), "explore")
        except OSError as exc:
            QMessageBox.warning(self, "Open Folder Failed", f"Could not open clips folder:\n{p}\n\n{exc}")

    def _browse_dir(self, line_edit: QLineEdit) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Select Folder", line_edit.text())
        if chosen:
            line_edit.setText(str(Path(chosen)))  # Qt writes D:/Recordings, and that would count as a change

    def _apply_settings_to_ui(self, cfg: AppConfig, *, autostart: bool | None = None) -> None:
        self.ed_rec_dir.setText(cfg.recordings_dir)
        self.ed_out_dir.setText(cfg.output_dir)

        s_idx = self.cmb_speed.findData(cfg.speed_mode)
        self.cmb_speed.setCurrentIndex(s_idx if s_idx >= 0 else 0)

        d_idx = self.cmb_device.findData(cfg.decode_device)
        self.cmb_device.setCurrentIndex(d_idx if d_idx >= 0 else 0)

        w_idx = self.cmb_workers.findData(int(cfg.decode_workers))
        self.cmb_workers.setCurrentIndex(w_idx if w_idx >= 0 else 0)

        self.sp_pre.setValue(int(round(cfg.pre_sec)))
        self.sp_post.setValue(int(round(cfg.post_sec)))
        self.sp_merge.setValue(int(round(cfg.merge_gap)))
        self.sp_idle.setValue(int(round(cfg.idle_sec)))
        self.sp_fps.setValue(float(cfg.fps))

        self.cb_notify.setChecked(cfg.notify_on_clips)
        self.cb_min_tray.setChecked(cfg.minimize_to_tray)
        self.cb_allow_hw_detect.blockSignals(True)
        self.cb_allow_hw_detect.setChecked(bool(cfg.allow_hardware_detection))
        self.cb_allow_hw_detect.blockSignals(False)
        self._populate_device_combo(cfg.decode_device)
        self._update_auto_worker_label()
        self._update_app_hw_summary_label()
        if autostart is not None:
            self.cb_autostart.setChecked(autostart)

    def _reset_settings_to_defaults(self, _checked: bool = False, *, confirm: bool = True) -> bool:
        allow_hw = self.cb_allow_hw_detect.isChecked()
        if confirm:
            mode_note = (
                "the hardware-recommended defaults for your PC"
                if allow_hw
                else "standard safe defaults (enable 'Allow local hardware check' above for PC-specific auto-tuning)"
            )
            reply = QMessageBox.question(
                self,
                "Reset to Recommended Defaults",
                f"Reset scan, clip timing, hardware, sample rate, notification, and tray settings to {mode_note}?\n\n"
                "Your folders and 'Start automatically with Windows' stay as they are.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,  # the Reset button has the keyboard after Save has switched itself off
            )
            if reply != QMessageBox.StandardButton.Yes:
                return False

        defaults = AppConfig(allow_hardware_detection=allow_hw)
        if allow_hw:
            apply_hardware_defaults_to_config(defaults)
        defaults.recordings_dir = self.ed_rec_dir.text().strip() or self.cfg.recordings_dir or defaults.recordings_dir
        defaults.output_dir = self.ed_out_dir.text().strip() or self.cfg.output_dir or defaults.output_dir
        defaults.first_run_completed = self.cfg.first_run_completed
        self._apply_settings_to_ui(defaults)
        return self._save_settings(
            status_msg=(
                "Settings reset to recommended defaults for your PC (folder paths kept)."
                if allow_hw
                else "Settings reset to standard defaults (folder paths kept)."
            )
        )

    def _recordings_folder_to_use(self, folder: str) -> str | None:
        """Check a newly chosen folder. None: the player has to choose another one."""
        res = validate_recordings_folder(folder)
        if res.status == "invalid":
            QMessageBox.warning(self, "Steam Recordings Folder", f"{res.headline}\n{res.detail}\n\nNothing was saved.")
            return None
        if res.status == "subfolder":
            folder = res.suggested_root
            question = f"{res.headline}\n\nUse the main folder instead?\n{folder}"
        elif res.status == "warning":
            question = f"{res.headline}\n\n{res.detail}\n\nUse this folder anyway?"
        else:
            return folder
        reply = QMessageBox.question(
            self, "Steam Recordings Folder", question, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        return folder if reply == QMessageBox.StandardButton.Yes else None

    def _show_settings_status(self, text: str, *, warn: bool = False) -> None:
        self.settings_status.setText(text)
        self.settings_status.setProperty("warn", warn)
        _repolish(self.settings_status)

    def _use_config(self, cfg: AppConfig) -> None:
        """Save these settings and work with them from now on."""
        self.cfg = cfg
        save_config(cfg)
        self._session_source_dir = cfg.recordings_dir
        self.ed_session_dir.setText(self._session_source_dir)
        self.worker.update_config(cfg)
        self.refresh_clips()
        self.refresh_sessions()

    def _save_settings(
        self, _checked: bool = False, *, status_msg: str = "App settings saved.", check_folder: bool = True
    ) -> bool:
        form = self._app_form()
        rec_dir = str(form["recordings_dir"]) or default_recordings_dir()
        # Only a new folder is checked, so that the rest can be saved while a drive is unplugged
        if check_folder and rec_dir != self.cfg.recordings_dir:
            rec_dir = self._recordings_folder_to_use(rec_dir)
            if rec_dir is None:
                return False
        out_dir = str(form["output_dir"]) or default_output_dir(rec_dir)
        if is_unc_or_device_path(out_dir):
            QMessageBox.warning(self, "Exported Clips Folder", "Network (UNC) or device paths are not supported.\n\nNothing was saved.")
            return False
        old_out_dir, had_clips = self.cfg.output_dir, any(clip.path.exists() for clip in self._all_clip_entries)
        other_out_dir = Path(out_dir) != Path(old_out_dir)
        if other_out_dir:
            if self._scan_pending or self._is_scanning or self.worker.is_scanning():
                QMessageBox.warning(  # or its recordings would be scanned again, and its clips saved a second time
                    self,
                    "Exported Clips Folder",
                    "A scan is running, and it saves its clips in the old folder. Wait until it is finished, or stop it, "
                    "and then change the clips folder.\n\nYour settings were not saved.",
                )
                return False
            try:
                SessionCache(Path(out_dir)).take_over(Path(old_out_dir))
            except OSError as exc:
                QMessageBox.warning(
                    self,
                    "Exported Clips Folder",
                    f"Apex Clipper cannot save anything in this folder:\n{out_dir}\n\n{exc.strerror or exc}\n\nNothing was saved.",
                )
                return False

        autostart = bool(form.pop("autostart"))
        form.update(recordings_dir=rec_dir, output_dir=out_dir, first_run_completed=True)
        self._use_config(replace(self.cfg, **form))
        warn = False
        if autostart != self._saved_app_form["autostart"]:
            try:
                set_autostart_enabled(autostart)
            except (OSError, ValueError) as exc:
                warn = True
                status_msg = "App settings saved, but not the start with Windows."
                self.cb_autostart.setChecked(is_autostart_enabled())
                QMessageBox.warning(self, "Auto-Start Error", f"Could not update Windows Startup entry:\n{exc}")
        self.ed_rec_dir.setText(rec_dir)
        self.ed_out_dir.setText(out_dir)
        self._mark_saved(**self._app_form())
        if other_out_dir and had_clips:
            path = old_out_dir.replace("\\", "\\\u200b")  # may be broken there, or a long one is cut off in a small window
            status_msg += f" The clips that you already have stay in {path}."
        self.refresh_steam_recording_status(reload_fields=not self._steam_form_dirty)
        if self._steam_form_dirty and self._steam_needs_apply():
            warn = True
            status_msg += " Your Steam changes are not applied yet."
            if self._last_steam_gate_state in ("steam_running", "file_busy"):
                status_msg += " Close Steam first, then click 'Apply to Steam Config'."
            elif self._last_steam_gate_state == "ready":
                status_msg += " Click 'Apply to Steam Config'."
        self._show_settings_status(status_msg, warn=warn)
        return True

    # ---------- First-Run Setup & Steam Game Recording Controls ----------
    def _run_setup_guide(self) -> None:
        prev_hw = self.cb_allow_hw_detect.isChecked()
        dlg = FirstRunSetupDialog(
            self.ed_rec_dir.text().strip() or self.cfg.recordings_dir,
            self,
            is_first_run=False,
            initial_allow_hw=prev_hw,
        )
        if dlg.exec() == QDialog.DialogCode.Accepted:
            chosen = dlg.selected_dir()
            if chosen:
                self.ed_rec_dir.setText(chosen)
            new_hw = dlg.allow_hardware_detection()
            self.cb_allow_hw_detect.setChecked(new_hw)
            if new_hw and not prev_hw:
                # Preserve all existing user preferences (timing, notifications, tray, theme); tune hardware fields only
                tuned = replace(
                    self.cfg,
                    recordings_dir=self.ed_rec_dir.text().strip() or self.cfg.recordings_dir,
                    output_dir=self.ed_out_dir.text().strip() or self.cfg.output_dir,
                    pre_sec=float(self.sp_pre.value()),
                    post_sec=float(self.sp_post.value()),
                    merge_gap=float(self.sp_merge.value()),
                    idle_sec=float(self.sp_idle.value()),
                    notify_on_clips=self.cb_notify.isChecked(),
                    minimize_to_tray=self.cb_min_tray.isChecked(),
                    allow_hardware_detection=True,
                )
                apply_hardware_defaults_to_config(tuned)
                self._apply_settings_to_ui(tuned)
            self._save_settings(status_msg="Updated from Setup Guide.", check_folder=False)  # the guide has checked it

    def _open_steam_settings_section(self) -> None:
        self.tabs.setCurrentIndex(2)
        self.refresh_steam_recording_status(reload_fields=not self._steam_form_dirty)
        self.cmb_steam_account.setCurrentIndex(0)  # the active one: the yellow bar and the sound check talk about it
        QTimer.singleShot(0, lambda: self.settings_scroll.ensureWidgetVisible(self.steam_card))

    def _make_banner(self, on_dismiss) -> tuple[QFrame, QLabel]:
        """Return a hidden bar with a message, a button that opens the Steam settings, and Dismiss."""
        bar = QFrame()
        bar.setObjectName("SteamBanner")
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(16, 7, 16, 7)
        lay.setSpacing(10)
        label = QLabel("")
        label.setStyleSheet("font-weight: 600; background: transparent;")
        label.setWordWrap(True)
        btn_cfg = QPushButton("Configure Steam Recording...")
        btn_cfg.clicked.connect(self._open_steam_settings_section)
        btn_dismiss = QPushButton("Dismiss")
        btn_dismiss.clicked.connect(on_dismiss)
        lay.addWidget(label, 1)
        lay.addWidget(btn_cfg)
        lay.addWidget(btn_dismiss)
        bar.setVisible(False)
        return bar, label

    def _dismiss_steam_banner(self) -> None:
        self._steam_banner_dismissed = True
        self.steam_banner.setVisible(False)

    def _dismiss_notice(self) -> None:
        self._warnings.clear()
        self.notice_bar.setVisible(False)

    def _on_steam_field_edited(self, *_args) -> None:
        self._steam_form_dirty = self._steam_page() != self._steam_page_loaded
        if not self._steam_form_dirty:
            self._last_steam_file_sig = None  # read the file again soon: Steam may have changed it meanwhile
        self.lbl_steam_feedback.clear()
        self.settings_status.clear()
        self._update_steam_apply_btn()

    def _steam_page(self) -> tuple[SteamGameRecordingSettings, bool]:
        """The Steam settings as the page shows them, and whether Steam should record Apex again."""
        hw_encode = self.cb_steam_hw_encode.isChecked()
        settings = SteamGameRecordingSettings(
            mode=int(self.cmb_steam_mode.currentData() if self.cmb_steam_mode.currentData() is not None else MODE_OFF),
            background_minutes=int(self.sp_steam_minutes.value()),
            video_bitrate=str(self.cmb_steam_quality.currentData() or "preset_default"),
            video_max_height=int(self.cmb_steam_height.currentData() or 0),
            max_fps=int(self.cmb_steam_fps.currentData() or 60),
            background_record_path=self.ed_steam_rec_dir.text().strip(),
            hardware_encode=hw_encode,
            enable_h265=hw_encode and (str(self.cmb_steam_codec.currentData() or "h265") == "h265"),
            audio_option=int(self.cmb_steam_audio.currentData() or AUDIO_GAME_ONLY),
            record_mic=self.cb_steam_mic.isChecked(),
            force_mic_mono=self.cb_steam_mic_mono.isChecked(),
            mic_agc=self.cb_steam_mic_agc.isChecked(),
            export_codec=int(self.cmb_steam_export_codec.currentData() or EXPORT_CODEC_DEFAULT),
        )
        box = self.cb_steam_reenable_apex
        return settings, box.isEnabled() and box.isChecked()

    def _steam_changes(self) -> set[str]:
        """Names of the settings that differ between the page and Steam's file."""
        return changed_recording_fields(self._steam_file, self._steam_page()[0])

    def _steam_needs_apply(self) -> bool:
        """Something on the page is not in Steam's file, or Steam should record Apex again."""
        return self._steam_file is not None and (bool(self._steam_changes()) or self._steam_page()[1])

    def _update_steam_apply_btn(self) -> None:
        self.btn_steam_apply.setEnabled(self._last_steam_gate_state == "ready" and self._steam_needs_apply())

    def _browse_steam_rec_dir(self) -> None:
        start = self.ed_steam_rec_dir.text().strip()
        if not start:
            acc = self._selected_steam_account()
            if acc is not None and acc.default_recordings_dir.is_dir():
                start = str(acc.default_recordings_dir)
        chosen = QFileDialog.getExistingDirectory(self, "Select Steam Recordings Folder", start or str(Path.home()))
        if chosen:
            self.ed_steam_rec_dir.setText(str(Path(chosen)))

    def _reset_steam_rec_dir(self) -> None:
        self.ed_steam_rec_dir.clear()

    def _selected_steam_account(self) -> SteamAccount | None:
        acc_id = self.cmb_steam_account.currentData()
        if not acc_id:
            return None
        for acc in self._steam_accounts:
            if acc.account_id == acc_id:
                return acc
        return None

    def _on_steam_account_changed(self, _index: int) -> None:
        if self._steam_form_dirty and self._steam_needs_apply():
            reply = QMessageBox.question(
                self,
                "Steam Account",
                "Your Steam changes are not applied yet.\n\nThrow them away and show the other account?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                self.cmb_steam_account.blockSignals(True)
                self.cmb_steam_account.setCurrentIndex(self.cmb_steam_account.findData(self._steam_page_account))
                self.cmb_steam_account.blockSignals(False)
                return
        self._steam_form_dirty = False
        self.settings_status.clear()
        self.lbl_steam_feedback.clear()
        self._load_selected_steam_account()
        self._update_steam_gate_ui()

    def _set_steam_controls_enabled(self, enabled: bool) -> None:
        for w in (
            self.cmb_steam_account,
            self.cmb_steam_mode,
            self.sp_steam_minutes,
            self.cmb_steam_quality,
            self.cmb_steam_height,
            self.cmb_steam_fps,
            self.cb_steam_hw_encode,
            self.cmb_steam_codec,
            self.cmb_steam_audio,
            self.cb_steam_mic,
            self.cb_steam_mic_mono,
            self.cb_steam_mic_agc,
            self.cmb_steam_export_codec,
            self.ed_steam_rec_dir,
            self.cb_sync_clipper_dir,
            self.cb_steam_reenable_apex,
            self.btn_steam_recommend,
            *self._steam_min_step_btns,
            *self._steam_rec_btns,
        ):
            w.setEnabled(enabled)
        if enabled:
            self._update_steam_dependent_controls()

    def _update_steam_dependent_controls(self, *_args) -> None:
        active = bool(self._steam_accounts) and self._steam_account_readable
        mode = self.cmb_steam_mode.currentData()
        mode_on = active and (mode != MODE_OFF)
        bg_mode = active and (mode == MODE_BACKGROUND)

        self.sp_steam_minutes.setEnabled(bg_mode)
        for b in self._steam_min_step_btns:
            b.setEnabled(bg_mode)

        for w in (
            self.cmb_steam_quality,
            self.cmb_steam_height,
            self.cmb_steam_fps,
            self.cmb_steam_audio,
            self.cb_steam_mic,
            self.cmb_steam_export_codec,
            self.ed_steam_rec_dir,
            self.cb_sync_clipper_dir,
            self.cb_steam_reenable_apex,
            *self._steam_rec_btns,
        ):
            w.setEnabled(mode_on)

        # GameStream hardware encoder & codec are Steam-wide settings independent of BackgroundRecordMode
        self.cb_steam_hw_encode.setEnabled(active)
        hw_on = self.cb_steam_hw_encode.isChecked()
        # H.265 needs the GPU: show H.264 while GPU encoding is off, and the player's choice again after that
        if not hw_on and self.cmb_steam_codec.currentData() == "h265" or hw_on and self._h265_waits_for_gpu:
            self._h265_waits_for_gpu = not hw_on
            self.cmb_steam_codec.blockSignals(True)
            self.cmb_steam_codec.setCurrentIndex(self.cmb_steam_codec.findData("h265" if hw_on else "h264"))
            self.cmb_steam_codec.blockSignals(False)
        self.cmb_steam_codec.setEnabled(active and hw_on)

        mic_on = mode_on and self.cb_steam_mic.isChecked()
        self.cb_steam_mic_mono.setEnabled(mic_on)
        self.cb_steam_mic_agc.setEnabled(mic_on)
        self._update_steam_cost_label()

    def _update_steam_cost_label(self, *_args) -> None:
        quality = self.cmb_steam_quality.currentData()
        if self.cmb_steam_mode.currentData() != MODE_BACKGROUND or quality not in VALID_QUALITY_KEYS:
            self.lbl_steam_cost.clear()
            return
        height = int(self.cmb_steam_height.currentData() or 0)
        note = ""
        if height == 0:  # Auto records at the game's own resolution
            if self.cb_allow_hw_detect.isChecked():
                hw = detect_hardware()
                height = min(hw.screen_width, hw.screen_height)
            else:
                height = 1080
                note = " at 1080p"
        gb = self.sp_steam_minutes.value() / 60 * recording_gb_per_hour(quality, height)
        self.lbl_steam_cost.setText(disk_use_label(gb) + note)

    def _steam_file_signature(self, acc: SteamAccount | None) -> tuple[str, int, int] | None:
        if acc is None:
            return None
        try:
            st = acc.localconfig_path.stat()
            return (str(acc.localconfig_path), st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _update_hardware_summary_label(self, acc: SteamAccount | None = None) -> None:
        if not self.cb_allow_hw_detect.isChecked():
            self.lbl_hw_summary.setText(
                "Local hardware check is off. Click the button to fill in values that fit your GPU, screen, and disk space. "
                "Your hardware details are not stored or sent."
            )
            return
        rec_dir: str | Path | None = self.ed_steam_rec_dir.text().strip()
        if not rec_dir and acc is not None:
            rec_dir = acc.default_recordings_dir
        if not rec_dir:
            rec_dir = self.cfg.recordings_dir
        hw = detect_hardware(rec_dir)
        self.lbl_hw_summary.setText(f"Detected PC (local only): {hw.short_summary()}")

    def _apply_steam_settings_to_fields(self, acc: SteamAccount, gr: SteamGameRecordingSettings) -> None:
        widgets = (
            self.cmb_steam_mode,
            self.sp_steam_minutes,
            self.cmb_steam_quality,
            self.cmb_steam_height,
            self.cmb_steam_fps,
            self.cb_steam_hw_encode,
            self.cmb_steam_codec,
            self.cmb_steam_audio,
            self.cb_steam_mic,
            self.cb_steam_mic_mono,
            self.cb_steam_mic_agc,
            self.cmb_steam_export_codec,
            self.ed_steam_rec_dir,
            self.cb_steam_reenable_apex,
        )
        for w in widgets:
            w.blockSignals(True)
        try:
            m_idx = self.cmb_steam_mode.findData(gr.mode)
            self.cmb_steam_mode.setCurrentIndex(m_idx if m_idx >= 0 else 0)

            self.sp_steam_minutes.setValue(int(gr.background_minutes))

            q_idx = self.cmb_steam_quality.findData(gr.video_bitrate)
            if q_idx < 0:
                self.cmb_steam_quality.addItem(f"Custom ({gr.video_bitrate})", gr.video_bitrate)
                q_idx = self.cmb_steam_quality.findData(gr.video_bitrate)
            self.cmb_steam_quality.setCurrentIndex(q_idx)

            h_idx = self.cmb_steam_height.findData(gr.video_max_height)
            if h_idx < 0:
                self.cmb_steam_height.addItem(f"{gr.video_max_height}p", gr.video_max_height)
                h_idx = self.cmb_steam_height.findData(gr.video_max_height)
            self.cmb_steam_height.setCurrentIndex(h_idx)

            f_idx = self.cmb_steam_fps.findData(gr.max_fps)
            if f_idx < 0:
                self.cmb_steam_fps.addItem(f"{gr.max_fps} fps", gr.max_fps)
                f_idx = self.cmb_steam_fps.findData(gr.max_fps)
            self.cmb_steam_fps.setCurrentIndex(f_idx)

            self._h265_waits_for_gpu = False
            self.cb_steam_hw_encode.setChecked(bool(gr.hardware_encode))
            codec_key = "h265" if (gr.hardware_encode and gr.enable_h265) else "h264"
            c_idx = self.cmb_steam_codec.findData(codec_key)
            self.cmb_steam_codec.setCurrentIndex(c_idx if c_idx >= 0 else 0)

            a_idx = self.cmb_steam_audio.findData(gr.audio_option)
            self.cmb_steam_audio.setCurrentIndex(a_idx if a_idx >= 0 else 0)

            self.cb_steam_mic.setChecked(bool(gr.record_mic))
            self.cb_steam_mic_mono.setChecked(bool(gr.force_mic_mono))
            self.cb_steam_mic_agc.setChecked(bool(gr.mic_agc))

            ec_idx = self.cmb_steam_export_codec.findData(gr.export_codec)
            self.cmb_steam_export_codec.setCurrentIndex(ec_idx if ec_idx >= 0 else 0)

            self.ed_steam_rec_dir.setPlaceholderText(f"Steam default ({acc.default_recordings_dir})")
            self.ed_steam_rec_dir.setText(gr.background_record_path)

            self.cb_steam_reenable_apex.setVisible(gr.apex_per_game_disabled)
            self.cb_steam_reenable_apex.setChecked(gr.apex_per_game_disabled)
            self.cb_sync_clipper_dir.setVisible(acc.is_active)
        finally:
            for w in widgets:
                w.blockSignals(False)
        self._update_steam_dependent_controls()

    def _fill_recommended_steam_settings(self) -> None:
        acc = self._selected_steam_account()
        if acc is None:
            return
        if not self.cb_allow_hw_detect.isChecked():
            reply = QMessageBox.question(
                self,
                "Allow Local Hardware Check?",
                "To pick the best Steam Game Recording settings for your PC, Apex Clipper needs permission to check "
                "your GPU, CPU threads, RAM, screen resolution, and free disk space locally.\n\n"
                "100% local & private: Nothing is collected, saved, or sent anywhere. "
                "Apex Clipper is strictly a local clipping tool.\n\n"
                "Allow local hardware check?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
            self.cb_allow_hw_detect.setChecked(True)
            self.cfg.allow_hardware_detection = True
            save_config(self.cfg)
            self._mark_saved(allow_hardware_detection=True)

        existing: SteamGameRecordingSettings | None = None
        try:
            existing = read_game_recording_settings(acc.localconfig_path)
            # Keep the sound source and clip codec the user already picked in the form
            existing.audio_option = int(self.cmb_steam_audio.currentData() or AUDIO_GAME_ONLY)
            existing.export_codec = int(self.cmb_steam_export_codec.currentData() or EXPORT_CODEC_DEFAULT)
        except Exception:
            existing = None

        rec_dir = self.ed_steam_rec_dir.text().strip() or str(acc.default_recordings_dir)
        hw = detect_hardware(rec_dir)
        rec, reason = recommend_steam_recording_settings(hw, existing=existing)
        # Preserve any folder/mic edits the user already typed in the form
        rec.background_record_path = self.ed_steam_rec_dir.text().strip()
        rec.record_mic = self.cb_steam_mic.isChecked()
        rec.force_mic_mono = self.cb_steam_mic_mono.isChecked()
        rec.mic_agc = self.cb_steam_mic_agc.isChecked()

        self._apply_steam_settings_to_fields(acc, rec)
        self._update_hardware_summary_label(acc)
        self._on_steam_field_edited()
        color = "#15803d" if self.cfg.theme == "light" else "#38bdf8"
        self.lbl_steam_feedback.setStyleSheet(f"color: {color}; font-size: 12px; font-weight: 600; background: transparent;")
        what_now = "review or change them, then click Apply." if self._steam_needs_apply() else "Steam is already set like this."
        self.lbl_steam_feedback.setText(f"{reason} — {what_now}")

    def _settings_tab_open(self) -> bool:
        return self.isVisible() and not self.isMinimized() and self.tabs.currentIndex() == 2

    def _update_steam_gate_ui(self, *, cached_gate: tuple[bool, str] | None = None) -> None:
        acc = self._selected_steam_account()
        if not self._steam_accounts or acc is None:
            self._last_steam_gate_state = "unavailable"
            self.lbl_steam_gate.setText(
                "No local Steam installation or account config (localconfig.vdf) was found on this PC."
            )
            self.lbl_steam_gate.setProperty("gateState", "unavailable")
            _repolish(self.lbl_steam_gate)
            self.btn_steam_apply.setEnabled(False)
            return

        if not self._steam_account_readable:
            self._last_steam_gate_state = "unavailable"
            self.lbl_steam_gate.setText(
                "Could not read this account's localconfig.vdf safely. Applying changes is disabled to keep the file safe."
            )
            self.lbl_steam_gate.setProperty("gateState", "unavailable")
            _repolish(self.lbl_steam_gate)
            self.btn_steam_apply.setEnabled(False)
            return

        if cached_gate is None and not self._settings_tab_open():
            return  # the README promises that the list of running programs is only read while this tab is open
        ready, state = cached_gate if cached_gate is not None else check_steam_write_ready(acc.localconfig_path)
        self._last_steam_gate_state = state
        if state == "steam_running":
            self.lbl_steam_gate.setText(
                "Steam is running. You can change settings below, and apply them as soon as Steam is closed completely "
                "(also its icon near the clock)."
            )
            self.lbl_steam_gate.setProperty("gateState", "locked")
        elif state == "file_busy":
            self.lbl_steam_gate.setText(
                "Steam is closing and still holding localconfig.vdf — waiting automatically for it to release the file..."
            )
            self.lbl_steam_gate.setProperty("gateState", "locked")
        elif state == "read_only":
            self.lbl_steam_gate.setText(
                "Steam localconfig.vdf is read-only or access was denied — check file permissions before applying."
            )
            self.lbl_steam_gate.setProperty("gateState", "unavailable")
        elif ready:
            self.lbl_steam_gate.setText(
                "Steam is closed, so you can change its settings here. A backup is saved before anything is written."
            )
            self.lbl_steam_gate.setProperty("gateState", "ready")
        else:
            self.lbl_steam_gate.setText("Steam localconfig.vdf is not accessible on disk.")
            self.lbl_steam_gate.setProperty("gateState", "unavailable")
        _repolish(self.lbl_steam_gate)
        self._update_steam_apply_btn()

    def _poll_steam_live_status(self) -> None:
        """Auto-detect Steam exiting, file-handle release, and fresh localconfig.vdf flushes."""
        if not self._steam_accounts:
            now_m = time.monotonic()
            if (now_m - self._last_no_steam_poll) < 15.0:
                return
            self._last_no_steam_poll = now_m
            self.refresh_steam_recording_status(reload_fields=True)
            return

        acc = self._selected_steam_account()
        if acc is None:
            return

        prev_state = self._last_steam_gate_state
        # Once already unlocked and Steam is closed, avoid repeating exclusive CreateFileW opens every 1.2s
        if prev_state == "ready" and not is_steam_running() and acc.localconfig_path.is_file():
            ready, state = True, "ready"
        else:
            ready, state = check_steam_write_ready(acc.localconfig_path)
        sig = self._steam_file_signature(acc)
        file_changed = sig != self._last_steam_file_sig

        if state != prev_state:
            self._update_steam_gate_ui(cached_gate=(ready, state))

        if file_changed:
            self._last_steam_file_sig = sig
            if not self._steam_form_dirty:
                self._load_selected_steam_account()
            self._update_steam_warning_banner()
        elif ready and prev_state in ("steam_running", "file_busy"):
            # Steam just finished exiting & released localconfig.vdf; refresh status badge & banner
            if not self._steam_form_dirty:
                self._load_selected_steam_account()
            self._update_steam_warning_banner()

    def _load_selected_steam_account(self) -> None:
        acc = self._selected_steam_account()
        self._update_hardware_summary_label(acc)
        self._steam_file = None
        if acc is None:
            self._last_steam_file_sig = None
            self.lbl_steam_status.setText("Steam Not Found")
            self.lbl_steam_status.setProperty("steamState", "unknown")
            _repolish(self.lbl_steam_status)
            self.cb_steam_reenable_apex.setVisible(False)
            return

        self._last_steam_file_sig = self._steam_file_signature(acc)
        try:
            gr = read_game_recording_settings(acc.localconfig_path)
        except Exception as exc:
            logger.warning("Failed reading Steam localconfig.vdf (%s): %s", acc.localconfig_path, exc)
            self._steam_account_readable = False
            self.lbl_steam_status.setText("Config Unreadable")
            self.lbl_steam_status.setProperty("steamState", "unknown")
            _repolish(self.lbl_steam_status)
            self._set_steam_controls_enabled(False)
            self.cmb_steam_account.setEnabled(bool(self._steam_accounts))
            self.btn_steam_apply.setEnabled(False)
            return
        self._steam_file = gr
        self._steam_page_account = acc.account_id
        self._steam_account_readable = True
        self._set_steam_controls_enabled(True)

        # Update status pill for selected account
        if gr.is_recording_apex_in_background:
            game_only = gr.audio_option == AUDIO_GAME_ONLY
            self.lbl_steam_status.setText(
                f"Background ON — {gr.background_minutes} min · {gr.quality_short_label()} · "
                f"{gr.height_short_label()} · {gr.max_fps} fps · {gr.effective_codec_label}\n"
                f"{gr.audio_short_label()}{': Apex sound may be missing' if game_only else ''}"
            )
            self.lbl_steam_status.setProperty("steamState", "warn" if game_only else "ok")
        elif gr.mode == MODE_BACKGROUND and gr.apex_per_game_disabled:
            self.lbl_steam_status.setText("Apex Disabled Per-Game")
            self.lbl_steam_status.setProperty("steamState", "warn")
        elif gr.mode == MODE_MANUAL:
            self.lbl_steam_status.setText("Manual Only")
            self.lbl_steam_status.setProperty("steamState", "warn")
        else:
            self.lbl_steam_status.setText("OFF")
            self.lbl_steam_status.setProperty("steamState", "off")
        _repolish(self.lbl_steam_status)

        # If this account has never configured Steam Game Recording AND user allowed local hardware check,
        # pre-fill hardware-based defaults while keeping Recording Mode accurately showing OFF.
        display_gr = gr
        if not gr.has_section and self.cb_allow_hw_detect.isChecked():
            hw = detect_hardware(acc.default_recordings_dir)
            rec, _ = recommend_steam_recording_settings(hw, existing=gr)
            rec.mode = MODE_OFF
            display_gr = rec

        self._apply_steam_settings_to_fields(acc, display_gr)
        self._update_hardware_summary_label(acc)
        self._steam_page_loaded = self._steam_page()
        self._update_steam_apply_btn()

    def _update_steam_warning_banner(self) -> None:
        pgr = None
        try:
            accounts = list_steam_accounts()  # not self._steam_accounts: another account may be in use since then
            if accounts:
                primary = accounts[0]
                pgr = read_game_recording_settings(primary.localconfig_path)
        except Exception:
            pass
        self._game_audio_only = pgr is not None and pgr.mode != MODE_OFF and pgr.audio_option == AUDIO_GAME_ONLY
        self._show_sound_state()
        if pgr is None or self._steam_banner_dismissed:
            self.steam_banner.setVisible(False)
            return

        who = primary.account_name or f"Account {primary.account_id}"
        if pgr.is_recording_apex_in_background:
            self.steam_banner.setVisible(False)
        elif pgr.mode == MODE_BACKGROUND and pgr.apex_per_game_disabled:
            self.lbl_steam_banner.setText(
                f"Steam Background Recording is ON for {who}, but Apex Legends is disabled per-game — Apex won't be recorded."
            )
            self.steam_banner.setVisible(True)
        elif pgr.mode == MODE_MANUAL:
            self.lbl_steam_banner.setText(
                f"Steam Game Recording for {who} is set to Manual Only. Auto-Watch finds only what you record by hand."
            )
            self.steam_banner.setVisible(True)
        else:
            self.lbl_steam_banner.setText(
                f"Steam Background Recording is OFF for {who} — Apex Legends matches will not be recorded."
            )
            self.steam_banner.setVisible(True)

    def refresh_steam_recording_status(self, *, reload_fields: bool = True) -> None:
        """Refresh local Steam accounts, recording status badge, top warning banner, and auto-unlock gate."""
        prev_id = self.cmb_steam_account.currentData()
        try:
            self._steam_accounts = list_steam_accounts()
        except Exception as exc:
            logger.debug("Steam account discovery failed: %s", exc)
            self._steam_accounts = []

        self.cmb_steam_account.blockSignals(True)
        try:
            self.cmb_steam_account.clear()
            for acc in self._steam_accounts:
                self.cmb_steam_account.addItem(acc.display_label, acc.account_id)
            if prev_id:
                idx = self.cmb_steam_account.findData(prev_id)
                if idx >= 0:
                    self.cmb_steam_account.setCurrentIndex(idx)
        finally:
            self.cmb_steam_account.blockSignals(False)

        has_accounts = bool(self._steam_accounts)
        self._steam_basic_form.setRowVisible(self._steam_account_field, len(self._steam_accounts) > 1)
        self._set_steam_controls_enabled(has_accounts)

        # If the account on the page is gone, its waiting changes must not end up in the file of another one.
        if reload_fields or not has_accounts or self.cmb_steam_account.currentData() != prev_id:
            self._steam_form_dirty = False
            self._load_selected_steam_account()
        self._update_steam_gate_ui()
        self._update_steam_warning_banner()

    def _apply_steam_recording_settings(self) -> None:
        acc = self._selected_steam_account()
        if acc is None:
            return

        ready, state = check_steam_write_ready(acc.localconfig_path)
        if not ready:
            self._update_steam_gate_ui()
            msg = (
                "Steam is still finishing shutdown and holding localconfig.vdf open.\n\n"
                "Wait a moment — this will unlock automatically as soon as Steam releases the file."
                if state == "file_busy"
                else "Cannot edit Steam settings while Steam is open.\n\n"
                "Completely exit Steam (right-click the Steam tray icon -> Exit Steam). "
                "Editing will unlock automatically as soon as Steam finishes closing."
            )
            QMessageBox.warning(self, "Steam Config Locked", msg)
            return

        new_settings, clear_apex = self._steam_page()
        changes = self._steam_changes()
        rec_path = new_settings.background_record_path
        if rec_path and "background_record_path" in changes:
            if is_unc_or_device_path(rec_path):
                QMessageBox.warning(self, "Invalid Folder", "Network (UNC) or device paths are not supported for Steam recordings.")
                return
            rp = Path(rec_path)
            if not rp.exists():
                reply = QMessageBox.question(
                    self,
                    "Create Recordings Folder?",
                    f"The folder does not exist yet:\n{rp}\n\nCreate it now?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                )
                if reply != QMessageBox.StandardButton.Yes:
                    return
                try:
                    rp.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    QMessageBox.warning(self, "Could Not Create Folder", f"Failed to create folder:\n{rp}\n\n{exc}")
                    return

        try:
            backup_path = write_game_recording_settings(
                acc, new_settings, changed_fields=changes, clear_apex_disable=clear_apex
            )
        except SteamRunningError as exc:
            self._update_steam_gate_ui()
            QMessageBox.warning(self, "Steam Config Locked", str(exc))
            return
        except (VdfParseError, OSError, UnicodeDecodeError) as exc:
            QMessageBox.warning(self, "Could Not Save Steam Config", f"Failed to update Steam settings:\n\n{exc}")
            return

        self._steam_form_dirty = False
        self._steam_banner_dismissed = False
        self.settings_status.clear()
        self.refresh_steam_recording_status(reload_fields=True)

        if acc.is_active and self.cb_sync_clipper_dir.isChecked() and self._steam_file is not None:
            # From the file, not from the page: the folder may have been changed in Steam meanwhile
            eff_dir = str(self._steam_file.effective_recordings_dir(acc))
            if is_unc_or_device_path(eff_dir):
                self._show_settings_status(
                    "Steam records into a network folder. Apex Clipper cannot watch that, so its own folder was not changed.",
                    warn=True,
                )
            elif eff_dir.rstrip("\\/").lower() != self.cfg.recordings_dir.strip().rstrip("\\/").lower():
                self._use_config(replace(self.cfg, recordings_dir=eff_dir))
                self.ed_rec_dir.setText(eff_dir)
                self._mark_saved(recordings_dir=eff_dir)
                self._show_settings_status("Apex Clipper folder synced with Steam.")

        color = "#15803d" if self.cfg.theme == "light" else "#22c55e"
        self.lbl_steam_feedback.setStyleSheet(f"color: {color}; font-size: 12px; font-weight: 600; background: transparent;")
        self.lbl_steam_feedback.setText(
            f"Saved to Steam config (backup: {backup_path.name}). Launch Steam for changes to take effect."
            + (" Recording Mode is Off, so your games are not recorded." if self.cmb_steam_mode.currentData() == MODE_OFF else "")
        )

    def _on_status_changed(self, state_key: str, message: str) -> None:
        color = "#2563eb" if (state_key, self.cfg.theme) == ("scanning", "light") else _STATE_COLORS.get(state_key, "#94a3b8")
        self.status_dot.setStyleSheet(f"color: {color}; font-size: 14px;")
        self.status_label.setText(message)
        self.tray.setToolTip(f"Apex Clipper — {message}")

    def _on_progress_changed(self, pct: int, detail: str) -> None:
        if pct < 0:
            self.progress_wrap.setVisible(False)
        else:
            self.progress_wrap.setVisible(True)
            self.progress_bar.setValue(pct)
            self.progress_text.setText(detail)

    def _on_scanning_changed(self, active: bool) -> None:
        self._is_scanning = active
        self._scan_pending = False
        self.session_feedback.setText("Scanning..." if active else "")  # the result comes right after the end
        if active:
            self.progress_wrap.setVisible(True)
            # An open clip cannot be replaced. On the other pages nothing plays, but the last clip is still open.
            if not self.player.source().isEmpty() and (
                self.tabs.currentIndex() != 0
                or self.player.playbackState() == QMediaPlayer.PlaybackState.StoppedState
            ):
                self._release_player()
        self.btn_scan_now.setVisible(not active)
        self.btn_pause_scan.setVisible(active)
        self.btn_stop_scan.setVisible(active)
        self.btn_clear_cache.setEnabled(not active)
        if active:
            self.btn_pause_scan.setEnabled(True)
            self.btn_stop_scan.setEnabled(True)
        else:
            self.btn_pause_scan.setText("Pause Scan")
        self._update_scan_selected_btn()

    def _on_scan_paused_changed(self, paused: bool) -> None:
        self.btn_pause_scan.setText("Resume Scan" if paused else "Pause Scan")
        if self._is_scanning and self.btn_stop_scan.isEnabled():  # after a click on Stop Scan its text stays
            self.session_feedback.setText("Scan paused." if paused else "Scanning...")

    def _on_clip_saved(self, path_str: str, marks: list = ()) -> None:
        key = self._clip_cache_key(Path(path_str))
        self._clip_events[key] = marks
        if self._clip_no_sound.pop(key, None) is not None:  # saved again, maybe with another length: look at it again
            self._schedule_clip_durations_save(self._thumbs_dir())
        if not self._initial_ui_loaded:
            return
        p = Path(self.cfg.output_dir) / key  # spelled like the paths in the list
        try:
            if not p.is_file() or not self._is_clip_in_output_tree(p):
                self.refresh_clips()
                return
            st = p.stat()
        except OSError:
            self.refresh_clips()
            return
        clip = Clip(p, st.st_size, st.st_mtime, self._clip_session_key(p))
        self._all_clip_entries = [other for other in self._all_clip_entries if other.path != p] + [clip]
        self._rebuild_clip_session_filter()
        self._failed_thumb_keys.discard(str(p))
        saved_before = self._clip_items.get(str(p))
        self._show_new_clip(clip)
        if saved_before is not None:
            self._find_out_more(saved_before)

    def _show_new_clip(self, clip: Clip) -> None:
        """Put a clip that is new or has changed into its place, if it fits the filter. The selection stays."""
        item = self._clip_items.get(str(clip.path))
        if item is not None:
            self._show_clip_facts(item, clip)
        elif self._fits_filter(clip):
            item = self._add_clip_item(clip)
        if item is not None:
            self.clip_list.put_in_place(item)
        self._show_clip_count()
        if self._current_clip is None and self._clip_items:
            self._select_clip(self.clip_list.item(0))
        elif self._current_clip == clip.path:
            self._show_clip_details()

    def _on_copies_replaced(self, new_path: str, old_paths: list) -> None:
        """The older clips of a fight are in the Recycle Bin already. The new clip takes over their star and the selection."""
        new_key, *old_keys = (self._clip_cache_key(Path(path)) for path in (new_path, *old_paths))
        stars = StarredClips(Path(self.cfg.output_dir))  # one of the two may not have been readable
        if any(key in self._stars or key in stars for key in old_keys):
            if self._set_star(new_key, True) is not None:
                clip = Clip(Path(new_path), 0, 0, "")
                self._on_warning(
                    "star",
                    f"A clip was saved again and lost its star: {clip.title}, {clip.when}. You can set it again on the Clips page.",
                )
            for key in old_keys:
                self._set_star(key, False)
        if not self._initial_ui_loaded:
            return
        folder = Path(self.cfg.output_dir)
        for clip in self._all_clip_entries:
            if clip.path == folder / new_key:
                self._show_new_clip(clip)
        if self._current_clip in [folder / key for key in old_keys] and str(folder / new_key) in self._clip_items:
            self._select_clip(self._clip_items[str(folder / new_key)], scroll=False)
        for key in old_keys:
            self._take_out_clip(folder / key)

    def _on_batch_finished(self, count: int, tags: list, message: str) -> None:
        self._scan_pending = False  # after Scan now there may be nothing to scan
        self.session_feedback.setText(message)
        self.last_result_label.setText(f"{datetime.now():%H:%M}  {message}")
        self.last_result_label.setVisible(True)
        self.btn_watch_new_clips.setText(f"Watch {count} Clip{'s' if count != 1 else ''} →")
        self.btn_watch_new_clips.setVisible(count > 0)
        if self._initial_ui_loaded:
            self.refresh_sessions()
        if count > 0:
            if self._initial_ui_loaded and self.clip_list.count() == 0:
                self.refresh_clips()
            if self.cfg.notify_on_clips and QSystemTrayIcon.isSystemTrayAvailable():
                summary = ", ".join(tags[:3])
                self._tray_message_opens_clips = True
                self.tray.showMessage(
                    "Apex Clipper",
                    f"{_plain_count(count, 'clip')} saved ({summary}). Click to watch.",
                    self.app_icon,
                    5000,
                )

    def _show_tray_message(self, message: str) -> None:
        if QSystemTrayIcon.isSystemTrayAvailable():
            self._tray_message_opens_clips = False
            self.tray.showMessage("Apex Clipper", message, self.app_icon, 10000)

    def _on_error(self, msg: str) -> None:
        if self._quitting:
            return  # a message box would hold up the closing
        if self.isVisible():
            QMessageBox.warning(self, "Apex Clipper", msg)
        else:
            self._show_tray_message(msg)

    # ---------- Sound check ----------
    def _show_sound_state(self) -> None:
        works = self._sound_state in ("ok", "repaired")
        kind, button, headline, text = _SOUND_TEXTS["game_only" if works and self._game_audio_only else self._sound_state]
        self.btn_sound.setText(button)
        self.btn_sound.setToolTip(f"{headline}. Click for details.")
        if self.btn_sound.objectName() != _SOUND_BUTTON_STYLES[kind]:
            self.btn_sound.setObjectName(_SOUND_BUTTON_STYLES[kind])
            _repolish(self.btn_sound)
        self.sound_dialog.show_state(kind, headline, text, self._sound_checked_at)

    def _show_sound_dialog(self) -> None:
        self.sound_dialog.hide()  # Windows hides it together with a minimized app, then show() alone does nothing
        self.sound_dialog.show()

    def _nothing_in_front(self) -> bool:
        """No window over a game, a film or the lock screen."""
        return not self.sound.recording and screen_is_free()

    def _open_audio_source_setting(self) -> None:
        self.sound_dialog.close()
        if not self.isVisible() or self.isMinimized():
            self.restore_window()
        self._open_steam_settings_section()
        QTimer.singleShot(0, self._show_audio_source)  # after the page has its place on the screen

    def _show_audio_source(self) -> None:
        self.settings_scroll.ensureWidgetVisible(self.cmb_steam_audio, 0, 80)
        self.cmb_steam_audio.setFocus()

    def _open_sound_dialog(self) -> None:
        self._update_steam_warning_banner()  # reads Steam's sound setting again
        self._show_sound_dialog()
        self.sound_dialog.raise_()
        self.sound_dialog.activateWindow()

    def _on_sound_checked(self, state: str, checked_at: str) -> None:
        before, self._sound_state, self._sound_checked_at = self._sound_state, state, checked_at
        self._show_sound_state()
        if state not in ("bad", "unknown"):
            self._steps_shown = False  # if it is still bad after a game or after plugging in again, show them again
        if state == "bad_now":
            self._after_alarm = True
            if before != state:
                self._sound_alarm("Steam is recording without sound. Close the game, wait for Sound OK, then start it again.")
        elif state == "bad" and not self._steps_shown and self._nothing_in_front():  # if not now, then in 5 seconds
            self._steps_shown = True
            self._sound_alarm("Your next recording will have no sound. Apex Clipper shows what to do.")
            self._show_sound_dialog()
        elif state in ("ok", "repaired") and self._after_alarm:
            self._after_alarm = False
            if self._nothing_in_front():
                self._update_steam_warning_banner()  # not green if Steam records game audio only
                self._show_sound_dialog()

    def _sound_alarm(self, message: str) -> None:
        threading.Thread(target=play_alarm, daemon=True).start()
        self._show_tray_message(message)

    def _on_warning(self, kind: str, message: str) -> None:
        if kind == "no_sound_now":
            kind = "no_sound"
            self.sound.report_silence()  # leads to the alarm if the sound output is the reason
        if kind == "no_sound":  # only the newest of these counts, but every loss stays in the list
            self._warnings = [w for w in self._warnings if w[0] != kind]
        self._warnings.append((kind, message))
        lines = [text for _, text in self._warnings]
        if len(lines) > 3:
            lines = [f"(+{len(lines) - 3} older)", *lines[-3:]]
        self.lbl_notice.setText("\n".join(lines))
        self.notice_bar.setVisible(True)
        self._show_tray_message(message)
