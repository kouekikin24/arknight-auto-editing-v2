"""Shared MP4 box traversal and cancellation for media readers and exporters."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
import hashlib
import math
import os
import stat
import struct
import threading
from typing import Any

from source_guard import SourceGuardError, file_change_time, protect_source


VideoFileKey = tuple[str, int, int, int, int, int | None, str]


def ffmpeg_log_line(line: bytes) -> bytes:
    """恢复被并发写入 showinfo 行尾的截断错误，保留普通元数据的日志级别。"""
    if line.startswith(b'[Parsed_showinfo_') and line.rstrip().endswith(b'File ended prematurely'):
        return b'[error] File ended prematurely'
    return line


def video_file_key(path: str) -> VideoFileKey | None:
    """绑定路径、文件身份及内容元数据，供时钟缓存、音轨探测和预览索引复用。"""
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or not st.st_ino:
        return None
    # 文件键区分两次任务之间的替换。只在无法取得变更时间时抽样。
    try:
        with open(path, "rb", buffering=0) as stream:
            current = os.fstat(stream.fileno())
            if not os.path.samestat(st, current):
                return None
            changed = file_change_time(stream, current)
            size = current.st_size
            sample = ""
            if changed is None:
                block = 8192
                digest = hashlib.sha256()
                if size <= 3 * block:
                    digest.update(stream.read(size))
                else:
                    for offset in (0, (size - block) // 2, size - block):
                        stream.seek(offset)
                        digest.update(stream.read(block))
                sample = digest.hexdigest()
    except OSError:
        return None
    return (os.path.normcase(os.path.abspath(path)), current.st_dev, current.st_ino,
            current.st_mtime_ns, size, changed, sample)


@contextmanager
def protected_video_read(path: str, expected: VideoFileKey | None):
    """Windows 在一次后台读取期间拒绝覆盖。取得保护后再核对排队时的文件身份。"""
    # 非 Windows 的 protect_source 会复制整片，普通预览仍沿用文件键校验。
    pin = os.name == "nt" and (expected is not None or os.path.isfile(path))
    with protect_source(path, local_only=False) if pin else nullcontext(path) as source:
        if expected is not None and video_file_key(path) != expected:
            raise SourceGuardError("源文件已更改，请重新打开视频")
        yield source


_MAX_CV_FPS = 1000.0
_MAX_CV_TOTAL_FRAMES = 10_000_000_000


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


def resolve_time_base_ratio(tb: Any) -> tuple[bool, int, int, float] | None:
    """解析 time_base（兼容 Fraction/有理数与 float）；无效时返回 None。"""
    if tb is None or isinstance(tb, bool):
        return None
    num = getattr(tb, "numerator", None)
    den = getattr(tb, "denominator", None)
    if num is not None and den is not None:
        if isinstance(num, bool) or isinstance(den, bool):
            return None
        try:
            n_int = int(num)
            d_int = int(den)
            if n_int <= 0 or d_int <= 0:
                return None
            tb_ratio_f = float(n_int) / float(d_int)
        except (OverflowError, TypeError, ValueError):
            return None
        if not math.isfinite(tb_ratio_f):
            return None
        return (True, n_int, d_int, tb_ratio_f)
    try:
        tb_float = float(tb)
    except (OverflowError, TypeError, ValueError):
        return None
    if not math.isfinite(tb_float) or tb_float <= 0.0:
        return None
    return (False, 1, 1, tb_float)


def relative_pts_seconds(
    pts: Any,
    idx: int,
    *,
    tb_info: tuple[bool, int, int, float] | None = None,
    tb_ms: float = 0.0,
) -> float | None:
    """计算相对 pts[0] 的非负有限秒数；非有限、溢出或超界时返回 None。"""
    try:
        delta = int(pts[idx]) - int(pts[0])
        if tb_info is not None:
            has_ratio, num, den, tb_float = tb_info
            sec = float(delta * num) / float(den) if has_ratio else float(delta) * tb_float
        elif tb_ms > 0.0:
            sec = float(delta) * tb_ms / 1000.0
        else:
            return None
    except (OverflowError, TypeError, ValueError):
        return None
    if not math.isfinite(sec) or not (0.0 <= sec <= 1e9):
        return None
    return sec


def preview_end_seconds(pts_idx: Any, last_s: float, fps: float | None) -> float | None:
    """显示终点包括末帧停留时长。缩略图的最后定位点仍是末帧起点。"""
    last_dur_ms = getattr(pts_idx, "last_duration_ms", None)
    if (
        last_dur_ms is not None
        and not isinstance(last_dur_ms, bool)
        and isinstance(last_dur_ms, (int, float))
    ):
        try:
            dur_f = float(last_dur_ms)
        except (OverflowError, TypeError, ValueError):
            dur_f = float("nan")
        if math.isfinite(dur_f) and dur_f > 0.0:
            tot = last_s + dur_f / 1000.0
            if math.isfinite(tot) and 0.0 <= tot <= 1e9:
                return tot
    track_sec = getattr(pts_idx, "track_duration_sec", None)
    if (
        track_sec is not None
        and not isinstance(track_sec, bool)
        and isinstance(track_sec, (int, float))
    ):
        try:
            track_f = float(track_sec)
        except (OverflowError, TypeError, ValueError):
            track_f = float("nan")
        if math.isfinite(track_f) and last_s <= track_f <= 1e9:
            return track_f
    tail_dt = 1.0 / fps if fps is not None else 0.0
    tot_s = last_s + tail_dt
    return tot_s if math.isfinite(tot_s) and 0.0 <= tot_s <= 1e9 else None


def video_start_offset_sec(info: Any) -> float | None:
    """从 AudioProbeInfo 提取视频首显示帧相对容器 start_time 的 seek 偏移（秒）。"""
    if info is None:
        return None
    v0 = getattr(info, "video_start_sec", None)
    if v0 is None or isinstance(v0, bool):
        return None
    s0 = getattr(info, "start_time_sec", 0.0)
    try:
        v0_f = float(v0)
        s0_f = 0.0 if (s0 is None or isinstance(s0, bool)) else float(s0)
    except (TypeError, ValueError, OverflowError):
        return None
    if not (math.isfinite(v0_f) and abs(v0_f) <= 1e9 and math.isfinite(s0_f)):
        return None
    return max(0.0, v0_f - s0_f)


def aligned_audio_args(rate: int, first_pts: int, tolerance: float, *,
                       before: str = "", after: str = "") -> list[str]:
    """隔离输入音频格式切换，按原始时间戳补齐间隙，避免滤镜重启后二次补静音。"""
    resample = (f"aresample={rate}:async=1:min_comp={tolerance:.12g}:"
                f"min_hard_comp={tolerance:.12g}:first_pts={first_pts}")
    # FFmpeg 7.1 的第二张滤镜图在自然 EOF 可能不排空降采样缓存。预览在输入图
    # 内先裁切原始样本并转换采样率，保留独立的连续时钟来补偿格式切换和时间缺口。
    prepare = f"{before},aresample={rate}" if before else "anull"
    af = ",".join(f for f in (resample, after) if f)
    return ["-filter_complex", f"[0:a:0]{prepare}[stable_audio]",
            "-filter_complex", f"[stable_audio]{af}[pcm]", "-map", "[pcm]"]


def mp4_display_tail_ticks(first_pts, last_pts, display_duration, packet_pts, packet_duration,
                           track_ticks, packet_durations):
    """MP4 含 B 帧时，最后显示的帧可能处于解码序列中间。

    FFmpeg 9 可将后续解码间隔当作该帧时长，重复计入已出现过的停顿。
    仅在视频轨声明的长度印证最后一个解码包时采用它的时长。
    老封装器可能把轨道长度写到末帧起点，此时也只补最后一个包。
    """
    if packet_pts < last_pts and 0 < packet_duration < display_duration:
        span = last_pts - first_pts
        # 分片 MP4 的轨道头可能为零。只有全部包时长之和与显示终点相符才采用末包。
        if not track_ticks:
            if sum(packet_durations) != span + packet_duration:
                raise ValueError('无法从分片 MP4 的视频包确认末帧时长')
            return packet_duration
        if round(track_ticks) in (span, span + packet_duration):
            return packet_duration
    return display_duration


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
