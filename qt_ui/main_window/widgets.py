# qt_ui/main_window/widgets.py —— 播控栏自适应折行布局与紧凑倍速下拉框

from __future__ import annotations

from PySide6.QtCore import QEvent, QPoint, QRect, QSize, QTimer, Qt, Signal
from PySide6.QtGui import QContextMenuEvent, QGuiApplication, QWheelEvent
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QLabel,
    QLayout,
    QLayoutItem,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from qt_ui.theme import DARK_PALETTE, repolish, style_combo_popup

from .helpers import _mk_label, _resolve_hook


class _TransportFlowLayout(QLayout):
    """播控栏自适应折行布局：宽屏保持 100% 单行且尾控件贴右，窄屏整洁折行防截断。"""

    def __init__(self, parent: QWidget | None = None, spacing: int = 6) -> None:
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._tail_item: QLayoutItem | None = None
        self._separators: set[int] = set()
        self._keep_next: set[int] = set()
        self._spacing = max(0, int(spacing))
        self.setContentsMargins(2, 0, 2, 0)

    def addItem(self, item: QLayoutItem) -> None:  # noqa: N802
        self._items.append(item)

    def add_widget(
        self,
        widget: QWidget,
        *,
        separator: bool = False,
        keep_with_next: bool = False,
        tail: bool = False,
    ) -> None:
        self.addWidget(widget)
        if tail:
            if self._items and self._items[-1].widget() is widget:
                self._tail_item = self._items.pop()
            return
        idx = len(self._items) - 1
        if idx >= 0:
            if separator:
                self._separators.add(idx)
            if keep_with_next:
                self._keep_next.add(idx)

    def count(self) -> int:
        return len(self._items) + (1 if self._tail_item is not None else 0)

    def itemAt(self, index: int) -> QLayoutItem | None:  # noqa: N802
        if 0 <= index < len(self._items):
            return self._items[index]
        if index == len(self._items) and self._tail_item is not None:
            return self._tail_item
        return None

    def takeAt(self, index: int) -> QLayoutItem | None:  # noqa: N802
        if 0 <= index < len(self._items):
            self._separators.discard(index)
            self._keep_next.discard(index)
            return self._items.pop(index)
        if index == len(self._items) and self._tail_item is not None:
            it = self._tail_item
            self._tail_item = None
            return it
        return None

    def expandingDirections(self) -> Qt.Orientation:  # noqa: N802
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        return self._do_layout(QRect(0, 0, max(1, width), 0), test_only=True)

    def setGeometry(self, rect: QRect) -> None:  # noqa: N802
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def _item_size(self, item: QLayoutItem, idx: int | None = None) -> QSize:
        sz = item.sizeHint()
        if idx in self._separators:
            return QSize(max(1, sz.width()), max(16, sz.height()))
        return sz

    def sizeHint(self) -> QSize:  # noqa: N802
        sp = self._spacing
        w = 0
        h = 0
        for i, item in enumerate(self._items):
            sz = self._item_size(item, i)
            w += sz.width() + (sp if i > 0 else 0)
            h = max(h, sz.height())
        if self._tail_item is not None:
            tsz = self._tail_item.sizeHint()
            w += (sp if self._items else 0) + tsz.width()
            h = max(h, tsz.height())
        m = self.contentsMargins()
        return QSize(w + m.left() + m.right(), h + m.top() + m.bottom())

    def minimumSize(self) -> QSize:  # noqa: N802
        max_w = 0
        max_h = 0
        for i, item in enumerate(self._items):
            sz = self._item_size(item, i)
            max_w = max(max_w, sz.width())
            max_h = max(max_h, sz.height())
        if self._tail_item is not None:
            tsz = self._tail_item.sizeHint()
            max_w = max(max_w, tsz.width())
            max_h = max(max_h, tsz.height())
        m = self.contentsMargins()
        return QSize(max_w + m.left() + m.right(), max_h + m.top() + m.bottom())

    def _do_layout(self, rect: QRect, *, test_only: bool) -> int:
        m = self.contentsMargins()
        eff = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        sp = self._spacing
        max_w = max(1, eff.width())

        chunks: list[list[tuple[int, QLayoutItem, QSize]]] = []
        i = 0
        while i < len(self._items):
            grp = [(i, self._items[i], self._item_size(self._items[i], i))]
            while i in self._keep_next and (i + 1) < len(self._items):
                i += 1
                grp.append((i, self._items[i], self._item_size(self._items[i], i)))
            chunks.append(grp)
            i += 1

        lines: list[list[tuple[int, QLayoutItem, QSize]]] = []
        cur_line: list[tuple[int, QLayoutItem, QSize]] = []
        cur_w = 0
        hidden_seps: list[QLayoutItem] = []

        for grp in chunks:
            is_sep_only = len(grp) == 1 and grp[0][0] in self._separators
            if is_sep_only and not cur_line:
                hidden_seps.append(grp[0][1])
                continue
            grp_w = sum(sz.width() for _, _, sz in grp) + sp * max(0, len(grp) - 1)
            need_w = grp_w if not cur_line else cur_w + sp + grp_w
            if cur_line and need_w > max_w:
                if cur_line[-1][0] in self._separators:
                    hidden_seps.append(cur_line.pop()[1])
                lines.append(cur_line)
                if is_sep_only:
                    hidden_seps.append(grp[0][1])
                    cur_line = []
                    cur_w = 0
                else:
                    cur_line = list(grp)
                    cur_w = grp_w
            else:
                cur_line.extend(grp)
                cur_w = need_w

        if cur_line:
            if cur_line[-1][0] in self._separators:
                hidden_seps.append(cur_line.pop()[1])
            if cur_line:
                lines.append(cur_line)

        tail_placed_on_last = False
        tail_sz = self._tail_item.sizeHint() if self._tail_item is not None else QSize()
        if self._tail_item is not None:
            if lines:
                last_w = sum(sz.width() for _, _, sz in lines[-1]) + sp * max(0, len(lines[-1]) - 1)
                if last_w + sp + tail_sz.width() <= max_w:
                    tail_placed_on_last = True
            if not tail_placed_on_last:
                lines.append([])

        y = eff.y()
        row_sp = max(4, sp - 1)
        for li, line in enumerate(lines):
            is_last = li == len(lines) - 1
            items_h = max((sz.height() for _, _, sz in line), default=0)
            row_h = max(items_h, tail_sz.height()) if (is_last and self._tail_item is not None) else items_h
            row_h = max(1, row_h)
            if not test_only:
                x = eff.x()
                for idx, item, sz in line:
                    if idx in self._separators:
                        w_sep = item.widget()
                        if w_sep is not None and w_sep.isHidden():
                            w_sep.setVisible(True)
                    w = min(sz.width(), max_w)
                    h = min(sz.height(), row_h) if idx not in self._separators else max(16, row_h - 6)
                    iy = y + (row_h - h) // 2
                    item.setGeometry(QRect(x, iy, w, h))
                    x += w + sp
                if is_last and self._tail_item is not None:
                    tw = min(tail_sz.width(), max_w)
                    th = tail_sz.height()
                    tx = max(eff.x(), eff.right() - tw + 1)
                    ty = y + (row_h - th) // 2
                    self._tail_item.setGeometry(QRect(tx, ty, tw, th))
            y += row_h + row_sp

        if not test_only:
            for sep_item in hidden_seps:
                w_sep = sep_item.widget()
                if w_sep is not None and not w_sep.isHidden():
                    w_sep.setVisible(False)
                sep_item.setGeometry(QRect(eff.x(), eff.y(), 0, 0))

        total_h = (y - row_sp - eff.y()) if lines else 0
        return total_h + m.top() + m.bottom()


