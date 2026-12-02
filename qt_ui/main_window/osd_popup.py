# qt_ui/main_window/osd_popup.py —— 预览帧号 OSD 样式常量、色块按钮与悬浮设置面板

from __future__ import annotations

import re
from typing import Any

from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLineEdit,
    QPushButton,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from qt_ui.theme import (
    DARK_PALETTE,
    parse_css_color,
    place_popup_near,
    repolish,
    snap_pen_width,
    snap_stroke_coord,
    style_combo_popup,
    vector_icon,
)

from .helpers import _mk_hline, _mk_label, _resolve_hook


_OSD_POSITION_ITEMS: tuple[tuple[str, str], ...] = (
    ("左上默认", "top_left"),
    ("右上", "top_right"),
    ("左下", "bottom_left"),
    ("右下", "bottom_right"),
    ("正上中", "top_center"),
    ("正下中", "bottom_center"),
    ("自定义坐标", "custom"),
)


_OSD_SWATCH_COLORS: tuple[str, ...] = (
    "#00E5FF",
    "#FFFFFF",
    "#FFD54F",
    "#69F0AE",
    "#FF6E40",
    "#FF80AB",
)


_OSD_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


_OSD_BACKDROP_ITEMS: tuple[tuple[str, str], ...] = (
    ("无", "none"),
    ("投影", "shadow"),
    ("细描边", "stroke_thin"),
    ("粗描边", "stroke_thick"),
    ("暗底胶囊", "pill"),
)


_OSD_STROKE_COLOR_ITEMS: tuple[tuple[str, str], ...] = (
    ("纯黑", "#000000"),
    ("深靛", "#0B1220"),
    ("纯白", "#FFFFFF"),
)


_OSD_FORMAT_ITEMS: tuple[tuple[str, str], ...] = (
    ("帧号 / 总帧数", "cur_total"),
    ("仅帧号", "cur_only"),
    ("帧号 | 时间", "cur_time"),
    ("帧号 · 段状态", "cur_state"),
)


_OSD_WEIGHT_ITEMS: tuple[tuple[str, str], ...] = (
    ("粗体", "bold"),
    ("常规", "normal"),
)


class _ColorSwatchButton(QPushButton):
    """自绘颜色色块按钮：选中态绘制 2px 偏移的钴蓝外环（浅/深色均清晰可见）。"""

    def __init__(self, color_hex: str, parent: QWidget | None = None) -> None:
        super().__init__("", parent)
        self._color_hex = color_hex
        self._selected = False
        self._ring_color = "#4C8DFF"
        self._idle_border = "#555555"
        self.setFixedSize(26, 26)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setProperty("selected", "false")
        self.setFlat(True)

    def set_swatch_state(self, selected: bool, palette: dict[str, str]) -> None:
        self._selected = bool(selected)
        self._ring_color = palette.get("accent", "#4C8DFF")
        self._idle_border = palette.get("ctrl_border", "#555555")
        self.setProperty("selected", "true" if self._selected else "false")
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        dpr = max(1.0, float(self.devicePixelRatioF()))
        w = float(self.width())
        h = float(self.height())
        ring_col = parse_css_color(self._ring_color, QColor("#4C8DFF"))
        if self._selected:
            outer_pw = snap_pen_width(1.8, dpr)
            pad_o = max(1.25, outer_pw * 0.5)
            ox1 = snap_stroke_coord(pad_o, outer_pw, dpr)
            oy1 = snap_stroke_coord(pad_o, outer_pw, dpr)
            ox2 = snap_stroke_coord(max(pad_o + 2.0, w - pad_o), outer_pw, dpr)
            oy2 = snap_stroke_coord(max(pad_o + 2.0, h - pad_o), outer_pw, dpr)
            outer = QRectF(ox1, oy1, max(2.0, ox2 - ox1), max(2.0, oy2 - oy1))
            painter.setPen(QPen(ring_col, outer_pw))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(outer, 5.5, 5.5)
        inner_pw = snap_pen_width(1.0, dpr)
        ix1 = snap_stroke_coord(4.0, inner_pw, dpr)
        iy1 = snap_stroke_coord(4.0, inner_pw, dpr)
        ix2 = snap_stroke_coord(max(6.0, w - 4.0), inner_pw, dpr)
        iy2 = snap_stroke_coord(max(6.0, h - 4.0), inner_pw, dpr)
        inner = QRectF(ix1, iy1, max(2.0, ix2 - ix1), max(2.0, iy2 - iy1))
        bd = ring_col if self._selected else parse_css_color(self._idle_border, QColor(128, 128, 136))
        painter.setPen(QPen(bd, inner_pw))
        painter.setBrush(QColor(self._color_hex))
        painter.drawRoundedRect(inner, 3.5, 3.5)
        painter.end()


