"""exporter — 视频导出包（精确源帧时钟 + GOP 并行 + 阶梯式回退）。

内部按职责拆分为无环 DAG 子模块：
  - common.py          公共常量、异常、共享缓存、编码参数与带进度 FFmpeg 运行器
  - probe.py           传统路径媒体探测（音轨/时长/帧数）与关键帧索引
  - exact_clock.py     精确源帧时钟读取、片头 PTS 规范化与缓存辅助
  - exact_audio.py     精确时钟流式 PCM 音频裁剪与 AAC 混流
  - exact_keyframes.py 精确导出 MP4 moov 关键帧解析与 GOP 并行分块规划
  - legacy_export.py   无损直通、单遍/并行滤镜、音频混流与逐帧管道回退阶梯
  - exact_export.py    精确视频滤镜、并行/单遍精确导出与成片核验
  - dispatch.py        对外主入口 export_video 与 export_ranges
"""

from __future__ import annotations

import subprocess
import time

import cv2
import numpy as np

import app_core
import gpu_caps

from .common import (
    ExportCancelled,
    SourceCorruptError,
    _AUDIO_CACHE,
    _CACHE_LOCK,
    _FFmpegPipe,
    _KEYFRAME_CACHE,
    _KEYFRAME_LOCKS,
    _MAX_GOP_FRAMES,
    _MAX_RANGES_PER_CHUNK,
    _NO_WINDOW,
    _check_export_cancelled,
    _encode_args,
    _fill_report,
    _hwaccel_input_args,
    _is_source_corrupt_error_text,
    _kept_frame_ranges,
    _no_bframes_args,
    _normalize_bitrate_mode,
    _resolve_target_bitrate_kbps,
    _run_ffmpeg_progress,
    check_source_output,
)
from .probe import (
    _CopyStreamIndex,
    _anchor_for,
    _cfr_anchor_safe,
    _count_tolerance,
    _duration_ok,
    _ffprobe_path,
    _has_audio_stream,
    _index_partial,
    _mp4_cfr_check,
    _mp4_keyframes,
    _probe_container_start_sec,
    _probe_copy_packet_crcs,
    _probe_copy_stream_index,
    _video_frame_count,
    _video_frame_total,
    keyframe_frames,
    media_duration,
)
from .exact_clock import (
    _HEAD_PTS_ANOMALY_LIMIT,
    _SHOWINFO_FRAME_RE,
    _SHOWINFO_TB_RE,
    _VideoClock,
    _complete_exact_clock_tail,
    _exact_source_clock,
    _format_clock_status,
    _normalize_head_pts,
    _probe_audio_stream,
    _read_video_clock,
    _read_video_clock_showinfo,
    _run_clock_probe,
    _run_streaming_probe,
    _scan_clock_stderr_line,
    _validate_exact_ranges,
    build_exact_clock_from_decoded,
    ensure_exact_clock_audio,
    prepare_exact_source_clock,
)
from .exact_audio import (
    _LAYOUT_CHANNELS,
    _exact_audio_spans,
    _mux_exact_audio,
    _probe_audio_channels,
    _read_exact_pcm,
    _stream_audio_mux,
)
from .exact_keyframes import (
    _EXACT_MAX_MOOV_BYTES,
    _EXACT_MAX_SAMPLES,
    _NO_TIMESTAMP,
    _exact_keyframe_pts,
    _find_chunk_anchor,
    _find_leading_anchor,
    _mp4_exact_keyframe_pts,
    _plan_exact_chunks,
    prepare_exact_keyframes,
)
from .legacy_export import (
    _build_filter_cmd,
    _close_video_writer,
    _concat_parts,
    _copy_one_range,
    _copy_ranges_safe,
    _export_chunks_parallel,
    _export_per_frame,
    _export_ranges_with_ffmpeg_filters,
    _fps_fraction,
    _mux_audio_for_ranges,
    _open_ffmpeg_pipe_writer,
    _publish_video_file,
    _run_filter_export,
    _spawn_ffmpeg_pipe,
    _try_copy_export,
    _verify_legacy_output,
    _write_filter_script,
)
from .exact_export import (
    _START_TIME_RE,
    _clock_expression,
    _exact_pts_chunk_filter,
    _exact_video_filter,
    _export_exact_parallel,
    _export_exact_ranges,
    _export_exact_seek_single,
    _mp4_video_ends,
    _probe_stream_start_sec,
    _verify_clock_pass,
    _verify_exact_video,
)
from .dispatch import (
    _probe_exact_total_frames,
    verify_export_source,
    export_ranges,
    export_video,
)

__all__ = [
    "ExportCancelled",
    "SourceCorruptError",
    "build_exact_clock_from_decoded",
    "check_source_output",
    "ensure_exact_clock_audio",
    "export_ranges",
    "export_video",
    "keyframe_frames",
    "media_duration",
    "prepare_exact_keyframes",
    "prepare_exact_source_clock",
]
