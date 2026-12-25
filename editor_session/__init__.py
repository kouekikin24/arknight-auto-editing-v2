# editor_session/__init__.py —— 界面无关的核心视频编辑会话引擎（兼容门面）

from __future__ import annotations

import time

from pause_rules import boundary_mode
from source_guard import protect_source
from video_io import VideoIOThread

from .models import (
    MANUAL_EDIT_SOURCES,
    MAX_UNDO_STEPS,
    VALID_EDIT_SOURCES,
    SessionCallbacks,
    _clock_status_pct,
    _default_params,
    _resolve_hook,
)
from .segments import (
    _export_source,
    _resolve_time_base_ratio,
    _speed_label,
    build_clip_segments,
    build_jitter_segments,
    build_valid_segments_for_export,
    compute_skip_segs,
    copy_edit_segments,
    copy_jitter_segments,
    count_manual_edits,
    count_manual_jitter_edits,
    eta_text,
    find_containing_clip_for_jitter,
    find_linked_clip_for_jitter,
    fmt_time,
    format_bitrate_note,
    format_export_report,
    format_segment_export_report,
    is_manual_jitter_edit,
    jitter_effective_state,
    link_jitter_segments_to_clips,
    move_clip_handle,
    sync_clip_for_jitter_mode,
    sync_jitters_for_clip,
    toggle_pause_segment_at,
    video_size,
)
from .session import EditorSession

__all__ = [
    "MAX_UNDO_STEPS",
    "MANUAL_EDIT_SOURCES",
    "VALID_EDIT_SOURCES",
    "SessionCallbacks",
    "EditorSession",
    "build_clip_segments",
    "build_jitter_segments",
    "compute_skip_segs",
    "copy_edit_segments",
    "copy_jitter_segments",
    "toggle_pause_segment_at",
    "move_clip_handle",
    "count_manual_edits",
    "count_manual_jitter_edits",
    "find_containing_clip_for_jitter",
    "find_linked_clip_for_jitter",
    "is_manual_jitter_edit",
    "jitter_effective_state",
    "link_jitter_segments_to_clips",
    "sync_clip_for_jitter_mode",
    "sync_jitters_for_clip",
    "build_valid_segments_for_export",
    "format_bitrate_note",
    "eta_text",
    "fmt_time",
    "video_size",
    "format_export_report",
    "format_segment_export_report",
]
