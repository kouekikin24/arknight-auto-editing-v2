# qt_ui/theme/palette.py —— 调色板常量、字体/DPI 像素对齐、按键解析与 DWM 标题栏同步

from __future__ import annotations

from pathlib import Path
from typing import Any
import ctypes
import ctypes.wintypes
import math
import re
import sys

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication, QKeyEvent
from PySide6.QtWidgets import QLabel, QWidget

from ui_prefs import detect_windows_dark_mode


def _resolve_assets_dir() -> Path:
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "qt_ui" / "assets")
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / "qt_ui" / "assets")
        candidates.append(exe_dir / "_internal" / "qt_ui" / "assets")
    candidates.append(Path(__file__).resolve().parent.parent / "assets")
    for cand in candidates:
        if cand.is_dir():
            return cand
    return candidates[-1]


_ASSETS_DIR = _resolve_assets_dir()


FONT_FAMILIES: tuple[str, ...] = (
    "Microsoft YaHei UI",
    "Segoe UI",
    "sans-serif",
)


FONT_FAMILY_QSS = '"Microsoft YaHei UI", "Segoe UI", sans-serif'


FONT_POINT_SIZE = 9


STYLE_METRICS: dict[str, int] = {
    "control_min_height": 26,
    "radius_sm": 4,
    "radius_md": 6,
    "radius_lg": 10,
    "radius_popup": 8,
    "border_width": 1,
    "checkbox_size": 15,
    "splitter_width": 6,
    "scrollbar_width": 7,
    "tab_pad_v": 5,
    "tab_pad_h": 10,
    "tab_border_bottom": 2,
}


