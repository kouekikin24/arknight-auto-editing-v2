"""全片暂停出口回正检查。只输出候选，不修改剪辑和导出决定。"""
from __future__ import annotations

import cmath
import math
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace

import cv2
import numpy as np

import pipeline
from frame_types import FRAME_TYPE_1X, FRAME_TYPE_2X, FRAME_TYPE_PAUSE, FRAME_TYPE_NORMAL

MAX_FRAMES = 10
STABLE_STEPS = 3
WINDOW = 1 + MAX_FRAMES + STABLE_STEPS
ANGLE_EPS = 0.02
PIXEL_EPS = 0.5  # 按 2880 宽计


@dataclass(frozen=True)
class Motion:
    """一对相邻源帧。角度单位为度，位移单位为原始像素。"""

    angle: float
    dx: float
    dy: float
    scale: float
    inliers: int
    tracked: int
    columns: int

    @property
    def reliable(self) -> bool:
        return (self.columns >= 3 and self.inliers >= 24
                and self.inliers >= self.tracked * 0.3)


def measure(before: np.ndarray, after: np.ndarray) -> Motion | None:
    # 原尺寸战场上半部，避开两端按钮、顶部计数器和底部卡片。每一对都重新取点。
    h, w = before.shape
    y0, y1 = h // 9, 2 * h // 5
    x0, x1 = w // 10, w - w // 10
    a = before[y0:y1, x0:x1]
    b = after[y0:y1, x0:x1]
    size = w / 2880
    points = cv2.goodFeaturesToTrack(
        a, maxCorners=1200, qualityLevel=0.01, minDistance=max(4, round(12 * size)),
        blockSize=7)
    if points is None or len(points) < 16:
        return None
    moved, flags, errors = cv2.calcOpticalFlowPyrLK(
        a, b, points, None, winSize=(31, 31), maxLevel=4,
        criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 40, 0.01))
    valid = (flags.ravel() > 0) & (errors.ravel() < 40)
    p = points[valid, 0]
    q = moved[valid, 0]
    if len(p) < 16:
        return None
    matrix, mask = cv2.estimateAffinePartial2D(
        p, q, method=cv2.RANSAC, ransacReprojThreshold=max(1.0, 2.5 * size),
        maxIters=3000, confidence=0.999)
    if matrix is None or not np.isfinite(matrix).all():
        return None
    # 统计支持同一变换的点是否横跨战场，避免局部角色和技能特效主导结果。
    inliers = p[mask.ravel().astype(bool)]
    bins = np.histogram(inliers[:, 0], bins=4, range=(0, a.shape[1]))[0]
    center = np.array([w / 2 - x0, h * 0.31 - y0])
    dx, dy = matrix[:, :2] @ center + matrix[:, 2] - center
    cos, sin = matrix[:, 0]
    return Motion(math.degrees(math.atan2(sin, cos)), float(dx), float(dy),
                  math.hypot(cos, sin), len(inliers), len(p), int((bins >= 4).sum()))


def windows(pauses: list[dict], total: int) -> list[tuple[int, int]]:
    """[解除帧, 独占上界)，不可借用下一次暂停内的帧确认稳定。"""
    spans = []
    for i, pause in enumerate(pauses):
        first = int(pause["end"]) + 1
        limit = int(pauses[i + 1]["start"]) if i + 1 < len(pauses) else total
        spans.append((first, min(first + WINDOW, limit)))
    return spans


