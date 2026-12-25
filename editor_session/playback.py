# editor_session/playback.py —— 视频加载、PTS/精确时钟缓存、码率探测与预览回放控制

from __future__ import annotations

from queue import Empty, Queue
from typing import Any, Callable
from math import isfinite
import concurrent.futures
import contextlib
import os
import re
import subprocess
import threading

import cv2
import numpy as np

from frame_types import FRAME_TYPE_0_2X
from video_io import (
    CMD_PLAY,
    CMD_SEEK_LATEST,
    CMD_SET_TOTAL,
    CMD_SOURCE_TIMELINE,
    CMD_STOP,
    PreviewPtsIndex,
    VideoFileKey,
    AudioProbeInfo,
    VideoIOThread,
    WAVEFORM_MAX_DURATION_SEC,
    WaveformData,
    extract_audio_waveform,
    _normalize_ffmpeg_arg,
    video_file_key,
)
import app_core
from source_guard import SourceGuardError
from media_utils import (
    protected_video_read,
    sanitize_cv_fps,
    sanitize_cv_total_frames,
    video_start_offset_sec as _audio_probe_seek_offset_sec,
)

from .models import _UNSET, _resolve_hook
from .segments import compute_skip_segs


_THUMB_COUNT = 16
_THUMB_VIEWPORT_MAX = 24
_THUMB_W = 128
_THUMB_H = 72
_THUMB_WORKERS = 4
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
_VIDEO_SEEK_OFFSET_CACHE: dict[tuple[Any, str], tuple[float, float]] = {}
_VIDEO_SEEK_OFFSET_LOCK = threading.Lock()
_VIDEO_SEEK_OFFSET_CACHE_MAX = 32


def _norm_ffmpeg_cache_key(ffmpeg_path: str | None) -> str:
    raw = str(ffmpeg_path or "").strip()
    if not raw:
        return ""
    return os.path.normcase(os.path.abspath(raw))


def _video_seek_timing(
    ffmpeg_bin: str | None,
    path: str,
    tracker: Any = None,
) -> tuple[float, float | None]:
    """返回首显示帧距容器起点的秒数及其在 -copyts 时间轴上的绝对秒数。"""
    if not path or not os.path.isfile(path) or not ffmpeg_bin:
        return 0.0, None
    vkey = video_file_key(path)
    ckey = (vkey, _norm_ffmpeg_cache_key(ffmpeg_bin)) if vkey is not None else None
    if ckey is not None:
        with _VIDEO_SEEK_OFFSET_LOCK:
            cached = _VIDEO_SEEK_OFFSET_CACHE.get(ckey)
        if cached is not None:
            return cached
    timing = (0.0, None)
    try:
        from video_io.audio import probe_audio_stream

        info = (
            probe_audio_stream(path, ffmpeg_bin, tracker=tracker)
            if tracker is not None
            else probe_audio_stream(path, ffmpeg_bin)
        )
        if _norm_ffmpeg_cache_key(info.ffmpeg_bin) != _norm_ffmpeg_cache_key(ffmpeg_bin):
            return timing
        parsed = _audio_probe_seek_offset_sec(info)
        if parsed is not None:
            timing = (parsed, float(info.video_start_sec))
    except Exception:
        return timing
    if timing[1] is not None and ckey is not None:
        with _VIDEO_SEEK_OFFSET_LOCK:
            if len(_VIDEO_SEEK_OFFSET_CACHE) >= _VIDEO_SEEK_OFFSET_CACHE_MAX and ckey not in _VIDEO_SEEK_OFFSET_CACHE:
                _VIDEO_SEEK_OFFSET_CACHE.pop(next(iter(_VIDEO_SEEK_OFFSET_CACHE)), None)
            _VIDEO_SEEK_OFFSET_CACHE[ckey] = timing
    return timing


def _video_seek_offset_sec(ffmpeg_bin, path, tracker=None) -> float:
    return _video_seek_timing(ffmpeg_bin, path, tracker)[0]


