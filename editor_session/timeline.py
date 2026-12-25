# editor_session/timeline.py —— 预览时间文本、OSD 状态、保留时长与全局摘要计算

from __future__ import annotations

from typing import Any
import math
import os

import numpy as np

from media_utils import preview_end_seconds, relative_pts_seconds
from frame_types import FRAME_TYPE_0_2X, FRAME_TYPE_1X, FRAME_TYPE_2X

from .models import MANUAL_EDIT_SOURCES, _resolve_hook
from .segments import (
    _resolve_time_base_ratio,
    find_containing_clip_for_jitter,
    find_linked_clip_for_jitter,
    fmt_time,
    is_manual_jitter_edit,
    jitter_effective_state,
    video_size,
)


_ORIG__RESOLVE_TIME_BASE_RATIO = _resolve_time_base_ratio
_ORIG_FMT_TIME = fmt_time
_ORIG_VIDEO_SIZE = video_size


class _TimelineMixin:
    """时间轴时间换算、OSD 与摘要统计混入。"""

    def _valid_fps(self) -> float | None:
        fps = self.fps
        if isinstance(fps, bool) or not isinstance(fps, (int, float)):
            return None
        try:
            fps_f = float(fps)
        except (OverflowError, TypeError, ValueError):
            return None
        return fps_f if math.isfinite(fps_f) and fps_f > 0.0 else None

    def _pts_time_seconds(self, frame_idx: int) -> float | None:
        """仅计算 _source_timeline 或 preview_pts_index() 的相对 PTS 秒数（不走 CFR 回退）。"""
        tl = self._source_timeline
        if tl is not None:
            pts = getattr(tl, "pts", None)
            tb_info = _resolve_hook("_resolve_time_base_ratio", _resolve_time_base_ratio, _ORIG__RESOLVE_TIME_BASE_RATIO, "editor_session.segments")(getattr(tl, "time_base", None))
            if pts is not None and tb_info is not None and len(pts) > 0:
                try:
                    idx = max(0, min(int(frame_idx), len(pts) - 1))
                except (OverflowError, TypeError, ValueError):
                    return None
                return relative_pts_seconds(pts, idx, tb_info=tb_info)
            return None
        return self._preview_pts_seconds(self.preview_pts_index(), frame_idx)

    @staticmethod
    def _preview_pts_seconds(pts_idx: Any, frame_idx: int) -> float | None:
        if pts_idx is not None:
            pts = getattr(pts_idx, "pts", None)
            tb_ms = getattr(pts_idx, "time_base_ms", None)
            if (
                pts is not None
                and len(pts) > 0
                and not isinstance(tb_ms, bool)
                and isinstance(tb_ms, (int, float))
            ):
                try:
                    tb_val = float(tb_ms)
                    if not math.isfinite(tb_val) or tb_val <= 0.0:
                        return None
                    idx = max(0, min(int(frame_idx), len(pts) - 1))
                except (OverflowError, TypeError, ValueError):
                    return None
                return relative_pts_seconds(pts, idx, tb_ms=tb_val)
        return None

    def _preview_total_duration_seconds(self, pts_idx: Any = None) -> float | None:
        """用同一份预览索引计算总时长，优先使用末帧真实停留时长。"""
        if pts_idx is None:
            pts_idx = self.preview_pts_index()
        if pts_idx is None:
            return None
        pts = getattr(pts_idx, "pts", None)
        if not pts:
            return None
        last_s = self._preview_pts_seconds(pts_idx, len(pts) - 1)
        if last_s is None:
            return None
        return preview_end_seconds(pts_idx, last_s, self._valid_fps())

    def time_text(self) -> str:
        cur = self.preview_cursor()
        fps = self._valid_fps()
        cfr_cur_s = cur / fps if fps is not None else 0.0
        cfr_tot_s = self.total_frames / fps if fps is not None else 0.0
        if self._source_timeline is not None:
            clock = self._source_timeline
            pts = getattr(clock, "pts", None)
            span_raw = getattr(clock, "span", None)
            span_s: float | None = None
            if span_raw is not None and not isinstance(span_raw, bool):
                try:
                    sv = float(span_raw)
                except (OverflowError, TypeError, ValueError):
                    sv = float("nan")
                if math.isfinite(sv) and 0.0 <= sv <= 1e9:
                    span_s = sv
            if pts is not None and len(pts) > 0 and span_s is not None:
                first_s = self._pts_time_seconds(0)
                last_s = self._pts_time_seconds(len(pts) - 1)
                if first_s is not None and last_s is not None:
                    if 0 <= cur < len(pts):
                        cur_s = self._pts_time_seconds(cur)
                        if cur_s is not None:
                            return f"{_resolve_hook('fmt_time', fmt_time, _ORIG_FMT_TIME, 'editor_session.segments')(cur_s)} / {_resolve_hook('fmt_time', fmt_time, _ORIG_FMT_TIME, 'editor_session.segments')(span_s)}"
                    else:
                        return f"--:-- / {_resolve_hook('fmt_time', fmt_time, _ORIG_FMT_TIME, 'editor_session.segments')(span_s)}"
            return f"{_resolve_hook('fmt_time', fmt_time, _ORIG_FMT_TIME, 'editor_session.segments')(cfr_cur_s)} / {_resolve_hook('fmt_time', fmt_time, _ORIG_FMT_TIME, 'editor_session.segments')(cfr_tot_s)}"
        tot_s = self._preview_total_duration_seconds()
        if tot_s is not None:
            cur_s = self._pts_time_seconds(cur)
            if cur_s is not None:
                return f"{_resolve_hook('fmt_time', fmt_time, _ORIG_FMT_TIME, 'editor_session.segments')(cur_s)} / {_resolve_hook('fmt_time', fmt_time, _ORIG_FMT_TIME, 'editor_session.segments')(tot_s)}"
        return f"{_resolve_hook('fmt_time', fmt_time, _ORIG_FMT_TIME, 'editor_session.segments')(cfr_cur_s)} / {_resolve_hook('fmt_time', fmt_time, _ORIG_FMT_TIME, 'editor_session.segments')(cfr_tot_s)}"

    def frame_time_seconds(self, frame_idx: int) -> float | None:
        """返回指定源帧号对应的播放秒数（优先 _source_timeline -> PreviewPtsIndex -> CFR avg_fps）。"""
        pts_sec = self._pts_time_seconds(frame_idx)
        if pts_sec is not None:
            return pts_sec
        if self.total_frames <= 0:
            return None
        fps = self._valid_fps()
        if fps is None:
            return None
        clamped_idx = min(max(0, int(frame_idx)), self.total_frames - 1)
        return clamped_idx / fps

    def frame_osd_state(self, frame_idx: int, params: dict[str, Any] | None = None) -> str:
        """返回指定帧的裁剪/加速语义状态标签。"""
        if self.states_array is None:
            return "未分析"
        n_states = len(self.states_array)
        upper = self.total_frames if self.total_frames > 0 else n_states
        if upper <= 0:
            return "未分析"
        tf = max(0, min(int(frame_idx), upper - 1))

        for seg in self.pause_segments:
            st, ed = int(seg["start"]), int(seg["end"])
            if st <= tf <= ed:
                mode = seg.get("mode", "auto")
                if mode == "all":
                    return "删暂停"
                if mode == "keep":
                    return "留暂停"
                mask = seg.get("local_del_mask")
                if mode == "auto" and mask is not None:
                    local_idx = tf - st
                    if 0 <= local_idx < len(mask):
                        return "删暂停" if int(mask[local_idx]) in (1, 2) else "留暂停"
                return "留暂停"

        for seg in self.clip_segments:
            st, ed = int(seg["start"]), int(seg["end"])
            if st <= tf <= ed:
                ki, ko = int(seg["keep_in"]), int(seg["keep_out"])
                if ki > ko or tf < ki or tf > ko:
                    for jseg in self.jitter_segments:
                        jst = int(jseg["start"])
                        jstop = int(jseg["stop"]) if "stop" in jseg else int(jseg["end"]) + 1
                        if jst <= tf < jstop:
                            return "删回正"
                    return "已删"
                break

        for seg in self.jitter_segments:
            if self.clip_segments and seg.get("clip_linked"):
                continue
            st = int(seg["start"])
            stop = int(seg["stop"]) if "stop" in seg else int(seg["end"]) + 1
            if st <= tf < stop and seg.get("mode", "keep") == "cut":
                return "删回正"

        if self._scope_ranges is not None:
            if not any(int(s) <= tf < int(e) for s, e in self._scope_ranges):
                return "范围外"

        p = self._get_params(params)
        if p.get("cut_02") and tf < n_states and self.states_array[tf] == FRAME_TYPE_0_2X:
            return "已删"
        speed_1x_on = bool(p.get("speedup_1x", True))
        speed_02_on = bool(p.get("speedup_02", True)) and int(p.get("speedup_02_factor", 10) or 1) > 1
        matched_speed_seg = False
        for seg in self.speed_segments:
            if int(seg["start"]) <= tf <= int(seg["end"]):
                matched_speed_seg = True
                stype = seg.get("type")
                if stype == FRAME_TYPE_1X:
                    return "加速 1x" if speed_1x_on else "保留"
                if stype == FRAME_TYPE_0_2X:
                    return "加速 0.2x" if speed_02_on else "保留"
                return "保留"

        if not matched_speed_seg and 0 <= tf < n_states:
            st_val = int(self.states_array[tf])
            if st_val == FRAME_TYPE_1X and speed_1x_on:
                return "加速 1x"
            if st_val == FRAME_TYPE_0_2X and speed_02_on:
                return "加速 0.2x"

        return "保留"

    def _kept_duration_seconds(self, to_del: np.ndarray, params: dict[str, Any]) -> float | None:
        import exporter

        ranges = exporter._kept_frame_ranges(to_del)
        if not ranges:
            return 0.0
        need_end = ranges[-1][1]
        clock = None
        if self._use_exact_source_export(params.get("ffmpeg_path"), output_path=params.get("output") or None):
            clock = self._get_cached_exact_clock(self._pts_cache_key(self.video_path), need_end)
        if clock is not None and len(clock.pts) > need_end:
            ticks = sum(clock.pts[end] - clock.pts[start] for start, end in ranges)
            return float(ticks / clock.timescale)

        timeline = self._source_timeline
        if timeline is not None:
            tb = _resolve_hook("_resolve_time_base_ratio", _resolve_time_base_ratio, _ORIG__RESOLVE_TIME_BASE_RATIO, "editor_session.segments")(getattr(timeline, "time_base", None))
            if tb is None:
                return None
            pts = timeline.pts
            tick_sec = tb[3]
            tail_sec = float(getattr(timeline, "last_duration", 0)) * tick_sec
        else:
            index = self.preview_pts_index()
            if index is None:
                return None
            pts = index.pts
            tick_sec = index.time_base_ms / 1000.0
            tail_sec = (getattr(index, "last_duration_ms", None) or 0.0) / 1000.0
        if need_end > len(pts) or not math.isfinite(tick_sec) or tick_sec <= 0.0:
            return None
        if need_end == len(pts):
            if not math.isfinite(tail_sec) or tail_sec <= 0.0:
                return None
            # A captured EOF clock has no pts[N] yet. Only borrow the last
            # packet's duration, retaining the exporter's normalized head PTS.
            if clock is not None and len(clock.pts) == need_end:
                pts = clock.pts
                tick_sec = 1.0 / clock.timescale
        else:
            tail_sec = 0.0
        last = len(pts) - 1
        ticks = sum(pts[min(end, last)] - pts[start] for start, end in ranges)
        duration = ticks * tick_sec + tail_sec
        return duration if math.isfinite(duration) and 0.0 <= duration <= 1e9 else None

    def compute_summary(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.video_path or self.total_frames <= 0:
            return {"loaded": False, "text": "未加载视频"}
        name = os.path.basename(self.video_path)
        if self.source_wh is None:
            self.source_wh = _resolve_hook("video_size", video_size, _ORIG_VIDEO_SIZE, "editor_session.segments")(self.video_path)
        w, h = self.source_wh or (0, 0)
        fps = self._valid_fps()
        fps_str = f"{fps:g}" if fps is not None else "0"
        dur_sec: float | None = None
        if self._source_timeline is not None:
            try:
                raw_span = getattr(self._source_timeline, "span", None)
                if raw_span is not None and not isinstance(raw_span, bool):
                    sv = float(raw_span)
                    if math.isfinite(sv) and 0.0 <= sv <= 1e9:
                        dur_sec = sv
            except (OverflowError, TypeError, ValueError):
                dur_sec = None
        else:
            dur_sec = self._preview_total_duration_seconds()
        if dur_sec is None:
            dur_sec = (self.total_frames / fps) if fps is not None else 0.0
        if not math.isfinite(dur_sec):
            dur_sec = 0.0
        dur_str = _resolve_hook("fmt_time", fmt_time, _ORIG_FMT_TIME, "editor_session.segments")(dur_sec)
        if self.states_array is None:
            return {
                "loaded": True,
                "analyzed": False,
                "name": name,
                "source_wh": (w, h),
                "fps": self.fps,
                "total_frames": self.total_frames,
                "text": f"{name} | {w}×{h} | {fps_str} fps | {dur_str} | 未分析（共 {self.total_frames:,} 帧）",
            }
        import analyzer

        p = self._get_params(params)
        try:
            del_kw: dict[str, Any] = {"cut_02": p.get("cut_02", False)}
            if any(s.get("mode", "keep") == "cut" for s in self.jitter_segments):
                del_kw["jitter_segments"] = self.jitter_segments
            to_del = analyzer.build_delete_set(
                self.total_frames,
                self.states_array,
                self.pause_segments,
                self.speed_segments,
                self.clip_segments,
                p.get("speedup_1x", True),
                p.get("speedup_02", True),
                p.get("speedup_02_factor", 10),
                **del_kw,
            )
            kept = int(np.count_nonzero(~to_del))
        except (ValueError, IndexError):
            kept = self.total_frames
            to_del = np.zeros(self.total_frames, dtype=bool)
        try:
            kept_sec = self._kept_duration_seconds(to_del, p)
        except (IndexError, OverflowError, TypeError, ValueError, ZeroDivisionError):
            kept_sec = None
        if kept_sec is None:
            kept_sec = (kept / fps) if fps is not None else 0.0
        if not math.isfinite(kept_sec):
            kept_sec = 0.0
        cut_pct = (1.0 - kept / self.total_frames) * 100.0 if self.total_frames > 0 else 0.0
        if self.battle_scope_path:
            mode_tag = "战斗范围模式"
        elif (self._last_stats or {}).get("auto_16x9"):
            mode_tag = "标准 16:9 因果模式(D-028)"
        elif self.non_16x9_fallback_reason:
            mode_tag = "旧字母判定模式（非 16:9 回退）"
        else:
            mode_tag = "旧字母判定模式"
        text = (
            f"{name} | {w}×{h} | {fps_str} fps | {dur_str} | "
            f"预计保留 {_resolve_hook('fmt_time', fmt_time, _ORIG_FMT_TIME, 'editor_session.segments')(kept_sec)} ({kept:,} 帧，删减 {cut_pct:.1f}%)"
        )
        if p.get("cut_02"):
            text += f" | 0.2× 全裁 {np.count_nonzero(self.states_array == FRAME_TYPE_0_2X)} 帧"
        jitter_cut_mask = np.zeros(self.total_frames, dtype=bool)
        for jseg in self.jitter_segments:
            js = max(0, int(jseg["start"]))
            je = min(self.total_frames, int(jseg.get("stop", int(jseg["end"]) + 1)))
            if je <= js:
                continue
            clip = None
            if self.clip_segments:
                if jseg.get("clip_linked"):
                    clip = find_linked_clip_for_jitter(jseg, self.clip_segments)
                elif jseg.get("mode", "keep") != "cut":
                    clip = find_containing_clip_for_jitter(jseg, self.clip_segments)
            if clip is not None:
                ki, ko = int(clip["keep_in"]), int(clip["keep_out"])
                if ki > ko:
                    jitter_cut_mask[js:je] = True
                else:
                    if ki > js:
                        jitter_cut_mask[js:min(je, ki)] = True
                    if ko + 1 < je:
                        jitter_cut_mask[max(js, ko + 1):je] = True
                continue
            if jseg.get("mode", "keep") == "cut":
                jitter_cut_mask[js:je] = True
        jitter_cut_frames = int(np.count_nonzero(jitter_cut_mask))
        if jitter_cut_frames > 0:
            text += f" | 回正裁剪 {jitter_cut_frames} 帧"
        return {
            "loaded": True,
            "analyzed": True,
            "name": name,
            "source_wh": (w, h),
            "fps": self.fps,
            "total_frames": self.total_frames,
            "kept_frames": kept,
            "kept_seconds": kept_sec,
            "cut_percent": cut_pct,
            "mode_tag": mode_tag,
            "non_16x9_fallback_reason": self.non_16x9_fallback_reason,
            "text": text,
        }

    def frame_status_text(self, params: dict[str, Any] | None = None) -> str:
        if self._preview_error_msg:
            return self._preview_error_msg
        cur = self.preview_cursor()
        ordered_j = self.ordered_jitters() if hasattr(self, "ordered_jitters") else list(self.jitter_segments)
        if ordered_j:
            for i, seg in enumerate(ordered_j, 1):
                st = int(seg["start"])
                stop = int(seg["stop"]) if "stop" in seg else int(seg["end"]) + 1
                if st <= cur < stop:
                    eff_mode, cut_cnt, tot_cnt = jitter_effective_state(seg, self.clip_segments)
                    if eff_mode == "partial":
                        clip = find_containing_clip_for_jitter(seg, self.clip_segments)
                        cur_kept = (
                            clip is not None
                            and int(clip["keep_in"]) <= cur <= int(clip["keep_out"])
                        )
                        cur_txt = "当前保留" if cur_kept else "当前裁剪"
                        mode_str = f"手柄微调（裁 {cut_cnt}/{tot_cnt} 帧，{cur_txt}）"
                    else:
                        mode_str = "裁剪" if eff_mode == "cut" else "保留"
                    manual_tag = " | 手动" if is_manual_jitter_edit(seg, self.clip_segments) else ""
                    note_tag = f" | {seg['note']}" if seg.get("note") else ""
                    return (
                        f"回正 | 第 {i}/{len(ordered_j)} 处 | "
                        f"{st}–{stop - 1} 共 {stop - st} 帧 | 模式: {mode_str}{manual_tag}{note_tag}"
                    )
        elif self.jitter_report:
            for i, mark in enumerate(self.jitter_report.markers, 1):
                if mark.start <= cur < mark.stop:
                    note_tag = " | 末尾未稳" if mark.review else ""
                    return (
                        f"回正 | 第 {i}/{len(self.jitter_report.markers)} 处 | "
                        f"{mark.start}–{mark.stop - 1} 共 {mark.frames} 帧 | 模式: 保留{note_tag}"
                    )
        for seg in self.pause_segments:
            if seg["start"] <= cur <= seg["end"]:
                mode_str = {"all": "裁剪", "keep": "保留", "auto": "按设置裁剪"}.get(
                    seg.get("mode", "auto"), ""
                )
                ord_idx = self.pause_index_of(seg["id"]) or 1
                bd_diff = seg.get("boundary_diff", 0.0)
                manual_tag = " | 手动" if seg.get("edit_source") in MANUAL_EDIT_SOURCES else ""
                return f"暂停 | 第 {ord_idx} 处 | 模式: {mode_str}{manual_tag} | 边界差异: {bd_diff:.1f}"
        p = self._get_params(params)
        for seg in self.speed_segments:
            if seg["start"] <= cur <= seg["end"]:
                t = seg["type"]
                name = {FRAME_TYPE_1X: "1×", FRAME_TYPE_2X: "2×", FRAME_TYPE_0_2X: "0.2×"}.get(t, "?")
                eff = 1
                if t == FRAME_TYPE_1X and p.get("speedup_1x"):
                    eff = 2
                if t == FRAME_TYPE_0_2X and p.get("cut_02"):
                    return "0.2× | 全部裁剪"
                if t == FRAME_TYPE_0_2X and p.get("speedup_02"):
                    eff = p.get("speedup_02_factor", 10)
                try:
                    pspeed = float((self.preview_speed or "1x").rstrip("x×"))
                except ValueError:
                    pspeed = 1.0
                total_eff = eff * pspeed
                return f"变速 {name}" + (f"（预览 {total_eff:g}×）" if total_eff != 1 else "")
        return "普通区域"
