# editor_session/models.py —— 会话常量、回调协议、默认参数与跨模块 hook 解析

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable
import os
import re
import sys

import numpy as np

from video_io import PreviewPtsIndex


MAX_UNDO_STEPS = 50


MANUAL_EDIT_SOURCES = frozenset({"user_click", "user_drag"})


VALID_EDIT_SOURCES = frozenset({"auto", "user_click", "user_drag", "batch"})


_UNSET = object()


_CLOCK_STATUS_PCT_RE = re.compile(
    r"^校对原片精确时间戳…\s+\d+/\d+\s+帧\s*\((\d{1,3})%\)$"
)


def _clock_status_pct(text: str) -> float:
    m = _CLOCK_STATUS_PCT_RE.match(str(text).strip())
    if not m:
        return -1.0
    val = int(m.group(1))
    return float(val) if 0 <= val <= 100 else -1.0


class _ScopeAnalysisCancelled(Exception):
    pass


@dataclass
class SessionCallbacks:
    on_io_output: Callable[[], None] | None = None
    on_video_loaded: Callable[[dict[str, Any]], None] | None = None
    on_thumbnails_updated: Callable[[int, Any], None] | None = None
    on_waveform_updated: Callable[[Any], None] | None = None
    on_pts_index_ready: Callable[[PreviewPtsIndex | None], None] | None = None
    on_bitrate_probed: Callable[[float | None], None] | None = None
    on_play_state: Callable[[bool], None] | None = None
    on_audio_info: Callable[[bool | None], None] | None = None
    on_audio_auto_muted: Callable[[bool], None] | None = None
    on_frame: Callable[[int, np.ndarray], None] | None = None
    on_preview_error: Callable[[str], None] | None = None
    on_cursor_changed: Callable[[int], None] | None = None
    on_timeline_changed: Callable[[], None] | None = None
    on_undo_changed: Callable[[int, int], None] | None = None
    on_pause_selected: Callable[[int | None, str], None] | None = None
    on_pause_counts: Callable[[list[dict[str, Any]]], None] | None = None
    on_jitter_selected: Callable[[int | None, str], None] | None = None
    on_jitter_counts: Callable[[list[dict[str, Any]]], None] | None = None
    on_perf_updated: Callable[[dict[str, Any]], None] | None = None
    on_analysis_started: Callable[[], None] | None = None
    on_analysis_progress: Callable[[int], None] | None = None
    on_analysis_finished: Callable[[str, dict[str, Any]], None] | None = None
    on_analysis_failed: Callable[[str], None] | None = None
    on_analysis_cancelled: Callable[[], None] | None = None
    on_export_started: Callable[[], None] | None = None
    on_export_progress: Callable[[float, str], None] | None = None
    on_export_finished: Callable[[str, str, str, bool], None] | None = None
    on_export_cancelled: Callable[[str, str, str], None] | None = None
    on_segment_export_started: Callable[[], None] | None = None
    on_segment_export_progress: Callable[[float, str], None] | None = None
    on_segment_export_finished: Callable[[str, str, str, str], None] | None = None
    on_segment_export_cancelled: Callable[[str, str, str], None] | None = None
    on_warning: Callable[[str, str], None] | None = None
    on_error: Callable[[str, str], None] | None = None


def _default_params() -> dict[str, Any]:
    return {
        "batch": 128,
        "proc_res": (400, 225),
        "threads": max(1, min(64, os.cpu_count() or 4)),
        "speedup_1x": True,
        "speedup_02": True,
        "speedup_02_factor": 10,
        "cut_02": False,
        "mark_jitter": False,
        "key_repeat_speed": 30,
        "decode_backend": "auto",
        "match_backend": "auto",
        "skip_identical": True,
        "ffmpeg_path": None,
        "thresholds": {
            "pause": 0.70,
            "speed_1x": 0.70,
            "speed_2x": 0.70,
            "speed_0_2x": 0.70,
            "battle_triangle": 0.70,
            "battle_bars": 0.55,
        },
        "compare": {
            "still_time_thresh": 0.1,
            "motion_thresh": 2.0,
            "boundary_thresh": 4.0,
        },
        "output": "",
        "bitrate_mode": "quality",
        "bitrate_mbps": 12.0,
        "quality": 6,
        "export_use_gpu": False,
        "gpu_encoder": "",
        "export_preset": "",
        "export_workers": max(1, min(8, (os.cpu_count() or 2) // 2)),
        "keyframe_copy": True,
        "export_audio": True,
        "split_by_speed": False,
        "merge_pause_ops": True,
    }


def _resolve_hook(name: str, local_obj: Any, orig_obj: Any, owner_mod: str | None = None) -> Any:
    """优先子模块本地 patch，其次定义模块，再次 editor_session 门面 patch。"""
    if local_obj is not orig_obj:
        return local_obj
    if owner_mod:
        owner = sys.modules.get(owner_mod)
        if owner is not None:
            owner_obj = getattr(owner, name, orig_obj)
            if owner_obj is not orig_obj:
                return owner_obj
    pkg = sys.modules.get("editor_session")
    if pkg is not None:
        pkg_obj = getattr(pkg, name, orig_obj)
        if pkg_obj is not orig_obj:
            return pkg_obj
    return orig_obj