class _ThumbProcTracker:
    """线程安全的缩略图抽帧子进程追踪器（带关闭门闩防并发逃逸）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._procs: list[Any] = []
        self._closed: bool = False

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    @staticmethod
    def _kill_proc(proc: Any) -> None:
        if proc.poll() is not None:
            return
        try:
            proc.kill()
        except (OSError, subprocess.SubprocessError) as exc:
            app_core.warn(f"终止缩略图子进程异常: {exc}", "preview")
            return
        wait_fn = getattr(proc, "wait", None)
        if callable(wait_fn):
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                wait_fn(timeout=0.5)

    @classmethod
    def _kill_procs(cls, procs: list[Any]) -> None:
        live: list[Any] = []
        for proc in procs:
            if proc.poll() is not None:
                continue
            try:
                proc.kill()
            except (OSError, subprocess.SubprocessError) as exc:
                app_core.warn(f"终止缩略图子进程异常: {exc}", "preview")
                continue
            live.append(proc)
        for proc in live:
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

    def close(self) -> list[Any]:
        """原子设置关闭门闩并取出已登记子进程（零阻塞，安全用于 GUI 线程）。"""
        with self._lock:
            self._closed = True
            procs = list(self._procs)
            self._procs.clear()
        return procs

    def kill_all(self) -> None:
        self._kill_procs(self.close())


def _extract_single_thumbnail(
    ffmpeg_bin: str,
    path: str,
    ts_sec: float,
    cancel_event: threading.Event,
    tracker: _ThumbProcTracker,
    width: int = _THUMB_W,
    height: int = _THUMB_H,
    *,
    fast_nokey: bool = True,
    seek_offset_sec: float | None = None,
    video_start_sec: float | None = None,
) -> np.ndarray | None:
    """使用 ffmpeg 快速抽取单张 RGB24 缩略图（fast_nokey=True 优先关键帧并在空结果时精确回退）。"""
    import math as _math

    expected = width * height * 3
    vf = f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height}"
    if seek_offset_sec is None:
        off_sec, video_start_sec = _video_seek_timing(ffmpeg_bin, path, tracker=tracker)
    else:
        try:
            off_val = float(seek_offset_sec)
            off_sec = max(0.0, off_val) if _math.isfinite(off_val) else 0.0
        except (TypeError, ValueError, OverflowError):
            off_sec = 0.0
    seek_ts = max(0.0, max(0.0, float(ts_sec)) + off_sec)

    def _precise() -> np.ndarray | None:
        images = []
        _extract_precise_frames(ffmpeg_bin, path, [(0, ts_sec)], cancel_event, tracker,
                                lambda _, rgb: images.append(rgb), width, height, off_sec, video_start_sec)
        return images[0] if images else None

    ext_low = os.path.splitext(path)[1].casefold()
    if (
        not fast_nokey
        or video_start_sec is None
        or (ext_low in (".mkv", ".webm") and abs(float(video_start_sec)) > 0.5)
    ):
        return _precise()

    def _run_keyframe() -> np.ndarray | None:
        if cancel_event.is_set():
            return None
        cmd = [
            ffmpeg_bin,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
        ]
        cmd.extend(["-noaccurate_seek", "-ss", f"{seek_ts:.6f}", "-skip_frame", "nokey"])
        cmd.extend([
            "-i",
            path,
            "-map",
            "0:v:0",
            "-an",
            "-sn",
            "-dn",
            "-frames:v",
            "1",
            "-vf",
            vf,
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "pipe:1",
        ])
        proc = None
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=_NO_WINDOW,
            )
            if not tracker.register(proc):
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    proc.communicate(timeout=1.0)
                return None
            try:
                raw, _ = proc.communicate(timeout=8.0)
            except subprocess.TimeoutExpired:
                tracker._kill_proc(proc)
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    proc.communicate(timeout=1.0)
                return None
            if cancel_event.is_set() or proc.returncode != 0 or not raw or len(raw) < expected:
                return None
            return np.frombuffer(raw[:expected], dtype=np.uint8).reshape((height, width, 3)).copy()
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            app_core.warn(f"抽取时间轴缩略图失败: {exc}", "preview")
            return None
        finally:
            if proc is not None:
                tracker.unregister(proc)
                if proc.poll() is None:
                    tracker._kill_proc(proc)
                    with contextlib.suppress(OSError, subprocess.SubprocessError):
                        proc.wait(timeout=1.0)
                if proc.stdout is not None:
                    with contextlib.suppress(OSError):
                        proc.stdout.close()

    img = _run_keyframe()
    if img is None and not cancel_event.is_set():
        img = _precise()
    return img


def _read_exact_bytes(stream: Any, size: int, cancel_event: threading.Event) -> bytes | None:
    chunks: list[bytes] = []
    got = 0
    while got < size:
        if cancel_event.is_set():
            return None
        part = stream.read(size - got)
        if not part:
            return None
        chunks.append(part)
        got += len(part)
    return chunks[0] if len(chunks) == 1 else b"".join(chunks)


def _extract_precise_thumbnail_sweep(
    ffmpeg_bin: str,
    path: str,
    targets: list[tuple[int, float]],
    cancel_event: threading.Event,
    tracker: _ThumbProcTracker,
    on_frame: Any,
    width: int = _THUMB_W,
    height: int = _THUMB_H,
    *,
    seek_offset_sec: float | None = None,
    video_start_sec: float | None = None,
) -> set[int]:
    """超高倍精确放大时用单进程 FFmpeg 顺序连扫连续区间并流式交付帧，避免多进程重复解码。"""
    import math as _math

    if len(targets) < 2 or cancel_event.is_set():
        return set()
    ordered = sorted(targets, key=lambda item: item[1])
    t0_sec = max(0.0, float(ordered[0][1]))
    span = max(0.0, float(ordered[-1][1]) - t0_sec)
    if span > 45.0:
        return set()
    if seek_offset_sec is None:
        off_sec, video_start_sec = _video_seek_timing(ffmpeg_bin, path, tracker=tracker)
    else:
        try:
            off_val = float(seek_offset_sec)
            off_sec = max(0.0, off_val) if _math.isfinite(off_val) else 0.0
        except (TypeError, ValueError, OverflowError):
            off_sec = 0.0
    return _extract_precise_frames(ffmpeg_bin, path, ordered, cancel_event, tracker,
                                   on_frame, width, height, off_sec, video_start_sec)


_THUMB_PTS = re.compile(rb"\bn:\s*\d+\s+pts:\s*(\S+)")
_THUMB_BAD_PTS = object()


def _extract_precise_frames(ffmpeg_bin, path, targets, cancel_event, tracker,
                            on_frame, width, height, offset, video_start=None):
    # 目标相对于视频首显示帧。仅选择视频轨时 FFmpeg 的容器归零点会因封装而异。
    wanted = [(key, round(max(0.0, sec) * 1_000_000)) for key, sec in targets]
    anchor = max(0.0, wanted[0][1] / 1_000_000 + offset - 2.0)
    if video_start is None:
        anchor = 0.0
    delivered = set()
    for seek in ([anchor, 0.0] if anchor else [0.0]):
        if cancel_event.is_set() or tracker.closed:
            break
        # 变分辨率会让 FFmpeg 重建滤镜，STARTPTS 随之重置。整次扫描共用一个原点。
        origin = round(video_start * 1_000_000) if seek else None
        vf = ("settb=AVTB,"
              f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},showinfo=checksum=0")
        cmd = [ffmpeg_bin, "-nostdin", "-hide_banner", "-nostats", "-loglevel", "info", "-copyts"]
        if seek:
            cmd += ["-ss", f"{seek:.6f}"]
        cmd += ["-i", path, "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", vf,
                "-fps_mode", "passthrough", "-threads:v", "1",
                "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]
        proc = None
        watchdog = None
        reader = None
        stamps = Queue()

        def read_stamps(stream):
            try:
                for line in stream:
                    if line.startswith(b"[Parsed_showinfo") and (match := _THUMB_PTS.search(line)):
                        try:
                            stamps.put(int(match[1]))
                        except ValueError:
                            stamps.put(_THUMB_BAD_PTS)
                            return
            finally:
                stamps.put(None)

        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, creationflags=_NO_WINDOW)
            if not tracker.register(proc):
                break
            watchdog = threading.Timer(15.0, tracker._kill_proc, args=(proc,))
            watchdog.daemon = True
            watchdog.start()
            reader = threading.Thread(target=read_stamps, args=(proc.stderr,), daemon=True)
            reader.start()
            next_target = 0
            previous = None
            while next_target < len(wanted) and not cancel_event.is_set():
                raw = _read_exact_bytes(proc.stdout, width * height * 3, cancel_event)
                if cancel_event.is_set():
                    break
                if raw is None and (previous is None or proc.wait(timeout=1.0) != 0):
                    break
                if raw is not None:
                    tick = None
                    while not cancel_event.is_set():
                        try:
                            tick = stamps.get(timeout=0.1)
                            break
                        except Empty:
                            if not reader.is_alive():
                                try:
                                    tick = stamps.get_nowait()
                                except Empty:
                                    tick = None
                                break
                    if cancel_event.is_set() or tick is None or tick is _THUMB_BAD_PTS:
                        break
                else:
                    tick = float('inf')
                if origin is None:
                    origin = tick
                tick -= origin
                if previous is None and seek and tick > wanted[0][1] + 1:
                    # 无索引 TS 可能跳到后一个 GOP，从头顺解才能取到目标正在显示的帧。
                    break
                while next_target < len(wanted) and wanted[next_target][1] <= tick + 1 and not cancel_event.is_set():
                    key, target = wanted[next_target]
                    # 在目标处开始的帧立即可用；两个 PTS 之间一直显示前一帧。
                    pixels = raw if previous is None or abs(tick - target) <= 1 else previous
                    rgb = np.frombuffer(pixels, dtype=np.uint8).reshape((height, width, 3)).copy()
                    on_frame(key, rgb)
                    delivered.add(key)
                    next_target += 1
                previous = raw
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            app_core.warn(f"精确缩略图解码失败: {exc}", "preview")
        finally:
            if watchdog is not None:
                watchdog.cancel()
            if proc is not None:
                tracker.unregister(proc)
                tracker._kill_proc(proc)
                if reader is not None:
                    reader.join(timeout=1.0)
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        stream.close()
        if delivered:
            break
    return delivered


_ORIG_VIDEOIOTHREAD = VideoIOThread
_ORIG_COMPUTE_SKIP_SEGS = compute_skip_segs
_ORIG__EXTRACT_SINGLE_THUMBNAIL = _extract_single_thumbnail
_ORIG__EXTRACT_PRECISE_THUMBNAIL_SWEEP = _extract_precise_thumbnail_sweep
_ORIG_EXTRACT_AUDIO_WAVEFORM = extract_audio_waveform


class _PlaybackMixin:
    """视频加载、预览线程与 PTS/精确时钟缓存混入。"""

    _pts_cache_key = staticmethod(video_file_key)

    def _cached_pts_index(self, path: str) -> PreviewPtsIndex | None:
        with self._state_lock:
            if self._pts_index_cache is None:
                return None
        key = self._pts_cache_key(path)
        if key is None:
            return None
        with self._state_lock:
            cache = self._pts_index_cache
            if cache is not None and cache[0] == key:
                return cache[1]
        return None

    def _cache_io_pts_index(self, io: VideoIOThread | None) -> None:
        if io is None:
            return
        idx = getattr(io, "pts_index", None)
        key = getattr(io, "pts_source_key", None)
        if key is None:
            return
        if idx is None:
            if getattr(io, "pts_disabled", False) and getattr(io, "enable_pts_index", True):
                with self._state_lock:
                    if self._pts_index_cache is not None and self._pts_index_cache[0] == key:
                        self._pts_index_cache = None
            return
        with self._state_lock:
            self._pts_index_cache = (key, idx)

    def preview_pts_index(self) -> PreviewPtsIndex | None:
        """返回当前视频的 PreviewPtsIndex（仅 _source_timeline is None 时有效）。"""
        with self._state_lock:
            if self._source_timeline is not None:
                return None
            io = self._io
            video_path = self.video_path
            total_frames = self.total_frames
        idx: PreviewPtsIndex | None = None
        if io is not None:
            if getattr(io, "pts_disabled", False) or not getattr(io, "enable_pts_index", True):
                return None
            idx = getattr(io, "pts_index", None)
        elif video_path:
            # 导出期间可没有 IO。活动 IO 已在打开时选择缓存，逐帧只读其内存索引。
            idx = self._cached_pts_index(video_path)
        if idx is None:
            return None
        pts = getattr(idx, "pts", None)
        if not pts:
            return None
        if total_frames > 0 and abs(len(pts) - total_frames) > max(16, int(total_frames * 0.01)):
            return None
        return idx

    @staticmethod
    def _io_supports_audio_kwargs(io_cls: Any) -> bool:
        if io_cls is _ORIG_VIDEOIOTHREAD:
            return True
        import inspect as _inspect

        try:
            sig = _inspect.signature(io_cls)
            return "enable_audio" in sig.parameters or any(
                p.kind == _inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            return False

    _SOURCE_CHANGED = "源文件已更改，请重新打开视频"

    def _source_ready_for_task(self) -> bool:
        # 战斗范围任务会固定原片并与清单 SHA-256 对照，继续使用该校验。
        return bool(self.battle_scope_path) or self._preview_source_current()

    def _preview_source_current(self, *, on_main: bool = False) -> bool:
        """核对打开时的文件身份。已换源的任务不能当成缓存未命中再读同一路径。"""
        with self._state_lock:
            if self._closing or self._preview_stale:
                return False
            key, path, gen = self._preview_source_key, self.video_path, self._video_gen
        if key is None or video_file_key(path) == key:
            return True
        if on_main:
            self._discard_changed_preview(gen)
        else:
            self._run_on_main(lambda: self._discard_changed_preview(gen))
        return False

    def _discard_changed_preview(self, gen: int, reason: str = _SOURCE_CHANGED) -> None:
        """多个消费者可能同时报告换源。只清空这一代预览一次，重开后恢复。"""
        with self._state_lock:
            if self._closing or self._preview_stale or gen != self._video_gen:
                return
            self._preview_stale = True
            cancel_analysis = self._analysis_cancel is not None and not self.battle_scope_path
            if cancel_analysis:
                self._discard_scope_analysis()
            self._preview_request += 1
            self._bitrate_probe_gen += 1
            io, self._io = self._io, None
            thumbs = self._detach_thumbnails_locked()
            wave_cancel, wave_tracker, _ = self._detach_waveform_locked()
            self._pts_index_cache = self._audio_info_cache = None
            self._wave_ready_path = None
            self._thumb_strip_complete = False
            self.has_audio_track = None
            self.is_playing = False
            self._scope_seek_target = None
            self._preview_error_msg = reason
            self.flush_frame_queue()
        self._stop_detached_thumbnails(*thumbs)
        self._stop_detached_waveform(wave_cancel, wave_tracker)
        if io is not None:
            io.stop_and_quit()
            self._track_worker(io)
        with self._state_lock:
            if self._closing or gen != self._video_gen:
                return
        if cancel_analysis:
            self._emit("on_analysis_cancelled")
        self._emit("on_play_state", False)
        self._emit("on_audio_info", None)
        self._emit("on_bitrate_probed", None)
        self._emit("on_pts_index_ready", None)
        self._emit("on_thumbnails_updated", -1, None)
        self._emit("on_waveform_updated", WaveformData(peaks=np.empty(0, dtype=np.uint8), status="unavailable"))
        self._emit("on_preview_error", reason)

    def _preview_probe(
        self, path: str, ffmpeg_bin: str, cancel: threading.Event, *, retry: bool = False,
    ) -> AudioProbeInfo | None:
        """后台复用本次加载的探测。只在文件身份和实际工具都匹配时接受结果。"""
        key = video_file_key(path)
        if key is None:
            return None
        with self._state_lock:
            io = self._io
            cached = self._audio_info_cache
        wait = getattr(io, "wait_audio_probe", None)
        if callable(wait) and getattr(io, "pts_source_key", None) == key:
            info = wait(cancel, retry_failed=retry)
            with self._state_lock:
                if io is not self._io or cancel.is_set():
                    return None
            if info is not None and not info.ffmpeg_bin:
                return info
        elif cached is not None and cached[0] == key:
            info = cached[1]
        else:
            return None
        if info is None or _norm_ffmpeg_cache_key(info.ffmpeg_bin) != _norm_ffmpeg_cache_key(ffmpeg_bin):
            return None
        return info

    def _dispatch_audio_info(
        self,
        swap_gen: int | None,
        expected_io: VideoIOThread,
        has_audio: bool | None,
    ) -> None:
        def _is_stale() -> bool:
            return (
                self._closing
                or swap_gen is None
                or swap_gen != self._io_swap_gen
                or self._io is not expected_io
            )

        def _deliver() -> None:
            if not self._preview_source_current():
                return
            with self._state_lock:
                if _is_stale():
                    return
                self.has_audio_track = has_audio
                info = getattr(expected_io, "audio_probe_info", None)
                key = getattr(expected_io, "pts_source_key", None) or video_file_key(expected_io.path)
                self._audio_info_cache = (key, info) if key and getattr(info, "ffmpeg_bin", None) else None
            self._emit("on_audio_info", has_audio)

        with self._state_lock:
            if _is_stale():
                return
        self._run_on_main(_deliver)

    def _dispatch_audio_auto_muted(
        self,
        swap_gen: int | None,
        expected_io: VideoIOThread,
        auto_muted: bool,
    ) -> None:
        def _is_stale() -> bool:
            return (
                self._closing
                or swap_gen is None
                or swap_gen != self._io_swap_gen
                or self._io is not expected_io
            )

        def _deliver() -> None:
            with self._state_lock:
                if _is_stale():
                    return
                self.audio_auto_muted = bool(auto_muted)
            self._emit("on_audio_auto_muted", bool(auto_muted))

        with self._state_lock:
            if _is_stale():
                return
        self._run_on_main(_deliver)

    def _dispatch_pts_ready(
        self,
        swap_gen: int | None,
        expected_io: VideoIOThread,
        pts_idx: PreviewPtsIndex | None,
    ) -> None:
        def _is_stale() -> bool:
            return (
                self._closing
                or swap_gen is None
                or swap_gen != self._io_swap_gen
                or self._io is not expected_io
                or self._source_timeline is not None
                or (pts_idx is not None and getattr(expected_io, "pts_disabled", False))
            )

        def _deliver() -> None:
            if not self._preview_source_current():
                return
            clamped_cursor: int | None = None
            wake = None
            with self._state_lock:
                if _is_stale():
                    return
                key = expected_io.pts_source_key
                if key is not None:
                    if pts_idx is None:
                        if self._pts_index_cache is not None and self._pts_index_cache[0] == key:
                            self._pts_index_cache = None
                    else:
                        self._pts_index_cache = (key, pts_idx)
                if (
                    pts_idx is not None
                    and getattr(pts_idx, "tail_verified", False)
                    and len(pts_idx.pts) > 0
                    and self.states_array is None
                    and self._source_timeline is None
                    and not self.pause_segments
                    and not self.clip_segments
                    and not self.speed_segments
                    and len(pts_idx.pts) != self.total_frames
                ):
                    if self.total_frames <= 0:
                        # 无初始时长的录像在校准成功时才具备可用的底轨。
                        wake = (self._video_gen, self._analysis_gen)
                    self.total_frames = len(pts_idx.pts)
                    old_idx = self.current_frame_idx
                    new_idx = max(0, min(old_idx, self.total_frames - 1))
                    self.current_frame_idx = new_idx
                    if new_idx != old_idx:
                        clamped_cursor = new_idx
                    self._send_io({"type": CMD_SET_TOTAL, "total": self.total_frames})
            if clamped_cursor is not None:
                if self.is_playing:
                    self._emit("on_cursor_changed", clamped_cursor)
                    self._send_play(clamped_cursor)
                else:
                    self.seek(clamped_cursor)
            self._emit("on_pts_index_ready", pts_idx)
            if wake is not None and not _is_stale():
                # 初次定位送达时总帧数可能还是 0，校准后重新请求首帧。
                self.seek(self.current_frame_idx)
                # 这是本次打开的首次加载。探测线程已负责重试，不能因校准早晚多探一次。
                self._restore_base_track(*wake, retry_probe=False)

        with self._state_lock:
            if _is_stale():
                return
        self._run_on_main(_deliver)

    def _get_cached_exact_clock(
        self, cache_key: VideoFileKey | None, need_end: int
    ) -> Any | None:
        if cache_key is None or need_end <= 0:
            return None
        with self._state_lock:
            cache = self._exact_clock_cache
            if cache is not None and cache[0] == cache_key:
                clock = cache[1]
                pts = getattr(clock, "pts", None)
                if pts is not None:
                    if getattr(clock, "truncated", False) or getattr(clock, "tail_completed", False):
                        if len(pts) > need_end:
                            return clock
                    elif len(pts) >= need_end:
                        return clock
        return None

    @staticmethod
    def _exact_clock_rank(clock: Any) -> tuple[bool, bool, bool]:
        return (
            not bool(getattr(clock, "truncated", False)),
            bool(getattr(clock, "tail_completed", False)),
            bool(getattr(clock, "audio_probed", False)),
        )

    def _store_exact_clock(
        self, cache_key: VideoFileKey | None, clock: Any
    ) -> None:
        if cache_key is None or clock is None:
            return
        pts = getattr(clock, "pts", None)
        if pts is None or len(pts) == 0:
            return
        with self._state_lock:
            cur = self._exact_clock_cache
            if (
                cur is None
                or cur[0] != cache_key
                or len(pts) > len(cur[1].pts)
                or (
                    len(pts) == len(cur[1].pts)
                    and self._exact_clock_rank(clock) >= self._exact_clock_rank(cur[1])
                )
            ):
                self._exact_clock_cache = (cache_key, clock)

    def load_video(self, path: str) -> bool:
        """加载视频（probe-before-swap：打开失败绝不销毁旧会话）。"""
        with self._state_lock:
            if self._closing:
                return False
            blocked = self._export_running or self._seg_running
            if not blocked:
                self._load_gen += 1
                my_gen = self._load_gen
        if blocked:
            self._emit("on_warning", "无法切换", "导出正在进行中，请先完成或取消导出后再加载新视频。")
            return False

        with self._state_lock:
            cur_io = self._io
        if cur_io is not None:
            self._cache_io_pts_index(cur_io)
        ffmpeg_path = self._get_params().get("ffmpeg_path")
        with self._state_lock:
            pts_cache_entry = self._pts_index_cache
        new_q: Queue = Queue(maxsize=2)
        io_holder: list[VideoIOThread | None] = [None]
        swap_gen_holder: list[int | None] = [None]
        io_cls = _resolve_hook("VideoIOThread", VideoIOThread, _ORIG_VIDEOIOTHREAD)
        io_kwargs: dict[str, Any] = {
            "on_output_cb": self._handle_io_output,
            "ffmpeg_path": ffmpeg_path,
            "pts_cache_entry": pts_cache_entry,
            "on_pts_ready_cb": lambda idx: (
                self._dispatch_pts_ready(swap_gen_holder[0], io_holder[0], idx)
                if io_holder[0] is not None else None
            ),
        }
        if self._io_supports_audio_kwargs(io_cls):
            io_kwargs.update({
                "enable_audio": True,
                "audio_enabled": bool(self.preview_audio_enabled),
                "audio_volume": int(self.preview_audio_volume),
                "on_audio_info_cb": lambda has_a: (
                    self._dispatch_audio_info(swap_gen_holder[0], io_holder[0], has_a)
                    if io_holder[0] is not None else None
                ),
                "on_audio_auto_muted_cb": lambda am: (
                    self._dispatch_audio_auto_muted(swap_gen_holder[0], io_holder[0], am)
                    if io_holder[0] is not None else None
                ),
            })
        try:
            with protected_video_read(path, None):
                probe_io = io_cls(path, new_q, **io_kwargs)
        except SourceGuardError as exc:
            self._emit("on_error", "加载失败", str(exc))
            return False
        io_holder[0] = probe_io
        changed = getattr(probe_io, "source_changed_during_open", False) is True
        if not probe_io.opened or changed:
            with contextlib.suppress(cv2.error, OSError, AttributeError):
                probe_io._release_cap_once()
            with self._state_lock:
                closing = self._closing
            if not closing:
                self._emit("on_error", "加载失败", self._SOURCE_CHANGED if changed else f"无法打开视频文件：\n{path}")
            return False

        try:
            probe_w = sanitize_cv_total_frames(probe_io._cap.get(cv2.CAP_PROP_FRAME_WIDTH))
            probe_h = sanitize_cv_total_frames(probe_io._cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        except Exception:
            probe_io._release_cap_once()
            raise
        stem, _ = os.path.splitext(path)
        auto_out = f"{stem}_clipped.mp4"

        aborted = False
        warn_export = False
        old_video = None
        old_io = None
        old_thumb_cancel = None
        old_thumb_tracker = None
        old_wave_cancel = None
        old_wave_tracker = None
        with self._state_lock:
            if (
                self._closing
                or self._export_running
                or self._seg_running
                or my_gen != self._load_gen
            ):
                warn_export = (self._export_running or self._seg_running) and not self._closing
                aborted = True
            else:
                old_video = self.video_path
                old_io = self._io
                old_thumb_cancel, old_thumb_tracker = self._detach_thumbnails_locked()
                old_wave_cancel, old_wave_tracker, _wave_loading = self._detach_waveform_locked()
                self._wave_ready_path = None
                self._thumb_strip_complete = False
                self._analyzed_source_sha256 = None
                if self._analysis_cancel is not None:
                    self._analysis_cancel.set()
                    self._analysis_cancel = None
                if self._scope_analysis_cancel is not None:
                    self._scope_analysis_cancel.set()
                    self._scope_analysis_cancel = None

                self._frame_q = new_q
                self._source_timeline = None
                self._scope_ranges = None
                self._scope_seek_target = None
                self._play_ended_at_eof = False
                self._preview_error_msg = None
                self._preview_source_key = getattr(probe_io, "pts_source_key", None)
                self._preview_stale = False
                self.source_wh = (probe_w, probe_h) if (probe_w > 0 and probe_h > 0) else None
                self.video_path = path
                self.current_frame_idx = 0
                self.pause_segments = []
                self.speed_segments = []
                self.jitter_report = None
                self.jitter_segments = []
                self.clip_segments = []
                self.states_array = None
                self.diffs_array = None
                self.is_playing = False
                self.has_audio_track = None
                self._audio_info_cache = None
                self.audio_auto_muted = False
                self._skip_segs_cache = None
                self._template_cache.clear()
                self._bitrate_probe_gen += 1
                self._last_stats = {}
                self.effective_decode = ""
                self.effective_match = ""
                self.non_16x9_fallback_reason = ""
                self.selected_pause_id = None
                self.selected_jitter_id = None
                self._undo_stack.clear()
                self._redo_stack.clear()
                self._drag_start_snapshot = None

                self._io = probe_io
                self._video_gen += 1
                my_video_gen = self._video_gen
                self._io_swap_gen += 1
                swap_gen_holder[0] = self._io_swap_gen
                self._last_ffmpeg_path = ffmpeg_path
                self.fps = sanitize_cv_fps(probe_io.fps, default=30.0)
                cached_pts = getattr(probe_io, "pts_index", None)
                if (
                    cached_pts is not None
                    and getattr(cached_pts, "tail_verified", False)
                    and len(cached_pts.pts) > 0
                ):
                    self.total_frames = len(cached_pts.pts)
                    probe_io.total = self.total_frames
                else:
                    self.total_frames = probe_io.total
                self._suggested_output = auto_out
                self._last_auto_output = auto_out
                total_snap = self.total_frames
                fps_snap = self.fps
                wh_snap = self.source_wh
                pauses_snap: list[dict[str, Any]] = []
        if aborted:
            with contextlib.suppress(cv2.error, OSError, AttributeError):
                probe_io._release_cap_once()
            if warn_export:
                self._emit("on_warning", "无法切换", "导出正在进行中，请先完成或取消导出后再加载新视频。")
            return False

        self._stop_detached_thumbnails(old_thumb_cancel, old_thumb_tracker)
        self._stop_detached_waveform(old_wave_cancel, old_wave_tracker)

        if self.battle_scope_path and old_video and old_video != path:
            app_core.warn("已切换视频，原战斗范围分析已作废，请对新视频重新分析。", "preview")

        if old_io is not None:
            old_io.stop_and_quit()
            with contextlib.suppress(RuntimeError):
                old_io.join(timeout=1.5)
            self._cache_io_pts_index(old_io)

        self._emit("on_audio_info", None)
        self._emit("on_audio_auto_muted", False)

        try:
            probe_io.start()
        except RuntimeError as exc:
            with self._state_lock:
                if self._io is probe_io:
                    self._io = None
                    self.total_frames = 0
                closing = self._closing
            with contextlib.suppress(cv2.error, OSError, AttributeError):
                probe_io._release_cap_once()
            if not closing:
                self._emit("on_error", "加载失败", f"无法启动视频预览线程：\n{exc}")
            return False

        with self._state_lock:
            if self._closing or my_video_gen != self._video_gen:
                return False

        self._emit_undo_changed()
        self._emit("on_play_state", False)
        self._emit("on_pause_selected", None, "")
        self._emit("on_pause_counts", pauses_snap)
        self._emit("on_jitter_selected", None, "")
        self._emit("on_jitter_counts", [])
        self._emit("on_perf_updated", {})
        self._emit("on_bitrate_probed", None)
        self._emit("on_video_loaded", {
            "path": path,
            "total_frames": total_snap,
            "fps": fps_snap,
            "source_wh": wh_snap,
            "auto_output": auto_out,
        })
        self._emit("on_thumbnails_updated", -1, None)
        self._emit("on_waveform_updated", None)
        self.seek(0)
        self._emit("on_timeline_changed")
        self._start_bitrate_probe(path)
        self._start_thumbnail_strip(path, total_snap, fps_snap, ffmpeg_path)
        self._start_audio_waveform(path, total_snap, fps_snap, ffmpeg_path)
        return True

    def _detach_thumbnails_locked(self) -> tuple[threading.Event | None, _ThumbProcTracker | None]:
        """在持有 self._state_lock 时原子递增代际号并拆离在途缩略图取消对象与进程追踪器。"""
        self._thumb_gen += 1
        cancel = self._thumb_cancel
        self._thumb_cancel = None
        tracker = self._thumb_tracker
        self._thumb_tracker = None
        return cancel, tracker

    def _stop_detached_procs(
        self,
        cancel: threading.Event | None,
        tracker: _ThumbProcTracker | None,
        *,
        wait: bool = False,
        reaper_name: str = "thumb-reap",
    ) -> None:
        if cancel is not None:
            cancel.set()
        if tracker is None:
            return
        procs = tracker.close()
        if not procs:
            return
        if wait:
            _ThumbProcTracker._kill_procs(procs)
            return
        reaper = threading.Thread(
            target=_ThumbProcTracker._kill_procs,
            args=(procs,),
            daemon=True,
            name=reaper_name,
        )
        run_sync = False
        with self._state_lock:
            if self._closing:
                run_sync = True
            else:
                self._active_workers = [w for w in self._active_workers if w.is_alive()]
                self._active_workers.append(reaper)
                try:
                    reaper.start()
                except RuntimeError:
                    self._active_workers.pop()
                    run_sync = True
        if run_sync:
            _ThumbProcTracker._kill_procs(procs)

    def _stop_detached_thumbnails(
        self,
        cancel: threading.Event | None,
        tracker: _ThumbProcTracker | None,
        *,
        wait: bool = False,
    ) -> None:
        self._stop_detached_procs(cancel, tracker, wait=wait, reaper_name="thumb-reap")

    def _cancel_thumbnails(self, *, wait: bool = False) -> None:
        with self._state_lock:
            cancel, tracker = self._detach_thumbnails_locked()
        self._stop_detached_thumbnails(cancel, tracker, wait=wait)

    def _detach_waveform_locked(self) -> tuple[threading.Event | None, _ThumbProcTracker | None, bool]:
        """在持有 self._state_lock 时原子递增波形代际号并拆离在途取消对象与进程追踪器。"""
        self._wave_gen += 1
        cancel = self._wave_cancel
        self._wave_cancel = None
        tracker = self._wave_tracker
        self._wave_tracker = None
        was_loading = self._wave_loading
        self._wave_loading = False
        return cancel, tracker, was_loading

    def _stop_detached_waveform(
        self,
        cancel: threading.Event | None,
        tracker: _ThumbProcTracker | None,
        *,
        wait: bool = False,
    ) -> None:
        self._stop_detached_procs(cancel, tracker, wait=wait, reaper_name="wave-reap")

    def _cancel_waveform(self, *, wait: bool = False) -> None:
        with self._state_lock:
            cancel, tracker, was_loading = self._detach_waveform_locked()
            closing = self._closing
        self._stop_detached_waveform(cancel, tracker, wait=wait)
        if was_loading and not closing:
            self._emit("on_waveform_updated", None)

    def _can_extract_preview_locked(self, path: str) -> bool:
        # 战斗范围重新分析会保留已校准的源时钟。只有判定结果或已有分段会替换底轨。
        return (
            not self._closing and not self._preview_stale and not self._export_running and not self._seg_running
            and self._analysis_cancel is None and self._scope_analysis_cancel is None
            and self.video_path == path and self.states_array is None
            and not self.pause_segments and not self.speed_segments and not self.clip_segments
        )

    def _restore_base_track(self, video_gen: int, analysis_gen: int, *, retry_probe: bool = True) -> None:
        with self._state_lock:
            if (video_gen != self._video_gen or analysis_gen != self._analysis_gen
                    or not self.video_path or not self._can_extract_preview_locked(self.video_path)):
                return
            needs_strip = not self._thumb_strip_complete and self._thumb_cancel is None
            path, total, fps, tool = self.video_path, self.total_frames, self.fps, self._last_ffmpeg_path
        if needs_strip:
            self._start_thumbnail_strip(path, total, fps, tool)
        self._maybe_restart_waveform(retry_probe=retry_probe)

    def _maybe_restart_waveform(self, *, retry_probe: bool = True) -> None:
        """分析取消/失败或导出恢复后若仍处未分析态且波形未完成，则自动补抽。"""
        with self._state_lock:
            if (
                not self.video_path or self.total_frames <= 0
                or not self._can_extract_preview_locked(self.video_path)
                or self._wave_loading
                or self._wave_ready_path == self.video_path
            ):
                return
            path = self.video_path
            total_frames = self.total_frames
            fps = self.fps
            ffmpeg_path = self._last_ffmpeg_path
        self._start_audio_waveform(path, total_frames, fps, ffmpeg_path, retry_probe=retry_probe)

    def _read_base_track(self, path: str, cancel: threading.Event, read: Callable[[str], None]) -> None:
        with self._state_lock:
            if cancel.is_set() or self._closing:
                return
            key, gen = self._preview_source_key, self._video_gen
        try:
            with protected_video_read(path, key) as source:
                if not cancel.is_set():
                    read(source)
        except SourceGuardError as exc:
            if not cancel.is_set():
                reason = str(exc)
                app_core.warn(reason, "preview")
                self._run_on_main(lambda: self._discard_changed_preview(gen, reason))

    def _start_audio_waveform(
        self,
        path: str,
        total_frames: int,
        fps: float,
        ffmpeg_path: str | None = None,
        *,
        retry_probe: bool = False,
    ) -> None:
        if not path or total_frames <= 0 or not os.path.isfile(path):
            return
        with self._state_lock:
            if not self._can_extract_preview_locked(path):
                return
            old_cancel, old_tracker, _old_loading = self._detach_waveform_locked()
            gen = self._wave_gen
            cancel = threading.Event()
            tracker = _ThumbProcTracker()
            self._wave_cancel = cancel
            self._wave_tracker = tracker
            self._wave_loading = True
            self._wave_ready_path = None
        self._stop_detached_waveform(old_cancel, old_tracker)

        self._emit(
            "on_waveform_updated",
            WaveformData(peaks=np.empty(0, dtype=np.uint8), has_audio=False, status="loading"),
        )

        def _is_still_valid() -> bool:
            with self._state_lock:
                return (
                    not self._closing
                    and not cancel.is_set()
                    and gen == self._wave_gen
                    and self.video_path == path
                    and self.states_array is None
                    and not self.pause_segments
                    and not self.speed_segments
                    and not self.clip_segments
                )

        def _deliver_waveform(wf: WaveformData) -> None:
            if not _is_still_valid():
                return

            def _apply(data: WaveformData = wf) -> None:
                if not self._preview_source_current():
                    return
                with self._state_lock:
                    if not _is_still_valid():
                        return
                    self._wave_loading = False
                    if data.status in ("ready", "no_audio"):
                        self._wave_ready_path = path
                self._emit("on_waveform_updated", data)

            self._run_on_main(_apply)

        def worker(source: str) -> None:
            import gpu_caps

            try:
                try:
                    ffmpeg_bin = gpu_caps.resolve_ffmpeg_path(_normalize_ffmpeg_arg(ffmpeg_path))
                except (FileNotFoundError, OSError, ValueError):
                    _deliver_waveform(
                        WaveformData(peaks=np.empty(0, dtype=np.uint8), has_audio=False, status="unavailable")
                    )
                    return
                if not _is_still_valid():
                    return
                cached_ai = self._preview_probe(path, ffmpeg_bin, cancel, retry=retry_probe)
                if not _is_still_valid():
                    return
                # 只按核实过的片尾裁切原始采样，不能拿平均帧率截断 VFR 长停顿。
                end = None
                if cached_ai is None or cached_ai.has_audio:
                    with self._state_lock:
                        clock, io = self._source_timeline, self._io
                    if clock is not None:
                        end = getattr(clock, "span", None)
                    else:
                        wait_index = getattr(io, "wait_preview_index", None)
                        if callable(wait_index):
                            wait_index(cancel)
                        if not _is_still_valid():
                            return
                        # IO 已经核实索引。主线程可能还没用它纠正容器估算帧数。
                        idx = getattr(io, "pts_index", None)
                        if (idx is not None and idx.calibrated and idx.tail_verified
                                and idx.last_duration_ms is not None and isfinite(idx.last_duration_ms)
                                and idx.last_duration_ms > 0):
                            end = self._preview_total_duration_seconds(idx)
                    if io is not None and (end is None or not isfinite(end) or end <= 0):
                        app_core.warn("无法确认视频片尾，波形不可用", "preview")
                        _deliver_waveform(WaveformData(
                            peaks=np.empty(0, dtype=np.uint8), status="unavailable",
                            has_audio=bool(cached_ai and cached_ai.has_audio), unavailable_reason="无法确认片尾",
                        ))
                        return
                extract_fn = _resolve_hook(
                    "extract_audio_waveform",
                    extract_audio_waveform,
                    _ORIG_EXTRACT_AUDIO_WAVEFORM,
                    "editor_session.playback",
                )
                wf = extract_fn(
                    source,
                    ffmpeg_bin,
                    cancel_event=cancel,
                    tracker=tracker,
                    audio_probe_info=cached_ai,
                    video_end_sec=end,
                    max_duration_sec=WAVEFORM_MAX_DURATION_SEC,
                )
                if wf is not None:
                    _deliver_waveform(wf)
            finally:
                if not _is_still_valid():
                    cancel.set()
                    tracker.kill_all()

        t = threading.Thread(target=self._read_base_track, args=(path, cancel, worker),
                             daemon=True, name="wave-extract")
        self._track_worker(t).start()

    def _launch_thumbnail_batch(
        self,
        path: str,
        targets: list[tuple[int, float]],
        ffmpeg_path: str | None = None,
        *,
        precise: bool = False,
        strip: bool = False,
    ) -> bool:
        if not targets or not path or not os.path.isfile(path):
            return False
        with self._state_lock:
            if not self._can_extract_preview_locked(path):
                return False
            old_cancel, old_tracker = self._detach_thumbnails_locked()
            gen = self._thumb_gen
            cancel = threading.Event()
            tracker = _ThumbProcTracker()
            self._thumb_cancel = cancel
            self._thumb_tracker = tracker
        self._stop_detached_thumbnails(old_cancel, old_tracker)

        def _is_still_valid() -> bool:
            with self._state_lock:
                return (
                    not self._closing
                    and not cancel.is_set()
                    and gen == self._thumb_gen
                    and self.video_path == path
                    and self.states_array is None
                    and not self.pause_segments
                    and not self.speed_segments
                    and not self.clip_segments
                )

        max_w = 2 if precise else _THUMB_WORKERS
        pending_strip = {ms for ms, _ in targets} if strip else set()

        def _emit_frame(ts_ms: int, rgb: Any) -> None:
            if rgb is None or not _is_still_valid():
                return

            def _deliver(key_ms: int = ts_ms, img: Any = rgb) -> None:
                if not self._preview_source_current():
                    return
                with self._state_lock:
                    if not _is_still_valid():
                        return
                    if strip:
                        pending_strip.discard(key_ms)
                        self._thumb_strip_complete = not pending_strip
                self._emit("on_thumbnails_updated", key_ms, img)

            self._run_on_main(_deliver)

        def coordinator(source: str) -> None:
            import gpu_caps

            try:
                ffmpeg_bin = gpu_caps.resolve_ffmpeg_path(_normalize_ffmpeg_arg(ffmpeg_path))
            except (FileNotFoundError, OSError, ValueError):
                return
            if not _is_still_valid():
                return
            extract_fn = _resolve_hook(
                "_extract_single_thumbnail",
                _extract_single_thumbnail,
                _ORIG__EXTRACT_SINGLE_THUMBNAIL,
                "editor_session.playback",
            )
            timing = {}
            if extract_fn is _ORIG__EXTRACT_SINGLE_THUMBNAIL:
                info = self._preview_probe(path, ffmpeg_bin, cancel)
                if not _is_still_valid():
                    return
                if info is None:
                    offset, start = _video_seek_timing(ffmpeg_bin, source, tracker=tracker)
                else:
                    offset = _audio_probe_seek_offset_sec(info) if info.ffmpeg_bin else None
                    start = info.video_start_sec if offset is not None else None
                if start is None:
                    # 原点未知时不能按容器零点快抽。所有目标共用一次带超时的顺解。
                    _extract_precise_frames(ffmpeg_bin, source, sorted(targets, key=lambda item: item[1]),
                                            cancel, tracker, _emit_frame, _THUMB_W, _THUMB_H, 0.0)
                    return
                timing = {"seek_offset_sec": offset, "video_start_sec": start}
            pending_targets = targets
            if precise and extract_fn is _ORIG__EXTRACT_SINGLE_THUMBNAIL and len(targets) >= 2:
                sweep_fn = _resolve_hook(
                    "_extract_precise_thumbnail_sweep",
                    _extract_precise_thumbnail_sweep,
                    _ORIG__EXTRACT_PRECISE_THUMBNAIL_SWEEP,
                    "editor_session.playback",
                )
                sweep_kw = timing if sweep_fn is _ORIG__EXTRACT_PRECISE_THUMBNAIL_SWEEP else {}
                delivered = sweep_fn(ffmpeg_bin, source, targets, cancel, tracker, _emit_frame, **sweep_kw)
                if not _is_still_valid():
                    cancel.set()
                    tracker.kill_all()
                    return
                pending_targets = [(ms, sec) for ms, sec in targets if ms not in delivered]
                if not pending_targets:
                    return
            pass_fast_kw = False
            if precise:
                if extract_fn is _ORIG__EXTRACT_SINGLE_THUMBNAIL:
                    pass_fast_kw = True
                else:
                    import inspect as _inspect

                    try:
                        sig = _inspect.signature(extract_fn)
                        pass_fast_kw = "fast_nokey" in sig.parameters or any(
                            p.kind == _inspect.Parameter.VAR_KEYWORD
                            for p in sig.parameters.values()
                        )
                    except (TypeError, ValueError):
                        pass_fast_kw = False
            pool = concurrent.futures.ThreadPoolExecutor(
                max_workers=max_w,
                thread_name_prefix="thumb-worker",
            )
            try:
                fut_to_ms: dict[concurrent.futures.Future, int] = {}
                for ts_ms, ts_sec in pending_targets:
                    if not _is_still_valid():
                        break
                    ex_kw: dict[str, Any] = dict(timing)
                    if pass_fast_kw:
                        ex_kw["fast_nokey"] = False
                    fut = pool.submit(extract_fn, ffmpeg_bin, source, ts_sec, cancel, tracker, **ex_kw)
                    fut_to_ms[fut] = ts_ms
                for fut in concurrent.futures.as_completed(fut_to_ms):
                    ts_ms = fut_to_ms[fut]
                    if not _is_still_valid():
                        break
                    try:
                        rgb = fut.result()
                    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                        app_core.warn(f"缩略图时间点 {ts_ms}ms 异常: {exc}", "preview")
                        continue
                    _emit_frame(ts_ms, rgb)
            finally:
                if not _is_still_valid():
                    cancel.set()
                    tracker.kill_all()
                pool.shutdown(wait=True, cancel_futures=True)

        t = threading.Thread(target=self._read_base_track, args=(path, cancel, coordinator),
                             daemon=True, name="thumb-strip")
        self._track_worker(t).start()
        return True

    def _thumb_duration_sec(self, total_frames: int, fps: float) -> float:
        import math as _math

        if total_frames <= 1:
            return 0.0
        eff_fps = self._valid_fps() if hasattr(self, "_valid_fps") else None
        if eff_fps is None and _math.isfinite(float(fps)) and float(fps) > 0.0:
            eff_fps = float(fps)
        cfr_dur = max(0.0, float(total_frames - 1) / eff_fps) if eff_fps else 0.0
        if hasattr(self, "frame_time_seconds"):
            pts_dur = self.frame_time_seconds(total_frames - 1)
            if pts_dur is not None and _math.isfinite(float(pts_dur)) and float(pts_dur) >= 0.0:
                return float(pts_dur)
        return cfr_dur

    def _start_thumbnail_strip(
        self,
        path: str,
        total_frames: int,
        fps: float,
        ffmpeg_path: str | None = None,
    ) -> None:
        if total_frames <= 0 or fps <= 0.0:
            return
        dur = self._thumb_duration_sec(total_frames, fps)
        if dur <= 0.0:
            self._launch_thumbnail_batch(path, [(0, 0.0)], ffmpeg_path, precise=False, strip=True)
            return
        import math as _math

        targets: list[tuple[int, float]] = []
        used_ms: set[int] = set()
        use_frame_pts = (
            hasattr(self, "frame_time_seconds")
            and hasattr(self, "preview_pts_index")
            and (self._source_timeline is not None or self.preview_pts_index() is not None)
        )
        vfr_nonlinear = False
        vfr_thresh = max(0.25, dur * 0.03)
        for slot in range(_THUMB_COUNT):
            lin_ts = dur * (slot + 0.5) / float(_THUMB_COUNT)
            ts = lin_ts
            if use_frame_pts:
                slot_f = min(total_frames - 1, max(0, int(total_frames * (slot + 0.5) / float(_THUMB_COUNT))))
                pts_s = self.frame_time_seconds(slot_f)
                if pts_s is not None and _math.isfinite(float(pts_s)) and float(pts_s) >= 0.0:
                    ts = min(float(pts_s), dur)
                    if abs(ts - lin_ts) > vfr_thresh:
                        vfr_nonlinear = True
            ts_ms = max(0, int(round(ts * 1000.0)))
            while ts_ms in used_ms:
                ts_ms += 1
            used_ms.add(ts_ms)
            targets.append((ts_ms, ts))
        use_precise = False
        if vfr_nonlinear and len(targets) >= 2:
            gaps = [
                targets[i + 1][1] - targets[i][1]
                for i in range(len(targets) - 1)
                if (targets[i + 1][1] - targets[i][1]) > 1e-3
            ]
            if gaps and min(gaps) < 2.5:
                use_precise = True
        self._launch_thumbnail_batch(path, targets, ffmpeg_path, precise=use_precise, strip=True)

    def request_viewport_thumbnails(
        self,
        timestamps_sec: Any,
        *,
        precise: bool = False,
    ) -> bool:
        """未分析态放大/平移时间轴停手后，按当前视口缺口时间点补抽缩略图。"""
        import math as _math

        with self._state_lock:
            path = self.video_path
            total_frames = self.total_frames
            fps = self.fps
            ffmpeg_path = self._last_ffmpeg_path
        eff_fps = self._valid_fps() if hasattr(self, "_valid_fps") else (
            float(fps) if _math.isfinite(float(fps)) and float(fps) > 0.0 else None
        )
        if not path or total_frames <= 0 or eff_fps is None:
            return False
        max_dur = self._thumb_duration_sec(total_frames, eff_fps)
        targets: list[tuple[int, float]] = []
        seen_ms: set[int] = set()
        for raw_ts in timestamps_sec or ():
            if isinstance(raw_ts, bool):
                continue
            try:
                val = float(raw_ts)
            except (TypeError, ValueError, OverflowError):
                continue
            if not _math.isfinite(val):
                continue
            clamped = max(0.0, min(val, max_dur))
            ts_ms = int(round(clamped * 1000.0))
            if ts_ms in seen_ms:
                continue
            seen_ms.add(ts_ms)
            targets.append((ts_ms, clamped))
        if not targets:
            return False
        if len(targets) > _THUMB_VIEWPORT_MAX:
            n = len(targets)
            targets = [
                targets[round(i * (n - 1) / float(_THUMB_VIEWPORT_MAX - 1))]
                for i in range(_THUMB_VIEWPORT_MAX)
            ]
        return self._launch_thumbnail_batch(path, targets, ffmpeg_path, precise=bool(precise))

    def _start_bitrate_probe(self, path: str) -> None:
        with self._state_lock:
            if self._closing:
                return
            self._bitrate_probe_gen += 1
            gen = self._bitrate_probe_gen
            key = self._preview_source_key
        ffmpeg_path = self._get_params().get("ffmpeg_path")

        def worker() -> None:
            import gpu_caps

            kbps = None
            try:
                with protected_video_read(path, key) as source:
                    kbps = gpu_caps.probe_video_bitrate_kbps(
                        source, ffmpeg_path=_normalize_ffmpeg_arg(ffmpeg_path)
                    )
            except (OSError, ValueError, RuntimeError, TypeError) as exc:
                app_core.warn(f"原片码率探测失败（不影响剪辑）：{exc}", "preview")

            def _deliver() -> None:
                with self._state_lock:
                    if self._closing or gen != self._bitrate_probe_gen or self.video_path != path:
                        return
                if self._preview_source_current(on_main=True):
                    self._emit("on_bitrate_probed", kbps)

            with self._state_lock:
                if self._closing or gen != self._bitrate_probe_gen or self.video_path != path:
                    return
            self._run_on_main(_deliver)

        t = threading.Thread(target=worker, daemon=True, name="bitrate-probe")
        self._track_worker(t).start()

    def refresh_playback_params(self) -> None:
        """播放期间刷新变速/跳过参数并重载播放指令。"""
        if self.is_playing and self._io is not None and not self._closing:
            self._send_play(self.preview_cursor())

    def _speed_segs_snap(self) -> list[tuple[int, int, int]]:
        return [(s["start"], s["end"], s["type"]) for s in self.speed_segments]

    def _all_skip_segs_snap(self, cut_02: bool | None = None) -> list[tuple[int, int]]:
        if cut_02 is None:
            cut_02 = bool(self._get_params().get("cut_02"))
        if self._skip_segs_cache is None or self._skip_cut_02 != cut_02:
            skip_fn = _resolve_hook("compute_skip_segs", compute_skip_segs, _ORIG_COMPUTE_SKIP_SEGS, "editor_session.segments")
            if skip_fn is _ORIG_COMPUTE_SKIP_SEGS:
                skip = skip_fn(self.pause_segments, self.clip_segments, self.jitter_segments)
            else:
                skip = list(skip_fn(self.pause_segments, self.clip_segments))
                for s in self.jitter_segments:
                    if s.get("mode", "keep") == "cut":
                        st = max(0, int(s["start"]))
                        ed_ex = int(s["stop"]) if "stop" in s else int(s["end"]) + 1
                        if ed_ex > st:
                            skip.append((st, ed_ex))
            if cut_02 and self.states_array is not None:
                slow = self.states_array == FRAME_TYPE_0_2X
                edges = np.flatnonzero(np.diff(slow, prepend=False, append=False))
                skip.extend((int(a), int(b)) for a, b in edges.reshape(-1, 2))
            self._skip_cut_02 = cut_02
            self._skip_segs_cache = skip
        return self._skip_segs_cache

    def _invalidate_skip_cache(self) -> None:
        self._skip_segs_cache = None
        self.refresh_playback_params()

    def _send_io(self, cmd: dict[str, Any]) -> None:
        if self._io is not None:
            if cmd.get("type") != CMD_SET_TOTAL:
                self._preview_request += 1
                cmd["request"] = self._preview_request
            self._io.send(cmd)

    def preview_cursor(self) -> int:
        return self.current_frame_idx if self._scope_seek_target is None else self._scope_seek_target

    def set_canvas_wh(self, w: int, h: int) -> None:
        nw, nh = max(1, int(w)), max(1, int(h))
        if (nw, nh) == self.canvas_wh:
            return
        self.canvas_wh = (nw, nh)
        if self._io is not None and self.total_frames > 0:
            if self.is_playing:
                self._send_play(self.preview_cursor())
            else:
                self.seek(self.preview_cursor())

    def set_preview_speed(self, speed_str: str) -> None:
        self._preview_error_msg = None
        self.preview_speed = speed_str or "1x"
        if self.is_playing and self._io is not None:
            self._send_play(self.preview_cursor())

    def set_preview_audio_enabled(self, enabled: bool) -> None:
        val = bool(enabled)
        with self._state_lock:
            self.preview_audio_enabled = val
            io = self._io
        if io is not None and hasattr(io, "set_audio_muted"):
            io.set_audio_muted(not val)

    def set_preview_audio_volume(self, volume: int) -> None:
        try:
            vol = max(1, min(100, int(round(float(volume)))))
        except (TypeError, ValueError, OverflowError):
            vol = 80
        with self._state_lock:
            self.preview_audio_volume = vol
            io = self._io
        if io is not None and hasattr(io, "set_audio_volume"):
            io.set_audio_volume(vol)

    def set_skip_trimmed(self, skip: bool) -> None:
        self._preview_error_msg = None
        self.skip_trimmed = bool(skip)
        if self.is_playing and self._io is not None:
            self._send_play(self.preview_cursor())

    def seek(self, frame_idx: int) -> None:
        if self._io is None:
            return
        frame_idx = max(0, min(int(frame_idx), max(0, self.total_frames - 1)))
        self._play_ended_at_eof = False
        self._preview_error_msg = None
        if self.is_playing:
            self.is_playing = False
            self._emit("on_play_state", False)
        if self._source_timeline is None:
            self.current_frame_idx = frame_idx
            self._emit("on_cursor_changed", frame_idx)
        else:
            self._scope_seek_target = frame_idx
        self._send_io({
            "type": CMD_SEEK_LATEST,
            "frame": frame_idx,
            "canvas_wh": self.canvas_wh,
            "pause_segs": self._all_skip_segs_snap(),
            "skip_trimmed": False,
        })

    def seek_preview_only(self, frame_idx: int | None = None) -> None:
        if self._io is None or self.total_frames <= 0:
            return
        self._preview_error_msg = None
        if self.is_playing:
            self.is_playing = False
            self._emit("on_play_state", False)
        target = self.preview_cursor() if frame_idx is None else max(0, min(int(frame_idx), self.total_frames - 1))
        self._send_io({
            "type": CMD_SEEK_LATEST,
            "frame": target,
            "canvas_wh": self.canvas_wh,
            "pause_segs": [],
            "skip_trimmed": False,
        })

    def _send_play(self, start: int) -> None:
        if self._io is None:
            return
        p = self._get_params()
        speed_str = (self.preview_speed or "1x").rstrip("x")
        try:
            speed = float(speed_str)
        except ValueError:
            speed = 1.0
        if speed >= 1.0:
            preview_step = max(1, int(speed))
            speed_multiplier = 1.0
        else:
            preview_step = 1
            speed_multiplier = 1.0 / max(speed, 0.01)

        self._scope_seek_target = None
        self._send_io({
            "type": CMD_PLAY,
            "params": {
                "start_frame": start,
                "preview_step": preview_step,
                "speed_multiplier": speed_multiplier,
                "skip_trimmed": self.skip_trimmed,
                "speedup_1x": p["speedup_1x"],
                "speedup_02": p["speedup_02"] and not p.get("cut_02"),
                "speedup_02_factor": p["speedup_02_factor"],
                "pause_segs": self._all_skip_segs_snap(bool(p.get("cut_02"))),
                "speed_segs": self._speed_segs_snap(),
                "canvas_wh": self.canvas_wh,
            },
        })

    def _send_stop(self) -> None:
        self._scope_seek_target = None
        self._send_io({"type": CMD_STOP})

    def play(self) -> bool:
        if self.total_frames <= 0 or self._io is None:
            return False
        if self.is_playing:
            return True
        start = self.preview_cursor()
        if self._play_ended_at_eof or start >= self.total_frames:
            start = 0
            if self._source_timeline is None:
                self.current_frame_idx = 0
                self._emit("on_cursor_changed", 0)
            else:
                self._scope_seek_target = 0
        self._play_ended_at_eof = False
        self._preview_error_msg = None
        self.is_playing = True
        self._emit("on_play_state", True)
        self._send_play(start)
        return True

    def stop_play(self) -> None:
        if not self.is_playing:
            return
        self.is_playing = False
        self._emit("on_play_state", False)
        self._send_stop()

    def toggle_play(self) -> bool:
        if self.total_frames <= 0 or self._io is None:
            return False
        if self.is_playing:
            self.stop_play()
            return False
        return self.play()

    def step_frame(self, delta: int, seek: bool = True) -> int:
        if self._preview_stale or self.total_frames <= 0:
            return self.current_frame_idx
        self._preview_error_msg = None
        cursor = self.preview_cursor()
        new_idx = max(0, min(self.total_frames - 1, cursor + int(delta)))
        if new_idx == cursor:
            if self.is_playing:
                self.stop_play()
            return cursor
        if self.is_playing:
            self.is_playing = False
            self._emit("on_play_state", False)
            if not seek:
                self._send_stop()
        if seek and self._io is not None:
            self.seek(new_idx)
            return new_idx
        if self._source_timeline is not None:
            self._scope_seek_target = new_idx
            return new_idx
        self.current_frame_idx = new_idx
        self._emit("on_cursor_changed", new_idx)
        return new_idx

    def flush_frame_queue(self) -> None:
        while True:
            try:
                self._frame_q.get_nowait()
            except Empty:
                break

    def poll_frame(self) -> tuple[int | None, Any] | None:
        """非阻塞消费一帧输出（供事件驱动 Qt 信号或轮询器调用），丢弃过期 request。"""
        if self._preview_stale:
            self.flush_frame_queue()
            return None
        request = self._preview_request
        frame = None
        terminal = None
        while True:
            try:
                idx, payload, req = self._frame_q.get_nowait()
            except Empty:
                break
            if req != request:
                continue
            if idx is None:
                terminal = (None, payload)
            elif 0 <= idx < self.total_frames:
                frame = (idx, payload)
                terminal = None
        # 每次定位或播放只在首次交付时复核，连续播放不逐帧访问文件系统。
        if frame is not None and self._checked_frame_request != request:
            if not self._preview_source_current(on_main=True):
                return None
            self._checked_frame_request = request
        if frame is not None:
            idx, payload = frame
            if self._preview_error_msg != "分析已取消":
                self._preview_error_msg = None
            self._play_ended_at_eof = False
            if not self._key_hold_active:
                self.current_frame_idx = idx
                self._emit("on_cursor_changed", idx)
            if not self._key_hold_active and idx == self._scope_seek_target:
                self._scope_seek_target = None
            self._emit("on_frame", idx, payload)
        if terminal is not None and request == self._preview_request:
            self.is_playing = False
            self._scope_seek_target = None
            self._emit("on_play_state", False)
            if terminal[1]:
                self._preview_error_msg = str(terminal[1])
                app_core.warn(self._preview_error_msg, "preview")
                self._emit("on_preview_error", self._preview_error_msg)
            else:
                self._play_ended_at_eof = True
            return terminal
        return frame

    def _pause_io_for_export(self) -> None:
        self._cancel_thumbnails()
        self._cancel_waveform()
        with self._state_lock:
            self.is_playing = False
            self.audio_auto_muted = False
            io = self._io
            self._io = None
        self._emit("on_play_state", False)
        self._emit("on_audio_auto_muted", False)
        if io is not None:
            io.stop_and_quit()
            with contextlib.suppress(RuntimeError):
                io.join(timeout=1.5)
            self._cache_io_pts_index(io)
        self.flush_frame_queue()

    def _resume_io_after_export(self, video: str, *, ffmpeg_path: Any = _UNSET) -> None:
        def _do_resume() -> None:
            if not self._preview_source_current():
                return
            with self._state_lock:
                if (self._closing or self._io is not None or self._export_running
                        or self._seg_running or self.video_path != video or not os.path.isfile(video)):
                    return
                self.flush_frame_queue()
                frame_q = self._frame_q
                ff_path = self._last_ffmpeg_path if ffmpeg_path is _UNSET else ffmpeg_path
                enable_pts = self._source_timeline is None
                pts_cache_entry = self._pts_index_cache if enable_pts else None
                known_total = self.total_frames if (enable_pts and self.total_frames > 0) else None
                video_gen = self._video_gen
                analysis_gen = self._analysis_gen
            io_holder: list[VideoIOThread | None] = [None]
            swap_gen_holder: list[int | None] = [None]
            io_cls = _resolve_hook("VideoIOThread", VideoIOThread, _ORIG_VIDEOIOTHREAD)
            io_kwargs: dict[str, Any] = {
                "on_output_cb": self._handle_io_output,
                "ffmpeg_path": ff_path,
                "pts_cache_entry": pts_cache_entry,
                "enable_pts_index": enable_pts,
                "known_total": known_total,
                "on_pts_ready_cb": (
                    (lambda idx: (
                        self._dispatch_pts_ready(swap_gen_holder[0], io_holder[0], idx)
                        if io_holder[0] is not None else None
                    ))
                    if enable_pts else None
                ),
            }
            if self._io_supports_audio_kwargs(io_cls):
                cached_ai = None
                with self._state_lock:
                    ac = self._audio_info_cache
                if ac is not None and ac[0] == video_file_key(video):
                    from video_io.audio import _resolve_audio_ffmpeg

                    resolved = _resolve_audio_ffmpeg(ff_path)
                    if resolved and _norm_ffmpeg_cache_key(ac[1].ffmpeg_bin) == _norm_ffmpeg_cache_key(resolved):
                        cached_ai = ac[1]
                io_kwargs.update({
                    "enable_audio": True,
                    "audio_enabled": bool(self.preview_audio_enabled),
                    "audio_volume": int(self.preview_audio_volume),
                    "audio_probe_info": cached_ai,
                    "on_audio_info_cb": lambda has_a: (
                        self._dispatch_audio_info(swap_gen_holder[0], io_holder[0], has_a)
                        if io_holder[0] is not None else None
                    ),
                    "on_audio_auto_muted_cb": lambda am: (
                        self._dispatch_audio_auto_muted(swap_gen_holder[0], io_holder[0], am)
                        if io_holder[0] is not None else None
                    ),
                })
            try:
                with protected_video_read(video, self._preview_source_key):
                    new_io = io_cls(video, frame_q, **io_kwargs)
            except SourceGuardError as exc:
                reason = f"导出后无法恢复预览：{exc}"
                app_core.warn(reason, "preview")
                if self._preview_source_current():
                    self._discard_changed_preview(video_gen, reason)
                return
            io_holder[0] = new_io
            if (not self._preview_source_current() or not new_io.opened
                    or getattr(new_io, "source_changed_during_open", False) is True):
                with contextlib.suppress(cv2.error, OSError, AttributeError):
                    new_io._release_cap_once()
                app_core.warn(f"导出后重新打开预览失败: {video}", "preview")
                return
            with self._state_lock:
                if (self._closing or self._io is not None or self._export_running
                        or self._seg_running or self.video_path != video):
                    new_io.stop_and_quit()
                    with contextlib.suppress(cv2.error, OSError, AttributeError):
                        new_io._release_cap_once()
                    return
                self._io = new_io
                self._io_swap_gen += 1
                swap_gen_holder[0] = self._io_swap_gen
                self._last_ffmpeg_path = ff_path
                try:
                    new_io.start()
                except RuntimeError as exc:
                    self._io = None
                    new_io._release_cap_once()
                    app_core.warn(f"导出后无法启动预览线程：{exc}", "preview")
                    return
                resumed_pts = getattr(new_io, "pts_index", None) if enable_pts else None
                sync_pts_emit = None
                if (
                    resumed_pts is not None
                    and getattr(resumed_pts, "calibrated", False)
                    and getattr(resumed_pts, "tail_verified", False)
                    and len(resumed_pts.pts) > 0
                    and self.states_array is None
                    and self._source_timeline is None
                    and not self.pause_segments
                    and not self.clip_segments
                    and not self.speed_segments
                    and len(resumed_pts.pts) != self.total_frames
                ):
                    self.total_frames = len(resumed_pts.pts)
                    self.current_frame_idx = max(0, min(self.current_frame_idx, self.total_frames - 1))
                    sync_pts_emit = resumed_pts
                if self._source_timeline is not None:
                    self._send_io({"type": CMD_SOURCE_TIMELINE, "timeline": self._source_timeline})
                else:
                    self._send_io({"type": CMD_SET_TOTAL, "total": self.total_frames})
                target_idx = self.current_frame_idx
            self.seek(target_idx)
            if sync_pts_emit is not None:
                self._emit("on_pts_index_ready", sync_pts_emit)
            # 已有战斗范围源时钟时，恢复导出前的预览不另起探测、缩略图或波形进程。
            if enable_pts:
                self._restore_base_track(video_gen, analysis_gen, retry_probe=True)

        if not self._run_on_main(_do_resume):
            with self._state_lock:
                closing = self._closing
            if not closing:
                app_core.warn("主线程调度器不可用，跳过导出后预览重建", "preview")
