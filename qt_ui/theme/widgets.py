# qt_ui/theme/widgets.py —— 弹窗定位、下拉壳层、Tooltip 润色与自绘开关/主题遮罩

from __future__ import annotations

from typing import Any
import contextlib
import math

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QObject,
    QPoint,
    QPointF,
    QRectF,
    QSize,
    QVariantAnimation,
    Qt,
    Signal,
)
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QAbstractButton, QComboBox, QFrame, QLabel, QMenu, QWidget

from .palette import (
    FONT_FAMILY_QSS,
    FONT_POINT_SIZE,
    STYLE_METRICS,
    _norm_dpr,
    _parse_css_color,
    _resolve_hook,
    current_palette,
    snap_pen_width,
    snap_px,
    snap_stroke_coord,
)


def place_popup_near(
    popup: QWidget,
    anchor: QWidget,
    *,
    prefer: str = "below",
    align: str = "left",
    gap: int = 2,
) -> QPoint:
    """将弹窗就近贴靠到锚点控件，自动按屏幕可用区域翻转上下方向并钳位边界。"""
    popup.adjustSize()
    pw = max(1, popup.width() or popup.sizeHint().width())
    ph = max(1, popup.height() or popup.sizeHint().height())
    tl = anchor.mapToGlobal(QPoint(0, 0))
    aw = anchor.width()
    ah = anchor.height()
    gx = (tl.x() + aw - pw) if align == "right" else tl.x()
    gy = (tl.y() - ph - gap) if prefer == "above" else (tl.y() + ah + gap)

    center = tl + QPoint(aw // 2, ah // 2)
    scr = QGuiApplication.screenAt(center) or anchor.screen() or QGuiApplication.primaryScreen()
    if scr is not None:
        avail = scr.availableGeometry()
        if prefer == "above":
            if gy < avail.top():
                gy = tl.y() + ah + gap
        else:
            if gy + ph - 1 > avail.bottom():
                gy_above = tl.y() - ph - gap
                if gy_above >= avail.top() or (avail.bottom() - (tl.y() + ah)) < (tl.y() - avail.top()):
                    gy = gy_above
        max_x = max(avail.left(), avail.right() - pw + 1)
        max_y = max(avail.top(), avail.bottom() - ph + 1)
        gx = max(avail.left(), min(gx, max_x))
        gy = max(avail.top(), min(gy, max_y))
    pos = QPoint(gx, gy)
    popup.move(pos)
    return pos


def style_popup_menu(menu: QMenu | None) -> QMenu | None:
    """为 QMenu 启用无边框透明底以消除 Win11 Fusion 下圆角底角残影。"""
    if menu is None:
        return None
    menu.setWindowFlags(
        menu.windowFlags()
        | Qt.WindowType.FramelessWindowHint
        | Qt.WindowType.NoDropShadowWindowHint
    )
    menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
    return menu


_POPUP_NEEDED_FLAGS = (
    Qt.WindowType.Popup
    | Qt.WindowType.FramelessWindowHint
    | Qt.WindowType.NoDropShadowWindowHint
)


_COMBO_SHELL_TRANSPARENT_QSS = (
    'QFrame[comboPopupShell="true"], QWidget[comboPopupShell="true"] '
    '{ background: transparent; background-color: transparent; border: none; padding: 0px; margin: 0px; }'
)


def _apply_combo_shell_attrs(popup: QWidget) -> None:
    if popup.property("comboPopupShell") is not True:
        popup.setProperty("comboPopupShell", True)
    if isinstance(popup, QFrame):
        if popup.frameShape() != QFrame.Shape.NoFrame:
            popup.setFrameShape(QFrame.Shape.NoFrame)
        if popup.lineWidth() != 0:
            popup.setLineWidth(0)
    if not popup.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground):
        popup.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
    if popup.autoFillBackground():
        popup.setAutoFillBackground(False)
    if popup.styleSheet() != _COMBO_SHELL_TRANSPARENT_QSS:
        popup.setStyleSheet(_COMBO_SHELL_TRANSPARENT_QSS)
    if not popup.isVisible() and (popup.windowFlags() & _POPUP_NEEDED_FLAGS) != _POPUP_NEEDED_FLAGS:
        popup.setWindowFlags(popup.windowFlags() | _POPUP_NEEDED_FLAGS)


class _ComboPopupGuard(QObject):
    """保护 QComboBox 弹出容器在 Windows Qt6 展开时不被重置为不透明/带阴影窗口。"""

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        etype = event.type()
        if isinstance(obj, QWidget) and etype in (
            QEvent.Type.Polish,
            QEvent.Type.Show,
            QEvent.Type.WinIdChange,
            QEvent.Type.StyleChange,
        ):
            _apply_combo_shell_attrs(obj)
        return False


