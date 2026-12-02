"""pause_rules.py —— 暂停段判定规则（纯函数层）

从 analyzer.py 抽出的**可判定核心**：不依赖 GUI、解码、模板、文件系统。

设计目标
--------
1. **可测**：输入 numpy 数组，输出掩码，不需要视频。
2. **可对照**：与 analyzer 里的原实现逐行等价，可用真实视频做双跑比对。
3. **可调**：三个参数显式传入，不藏在全局配置里。

判定规则（与上游 v26.10.07 一致）
--------------------------------
· still_frames = max(2, int(fps * still_time))
· 某帧 k 视为「有动作」当且仅当 diffs[k] > motion_thresh 或 diffs[k+1] > motion_thresh
· 整段无动作 → 只保留首尾各 still_frames 帧，中间全删
· 有动作时，对每段「连续无动作」游程：
    - 长度 ≤ still_frames → 不删
    - 位于段首 → 保留末尾 still_frames 帧
    - 位于段尾 → 保留开头 still_frames 帧
    - 位于段中 → 左右各留一半（still_frames//2）
· 边界差分 < boundary_thresh 的暂停段 → 整段删除（mode='all'）
· 默认 boundary_thresh=4.0（与旧 5.0 - 1.0 逐帧等价，用户输入即实际全删界限）

本模块只做「判定」，不做导出、不做变速跳帧。
"""

from __future__ import annotations

import math
from typing import Iterable, Sequence

import numpy as np

# 与上游 analyzer.build_segments 内的默认值保持一致
DEFAULT_STILL_TIME = 0.1      # 秒
DEFAULT_MOTION_THRESH = 2.0   # 帧差阈值
DEFAULT_BOUNDARY_THRESH = 4.0 # 段边界差分阈值（默认 4.0，与旧 5.0 - 1.0 逐帧等价）
BOUNDARY_HYSTERESIS = 0.0     # 已取消隐藏 -1.0 偏移，用户输入即实际全删界限

# 与 frame_types.FRAME_TYPE_PAUSE 一致（此处硬编码避免循环依赖）
FRAME_TYPE_PAUSE = 1


def still_frames_for(fps: float, still_time: float = DEFAULT_STILL_TIME) -> int:
    """把「静止保留时长（秒）」换算成帧数，至少 2 帧。"""
    return max(2, int(float(fps) * float(still_time)))


def pause_mask(s_i: int, e_i: int, diffs: np.ndarray,
               still_frames: int, motion_thresh: float) -> tuple[np.ndarray, str]:
    """单个暂停段内的删除掩码（1=删除）。返回 (mask, mode)。

    与 analyzer._analyze_pause_mask 逐行等价（同样的向量化实现）。
    """
    seg_len = e_i - s_i + 1
    if seg_len <= 0:
        return np.zeros(0, dtype=np.uint8), 'all'

    active_mask = np.zeros(seg_len, dtype=bool)
    if seg_len > 1:
        hot = diffs[s_i + 1: s_i + seg_len] > motion_thresh
        active_mask[1:] = hot
        active_mask[:-1] |= hot

    del_mask = np.zeros(seg_len, dtype=np.uint8)

    change = np.flatnonzero(np.diff(active_mask.view(np.int8))) + 1
    run_starts = np.concatenate(([0], change))
    run_ends = np.concatenate((change - 1, [seg_len - 1]))
    run_vals = active_mask[run_starts]

    if not bool(run_vals.any()):
        if seg_len > 2 * still_frames:
            del_mask[still_frames: seg_len - still_frames] = 1
        return del_mask, 'auto'

    for val, s, e in zip(run_vals, run_starts, run_ends):
        if val:
            continue
        run_len = int(e) - int(s) + 1
        if run_len > still_frames:
            if s == 0:
                keep_start = int(e) - still_frames + 1
                del_mask[0:keep_start] = 1
            elif e == seg_len - 1:
                keep_end = int(s) + still_frames - 1
                del_mask[keep_end + 1:int(e) + 1] = 1
            else:
                half = still_frames // 2
                other_half = still_frames - half
                del_mask[int(s) + half: int(e) - other_half + 1] = 1

    return del_mask, 'auto'


def pause_segments(states: np.ndarray, diffs: np.ndarray, fps: float,
                   still_time: float = DEFAULT_STILL_TIME,
                   motion_thresh: float = DEFAULT_MOTION_THRESH,
                   pause_type: int = FRAME_TYPE_PAUSE) -> list[dict]:
    """按 states 切段，只产出暂停段（含掩码），不处理边界与变速。"""
    total = int(len(states))
    still_frames = still_frames_for(fps, still_time)
    out: list[dict] = []

    i = 0
    while i < total:
        curr = int(states[i])
        s_i = i
        while i < total and int(states[i]) == curr:
            i += 1
        e_i = i - 1
        if curr == int(pause_type):
            mask, mode = pause_mask(s_i, e_i, diffs, still_frames, motion_thresh)
            out.append({
                'id': len(out),
                'start': s_i,
                'end': e_i,
                'mode': mode,
                'local_del_mask': mask,
                'boundary_diff': 0.0,
            })
    return out


def boundary_mode(boundary_diff: float,
                  boundary_thresh: float = DEFAULT_BOUNDARY_THRESH) -> str:
    """选择边界模式；< boundary_thresh 整段删除（all），其余按掩码删（auto）。"""
    lower = float(boundary_thresh) - BOUNDARY_HYSTERESIS
    return 'all' if float(boundary_diff) < lower else 'auto'


