# pipeline.py —— 解码后端（FFmpeg A_PT / OpenCV）+ 读帧/批处理流水线 + 帧差向量化
#
# 解码后端：
#   ffmpeg_sw_passthrough  FFmpeg 软件解码（scale=area,format=gray，A_PT 主路径）
#   opencv                 cv2.VideoCapture + 线程池并行 resize/转灰（兼容回退）
#
# 读帧线程持续预读，主线程只做批匹配，两者重叠。

from __future__ import annotations

import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction

import cv2
import numpy as np

import app_core
import battle_scope
import gpu_caps
import matcher as matcher_mod
import native_luma
import pause_rules
from frame_types import FRAME_TYPE_NORMAL, FRAME_TYPE_PAUSE
from media_utils import ffmpeg_log_line, sanitize_cv_fps, sanitize_cv_total_frames

_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

# ===============================================================
#  后端常量与解析
# ===============================================================

DECODE_BACKEND_OPENCV = "opencv"
DECODE_BACKEND_FFMPEG_SW = "ffmpeg_sw_passthrough"
DECODE_BACKEND_AUTO = "auto"

_DECODE_ALIASES = {
    "opencv": DECODE_BACKEND_OPENCV,
    "cv2": DECODE_BACKEND_OPENCV,
    "default": DECODE_BACKEND_OPENCV,
    "ffmpeg_sw_passthrough": DECODE_BACKEND_FFMPEG_SW,
    "ffmpeg_sw_gray_passthrough": DECODE_BACKEND_FFMPEG_SW,
    "a_pt": DECODE_BACKEND_FFMPEG_SW,
    "auto": DECODE_BACKEND_AUTO,
}


def _build_ffmpeg_gray_cmd(ffmpeg: str, video_path: str, frames: int | None,
                           w: int, h: int) -> list[str]:
    """FFmpeg 软件解码 → scale=area 缩放到 proc_res → 转灰 → rawvideo 管道。

    -fps_mode passthrough 等同步参数不要增删：会改变输出帧序/时间戳语义。
    """
    vf = f"scale={int(w)}:{int(h)}:flags=area,format=gray"
    return [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
        *(["-xerror", "-err_detect", "explode"] if frames is None else []),
        "-i", video_path,
        "-map", "0:v:0", "-an",
        *(["-frames:v", str(int(frames))] if frames is not None else []),
        "-vf", vf,
        "-f", "rawvideo", "-pix_fmt", "gray",
        "-fps_mode", "passthrough",
        "pipe:1",
    ]


def resolve_area_decode_backend(requested: str | None,
                                profile: gpu_caps.GpuProfile | None = None,
                                ffmpeg_path: str | None = None) -> str:
    """为 16:9 因果状态机选择精确 scale=area 解码后端（D-025/D-028 固定维护 A_PT）。

    显式要求 OpenCV 时保留兜底；其余情况只要 FFmpeg 可用即固定走 FFmpeg 软件
    scale=area（ffmpeg_sw_passthrough），缺失 FFmpeg 时告警并回退 OpenCV。
    """
    req = normalize_decode_backend(requested)
    if req == DECODE_BACKEND_OPENCV:
        return DECODE_BACKEND_OPENCV
    try:
        gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
    except FileNotFoundError as exc:
        app_core.warn(
            f"16:9 精确缩放未找到 FFmpeg，回退 OpenCV：{exc}",
            "pipeline")
        return DECODE_BACKEND_OPENCV
    return DECODE_BACKEND_FFMPEG_SW


def resolve_auto_16x9_match_backend(requested: str | None) -> str:
    """为 16:9 因果状态机选择匹配后端（D-025/D-028 固定维护 CPU 批量；保留单测 cv2_direct）。"""
    req = (requested or "auto").strip().lower()
    if req == matcher_mod.BACKEND_CV2_DIRECT:
        return matcher_mod.BACKEND_CV2_DIRECT
    if req not in ("", "auto", matcher_mod.BACKEND_CPU_BATCH):
        app_core.info(
            f"16:9 判定固定使用 CPU 批量匹配（原请求={matcher_mod.backend_label(req)}）",
            "pipeline")
    return matcher_mod.BACKEND_CPU_BATCH


def _probe_video_wh(video_path: str) -> tuple[int, int] | None:
    cap = None
    try:
        cap = cv2.VideoCapture(video_path)
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        if w > 0 and h > 0:
            return (w, h)
    except Exception as exc:
        app_core.warn(f"探测视频尺寸失败（回退旧判定）: {exc}", "pipeline")
    finally:
        if cap is not None:
            cap.release()
    return None


def normalize_decode_backend(decode_backend: str | None) -> str:
    key = (decode_backend or DECODE_BACKEND_OPENCV).strip().lower()
    if key in _DECODE_ALIASES:
        return _DECODE_ALIASES[key]
    raise ValueError(
        f"unknown decode_backend={decode_backend!r}; allowed="
        f"{sorted(set(_DECODE_ALIASES.values()))}"
    )


def resolve_decode_backend(requested: str | None, profile: gpu_caps.GpuProfile | None = None,
                           ffmpeg_path: str | None = None) -> str:
    """auto：FFmpeg 可用时优先 A_PT 软件解码，否则回退 OpenCV。"""
    key = normalize_decode_backend(requested)
    if key != DECODE_BACKEND_AUTO:
        return key
    try:
        gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
        return DECODE_BACKEND_FFMPEG_SW
    except FileNotFoundError as exc:
        app_core.warn(f"未找到 FFmpeg，分析解码回退 OpenCV: {exc}", "pipeline")
        return DECODE_BACKEND_OPENCV


def decode_backend_label(key: str) -> str:
    if key == DECODE_BACKEND_OPENCV:
        return "OpenCV"
    if key == DECODE_BACKEND_FFMPEG_SW:
        return "FFmpeg 软件"
    if key == DECODE_BACKEND_AUTO:
        return "自动"
    return key


class AnalysisCancelled(Exception):
    """用户主动取消视频分析时抛出的异常。"""


# ===============================================================
#  帧源
# ===============================================================

