"""video_io 公共常量、数据模型与纯辅助函数。"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from math import isfinite
import os
import stat
import subprocess
import sys

import cv2
import numpy as np

from frame_types import FRAME_TYPE_0_2X, FRAME_TYPE_1X

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
_NO_TIMESTAMP = -(1 << 63)

VideoFileKey = tuple[str, int, int, int, int]


def video_file_key(path: str) -> VideoFileKey | None:
    """绑定路径、文件身份及内容元数据，供时钟缓存和预览索引复用。"""
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or not st.st_ino:
        return None
    return (os.path.normcase(os.path.abspath(path)), st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)

# ---------- 命令类型常量（导出供外部使用）----------
CMD_SEEK        = 'seek'         # 精确 seek，播放时应用裁剪区跳过
CMD_SEEK_LATEST = 'seek_latest'  # 节流 seek：丢弃积压旧命令，允许停在裁剪区内
CMD_PLAY        = 'play'
CMD_STOP        = 'stop'
CMD_QUIT        = 'quit'
CMD_SOURCE_TIMELINE = 'source_timeline'
CMD_SET_TOTAL   = 'set_total'

_PREFETCH_IDLE = 0
_PREFETCH_WORKING = 1
_PREFETCH_READY = 2
_MISSING = object()


@dataclass(frozen=True, slots=True)
class PreviewPtsIndex:
    """全容器零解码包级 PTS 只读索引（按显示顺序排序）。"""

    time_base_ms: float
    pts: tuple[int, ...]
    origin_offset_ms: float = 0.0
    calibrated: bool = False
    last_duration_ms: float | None = None
    track_duration_sec: float | None = None
    tail_verified: bool = False

    def with_origin_offset(
        self,
        origin_offset_ms: float,
        *,
        tail_verified: bool | None = None,
    ) -> "PreviewPtsIndex":
        return PreviewPtsIndex(
            time_base_ms=self.time_base_ms,
            pts=self.pts,
            origin_offset_ms=float(origin_offset_ms),
            calibrated=True,
            last_duration_ms=self.last_duration_ms,
            track_duration_sec=self.track_duration_sec,
            tail_verified=self.tail_verified if tail_verified is None else bool(tail_verified),
        )

    def lookup_ms(
        self,
        stamp_ms: float,
        *,
        origin_offset_ms: float | None = None,
    ) -> int | tuple[int, int] | None:
        pts = self.pts
        if (
            not pts
            or not isfinite(stamp_ms)
            or not isfinite(self.time_base_ms)
            or self.time_base_ms <= 0.0
        ):
            return None
        offset = self.origin_offset_ms if origin_offset_ms is None else origin_offset_ms
        if not isfinite(offset):
            return None
        rel_ms = stamp_ms - offset
        est_tick = rel_ms / self.time_base_ms
        if not isfinite(est_tick):
            return None

        tol_ms = max(0.49 * self.time_base_ms, 0.5)
        pos = bisect_left(pts, est_tick)
        best_idx = -1
        best_err = float("inf")
        if pos > 0:
            err_prev = abs(rel_ms - pts[pos - 1] * self.time_base_ms)
            if err_prev < best_err:
                best_err = err_prev
                best_idx = pos - 1
        if pos < len(pts):
            err_curr = abs(rel_ms - pts[pos] * self.time_base_ms)
            if err_curr < best_err:
                best_err = err_curr
                best_idx = pos
        if best_idx < 0 or best_err > tol_ms:
            return None

        val = pts[best_idx]
        lo = bisect_left(pts, val)
        hi = bisect_right(pts, val) - 1
        if lo == hi:
            return lo
        return (lo, hi)


def _resize_to_rgb(frame: np.ndarray, canvas_wh: tuple) -> np.ndarray:
    """缩放到画布尺寸并转为 RGB（主线推帧与预读线程共用，保证逐像素一致）。"""
    cw, ch = canvas_wh
    fh, fw = frame.shape[:2]
    scale  = min(cw / fw, ch / fh)
    nw     = max(1, int(fw * scale))
    nh     = max(1, int(fh * scale))
    small  = cv2.resize(frame, (nw, nh), interpolation=cv2.INTER_LINEAR)
    return cv2.cvtColor(small, cv2.COLOR_BGR2RGB)


def _merge_skip_segs(pause_segs) -> tuple[tuple[tuple[int, int], ...], tuple[int, ...]]:
    """过滤 to > ti、排序并合并重叠/相邻区间（ti <= prev_to），返回不可变 (merged, starts)。"""
    if not pause_segs:
        return (), ()
    valid = sorted((ti, to) for ti, to in pause_segs if to > ti)
    if not valid:
        return (), ()
    merged: list[tuple[int, int]] = []
    cur_ti, cur_to = valid[0]
    for ti, to in valid[1:]:
        if ti <= cur_to:
            if to > cur_to:
                cur_to = to
        else:
            merged.append((cur_ti, cur_to))
            cur_ti, cur_to = ti, to
    merged.append((cur_ti, cur_to))
    merged_t = tuple(merged)
    starts_t = tuple(ti for ti, _ in merged_t)
    return merged_t, starts_t


def _jump_pause_merged(cur: int, merged_segs: tuple, merged_starts: tuple) -> int:
    """基于合并跳过区间的 O(log N) 跳段查询（与 VideoIOThread.jump_pause 100% 等价）。"""
    if not merged_segs:
        return cur
    idx = bisect_right(merged_starts, cur) - 1
    if idx >= 0:
        ti, to = merged_segs[idx]
        if ti <= cur < to:
            return to
    return cur


def _normalize_ffmpeg_arg(ffmpeg_path: str | None) -> str | None:
    if ffmpeg_path is None:
        return None
    s = str(ffmpeg_path).strip()
    if not s or s.lower() == "auto":
        return None
    return s


def _hit_matches_frame(hit: int | tuple[int, int] | None, frame_idx: int) -> bool:
    if hit is None:
        return False
    if isinstance(hit, tuple):
        return hit[0] <= frame_idx <= hit[1]
    return hit == frame_idx


def _speed_step(cur: int, speed_segs: list,
                speedup_1x: bool, speedup_02: bool, factor_02: int) -> int:
    for s, e, t in speed_segs:
        if s <= cur <= e:
            if t == FRAME_TYPE_1X and speedup_1x:
                return 2
            if t == FRAME_TYPE_0_2X and speedup_02:
                return max(2, factor_02)
    return 1


def _resolve_hook(name: str, local_obj, orig_obj, owner_mod: str | None = None):
    """优先尊重当前子模块打桩，其次定义子模块，再次包入口 video_io.<name> 打桩，否则走原实现。"""
    if local_obj is not orig_obj:
        return local_obj
    if owner_mod:
        owner = sys.modules.get(owner_mod)
        if owner is not None:
            owner_obj = getattr(owner, name, orig_obj)
            if owner_obj is not orig_obj:
                return owner_obj
    pkg = sys.modules.get("video_io")
    if pkg is not None:
        bound = getattr(pkg, name, orig_obj)
        if bound is not orig_obj:
            return bound
    return local_obj
