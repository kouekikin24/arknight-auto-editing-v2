# qt_ui/video_canvas.py —— Qt6 视频渲染画布、画面内帧号 OSD 与原生拖放

from __future__ import annotations

import math
from pathlib import Path
import re
from typing import Any

import numpy as np
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDropEvent,
    QFont,
    QFontMetricsF,
    QImage,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QRegion,
    QResizeEvent,
)
from PySide6.QtWidgets import QSizePolicy, QWidget

from qt_ui.theme import DARK_PALETTE, STYLE_METRICS, snap_pen_width, snap_px, snap_stroke_coord

VIDEO_EXTENSIONS = frozenset({
    ".mp4", ".mkv", ".avi", ".mov", ".flv", ".ts", ".m2ts",
    ".webm", ".wmv", ".m4v", ".mpg", ".mpeg",
})
_RGBA_RE = re.compile(r"^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*([0-9.]+))?\s*\)$", re.I)
_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_VALID_OSD_POSITIONS = frozenset({
    "top_left",
    "top_right",
    "bottom_left",
    "bottom_right",
    "top_center",
    "bottom_center",
    "custom",
})
_VALID_OSD_BACKDROPS = frozenset({"none", "shadow", "stroke_thin", "stroke_thick", "pill"})
_VALID_OSD_FORMATS = frozenset({"cur_total", "cur_only", "cur_time", "cur_state"})
_VALID_OSD_FONT_WEIGHTS = frozenset({"bold", "normal"})


def _parse_color(value: str | None, fallback: QColor) -> QColor:
    if not value:
        return QColor(fallback)
    text = value.strip()
    m = _RGBA_RE.match(text)
    if m:
        r, g, b = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if m.group(4) is None:
            return QColor(r, g, b)
        raw_a = float(m.group(4))
        a = int(round(raw_a * 255)) if raw_a <= 1.0 and "." in m.group(4) else int(round(raw_a))
        return QColor(r, g, b, max(0, min(255, a)))
    col = QColor(text)
    return col if col.isValid() else QColor(fallback)