def map_disparity(before: np.ndarray, after: np.ndarray) -> tuple[float, float] | None:
    """直接对齐解除帧和回正帧。分别计算战场上、下两排的右侧减左侧垂直位移。"""
    h, w = before.shape
    groups = []
    # 在小尺寸视频上，最粗一级也要能同时容纳左右两块独立区域。
    level = max(0, min(4, int(math.log2(w / 160))))
    mask = np.zeros_like(before)
    for y in (h // 6, round(0.47 * h)):
        for x in (round(0.12 * w), round(0.70 * w)):
            mask.fill(0)
            mask[y:y + round(0.19 * h), x:x + round(0.18 * w)] = 255
            points = cv2.goodFeaturesToTrack(
                before, maxCorners=90, qualityLevel=.01, minDistance=max(4, round(w / 160)),
                blockSize=9, mask=mask)
            if points is None:
                return None
            groups.append(points)
    points = np.concatenate(groups)
    moved, flags, errors = cv2.calcOpticalFlowPyrLK(
        before, after, points, None, winSize=(31, 31), maxLevel=level)
    valid = (flags.ravel() > 0) & (errors.ravel() < 36)
    delta = moved[:, 0, 1] - points[:, 0, 1]
    dy, offset = [], 0
    for group in groups:
        ids = slice(offset, offset + len(group))
        if valid[ids].sum() < 9:
            return None
        dy.append(float(np.median(delta[ids][valid[ids]])))
        offset += len(group)
    return dy[1] - dy[0], dy[3] - dy[2]


def advance(offset: complex, m: Motion) -> complex:
    return cmath.rect(m.scale, math.radians(m.angle)) * offset + complex(m.dx, m.dy)


def stable(steps: list[Motion], width: int) -> bool:
    """候选回正帧为原点。既查相邻帧，又查往后 3 帧的累计漂移。"""
    if len(steps) != STABLE_STEPS:
        return False
    limit = PIXEL_EPS * width / 2880
    angle, offset = 0.0, 0j
    for m in steps:
        delta = complex(m.dx, m.dy)
        angle += m.angle
        offset = advance(offset, m)
        if max(abs(angle), abs(m.angle)) >= ANGLE_EPS or max(abs(offset), abs(delta)) >= limit:
            return False
    return True


@dataclass(frozen=True)
class Result:
    status: str
    checked: int
    frames: int | None = None
    angle: float | None = None
    disparity: tuple[float, float] | None = None
    review: int = 0
    reference: int | None = None


def classify(trace: list[Motion | None], width: int,
             disparity_at: Callable[[int], tuple[float, float] | None],
             reference_at: Callable[[int, int], Motion | None] | None = None,
             reverse_at: Callable[[int], tuple[float, float] | None] | None = None) -> Result:
    """以 +10（短窗口用末帧）为对照，倒推后再用后续三步确认。"""
    steps = []
    for step in trace[:WINDOW - 1]:
        if step is None or not step.reliable:
            break
        steps.append(step)
    checked = max(0, len(steps) - STABLE_STEPS)
    if not checked:
        return Result("跟踪不足" if len(steps) < len(trace) else "窗口不足", 0)
    ref = min(MAX_FRAMES, len(steps))
    if not stable(steps[-STABLE_STEPS:], width):
        return Result("参考帧附近仍有运动", checked)

    # 大角度回正时首帧和参照帧可能无法直接对齐，改用连续可信的相邻帧。
    indirect = False

    def relative(i: int) -> tuple[float, float]:
        nonlocal indirect
        direct = reference_at(i, ref) if reference_at else None
        if direct and direct.reliable:
            return direct.angle, math.hypot(direct.dx, direct.dy)
        if i == 0:
            indirect = True
        offset = 0j
        for step in steps[i:ref]:
            offset = advance(offset, step)
        return sum(step.angle for step in steps[i:ref]), abs(offset)

    angle, _ = relative(0)
    net = sum(m.angle for m in steps[:ref])
    travel = sum(abs(m.angle) for m in steps[:ref])
    if max(abs(net), abs(angle)) < ANGLE_EPS:
        return Result("未见明显倾斜", checked)
    if travel - abs(net) > max(ANGLE_EPS, 0.25 * travel) or angle * net <= 0:
        return Result("方向反复", checked)
    limit = PIXEL_EPS * width / 2880
    gap = disparity_at(ref)
    sign = math.copysign(1, angle)
    if indirect and reverse_at and (gap is None or min(sign * d for d in gap) < limit):
        # 大幅运动可能将下排特征带出取样区。改从参照帧取点反向追踪，仍要求上下两排同向。
        rev = reverse_at(ref)
        if rev is not None and min(-sign * d for d in rev) >= limit:
            gap = (-rev[0], -rev[1])
    if gap is None or min(sign * d for d in gap) < limit:
        return Result("空间证据不足", checked, angle=angle, disparity=gap)

    # 最后一个偏离参照的帧之后，才可能是首个回正帧。三帧确认不计入耗时。
    earliest = 1
    for i in range(ref - 1, 0, -1):
        da, distance = relative(i)
        if abs(da) >= ANGLE_EPS or distance >= limit:
            earliest = i + 1
            break
    for n in range(earliest, checked + 1):
        if stable(steps[n:n + STABLE_STEPS], width):
            status = "候选" if abs(angle) >= 0.05 else "微弱候选"
            return Result(status, checked, n, angle, gap)
    return Result("窗口不足" if checked < MAX_FRAMES else "10帧内未稳定", checked)


@dataclass
class Sample:
    start: int
    length: int
    trace: list[Motion | None]
    result: Result


@dataclass(frozen=True)
class Marker:
    start: int
    frames: int
    weak: bool = False
    review: str = ""

    @property
    def stop(self) -> int:
        return self.start + self.frames

    @property
    def recovered(self) -> int | None:
        return None if self.review else self.stop


@dataclass(frozen=True)
class ScanReport:
    markers: tuple[Marker, ...]
    short_windows: int
    compared: int = 0
    seams: int | None = None

    @classmethod
    def from_samples(cls, samples: list[Sample]) -> ScanReport:
        marks = tuple(Marker(s.start, s.result.frames or s.result.review,
                             s.result.status == "微弱候选", s.result.status if s.result.review else "")
                      for s in samples if s.result.frames or s.result.review)
        return cls(marks, sum(s.result.checked < MAX_FRAMES for s in samples),
                   sum(s.result.reference is not None for s in samples))

    def summary(self) -> str:
        frames = sum(m.frames for m in self.markers)
        if self.seams is not None:
            return (f"检查 {self.seams} 处接缝，识别到 {len(self.markers)} 处回正，共 {frames} 帧"
                    "（默认全部保留，可在「暂停/回正」页切换裁剪）。")
        msg = (f"识别到 {len(self.markers)} 处回正，共 {frames} 帧"
               "（默认全部保留，可在「暂停/回正」页切换裁剪）。")
        unrecovered = sum(1 for m in self.markers if m.review)
        if unrecovered:
            msg += f"\n其中 {unrecovered} 处末尾未稳，已并入回正标记。"
        return msg


def inspect_window(start: int, frames: list[np.ndarray], width: int) -> Sample:
    trace = [measure(a, b) for a, b in zip(frames, frames[1:])]
    result = classify(trace, width, lambda n: map_disparity(frames[0], frames[n]),
                      lambda i, ref: measure(frames[i], frames[ref]),
                      lambda n: map_disparity(frames[n], frames[0]))
    return Sample(start, len(frames), trace, result)


def check_short(sample: Sample, frames: list[np.ndarray], before: np.ndarray | None,
                ref_idx: int | None, width: int) -> Result:
    """短窗口的独立证据。没有三步确认时只标记可疑范围，不猜测回正帧。"""
    r = sample.result
    if not frames or r.frames or r.checked >= MAX_FRAMES:
        return r
    limit = min(len(frames), MAX_FRAMES)
    if before is None:
        return Result("缺少稳定参照", r.checked, review=limit)
    m = measure(frames[0], before)
    if not m or not m.reliable:
        return Result("画面无法可靠对齐", r.checked, review=limit, reference=ref_idx)
    r = replace(r, reference=ref_idx)
    eps = PIXEL_EPS * width / 2880
    if abs(m.angle) < ANGLE_EPS and math.hypot(m.dx, m.dy) < eps:
        return r
    gap = map_disparity(frames[0], before)
    if not gap or min(math.copysign(1, m.angle) * d for d in gap) < eps:
        return Result("倾斜证据不足", r.checked, review=limit, reference=ref_idx)
    for k in range(1, min(MAX_FRAMES + 1, len(frames))):
        pos = measure(frames[k], before)
        if not pos or not pos.reliable or abs(pos.angle) >= ANGLE_EPS or math.hypot(pos.dx, pos.dy) >= eps:
            continue
        tail = sample.trace[k:k + STABLE_STEPS]
        if k <= r.checked and all(t and t.reliable for t in tail) and stable(tail, width):
            return Result("候选" if abs(m.angle) >= 0.05 else "微弱候选", r.checked,
                          k, m.angle, gap, reference=ref_idx)
        if k > r.checked:
            limit = k
            break
    return Result("疑似倾斜，回正未确认", r.checked, angle=m.angle, disparity=gap,
                  review=limit, reference=ref_idx)


def r11_fallback_reason(size, backend: str = pipeline.DECODE_BACKEND_FFMPEG_SW) -> str:
    """若回正检测无法走 R11 接缝加速路径，返回通俗原因说明；支持 R11 时返回空串。"""
    w, h = int(size[0]), int(size[1])
    if backend != pipeline.DECODE_BACKEND_FFMPEG_SW:
        return "当前未使用 FFmpeg 软解后端，回正标记已使用暂停出口兼容模式（不启用进程内解码加速与 0.2× 接缝检查）"
    if w < 1920 or w % 960 != 0 or h * 16 != w * 9:
        return (
            f"当前画面尺寸 {w}×{h} 非 960×540 整数倍（需 1080p/2.8K/4K 等 16:9），"
            "回正标记已使用暂停出口兼容模式（不启用进程内解码加速与 0.2× 接缝检查）"
        )
    return ""


def analysis_stream(size, ranges=None, cancel_event=None, *, backend=pipeline.DECODE_BACKEND_FFMPEG_SW):
    """R11 使用整数倍原尺寸地形网格，其余输入保留原有的同步检查。"""
    w, h = int(size[0]), int(size[1])
    if not r11_fallback_reason((w, h), backend):
        from jitter_r11 import Stream as SeamStream
        return SeamStream((w, h), ranges, cancel_event)
    return Stream((w, h), ranges, cancel_event)


def analysis_report(stream) -> ScanReport:
    if getattr(stream, "native_luma", False) is not True:
        return ScanReport.from_samples(stream.samples)
    marks = tuple(Marker(s.start, s.frames, review="未见回正帧" if s.frames == s.length else "")
                  for s in stream.samples if s.frames)
    return ScanReport(marks, sum(s.length <= 2 for s in stream.samples), seams=len(stream.samples))


class Stream:
    """按生产状态机的显示序号接收原像素区域。只保留短参照和有限个待处理窗口。"""

    def __init__(self, size, ranges=None, cancel_event=None):
        self.width, self.height = size
        w, h = size
        x, y = max(0, w // 10 - 16), max(0, h // 9 - 16)
        self.region = (x, y, w - 2*x, min(h, round(.66*h) + 32) - y)
        self.ranges = iter(ranges if ranges is not None else [(0, math.inf)])
        self.bounds = next(self.ranges, None)
        self.cancel = cancel_event
        self.samples = []
        self._jobs = deque()
        self._tail = deque(maxlen=STABLE_STEPS + 1)
        self._anchors = deque(maxlen=2)
        self._pause = False
        self._window = None
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jitter")

    def close(self):
        self._pool.shutdown(wait=True, cancel_futures=True)

    def _restore(self, field):
        # 源像素坐标保持不变。外围只用于光流金字塔延拓，不采集界面特征。
        x, y, w, h = self.region
        return cv2.copyMakeBorder(field, y, self.height-y-h, x, self.width-x-w, cv2.BORDER_REPLICATE)

    def _inspect(self, start, fields, anchors):
        if self.cancel is not None and self.cancel.is_set():
            raise pipeline.AnalysisCancelled()
        frames = [self._restore(f) for f in fields]
        sample = inspect_window(start, frames, self.width)
        if sample.result.checked < MAX_FRAMES and not sample.result.frames:
            ref = ref_idx = None
            for end, tail in reversed(anchors):
                earlier = [self._restore(f) for f in tail]
                steps = [measure(a, b) for a, b in zip(earlier, earlier[1:])]
                if all(m and m.reliable for m in steps) and stable(steps, self.width):
                    ref, ref_idx = earlier[-1], end
                    break
            sample.result = check_short(sample, frames, ref, ref_idx, self.width)
        return sample

    def _flush(self):
        if self._window is not None:
            if len(self._jobs) >= 2:
                self.samples.append(self._jobs.popleft().result())
            self._jobs.append(self._pool.submit(self._inspect, *self._window))
            self._window = None

    def observe(self, idx, field, state):
        while self.bounds and idx >= self.bounds[1]:
            self.bounds = next(self.ranges, None)
        if not self.bounds or idx < self.bounds[0]:
            self._flush()
            self._anchors.clear()
            self._tail.clear()
            self._pause = False
            return
        if state == FRAME_TYPE_PAUSE:
            self._flush()
            self._pause = True
        else:
            if self._pause:
                self._window = (idx, [], tuple(self._anchors))
                self._pause = False
            if self._window is not None:
                self._window[1].append(field)
                if len(self._window[1]) == WINDOW:
                    self._flush()
        if state in (FRAME_TYPE_1X, FRAME_TYPE_2X):
            self._tail.append(field)
        else:
            if len(self._tail) == STABLE_STEPS + 1:
                self._anchors.append((idx - 1, tuple(self._tail)))
            self._tail.clear()
            if state == FRAME_TYPE_NORMAL:
                self._anchors.clear()

    def finish(self, total):
        self._flush()
        while self._jobs:
            self.samples.append(self._jobs.popleft().result())
        if self._pause:
            self.samples.append(inspect_window(total, [], self.width))


def collect(source, spans: list[tuple[int, int]], total: int, width: int,
            *, cancel_event=None, progress=None, indices=None) -> list[Sample]:
    """沿 A_PT 显示帧序顺读。只缓存当前窗口，最长到 +13，尾部暂停可无解除帧。"""
    samples = []
    if indices is None:
        indices = range(total)
    count = 0
    frames = []
    while batch := (source.read_batch(4, cancel_event) if cancel_event is not None
                    else source.read_batch(4)):
        for frame in batch:
            if count >= len(indices):
                raise RuntimeError("原尺寸解码超过暂停分析帧数")
            index = indices[count]
            count += 1
            if len(samples) < len(spans):
                start, stop = spans[len(samples)]
                if start <= index < stop:
                    frames.append(frame)
                if index == stop - 1:
                    samples.append(inspect_window(start, frames, width))
                    frames = []
        if progress:
            progress((index + 1) / max(1, total))
    if count != len(indices):
        raise RuntimeError(f"原尺寸解码仅返回 {count}/{len(indices)} 帧，暂停分析共 {total} 帧")
    if spans and spans[-1] == (total, total) and len(samples) < len(spans):
        samples.append(inspect_window(total, [], width))
    if len(samples) != len(spans):
        raise RuntimeError("暂停窗口与扫描结果数量不一致")
    return samples


def scan_source(path: str, pauses: list[dict], total: int, *, ffmpeg_path=None, ranges=None,
                cancel_event=None, progress=None) -> tuple[int, int, list[Sample]]:
    """调用方持有源保护。沿用生产解码帧序，不对时间轴进行 seek。"""
    size = pipeline._probe_video_wh(path)
    if not size:
        raise RuntimeError("无法获取源视频尺寸")
    if not pauses:
        return *size, []
    spans = windows(pauses, total)
    if ranges is not None:
        # 生产状态机按范围并集运行。相接的半开区间连续，只有真实空隙才中断回正检查。
        contiguous = []
        for lo, hi in ranges:
            if contiguous and contiguous[-1][1] == lo:
                lo = contiguous.pop()[0]
            contiguous.append((lo, hi))
        spans = [(a, min(b, hi)) for a, b in spans for lo, hi in contiguous if lo < a < hi]
        if not spans:
            return *size, []
    with pipeline.make_source(path, size, pipeline.DECODE_BACKEND_FFMPEG_SW,
                              ffmpeg_path=ffmpeg_path, total=total,
                              decode_to_eof=True, strict_stderr=False) as source:
        indices = source.select_windows(spans, total)
        samples = collect(source, spans, total, size[0], indices=indices,
                          cancel_event=cancel_event, progress=progress)
    return *size, samples
