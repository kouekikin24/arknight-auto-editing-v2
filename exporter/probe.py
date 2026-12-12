"""传统导出路径媒体探测（ffprobe 音轨/时长/帧数）与关键帧索引。"""

from __future__ import annotations

import bisect
import contextlib
import os
import shutil
import subprocess
import sys
import threading
import time

import cv2

import app_core
import gpu_caps
from media_utils import sanitize_cv_total_frames, video_file_key

from .common import (
    _AUDIO_CACHE,
    _CACHE_LOCK,
    _KEYFRAME_CACHE,
    _KEYFRAME_LOCKS,
    _MAX_GOP_FRAMES,
    _NO_WINDOW,
    _resolve_hook,
)

def _ffprobe_path(ffmpeg: str | None) -> str | None:
    if ffmpeg:
        cand = os.path.join(os.path.dirname(ffmpeg),
                            "ffprobe.exe" if sys.platform == "win32" else "ffprobe")
        if os.path.isfile(cand):
            return cand
    return shutil.which("ffprobe")


def _has_audio_stream(video_path: str, ffmpeg_path: str | None = None) -> bool:
    identity = video_file_key(video_path)
    if identity is not None:
        with _CACHE_LOCK:
            if identity in _AUDIO_CACHE:
                return _AUDIO_CACHE[identity]

    result = False
    probe_ok = False
    try:
        resolved_ff = gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
    except FileNotFoundError:
        resolved_ff = None
    probe = _resolve_hook("_ffprobe_path", _ffprobe_path, _ORIG_FFPROBE_PATH)(resolved_ff)
    if probe:
        try:
            res = subprocess.run(
                [probe, "-v", "error", "-select_streams", "a:0",
                 "-show_entries", "stream=index", "-of", "csv=p=0", video_path],
                stdin=subprocess.DEVNULL, check=False, capture_output=True, text=True,
                timeout=20, creationflags=_NO_WINDOW)
            if res.returncode == 0:
                probe_ok = True
                result = bool((res.stdout or "").strip())
        except Exception:
            result = False
    if not result:
        try:
            ffmpeg = gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
            res = subprocess.run(
                [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", video_path,
                 "-map", "0:a:0", "-frames:a", "1", "-f", "null", "-"],
                stdin=subprocess.DEVNULL, check=False, capture_output=True,
                timeout=30, creationflags=_NO_WINDOW)
            probe_ok = True
            result = res.returncode == 0
        except Exception:
            result = False
    if (result or probe_ok) and identity is not None and video_file_key(video_path) == identity:
        with _CACHE_LOCK:
            _AUDIO_CACHE[identity] = result
    return result


def _video_frame_count(video_path: str, ffmpeg_path: str | None = None) -> int:
    """精确帧数（全文件解码计数，长片很贵；只在时长校验存疑时调用）。"""
    try:
        resolved_ff = gpu_caps.resolve_ffmpeg_path(ffmpeg_path) if ffmpeg_path else None
    except FileNotFoundError:
        resolved_ff = None
    probe = _resolve_hook("_ffprobe_path", _ffprobe_path, _ORIG_FFPROBE_PATH)(resolved_ff)
    if not probe:
        return -1
    try:
        res = subprocess.run(
            [probe, "-v", "error", "-select_streams", "v:0", "-count_frames",
             "-show_entries", "stream=nb_read_frames", "-of", "default=nw=1:nk=1", video_path],
            check=False, capture_output=True, text=True, timeout=900,
            creationflags=_NO_WINDOW)
        text = (res.stdout or "").strip().splitlines()
        return int(text[0]) if text and text[0].strip().isdigit() else -1
    except Exception:
        return -1