class GrayFrameSource:
    """read_batch(n, cancel_event=None) → list[np.ndarray]，空列表代表结束。"""

    def __init__(self, video_path: str, proc_res: tuple):
        self.video_path = video_path
        self.proc_res = (int(proc_res[0]), int(proc_res[1]))
        self.total = 0

    def read_batch(self, n: int, cancel_event=None) -> list[np.ndarray]:
        raise NotImplementedError

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class OpenCvGraySource(GrayFrameSource):
    """cv2.VideoCapture 解码 + 线程池并行 resize/cvtColor。"""

    def __init__(self, video_path: str, proc_res: tuple, n_threads: int = 4):
        super().__init__(video_path, proc_res)
        self.cap = gpu_caps.open_video_capture(video_path)
        if not self.cap or not self.cap.isOpened():
            if self.cap is not None:
                self.cap.release()
            raise RuntimeError(f"无法打开视频文件: {video_path}")
        try:
            self.total = sanitize_cv_total_frames(self.cap.get(cv2.CAP_PROP_FRAME_COUNT))
            self.fps = sanitize_cv_fps(self.cap.get(cv2.CAP_PROP_FPS))
        except BaseException:
            self.cap.release()
            raise
        self.n_threads = max(1, int(n_threads))
        self._eof = False
        self._pending: list = []
        self._pool: ThreadPoolExecutor | None = None
        self._region = None

    def include_detail(self, region):
        self._region = region

    def _prep(self, frame: np.ndarray) -> np.ndarray:
        pw, ph = self.proc_res
        small = cv2.resize(frame, (pw, ph), interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        if self._region is None:
            return gray
        x, y, w, h = self._region
        packet = np.empty((max(h, ph), pw + w), dtype=np.uint8)
        packet[:ph, :pw] = gray
        packet[:h, pw:] = cv2.cvtColor(frame[y:y+h, x:x+w], cv2.COLOR_BGR2GRAY)
        return packet

    def read_batch(self, n: int, cancel_event=None) -> list[np.ndarray]:
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=self.n_threads,
                                            thread_name_prefix="prep")
        out: list[np.ndarray] = []
        window = max(2, self.n_threads * 2)
        while len(out) < n:
            if cancel_event is not None and cancel_event.is_set():
                raise AnalysisCancelled()
            while not self._eof and len(self._pending) < window:
                if cancel_event is not None and cancel_event.is_set():
                    raise AnalysisCancelled()
                ret, frame = self.cap.read()
                if not ret:
                    self._eof = True
                    break
                self._pending.append(self._pool.submit(self._prep, frame))
            if not self._pending:
                break
            out.append(self._pending.pop(0).result())
        return out

    def close(self) -> None:
        try:
            if self._pool is not None:
                self._pool.shutdown(wait=False)
                self._pool = None
        except Exception:
            pass
        try:
            if self.cap is not None:
                self.cap.release()
        except Exception:
            pass


_SHOWINFO_TB_RE = re.compile(rb'config in time_base:\s*(\d+/\d+)')
_SHOWINFO_FRAME_RE = re.compile(
    rb'\bn:\s*(\d+)\s+pts:\s*(-?\d+|NOPTS)\b.*?\bduration:\s*(-?\d+|N/A)\b.*?\bs:(\d+)x(\d+)\b'
)
_STDERR_LEVEL_RE = re.compile(
    rb'^(?:\[[^\]\r\n]+\]\s*){0,8}\[(panic|fatal|error|warning|info|verbose|debug|trace)\](?:\s|$)'
)
_TRUNCATION_STDERR_MARKERS = (
    b"file ended prematurely",
    b"unexpected eof",
    b"premature end",
    b"truncating packet",
    b"partial file",
    b"corrupt input packet",
    b"invalid data found when processing input",
)


def _is_benign_rawvideo_dts_line(stripped: bytes) -> bool:
    low = stripped.lower()
    return stripped.startswith(b"[rawvideo") and (
        b"non monotonically increasing dts" in low or b"non-monotonic dts" in low
    )


def _is_truncation_stderr_line(stripped: bytes) -> bool:
    if not stripped or _is_benign_rawvideo_dts_line(stripped):
        return False
    low = stripped.lower()
    return any(marker in low for marker in _TRUNCATION_STDERR_MARKERS)