def apply_boundary(pauses: Sequence[dict], boundary_diffs: Iterable[float],
                   boundary_thresh: float = DEFAULT_BOUNDARY_THRESH) -> None:
    """用边界差分决定「整段删除」还是「按掩码删」。原地修改 pauses。

    规则与 analyzer.build_segments 一致：
    diff < boundary_thresh - BOUNDARY_HYSTERESIS（默认即 < boundary_thresh）→ mode='all'；其余为 auto。
    """
    for p, d in zip(pauses, boundary_diffs):
        diff = float(d)
        p['boundary_diff'] = diff
        p['mode'] = boundary_mode(diff, boundary_thresh)


def delete_array(total: int, pauses: Sequence[dict]) -> np.ndarray:
    """把暂停段（all / auto）折算成全局删除布尔数组（不含变速跳帧与片段裁剪）。"""
    del_mask = np.zeros(int(total), dtype=bool)
    for seg in pauses:
        s, e = int(seg['start']), int(seg['end'])
        mode = seg.get('mode', 'auto')
        if mode == 'all':
            del_mask[s:e + 1] = True
        elif mode == 'auto' and 'local_del_mask' in seg:
            m = seg['local_del_mask']
            del_mask[s:e + 1] = (m == 1) | (m == 2)
    return del_mask


# ===============================================================
#  标准无黑边 16:9 录屏：零延迟单趟因果暂停状态机
# ===============================================================

FSM16X9_TRIANGLE_FLOOR = 0.70
FSM16X9_LETTER_FLOOR = 0.70
FSM16X9_BARS_VETO = 0.55


class PauseFsm16x9:
    """标准 16:9 录屏的零延迟单趟因果暂停状态机。

    规则：
    · 进入暂停：未处于暂停时，▶ >= 0.70 且 ▶ > Ⅱ，同时中央 U/S/E 任一字母 >= 0.70。
    · 维持暂停：已处于暂停时，▶ 胜出，或中央字母 >= 0.70 且未被强 Ⅱ（>= 0.55 且 >= ▶）否决；否则退出暂停。
    · 变速抑制：非暂停但 ▶ 胜出（btn and not is_pause）一律压回普通帧（0），避免默认 1× 加速误跳。
    · 兜底状态夹紧：非暂停且未触发变速抑制时沿用 fallback_states，其中 FRAME_TYPE_PAUSE 夹紧为 0。
    · 数值精度：分数经 float（float64）清洗与阈值比较。
    """

    def __init__(
        self,
        *,
        triangle_floor: float = FSM16X9_TRIANGLE_FLOOR,
        letter_floor: float = FSM16X9_LETTER_FLOOR,
        bars_veto: float = FSM16X9_BARS_VETO,
    ):
        self.triangle_floor = float(triangle_floor)
        self.letter_floor = float(letter_floor)
        self.bars_veto = float(bars_veto)
        for name, val in (
            ("triangle_floor", self.triangle_floor),
            ("letter_floor", self.letter_floor),
            ("bars_veto", self.bars_veto),
        ):
            if not math.isfinite(val):
                raise ValueError(f"16:9 状态机参数 {name} 必须为有限数值：{val!r}")
        self._paused = False

    def reset(self) -> None:
        """复位暂停状态。"""
        self._paused = False

    @staticmethod
    def _clean_score(val: float) -> float:
        f = float(val)
        return f if math.isfinite(f) else -1.0

    def push_batch(
        self,
        triangle: np.ndarray,
        bars: np.ndarray,
        letters: np.ndarray,
        fallback_states: np.ndarray | None = None,
    ) -> np.ndarray:
        """喂入一批逐帧分数，零延迟即时返回对应状态数组。"""
        n = len(triangle)
        if not (len(bars) == len(letters) == n):
            raise ValueError("16:9 状态机输入分数数组长度不一致")
        if fallback_states is not None and len(fallback_states) != n:
            raise ValueError("fallback_states 长度与分数数组不一致")

        emitted = np.empty(n, dtype=np.int8)
        clean = self._clean_score
        tf, lf, bv = self.triangle_floor, self.letter_floor, self.bars_veto
        for i in range(n):
            ti = clean(triangle[i])
            bi = clean(bars[i])
            li = clean(letters[i])
            fb = int(fallback_states[i]) if fallback_states is not None else 0

            btn = (ti >= tf) and (ti > bi)
            let = li >= lf
            b_veto = (bi >= bv) and (bi >= ti)

            if not self._paused:
                is_pause = btn and let
                if is_pause:
                    self._paused = True
            else:
                is_pause = btn or (let and not b_veto)
                if not is_pause:
                    self._paused = False

            suppress_speed = btn and not is_pause
            if is_pause:
                emitted[i] = FRAME_TYPE_PAUSE
            elif suppress_speed:
                emitted[i] = 0
            else:
                emitted[i] = 0 if fb == FRAME_TYPE_PAUSE else fb
        return emitted


def pause_fsm_16x9(
    triangle: np.ndarray,
    bars: np.ndarray,
    letters: np.ndarray,
    **kwargs,
) -> np.ndarray:
    """整数组版 16:9 因果暂停判定（返回 bool 掩码，True=暂停帧）。"""
    return PauseFsm16x9(**kwargs).push_batch(triangle, bars, letters) == FRAME_TYPE_PAUSE
