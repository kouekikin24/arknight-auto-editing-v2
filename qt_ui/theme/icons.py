# qt_ui/theme/icons.py —— 矢量自绘图标与 QPixmap 缓存管理

from __future__ import annotations

from typing import Any
import base64
import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QCursor,
    QGuiApplication,
    QIcon,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
)

from .palette import (
    _parse_css_color,
    _resolve_hook,
    snap_pen_width,
    snap_px,
    snap_stroke_coord,
)


_VECTOR_ICON_CACHE: dict[tuple[str, str, int, float], QPixmap] = {}


def _clear_vector_icon_cache() -> None:
    """应用退出或销毁前清理模块级矢量图标 QPixmap 缓存。"""
    _VECTOR_ICON_CACHE.clear()


def _ensure_vector_icon_cache_cleanup(app: Any = None) -> None:
    """为 Qt 应用实例绑定 aboutToQuit 清理矢量图标缓存（幂等）。"""
    target = app if app is not None else QGuiApplication.instance()
    if target is None or not hasattr(target, "aboutToQuit"):
        return
    if not getattr(target, "_vector_icon_cache_bound", False):
        target.aboutToQuit.connect(_clear_vector_icon_cache)
        setattr(target, "_vector_icon_cache_bound", True)


def _effective_icon_dpr(dpr: float | None = None) -> float:
    if dpr is not None:
        try:
            d = float(dpr)
        except (TypeError, ValueError):
            d = 0.0
        if math.isfinite(d) and d > 0.0:
            return max(1.0, d)
    dpr_vals = [
        float(s.devicePixelRatio())
        for s in (QGuiApplication.screens() or ())
        if callable(getattr(s, "devicePixelRatio", None))
    ]
    if not dpr_vals:
        scr = QGuiApplication.primaryScreen()
        if scr is not None and callable(getattr(scr, "devicePixelRatio", None)):
            dpr_vals.append(float(scr.devicePixelRatio()))
    return max(1.0, max(dpr_vals, default=1.0))


