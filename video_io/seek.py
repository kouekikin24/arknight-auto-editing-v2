"""带时间戳校验的精准 seek、首帧偏移校准与顺抓验证。"""

from __future__ import annotations

from math import isfinite
import os

import cv2

import app_core

from .common import PreviewPtsIndex, _hit_matches_frame, _resolve_hook
from .pts_index import _probe_fresh_frame0_ms

def _forward_grab_verified(
    cap,
    cur_u: int,
    target: int,
    pts_index: PreviewPtsIndex,
    max_forward_grab: int,
    cancel_check,
) -> tuple[str, int | None, int | None]:
    steps = target - cur_u
    if steps < 0:
        return "mismatch", None, None
    if steps > max_forward_grab:
        return "too_far", None, None
    for i in range(steps):
        if (i & 7) == 0 and cancel_check is not None and cancel_check():
            return "cancel", None, None
        if not cap.grab():
            return "eof", None, None
    if steps > 0:
        end_ms = cap.get(cv2.CAP_PROP_POS_MSEC)
        if not _hit_matches_frame(pts_index.lookup_ms(end_ms), target):
            return "mismatch", None, None
    return "ok", target + 1, target


def _probe_dup_until_unique(
    cap,
    target: int,
    pts_index: PreviewPtsIndex,
    max_probe: int,
    cancel_check,
) -> tuple[str, int | None]:
    for step in range(max_probe):
        if (step & 7) == 0 and cancel_check is not None and cancel_check():
            return "cancel", None
        if not cap.grab():
            return "backoff", None
        p_ms = cap.get(cv2.CAP_PROP_POS_MSEC)
        if not isfinite(p_ms):
            return "mismatch", None
        p_hit = pts_index.lookup_ms(p_ms)
        if p_hit is None:
            return "mismatch", None
        if isinstance(p_hit, int):
            return ("ok", p_hit) if p_hit <= target else ("backoff", None)
        if p_hit[0] > target:
            return "backoff", None
    return "backoff", None


def _calibrate_origin_offset(
    cap,
    pts_index: PreviewPtsIndex,
    cancel_check,
    *,
    video_path: str | None = None,
) -> tuple[str, PreviewPtsIndex | None]:
    if cancel_check is not None and cancel_check():
        return "cancel", None
    if video_path and os.path.isfile(video_path):
        m0 = _resolve_hook("_probe_fresh_frame0_ms", _probe_fresh_frame0_ms, _ORIG_PROBE_FRESH_FRAME0_MS, "video_io.pts_index")(video_path)
        if cancel_check is not None and cancel_check():
            return "cancel", None
        if m0 is None:
            return "fail", None
    else:
        if not cap.set(cv2.CAP_PROP_POS_FRAMES, 0):
            return "fail", None
        if cancel_check is not None and cancel_check():
            return "cancel", None
        if not cap.grab():
            return "fail", None
        m0 = cap.get(cv2.CAP_PROP_POS_MSEC)
        if not isfinite(m0):
            return "fail", None
    origin_off = m0 - pts_index.pts[0] * pts_index.time_base_ms
    if not isfinite(origin_off):
        return "fail", None
    return "ok", pts_index.with_origin_offset(origin_off)