LIGHT_PALETTE: dict[str, str] = {
    "mode": "light",
    "bg": "#F5F5F7",
    "canvas_bg": "#F5F5F7",
    "surface": "#FFFFFF",
    "card_bg": "#FFFFFF",
    "raised_bg": "#FFFFFF",
    "card_border": "#E2E2E8",
    "raised_border": "#CFCFD9",
    "panel_bg": "#FFFFFF",
    "ctrl_bg": "#FFFFFF",
    "ctrl_hover": "#EFEFF5",
    "ctrl_press": "#E5E5EE",
    "ctrl_border": "#D2D2DC",
    "ctrl_border_b": "#D2D2DC",
    "ctrl_border_t": "#D2D2DC",
    "input_bg": "#FFFFFF",
    "hover_bg": "#EFEFF5",
    "subtle_bg": "#F7F7FA",
    "subtle_border": "#E2E2E8",
    "subtle_hover": "#EFEFF5",
    "subtle_pressed": "#E5E5EE",
    "sub_ctrl_bg": "#F7F7FA",
    "sub_ctrl_hover": "#EFEFF5",
    "tray_bg": "#EAEAEF",
    "pill_on_bg": "#FFFFFF",
    "pill_on_bd": "#CFCFD9",
    "row_hover": "rgba(20, 20, 28, 8)",
    "btn_bg": "#FFFFFF",
    "btn_hover_bg": "#EFEFF5",
    "btn_pressed_bg": "#E5E5EE",
    "border": "#E2E2E8",
    "border_strong": "#D2D2DC",
    "fg": "#141418",
    "text": "#141418",
    "muted_fg": "#666670",
    "dim_fg": "#92929E",
    "disabled_bg": "#F0F0F4",
    "disabled_fg": "#A8A8B4",
    "disabled_border": "#E6E6EC",
    "divider": "#EAEAF0",
    "splitter_line": "#DCDCE3",
    "accent": "#2F6FE4",
    "accent_hover": "#2460D0",
    "accent_pressed": "#1D52B8",
    "accent_fg": "#FFFFFF",
    "accent_text": "#1D56C2",
    "chk_bg": "#FFFFFF",
    "chk_bd": "#D2D2DC",
    "chk_checked_bg": "#2F6FE4",
    "accent_soft_bg": "rgba(47, 111, 228, 26)",
    "accent_soft_hover": "rgba(47, 111, 228, 46)",
    "accent_soft_pressed": "rgba(47, 111, 228, 66)",
    "accent_soft_border": "rgba(47, 111, 228, 87)",
    "accent_soft_fg": "#1D56C2",
    "slate_bg": "rgba(20, 20, 28, 17)",
    "slate_fg": "#4B4B56",
    "danger": "#C42B1C",
    "danger_hover": "#B02518",
    "danger_pressed": "#961E13",
    "danger_fg": "#FFFFFF",
    "danger_text": "#C42B1C",
    "danger_soft_bg": "rgba(196, 43, 28, 26)",
    "danger_soft_border": "rgba(196, 43, 28, 87)",
    "danger_chip_bg": "rgba(196, 43, 28, 26)",
    "danger_hover_soft": "rgba(196, 43, 28, 36)",
    "stage_bg": "#101218",
    "stage_border": "#E2E2E8",
    "tl_bg": "#15151A",
    "tl_bar_bg": "#FAFAFC",
    "tl_bar_fg": "#92929E",
    "status_bg": "#FFFFFF",
    "status_border": "#E2E2E8",
    "info_fg": "#00CED1",
    "nav_bg": "transparent",
    "nav_sel_bg": "transparent",
    "empty_bg": "rgba(255, 255, 255, 12)",
    "empty_bd": "rgba(255, 255, 255, 51)",
    "empty_fg": "#EAECEF",
    "empty_sub": "#939CA6",
    "select_bg": "#2F6FE4",
    "select_fg": "#FFFFFF",
    "tooltip_bg": "#FFFFFF",
    "tooltip_fg": "#141418",
    "tooltip_border": "#CFCFD9",
    "scrollbar_bg": "transparent",
    "scrollbar_handle": "#C5C5CE",
    "scrollbar_hover": "#A8A8B4",
    "tab_bg": "transparent",
    "tab_selected_bg": "transparent",
    "progress_bg": "#EAEAEF",
    "splitter_bg": "transparent",
    "video_bg": "#101218",
    "empty_card_bg": "#1C1E23",
    "empty_card_border": "#484C54",
    "empty_card_fg": "#EAECEF",
    "empty_card_muted": "#939CA6",
    "timeline_bg": "#15151A",
    "timeline_bar_bg": "#FAFAFC",
    "timeline_bar_fg": "#92929E",
    "wheel_step_border": "#0284C7",
    "wheel_step_bg": "rgba(2, 132, 199, 31)",
    "wheel_step_fg": "#0284C7",
    "wheel_pause_border": "#059669",
    "wheel_pause_bg": "rgba(5, 150, 105, 28)",
    "wheel_pause_fg": "#059669",
    "wheel_zoom_border": "#D97706",
    "wheel_zoom_bg": "rgba(217, 119, 6, 33)",
    "wheel_zoom_fg": "#D97706",
    "radius_card": "10px",
    "radius_ctrl": "6px",
    "icon_check": (_ASSETS_DIR / "check_light.svg").as_posix(),
    "icon_arrow_down": (_ASSETS_DIR / "arrow_down_light.svg").as_posix(),
    "icon_arrow_up": (_ASSETS_DIR / "arrow_up_light.svg").as_posix(),
    "icon_arrow_down_disabled": (_ASSETS_DIR / "arrow_down_light_disabled.svg").as_posix(),
    "icon_arrow_up_disabled": (_ASSETS_DIR / "arrow_up_light_disabled.svg").as_posix(),
}


