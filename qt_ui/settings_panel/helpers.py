# qt_ui/settings_panel/helpers.py —— 设置面板常量、控件工厂、数值夹紧与三层打桩解析

from __future__ import annotations

import math
import os
import re
import sys
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

import qt_ui.theme as _qt_theme
from qt_ui.theme import ToggleSwitch, make_selectable, style_combo_popup


_MANUAL_EDIT_SOURCES = frozenset({"user_click", "user_drag"})


_PAUSE_CYCLE_ORDER = ("keep", "auto", "all")


_PAUSE_CYCLE_LABELS = {"keep": "保留", "auto": "按设置裁剪", "all": "全部裁剪"}


_BITRATE_MODE_ITEMS: tuple[tuple[str, str], ...] = (
    ("质量优先 (CQ/CRF 0-10)", "quality"),
    ("原片比特率 (自动探测)", "source"),
    ("自定义比特率 (Mbps)", "custom"),
)


_ZOOM_ANCHOR_ITEMS: tuple[tuple[str, str, str], ...] = (
    ("跟随鼠标", "mouse", "锚定鼠标所在时间点"),
    ("红条原地", "playhead_pin", "视野内锁定红条原位"),
    ("红条居中", "playhead_center", "每次以红条居中对齐"),
)


def _mk_label(
    text: str = "",
    *,
    muted: bool = False,
    dim: bool = False,
    role: str | None = None,
    wrap: bool = False,
    align: Qt.AlignmentFlag | None = None,
    monospace: bool = False,
    bold: bool = False,
    rich: bool = False,
) -> QLabel:
    lbl = QLabel(text)
    make_selectable(lbl)
    if rich:
        lbl.setTextFormat(Qt.TextFormat.RichText)
    if muted:
        lbl.setProperty("muted", "true")
    if dim:
        lbl.setProperty("dim", "true")
    if role:
        lbl.setProperty("role", role)
    if wrap:
        lbl.setWordWrap(True)
        lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        lbl.setMinimumWidth(0)
    if align is not None:
        lbl.setAlignment(align)
    if monospace:
        font = QFont("Cascadia Mono", 9)
        font.setFamilies(["Cascadia Mono", "Consolas", "Microsoft YaHei UI", "monospace"])
        lbl.setFont(font)
    if bold:
        f = lbl.font()
        f.setWeight(QFont.Weight.Bold)
        lbl.setFont(f)
    return lbl


def _mk_sec_header(
    text: str,
    parent: QWidget | None = None,
    *,
    first: bool = False,
    wrap: bool = True,
) -> QLabel:
    lbl = QLabel(text, parent)
    make_selectable(lbl)
    lbl.setProperty("secHeader", "true")
    if first:
        lbl.setProperty("first", "true")
    if wrap:
        lbl.setWordWrap(True)
        lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        lbl.setMinimumWidth(0)
    else:
        lbl.setWordWrap(False)
        lbl.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
    return lbl


def _mk_card(parent: QWidget | None = None, margins: tuple[int, int, int, int] = (6, 6, 6, 6)) -> tuple[QFrame, QVBoxLayout]:
    card = QFrame(parent)
    card.setProperty("card", True)
    lay = QVBoxLayout(card)
    lay.setContentsMargins(*margins)
    lay.setSpacing(4)
    return card, lay


def _mk_hline() -> QFrame:
    sep = QFrame()
    sep.setProperty("hline", True)
    sep.setFrameShape(QFrame.Shape.HLine)
    return sep


def _mk_spin_82(spin: QSpinBox | QDoubleSpinBox) -> QSpinBox | QDoubleSpinBox:
    spin.setFixedWidth(82)
    spin.setAlignment(Qt.AlignmentFlag.AlignRight)
    return spin


_mk_spin_92 = _mk_spin_82


def _mk_toggle_row(label: str, switch: ToggleSwitch) -> QFrame:
    row_w = QFrame()
    row_w.setProperty("formRow", "true")
    row_w.setMinimumHeight(28)
    row = QHBoxLayout(row_w)
    row.setContentsMargins(4, 1, 4, 1)
    row.setSpacing(8)
    lbl = _mk_label(label, wrap=True)
    row.addWidget(lbl, 1)
    row.addWidget(switch, 0, Qt.AlignmentFlag.AlignVCenter)
    return row_w


