# matcher.py —— 模板匹配：CPU 批量（band 堆叠）与逐帧 cv2 直算
#
# 掩码 NCC（与 cv2.matchTemplate(TM_CCOEFF_NORMED, mask=) 数学等价）：
#   maskedNCC(I,T,M) = Σ[(T-μT)(I-μI)M] / sqrt(Σ[(T-μT)²M] · Σ[(I-μI)²M])
#   μT/μI 是「只在掩码像素上」统计的均值。
# t' = (T-μT)·M 天然零均值，于是只需 2~3 次互相关就能算完整批：
#   num = corr(I, t')，ΣI²M = corr(I², M)，ΣIM = corr(I, M)
#   den = ||t'|| · sqrt(ΣI²M - (ΣIM)²/n)，分数 = num/den（den<=0 时为 0）
#
# 批量化：把 N 帧的 ROI 竖着叠成一张高图，帧间插 (kh-1) 行 0 填充，
# 每帧的有效结果行恰为 [:roi_h-kh+1]，跨帧窗口落在被丢弃的区间里。

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field

import cv2
import numpy as np

import app_core
from frame_types import (FRAME_TYPE_NORMAL, FRAME_TYPE_PAUSE,
                         FRAME_TYPE_1X, FRAME_TYPE_2X, FRAME_TYPE_0_2X)

# ===============================================================
#  后端标识
# ===============================================================

BACKEND_CV2_DIRECT = "cv2_direct"     # 逐帧 cv2.matchTemplate(mask=)，基准/单测对照
BACKEND_CPU_BATCH = "cpu_batch"       # 单进程批量 TM_CCORR（band 堆叠）

BACKEND_LABEL = {
    BACKEND_CPU_BATCH: "CPU 批量",
    BACKEND_CV2_DIRECT: "cv2 直算",
}

BACKEND_PREFERENCE = [
    BACKEND_CPU_BATCH, BACKEND_CV2_DIRECT,
]

_CATEGORIES = ('pause', 'speed_1x', 'speed_2x', 'speed_0_2x')
_BATTLE_ICONS = ('battle_triangle', 'battle_bars')
_BATTLE_TRIANGLE_FLOOR = 0.70


def _uses_battle_icons(categories: dict) -> bool:
    return 'battle_triangle' in categories or 'battle_bars' in categories


def _battle_pause_hit(triangle: np.ndarray, bars: np.ndarray) -> np.ndarray:
    return (triangle >= _BATTLE_TRIANGLE_FLOOR) & (triangle > bars)


# ===============================================================
#  逐帧实现（基准/兜底；analyzer 会 re-export 这两个名字）
# ===============================================================

def get_best_score(gray_frame: np.ndarray, templates: list, proc_res: tuple) -> float:
    max_score = -1.0
    fh, fw = gray_frame.shape
    for t in templates:
        erx, ery, erw, erh = t['cached_roi']
        t_r, m_r = t['cached_t'], t['cached_m']
        erw, erh = min(fw - erx, erw), min(fh - ery, erh)

        if erw <= 0 or erh <= 0:
            continue
        roi = gray_frame[ery:ery + erh, erx:erx + erw]
        if roi.shape[0] < t_r.shape[0] or roi.shape[1] < t_r.shape[1]:
            continue

        res = cv2.matchTemplate(roi, t_r, cv2.TM_CCOEFF_NORMED, mask=m_r)
        _, score, _, _ = cv2.minMaxLoc(res)
        if np.isfinite(score):
            max_score = max(max_score, score)
    return max_score


