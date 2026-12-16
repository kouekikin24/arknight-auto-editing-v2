"""分析中的编辑入口与 Qt 时间轴本地副本必须同时保持只读。"""

import os
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from qt_ui.main_window import MainWindow


class AnalysisEditLockTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        for mock in (
            patch("app_core.app_home", return_value=home.name),
            patch.object(QMessageBox, "information"),
            patch.object(QMessageBox, "critical"),
        ):
            mock.start()
            self.addCleanup(mock.stop)
        self.win = MainWindow(auto_probe=False)
        self.addCleanup(self.win.cleanup)
        self.s = self.win.session
        self.s.video_path = "sample.mp4"
        self.canvas = self.win.timeline.canvas
        self.canvas.resize(1200, 84)
        self.finish()

    def finish(self):
        self.s._finish_analysis(
            np.zeros(120, dtype=np.int8), np.zeros(120),
            [dict(id=0, start=30, end=39, mode="keep")], [],
        )

    def start(self):
        # 保留真实的启动/回调路径，只暂停后台解码，控制结果提交的时机。
        with patch.object(self.s, "_proc_res_for_video", return_value=(400, 225)), \
                patch.object(self.s, "_track_worker"):
            self.win.start_or_cancel_analysis()
        self.assertTrue(self.s.is_task_active("analysis"))

    def drag(self):
        QTest.mousePress(self.canvas, Qt.LeftButton, pos=QPoint(1, 36))
        QTest.mouseMove(self.canvas, QPoint(200, 36))
        QTest.mouseRelease(self.canvas, Qt.LeftButton, pos=QPoint(200, 36))

    def test_reanalysis_blocks_local_and_session_edits_but_allows_seek(self):
        self.start()
        self.drag()
        self.assertEqual(self.s.clip_segments[0]["keep_in"], 0)
        self.assertEqual(self.canvas.clip_segments, self.s.clip_segments)
        self.assertEqual(self.s.undo_count(), 0)
        self.assertIn("编辑", self.win.lbl_info.text())
        with patch.object(self.s, "seek") as seek:
            QTest.mouseClick(self.canvas, Qt.LeftButton, pos=QPoint(800, 20))
            seek.assert_called_once_with(80)
        self.finish()
        self.drag()
        self.assertEqual(self.s.clip_segments[0]["keep_in"], 20)
        self.assertTrue(self.s.undo())
        self.assertEqual(self.s.clip_segments[0]["keep_in"], 0)

    def test_session_guards_and_cancel_preserve_history(self):
        self.s.set_single_pause_mode(0, "all")
        self.s.set_single_pause_mode(0, "keep")
        self.s.undo()
        self.start()
        self.assertFalse(self.s.can_undo())
        self.assertFalse(self.s.can_redo())
        self.assertFalse(self.s.undo())
        self.assertFalse(self.s.redo())
        self.s.clear_undo_history()
        self.s.begin_clip_drag()
        self.assertIsNone(self.s._drag_start_snapshot)
        self.assertFalse(self.s.move_clip_handle(0, "in", 20))
        self.assertFalse(self.s.commit_clip_drag())
        self.assertFalse(self.s.toggle_segment_at_frame(33))
        self.assertFalse(self.s.set_single_pause_mode(0, "keep"))
        self.assertIsNone(self.s.cycle_pause_at_frame(33, ["all", "keep"]))
        result = self.s.apply_pause_mode("keep", preserve_manual=False)
        self.assertEqual(result["updated"], 0)
        self.assertEqual(self.s.pause_segments[0]["mode"], "all")
        self.assertEqual((self.s.undo_count(), self.s.redo_count()), (1, 1))
        self.assertTrue(self.s.cancel_analysis())
        self.assertTrue(self.s.redo())
        self.assertEqual(self.s.pause_segments[0]["mode"], "keep")
        self.assertTrue(self.s.undo())

    def test_controls_and_shortcuts_stay_locked_after_pause_selection(self):
        self.s.set_single_pause_mode(0, "all")
        self.start()
        self.s.select_pause(0)
        self.assertFalse(self.win.btn_undo.isEnabled())
        self.assertFalse(self.win.settings.btn_keep_sel.isEnabled())
        self.assertFalse(self.win.settings.apply_pause_btn_keep.isEnabled())
        QTest.mouseClick(self.canvas, Qt.RightButton, pos=QPoint(330, 36))
        self.assertEqual(self.s.undo_count(), 1)
        QTest.keyClick(self.canvas, Qt.Key_Z, Qt.ControlModifier)
        self.assertEqual(self.s.pause_segments[0]["mode"], "all")
        self.assertEqual(self.s.undo_count(), 1)
        self.s.cancel_analysis()
        self.assertTrue(self.win.btn_undo.isEnabled())
        self.assertTrue(self.win.settings.btn_keep_sel.isEnabled())
        self.assertTrue(self.win.settings.apply_pause_btn_keep.isEnabled())
        self.win.settings.btn_keep_sel.click()
        self.assertEqual(self.s.pause_segments[0]["mode"], "keep")

    def test_pending_press_cannot_resume_after_cancellation(self):
        QTest.mousePress(self.canvas, Qt.LeftButton, pos=QPoint(1, 36))
        self.start()
        self.s.cancel_analysis()
        QTest.mouseMove(self.canvas, QPoint(200, 36))
        QTest.mouseRelease(self.canvas, Qt.LeftButton, pos=QPoint(200, 36))
        self.assertEqual(self.s.clip_segments[0]["keep_in"], 0)
        self.assertEqual(self.s.undo_count(), 0)
        self.drag()
        self.assertEqual(self.s.clip_segments[0]["keep_in"], 20)

    def test_active_drag_must_finish_before_analysis(self):
        QTest.mousePress(self.canvas, Qt.LeftButton, pos=QPoint(1, 36))
        QTest.mouseMove(self.canvas, QPoint(200, 36))
        self.assertIsNotNone(self.s._drag_start_snapshot)
        with patch.object(self.s, "_track_worker"), patch.object(self.s, "_proc_res_for_video"):
            self.win.start_or_cancel_analysis()
        self.assertFalse(self.s.is_task_active("analysis"))
        self.assertIn("松开", self.win.lbl_info.text())
        QTest.mouseRelease(self.canvas, Qt.LeftButton, pos=QPoint(200, 36))
        self.assertEqual(self.s.clip_segments[0]["keep_in"], 20)
        self.assertTrue(self.s.undo())
        self.start()

    def test_scope_analysis_keeps_its_reset_policy_and_blocks_new_drags(self):
        self.s.battle_scope_path = "scope.json"
        self.s.set_single_pause_mode(0, "all")
        self.start()
        self.assertEqual(self.s.clip_segments, [])
        self.assertEqual(self.s.undo_count(), 0)
        self.s.begin_clip_drag()
        self.assertIsNone(self.s._drag_start_snapshot)
        self.assertFalse(self.win.settings.apply_pause_btn_keep.isEnabled())
        self.assertTrue(self.s.cancel_analysis())
        self.assertTrue(self.win.settings.apply_pause_btn_keep.isEnabled())
        self.assertFalse(self.win.settings.btn_keep_sel.isEnabled())

    def test_worker_start_failure_unlocks_editing(self):
        with patch.object(self.s, "_proc_res_for_video"), \
                patch.object(self.s, "_track_worker", side_effect=RuntimeError("启动失败")):
            self.assertFalse(self.s.start_analysis())
        self.assertFalse(self.s.is_task_active("analysis"))
        self.assertTrue(self.win.settings.apply_pause_btn_keep.isEnabled())
        self.drag()
        self.assertEqual(self.s.clip_segments[0]["keep_in"], 20)
