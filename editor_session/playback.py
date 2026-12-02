# editor_session/playback.py —— 视频加载、PTS/精确时钟缓存、码率探测与预览回放控制

from __future__ import annotations

from queue import Empty, Queue
from typing import Any
import concurrent.futures
import contextlib
import os
import subprocess
import threading

import cv2
import numpy as np

from video_io import (
    CMD_PLAY,
    CMD_SEEK_LATEST,
    CMD_SET_TOTAL,
    CMD_SOURCE_TIMELINE,
    CMD_STOP,
    PreviewPtsIndex,
    VideoFileKey,
    VideoIOThread,
    video_file_key,
)
import app_core
from media_utils import sanitize_cv_fps, sanitize_cv_total_frames

from .models import _UNSET, _resolve_hook
from .segments import compute_skip_segs


_THUMB_COUNT = 16
_THUMB_VIEWPORT_MAX = 24
_THUMB_W = 128
_THUMB_H = 72
_THUMB_WORKERS = 4
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


class _ThumbProcTracker:
    """线程安全的缩略图抽帧子进程追踪器（带关闭门闩防并发逃逸）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._procs: list[Any] = []
        self._closed: bool = False

    @staticmethod
    def _kill_proc(proc: Any) -> None:
        if proc.poll() is not None:
            return
        try:
            proc.kill()
        except (OSError, subprocess.SubprocessError) as exc:
            app_core.warn(f"终止缩略图子进程异常: {exc}", "preview")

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

    def kill_all(self) -> None:
        with self._lock:
            self._closed = True
            procs = list(self._procs)
            self._procs.clear()
        for proc in procs:
            self._kill_proc(proc)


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
) -> np.ndarray | None:
    """使用 ffmpeg 快速抽取单张 RGB24 缩略图（fast_nokey=True 优先关键帧并在空结果时精确回退）。"""
    expected = width * height * 3
    vf = f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height}"

    def _run_once(use_nokey: bool) -> np.ndarray | None:
        if cancel_event.is_set():
            return None
        cmd = [
            ffmpeg_bin,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
        ]
        if use_nokey:
            cmd.extend(["-noaccurate_seek", "-ss", f"{max(0.0, float(ts_sec)):.3f}", "-skip_frame", "nokey"])
        else:
            cmd.extend(["-ss", f"{max(0.0, float(ts_sec)):.3f}"])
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

    if not fast_nokey:
        return _run_once(False)
    img = _run_once(True)
    if img is None and not cancel_event.is_set():
        img = _run_once(False)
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
) -> set[int]:
    """超高倍精确放大时用单进程 FFmpeg 顺序连扫连续区间并流式交付帧，避免多进程重复解码。"""
    if len(targets) < 2 or cancel_event.is_set():
        return set()
    ordered = sorted(targets, key=lambda item: item[1])
    t0_sec = max(0.0, float(ordered[0][1]))
    span = max(0.0, float(ordered[-1][1]) - t0_sec)
    if span < 0.05 or span > 45.0:
        return set()
    diffs = [b[1] - a[1] for a, b in zip(ordered, ordered[1:]) if (b[1] - a[1]) > 1e-4]
    min_step = min(diffs) if diffs else 1.0
    sample_fps = max(4.0, min(10.0, 2.0 / max(min_step, 0.2)))
    wanted: dict[int, list[int]] = {}
    for ts_ms, ts_sec in ordered:
        idx = max(0, int(round((max(t0_sec, float(ts_sec)) - t0_sec) * sample_fps)))
        wanted.setdefault(idx, []).append(ts_ms)
    max_idx = max(wanted)
    if max_idx > 360:
        return set()

    expected = width * height * 3
    vf = (
        f"fps={sample_fps:.3f}:start_time=0,"
        f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height}"
    )
    cmd = [
        ffmpeg_bin,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{t0_sec:.3f}",
        "-i",
        path,
        "-t",
        f"{span + 0.6:.3f}",
        "-map",
        "0:v:0",
        "-an",
        "-sn",
        "-dn",
        "-vf",
        vf,
        "-frames:v",
        str(max_idx + 1),
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "pipe:1",
    ]
    delivered: set[int] = set()
    proc = None
    watchdog = None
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
            return set()
        watchdog = threading.Timer(15.0, tracker._kill_proc, args=(proc,))
        watchdog.daemon = True
        watchdog.start()
        assert proc.stdout is not None
        for frame_idx in range(max_idx + 1):
            raw = _read_exact_bytes(proc.stdout, expected, cancel_event)
            if raw is None or cancel_event.is_set():
                break
            ts_list = wanted.get(frame_idx)
            if ts_list:
                rgb = np.frombuffer(raw, dtype=np.uint8).reshape((height, width, 3)).copy()
                for ts_ms in ts_list:
                    if cancel_event.is_set():
                        break
                    on_frame(ts_ms, rgb)
                    delivered.add(ts_ms)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        app_core.warn(f"精确缩略图连扫失败，回退逐点抽取: {exc}", "preview")
    finally:
        if watchdog is not None:
            watchdog.cancel()
        if proc is not None:
            tracker.unregister(proc)
            if proc.poll() is None:
                tracker._kill_proc(proc)
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    proc.wait(timeout=1.0)
            if proc.stdout is not None:
                with contextlib.suppress(OSError):
                    proc.stdout.close()
    return delivered


_ORIG_VIDEOIOTHREAD = VideoIOThread
_ORIG_COMPUTE_SKIP_SEGS = compute_skip_segs
_ORIG__EXTRACT_SINGLE_THUMBNAIL = _extract_single_thumbnail
_ORIG__EXTRACT_PRECISE_THUMBNAIL_SWEEP = _extract_precise_thumbnail_sweep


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
                    self.total_frames = len(pts_idx.pts)
                    self.current_frame_idx = max(0, min(self.current_frame_idx, self.total_frames - 1))
                    self._send_io({"type": CMD_SET_TOTAL, "total": self.total_frames})
            self._emit("on_pts_index_ready", pts_idx)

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
        probe_io = _resolve_hook("VideoIOThread", VideoIOThread, _ORIG_VIDEOIOTHREAD)(
            path,
            new_q,
            on_output_cb=self._handle_io_output,
            ffmpeg_path=ffmpeg_path,
            pts_cache_entry=pts_cache_entry,
            on_pts_ready_cb=lambda idx: (
                self._dispatch_pts_ready(swap_gen_holder[0], io_holder[0], idx)
                if io_holder[0] is not None else None
            ),
        )
        io_holder[0] = probe_io
        if not probe_io.opened:
            with contextlib.suppress(cv2.error, OSError, AttributeError):
                probe_io._release_cap_once()
            with self._state_lock:
                closing = self._closing
            if not closing:
                self._emit("on_error", "加载失败", f"无法打开视频文件：\n{path}")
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
                self.source_wh = (probe_w, probe_h) if (probe_w > 0 and probe_h > 0) else None
                self.video_path = path
                self.current_frame_idx = 0
                self.pause_segments = []
                self.speed_segments = []
                self.clip_segments = []
                self.states_array = None
                self.diffs_array = None
                self.is_playing = False
                self._skip_segs_cache = None
                self._template_cache.clear()
                self._bitrate_probe_gen += 1
                self._last_stats = {}
                self.effective_decode = ""
                self.effective_match = ""
                self.non_16x9_fallback_reason = ""
                self.selected_pause_id = None
                self._undo_stack.clear()
                self._redo_stack.clear()
                self._drag_start_snapshot = None

                self._io = probe_io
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

        if self.battle_scope_path and old_video and old_video != path:
            app_core.warn("已切换视频，原战斗范围分析已作废，请对新视频重新分析。", "preview")

        if old_io is not None:
            old_io.stop_and_quit()
            with contextlib.suppress(RuntimeError):
                old_io.join(timeout=1.5)
            self._cache_io_pts_index(old_io)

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
            if self._closing or my_gen != self._load_gen:
                return False

        self._emit_undo_changed()
        self._emit("on_play_state", False)
        self._emit("on_pause_selected", None, "")
        self._emit("on_pause_counts", pauses_snap)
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
        self.seek(0)
        self._emit("on_timeline_changed")
        self._start_bitrate_probe(path)
        self._start_thumbnail_strip(path, total_snap, fps_snap, ffmpeg_path)
        return True

    def _detach_thumbnails_locked(self) -> tuple[threading.Event | None, _ThumbProcTracker | None]:
        """在持有 self._state_lock 时原子递增代际号并拆离在途缩略图取消对象与进程追踪器。"""
        self._thumb_gen += 1
        cancel = self._thumb_cancel
        self._thumb_cancel = None
        tracker = self._thumb_tracker
        self._thumb_tracker = None
        return cancel, tracker

    @staticmethod
    def _stop_detached_thumbnails(
        cancel: threading.Event | None,
        tracker: _ThumbProcTracker | None,
    ) -> None:
        if cancel is not None:
            cancel.set()
        if tracker is not None:
            tracker.kill_all()

    def _cancel_thumbnails(self) -> None:
        with self._state_lock:
            cancel, tracker = self._detach_thumbnails_locked()
        self._stop_detached_thumbnails(cancel, tracker)

    def _launch_thumbnail_batch(
        self,
        path: str,
        targets: list[tuple[int, float]],
        ffmpeg_path: str | None = None,
        *,
        precise: bool = False,
    ) -> bool:
        if not targets or not path or not os.path.isfile(path):
            return False
        with self._state_lock:
            if (
                self._closing
                or self._export_running
                or self._seg_running
                or self._analysis_cancel is not None
                or self._scope_analysis_cancel is not None
                or self.video_path != path
                or self.states_array is not None
                or self.pause_segments
                or self.speed_segments
                or self.clip_segments
            ):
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

        def _emit_frame(ts_ms: int, rgb: Any) -> None:
            if rgb is None or not _is_still_valid():
                return

            def _deliver(key_ms: int = ts_ms, img: Any = rgb) -> None:
                if not _is_still_valid():
                    return
                self._emit("on_thumbnails_updated", key_ms, img)

            self._run_on_main(_deliver)

        def coordinator() -> None:
            import gpu_caps

            try:
                ffmpeg_bin = gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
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
            pending_targets = targets
            if precise and extract_fn is _ORIG__EXTRACT_SINGLE_THUMBNAIL and len(targets) >= 2:
                sweep_fn = _resolve_hook(
                    "_extract_precise_thumbnail_sweep",
                    _extract_precise_thumbnail_sweep,
                    _ORIG__EXTRACT_PRECISE_THUMBNAIL_SWEEP,
                    "editor_session.playback",
                )
                delivered = sweep_fn(ffmpeg_bin, path, targets, cancel, tracker, _emit_frame)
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
                    if pass_fast_kw:
                        fut = pool.submit(extract_fn, ffmpeg_bin, path, ts_sec, cancel, tracker, fast_nokey=False)
                    else:
                        fut = pool.submit(extract_fn, ffmpeg_bin, path, ts_sec, cancel, tracker)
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
                cancelled = not _is_still_valid()
                if cancelled:
                    cancel.set()
                    tracker.kill_all()
                pool.shutdown(wait=not cancelled, cancel_futures=True)

        t = threading.Thread(target=coordinator, daemon=True, name="thumb-strip")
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
            self._launch_thumbnail_batch(path, [(0, 0.0)], ffmpeg_path, precise=False)
            return
        targets: list[tuple[int, float]] = []
        used_ms: set[int] = set()
        for slot in range(_THUMB_COUNT):
            ts = dur * (slot + 0.5) / float(_THUMB_COUNT)
            ts_ms = max(0, int(round(ts * 1000.0)))
            while ts_ms in used_ms:
                ts_ms += 1
            used_ms.add(ts_ms)
            targets.append((ts_ms, ts))
        self._launch_thumbnail_batch(path, targets, ffmpeg_path, precise=False)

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
        ffmpeg_path = self._get_params().get("ffmpeg_path")

        def worker() -> None:
            import gpu_caps

            kbps = None
            try:
                kbps = gpu_caps.probe_video_bitrate_kbps(path, ffmpeg_path=ffmpeg_path)
            except (OSError, ValueError, RuntimeError, TypeError) as exc:
                app_core.warn(f"原片码率探测失败（不影响剪辑）：{exc}", "preview")

            def _deliver() -> None:
                with self._state_lock:
                    if self._closing or gen != self._bitrate_probe_gen or self.video_path != path:
                        return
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

    def _all_skip_segs_snap(self) -> list[tuple[int, int]]:
        if self._skip_segs_cache is None:
            self._skip_segs_cache = _resolve_hook("compute_skip_segs", compute_skip_segs, _ORIG_COMPUTE_SKIP_SEGS, "editor_session.segments")(self.pause_segments, self.clip_segments)
        return self._skip_segs_cache

    def _invalidate_skip_cache(self) -> None:
        self._skip_segs_cache = None
        self.refresh_playback_params()

    def _send_io(self, cmd: dict[str, Any]) -> None:
        if self._io is not None:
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
                "speedup_02": p["speedup_02"],
                "speedup_02_factor": p["speedup_02_factor"],
                "pause_segs": self._all_skip_segs_snap(),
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
        if self.total_frames <= 0:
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
        latest = None
        while True:
            try:
                item = self._frame_q.get_nowait()
            except Empty:
                break
            idx, payload, req = item
            if req == self._preview_request:
                latest = (idx, payload)
        if latest is None:
            return None
        idx, payload = latest
        if idx is None:
            self.is_playing = False
            self._scope_seek_target = None
            self._emit("on_play_state", False)
            if payload:
                self._preview_error_msg = str(payload)
                app_core.warn(self._preview_error_msg, "preview")
                self._emit("on_preview_error", self._preview_error_msg)
            else:
                self._play_ended_at_eof = True
        else:
            if self._preview_error_msg != "分析已取消":
                self._preview_error_msg = None
            self._play_ended_at_eof = False
            if not self._key_hold_active:
                self.current_frame_idx = idx
                self._emit("on_cursor_changed", idx)
            if not self._key_hold_active and idx == self._scope_seek_target:
                self._scope_seek_target = None
            self._emit("on_frame", idx, payload)
        return latest

    def _pause_io_for_export(self) -> None:
        self._cancel_thumbnails()
        with self._state_lock:
            self.is_playing = False
            io = self._io
            self._io = None
        self._emit("on_play_state", False)
        if io is not None:
            io.stop_and_quit()
            with contextlib.suppress(RuntimeError):
                io.join(timeout=1.5)
            self._cache_io_pts_index(io)
        self.flush_frame_queue()

    def _resume_io_after_export(self, video: str, *, ffmpeg_path: Any = _UNSET) -> None:
        def _do_resume() -> None:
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
            io_holder: list[VideoIOThread | None] = [None]
            swap_gen_holder: list[int | None] = [None]
            new_io = _resolve_hook("VideoIOThread", VideoIOThread, _ORIG_VIDEOIOTHREAD)(
                video,
                frame_q,
                on_output_cb=self._handle_io_output,
                ffmpeg_path=ff_path,
                pts_cache_entry=pts_cache_entry,
                enable_pts_index=enable_pts,
                known_total=known_total,
                on_pts_ready_cb=(
                    (lambda idx: (
                        self._dispatch_pts_ready(swap_gen_holder[0], io_holder[0], idx)
                        if io_holder[0] is not None else None
                    ))
                    if enable_pts else None
                ),
            )
            io_holder[0] = new_io
            if not new_io.opened:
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
                if self._source_timeline is not None:
                    self._send_io({"type": CMD_SOURCE_TIMELINE, "timeline": self._source_timeline})
                else:
                    self._send_io({"type": CMD_SET_TOTAL, "total": self.total_frames})
                target_idx = self.current_frame_idx
            self.seek(target_idx)

        if not self._run_on_main(_do_resume):
            with self._state_lock:
                closing = self._closing
            if not closing:
                app_core.warn("主线程调度器不可用，跳过导出后预览重建", "preview")