DARK_PALETTE: dict[str, str] = {
    "mode": "dark",
    "bg": "#141416",
    "canvas_bg": "#141416",
    "surface": "#1E1E22",
    "card_bg": "#1E1E22",
    "raised_bg": "#26262C",
    "card_border": "rgba(255, 255, 255, 22)",
    "raised_border": "rgba(255, 255, 255, 38)",
    "panel_bg": "#1E1E22",
    "ctrl_bg": "#27272D",
    "ctrl_hover": "#32323A",
    "ctrl_press": "#222228",
    "ctrl_border": "rgba(255, 255, 255, 29)",
    "ctrl_border_b": "rgba(255, 255, 255, 29)",
    "ctrl_border_t": "rgba(255, 255, 255, 29)",
    "input_bg": "#27272D",
    "hover_bg": "#32323A",
    "subtle_bg": "#27272D",
    "subtle_border": "rgba(255, 255, 255, 22)",
    "subtle_hover": "#32323A",
    "subtle_pressed": "#222228",
    "sub_ctrl_bg": "rgba(255, 255, 255, 8)",
    "sub_ctrl_hover": "rgba(255, 255, 255, 16)",
    "tray_bg": "#151519",
    "pill_on_bg": "#2D2D36",
    "pill_on_bd": "rgba(255, 255, 255, 38)",
    "row_hover": "rgba(255, 255, 255, 9)",
    "btn_bg": "#27272D",
    "btn_hover_bg": "#32323A",
    "btn_pressed_bg": "#222228",
    "border": "rgba(255, 255, 255, 22)",
    "border_strong": "rgba(255, 255, 255, 29)",
    "fg": "#FFFFFF",
    "text": "#FFFFFF",
    "muted_fg": "#A4A4AE",
    "dim_fg": "#6C6C78",
    "disabled_bg": "#1B1B1F",
    "disabled_fg": "#585864",
    "disabled_border": "rgba(255, 255, 255, 16)",
    "divider": "rgba(255, 255, 255, 18)",
    "splitter_line": "rgba(255, 255, 255, 22)",
    "accent": "#3676EC",
    "accent_hover": "#4985F2",
    "accent_pressed": "#2864D4",
    "accent_fg": "#FFFFFF",
    "accent_text": "#7EB0FF",
    "chk_bg": "#27272D",
    "chk_bd": "rgba(255, 255, 255, 56)",
    "chk_checked_bg": "#3676EC",
    "accent_soft_bg": "rgba(76, 141, 255, 38)",
    "accent_soft_hover": "rgba(76, 141, 255, 58)",
    "accent_soft_pressed": "rgba(76, 141, 255, 82)",
    "accent_soft_border": "rgba(76, 141, 255, 102)",
    "accent_soft_fg": "#93BCFF",
    "slate_bg": "rgba(255, 255, 255, 19)",
    "slate_fg": "#C8C8D2",
    "danger": "#E05248",
    "danger_hover": "#F0645A",
    "danger_pressed": "#C74036",
    "danger_fg": "#FFFFFF",
    "danger_text": "#F47A72",
    "danger_soft_bg": "rgba(229, 83, 75, 41)",
    "danger_soft_border": "rgba(229, 83, 75, 107)",
    "danger_chip_bg": "rgba(229, 83, 75, 41)",
    "danger_hover_soft": "rgba(229, 83, 75, 54)",
    "stage_bg": "#0A0A0C",
    "stage_border": "rgba(255, 255, 255, 22)",
    "tl_bg": "#121216",
    "tl_bar_bg": "#1B1B1F",
    "tl_bar_fg": "#6C6C78",
    "status_bg": "#1A1A1E",
    "status_border": "rgba(255, 255, 255, 22)",
    "info_fg": "#00CED1",
    "nav_bg": "transparent",
    "nav_sel_bg": "transparent",
    "empty_bg": "rgba(255, 255, 255, 10)",
    "empty_bd": "rgba(255, 255, 255, 41)",
    "empty_fg": "#EAECEF",
    "empty_sub": "#8E96A0",
    "select_bg": "#3676EC",
    "select_fg": "#FFFFFF",
    "tooltip_bg": "#26262C",
    "tooltip_fg": "#FFFFFF",
    "tooltip_border": "#3A3A44",
    "scrollbar_bg": "transparent",
    "scrollbar_handle": "#4B4B54",
    "scrollbar_hover": "#686874",
    "tab_bg": "transparent",
    "tab_selected_bg": "transparent",
    "progress_bg": "#151519",
    "splitter_bg": "transparent",
    "video_bg": "#0A0A0C",
    "empty_card_bg": "#18191D",
    "empty_card_border": "#40434A",
    "empty_card_fg": "#EAECEF",
    "empty_card_muted": "#8E96A0",
    "timeline_bg": "#121216",
    "timeline_bar_bg": "#1B1B1F",
    "timeline_bar_fg": "#6C6C78",
    "wheel_step_border": "#38BDF8",
    "wheel_step_bg": "rgba(56, 189, 248, 38)",
    "wheel_step_fg": "#38BDF8",
    "wheel_pause_border": "#34D399",
    "wheel_pause_bg": "rgba(52, 211, 153, 36)",
    "wheel_pause_fg": "#34D399",
    "wheel_zoom_border": "#F5B041",
    "wheel_zoom_bg": "rgba(245, 176, 65, 41)",
    "wheel_zoom_fg": "#F5B041",
    "radius_card": "10px",
    "radius_ctrl": "6px",
    "icon_check": (_ASSETS_DIR / "check_dark.svg").as_posix(),
    "icon_arrow_down": (_ASSETS_DIR / "arrow_down_dark.svg").as_posix(),
    "icon_arrow_up": (_ASSETS_DIR / "arrow_up_dark.svg").as_posix(),
    "icon_arrow_down_disabled": (_ASSETS_DIR / "arrow_down_dark_disabled.svg").as_posix(),
    "icon_arrow_up_disabled": (_ASSETS_DIR / "arrow_up_dark_disabled.svg").as_posix(),
}