def classify_gray(gray: np.ndarray, configs: dict,
                  thresholds: dict, proc_res: tuple) -> int:
    if _uses_battle_icons(configs):
        icons = {cat: configs[cat] for cat in _BATTLE_ICONS if cat in configs}
        compiled = compile_templates(icons, proc_res)
        scores = scores_batch(gray[None, ...], compiled, BACKEND_CPU_BATCH)
        if _battle_pause_hit(scores['battle_triangle'], scores['battle_bars'])[0]:
            return FRAME_TYPE_PAUSE
    elif configs['pause'] and get_best_score(gray, configs['pause'], proc_res) >= thresholds['pause']:
        return FRAME_TYPE_PAUSE
    x1s = get_best_score(gray, configs['speed_1x'], proc_res) if configs['speed_1x'] else -1.0
    x2s = get_best_score(gray, configs['speed_2x'], proc_res) if configs['speed_2x'] else -1.0
    if x1s >= thresholds['speed_1x'] and x1s > x2s:
        return FRAME_TYPE_1X
    if x2s >= thresholds['speed_2x'] and x2s > x1s:
        return FRAME_TYPE_2X
    if configs['speed_0_2x']:
        s02 = get_best_score(gray, configs['speed_0_2x'], proc_res)
        # 0.2x 模板是「正在播放」图标，1x/2x 帧上也会高分，所以必须是三者最高
        if s02 >= thresholds['speed_0_2x'] and s02 > max(x1s, x2s):
            return FRAME_TYPE_0_2X
    return FRAME_TYPE_NORMAL


def _scores_legacy(gray_batch: np.ndarray, configs: dict, proc_res: tuple,
                   categories: tuple | None = None) -> dict:
    """逐帧（无短路）算出最佳分数，用于与批量后端做数值对照。"""
    if categories is None:
        cats = _CATEGORIES
        out = {c: np.full(len(gray_batch), -1.0, np.float32) for c in _CATEGORIES}
    else:
        cats = tuple(categories)
        out = {c: np.full(len(gray_batch), -1.0, np.float32) for c in cats}
    for i, gray in enumerate(gray_batch):
        for c in cats:
            if configs.get(c):
                out[c][i] = get_best_score(gray, configs[c], proc_res)
    return out


def classify_speed_from_scores(scores: dict, has_cat: dict, thresholds: dict) -> np.ndarray:
    """仅根据速度类模板分数判定普通 / 1x / 2x / 0.2x。"""
    n = len(next(iter(scores.values()))) if scores else 0
    out = np.full(n, FRAME_TYPE_NORMAL, np.int8)
    if n == 0:
        return out
    neg = np.full(n, -1.0, np.float32)
    x1s = scores.get('speed_1x', neg) if has_cat.get('speed_1x') else neg
    x2s = scores.get('speed_2x', neg) if has_cat.get('speed_2x') else neg
    th_1x = float(thresholds.get('speed_1x', 0.7))
    th_2x = float(thresholds.get('speed_2x', 0.7))
    m1 = (x1s >= th_1x) & (x1s > x2s)
    out[m1] = FRAME_TYPE_1X
    m2 = (x2s >= th_2x) & (x2s > x1s)
    out[m2] = FRAME_TYPE_2X
    if has_cat.get('speed_0_2x') and 'speed_0_2x' in scores:
        # 0.2x 的模板是「正在播放」图标，1x/2x 帧上也可能高分，因此要求它
        # 必须是三个速度类里最高的那个，否则会把 2 倍速判成 0.2 倍速
        s02 = scores['speed_0_2x']
        best_speed = np.maximum(x1s, x2s)
        th_02 = float(thresholds.get('speed_0_2x', 0.7))
        m02 = ~m1 & ~m2 & (s02 >= th_02) & (s02 > best_speed)
        out[m02] = FRAME_TYPE_0_2X
    return out


