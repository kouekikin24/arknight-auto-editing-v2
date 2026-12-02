# qt_ui/timeline.py —— Qt6 QPainter 非线性时间轴与鼠标交互组件

from __future__ import annotations

import bisect
from collections import OrderedDict
import math
from typing import Any, Iterable

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QImage,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QResizeEvent,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyleOptionButton,
    QStylePainter,
    QVBoxLayout,
    QWidget,
)

from frame_types import FRAME_TYPE_0_2X, FRAME_TYPE_1X, FRAME_TYPE_2X
from qt_ui.theme import (
    DARK_PALETTE,
    STYLE_METRICS,
    current_palette,
    make_selectable,
    parse_css_color,
    qt_mods_prefix,
    qt_mouse_button_token,
    repolish,
    snap_pen_width,
    snap_px,
    snap_stroke_coord,
)
import ui_commands
import ui_prefs

TL_HEIGHT = 84
_PAUSE_BAND_Y1 = 15
_PAUSE_BAND_Y2 = TL_HEIGHT - 25
_CLIP_HANDLE_Y1 = 33
_CLIP_HANDLE_Y2 = TL_HEIGHT - 20
_CLIP_BAND_Y1 = 38
_CLIP_BAND_Y2 = TL_HEIGHT - 25
_SPEED_BAND_Y1 = TL_HEIGHT - 20
_SPEED_BAND_Y2 = TL_HEIGHT

_MANUAL_SOURCES = frozenset({"user_click", "user_drag"})
_ZOOM_STEP = 1.25
_WRITE_CMD_IDS = frozenset(
    spec.id for spec in ui_commands.DEFAULT_COMMANDS if spec.kind in ("write", "destructive")
)

_SPEED_COLORS: dict[int, QColor] = {
    FRAME_TYPE_1X: QColor("#1E90FF"),
    FRAME_TYPE_2X: QColor("#9370DB"),
    FRAME_TYPE_0_2X: QColor("#3CB371"),
}

_PAUSE_COLORS: dict[int, QColor] = {
    0: QColor("#64C832"),
    1: QColor("#443300"),
    2: QColor("#B43232"),
    3: QColor("#64C832"),
}

_CLIP_KEEP_COLOR = QColor("#20B2AA")
_CLIP_DEL_COLOR = QColor("#143C3C")
_CLIP_HANDLE_COLOR = QColor("#00E6C8")
_MANUAL_BADGE_COLOR = QColor("#FFD54F")
_THUMB_COUNT = 16
_THUMB_VIEWPORT_MAX = 24
_THUMB_CACHE_MAX = 128
_THUMB_VIEWPORT_DEBOUNCE_MS = 180
_TRACK_TOP_Y = 16
_TRACK_HEADER_H = 15
_TRACK_FILM_Y1 = _TRACK_TOP_Y + _TRACK_HEADER_H
_TRACK_FILM_Y2 = TL_HEIGHT - 12
_TRACK_FOOTER_Y1 = _TRACK_FILM_Y2
_TRACK_FOOTER_Y2 = TL_HEIGHT - 2
_BASE_HEADER_DARK = QColor("#024C51")
_BASE_HEADER_LIGHT = QColor("#074E54")
_BASE_TRACK_FILL = QColor("#08292C")
_BASE_FOOTER_DARK = QColor("#055457")
_BASE_FOOTER_LIGHT = QColor("#0C686F")
_BASE_BORDER_COLOR = QColor("#0E6E75")
_BASE_HEADER_DIV = QColor("#117C84")
_BASE_SLOT_SEP = QColor(14, 110, 117, 96)
_BASE_TITLE_COLOR = QColor("#D8F5F7")
_BASE_TRACK_HINT = QColor("#8BC9CD")
_COARSE_GUIDE_COLOR = QColor(255, 255, 255, 22)
_COARSE_TICK_STEPS = (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600)


def _resolve_time_base_ratio(tb: Any) -> tuple[bool, int, int, float] | None:
    """解析 time_base（兼容 Fraction/有理数与 float）；无效时返回 None。"""
    if tb is None or isinstance(tb, bool):
        return None
    num = getattr(tb, "numerator", None)
    den = getattr(tb, "denominator", None)
    if num is not None and den is not None:
        if isinstance(num, bool) or isinstance(den, bool):
            return None
        try:
            n_int = int(num)
            d_int = int(den)
            if n_int <= 0 or d_int <= 0:
                return None
            tb_ratio_f = float(n_int) / float(d_int)
        except (OverflowError, TypeError, ValueError):
            return None
        if not math.isfinite(tb_ratio_f):
            return None
        return (True, n_int, d_int, tb_ratio_f)
    try:
        tb_float = float(tb)
    except (OverflowError, TypeError, ValueError):
        return None
    if not math.isfinite(tb_float) or tb_float <= 0.0:
        return None
    return (False, 1, 1, tb_float)


def _resolve_preview_pts(pts_idx: Any) -> tuple[Any, float] | None:
    """校验 PreviewPtsIndex 对象并返回 (pts, time_base_ms)；无效返回 None。"""
    if pts_idx is None:
        return None
    pts = getattr(pts_idx, "pts", None)
    tb_ms = getattr(pts_idx, "time_base_ms", None)
    if pts is None or len(pts) == 0 or isinstance(tb_ms, bool):
        return None
    try:
        tb_val = float(tb_ms)
    except (OverflowError, TypeError, ValueError):
        return None
    if not math.isfinite(tb_val) or tb_val <= 0.0:
        return None
    return pts, tb_val


def _safe_fps(fps: Any) -> float:
    """将帧率安全解析为正有限浮点，无效时回退 30.0。"""
    if fps is None or isinstance(fps, bool):
        return 30.0
    try:
        val = float(fps)
    except (TypeError, ValueError, OverflowError):
        return 30.0
    return val if math.isfinite(val) and val > 0.0 else 30.0


def _rel_pts_seconds(
    pts: Any,
    idx: int,
    *,
    tb_info: tuple[bool, int, int, float] | None = None,
    tb_ms: float = 0.0,
) -> float | None:
    """计算相对 pts[0] 的非负有限秒数；非有限、溢出或超界时返回 None。"""
    try:
        delta = int(pts[idx]) - int(pts[0])
        if tb_info is not None:
            has_ratio, num, den, tb_float = tb_info
            sec = float(delta * num) / float(den) if has_ratio else float(delta) * tb_float
        elif tb_ms > 0.0:
            sec = float(delta) * tb_ms / 1000.0
        else:
            return None
    except (OverflowError, TypeError, ValueError):
        return None
    if not math.isfinite(sec) or not (0.0 <= sec <= 1e9):
        return None
    return sec