_CURRENT_PALETTE: dict[str, str] = dict(DARK_PALETTE)


def current_palette() -> dict[str, str]:
    """返回最近一次 build_stylesheet/apply_theme 同步的调色板副本。"""
    return dict(_CURRENT_PALETTE)


def get_current_palette() -> dict[str, str]:
    """current_palette() 的别名。"""
    return dict(_CURRENT_PALETTE)


def detect_system_theme() -> str:
    """只读探测 Windows 系统浅/深色主题，返回 'dark' 或 'light'。"""
    return "dark" if _resolve_hook("detect_windows_dark_mode", detect_windows_dark_mode, _ORIG_DETECT_WINDOWS_DARK_MODE)() else "light"


def resolve_theme_mode(mode_code: str | None) -> str:
    """将 'system' / 'dark' / 'light' 解析为 'dark' 或 'light'。"""
    norm = (mode_code or "system").strip().lower()
    if norm == "dark":
        return "dark"
    if norm == "light":
        return "light"
    return _resolve_hook("detect_system_theme", detect_system_theme, _ORIG_DETECT_SYSTEM_THEME)()


def get_palette(mode_code: str | None = "system") -> dict[str, str]:
    """返回解析后主题对应的调色板副本。"""
    resolved = _resolve_hook("resolve_theme_mode", resolve_theme_mode, _ORIG_RESOLVE_THEME_MODE)(mode_code)
    return dict(DARK_PALETTE if resolved == "dark" else LIGHT_PALETTE)


def apply_dwm_dark_titlebar(window: QWidget | None, dark: bool) -> bool:
    """同步 Windows 10/11 原生标题栏暗/浅色；非 Win32 或无有效句柄时安全跳过。"""
    if sys.platform != "win32" or window is None:
        return False
    platform_name = QGuiApplication.platformName().strip().lower()
    if platform_name in {"offscreen", "minimal"}:
        return False
    try:
        if not window.isWindow():
            top = window.window()
            if top is None:
                return False
            window = top
        wid = int(window.winId())
        if wid <= 0:
            return False
        dwmapi = ctypes.windll.dwmapi
        dwmapi.DwmSetWindowAttribute.argtypes = [
            ctypes.wintypes.HWND,
            ctypes.wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.wintypes.DWORD,
        ]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
        val = ctypes.c_int(1 if dark else 0)
        for attr in (20, 19):
            hr = dwmapi.DwmSetWindowAttribute(
                ctypes.wintypes.HWND(wid), attr, ctypes.byref(val), ctypes.sizeof(val)
            )
            if hr == 0:
                return True
        return False
    except (OSError, RuntimeError, AttributeError, ValueError, TypeError):
        return False


def repolish(widget: QWidget | None) -> None:
    """刷新单个控件（及其动态属性如 role）对应的 QSS 样式。"""
    if widget is None:
        return
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)
    widget.update()


def make_selectable(label: QLabel | None) -> QLabel | None:
    """为 QLabel 启用鼠标划选与链接点击交互。"""
    if label is None:
        return None
    label.setTextInteractionFlags(
        Qt.TextInteractionFlag.TextSelectableByMouse
        | Qt.TextInteractionFlag.LinksAccessibleByMouse
    )
    return label


def _norm_dpr(dpr: float | None = None) -> float:
    if dpr is None:
        return 1.0
    try:
        d = float(dpr)
    except (TypeError, ValueError):
        return 1.0
    return max(1.0, d) if math.isfinite(d) else 1.0