def classify_from_scores(scores: dict, has_cat: dict, thresholds: dict) -> np.ndarray:
    """规则与 classify_gray 一致，只是去掉短路。"""
    n = len(next(iter(scores.values()))) if scores else 0
    if n == 0:
        return np.zeros(0, np.int8)

    pause_hit = np.zeros(n, bool)
    if _uses_battle_icons(has_cat):
        if any(not has_cat.get(cat) or cat not in scores for cat in _BATTLE_ICONS):
            raise ValueError("战斗双按钮匹配缺少有效的三角或双竖线分数")
        pause_hit = _battle_pause_hit(scores['battle_triangle'], scores['battle_bars'])
    elif has_cat.get('pause') and 'pause' in scores:
        pause_hit = scores['pause'] >= float(thresholds.get('pause', 0.7))

    out = classify_speed_from_scores(scores, has_cat, thresholds)
    out[pause_hit] = FRAME_TYPE_PAUSE
    return out


# ===============================================================
#  模板编译
# ===============================================================

@dataclass
class TplSpec:
    cat: str
    index: int
    roi: tuple[int, int, int, int]     # 已按帧尺寸裁剪的 (erx, ery, erw, erh)
    th: int
    tw: int
    t_f: np.ndarray                    # float32 原模板
    mask_f: np.ndarray                 # float32 0/1 掩码
    tc: np.ndarray                     # 零均值掩码模板 (T-μT)·M
    tn: float                          # ||tc||
    n: float                           # ΣM
    valid: bool
    reason: str = ""


@dataclass
class CompiledTemplates:
    cats: dict = field(default_factory=dict)
    has: dict = field(default_factory=dict)
    proc_res: tuple = (400, 225)
    counts: dict = field(default_factory=dict)

    def signature(self) -> str:
        h = hashlib.sha1()
        h.update(f"{self.proc_res}|".encode())
        for cat in sorted(self.cats):
            for sp in self.cats[cat]:
                h.update(f"{cat}:{sp.roi}:{sp.th}x{sp.tw}:{sp.tn:.6f}:{sp.n}:{sp.valid}".encode())
                h.update(np.ascontiguousarray(sp.t_f).tobytes()[:4096])
        return h.hexdigest()[:16]

    @property
    def total_templates(self) -> int:
        return sum(len(v) for v in self.cats.values())


def compile_templates(configs: dict, proc_res: tuple,
                      frame_wh: tuple | None = None) -> CompiledTemplates:
    """把 load_templates 的配置编译成可批量计算的核。

    frame_wh 给定时按 get_best_score 的裁剪逻辑预判每个模板是否可用，
    保证与逐帧结果一致。
    """
    pw, ph = int(proc_res[0]), int(proc_res[1])
    fw, fh = (int(frame_wh[0]), int(frame_wh[1])) if frame_wh else (pw, ph)

    compiled = CompiledTemplates(proc_res=(pw, ph))
    use_battle = _uses_battle_icons(configs)
    categories = (_CATEGORIES + _BATTLE_ICONS) if use_battle else _CATEGORIES
    for cat in categories:
        specs: list[TplSpec] = []
        # 带双按钮模板时是否编译 'pause' 取决于调用方传入的 configs['pause']（--battle-scope 须传 'pause': []，16:9 自动状态机传非空字母模板）
        templates = configs.get(cat) or []
        for idx, t in enumerate(templates):
            erx, ery, erw, erh = [int(v) for v in t['cached_roi']]
            t_img = t['cached_t']
            m_img = t['cached_m']
            th, tw = int(t_img.shape[0]), int(t_img.shape[1])
            erw_eff = min(fw - erx, erw)
            erh_eff = min(fh - ery, erh)
            valid = True
            reason = ""
            if erw_eff <= 0 or erh_eff <= 0:
                valid, reason = False, "ROI 超出帧范围"
            elif erh_eff < th or erw_eff < tw:
                valid, reason = False, "ROI 小于模板"
            elif m_img.shape[:2] != (th, tw):
                valid, reason = False, "掩码与模板尺寸不一致"

            mask_f = None
            n = 0.0
            if valid:
                mask_f = (m_img > 0).astype(np.float32)
                n = float(mask_f.sum())
                if n <= 0:
                    valid, reason = False, "掩码为空"
            if valid:
                t_f = t_img.astype(np.float32)
                mu = float((t_f * mask_f).sum() / n)
                tc = (t_f - mu) * mask_f
                tn = float(np.sqrt(float((tc * tc).sum())))
                if tn <= 0:
                    valid, reason = False, "模板方差为 0"
            if not valid:
                blank = np.zeros((1, 1), np.float32)
                specs.append(TplSpec(cat, idx, (erx, ery, max(0, erw_eff), max(0, erh_eff)),
                                     th, tw, blank, blank, blank, 0.0, 0.0, False, reason))
                continue

            specs.append(TplSpec(
                cat=cat, index=idx,
                roi=(erx, ery, int(erw_eff), int(erh_eff)),
                th=th, tw=tw, t_f=t_f, mask_f=mask_f,
                tc=np.ascontiguousarray(tc), tn=tn, n=n, valid=True,
            ))
        compiled.cats[cat] = specs
        compiled.has[cat] = any(sp.valid for sp in specs)
        compiled.counts[cat] = len(specs)
    if use_battle:
        for cat in _BATTLE_ICONS:
            specs = compiled.cats[cat]
            if len(specs) != 1:
                raise ValueError(f"战斗双按钮匹配需要恰好一个 {cat} 模板")
            if not specs[0].valid:
                raise ValueError(f"战斗双按钮模板 {cat} 不可用：{specs[0].reason}")
            if specs[0].roi != tuple(configs[cat][0]['cached_roi']):
                raise ValueError(f"战斗双按钮模板 {cat} 的搜索框超出分析帧")
        if compiled.cats['battle_triangle'][0].roi != compiled.cats['battle_bars'][0].roi:
            raise ValueError("战斗双按钮必须使用同一搜索框")
    return compiled