def vector_icon(kind: str, color: str | QColor, size: int = 12, *, dpr: float | None = None) -> QIcon:
    """用 QPainter 绘制高分矢量图标（按 DPR 对齐物理像素并缓存 QPixmap）。"""
    sz = max(8, int(size))
    eff_dpr = _effective_icon_dpr(dpr)
    col = QColor(color) if not isinstance(color, QColor) else color
    cache_key = (kind, col.name(QColor.NameFormat.HexArgb), sz, round(eff_dpr, 3))
    cached_pm = _VECTOR_ICON_CACHE.get(cache_key)
    if cached_pm is not None:
        return QIcon(cached_pm)

    px_sz = max(1, math.ceil(sz * eff_dpr))
    pm = QPixmap(px_sz, px_sz)
    pm.fill(Qt.GlobalColor.transparent)
    pm.setDevicePixelRatio(eff_dpr)

    painter = _resolve_hook("QPainter", QPainter, _ORIG_QPAINTER)(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
    s = float(sz)

    if kind == "app_icon":
        pw = snap_pen_width(max(1.0, s * 0.08), eff_dpr)
        half = pw * 0.5
        bg_path = QPainterPath()
        bg_path.addRoundedRect(QRectF(half, half, s - pw, s - pw), s * 0.22, s * 0.22)
        painter.fillPath(bg_path, QColor("#12161D"))
        painter.setPen(QPen(col, pw))
        painter.drawPath(bg_path)
        tri = QPolygonF([
            QPointF(s * 0.34, s * 0.26),
            QPointF(s * 0.74, s * 0.50),
            QPointF(s * 0.34, s * 0.74),
        ])
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(col)
        painter.drawPolygon(tri)
    elif kind in ("play", "tri"):
        tri = QPolygonF([
            QPointF(s * 0.26, s * 0.16),
            QPointF(s * 0.82, s * 0.50),
            QPointF(s * 0.26, s * 0.84),
        ])
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(col)
        painter.drawPolygon(tri)
    elif kind in ("pause", "bars"):
        bw = snap_px(max(1.6, s * 0.20), eff_dpr)
        bh = snap_px(s * 0.66, eff_dpr)
        y0 = snap_px((s - bh) * 0.5, eff_dpr)
        x1 = snap_px(s * 0.22, eff_dpr)
        x2 = snap_px(s * 0.58, eff_dpr)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(col)
        painter.drawRoundedRect(QRectF(x1, y0, bw, bh), 1.0, 1.0)
        painter.drawRoundedRect(QRectF(x2, y0, bw, bh), 1.0, 1.0)
    elif kind == "prev":
        tri = QPolygonF([
            QPointF(s * 0.76, s * 0.18),
            QPointF(s * 0.24, s * 0.50),
            QPointF(s * 0.76, s * 0.82),
        ])
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(col)
        painter.drawPolygon(tri)
    elif kind == "next":
        tri = QPolygonF([
            QPointF(s * 0.24, s * 0.18),
            QPointF(s * 0.76, s * 0.50),
            QPointF(s * 0.24, s * 0.82),
        ])
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(col)
        painter.drawPolygon(tri)
    elif kind == "trash":
        pw = snap_pen_width(max(1.1, s * 0.10), eff_dpr)
        pen = QPen(col, pw, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        y_lid = snap_stroke_coord(s * 0.28, pw, eff_dpr)
        y_top = snap_stroke_coord(s * 0.16, pw, eff_dpr)
        x_hl = snap_stroke_coord(s * 0.38, pw, eff_dpr)
        x_hr = snap_stroke_coord(s * 0.62, pw, eff_dpr)
        bx1 = snap_stroke_coord(s * 0.26, pw, eff_dpr)
        bx2 = snap_stroke_coord(s * 0.74, pw, eff_dpr)
        by2 = snap_stroke_coord(s * 0.86, pw, eff_dpr)
        x_rl = snap_stroke_coord(s * 0.42, pw, eff_dpr)
        x_rr = snap_stroke_coord(s * 0.58, pw, eff_dpr)
        ry1 = snap_px(s * 0.42, eff_dpr)
        ry2 = snap_px(s * 0.72, eff_dpr)
        painter.drawLine(QPointF(snap_px(s * 0.18, eff_dpr), y_lid), QPointF(snap_px(s * 0.82, eff_dpr), y_lid))
        painter.drawLine(QPointF(x_hl, y_top), QPointF(x_hr, y_top))
        painter.drawLine(QPointF(x_hl, y_top), QPointF(x_hl, y_lid))
        painter.drawLine(QPointF(x_hr, y_top), QPointF(x_hr, y_lid))
        painter.drawRoundedRect(QRectF(bx1, y_lid, max(1.0, bx2 - bx1), max(1.0, by2 - y_lid)), 1.2, 1.2)
        painter.drawLine(QPointF(x_rl, ry1), QPointF(x_rl, ry2))
        painter.drawLine(QPointF(x_rr, ry1), QPointF(x_rr, ry2))
    elif kind == "reset":
        pw = snap_pen_width(max(1.2, s * 0.11), eff_dpr)
        pen = QPen(col, pw, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        arc_l = snap_stroke_coord(s * 0.18, pw, eff_dpr)
        arc_r = snap_stroke_coord(s * 0.82, pw, eff_dpr)
        arc_rect = QRectF(arc_l, arc_l, max(1.0, arc_r - arc_l), max(1.0, arc_r - arc_l))
        painter.drawArc(arc_rect, 140 * 16, -290 * 16)
        tx = snap_stroke_coord(s * 0.255, pw, eff_dpr)
        ty = snap_stroke_coord(s * 0.294, pw, eff_dpr)
        tip = QPointF(tx, ty)
        painter.drawLine(tip, QPointF(tx, snap_px(s * 0.12, eff_dpr)))
        painter.drawLine(tip, QPointF(snap_px(s * 0.44, eff_dpr), ty))
    elif kind == "swap":
        pw = snap_pen_width(max(1.2, s * 0.11), eff_dpr)
        pen = QPen(col, pw, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        xl = snap_px(s * 0.18, eff_dpr)
        xr = snap_px(s * 0.82, eff_dpr)
        yu = snap_stroke_coord(s * 0.36, pw, eff_dpr)
        yd = snap_stroke_coord(s * 0.64, pw, eff_dpr)
        painter.drawLine(QPointF(xl, yu), QPointF(xr, yu))
        painter.drawLine(QPointF(xr, yu), QPointF(snap_px(s * 0.64, eff_dpr), snap_px(s * 0.18, eff_dpr)))
        painter.drawLine(QPointF(xr, yd), QPointF(xl, yd))
        painter.drawLine(QPointF(xl, yd), QPointF(snap_px(s * 0.36, eff_dpr), snap_px(s * 0.82, eff_dpr)))
    elif kind == "arrow_up":
        pw = snap_pen_width(max(1.3, s * 0.14), eff_dpr)
        pen = QPen(col, pw, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        cx = snap_stroke_coord(s * 0.50, pw, eff_dpr)
        y_bot = snap_px(s * 0.82, eff_dpr)
        y_top = snap_px(s * 0.20, eff_dpr)
        painter.drawLine(QPointF(cx, y_bot), QPointF(cx, y_top))
        painter.drawLine(QPointF(cx, y_top), QPointF(snap_px(s * 0.24, eff_dpr), snap_px(s * 0.46, eff_dpr)))
        painter.drawLine(QPointF(cx, y_top), QPointF(snap_px(s * 0.76, eff_dpr), snap_px(s * 0.46, eff_dpr)))
    elif kind == "arrow_down":
        pw = snap_pen_width(max(1.3, s * 0.14), eff_dpr)
        pen = QPen(col, pw, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        cx = snap_stroke_coord(s * 0.50, pw, eff_dpr)
        y_top = snap_px(s * 0.18, eff_dpr)
        y_bot = snap_px(s * 0.80, eff_dpr)
        painter.drawLine(QPointF(cx, y_top), QPointF(cx, y_bot))
        painter.drawLine(QPointF(cx, y_bot), QPointF(snap_px(s * 0.24, eff_dpr), snap_px(s * 0.54, eff_dpr)))
        painter.drawLine(QPointF(cx, y_bot), QPointF(snap_px(s * 0.76, eff_dpr), snap_px(s * 0.54, eff_dpr)))
    elif kind == "chev_down":
        pw = snap_pen_width(max(1.3, s * 0.13), eff_dpr)
        pen = QPen(col, pw, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawLine(QPointF(s * 0.22, s * 0.36), QPointF(s * 0.50, s * 0.66))
        painter.drawLine(QPointF(s * 0.50, s * 0.66), QPointF(s * 0.78, s * 0.36))
    elif kind == "chev_right":
        pw = snap_pen_width(max(1.3, s * 0.13), eff_dpr)
        pen = QPen(col, pw, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawLine(QPointF(s * 0.36, s * 0.22), QPointF(s * 0.66, s * 0.50))
        painter.drawLine(QPointF(s * 0.66, s * 0.50), QPointF(s * 0.36, s * 0.78))
    elif kind == "eyedropper":
        pw = snap_pen_width(max(1.15, s * 0.095), eff_dpr)
        painter.save()
        painter.translate(s * 0.50, s * 0.50)
        painter.rotate(-45.0)
        # 胶帽（右上实心圆头）与中间护圈
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(col)
        painter.drawRoundedRect(QRectF(s * 0.14, -s * 0.12, s * 0.30, s * 0.24), s * 0.11, s * 0.11)
        painter.drawRoundedRect(QRectF(s * 0.09, -s * 0.19, s * 0.085, s * 0.38), s * 0.04, s * 0.04)
        # 玻璃管身与细尖滴口（左下空心描边，辨识度高）
        pen = QPen(col, pw, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        tube = QPainterPath()
        tube.moveTo(s * 0.10, -s * 0.095)
        tube.lineTo(-s * 0.24, -s * 0.095)
        tube.lineTo(-s * 0.41, 0.0)
        tube.lineTo(-s * 0.24, s * 0.095)
        tube.lineTo(s * 0.10, s * 0.095)
        painter.drawPath(tube)
        painter.restore()
    elif kind == "export_whole":
        pw = snap_pen_width(max(1.15, s * 0.10), eff_dpr)
        pen = QPen(col, pw, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        x1 = snap_stroke_coord(s * 0.12, pw, eff_dpr)
        y1 = snap_stroke_coord(s * 0.19, pw, eff_dpr)
        x2 = snap_stroke_coord(s * 0.88, pw, eff_dpr)
        y2 = snap_stroke_coord(s * 0.81, pw, eff_dpr)
        painter.drawRoundedRect(QRectF(x1, y1, max(1.0, x2 - x1), max(1.0, y2 - y1)), 1.8, 1.8)
        tri = QPolygonF([
            QPointF(s * 0.41, s * 0.35),
            QPointF(s * 0.68, s * 0.50),
            QPointF(s * 0.41, s * 0.65),
        ])
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(col)
        painter.drawPolygon(tri)
    elif kind == "export_segments":
        bw = max(1, round(s * 0.19 * eff_dpr)) / eff_dpr
        gap = max(1, round(s * 0.13 * eff_dpr)) / eff_dpr
        bh = snap_px(s * 0.62, eff_dpr)
        y0 = snap_px((s - bh) * 0.5, eff_dpr)
        x0 = snap_px((s - (3.0 * bw + 2.0 * gap)) * 0.5, eff_dpr)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(col)
        for i in range(3):
            bx = x0 + i * (bw + gap)
            painter.drawRoundedRect(QRectF(bx, y0, bw, bh), 1.2, 1.2)
    elif kind in ("vol_high", "vol_low", "vol_mute", "vol_pause2a"):
        # 喇叭主体（实心多边形 + 像素对齐，14–16px 在 1.0x–2.0x DPR 锐利不发虚）
        body = QPolygonF([
            QPointF(snap_px(s * 0.12, eff_dpr), snap_px(s * 0.37, eff_dpr)),
            QPointF(snap_px(s * 0.31, eff_dpr), snap_px(s * 0.37, eff_dpr)),
            QPointF(snap_px(s * 0.53, eff_dpr), snap_px(s * 0.19, eff_dpr)),
            QPointF(snap_px(s * 0.53, eff_dpr), snap_px(s * 0.81, eff_dpr)),
            QPointF(snap_px(s * 0.31, eff_dpr), snap_px(s * 0.63, eff_dpr)),
            QPointF(snap_px(s * 0.12, eff_dpr), snap_px(s * 0.63, eff_dpr)),
        ])
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(col)
        painter.drawPolygon(body)
        if kind == "vol_mute":
            pw = snap_pen_width(max(1.25, s * 0.10), eff_dpr)
            pen = QPen(col, pw, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawLine(QPointF(s * 0.67, s * 0.36), QPointF(s * 0.90, s * 0.64))
            painter.drawLine(QPointF(s * 0.90, s * 0.36), QPointF(s * 0.67, s * 0.64))
        elif kind == "vol_pause2a":
            bw = max(1, round(s * 0.105 * eff_dpr)) / eff_dpr
            gap = max(1, round(s * 0.085 * eff_dpr)) / eff_dpr
            bh = snap_px(s * 0.36, eff_dpr)
            y0 = snap_px((s - bh) * 0.5, eff_dpr)
            x0 = snap_px(s * 0.66, eff_dpr)
            painter.drawRoundedRect(QRectF(x0, y0, bw, bh), 0.7, 0.7)
            painter.drawRoundedRect(QRectF(x0 + bw + gap, y0, bw, bh), 0.7, 0.7)
        else:
            pw = snap_pen_width(max(1.2, s * 0.092), eff_dpr)
            pen = QPen(col, pw, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            r1 = s * 0.17
            painter.drawArc(QRectF(s * 0.52 - r1, s * 0.50 - r1, r1 * 2, r1 * 2), -45 * 16, 90 * 16)
            if kind == "vol_high":
                r2 = s * 0.33
                painter.drawArc(QRectF(s * 0.52 - r2, s * 0.50 - r2, r2 * 2, r2 * 2), -48 * 16, 96 * 16)

    painter.end()
    _VECTOR_ICON_CACHE[cache_key] = pm
    _resolve_hook("_ensure_vector_icon_cache_cleanup", _ensure_vector_icon_cache_cleanup, _ORIG__ENSURE_VECTOR_ICON_CACHE_CLEANUP)()
    return QIcon(pm)


def eyedropper_cursor(size: int = 24, *, dpr: float | None = None) -> QCursor:
    """生成高对比度双描边吸管光标（深浅背景通吃，热点精准对准左下针尖）。"""
    s = max(16, int(size))
    hot_x = 3
    hot_y = s - 4
    eff_dpr = _effective_icon_dpr(dpr)
    cache_key = ("__cursor_eyedropper__", "dual", s, round(eff_dpr, 3))
    cached = _VECTOR_ICON_CACHE.get(cache_key)
    if cached is not None:
        return QCursor(cached, hot_x, hot_y)

    pm = QPixmap(max(1, round(s * eff_dpr)), max(1, round(s * eff_dpr)))
    pm.setDevicePixelRatio(eff_dpr)
    pm.fill(Qt.GlobalColor.transparent)
    painter_cls = _resolve_hook("QPainter", QPainter, _ORIG_QPAINTER)
    painter = painter_cls(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.translate(float(hot_x) + 0.5, float(hot_y) + 0.5)
    painter.rotate(-45.0)

    tube = QPainterPath()
    tube.moveTo(0.0, 0.0)
    tube.lineTo(s * 0.17, -s * 0.095)
    tube.lineTo(s * 0.56, -s * 0.095)
    tube.lineTo(s * 0.56, s * 0.095)
    tube.lineTo(s * 0.17, s * 0.095)
    tube.closeSubpath()

    collar = QRectF(s * 0.52, -s * 0.20, s * 0.095, s * 0.40)
    bulb = QRectF(s * 0.60, -s * 0.13, s * 0.34, s * 0.26)
    dark = QColor("#121418")
    light = QColor("#FFFFFF")

    # 外层深炭黑描边（保证在浅色/纯白背景下轮廓锐利）
    outer_pen = QPen(dark, max(2.8, s * 0.13), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    painter.setPen(outer_pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawPath(tube)
    painter.setBrush(dark)
    painter.drawRoundedRect(collar, s * 0.045, s * 0.045)
    painter.drawRoundedRect(bulb, s * 0.12, s * 0.12)

    # 内层高亮白体（保证在深色/纯黑游戏画面下清晰醒目，管腔留空可透视底色）
    inner_pen = QPen(light, max(1.3, s * 0.06), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    painter.setPen(inner_pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawPath(tube)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(light)
    painter.drawRoundedRect(collar, s * 0.04, s * 0.04)
    painter.drawRoundedRect(
        QRectF(s * 0.63, -s * 0.095, s * 0.28, s * 0.19),
        s * 0.09,
        s * 0.09,
    )
    painter.setBrush(dark)
    painter.drawRoundedRect(
        QRectF(s * 0.66, -s * 0.065, s * 0.22, s * 0.13),
        s * 0.06,
        s * 0.06,
    )
    painter.end()

    _VECTOR_ICON_CACHE[cache_key] = pm
    _resolve_hook("_ensure_vector_icon_cache_cleanup", _ensure_vector_icon_cache_cleanup, _ORIG__ENSURE_VECTOR_ICON_CACHE_CLEANUP)()
    return QCursor(pm, hot_x, hot_y)


def vector_svg_data_uri(kind: str, color: str | QColor) -> str:
    """生成与 vector_icon 同源几何的 SVG data URI（供 QLabel RichText 内嵌随主题重绘）。"""
    col = _parse_css_color(color, QColor("#FFFFFF")) if not isinstance(color, QColor) else color
    hex_col = col.name(QColor.NameFormat.HexRgb)
    if kind in ("play", "tri"):
        body = f'<polygon points="26,16 82,50 26,84" fill="{hex_col}"/>'
    elif kind in ("pause", "bars"):
        body = (
            f'<rect x="22" y="17" width="20" height="66" rx="9" fill="{hex_col}"/>'
            f'<rect x="58" y="17" width="20" height="66" rx="9" fill="{hex_col}"/>'
        )
    else:
        body = ""
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">{body}</svg>'
    b64 = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return f"data:image/svg+xml;base64,{b64}"


_ORIG_QPAINTER = QPainter
_ORIG__ENSURE_VECTOR_ICON_CACHE_CLEANUP = _ensure_vector_icon_cache_cleanup