def style_combo_popup(combo: QComboBox | None) -> QComboBox | None:
    """统一设置 QComboBox 下拉弹窗宿主为透明无阴影圆角壳。"""
    if combo is None:
        return None
    view = combo.view()
    if view is not None:
        view.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        vp = view.viewport()
        if vp is not None:
            vp.setAutoFillBackground(False)
            vp.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            if vp.styleSheet() != "background: transparent; border: none;":
                vp.setStyleSheet("background: transparent; border: none;")
        popup = view.window()
        if popup is not None and popup is not combo and popup is not combo.window():
            _apply_combo_shell_attrs(popup)
            if not isinstance(popup.findChild(_ComboPopupGuard), _ComboPopupGuard):
                guard = _ComboPopupGuard(popup)
                popup.installEventFilter(guard)
    return combo


def _tooltip_qss(pal: dict[str, str]) -> str:
    bg = pal.get("tooltip_bg", "#26262C")
    fg = pal.get("tooltip_fg", "#FFFFFF")
    bd = pal.get("tooltip_border") or pal.get("raised_border", "#3A3A44")
    r = STYLE_METRICS["radius_md"]
    bw = STYLE_METRICS["border_width"]
    return (
        f"QToolTip, QLabel {{ background-color: {bg}; color: {fg}; "
        f"border: {bw}px solid {bd}; border-radius: {r}px; "
        f"padding: 5px 8px; font-family: {FONT_FAMILY_QSS}; font-size: {FONT_POINT_SIZE}pt; }}"
    )


class _ToolTipPolishFilter(QObject):
    """全局拦截 QTipLabel 启用透明背景、无阴影圆角保护与主题样式（兼容无 app.setStyleSheet 与 offscreen）。"""

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        etype = event.type()
        if etype not in (
            QEvent.Type.Polish,
            QEvent.Type.Show,
            QEvent.Type.WinIdChange,
            QEvent.Type.StyleChange,
            QEvent.Type.PaletteChange,
        ):
            return False
        if not isinstance(obj, QWidget):
            return False
        is_tip = obj.metaObject().className() == "QTipLabel" or (
            isinstance(obj, QLabel)
            and (obj.windowFlags() & Qt.WindowType.WindowType_Mask) == Qt.WindowType.ToolTip
        )
        if not is_tip:
            return False
        if not obj.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground):
            obj.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        if obj.autoFillBackground():
            obj.setAutoFillBackground(False)
        needed = Qt.WindowType.FramelessWindowHint | Qt.WindowType.NoDropShadowWindowHint
        if not obj.isVisible() and (obj.windowFlags() & needed) != needed:
            obj.setWindowFlags(obj.windowFlags() | needed)
        tip_qss = _tooltip_qss(_resolve_hook("current_palette", current_palette, _ORIG_CURRENT_PALETTE, "qt_ui.theme.palette")())
        if obj.styleSheet() != tip_qss:
            obj.setStyleSheet(tip_qss)
        return False


