# qt_ui/settings_panel/__init__.py —— PySide6 设置面板子包兼容门面
#
# 注：QDialog / QFileDialog / QMessageBox 为共享 Qt 类，支持方法级 patch.object(QDialog, ...)。

from __future__ import annotations

from PySide6.QtWidgets import QDialog, QFileDialog, QMessageBox

import app_core
import gpu_caps
import matcher
import pipeline
from qt_ui.theme import (
    DARK_PALETTE,
    ToggleSwitch,
    _parse_css_color,
    apply_dwm_dark_titlebar,
    current_palette,
    make_selectable,
    place_popup_near,
    qt_key_event_token,
    qt_mods_prefix,
    qt_mouse_button_token,
    repolish,
    snap_pen_width,
    snap_px,
    snap_stroke_coord,
    style_combo_popup,
    style_popup_menu,
    vector_icon,
    vector_svg_data_uri,
)
import ui_commands
import ui_prefs

from .controls import (
    _FlowLayout,
    SegmentedTabWidget,
    _SOLO_MOD_KEY_MAP,
    ShortcutCaptureWidget,
    _WheelDirHalf,
    _WheelDirMid,
    _WheelDirBar,
    _RichComboDelegate,
    _RightAlignedComboBox,
)
from .helpers import (
    _MANUAL_EDIT_SOURCES,
    _PAUSE_CYCLE_ORDER,
    _PAUSE_CYCLE_LABELS,
    _BITRATE_MODE_ITEMS,
    _ZOOM_ANCHOR_ITEMS,
    _mk_label,
    _mk_sec_header,
    _mk_card,
    _mk_hline,
    _mk_spin_82,
    _mk_spin_92,
    _mk_toggle_row,
    _mk_form_row,
    _compact_combo,
    _clamp_int,
    _clamp_flt,
    _default_cpu_threads,
    _default_export_workers,
    _format_ffmpeg_caps,
)
from .panel import QtSettingsPanel

__all__ = [
    "_MANUAL_EDIT_SOURCES",
    "_PAUSE_CYCLE_ORDER",
    "_PAUSE_CYCLE_LABELS",
    "_BITRATE_MODE_ITEMS",
    "_ZOOM_ANCHOR_ITEMS",
    "_mk_label",
    "_mk_sec_header",
    "_mk_card",
    "_mk_hline",
    "_mk_spin_82",
    "_mk_spin_92",
    "_mk_toggle_row",
    "_mk_form_row",
    "_compact_combo",
    "_clamp_int",
    "_clamp_flt",
    "_default_cpu_threads",
    "_default_export_workers",
    "_format_ffmpeg_caps",
    "_FlowLayout",
    "SegmentedTabWidget",
    "_SOLO_MOD_KEY_MAP",
    "ShortcutCaptureWidget",
    "_WheelDirHalf",
    "_WheelDirMid",
    "_WheelDirBar",
    "_RichComboDelegate",
    "_RightAlignedComboBox",
    "QtSettingsPanel",
]
