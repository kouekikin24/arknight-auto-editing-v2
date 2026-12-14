"""video_io — 视频 IO 线程包（6B-Chain 双句柄单所有权契约）。

主句柄由 VideoIOThread 独占、备胎句柄在预读期间由 _PrefetchWorker 独占；
两个独立句柄可并行解码，单个句柄严格单线程独占、仅在闲置时经 _prefetch_lock 原子换手
（避免同一句柄跨线程并发触发 FFmpeg async_lock 崩溃）。

内部按职责拆分为：
  - common.py         公共常量、PreviewPtsIndex、video_file_key 与辅助函数
  - container_fast.py 纯 Python MP4 moov / MKV EBML 预览 PTS 快速建表
  - audio.py          预览音频引擎（FFmpeg PCM + winmm.dll + 3B 跨暂停预热）
  - pts_index.py      FFmpeg framecrc 兜底、首尾帧探针与 PTS 索引编排
  - seek.py           PTS 校验精准 seek、首帧偏移校准与顺抓验证
  - prefetch.py       6B-Chain 备胎句柄连环预读后台工人
  - thread.py         主预览播放线程 VideoIOThread
"""

from __future__ import annotations

import subprocess
import threading
import time

import cv2

import app_core
from source_guard import protect_source

from .audio import (
    AudioProbeInfo,
    PreviewAudioController,
    WAVEFORM_BIN_HZ,
    WAVEFORM_MAX_DURATION_SEC,
    WAVEFORM_SAMPLE_RATE,
    WaveformData,
    clamp_volume,
    extract_audio_waveform,
    probe_audio_stream,
    scale_pcm_s16le,
    volume_to_gain,
)
from .common import (
    CMD_PLAY,
    CMD_QUIT,
    CMD_SEEK,
    CMD_SEEK_LATEST,
    CMD_SET_TOTAL,
    CMD_SOURCE_TIMELINE,
    CMD_STOP,
    PreviewPtsIndex,
    VideoFileKey,
    _MISSING,
    _NO_TIMESTAMP,
    _NO_WINDOW,
    _PREFETCH_IDLE,
    _PREFETCH_READY,
    _PREFETCH_WORKING,
    _hit_matches_frame,
    _jump_pause_merged,
    _merge_skip_segs,
    _normalize_ffmpeg_arg,
    _resize_to_rgb,
    video_file_key,
)
from .container_fast import (
    _MAX_FAST_SAMPLES,
    _MAX_MKV_META_BYTES,
    _MAX_MP4_MOOV_BYTES,
    _MKV_FAST_EXTS,
    _MP4_FAST_EXTS,
    _MP4_TRACK_DUR_EXTS,
    _compute_mp4_track_duration_sec,
    _ebml_read_exact,
    _ebml_read_id,
    _ebml_read_size,
    _ebml_read_uint_vint,
    _fast_parse_mkv_cluster,
    _fast_parse_mkv_pts_index,
    _fast_parse_mkv_tracks,
    _fast_parse_mp4_pts_index,
    _parse_mp4_moov_header,
    _parse_mp4_video_trak,
    _read_mp4_mdhd_times,
    _read_mp4_moov_bytes,
    _read_mp4_tkhd_duration,
    _read_mp4_track_duration_from_moov,
    _read_mp4_track_duration_sec,
)
from .prefetch import (
    _PrefetchTask,
    _PrefetchWorker,
    _VideoIOQuit,
)
from .pts_index import (
    _TAIL_CHECK_EXTS,
    _ProcGroup,
    _build_preview_pts_index,
    _check_gate_b_alignment,
    _finalize_preview_pts_index,
    _parse_framecrc_tb_ms,
    _parse_stage1_framecrc,
    _probe_decoded_frame0_ms,
    _probe_fresh_cap_and_verify,
    _probe_fresh_frame0_ms,
    _run_framecrc_proc,
    _verify_cap_tail_reachable,
    _verify_fresh_cap_tail,
)
from .seek import (
    _calibrate_origin_offset,
    _forward_grab_verified,
    _probe_dup_until_unique,
    _verified_seek_cap,
)
from .thread import VideoIOThread

__all__ = [
    "AudioProbeInfo",
    "CMD_PLAY",
    "CMD_QUIT",
    "CMD_SEEK",
    "CMD_SEEK_LATEST",
    "CMD_SET_TOTAL",
    "CMD_SOURCE_TIMELINE",
    "CMD_STOP",
    "PreviewAudioController",
    "PreviewPtsIndex",
    "VideoFileKey",
    "VideoIOThread",
    "WaveformData",
    "extract_audio_waveform",
    "video_file_key",
]