def _verified_seek_cap(
    cap,
    target: int,
    total: int,
    pts_index: PreviewPtsIndex,
    *,
    video_path: str | None = None,
    cancel_check=None,
    max_probe: int = 16,
    max_forward_grab: int = 512,
    backoff_offsets: tuple[int, ...] = (8, 24, 64, 160),
    state_out: dict | None = None,
) -> tuple[bool, int | None, int | None]:
    """先验再退 PTS 校验 seek（6A 与 6B 共用），返回 (ok, cap_pos, grabbed_pos)。"""
    cur_idx = pts_index
    is_real_file = bool(video_path and os.path.isfile(video_path))
    disabled = False
    cancelled = False
    eof = False

    def _cancelled() -> bool:
        nonlocal cancelled
        if cancel_check is not None and cancel_check():
            cancelled = True
            return True
        return False

    def _fallback_native() -> tuple[bool, int | None, int | None]:
        if _cancelled():
            return False, None, None
        ok = bool(cap.set(cv2.CAP_PROP_POS_FRAMES, target))
        return (ok, target if ok else None, None)

    def _probe_pos(pos: int) -> tuple[str, int | tuple[int, int] | None, float]:
        if _cancelled():
            return "cancel", None, 0.0
        if not cap.set(cv2.CAP_PROP_POS_FRAMES, pos):
            return "set_fail", None, 0.0
        if _cancelled():
            return "cancel", None, 0.0
        if not cap.grab():
            return "grab_fail", None, 0.0
        ms = cap.get(cv2.CAP_PROP_POS_MSEC)
        if not isfinite(ms):
            return "bad_ms", None, ms
        return "ok", cur_idx.lookup_ms(ms), ms

    def _calibrate_inline_zero(ms: float) -> tuple[str, int | tuple[int, int] | None]:
        nonlocal cur_idx, disabled, cancelled
        if is_real_file:
            cal_st, cal_idx = _calibrate_origin_offset(
                cap, cur_idx, cancel_check, video_path=video_path
            )
            if cal_st == "cancel":
                cancelled = True
                return "cancel", None
            if cal_st != "ok" or cal_idx is None:
                disabled = True
                app_core.warn("预览 PTS 首帧偏移校准失败，降级原生 seek", "video_io")
                return "fallback", None
            cur_idx = cal_idx
            return "ok", cur_idx.lookup_ms(ms)
        origin_off = ms - cur_idx.pts[0] * cur_idx.time_base_ms
        if not isfinite(origin_off):
            disabled = True
            app_core.warn("预览 PTS 首帧偏移无效，降级原生 seek", "video_io")
            return "fallback", None
        cur_idx = cur_idx.with_origin_offset(origin_off)
        return "ok", cur_idx.lookup_ms(ms)

    def _calibrate_and_reprobe(pos: int) -> tuple[str, int | tuple[int, int] | None, float]:
        nonlocal cur_idx, disabled, cancelled
        cal_st, cal_idx = _calibrate_origin_offset(
            cap, cur_idx, cancel_check, video_path=video_path
        )
        if cal_st == "cancel":
            cancelled = True
            return "cancel", None, 0.0
        if cal_st != "ok" or cal_idx is None:
            disabled = True
            app_core.warn("预览 PTS 首帧偏移校准失败，降级原生 seek", "video_io")
            return "fallback", None, 0.0
        cur_idx = cal_idx
        st2, h2, ms2 = _probe_pos(pos)
        if st2 == "cancel":
            cancelled = True
        elif st2 == "bad_ms":
            disabled = True
            app_core.warn("预览 PTS seek 遇到无效 POS_MSEC，降级原生 seek", "video_io")
            return "fallback", None, 0.0
        return st2, h2, ms2

    try:
        n_pts = len(cur_idx.pts)
        if n_pts == 0 or target < 0 or target >= n_pts or (total > 0 and target >= total):
            return _fallback_native()

        if not cur_idx.calibrated and cur_idx.pts[0] != 0 and target > 0:
            cal_st, cal_idx = _calibrate_origin_offset(
                cap, cur_idx, cancel_check, video_path=video_path
            )
            if cal_st == "cancel":
                cancelled = True
                return False, None, None
            if cal_st != "ok" or cal_idx is None:
                disabled = True
                app_core.warn("预览 PTS 首帧偏移校准失败，降级原生 seek", "video_io")
                return _fallback_native()
            cur_idx = cal_idx

        st, hit, stamp_ms = _probe_pos(target)
        if st == "cancel":
            cancelled = True
            return False, None, None
        if st == "set_fail":
            return False, None, None
        if st == "grab_fail":
            if target == 0:
                return False, None, None
            hit = None
        elif st == "bad_ms":
            disabled = True
            app_core.warn("预览 PTS seek 遇到无效 POS_MSEC，降级原生 seek", "video_io")
            return _fallback_native()

        if st == "ok":
            need_cal = (not cur_idx.calibrated) and (
                target == 0
                or cur_idx.pts[0] != 0
                or not _hit_matches_frame(hit, target)
            )
            if need_cal:
                if target == 0:
                    cal0_st, hit = _calibrate_inline_zero(stamp_ms)
                    if cal0_st == "cancel":
                        return False, None, None
                    if cal0_st == "fallback":
                        return _fallback_native()
                else:
                    st, hit, _stamp2 = _calibrate_and_reprobe(target)
                    if st == "cancel":
                        return False, None, None
                    if st == "fallback":
                        return _fallback_native()
                    if st == "set_fail":
                        return False, None, None
                    if st == "grab_fail":
                        hit = None

        if st == "ok" and hit is None:
            disabled = True
            app_core.warn("预览 PTS 时间戳与索引失配，降级原生 seek", "video_io")
            return _fallback_native()

        def _try_land_from_hit(pos_used: int, h) -> tuple[str, int | None, int | None]:
            nonlocal disabled, cancelled, eof
            if pos_used == 0 and (h == 0 or (isinstance(h, tuple) and h[0] == 0)):
                anchor: int | None = 0
            elif isinstance(h, int):
                anchor = h if h <= target else None
            else:
                _lo, hi = h
                if hi >= target:
                    anchor = None
                else:
                    p_st, u_after = _probe_dup_until_unique(
                        cap, target, cur_idx, max_probe, cancel_check
                    )
                    if p_st == "cancel":
                        cancelled = True
                        return "cancel", None, None
                    if p_st == "mismatch":
                        disabled = True
                        app_core.warn("预览 PTS 重复区间探测失配，降级原生 seek", "video_io")
                        return "fallback", None, None
                    anchor = u_after if p_st == "ok" else None
            if anchor is None:
                return "ahead", None, None
            fg_st, cp, gp = _forward_grab_verified(
                cap, anchor, target, cur_idx, max_forward_grab, cancel_check
            )
            if fg_st == "ok":
                return "ok", cp, gp
            if fg_st == "too_far":
                app_core.warn(
                    f"预览 PTS 顺抓跨度超限 (anchor={anchor}, target={target})，本次降级原生 seek",
                    "video_io",
                )
                return "fallback", None, None
            if fg_st == "eof":
                eof = True
                app_core.warn(
                    f"预览 PTS 顺抓提前遇到 EOF (anchor={anchor}, target={target})，seek 失败",
                    "video_io",
                )
                return "eof", None, None
            if fg_st == "mismatch":
                disabled = True
                app_core.warn("预览 PTS 顺抓验证失配，降级原生 seek", "video_io")
                return "fallback", None, None
            cancelled = True
            return "cancel", None, None

        overshoot = 0
        if st == "ok":
            land_st, cp, gp = _try_land_from_hit(target, hit)
            if land_st == "ok":
                return True, cp, gp
            if land_st in ("cancel", "eof"):
                return False, None, None
            if land_st == "fallback" or target == 0:
                return _fallback_native()
            hi_val = hit if isinstance(hit, int) else hit[1]
            overshoot = max(0, hi_val - target)

        tried_pre: set[int] = set()
        for off in backoff_offsets:
            eff_off = off + overshoot if overshoot > 0 else off
            pre = max(0, target - eff_off)
            if pre in tried_pre:
                continue
            tried_pre.add(pre)
            b_st, b_hit, b_ms = _probe_pos(pre)
            if b_st == "cancel":
                cancelled = True
                return False, None, None
            if b_st in ("set_fail", "grab_fail"):
                continue
            if b_st == "bad_ms":
                disabled = True
                app_core.warn("预览 PTS 回退 seek 时间戳失配，降级原生 seek", "video_io")
                return _fallback_native()
            if not cur_idx.calibrated and (
                pre == 0 or cur_idx.pts[0] != 0 or not _hit_matches_frame(b_hit, pre)
            ):
                if pre == 0:
                    cal0_st, b_hit = _calibrate_inline_zero(b_ms)
                    if cal0_st == "cancel":
                        return False, None, None
                    if cal0_st == "fallback":
                        return _fallback_native()
                else:
                    b_st, b_hit, _b_ms2 = _calibrate_and_reprobe(pre)
                    if b_st == "cancel":
                        return False, None, None
                    if b_st == "fallback":
                        return _fallback_native()
                    if b_st in ("set_fail", "grab_fail"):
                        continue
            if b_hit is None:
                disabled = True
                app_core.warn("预览 PTS 回退 seek 时间戳失配，降级原生 seek", "video_io")
                return _fallback_native()

            land_st, cp, gp = _try_land_from_hit(pre, b_hit)
            if land_st == "ok":
                return True, cp, gp
            if land_st in ("cancel", "eof"):
                return False, None, None
            if land_st == "fallback":
                return _fallback_native()
            b_hi = b_hit if isinstance(b_hit, int) else b_hit[1]
            if b_hi > target:
                overshoot = max(overshoot, b_hi - pre)

        app_core.warn(f"预览 PTS 阶梯回退未找到目标帧 {target} 前置锚点，降级原生 seek", "video_io")
        return _fallback_native()
    finally:
        if state_out is not None:
            state_out["pts_index"] = None if disabled else cur_idx
            state_out["disabled"] = disabled
            state_out["cancelled"] = cancelled
            state_out["eof"] = eof


_ORIG_PROBE_FRESH_FRAME0_MS = _probe_fresh_frame0_ms
