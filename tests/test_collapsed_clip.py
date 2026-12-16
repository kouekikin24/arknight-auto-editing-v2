"""通过真实鼠标事件验证时间轴手柄的方向选择。"""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from analyzer import build_delete_set
from editor_session import EditorSession, build_clip_segments
from qt_ui.timeline import TimelineCanvas


class CollapsedClipTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.session = EditorSession()
        self.session.total_frames = 100
        self.session.clip_segments = build_clip_segments([], 100)
        self.canvas = TimelineCanvas()
        self.addCleanup(self.canvas.close)
        self.canvas.resize(1000, 84)
        self.canvas.total_frames = 100
        self.canvas.clip_drag_started.connect(self.session.begin_clip_drag)
        self.canvas.clip_handle_moved.connect(self.session.move_clip_handle)
        self.canvas.drag_ended.connect(self.session.commit_clip_drag)
        self.canvas.show()

    def drag(self, start, end):
        self.canvas.clip_segments = [dict(seg) for seg in self.session.clip_segments]
        QTest.mousePress(self.canvas, Qt.LeftButton, pos=QPoint(start, 36))
        QTest.mouseMove(self.canvas, QPoint(end, 36))
        QTest.mouseRelease(self.canvas, Qt.LeftButton, pos=QPoint(end, 36))
        self.assertEqual(self.canvas.clip_segments, self.session.clip_segments)

    def check_reopen(self, end, expected):
        self.drag(999, 600)
        self.drag(1, 600)
        clip = self.session.clip_segments[0]
        self.assertEqual((clip["keep_in"], clip["keep_out"]), (60, 59))
        self.drag(600, end)
        self.assertEqual((clip["keep_in"], clip["keep_out"]), expected)
        deleted = build_delete_set(
            100, np.zeros(100, dtype=np.int8), [], [], [clip], False, False, 1
        )
        self.assertEqual(np.flatnonzero(~deleted).tolist(), list(range(expected[0], expected[1] + 1)))
        self.assertTrue(self.session.undo())
        restored = self.session.clip_segments[0]
        self.assertEqual((restored["keep_in"], restored["keep_out"]), (60, 59))

    def test_reopen_to_the_left(self):
        self.check_reopen(400, (40, 59))

    def test_reopen_to_the_right(self):
        self.check_reopen(800, (60, 79))

    def test_nearby_handles_of_different_clips_still_trim(self):
        self.session.clip_segments = build_clip_segments([{"start": 60, "end": 60}], 100)
        self.drag(605, 400)
        self.assertEqual(self.session.clip_segments[0]["keep_out"], 39)
        self.assertTrue(self.session.undo())
        self.drag(605, 800)
        self.assertEqual(self.session.clip_segments[1]["keep_in"], 80)

    def test_overlapping_hit_areas_do_not_mean_an_empty_clip(self):
        clip = self.session.clip_segments[0]
        clip.update(keep_in=60, keep_out=60)
        self.drag(605, 800)
        self.assertEqual((clip["keep_in"], clip["keep_out"]), (80, 79))
