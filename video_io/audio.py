"""预览音频引擎（FFmpeg PCM 解码 + Windows winmm.dll 输出 + 3B 跨暂停预热）。"""

from __future__ import annotations

from collections import deque
import contextlib
import ctypes
from dataclasses import dataclass
from math import isfinite
import os
from queue import Empty, Full, Queue
import re
import subprocess
import sys
import threading
import time
from typing import Any, Callable

import numpy as np

import app_core
from media_utils import VideoFileKey, aligned_audio_args, protected_video_read

from .common import _NO_TIMESTAMP, _NO_WINDOW, _normalize_ffmpeg_arg, video_file_key

AUDIO_PROBE_TIMEOUT_SEC = 5.0
AUDIO_SAMPLE_RATE = 48000
AUDIO_CHANNELS = 2
AUDIO_SAMPLE_WIDTH = 2
AUDIO_FRAME_BYTES = AUDIO_CHANNELS * AUDIO_SAMPLE_WIDTH
AUDIO_BYTES_PER_SEC = AUDIO_SAMPLE_RATE * AUDIO_FRAME_BYTES
AUDIO_CHUNK_MS = 20
AUDIO_CHUNK_FRAMES = AUDIO_SAMPLE_RATE * AUDIO_CHUNK_MS // 1000
AUDIO_CHUNK_BYTES = AUDIO_CHUNK_FRAMES * AUDIO_FRAME_BYTES
AUDIO_FADE_MS = 8
AUDIO_FADE_FRAMES = AUDIO_SAMPLE_RATE * AUDIO_FADE_MS // 1000
AUDIO_RING_SLOTS = 5
AUDIO_IDLE_CLOSE_SEC = 3.0
AUDIO_FAST_SKIP_MIN_SEC = 0.20
AUDIO_FAST_SKIP_MAX_SEC = 10.0
_AUDIO_SEEK_PREROLL_SEC = 1.0

WAVEFORM_SAMPLE_RATE = 4000
WAVEFORM_BIN_HZ = 50
WAVEFORM_READ_CHUNK_BYTES = 65536
WAVEFORM_MAX_DURATION_SEC = 14400.0

_ORIGIN_CACHE_LOCK = threading.Lock()
_ORIGIN_CACHE: dict[tuple[Any, str], float] = {}

_STREAM_AUDIO_RE = re.compile(r"Stream\s+#0:\d+[^\n]*:\s*Audio:")
_STREAM_VIDEO_RE = re.compile(r"Stream\s+#0:\d+[^\n]*:\s*Video:")
_START_TIME_RE = re.compile(r"Duration:\s*[^,\n]+,\s*start:\s*([-+]?\d+(?:\.\d+)?)")
_FRAMECRC_TB_RE = re.compile(r"^#tb\s+0:\s*(\d+)\s*/\s*(\d+)\s*$")
_SHOWINFO_TB_RE = re.compile(r"config in time_base:\s*(\d+)/(\d+)")
_SHOWINFO_FRAME0_RE = re.compile(r"\bn:\s*0\s+pts:\s*(\S+)\s+pts_time:(\S+)")


@dataclass(frozen=True, slots=True)
class AudioProbeInfo:
    has_audio: bool
    start_time_sec: float = 0.0
    video_start_sec: float | None = None
    ffmpeg_bin: str | None = None


@dataclass(frozen=True, slots=True)
class WaveformData:
    peaks: np.ndarray
    bin_hz: float = float(WAVEFORM_BIN_HZ)
    duration_sec: float = 0.0
    has_audio: bool = False
    status: str = "ready"
    unavailable_reason: str = ""


def _parse_video_start_sec_from_showinfo(text: str) -> float | None:
    """从 `-copyts -vf showinfo -frames:v 1` 解析首个可解码显示帧原始 PTS（秒）。"""
    m_fr = _SHOWINFO_FRAME0_RE.search(text)
    if not m_fr:
        return None
    pts_tok = m_fr.group(1).strip()
    time_tok = m_fr.group(2).strip()
    tb_s: float | None = None
    m_tb = _SHOWINFO_TB_RE.search(text)
    if m_tb:
        num, den = int(m_tb.group(1)), int(m_tb.group(2))
        if num > 0 and den > 0:
            tb_s = float(num) / float(den)
    if pts_tok not in ("N/A", "n/a", "NOPTS", ""):
        try:
            pts_val = int(pts_tok)
        except ValueError:
            pts_val = _NO_TIMESTAMP
        if pts_val != _NO_TIMESTAMP and tb_s is not None:
            sec = float(pts_val) * tb_s
            return sec if (isfinite(sec) and abs(sec) <= 1e9) else None
    if time_tok not in ("N/A", "n/a", "NOPTS", ""):
        try:
            sec = float(time_tok)
        except ValueError:
            return None
        return sec if (isfinite(sec) and abs(sec) <= 1e9) else None
    return None


def _parse_video_start_sec_from_framecrc(text: str) -> float | None:
    """从 `-copyts -f framecrc` 首几包解析首个非丢弃视频帧原始 PTS（秒）。"""
    tb_s: float | None = None
    min_pts: int | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if tb_s is None and line.startswith("#tb"):
            m = _FRAMECRC_TB_RE.match(line)
            if m:
                num, den = int(m.group(1)), int(m.group(2))
                if num > 0 and den > 0:
                    tb_s = float(num) / float(den)
            continue
        if not line.startswith("0,"):
            continue
        fields = line.split(",")
        if len(fields) < 4:
            continue
        is_discard = False
        for extra in fields[4:]:
            tok = extra.strip()
            if tok.startswith("F="):
                try:
                    if int(tok[2:].strip(), 0) & 0x4:
                        is_discard = True
                        break
                except ValueError:
                    return None
        if is_discard:
            continue
        pts_tok = fields[2].strip()
        if pts_tok in ("N/A", "n/a", "NOPTS", ""):
            return None
        try:
            pts_val = int(pts_tok)
        except ValueError:
            return None
        if pts_val == _NO_TIMESTAMP:
            return None
        if min_pts is None or pts_val < min_pts:
            min_pts = pts_val
    if tb_s is None or min_pts is None:
        return None
    sec = float(min_pts) * tb_s
    return sec if (isfinite(sec) and abs(sec) <= 1e9) else None


def clamp_volume(volume: Any, default: int = 80) -> int:
    if isinstance(volume, bool) or volume is None:
        return default
    try:
        val = float(volume)
    except (TypeError, ValueError, OverflowError):
        return default
    if not isfinite(val):
        return default
    return max(0, min(100, int(round(val))))


def volume_to_gain(volume_pct: int, muted: bool) -> float:
    if muted:
        return 0.0
    v = clamp_volume(volume_pct, default=80)
    if v <= 0:
        return 0.0
    if v >= 100:
        return 1.0
    return float((v / 100.0) ** 1.5)


def scale_pcm_s16le(
    raw: bytes,
    gain: float,
    *,
    fade_in_offset: int = -1,
    fade_frames: int = AUDIO_FADE_FRAMES,
) -> bytes:
    """软件缩放 s16le 立体声 PCM 并可选叠加 8 ms 线性淡入（不触碰系统混音器）。"""
    usable = len(raw) - (len(raw) % AUDIO_FRAME_BYTES)
    if usable <= 0:
        return b""
    if gain <= 0.0:
        return b"\x00" * usable
    n_frames = usable // AUDIO_FRAME_BYTES
    need_fade = fade_in_offset >= 0 and fade_frames > 0 and fade_in_offset < fade_frames
    if gain == 1.0 and not need_fade:
        return raw[:usable]
    arr = np.frombuffer(raw, dtype="<i2", count=n_frames * AUDIO_CHANNELS).astype(np.float32)
    arr = arr.reshape((n_frames, AUDIO_CHANNELS))
    if gain != 1.0:
        arr *= np.float32(gain)
    if need_fade:
        take = min(n_frames, fade_frames - fade_in_offset)
        ramp = np.linspace(
            (fade_in_offset + 1) / float(fade_frames),
            (fade_in_offset + take) / float(fade_frames),
            take,
            dtype=np.float32,
        )
        arr[:take] *= ramp[:, None]
    np.clip(arr, -32768.0, 32767.0, out=arr)
    return arr.astype("<i2", copy=False).tobytes()


