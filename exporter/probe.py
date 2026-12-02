"""传统导出路径媒体探测（ffprobe 音轨/时长/帧数）与关键帧索引。"""

from __future__ import annotations

import bisect
import contextlib
import os
import shutil
import struct
import subprocess
import sys
import threading
import time

import cv2

import app_core
import gpu_caps
from media_utils import sanitize_cv_total_frames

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
    try:
        key = (f"{os.path.normcase(os.path.abspath(video_path))}|"
               f"{os.path.getmtime(video_path):.0f}")
    except OSError:
        key = os.path.normcase(video_path)
    with _CACHE_LOCK:
        if key in _AUDIO_CACHE:
            return _AUDIO_CACHE[key]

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
    if result or probe_ok:
        with _CACHE_LOCK:
            _AUDIO_CACHE[key] = result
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


def _mp4_keyframes(path: str) -> list[int] | None:
    """从 MP4/MOV 容器的 stss 索引直接读关键帧帧号（0 基）。

    只读 moov 里的小索引表，不开解码器、不扫全片，长片也是毫秒级；
    ffprobe 的 -skip_frame nokey 需要读完整个文件的包，既慢又可能中途出错
    只拿到前半段（实测 56 分钟素材只扫到前 17 分钟，导致靠后的分块拿不到
    锚点、只能从第 0 帧开始解码）。读不到就返回 None，调用方回退 ffprobe。
    """
    if not path.lower().endswith(('.mp4', '.mov', '.m4v', '.m4a')):
        return None
    containers = {b'moov', b'trak', b'mdia', b'minf', b'stbl', b'edts', b'dinf',
                  b'udta', b'meta', b'ilst'}

    def find(fh, start: int, end: int, want: bytes, depth: int = 0) -> list:
        out = []
        fh.seek(start)
        while fh.tell() + 8 <= end:
            pos = fh.tell()
            head = fh.read(8)
            if len(head) < 8:
                break
            size, typ = struct.unpack('>I4s', head)
            if size == 1:
                size = struct.unpack('>Q', fh.read(8))[0]
            if size == 0:
                size = end - pos
            if size < 8 or pos + size > end:
                break
            if typ == want:
                out.append((pos, size))
            if typ in containers and depth < 8:
                inner = pos + (12 if typ == b'meta' else 8)
                out.extend(find(fh, inner, pos + size, want, depth + 1))
            fh.seek(pos + size)
        return out

    try:
        with open(path, 'rb') as fh:
            total = os.fstat(fh.fileno()).st_size
            moovs = find(fh, 0, total, b'moov')
            for moov_at, moov_size in moovs:
                for trak_at, trak_size in find(fh, moov_at + 8, moov_at + moov_size,
                                               b'trak'):
                    hdlrs = find(fh, trak_at + 8, trak_at + trak_size, b'hdlr')
                    is_video = False
                    for hp, _hs in hdlrs:
                        fh.seek(hp + 16)
                        if fh.read(4) == b'vide':
                            is_video = True
                            break
                    if not is_video:
                        continue
                    stss = find(fh, trak_at + 8, trak_at + trak_size, b'stss')
                    if not stss:
                        continue
                    fh.seek(stss[0][0] + 12)          # box: size+type+version/flags+count
                    data = fh.read(4)
                    if len(data) < 4:
                        continue
                    count = struct.unpack('>I', data)[0]
                    if count <= 0 or count > 5_000_000:
                        continue
                    nums = struct.unpack('>%dI' % count, fh.read(4 * count))
                    return [int(x) - 1 for x in nums]
    except Exception as exc:
        app_core.warn(f"读取 MP4 关键帧索引失败，回退 ffprobe: {exc}", "exporter")
    return None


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
    """关键帧帧号列表（时间戳×fps 折算，CFR 下准确）。

    扫描要读完整个文件的包索引，长片很慢，因此结果按「路径+mtime+大小」
    同时缓存在内存和磁盘（重启程序后不必重扫）。
    """
    try:
        stat = os.stat(video_path)
        key = (f"{os.path.normcase(os.path.abspath(video_path))}|"
               f"{stat.st_mtime:.0f}|{stat.st_size}")
    except OSError:
        key = os.path.normcase(video_path)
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
        frames: list[int] = _mp4_keyframes(video_path) or []
        probe = None
        if not frames:
            probe = _resolve_hook("_ffprobe_path", _ffprobe_path, _ORIG_FFPROBE_PATH)(
                gpu_caps.resolve_ffmpeg_path(ffmpeg_path) if ffmpeg_path else None)
        if probe and fps > 0:
            try:
                res = subprocess.run(
                    [probe, "-v", "error", "-select_streams", "v:0", "-skip_frame", "nokey",
                     "-show_entries", "frame=best_effort_timestamp_time",
                     "-of", "csv=p=0", video_path],
                    check=False, capture_output=True, text=True, timeout=3600,
                    creationflags=_NO_WINDOW)
                for line in (res.stdout or "").splitlines():
                    line = line.strip().rstrip(",")
                    if not line:
                        continue
                    try:
                        frames.append(int(round(float(line) * fps)))
                    except ValueError:
                        continue
            except Exception as exc:
                app_core.warn(f"关键帧探测失败，无损直通不可用: {exc}", "exporter")
                frames = []
        if _index_partial(frames, video_path, fps, ffmpeg_path=ffmpeg_path):
            app_core.warn(
                f"关键帧索引只覆盖到第 {frames[-1] if frames else 0} 帧"
                f"（全片约 {_video_frame_total(video_path)} 帧），已丢弃，"
                f"靠后的片段将无法定位锚点", "exporter")
            frames = []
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
