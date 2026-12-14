# qt_ui/settings_panel/controls.py —— 设置面板自定义控件（流式布局、分段标签、快捷键录制、滚轮条、右对齐下拉）

from __future__ import annotations

import contextlib

from PySide6.QtCore import (
    QEvent,
    QObject,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    QTimer,
    Qt,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPen,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLayoutItem,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyleOptionComboBox,
    QStyleOptionViewItem,
    QStylePainter,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

import ui_commands
from qt_ui.theme import (
    _parse_css_color,
    current_palette,
    make_selectable,
    qt_key_event_token,
    qt_mods_prefix,
    qt_mouse_button_token,
    repolish,
    snap_pen_width,
    snap_px,
    snap_stroke_coord,
    style_combo_popup,
    vector_icon,
)

from .helpers import _resolve_hook


class _FlowLayout(QLayout):
    """右对齐自动换行流式布局（用于多组快捷键芯片，避免撑宽 360px 侧栏）。"""

    def __init__(self, parent: QWidget | None = None, spacing: int = 3, *, align_right: bool = True) -> None:
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._spacing = max(0, int(spacing))
        self._align_right = bool(align_right)
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item: QLayoutItem) -> None:  # noqa: N802
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:  # noqa: N802
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int) -> QLayoutItem | None:  # noqa: N802
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self) -> Qt.Orientation:  # noqa: N802
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        return self._do_layout(QRect(0, 0, max(1, width), 0), test_only=True)

    def setGeometry(self, rect: QRect) -> None:  # noqa: N802
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self) -> QSize:  # noqa: N802
        return self.minimumSize()

    def minimumSize(self) -> QSize:  # noqa: N802
        max_w = 0
        max_h = 0
        for item in self._items:
            sz = item.minimumSize()
            max_w = max(max_w, sz.width())
            max_h = max(max_h, sz.height())
        m = self.contentsMargins()
        return QSize(max_w + m.left() + m.right(), max_h + m.top() + m.bottom())

    def _do_layout(self, rect: QRect, *, test_only: bool) -> int:
        m = self.contentsMargins()
        eff = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        sp = self._spacing
        max_w = max(1, eff.width())
        lines: list[list[tuple[QLayoutItem, QSize]]] = []
        cur_line: list[tuple[QLayoutItem, QSize]] = []
        cur_w = 0
        for item in self._items:
            sz = item.sizeHint()
            next_w = sz.width() if not cur_line else cur_w + sp + sz.width()
            if cur_line and next_w > max_w:
                lines.append(cur_line)
                cur_line = [(item, sz)]
                cur_w = sz.width()
            else:
                cur_line.append((item, sz))
                cur_w = next_w
        if cur_line:
            lines.append(cur_line)

        y = eff.y()
        for line in lines:
            row_h = max(sz.height() for _, sz in line)
            row_w = sum(sz.width() for _, sz in line) + sp * max(0, len(line) - 1)
            x = (eff.right() - row_w + 1) if self._align_right else eff.x()
            x = max(eff.x(), x)
            if not test_only:
                for item, sz in line:
                    iy = y + (row_h - sz.height()) // 2
                    item.setGeometry(QRect(QPoint(x, iy), sz))
                    x += sz.width() + sp
            y += row_h + sp
        total_h = (y - sp - eff.y()) if lines else 0
        return total_h + m.top() + m.bottom()