class _AudioProcTracker:
    """线程安全的预览音频 FFmpeg 子进程追踪器（带永久关闭门闩，防止关窗/停播逃逸残留）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._procs: list[Any] = []
        self._closed = False

    @staticmethod
    def _kill_proc(proc: Any) -> None:
        if proc.poll() is not None:
            return
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            proc.kill()
        wait_fn = getattr(proc, "wait", None)
        if callable(wait_fn):
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                wait_fn(timeout=0.5)

    def register(self, proc: Any) -> bool:
        with self._lock:
            if self._closed:
                closed = True
            else:
                self._procs.append(proc)
                closed = False
        if closed:
            self._kill_proc(proc)
            return False
        return True

    def unregister(self, proc: Any) -> None:
        with self._lock:
            self._procs = [p for p in self._procs if p is not proc]

    def kill_all(self, *, permanent: bool = False) -> None:
        with self._lock:
            if permanent:
                self._closed = True
            procs = list(self._procs)
            self._procs.clear()
        for proc in procs:
            self._kill_proc(proc)

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed


def _resolve_audio_ffmpeg(ffmpeg_path: str | None) -> str | None:
    import gpu_caps

    norm = _normalize_ffmpeg_arg(ffmpeg_path)
    try:
        return gpu_caps.resolve_ffmpeg_path(norm)
    except (FileNotFoundError, OSError, ValueError):
        return None


def probe_audio_stream(
    path: str,
    ffmpeg_bin: str | None,
    tracker: _AudioProcTracker | None = None,
    *,
    timeout: float = AUDIO_PROBE_TIMEOUT_SEC,
) -> AudioProbeInfo:
    """探测音轨、容器起点和首画面。仅成功时记录工具路径，供调用者区分无声与探测失败。"""
    if not path or not ffmpeg_bin or not os.path.isfile(path):
        return AudioProbeInfo(False, 0.0)
    if tracker is not None and tracker.closed:
        return AudioProbeInfo(False, 0.0)
    cmd = [
        ffmpeg_bin,
        "-nostdin",
        "-hide_banner",
        "-copyts",
        "-i",
        path,
        "-map",
        "0:v:0?",
        "-an",
        "-sn",
        "-dn",
        "-vf",
        "showinfo",
        "-frames:v",
        "1",
        "-f",
        "null",
        "-",
    ]
    proc = None
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=_NO_WINDOW,
        )
        if tracker is not None and not tracker.register(proc):
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                proc.communicate(timeout=1.0)
            return AudioProbeInfo(False, 0.0)
        try:
            out, err = proc.communicate(timeout=max(0.5, float(timeout)))
        except subprocess.TimeoutExpired:
            _AudioProcTracker._kill_proc(proc)
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                proc.communicate(timeout=1.0)
            return AudioProbeInfo(False, 0.0)
        text = (err or b"").decode("utf-8", errors="replace")
        has_audio = bool(_STREAM_AUDIO_RE.search(text))
        start_sec = 0.0
        m = _START_TIME_RE.search(text)
        if m:
            try:
                val = float(m.group(1))
                if isfinite(val):
                    start_sec = val
            except ValueError:
                start_sec = 0.0
        video_start_sec: float | None = None
        if _STREAM_VIDEO_RE.search(text):
            video_start_sec = _parse_video_start_sec_from_showinfo(text)
        tool = ffmpeg_bin if proc.returncode == 0 and (has_audio or video_start_sec is not None) else None
        return AudioProbeInfo(has_audio, start_sec, video_start_sec, tool)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        app_core.warn(f"预览音频探测失败（静默降级）: {exc}", "audio")
        return AudioProbeInfo(False, 0.0)
    finally:
        if proc is not None:
            if tracker is not None:
                tracker.unregister(proc)
            if proc.poll() is None:
                _AudioProcTracker._kill_proc(proc)
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    proc.wait(timeout=0.5)
            for pipe_name in ("stdout", "stderr"):
                pipe = getattr(proc, pipe_name, None)
                if pipe is not None:
                    with contextlib.suppress(OSError):
                        pipe.close()


if sys.platform == "win32":
    from ctypes import wintypes as _wintypes

    _WAVE_MAPPER = 0xFFFFFFFF
    _WAVE_FORMAT_PCM = 1
    _TIME_BYTES = 0x0004
    _WHDR_DONE = 0x00000001

    class _WAVEFORMATEX(ctypes.Structure):
        _pack_ = 1
        _fields_ = [
            ("wFormatTag", _wintypes.WORD),
            ("nChannels", _wintypes.WORD),
            ("nSamplesPerSec", _wintypes.DWORD),
            ("nAvgBytesPerSec", _wintypes.DWORD),
            ("nBlockAlign", _wintypes.WORD),
            ("wBitsPerSample", _wintypes.WORD),
            ("cbSize", _wintypes.WORD),
        ]

    class _WAVEHDR(ctypes.Structure):
        _fields_ = [
            ("lpData", ctypes.c_void_p),
            ("dwBufferLength", _wintypes.DWORD),
            ("dwBytesRecorded", _wintypes.DWORD),
            ("dwUser", ctypes.c_size_t),
            ("dwFlags", _wintypes.DWORD),
            ("dwLoops", _wintypes.DWORD),
            ("lpNext", ctypes.c_void_p),
            ("reserved", ctypes.c_size_t),
        ]

    class _MMTIME(ctypes.Structure):
        _pack_ = 1
        _fields_ = [
            ("wType", _wintypes.UINT),
            ("cb", _wintypes.DWORD),
            ("pad", ctypes.c_ubyte * 4),
        ]


def _load_winmm() -> Any | None:
    if sys.platform != "win32":
        return None
    try:
        lib = ctypes.WinDLL("winmm")
        lib.waveOutGetNumDevs.argtypes = []
        lib.waveOutGetNumDevs.restype = _wintypes.UINT
        lib.waveOutOpen.argtypes = [
            ctypes.POINTER(ctypes.c_void_p),
            _wintypes.UINT,
            ctypes.POINTER(_WAVEFORMATEX),
            ctypes.c_size_t,
            ctypes.c_size_t,
            _wintypes.DWORD,
        ]
        lib.waveOutOpen.restype = _wintypes.UINT
        lib.waveOutPrepareHeader.argtypes = [ctypes.c_void_p, ctypes.POINTER(_WAVEHDR), _wintypes.UINT]
        lib.waveOutPrepareHeader.restype = _wintypes.UINT
        lib.waveOutWrite.argtypes = [ctypes.c_void_p, ctypes.POINTER(_WAVEHDR), _wintypes.UINT]
        lib.waveOutWrite.restype = _wintypes.UINT
        lib.waveOutUnprepareHeader.argtypes = [ctypes.c_void_p, ctypes.POINTER(_WAVEHDR), _wintypes.UINT]
        lib.waveOutUnprepareHeader.restype = _wintypes.UINT
        lib.waveOutReset.argtypes = [ctypes.c_void_p]
        lib.waveOutReset.restype = _wintypes.UINT
        lib.waveOutGetPosition.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MMTIME), _wintypes.UINT]
        lib.waveOutGetPosition.restype = _wintypes.UINT
        lib.waveOutClose.argtypes = [ctypes.c_void_p]
        lib.waveOutClose.restype = _wintypes.UINT
        return lib
    except (OSError, AttributeError):
        return None


class _WinMMWaveOut:
    """Windows winmm.dll 输出端：保活复用、停播 3 秒自动释放、写入异常重开、硬件时钟回读。"""

    def __init__(self, *, idle_close_sec: float = AUDIO_IDLE_CLOSE_SEC) -> None:
        self._winmm = _load_winmm()
        self._idle_close_sec = max(0.2, float(idle_close_sec))
        self._lock = threading.Lock()
        self._handle: ctypes.c_void_p | None = None
        self._inflight: list[tuple[Any, Any]] = []
        self._base_bytes: int = 0
        self._clock_valid: bool = True
        self._reset_gen: int = 0
        self._active: bool = False
        self._closed: bool = False
        self._idle_timer: threading.Timer | None = None

    @property
    def available(self) -> bool:
        return self._winmm is not None

    def has_output_device(self) -> bool:
        with self._lock:
            if self._winmm is None or self._closed:
                return False
            if self._handle is not None:
                return True
            winmm = self._winmm
        return int(winmm.waveOutGetNumDevs()) > 0

    def _cancel_idle_locked(self) -> None:
        tmr = self._idle_timer
        self._idle_timer = None
        if tmr is not None:
            tmr.cancel()

    def _schedule_idle_locked(self) -> None:
        self._cancel_idle_locked()
        if self._handle is None:
            return
        gen = self._reset_gen
        tmr = threading.Timer(self._idle_close_sec, self._on_idle_timeout, args=(gen,))
        tmr.daemon = True
        self._idle_timer = tmr
        tmr.start()

    def _on_idle_timeout(self, gen: int) -> None:
        with self._lock:
            if self._active or self._reset_gen != gen:
                return
            self._idle_timer = None
            self._close_locked()

    def _raw_pos_bytes_locked(self) -> int | None:
        if self._winmm is None or self._handle is None:
            return None
        mmt = _MMTIME(wType=_TIME_BYTES)
        rc = self._winmm.waveOutGetPosition(self._handle, ctypes.byref(mmt), ctypes.sizeof(mmt))
        if rc != 0 or mmt.wType != _TIME_BYTES:
            return None
        return int(mmt.cb)

    def _open_locked(self) -> bool:
        if self._winmm is None:
            return False
        if self._handle is not None:
            return True
        if self._winmm.waveOutGetNumDevs() <= 0:
            return False
        handle = ctypes.c_void_p()
        wfx = _WAVEFORMATEX(
            _WAVE_FORMAT_PCM,
            AUDIO_CHANNELS,
            AUDIO_SAMPLE_RATE,
            AUDIO_BYTES_PER_SEC,
            AUDIO_FRAME_BYTES,
            AUDIO_SAMPLE_WIDTH * 8,
            0,
        )
        rc = self._winmm.waveOutOpen(ctypes.byref(handle), _WAVE_MAPPER, ctypes.byref(wfx), 0, 0, 0)
        if rc != 0 or not handle.value:
            return False
        self._handle = handle
        self._inflight.clear()
        self._base_bytes = self._raw_pos_bytes_locked() or 0
        self._clock_valid = True
        return True

    def _reclaim_done_locked(self) -> None:
        if self._winmm is None or self._handle is None or not self._inflight:
            return
        keep: list[tuple[Any, Any]] = []
        for buf, hdr in self._inflight:
            if hdr.dwFlags & _WHDR_DONE:
                self._winmm.waveOutUnprepareHeader(self._handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
            else:
                keep.append((buf, hdr))
        self._inflight = keep

    def _close_locked(self) -> None:
        self._cancel_idle_locked()
        self._active = False
        if self._winmm is None or self._handle is None:
            self._inflight.clear()
            return
        h = self._handle
        self._handle = None
        with contextlib.suppress(OSError, ctypes.ArgumentError):
            self._winmm.waveOutReset(h)
        for _buf, hdr in self._inflight:
            with contextlib.suppress(OSError, ctypes.ArgumentError):
                self._winmm.waveOutUnprepareHeader(h, ctypes.byref(hdr), ctypes.sizeof(hdr))
        self._inflight.clear()
        with contextlib.suppress(OSError, ctypes.ArgumentError):
            self._winmm.waveOutClose(h)
        self._base_bytes = 0

    def open(self) -> bool:
        with self._lock:
            if self._closed:
                return False
            self._cancel_idle_locked()
            ok = self._open_locked()
            if ok:
                self._active = True
            return ok

    def reset(self, *, release_device: bool = False) -> None:
        with self._lock:
            if not release_device and not self._active and not self._inflight:
                if self._handle is None or self._idle_timer is not None:
                    return
            self._reset_gen += 1
            self._active = False
            if release_device:
                self._close_locked()
                return
            if self._winmm is None or self._handle is None:
                self._inflight.clear()
                return
            self._winmm.waveOutReset(self._handle)
            for _buf, hdr in self._inflight:
                self._winmm.waveOutUnprepareHeader(self._handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
            self._inflight.clear()
            pos = self._raw_pos_bytes_locked()
            self._base_bytes = pos if pos is not None else 0
            self._clock_valid = True
            self._schedule_idle_locked()

    def write(self, pcm_bytes: bytes, stop_event: threading.Event | None = None) -> bool:
        if not pcm_bytes or self._winmm is None:
            return False
        if stop_event is not None and stop_event.is_set():
            return False
        with self._lock:
            if self._closed or (stop_event is not None and stop_event.is_set()):
                return False
            self._cancel_idle_locked()
            if not self._open_locked():
                return False
            self._active = True
            gen = self._reset_gen
        deadline = time.perf_counter() + 0.25
        while True:
            if stop_event is not None and stop_event.is_set():
                return False
            with self._lock:
                if self._closed or self._reset_gen != gen or self._handle is None:
                    return False
                self._reclaim_done_locked()
                if len(self._inflight) < AUDIO_RING_SLOTS:
                    return self._submit_locked(pcm_bytes)
            if time.perf_counter() >= deadline:
                with self._lock:
                    if self._reset_gen == gen:
                        self._active = False
                        if self._handle is not None and not self._closed:
                            self._schedule_idle_locked()
                return False
            if stop_event is not None:
                stop_event.wait(0.004)
            else:
                time.sleep(0.004)

    def _submit_locked(self, pcm_bytes: bytes) -> bool:
        for attempt in range(2):
            if self._handle is None and not self._open_locked():
                return False
            buf = ctypes.create_string_buffer(pcm_bytes, len(pcm_bytes))
            hdr = _WAVEHDR(lpData=ctypes.cast(buf, ctypes.c_void_p), dwBufferLength=len(pcm_bytes))
            rc = self._winmm.waveOutPrepareHeader(self._handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
            if rc == 0:
                rc = self._winmm.waveOutWrite(self._handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
                if rc == 0:
                    self._inflight.append((buf, hdr))
                    return True
                self._winmm.waveOutUnprepareHeader(self._handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
            if attempt == 0:
                self._close_locked()
                self._active = True
                if not self._open_locked():
                    self._active = False
                    return False
                self._clock_valid = False
        self._active = False
        if self._handle is not None:
            self._schedule_idle_locked()
        return False

    def played_seconds(self) -> float | None:
        with self._lock:
            if not self._active or not self._clock_valid or self._handle is None:
                return None
            pos = self._raw_pos_bytes_locked()
            if pos is None:
                return None
            delta = (pos - self._base_bytes) & 0xFFFFFFFF
            return float(delta) / float(AUDIO_BYTES_PER_SEC)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._reset_gen += 1
            self._close_locked()


def _resolve_stream_origin_sec(
    path: str,
    ffmpeg_bin: str,
    tracker: _AudioProcTracker | None,
) -> float:
    """读取并缓存容器 start_time（按文件身份键隔离，避免直接构造 _PcmStream 时丢弃容器起点）。"""
    fkey = video_file_key(path)
    cache_key = (fkey, ffmpeg_bin) if fkey is not None else None
    if cache_key is not None:
        with _ORIGIN_CACHE_LOCK:
            cached = _ORIGIN_CACHE.get(cache_key)
        if cached is not None:
            return cached
    info = probe_audio_stream(path, ffmpeg_bin, tracker, timeout=3.0)
    origin = info.start_time_sec if isfinite(info.start_time_sec) else 0.0
    if cache_key is not None and info.has_audio:
        with _ORIGIN_CACHE_LOCK:
            if len(_ORIGIN_CACHE) >= 64:
                _ORIGIN_CACHE.clear()
            _ORIGIN_CACHE[cache_key] = origin
    return origin


def _preview_audio_args(target_sec: float, rate: int, video_end_sec: float | None = None) -> list[str]:
    # 预览与波形都按同一绝对时刻归零。容器的毫秒舍入抖动不应触发频繁补删采样。
    before = f"asetpts=PTS-({target_sec:.6f})/TB,atrim=start=0"
    if video_end_sec is not None and isfinite(video_end_sec) and video_end_sec > 0:
        before += f":end={float(video_end_sec):.9f}"
    return aligned_audio_args(rate, 0, 0.001, before=before)


class _PcmStream:
    """单路 FFmpeg 实时解码 48 kHz 立体声 s16le PCM 流（支持预热首缓冲、同流精准快进与原子强杀）。"""

    def __init__(
        self,
        ffmpeg_bin: str,
        path: str,
        start_sec: float,
        tracker: _AudioProcTracker,
        *,
        max_chunks: int = 24,
        origin_sec: float | None = None,
    ) -> None:
        self.start_sec = max(0.0, float(start_sec))
        self._ffmpeg_bin = ffmpeg_bin
        self._path = path
        self._tracker = tracker
        self._origin_sec: float | None = (
            float(origin_sec) if origin_sec is not None and isfinite(float(origin_sec)) else None
        )
        self._stop = threading.Event()
        self._max_chunks = max(4, int(max_chunks))
        self._q: Queue[bytes | None] = Queue(maxsize=self._max_chunks)
        self._buf_cond = threading.Condition()
        self._buf: deque[tuple[int, int, bytes]] = deque()
        self._produced_frame: int = 0
        self._delivered_frame: int = 0
        self._skip_target_frame: int = 0
        self._skip_gen: int = 0
        self._proc_lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._eof = False
        self._reader = threading.Thread(target=self._read_loop, daemon=True, name="audio-pcm-read")
        self._reader.start()

    def _put_chunk(self, chunk: bytes) -> bool:
        n_frames = len(chunk) // AUDIO_FRAME_BYTES
        if n_frames <= 0:
            return not self._stop.is_set()
        with self._buf_cond:
            while not self._stop.is_set():
                prod = self._produced_frame
                skip_to = self._skip_target_frame
                if prod + n_frames <= skip_to:
                    self._produced_frame = prod + n_frames
                    return True
                if prod < skip_to:
                    cut = (skip_to - prod) * AUDIO_FRAME_BYTES
                    chunk = chunk[cut:]
                    self._produced_frame = skip_to
                    prod = skip_to
                    n_frames = len(chunk) // AUDIO_FRAME_BYTES
                if len(self._buf) < self._max_chunks:
                    self._buf.append((self._skip_gen, prod, chunk))
                    self._produced_frame = prod + n_frames
                    self._buf_cond.notify_all()
                    return True
                self._buf_cond.wait(timeout=0.04)
        return False

    def _read_loop(self) -> None:
        if self._stop.is_set() or self._tracker.closed:
            with self._buf_cond:
                self._eof = True
                self._buf_cond.notify_all()
            return
        proc = None
        try:
            origin = self._origin_sec
            if origin is None:
                origin = _resolve_stream_origin_sec(self._path, self._ffmpeg_bin, self._tracker)
                if self._stop.is_set() or self._tracker.closed:
                    return
            target_sec = origin + self.start_sec
            pre_seek = max(0.0, self.start_sec - _AUDIO_SEEK_PREROLL_SEC)
            cmd = [
                self._ffmpeg_bin,
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-copyts",
            ]
            if pre_seek > 0.0:
                cmd.extend(["-ss", f"{pre_seek:.6f}"])
            cmd.extend([
                "-i",
                self._path,
                "-vn", "-sn", "-dn",
                *_preview_audio_args(target_sec, AUDIO_SAMPLE_RATE),
                "-ac",
                str(AUDIO_CHANNELS),
                "-ar",
                str(AUDIO_SAMPLE_RATE),
                "-f",
                "s16le",
                "pipe:1",
            ])
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=_NO_WINDOW,
            )
            with self._proc_lock:
                self._proc = proc
            if self._stop.is_set() or not self._tracker.register(proc):
                _AudioProcTracker._kill_proc(proc)
                return
            stdout = proc.stdout
            if stdout is None:
                return
            buf = bytearray()
            while not self._stop.is_set():
                with self._buf_cond:
                    skip_to = self._skip_target_frame
                    skip_delta = skip_to - self._produced_frame
                if skip_delta > 0:
                    need_bytes = skip_delta * AUDIO_FRAME_BYTES
                    if buf:
                        take = min(len(buf), need_bytes)
                        del buf[:take]
                        need_bytes -= take
                    eof_hit = False
                    while need_bytes > 0 and not self._stop.is_set():
                        part = stdout.read(min(65536, need_bytes))
                        if not part:
                            eof_hit = True
                            break
                        need_bytes -= len(part)
                    if eof_hit or self._stop.is_set():
                        break
                    with self._buf_cond:
                        self._produced_frame = skip_to
                    continue
                part = stdout.read(AUDIO_CHUNK_BYTES - len(buf))
                if not part:
                    break
                buf.extend(part)
                if len(buf) >= AUDIO_CHUNK_BYTES:
                    chunk = bytes(buf[:AUDIO_CHUNK_BYTES])
                    del buf[:AUDIO_CHUNK_BYTES]
                    if not self._put_chunk(chunk):
                        break
            if buf and not self._stop.is_set():
                usable = len(buf) - (len(buf) % AUDIO_FRAME_BYTES)
                if usable > 0:
                    self._put_chunk(bytes(buf[:usable]))
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            if not self._stop.is_set():
                app_core.warn(f"预览音频解码中断（静默降级）: {exc}", "audio")
        finally:
            with self._buf_cond:
                self._eof = True
                self._buf_cond.notify_all()
            if proc is not None:
                self._tracker.unregister(proc)
                if proc.poll() is None:
                    _AudioProcTracker._kill_proc(proc)
                    with contextlib.suppress(OSError, subprocess.SubprocessError):
                        proc.wait(timeout=0.4)
                if proc.stdout is not None:
                    with contextlib.suppress(OSError):
                        proc.stdout.close()
                with self._proc_lock:
                    if self._proc is proc:
                        self._proc = None

    def is_warming_up(self) -> bool:
        return (not self._stop.is_set()) and (not self._eof) and self._reader.is_alive()

    def has_buffered(self) -> bool:
        cond = getattr(self, "_buf_cond", None)
        if cond is None:
            return not self._q.empty()
        with cond:
            return bool(self._buf)

    def fast_forward_to(self, target_frame: int, new_gen: int, max_skip_frames: int) -> bool:
        """按绝对采样点精准前跳（零累计漂移）；若目标落后或超跨度上限返回 False。"""
        cond = getattr(self, "_buf_cond", None)
        if cond is None:
            return False
        target_f = int(target_frame)
        with cond:
            if self._stop.is_set() or target_f < self._delivered_frame:
                return False
            if (target_f - self._delivered_frame) > int(max_skip_frames):
                return False
            if self._eof and target_f >= self._produced_frame:
                return False
            while self._buf:
                _g, sf, data = self._buf[0]
                ef = sf + (len(data) // AUDIO_FRAME_BYTES)
                if ef <= target_f:
                    self._buf.popleft()
                elif sf < target_f:
                    self._buf.popleft()
                    cut = (target_f - sf) * AUDIO_FRAME_BYTES
                    self._buf.appendleft((new_gen, target_f, data[cut:]))
                    break
                else:
                    break
            if self._buf:
                self._buf = deque((new_gen, sf, d) for (_g, sf, d) in self._buf)
            if target_f > self._skip_target_frame:
                self._skip_target_frame = target_f
            self._delivered_frame = target_f
            self._skip_gen = int(new_gen)
            cond.notify_all()
            return True

    def read_chunk_with_gen(self, timeout: float = 0.05) -> tuple[int, bytes | None]:
        cond = getattr(self, "_buf_cond", None)
        if cond is None:
            return 0, self.read_chunk(timeout=timeout)
        if self._stop.is_set():
            return self._skip_gen, None
        deadline = time.perf_counter() + max(0.0, float(timeout))
        with cond:
            while True:
                if self._stop.is_set():
                    return self._skip_gen, None
                if self._buf:
                    g, sf, data = self._buf.popleft()
                    ef = sf + (len(data) // AUDIO_FRAME_BYTES)
                    if ef > self._delivered_frame:
                        self._delivered_frame = ef
                    cond.notify_all()
                    return g, data
                if self._eof:
                    return self._skip_gen, None
                rem = deadline - time.perf_counter()
                if rem <= 0.0:
                    return self._skip_gen, b""
                cond.wait(timeout=rem)

    def read_chunk(self, timeout: float = 0.05) -> bytes | None:
        if getattr(self, "_buf_cond", None) is not None:
            _g, data = self.read_chunk_with_gen(timeout=timeout)
            return data
        if self._stop.is_set():
            return None
        if self._eof:
            try:
                return self._q.get_nowait()
            except Empty:
                return None
        try:
            return self._q.get(timeout=timeout)
        except Empty:
            if self._eof:
                try:
                    return self._q.get_nowait()
                except Empty:
                    return None
            return b""

    def signal_stop_nowait(self) -> None:
        """非阻塞立即通知停止并终止子进程（不等待线程退出，供 UI/播放线程快速静音）。"""
        self._stop.set()
        cond = getattr(self, "_buf_cond", None)
        if cond is not None:
            with cond:
                cond.notify_all()
        with self._proc_lock:
            proc = self._proc
        if proc is not None and proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()

    def close(self) -> None:
        self._stop.set()
        cond = getattr(self, "_buf_cond", None)
        if cond is not None:
            with cond:
                self._buf.clear()
                cond.notify_all()
        with self._proc_lock:
            proc = self._proc
        if proc is not None:
            _AudioProcTracker._kill_proc(proc)
        while True:
            try:
                self._q.get_nowait()
            except Empty:
                break
        if self._reader.is_alive() and self._reader is not threading.current_thread():
            self._reader.join(timeout=0.3)
        if proc is not None and not self._reader.is_alive() and proc.stdout is not None:
            with contextlib.suppress(OSError):
                proc.stdout.close()


class PreviewAudioController:
    """VideoIOThread 专属预览音频控制器：异步探测、实时软件音量、2A 瞬停、3B 跨暂停预热与 0 残留销毁。"""

    def __init__(
        self,
        path: str,
        *,
        ffmpeg_path: str | None = None,
        enabled: bool = True,
        volume: int = 80,
        initial_probe_info: AudioProbeInfo | None = None,
        probe_for_video: bool = False,
        source_key: VideoFileKey | None = None,
        sink: Any | None = None,
        stream_factory: Callable[..., Any] | None = None,
        probe_fn: Callable[..., AudioProbeInfo] | None = None,
    ) -> None:
        self._path = path
        self._ffmpeg_arg = ffmpeg_path
        self._ffmpeg_bin: str | None = None
        self._tracker = _AudioProcTracker()
        self._sink = sink if sink is not None else _WinMMWaveOut()
        self._stream_factory = stream_factory if stream_factory is not None else _PcmStream
        self._probe_fn = probe_fn if probe_fn is not None else probe_audio_stream

        self._lock = threading.Lock()
        self._muted: bool = not bool(enabled)
        self._volume: int = clamp_volume(volume, default=80)
        self._probe_ready = threading.Condition(self._lock)
        self._probe_for_video = probe_for_video
        self._source_key = source_key
        self._probe_started: bool = False
        self._probe_done: bool = initial_probe_info is not None
        self._probe_info: AudioProbeInfo = (
            initial_probe_info if initial_probe_info is not None else AudioProbeInfo(False, 0.0)
        )
        if initial_probe_info is not None and initial_probe_info.has_audio and self._sink.available:
            self._ffmpeg_bin = _resolve_audio_ffmpeg(self._ffmpeg_arg)
            if self._ffmpeg_bin is None and self._stream_factory is not _PcmStream:
                self._ffmpeg_bin = self._ffmpeg_arg or "ffmpeg"
        self._probe_thread: threading.Thread | None = None

        self._active_stream: Any | None = None
        self._active_stop: threading.Event | None = None
        self._feeder: threading.Thread | None = None
        self._stream_epoch: int = 0
        self._stream_start_sec: float = 0.0
        self._stream_wrote_any: bool = False
        self._first_written_ev: threading.Event | None = None
        self._write_fail_retry_after: float = 0.0
        self._jump_gen: int = 0
        self._jump_stop_ev: threading.Event | None = None
        self._jump_hold: bool = False
        self._jump_release_ev: threading.Event = threading.Event()
        self._jump_release_ev.set()
        self._fast_skip_hits: int = 0

        self._prewarm_stream: Any | None = None
        self._prewarm_key: tuple[int, float] | None = None
        self._prewarm_hits: int = 0
        self._pending_reap: list[tuple[Any, Any, Any]] = []
        self._reap_cond = threading.Condition()
        self._reap_queue: deque[tuple[Any, Any, Any]] = deque()
        self._reap_stop: bool = False
        self._reap_thread: threading.Thread | None = None

    @property
    def probe_info(self) -> AudioProbeInfo | None:
        with self._lock:
            return self._probe_info if self._probe_done else None

    @property
    def has_audio(self) -> bool | None:
        with self._lock:
            if not self._probe_done or (not self._probe_info.ffmpeg_bin and not self._probe_info.has_audio):
                return None
            return self._probe_info.has_audio

    @property
    def start_time_sec(self) -> float:
        with self._lock:
            return self._probe_info.start_time_sec

    @property
    def video_start_sec(self) -> float | None:
        with self._lock:
            return self._probe_info.video_start_sec if self._probe_done else None

    @property
    def has_active_stream(self) -> bool:
        with self._lock:
            return bool(
                self._active_stream is not None
                and not self._muted
                and self._feeder is not None
                and self._feeder.is_alive()
            )

    @property
    def has_active_fast_skip_stream(self) -> bool:
        with self._lock:
            st = self._active_stream
            return bool(
                st is not None
                and not self._muted
                and self._feeder is not None
                and self._feeder.is_alive()
                and callable(getattr(st, "fast_forward_to", None))
            )

    @property
    def muted(self) -> bool:
        with self._lock:
            return self._muted

    @property
    def volume(self) -> int:
        with self._lock:
            return self._volume

    def set_volume(self, volume: int) -> None:
        clamped = clamp_volume(volume, default=80)
        with self._lock:
            self._volume = clamped

    def set_muted(self, muted: bool) -> None:
        want_muted = bool(muted)
        need_stop = False
        with self._lock:
            if self._muted == want_muted:
                return
            self._muted = want_muted
            if not want_muted:
                self._write_fail_retry_after = 0.0
            need_stop = want_muted and (self._active_stream is not None or self._prewarm_stream is not None)
        if need_stop:
            self.stop(release_device=False)

    def wait_for_probe(self, cancel: threading.Event) -> AudioProbeInfo | None:
        """后台消费者共用同一探测。局部取消不终止预览线程的探测。"""
        deadline = time.monotonic() + 2 * (AUDIO_PROBE_TIMEOUT_SEC + 1.0)
        with self._probe_ready:
            while not self._probe_done:
                if cancel.is_set() or self._tracker.closed:
                    return None
                if time.monotonic() >= deadline:
                    return AudioProbeInfo(False)
                self._probe_ready.wait(0.05)
            return self._probe_info

    def start_probe_async(self, on_ready_cb: Callable[[AudioProbeInfo], None] | None = None,
                          *, retry_failed: bool = False) -> None:
        with self._lock:
            if self._tracker.closed:
                return
            info = self._probe_info
            if retry_failed and self._probe_done and (
                not info.ffmpeg_bin or (info.has_audio and info.video_start_sec is None)
            ):
                self._probe_done = False
            elif self._probe_started:
                return
            self._probe_started = True
            already_done = self._probe_done
            cached_info = self._probe_info
        if already_done:
            if on_ready_cb is not None and not self._tracker.closed:
                with contextlib.suppress(RuntimeError, TypeError, ValueError, AttributeError):
                    on_ready_cb(cached_info)
            return

        def _worker() -> None:
            info = AudioProbeInfo(False, 0.0)
            ff = None
            # 预览设备不可用时，波形和缩略图仍需首画面时间。实际播放继续检查设备。
            if not self._tracker.closed and (self._probe_for_video or self._sink.available):
                ff = _resolve_audio_ffmpeg(self._ffmpeg_arg)
                if ff or self._probe_fn is not probe_audio_stream:
                    eff_ff = ff or (self._ffmpeg_arg or "ffmpeg")
                    # 首次加载失败只由共享生产者补探一次，和缩略图批次、缩放操作无关。
                    attempts = 2 if self._probe_for_video and not retry_failed else 1
                    for _ in range(attempts):
                        if self._tracker.closed:
                            return
                        try:
                            with protected_video_read(self._path, self._source_key) as source:
                                info = self._probe_fn(source, eff_ff, self._tracker)
                        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                            app_core.warn(f"媒体探测失败：{exc}", "audio")
                            info = AudioProbeInfo(False)
                        if info.ffmpeg_bin and info.video_start_sec is not None:
                            break
                    ff = eff_ff if info.has_audio else ff
            with self._probe_ready:
                self._ffmpeg_bin = ff
                self._probe_info = info
                self._probe_done = True
                self._probe_ready.notify_all()
            if on_ready_cb is not None and not self._tracker.closed:
                with contextlib.suppress(RuntimeError, TypeError, ValueError, AttributeError):
                    on_ready_cb(info)

        t = threading.Thread(target=_worker, daemon=True, name="audio-probe")
        with self._lock:
            self._probe_thread = t
        t.start()

    def _reaper_loop(self) -> None:
        while True:
            batch: list[tuple[Any, Any, Any]] = []
            with self._reap_cond:
                while not self._reap_queue and not self._reap_stop:
                    self._reap_cond.wait(timeout=0.5)
                while self._reap_queue:
                    batch.append(self._reap_queue.popleft())
                stopping = self._reap_stop and not self._reap_queue
            if batch:
                self._reap_detached(batch)
            if stopping:
                return

    def _schedule_reap(self, items: list[tuple[Any, Any, Any]]) -> None:
        async_items: list[tuple[Any, Any, Any]] = []
        sync_items: list[tuple[Any, Any, Any]] = []
        for s, pw, fdr in items:
            if s is None and pw is None and fdr is None:
                continue
            has_nowait = False
            for st in (s, pw):
                sig = getattr(st, "signal_stop_nowait", None)
                if callable(sig):
                    sig()
                    has_nowait = True
            if has_nowait:
                async_items.append((s, pw, fdr))
            else:
                sync_items.append((s, pw, fdr))
        if sync_items:
            self._reap_detached(sync_items)
        if not async_items:
            return
        fallback_sync: list[tuple[Any, Any, Any]] = []
        with self._reap_cond:
            if self._reap_stop:
                fallback_sync = async_items
            else:
                self._reap_queue.extend(async_items)
                if self._reap_thread is None or not self._reap_thread.is_alive():
                    t = threading.Thread(target=self._reaper_loop, daemon=True, name="audio-reaper")
                    self._reap_thread = t
                    t.start()
                self._reap_cond.notify_all()
        if fallback_sync:
            self._reap_detached(fallback_sync)

    def _try_fast_skip(self, media_sec: float, *, hold: bool = False) -> bool:
        """在活跃 _PcmStream 内按绝对采样点前跳（零累计漂移、零子进程重建）。"""
        seek_s = max(0.0, float(media_sec))
        old_jump_ev = None
        old_first_ev = None
        with self._lock:
            stream = self._active_stream
            feeder = self._feeder
            if (
                self._tracker.closed
                or self._muted
                or not self._sink.available
                or stream is None
                or feeder is None
                or not feeder.is_alive()
                or not callable(getattr(stream, "fast_forward_to", None))
            ):
                return False
            if self._jump_hold and abs(self._stream_start_sec - seek_s) <= 0.025:
                if not hold:
                    self._jump_hold = False
                    self._jump_release_ev.set()
                return True
            delta_from_origin = seek_s - float(stream.start_sec)
            if not isfinite(delta_from_origin) or delta_from_origin < 0.0:
                return False
            target_frame = int(round(delta_from_origin * AUDIO_SAMPLE_RATE))
            max_skip_frames = int(round(AUDIO_FAST_SKIP_MAX_SEC * AUDIO_SAMPLE_RATE))
            new_gen = self._jump_gen + 1
            if not stream.fast_forward_to(target_frame, new_gen, max_skip_frames):
                return False
            epoch = self._stream_epoch
            self._jump_gen = new_gen
            old_jump_ev = self._jump_stop_ev
            self._jump_stop_ev = threading.Event()
            old_first_ev = self._first_written_ev
            self._first_written_ev = threading.Event()
            self._stream_start_sec = float(stream.start_sec) + float(target_frame) / float(AUDIO_SAMPLE_RATE)
            self._stream_wrote_any = False
            self._jump_hold = True
            self._jump_release_ev.clear()
            self._fast_skip_hits += 1
        if old_jump_ev is not None:
            old_jump_ev.set()
        if old_first_ev is not None:
            old_first_ev.set()
        self._sink.reset(release_device=False)
        if not hold:
            with self._lock:
                if (
                    not self._tracker.closed
                    and self._stream_epoch == epoch
                    and self._jump_gen == new_gen
                ):
                    self._jump_hold = False
                    self._jump_release_ev.set()
        return True

    def prepare_fast_skip(self, target_media_sec: float) -> bool:
        """预读失手走慢跳前先静音并同流快进（挂起输出防漏音，落点后零延迟放声）。"""
        return self._try_fast_skip(target_media_sec, hold=True)

    def _start_stream(
        self,
        media_sec: float,
        *,
        target_frame_idx: int | None = None,
    ) -> bool:
        seek_sec = max(0.0, float(media_sec))
        old_stream = None
        old_stop = None
        old_jump_ev = None
        old_feeder = None
        old_first_ev = None
        stale_prewarm = None
        chosen_stream = None
        with self._lock:
            if self._tracker.closed or not self._probe_done or not self._probe_info.has_audio or not self._ffmpeg_bin:
                return False
            if self._muted or not self._sink.available:
                return False
            pw_stream = self._prewarm_stream
            pw_key = self._prewarm_key
            if pw_stream is not None and pw_key is not None:
                matched_sec = abs(pw_key[1] - seek_sec) <= 0.045
                pw_ready = bool(pw_stream.has_buffered())
                pw_warming = (not pw_ready) and bool(
                    getattr(pw_stream, "is_warming_up", lambda: False)()
                )
                if matched_sec and (pw_ready or pw_warming):
                    chosen_stream = pw_stream
                    self._prewarm_stream = None
                    self._prewarm_key = None
                    if pw_ready:
                        self._prewarm_hits += 1
                else:
                    stale_prewarm = pw_stream
                    self._prewarm_stream = None
                    self._prewarm_key = None
            old_stream = self._active_stream
            old_stop = self._active_stop
            old_jump_ev = self._jump_stop_ev
            old_feeder = self._feeder
            old_first_ev = self._first_written_ev
            self._active_stream = None
            self._active_stop = None
            self._jump_stop_ev = None
            self._feeder = None
            self._first_written_ev = None
            self._write_fail_retry_after = 0.0
            self._stream_epoch += 1
            epoch = self._stream_epoch
            self._jump_gen = 0
            self._jump_hold = False
            self._jump_release_ev.set()
            self._stream_start_sec = chosen_stream.start_sec if chosen_stream is not None else seek_sec
            self._stream_wrote_any = False
            ff = self._ffmpeg_bin
            origin_sec = self._probe_info.start_time_sec
            pending = list(self._pending_reap)
            self._pending_reap.clear()

        if old_stop is not None:
            old_stop.set()
        if old_jump_ev is not None:
            old_jump_ev.set()
        if old_first_ev is not None:
            old_first_ev.set()
        self._sink.reset(release_device=False)
        reap_batch = list(pending)
        if old_stream is not None or stale_prewarm is not None or old_feeder is not None:
            reap_batch.append((old_stream, stale_prewarm, old_feeder))
        if reap_batch:
            self._schedule_reap(reap_batch)

        if self._tracker.closed:
            if chosen_stream is not None:
                self._schedule_reap([(chosen_stream, None, None)])
            return False

        if chosen_stream is not None:
            new_stream = chosen_stream
        elif self._stream_factory is _PcmStream:
            new_stream = _PcmStream(ff, self._path, seek_sec, self._tracker, origin_sec=origin_sec)
        else:
            new_stream = self._stream_factory(ff, self._path, seek_sec, self._tracker)
        stop_ev = threading.Event()
        jump_ev = threading.Event()
        first_ev = threading.Event()
        feeder = threading.Thread(
            target=self._feeder_loop,
            args=(epoch, new_stream, stop_ev, first_ev, jump_ev),
            daemon=True,
            name="audio-feeder",
        )
        installed = False
        with self._lock:
            if not self._tracker.closed and self._stream_epoch == epoch and not self._muted:
                self._active_stream = new_stream
                self._active_stop = stop_ev
                self._jump_stop_ev = jump_ev
                self._feeder = feeder
                self._first_written_ev = first_ev
                installed = True
        if not installed:
            first_ev.set()
            self._schedule_reap([(new_stream, None, None)])
            return False
        feeder.start()
        return True

    def _feeder_loop(
        self,
        epoch: int,
        stream: Any,
        stop_ev: threading.Event,
        first_ev: threading.Event,
        jump_stop_ev: threading.Event,
    ) -> None:
        fade_offset = 0
        eof_reached = False
        local_gen = 0
        local_jump_ev = jump_stop_ev
        local_first_ev = first_ev
        read_with_gen = getattr(stream, "read_chunk_with_gen", None)
        try:
            while not stop_ev.is_set() and not self._tracker.closed:
                if callable(read_with_gen):
                    chunk_gen, raw = read_with_gen(timeout=0.05)
                else:
                    chunk_gen, raw = local_gen, stream.read_chunk(timeout=0.05)
                if raw is None:
                    eof_reached = True
                    break
                if not raw:
                    with self._lock:
                        if self._stream_epoch != epoch or self._muted:
                            break
                        if self._jump_gen != local_gen:
                            local_gen = self._jump_gen
                            local_jump_ev = self._jump_stop_ev or stop_ev
                            local_first_ev = self._first_written_ev or local_first_ev
                            fade_offset = 0
                    continue
                while True:
                    with self._lock:
                        if self._stream_epoch != epoch or self._muted or stop_ev.is_set():
                            return
                        if chunk_gen < self._jump_gen:
                            raw = b""
                            local_gen = self._jump_gen
                            local_jump_ev = self._jump_stop_ev or stop_ev
                            local_first_ev = self._first_written_ev or local_first_ev
                            fade_offset = 0
                            break
                        if self._jump_gen != local_gen:
                            local_gen = self._jump_gen
                            local_jump_ev = self._jump_stop_ev or stop_ev
                            local_first_ev = self._first_written_ev or local_first_ev
                            fade_offset = 0
                        if not self._jump_hold:
                            gain = volume_to_gain(self._volume, self._muted)
                            write_ev = local_jump_ev
                            write_first_ev = local_first_ev
                            write_gen = local_gen
                            break
                        rel_ev = self._jump_release_ev
                    rel_ev.wait(timeout=0.02)
                if not raw:
                    continue
                processed = scale_pcm_s16le(
                    raw,
                    gain,
                    fade_in_offset=fade_offset if fade_offset < AUDIO_FADE_FRAMES else -1,
                )
                fade_offset += len(processed) // AUDIO_FRAME_BYTES
                if not processed:
                    continue
                if not self._sink.write(processed, write_ev):
                    with self._lock:
                        if (
                            self._stream_epoch == epoch
                            and not stop_ev.is_set()
                            and not self._muted
                            and self._jump_gen != write_gen
                        ):
                            local_gen = self._jump_gen
                            local_jump_ev = self._jump_stop_ev or stop_ev
                            local_first_ev = self._first_written_ev or local_first_ev
                            fade_offset = 0
                            continue
                    break
                with self._lock:
                    if self._stream_epoch == epoch and self._jump_gen == write_gen:
                        self._stream_wrote_any = True
                        write_first_ev.set()
        except Exception as exc:
            if not stop_ev.is_set() and not self._tracker.closed:
                app_core.warn(f"预览音频喂流异常（静默降级）: {exc}", "audio")
        finally:
            first_ev.set()
            local_first_ev.set()
            with self._lock:
                if self._stream_epoch == epoch:
                    if self._first_written_ev is not None:
                        self._first_written_ev.set()
                    self._stream_wrote_any = False
                    self._jump_hold = False
                    self._jump_release_ev.set()
                    if not eof_reached:
                        self._active_stream = None
                        self._active_stop = None
                        self._jump_stop_ev = None
                        self._feeder = None
                        self._first_written_ev = None
                        if not stop_ev.is_set() and not self._tracker.closed:
                            self._write_fail_retry_after = time.monotonic() + 1.0
            stream.close()

    def _sink_has_output_device(self) -> bool:
        check = getattr(self._sink, "has_output_device", None)
        return True if not callable(check) else bool(check())

    def sync_playback(
        self,
        should_sound: bool,
        media_sec: float,
        *,
        jumped: bool = False,
        target_frame_idx: int | None = None,
    ) -> bool:
        with self._lock:
            if self._tracker.closed or not self._sink.available or not self._probe_done or not self._probe_info.has_audio:
                return False
            want = bool(should_sound) and not self._muted
            active = self._active_stream is not None
            has_pw = self._prewarm_stream is not None
            retry_after = self._write_fail_retry_after
            jump_hold = self._jump_hold
        if not want:
            if active or has_pw:
                self.stop(release_device=False)
            return False
        if active and not jumped and not jump_hold:
            return False
        if not active and not jumped and retry_after > 0.0 and time.monotonic() < retry_after:
            return False
        if not self._sink_has_output_device():
            if active or has_pw:
                self.stop(release_device=False)
            with self._lock:
                if not self._tracker.closed:
                    self._write_fail_retry_after = time.monotonic() + 2.0
            return False
        if (jumped or jump_hold) and active and self._try_fast_skip(media_sec, hold=False):
            return True
        return self._start_stream(media_sec, target_frame_idx=target_frame_idx)

    def wait_stream_ready(
        self,
        timeout_s: float = 0.35,
        cancel_check: Callable[[], bool] | None = None,
    ) -> bool:
        """等待当前音频流写入首块 PCM（可按 cancel_check 中断，失败/EOF/静音立即放行）。"""
        with self._lock:
            if self._tracker.closed or self._muted or self._active_stream is None:
                return False
            if self._stream_wrote_any:
                return True
            ev = self._first_written_ev
            epoch = self._stream_epoch
        if ev is None:
            return False
        deadline = time.perf_counter() + max(0.0, float(timeout_s))
        while True:
            if ev.is_set():
                with self._lock:
                    return self._stream_epoch == epoch and self._stream_wrote_any
            if cancel_check is not None and cancel_check():
                return False
            rem = deadline - time.perf_counter()
            if rem <= 0.0:
                return False
            ev.wait(timeout=min(0.005, rem))

    def prewarm_for(self, target_frame_idx: int, media_sec: float) -> None:
        seek_sec = max(0.0, float(media_sec))
        with self._lock:
            if (
                self._tracker.closed
                or not self._sink.available
                or not self._probe_done
                or not self._probe_info.has_audio
                or not self._ffmpeg_bin
                or self._muted
            ):
                return
            if (
                self._prewarm_stream is None
                and self._write_fail_retry_after > 0.0
                and time.monotonic() < self._write_fail_retry_after
            ):
                return
        if not self._sink_has_output_device():
            self.clear_prewarm()
            with self._lock:
                if not self._tracker.closed:
                    self._write_fail_retry_after = time.monotonic() + 2.0
            return
        stale = None
        with self._lock:
            if (
                self._tracker.closed
                or not self._sink.available
                or not self._probe_done
                or not self._probe_info.has_audio
                or not self._ffmpeg_bin
                or self._muted
            ):
                return
            if (
                self._prewarm_key is not None
                and self._prewarm_key[0] == target_frame_idx
                and abs(self._prewarm_key[1] - seek_sec) <= 0.045
            ):
                return
            stale = self._prewarm_stream
            self._prewarm_stream = None
            self._prewarm_key = None
            epoch = self._stream_epoch
            ff = self._ffmpeg_bin
            origin_sec = self._probe_info.start_time_sec
        if stale is not None:
            self._schedule_reap([(None, stale, None)])
        if self._tracker.closed:
            return
        if self._stream_factory is _PcmStream:
            pw = _PcmStream(ff, self._path, seek_sec, self._tracker, max_chunks=8, origin_sec=origin_sec)
        else:
            pw = self._stream_factory(ff, self._path, seek_sec, self._tracker, max_chunks=8)
        replaced = None
        with self._lock:
            if self._tracker.closed or self._muted or self._stream_epoch != epoch:
                keep = False
            else:
                replaced = self._prewarm_stream
                self._prewarm_stream = pw
                self._prewarm_key = (int(target_frame_idx), seek_sec)
                keep = True
        if replaced is not None:
            self._schedule_reap([(None, replaced, None)])
        if not keep:
            self._schedule_reap([(None, pw, None)])

    def clear_prewarm(self) -> None:
        with self._lock:
            stale = self._prewarm_stream
            self._prewarm_stream = None
            self._prewarm_key = None
        if stale is not None:
            self._schedule_reap([(None, stale, None)])

    def audio_clock_sec(self) -> float | None:
        with self._lock:
            if self._active_stream is None or not self._stream_wrote_any or self._muted:
                return None
            base = self._stream_start_sec
        played = self._sink.played_seconds()
        if played is None or played <= 0.0:
            return None
        return base + played

    def stop_active_keep_prewarm(self) -> None:
        """停止当前播放流但保留 3B 预热流（用于慢速跨暂停/加速跳转防漏音）。"""
        with self._lock:
            if self._active_stream is None and self._feeder is None:
                return
            self._stream_epoch += 1
            self._stream_wrote_any = False
            self._write_fail_retry_after = 0.0
            old_stream = self._active_stream
            old_stop = self._active_stop
            old_jump_ev = self._jump_stop_ev
            old_feeder = self._feeder
            old_first_ev = self._first_written_ev
            self._active_stream = None
            self._active_stop = None
            self._jump_stop_ev = None
            self._feeder = None
            self._first_written_ev = None
            self._jump_hold = False
            self._jump_release_ev.set()
        if old_stop is not None:
            old_stop.set()
        if old_jump_ev is not None:
            old_jump_ev.set()
        if old_first_ev is not None:
            old_first_ev.set()
        self._sink.reset(release_device=False)
        self._schedule_reap([(old_stream, None, old_feeder)])

    @staticmethod
    def _reap_detached(items: list[tuple[Any, Any, Any]]) -> None:
        cur_thr = threading.current_thread()
        for s, pw, fdr in items:
            if s is not None:
                s.close()
            if pw is not None:
                pw.close()
            if fdr is not None and fdr.is_alive() and fdr is not cur_thr:
                fdr.join(timeout=0.15)

    def stop_fast(self) -> None:
        """非阻塞快速静音（供 UI 主线程 send() 调用，零 join 阻塞，子进程和线程由后台回收）。"""
        with self._lock:
            if (
                self._active_stream is None
                and self._feeder is None
                and self._prewarm_stream is None
                and not self._stream_wrote_any
            ):
                return
            self._stream_epoch += 1
            self._stream_wrote_any = False
            self._write_fail_retry_after = 0.0
            old_stream = self._active_stream
            old_stop = self._active_stop
            old_jump_ev = self._jump_stop_ev
            old_feeder = self._feeder
            old_first_ev = self._first_written_ev
            old_pw = self._prewarm_stream
            self._active_stream = None
            self._active_stop = None
            self._jump_stop_ev = None
            self._feeder = None
            self._first_written_ev = None
            self._prewarm_stream = None
            self._prewarm_key = None
            self._jump_hold = False
            self._jump_release_ev.set()
            if old_stream is not None or old_pw is not None or old_feeder is not None:
                self._pending_reap.append((old_stream, old_pw, old_feeder))
        if old_stop is not None:
            old_stop.set()
        if old_jump_ev is not None:
            old_jump_ev.set()
        if old_first_ev is not None:
            old_first_ev.set()
        self._sink.reset(release_device=False)
        for st in (old_stream, old_pw):
            if st is not None:
                sig = getattr(st, "signal_stop_nowait", None)
                if callable(sig):
                    sig()

    def stop(self, *, release_device: bool = False) -> None:
        with self._lock:
            self._stream_epoch += 1
            self._stream_wrote_any = False
            self._write_fail_retry_after = 0.0
            old_stream = self._active_stream
            old_stop = self._active_stop
            old_jump_ev = self._jump_stop_ev
            old_feeder = self._feeder
            old_first_ev = self._first_written_ev
            old_pw = self._prewarm_stream
            self._active_stream = None
            self._active_stop = None
            self._jump_stop_ev = None
            self._feeder = None
            self._first_written_ev = None
            self._prewarm_stream = None
            self._prewarm_key = None
            self._jump_hold = False
            self._jump_release_ev.set()
            pending = list(self._pending_reap)
            self._pending_reap.clear()
        if old_stop is not None:
            old_stop.set()
        if old_jump_ev is not None:
            old_jump_ev.set()
        if old_first_ev is not None:
            old_first_ev.set()
        self._sink.reset(release_device=release_device)
        reap_batch = list(pending)
        if old_stream is not None or old_pw is not None or old_feeder is not None:
            reap_batch.append((old_stream, old_pw, old_feeder))
        if release_device:
            self._reap_detached(reap_batch)
        elif reap_batch:
            self._schedule_reap(reap_batch)

    def shutdown(self) -> None:
        self._tracker.kill_all(permanent=True)
        self.stop(release_device=True)
        leftover: list[tuple[Any, Any, Any]] = []
        with self._reap_cond:
            self._reap_stop = True
            self._reap_cond.notify_all()
            rt = self._reap_thread
        if rt is not None and rt.is_alive() and rt is not threading.current_thread():
            rt.join(timeout=1.0)
        with self._reap_cond:
            while self._reap_queue:
                leftover.append(self._reap_queue.popleft())
            if rt is not None and not rt.is_alive():
                self._reap_thread = None
        if leftover:
            self._reap_detached(leftover)
        self._sink.close()
        with self._lock:
            pt = self._probe_thread
        if pt is not None and pt.is_alive() and pt is not threading.current_thread():
            pt.join(timeout=0.3)


def _normalize_waveform_peaks(raw_peaks: np.ndarray) -> np.ndarray:
    """将 s16le 绝对峰值数组按 99.5% 分位归一化到 uint8（抗单点爆音压扁全局）。"""
    if raw_peaks.size == 0:
        return np.empty(0, dtype=np.uint8)
    max_val = int(raw_peaks.max())
    if max_val <= 0:
        return np.zeros(raw_peaks.size, dtype=np.uint8)
    if max_val < 32:
        ref = 32768.0
    else:
        ref = float(np.percentile(raw_peaks, 99.5))
        if not isfinite(ref) or ref <= 0.0:
            nz = raw_peaks[raw_peaks > 0]
            ref = float(np.percentile(nz, 99.0)) if nz.size else float(max_val)
        ref = max(ref, 32.0)
    scaled = np.rint((raw_peaks.astype(np.float32) / np.float32(ref)) * np.float32(255.0))
    return np.clip(scaled, 0.0, 255.0).astype(np.uint8)


def extract_audio_waveform(
    path: str,
    ffmpeg_bin: str | None = None,
    *,
    cancel_event: threading.Event | None = None,
    tracker: Any | None = None,
    audio_probe_info: AudioProbeInfo | None = None,
    sample_rate: int = WAVEFORM_SAMPLE_RATE,
    bin_hz: int = WAVEFORM_BIN_HZ,
    max_duration_sec: float = WAVEFORM_MAX_DURATION_SEC,
    video_end_sec: float | None = None,
) -> WaveformData | None:
    """独立只读后台抽样单声道音频峰值包络（不干扰预览放音与导出，取消返回 None）。"""
    def _is_cancelled() -> bool:
        return bool(
            (cancel_event is not None and cancel_event.is_set())
            or (tracker is not None and bool(getattr(tracker, "closed", False)))
        )

    sr = max(800, int(sample_rate))
    hz = max(1, min(sr, int(bin_hz)))
    samples_per_bin = max(1, sr // hz)
    eff_bin_hz = float(sr) / float(samples_per_bin)
    empty = np.empty(0, dtype=np.uint8)

    if _is_cancelled():
        return None
    if not path or not os.path.isfile(path):
        return WaveformData(peaks=empty, bin_hz=eff_bin_hz, duration_sec=0.0, has_audio=False, status="unavailable")

    ff_bin = ffmpeg_bin if (ffmpeg_bin and os.path.isfile(ffmpeg_bin)) else _resolve_audio_ffmpeg(ffmpeg_bin)
    if not ff_bin:
        return WaveformData(peaks=empty, bin_hz=eff_bin_hz, duration_sec=0.0, has_audio=False, status="unavailable")

    probe_info = audio_probe_info
    if probe_info is None:
        probe_info = probe_audio_stream(path, ff_bin, tracker)
    if _is_cancelled():
        return None
    if not probe_info.ffmpeg_bin:
        return WaveformData(peaks=empty, bin_hz=eff_bin_hz, status="unavailable")
    if not probe_info.has_audio:
        return WaveformData(peaks=empty, bin_hz=eff_bin_hz, duration_sec=0.0, has_audio=False, status="no_audio")

    try:
        cap_sec = float(max_duration_sec)
    except (TypeError, ValueError, OverflowError):
        cap_sec = WAVEFORM_MAX_DURATION_SEC
    if not isfinite(cap_sec) or cap_sec <= 0.0:
        cap_sec = WAVEFORM_MAX_DURATION_SEC
    cap_sec = max(1.0, min(cap_sec, WAVEFORM_MAX_DURATION_SEC))
    max_samples = int(cap_sec * sr) + samples_per_bin

    # -copyts 保留原始时间戳。首画面未知时不给用户展示可能错位的波形。
    origin = probe_info.video_start_sec
    if origin is None or not isfinite(origin):
        return WaveformData(peaks=empty, bin_hz=eff_bin_hz, has_audio=True, status="unavailable")
    cmd = [
        ff_bin,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-copyts",
        "-i",
        path,
        "-vn", "-sn", "-dn",
        *_preview_audio_args(origin, sr, video_end_sec),
        "-ac",
        "1",
        "-ar",
        str(sr),
        "-t",
        f"{cap_sec:.3f}",
        "-f",
        "s16le",
        "pipe:1",
    ]

    bin_bytes = samples_per_bin * 2
    peak_chunks: list[np.ndarray] = []
    tail = bytearray()
    total_samples = 0
    proc = None
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=_NO_WINDOW,
        )
        if _is_cancelled() or (tracker is not None and not tracker.register(proc)):
            _AudioProcTracker._kill_proc(proc)
            return None
        stdout = proc.stdout
        if stdout is None:
            return WaveformData(peaks=empty, bin_hz=eff_bin_hz, duration_sec=0.0, has_audio=True, status="unavailable")

        while not _is_cancelled():
            chunk = stdout.read(WAVEFORM_READ_CHUNK_BYTES)
            if not chunk:
                break
            if _is_cancelled():
                return None
            rem_bytes = max(0, (max_samples - total_samples) * 2 - len(tail))
            if rem_bytes <= 0:
                break
            if len(chunk) > rem_bytes:
                chunk = chunk[:rem_bytes]
            buf = bytes(tail) + chunk if tail else chunk
            n_bins = len(buf) // bin_bytes
            if n_bins > 0:
                used = n_bins * bin_bytes
                arr = np.frombuffer(buf, dtype="<i2", count=n_bins * samples_per_bin)
                arr_2d = arr.astype(np.int32).reshape((n_bins, samples_per_bin))
                peak_chunks.append(np.abs(arr_2d).max(axis=1).astype(np.uint16))
                total_samples += n_bins * samples_per_bin
                tail = bytearray(buf[used:])
            else:
                tail = bytearray(buf)
            if total_samples >= max_samples:
                break

        if _is_cancelled():
            return None

        rem_samples = min(len(tail) // 2, max(0, max_samples - total_samples))
        if rem_samples > 0:
            arr_rem = np.frombuffer(tail, dtype="<i2", count=rem_samples).astype(np.int32)
            peak_chunks.append(np.array([int(np.abs(arr_rem).max())], dtype=np.uint16))
            total_samples += rem_samples

        if total_samples >= max_samples and proc.poll() is None:
            _AudioProcTracker._kill_proc(proc)
        else:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                proc.wait(timeout=2.0)

        if _is_cancelled():
            return None
        if total_samples < max_samples and proc.returncode != 0:
            return WaveformData(peaks=empty, bin_hz=eff_bin_hz, has_audio=True, status="unavailable")
        if not peak_chunks:
            return WaveformData(peaks=empty, bin_hz=eff_bin_hz, duration_sec=0.0, has_audio=True, status="ready")

        raw_peaks = np.concatenate(peak_chunks)
        peaks = _normalize_waveform_peaks(raw_peaks)
        return WaveformData(
            peaks=peaks,
            bin_hz=eff_bin_hz,
            duration_sec=float(total_samples) / float(sr),
            has_audio=True,
            status="ready",
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        if _is_cancelled():
            return None
        app_core.warn(f"音频波形提取失败（静默降级）: {exc}", "audio")
        return WaveformData(peaks=empty, bin_hz=eff_bin_hz, duration_sec=0.0, has_audio=True, status="unavailable")
    finally:
        if proc is not None:
            if tracker is not None:
                tracker.unregister(proc)
            if proc.poll() is None:
                _AudioProcTracker._kill_proc(proc)
            if proc.stdout is not None:
                with contextlib.suppress(OSError):
                    proc.stdout.close()