class _CompactSpeedComboBox(QComboBox):
    """78px 紧凑倍速下拉框：兼顾上游紧凑观感与 150% DPI 下 0.25x 完整无截断，展开时放宽列表。"""

    def __init__(self, parent: QWidget | None = None, *, fixed_w: int = 78, popup_min_w: int = 88) -> None:
        super().__init__(parent)
        self._fixed_w = max(56, int(fixed_w))
        self._popup_min_w = max(self._fixed_w, int(popup_min_w))
        self.setProperty("compactSpeed", "true")
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(5)
        self.setFixedWidth(self._fixed_w)
        _resolve_hook("style_combo_popup", style_combo_popup)(self)

    def sizeHint(self) -> QSize:  # noqa: N802
        sz = super().sizeHint()
        return QSize(self._fixed_w, sz.height())

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        sz = super().minimumSizeHint()
        return QSize(self._fixed_w, sz.height())

    def showPopup(self) -> None:  # noqa: N802
        _resolve_hook("style_combo_popup", style_combo_popup)(self)
        v = self.view()
        if v is not None:
            v.setMinimumWidth(self._popup_min_w)
        super().showPopup()


class _AudioSpeakerButton(QPushButton):
    """底部播控栏 30px 紧凑喇叭按钮：左键静音、悬停/右键展开竖向音量浮层、滚轮微调。"""

    hover_entered = Signal()
    hover_left = Signal()
    popup_toggle_requested = Signal()
    wheel_step = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__("", parent)
        self.setProperty("audioBtn", "true")
        self.setProperty("audioState", "active")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFixedWidth(32)
        self.setIconSize(QSize(15, 15))
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def enterEvent(self, event: QEvent) -> None:  # noqa: N802
        super().enterEvent(event)
        if self.isEnabled():
            self.hover_entered.emit()

    def leaveEvent(self, event: QEvent) -> None:  # noqa: N802
        super().leaveEvent(event)
        self.hover_left.emit()

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:  # noqa: N802
        if self.isEnabled():
            self.popup_toggle_requested.emit()
        event.accept()

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        if not self.isEnabled():
            event.ignore()
            return
        dy = event.angleDelta().y()
        if dy != 0:
            self.wheel_step.emit(1 if dy > 0 else -1)
            event.accept()
            return
        super().wheelEvent(event)