class VideoCanvas(QWidget):
    """基于 QPainter 的自适应视频画布，支持零 PIL 渲染、OSD 内锚定与拖放。"""

    video_dropped = Signal(str)
    double_clicked = Signal()
    resized = Signal(int, int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.setMinimumSize(320, 180)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self._pal: dict[str, str] = dict(DARK_PALETTE)
        self._frame_buf: np.ndarray | None = None
        self._qimage: QImage | None = None
        self._frame_w: int = 0
        self._frame_h: int = 0
        self._video_rect: QRect = QRect()
        self._osd_rect: QRect = QRect()

        self._osd_enabled: bool = True
        self._osd_position: str = "top_left"
        self._osd_x_pct: float = 7.0
        self._osd_y_pct: float = 3.0
        self._osd_font_size: int = 0
        self._osd_color: str = "#00E5FF"
        self._osd_backdrop: str = "shadow"
        self._osd_stroke_color: str = "#000000"
        self._osd_opacity: int = 100
        self._osd_format: str = "cur_total"
        self._osd_font_weight: str = "bold"
        self._osd_lock_width: bool = True
        self._osd_frame_time_sec: float | None = None
        self._osd_seg_state: str | None = None
        self._osd_extra_margins: tuple[int, int, int, int] = (0, 0, 2, 2)
        self._osd_path_cache: dict[tuple[Any, ...], QPainterPath] = {}
        self._osd_stroke_layer_cache: tuple[tuple[Any, ...], QImage] | None = None
        self._layout_cache_key: tuple[Any, ...] | None = None
        self._clip_cache_key: tuple[int, int, float] | None = None
        self._clip_path_cache: QPainterPath | None = None
        self._clip_region_cache: QRegion | None = None
        self._clip_corner_rects: tuple[QRect, ...] = ()
        self._frame_idx: int = 0
        self._total_frames: int = 0
        self._drag_active: bool = False

        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.setInterval(120)
        self._resize_timer.timeout.connect(self._emit_resized)

    def sizeHint(self) -> QSize:
        return QSize(720, 405)

    def video_rect(self) -> QRect:
        return QRect(self._video_rect)

    def osd_rect(self) -> QRect:
        return QRect(self._osd_rect)

    def canvas_wh(self) -> tuple[int, int]:
        dpr = max(1.0, float(self.devicePixelRatioF()))
        return (max(1, round(self.width() * dpr)), max(1, round(self.height() * dpr)))

    def apply_palette(self, pal: dict[str, str]) -> None:
        self._pal = dict(pal)
        self.update()

    def set_frame_rgb(
        self,
        rgb: np.ndarray,
        frame_idx: int | None = None,
        total_frames: int | None = None,
    ) -> None:
        if rgb is None or rgb.ndim != 3 or rgb.shape[2] != 3 or rgb.size == 0:
            self.clear_frame()
            return
        arr = (
            rgb
            if (rgb.dtype == np.uint8 and rgb.flags["C_CONTIGUOUS"])
            else np.ascontiguousarray(rgb, dtype=np.uint8)
        )
        h, w, _ = arr.shape
        qimg = QImage(arr.data, w, h, w * 3, QImage.Format.Format_RGB888)
        self._qimage = qimg
        self._frame_buf = arr
        self._frame_w = w
        self._frame_h = h
        if frame_idx is not None:
            self._frame_idx = max(0, int(frame_idx))
        if total_frames is not None:
            self._total_frames = max(0, int(total_frames))
        self._recompute_rects()
        self.update()

    def clear_frame(self) -> None:
        self._qimage = None
        self._frame_buf = None
        self._frame_w = 0
        self._frame_h = 0
        self._frame_idx = 0
        self._total_frames = 0
        self._osd_frame_time_sec = None
        self._osd_seg_state = None
        self._osd_path_cache.clear()
        self._osd_stroke_layer_cache = None
        self._layout_cache_key = None
        self._video_rect = QRect()
        self._osd_rect = QRect()
        self.update()

    def set_osd_config(
        self,
        enabled: bool | None = None,
        position: str | None = None,
        x_pct: float | None = None,
        y_pct: float | None = None,
        font_size: int | None = None,
        color: str | None = None,
        backdrop: str | None = None,
        stroke_color: str | None = None,
        opacity: int | None = None,
        text_format: str | None = None,
        font_weight: str | None = None,
        lock_width: bool | None = None,
    ) -> None:
        if enabled is not None:
            self._osd_enabled = bool(enabled)
        if position is not None:
            pos = str(position).strip()
            self._osd_position = pos if pos in _VALID_OSD_POSITIONS else "top_left"
        if (
            x_pct is not None
            and isinstance(x_pct, (int, float))
            and not isinstance(x_pct, bool)
            and math.isfinite(float(x_pct))
        ):
            self._osd_x_pct = max(0.0, min(100.0, float(x_pct)))
        if (
            y_pct is not None
            and isinstance(y_pct, (int, float))
            and not isinstance(y_pct, bool)
            and math.isfinite(float(y_pct))
        ):
            self._osd_y_pct = max(0.0, min(100.0, float(y_pct)))
        if font_size is not None:
            if isinstance(font_size, int) and not isinstance(font_size, bool):
                self._osd_font_size = 0 if font_size == 0 else max(10, min(72, font_size))
            else:
                self._osd_font_size = 0
        if color is not None:
            col = str(color).strip()
            self._osd_color = col.upper() if _HEX_COLOR_RE.match(col) else "#00E5FF"
        if backdrop is not None:
            bd = str(backdrop).strip().lower()
            self._osd_backdrop = bd if bd in _VALID_OSD_BACKDROPS else "shadow"
        if stroke_color is not None:
            scol = str(stroke_color).strip()
            self._osd_stroke_color = scol.upper() if _HEX_COLOR_RE.match(scol) else "#000000"
        if opacity is not None:
            if isinstance(opacity, int) and not isinstance(opacity, bool):
                self._osd_opacity = max(20, min(100, opacity))
            else:
                self._osd_opacity = 100
        if text_format is not None:
            fmt = str(text_format).strip().lower()
            self._osd_format = fmt if fmt in _VALID_OSD_FORMATS else "cur_total"
        if font_weight is not None:
            fw = str(font_weight).strip().lower()
            self._osd_font_weight = fw if fw in _VALID_OSD_FONT_WEIGHTS else "bold"
        if lock_width is not None:
            self._osd_lock_width = bool(lock_width)
        self._recompute_rects()
        self.update()

    def set_osd_context(
        self,
        frame_time_sec: float | None = None,
        seg_state: str | None = None,
    ) -> None:
        new_sec: float | None
        if (
            frame_time_sec is not None
            and isinstance(frame_time_sec, (int, float))
            and not isinstance(frame_time_sec, bool)
            and math.isfinite(float(frame_time_sec))
        ):
            new_sec = max(0.0, float(frame_time_sec))
        else:
            new_sec = None
        new_state = None if seg_state is None else str(seg_state)
        if new_sec == self._osd_frame_time_sec and new_state == self._osd_seg_state:
            return
        self._osd_frame_time_sec = new_sec
        self._osd_seg_state = new_state
        if self._osd_format in ("cur_total", "cur_only"):
            return
        self._recompute_rects()
        self.update()

    def set_frame_counter(self, cur: int, total: int) -> None:
        self._frame_idx = max(0, int(cur))
        self._total_frames = max(0, int(total))
        self._recompute_rects()
        self.update()

    @staticmethod
    def _format_time_cs(sec: float | None) -> str:
        if sec is None or not math.isfinite(sec):
            return "--:--.--"
        total_cs = max(0, int(round(max(0.0, float(sec)) * 100.0)))
        mm, cs_rem = divmod(total_cs, 6000)
        ss = cs_rem / 100.0
        return f"{mm:02d}:{ss:05.2f}"

    def _osd_text(self) -> str:
        cur = self._frame_idx
        fmt = self._osd_format
        if fmt == "cur_only":
            return f"{cur}"
        if fmt == "cur_time":
            return f"{cur} | {self._format_time_cs(self._osd_frame_time_sec)}"
        if fmt == "cur_state":
            st = self._osd_seg_state if self._osd_seg_state else "未分析"
            return f"{cur} · {st}"
        if self._total_frames > 0:
            return f"{cur} / {self._total_frames}"
        return f"{cur}"

    def _osd_ref_text(self) -> str:
        if not self._osd_lock_width:
            return self._osd_text()
        max_num = max(self._total_frames, self._frame_idx, 0)
        cur_pad = "8" * max(1, len(str(max_num)))
        fmt = self._osd_format
        if fmt == "cur_only":
            return cur_pad
        if fmt == "cur_time":
            cur_t = self._format_time_cs(self._osd_frame_time_sec)
            mm_len = max(2, len(cur_t.split(":", 1)[0]) if ":" in cur_t else 2)
            return f"{cur_pad} | {'8' * mm_len}:88.88"
        if fmt == "cur_state":
            st = self._osd_seg_state if self._osd_seg_state else "未分析"
            return f"{cur_pad} · {st}"
        if self._total_frames > 0:
            return f"{cur_pad} / {self._total_frames}"
        return cur_pad

    def _osd_font(self, pixel_height: int | None = None) -> QFont:
        font = QFont()
        font.setFamilies(["Cascadia Mono", "Consolas", "Microsoft YaHei UI", "monospace"])
        px = int(pixel_height) if pixel_height is not None else 14
        font.setPixelSize(max(10, px))
        font.setWeight(
            QFont.Weight.Normal if self._osd_font_weight == "normal" else QFont.Weight.Bold
        )
        return font

    def _osd_pixel_size(self, vr: QRect) -> int:
        if self._osd_font_size > 0:
            return self._osd_font_size
        return max(14, round(vr.height() * 0.052))

    def _osd_stroke_width(self, px: int) -> float:
        if self._osd_backdrop == "stroke_thick":
            return max(3.0, float(px) * 0.22)
        return max(2.0, float(px) * 0.13)

    def _osd_style_margins(self, px: int) -> tuple[int, int, int, int]:
        bd = self._osd_backdrop
        if bd == "pill":
            px_pad = max(6, round(px * 0.36))
            py_pad = max(3, round(px * 0.18))
            return (px_pad, py_pad, px_pad, py_pad)
        if bd in ("stroke_thin", "stroke_thick"):
            sp = max(1, math.ceil(self._osd_stroke_width(px) * 0.5))
            return (sp, sp, sp, sp)
        if bd == "shadow":
            return (0, 0, 2, 2)
        return (0, 0, 0, 0)

    def _cached_osd_path(self, txt: str, px: int, font: QFont) -> QPainterPath:
        key = (txt, px, self._osd_font_weight)
        cached = self._osd_path_cache.get(key)
        if cached is not None:
            return cached
        path = QPainterPath()
        path.addText(0.0, 0.0, font, txt)
        if len(self._osd_path_cache) >= 64:
            self._osd_path_cache.clear()
        self._osd_path_cache[key] = path
        return path

    def _recompute_rects(self) -> None:
        cw, ch = self.width(), self.height()
        if self._qimage is None or self._frame_w <= 0 or self._frame_h <= 0 or cw <= 0 or ch <= 0:
            self._layout_cache_key = None
            self._video_rect = QRect()
            self._osd_rect = QRect()
            return
        layout_key = (
            cw,
            ch,
            self._frame_w,
            self._frame_h,
            self._osd_enabled,
            self._osd_position,
            self._osd_x_pct,
            self._osd_y_pct,
            self._osd_font_size,
            self._osd_backdrop,
            self._osd_format,
            self._osd_font_weight,
            self._osd_lock_width,
            self._frame_idx,
            self._total_frames,
            self._osd_frame_time_sec if self._osd_format == "cur_time" else None,
            self._osd_seg_state if self._osd_format == "cur_state" else None,
        )
        if layout_key == self._layout_cache_key and self._video_rect.isValid():
            return
        self._layout_cache_key = layout_key
        scale = min(cw / self._frame_w, ch / self._frame_h)
        vw = max(1, min(cw, int(round(self._frame_w * scale))))
        vh = max(1, min(ch, int(round(self._frame_h * scale))))
        vx = max(0, (cw - vw) // 2)
        vy = max(0, (ch - vh) // 2)
        vr = QRect(vx, vy, vw, vh)
        self._video_rect = vr

        if not self._osd_enabled:
            self._osd_rect = QRect()
            return
        px = self._osd_pixel_size(vr)
        pad_t = round(vr.height() * 0.028)
        pad_l = round(vr.width() * 0.018)

        fm = QFontMetricsF(self._osd_font(px))
        txt = self._osd_text()
        ref_txt = self._osd_ref_text()
        tb_w = fm.boundingRect(txt).width()
        inner_w = max(1, math.ceil(max(fm.horizontalAdvance(txt), fm.horizontalAdvance(ref_txt), tb_w)) + 2)
        inner_h = max(1, math.ceil(fm.height()))

        el, et, er, eb = self._osd_style_margins(px)
        self._osd_extra_margins = (el, et, er, eb)
        box_w = min(inner_w + el + er, vr.width())
        box_h = min(inner_h + et + eb, vr.height())

        pos = self._osd_position
        if pos == "top_right":
            ox = vr.x() + vr.width() - pad_l - box_w
            oy = vr.y() + pad_t
        elif pos == "bottom_left":
            ox = vr.x() + pad_l
            oy = vr.y() + vr.height() - pad_t - box_h
        elif pos == "bottom_right":
            ox = vr.x() + vr.width() - pad_l - box_w
            oy = vr.y() + vr.height() - pad_t - box_h
        elif pos == "top_center":
            ox = vr.x() + round((vr.width() - box_w) / 2.0)
            oy = vr.y() + pad_t
        elif pos == "bottom_center":
            ox = vr.x() + round((vr.width() - box_w) / 2.0)
            oy = vr.y() + vr.height() - pad_t - box_h
        elif pos == "custom":
            ox = vr.x() + round(max(0, vr.width() - box_w) * (self._osd_x_pct / 100.0))
            oy = vr.y() + round(max(0, vr.height() - box_h) * (self._osd_y_pct / 100.0))
        else:
            ox = vr.x() + pad_l
            oy = vr.y() + pad_t

        ox = max(vr.x(), min(ox, vr.right() - box_w + 1))
        oy = max(vr.y(), min(oy, vr.bottom() - box_h + 1))
        self._osd_rect = QRect(ox, oy, box_w, box_h).intersected(vr)

    def _emit_resized(self) -> None:
        self.resized.emit(*self.canvas_wh())

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        dpr_evt = getattr(QEvent.Type, "DevicePixelRatioChange", None)
        if dpr_evt is not None and event.type() == dpr_evt:
            self._recompute_rects()
            self._resize_timer.start()
            self.update()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._recompute_rects()
        self._resize_timer.start()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.double_clicked.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    @staticmethod
    def _extract_local_files(event: QDropEvent | QDragEnterEvent) -> list[str]:
        mime = event.mimeData()
        if mime is None or not mime.hasUrls():
            return []
        return [u.toLocalFile() for u in mime.urls() if u.isLocalFile() and u.toLocalFile()]

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if self._extract_local_files(event):
            self._drag_active = True
            self.update()
            event.acceptProposedAction()
            return
        event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self._drag_active = False
        self.update()
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        self._drag_active = False
        self.update()
        files = self._extract_local_files(event)
        if not files:
            event.ignore()
            return
        videos = [p for p in files if Path(p).suffix.lower() in VIDEO_EXTENSIONS]
        chosen = videos[0] if videos else files[0]
        self.video_dropped.emit(chosen)
        event.acceptProposedAction()

    def _rounded_clip_geometry(
        self,
        w: int,
        h: int,
        inner_r: float,
    ) -> tuple[QPainterPath, QRegion | None, tuple[QRect, ...]]:
        key = (w, h, inner_r)
        if self._clip_cache_key == key and self._clip_path_cache is not None:
            return self._clip_path_cache, self._clip_region_cache, self._clip_corner_rects
        clip_path = QPainterPath()
        clip_path.addRoundedRect(QRectF(0.0, 0.0, float(w), float(h)), inner_r, inner_r)
        c = int(math.ceil(inner_r)) + 2
        if w > 2 * c and h > 2 * c:
            region = (
                QRegion(QRect(0, c, w, h - 2 * c))
                + QRegion(QRect(c, 0, w - 2 * c, c))
                + QRegion(QRect(c, h - c, w - 2 * c, c))
            )
            corners = (
                QRect(0, 0, c, c),
                QRect(w - c, 0, c, c),
                QRect(0, h - c, c, c),
                QRect(w - c, h - c, c, c),
            )
        else:
            region = None
            corners = ()
        self._clip_cache_key = key
        self._clip_path_cache = clip_path
        self._clip_region_cache = region
        self._clip_corner_rects = corners
        return clip_path, region, corners

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        lw, lh = self.width(), self.height()
        inner_r = float(max(1, STYLE_METRICS["radius_lg"] - STYLE_METRICS["border_width"]))
        clip_path, region, corners = self._rounded_clip_geometry(lw, lh, inner_r)
        stage_col = _parse_color(self._pal.get("stage_bg") or self._pal.get("video_bg"), QColor("#121316"))

        if self._qimage is not None and self._video_rect.isValid():
            vr = self._video_rect
            dpr = max(1.0, float(self.devicePixelRatioF()))
            exp_w = max(1, round(vr.width() * dpr))
            exp_h = max(1, round(vr.height() * dpr))
            is_1to1 = abs(self._frame_w - exp_w) <= 2 and abs(self._frame_h - exp_h) <= 2
            target_dpr = dpr if is_1to1 else 1.0
            if abs(self._qimage.devicePixelRatio() - target_dpr) > 1e-4:
                self._qimage.setDevicePixelRatio(target_dpr)

            if region is not None:
                painter.setClipRegion(region)
                painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
                if vr.x() > 0:
                    painter.fillRect(QRect(0, 0, min(lw, vr.x() + 3), lh), stage_col)
                rx = max(0, min(vr.right() - 2, lw - 3))
                if rx < lw:
                    painter.fillRect(QRect(rx, 0, lw - rx, lh), stage_col)
                if vr.y() > 0:
                    painter.fillRect(QRect(0, 0, lw, min(lh, vr.y() + 3)), stage_col)
                by = max(0, min(vr.bottom() - 2, lh - 3))
                if by < lh:
                    painter.fillRect(QRect(0, by, lw, lh - by), stage_col)
                if is_1to1:
                    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
                    painter.drawImage(QPoint(vr.x(), vr.y()), self._qimage)
                else:
                    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
                    painter.drawImage(vr, self._qimage)

                painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                for cr in corners:
                    painter.save()
                    painter.setClipRect(cr)
                    painter.setClipPath(clip_path, Qt.ClipOperation.IntersectClip)
                    painter.fillRect(cr, stage_col)
                    if cr.intersects(vr):
                        if is_1to1:
                            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
                            painter.drawImage(QPoint(vr.x(), vr.y()), self._qimage)
                        else:
                            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
                            painter.drawImage(vr, self._qimage)
                    painter.restore()
                painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
                if self._osd_enabled and self._osd_rect.isValid():
                    painter.setClipPath(clip_path)
                    self._paint_osd(painter)
            else:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
                painter.setClipPath(clip_path)
                painter.fillRect(self.rect(), stage_col)
                if is_1to1:
                    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
                    painter.drawImage(QPoint(vr.x(), vr.y()), self._qimage)
                else:
                    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
                    painter.drawImage(vr, self._qimage)
                if self._osd_enabled and self._osd_rect.isValid():
                    self._paint_osd(painter)
        else:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
            painter.setClipPath(clip_path)
            painter.fillRect(self.rect(), stage_col)
            self._paint_empty_card(painter)

        if self._drag_active:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setClipPath(clip_path)
            dpr = max(1.0, float(self.devicePixelRatioF()))
            drag_pw = snap_pen_width(3.0, dpr)
            half = drag_pw * 0.5
            w_f = float(self.width())
            h_f = float(self.height())
            dx1 = snap_stroke_coord(half, drag_pw, dpr)
            dy1 = snap_stroke_coord(half, drag_pw, dpr)
            dx2 = snap_stroke_coord(max(half + 1.0, w_f - half), drag_pw, dpr)
            dy2 = snap_stroke_coord(max(half + 1.0, h_f - half), drag_pw, dpr)
            pen = QPen(QColor(self._pal.get("accent", "#4CC2FF")), drag_pw)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            drag_r = max(1.0, inner_r - max(dx1, dy1))
            painter.drawRoundedRect(
                QRectF(dx1, dy1, max(2.0, dx2 - dx1), max(2.0, dy2 - dy1)),
                drag_r,
                drag_r,
            )
        painter.end()

    def _paint_empty_card(self, painter: QPainter) -> None:
        dpr = max(1.0, float(self.devicePixelRatioF()))
        w, h = self.width(), self.height()
        card_w = min(440, max(180, w - 48))
        card_h = min(148, max(96, h - 48))
        card_pw = snap_pen_width(1.4, dpr)
        cx1 = snap_stroke_coord((w - card_w) / 2.0, card_pw, dpr)
        cy1 = snap_stroke_coord((h - card_h) / 2.0, card_pw, dpr)
        cx2 = snap_stroke_coord((w + card_w) / 2.0, card_pw, dpr)
        cy2 = snap_stroke_coord((h + card_h) / 2.0, card_pw, dpr)
        card = QRectF(cx1, cy1, max(2.0, cx2 - cx1), max(2.0, cy2 - cy1))

        bg_col = _parse_color(self._pal.get("empty_bg"), QColor(255, 255, 255, 11))
        bd_col = (
            QColor(self._pal.get("accent", "#4CC2FF"))
            if self._drag_active
            else _parse_color(self._pal.get("empty_bd"), QColor(255, 255, 255, 48))
        )
        fg_col = _parse_color(self._pal.get("empty_fg"), QColor("#EAECEF"))
        muted_col = _parse_color(self._pal.get("empty_sub"), QColor("#939CA6"))

        pen = QPen(bd_col, card_pw, Qt.PenStyle.DashLine)
        pen.setDashPattern([5.0, 4.0])
        painter.setPen(pen)
        painter.setBrush(bg_col)
        painter.drawRoundedRect(card, 10.0, 10.0)

        icon_pw = snap_pen_width(1.6, dpr)
        ix = snap_stroke_coord(w / 2.0, icon_pw, dpr)
        iy = snap_px(cy1 + min(36.0, card_h * 0.25), dpr)
        icon_col = (
            _parse_color(self._pal.get("accent"), QColor("#3676EC"))
            if self._drag_active
            else _parse_color(self._pal.get("muted_fg"), QColor("#8F8F9C"))
        )
        icon_pen = QPen(icon_col, icon_pw, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(icon_pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        box_l = snap_stroke_coord(ix - 14.0, icon_pw, dpr)
        box_r = snap_stroke_coord(ix + 14.0, icon_pw, dpr)
        box_t = snap_stroke_coord(iy - 10.0, icon_pw, dpr)
        box_b = snap_stroke_coord(iy + 10.0, icon_pw, dpr)
        painter.drawRoundedRect(QRectF(box_l, box_t, max(4.0, box_r - box_l), max(4.0, box_b - box_t)), 4.0, 4.0)
        tip_y = snap_px(iy - 5.0, dpr)
        bot_y = snap_px(iy + 5.0, dpr)
        wing_y = snap_px(iy - 1.0, dpr)
        painter.drawLine(QPointF(ix, bot_y), QPointF(ix, tip_y))
        painter.drawLine(QPointF(snap_px(ix - 4.0, dpr), wing_y), QPointF(ix, tip_y))
        painter.drawLine(QPointF(ix, tip_y), QPointF(snap_px(ix + 4.0, dpr), wing_y))

        title_font = QFont(self.font())
        base_pt = float(title_font.pointSizeF()) if title_font.pointSizeF() > 0 else 9.0
        title_font.setPointSizeF(max(10.5, base_pt + 1.5))
        title_font.setWeight(QFont.Weight.Bold)
        painter.setFont(title_font)
        painter.setPen(fg_col)
        title_top = iy + 18.0
        title_rect = QRectF(card.x() + 16, title_top, card.width() - 32, max(20.0, card_h * 0.28))
        painter.drawText(
            title_rect,
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap,
            "将录像文件拖放到此处，或点击上方「打开视频」",
        )

        sub_font = QFont(self.font())
        painter.setFont(sub_font)
        painter.setPen(muted_col)
        sub_rect = QRectF(card.x() + 16, title_rect.bottom() + 2.0, card.width() - 32, max(16.0, card.bottom() - title_rect.bottom() - 8.0))
        painter.drawText(
            sub_rect,
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap,
            "支持 MP4 / MKV / AVI / MOV / FLV / TS / WEBM",
        )

    def _paint_osd(self, painter: QPainter) -> None:
        vr = self._video_rect
        px = self._osd_pixel_size(vr)
        rect = self._osd_rect
        txt = self._osd_text()
        font = self._osd_font(px)
        el, et, er, eb = self._osd_extra_margins
        content = QRectF(rect).adjusted(el, et, -er, -eb)
        if content.width() < 1.0 or content.height() < 1.0:
            content = QRectF(rect)

        if self._osd_position in ("top_right", "bottom_right"):
            h_align = Qt.AlignmentFlag.AlignRight
        elif self._osd_position in ("top_center", "bottom_center"):
            h_align = Qt.AlignmentFlag.AlignHCenter
        else:
            h_align = Qt.AlignmentFlag.AlignLeft

        painter.save()
        painter.setClipRect(vr, Qt.ClipOperation.IntersectClip)
        painter.setOpacity(max(0.20, min(1.0, self._osd_opacity / 100.0)))
        painter.setFont(font)

        bd = self._osd_backdrop
        if bd == "pill":
            dpr = max(1.0, float(self.devicePixelRatioF()))
            pw = snap_pen_width(1.0, dpr)
            half = pw * 0.5
            rx1 = snap_stroke_coord(float(rect.x()) + half, pw, dpr)
            ry1 = snap_stroke_coord(float(rect.y()) + half, pw, dpr)
            rx2 = snap_stroke_coord(max(float(rect.x()) + half + 2.0, float(rect.x() + rect.width()) - half), pw, dpr)
            ry2 = snap_stroke_coord(max(float(rect.y()) + half + 2.0, float(rect.y() + rect.height()) - half), pw, dpr)
            pill_rect = QRectF(rx1, ry1, max(2.0, rx2 - rx1), max(2.0, ry2 - ry1))
            radius = snap_px(min(8.0, pill_rect.height() * 0.35), dpr)
            painter.setPen(QPen(QColor(255, 255, 255, 34), pw))
            painter.setBrush(QColor(10, 12, 18, 188))
            painter.drawRoundedRect(pill_rect, radius, radius)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QColor(self._osd_color))
            painter.drawText(content, h_align | Qt.AlignmentFlag.AlignVCenter, txt)
        elif bd in ("stroke_thin", "stroke_thick"):
            fm = QFontMetricsF(font)
            txt_w = fm.horizontalAdvance(txt)
            if h_align == Qt.AlignmentFlag.AlignRight:
                start_x = content.right() - 1.0 - txt_w
            elif h_align == Qt.AlignmentFlag.AlignHCenter:
                start_x = content.left() + (content.width() - txt_w) * 0.5
            else:
                start_x = content.left() + 1.0
            baseline_y = content.top() + (content.height() + fm.ascent() - fm.descent()) * 0.5
            path = self._cached_osd_path(txt, px, font)
            stroke_pen = QPen(
                QColor(self._osd_stroke_color),
                self._osd_stroke_width(px),
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
                Qt.PenJoinStyle.RoundJoin,
            )
            if self._osd_opacity < 100:
                dpr = max(1.0, float(self.devicePixelRatioF()))
                dx = start_x - float(rect.x())
                dy = baseline_y - float(rect.y())
                layer_key = (
                    txt,
                    px,
                    self._osd_font_weight,
                    bd,
                    self._osd_color,
                    self._osd_stroke_color,
                    rect.width(),
                    rect.height(),
                    round(dx, 2),
                    round(dy, 2),
                    round(dpr, 3),
                )
                cached = self._osd_stroke_layer_cache
                if cached is not None and cached[0] == layer_key:
                    layer = cached[1]
                else:
                    pw = max(1, math.ceil(rect.width() * dpr))
                    ph = max(1, math.ceil(rect.height() * dpr))
                    layer = QImage(pw, ph, QImage.Format.Format_ARGB32_Premultiplied)
                    layer.setDevicePixelRatio(dpr)
                    layer.fill(Qt.GlobalColor.transparent)
                    lp = QPainter(layer)
                    lp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                    lp.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
                    lp.translate(dx, dy)
                    lp.setBrush(Qt.BrushStyle.NoBrush)
                    lp.strokePath(path, stroke_pen)
                    lp.fillPath(path, QColor(self._osd_color))
                    lp.end()
                    self._osd_stroke_layer_cache = (layer_key, layer)
                painter.drawImage(QPointF(float(rect.x()), float(rect.y())), layer)
            else:
                painter.translate(start_x, baseline_y)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.strokePath(path, stroke_pen)
                painter.fillPath(path, QColor(self._osd_color))
        elif bd == "shadow":
            painter.setPen(QColor(0, 0, 0, 190))
            painter.drawText(content.translated(1.0, 1.0), h_align | Qt.AlignmentFlag.AlignVCenter, txt)
            painter.setPen(QColor(self._osd_color))
            painter.drawText(content, h_align | Qt.AlignmentFlag.AlignVCenter, txt)
        else:
            painter.setPen(QColor(self._osd_color))
            painter.drawText(content, h_align | Qt.AlignmentFlag.AlignVCenter, txt)

        painter.restore()