def snap_px(val: float, dpr: float = 1.0) -> float:
    """将逻辑像素坐标对齐到最近的物理像素边界。"""
    d = _norm_dpr(dpr)
    return round(float(val) * d) / d


def snap_pen_width(width: float, dpr: float = 1.0, min_phys: int = 1) -> float:
    """将逻辑描边宽度对齐到整数物理像素（至少 min_phys 个物理像素）。"""
    d = _norm_dpr(dpr)
    mp = max(1, int(min_phys))
    phys = max(mp, int(round(float(width) * d)))
    return phys / d


def snap_stroke_coord(val: float, pen_width: float, dpr: float = 1.0) -> float:
    """按物理线宽奇偶性对齐描边中心坐标（奇数物理线宽落在 +0.5/dpr，偶数落在整物理像素）。"""
    d = _norm_dpr(dpr)
    phys_w = max(1, int(round(float(pen_width) * d)))
    if phys_w & 1:
        return (math.floor(float(val) * d) + 0.5) / d
    return round(float(val) * d) / d


_EXTRA_MOUSE_BUTTONS: tuple[tuple[Any, str], ...] = tuple(
    (getattr(Qt.MouseButton, f"ExtraButton{n}"), f"Mouse:X{n}")
    for n in range(3, 25)
    if hasattr(Qt.MouseButton, f"ExtraButton{n}")
)


_QT_MODIFIER_KEYS = frozenset({
    int(Qt.Key.Key_Control),
    int(Qt.Key.Key_Shift),
    int(Qt.Key.Key_Alt),
    int(Qt.Key.Key_Meta),
    int(Qt.Key.Key_AltGr),
})


_QT_KEY_MAP: dict[int, str] = {
    int(Qt.Key.Key_Left): "Left",
    int(Qt.Key.Key_Right): "Right",
    int(Qt.Key.Key_Up): "Up",
    int(Qt.Key.Key_Down): "Down",
    int(Qt.Key.Key_Space): "Space",
    int(Qt.Key.Key_Return): "Return",
    int(Qt.Key.Key_Enter): "Return",
    int(Qt.Key.Key_Escape): "Escape",
    int(Qt.Key.Key_Delete): "Delete",
    int(Qt.Key.Key_Backspace): "Backspace",
    int(Qt.Key.Key_Tab): "Tab",
    int(Qt.Key.Key_Insert): "Insert",
    int(Qt.Key.Key_Home): "Home",
    int(Qt.Key.Key_End): "End",
    int(Qt.Key.Key_PageUp): "PgUp",
    int(Qt.Key.Key_PageDown): "PgDown",
}
for _fn in range(1, 25):
    _k = getattr(Qt.Key, f"Key_F{_fn}", None)
    if _k is not None:
        _QT_KEY_MAP[int(_k)] = f"F{_fn}"


_QT_NUMPAD_OP_MAP: dict[int, str] = {
    int(Qt.Key.Key_Plus): "Numpad+",
    int(Qt.Key.Key_Minus): "Numpad-",
    int(Qt.Key.Key_Asterisk): "Numpad*",
    int(Qt.Key.Key_Slash): "Numpad/",
    int(Qt.Key.Key_Period): "Numpad.",
    int(Qt.Key.Key_Comma): "Numpad.",
    int(Qt.Key.Key_Enter): "NumpadEnter",
    int(Qt.Key.Key_Return): "NumpadEnter",
}


def qt_mods_prefix(mods: Qt.KeyboardModifier) -> str:
    """将 Qt 修饰键掩码转为规范前缀（`Ctrl+Shift+Alt+Meta+`）。"""
    parts: list[str] = []
    if mods & Qt.KeyboardModifier.ControlModifier:
        parts.append("Ctrl")
    if mods & Qt.KeyboardModifier.ShiftModifier:
        parts.append("Shift")
    if mods & Qt.KeyboardModifier.AltModifier:
        parts.append("Alt")
    if mods & Qt.KeyboardModifier.MetaModifier:
        parts.append("Meta")
    return "".join(f"{m}+" for m in parts)