class _VolumeSlider(QSlider):
    """竖向音量滑块：滚轮统一走 ±5% 状态机（与喇叭按钮、浮层背景完全一致）。"""

    wheel_step = Signal(int)

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        dy = event.angleDelta().y()
        if dy != 0:
            self.wheel_step.emit(1 if dy > 0 else -1)
            event.accept()
            return
        super().wheelEvent(event)


class _VolumePopup(QWidget):
    """无焦点夺取的竖向圆角音量浮层（悬停/右键弹出，不挡快捷键，零直角泄露）。"""

    slider_value_changed = Signal(int)
    slider_released = Signal()
    wheel_step = Signal(int)
    hover_entered = Signal()
    hover_left = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            parent,
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.NoDropShadowWindowHint
            | Qt.WindowType.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._syncing = False
        self._palette: dict[str, str] = dict(DARK_PALETTE)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._card = QFrame(self)
        self._card.setProperty("volPopupCard", "true")
        self._card.setFixedWidth(48)
        card_lay = QVBoxLayout(self._card)
        card_lay.setContentsMargins(5, 8, 5, 10)
        card_lay.setSpacing(6)
        card_lay.setAlignment(Qt.AlignmentFlag.AlignHCenter)

        self.pct_label: QLabel = _mk_label("80%", monospace=True)
        self.pct_label.setParent(self._card)
        self.pct_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.pct_label.setFixedWidth(38)
        card_lay.addWidget(self.pct_label, 0, Qt.AlignmentFlag.AlignHCenter)

        self.slider = _VolumeSlider(Qt.Orientation.Vertical, self._card)
        self.slider.setRange(0, 100)
        self.slider.setValue(80)
        self.slider.setSingleStep(5)
        self.slider.setPageStep(10)
        self.slider.setFixedSize(22, 92)
        self.slider.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.slider.setProperty("volState", "active")
        self.slider.valueChanged.connect(self._on_slider_changed)
        self.slider.sliderReleased.connect(self.slider_released.emit)
        self.slider.wheel_step.connect(self.wheel_step.emit)
        card_lay.addWidget(self.slider, 0, Qt.AlignmentFlag.AlignHCenter)

        root.addWidget(self._card)
        self.adjustSize()

    def _on_slider_changed(self, value: int) -> None:
        if self._syncing:
            return
        self.slider_value_changed.emit(int(value))

    def sync_visual(self, *, display_vol: int, muted: bool, auto_muted: bool, pal: dict[str, str]) -> None:
        self._palette = dict(pal)
        state = "muted" if muted else ("autoMuted" if auto_muted else "active")
        self._syncing = True
        try:
            self.slider.setValue(max(0, min(100, int(display_vol))))
        finally:
            self._syncing = False
        self.pct_label.setText(f"{max(0, min(100, int(display_vol)))}%")
        self.pct_label.setProperty("muted", "true" if muted else "false")
        repolish(self.pct_label)
        self.slider.setProperty("volState", state)
        repolish(self.slider)
        repolish(self._card)

    def show_above(self, anchor: QWidget) -> None:
        self.adjustSize()
        sz = self.sizeHint()
        top_left = anchor.mapToGlobal(QPoint(0, 0))
        x = top_left.x() + (anchor.width() - sz.width()) // 2
        y = top_left.y() - sz.height() - 6
        scr = QGuiApplication.screenAt(top_left) or QGuiApplication.primaryScreen()
        if scr is not None:
            avail = scr.availableGeometry()
            x = max(avail.left() + 4, min(x, avail.right() - sz.width() - 4))
            if y < avail.top() + 4:
                y = top_left.y() + anchor.height() + 6
        self.move(x, y)
        self.show()
        self.raise_()

    def is_dragging(self) -> bool:
        return bool(self.slider.isSliderDown())

    def enterEvent(self, event: QEvent) -> None:  # noqa: N802
        super().enterEvent(event)
        self.hover_entered.emit()

    def leaveEvent(self, event: QEvent) -> None:  # noqa: N802
        super().leaveEvent(event)
        self.hover_left.emit()

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        dy = event.angleDelta().y()
        if dy != 0:
            self.wheel_step.emit(1 if dy > 0 else -1)
            event.accept()
            return
        super().wheelEvent(event)
