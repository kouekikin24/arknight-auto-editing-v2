"""Shared MP4 box traversal and cancellation for media readers and exporters."""

from __future__ import annotations

import math
import os
import stat
import struct
import threading


_MAX_CV_FPS = 1000.0
_MAX_CV_TOTAL_FRAMES = 10_000_000_000

VideoFileKey = tuple[str, int, int, int, int]


def video_file_key(path: str) -> VideoFileKey | None:
    """绑定路径、文件身份及内容元数据，供预览和导出缓存复用。"""
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or not st.st_ino:
        return None
    return (os.path.normcase(os.path.abspath(path)), st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


def sanitize_cv_fps(raw, default: float = 30.0, *, max_fps: float = _MAX_CV_FPS) -> float:
    """清洗 OpenCV 返回的帧率，拦截 NaN / Inf / 非正数 / 溢出异常值。"""
    try:
        val = float(raw)
    except (TypeError, ValueError, OverflowError):
        return float(default)
    if math.isfinite(val) and 0.0 < val <= max_fps:
        return val
    return float(default)


def sanitize_cv_total_frames(raw, default: int = 0) -> int:
    """清洗 OpenCV 返回的总帧数，拦截 NaN / Inf / 负数 / 溢出异常值。"""
    try:
        val = float(raw)
    except (TypeError, ValueError, OverflowError):
        return int(default)
    if math.isfinite(val) and 0.0 <= val <= _MAX_CV_TOTAL_FRAMES:
        return int(val)
    return int(default)


def iter_mp4_boxes(mv: memoryview, start: int, end: int):
    pos = start
    while pos + 8 <= end:
        size, tag = struct.unpack_from(">I4s", mv, pos)
        hsize = 8
        if size == 1:
            if pos + 16 > end:
                raise ValueError("truncated 64-bit box")
            size = struct.unpack_from(">Q", mv, pos + 8)[0]
            hsize = 16
        elif size == 0:
            size = end - pos
        if size < hsize or pos + size > end:
            raise ValueError("invalid box size")
        yield tag, pos + hsize, pos + size
        pos += size
    if pos != end:
        raise ValueError("trailing bytes in MP4 container box")


class CombinedCancelEvent:
    """Read-only cancel event view combining external cancel_event and local abort."""

    def __init__(self, ext: threading.Event | None, local: threading.Event) -> None:
        self._ext = ext
        self._local = local

    def is_set(self) -> bool:
        return self._local.is_set() or (self._ext is not None and self._ext.is_set())
