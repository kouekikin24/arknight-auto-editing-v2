"""分段清单的暂停合并：用输出区间和访问次数验证，不依赖机器速度。"""

import random
import unittest

import numpy as np

from editor_session import build_valid_segments_for_export
from frame_types import FRAME_TYPE_1X, FRAME_TYPE_2X, FRAME_TYPE_NORMAL, FRAME_TYPE_PAUSE


def keep(start, end):
    return {"start": start, "end": end, "mode": "keep"}


def segments(states, pauses, *, split=False, merge=True):
    return build_valid_segments_for_export(
        len(states), np.asarray(states, dtype=np.int8), pauses, [], [], split, merge,
    )


class PauseMergeTest(unittest.TestCase):
    def test_holes_and_deleted_prefix(self):
        states = [FRAME_TYPE_NORMAL] + [FRAME_TYPE_PAUSE] * 8 + [FRAME_TYPE_1X, FRAME_TYPE_2X]
        pauses = [dict(start=1, end=8, mode="auto", local_del_mask=np.array([1, 3, 0, 2, 0, 1, 3, 0]))]
        runs = [(2, 3), (5, 5), (7, 8)]
        self.assertEqual(segments(states, pauses, split=True), [
            {"label": "other", "ranges": [(0, 0)]},
            {"label": "pause_merged", "ranges": runs},
            {"label": "1x", "ranges": [(9, 9)]},
            {"label": "2x", "ranges": [(10, 10)]},
        ])
        self.assertEqual(segments(states, pauses, merge=False), [
            {"label": "normal", "ranges": [(0, 0)]},
            *({"label": "pause", "ranges": [run]} for run in runs),
            {"label": "normal", "ranges": [(9, 10)]},
        ])

    def test_adjacent_orphan_and_clipped_end(self):
        states = [FRAME_TYPE_PAUSE] * 8 + [FRAME_TYPE_NORMAL] + [FRAME_TYPE_PAUSE] * 2
        self.assertEqual(segments(states, [keep(0, 2), keep(3, 4), keep(9, 30)]), [
            {"label": "pause_merged", "ranges": [(0, 2)]},
            {"label": "pause_merged", "ranges": [(3, 4)]},
            {"label": "pause_merged", "ranges": [(5, 7)]},
            {"label": "normal", "ranges": [(8, 8)]},
            {"label": "pause_merged", "ranges": [(9, 10)]},
        ])

    def test_unsorted_overlaps_use_first_match_in_input_order(self):
        rng = random.Random(42)
        for _ in range(100):
            total = 64
            first = rng.randrange(1, total)
            pauses = [keep(start, rng.randrange(start, total)) for start in rng.choices(range(total), k=24)]
            pauses += [keep(0, total - 1), dict(start=0, end=first - 1, mode="all")]
            original = [dict(p) for p in pauses]
            # 旧算法每次从头查找第一个覆盖当前帧的区间；末尾的全长段保证有解。
            expected = []
            i = first
            while i < total:
                end = next(p["end"] for p in pauses if p["start"] <= i <= p["end"])
                expected.append({"label": "pause_merged", "ranges": [(i, end)]})
                i = end + 1
            self.assertEqual(segments([FRAME_TYPE_PAUSE] * total, pauses), expected)
            self.assertEqual(pauses, original)

    def test_disjoint_pauses_do_not_rescan_prefixes(self):
        reads = 0

        class CountingPause(dict):
            def __getitem__(self, key):
                nonlocal reads
                reads += 1
                return super().__getitem__(key)

        count = 512
        pauses = [CountingPause(keep(2 * n, 2 * n)) for n in range(count)]
        states = [FRAME_TYPE_PAUSE, FRAME_TYPE_NORMAL] * count
        self.assertEqual(len(segments(states, pauses)), 2 * count)
        self.assertLess(reads, 20 * count)
