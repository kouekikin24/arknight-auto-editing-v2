# qt_ui/main_window/session_callbacks.py —— 会话事件回调、状态栏刷新与任务卡顿看门狗混入

from __future__ import annotations

from typing import Any
import os

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QMessageBox

import app_core
from editor_session import fmt_time, jitter_effective_state
from qt_ui.theme import repolish, vector_icon

from .helpers import _resolve_hook


class _SessionCallbacksMixin:
    def _connect_session(self) -> None:
        b = self._bridge
        b.io_output.connect(self._on_io_output)
        b.video_loaded.connect(self._on_video_loaded)
        b.thumbnails_updated.connect(self._on_thumbnails_updated)
        b.waveform_updated.connect(self._on_waveform_updated)
        b.pts_index_ready.connect(self._on_pts_index_ready)
        b.bitrate_probed.connect(self._on_bitrate_probed)
        b.play_state.connect(self._on_play_state)
        b.audio_info.connect(self._on_audio_info)
        b.audio_auto_muted.connect(self._on_audio_auto_muted)
        b.frame_ready.connect(self._on_frame_ready)
        b.preview_error.connect(self._on_preview_error)
        b.cursor_changed.connect(self._on_cursor_changed)
        b.timeline_changed.connect(self._on_timeline_changed)
        b.undo_changed.connect(self._on_undo_changed)
        b.pause_selected.connect(self._on_pause_selected)
        b.pause_counts.connect(self._on_pause_counts)
        b.jitter_selected.connect(self._on_jitter_selected)
        b.jitter_counts.connect(self._on_jitter_counts)
        b.perf_updated.connect(self._on_perf_updated)
        b.analysis_started.connect(self._on_analysis_started)
        b.analysis_progress.connect(self._on_analysis_progress)
        b.analysis_finished.connect(self._on_analysis_finished)
        b.analysis_failed.connect(self._on_analysis_failed)
        b.analysis_cancelled.connect(self._on_analysis_cancelled)
        b.export_started.connect(self._on_export_started)
        b.export_progress.connect(self._on_export_progress)
        b.export_finished.connect(self._on_export_finished)
        b.export_cancelled.connect(self._on_export_cancelled)
        b.segment_export_started.connect(self._on_segment_export_started)
        b.segment_export_progress.connect(self._on_segment_export_progress)
        b.segment_export_finished.connect(self._on_segment_export_finished)
        b.segment_export_cancelled.connect(self._on_segment_export_cancelled)
        b.warning_msg.connect(self._on_warning_msg)
        b.error_msg.connect(self._on_error_msg)
        b.invoke_on_main.connect(self._on_invoke_on_main, Qt.ConnectionType.QueuedConnection)

    def _on_audio_info(self, has_audio: Any) -> None:
        if self._cleaned_up:
            return
        self._audio_has_track = None if has_audio is None else bool(has_audio)
        if self._audio_has_track is False:
            self._vol_popup_pinned = False
            if hasattr(self, "_vol_popup"):
                self._vol_popup.hide()
        self._sync_audio_ui()

    def _on_audio_auto_muted(self, auto_muted: bool) -> None:
        if self._cleaned_up:
            return
        self._audio_auto_muted_io = bool(auto_muted)
        self._sync_audio_ui()

    def _on_warning_msg(self, title: str, msg: str) -> None:
        if self._suppress_task_modal():
            return
        QMessageBox.warning(self, title, msg)

    def _on_error_msg(self, title: str, msg: str) -> None:
        if self._suppress_task_modal():
            return
        QMessageBox.critical(self, title, msg)

    def _dispatch_to_main(self, fn: Any) -> None:
        if self._cleaned_up:
            return
        try:
            self._bridge.invoke_on_main.emit(fn)
        except RuntimeError as exc:
            app_core.warn(f"主线程调度桥接已失效: {exc}", "ui")

    def _on_invoke_on_main(self, fn: Any) -> None:
        if self._cleaned_up or self.session._closing:
            return
        if callable(fn):
            fn()

    def _on_io_output(self) -> None:
        if self._cleaned_up:
            return
        for _ in range(4):
            if self.session.poll_frame() is None:
                break

    def _sync_preview_pts_index(self) -> bool:
        cur_pts = self.session.preview_pts_index()
        if self.timeline.canvas.preview_pts_index is not cur_pts:
            self.timeline.set_preview_pts_index(cur_pts)
            return True
        return False

    def _on_frame_ready(self, frame_idx: int, rgb: Any) -> None:
        if self._cleaned_up or self.session._preview_stale:
            return
        pts_changed = self._sync_preview_pts_index()
        if rgb is not None:
            self.video_canvas.set_frame_rgb(rgb, frame_idx, self.session.total_frames)
        else:
            self.video_canvas.set_frame_counter(frame_idx, self.session.total_frames)
        if pts_changed or getattr(self, "_last_osd_ctx_frame", None) != frame_idx:
            self._refresh_canvas_osd_context(frame_idx)
            self._last_osd_ctx_frame = frame_idx
        if pts_changed:
            self.lbl_time.setText(self.session.time_text())

    def _on_video_loaded(self, info: dict[str, Any]) -> None:
        if self._cleaned_up or not isinstance(info, dict):
            return
        path = str(info.get("path") or "")
        if path:
            self.input_edit.setText(path)
        auto_out = str(info.get("auto_output") or "")
        if auto_out:
            self.settings.set_output_path(auto_out)
        self.settings.reset_source_bitrate()
        canvas = self.timeline.canvas
        if (
            canvas.active_handle is not None
            or canvas._pending_candidates
            or canvas._clip_drag_notified
            or canvas._panning
        ):
            canvas.cancel_active_drag()
        self.video_canvas.clear_frame()
        self.timeline.clear_thumbnails()
        self.timeline.clear_waveform()
        self.timeline.set_video_label(os.path.basename(path) if path else "")
        self.timeline.set_video_meta(
            int(info.get("total_frames") or 0),
            float(info.get("fps") or 30.0),
            None,
        )
        self.timeline.set_preview_pts_index(self.session.preview_pts_index())
        self.timeline.set_segments([], [], [], jitter_segments=[], selected_jitter_id=None)
        self.settings.set_selected_jitter(None, "")
        self.settings.update_jitter_counts([])
        self._last_analysis_pct = 0
        self._set_analyze_button_running(False)
        self._stop_stall_monitor_if_idle()
        self._status_override = ""
        self._invalidate_params_cache()
        cursor = self.session.preview_cursor()
        self._last_osd_ctx_frame = None
        self.video_canvas.set_frame_counter(cursor, self.session.total_frames)
        self.lbl_time.setText(self.session.time_text())
        self._sync_jump_box()
        self._refresh_status_lines()
        self._refresh_canvas_osd_context(cursor)

    def _on_thumbnails_updated(self, ts_ms: int, rgb: Any) -> None:
        if self._cleaned_up:
            return
        if ts_ms < 0 or rgb is None:
            self.timeline.clear_thumbnails()
            return
        arr = np.ascontiguousarray(rgb)
        if arr.ndim != 3 or arr.shape[2] != 3 or arr.dtype != np.uint8:
            return
        h, w, _ = arr.shape
        if h <= 0 or w <= 0:
            return
        qimg = QImage(arr.data, w, h, w * 3, QImage.Format.Format_RGB888).copy()
        self.timeline.set_thumbnail_at(int(ts_ms), qimg)

    def _on_waveform_updated(self, waveform: Any) -> None:
        if self._cleaned_up:
            return
        if waveform is None:
            self.timeline.clear_waveform()
        else:
            self.timeline.set_waveform(waveform)

    def _on_timeline_viewport_thumbs(self, timestamps_sec: Any, precise: bool) -> None:
        if self._cleaned_up:
            return
        self.session.request_viewport_thumbnails(timestamps_sec, precise=bool(precise))

    def _on_pts_index_ready(self, _pts_idx: Any = None) -> None:
        if self._cleaned_up or self.session._source_timeline is not None:
            return
        sess_fps = self.session._valid_fps() or 30.0
        if (
            self.timeline.canvas.total_frames != self.session.total_frames
            or abs(float(self.timeline.canvas.fps) - sess_fps) > 1e-6
        ):
            self.timeline.set_video_meta(
                self.session.total_frames,
                sess_fps,
                self.session._source_timeline,
                preserve_view=True,
            )
        eff_idx = self.session.preview_pts_index()
        self.timeline.set_preview_pts_index(eff_idx)
        cursor = self.session.preview_cursor()
        self._last_osd_ctx_frame = None
        self.timeline.set_current_frame(cursor)
        self.video_canvas.set_frame_counter(cursor, self.session.total_frames)
        self._refresh_canvas_osd_context(cursor)
        self.lbl_time.setText(self.session.time_text())
        self._refresh_status_lines()
        if self.session.selected_pause_id is not None:
            seg = next(
                (s for s in self.session.pause_segments if s["id"] == self.session.selected_pause_id),
                None,
            )
            if seg is not None:
                self._sync_selected_pause_ui(seg["id"], str(seg.get("mode", "auto")))
        if self.session.selected_jitter_id is not None:
            jseg = next(
                (s for s in self.session.jitter_segments if s["id"] == self.session.selected_jitter_id),
                None,
            )
            if jseg is not None:
                eff_j, _, _ = jitter_effective_state(jseg, self.session.clip_segments)
                self._sync_selected_jitter_ui(jseg["id"], eff_j)

    def _on_bitrate_probed(self, kbps: Any) -> None:
        if self._cleaned_up:
            return
        self.settings.update_source_bitrate(kbps)

    _analysis_label = "正在执行自动模板分析…"

    def _is_active_task_status_override(self) -> bool:
        ov = self._status_override
        if not ov:
            return False
        if self.session.is_task_active("analysis") and (
            ov == self._analysis_label or ov.startswith("分析已 ")
        ):
            return True
        if self.session.is_task_active("export") and (
            ov.startswith("正在导出视频中") or ov.startswith("导出已 ")
        ):
            return True
        if self.session.is_task_active("segment_export") and (
            ov.startswith("正在导出视频中") or ov.startswith("分段导出已 ")
        ):
            return True
        return False

    def _clear_transient_status_override(self) -> None:
        if not self._is_active_task_status_override():
            self._status_override = ""

    def _sync_play_button(self) -> None:
        fg = self._palette.get("accent_fg", "#FFFFFF") if self._playing else self._palette.get("fg", "#F2F2F2")
        self.btn_play.setText("暂停" if self._playing else "播放")
        self.btn_play.setIcon(_resolve_hook("vector_icon", vector_icon)("pause" if self._playing else "play", fg, 11))
        self.btn_play.setProperty("active", "true" if self._playing else "false")
        repolish(self.btn_play)

    def _on_play_state(self, playing: bool) -> None:
        if self._cleaned_up:
            return
        self._playing = bool(playing)
        self._invalidate_params_cache()
        self._sync_play_button()
        if self._playing and self._status_override and not self._is_active_task_status_override():
            self._status_override = ""
            self._refresh_info_line()

    def _on_preview_error(self, msg: str) -> None:
        if self._cleaned_up:
            return
        if self.session._preview_stale:
            self.video_canvas.clear_frame()
            self._last_osd_ctx_frame = None
        self._status_override = ""
        self.lbl_info.setText(str(msg or "预览异常"))
        if self.lbl_info.property("role") != "danger":
            self.lbl_info.setProperty("role", "danger")
            repolish(self.lbl_info)

    def _frame_time_str(self, frame_idx: int) -> str:
        sec = self.session.frame_time_seconds(frame_idx)
        if sec is not None:
            return fmt_time(sec)
        fps = self.session._valid_fps() or 30.0
        return fmt_time(max(0.0, max(0, int(frame_idx)) / fps))

    def _on_cursor_changed(self, idx: int) -> None:
        if self._cleaned_up:
            return
        self._sync_preview_pts_index()
        self.timeline.set_current_frame(idx)
        if (self._playing or self.session.is_playing) and self.timeline.zoom_level > 1.0:
            self.timeline.ensure_pointer_visible()
        self.video_canvas.set_frame_counter(idx, self.session.total_frames)
        self._refresh_canvas_osd_context(idx)
        self._last_osd_ctx_frame = idx
        self.lbl_time.setText(self.session.time_text())
        self._refresh_info_line()

    def _on_timeline_changed(self) -> None:
        if self._cleaned_up:
            return
        sess_fps = self.session._valid_fps() or 30.0
        meta_changed = (
            self.timeline.canvas.total_frames != self.session.total_frames
            or self.timeline.canvas.source_timeline is not self.session._source_timeline
            or abs(float(self.timeline.canvas.fps) - sess_fps) > 1e-6
        )
        if meta_changed:
            self.timeline.set_video_meta(
                self.session.total_frames,
                sess_fps,
                self.session._source_timeline,
            )
        self.timeline.set_preview_pts_index(self.session.preview_pts_index())
        self.timeline.canvas.selected_pause_id = self.session.selected_pause_id
        self.timeline.set_segments(
            self.session.pause_segments,
            self.session.speed_segments,
            self.session.clip_segments,
            jitter_segments=self.session.jitter_segments,
            selected_jitter_id=self.session.selected_jitter_id,
        )
        self.settings.update_pause_counts(self.session.pause_segments)
        self.settings.update_jitter_counts(
            self.session.jitter_segments,
            clip_segments=self.session.clip_segments,
        )
        if self.session.selected_jitter_id is not None:
            jseg = next(
                (s for s in self.session.jitter_segments if s["id"] == self.session.selected_jitter_id),
                None,
            )
            if jseg is not None:
                eff_j, _, _ = jitter_effective_state(jseg, self.session.clip_segments)
                self._sync_selected_jitter_ui(jseg["id"], eff_j)
            else:
                self.settings.set_selected_jitter(None, "")
        else:
            self.settings.set_selected_jitter(None, "")
        cursor = self.session.preview_cursor()
        self._last_osd_ctx_frame = None
        self.timeline.set_current_frame(cursor)
        self.video_canvas.set_frame_counter(cursor, self.session.total_frames)
        self._invalidate_params_cache()
        self._sync_jump_box()
        self._refresh_status_lines()
        self._refresh_canvas_osd_context(cursor)
        self.lbl_time.setText(self.session.time_text())

    def _on_undo_changed(self, undo_cnt: int, redo_cnt: int) -> None:
        if self._cleaned_up:
            return
        self.btn_undo.setEnabled(undo_cnt > 0)
        self.btn_undo.setText(f"撤销({undo_cnt})" if undo_cnt > 0 else "撤销")
        self.btn_redo.setEnabled(redo_cnt > 0)
        self.btn_redo.setText(f"重做({redo_cnt})" if redo_cnt > 0 else "重做")

    def _sync_selected_pause_ui(self, seg_id: Any, mode_str: str) -> None:
        ord_idx = self.session.pause_index_of(seg_id)
        seg = next((s for s in self.session.pause_segments if s["id"] == seg_id), None) if seg_id is not None else None
        start_s = self._frame_time_str(int(seg["start"])) if seg is not None else ""
        end_s = self._frame_time_str(int(seg["end"])) if seg is not None else ""
        self.settings.set_selected_pause(
            seg_id, mode_str, ord_idx=ord_idx, start_str=start_s, end_str=end_s
        )

    def _on_pause_selected(self, seg_id: Any, mode_str: str) -> None:
        if self._cleaned_up:
            return
        if seg_id is not None:
            self._last_selected_kind = "pause"
        self._sync_selected_pause_ui(seg_id, mode_str)
        self._sync_jump_box()

    def _on_pause_counts(self, pauses: Any) -> None:
        if self._cleaned_up:
            return
        self.settings.update_pause_counts(pauses if isinstance(pauses, list) else [])
        self._sync_jump_box()

    def _sync_selected_jitter_ui(self, seg_id: Any, mode_str: str) -> None:
        ord_idx = self.session.jitter_index_of(seg_id)
        seg = next((s for s in self.session.jitter_segments if s["id"] == seg_id), None) if seg_id is not None else None
        start_s = self._frame_time_str(int(seg["start"])) if seg is not None else ""
        frames = int(seg.get("frames", 0)) if seg is not None else 0
        review = bool(seg.get("note") or seg.get("review")) if seg is not None else False
        eff_mode = mode_str
        cut_frames: int | None = None
        if seg is not None:
            eff_mode, cut_frames, _ = jitter_effective_state(seg, self.session.clip_segments)
        self.settings.set_selected_jitter(
            seg_id,
            eff_mode,
            ord_idx=ord_idx,
            start_str=start_s,
            frames=frames,
            review=review,
            cut_frames=cut_frames,
        )
        if self.timeline.canvas.selected_jitter_id != seg_id:
            self.timeline.set_selected_jitter(seg_id)

    def _on_jitter_selected(self, seg_id: Any, mode_str: str) -> None:
        if self._cleaned_up:
            return
        if seg_id is not None:
            self._last_selected_kind = "jitter"
        self._sync_selected_jitter_ui(seg_id, mode_str)
        self._sync_jump_box()

    def _on_jitter_counts(self, jitters: Any) -> None:
        if self._cleaned_up:
            return
        self.settings.update_jitter_counts(
            jitters if isinstance(jitters, list) else [],
            clip_segments=self.session.clip_segments,
        )
        self._sync_jump_box()

    def _on_perf_updated(self, _stats: Any) -> None:
        if self._cleaned_up:
            return
        self._refresh_perf_hint_line()

    def _refresh_status_lines(self) -> None:
        params = self.settings.get_params()
        self._cached_params = dict(params)
        canvas = self.timeline.canvas
        cut_02 = params.get("cut_02", False)
        if canvas.cut_02 != cut_02:
            canvas.cut_02 = cut_02
            canvas.redraw()
        summary = self.session.compute_summary(params)
        sum_text = str(summary.get("text") or "未加载视频")
        reason = str(summary.get("non_16x9_fallback_reason") or "").strip()
        if reason and reason not in sum_text:
            sum_text = f"{sum_text} | {reason}"
        self.lbl_summary.setText(sum_text)
        self._refresh_info_line()
        self._refresh_perf_hint_line()

    def _refresh_info_line(self) -> None:
        if self._status_override and self.session._preview_error_msg == "分析已取消":
            self.session._preview_error_msg = None
        if self.session._preview_stale or self.session._preview_error_msg:
            text = self.session._SOURCE_CHANGED if self.session._preview_stale else self.session._preview_error_msg
            role = "danger"
        elif self._status_override:
            text = self._status_override
            role = "info"
        else:
            text = self.session.frame_status_text(self._cached_playback_params())
            role = "info"
        self.lbl_info.setText(text)
        if self.lbl_info.property("role") != role:
            self.lbl_info.setProperty("role", role)
            repolish(self.lbl_info)

    def _refresh_perf_hint_line(self) -> None:
        self.lbl_perf_hint.setText(self.session.perf_text())

    def _set_analyze_button_running(self, running: bool, pct: int = 0) -> None:
        if running:
            self.btn_analyze.setProperty("role", "danger")
            self.btn_analyze.setText(f"取消分析 ({max(0, min(100, int(pct)))}%)")
        else:
            self.btn_analyze.setProperty("role", "")
            self.btn_analyze.setText("自动模板分析")
        repolish(self.btn_analyze)

    def _on_analysis_started(self) -> None:
        if self._cleaned_up:
            return
        self._last_analysis_pct = 0
        self._analysis_label = (
            "正在同步分析模板与回正…"
            if self.settings.mark_jitter_chk.isChecked()
            else "正在执行自动模板分析…"
        )
        self._status_override = self._analysis_label
        self._set_analyze_button_running(True, 0)
        self._refresh_info_line()
        self._start_stall_monitor()

    def _on_analysis_progress(self, pct: int) -> None:
        if self._cleaned_up:
            return
        if self.session.is_task_active("analysis"):
            self._last_analysis_pct = max(0, min(100, int(pct)))
            self._set_analyze_button_running(True, self._last_analysis_pct)
            if self._status_override.startswith("分析已 "):
                self._status_override = self._analysis_label
                self._refresh_info_line()

    def _suppress_task_modal(self) -> bool:
        return bool(
            self._cleaned_up
            or getattr(self, "_closing", False)
            or getattr(self, "_close_prompt_open", False)
        )

    def _on_analysis_finished(self, summary_msg: str, _meta: Any) -> None:
        if self._cleaned_up:
            return
        canvas = self.timeline.canvas
        if (
            canvas.active_handle is not None
            or canvas._pending_candidates
            or canvas._clip_drag_notified
            or canvas._panning
        ):
            canvas.cancel_active_drag()
        self._last_analysis_pct = 0
        self._set_analyze_button_running(False)
        self._status_override = ""
        self._stop_stall_monitor_if_idle()
        self._refresh_status_lines()
        self._refresh_canvas_osd_context()
        if summary_msg and not self._suppress_task_modal():
            QMessageBox.information(self, "分析完成", summary_msg)

    def _on_analysis_failed(self, err_msg: str) -> None:
        if self._cleaned_up:
            return
        self._last_analysis_pct = 0
        self._set_analyze_button_running(False)
        self._status_override = ""
        self._stop_stall_monitor_if_idle()
        self._refresh_info_line()
        if not self._suppress_task_modal():
            QMessageBox.critical(self, "分析失败", err_msg or "分析过程发生异常")

    def _on_analysis_cancelled(self) -> None:
        if self._cleaned_up:
            return
        self._last_analysis_pct = 0
        self._set_analyze_button_running(False)
        self._status_override = ""
        self._stop_stall_monitor_if_idle()
        self._refresh_info_line()

    def _on_export_started(self) -> None:
        if self._cleaned_up:
            return
        self._status_override = ""
        self.settings.set_export_running(True)
        self._refresh_info_line()
        self._start_stall_monitor()

    def _on_export_progress(self, pct: float, status: str) -> None:
        if self._cleaned_up:
            return
        self.settings.set_export_progress(pct, status)
        if self._status_override.startswith("导出已 "):
            self._status_override = ""
            self._refresh_info_line()

    def _on_export_finished(self, status: str, title: str, message: str, ok: bool) -> None:
        if self._cleaned_up:
            return
        self.settings.set_export_running(False)
        self.settings.set_export_progress(100.0 if ok else 0.0, status)
        self._status_override = ""
        self._stop_stall_monitor_if_idle()
        self._refresh_info_line()
        if not self._suppress_task_modal():
            if ok:
                QMessageBox.information(self, title or "导出完成", message)
            else:
                QMessageBox.critical(self, title or "导出失败", message)

    def _on_export_cancelled(self, status: str, title: str, message: str) -> None:
        if self._cleaned_up:
            return
        self.settings.set_export_running(False)
        self.settings.set_export_progress(0.0, status or "已取消")
        self._status_override = ""
        self._stop_stall_monitor_if_idle()
        self._refresh_info_line()
        if not self._suppress_task_modal():
            QMessageBox.information(self, title or "已取消", message)

    def _on_segment_export_started(self) -> None:
        if self._cleaned_up:
            return
        self._status_override = ""
        self.settings.set_segment_export_running(True)
        self._refresh_info_line()
        self._start_stall_monitor()

    def _on_segment_export_progress(self, pct: float, status: str) -> None:
        if self._cleaned_up:
            return
        self.settings.set_segment_export_progress(pct, status)
        if self._status_override.startswith("分段导出已 "):
            self._status_override = ""
            self._refresh_info_line()

    def _on_segment_export_finished(self, status: str, title: str, message: str, severity: str) -> None:
        if self._cleaned_up:
            return
        self.settings.set_segment_export_running(False)
        self.settings.set_segment_export_progress(0.0 if severity == "error" else 100.0, status)
        self._status_override = ""
        self._stop_stall_monitor_if_idle()
        self._refresh_info_line()
        if not self._suppress_task_modal():
            if severity == "error":
                QMessageBox.critical(self, title or "分段导出失败", message)
            elif severity == "warning":
                QMessageBox.warning(self, title or "分段导出完成", message)
            else:
                QMessageBox.information(self, title or "分段导出完成", message)

    def _on_segment_export_cancelled(self, status: str, title: str, message: str) -> None:
        if self._cleaned_up:
            return
        self.settings.set_segment_export_running(False)
        self.settings.set_segment_export_progress(0.0, status or "已取消")
        self._status_override = ""
        self._stop_stall_monitor_if_idle()
        self._refresh_info_line()
        if not self._suppress_task_modal():
            QMessageBox.information(self, title or "已取消", message)

    def _start_stall_monitor(self) -> None:
        if not self._stall_timer.isActive():
            self._stall_timer.start()

    def _stop_stall_monitor_if_idle(self) -> None:
        if not (
            self.session.is_task_active("analysis")
            or self.session.is_task_active("export")
            or self.session.is_task_active("segment_export")
        ):
            self._stall_timer.stop()

    def _on_stall_tick(self) -> None:
        if self._cleaned_up:
            self._stall_timer.stop()
            return
        for task_name, label in (
            ("analysis", "分析"),
            ("export", "导出"),
            ("segment_export", "分段导出"),
        ):
            if not self.session.is_task_active(task_name):
                continue
            if self.session.is_task_cancelling(task_name):
                continue
            stall = self.session.task_stall_seconds(task_name)
            if stall >= 8.0:
                sec = int(stall)
                msg = f"已 {sec} 秒无新进度，可随时取消"
                if task_name == "analysis":
                    self.btn_analyze.setText(f"取消分析 (已停滞 {sec}s)")
                    self._status_override = f"{label}{msg}"
                    self._refresh_info_line()
                elif task_name == "export":
                    self.settings.set_export_progress(-1.0, f"{label}{msg}")
                    self._status_override = f"{label}{msg}"
                    self._refresh_info_line()
                else:
                    self.settings.set_segment_export_progress(-1.0, f"{label}{msg}")
                    self._status_override = f"{label}{msg}"
                    self._refresh_info_line()
                return
            stall_prefix = f"{label}已 "
            if task_name == "analysis":
                if self._status_override.startswith(stall_prefix) or "已停滞" in self.btn_analyze.text():
                    self._set_analyze_button_running(True, self._last_analysis_pct)
                    if self._status_override.startswith(stall_prefix):
                        self._status_override = self._analysis_label
                    self._refresh_info_line()
            elif self._status_override.startswith(stall_prefix):
                self._status_override = ""
                self._refresh_info_line()
        self._stop_stall_monitor_if_idle()
