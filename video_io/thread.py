"""主视频 IO 播放线程（VideoIOThread）。"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import deque
import contextlib
import inspect
from math import isfinite
import os
from queue import Empty, Queue
import subprocess
import threading
import time

import cv2
import numpy as np

import app_core
from media_utils import sanitize_cv_fps, sanitize_cv_total_frames
from source_guard import protect_source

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
    _PREFETCH_IDLE,
    _PREFETCH_READY,
    _PREFETCH_WORKING,
    _jump_pause_merged,
    _merge_skip_segs,
    _resize_to_rgb,
    _resolve_hook,
    _speed_step,
    video_file_key,
)
from .prefetch import _PrefetchTask, _PrefetchWorker, _VideoIOQuit
from .pts_index import _build_preview_pts_index
from .seek import _verified_seek_cap

class VideoIOThread(threading.Thread):
    """
    6B-Chain 双句柄单所有权契约的视频 IO 线程。
    主 cv2.VideoCapture 仅在 VideoIOThread 内串行操作；
    可选预读备胎句柄仅在 _PrefetchWorker 内操作；两个独立句柄可并行解码，
    单个句柄严格单线程独占、仅于闲置状态通过 _prefetch_lock 原子换手，
    避免同一句柄跨线程并发触发 FFmpeg async_lock 崩溃。
    """

    _GRAB_SEEK_THRESHOLD = 30  # 跨度超过此值改用 seek，避免长跨度 grab 阻塞
    _SCOPE_SCAN_LIMIT = 120
    _PREFETCH_MIN_SPAN = 30
    _PREFETCH_BASE_FRAMES = 3
    _PREFETCH_MAX_FRAMES = 30
    _PREFETCH_MAX_BYTES = 128 * 1024 * 1024
    _PREFETCH_ISLAND_MAX = 35
    _PREFETCH_SAFETY_MARGIN_S = 0.15

    _merge_skip_segs = staticmethod(_merge_skip_segs)

    def __init__(
        self,
        path: str,
        frame_q: Queue,
        *,
        on_output_cb=None,
        enable_prefetch: bool = True,
        ffmpeg_path: str | None = None,
        pts_index: PreviewPtsIndex | None = None,
        pts_cache_entry: tuple[VideoFileKey, PreviewPtsIndex] | None = None,
        enable_pts_index: bool = True,
        on_pts_ready_cb=None,
        known_total: int | None = None,
    ):
        super().__init__(daemon=True)
        self.path    = path
        self.frame_q = frame_q
        self._on_output_cb = on_output_cb
        self._on_pts_ready_cb = on_pts_ready_cb
        self._enable_prefetch = bool(enable_prefetch)
        self._ffmpeg_path = ffmpeg_path
        self.cmd_q: Queue = Queue()
        self._cmd_lock = threading.Lock()

        source_key = _resolve_hook("video_file_key", video_file_key, _ORIG_VIDEO_FILE_KEY, "video_io.common")(path) if enable_pts_index else None
        self.pts_source_key = source_key
        self._cap_released = False
        pinned = False
        with contextlib.ExitStack() as opening:
            if enable_pts_index and source_key is None and os.path.isfile(path):
                # The capture, background indexer and prefetcher must read the same recording.
                try:
                    self.path = opening.enter_context(_resolve_hook("protect_source", protect_source, _ORIG_PROTECT_SOURCE)(path, local_only=False))
                    pinned = True
                except OSError as exc:
                    app_core.warn(f"无法固定预览素材，使用单句柄与帧率时钟：{exc}", "video_io")
                    enable_pts_index = False
                    self._enable_prefetch = False
            self._cap = cv2.VideoCapture(self.path)
            try:
                self.opened = bool(self._cap.isOpened())
                self.fps = sanitize_cv_fps(self._cap.get(cv2.CAP_PROP_FPS), default=30.0)
                raw_total = sanitize_cv_total_frames(self._cap.get(cv2.CAP_PROP_FRAME_COUNT), default=0)
                self.total = (
                    int(known_total)
                    if (known_total is not None and int(known_total) > 0)
                    else raw_total
                )
                if source_key is not None and _resolve_hook("video_file_key", video_file_key, _ORIG_VIDEO_FILE_KEY, "video_io.common")(path) != source_key:
                    self.pts_source_key = None
                    enable_pts_index = False
                    self._enable_prefetch = False
                if self.pts_source_key is not None and pts_cache_entry is not None and pts_cache_entry[0] == self.pts_source_key:
                    pts_index = pts_cache_entry[1]
            except BaseException:
                self._release_cap_once()
                raise
            # An unsuccessful probe never starts a thread to release the source guard.
            self._preview_source = opening.pop_all() if self.opened and pinned else None
        safe_fps = self.fps
        self._safe_fps = safe_fps
        self._grab_seek_threshold = min(240, max(30, int(round(safe_fps * 3.0))))
        self._cur  = 0
        self._cap_pos: int | None = 0
        self._grabbed_pos: int | None = None
        self._cap_desynced = False
        self._seek_cancelled = False
        self._seek_failed = False
        self._interrupted_seek_cmd: dict | None = None
        self._source_timeline = None
        self._scope_tick_ms = 0.0
        self._scope_origin_ms = None
        self._scope_next = -1
        self._request = None

        self._pts_lock = threading.Lock()
        self._pts_proc_lock = threading.Lock()
        self._pts_cancel = threading.Event()
        self._pts_proc = None
        self._pts_thread: threading.Thread | None = None
        self._pts_shutdown_done = False
        self._enable_pts_index = bool(enable_pts_index)
        if not self._enable_pts_index:
            self._pts_index: PreviewPtsIndex | None = None
            self._pts_disabled = True
            self._pts_started = True
        elif pts_index is not None and not pts_index.pts:
            app_core.warn("传入空的 PreviewPtsIndex，降级原逻辑", "video_io")
            self._pts_index = None
            self._pts_disabled = True
            self._pts_started = True
        else:
            self._pts_index = pts_index
            self._pts_disabled = False
            self._pts_started = pts_index is not None

        self._playing     = False
        self._play_params: dict = {}
        self._pending_reanchor = False

        self._prefetched_frames: deque = deque()
        self._merged_skip_src = None
        self._merged_skip_segs: tuple = ()
        self._merged_skip_starts: tuple = ()
        self._prefetch_lock = threading.Lock()
        self._prefetch_cond = threading.Condition(self._prefetch_lock)
        self._prefetch_worker: _PrefetchWorker | None = None
        self._prefetch_state = _PREFETCH_IDLE
        self._prefetch_gen = 0
        self._prefetch_pending: _PrefetchTask | None = None
        self._prefetch_active_key: tuple | None = None
        self._prefetch_ready_frames: tuple = ()
        self._prefetch_ready_key: tuple | None = None
        self._prefetch_ready_next_pos: int | None = None
        self._prefetch_failed_key: tuple | None = None
        self._prefetch_release_req = False
        self._prefetch_exit_req = False
        self._standby_cap = None
        self._standby_pos: int | None = None
        self._standby_grabbed_pos: int | None = None
        self._standby_armed = False
        self._prefetch_shutdown_done = False

    def start(self) -> None:
        super().start()
        self._maybe_start_pts_indexer()

    @property
    def pts_index(self) -> PreviewPtsIndex | None:
        lock = getattr(self, "_pts_lock", None)
        if lock is None:
            return None
        with lock:
            if self._pts_disabled:
                return None
            return self._pts_index

    @property
    def pts_disabled(self) -> bool:
        lock = getattr(self, "_pts_lock", None)
        if lock is None:
            return bool(getattr(self, "_pts_disabled", False))
        with lock:
            return bool(self._pts_disabled)

    @property
    def enable_pts_index(self) -> bool:
        lock = getattr(self, "_pts_lock", None)
        if lock is None:
            return bool(getattr(self, "_enable_pts_index", True))
        with lock:
            return bool(self._enable_pts_index)

    def _update_pts_index(self, old_idx: PreviewPtsIndex, new_idx: PreviewPtsIndex) -> None:
        with self._pts_lock:
            if not self._pts_disabled and self._pts_index is old_idx:
                self._pts_index = new_idx

    def _emit_pts_ready(self, idx: PreviewPtsIndex | None) -> None:
        if idx is not None and self.pts_disabled:
            return
        cb = getattr(self, "_on_pts_ready_cb", None)
        cancel_ev = getattr(self, "_pts_cancel", None)
        if (cancel_ev is not None and cancel_ev.is_set()) or not callable(cb):
            return
        try:
            accepts_arg = True
            try:
                sig = inspect.signature(cb)
                params = sig.parameters.values()
                accepts_arg = any(
                    p.kind in (
                        inspect.Parameter.POSITIONAL_ONLY,
                        inspect.Parameter.POSITIONAL_OR_KEYWORD,
                        inspect.Parameter.VAR_POSITIONAL,
                    )
                    for p in params
                )
            except (TypeError, ValueError):
                accepts_arg = True
            if accepts_arg:
                cb(idx)
            else:
                cb()
        except Exception as exc:
            app_core.warn(f"PTS 索引就绪回调异常: {exc}", "video_io")

    def _disable_pts_index(self, old_idx: PreviewPtsIndex | None = None) -> None:
        changed = False
        lock = getattr(self, "_pts_lock", None)
        if lock is not None:
            with lock:
                if (
                    old_idx is None
                    or self._pts_index is old_idx
                    or (self._pts_index is not None and self._pts_index.pts is old_idx.pts)
                ):
                    changed = (not self._pts_disabled) or (self._pts_index is not None)
                    self._pts_disabled = True
                    self._pts_index = None
        else:
            if (
                old_idx is None
                or self._pts_index is old_idx
                or (self._pts_index is not None and self._pts_index.pts is old_idx.pts)
            ):
                changed = (not self._pts_disabled) or (self._pts_index is not None)
                self._pts_disabled = True
                self._pts_index = None
        if changed:
            self._emit_pts_ready(None)

    def _maybe_start_pts_indexer(self) -> None:
        if not hasattr(self, "_pts_proc_lock"):
            return
        with self._pts_proc_lock:
            if (
                not getattr(self, "_enable_pts_index", True)
                or self._pts_started
                or self._pts_cancel.is_set()
                or not self.opened
                or self._source_timeline is not None
                or not self.path
                or not os.path.isfile(self.path)
            ):
                return
            with self._pts_lock:
                if self._pts_disabled or self._pts_index is not None:
                    return
            self._pts_started = True
            t = threading.Thread(target=self._pts_index_worker, daemon=True, name="preview-pts-index")
            try:
                t.start()
            except RuntimeError as exc:
                with self._pts_lock:
                    self._pts_disabled = True
                app_core.warn(f"启动 PTS 索引线程失败，降级原逻辑: {exc}", "video_io")
                return
            self._pts_thread = t

    def _pts_index_worker(self) -> None:
        def _set_proc(proc):
            self._pts_proc = proc

        # A readable source without a stable file ID gets a fresh index for this IO only.
        # A detected replacement during open or construction must never publish its index.
        build_key = _resolve_hook("video_file_key", video_file_key, _ORIG_VIDEO_FILE_KEY, "video_io.common")(self.path)
        if (not self._enable_pts_index
                or (self.pts_source_key is None and self._preview_source is None)
                or (self.pts_source_key is not None and build_key != self.pts_source_key)):
            with self._pts_lock:
                self._pts_disabled = True
            return
        idx = _resolve_hook("_build_preview_pts_index", _build_preview_pts_index, _ORIG_BUILD_PREVIEW_PTS_INDEX, "video_io.pts_index")(
            self.path,
            self.total,
            ffmpeg_path=self._ffmpeg_path,
            cancel_event=self._pts_cancel,
            proc_lock=self._pts_proc_lock,
            on_proc=_set_proc,
        )
        if self._pts_cancel.is_set():
            return
        if idx is not None and _resolve_hook("video_file_key", video_file_key, _ORIG_VIDEO_FILE_KEY, "video_io.common")(self.path) != build_key:
            idx = None
        published: PreviewPtsIndex | None = None
        with self._pts_lock:
            if idx is None:
                self._pts_disabled = True
            elif not self._pts_disabled and self._pts_index is None:
                self._pts_index = idx
                published = idx
        if published is not None:
            self._emit_pts_ready(published)

    def _cancel_pts_indexer(self) -> None:
        if not hasattr(self, "_pts_cancel"):
            return
        self._pts_cancel.set()
        with self._pts_proc_lock:
            proc = self._pts_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except (OSError, subprocess.SubprocessError) as exc:
                app_core.warn(f"终止 PTS 索引子进程异常: {exc}", "video_io")

    def _shutdown_pts_indexer(self) -> None:
        if getattr(self, "_pts_shutdown_done", False):
            return
        self._pts_shutdown_done = True
        if not hasattr(self, "_pts_cancel"):
            return
        self._cancel_pts_indexer()
        with self._pts_proc_lock:
            t = self._pts_thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=1.0)
            if t.is_alive():
                with self._pts_proc_lock:
                    proc = self._pts_proc
                if proc is not None and proc.poll() is None:
                    try:
                        proc.kill()
                    except (OSError, subprocess.SubprocessError) as exc:
                        app_core.warn(f"强杀 PTS 索引子进程异常: {exc}", "video_io")
                t.join(timeout=1.0)
        with self._pts_proc_lock:
            if t is not None and not t.is_alive():
                self._pts_thread = None

    # ------------------------------------------------------------------
    # cap 操作（仅本线程调用）
    # ------------------------------------------------------------------

    def _invalidate_local_prefetch(self, *, sync_cap: bool = False):
        had_local = bool(getattr(self, "_prefetched_frames", None))
        if had_local:
            self._prefetched_frames.clear()
        grabbed_pos = getattr(self, "_grabbed_pos", None)
        if (
            sync_cap
            and self._source_timeline is None
            and not getattr(self, "_cap_released", False)
            and self._cap is not None
            and (
                getattr(self, "_cap_desynced", False)
                or (
                    grabbed_pos != self._cur
                    and self._cap_pos != self._cur
                    and (had_local or self._cap_pos is not None or grabbed_pos is not None)
                )
            )
        ):
            self._seek_cap(self._cur)

    def _seek_cap(self, frame_idx: int):
        self._seek_cancelled = False
        self._seek_failed = False
        self._cap_desynced = False
        if getattr(self, "_prefetched_frames", None):
            self._prefetched_frames.clear()
        if self._source_timeline is None:
            pts_idx = self.pts_index
            if pts_idx is not None:
                state_out: dict = {}
                ok, cap_pos, grabbed_pos = _resolve_hook("_verified_seek_cap", _verified_seek_cap, _ORIG_VERIFIED_SEEK_CAP, "video_io.seek")(
                    self._cap,
                    frame_idx,
                    self.total,
                    pts_idx,
                    video_path=self.path,
                    cancel_check=lambda: not self.cmd_q.empty(),
                    state_out=state_out,
                )
                if state_out.get("disabled"):
                    self._disable_pts_index(pts_idx)
                elif state_out.get("pts_index") is not None and state_out["pts_index"] is not pts_idx:
                    self._update_pts_index(pts_idx, state_out["pts_index"])
                self._cap_pos = cap_pos
                self._grabbed_pos = grabbed_pos
                if not ok:
                    if state_out.get("cancelled") or not self.cmd_q.empty():
                        self._cap_desynced = True
                        self._seek_cancelled = True
                    elif state_out.get("eof") and 0 < frame_idx >= self.total - 5:
                        self._cap_desynced = False
                    else:
                        self._cap_desynced = True
                        self._seek_failed = True
            else:
                self._grabbed_pos = None
                ok = self._cap.set(cv2.CAP_PROP_POS_FRAMES, frame_idx)
                self._cap_pos = frame_idx if ok else None
        self._cur = frame_idx

    def _grab_n(self, n: int):
        """跳过 n 帧：小跨度 grab（不解码），大跨度直接 seek（O(1)）"""
        if n <= 0:
            return
        if self._source_timeline is not None:
            self._cur = min(self._cur + n, self.total)
            return
        target = min(self._cur + n, self.total)
        if target >= self.total:
            self._invalidate_local_prefetch(sync_cap=False)
            self._grabbed_pos = None
            self._cur = self.total
            return
        if n > self._grab_seek_threshold:
            self._invalidate_local_prefetch(sync_cap=False)
            self._seek_cap(target)
        else:
            grab_count = n
            if (
                getattr(self, "_cap_desynced", False)
                or getattr(self, "_seek_failed", False)
                or getattr(self, "_prefetched_frames", None)
                or (self._cap_pos is not None and self._cap_pos != self._cur)
            ):
                if (
                    not getattr(self, "_cap_desynced", False)
                    and not getattr(self, "_seek_failed", False)
                    and self._cap_pos is not None
                    and self._cur <= self._cap_pos <= target
                ):
                    self._invalidate_local_prefetch(sync_cap=False)
                    grab_count = target - self._cap_pos
                    self._cur = self._cap_pos
                    self._grabbed_pos = None
                else:
                    self._seek_cap(target)
                    return
            else:
                self._grabbed_pos = None
            for i in range(grab_count):
                if i > 0 and (i & 15) == 0 and not self.cmd_q.empty():
                    break
                if not self._cap.grab():
                    self._cap_pos = None
                    self._grabbed_pos = None
                    break
                grabbed_idx = self._cur
                self._cur += 1
                if self._cap_pos is not None:
                    self._cap_pos = self._cur
                    self._grabbed_pos = grabbed_idx

    def _read_one(self):
        if self._source_timeline is None:
            if getattr(self, "_seek_failed", False):
                return False, None
            grabbed_pos = getattr(self, "_grabbed_pos", None)
            if getattr(self, "_cap_desynced", False) or (
                grabbed_pos != self._cur
                and (
                    getattr(self, "_prefetched_frames", None)
                    or (self._cap_pos is not None and self._cap_pos != self._cur)
                )
            ):
                self._invalidate_local_prefetch(sync_cap=True)
                if (
                    getattr(self, "_seek_cancelled", False)
                    or getattr(self, "_seek_failed", False)
                    or getattr(self, "_cap_desynced", False)
                ):
                    return False, None
                grabbed_pos = getattr(self, "_grabbed_pos", None)
            elif getattr(self, "_prefetched_frames", None):
                self._prefetched_frames.clear()
            if grabbed_pos == self._cur:
                ret, frame = self._cap.retrieve()
                self._grabbed_pos = None
                if ret:
                    self._cur += 1
                    self._cap_pos = self._cur
                else:
                    self._cap_pos = None
                return ret, frame
            self._grabbed_pos = None
            ret, frame = self._cap.read()
            if ret:
                self._cur += 1
                if self._cap_pos is not None:
                    self._cap_pos = self._cur
            else:
                self._cap_pos = None
            return ret, frame
        elif self._locate_source_frame(self._cur):
            ret, frame = self._cap.retrieve()
        else:
            ret, frame = False, None
        if ret:
            self._cur += 1
        return ret, frame

    def _grab_source_index(self) -> int:
        """Read the displayed PTS, without trusting OpenCV's post-seek frame counter."""
        if not self._cap.grab():
            self._scope_next = -1
            return -1
        pts = self._source_timeline.pts
        stamp_ms = self._cap.get(cv2.CAP_PROP_POS_MSEC)
        ticks = (stamp_ms - self._scope_origin_ms) / self._scope_tick_ms
        if not isfinite(ticks) or abs(ticks - round(ticks)) >= 0.25:
            self._scope_next = -1
            return -1
        stamp = pts[0] + round(ticks)
        idx = bisect_left(pts, stamp)
        if idx == len(pts) or pts[idx] != stamp:
            self._scope_next = -1
            return -1
        self._scope_next = idx + 1
        return idx

    def _scan_source_frames(self, target: int, limit: int) -> bool:
        for remaining in range(limit, -1, -1):
            if not self.cmd_q.empty():
                return False
            landed = self._grab_source_index()
            if landed == target:
                return True
            if landed < 0 or not 0 < target - landed <= remaining:
                return False
        return False

    def _reopen_source_capture(self, expected_origin_ms=None) -> bool:
        self._scope_origin_ms = None
        self._scope_next = -1
        self._cap_pos = None
        self._grabbed_pos = None
        if not self._cap.open(self.path, cv2.CAP_FFMPEG):
            return False
        self._cap_released = False
        if not self._cap.grab():
            return False
        first_ms = self._cap.get(cv2.CAP_PROP_POS_MSEC)
        if not isfinite(first_ms):
            return False
        if expected_origin_ms is not None and abs(first_ms - expected_origin_ms) >= self._scope_tick_ms / 4:
            return False
        self._scope_origin_ms = first_ms
        self._scope_next = 1
        return True

    def _decode_source_forward(self, target: int) -> bool:
        for expected in range(self._scope_next, target + 1):
            if not self.cmd_q.empty() or self._grab_source_index() != expected:
                return False
        return self.cmd_q.empty()

    def _locate_source_frame(self, target: int) -> bool:
        if not 0 <= target < self.total or self._scope_origin_ms is None:
            return False
        if self._scope_next == target + 1:
            return True
        if 0 <= self._scope_next <= target < self._scope_next + self._GRAB_SEEK_THRESHOLD:
            if self._scan_source_frames(target, target - self._scope_next):
                return True

        pts = self._source_timeline.pts
        earlier = max(0, target - self._SCOPE_SCAN_LIMIT // 2)
        attempts = (
            (cv2.CAP_PROP_POS_FRAMES, target, self._GRAB_SEEK_THRESHOLD),
            (cv2.CAP_PROP_POS_MSEC, self._scope_origin_ms + (pts[target] - pts[0]) * self._scope_tick_ms,
             self._SCOPE_SCAN_LIMIT),
            (cv2.CAP_PROP_POS_FRAMES, earlier, self._SCOPE_SCAN_LIMIT),
            (cv2.CAP_PROP_POS_MSEC, self._scope_origin_ms + (pts[earlier] - pts[0]) * self._scope_tick_ms,
             self._SCOPE_SCAN_LIMIT),
        )
        for prop, value, limit in attempts:
            if not self.cmd_q.empty():
                return False
            self._scope_next = -1
            if self._cap.set(prop, value) and self._scan_source_frames(target, limit):
                return True
        if 0 <= self._scope_next <= target and self._decode_source_forward(target):
            return True
        if not self.cmd_q.empty() or not self._reopen_source_capture(self._scope_origin_ms):
            return False
        return self._decode_source_forward(target)

    # ------------------------------------------------------------------
    # 静态辅助
    # ------------------------------------------------------------------

    @staticmethod
    def jump_pause(cur: int, pause_segs: list) -> int:
        """
        循环跳过所有删除区，直到落点不在任何区间内。
        处理相邻/连续删除区（如暂停→普通→暂停紧挨着）：
        单次跳完第一个区间后落点可能仍在第二个区间，继续跳直到稳定。
        """
        while True:
            jumped = cur
            for ti, to in pause_segs:
                if to > ti and ti <= cur < to:
                    jumped = to
                    break
            if jumped == cur:
                return cur
            cur = jumped

    speed_step = staticmethod(_speed_step)

    # ------------------------------------------------------------------
    # 队列辅助
    # ------------------------------------------------------------------

    def _flush_frame_q(self):
        while True:
            try:
                self.frame_q.get_nowait()
            except Empty:
                break

    def _push_frame(self, cur_idx: int, frame: np.ndarray, canvas_wh: tuple):
        """缩放到画布尺寸，转 RGB，推入帧队列（满则丢旧）"""
        self._push_output(cur_idx, _resize_to_rgb(frame, canvas_wh))

    def _push_output(self, idx, payload):
        if self.frame_q.full():
            try:
                self.frame_q.get_nowait()
            except Empty:
                pass
        self.frame_q.put((idx, payload, self._request))
        cb = self._on_output_cb
        if cb is not None:
            try:
                cb()
            except (RuntimeError, TypeError, ValueError, OSError, AttributeError) as exc:
                app_core.warn(f"VideoIO 输出回调异常: {exc}", "video_io")

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------

    def _release_cap_once(self):
        if not getattr(self, "_cap_released", False) and self._cap is not None:
            self._cap_released = True
            try:
                self._cap.release()
            finally:
                if guard := getattr(self, "_preview_source", None):
                    guard.close()

    def _ensure_prefetch_worker(self) -> None:
        if self._prefetch_worker is not None and self._prefetch_worker.is_alive():
            return
        with self._prefetch_lock:
            self._prefetch_exit_req = False
            self._prefetch_release_req = False
            if self._prefetch_worker is None or not self._prefetch_worker.is_alive():
                worker = _PrefetchWorker(self)
                self._prefetch_worker = worker
                worker.start()

    def _has_prefetchable_skip(self) -> bool:
        return any((to - ti) > self._PREFETCH_MIN_SPAN for ti, to in self._merged_skip_segs)

    def _invalidate_prefetch_epoch(self, *, release_standby: bool = False) -> None:
        if getattr(self, "_prefetched_frames", None):
            self._prefetched_frames.clear()
        if not hasattr(self, "_prefetch_lock"):
            return
        with self._prefetch_lock:
            self._prefetch_gen += 1
            self._prefetch_pending = None
            self._prefetch_active_key = None
            self._prefetch_ready_frames = ()
            self._prefetch_ready_key = None
            self._prefetch_ready_next_pos = None
            self._prefetch_failed_key = None
            if self._prefetch_state == _PREFETCH_READY:
                self._prefetch_state = _PREFETCH_IDLE
            if release_standby:
                if (
                    self._standby_cap is not None
                    or self._prefetch_state == _PREFETCH_WORKING
                    or self._standby_armed
                ):
                    self._prefetch_release_req = True
                self._standby_armed = False
            self._prefetch_cond.notify_all()

    def _shutdown_prefetch(self) -> None:
        if getattr(self, "_prefetch_shutdown_done", False):
            return
        self._prefetch_shutdown_done = True
        if getattr(self, "_prefetched_frames", None):
            self._prefetched_frames.clear()
        if not hasattr(self, "_prefetch_lock"):
            return
        with self._prefetch_lock:
            self._prefetch_gen += 1
            self._prefetch_pending = None
            self._prefetch_active_key = None
            self._prefetch_ready_frames = ()
            self._prefetch_ready_key = None
            self._prefetch_ready_next_pos = None
            self._prefetch_failed_key = None
            self._prefetch_release_req = True
            self._prefetch_exit_req = True
            self._standby_armed = False
            if self._prefetch_state == _PREFETCH_READY:
                self._prefetch_state = _PREFETCH_IDLE
            worker = self._prefetch_worker
            self._prefetch_cond.notify_all()
        if worker is not None:
            worker.join(timeout=1.0)
            if worker.is_alive():
                app_core.warn("预读后台线程停止超时，保留守护清理", "video_io")
                return
        leftover_cap = None
        with self._prefetch_lock:
            leftover_cap = self._standby_cap
            self._standby_cap = None
            self._standby_pos = None
            self._standby_grabbed_pos = None
            self._prefetch_worker = None
            self._prefetch_exit_req = False
            self._prefetch_release_req = False
            self._prefetch_state = _PREFETCH_IDLE
        if leftover_cap is not None:
            try:
                leftover_cap.release()
            except (cv2.error, OSError, RuntimeError) as exc:
                app_core.warn(f"预读残留副句柄释放异常: {exc}", "video_io")

    def _try_take_prefetch(self, target_idx: int, canvas_wh: tuple) -> bool:
        if (
            not getattr(self, "_enable_prefetch", False)
            or self._source_timeline is not None
            or getattr(self, "_cap_released", False)
        ):
            return False
        with self._prefetch_lock:
            if (
                self._prefetch_state != _PREFETCH_READY
                or self._prefetch_ready_key != (self._prefetch_gen, target_idx, canvas_wh)
                or self._standby_cap is None
                or not self._prefetch_ready_frames
            ):
                return False
            new_cap = self._standby_cap
            new_pos = self._prefetch_ready_next_pos
            new_grabbed = self._standby_grabbed_pos
            ready_frames = self._prefetch_ready_frames
            old_cap = self._cap
            old_pos = self._cap_pos
            old_grabbed = self._grabbed_pos

            self._cap = new_cap
            self._cap_released = False
            self._cap_pos = new_pos
            self._grabbed_pos = new_grabbed
            self._cap_desynced = False
            self._seek_cancelled = False
            self._seek_failed = False
            self._prefetched_frames = deque(ready_frames)
            self._cur = target_idx

            self._standby_cap = old_cap
            self._standby_pos = old_pos
            self._standby_grabbed_pos = old_grabbed
            self._prefetch_ready_frames = ()
            self._prefetch_ready_key = None
            self._prefetch_ready_next_pos = None
            self._prefetch_active_key = None
            self._prefetch_state = _PREFETCH_IDLE
            self._prefetch_cond.notify_all()
        return True

    def _jump_via_prefetch(self, target_idx: int, canvas_wh: tuple) -> bool:
        if (
            not getattr(self, "_enable_prefetch", False)
            or self._source_timeline is not None
            or target_idx >= self.total
        ):
            return False
        while self._prefetched_frames and self._prefetched_frames[0][0] < target_idx:
            self._prefetched_frames.popleft()
        if self._prefetched_frames and self._prefetched_frames[0][0] == target_idx:
            self._cur = target_idx
            return True
        self._prefetched_frames.clear()
        return self._try_take_prefetch(target_idx, canvas_wh)

    def _find_prefetch_target(self, scan_from: int, limit: int, cap_pos: int):
        merged = self._merged_skip_segs
        starts = self._merged_skip_starts
        if not merged or scan_from >= limit:
            return None
        idx = bisect_right(starts, scan_from)
        if idx > 0 and merged[idx - 1][1] > scan_from:
            idx -= 1
        skipped_before = 0
        min_span = self._PREFETCH_MIN_SPAN
        for i in range(idx, len(merged)):
            ti, to = merged[i]
            if ti >= limit:
                break
            if to <= scan_from:
                continue
            eff_start = max(ti, scan_from)
            if to < self.total and (to - eff_start) > min_span:
                return to, eff_start, skipped_before
            if to > cap_pos:
                skipped_before += to - max(ti, cap_pos)
        return None

    def _maybe_dispatch_prefetch(
        self,
        pp: dict,
        canvas_wh: tuple,
        preview_step: int,
        speed_mult: float,
    ) -> None:
        if (
            not getattr(self, "_enable_prefetch", False)
            or self._source_timeline is not None
            or not getattr(self, "opened", True)
            or getattr(self, "_cap_released", False)
            or not pp.get("skip_trimmed", True)
            or not self._merged_skip_segs
        ):
            return
        cap_pos = self._cap_pos if self._cap_pos is not None else self._cur
        scan_from = max(self._cur, cap_pos)
        if scan_from >= self.total:
            return
        step_i = max(1, int(preview_step))
        effective_speed = step_i / max(0.05, float(speed_mult))
        lookahead_frames = min(300, max(90, int(round(self._safe_fps * 2.5 * effective_speed))))
        limit = min(self.total, scan_from + lookahead_frames)
        found = self._find_prefetch_target(scan_from, limit, cap_pos)
        if found is None:
            if self._standby_armed:
                with self._prefetch_lock:
                    if self._prefetch_active_key is not None and self._prefetch_active_key[1] <= self._cur:
                        self._prefetch_active_key = None
                        if self._prefetch_state == _PREFETCH_READY:
                            self._prefetch_ready_frames = ()
                            self._prefetch_ready_key = None
                            self._prefetch_ready_next_pos = None
                            self._prefetch_state = _PREFETCH_IDLE
            return

        target_idx, eff_start, skipped_before = found
        frames_ahead = len(self._prefetched_frames) + max(0, eff_start - cap_pos - skipped_before)
        eta = time.perf_counter() + frames_ahead / max(1.0, self._safe_fps * effective_speed)

        with self._prefetch_lock:
            gen = self._prefetch_gen
            key = (gen, target_idx, canvas_wh)
            if key == self._prefetch_failed_key or key == self._prefetch_active_key:
                return
            if self._prefetch_state == _PREFETCH_READY and self._prefetch_ready_key == key:
                return
            task = _PrefetchTask(
                gen=gen,
                target_idx=target_idx,
                canvas_wh=canvas_wh,
                eta=eta,
                merged_segs=self._merged_skip_segs,
                merged_starts=self._merged_skip_starts,
                speed_segs=tuple(pp.get("speed_segs", ())),
                speedup_1x=bool(pp.get("speedup_1x", False)),
                speedup_02=bool(pp.get("speedup_02", False)),
                speedup_02_factor=int(pp.get("speedup_02_factor", 2)),
                preview_step=step_i,
                total=int(self.total),
                grab_seek_threshold=int(self._grab_seek_threshold),
                max_frames=int(self._PREFETCH_MAX_FRAMES),
                max_bytes=int(self._PREFETCH_MAX_BYTES),
                base_frames=int(self._PREFETCH_BASE_FRAMES),
                island_max=int(self._PREFETCH_ISLAND_MAX),
                safety_margin_s=float(self._PREFETCH_SAFETY_MARGIN_S),
                pts_index=self.pts_index,
            )
            self._prefetch_active_key = key
            self._prefetch_pending = task
            if self._prefetch_state == _PREFETCH_READY:
                self._prefetch_ready_frames = ()
                self._prefetch_ready_key = None
                self._prefetch_ready_next_pos = None
                self._prefetch_state = _PREFETCH_IDLE
            self._standby_armed = True
            self._prefetch_cond.notify_all()
        self._ensure_prefetch_worker()

    def _wait_frame_interval(self, deadline: float) -> bool:
        """高分辨率分片等待直到 deadline；期间收到命令立即处理并返回 True。"""
        while True:
            try:
                cmd = self.cmd_q.get_nowait()
            except Empty:
                cmd = None
            if cmd is not None:
                self._handle_cmd(cmd)
                return True
            rem = deadline - time.perf_counter()
            if not (rem > 0.0004):
                return False
            time.sleep(min(0.002, rem))

    def run(self):
        base_frame_dur = 1.0 / self._safe_fps
        try:
            if hasattr(self, "_maybe_start_pts_indexer"):
                self._maybe_start_pts_indexer()
            while True:
                if not self._playing:
                    # 阻塞等命令
                    cmd = self.cmd_q.get()
                    self._handle_cmd(cmd)
                    continue

                # 播放中：优先响应命令
                try:
                    cmd = self.cmd_q.get_nowait()
                    self._handle_cmd(cmd)
                    continue
                except Empty:
                    pass

                if not self._playing:
                    continue

                if self._source_timeline is not None and (self._prefetched_frames or self._standby_armed):
                    self._invalidate_prefetch_epoch(release_standby=True)

                t0 = time.perf_counter()
                pp           = self._play_params
                pause_segs   = pp['pause_segs']
                if pause_segs is not self._merged_skip_src:
                    self._merged_skip_src = pause_segs
                    self._merged_skip_segs, self._merged_skip_starts = _merge_skip_segs(pause_segs)
                    self._invalidate_prefetch_epoch(
                        release_standby=(
                            not bool(self._play_params.get('skip_trimmed', True))
                            or not self._has_prefetchable_skip()
                        )
                    )
                skip_trim    = pp['skip_trimmed']
                preview_step = pp['preview_step']
                # speed_multiplier > 1 → 慢速（帧间隔放大）；= 1 → 正常/加速（靠step）
                speed_mult   = pp.get('speed_multiplier', 1.0)
                frame_dur    = base_frame_dur * speed_mult
                canvas_wh    = pp['canvas_wh']

                # 1. 跳过暂停裁剪区
                jumped_pause = False
                if skip_trim:
                    jumped = _jump_pause_merged(self._cur, self._merged_skip_segs, self._merged_skip_starts)
                    if jumped != self._cur:
                        jumped_pause = True
                        if not (self._source_timeline is None and self._jump_via_prefetch(jumped, canvas_wh)):
                            self._grab_n(jumped - self._cur)
                            if self._source_timeline is None:
                                self._flush_frame_q()
                        try:
                            cmd = self.cmd_q.get_nowait()
                            self._handle_cmd(cmd)
                            continue
                        except Empty:
                            pass

                if self._cur >= self.total:
                    self._pending_reanchor = False
                    self._playing = False
                    self._invalidate_prefetch_epoch(release_standby=True)
                    self._push_output(None, None)
                    continue

                # 2. 步幅
                s_step     = self.speed_step(self._cur, pp['speed_segs'],
                                             pp['speedup_1x'], pp['speedup_02'],
                                             pp['speedup_02_factor'])
                total_step = preview_step * s_step

                # 3. 读帧
                prefetched_rgb = None
                if (
                    self._source_timeline is None
                    and self._prefetched_frames
                    and self._prefetched_frames[0][0] == self._cur
                ):
                    _, prefetched_rgb = self._prefetched_frames.popleft()
                    read_pos = self._cur
                    self._cur += 1
                    frame = None
                else:
                    ret, frame = self._read_one()
                    if not ret:
                        if getattr(self, "_seek_cancelled", False):
                            self._seek_cancelled = False
                            continue
                        self._pending_reanchor = False
                        self._playing = False
                        self._invalidate_prefetch_epoch(release_standby=True)
                        if (
                            self._source_timeline is None
                            and not getattr(self, "_seek_failed", False)
                            and self.total > 0
                            and 0 < self._cur >= self.total - 5
                        ):
                            self.total = self._cur
                            self._push_output(None, None)
                        else:
                            self._preview_read_failed(self._cur)
                        continue
                    read_pos = self._cur - 1
                if jumped_pause or self._pending_reanchor:
                    t0 = time.perf_counter()
                self._pending_reanchor = False

                if self._source_timeline is not None:
                    pts = self._source_timeline.pts
                    duration = (pts[read_pos + 1] - pts[read_pos]
                                if read_pos + 1 < self.total else self._source_timeline.last_duration)
                    frame_dur = duration * self._scope_tick_ms / 1000 * speed_mult

                # 4. 变速 / 预览跳帧
                skip = total_step - 1
                if skip > 0:
                    step4_jumped = False
                    if skip_trim:
                        landed = _jump_pause_merged(
                            self._cur + skip, self._merged_skip_segs, self._merged_skip_starts
                        )
                        if landed != self._cur + skip:
                            step4_jumped = True
                            if not (self._source_timeline is None and self._jump_via_prefetch(landed, canvas_wh)):
                                self._grab_n(landed - self._cur)
                                if self._source_timeline is None:
                                    self._flush_frame_q()
                        else:
                            self._grab_n(skip)
                    else:
                        self._grab_n(skip)
                    if step4_jumped:
                        if self._source_timeline is None:
                            t0 = time.perf_counter()
                        else:
                            self._pending_reanchor = True
                    if not self.cmd_q.empty():
                        continue

                # 5. 推帧
                if prefetched_rgb is not None:
                    self._push_output(read_pos, prefetched_rgb)
                else:
                    self._push_frame(read_pos, frame, canvas_wh)
                if self.cmd_q.empty():
                    self._maybe_dispatch_prefetch(pp, canvas_wh, preview_step, speed_mult)

                # 6. 高分辨率分片帧率控制
                self._wait_frame_interval(t0 + frame_dur)
        except _VideoIOQuit:
            return
        finally:
            self._shutdown_prefetch()
            if hasattr(self, "_shutdown_pts_indexer"):
                self._shutdown_pts_indexer()
            self._release_cap_once()

    # ------------------------------------------------------------------
    # 命令处理
    # ------------------------------------------------------------------

    def _preview_read_failed(self, frame_idx: int):
        if not self.cmd_q.empty():
            return
        if self._source_timeline is not None:
            self._push_output(None, f'预览无法定位源帧 {frame_idx}')
        else:
            msg = None if frame_idx >= self.total else f'预览读取第 {frame_idx} 帧失败'
            self._push_output(None, msg)

    def _handle_cmd(self, cmd: dict):
        t = cmd['type']
        if t != CMD_SET_TOTAL or 'request' in cmd:
            self._request = cmd.get('request')
        has_prefetch = hasattr(self, "_prefetch_lock")
        if t in (CMD_QUIT, CMD_STOP, CMD_SOURCE_TIMELINE, CMD_SEEK, CMD_SEEK_LATEST, CMD_PLAY):
            self._pending_reanchor = False
            self._interrupted_seek_cmd = None
            self._seek_cancelled = False

        if t == CMD_QUIT:
            self._playing = False
            if has_prefetch:
                self._shutdown_prefetch()
            if hasattr(self, "_shutdown_pts_indexer"):
                self._shutdown_pts_indexer()
            self._release_cap_once()
            raise _VideoIOQuit

        elif t == CMD_STOP:
            self._playing = False
            if has_prefetch:
                self._invalidate_prefetch_epoch(release_standby=True)
            self._flush_frame_q()

        elif t == CMD_SOURCE_TIMELINE:
            self._playing = False
            if has_prefetch:
                self._invalidate_prefetch_epoch(release_standby=True)
            if hasattr(self, "_shutdown_pts_indexer"):
                self._shutdown_pts_indexer()
            self._flush_frame_q()
            self._source_timeline = cmd['timeline']
            self.total = len(self._source_timeline.pts)
            self._scope_tick_ms = float(self._source_timeline.time_base * 1000)
            self._cap_pos = None
            self._grabbed_pos = None
            self._cap_desynced = False
            self._seek_failed = False
            self._reopen_source_capture()

        elif t == CMD_SET_TOTAL:
            self.total = max(0, int(cmd['total']))
            if has_prefetch:
                self._invalidate_prefetch_epoch(release_standby=False)
            resume_seek = getattr(self, "_interrupted_seek_cmd", None)
            if (
                resume_seek is not None
                and not getattr(self, "_playing", False)
                and hasattr(self, "cmd_q")
                and self.cmd_q.empty()
            ):
                self._interrupted_seek_cmd = None
                if self.total > 0:
                    resume_cmd = dict(resume_seek)
                    resume_cmd['frame'] = max(0, min(int(resume_cmd['frame']), self.total - 1))
                    if cmd.get('request') is not None:
                        resume_cmd['request'] = cmd['request']
                    self._handle_cmd(resume_cmd)

        elif t in (CMD_SEEK, CMD_SEEK_LATEST):
            self._playing = False
            if has_prefetch:
                self._invalidate_prefetch_epoch(release_standby=True)
            self._flush_frame_q()
            frame_idx  = cmd['frame']
            canvas_wh  = cmd['canvas_wh']
            pause_segs = cmd.get('pause_segs', [])
            skip_trim  = cmd.get('skip_trimmed', True)

            # CMD_SEEK（播放 seek）才跳过裁剪区
            # CMD_SEEK_LATEST（拖动/点击）允许停在裁剪区内
            if skip_trim and t == CMD_SEEK:
                frame_idx = self.jump_pause(frame_idx, pause_segs)

            self._seek_cap(frame_idx)
            if getattr(self, "_seek_cancelled", False):
                self._seek_cancelled = False
                self._interrupted_seek_cmd = dict(cmd)
                return
            if getattr(self, "_seek_failed", False):
                self._preview_read_failed(frame_idx)
                return
            ret, frame = self._read_one()
            if ret:
                self._push_frame(frame_idx, frame, canvas_wh)
            elif getattr(self, "_seek_cancelled", False) or (
                self._source_timeline is not None and not self.cmd_q.empty()
            ):
                self._seek_cancelled = False
                self._interrupted_seek_cmd = dict(cmd)
            else:
                self._preview_read_failed(frame_idx)

        elif t == CMD_PLAY:
            self._flush_frame_q()
            self._play_params = cmd['params']
            pause_segs = self._play_params.get('pause_segs', ())
            self._merged_skip_src = pause_segs
            self._merged_skip_segs, self._merged_skip_starts = _merge_skip_segs(pause_segs)
            if has_prefetch:
                self._invalidate_prefetch_epoch(
                    release_standby=(
                        not bool(self._play_params.get('skip_trimmed', True))
                        or not self._has_prefetchable_skip()
                    )
                )
            start_frame = cmd['params']['start_frame']
            if (
                self._source_timeline is None
                and start_frame == self._cur
                and not getattr(self, "_cap_desynced", False)
                and not getattr(self, "_seek_failed", False)
            ):
                grabbed_pos = getattr(self, "_grabbed_pos", None)
                already_at_start = (
                    grabbed_pos == start_frame
                    or (grabbed_pos is None and self._cap_pos == start_frame)
                )
                if not already_at_start:
                    if (
                        (grabbed_pos is None or (self._cap_pos is not None and grabbed_pos < self._cap_pos))
                        and self._cap_pos is not None
                        and 0 <= start_frame - self._cap_pos <= self._grab_seek_threshold
                    ):
                        gap = start_frame - self._cap_pos
                        self._cur = self._cap_pos
                        self._grabbed_pos = None
                        if gap > 0:
                            self._grab_n(gap)
                    else:
                        self._seek_cap(start_frame)
            else:
                self._seek_cap(start_frame)
            self._playing = True

    # ------------------------------------------------------------------
    # 外部接口（线程安全）
    # ------------------------------------------------------------------

    def send(self, cmd: dict):
        """发送命令。CMD_SEEK_LATEST 会丢弃积压的旧同类命令（节流，原子执行防乱序与空窗）"""
        q = self.cmd_q
        if cmd['type'] == CMD_SEEK_LATEST:
            if (
                hasattr(q, "mutex")
                and hasattr(q, "queue")
                and hasattr(q, "not_empty")
                and getattr(q, "maxsize", 0) == 0
            ):
                with q.mutex:
                    kept = [old for old in q.queue if old['type'] != CMD_SEEK_LATEST]
                    removed = len(q.queue) - len(kept)
                    q.queue.clear()
                    q.queue.extend(kept)
                    q.queue.append(cmd)
                    if hasattr(q, "unfinished_tasks"):
                        q.unfinished_tasks = max(0, q.unfinished_tasks - removed + 1)
                    q.not_empty.notify()
                return
            lock = getattr(self, "_cmd_lock", None)
            with (lock if lock is not None else contextlib.nullcontext()):
                kept = []
                while True:
                    try:
                        old = q.get_nowait()
                        if old['type'] != CMD_SEEK_LATEST:
                            kept.append(old)
                    except Empty:
                        break
                for c in kept:
                    q.put(c)
                q.put(cmd)
            return
        q.put(cmd)

    def stop_and_quit(self):
        """优雅退出（程序关闭时调用）"""
        if hasattr(self, "_cancel_pts_indexer"):
            self._cancel_pts_indexer()
        try:
            self.cmd_q.put({'type': CMD_QUIT})
        except Exception:
            pass


_ORIG_VIDEO_FILE_KEY = video_file_key
_ORIG_PROTECT_SOURCE = protect_source
_ORIG_BUILD_PREVIEW_PTS_INDEX = _build_preview_pts_index
_ORIG_VERIFIED_SEEK_CAP = _verified_seek_cap