# ===============================================================
#  互相关与批量打分
# ===============================================================

def _corr_cv2(stack: np.ndarray, kernel: np.ndarray) -> np.ndarray:
    """有效区（valid）互相关：输出 (H-kh+1, W-kw+1)。"""
    return cv2.matchTemplate(stack, kernel, cv2.TM_CCORR)


def _scores_cv2_batched(gray_batch: np.ndarray, compiled: CompiledTemplates,
                        categories: tuple | None = None) -> dict:
    n_frames = gray_batch.shape[0]
    scores: dict[str, np.ndarray] = {}
    for cat in compiled.cats if categories is None else categories:
        best = np.full(n_frames, -1.0, np.float32)
        for sp in compiled.cats.get(cat, ()):
            if not sp.valid:
                continue
            erx, ery, erw, erh = sp.roi
            kh, kw = sp.th, sp.tw
            oh, ow = erh - kh + 1, erw - kw + 1
            if oh <= 0 or ow <= 0:
                continue
            pitch = erh + kh - 1
            stack = np.zeros((n_frames * pitch, erw), np.float32)
            roi = gray_batch[:, ery:ery + erh, erx:erx + erw].astype(np.float32, copy=False)
            stack.reshape(n_frames, pitch, erw)[:, :erh, :] = roi

            # 输出行号 == 窗口顶行号，故每帧有效行为 [i*pitch, i*pitch + oh)
            row_idx = (np.arange(n_frames)[:, None] * pitch + np.arange(oh)[None, :]).ravel()

            def _take(stack_img, kernel):
                return _corr_cv2(stack_img, kernel)[row_idx].reshape(n_frames, oh, ow)

            c1 = _take(stack, sp.tc)
            c2 = _take(stack, sp.mask_f)
            c3 = _take(stack * stack, sp.mask_f)

            with np.errstate(divide="ignore", invalid="ignore"):
                var = c3 - (c2 * c2) / sp.n
                np.maximum(var, 0.0, out=var)
                den = sp.tn * np.sqrt(var)
                sc = np.where(den > 0, c1 / den, 0.0)
            sc = np.nan_to_num(sc, nan=0.0, posinf=0.0, neginf=0.0)
            best = np.maximum(best, sc.max(axis=(1, 2)))
        scores[cat] = best
    return scores


