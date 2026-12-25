"""6B-Chain 备胎 VideoCapture 后台连环预读工人。"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
import threading
import time
from typing import TYPE_CHECKING

import cv2
import numpy as np

import app_core

from .common import (
    PreviewPtsIndex,
    _MISSING,
    _PREFETCH_IDLE,
    _PREFETCH_READY,
    _PREFETCH_WORKING,
    _resize_to_rgb,
    _resolve_hook,
    _speed_step,
)
from .seek import _verified_seek_cap

if TYPE_CHECKING:
    from .thread import VideoIOThread

@dataclass(frozen=True, slots=True)
class _PrefetchTask:
    gen: int
    target_idx: int
    canvas_wh: tuple
    eta: float
    merged_segs: tuple
    merged_starts: tuple
    speed_segs: tuple
    speedup_1x: bool
    speedup_02: bool
    speedup_02_factor: int
    preview_step: int
    total: int
    grab_seek_threshold: int
    max_frames: int
    max_bytes: int
    base_frames: int
    island_max: int
    safety_margin_s: float
    pts_index: PreviewPtsIndex | None = None

    @property
    def key(self) -> tuple:
        return (self.gen, self.target_idx, self.canvas_wh)


class _VideoIOQuit(Exception):
    """VideoIOThread 内部退出哨兵异常。"""


class _PrefetchWorker(threading.Thread):
    """独占备胎 VideoCapture 的预读后台线程，禁止持锁执行任何 OpenCV I/O。"""

    def __init__(self, io: "VideoIOThread"):
        super().__init__(daemon=True)
        self._io = io
        self._cap = None
        self._cap_pos: int | None = None
        self._grabbed_pos: int | None = None
        self._ema_seek_s: float = 0.22
        self._ema_grab_per_f: float = 0.0014
        self._ema_frame_s: float = 0.009

    def _is_cancelled(self, task: _PrefetchTask) -> bool:
        io = self._io
        with io._prefetch_lock:
            return (
                io._prefetch_exit_req
                or io._prefetch_release_req
                or task.gen != io._prefetch_gen
                or task.key != io._prefetch_active_key
                or io._prefetch_pending is not None
            )

    def _seek_standby_to(self, target_idx: int, task: _PrefetchTask) -> bool:
        cap = self._cap
        if self._grabbed_pos == target_idx and self._cap_pos == target_idx + 1:
            return not self._is_cancelled(task)
        pos = self._cap_pos
        if pos is not None and 0 <= target_idx - pos <= task.grab_seek_threshold:
            steps = target_idx - pos
            self._grabbed_pos = None
            t_g0 = time.perf_counter()
            for i in range(steps):
                if (i & 7) == 0 and self._is_cancelled(task):
                    return False
                if not cap.grab():
                    self._cap_pos = None
                    self._grabbed_pos = None
                    return False
                self._grabbed_pos = self._cap_pos
                self._cap_pos += 1
            self._grabbed_pos = None
            if steps >= 8:
                per_f = max(0.0003, min(0.010, (time.perf_counter() - t_g0) / float(steps)))
                self._ema_grab_per_f = self._ema_grab_per_f * 0.65 + per_f * 0.35
            return not self._is_cancelled(task)
        io_pts = getattr(self._io, "pts_index", _MISSING)
        pts_idx = task.pts_index if io_pts is _MISSING else io_pts
        if pts_idx is not None:
            t_s0 = time.perf_counter()
            state_out: dict = {}
            ok, cap_pos, grabbed_pos = _resolve_hook("_verified_seek_cap", _verified_seek_cap, _ORIG_VERIFIED_SEEK_CAP, "video_io.seek")(
                cap,
                target_idx,
                task.total,
                pts_idx,
                video_path=getattr(self._io, "path", None),
                cancel_check=lambda: self._is_cancelled(task),
                state_out=state_out,
            )
            if state_out.get("disabled"):
                self._io._disable_pts_index(pts_idx)
            elif state_out.get("pts_index") is not None and state_out["pts_index"] is not pts_idx:
                self._io._update_pts_index(pts_idx, state_out["pts_index"])
            self._cap_pos = cap_pos
            self._grabbed_pos = grabbed_pos
            if ok and not self._is_cancelled(task):
                seek_dt = max(0.04, min(0.80, time.perf_counter() - t_s0))
                self._ema_seek_s = self._ema_seek_s * 0.65 + seek_dt * 0.35
                return True
            return False
        self._grabbed_pos = None
        if not cap.set(cv2.CAP_PROP_POS_FRAMES, target_idx):
            self._cap_pos = None
            return False
        self._cap_pos = target_idx
        return not self._is_cancelled(task)

    @staticmethod
    def _next_skip_after(cur_pos: int, task: _PrefetchTask) -> tuple[int | None, int | None]:
        idx = bisect_left(task.merged_starts, cur_pos)
        if idx > 0 and task.merged_segs[idx - 1][1] > cur_pos:
            return task.merged_segs[idx - 1]
        if idx < len(task.merged_segs):
            return task.merged_segs[idx]
        return None, None

    @staticmethod
    def _can_pack_island(
        cur_pos: int,
        nti: int,
        nto: int,
        island_len: int,
        buf_len: int,
        total_bytes: int,
        frame_bytes: int,
        task: _PrefetchTask,
        *,
        seek_cost_s: float | None = None,
        grab_per_frame_s: float | None = None,
        frame_cost_s: float | None = None,
    ) -> bool:
        if buf_len + island_len + 1 > task.max_frames:
            return False
        if total_bytes + (island_len + 1) * frame_bytes > task.max_bytes:
            return False
        for f in range(cur_pos, nti):
            if _speed_step(
                f, task.speed_segs, task.speedup_1x, task.speedup_02, task.speedup_02_factor
            ) != 1:
                return False
        jump_span = nto - nti
        grab_rate = 0.0025 if grab_per_frame_s is None else max(0.0003, float(grab_per_frame_s))
        seek_est = 0.42 if seek_cost_s is None else max(0.04, float(seek_cost_s))
        frame_est = 0.014 if frame_cost_s is None else max(0.002, float(frame_cost_s))
        seek_cost = jump_span * grab_rate if jump_span <= task.grab_seek_threshold else seek_est
        need_s = island_len * frame_est + seek_cost + 0.012
        margin_s = task.safety_margin_s * 0.5 if island_len <= 2 else task.safety_margin_s
        rem_s = task.eta - time.perf_counter() - margin_s
        return rem_s >= need_s

    def _release_cap_safe(self, cap) -> None:
        if cap is None:
            return
        try:
            cap.release()
        except (cv2.error, OSError, RuntimeError) as exc:
            app_core.warn(f"预读副句柄释放异常: {exc}", "video_io")

    def run(self) -> None:
        io = self._io
        try:
            while True:
                cap_to_release = None
                task = None
                exit_now = False
                with io._prefetch_lock:
                    while True:
                        if io._prefetch_exit_req:
                            cap_to_release = io._standby_cap
                            io._standby_cap = None
                            io._standby_pos = None
                            io._standby_grabbed_pos = None
                            io._prefetch_release_req = False
                            io._prefetch_state = _PREFETCH_IDLE
                            exit_now = True
                            break
                        if io._prefetch_release_req and io._standby_cap is not None:
                            cap_to_release = io._standby_cap
                            io._standby_cap = None
                            io._standby_pos = None
                            io._standby_grabbed_pos = None
                            io._prefetch_release_req = False
                            io._prefetch_ready_frames = ()
                            io._prefetch_ready_key = None
                            io._prefetch_ready_next_pos = None
                            io._prefetch_state = _PREFETCH_IDLE
                            break
                        io._prefetch_release_req = False
                        if io._prefetch_pending is not None:
                            task = io._prefetch_pending
                            io._prefetch_pending = None
                            self._cap = io._standby_cap
                            self._cap_pos = io._standby_pos
                            self._grabbed_pos = io._standby_grabbed_pos
                            io._standby_cap = None
                            io._standby_pos = None
                            io._standby_grabbed_pos = None
                            io._prefetch_ready_frames = ()
                            io._prefetch_ready_key = None
                            io._prefetch_ready_next_pos = None
                            io._prefetch_work_started_at = time.perf_counter()
                            io._prefetch_work_cold_open = (self._cap is None)
                            io._prefetch_state = _PREFETCH_WORKING
                            break
                        io._prefetch_cond.wait()

                if cap_to_release is not None:
                    self._release_cap_safe(cap_to_release)
                if exit_now:
                    return
                if task is not None:
                    self._execute_task(task)
        finally:
            self._release_cap_safe(self._cap)
            self._cap = None
            self._cap_pos = None
            self._grabbed_pos = None
            leftover = None
            with io._prefetch_lock:
                if io._prefetch_exit_req and io._standby_cap is not None:
                    leftover = io._standby_cap
                    io._standby_cap = None
                    io._standby_pos = None
                    io._standby_grabbed_pos = None
                    io._prefetch_release_req = False
            self._release_cap_safe(leftover)

    def _read_and_encode(self, canvas_wh: tuple):
        t0 = time.perf_counter()
        if self._grabbed_pos is not None:
            pos = self._grabbed_pos
            ret, frame = self._cap.retrieve()
            self._grabbed_pos = None
            if not ret or frame is None:
                self._cap_pos = None
                return None
            self._cap_pos = pos + 1
            rgb = _resize_to_rgb(frame, canvas_wh)
            dt = max(0.002, min(0.040, time.perf_counter() - t0))
            self._ema_frame_s = self._ema_frame_s * 0.75 + dt * 0.25
            return pos, rgb
        pos = self._cap_pos
        if pos is None:
            return None
        ret, frame = self._cap.read()
        if not ret or frame is None:
            self._cap_pos = None
            return None
        self._cap_pos = pos + 1
        rgb = _resize_to_rgb(frame, canvas_wh)
        dt = max(0.002, min(0.040, time.perf_counter() - t0))
        self._ema_frame_s = self._ema_frame_s * 0.75 + dt * 0.25
        return pos, rgb

    def _execute_task(self, task: _PrefetchTask) -> None:
        io = self._io
        cap_broken = False
        failed = False
        buf: list[tuple[int, np.ndarray]] = []
        publish = False
        try:
            if self._cap is not None and not self._cap.isOpened():
                self._release_cap_safe(self._cap)
                self._cap = None
                self._cap_pos = None
                self._grabbed_pos = None
            if self._cap is None:
                if self._is_cancelled(task):
                    return
                opened_cap = cv2.VideoCapture(io.path)
                try:
                    is_open = bool(opened_cap is not None and opened_cap.isOpened())
                except (cv2.error, OSError, RuntimeError):
                    if opened_cap is not None:
                        self._release_cap_safe(opened_cap)
                    raise
                if not is_open:
                    self._release_cap_safe(opened_cap)
                    failed = True
                    return
                self._cap = opened_cap
                self._cap_pos = 0
                self._grabbed_pos = None
                if self._is_cancelled(task):
                    return

            if not self._seek_standby_to(task.target_idx, task):
                if not self._is_cancelled(task):
                    failed = True
                    cap_broken = True
                return

            first = self._read_and_encode(task.canvas_wh)
            if first is None:
                failed = True
                return
            if self._is_cancelled(task):
                return

            buf.append(first)
            total_bytes = first[1].nbytes
            frame_bytes = max(1, total_bytes)
            landing_idx = first[0]
            landing_frames = 1

            if task.preview_step == 1 and _speed_step(
                landing_idx,
                task.speed_segs,
                task.speedup_1x,
                task.speedup_02,
                task.speedup_02_factor,
            ) == 1:
                while (
                    len(buf) < task.max_frames
                    and total_bytes + frame_bytes <= task.max_bytes
                    and self._cap_pos is not None
                    and self._cap_pos < task.total
                ):
                    if self._is_cancelled(task):
                        return
                    if _speed_step(
                        landing_idx,
                        task.speed_segs,
                        task.speedup_1x,
                        task.speedup_02,
                        task.speedup_02_factor,
                    ) != 1:
                        break
                    cur_pos = self._cap_pos
                    nti, nto = self._next_skip_after(cur_pos, task)
                    if nti is not None and 0 <= nti - cur_pos <= task.island_max and nto < task.total:
                        island_len = nti - cur_pos
                        if self._can_pack_island(
                            cur_pos, nti, nto, island_len,
                            len(buf), total_bytes, frame_bytes, task,
                            seek_cost_s=self._ema_seek_s * 1.15,
                            grab_per_frame_s=self._ema_grab_per_f * 1.15,
                            frame_cost_s=self._ema_frame_s * 1.15,
                        ):
                            pack_ok = True
                            while self._cap_pos is not None and self._cap_pos < nti:
                                if self._is_cancelled(task):
                                    return
                                item = self._read_and_encode(task.canvas_wh)
                                if item is None:
                                    pack_ok = False
                                    break
                                buf.append(item)
                                total_bytes += item[1].nbytes
                            if not pack_ok:
                                break
                            if not self._seek_standby_to(nto, task):
                                if not self._is_cancelled(task):
                                    cap_broken = True
                                    failed = True
                                return
                            if self._is_cancelled(task):
                                return
                            item = self._read_and_encode(task.canvas_wh)
                            if item is None:
                                break
                            buf.append(item)
                            total_bytes += item[1].nbytes
                            landing_idx = item[0]
                            landing_frames = 1
                            continue

                    stop_at = min(task.total, nti) if nti is not None else task.total
                    while (
                        landing_frames < task.base_frames
                        and len(buf) < task.max_frames
                        and total_bytes + frame_bytes <= task.max_bytes
                        and self._cap_pos is not None
                        and self._cap_pos < stop_at
                    ):
                        if self._is_cancelled(task):
                            return
                        if _speed_step(
                            self._cap_pos,
                            task.speed_segs,
                            task.speedup_1x,
                            task.speedup_02,
                            task.speedup_02_factor,
                        ) != 1:
                            break
                        item = self._read_and_encode(task.canvas_wh)
                        if item is None:
                            break
                        buf.append(item)
                        total_bytes += item[1].nbytes
                        landing_frames += 1
                    break

            publish = True
        except (cv2.error, OSError, RuntimeError, ValueError) as exc:
            app_core.warn(f"预读副句柄异常，回退主线: {exc}", "video_io")
            failed = True
            cap_broken = True
            publish = False
        finally:
            self._finish_task(task, buf, publish, failed, cap_broken)

    def _finish_task(
        self,
        task: _PrefetchTask,
        buf: list[tuple[int, np.ndarray]],
        publish: bool,
        failed: bool,
        cap_broken: bool,
    ) -> None:
        io = self._io
        cap_to_release = None
        with io._prefetch_lock:
            io._prefetch_est_seek_s = self._ema_seek_s
            io._prefetch_est_grab_per_f = self._ema_grab_per_f
            can_publish = (
                publish
                and bool(buf)
                and not io._prefetch_exit_req
                and not io._prefetch_release_req
                and task.gen == io._prefetch_gen
                and task.key == io._prefetch_active_key
                and io._prefetch_pending is None
                and self._cap is not None
                and self._cap_pos is not None
            )
            if can_publish:
                io._standby_cap = self._cap
                io._standby_pos = self._cap_pos
                io._standby_grabbed_pos = self._grabbed_pos
                self._cap = None
                self._cap_pos = None
                self._grabbed_pos = None
                io._prefetch_ready_frames = tuple(buf)
                io._prefetch_ready_key = task.key
                io._prefetch_ready_next_pos = io._standby_pos
                io._prefetch_state = _PREFETCH_READY
            else:
                if failed and task.gen == io._prefetch_gen:
                    io._prefetch_failed_key = task.key
                    if io._prefetch_active_key == task.key:
                        io._prefetch_active_key = None
                if cap_broken or io._prefetch_exit_req or io._prefetch_release_req:
                    cap_to_release = self._cap
                    self._cap = None
                    self._cap_pos = None
                    self._grabbed_pos = None
                    if not io._prefetch_exit_req:
                        io._prefetch_release_req = False
                else:
                    io._standby_cap = self._cap
                    io._standby_pos = self._cap_pos
                    io._standby_grabbed_pos = self._grabbed_pos
                    self._cap = None
                    self._cap_pos = None
                    self._grabbed_pos = None
                io._prefetch_state = _PREFETCH_IDLE
            io._prefetch_cond.notify_all()
        self._release_cap_safe(cap_to_release)


_ORIG_VERIFIED_SEEK_CAP = _verified_seek_cap