class TimelineCanvas(QWidget):
    """84px 非线性时间轴核心绘制画布（静态底图 QPixmap 缓存 + 动态红游标）。"""

    seek_requested = Signal(int)
    pause_selected = Signal(object)
    clip_drag_started = Signal()
    clip_handle_moved = Signal(int, str, int)
    drag_ended = Signal()
    drag_cancelled = Signal()
    zoom_changed = Signal(float)
    shortcut_triggered = Signal(str, object)
    thumbnail_viewport_requested = Signal(object, bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedHeight(TL_HEIGHT)
        self.setMinimumWidth(240)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)

        self._pal: dict[str, str] = dict(DARK_PALETTE)
        self.total_frames: int = 0
        self.fps: float = 30.0
        self.source_timeline: Any = None
        self.preview_pts_index: Any = None
        self.zoom_level: float = 1.0
        self.scroll_offset: float = 0.0
        self.current_frame_idx: int = 0
        self.selected_pause_id: int | None = None

        self.pause_segments: list[dict[str, Any]] = []
        self.speed_segments: list[dict[str, Any]] = []
        self.clip_segments: list[dict[str, Any]] = []
        self._thumb_cache: OrderedDict[int, QImage] = OrderedDict()
        self._thumb_keys: list[int] = []
        self._thumb_explicit_pinned: set[int] = set()
        self._thumb_anchor_slots: dict[int, int] = {}
        self._thumb_pinned: set[int] = set()
        self._thumb_user_interacted: bool = False
        self._video_label: str = ""
        self._thumb_req_timer = QTimer(self)
        self._thumb_req_timer.setSingleShot(True)
        self._thumb_req_timer.setInterval(_THUMB_VIEWPORT_DEBOUNCE_MS)
        self._thumb_req_timer.timeout.connect(self._emit_viewport_thumb_request)

        self._static_pixmap: QPixmap | None = None
        self._dirty: bool = True
        self._redraw_seq: int = 0

        self.active_handle: tuple[Any, ...] | None = None
        self._clip_drag_notified: bool = False
        self._pending_candidates: list[tuple[float, str, int]] = []
        self._mousedown_x: int = 0
        self._panning: bool = False
        self._pan_button: Qt.MouseButton | None = None
        self._pan_x: int = 0

        self._bindings: dict[str, list[str]] = ui_commands.resolve_keybindings()
        self._visible_ids: set[str] = set(ui_commands.default_visible_ids())
        self._wheel_mode: str = "zoom"
        self._wheel_directions: dict[str, str] = dict(ui_commands.DEFAULT_WHEEL_DIRECTIONS)
        self._zoom_anchor: str = "mouse"

    def set_zoom_anchor(self, anchor: str | None) -> None:
        norm = str(anchor or "").strip().lower()
        self._zoom_anchor = norm if norm in ui_prefs.VALID_ZOOM_ANCHORS else "mouse"

    def set_wheel_mode(self, mode: str | None) -> None:
        if mode is None or mode == "none":
            self._wheel_mode = "none"
        elif mode in ("zoom", "step", "pause"):
            self._wheel_mode = mode
        else:
            self._wheel_mode = "zoom"

    def set_wheel_directions(self, directions: dict[str, Any] | None) -> None:
        self._wheel_directions = ui_commands.resolve_wheel_directions(directions)

    def set_shortcut_bindings(
        self,
        bindings: dict[str, Any] | None,
        visible_ids: list[str] | None = None,
    ) -> None:
        self._bindings = ui_commands.resolve_keybindings(bindings)
        self._visible_ids = set(ui_commands.resolve_visible_ids(visible_ids))

    def _match_commands(self, tok: str, *, exclude_pan: bool = False) -> list[str]:
        norm = ui_commands.normalize_shortcut(tok)
        if not norm:
            return []
        hits: list[str] = []
        for spec in ui_commands.DEFAULT_COMMANDS:
            cid = spec.id
            if cid not in self._visible_ids:
                continue
            if exclude_pan and cid == "timeline_pan":
                continue
            if norm in self._bindings.get(cid, ()):
                hits.append(cid)
        return hits

    def sizeHint(self) -> QSize:
        return QSize(640, TL_HEIGHT)

    def apply_palette(self, pal: dict[str, str]) -> None:
        self._pal = dict(pal)
        self.mark_dirty()
        self.update()

    def set_video_label(self, label: str) -> None:
        text = str(label or "").strip()
        if text != self._video_label:
            self._video_label = text
            self.mark_dirty()
            self.update()

    def _is_unanalyzed(self) -> bool:
        return not self.pause_segments and not self.speed_segments and not self.clip_segments

    def _base_duration_sec(self) -> float:
        if self.total_frames <= 0 or self.fps <= 0.0:
            return 0.0
        dur_s: float | None = None
        if self.source_timeline is None:
            resolved = _resolve_preview_pts(self.preview_pts_index)
            if resolved is not None:
                pts, tb_ms = resolved
                if len(pts) > 0:
                    dur_s = _rel_pts_seconds(pts, min(len(pts) - 1, self.total_frames - 1), tb_ms=tb_ms)
                    if dur_s is not None and len(pts) < self.total_frames:
                        dur_s += float(self.total_frames - len(pts)) / self.fps
        if dur_s is None or dur_s <= 0.0:
            dur_s = max(0.0, float(self.total_frames) / self.fps)
        return dur_s

    def _x_to_sec(self, x: float, canvas_w: int, total_dur_s: float) -> float:
        if canvas_w <= 0 or total_dur_s <= 0.0:
            return 0.0
        ratio = self.scroll_offset + (x / float(canvas_w)) / max(1.0, float(self.zoom_level))
        return max(0.0, min(ratio, 1.0)) * total_dur_s

    def _nearest_thumbnail(self, ts_ms: int) -> tuple[QImage | None, int]:
        keys = self._thumb_keys
        if not keys:
            return None, 10**9
        pos = bisect.bisect_left(keys, ts_ms)
        best_k: int | None = None
        best_d = 10**9
        if pos < len(keys):
            d = abs(keys[pos] - ts_ms)
            if d < best_d:
                best_d, best_k = d, keys[pos]
        if pos > 0:
            d = abs(keys[pos - 1] - ts_ms)
            if d < best_d:
                best_d, best_k = d, keys[pos - 1]
        if best_k is None:
            return None, 10**9
        img = self._thumb_cache.get(best_k)
        if img is not None:
            self._thumb_cache.move_to_end(best_k)
        return img, best_d

    def _sync_thumb_pinned(self) -> None:
        self._thumb_pinned = self._thumb_explicit_pinned | set(self._thumb_anchor_slots.values())

    def _claim_thumb_anchor(self, key: int) -> None:
        total_dur_ms = self._base_duration_sec() * 1000.0
        if total_dur_ms <= 0.0:
            slot = 0
            center_ms = 0.0
        else:
            ratio = max(0.0, min(float(key) / total_dur_ms, 0.999999))
            slot = min(_THUMB_COUNT - 1, max(0, int(ratio * _THUMB_COUNT)))
            center_ms = total_dur_ms * (slot + 0.5) / float(_THUMB_COUNT)
        prev = self._thumb_anchor_slots.get(slot)
        if prev is None or abs(key - center_ms) <= abs(prev - center_ms):
            self._thumb_anchor_slots[slot] = key

    def set_thumbnail_at(self, ts_ms: int, image: QImage | None, *, pinned: bool = False) -> None:
        key = max(0, int(ts_ms))
        if image is None or image.isNull():
            if key in self._thumb_cache:
                del self._thumb_cache[key]
                self._thumb_explicit_pinned.discard(key)
                stale_slots = [s for s, k in self._thumb_anchor_slots.items() if k == key]
                for s in stale_slots:
                    del self._thumb_anchor_slots[s]
                self._sync_thumb_pinned()
                idx = bisect.bisect_left(self._thumb_keys, key)
                if idx < len(self._thumb_keys) and self._thumb_keys[idx] == key:
                    self._thumb_keys.pop(idx)
                if self._is_unanalyzed():
                    self.mark_dirty()
                    self.update()
            return
        if key not in self._thumb_cache:
            bisect.insort(self._thumb_keys, key)
        self._thumb_cache[key] = image
        self._thumb_cache.move_to_end(key)
        if pinned:
            self._thumb_explicit_pinned.add(key)
        else:
            self._claim_thumb_anchor(key)
        self._sync_thumb_pinned()
        while len(self._thumb_cache) > _THUMB_CACHE_MAX:
            evict_k = next((k for k in self._thumb_cache if k not in self._thumb_pinned), None)
            if evict_k is None:
                break
            del self._thumb_cache[evict_k]
            idx = bisect.bisect_left(self._thumb_keys, evict_k)
            if idx < len(self._thumb_keys) and self._thumb_keys[idx] == evict_k:
                self._thumb_keys.pop(idx)
        if self._is_unanalyzed():
            self.mark_dirty()
            self.update()

    def set_thumbnail(self, slot_idx: int, image: QImage | None) -> None:
        idx = int(slot_idx)
        if not (0 <= idx < _THUMB_COUNT):
            return
        dur_ms = self._base_duration_sec() * 1000.0
        ts_ms = int(round(dur_ms * (idx + 0.5) / float(_THUMB_COUNT))) if dur_ms > 0.0 else idx
        self.set_thumbnail_at(ts_ms, image, pinned=True)

    def clear_thumbnails(self) -> None:
        self._thumb_req_timer.stop()
        had = bool(self._thumb_cache)
        self._thumb_cache.clear()
        self._thumb_keys.clear()
        self._thumb_explicit_pinned.clear()
        self._thumb_anchor_slots.clear()
        self._thumb_pinned.clear()
        self._thumb_user_interacted = False
        if had and self._is_unanalyzed():
            self.mark_dirty()
            self.update()

    def _schedule_viewport_thumbs(self) -> None:
        if (
            self.total_frames > 0
            and self._is_unanalyzed()
            and (self.zoom_level > 1.01 or self._thumb_user_interacted)
        ):
            self._thumb_req_timer.start()
        else:
            self._thumb_req_timer.stop()

    def _emit_viewport_thumb_request(self) -> None:
        if self.total_frames <= 0 or not self._is_unanalyzed():
            return
        if self.zoom_level <= 1.01 and not self._thumb_user_interacted:
            return
        w = max(1, self.width())
        total_dur_s = self._base_duration_sec()
        if total_dur_s <= 0.0:
            return
        xs = self._f2x(0, w)
        xe = self._f2x(self.total_frames, w)
        vis_l = max(0.0, xs)
        vis_r = min(float(w), xe)
        if vis_r - vis_l < 4.0:
            return
        film_h = float(_TRACK_FILM_Y2 - _TRACK_FILM_Y1)
        tile_w = max(24.0, film_h * 16.0 / 9.0)
        tile_dur_ms = (tile_w / float(w)) / max(1.0, float(self.zoom_level)) * total_dur_s * 1000.0
        tol_ms = max(400, int(tile_dur_ms * 0.45))
        min_gap_ms = max(350, int(tile_dur_ms * 0.75))
        k_start = max(0, int(math.floor((vis_l - xs) / tile_w)))
        k_end = min(k_start + 64, int(math.ceil((vis_r - xs) / tile_w)))
        missing: list[float] = []
        last_req_ms = -10**9
        for k in range(k_start, k_end):
            mid_x = xs + (k + 0.5) * tile_w
            if mid_x > xe:
                mid_x = min(xe, xs + k * tile_w + max(1.0, (xe - (xs + k * tile_w)) * 0.5))
            ts_sec = self._x_to_sec(mid_x, w, total_dur_s)
            ts_ms = int(round(ts_sec * 1000.0))
            _, dist_ms = self._nearest_thumbnail(ts_ms)
            if dist_ms > tol_ms and (ts_ms - last_req_ms) >= min_gap_ms:
                missing.append(ts_sec)
                last_req_ms = ts_ms
        if len(missing) > _THUMB_VIEWPORT_MAX:
            n = len(missing)
            missing = [
                missing[round(i * (n - 1) / float(_THUMB_VIEWPORT_MAX - 1))]
                for i in range(_THUMB_VIEWPORT_MAX)
            ]
        if missing:
            self.thumbnail_viewport_requested.emit(tuple(missing), tile_dur_ms < 2500.0)

    def mark_dirty(self) -> None:
        self._dirty = True
        self._static_pixmap = None

    def redraw(self) -> None:
        self._redraw_seq += 1
        self.mark_dirty()
        self._ensure_static_pixmap()
        self.update()

    def cancel_active_drag(self) -> None:
        """中止进行中的手柄/平移拖拽并清理临时状态后重绘。"""
        self.active_handle = None
        self._pending_candidates = []
        self._clip_drag_notified = False
        self._mousedown_x = 0
        self._panning = False
        self._pan_button = None
        self.redraw()

    def _f2x(self, frame_idx: int, canvas_w: int) -> float:
        if self.total_frames <= 0:
            return 0.0
        return (frame_idx / self.total_frames - self.scroll_offset) * self.zoom_level * canvas_w

    def _x2f(self, x: float, canvas_w: int) -> int:
        if canvas_w <= 0 or self.total_frames <= 0:
            return 0
        ratio = self.scroll_offset + (x / canvas_w) / self.zoom_level
        return int(max(0.0, min(ratio, 1.0)) * self.total_frames)

    def ensure_pointer_visible(self) -> None:
        if self.total_frames <= 0 or self.zoom_level <= 1.0:
            return
        p = self.current_frame_idx / self.total_frames
        vw = 1.0 / self.zoom_level
        rel = (p - self.scroll_offset) / vw
        if 0.04 <= rel <= 0.94:
            return
        new_off = max(0.0, min(p - 0.15 * vw, 1.0 - vw))
        if abs(new_off - self.scroll_offset) > 1e-9:
            self.scroll_offset = new_off
            self.mark_dirty()
            self.update()
            self._schedule_viewport_thumbs()

    def _set_zoom(self, new_zoom: float, *, anchor_x: float | None = None) -> None:
        if self.total_frames <= 0:
            return
        w = max(1, self.width())
        old_zoom = max(1.0, float(self.zoom_level))
        max_zoom = max(500.0, 30.0 * self.total_frames / w)
        clamped = max(1.0, min(float(new_zoom), max_zoom))
        self.zoom_level = clamped
        vw = 1.0 / self.zoom_level
        if clamped <= 1.0:
            self.scroll_offset = 0.0
        elif self._zoom_anchor == "mouse" and anchor_x is not None:
            ax = max(0.0, min(float(anchor_x), float(w)))
            r_anchor = max(0.0, min(self.scroll_offset + (ax / w) / old_zoom, 1.0))
            self.scroll_offset = max(0.0, min(r_anchor - (ax / w) / self.zoom_level, 1.0 - vw))
        elif self._zoom_anchor == "playhead_center":
            p = max(0.0, min(self.current_frame_idx / self.total_frames, 1.0))
            self.scroll_offset = max(0.0, min(p - vw / 2.0, 1.0 - vw))
        else:
            p = max(0.0, min(self.current_frame_idx / self.total_frames, 1.0))
            old_vw = 1.0 / old_zoom
            eps = 1e-9
            if self.scroll_offset - eps <= p <= self.scroll_offset + old_vw + eps:
                screen_frac = max(0.0, min(1.0, (p - self.scroll_offset) * old_zoom))
                self.scroll_offset = max(0.0, min(p - screen_frac * vw, 1.0 - vw))
            else:
                self.scroll_offset = max(0.0, min(p - vw / 2.0, 1.0 - vw))
        self._thumb_user_interacted = True
        self.mark_dirty()
        self.update()
        self._schedule_viewport_thumbs()
        self.zoom_changed.emit(self.zoom_level)

    def _ensure_static_pixmap(self) -> QPixmap:
        w = max(1, self.width())
        h = TL_HEIGHT
        dpr = max(1.0, float(self.devicePixelRatioF()))
        pw = max(1, round(w * dpr))
        ph = max(1, round(h * dpr))
        if (
            not self._dirty
            and self._static_pixmap is not None
            and self._static_pixmap.width() == pw
            and self._static_pixmap.height() == ph
            and abs(self._static_pixmap.devicePixelRatio() - dpr) < 1e-6
        ):
            return self._static_pixmap

        pm = QPixmap(pw, ph)
        pm.setDevicePixelRatio(dpr)
        pm.fill(QColor(self._pal.get("timeline_bg", "#1A1A1A")))
        if self.total_frames > 0:
            painter = QPainter(pm)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
            self._paint_base_track(painter, w)
            self._paint_speed_band(painter, w)
            self._paint_pause_band(painter, w)
            self._paint_clip_band(painter, w)
            self._paint_ticks(painter, w, h)
            painter.end()

        self._static_pixmap = pm
        self._dirty = False
        return pm

    @staticmethod
    def _fill_band(
        painter: QPainter,
        x1f: float,
        x2f: float,
        y1: int,
        y2: int,
        w: int,
        color: QColor,
    ) -> None:
        xi1 = max(0, int(x1f))
        xi2 = min(w, int(x2f))
        if xi1 == xi2 and x2f > x1f and xi1 < w:
            xi2 += 1
        if xi2 > xi1 and y2 > y1:
            painter.fillRect(xi1, y1, xi2 - xi1, y2 - y1, color)

    @staticmethod
    def _paint_manual_badge(painter: QPainter, x1f: float, x2f: float, y1: int, w: int) -> None:
        xi1 = max(0, int(x1f))
        xi2 = min(w, int(x2f))
        bw = min(3, xi2 - xi1)
        if bw > 0:
            painter.fillRect(xi1, y1, bw, 3, _MANUAL_BADGE_COLOR)

    def _format_base_duration(self) -> str:
        dur_s = self._base_duration_sec()
        if dur_s <= 0.0:
            return ""
        total_sec = max(0, int(round(dur_s)))
        if total_sec >= 3600:
            hh, rem = divmod(total_sec, 3600)
            mm, ss = divmod(rem, 60)
            return f"{hh}:{mm:02d}:{ss:02d}"
        mm, ss = divmod(total_sec, 60)
        return f"{mm:02d}:{ss:02d}"

    def _paint_base_track(self, painter: QPainter, w: int) -> None:
        if not self._is_unanalyzed():
            return
        xs = self._f2x(0, w)
        xe = self._f2x(self.total_frames, w)
        if xe <= 0 or xs >= w:
            return
        vis_l = max(0.0, xs)
        vis_r = min(float(w), xe)
        vis_w = vis_r - vis_l
        if vis_w < 1.0:
            return
        is_dark = self._pal.get("mode", "dark") == "dark"
        header_col = _BASE_HEADER_DARK if is_dark else _BASE_HEADER_LIGHT
        footer_col = _BASE_FOOTER_DARK if is_dark else _BASE_FOOTER_LIGHT
        dpr = max(1.0, float(self.devicePixelRatioF()))
        track_h = float(_TRACK_FOOTER_Y2 - _TRACK_TOP_Y)
        track_rect = QRectF(vis_l, float(_TRACK_TOP_Y), vis_w, track_h)

        painter.save()
        clip_path = QPainterPath()
        clip_path.addRoundedRect(track_rect, 3.0, 3.0)
        painter.setClipPath(clip_path)

        # 顶栏（剪映深青标题条）
        painter.fillRect(
            QRectF(vis_l, float(_TRACK_TOP_Y), vis_w, float(_TRACK_HEADER_H)),
            header_col,
        )
        # 中段胶片底色
        film_h = float(_TRACK_FILM_Y2 - _TRACK_FILM_Y1)
        painter.fillRect(
            QRectF(vis_l, float(_TRACK_FILM_Y1), vis_w, film_h),
            _BASE_TRACK_FILL,
        )
        # 固定 16:9 瓦片平铺（锚定轨道物理起点 xs，放大永不拉伸裁缝发糊；按时间取最近缓存图）
        has_thumb = bool(self._thumb_keys)
        total_dur_s = self._base_duration_sec()
        if has_thumb and self.total_frames > 0 and film_h > 0.5 and total_dur_s > 0.0:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            tile_w = max(24.0, film_h * 16.0 / 9.0)
            k_start = max(0, int(math.floor((vis_l - xs) / tile_w)))
            k_end = min(k_start + 64, int(math.ceil((vis_r - xs) / tile_w)))
            dst_ratio = tile_w / film_h
            for k in range(k_start, k_end):
                tx1 = xs + k * tile_w
                if tx1 >= vis_r or tx1 + tile_w <= vis_l:
                    continue
                mid_x = tx1 + tile_w * 0.5
                ts_ms = int(round(self._x_to_sec(mid_x, w, total_dur_s) * 1000.0))
                img, _ = self._nearest_thumbnail(ts_ms)
                if img is not None and not img.isNull():
                    iw, ih = float(img.width()), float(img.height())
                    if iw > 0.0 and ih > 0.0:
                        src_ratio = iw / ih
                        if src_ratio > dst_ratio:
                            crop_w = ih * dst_ratio
                            src_rect = QRectF((iw - crop_w) * 0.5, 0.0, crop_w, ih)
                        else:
                            crop_h = iw / dst_ratio
                            src_rect = QRectF(0.0, (ih - crop_h) * 0.5, iw, crop_h)
                        painter.drawImage(
                            QRectF(tx1, float(_TRACK_FILM_Y1), tile_w, film_h),
                            img,
                            src_rect,
                        )
                if k > 0 and vis_l + 1.0 < tx1 < vis_r - 1.0:
                    painter.fillRect(
                        QRectF(snap_px(tx1, dpr), float(_TRACK_FILM_Y1), 1.0, film_h),
                        _BASE_SLOT_SEP,
                    )

        # 顶栏与胶片区柔和亮青分界线 + 底边收边条
        painter.fillRect(QRectF(vis_l, float(_TRACK_FILM_Y1), vis_w, 1.0), _BASE_HEADER_DIV)
        painter.fillRect(
            QRectF(vis_l, float(_TRACK_FOOTER_Y1), vis_w, float(_TRACK_FOOTER_Y2 - _TRACK_FOOTER_Y1)),
            footer_col,
        )
        painter.fillRect(QRectF(vis_l, float(_TRACK_FOOTER_Y1), vis_w, 1.0), _BASE_HEADER_DIV)

        # 顶栏文字：左侧文件名 + 时长，右侧未分析轻提示（有图时不遮画面）
        hdr_font = QFont()
        hdr_font.setFamilies(["Microsoft YaHei UI", "Segoe UI", "sans-serif"])
        hdr_font.setPointSize(8)
        painter.setFont(hdr_font)
        fm_hdr = QFontMetrics(hdr_font)
        dur_str = self._format_base_duration()
        left_title = f"{self._video_label}  {dur_str}".strip() if self._video_label else dur_str
        right_hint = "未分析 · 点击或拖动预览"
        right_w = float(fm_hdr.horizontalAdvance(right_hint)) if (has_thumb and vis_w >= 260.0) else 0.0
        if left_title and vis_w >= 80.0:
            avail_left = max(24.0, vis_w - 16.0 - (right_w + 16.0 if right_w > 0.0 else 0.0))
            elided = fm_hdr.elidedText(left_title, Qt.TextElideMode.ElideMiddle, int(avail_left))
            painter.setPen(_BASE_TITLE_COLOR)
            painter.drawText(
                QRectF(vis_l + 8.0, float(_TRACK_TOP_Y), avail_left, float(_TRACK_HEADER_H)),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                elided,
            )
        if has_thumb and right_w > 0.0:
            painter.setPen(_BASE_TRACK_HINT)
            painter.drawText(
                QRectF(vis_r - right_w - 8.0, float(_TRACK_TOP_Y), right_w + 2.0, float(_TRACK_HEADER_H)),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                right_hint,
            )
        elif not has_thumb and vis_w >= 240.0:
            hint_font = QFont()
            hint_font.setFamilies(["Microsoft YaHei UI", "Segoe UI", "sans-serif"])
            hint_font.setPointSize(9)
            painter.setFont(hint_font)
            painter.setPen(_BASE_TRACK_HINT)
            painter.drawText(
                QRectF(vis_l, float(_TRACK_FILM_Y1), vis_w, film_h),
                Qt.AlignmentFlag.AlignCenter,
                "未分析 · 点击或拖动时间轴预览",
            )

        painter.restore()
        # 锐利 1px 剪映青圆角外框
        pw = snap_pen_width(1.0, dpr)
        half = pw * 0.5
        bx1 = snap_stroke_coord(vis_l + half, pw, dpr)
        by1 = snap_stroke_coord(float(_TRACK_TOP_Y) + half, pw, dpr)
        bx2 = snap_stroke_coord(max(vis_l + half + 1.0, vis_r - half), pw, dpr)
        by2 = snap_stroke_coord(float(_TRACK_FOOTER_Y2) - half, pw, dpr)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(QPen(_BASE_BORDER_COLOR, pw))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QRectF(bx1, by1, max(1.0, bx2 - bx1), max(1.0, by2 - by1)), 3.0, 3.0)
        painter.restore()

    def _paint_speed_band(self, painter: QPainter, w: int) -> None:
        for seg in self.speed_segments:
            xs = self._f2x(int(seg["start"]), w)
            xe = self._f2x(int(seg["end"]) + 1, w)
            if xe < 0 or xs > w:
                continue
            col = _SPEED_COLORS.get(seg.get("type"))
            if col is not None:
                self._fill_band(painter, xs, xe, _SPEED_BAND_Y1, _SPEED_BAND_Y2, w, col)

    def _paint_pause_band(self, painter: QPainter, w: int) -> None:
        sel_color = QColor("#FFFFFF")
        for seg in self.pause_segments:
            start = int(seg["start"])
            end = int(seg["end"])
            xs = self._f2x(start, w)
            xe = self._f2x(end + 1, w)
            if xe < 0 or xs > w:
                continue
            mode = seg.get("mode", "auto")
            if mode == "all":
                self._fill_band(painter, xs, xe, _PAUSE_BAND_Y1, _PAUSE_BAND_Y2, w, _PAUSE_COLORS[1])
            elif mode == "keep":
                self._fill_band(painter, xs, xe, _PAUSE_BAND_Y1, _PAUSE_BAND_Y2, w, _PAUSE_COLORS[0])
            else:
                mask = seg.get("local_del_mask")
                if mask is None or len(mask) == 0:
                    self._fill_band(painter, xs, xe, _PAUSE_BAND_Y1, _PAUSE_BAND_Y2, w, _PAUSE_COLORS[0])
                else:
                    cur = int(mask[0])
                    st = 0
                    n = len(mask)
                    for i in range(1, n):
                        val = int(mask[i])
                        if val != cur:
                            self._fill_band(
                                painter,
                                self._f2x(start + st, w),
                                self._f2x(start + i, w),
                                _PAUSE_BAND_Y1,
                                _PAUSE_BAND_Y2,
                                w,
                                _PAUSE_COLORS.get(cur, _PAUSE_COLORS[0]),
                            )
                            cur = val
                            st = i
                    self._fill_band(
                        painter,
                        self._f2x(start + st, w),
                        self._f2x(start + n, w),
                        _PAUSE_BAND_Y1,
                        _PAUSE_BAND_Y2,
                        w,
                        _PAUSE_COLORS.get(cur, _PAUSE_COLORS[0]),
                    )
            is_sel = self.selected_pause_id is not None and self.selected_pause_id == seg.get("id")
            if is_sel:
                xi1 = max(0, int(xs))
                xi2 = min(w, int(xe))
                if xi1 == xi2 and xe > xs and xi1 < w:
                    xi2 += 1
                seg_w = xi2 - xi1
                seg_h = _PAUSE_BAND_Y2 - _PAUSE_BAND_Y1
                if seg_w > 0 and seg_h > 0:
                    bw = 2 if seg_w >= 4 else 1
                    bh = 2 if seg_h >= 4 else 1
                    painter.fillRect(xi1, _PAUSE_BAND_Y1, seg_w, bh, sel_color)
                    painter.fillRect(xi1, _PAUSE_BAND_Y2 - bh, seg_w, bh, sel_color)
                    painter.fillRect(xi1, _PAUSE_BAND_Y1, bw, seg_h, sel_color)
                    painter.fillRect(xi2 - bw, _PAUSE_BAND_Y1, bw, seg_h, sel_color)
            if seg.get("edit_source") in _MANUAL_SOURCES:
                badge_x = xs + 2.0 if (is_sel and xe - xs >= 7.0) else xs
                badge_y = _PAUSE_BAND_Y1 + 2 if (is_sel and xe - xs >= 7.0) else _PAUSE_BAND_Y1
                self._paint_manual_badge(painter, badge_x, xe, badge_y, w)

    def _paint_clip_band(self, painter: QPainter, w: int) -> None:
        for seg in self.clip_segments:
            xs = self._f2x(int(seg["start"]), w)
            xe = self._f2x(int(seg["end"]) + 1, w)
            if xe < 0 or xs > w:
                continue
            xki = self._f2x(int(seg["keep_in"]), w)
            xko = self._f2x(int(seg["keep_out"]) + 1, w)
            self._fill_band(painter, xs, xki, _CLIP_BAND_Y1, _CLIP_BAND_Y2, w, _CLIP_DEL_COLOR)
            self._fill_band(painter, xki, xko, _CLIP_BAND_Y1, _CLIP_BAND_Y2, w, _CLIP_KEEP_COLOR)
            self._fill_band(painter, xko, xe, _CLIP_BAND_Y1, _CLIP_BAND_Y2, w, _CLIP_DEL_COLOR)
            if seg.get("edit_source") in _MANUAL_SOURCES:
                self._paint_manual_badge(painter, xs, xe, _CLIP_BAND_Y1, w)
            for hx in (xki, xko):
                hxi = int(hx)
                if 0 <= hxi <= w:
                    xi1 = max(0, hxi - 3)
                    xi2 = min(w, hxi + 4)
                    if xi2 > xi1:
                        painter.fillRect(
                            xi1, _CLIP_HANDLE_Y1, xi2 - xi1, _CLIP_HANDLE_Y2 - _CLIP_HANDLE_Y1,
                            _CLIP_HANDLE_COLOR,
                        )

    def _paint_coarse_ticks(
        self,
        painter: QPainter,
        w: int,
        h: int,
        tick_font: QFont,
        dpr: float,
        tick_pw: float,
        pts: Any,
        tb_info: Any,
        preview_tb_ms: float,
    ) -> None:
        has_pts = pts is not None and (tb_info is not None or preview_tb_ms > 0.0)
        n_pts = len(pts) if has_pts else 0
        last_pts_sec = (
            _rel_pts_seconds(pts, n_pts - 1, tb_info=tb_info, tb_ms=preview_tb_ms)
            if (has_pts and n_pts > 0)
            else None
        )

        def _frame_sec(idx: int) -> float:
            clamped = max(0, idx)
            if has_pts and n_pts > 0:
                if clamped < n_pts:
                    sec_val = _rel_pts_seconds(pts, clamped, tb_info=tb_info, tb_ms=preview_tb_ms)
                    if sec_val is not None:
                        return sec_val
                elif last_pts_sec is not None:
                    return last_pts_sec + (clamped - (n_pts - 1)) / self.fps
            return clamped / self.fps

        start_f = max(0, int(self.scroll_offset * self.total_frames))
        end_f = min(
            self.total_frames,
            max(start_f + 1, int(math.ceil((self.scroll_offset + 1.0 / self.zoom_level) * self.total_frames))),
        )
        vis_start_s = _frame_sec(start_f)
        vis_end_s = max(vis_start_s, _frame_sec(max(start_f, end_f - 1)))
        pts_total_s = _frame_sec(self.total_frames - 1) if (has_pts and n_pts > 0) else 0.0
        total_dur_s = pts_total_s if (has_pts and n_pts > 0 and pts_total_s > 0.0) else (self.total_frames / self.fps)
        pts_vis_s = vis_end_s - vis_start_s
        if has_pts and n_pts > 0 and pts_vis_s > 0.0:
            vis_dur_s = pts_vis_s
        else:
            vis_dur_s = max((end_f - start_f) / self.fps, 1.0 / self.fps)
        px_per_sec = w / vis_dur_s
        if not math.isfinite(px_per_sec) or px_per_sec <= 0.0:
            return

        major_step = _COARSE_TICK_STEPS[-1]
        for cand in _COARSE_TICK_STEPS:
            if cand * px_per_sec >= 76.0:
                major_step = cand
                break
        else:
            while major_step * px_per_sec < 76.0:
                major_step *= 2

        minor_step = 0
        for div in (4, 5, 2):
            if major_step % div == 0 and (major_step // div) * px_per_sec >= 18.0:
                minor_step = major_step // div
                break

        def _sec_to_x(sec_val: int) -> float | None:
            if sec_val <= 0:
                return self._f2x(0.0, w)
            if sec_val > total_dur_s + 1e-6:
                return None
            if not has_pts or n_pts <= 1 or last_pts_sec is None:
                return self._f2x(sec_val * self.fps, w)
            if sec_val > last_pts_sec + 1e-6:
                if n_pts >= self.total_frames:
                    return None
                f_est = float(n_pts - 1) + (sec_val - last_pts_sec) * self.fps
                if f_est > self.total_frames + 1e-6:
                    return None
                return self._f2x(f_est, w)
            lo, hi = 0, n_pts - 1
            while lo < hi:
                mid = (lo + hi) // 2
                if _frame_sec(mid) < sec_val:
                    lo = mid + 1
                else:
                    hi = mid
            return self._f2x(float(lo), w)

        y_ruler = snap_px(14.0, dpr)
        y_minor_top = snap_px(9.0, dpr)
        max_sec = min(vis_end_s + major_step, total_dur_s + 1e-6)

        if minor_step > 0:
            painter.setPen(QPen(QColor("#525666"), tick_pw))
            t_min = max(0, int(math.floor(vis_start_s / minor_step)) * minor_step)
            for _ in range(512):
                if t_min > max_sec:
                    break
                if t_min % major_step != 0:
                    px = _sec_to_x(t_min)
                    if px is not None and 0.0 <= px <= w:
                        spx = snap_stroke_coord(px, tick_pw, dpr)
                        painter.drawLine(QPointF(spx, y_minor_top), QPointF(spx, y_ruler))
                t_min += minor_step

        fm = QFontMetrics(tick_font)
        unanalyzed = self._is_unanalyzed()
        show_guides = unanalyzed and not bool(self._thumb_keys)
        t_maj = max(0, int(math.floor(vis_start_s / major_step)) * major_step)
        last_label_right = -1e9
        for _ in range(256):
            if t_maj > max_sec:
                break
            px = _sec_to_x(t_maj)
            if px is not None and -1.0 <= px <= w + 1.0:
                spx = snap_stroke_coord(max(0.0, min(float(w), px)), tick_pw, dpr)
                painter.setPen(QPen(QColor("#7E8494"), tick_pw))
                painter.drawLine(QPointF(spx, 0.0), QPointF(spx, y_ruler))
                if show_guides and 1.0 < px < w - 1.0:
                    painter.setPen(QPen(_COARSE_GUIDE_COLOR, tick_pw))
                    painter.drawLine(QPointF(spx, float(_TRACK_FILM_Y1)), QPointF(spx, float(_TRACK_FILM_Y2)))
                if t_maj >= 3600:
                    hh, rem = divmod(t_maj, 3600)
                    mm, ss = divmod(rem, 60)
                    label = f"{hh}:{mm:02d}:{ss:02d}"
                else:
                    mm, ss = divmod(t_maj, 60)
                    label = f"{mm}:{ss:02d}"
                lx = spx + 3.0
                lw = float(fm.horizontalAdvance(label))
                if lx >= last_label_right + 6.0 and lx + lw <= w - 4.0:
                    painter.setPen(QColor("#9BA1B0"))
                    painter.drawText(QPointF(lx, 11.0), label)
                    last_label_right = lx + lw
            t_maj += major_step

    def _paint_ticks(self, painter: QPainter, w: int, h: int) -> None:
        if self.total_frames <= 0 or self.fps <= 0:
            return
        px_per_frame = w * self.zoom_level / self.total_frames
        clock = self.source_timeline
        tick_font = QFont()
        tick_font.setFamilies(["Cascadia Mono", "Consolas", "Microsoft YaHei UI", "monospace"])
        tick_font.setPointSize(9)
        painter.setFont(tick_font)

        previous_second = -1
        tb_info = None
        pts = None
        preview_tb_ms = 0.0
        if clock is not None:
            pts = getattr(clock, "pts", None)
            tb_info = _resolve_time_base_ratio(getattr(clock, "time_base", None))
            if pts is None or tb_info is None or len(pts) == 0:
                clock = None
                pts = None
                tb_info = None
        if self.source_timeline is None:
            parsed_pts = _resolve_preview_pts(self.preview_pts_index)
            if parsed_pts is not None:
                pts, preview_tb_ms = parsed_pts

        dpr = max(1.0, float(self.devicePixelRatioF()))
        tick_pw = snap_pen_width(1.0, dpr)
        if px_per_frame < 4:
            self._paint_coarse_ticks(painter, w, h, tick_font, dpr, tick_pw, pts, tb_info, preview_tb_ms)
            return

        start_f = max(0, int(self.scroll_offset * self.total_frames) - 1)
        end_f = min(self.total_frames, int((self.scroll_offset + 1.0 / self.zoom_level) * self.total_frames) + 2)
        fps_int = max(1, int(round(self.fps)))
        if px_per_frame >= 20:
            step = 1
        elif px_per_frame >= 10:
            step = 2
        elif px_per_frame >= 6:
            step = 5
        else:
            step = max(1, fps_int // 6)

        y_bot = snap_px(float(h - 20), dpr)
        y_mid = snap_px(float(h - 30), dpr)
        y_min = snap_px(float(h - 25), dpr)

        def _draw_tick(px: float, is_second: bool, sec: int, frame_idx: int) -> None:
            spx = snap_stroke_coord(px, tick_pw, dpr)
            if is_second:
                painter.setPen(QPen(QColor("#888888"), tick_pw))
                painter.drawLine(QPointF(spx, 0.0), QPointF(spx, y_bot))
                m, s = divmod(max(0, sec), 60)
                label = f"{m}:{s:02d}" if m > 0 else f"{s}s"
                painter.setPen(QColor("#999999"))
                painter.drawText(QPointF(spx + 2.0, 11.0), label)
            elif frame_idx % 5 == 0:
                painter.setPen(QPen(QColor("#666666"), tick_pw))
                painter.drawLine(QPointF(spx, y_mid), QPointF(spx, y_bot))
            else:
                painter.setPen(QPen(QColor("#444444"), tick_pw))
                painter.drawLine(QPointF(spx, y_min), QPointF(spx, y_bot))

        if pts is None or (tb_info is None and preview_tb_ms <= 0.0):
            start_sec = max(0, start_f // fps_int)
            end_sec = max(start_sec, max(start_f, end_f - 1) // fps_int)
            for sec_idx in range(start_sec, end_sec + 1):
                base_f = sec_idx * fps_int
                for off in range(0, fps_int, step):
                    f = base_f + off
                    if f < start_f:
                        continue
                    if f >= end_f:
                        break
                    if off > 0 and (fps_int - off) * px_per_frame < 4:
                        continue
                    px = self._f2x(f, w)
                    if px < 0 or px > w:
                        continue
                    _draw_tick(px, off == 0, sec_idx if off == 0 else 0, f)
        else:
            def _pts_sec(i: int, frame_idx: int) -> int:
                sec_val = _rel_pts_seconds(pts, i, tb_info=tb_info, tb_ms=preview_tb_ms)
                if sec_val is None:
                    return max(0, int(frame_idx)) // fps_int
                if tb_info is not None and tb_info[0]:
                    try:
                        return int(max(0, (int(pts[i]) - int(pts[0])) * tb_info[1] // tb_info[2]))
                    except (OverflowError, TypeError, ValueError):
                        return max(0, int(frame_idx)) // fps_int
                return int(sec_val)

            prev_idx = min(max(0, start_f - 1), len(pts) - 1)
            previous_second = _pts_sec(prev_idx, start_f - 1) if start_f > 0 else -1
            for f in range(start_f, end_f):
                idx = min(f, len(pts) - 1)
                sec = _pts_sec(idx, f)
                is_second = sec > previous_second
                previous_second = sec
                if not is_second and (f % step) != 0:
                    continue
                px = self._f2x(f, w)
                if px < 0 or px > w:
                    continue
                _draw_tick(px, is_second, sec, f)

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        w_f = float(max(1, self.width()))
        h_f = float(TL_HEIGHT)
        bw = float(STYLE_METRICS["border_width"])
        t_dpr = float(painter.deviceTransform().m11())
        paint_dpr = max(
            1.0,
            t_dpr if math.isfinite(t_dpr) and t_dpr > 0.0 else float(self.devicePixelRatioF()),
        )
        pen_w = snap_pen_width(bw, paint_dpr)
        extra = max(0.0, pen_w - bw)
        parent_w = w_f + 2.0 * bw
        parent_w_edge = int(math.floor(parent_w * paint_dpr + 0.5)) / paint_dpr
        clip_x = extra
        clip_y = extra
        clip_r = min(w_f, parent_w_edge - bw - pen_w)
        clip_w = max(1.0, clip_r - clip_x)
        clip_right = clip_x + clip_w
        inner_r = float(max(1, STYLE_METRICS["radius_lg"] - STYLE_METRICS["border_width"]))
        r = max(
            0.5,
            min(
                max(1.0, inner_r - extra),
                max(0.5, clip_w * 0.5),
                max(0.5, h_f - clip_y),
            ),
        )
        clip_path = QPainterPath()
        clip_path.moveTo(clip_x, h_f)
        clip_path.lineTo(clip_x, clip_y + r)
        clip_path.arcTo(QRectF(clip_x, clip_y, 2.0 * r, 2.0 * r), 180.0, -90.0)
        clip_path.lineTo(clip_right - r, clip_y)
        clip_path.arcTo(QRectF(clip_right - 2.0 * r, clip_y, 2.0 * r, 2.0 * r), 90.0, -90.0)
        clip_path.lineTo(clip_right, h_f)
        clip_path.closeSubpath()
        painter.setClipPath(clip_path)

        pm = self._ensure_static_pixmap()
        painter.drawPixmap(0, 0, pm)

        w = max(1, self.width())
        h = TL_HEIGHT
        if self.total_frames > 0:
            px = self._f2x(self.current_frame_idx, w)
            if 0 <= px <= w:
                dpr = max(1.0, float(self.devicePixelRatioF()))
                line_pw = snap_pen_width(2.0, dpr)
                spx = snap_stroke_coord(px, line_pw, dpr)
                tip_y = snap_px(14.0, dpr)
                tri_pw = snap_pen_width(1.0, dpr)
                top_y = snap_stroke_coord(tri_pw * 0.5, tri_pw, dpr)
                painter.setPen(QPen(QColor("#FF4444"), line_pw))
                painter.drawLine(QPointF(spx, tip_y), QPointF(spx, float(h)))
                tri = QPolygonF([
                    QPointF(snap_px(spx - 7.0, dpr), top_y),
                    QPointF(snap_px(spx + 7.0, dpr), top_y),
                    QPointF(spx, tip_y),
                ])
                painter.setPen(QPen(QColor("#CC2222"), tri_pw))
                painter.setBrush(QColor("#FF4444"))
                painter.drawPolygon(tri)
        painter.end()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self.mark_dirty()
        self._schedule_viewport_thumbs()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._thumb_req_timer.stop()
        super().hideEvent(event)

    def _collect_candidates(self, event_x: float, event_y: float, canvas_w: int) -> list[tuple[float, str, int]]:
        if not (_CLIP_HANDLE_Y1 <= event_y <= _CLIP_HANDLE_Y2):
            return []
        cands: list[tuple[float, str, int]] = []
        radius = 12.0
        for seg in self.clip_segments:
            seg_id = int(seg["id"])
            ix = self._f2x(int(seg["keep_in"]), canvas_w)
            ox = self._f2x(int(seg["keep_out"]) + 1, canvas_w)
            if abs(event_x - ix) < radius:
                cands.append((abs(event_x - ix), "clip_in", seg_id))
            if abs(event_x - ox) < radius:
                cands.append((abs(event_x - ox), "clip_out", seg_id))
        return cands

    def _resolve_handle(self, dx: float) -> tuple[str, int]:
        if len(self._pending_candidates) == 1:
            return (self._pending_candidates[0][1], self._pending_candidates[0][2])
        if dx > 0:
            prefer = {"clip_in"}
        elif dx < 0:
            prefer = {"clip_out"}
        else:
            prefer = set()
        for _, htype, hid in sorted(self._pending_candidates):
            if htype in prefer:
                return (htype, hid)
        best = sorted(self._pending_candidates)[0]
        return (best[1], best[2])

    def _move_clip_handle_local(self, seg_id: int, side: str, tf: int) -> bool:
        for seg in self.clip_segments:
            if int(seg["id"]) != seg_id:
                continue
            s0, s1 = int(seg["start"]), int(seg["end"])
            old_ki, old_ko = int(seg["keep_in"]), int(seg["keep_out"])
            if side == "in":
                new_ki = max(s0, min(tf, s1 + 1))
                new_ko = old_ko
                if new_ki > new_ko:
                    new_ko = min(new_ki - 1, s1)
            else:
                new_ko = max(s0 - 1, min(s1, tf - 1))
                new_ki = old_ki
                if new_ko < new_ki:
                    new_ki = max(new_ko + 1, s0)
            if (new_ki, new_ko) == (old_ki, old_ko):
                return False
            seg["keep_in"] = new_ki
            seg["keep_out"] = new_ko
            seg["edit_source"] = "user_drag"
            return True
        return False

    def _trigger_matched_commands(
        self, matched: list[str], tf: int | None, *, anchor_x: float | None = None,
    ) -> None:
        for cmd_id in matched:
            if cmd_id == "timeline_zoom_in":
                if self.total_frames > 0:
                    self._set_zoom(self.zoom_level * _ZOOM_STEP, anchor_x=anchor_x)
            elif cmd_id == "timeline_zoom_out":
                if self.total_frames > 0:
                    self._set_zoom(self.zoom_level / _ZOOM_STEP, anchor_x=anchor_x)
            elif cmd_id == "timeline_zoom_reset":
                if self.total_frames > 0:
                    self._set_zoom(1.0)
            self.shortcut_triggered.emit(cmd_id, tf)

    def _select_pause_at_band(self, ey: float, tf: int) -> None:
        if not (_PAUSE_BAND_Y1 <= ey <= _PAUSE_BAND_Y2 + 3):
            return
        clicked_seg_id: int | None = None
        for seg in self.pause_segments:
            if int(seg["start"]) <= tf <= int(seg["end"]):
                clicked_seg_id = int(seg["id"])
                break
        if clicked_seg_id is not None:
            self.selected_pause_id = clicked_seg_id
            self.mark_dirty()
            self.update()
            self.pause_selected.emit(clicked_seg_id)
        elif self.selected_pause_id is not None:
            self.selected_pause_id = None
            self.mark_dirty()
            self.update()
            self.pause_selected.emit(None)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        ex = event.position().x()
        ey = event.position().y()
        btn = event.button()
        mods = event.modifiers()
        btn_tok = qt_mouse_button_token(btn)
        full_tok = f"{qt_mods_prefix(mods)}{btn_tok}" if btn_tok else ""

        if full_tok:
            norm_full = ui_commands.normalize_shortcut(full_tok)
            if (
                norm_full
                and "timeline_pan" in self._visible_ids
                and norm_full in self._bindings.get("timeline_pan", ())
            ):
                if (
                    self.active_handle is not None
                    or self._pending_candidates
                    or self._clip_drag_notified
                ):
                    self.cancel_active_drag()
                    self.drag_cancelled.emit()
                self._panning = True
                self._pan_button = btn
                self._pan_x = int(ex)
                event.accept()
                return

            matched = self._match_commands(full_tok, exclude_pan=True)
            if matched:
                if any(c in _WRITE_CMD_IDS for c in matched) and (
                    self.active_handle is not None
                    or self._pending_candidates
                    or self._clip_drag_notified
                ):
                    self.cancel_active_drag()
                    self.drag_cancelled.emit()
                w = max(1, self.width())
                tf = (
                    max(0, min(self._x2f(ex, w), self.total_frames - 1))
                    if self.total_frames > 0
                    else None
                )
                self._trigger_matched_commands(matched, tf, anchor_x=ex)
                event.accept()
                return

        if btn != Qt.MouseButton.LeftButton or mods != Qt.KeyboardModifier.NoModifier:
            return
        if self.total_frames <= 0:
            return
        w = max(1, self.width())
        tf = max(0, min(self._x2f(ex, w), self.total_frames - 1))
        cands = self._collect_candidates(ex, ey, w)
        px = self._f2x(self.current_frame_idx, w)
        red_hit = abs(ex - px) < 8.0

        if ey < 14 and red_hit:
            self.active_handle = ("red",)
            return
        if cands:
            self._pending_candidates = cands
            self._mousedown_x = int(ex)
            self.active_handle = None
            return

        self._select_pause_at_band(ey, tf)

        if red_hit:
            self.active_handle = ("red",)
            return
        self.seek_requested.emit(tf)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        ex = event.position().x()
        if self._panning:
            if self.zoom_level <= 1.0:
                return
            dx = int(ex) - self._pan_x
            self._pan_x = int(ex)
            cw = max(1, self.width())
            move = (dx / cw) / self.zoom_level
            self.scroll_offset = max(0.0, min(self.scroll_offset - move, 1.0 - 1.0 / self.zoom_level))
            self.mark_dirty()
            self.update()
            self._schedule_viewport_thumbs()
            return
        if self.total_frames <= 0:
            return
        w = max(1, self.width())
        if self.active_handle and self.active_handle[0] == "red":
            tf = max(0, min(self._x2f(ex, w), self.total_frames - 1))
            if self.source_timeline is None:
                self.current_frame_idx = tf
            self.seek_requested.emit(tf)
            self.update()
            return
        if self._pending_candidates and self.active_handle is None:
            dx = ex - self._mousedown_x
            if abs(dx) < 3.0:
                return
            self.active_handle = self._resolve_handle(dx)
            self._pending_candidates = []
        if not self.active_handle:
            return
        kind = self.active_handle[0]
        if kind in ("clip_in", "clip_out"):
            if not self._clip_drag_notified:
                self._clip_drag_notified = True
                self.clip_drag_started.emit()
            seg_id = int(self.active_handle[1])
            side = "in" if kind == "clip_in" else "out"
            tf = self._x2f(ex, w)
            seq_before = self._redraw_seq
            moved = self._move_clip_handle_local(seg_id, side, tf)
            self.clip_handle_moved.emit(seg_id, side, tf)
            if self._redraw_seq == seq_before and (moved or self._dirty):
                self.mark_dirty()
                self.update()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._panning and event.button() == self._pan_button:
            self._panning = False
            self._pan_button = None
            event.accept()
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return
        was_pending = bool(self._pending_candidates) and self.active_handle is None
        had_interaction = self.active_handle is not None or was_pending
        self.active_handle = None
        self._clip_drag_notified = False
        self._pending_candidates = []
        self._mousedown_x = 0
        if was_pending and self.total_frames > 0:
            w = max(1, self.width())
            ex = event.position().x()
            ey = event.position().y()
            tf = max(0, min(self._x2f(ex, w), self.total_frames - 1))
            self._select_pause_at_band(ey, tf)
            self.seek_requested.emit(tf)
        if had_interaction:
            self.drag_ended.emit()

    def wheelEvent(self, event: QWheelEvent) -> None:
        ad = event.angleDelta()
        dy, dx = ad.y(), ad.x()
        base = ""
        if dy != 0:
            base = "Wheel:Up" if dy > 0 else "Wheel:Down"
        elif dx != 0:
            base = "Wheel:Left" if dx > 0 else "Wheel:Right"
        if not base:
            event.ignore()
            return
        mods = event.modifiers()
        tok = f"{qt_mods_prefix(mods)}{base}"
        matched = self._match_commands(tok, exclude_pan=True)
        if (
            mods == Qt.KeyboardModifier.NoModifier
            and base in ("Wheel:Up", "Wheel:Down")
            and self._wheel_mode != "none"
        ):
            if not any(c not in ui_commands.WHEEL_MODE_CMDS for c in matched):
                matched = ui_commands.resolve_wheel_commands(
                    self._wheel_mode, base, self._wheel_directions
                )
        if not matched:
            event.ignore()
            return
        w = max(1, self.width())
        tf = (
            max(0, min(self._x2f(event.position().x(), w), self.total_frames - 1))
            if self.total_frames > 0
            else None
        )
        self._trigger_matched_commands(matched, tf, anchor_x=event.position().x())
        event.accept()


class _WheelSegButton(QPushButton):
    """C1 三态滚轮分段按钮：中性浮起片 + 激活态 5px 语义色点，零像素抖动。"""

    def __init__(self, label: str, mode: str, parent: QWidget | None = None) -> None:
        super().__init__(label, parent)
        self._mode = mode
        self._dot_key = f"wheel_{mode}_fg"
        self.setProperty("wheelSegBtn", True)
        self.setProperty("wheelActive", "")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def _fixed_metrics_size(self) -> QSize:
        f = QFont(self.font())
        f.setWeight(QFont.Weight.Normal)
        fm = QFontMetrics(f)
        tw = fm.horizontalAdvance(self.text())
        return QSize(max(36, tw + 28), max(22, fm.height() + 4))

    def sizeHint(self) -> QSize:  # noqa: N802
        return self._fixed_metrics_size()

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return self._fixed_metrics_size()

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QStylePainter(self)
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        opt.text = ""
        painter.drawControl(QStyle.ControlElement.CE_PushButtonBevel, opt)

        active = self.property("wheelActive") == self._mode
        pal = current_palette()
        f = QFont(self.font())
        f.setWeight(QFont.Weight.Normal)
        painter.setFont(f)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        txt = self.text()
        fm = QFontMetrics(f)
        tw = fm.horizontalAdvance(txt)
        h = float(self.height())
        w = float(self.width())
        if active:
            dot_col = QColor(pal.get(self._dot_key, "#38BDF8"))
            total_w = 10.0 + float(tw)
            x0 = (w - total_w) * 0.5
            cy = h * 0.5
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(dot_col)
            painter.drawEllipse(QPointF(x0 + 2.5, cy), 2.5, 2.5)
            painter.setPen(QColor(pal.get("fg", "#FFFFFF")))
            painter.drawText(
                QRectF(x0 + 10.0, 0.0, float(tw) + 4.0, h),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                txt,
            )
        else:
            col_key = "fg" if self.underMouse() else "muted_fg"
            painter.setPen(QColor(pal.get(col_key, "#A4A4AE")))
            painter.drawText(QRectF(0.0, 0.0, w, h), Qt.AlignmentFlag.AlignCenter, txt)


class QtTimelineWidget(QFrame):
    """完整非线性时间轴圆角卡片容器：84px TimelineCanvas + Plan B 底部提示/帧读数/滚轮三态/缩放复位栏。"""

    seek_requested = Signal(int)
    pause_selected = Signal(object)
    clip_drag_started = Signal()
    clip_handle_moved = Signal(int, str, int)
    drag_ended = Signal()
    drag_cancelled = Signal()
    zoom_changed = Signal(float)
    shortcut_triggered = Signal(str, object)
    wheel_mode_selected = Signal(str)
    zoom_reset_requested = Signal()
    thumbnail_viewport_requested = Signal(object, bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setProperty("tlcard", True)
        self._pal: dict[str, str] = dict(DARK_PALETTE)
        self._wheel_mode: str = "zoom"
        self._available_wheel_modes: list[str] = ["step", "pause", "zoom"]
        self._wheel_directions: dict[str, str] = dict(ui_commands.DEFAULT_WHEEL_DIRECTIONS)
        self._wheel_btn_shortcuts: dict[str, list[str]] = {"step": [], "pause": [], "zoom": []}
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.canvas = TimelineCanvas(self)
        root.addWidget(self.canvas)

        self._hint_bar = QWidget(self)
        self._hint_bar.setProperty("tlHintBar", True)
        bar_layout = QHBoxLayout(self._hint_bar)
        bar_layout.setContentsMargins(8, 3, 6, 3)
        bar_layout.setSpacing(6)

        hint = ui_commands.format_timeline_hint(None, None, None, wheel_mode="zoom")
        self.lbl_hint = QLabel(hint, self._hint_bar)
        self.lbl_hint.setProperty("dim", True)
        self.lbl_hint.setProperty("tlHint", True)
        self.lbl_hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.lbl_hint.setMinimumWidth(0)
        make_selectable(self.lbl_hint)
        bar_layout.addWidget(self.lbl_hint, 1)

        mono_font = QFont()
        mono_font.setFamilies(["Cascadia Mono", "Consolas", "Microsoft YaHei UI", "monospace"])
        mono_font.setPointSize(9)

        self.lbl_frame_sec = QLabel("0帧（0.000秒）", self._hint_bar)
        self.lbl_frame_sec.setFont(mono_font)
        self.lbl_frame_sec.setProperty("wheelAnchor", "step")
        self.lbl_frame_sec.setProperty("wheelHighlight", "")
        self.lbl_frame_sec.setAlignment(Qt.AlignmentFlag.AlignCenter)
        make_selectable(self.lbl_frame_sec)
        self._frame_readout_max_len: int = len(self.lbl_frame_sec.text())
        self._sync_anchor_width(self.lbl_frame_sec, 16)
        bar_layout.addWidget(self.lbl_frame_sec, 0)

        self.wheel_seg_wrap = QFrame(self._hint_bar)
        self.wheel_seg_wrap.setProperty("wheelSegWrap", True)
        seg_lay = QHBoxLayout(self.wheel_seg_wrap)
        seg_lay.setContentsMargins(2, 2, 2, 2)
        seg_lay.setSpacing(2)

        self.btn_wheel_step = self._make_wheel_seg_btn("过帧", "step")
        self.btn_wheel_pause = self._make_wheel_seg_btn("过暂停", "pause")
        self.btn_wheel_zoom = self._make_wheel_seg_btn("缩放", "zoom")
        seg_lay.addWidget(self.btn_wheel_step)
        seg_lay.addWidget(self.btn_wheel_pause)
        seg_lay.addWidget(self.btn_wheel_zoom)
        bar_layout.addWidget(self.wheel_seg_wrap, 0)

        self.btn_zoom_reset = QPushButton("1.0×", self._hint_bar)
        self.btn_zoom_reset.setFlat(True)
        self.btn_zoom_reset.setFont(mono_font)
        self.btn_zoom_reset.setProperty("wheelAnchor", "zoom")
        self.btn_zoom_reset.setProperty("wheelHighlight", "")
        self.btn_zoom_reset.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_zoom_reset.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_zoom_reset.setToolTip("点击复位时间轴缩放到 1.0×")
        self._sync_anchor_width(self.btn_zoom_reset, 18)
        self.btn_zoom_reset.clicked.connect(self._on_zoom_reset_clicked)
        bar_layout.addWidget(self.btn_zoom_reset, 0)

        self.bot_align_spacer = QWidget(self._hint_bar)
        self.bot_align_spacer.setFixedWidth(0)
        self.bot_align_spacer.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        bar_layout.addWidget(self.bot_align_spacer, 0)

        root.addWidget(self._hint_bar)
        self._refresh_wheel_tooltips()
        self.set_wheel_mode("zoom")

        self.canvas.seek_requested.connect(self.seek_requested)
        self.canvas.pause_selected.connect(self.pause_selected)
        self.canvas.thumbnail_viewport_requested.connect(self.thumbnail_viewport_requested)
        self.canvas.clip_drag_started.connect(self.clip_drag_started)
        self.canvas.clip_handle_moved.connect(self.clip_handle_moved)
        self.canvas.drag_ended.connect(self.drag_ended)
        self.canvas.drag_cancelled.connect(self.drag_cancelled)
        self.canvas.zoom_changed.connect(self._on_canvas_zoom_changed)
        self.canvas.shortcut_triggered.connect(self.shortcut_triggered)

    @staticmethod
    def _anchor_text_width(widget: QWidget, txt: str, pad_px: int) -> int:
        f = QFont(widget.font())
        f.setWeight(QFont.Weight.Normal)
        return QFontMetrics(f).horizontalAdvance(txt) + pad_px

    @classmethod
    def _sync_anchor_width(cls, widget: QWidget, pad_px: int) -> None:
        txt = widget.text() if hasattr(widget, "text") else ""
        widget.setMinimumWidth(cls._anchor_text_width(widget, txt, pad_px))

    def _make_wheel_seg_btn(self, label: str, mode: str) -> _WheelSegButton:
        btn = _WheelSegButton(label, mode, self.wheel_seg_wrap)
        btn.clicked.connect(lambda _=False, m=mode: self._on_wheel_seg_clicked(m))
        return btn

    def _on_wheel_seg_clicked(self, mode: str) -> None:
        self.set_wheel_mode(mode)
        self.wheel_mode_selected.emit(mode)

    def _on_zoom_reset_clicked(self) -> None:
        self.zoom_reset()
        self.zoom_reset_requested.emit()

    @property
    def btn_wheel_mode(self) -> QPushButton:
        """兼容旧版单一滚轮模式按钮引用的属性别名。"""
        mapping = {
            "step": self.btn_wheel_step,
            "pause": self.btn_wheel_pause,
            "zoom": self.btn_wheel_zoom,
        }
        return mapping.get(self._wheel_mode, self.btn_wheel_zoom)

    @property
    def lbl_zoom(self) -> QPushButton:
        """兼容旧版缩放标签引用的属性别名。"""
        return self.btn_zoom_reset

    def wheel_pause_button(self) -> QPushButton:
        """返回底部「过暂停」分段按钮，供 MainWindow 几何中心对齐使用。"""
        return self.btn_wheel_pause

    def set_frame_readout(self, frame: int, fps: float) -> None:
        """更新底部右侧帧号与秒数实时读数。"""
        f_idx = max(0, int(frame))
        safe_fps = _safe_fps(fps)
        sec: float | None = None
        clock = self.canvas.source_timeline
        if clock is not None:
            pts = getattr(clock, "pts", None)
            tb_info = _resolve_time_base_ratio(getattr(clock, "time_base", None))
            if pts is not None and tb_info is not None and len(pts) > 0:
                sec = _rel_pts_seconds(pts, min(f_idx, len(pts) - 1), tb_info=tb_info)
        if sec is None and self.canvas.source_timeline is None:
            parsed_pts = _resolve_preview_pts(self.canvas.preview_pts_index)
            if parsed_pts is not None:
                pts, tb_ms = parsed_pts
                sec = _rel_pts_seconds(pts, min(f_idx, len(pts) - 1), tb_ms=tb_ms)
        if sec is None:
            sec = f_idx / safe_fps
        txt = f"{f_idx}帧（{sec:.3f}秒）"
        self.lbl_frame_sec.setText(txt)
        if len(txt) <= 40 and len(txt) > self._frame_readout_max_len:
            self._frame_readout_max_len = len(txt)
            need_w = self._anchor_text_width(self.lbl_frame_sec, txt, 16)
            if need_w > self.lbl_frame_sec.minimumWidth():
                self.lbl_frame_sec.setMinimumWidth(need_w)

    def set_preview_pts_index(self, pts_idx: Any) -> None:
        """设置常规预览阶段的只读 PreviewPtsIndex（独立于 source_timeline）。"""
        eff = None if self.canvas.source_timeline is not None else pts_idx
        if self.canvas.preview_pts_index is eff:
            return
        self.canvas.preview_pts_index = eff
        parsed_pts = _resolve_preview_pts(eff)
        if parsed_pts is not None:
            pts, tb_ms = parsed_pts
            max_f = max(0, self.canvas.total_frames - 1, len(pts) - 1)
            max_sec = _rel_pts_seconds(pts, len(pts) - 1, tb_ms=tb_ms)
            if max_sec is None:
                max_sec = max_f / _safe_fps(self.canvas.fps)
            max_txt = f"{max_f}帧（{max_sec:.3f}秒）"
            if len(max_txt) <= 40:
                if len(max_txt) > self._frame_readout_max_len:
                    self._frame_readout_max_len = len(max_txt)
                need_w = self._anchor_text_width(self.lbl_frame_sec, max_txt, 16)
                if need_w > self.lbl_frame_sec.minimumWidth():
                    self.lbl_frame_sec.setMinimumWidth(need_w)
        self.set_frame_readout(self.canvas.current_frame_idx, self.canvas.fps)
        self.canvas.redraw()

    def set_available_wheel_modes(self, modes: Iterable[str]) -> None:
        """按有序有效模式集合动态显隐 3 个滚轮分段按钮（3→2→1→0，0 时隐藏容器）。"""
        wanted = set(modes)
        avail = [m for m in ui_commands.WHEEL_MODE_ORDER if m in wanted]
        self._available_wheel_modes = avail
        self.btn_wheel_step.setVisible("step" in avail)
        self.btn_wheel_pause.setVisible("pause" in avail)
        self.btn_wheel_zoom.setVisible("zoom" in avail)
        self.wheel_seg_wrap.setVisible(len(avail) > 0)

    def set_wheel_directions(self, directions: dict[str, Any] | None) -> None:
        self._wheel_directions = ui_commands.resolve_wheel_directions(directions)
        self.canvas.set_wheel_directions(self._wheel_directions)
        self._refresh_wheel_tooltips()

    def _refresh_wheel_tooltips(self) -> None:
        for btn in (self.btn_wheel_step, self.btn_wheel_pause, self.btn_wheel_zoom):
            btn.setToolTip("")

    def set_wheel_mode(self, mode: str | None) -> None:
        if mode is None or mode == "none":
            norm = "none"
        elif mode in ("step", "pause", "zoom"):
            norm = mode
        else:
            norm = "zoom"
        self._wheel_mode = norm
        self.canvas.set_wheel_mode(norm)
        for m, btn in (
            ("step", self.btn_wheel_step),
            ("pause", self.btn_wheel_pause),
            ("zoom", self.btn_wheel_zoom),
        ):
            btn.setProperty("wheelActive", m if norm == m else "")
            repolish(btn)
        self.lbl_frame_sec.setProperty("wheelHighlight", "step" if norm == "step" else "")
        repolish(self.lbl_frame_sec)
        self.btn_zoom_reset.setProperty("wheelHighlight", "zoom" if norm == "zoom" else "")
        repolish(self.btn_zoom_reset)

    def set_shortcut_bindings(
        self,
        bindings: dict[str, Any] | None,
        visible_ids: list[str] | None = None,
        pause_cycle_modes: list[str] | None = None,
        wheel_mode: str | None = None,
        wheel_directions: dict[str, Any] | None = None,
    ) -> None:
        self.canvas.set_shortcut_bindings(bindings, visible_ids)
        if wheel_directions is not None:
            self._wheel_directions = ui_commands.resolve_wheel_directions(wheel_directions)
            self.canvas.set_wheel_directions(self._wheel_directions)
        resolved = ui_commands.resolve_keybindings(bindings)
        vis = set(ui_commands.resolve_visible_ids(visible_ids))
        avail = ui_commands.active_wheel_modes(bindings, visible_ids)
        self.set_available_wheel_modes(avail)
        self._wheel_btn_shortcuts = {
            "step": resolved.get("wheel_step", []) if "wheel_step" in vis else [],
            "pause": resolved.get("wheel_pause", []) if "wheel_pause" in vis else [],
            "zoom": resolved.get("wheel_zoom", []) if "wheel_zoom" in vis else [],
        }
        self._refresh_wheel_tooltips()

        if wheel_mode is None:
            if self._wheel_mode == "none" and avail:
                cand = "zoom" if "zoom" in avail else avail[0]
            else:
                cand = self._wheel_mode
        elif wheel_mode in ("step", "pause", "zoom", "none"):
            cand = wheel_mode
        else:
            cand = "zoom"
        if not avail:
            eff_mode = "none"
        elif cand != "none" and cand not in avail:
            eff_mode = "zoom" if "zoom" in avail else avail[0]
        else:
            eff_mode = cand
        self.set_wheel_mode(eff_mode)
        self.lbl_hint.setText(
            ui_commands.format_timeline_hint(
                bindings, visible_ids, pause_cycle_modes, wheel_mode=eff_mode
            )
        )

    @property
    def zoom_level(self) -> float:
        return self.canvas.zoom_level

    @property
    def scroll_offset(self) -> float:
        return self.canvas.scroll_offset

    @property
    def zoom_anchor(self) -> str:
        return self.canvas._zoom_anchor

    def set_zoom_anchor(self, anchor: str | None) -> None:
        self.canvas.set_zoom_anchor(anchor)

    def _on_canvas_zoom_changed(self, zoom: float) -> None:
        self.btn_zoom_reset.setText(f"{zoom:.1f}×")
        self._sync_anchor_width(self.btn_zoom_reset, 18)
        self.zoom_changed.emit(zoom)

    def set_video_meta(self, total_frames: int, fps: float, source_timeline: Any = None) -> None:
        self.canvas.total_frames = max(0, int(total_frames))
        self.canvas.fps = _safe_fps(fps)
        self.canvas.source_timeline = source_timeline
        self.canvas.preview_pts_index = None
        self.canvas.zoom_level = 1.0
        self.canvas.scroll_offset = 0.0
        if self.canvas._thumb_user_interacted:
            self.canvas._schedule_viewport_thumbs()
        else:
            self.canvas._thumb_req_timer.stop()
        self.canvas.current_frame_idx = 0
        self.canvas.selected_pause_id = None
        self.canvas._panning = False
        self.canvas._pan_button = None
        self.canvas.active_handle = None
        self.canvas._pending_candidates = []
        self.canvas._clip_drag_notified = False
        self.btn_zoom_reset.setText("1.0×")
        self._sync_anchor_width(self.btn_zoom_reset, 18)
        max_f = max(0, int(total_frames) - 1)
        cfr_max_sec = max_f / self.canvas.fps if self.canvas.fps > 0 else 0.0
        sv: float | None = None
        raw_span = getattr(source_timeline, "span", None) if source_timeline is not None else None
        if raw_span is not None and not isinstance(raw_span, bool):
            try:
                sv = float(raw_span)
            except (OverflowError, TypeError, ValueError):
                sv = None
        if (
            sv is not None
            and math.isfinite(sv)
            and 0.0 <= sv <= 1e9
            and len(f"{max_f}帧（{sv:.3f}秒）") <= 40
        ):
            max_sec = sv
        else:
            max_sec = cfr_max_sec
        max_txt = f"{max_f}帧（{max(0.0, max_sec):.3f}秒）"
        self._frame_readout_max_len = len(max_txt)
        self.lbl_frame_sec.setMinimumWidth(
            self._anchor_text_width(self.lbl_frame_sec, max_txt, 16)
        )
        self.set_frame_readout(0, self.canvas.fps)
        self.canvas.redraw()

    def set_segments(
        self,
        pauses: list[dict[str, Any]],
        speeds: list[dict[str, Any]],
        clips: list[dict[str, Any]],
    ) -> None:
        self.canvas.pause_segments = [dict(s) for s in pauses]
        self.canvas.speed_segments = [dict(s) for s in speeds]
        self.canvas.clip_segments = [dict(s) for s in clips]
        if not self.canvas._is_unanalyzed():
            self.canvas._thumb_req_timer.stop()
        self.canvas.redraw()

    def set_video_label(self, label: str) -> None:
        self.canvas.set_video_label(label)

    def set_thumbnail(self, slot_idx: int, image: QImage | None) -> None:
        self.canvas.set_thumbnail(slot_idx, image)

    def set_thumbnail_at(self, ts_ms: int, image: QImage | None, *, pinned: bool = False) -> None:
        self.canvas.set_thumbnail_at(ts_ms, image, pinned=pinned)

    def clear_thumbnails(self) -> None:
        self.canvas.clear_thumbnails()

    def set_current_frame(self, frame_idx: int) -> None:
        if self.canvas.total_frames > 0:
            clamped = max(0, min(int(frame_idx), self.canvas.total_frames - 1))
        else:
            clamped = 0
        self.canvas.current_frame_idx = clamped
        self.set_frame_readout(clamped, self.canvas.fps)
        self.canvas.update()

    def set_selected_pause(self, seg_id: int | None) -> None:
        self.canvas.selected_pause_id = seg_id
        self.canvas.redraw()

    def ensure_pointer_visible(self) -> None:
        self.canvas.ensure_pointer_visible()

    def zoom_in(self) -> None:
        self.canvas._set_zoom(self.canvas.zoom_level * _ZOOM_STEP)

    def zoom_out(self) -> None:
        self.canvas._set_zoom(self.canvas.zoom_level / _ZOOM_STEP)

    def zoom_reset(self) -> None:
        self.canvas._set_zoom(1.0)

    def mark_dirty(self) -> None:
        self.canvas.mark_dirty()

    def redraw(self) -> None:
        self.canvas.redraw()
        self.btn_zoom_reset.setText(f"{self.canvas.zoom_level:.1f}×")
        self._sync_anchor_width(self.btn_zoom_reset, 18)

    def paintEvent(self, event) -> None:  # noqa: N802
        w = float(self.width())
        h = float(self.height())
        if w > 2.0 and h > 2.0:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            t_dpr = float(painter.deviceTransform().m11())
            dpr = max(
                1.0,
                t_dpr if math.isfinite(t_dpr) and t_dpr > 0.0 else float(self.devicePixelRatioF()),
            )
            outer_r = float(STYLE_METRICS["radius_lg"])
            bw = float(STYLE_METRICS["border_width"])
            pen_w = snap_pen_width(bw, dpr)
            fill_in = pen_w
            r_in = max(1.0, outer_r - fill_in)
            w_edge = int(math.floor(w * dpr + 0.5)) / dpr
            h_edge = int(math.floor(h * dpr + 0.5)) / dpr
            inner_w = max(1.0, w_edge - 2.0 * fill_in)
            inner_h = max(1.0, h_edge - 2.0 * fill_in)

            painter.save()
            path = QPainterPath()
            path.addRoundedRect(QRectF(fill_in, fill_in, inner_w, inner_h), r_in, r_in)
            painter.setClipPath(path)
            split_y = min(h_edge - fill_in, bw + float(TL_HEIGHT))
            top_col = parse_css_color(self._pal.get("timeline_bg"), QColor("#15151A"))
            bot_col = parse_css_color(self._pal.get("tl_bar_bg"), QColor("#FAFAFC"))
            if h_edge - fill_in > split_y:
                painter.fillRect(QRectF(fill_in, fill_in, inner_w, inner_h), bot_col)
            painter.fillRect(QRectF(fill_in, fill_in, inner_w, max(0.0, split_y - fill_in)), top_col)
            painter.restore()

            half = pen_w * 0.5
            bx1 = snap_stroke_coord(half, pen_w, dpr)
            by1 = snap_stroke_coord(half, pen_w, dpr)
            bx2 = snap_stroke_coord(max(half + 1.0, w_edge - half), pen_w, dpr)
            by2 = snap_stroke_coord(max(half + 1.0, h_edge - half), pen_w, dpr)
            bd_col = parse_css_color(self._pal.get("card_border"), QColor("#E2E2E8"))
            painter.setPen(QPen(bd_col, pen_w))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            r_bd = max(1.0, outer_r - half)
            painter.drawRoundedRect(
                QRectF(bx1, by1, max(1.0, bx2 - bx1), max(1.0, by2 - by1)),
                r_bd,
                r_bd,
            )
            painter.end()
        super().paintEvent(event)

    def apply_palette(self, pal: dict[str, str]) -> None:
        self._pal = dict(pal)
        self.canvas.apply_palette(pal)
        self.update()
        for w in (
            self._hint_bar,
            self.lbl_hint,
            self.lbl_frame_sec,
            self.wheel_seg_wrap,
            self.btn_wheel_step,
            self.btn_wheel_pause,
            self.btn_wheel_zoom,
            self.btn_zoom_reset,
            self,
        ):
            repolish(w)





