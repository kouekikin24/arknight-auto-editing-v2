# qt_ui/__init__.py —— PySide6 Win11 Fluent UI 组件包导出

from __future__ import annotations

from qt_ui.main_window import MainWindow, run_qt_app
from qt_ui.settings_panel import QtSettingsPanel
from qt_ui.theme import (
    DARK_PALETTE,
    LIGHT_PALETTE,
    STYLE_METRICS,
    apply_dwm_dark_titlebar,
    apply_theme,
    build_stylesheet,
    detect_system_theme,
    get_palette,
    make_selectable,
    repolish,
    resolve_theme_mode,
)
from qt_ui.timeline import QtTimelineWidget, TimelineCanvas
from qt_ui.video_canvas import VideoCanvas

__all__ = [
    "DARK_PALETTE",
    "LIGHT_PALETTE",
    "MainWindow",
    "QtSettingsPanel",
    "QtTimelineWidget",
    "STYLE_METRICS",
    "TimelineCanvas",
    "VideoCanvas",
    "apply_dwm_dark_titlebar",
    "apply_theme",
    "build_stylesheet",
    "detect_system_theme",
    "get_palette",
    "make_selectable",
    "repolish",
    "resolve_theme_mode",
    "run_qt_app",
]
