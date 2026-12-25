"""单遍 R11。只用实际收到的图像、时间戳和状态，不读取文件或修改删留。"""

from __future__ import annotations

from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
import os

import numpy as np

from frame_types import FRAME_TYPE_0_2X, FRAME_TYPE_1X, FRAME_TYPE_2X, FRAME_TYPE_PAUSE
from pipeline import AnalysisCancelled

from .boundary import boundary
from .geometry import contracting, onset
from .terrain import measure


@dataclass(frozen=True, slots=True)
class Frame:
    index: int
    field: np.ndarray
    state: int
    pts: int


@dataclass(frozen=True, slots=True)
class Decision:
    left: int
    start: int
    length: int
    first_motion: int | None
    frames: int
    reason: str


def _trim_gap(left_pts, gap, after_pts, timescale):
    if not gap or not timescale:
        return gap
    if round((left_pts - after_pts) * 1000 / timescale, 4) >= -217:
        return gap
    j = next(
        (n for n, f in enumerate(gap) if round((f.pts - after_pts) * 1000 / timescale, 4) >= -217),
        len(gap),
    )
    return gap[max(0, j - 3) :]


def inspect(width, pre, gap, after, timescale, check):
    """一次只处理一个源帧窗口。短播放段在下一次暂停或慢动作处物理截断。"""
    check()
    left = pre[-1].index
    start = after[0].index
    trimmed_gap = _trim_gap(pre[-1].pts, gap, after[0].pts, timescale)
    seq = [f.index for f in after]
    ids = [left, *(f.index for f in trimmed_gap), *seq[:14]]
    window = (*pre, *trimmed_gap, *after)
    images = {f.index: f.field for f in window}
    states = {f.index: f.state for f in window}
    ticks = {f.index: f.pts - after[0].pts for f in window}
    # R9.2 的配准轨迹按 4 位小数保存，R9.3 的播放段时间按 5 位保存。
    times = {j: round(v * 1000 / timescale, 4) for j, v in ticks.items()}
    t, g, first = onset(images, states, ids, width // 960, start, times, check)

    def result(count, why):
        return Decision(left, start, len(seq), first, count, why)

    if first is None or first > start:
        return result(0, "无首动")
    times.update({j: round(ticks[j] * 1000 / timescale, 5) for j in seq})
    cap = sum(0 <= times[j] - times[first] < 200 - 1.0e-5 for j in seq)
    if g is None or not cap:
        return result(0, "首动已过时限")
    if len(pre) != 4:
        return result(0, "前参照不足")
    motion = contracting(t, g, first)
    if not motion:
        from .pair import near

        motion = near(images, left, first, check)
    # 地形阶段不再读取暂停区间画面，清空列表释放 _WorkItem.args 持有的高分辨率帧引用。
    keep_ids = {f.index for f in (*pre, *after)}
    for k in tuple(images):
        if k not in keep_ids:
            del images[k]
    if isinstance(gap, list):
        gap.clear()
    trimmed_gap = ()
    window = ()
    visible, right = measure(width, images, [f.index for f in pre], seq, cap, times, times[first], check)
    count, reason = boundary(t, g, first, motion, visible, right, times, cap, seq[-1] + 1)
    return result(count, reason)


def default_workers(cpu_count: int | None = None) -> int:
    """按逻辑核心数自适应 R11 并发（≤8 核为 2、12 核为 3、≥16 核封顶 4）。"""
    cores = os.cpu_count() if cpu_count is None else cpu_count
    return min(4, max(2, (cores or 4) // 4))


class Stream:
    """保留 6 张正常画面、间隔末尾 24 张和恢复后最多 23 张。任务按源序交付。"""

    native_luma = True

    def __init__(self, size, ranges=None, cancel_event=None):
        self.width, _ = size
        scale = self.width // 960
        if scale < 2 or size != (960 * scale, 540 * scale):
            raise ValueError("R11 需要与地图网格对齐的 16:9 原片")
        self.region = (80 * scale, 60 * scale, 800 * scale, 390 * scale)
        self._ranges = iter(ranges if ranges is not None else [(0, float("inf"))])
        self._bounds = next(self._ranges, None)
        self._cancel = cancel_event
        self._normal = deque(maxlen=6)
        self._gap = deque(maxlen=24)
        self._pending = None
        self._workers = default_workers()
        self._pool = ThreadPoolExecutor(max_workers=self._workers, thread_name_prefix="r11")
        self._jobs = deque()
        self.samples: list[Decision] = []
        self.timescale = None

    def _check(self):
        if self._cancel is not None and self._cancel.is_set():
            raise AnalysisCancelled()

    def _flush(self):
        if self._pending is None:
            return
        active = [q for q in self._jobs if not q.done()]
        if len(active) >= self._workers:
            wait(active, return_when=FIRST_COMPLETED)
        while self._jobs and self._jobs[0].done():
            self.samples.append(self._jobs.popleft().result())
        self._check()
        pre, raw_gap, after = self._pending
        self._pending = None
        gap_list = list(raw_gap)
        del raw_gap
        self._jobs.append(self._pool.submit(inspect, self.width, pre, gap_list, after, self.timescale, self._check))

    def observe(self, idx, field, state, pts):
        self._check()
        while self._bounds and idx >= self._bounds[1]:
            self._bounds = next(self._ranges, None)
        if not self._bounds or idx < self._bounds[0]:
            self._flush()
            self._normal.clear()
            self._gap.clear()
            return
        frame = Frame(idx, field, state, pts)
        if state in (FRAME_TYPE_1X, FRAME_TYPE_2X):
            if self._gap and self._normal:
                last = self._normal[-1]
                prior = [f for f in self._normal if f.index <= last.index - 3][-3:]
                self._pending = ((*prior, last), tuple(self._gap), [])
            self._gap.clear()
            self._normal.append(frame)
            if self._pending is not None:
                self._pending[2].append(frame)
                if len(self._pending[2]) == 23:
                    self._flush()
        else:
            self._flush()
            if state in (FRAME_TYPE_PAUSE, FRAME_TYPE_0_2X):
                if self._normal:
                    self._gap.append(frame)
            else:
                self._gap.clear()
                self._normal.clear()

    def finish(self, total):
        self._check()
        self._flush()
        while self._jobs:
            self.samples.append(self._jobs.popleft().result())
        self._normal.clear()
        self._gap.clear()

    def close(self):
        self._pool.shutdown(wait=True, cancel_futures=True)
        self._normal.clear()
        self._gap.clear()
        self._pending = None
        self._jobs.clear()