def _mk_form_row(label: QWidget | str, right_widget: QWidget) -> QFrame:
    row_w = QFrame()
    row_w.setProperty("formRow", "true")
    row_w.setMinimumHeight(28)
    row = QHBoxLayout(row_w)
    row.setContentsMargins(4, 1, 4, 1)
    row.setSpacing(6)
    lbl = _mk_label(label) if isinstance(label, str) else label
    row.addWidget(lbl)
    if isinstance(right_widget, QComboBox) and right_widget.maximumWidth() >= 16777215:
        row.addSpacing(8)
        row.addWidget(right_widget, 1)
    else:
        row.addStretch(1)
        row.addWidget(right_widget)
    return row_w


def _compact_combo(combo: QComboBox, min_chars: int = 6) -> QComboBox:
    combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    combo.setMinimumContentsLength(min_chars)
    combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    return combo


def _clamp_int(val: Any, default: int, mn: int, mx: int) -> int:
    try:
        if isinstance(val, bool):
            return default
        f = float(val)
        if not math.isfinite(f):
            return default
        return max(mn, min(mx, int(round(f))))
    except (TypeError, ValueError, OverflowError):
        return default


def _clamp_flt(val: Any, default: float, mn: float, mx: float) -> float:
    try:
        if isinstance(val, bool):
            return default
        v = float(val)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(mn, min(mx, v)) if math.isfinite(v) else default


def _default_cpu_threads() -> int:
    return max(1, min(64, os.cpu_count() or 4))


def _default_export_workers() -> int:
    return max(1, min(8, (os.cpu_count() or 2) // 2))


def _format_ffmpeg_caps(info: dict[str, Any] | None) -> str:
    if not isinstance(info, dict):
        return "版本：待探测… | 硬解 - | 硬编 - | 软编 -"
    ver_raw = str(info.get("version") or "").strip()
    m = re.search(r"ffmpeg\s+version\s+([^\s]+)", ver_raw, re.I)
    ver = f"FFmpeg {m.group(1)}" if m else (ver_raw[:36] or "未知")
    hw_map = {"cuda": "NVDEC", "nvdec": "NVDEC", "qsv": "QSV", "d3d11va": "D3D11VA", "d3d12va": "D3D12VA", "dxva2": "DXVA2"}
    hw_list: list[str] = []
    for item in info.get("hwaccels") or ():
        name = hw_map.get(str(item).strip().lower(), str(item).strip().upper())
        if name and name not in hw_list:
            hw_list.append(name)
    enc_txt = str(info.get("encoders_text") or "").lower()
    hw_enc = [lbl for key, lbl in (("nvenc", "NVENC"), ("amf", "AMF"), ("qsv", "QSV")) if key in enc_txt]
    sw_enc = [lbl for key, lbl in (("libx264", "x264"), ("libx265", "x265")) if key in enc_txt]
    return (
        f"版本：{ver} | 硬解 {' / '.join(hw_list[:4]) or '无'} | "
        f"硬编 {' / '.join(hw_enc) or '无'} | 软编 {' / '.join(sw_enc) or '无'}"
    )


_ORIG_HOOKS: dict[str, Any] = {
    "apply_dwm_dark_titlebar": _qt_theme.apply_dwm_dark_titlebar,
    "current_palette": _qt_theme.current_palette,
    "place_popup_near": _qt_theme.place_popup_near,
    "style_combo_popup": style_combo_popup,
    "style_popup_menu": _qt_theme.style_popup_menu,
    "vector_icon": _qt_theme.vector_icon,
    "vector_svg_data_uri": _qt_theme.vector_svg_data_uri,
    "qt_key_event_token": _qt_theme.qt_key_event_token,
    "qt_mods_prefix": _qt_theme.qt_mods_prefix,
    "qt_mouse_button_token": _qt_theme.qt_mouse_button_token,
    "_format_ffmpeg_caps": _format_ffmpeg_caps,
    "_default_cpu_threads": _default_cpu_threads,
    "_default_export_workers": _default_export_workers,
}


def _resolve_hook(
    name: str,
    local_obj: Any,
    owner_mod: str | None = None,
) -> Any:
    """优先调用子模块本地 patch，其次定义子模块，再次 qt_ui.settings_panel 门面 patch。"""
    orig_obj = _ORIG_HOOKS[name]
    if local_obj is not orig_obj:
        return local_obj
    if owner_mod:
        owner = sys.modules.get(owner_mod)
        if owner is not None:
            owner_obj = getattr(owner, name, orig_obj)
            if owner_obj is not orig_obj:
                return owner_obj
    pkg = sys.modules.get("qt_ui.settings_panel")
    if pkg is not None:
        pkg_obj = getattr(pkg, name, orig_obj)
        if pkg_obj is not orig_obj:
            return pkg_obj
    return orig_obj