class SegmentedTabWidget(QWidget):
    """五段式顶部导航栏 + QStackedWidget（兼容 QTabWidget 公开接口）。"""

    currentChanged = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        self._nav_frame = QFrame(self)
        self._nav_frame.setProperty("segnav", True)
        self._nav_lay = QHBoxLayout(self._nav_frame)
        self._nav_lay.setContentsMargins(3, 3, 3, 3)
        self._nav_lay.setSpacing(2)
        root.addWidget(self._nav_frame)

        self._stack = QStackedWidget(self)
        root.addWidget(self._stack, 1)
        self._buttons: list[QPushButton] = []

    def addTab(self, widget: QWidget, label: str) -> int:  # noqa: N802
        idx = self._stack.addWidget(widget)
        btn = QPushButton(label, self._nav_frame)
        btn.setProperty("segtab", True)
        btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.clicked.connect(lambda _=False, i=idx: self.setCurrentIndex(i))
        self._nav_lay.addWidget(btn, 1)
        self._buttons.append(btn)
        if len(self._buttons) == 1:
            self._sync_active(0)
        return idx

    def count(self) -> int:
        return self._stack.count()

    def currentIndex(self) -> int:  # noqa: N802
        return self._stack.currentIndex()

    def widget(self, index: int) -> QWidget | None:
        return self._stack.widget(index)

    def tabText(self, index: int) -> str:  # noqa: N802
        if 0 <= index < len(self._buttons):
            return self._buttons[index].text()
        return ""

    def setCurrentIndex(self, index: int) -> None:  # noqa: N802
        if not (0 <= index < self._stack.count()):
            return
        if self._stack.currentIndex() == index:
            self._sync_active(index)
            return
        self._stack.setCurrentIndex(index)
        self._sync_active(index)
        self.currentChanged.emit(index)

    def _sync_active(self, active_idx: int) -> None:
        for i, btn in enumerate(self._buttons):
            btn.setProperty("active", "true" if i == active_idx else "false")
            repolish(btn)

    def apply_palette(self, _pal: dict[str, str] | None = None) -> None:
        repolish(self._nav_frame)
        self._sync_active(self.currentIndex())


_SOLO_MOD_KEY_MAP: dict[int, tuple[str, Qt.KeyboardModifier]] = {
    int(Qt.Key.Key_Control): ("Ctrl", Qt.KeyboardModifier.ControlModifier),
    int(Qt.Key.Key_Shift): ("Shift", Qt.KeyboardModifier.ShiftModifier),
    int(Qt.Key.Key_Alt): ("Alt", Qt.KeyboardModifier.AltModifier),
    int(Qt.Key.Key_Meta): ("Meta", Qt.KeyboardModifier.MetaModifier),
}


