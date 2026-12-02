# qt_ui/main_window/__init__.py —— PySide6 Win11 Fluent 主窗口子包兼容门面
#
# 注：QApplication / QColorDialog / QFileDialog / QGuiApplication / QMessageBox
# 为共享 Qt 类，支持方法级 patch.object(...)。

from __future__ import annotations

from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication, QColorDialog, QFileDialog, QMessageBox

import app_core
from editor_session import EditorSession, SessionCallbacks, fmt_time
from qt_ui.settings_panel import QtSettingsPanel, ShortcutCaptureWidget
from qt_ui.theme import (
    DARK_PALETTE,
    STYLE_METRICS,
    ThemeRevealOverlay,
    apply_theme,
    make_selectable,
    parse_css_color,
    place_popup_near,
    qt_key_event_token,
    qt_mods_prefix,
    qt_mouse_button_token,
    repolish,
    resolve_theme_mode,
    snap_pen_width,
    snap_stroke_coord,
    style_combo_popup,
    vector_icon,
)
from qt_ui.timeline import QtTimelineWidget
from qt_ui.video_canvas import VIDEO_EXTENSIONS, VideoCanvas
import ui_commands
from ui_commands import CommandRegistry, normalize_shortcut
import ui_prefs

from .bridge import _SessionBridge
from .helpers import (
    _GEOMETRY_RE,
    _LEGEND_ITEMS,
    _MODIFIER_KEYS,
    _OS_REPEAT_ALLOWED,
    _PREVIEW_SPEEDS,
    _REPEATABLE_CMDS,
    _SOLO_MOD_KEY_MAP,
    _THEME_LABEL_TO_CODE,
    _WRITE_CMD_IDS,
    _home_wheel_mode,
    _main_helpers,
    _mk_hline,
    _mk_label,
    _mk_vline,
    _resolve_wheel_mode,
)
from .osd_popup import (
    _ColorSwatchButton,
    _OSD_BACKDROP_ITEMS,
    _OSD_FORMAT_ITEMS,
    _OSD_HEX_COLOR_RE,
    _OSD_POSITION_ITEMS,
    _OSD_STROKE_COLOR_ITEMS,
    _OSD_SWATCH_COLORS,
    _OSD_WEIGHT_ITEMS,
    OsdStylePopup,
)
from .widgets import _CompactSpeedComboBox, _TransportFlowLayout
from .window import MainWindow, run_qt_app

__all__ = [
    "_THEME_LABEL_TO_CODE",
    "_LEGEND_ITEMS",
    "_PREVIEW_SPEEDS",
    "_GEOMETRY_RE",
    "_REPEATABLE_CMDS",
    "_OS_REPEAT_ALLOWED",
    "_WRITE_CMD_IDS",
    "_MODIFIER_KEYS",
    "_SOLO_MOD_KEY_MAP",
    "_OSD_POSITION_ITEMS",
    "_OSD_SWATCH_COLORS",
    "_OSD_HEX_COLOR_RE",
    "_OSD_BACKDROP_ITEMS",
    "_OSD_STROKE_COLOR_ITEMS",
    "_OSD_FORMAT_ITEMS",
    "_OSD_WEIGHT_ITEMS",
    "_home_wheel_mode",
    "_resolve_wheel_mode",
    "_main_helpers",
    "_mk_label",
    "_mk_hline",
    "_mk_vline",
    "_SessionBridge",
    "_TransportFlowLayout",
    "_CompactSpeedComboBox",
    "_ColorSwatchButton",
    "OsdStylePopup",
    "MainWindow",
    "run_qt_app",
]