# ===============================================================
#  后端可用性与调度
# ===============================================================

def available_backends(profile=None) -> list[str]:
    return list(BACKEND_PREFERENCE)


def backend_label(backend: str) -> str:
    return BACKEND_LABEL.get(backend, backend)


def resolve_backend(requested: str | None, profile=None) -> str:
    """auto/空 → CPU 批量；选了不可用的旧后端则告警并回退 CPU 批量。"""
    avail = available_backends(profile)
    req = (requested or "auto").strip()
    if req in ("", "auto"):
        return avail[0] if avail else BACKEND_CPU_BATCH
    if req in avail:
        return req
    fallback = avail[0] if avail else BACKEND_CPU_BATCH
    app_core.warn(f"匹配后端 {backend_label(req)} 不可用，已回退到 {backend_label(fallback)}",
                  "matcher")
    return fallback


def scores_batch(gray_batch: np.ndarray, compiled: CompiledTemplates, backend: str,
                 configs: dict | None = None, proc_res: tuple | None = None,
                 n_threads: int = 4, categories: tuple | None = None) -> dict:
    use_battle = _uses_battle_icons(compiled.has)
    if use_battle:
        if gray_batch.shape[1:] != compiled.proc_res[::-1]:
            raise ValueError("战斗双按钮匹配的灰度帧尺寸与分析尺寸不符")
        if backend not in (BACKEND_CPU_BATCH, BACKEND_CV2_DIRECT):
            raise ValueError(f"战斗双按钮不支持此批量打分后端：{backend}")
    if backend == BACKEND_CPU_BATCH:
        return _scores_cv2_batched(gray_batch, compiled, categories=categories)
    if backend == BACKEND_CV2_DIRECT:
        if categories is not None:
            scores: dict[str, np.ndarray] = {}
            legacy_cats = tuple(c for c in _CATEGORIES if c in categories)
            if legacy_cats:
                scores.update(_scores_legacy(gray_batch, configs or {}, proc_res or compiled.proc_res,
                                             categories=legacy_cats))
            extra_cats = tuple(c for c in _BATTLE_ICONS if c in categories)
            if extra_cats:
                scores.update(_scores_cv2_batched(gray_batch, compiled, categories=extra_cats))
            return scores
        scores = _scores_legacy(gray_batch, configs or {}, proc_res or compiled.proc_res)
        if use_battle:
            scores.update(_scores_cv2_batched(gray_batch, compiled, categories=_BATTLE_ICONS))
        return scores
    raise ValueError(f"unsupported backend for scores_batch: {backend}")


# ===============================================================
#  Matcher
# ===============================================================