class ShortcutCaptureWidget(QLabel):
    """原生实时按键/滚轮/鼠键/单修饰键录制框（支持键盘、Numpad*、F1..F24、4向滚轮、单修饰键与侧键）。"""

    token_captured = Signal(str)
    cancelled = Signal()
    rejected = Signal(str)

    def __init__(self, spec: ui_commands.CommandSpec, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._spec = spec
        self.setProperty("scCapture", True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        if spec.input_kind == "mouse_drag":
            hint = "右键/中键/侧键…"
        elif spec.input_kind == "wheel_mode":
            hint = "按键/单修饰键/鼠键…"
        else:
            hint = "按键/滚轮/鼠键…"
        self.setText(hint)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._default_hint: str = hint
        self._pending_solo_mod: str | None = None
        self._waiting_mouse_release: bool = False
        self._release_poll_timer = QTimer(self)
        self._release_poll_timer.setSingleShot(True)
        self._release_poll_timer.setInterval(15)
        self._release_poll_timer.timeout.connect(self._cancel_if_unfocused)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        sz = super().minimumSizeHint()
        return QSize(min(84, sz.width()), max(24, sz.height()))

    def focusNextPrevChild(self, _next: bool) -> bool:  # noqa: N802
        return False

    def event(self, ev: QEvent) -> bool:
        if ev.type() == QEvent.Type.KeyPress and isinstance(ev, QKeyEvent):
            if ev.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
                self.keyPressEvent(ev)
                return True
        return super().event(ev)

    def _submit(self, raw_tok: str) -> None:
        if not raw_tok:
            return
        ok, reason = ui_commands.validate_token_for_command(self._spec, raw_tok)
        if not ok:
            self._pending_solo_mod = None
            self.setText(self._default_hint)
            self.rejected.emit(reason)
            return
        norm = ui_commands.normalize_shortcut(raw_tok)
        if norm:
            self.token_captured.emit(norm)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        key = int(event.key())
        if key == int(Qt.Key.Key_Escape):
            self._pending_solo_mod = None
            self.setText(self._default_hint)
            event.accept()
            self.cancelled.emit()
            return
        if key in _SOLO_MOD_KEY_MAP and self._spec.input_kind == "wheel_mode":
            mod_name, mod_flag = _SOLO_MOD_KEY_MAP[key]
            other = event.modifiers() & ~mod_flag & ~Qt.KeyboardModifier.KeypadModifier
            if not event.isAutoRepeat() and other == Qt.KeyboardModifier.NoModifier and self._pending_solo_mod is None:
                self._pending_solo_mod = mod_name
                self.setText(f"松开 {mod_name} 确认")
            elif self._pending_solo_mod != mod_name:
                self._pending_solo_mod = None
                self.setText(self._default_hint)
            event.accept()
            return
        self._pending_solo_mod = None
        self.setText(self._default_hint)
        tok = _resolve_hook("qt_key_event_token", qt_key_event_token)(event)
        event.accept()
        if tok:
            self._submit(tok)

    def keyReleaseEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        key = int(event.key())
        if not event.isAutoRepeat() and self._spec.input_kind == "wheel_mode" and key in _SOLO_MOD_KEY_MAP:
            mod_name, _ = _SOLO_MOD_KEY_MAP[key]
            pending = self._pending_solo_mod
            self._pending_solo_mod = None
            self.setText(self._default_hint)
            if pending == mod_name:
                event.accept()
                self._submit(mod_name)
                return
        super().keyReleaseEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        self._pending_solo_mod = None
        self.setText(self._default_hint)
        ad = event.angleDelta()
        dy, dx = ad.y(), ad.x()
        base = ""
        if dy != 0:
            base = "Wheel:Up" if dy > 0 else "Wheel:Down"
        elif dx != 0:
            base = "Wheel:Left" if dx > 0 else "Wheel:Right"
        event.accept()
        if base:
            self._submit(f"{_resolve_hook('qt_mods_prefix', qt_mods_prefix)(event.modifiers())}{base}")

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        self._pending_solo_mod = None
        self.setText(self._default_hint)
        btn_tok = _resolve_hook("qt_mouse_button_token", qt_mouse_button_token)(event.button())
        event.accept()
        if btn_tok:
            self._submit(f"{_resolve_hook('qt_mods_prefix', qt_mods_prefix)(event.modifiers())}{btn_tok}")

    def focusOutEvent(self, event) -> None:  # noqa: N802
        self._pending_solo_mod = None
        self.setText(self._default_hint)
        super().focusOutEvent(event)
        if event.reason() != Qt.FocusReason.PopupFocusReason:
            QTimer.singleShot(0, self, self._cancel_if_unfocused)

    def _stop_mouse_release_wait(self) -> None:
        self._waiting_mouse_release = False
        self._release_poll_timer.stop()
        app = QApplication.instance()
        if app is not None:
            with contextlib.suppress(RuntimeError):
                app.removeEventFilter(self)

    def eventFilter(self, obj: QObject, ev: QEvent) -> bool:  # noqa: N802
        if self._waiting_mouse_release and ev.type() == QEvent.Type.MouseButtonRelease:
            self._stop_mouse_release_wait()
            QTimer.singleShot(0, self, self._cancel_if_unfocused)
        return False

    def hideEvent(self, event) -> None:  # noqa: N802
        self._stop_mouse_release_wait()
        super().hideEvent(event)

    def _cancel_if_unfocused(self) -> None:
        if self.signalsBlocked():
            return
        if not self.isVisible():
            self._stop_mouse_release_wait()
            self.cancelled.emit()
            return
        if self.hasFocus():
            self._stop_mouse_release_wait()
            return
        app = QApplication.instance()
        if app is not None and QApplication.mouseButtons() != Qt.MouseButton.NoButton:
            if not self._waiting_mouse_release:
                self._waiting_mouse_release = True
                app.installEventFilter(self)
            self._release_poll_timer.start()
            return
        self._stop_mouse_release_wait()
        self.cancelled.emit()


class _WheelDirHalf(QAbstractButton):
    """R3-C3 单侧动作半格：左侧固定动作名 + 右侧无边框 ↑上滚/↓下滚 微晕胶囊。"""

    def __init__(self, label: str, side: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._side = side
        self._is_up = side == "left"
        self.setText(label)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(25)

    def set_is_up(self, is_up: bool) -> None:
        self._is_up = bool(is_up)
        self.setProperty("wheelDir", "up" if self._is_up else "down")
        self.update()

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(124, 25)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(90, 25)

    def enterEvent(self, event) -> None:  # noqa: N802
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:  # noqa: N802
        super().leaveEvent(event)
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        pal = _resolve_hook("current_palette", current_palette)()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        dpr = max(1.0, float(self.devicePixelRatioF()))
        w = float(self.width())
        h = float(self.height())
        if self.underMouse():
            hv = _parse_css_color(pal.get("sub_ctrl_hover"), QColor(255, 255, 255, 16))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(hv)
            hx = snap_px(1.0, dpr)
            hy = snap_px(1.0, dpr)
            painter.drawRoundedRect(QRectF(hx, hy, max(2.0, w - 2.0 * hx), max(2.0, h - 2.0 * hy)), 4.0, 4.0)

        wash_text = "上滚" if self._is_up else "下滚"
        wash_font = QFont(self.font())
        wash_font.setPointSize(9)
        wash_font.setWeight(QFont.Weight.Normal)
        fm_w = QFontMetrics(wash_font)
        wt = fm_w.horizontalAdvance(wash_text)
        pill_w = snap_px(float(wt) + 20.0, dpr)
        pill_h = snap_px(19.0, dpr)
        pad_r = 6.0 if self._side == "right" else 5.0
        pad_l = 7.0 if self._side == "left" else 5.0
        pill_x = snap_px(max(pad_l + 20.0, w - pad_r - pill_w), dpr)
        pill_y = snap_px((h - pill_h) * 0.5, dpr)

        bg_key = "accent_soft_bg" if self._is_up else "slate_bg"
        fg_key = "accent_soft_fg" if self._is_up else "slate_fg"
        pill_bg = _parse_css_color(pal.get(bg_key), QColor(76, 141, 255, 38))
        pill_fg = _parse_css_color(pal.get(fg_key), QColor("#93BCFF"))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(pill_bg)
        painter.drawRoundedRect(QRectF(pill_x, pill_y, pill_w, pill_h), 4.0, 4.0)

        # Draw crisp vector ↑ or ↓
        arrow_pw = snap_pen_width(1.4, dpr)
        ax = snap_stroke_coord(pill_x + 8.5, arrow_pw, dpr)
        ay_mid = snap_px(h * 0.5, dpr)
        dy_stem = snap_px(3.2, dpr)
        dy_wing = snap_px(0.5, dpr)
        dx_wing = snap_px(2.6, dpr)
        painter.setPen(QPen(pill_fg, arrow_pw, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        if self._is_up:
            painter.drawLine(QPointF(ax, ay_mid + dy_stem), QPointF(ax, ay_mid - dy_stem))
            painter.drawLine(QPointF(ax, ay_mid - dy_stem), QPointF(ax - dx_wing, ay_mid - dy_wing))
            painter.drawLine(QPointF(ax, ay_mid - dy_stem), QPointF(ax + dx_wing, ay_mid - dy_wing))
        else:
            painter.drawLine(QPointF(ax, ay_mid - dy_stem), QPointF(ax, ay_mid + dy_stem))
            painter.drawLine(QPointF(ax, ay_mid + dy_stem), QPointF(ax - dx_wing, ay_mid + dy_wing))
            painter.drawLine(QPointF(ax, ay_mid + dy_stem), QPointF(ax + dx_wing, ay_mid + dy_wing))

        painter.setFont(wash_font)
        painter.setPen(pill_fg)
        painter.drawText(
            QRectF(pill_x + 13.0, pill_y, float(wt) + 4.0, pill_h),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            wash_text,
        )

        act_font = QFont(self.font())
        act_font.setPointSize(9)
        painter.setFont(act_font)
        painter.setPen(_parse_css_color(pal.get("fg"), QColor("#FFFFFF")))
        txt_w = max(8.0, pill_x - pad_l - 3.0)
        painter.drawText(
            QRectF(pad_l, 0.0, txt_w, h),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            self.text(),
        )
        painter.end()


class _WheelDirMid(QAbstractButton):
    """R3-C3 中央 22px 互换按钮：14px 居中竖细线 + 矢量 ⇄ 图标。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(22, 25)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def enterEvent(self, event) -> None:  # noqa: N802
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:  # noqa: N802
        super().leaveEvent(event)
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        pal = _resolve_hook("current_palette", current_palette)()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        dpr = max(1.0, float(self.devicePixelRatioF()))
        w = float(self.width())
        h = float(self.height())
        div_col = _parse_css_color(pal.get("divider"), QColor(255, 255, 255, 20))
        div_pw = snap_pen_width(1.0, dpr)
        y0 = snap_px((h - 14.0) * 0.5, dpr)
        y1 = snap_px(y0 + 14.0, dpr)
        lx = snap_stroke_coord(div_pw * 0.5, div_pw, dpr)
        rx = snap_stroke_coord(w - div_pw * 0.5, div_pw, dpr)
        painter.setPen(QPen(div_col, div_pw))
        painter.drawLine(QPointF(lx, y0), QPointF(lx, y1))
        painter.drawLine(QPointF(rx, y0), QPointF(rx, y1))

        p_hovered = self.underMouse() or (self.parentWidget() is not None and self.parentWidget().underMouse())
        ico_col = _parse_css_color(
            pal.get("accent_text" if p_hovered else "dim_fg"),
            QColor("#7EB0FF" if p_hovered else "#6C6C78"),
        )
        icon = _resolve_hook("vector_icon", vector_icon)("swap", ico_col, 11, dpr=dpr)
        ix = snap_px((w - 11.0) * 0.5, dpr)
        iy = snap_px((h - 11.0) * 0.5, dpr)
        painter.drawPixmap(QPointF(ix, iy), icon.pixmap(QSize(11, 11), dpr))
        painter.end()


class _WheelDirBar(QFrame):
    """R3-C3 单行等宽双格滚轮方向选择器（1fr | 22px | 1fr，高 27px）。"""

    direction_toggled = Signal(str)

    def __init__(self, mode: str, direction: str = "normal", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._mode = mode
        (_, lbl_a), (_, lbl_b) = ui_commands.WHEEL_ACTION_PAIRS[mode]
        self.setProperty("wheelDirBar", True)
        self.setFixedHeight(27)

        grid = QGridLayout(self)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(0)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 0)
        grid.setColumnStretch(2, 1)

        self.btn_left = _WheelDirHalf(lbl_a, "left", self)
        self.btn_mid = _WheelDirMid(self)
        self.btn_mid.setToolTip("互换方向")
        self.btn_right = _WheelDirHalf(lbl_b, "right", self)
        grid.addWidget(self.btn_left, 0, 0)
        grid.addWidget(self.btn_mid, 0, 1)
        grid.addWidget(self.btn_right, 0, 2)

        for btn in (self.btn_left, self.btn_mid, self.btn_right):
            btn.clicked.connect(lambda _=False, m=self._mode: self.direction_toggled.emit(m))

        self.set_direction(direction)

    def mode(self) -> str:
        return self._mode

    def direction(self) -> str:
        return self._direction

    def set_direction(self, direction: str) -> None:
        norm = "reversed" if str(direction).strip().lower() == "reversed" else "normal"
        self._direction = norm
        left_up = norm != "reversed"
        self.btn_left.set_is_up(left_up)
        self.btn_right.set_is_up(not left_up)
        self.setProperty("wheelDir", norm)


class _RichComboDelegate(QStyledItemDelegate):
    """展开列表双列代理：左侧简洁标题 + 右侧淡灰释义，随主题动态取色。"""

    DESC_ROLE = Qt.ItemDataRole.UserRole + 1

    def sizeHint(self, option: QStyleOptionViewItem, index) -> QSize:  # noqa: N802
        title = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
        desc = str(index.data(self.DESC_ROLE) or "")
        tf = QFont(option.font)
        tf.setWeight(QFont.Weight.Normal)
        df = QFont(option.font)
        pt = df.pointSizeF()
        df.setPointSizeF(max(9.0, pt if pt > 0 else 9.0))
        w = QFontMetrics(tf).horizontalAdvance(title) + 22
        if desc:
            w += 16 + QFontMetrics(df).horizontalAdvance(desc)
        h = max(25, QFontMetrics(option.font).height() + 8)
        return QSize(w, h)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        title = opt.text
        desc = str(index.data(self.DESC_ROLE) or "")
        opt.text = ""
        style = opt.widget.style() if opt.widget is not None else QApplication.style()
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)

        pal = _resolve_hook("current_palette", current_palette)()
        selected = bool(opt.state & QStyle.StateFlag.State_Selected)
        rect = opt.rect.adjusted(8, 0, -8, 0)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        tf = QFont(opt.font)
        tf.setWeight(QFont.Weight.Normal)
        painter.setFont(tf)
        fg_key = "accent_soft_fg" if selected else "fg"
        painter.setPen(_parse_css_color(pal.get(fg_key), QColor("#FFFFFF")))
        painter.drawText(rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, title)
        if desc:
            title_w = QFontMetrics(tf).horizontalAdvance(title)
            df = QFont(opt.font)
            pt = df.pointSizeF()
            df.setPointSizeF(max(9.0, pt if pt > 0 else 9.0))
            painter.setFont(df)
            dcol = _parse_css_color(
                pal.get("accent_soft_fg" if selected else "muted_fg"),
                QColor("#A4A4AE"),
            )
            if selected:
                dcol.setAlpha(205)
            painter.setPen(dcol)
            desc_rect = QRect(rect.left() + title_w + 10, rect.top(), max(1, rect.width() - title_w - 10), rect.height())
            painter.drawText(desc_rect, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, desc)
        painter.restore()


class _RightAlignedComboBox(QComboBox):
    """82px 紧凑下拉框：收起态文字右对齐（与上方 QSpinBox 四线合一），展开态自动加宽并右缘贴齐。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setProperty("alignRight82", "true")
        self.setFixedWidth(82)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._rich_delegate = _RichComboDelegate(self)
        self.setItemDelegate(self._rich_delegate)

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QStylePainter(self)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        opt = QStyleOptionComboBox()
        self.initStyleOption(opt)
        opt.currentText = ""
        painter.drawComplexControl(QStyle.ComplexControl.CC_ComboBox, opt)

        pal = _resolve_hook("current_palette", current_palette)()
        col_key = "fg" if self.isEnabled() else "disabled_fg"
        painter.setPen(_parse_css_color(pal.get(col_key), QColor("#FFFFFF")))
        painter.setFont(self.font())
        # 与 QSpinBox（border:1px + padding-right:22px）实测数字右缘像素列完全齐平
        txt_rect = QRect(6, 0, max(1, self.width() - 21 - 6), self.height())
        painter.drawText(txt_rect, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, self.currentText())

    def showPopup(self) -> None:  # noqa: N802
        _resolve_hook("style_combo_popup", style_combo_popup)(self)
        v = self.view()
        req_w = 216
        model = self.model()
        opt = QStyleOptionViewItem()
        opt.font = self.font()
        for row in range(self.count()):
            sz = self._rich_delegate.sizeHint(opt, model.index(row, self.modelColumn(), self.rootModelIndex()))
            req_w = max(req_w, sz.width() + 18)
        v.setMinimumWidth(req_w)
        super().showPopup()
        popup = v.window()
        if popup is not None and popup is not self.window():
            pw = max(popup.width(), req_w)
            popup.resize(pw, popup.height())
            tl = self.mapToGlobal(QPoint(0, 0))
            gx = tl.x() + self.width() - pw
            gy = popup.y()
            center = tl + QPoint(self.width() // 2, self.height() // 2)
            scr = QGuiApplication.screenAt(center) or self.screen() or QGuiApplication.primaryScreen()
            if scr is not None:
                avail = scr.availableGeometry()
                gx = max(avail.left(), min(gx, max(avail.left(), avail.right() - pw + 1)))
                gy = max(avail.top(), min(gy, max(avail.top(), avail.bottom() - popup.height() + 1)))
            popup.move(gx, gy)


class _ElidedLabel(QLabel):
    """单行可划选自动省略标签（不折行不撑宽卡片，原生 QLabel 渲染与划选复制）。"""

    def __init__(
        self,
        text: str = "",
        parent: QWidget | None = None,
        *,
        elide_mode: Qt.TextElideMode = Qt.TextElideMode.ElideMiddle,
    ) -> None:
        super().__init__("", parent)
        self._elide_mode = elide_mode
        self._full_text = ""
        self.setTextFormat(Qt.TextFormat.PlainText)
        make_selectable(self)
        self.setWordWrap(False)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setText(text)

    def full_text(self) -> str:
        return self._full_text

    def setText(self, text: str) -> None:  # noqa: N802
        self._full_text = str(text or "")
        self._update_elided()

    def _update_elided(self) -> None:
        avail = self.contentsRect().width()
        if avail > 0:
            shown = self.fontMetrics().elidedText(self._full_text, self._elide_mode, avail)
        else:
            shown = self._full_text
        if super().text() != shown:
            super().setText(shown)

    def _single_line_height(self) -> int:
        m = self.contentsMargins()
        return max(1, self.fontMetrics().height() + m.top() + m.bottom())

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(0, self._single_line_height())

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(0, self._single_line_height())

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._update_elided()

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange, QEvent.Type.ContentsRectChange):
            self._update_elided()