class ToggleSwitch(QAbstractButton):
    """抗锯齿自绘胶囊拨动开关（34×19，兼容 QCheckBox 常用 API 并随主题实时重绘）。"""

    stateChanged = Signal(int)

    def __init__(
        self,
        text_or_parent: str | QWidget | None = "",
        parent: QWidget | None = None,
    ) -> None:
        if isinstance(text_or_parent, QWidget) and parent is None:
            text = ""
            real_parent: QWidget | None = text_or_parent
        else:
            text = "" if text_or_parent is None else str(text_or_parent)
            real_parent = parent
        super().__init__(real_parent)
        self.setText(text)
        self.setCheckable(True)
        self.setFixedSize(34, 19)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.toggled.connect(self._emit_state_changed)

    def _emit_state_changed(self, checked: bool) -> None:
        self.stateChanged.emit(int(Qt.CheckState.Checked.value if checked else Qt.CheckState.Unchecked.value))

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(34, 19)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(34, 19)

    def checkState(self) -> Qt.CheckState:  # noqa: N802
        return Qt.CheckState.Checked if self.isChecked() else Qt.CheckState.Unchecked

    def setCheckState(self, state: Qt.CheckState) -> None:  # noqa: N802
        self.setChecked(state != Qt.CheckState.Unchecked)

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() in (
            QEvent.Type.StyleChange,
            QEvent.Type.PaletteChange,
            QEvent.Type.EnabledChange,
        ):
            self.update()

    def enterEvent(self, event) -> None:  # noqa: N802
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:  # noqa: N802
        super().leaveEvent(event)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        pal = _resolve_hook("current_palette", current_palette, _ORIG_CURRENT_PALETTE, "qt_ui.theme.palette")()
        painter = _resolve_hook("QPainter", QPainter, _ORIG_QPAINTER)(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if not self.isEnabled():
            painter.setOpacity(0.45)

        dpr = _norm_dpr(self.devicePixelRatioF())
        w = float(self.width())
        h = float(self.height())
        pen_w = snap_pen_width(1.5, dpr)
        pad = max(1.0, pen_w * 0.5)
        x1 = snap_stroke_coord(pad, pen_w, dpr)
        y1 = snap_stroke_coord(pad, pen_w, dpr)
        x2 = snap_stroke_coord(max(pad + 2.0, w - pad), pen_w, dpr)
        y2 = snap_stroke_coord(max(pad + 2.0, h - pad), pen_w, dpr)
        track = QRectF(x1, y1, max(2.0, x2 - x1), max(2.0, y2 - y1))
        radius = track.height() * 0.5
        checked = self.isChecked()
        hovered = self.underMouse() and self.isEnabled()

        if checked:
            key = "accent_pressed" if self.isDown() else ("accent_hover" if hovered else "accent")
            fill = _parse_css_color(pal.get(key), QColor("#2F6FE4"))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(fill)
            painter.drawRoundedRect(track, radius, radius)
            if self.hasFocus():
                focus_col = _parse_css_color(pal.get("fg"), QColor("#FFFFFF"))
                painter.setPen(QPen(focus_col, pen_w))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(track, radius, radius)
            thumb_col = _parse_css_color(pal.get("accent_fg"), QColor("#FFFFFF"))
            thumb_d = snap_px(max(6.0, track.height() - 5.0), dpr)
            cx = track.right() - radius
        else:
            bd_key = "accent" if self.hasFocus() else "ctrl_border"
            bd_col = _parse_css_color(pal.get(bd_key), QColor(140, 140, 150))
            painter.setPen(QPen(bd_col, pen_w))
            if hovered:
                hover_col = _parse_css_color(pal.get("subtle_hover"), QColor(128, 128, 140, 40))
                hover_col.setAlpha(min(hover_col.alpha(), 110))
                painter.setBrush(hover_col)
            else:
                painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(track, radius, radius)
            thumb_col = _parse_css_color(pal.get("muted_fg"), QColor("#888890"))
            thumb_d = snap_px(max(6.0, track.height() - 6.0), dpr)
            cx = track.left() + radius

        cy = track.center().y()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(thumb_col)
        painter.drawEllipse(QPointF(cx, cy), thumb_d * 0.5, thumb_d * 0.5)
        painter.end()


class ThemeRevealOverlay(QWidget):
    """NipaPlay 风格圆形扩散主题过渡遮罩（保留旧截图 DPR，零闪跳覆盖并平滑揭开新主题）。"""

    finished = Signal()

    def __init__(
        self,
        parent: QWidget,
        old_pixmap: QPixmap,
        origin: QPoint | QPointF,
        *,
        duration_ms: int = 300,
    ) -> None:
        super().__init__(parent)
        self._pixmap = QPixmap(old_pixmap)
        self._origin = QPointF(origin)
        self._radius: float = 0.0
        self._closed: bool = False

        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setGeometry(parent.rect())

        w = float(max(1, parent.width()))
        h = float(max(1, parent.height()))
        ox = float(self._origin.x())
        oy = float(self._origin.y())
        max_r = max(
            math.hypot(ox - 0.0, oy - 0.0),
            math.hypot(ox - w, oy - 0.0),
            math.hypot(ox - 0.0, oy - h),
            math.hypot(ox - w, oy - h),
        )
        self._max_radius = max(1.0, max_r)

        self._anim = QVariantAnimation(self)
        self._anim.setDuration(max(1, int(duration_ms)))
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(self._max_radius)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.valueChanged.connect(self._on_anim_value)
        self._anim.finished.connect(self._on_anim_finished)

    def start(self) -> None:
        if self._closed:
            return
        self._radius = 0.0
        self.raise_()
        self.show()
        self.update()
        self._anim.start()

    def cancel(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(RuntimeError):
            self._anim.stop()
        with contextlib.suppress(RuntimeError):
            self.hide()
            self.deleteLater()

    def _on_anim_value(self, val: Any) -> None:
        if self._closed:
            return
        self._radius = max(0.0, float(val))
        self.update()

    def _on_anim_finished(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(RuntimeError):
            self.hide()
            self.deleteLater()
        self.finished.emit()

    def paintEvent(self, _event) -> None:  # noqa: N802
        if self._closed or self._pixmap.isNull():
            return
        w = float(self.width())
        h = float(self.height())
        if w <= 0.0 or h <= 0.0:
            return
        painter = _resolve_hook("QPainter", QPainter, _ORIG_QPAINTER)(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        path = QPainterPath()
        path.setFillRule(Qt.FillRule.OddEvenFill)
        path.addRect(QRectF(0.0, 0.0, w, h))
        r = max(0.0, self._radius)
        if r > 0.0:
            path.addEllipse(self._origin, r, r)
        painter.setClipPath(path)
        painter.drawPixmap(0, 0, self._pixmap)
        painter.end()


_ORIG_QPAINTER = QPainter
_ORIG_CURRENT_PALETTE = current_palette