class Matcher:
    """模板 + 后端 + 静止帧跳过 + 统计。

    classify() 输入一批灰度帧，输出 np.int8 状态数组，
    语义与逐帧 classify_gray 完全一致。
    """

    def __init__(self, compiled: CompiledTemplates, configs: dict, thresholds: dict,
                 proc_res: tuple, backend: str = BACKEND_CV2_DIRECT,
                 skip_identical: bool = True, n_threads: int = 4):
        self.compiled = compiled
        self.configs = configs
        self.thresholds = thresholds
        self.proc_res = tuple(proc_res)
        self.backend = backend
        self.skip_identical = bool(skip_identical)
        self.n_threads = int(n_threads)

        self._prev_gray: np.ndarray | None = None
        self._prev_state: int | None = None
        self._prev_scores: dict[str, float] = {}
        self.stats = {"frames": 0, "matched": 0, "skipped": 0, "match_seconds": 0.0}

    def score_batch(self, gray_batch: np.ndarray) -> dict[str, np.ndarray]:
        """批量打分（支持静止帧逐字节跳过并原样复用上一帧分数）。"""
        n = int(gray_batch.shape[0])
        cats = tuple(self.compiled.cats)
        if n == 0:
            return {c: np.zeros(0, np.float32) for c in cats}

        same = np.zeros(n, bool)
        if self.skip_identical:
            if self._prev_gray is not None and self._prev_scores:
                prev = self._prev_gray
                same[0] = (gray_batch[0].shape == prev.shape) and bool(
                    np.array_equal(gray_batch[0], prev))
            if n > 1:
                same[1:] = np.all(gray_batch[1:] == gray_batch[:-1], axis=(1, 2))

        idx = np.flatnonzero(~same)
        out = {c: np.full(n, -1.0, np.float32) for c in cats}
        matched = int(idx.size)
        t0 = time.perf_counter()
        if matched:
            sub = np.ascontiguousarray(gray_batch[idx])
            sc = scores_batch(sub, self.compiled, self.backend,
                              configs=self.configs, proc_res=self.proc_res,
                              n_threads=self.n_threads)
            for c in cats:
                if c in sc:
                    out[c][idx] = sc[c]
        dt = time.perf_counter() - t0

        if self.skip_identical:
            for c in cats:
                arr = out[c]
                last = float(self._prev_scores.get(c, -1.0))
                for i in range(n):
                    if same[i]:
                        arr[i] = last
                    else:
                        last = float(arr[i])
                self._prev_scores[c] = last
        else:
            for c in cats:
                self._prev_scores[c] = float(out[c][-1])

        self._prev_gray = np.ascontiguousarray(gray_batch[-1])
        self._prev_state = None
        self.stats["frames"] += n
        self.stats["matched"] += matched
        self.stats["skipped"] += (n - matched)
        self.stats["match_seconds"] += dt
        return out

    def classify_one(self, gray: np.ndarray) -> int:
        return int(self.classify(gray[None, ...])[0])

    def classify(self, gray_batch: np.ndarray) -> np.ndarray:
        n = int(gray_batch.shape[0])
        if n == 0:
            return np.zeros(0, np.int8)

        same = np.zeros(n, bool)
        if self.skip_identical:
            if self._prev_gray is not None and self._prev_state is not None:
                prev = self._prev_gray
                same[0] = (gray_batch[0].shape == prev.shape) and bool(
                    np.array_equal(gray_batch[0], prev))
            if n > 1:
                same[1:] = np.all(gray_batch[1:] == gray_batch[:-1], axis=(1, 2))

        idx = np.flatnonzero(~same)
        out = np.empty(n, np.int8)
        matched = int(idx.size)
        t0 = time.perf_counter()
        if matched:
            sub = np.ascontiguousarray(gray_batch[idx])
            sc = scores_batch(sub, self.compiled, self.backend,
                              configs=self.configs, proc_res=self.proc_res,
                              n_threads=self.n_threads)
            out[idx] = classify_from_scores(sc, self.compiled.has, self.thresholds)
        dt = time.perf_counter() - t0

        if self.skip_identical:
            last = self._prev_state
            for i in range(n):
                if same[i]:
                    out[i] = last
                else:
                    last = int(out[i])

        self._prev_gray = np.ascontiguousarray(gray_batch[-1])
        self._prev_state = int(out[-1])
        self._prev_scores = {}
        self.stats["frames"] += n
        self.stats["matched"] += matched
        self.stats["skipped"] += (n - matched)
        self.stats["match_seconds"] += dt
        return out

    @property
    def ms_per_frame(self) -> float:
        m = self.stats["matched"]
        return (self.stats["match_seconds"] * 1000.0 / m) if m else 0.0

    def skip_ratio(self) -> float:
        f = self.stats["frames"]
        return (self.stats["skipped"] / f) if f else 0.0

    def describe(self) -> str:
        return (f"匹配 {backend_label(self.backend)} · {self.ms_per_frame:.3f} ms/帧 · "
                f"静止帧跳过 {self.skip_ratio() * 100:.0f}%")


