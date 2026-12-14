"""video_io 公共常量、数据模型与纯辅助函数。"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from math import isfinite
import subprocess
import sys

import cv2
import numpy as np

from frame_types import FRAME_TYPE_0_2X, FRAME_TYPE_1X
from media_utils import VideoFileKey, video_file_key

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
_NO_TIMESTAMP = -(1 << 63)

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


def _first_skip_in_span(
    start_pos: int,
    target_pos: int,
    merged_segs: tuple,
    merged_starts: tuple,
) -> tuple[int, int | None]:
    """若 [start_pos, target_pos] 内遇到跳过区间 [ti, to)，返回 (to, ti)；否则返回 (target_pos, None)。"""
    if not merged_segs or target_pos < start_pos:
        return target_pos, None
    idx = bisect_left(merged_starts, start_pos)
    if idx > 0 and merged_segs[idx - 1][1] > start_pos:
        idx -= 1
    if idx < len(merged_segs):
        ti, to = merged_segs[idx]
        if ti <= target_pos and to > start_pos:
            return to, ti
    return target_pos, None


def _speed_step_with_end(
    cur: int,
    speed_segs: list | tuple,
    speedup_1x: bool,
    speedup_02: bool,
    factor_02: int,
) -> tuple[int, int | None]:
    """返回 (步长, 当前生效加速段闭区间终点 e)；未命中生效加速段时返回 (1, None)。"""
    for s, e, t in speed_segs:
        if s <= cur <= e:
            if t == FRAME_TYPE_1X and speedup_1x:
                return 2, e
            if t == FRAME_TYPE_0_2X and speedup_02 and factor_02 > 1:
                return max(2, factor_02), e
    return 1, None


def _speed_step(cur: int, speed_segs: list,
                speedup_1x: bool, speedup_02: bool, factor_02: int) -> int:
    return _speed_step_with_end(cur, speed_segs, speedup_1x, speedup_02, factor_02)[0]


def _align_speedup_pos(
    cur: int,
    speed_segs: list | tuple,
    merged_skip_segs: tuple,
    merged_skip_starts: tuple,
    speedup_1x: bool,
    speedup_02: bool,
    factor_02: int,
    *,
    skip_trim: bool = True,
) -> tuple[int, int, int | None]:
    """在生效加速段内把 cur 对齐到与 build_delete_set 一致的下一个保留帧。

    返回 (aligned_pos, s_step, run_end)。未命中生效加速段时返回 (cur, 1, None)。
    """
    matched_t = None
    seg_s = seg_e = 0
    step = 1
    for s, e, t in speed_segs:
        if s <= cur <= e:
            if t == FRAME_TYPE_1X and speedup_1x:
                step, seg_s, seg_e, matched_t = 2, int(s), int(e), t
                break
            if t == FRAME_TYPE_0_2X and speedup_02 and factor_02 > 1:
                step, seg_s, seg_e, matched_t = max(2, int(factor_02)), int(s), int(e), t
                break
    if matched_t is None:
        return cur, 1, None

    # 合并相邻同类型加速段（与 analyzer._speedup_mask 按状态连续区间计数保持一致）
    same_type = [(int(s), int(e)) for s, e, t in speed_segs if t == matched_t and int(s) <= int(e)]
    run_start, run_end = seg_s, seg_e
    if len(same_type) > 1:
        same_type.sort()
        cur_s, cur_e = same_type[0]
        for si, ei in same_type[1:]:
            if si <= cur_e + 1:
                if ei > cur_e:
                    cur_e = ei
            else:
                if cur_s <= cur <= cur_e:
                    break
                cur_s, cur_e = si, ei
        run_start, run_end = cur_s, cur_e
    if skip_trim and merged_skip_segs:
        idx = bisect_right(merged_skip_starts, cur)
        if idx > 0 and merged_skip_segs[idx - 1][1] > run_start:
            run_start = int(merged_skip_segs[idx - 1][1])
        if idx < len(merged_skip_segs) and merged_skip_segs[idx][0] - 1 < run_end:
            run_end = int(merged_skip_segs[idx][0]) - 1
    if cur < run_start or cur > run_end:
        return cur, step, run_end
    rem = (cur - run_start) % step
    if rem == 0:
        return cur, step, run_end
    nxt = cur + (step - rem)
    return (nxt if nxt <= run_end else run_end + 1), step, run_end


def _normal_pts_frame_dur(
    pts_idx: PreviewPtsIndex | None,
    read_pos: int,
    end_pos: int,
    total: int,
    base_frame_dur: float,
    speed_mult: float,
    *,
    auto_step: int = 1,
    preview_step: int = 1,
    kept_positions: list[int] | None = None,
) -> float:
    """普通预览模式：已校准 PreviewPtsIndex 有效时按真实 PTS 跨度控速，异常或缺失时回退平均帧率。"""
    fallback = base_frame_dur * speed_mult
    if pts_idx is None or not getattr(pts_idx, "calibrated", False):
        return fallback
    pts = getattr(pts_idx, "pts", None)
    tb_ms = getattr(pts_idx, "time_base_ms", None)
    if not pts or tb_ms is None or isinstance(tb_ms, (bool, str, bytes)):
        return fallback
    try:
        tb_val = float(tb_ms)
    except (OverflowError, TypeError, ValueError):
        return fallback
    if not isfinite(tb_val) or tb_val <= 0.0:
        return fallback
    n_pts = len(pts)
    if total > 0 and abs(n_pts - total) > max(16, int(total * 0.01)):
        return fallback
    if not (0 <= read_pos < n_pts):
        return fallback
    eff_end = max(read_pos + 1, int(end_pos))
    eff_auto_step = max(1, int(auto_step))
    eff_preview_step = max(1, int(preview_step))

    def _tail_last_ms() -> float:
        last_ms = getattr(pts_idx, "last_duration_ms", None)
        if (
            last_ms is not None
            and not isinstance(last_ms, bool)
            and isfinite(float(last_ms))
            and 0.0 <= float(last_ms) <= 3_600_000.0
        ):
            return float(last_ms)
        return base_frame_dur * 1000.0

    try:
        if kept_positions is not None or eff_auto_step > 1:
            positions = (range(read_pos, min(eff_end, n_pts), eff_auto_step)
                         if kept_positions is None else [pos for pos in kept_positions if pos < n_pts])
            if not positions:
                return fallback
            retained_sec = 0.0
            for pos in positions:
                if pos + 1 < n_pts:
                    dt_ticks = pts[pos + 1] - pts[pos]
                    if dt_ticks < 0:
                        return fallback
                    retained_sec += float(dt_ticks) * tb_val / 1000.0
                else:
                    retained_sec += _tail_last_ms() / 1000.0
            raw_dur_sec = retained_sec / eff_preview_step
        elif eff_end < n_pts:
            delta_ticks = pts[eff_end] - pts[read_pos]
            span_frames = eff_end - read_pos
            raw_dur_sec = (float(delta_ticks) * tb_val / 1000.0) / float(span_frames)
        else:
            tail_ticks = pts[n_pts - 1] - pts[read_pos]
            if tail_ticks < 0:
                return fallback
            span_frames = max(1, n_pts - read_pos)
            raw_dur_sec = (float(tail_ticks) * tb_val + _tail_last_ms()) / 1000.0 / float(span_frames)
    except (OverflowError, TypeError, ValueError):
        return fallback
    if not isfinite(raw_dur_sec) or raw_dur_sec < 0.0 or raw_dur_sec > 3600.0:
        return fallback
    return raw_dur_sec * speed_mult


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