class OsdStylePopup(QWidget):
    """帧号 OSD 位置、字号与颜色的非模态弹出设置面板。"""

    style_changed = Signal(dict)
    reset_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            parent,
            Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint | Qt.WindowType.NoDropShadowWindowHint,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoMouseReplay, True)
        self._syncing = False
        self._current_color = "#00E5FF"
        self._current_backdrop = "shadow"
        self._current_stroke_color = "#000000"
        self._current_font_weight = "bold"
        self._anchor_widget: QWidget | None = None
        self._palette: dict[str, str] = dict(DARK_PALETTE)

        shell_lay = QVBoxLayout(self)
        shell_lay.setContentsMargins(0, 0, 0, 0)
        shell_lay.setSpacing(0)
        self._card = QFrame(self)
        self._card.setProperty("popup", True)
        self._card.setMinimumWidth(348)
        shell_lay.addWidget(self._card)

        root = QVBoxLayout(self._card)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)
        title = _mk_label("帧号 OSD 样式")
        title_font = QFont(title.font())
        title_font.setWeight(QFont.Weight.Normal)
        title.setFont(title_font)
        root.addWidget(title)

        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)
        self._grid = grid

        grid.addWidget(_mk_label("位置", muted=True), 0, 0)
        self.pos_combo = QComboBox(self._card)
        _resolve_hook("style_combo_popup", style_combo_popup)(self.pos_combo)
        for label, code in _OSD_POSITION_ITEMS:
            self.pos_combo.addItem(label, code)
        grid.addWidget(self.pos_combo, 0, 1)

        grid.addWidget(_mk_label("坐标", muted=True), 1, 0)
        coord_row = QHBoxLayout()
        coord_row.setContentsMargins(0, 0, 0, 0)
        coord_row.setSpacing(6)
        coord_row.addWidget(_mk_label("X%", muted=True))
        self.x_spin = QDoubleSpinBox(self._card)
        self.x_spin.setRange(0.0, 100.0)
        self.x_spin.setSingleStep(1.0)
        self.x_spin.setDecimals(1)
        coord_row.addWidget(self.x_spin, 1)
        coord_row.addWidget(_mk_label("Y%", muted=True))
        self.y_spin = QDoubleSpinBox(self._card)
        self.y_spin.setRange(0.0, 100.0)
        self.y_spin.setSingleStep(1.0)
        self.y_spin.setDecimals(1)
        coord_row.addWidget(self.y_spin, 1)
        grid.addLayout(coord_row, 1, 1)

        grid.addWidget(_mk_label("字号", muted=True), 2, 0)
        size_row = QHBoxLayout()
        size_row.setContentsMargins(0, 0, 0, 0)
        size_row.setSpacing(6)
        self.auto_size_chk = QCheckBox("自动", self._card)
        self.size_slider = QSlider(Qt.Orientation.Horizontal, self._card)
        self.size_slider.setRange(10, 72)
        self.size_spin = QSpinBox(self._card)
        self.size_spin.setRange(10, 72)
        self.size_spin.setSuffix(" px")
        size_row.addWidget(self.auto_size_chk)
        size_row.addWidget(self.size_slider, 1)
        size_row.addWidget(self.size_spin)
        grid.addLayout(size_row, 2, 1)

        grid.addWidget(_mk_label("颜色", muted=True), 3, 0, Qt.AlignmentFlag.AlignTop)
        col_box = QVBoxLayout()
        col_box.setContentsMargins(0, 0, 0, 0)
        col_box.setSpacing(6)
        swatch_row = QHBoxLayout()
        swatch_row.setContentsMargins(0, 0, 0, 0)
        swatch_row.setSpacing(5)
        self.swatch_buttons: dict[str, _ColorSwatchButton] = {}
        for hex_col in _OSD_SWATCH_COLORS:
            btn = _ColorSwatchButton(hex_col, self._card)
            btn.setToolTip(hex_col)
            btn.clicked.connect(lambda _checked=False, c=hex_col: self._apply_color(c, emit=True))
            self.swatch_buttons[hex_col] = btn
            swatch_row.addWidget(btn)
        swatch_row.addStretch(1)
        col_box.addLayout(swatch_row)

        edit_row = QHBoxLayout()
        edit_row.setContentsMargins(0, 0, 0, 0)
        edit_row.setSpacing(6)
        self.color_edit = QLineEdit(self._card)
        self.color_edit.setMaxLength(7)
        self.color_edit.setPlaceholderText("#00E5FF")
        self.btn_pick_color = QPushButton("取色…", self._card)
        self.btn_pick_color.setProperty("role", "subtle")
        edit_row.addWidget(self.color_edit, 1)
        edit_row.addWidget(self.btn_pick_color)
        col_box.addLayout(edit_row)
        grid.addLayout(col_box, 3, 1)

        grid.addWidget(_mk_hline(self._card), 4, 0, 1, 2)

        grid.addWidget(_mk_label("样式", muted=True), 5, 0, Qt.AlignmentFlag.AlignTop)
        style_col = QVBoxLayout()
        style_col.setContentsMargins(0, 0, 0, 0)
        style_col.setSpacing(5)
        backdrop_row = QHBoxLayout()
        backdrop_row.setContentsMargins(0, 0, 0, 0)
        backdrop_row.setSpacing(4)
        self.backdrop_buttons: dict[str, QPushButton] = {}
        for label, code in _OSD_BACKDROP_ITEMS:
            btn = QPushButton(label, self._card)
            btn.setProperty("osdPill", True)
            btn.setProperty("active", "false")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, c=code: self._on_backdrop_clicked(c))
            self.backdrop_buttons[code] = btn
            backdrop_row.addWidget(btn)
        backdrop_row.addStretch(1)
        style_col.addLayout(backdrop_row)

        stroke_row = QHBoxLayout()
        stroke_row.setContentsMargins(0, 0, 0, 0)
        stroke_row.setSpacing(4)
        self.lbl_stroke_color = _mk_label("描边色", muted=True)
        stroke_row.addWidget(self.lbl_stroke_color)
        self.stroke_color_buttons: dict[str, QPushButton] = {}
        for label, hex_col in _OSD_STROKE_COLOR_ITEMS:
            btn = QPushButton(label, self._card)
            btn.setProperty("osdPill", True)
            btn.setProperty("active", "false")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, c=hex_col: self._on_stroke_color_clicked(c))
            self.stroke_color_buttons[hex_col] = btn
            stroke_row.addWidget(btn)
        stroke_row.addStretch(1)
        style_col.addLayout(stroke_row)
        self._stroke_row_widgets: tuple[QWidget, ...] = (
            self.lbl_stroke_color,
            *self.stroke_color_buttons.values(),
        )
        grid.addLayout(style_col, 5, 1)

        grid.addWidget(_mk_label("透明度", muted=True), 6, 0)
        opacity_row = QHBoxLayout()
        opacity_row.setContentsMargins(0, 0, 0, 0)
        opacity_row.setSpacing(6)
        self.opacity_slider = QSlider(Qt.Orientation.Horizontal, self._card)
        self.opacity_slider.setRange(20, 100)
        self.opacity_lbl = _mk_label("100%", muted=True, monospace=True)
        self.opacity_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.opacity_lbl.setMinimumWidth(38)
        opacity_row.addWidget(self.opacity_slider, 1)
        opacity_row.addWidget(self.opacity_lbl)
        grid.addLayout(opacity_row, 6, 1)

        grid.addWidget(_mk_hline(self._card), 7, 0, 1, 2)

        grid.addWidget(_mk_label("内容", muted=True), 8, 0)
        self.format_combo = QComboBox(self._card)
        _resolve_hook("style_combo_popup", style_combo_popup)(self.format_combo)
        for label, code in _OSD_FORMAT_ITEMS:
            self.format_combo.addItem(label, code)
        grid.addWidget(self.format_combo, 8, 1)

        grid.addWidget(_mk_label("字重", muted=True), 9, 0)
        wt_row = QHBoxLayout()
        wt_row.setContentsMargins(0, 0, 0, 0)
        wt_row.setSpacing(6)
        self.weight_buttons: dict[str, QPushButton] = {}
        for label, code in _OSD_WEIGHT_ITEMS:
            btn = QPushButton(label, self._card)
            btn.setProperty("osdPill", True)
            btn.setProperty("active", "false")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, c=code: self._on_weight_clicked(c))
            self.weight_buttons[code] = btn
            wt_row.addWidget(btn)
        wt_row.addStretch(1)
        self.lock_width_chk = QCheckBox("右对齐定宽", self._card)
        wt_row.addWidget(self.lock_width_chk)
        grid.addLayout(wt_row, 9, 1)

        root.addLayout(grid)
        root.addWidget(_mk_hline(self._card))

        bottom = QHBoxLayout()
        bottom.setContentsMargins(0, 2, 0, 0)
        self.lbl_export_hint = _mk_label("仅预览显示，不写入导出", muted=True)
        self.lbl_export_hint.setProperty("dim", "true")
        bottom.addWidget(self.lbl_export_hint)
        bottom.addStretch(1)
        self.btn_reset = QPushButton("恢复默认", self._card)
        self.btn_reset.setProperty("role", "ghost")
        self.btn_reset.setIcon(_resolve_hook("vector_icon", vector_icon)("reset", self._palette.get("muted_fg", "#A4A4AE"), 12))
        self.btn_reset.setCursor(Qt.CursorShape.PointingHandCursor)
        bottom.addWidget(self.btn_reset)
        root.addLayout(bottom)

        self._connect_popup_signals()
        self._refresh_swatches()
        self._refresh_pill_states()
        self._sync_stroke_row_visibility(relayout=False)

    def _connect_popup_signals(self) -> None:
        self.pos_combo.currentIndexChanged.connect(self._on_pos_changed)
        self.x_spin.valueChanged.connect(lambda _v: self._emit_current())
        self.y_spin.valueChanged.connect(lambda _v: self._emit_current())
        self.auto_size_chk.toggled.connect(self._on_auto_size_toggled)
        self.size_slider.valueChanged.connect(self._on_slider_changed)
        self.size_spin.valueChanged.connect(self._on_spin_changed)
        self.color_edit.textEdited.connect(self._on_color_text_edited)
        self.color_edit.editingFinished.connect(self._on_color_edit_finished)
        self.btn_pick_color.clicked.connect(self._on_pick_color)
        self.opacity_slider.valueChanged.connect(self._on_opacity_changed)
        self.format_combo.currentIndexChanged.connect(lambda _idx: self._emit_current())
        self.lock_width_chk.toggled.connect(lambda _chk: self._emit_current())
        self.btn_reset.clicked.connect(self.reset_requested)

    def set_anchor(self, anchor: QWidget | None) -> None:
        self._anchor_widget = anchor

    def apply_palette(self, pal: dict[str, str]) -> None:
        self._palette = dict(pal)
        self.btn_reset.setIcon(_resolve_hook("vector_icon", vector_icon)("reset", pal.get("muted_fg", "#A4A4AE"), 12))
        self._refresh_swatches()
        self._refresh_pill_states()
        repolish(self._card)
        repolish(self)

    def _refresh_swatches(self) -> None:
        for hex_col, btn in self.swatch_buttons.items():
            btn.set_swatch_state(hex_col == self._current_color, self._palette)

    @staticmethod
    def _set_pill_active(btn: QPushButton, active: bool) -> None:
        val = "true" if active else "false"
        if btn.property("active") != val:
            btn.setProperty("active", val)
        repolish(btn)

    def _refresh_pill_states(self) -> None:
        for code, btn in self.backdrop_buttons.items():
            self._set_pill_active(btn, code == self._current_backdrop)
        for hex_col, btn in self.stroke_color_buttons.items():
            self._set_pill_active(btn, hex_col == self._current_stroke_color)
        for code, btn in self.weight_buttons.items():
            self._set_pill_active(btn, code == self._current_font_weight)

    def _clamp_to_screen(self) -> None:
        center = self.geometry().center()
        scr = QGuiApplication.screenAt(center) or self.screen() or QGuiApplication.primaryScreen()
        if scr is None:
            return
        avail = scr.availableGeometry()
        pw, ph = max(1, self.width()), max(1, self.height())
        gx = max(avail.left(), min(self.x(), max(avail.left(), avail.right() - pw + 1)))
        gy = max(avail.top(), min(self.y(), max(avail.top(), avail.bottom() - ph + 1)))
        if (gx, gy) != (self.x(), self.y()):
            self.move(gx, gy)

    def _fit_card_size(self) -> None:
        card_lay = self._card.layout()
        if card_lay is not None:
            card_lay.invalidate()
            card_lay.activate()
        shell_lay = self.layout()
        if shell_lay is not None:
            shell_lay.invalidate()
            shell_lay.activate()
        self._card.adjustSize()
        self.adjustSize()

    def _sync_stroke_row_visibility(self, *, relayout: bool = False) -> None:
        show_stroke = self._current_backdrop in ("stroke_thin", "stroke_thick")
        changed = any((not w.isHidden()) != show_stroke for w in self._stroke_row_widgets)
        for w in self._stroke_row_widgets:
            w.setVisible(show_stroke)
        if relayout or changed:
            self._fit_card_size()
        if relayout and self.isVisible():
            if self._anchor_widget is not None and self._anchor_widget.isVisible():
                _resolve_hook("place_popup_near", place_popup_near)(
                    self,
                    self._anchor_widget,
                    prefer="above",
                    align="left",
                    gap=4,
                )
            else:
                self._clamp_to_screen()

    def _sync_custom_enabled(self) -> None:
        is_custom = self.pos_combo.currentData() == "custom"
        self.x_spin.setEnabled(is_custom)
        self.y_spin.setEnabled(is_custom)

    def _sync_size_enabled(self) -> None:
        manual = not self.auto_size_chk.isChecked()
        self.size_slider.setEnabled(manual)
        self.size_spin.setEnabled(manual)

    def set_state(
        self,
        *,
        position: str,
        x_pct: float,
        y_pct: float,
        font_size: int,
        color: str,
        backdrop: str = "shadow",
        stroke_color: str = "#000000",
        opacity: int = 100,
        text_format: str = "cur_total",
        font_weight: str = "bold",
        lock_width: bool = True,
    ) -> None:
        self._syncing = True
        try:
            idx = self.pos_combo.findData(position)
            self.pos_combo.setCurrentIndex(idx if idx >= 0 else 0)
            self.x_spin.setValue(float(x_pct))
            self.y_spin.setValue(float(y_pct))
            self._sync_custom_enabled()

            is_auto = int(font_size) <= 0
            self.auto_size_chk.setChecked(is_auto)
            manual_px = 24 if is_auto else max(10, min(72, int(font_size)))
            self.size_slider.setValue(manual_px)
            self.size_spin.setValue(manual_px)
            self._sync_size_enabled()

            col = color.strip().upper() if _OSD_HEX_COLOR_RE.match((color or "").strip()) else "#00E5FF"
            self._current_color = col
            self.color_edit.setText(col)
            self._refresh_swatches()

            bd = str(backdrop or "shadow").strip().lower()
            self._current_backdrop = bd if bd in self.backdrop_buttons else "shadow"

            scol_raw = (stroke_color or "").strip()
            self._current_stroke_color = (
                scol_raw.upper() if _OSD_HEX_COLOR_RE.match(scol_raw) else "#000000"
            )

            op = max(20, min(100, int(opacity))) if isinstance(opacity, int) and not isinstance(opacity, bool) else 100
            self.opacity_slider.setValue(op)
            self.opacity_lbl.setText(f"{op}%")

            fmt = str(text_format or "cur_total").strip().lower()
            fidx = self.format_combo.findData(fmt)
            self.format_combo.setCurrentIndex(fidx if fidx >= 0 else 0)

            fw = str(font_weight or "bold").strip().lower()
            self._current_font_weight = fw if fw in self.weight_buttons else "bold"

            self.lock_width_chk.setChecked(bool(lock_width))

            self._refresh_pill_states()
            self._sync_stroke_row_visibility(relayout=self.isVisible())
        finally:
            self._syncing = False

    def current_config(self) -> dict[str, Any]:
        return {
            "osd_position": str(self.pos_combo.currentData() or "top_left"),
            "osd_x_pct": round(float(self.x_spin.value()), 1),
            "osd_y_pct": round(float(self.y_spin.value()), 1),
            "osd_font_size": 0 if self.auto_size_chk.isChecked() else int(self.size_spin.value()),
            "osd_color": self._current_color,
            "osd_backdrop": self._current_backdrop,
            "osd_stroke_color": self._current_stroke_color,
            "osd_opacity": int(self.opacity_slider.value()),
            "osd_format": str(self.format_combo.currentData() or "cur_total"),
            "osd_font_weight": self._current_font_weight,
            "osd_lock_width": bool(self.lock_width_chk.isChecked()),
        }

    def _on_backdrop_clicked(self, code: str) -> None:
        if code not in self.backdrop_buttons:
            return
        self._current_backdrop = code
        self._refresh_pill_states()
        self._sync_stroke_row_visibility(relayout=True)
        self._emit_current()

    def _on_stroke_color_clicked(self, hex_col: str) -> None:
        col = hex_col.strip().upper()
        if col not in self.stroke_color_buttons:
            return
        self._current_stroke_color = col
        self._refresh_pill_states()
        self._emit_current()

    def _on_opacity_changed(self, val: int) -> None:
        self.opacity_lbl.setText(f"{int(val)}%")
        self._emit_current()

    def _on_weight_clicked(self, code: str) -> None:
        if code not in self.weight_buttons:
            return
        self._current_font_weight = code
        self._refresh_pill_states()
        self._emit_current()

    def _emit_current(self) -> None:
        if not self._syncing:
            self.style_changed.emit(self.current_config())

    def _on_pos_changed(self, _idx: int) -> None:
        self._sync_custom_enabled()
        self._emit_current()

    def _on_auto_size_toggled(self, _checked: bool) -> None:
        self._sync_size_enabled()
        self._emit_current()

    def _on_slider_changed(self, val: int) -> None:
        if self.size_spin.value() != val:
            prev = self._syncing
            self._syncing = True
            self.size_spin.setValue(val)
            self._syncing = prev
        self._emit_current()

    def _on_spin_changed(self, val: int) -> None:
        if self.size_slider.value() != val:
            prev = self._syncing
            self._syncing = True
            self.size_slider.setValue(val)
            self._syncing = prev
        self._emit_current()

    def _apply_color(self, hex_col: str, *, emit: bool) -> None:
        col = hex_col.strip().upper()
        if not _OSD_HEX_COLOR_RE.match(col):
            return
        self._current_color = col
        if self.color_edit.text().strip().upper() != col:
            self.color_edit.setText(col)
        self._refresh_swatches()
        if emit:
            self._emit_current()

    def _on_color_text_edited(self, text: str) -> None:
        if _OSD_HEX_COLOR_RE.match(text.strip()):
            self._apply_color(text.strip(), emit=True)

    def _on_color_edit_finished(self) -> None:
        txt = self.color_edit.text().strip()
        if _OSD_HEX_COLOR_RE.match(txt):
            self._apply_color(txt, emit=True)
        else:
            self.color_edit.setText(self._current_color)

    def _on_pick_color(self) -> None:
        parent = self.parentWidget()
        if parent is not None and (getattr(parent, "_closing", False) or getattr(parent, "_cleaned_up", False)):
            return
        chosen = QColorDialog.getColor(
            QColor(self._current_color),
            parent or self,
            "选择帧号颜色",
        )
        if parent is not None and (getattr(parent, "_closing", False) or getattr(parent, "_cleaned_up", False)):
            return
        if chosen.isValid():
            self._apply_color(chosen.name(QColor.NameFormat.HexRgb).upper(), emit=True)
