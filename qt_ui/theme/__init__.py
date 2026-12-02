# qt_ui/theme/__init__.py —— Win11 Fluent 双色主题、QSS、图标与自绘控件（兼容门面）

from __future__ import annotations

# QGuiApplication 通过共享 Qt 类对象兼容方法级 patch（如 QGuiApplication.instance）；QPainter 另走 _resolve_hook
from PySide6.QtGui import QGuiApplication, QPainter
from ui_prefs import detect_windows_dark_mode

from .apply import (
    _LAST_APPLIED_PALETTE_MODE,
    _ensure_app_font,
    apply_theme,
    find_qt_zh_translation_file,
    install_qt_zh_translator,
)
from .icons import (
    _VECTOR_ICON_CACHE,
    _clear_vector_icon_cache,
    _ensure_vector_icon_cache_cleanup,
    vector_icon,
    vector_svg_data_uri,
)
from .palette import (
    DARK_PALETTE,
    FONT_FAMILIES,
    FONT_FAMILY_QSS,
    FONT_POINT_SIZE,
    LIGHT_PALETTE,
    STYLE_METRICS,
    _ASSETS_DIR,
    _CURRENT_PALETTE,
    _parse_css_color,
    _resolve_assets_dir,
    _resolve_hook,
    _set_current_palette,
    apply_dwm_dark_titlebar,
    current_palette,
    detect_system_theme,
    get_current_palette,
    get_palette,
    make_selectable,
    parse_css_color,
    qt_key_event_token,
    qt_mods_prefix,
    qt_mouse_button_token,
    repolish,
    resolve_theme_mode,
    snap_pen_width,
    snap_px,
    snap_stroke_coord,
)
from .qss import (
    _get_qpalette,
    build_palette,
    build_qss,
    build_stylesheet,
)
from .widgets import (
    ThemeRevealOverlay,
    ToggleSwitch,
    _ToolTipPolishFilter,
    place_popup_near,
    style_combo_popup,
    style_popup_menu,
)

__all__ = [
    "FONT_FAMILIES", "FONT_FAMILY_QSS", "FONT_POINT_SIZE", "STYLE_METRICS",
    "LIGHT_PALETTE", "DARK_PALETTE",
    "current_palette", "get_current_palette", "detect_system_theme",
    "resolve_theme_mode", "get_palette", "apply_dwm_dark_titlebar",
    "repolish", "make_selectable", "snap_px", "snap_pen_width", "snap_stroke_coord",
    "vector_icon", "vector_svg_data_uri",
    "qt_mods_prefix", "qt_mouse_button_token", "qt_key_event_token",
    "parse_css_color", "place_popup_near", "style_popup_menu", "style_combo_popup",
    "ToggleSwitch", "ThemeRevealOverlay",
    "build_palette", "build_stylesheet", "build_qss", "apply_theme",
    "find_qt_zh_translation_file", "install_qt_zh_translator",
]