class FfmpegGraySource(GrayFrameSource):
    """FFmpeg 管道软件解码（A_PT）→ 灰度 → rawvideo，读帧线程预读。"""

    def __init__(self, video_path: str, proc_res: tuple, backend_key: str,
                 ffmpeg_path: str | None = None, readahead: int = 24,
                 total: int | None = None, decode_to_eof: bool = False,
                 strict_stderr: bool | None = None,
                 source_timeline: battle_scope.VideoTimeline | None = None,
                 capture_video_clock: bool = False):
        super().__init__(video_path, proc_res)
        self.ffmpeg = gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
        self.backend_key = backend_key
        self.decode_to_eof = decode_to_eof
        self._strict_stderr = bool(decode_to_eof) if strict_stderr is None else bool(strict_stderr)
        self._source_timeline = source_timeline
        self._capture_video_clock = bool(
            capture_video_clock
            and source_timeline is None
            and backend_key == DECODE_BACKEND_FFMPEG_SW
        )
        self.decoded_video_clock: dict | None = None
        self.bpf = self.proc_res[0] * self.proc_res[1]

        if total is None and source_timeline is not None:
            total = len(source_timeline.pts)
        if total is None:
            cap = gpu_caps.open_video_capture(video_path)
            try:
                total = sanitize_cv_total_frames(cap.get(cv2.CAP_PROP_FRAME_COUNT)) if cap is not None else 0
            finally:
                if cap is not None:
                    cap.release()
        self.total = sanitize_cv_total_frames(total)

        if backend_key != DECODE_BACKEND_FFMPEG_SW:
            raise RuntimeError(f"不支持的 ffmpeg 解码后端: {backend_key}")

        frames_arg = None if (decode_to_eof or self.total <= 0) else self.total
        self._frames_arg = frames_arg
        cmd_frames = (
            int(frames_arg) + 1
            if (self._capture_video_clock and frames_arg is not None)
            else frames_arg
        )
        self.cmd = _build_ffmpeg_gray_cmd(
            self.ffmpeg, video_path, cmd_frames, self.proc_res[0], self.proc_res[1])
        if source_timeline is not None or self._capture_video_clock:
            self.cmd[self.cmd.index('-loglevel') + 1] = 'level+info'
            self.cmd[1:1] = ['-copyts', '-nostats']
            filter_index = self.cmd.index('-vf') + 1
            # -frames:v 仅限制输出。FFmpeg 9 会多送一帧进滤镜，导致缓存比实解帧更多。
            limit = f'trim=end_frame={cmd_frames},' if cmd_frames is not None else ''
            self.cmd[filter_index] = limit + 'showinfo=checksum=0,' + self.cmd[filter_index]
            self.cmd[-1:-1] = ['-enc_time_base:v', 'demux']
        self.timeout_s = max(180.0, 120.0 + float(max(self.total, 0)) * 0.06)

        self._q: queue.Queue = queue.Queue(maxsize=max(2, readahead))
        self._proc: subprocess.Popen | None = None
        self._stderr_file = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_lock = threading.Lock()
        self._stderr_err_tail = bytearray()
        self._stderr_info_tail = bytearray()
        self._truncation_error: str = ""
        self._clock_tb: Fraction | None = None
        self._clock_dims: tuple[int, int] | None = None
        self._clock_pts: list[int] = []
        self._clock_durations: list[int] = []
        self._clock_bad = False
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._error: str = ""
        self._eof = False
        self.decoded = 0
        self._probe_extra_frames = 0
        self._packed_shape = None

    def include_detail(self, region: tuple[int, int, int, int], *, native_luma=False) -> None:
        """管道帧左上角是原模板图，右侧是原像素战场。"""
        if self._proc is not None or not self.decode_to_eof or self._packed_shape is not None:
            raise ValueError("须在全片解码前设置原尺寸区域")
        x, y, w, h = region
        pw, ph = self.proc_res
        height = max(h, ph)
        vf = self.cmd.index("-vf") + 1
        prefix, sep, scale = self.cmd[vf].rpartition("scale=")
        if not sep:
            raise ValueError("缺少模板缩放滤镜")
        # showinfo 在分流前记录原片时间。拼接只按显示序号，重复 PTS 也一进一出。
        # R11 的地形参照用原 Y 平面；8-bit YUV/灰度零转换直通，RGB 源自动转亮度避免无 Y 平面报错。
        native_y = (
            "format=yuv420p|yuvj420p|yuv422p|yuvj422p|yuv444p|yuvj444p|nv12|nv21|gray,"
            "extractplanes=y"
        )
        detail = native_y if native_luma else f"scale={w}:{h}:flags=area,format=gray"
        self.cmd[vf] = (
            f"{prefix}settb=1/1000,setpts=N,split[low][native];"
            f"[low]scale={scale},pad={pw}:{height}[left];"
            f"[native]crop={w}:{h}:{x}:{y}:exact=1,{detail},"
            f"pad={w}:{height}[right];[left][right]hstack"
        )
        if "-enc_time_base:v" in self.cmd:
            self.cmd[self.cmd.index("-enc_time_base:v") + 1] = "filter"
        else:
            self.cmd[-1:-1] = ["-enc_time_base:v", "filter"]
        self.cmd[1:1] = ["-filter_threads", "2"]
        self.cmd[-1:-1] = ["-threads:v", "1"]
        self._packed_shape = (height, pw + w)
        self.bpf = height * (pw + w)
        self._q = queue.Queue(maxsize=max(2, min(self._q.maxsize, (64 << 20) // self.bpf)))

    def detail_clock(self, start, end, cancel_event):
        """原片 PTS 在 split 之前取得。最后一批允许读线程已经完成时钟封装。"""
        if self._source_timeline is not None:
            tb = self._source_timeline.time_base
            return tb.denominator, [p * tb.numerator for p in self._source_timeline.pts[start:end]]
        deadline = time.monotonic() + 5
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise AnalysisCancelled()
            if self._error:
                raise RuntimeError(f"FFmpeg 解码失败: {self._error}")
            if self._clock_bad:
                break
            pts = self._clock_pts
            if len(pts) >= end and self._clock_tb is not None:
                return self._clock_tb.denominator, pts[start:end]
            clock = self.decoded_video_clock
            if clock is not None and len(clock["pts"]) >= end:
                return clock["timescale"], clock["pts"][start:end]
            if self._eof or time.monotonic() >= deadline:
                break
            # stderr 的 showinfo 和 stdout 的原始画面由不同线程读取。
            time.sleep(.001)
        raise RuntimeError("抖动标记缺少原片显示时间戳，请关闭标记后重试")

    def select_windows(self, spans: list[tuple[int, int]], total: int) -> range | list[int]:
        """原尺寸二次分析只传回所需帧。保留定期进度帧、末帧及超出预期的所有帧以校验长度。"""
        if (self._proc is not None or self._capture_video_clock or self._source_timeline
                or not self.decode_to_eof or total < 1):
            raise ValueError("只能对未启动的普通全片解码器选择窗口")
        expr = ["not(mod(n,300))", f"gte(n,{total - 1})"]
        for a, b in spans:
            if not 0 <= a <= b <= total:
                raise ValueError("原片分析窗口越界")
            if a < b:
                expr.append(f"between(n,{a},{b - 1})")
        select = "select='" + "+".join(expr) + "',"
        # Windows 命令行有长度限制，长清单直接顺读全片。
        if len(select) + sum(map(len, self.cmd)) > 24000:
            return range(total)
        vf = self.cmd.index("-vf") + 1
        self.cmd[vf] = select + self.cmd[vf]
        indices = set(range(0, total, 300))
        indices.add(total - 1)
        for a, b in spans:
            indices.update(range(a, b))
        return sorted(indices)

    def start(self) -> None:
        self.decoded_video_clock = None
        self._probe_extra_frames = 0
        if self._capture_video_clock:
            self._stderr_err_tail.clear()
            self._stderr_info_tail.clear()
            self._truncation_error = ""
            self._clock_tb = None
            self._clock_dims = None
            self._clock_pts = []
            self._clock_durations = []
            self._clock_bad = False
            self._proc = subprocess.Popen(
                self.cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=_NO_WINDOW if sys.platform == "win32" else 0)
            self._stderr_thread = threading.Thread(
                target=self._stderr_reader, daemon=True, name="ffmpeg-stderr")
            self._stderr_thread.start()
        else:
            self._stderr_file = tempfile.TemporaryFile()
            self._proc = subprocess.Popen(
                self.cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=self._stderr_file,
                creationflags=_NO_WINDOW if sys.platform == "win32" else 0)
        self._thread = threading.Thread(target=self._reader, daemon=True, name="ffmpeg-reader")
        self._thread.start()

    @staticmethod
    def _append_tail(buf: bytearray, data: bytes, limit: int = 4096) -> None:
        buf.extend(data)
        if len(buf) > limit:
            del buf[:-limit]

    def _stderr_reader(self) -> None:
        proc = self._proc
        stream = proc.stderr if proc is not None else None
        if stream is None:
            return
        last_level = ""
        try:
            for raw_line in stream:
                for part in raw_line.split(b'\r'):
                    part = ffmpeg_log_line(part)
                    lvl_match = _STDERR_LEVEL_RE.match(part.lstrip())
                    if lvl_match is not None:
                        last_level = lvl_match.group(1).decode("ascii")
                    if part.startswith(b'[Parsed_showinfo'):
                        if lvl_match is not None and last_level in ("panic", "fatal", "error"):
                            self._clock_bad = True
                        if self._clock_bad:
                            continue
                        try:
                            tb_match = _SHOWINFO_TB_RE.search(part)
                            if tb_match:
                                tb = Fraction(tb_match.group(1).decode())
                                if tb <= 0 or tb.denominator <= 0:
                                    self._clock_bad = True
                                elif self._clock_tb is None:
                                    self._clock_tb = tb
                                elif self._clock_tb != tb:
                                    self._clock_bad = True
                                continue
                            match = _SHOWINFO_FRAME_RE.search(part)
                            if match:
                                if self._clock_tb is None:
                                    self._clock_bad = True
                                    continue
                                frame_idx = int(match.group(1))
                                if frame_idx != len(self._clock_pts):
                                    self._clock_bad = True
                                    continue
                                raw_pts, raw_dur = match.group(2), match.group(3)
                                if raw_pts == b'NOPTS':
                                    self._clock_bad = True
                                    continue
                                pts_val = int(raw_pts) * self._clock_tb.numerator
                                dur_val = (
                                    0 if raw_dur == b'N/A'
                                    else int(raw_dur) * self._clock_tb.numerator
                                )
                                dims = (int(match.group(4)), int(match.group(5)))
                                if dims[0] <= 0 or dims[1] <= 0:
                                    self._clock_bad = True
                                    continue
                                if self._clock_dims is None:
                                    self._clock_dims = dims
                                elif self._clock_dims != dims:
                                    self._clock_bad = True
                                    continue
                                self._clock_pts.append(pts_val)
                                self._clock_durations.append(dur_val)
                        except (ValueError, ZeroDivisionError, OverflowError):
                            self._clock_bad = True
                    else:
                        stripped = part.strip()
                        if not stripped:
                            continue
                        eff_level = last_level
                        is_benign_rawvideo_dts = False
                        if eff_level in ("panic", "fatal"):
                            self._clock_bad = True
                        elif eff_level == "error":
                            is_benign_rawvideo_dts = _is_benign_rawvideo_dts_line(stripped)
                            if not is_benign_rawvideo_dts:
                                self._clock_bad = True
                        is_trunc = (
                            eff_level in ("panic", "fatal", "error", "warning", "")
                            and not is_benign_rawvideo_dts
                            and _is_truncation_stderr_line(stripped)
                        )
                        if is_trunc:
                            self._clock_bad = True
                        line_bytes = stripped + b'\n'
                        with self._stderr_lock:
                            if is_trunc and not self._truncation_error:
                                self._truncation_error = stripped.decode("utf-8", errors="replace")
                            if (eff_level in ("warning", "info", "verbose", "debug", "trace") or is_benign_rawvideo_dts) and not is_trunc:
                                self._append_tail(self._stderr_info_tail, line_bytes)
                            else:
                                self._append_tail(self._stderr_err_tail, line_bytes)
        except (OSError, ValueError) as exc:
            self._clock_bad = True
            with self._stderr_lock:
                self._append_tail(
                    self._stderr_err_tail,
                    f"stderr_reader error: {exc}\n".encode("utf-8", errors="replace"),
                )

    def _find_truncation_error(self) -> str:
        if self._stderr_file is None:
            with self._stderr_lock:
                return self._truncation_error
        try:
            self._stderr_file.flush()
            self._stderr_file.seek(0, os.SEEK_SET)
            carry = b""
            while True:
                chunk = self._stderr_file.read(65536)
                if not chunk:
                    break
                data = carry + chunk.replace(b"\r", b"\n")
                parts = data.split(b"\n")
                carry = parts.pop()
                for part in parts:
                    stripped = part.strip()
                    if _is_truncation_stderr_line(stripped):
                        return stripped.decode("utf-8", errors="replace")
            if carry:
                stripped = carry.strip()
                if _is_truncation_stderr_line(stripped):
                    return stripped.decode("utf-8", errors="replace")
        except Exception:
            return ""
        return ""

    def _stderr_tail(self, *, include_info: bool = False) -> str:
        if self._stderr_file is None:
            with self._stderr_lock:
                if self._stderr_err_tail:
                    return self._stderr_err_tail.decode("utf-8", errors="replace")
                if include_info and self._stderr_info_tail:
                    return self._stderr_info_tail.decode("utf-8", errors="replace")
            return ""
        try:
            self._stderr_file.flush()
            self._stderr_file.seek(0, os.SEEK_END)
            size = self._stderr_file.tell()
            self._stderr_file.seek(max(0, size - 4096), os.SEEK_SET)
            return self._stderr_file.read().decode("utf-8", errors="replace")
        except Exception:
            return ""

    def _finalize_decoded_video_clock(self, status: int) -> None:
        if not self._capture_video_clock:
            return
        pts = self._clock_pts
        durations = self._clock_durations
        self._clock_pts = []
        self._clock_durations = []
        tb = self._clock_tb
        dims = self._clock_dims
        stderr_done = self._stderr_thread is None or not self._stderr_thread.is_alive()
        raw_decoded = self.decoded + self._probe_extra_frames
        if (
            status == 0
            and not self._stop.is_set()
            and stderr_done
            and not self._clock_bad
            and self.decoded > 0
            and self._probe_extra_frames in (0, 1)
            and tb is not None
            and tb > 0
            and tb.denominator > 0
            and dims is not None
            and dims[0] > 0
            and dims[1] > 0
            and len(pts) == raw_decoded
            and len(durations) == raw_decoded
        ):
            self.decoded_video_clock = {
                "timescale": int(tb.denominator),
                "pts": pts,
                "durations": durations,
                "dimensions": dims,
                "truncated": bool(self._frames_arg is not None and self._probe_extra_frames > 0),
            }
        else:
            self.decoded_video_clock = None

    def _reader(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        bpf = self.bpf
        try:
            while not self._stop.is_set():
                if self._packed_shape:
                    # 大帧直接读到独立数组，交接后不复用其存储。
                    raw = np.empty(bpf, dtype=np.uint8)
                    buf = raw[:proc.stdout.readinto(raw)]
                else:
                    buf = bytearray()
                    while len(buf) < bpf:
                        chunk = proc.stdout.read(bpf - len(buf))
                        if not chunk:
                            break
                        buf.extend(chunk)
                if len(buf) == 0:
                    if not self._stop.is_set():
                        try:
                            status = proc.wait(timeout=30)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=5)
                            raise RuntimeError("FFmpeg 退出超时")
                        if self._stderr_thread is not None:
                            self._stderr_thread.join(timeout=10.0)
                        self._finalize_decoded_video_clock(status)
                        if self._source_timeline is not None:
                            battle_scope.verify_decoded_timeline(
                                self._source_timeline, self._stderr_file, self.decoded)
                            if status:
                                raise RuntimeError(f'FFmpeg 退出码 {status}')
                        elif self._strict_stderr:
                            errors = self._stderr_tail(include_info=False).strip()
                            if status != 0 and not errors:
                                errors = self._stderr_tail(include_info=True).strip()
                            if errors:
                                raise RuntimeError(errors[:300])
                            if status:
                                raise RuntimeError(f'FFmpeg 退出码 {status}')
                        else:
                            if status != 0:
                                errors = self._stderr_tail(include_info=True).strip()
                                raise RuntimeError(
                                    f"FFmpeg 退出码 {status}" + (f": {errors[:300]}" if errors else ""))
                            if self.decoded == 0:
                                errors = self._stderr_tail(include_info=True).strip()
                                raise RuntimeError(
                                    "FFmpeg 未解码任何帧" + (f": {errors[:300]}" if errors else ""))
                            trunc_err = self._find_truncation_error().strip()
                            if trunc_err:
                                raise RuntimeError(f"视频文件可能已截断或损坏: {trunc_err[:300]}")
                            errors = self._stderr_tail(include_info=False).strip()
                            if errors:
                                app_core.warn(f"FFmpeg 解码警告: {errors[:300]}", "pipeline")
                    break
                if len(buf) != bpf:
                    self._error = (f"FFmpeg 在帧 {self.decoded} 处输出不完整帧 "
                                   f"({len(buf)}/{bpf} 字节) stderr={self._stderr_tail(include_info=True)[:300]}")
                    break
                if (
                    self._capture_video_clock
                    and self._frames_arg is not None
                    and self.decoded >= self._frames_arg
                ):
                    self._probe_extra_frames += 1
                    continue
                if self._packed_shape:
                    arr = buf.reshape(self._packed_shape)
                else:
                    arr = np.frombuffer(bytes(buf), dtype=np.uint8).reshape(
                        (self.proc_res[1], self.proc_res[0])).copy()
                while not self._stop.is_set():
                    try:
                        self._q.put(arr, timeout=0.5)
                        break
                    except queue.Full:
                        continue
                self.decoded += 1
        except Exception as exc:
            self._error = f"{type(exc).__name__}: {exc}"
        finally:
            # 哨兵必须送达，否则主线程会在最后一轮空等到超时
            while True:
                try:
                    self._q.put(None, timeout=0.5)
                    break
                except queue.Full:
                    if self._stop.is_set():
                        break

    def read_batch(self, n: int, cancel_event=None) -> list[np.ndarray]:
        if cancel_event is not None and cancel_event.is_set():
            self.close()
            raise AnalysisCancelled()
        if self._proc is None:
            self.start()
        if self._eof:
            return []
        out: list[np.ndarray] = []
        deadline = time.perf_counter() + self.timeout_s
        while len(out) < n:
            if cancel_event is not None and cancel_event.is_set():
                self.close()
                raise AnalysisCancelled()
            if self._error:
                if out:
                    break
                raise RuntimeError(f"FFmpeg 解码失败: {self._error}")
            timeout = max(0.05, deadline - time.perf_counter())
            if timeout <= 0.05:
                raise TimeoutError(
                    f"FFmpeg 解码超时（已解 {self.decoded}/{self.total} 帧，"
                    f"后端 {self.backend_key}）")
            try:
                item = self._q.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:
                if self._error:
                    raise RuntimeError(f"FFmpeg 解码失败: {self._error}")
                self._eof = True
                break
            out.append(item)
        return out

    def close(self) -> None:
        self._stop.set()
        proc = self._proc
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.kill()
            except OSError as exc:
                app_core.warn(f"终止 FFmpeg 解码进程失败: {exc}", "pipeline")
            try:
                proc.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired) as exc:
                app_core.warn(f"等待 FFmpeg 解码进程退出失败: {exc}", "pipeline")
        if self._thread is not None:
            self._thread.join(timeout=2)
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=2)
        if proc is not None:
            if proc.stdout is not None and (self._thread is None or not self._thread.is_alive()):
                try:
                    if not proc.stdout.closed:
                        proc.stdout.close()
                except (OSError, ValueError) as exc:
                    app_core.warn(f"关闭 FFmpeg stdout 管道失败: {exc}", "pipeline")
            if proc.stderr is not None and (self._stderr_thread is None or not self._stderr_thread.is_alive()):
                try:
                    if not proc.stderr.closed:
                        proc.stderr.close()
                except (OSError, ValueError) as exc:
                    app_core.warn(f"关闭 FFmpeg stderr 管道失败: {exc}", "pipeline")
        if self._stderr_file is not None:
            try:
                self._stderr_file.close()
            except (OSError, ValueError) as exc:
                app_core.warn(f"关闭 FFmpeg stderr 临时文件失败: {exc}", "pipeline")


def _validate_source_container_extent(video_path: str) -> None:
    """前置轻量容器边界校验，在 FFmpeg / 进程内分析解码前拦截截断的 MP4/MKV/AVI/TS。"""
    if not video_path or not os.path.isfile(video_path):
        return
    from exporter.probe import _check_container_extent

    try:
        _check_container_extent(video_path)
    except ValueError as exc:
        raise RuntimeError(f"视频文件可能已截断或损坏: {exc}") from exc


def make_source(video_path: str, proc_res: tuple, backend_key: str,
                n_threads: int = 4, ffmpeg_path: str | None = None,
                total: int | None = None, decode_to_eof: bool = False,
                strict_stderr: bool | None = None,
                source_timeline: battle_scope.VideoTimeline | None = None,
                capture_video_clock: bool = False,
                allow_native_luma: bool = False) -> GrayFrameSource:
    if backend_key == DECODE_BACKEND_OPENCV:
        return OpenCvGraySource(video_path, proc_res, n_threads=n_threads)
    _validate_source_container_extent(video_path)
    if (
        allow_native_luma
        and backend_key == DECODE_BACKEND_FFMPEG_SW
        and decode_to_eof
        and source_timeline is None
        and not strict_stderr
        and tuple(proc_res) == (native_luma.LUMA_W, native_luma.LUMA_H)
    ):
        native_src = native_luma.try_open_source(
            video_path, proc_res, total=total, cancel_exc_cls=AnalysisCancelled,
        )
        if native_src is not None:
            return native_src
    return FfmpegGraySource(video_path, proc_res, backend_key,
                            ffmpeg_path=ffmpeg_path, total=total, decode_to_eof=decode_to_eof,
                            strict_stderr=strict_stderr,
                            source_timeline=source_timeline,
                            capture_video_clock=capture_video_clock)


# ===============================================================
#  帧差（向量化）
# ===============================================================

def batch_diffs(batch: list[np.ndarray] | np.ndarray, prev: np.ndarray | None) -> np.ndarray:
    """与逐帧 cv2.mean(cv2.absdiff(g, prev_g)) 等价。

    第 i 帧的 diff 是它与前一个解码帧之差；第 0 帧的前一帧是 prev（跨批边界），
    prev 为空时记 0.0。
    """
    arr = batch if isinstance(batch, np.ndarray) else np.stack(batch)
    n = arr.shape[0]
    out = np.zeros(n, np.float64)
    if n == 0:
        return out
    if n > 1:
        d = np.abs(arr[1:].astype(np.int16) - arr[:-1].astype(np.int16))
        out[1:] = d.mean(axis=(1, 2), dtype=np.float64)
    if prev is not None:
        d0 = np.abs(arr[0].astype(np.int16) - prev.astype(np.int16))
        out[0] = float(d0.mean(dtype=np.float64))
    return out


# ===============================================================
#  暂停边界上下文
# ===============================================================

ANALYSIS_CONTEXT_VERSION = 1


class _BoundaryTracker:
    """按顺序记录每个暂停段的边界差分。

    只保留最多两张小灰度图，内存不随视频时长增长。
    逻辑长度一律取「实际解码帧数 L」，不是容器元数据。
    """

    def __init__(self):
        self.records: list[dict] = []
        self._open_start: int | None = None
        self._before_gray: np.ndarray | None = None
        self._skipped_records = 0

    def observe(self, idx: int, gray: np.ndarray, state: int,
                prev_gray: np.ndarray | None) -> None:
        is_pause = int(state) == FRAME_TYPE_PAUSE
        if self._open_start is None:
            if is_pause:
                self._open_start = idx
                src = gray if idx == 0 else prev_gray
                self._before_gray = None if src is None else np.ascontiguousarray(src).copy()
        elif not is_pause:
            self._close_run(end=idx - 1, after_idx=idx, after_gray=gray)

    def finish_with_last(self, decoded: int, last_gray: np.ndarray | None) -> None:
        if self._open_start is None:
            return
        if decoded <= 0:
            self._open_start = None
            self._before_gray = None
            self._skipped_records += 1
            return
        end = int(decoded) - 1
        after_idx = min(int(decoded) - 1, end + 1)
        if after_idx <= end and last_gray is not None:
            self._close_run(end=end, after_idx=after_idx, after_gray=last_gray)
            return
        self._open_start = None
        self._before_gray = None
        self._skipped_records += 1

    def _close_run(self, end: int, after_idx: int, after_gray: np.ndarray) -> None:
        start = int(self._open_start)
        before_idx = max(0, start - 1)
        if self._before_gray is None:
            self._open_start = None
            self._before_gray = None
            self._skipped_records += 1
            return
        diff = float(cv2.mean(cv2.absdiff(self._before_gray, after_gray))[0])
        self.records.append({"start": start, "end": int(end),
                             "before_index": int(before_idx),
                             "after_index": int(after_idx), "diff": diff})
        self._open_start = None
        self._before_gray = None

    @property
    def skipped(self) -> int:
        return self._skipped_records


def _make_analysis_context(logical_len: int, records: list[dict], complete: bool) -> dict:
    L = int(logical_len)
    return {"version": ANALYSIS_CONTEXT_VERSION, "complete": bool(complete),
            "frame_count": L, "decoded_frame_count": L,
            "pause_boundary_diffs": list(records)}


def context_records_for_pauses(analysis_context, pauses: list, total: int):
    """整体可用才返回 records，否则 None（不混用缓存与重扫结果）。"""
    if not isinstance(analysis_context, dict):
        return None
    try:
        if analysis_context.get("version") != ANALYSIS_CONTEXT_VERSION:
            return None
        if analysis_context.get("complete") is not True:
            return None
        L = int(total)
        if int(analysis_context.get("frame_count", -1)) != L:
            return None
        if int(analysis_context.get("decoded_frame_count", -1)) != L:
            return None
        records = analysis_context.get("pause_boundary_diffs")
        if not isinstance(records, list) or len(records) != len(pauses):
            return None
        for rec, p in zip(records, pauses):
            if not isinstance(rec, dict):
                return None
            start, end = int(rec["start"]), int(rec["end"])
            before, after = int(rec["before_index"]), int(rec["after_index"])
            diff = float(rec["diff"])
            if start != int(p["start"]) or end != int(p["end"]):
                return None
            if before != max(0, start - 1) or after != min(L - 1, end + 1):
                return None
            if not np.isfinite(diff):
                return None
    except (KeyError, TypeError, ValueError):
        return None
    return records


def analysis_context_skips_second_scan(analysis_context, pauses: list, total: int) -> bool:
    if not pauses:
        return True
    return context_records_for_pauses(analysis_context, pauses, total) is not None


def _finalize_analysis_arrays(states: np.ndarray, diffs: np.ndarray,
                              allocated_total: int, decoded: int,
                              tracker: _BoundaryTracker | None,
                              last_gray: np.ndarray | None, silent: bool = False):
    if decoded < len(states):
        states = states[:decoded]
        diffs = diffs[:decoded]
    L = int(decoded)
    if not silent and allocated_total > 0 and L < int(allocated_total):
        app_core.info(f"实际解码 {L} 帧 < 容器元数据 {int(allocated_total)} 帧，"
                      f"按实际长度计算上下文完整性", "pipeline")
    if tracker is not None:
        tracker.finish_with_last(L, last_gray)
        complete = tracker.skipped == 0 and L > 0
        context = _make_analysis_context(L, tracker.records, complete)
    else:
        context = _make_analysis_context(L, [], False)
    return states, diffs, context


# ===============================================================
#  主分析流程
# ===============================================================

def analyze_video_with_context(
    video_path: str,
    configs: dict,
    thresholds: dict,
    proc_res: tuple,
    batch_size: int,
    n_threads: int,
    progress_cb=None,
    decode_backend: str = DECODE_BACKEND_OPENCV,
    ffmpeg_path: str | None = None,
    match_backend: str | None = None,
    skip_identical: bool = True,
    on_stats=None,
    profile=None,
    *, confirmed_battle_ranges=None, on_source_timeline=None, auto_16x9: bool | None = None,
    cancel_event=None, capture_video_clock: bool = False, on_video_clock=None,
    detail_observer=None,
) -> tuple[np.ndarray, np.ndarray, dict]:
    """分析整片；支持已确认战斗区间（D-022）与标准 16:9 零延迟单趟因果状态机（D-025/D-028）。"""
    if cancel_event is not None and cancel_event.is_set():
        raise AnalysisCancelled()
    edges = None
    source_timeline = None
    use_auto_16x9 = False
    if confirmed_battle_ranges is not None:
        from analyzer import load_battle_icons
        ranges = battle_scope.validate_ranges(confirmed_battle_ranges)
        if tuple(proc_res) != (400, 225):
            raise ValueError('战斗按钮只在 400×225 分析尺寸通过验收')
        ffmpeg_path = gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
        source_timeline = battle_scope.require_minute_of_video(video_path, ffmpeg_path)
        # --battle-scope 调用方必须清空 'pause': []，避免编译和白算字母模板
        configs = {**configs, 'pause': [], **load_battle_icons(proc_res)}
        edges = np.asarray(ranges, dtype=np.int64).ravel()
        backend_key, chosen = DECODE_BACKEND_FFMPEG_SW, matcher_mod.BACKEND_CPU_BATCH
        compiled = matcher_mod.compile_templates(configs, proc_res)
    else:
        base_configs = configs
        if auto_16x9 is True:
            if tuple(proc_res) != (400, 225):
                raise ValueError('16:9 自动战斗暂停判定仅支持 400×225 分析尺寸')
            if not configs.get('pause'):
                raise ValueError('16:9 自动战斗暂停判定需要可用的暂停字母模板')
        if auto_16x9 is not False and tuple(proc_res) == (400, 225) and configs.get('pause'):
            wh = _probe_video_wh(video_path)
            if auto_16x9 is True or (wh is not None and app_core.is_standard_16x9(wh)):
                from analyzer import load_battle_icons
                try:
                    extra = {}
                    if 'battle_triangle' not in configs or 'battle_bars' not in configs:
                        extra.update(load_battle_icons(proc_res))
                    configs = {**configs, **extra}
                    use_auto_16x9 = True
                except (FileNotFoundError, ValueError) as exc:
                    if auto_16x9 is True:
                        raise
                    app_core.warn(f"16:9 自动判定模板不可用，回退旧字母判定：{exc}", "pipeline")
            elif wh is not None:
                app_core.warn(
                    f"素材尺寸 {wh[0]}×{wh[1]} 非标准 16:9，已自动回退为旧字母判定", "pipeline")
        if not use_auto_16x9 and ('battle_triangle' in configs or 'battle_bars' in configs):
            raise ValueError('使用战斗按钮必须明确提供已确认的战斗区间')

        if use_auto_16x9:
            try:
                compiled = matcher_mod.compile_templates(configs, proc_res)
                if not compiled.has.get('pause'):
                    raise ValueError("16:9 自动战斗暂停判定缺少可用的暂停字母模板")
            except ValueError as exc:
                if auto_16x9 is True:
                    raise
                if 'battle_triangle' in base_configs or 'battle_bars' in base_configs:
                    raise ValueError('使用战斗按钮必须明确提供已确认的战斗区间') from exc
                app_core.warn(f"16:9 自动判定模板编译失败，回退旧字母判定：{exc}", "pipeline")
                configs = base_configs
                use_auto_16x9 = False
                compiled = matcher_mod.compile_templates(configs, proc_res)
        else:
            compiled = matcher_mod.compile_templates(configs, proc_res)

        if use_auto_16x9:
            backend_key = resolve_area_decode_backend(
                decode_backend, profile=profile, ffmpeg_path=ffmpeg_path)
            chosen = resolve_auto_16x9_match_backend(match_backend)
        else:
            backend_key = resolve_decode_backend(decode_backend, profile=profile, ffmpeg_path=ffmpeg_path)
            chosen = matcher_mod.resolve_backend(match_backend, profile=profile)
    batch_size = max(1, int(batch_size))
    matcher = matcher_mod.Matcher(compiled, configs, thresholds, proc_res,
                                 backend=chosen, skip_identical=skip_identical,
                                 n_threads=n_threads)

    native_luma_req = getattr(detail_observer, "native_luma", False) is True
    allow_native_inproc = (
        edges is None
        and source_timeline is None
        and use_auto_16x9
        and tuple(proc_res) == (native_luma.LUMA_W, native_luma.LUMA_H)
        and (
            detail_observer is None
            or (
                native_luma_req
                and type(detail_observer).__name__ == "Stream"
                and type(detail_observer).__module__ == "jitter_r11"
                and "observe" not in getattr(detail_observer, "__dict__", {})
            )
        )
    )
    src = make_source(video_path, proc_res, backend_key, n_threads=n_threads,
                      ffmpeg_path=ffmpeg_path, decode_to_eof=True,
                      strict_stderr=edges is not None,
                      source_timeline=source_timeline,
                      capture_video_clock=bool(capture_video_clock or native_luma_req),
                      allow_native_luma=allow_native_inproc)
    total_alloc = max(0, int(src.total or 0))
    use_dynamic = total_alloc <= 0 or edges is not None or use_auto_16x9
    states = np.zeros(0 if use_dynamic else total_alloc, dtype=np.int8)
    diffs = np.zeros(0 if use_dynamic else total_alloc, dtype=np.float32)
    states_list: list[int] = []
    diffs_list: list[float] = []
    tracker = _BoundaryTracker()
    fsm = pause_rules.PauseFsm16x9(
        triangle_floor=float(thresholds.get('battle_triangle', pause_rules.FSM16X9_TRIANGLE_FLOOR)),
        letter_floor=float(thresholds.get('pause', pause_rules.FSM16X9_LETTER_FLOOR)),
        bars_veto=float(thresholds.get('battle_bars', pause_rules.FSM16X9_BARS_VETO)),
    ) if use_auto_16x9 else None

    def _record(f_idx: int, f_gray: np.ndarray, f_diff: float,
                f_prev: np.ndarray | None, st_val: int) -> None:
        nonlocal states, diffs
        if use_dynamic:
            states_list.append(st_val)
            diffs_list.append(f_diff)
        else:
            if f_idx >= len(states):
                new_len = max(f_idx + 1, len(states) * 2, 256)
                new_s = np.zeros(new_len, dtype=states.dtype)
                new_d = np.zeros(new_len, dtype=diffs.dtype)
                new_s[:len(states)] = states
                new_d[:len(diffs)] = diffs
                states, diffs = new_s, new_d
            states[f_idx] = st_val
            diffs[f_idx] = f_diff
        tracker.observe(f_idx, f_gray, st_val, f_prev)

    idx = 0
    prev_gray: np.ndarray | None = None
    last_gray: np.ndarray | None = None
    t_start = time.perf_counter()
    is_native = isinstance(src, native_luma.NativeLumaSource)
    supports_cancel = isinstance(src, (OpenCvGraySource, FfmpegGraySource, native_luma.NativeLumaSource))
    try:
        if detail_observer is not None:
            region = detail_observer.region
            # 模板以整批拼图匹配，改变批边界会让浮点分数跨过阈值。只限制预读。
            if native_luma_req:
                if not isinstance(src, (FfmpegGraySource, native_luma.NativeLumaSource)):
                    raise RuntimeError("原始亮度抖动标记需要 FFmpeg 软件解码后端")
                src.include_detail(region, native_luma=True)
            else:
                src.include_detail(region)
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise AnalysisCancelled()
            if is_native:
                batch_arr = src.read_batch_array(batch_size, cancel_event=cancel_event)
                n_cur = int(batch_arr.shape[0])
                if n_cur == 0:
                    break
                d = src.batch_diffs(batch_arr, prev_gray)
                sc = matcher.score_batch(batch_arr)
                fb = matcher_mod.classify_speed_from_scores(sc, compiled.has, thresholds)
                emitted = fsm.push_batch(
                    sc['battle_triangle'], sc['battle_bars'], sc['pause'], fb,
                )
                for i in range(n_cur):
                    _record(idx + i, batch_arr[i], float(d[i]),
                            prev_gray if i == 0 else batch_arr[i - 1], int(emitted[i]))
                if detail_observer is not None:
                    src.dispatch_detail(detail_observer, emitted, cancel_event=cancel_event)
                prev_gray = batch_arr[-1].copy()
                last_gray = prev_gray
                idx += n_cur
            else:
                batch = (src.read_batch(batch_size, cancel_event=cancel_event)
                         if supports_cancel else src.read_batch(batch_size))
                if not batch:
                    break
                if detail_observer is not None:
                    packets = batch
                    pw, ph = proc_res
                    batch = [item[:ph, :pw].copy() for item in packets]
                batch_arr = np.stack(batch) if len(batch) > 1 else batch[0][None, ...]
                d = batch_diffs(batch_arr, prev_gray)
                if fsm is not None:
                    sc = matcher.score_batch(batch_arr)
                    fb = matcher_mod.classify_speed_from_scores(sc, compiled.has, thresholds)
                    emitted = fsm.push_batch(
                        sc['battle_triangle'], sc['battle_bars'], sc['pause'], fb,
                    )
                    for i in range(len(batch)):
                        _record(idx + i, batch[i], float(d[i]),
                                prev_gray if i == 0 else batch[i - 1], int(emitted[i]))
                else:
                    if edges is None:
                        st = matcher.classify(batch_arr)
                    else:
                        # Only the normal-battle spans enter the matcher. Use these same states for boundaries.
                        inside = np.searchsorted(edges, np.arange(idx, idx + len(batch)), side='right') % 2 == 1
                        st = np.full(len(batch), FRAME_TYPE_NORMAL, dtype=np.int8)
                        if inside.any():
                            st[inside] = matcher.classify(batch_arr[inside])
                    for i in range(len(batch)):
                        _record(idx + i, batch[i], float(d[i]),
                                prev_gray if i == 0 else batch[i - 1], int(st[i]))
                if detail_observer is not None:
                    if native_luma_req:
                        detail_observer.timescale, ticks = src.detail_clock(idx, idx + len(packets), cancel_event)
                    for i, packet in enumerate(packets):
                        state = states_list[idx+i] if use_dynamic else int(states[idx+i])
                        field = packet[:region[3], pw:]
                        if native_luma_req:
                            detail_observer.observe(idx+i, field, state, ticks[i])
                        else:
                            detail_observer.observe(idx+i, field, state)
                    del field
                    del packets, packet
                prev_gray = batch[-1]
                last_gray = batch[-1]
                idx += len(batch)

            if progress_cb:
                # 二次扫片已不需要，解码+匹配就是全部工作量，进度直接走到 100%
                denom = max(1, total_alloc if total_alloc > 0 else idx)
                progress_cb(min(1.0, idx / denom))

        if idx == 0:
            raise RuntimeError("未能从视频读取任何有效帧")
        if edges is not None and edges[-1] > idx:
            raise ValueError(f'战斗范围终点 {edges[-1]} 超过实际解码帧数 {idx}')
        if detail_observer is not None:
            if is_native:
                src.finish_detail(detail_observer)
            if native_luma_req and source_timeline is None and src.decoded_video_clock is None:
                raise RuntimeError("抖动标记与原片时间戳未对齐，请关闭标记后重试")
            detail_observer.finish(idx)
    except BaseException:
        if detail_observer is not None and is_native:
            detail_observer.close()
        raise
    finally:
        src.close()

    elapsed = max(1e-6, time.perf_counter() - t_start)
    if on_stats:
        try:
            stats_payload = {
                "decode_backend": backend_key,
                "match_backend": chosen,
                "auto_16x9": use_auto_16x9,
                "jitter_inline": detail_observer is not None,
                "native_inproc": is_native,
                "frames": idx,
                "seconds": elapsed,
                "ms_per_frame": elapsed * 1000.0 / max(1, idx),
                "match_ms_per_frame": matcher.ms_per_frame,
                "skip_ratio": matcher.skip_ratio(),
                "matcher_stats": dict(matcher.stats),
            }
            if is_native and src.store_counts:
                stats_payload["native_store"] = dict(src.store_counts)
            on_stats(stats_payload)
        except Exception:
            pass

    if use_dynamic:
        states = np.asarray(states_list, dtype=np.int8)
        diffs = np.asarray(diffs_list, dtype=np.float32)
        allocated_total = idx
    else:
        allocated_total = total_alloc
    states, diffs, context = _finalize_analysis_arrays(
        states, diffs, max(allocated_total, idx), idx, tracker, last_gray)
    if source_timeline is not None and on_source_timeline is not None:
        on_source_timeline(source_timeline)
    if on_video_clock is not None and (cancel_event is None or not cancel_event.is_set()):
        raw_clock = getattr(src, "decoded_video_clock", None)
        if raw_clock is not None:
            try:
                on_video_clock(raw_clock)
            except Exception as exc:
                app_core.warn(f"保存解码视频时钟失败（不影响分析）：{exc}", "pipeline")
    return states, diffs, context


def analyze_video(video_path: str, configs: dict, thresholds: dict,
                  proc_res: tuple, batch_size: int, n_threads: int,
                  progress_cb=None,
                  decode_backend: str = DECODE_BACKEND_OPENCV,
                  ffmpeg_path: str | None = None) -> tuple[np.ndarray, np.ndarray]:
    states, diffs, _ = analyze_video_with_context(
        video_path, configs, thresholds, proc_res, batch_size, n_threads,
        progress_cb, decode_backend=decode_backend, ffmpeg_path=ffmpeg_path)
    return states, diffs