def media_duration(video_path: str, ffmpeg_path: str | None = None) -> float:
    """容器时长（O(1)）。"""
    try:
        resolved_ff = gpu_caps.resolve_ffmpeg_path(ffmpeg_path) if ffmpeg_path else None
    except FileNotFoundError:
        resolved_ff = None
    probe = _resolve_hook("_ffprobe_path", _ffprobe_path, _ORIG_FFPROBE_PATH)(resolved_ff)
    if not probe:
        return -1.0
    try:
        res = subprocess.run(
            [probe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", video_path],
            check=False, capture_output=True, text=True, timeout=60,
            creationflags=_NO_WINDOW)
        line = (res.stdout or "").strip().splitlines()
        return float(line[0]) if line else -1.0
    except Exception:
        return -1.0


def _duration_ok(path: str, expected_frames: int, fps: float,
                 tolerance_frames: float = 4.0,
                 ffmpeg_path: str | None = None) -> tuple[bool, str]:
    if fps <= 0 or expected_frames <= 0:
        return True, ""
    got = _resolve_hook("media_duration", media_duration, _ORIG_MEDIA_DURATION)(path, ffmpeg_path=ffmpeg_path)
    if got <= 0:
        return True, ""
    want = expected_frames / fps
    tol = max(0.5, tolerance_frames / fps)
    if abs(got - want) > tol:
        return False, f"时长校验不符（{got:.3f}s vs 期望 {want:.3f}s，容差 {tol:.3f}s）"
    return True, ""


def _count_tolerance(n_ranges: int) -> int:
    """帧数校验容差。

    区间多时也不能放宽到几十帧，否则「只出了 8 帧」这种截断成品会被当成
    「存疑但正确」放行。
    """
    return max(2, min(16, n_ranges))


def _mp4_keyframes(path: str, fps: float) -> list[int] | None:
    from .exact_keyframes import _mp4_index
    return _mp4_index(path, timescale=None, cancel_event=None, legacy_fps=fps)


def _video_frame_total(path: str) -> int:
    cap = None
    try:
        cap = cv2.VideoCapture(path)
        return sanitize_cv_total_frames(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    except Exception:
        return 0
    finally:
        if cap is not None:
            with contextlib.suppress(Exception):
                cap.release()


def _index_partial(frames, video_path: str, fps: float = 0.0,
                   ratio: float = 0.95,
                   ffmpeg_path: str | None = None) -> bool:
    """索引是否只覆盖了前一段（扫全片中途出错时会只拿到前半段）。

    帧数拿不到时用「时长×fps」兜底，避免因为取不到总帧数就把截断索引当成完整的。
    """
    if not frames:
        return True
    total = _video_frame_total(video_path)
    if not total and fps > 0:
        dur = _resolve_hook("media_duration", media_duration, _ORIG_MEDIA_DURATION)(video_path, ffmpeg_path=ffmpeg_path)
        total = int(dur * fps) if dur > 0 else 0
    return bool(total) and int(frames[-1]) < total * ratio


def keyframe_frames(video_path: str, fps: float,
                    ffmpeg_path: str | None = None,
                    status_cb=None) -> list[int]:
    """仅缓存已验证的显示帧锚点。无法确认时不使用平均帧率估算帧号。"""
    identity = video_file_key(video_path)
    if identity is None:
        # 没有可靠的文件身份时，不使用可能过期的定位锚点。
        return []
    key = repr(("display-cfr-v1", identity, float(fps)))
    with _CACHE_LOCK:
        cached = _KEYFRAME_CACHE.get(key)
    if cached is not None:
        return list(cached[1])

    disk = app_core.load_keyframes(key)
    if disk is not None and not _index_partial(disk, video_path, fps, ffmpeg_path=ffmpeg_path):
        with _CACHE_LOCK:
            _KEYFRAME_CACHE[key] = (time.time(), list(disk))
        return list(disk)

    # 单飞：并发导出（分段导出有多个 worker）时只让一个线程去扫
    with _CACHE_LOCK:
        scan_lock = _KEYFRAME_LOCKS.setdefault(key, threading.Lock())
    with scan_lock:
        with _CACHE_LOCK:
            cached = _KEYFRAME_CACHE.get(key)
        if cached is not None:
            return list(cached[1])
        disk = app_core.load_keyframes(key)
        if disk is not None and not _index_partial(disk, video_path, fps, ffmpeg_path=ffmpeg_path):
            with _CACHE_LOCK:
                _KEYFRAME_CACHE[key] = (time.time(), list(disk))
            return list(disk)

        if status_cb:
            status_cb("扫描关键帧（长片较慢，只做一次并会记住）…")
        frames = _mp4_keyframes(video_path, fps) or []
        if frames and _index_partial(frames, video_path, fps, ffmpeg_path=ffmpeg_path):
            frames = []
        if video_file_key(video_path) != identity:
            return []
        with _CACHE_LOCK:
            _KEYFRAME_CACHE[key] = (time.time(), list(frames))
        if frames:
            app_core.save_keyframes(key, frames)
        return frames


def _anchor_for(index: int, fps: float, keyframes) -> int:
    """返回 ≤ index 的最近关键帧帧号，用于把绝对帧号换成相对帧号。

    以关键帧为锚点做输入 seek 才是精确的：seek 到某个关键帧的时间戳后，
    解码出的第一帧就是该关键帧本身。锚点缺失或跨度异常时返回 0（从头解码）。
    """
    if index <= 0 or not keyframes:
        return 0
    ks = sorted(keyframes) if isinstance(keyframes, (set, frozenset)) else keyframes
    i = bisect.bisect_right(ks, index) - 1
    if i < 0:
        return 0
    k = int(ks[i])
    if k < 0 or index - k > _MAX_GOP_FRAMES:
        return 0
    return k

_ORIG_FFPROBE_PATH = _ffprobe_path
_ORIG_MEDIA_DURATION = media_duration
