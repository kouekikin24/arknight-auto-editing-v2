# qt_ui/main_window/helpers.py —— 主窗口通用常量、控件工厂与三层打桩解析

from __future__ import annotations

import re
import sys
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QFrame, QLabel, QWidget

import ui_commands
import qt_ui.theme as _qt_theme
from qt_ui.theme import make_selectable


_THEME_LABEL_TO_CODE: dict[str, str] = {
    "跟随 Windows 系统": "system",
    "深色": "dark",
    "浅色": "light",
}


_LEGEND_ITEMS: tuple[tuple[str, str], ...] = (
    ("#64C832", "保留操作"),
    ("#443300", "自动删"),
    ("#B43232", "手动删"),
    ("#1E90FF", "1x"),
    ("#9370DB", "2x"),
    ("#3CB371", "0.2x"),
    ("#00E6C8", "青条手柄"),
)


_PREVIEW_SPEEDS: tuple[str, ...] = ("0.1x", "0.25x", "0.5x", "1x", "2x", "4x")


_GEOMETRY_RE = re.compile(r"^\s*(\d+)x(\d+)(?:((?:\+-?|-)\d+)((?:\+-?|-)\d+))?\s*$")


_REPEATABLE_CMDS = frozenset({"step_prev", "step_next"})


_OS_REPEAT_ALLOWED = frozenset({"timeline_zoom_in", "timeline_zoom_out"})


_WRITE_CMD_IDS = frozenset(
    spec.id for spec in ui_commands.DEFAULT_COMMANDS if spec.kind in ("write", "destructive")
)


_MODIFIER_KEYS = frozenset({
    Qt.Key.Key_Control,
    Qt.Key.Key_Shift,
    Qt.Key.Key_Alt,
    Qt.Key.Key_Meta,
})


_SOLO_MOD_KEY_MAP: dict[int, tuple[str, Qt.KeyboardModifier]] = {
    int(Qt.Key.Key_Control): ("Ctrl", Qt.KeyboardModifier.ControlModifier),
    int(Qt.Key.Key_Shift): ("Shift", Qt.KeyboardModifier.ShiftModifier),
    int(Qt.Key.Key_Alt): ("Alt", Qt.KeyboardModifier.AltModifier),
    int(Qt.Key.Key_Meta): ("Meta", Qt.KeyboardModifier.MetaModifier),
}


def _home_wheel_mode(avail: list[str]) -> str:
    if "zoom" in avail:
        return "zoom"
    return avail[0] if avail else "none"


def _resolve_wheel_mode(saved_mode: Any, avail: list[str]) -> str:
    if not avail:
        return "none"
    if isinstance(saved_mode, str) and saved_mode in avail:
        return saved_mode
    return _resolve_hook("_home_wheel_mode", _home_wheel_mode)(avail)


def _main_helpers():
    import main as app_main

    return app_main


def _mk_label(
    text: str = "",
    *,
    muted: bool = False,
    role: str | None = None,
    wrap: bool = False,
    monospace: bool = False,
) -> QLabel:
    lbl = QLabel(text)
    make_selectable(lbl)
    if muted:
        lbl.setProperty("muted", "true")
    if role:
        lbl.setProperty("role", role)
    if wrap:
        lbl.setWordWrap(True)
    if monospace:
        font = QFont("Cascadia Mono", 9)
        font.setFamilies(["Cascadia Mono", "Consolas", "Microsoft YaHei UI", "monospace"])
        lbl.setFont(font)
    return lbl


def _mk_hline(parent: QWidget | None = None) -> QFrame:
    sep = QFrame(parent)
    sep.setProperty("hline", True)
    sep.setFrameShape(QFrame.Shape.HLine)
    sep.setFixedHeight(1)
    return sep


def _mk_vline(parent: QWidget | None = None) -> QFrame:
    sep = QFrame(parent)
    sep.setProperty("vline", True)
    sep.setFrameShape(QFrame.Shape.VLine)
    sep.setFixedHeight(16)
    return sep


_ORIG_HOOKS: dict[str, Any] = {
    "apply_theme": _qt_theme.apply_theme,
    "place_popup_near": _qt_theme.place_popup_near,
    "qt_key_event_token": _qt_theme.qt_key_event_token,
    "qt_mods_prefix": _qt_theme.qt_mods_prefix,
    "qt_mouse_button_token": _qt_theme.qt_mouse_button_token,
    "resolve_theme_mode": _qt_theme.resolve_theme_mode,
    "style_combo_popup": _qt_theme.style_combo_popup,
    "vector_icon": _qt_theme.vector_icon,
    "ThemeRevealOverlay": _qt_theme.ThemeRevealOverlay,
    "normalize_shortcut": ui_commands.normalize_shortcut,
    "_home_wheel_mode": _home_wheel_mode,
    "_resolve_wheel_mode": _resolve_wheel_mode,
    "_main_helpers": _main_helpers,
}


def _resolve_hook(
    name: str,
    local_obj: Any,
    owner_mod: str | None = None,
) -> Any:
    """优先调用子模块本地 patch，其次定义子模块，再次 qt_ui.main_window 门面 patch。"""
    orig_obj = _ORIG_HOOKS[name]
    if local_obj is not orig_obj:
        return local_obj
    if owner_mod:
        owner = sys.modules.get(owner_mod)
        if owner is not None:
            owner_obj = getattr(owner, name, orig_obj)
            if owner_obj is not orig_obj:
                return owner_obj
    pkg = sys.modules.get("qt_ui.main_window")
    if pkg is not None:
        pkg_obj = getattr(pkg, name, orig_obj)
        if pkg_obj is not orig_obj:
            return pkg_obj
    return orig_obj