def qt_mouse_button_token(btn: Qt.MouseButton) -> str | None:
    """将 Qt.MouseButton 转为鼠标 Token（支持 Left/Middle/Right/Back/Forward/ExtraButton3..24）。"""
    if btn == Qt.MouseButton.LeftButton:
        return "Mouse:Left"
    if btn == Qt.MouseButton.MiddleButton:
        return "Mouse:Middle"
    if btn == Qt.MouseButton.RightButton:
        return "Mouse:Right"
    if btn == Qt.MouseButton.BackButton:
        return "Mouse:X1"
    if btn == Qt.MouseButton.ForwardButton:
        return "Mouse:X2"
    for extra_btn, tok in _EXTRA_MOUSE_BUTTONS:
        if btn == extra_btn:
            return tok
    return None


def qt_key_event_token(ev: QKeyEvent, include_mods: bool = True) -> str:
    """将 QKeyEvent 转为快捷键 Token（区分 KeypadModifier 识别小键盘键）。"""
    key = int(ev.key())
    if key in _QT_MODIFIER_KEYS or key == 0 or key == int(Qt.Key.Key_unknown):
        return ""
    mods = ev.modifiers()
    base = ""
    if mods & Qt.KeyboardModifier.KeypadModifier:
        if int(Qt.Key.Key_0) <= key <= int(Qt.Key.Key_9):
            base = f"Numpad{key - int(Qt.Key.Key_0)}"
        elif key in _QT_NUMPAD_OP_MAP:
            base = _QT_NUMPAD_OP_MAP[key]
    if not base:
        if key == int(Qt.Key.Key_Backtab):
            base = "Tab"
            mods = mods | Qt.KeyboardModifier.ShiftModifier
        elif key in _QT_KEY_MAP:
            base = _QT_KEY_MAP[key]
        elif int(Qt.Key.Key_A) <= key <= int(Qt.Key.Key_Z):
            base = chr(key)
        elif int(Qt.Key.Key_0) <= key <= int(Qt.Key.Key_9):
            base = chr(key)
        elif 0x21 <= key <= 0x7E:
            base = chr(key)
    if not base:
        return ""
    return f"{qt_mods_prefix(mods)}{base}" if include_mods else base


_CSS_RGBA_RE = re.compile(
    r"^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*([0-9.]+))?\s*\)$",
    re.IGNORECASE,
)


def parse_css_color(value: str | None, fallback: QColor) -> QColor:
    if not value:
        return QColor(fallback)
    text = str(value).strip()
    m = _CSS_RGBA_RE.match(text)
    if m:
        r, g, b = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if m.group(4) is None:
            return QColor(r, g, b)
        raw_a = float(m.group(4))
        a = int(round(raw_a * 255)) if raw_a <= 1.0 and "." in m.group(4) else int(round(raw_a))
        return QColor(r, g, b, max(0, min(255, a)))
    col = QColor(text)
    return col if col.isValid() else QColor(fallback)


_parse_css_color = parse_css_color


def _set_current_palette(pal: dict[str, str]) -> None:
    """就地同步当前调色板，保证门面与子模块共享同一字典对象且自别名与异常安全。"""
    if pal is _CURRENT_PALETTE:
        return
    snap = dict(pal)
    _CURRENT_PALETTE.clear()
    _CURRENT_PALETTE.update(snap)


def _resolve_hook(name: str, local_obj: Any, orig_obj: Any, owner_mod: str | None = None) -> Any:
    """优先子模块本地 patch，其次定义模块，再次 qt_ui.theme 门面 patch。"""
    if local_obj is not orig_obj:
        return local_obj
    if owner_mod:
        owner = sys.modules.get(owner_mod)
        if owner is not None:
            owner_obj = getattr(owner, name, orig_obj)
            if owner_obj is not orig_obj:
                return owner_obj
    pkg = sys.modules.get("qt_ui.theme")
    if pkg is not None:
        pkg_obj = getattr(pkg, name, orig_obj)
        if pkg_obj is not orig_obj:
            return pkg_obj
    return orig_obj


_ORIG_DETECT_SYSTEM_THEME = detect_system_theme
_ORIG_DETECT_WINDOWS_DARK_MODE = detect_windows_dark_mode
_ORIG_RESOLVE_THEME_MODE = resolve_theme_mode
