# qt_ui/main_window/actions.py —— 载入/播控/时间轴/OSD 弹窗与分析导出动作混入

from __future__ import annotations

import os
from typing import Any

from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

import ui_prefs
from qt_ui.theme import place_popup_near

from .helpers import _main_helpers, _resolve_hook
from .osd_popup import OsdStylePopup


class _ActionsMixin:
    def _confirm_session_action(self, _kind: str, title: str, message: str) -> bool:
        if self._closing or self._cleaned_up:
            return False
        reply = QMessageBox.question(
            self,
            title,
            message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if self._closing or self._cleaned_up:
            return False
        return reply == QMessageBox.StandardButton.Yes

    def load_with_input(self, path: str) -> bool:
        helpers = _resolve_hook("_main_helpers", _main_helpers, "qt_ui.main_window.helpers")()
        norm = helpers._normalize_path_input(path)
        if not norm:
            return False
        prev = self.input_edit.text()
        self.input_edit.setText(norm)
        self.session.set_canvas_wh(*self.video_canvas.canvas_wh())
        if not self.session.load_video(norm):
            self.input_edit.setText(prev)
            return False
        vdir = os.path.dirname(os.path.abspath(norm))
        if vdir and os.path.isdir(vdir):
            ui_prefs.update_ui_prefs(last_video_dir=vdir)
        focus_w = QApplication.focusWidget()
        if self.input_edit.hasFocus() or (focus_w is not None and self.input_edit.isAncestorOf(focus_w)):
            self.video_canvas.setFocus()
        return True

    def _on_entry_return(self) -> None:
        norm = _resolve_hook("_main_helpers", _main_helpers, "qt_ui.main_window.helpers")()._normalize_path_input(self.input_edit.text())
        if norm:
            self.load_with_input(norm)

    def open_video(self) -> None:
        raw_last_dir = ui_prefs.load_ui_prefs().get("last_video_dir")
        last_dir = raw_last_dir if isinstance(raw_last_dir, str) else ""
        start_dir = last_dir if (last_dir and os.path.isdir(last_dir)) else ""
        path, _ = QFileDialog.getOpenFileName(
            self,
            "打开视频",
            start_dir,
            "视频文件 (*.mp4 *.avi *.mov *.mkv *.flv *.wmv *.webm *.ts *.m4v);;所有文件 (*.*)",
        )
        if self._closing or self._cleaned_up:
            return
        if path:
            self.load_with_input(path)

    def toggle_play(self) -> bool:
        return self.session.toggle_play()

    def _step_single(self, delta: int, seek: bool = True) -> int:
        had_override = bool(self._status_override)
        had_err = bool(self.session._preview_error_msg)
        self._clear_transient_status_override()
        prev_idx = self.session.preview_cursor()
        idx = self.session.step_frame(delta, seek=seek)
        refreshed = False
        if self.session._source_timeline is not None or idx == prev_idx:
            self.timeline.set_current_frame(idx)
            if self.session._source_timeline is not None:
                self.video_canvas.set_frame_counter(idx, self.session.total_frames)
                self._refresh_canvas_osd_context(idx)
                self.lbl_time.setText(self.session.time_text())
            elif idx == prev_idx:
                self._refresh_canvas_osd_context(idx)
            if had_override or had_err or self.session._source_timeline is not None:
                self._refresh_info_line()
                refreshed = True
        if not refreshed and had_override and not self._status_override:
            self._refresh_info_line()
        self.timeline.ensure_pointer_visible()
        return idx

    def jump_prev_pause(self) -> None:
        had_override = bool(self._status_override)
        self._clear_transient_status_override()
        self.session.jump_prev_pause()
        self.timeline.ensure_pointer_visible()
        if had_override and not self._status_override:
            self._refresh_info_line()

    def jump_next_pause(self) -> None:
        had_override = bool(self._status_override)
        self._clear_transient_status_override()
        self.session.jump_next_pause()
        self.timeline.ensure_pointer_visible()
        if had_override and not self._status_override:
            self._refresh_info_line()

    def _cancel_timeline_drag_if_active(self) -> None:
        canvas = self.timeline.canvas
        in_drag = bool(
            canvas.active_handle is not None
            or canvas._pending_candidates
            or canvas._clip_drag_notified
            or canvas._panning
            or self.session._drag_start_snapshot is not None
        )
        if not in_drag:
            return
        canvas.cancel_active_drag()
        self.session.cancel_clip_drag()

    def undo(self) -> bool:
        self._cancel_timeline_drag_if_active()
        had_override = bool(self._status_override)
        self._clear_transient_status_override()
        ok = self.session.undo()
        if had_override and not ok and not self._status_override:
            self._refresh_info_line()
        return ok

    def redo(self) -> bool:
        self._cancel_timeline_drag_if_active()
        had_override = bool(self._status_override)
        self._clear_transient_status_override()
        ok = self.session.redo()
        if had_override and not ok and not self._status_override:
            self._refresh_info_line()
        return ok

    def _on_timeline_seek(self, frame_idx: int) -> None:
        self._clear_transient_status_override()
        self.session.seek(frame_idx)
        self.lbl_time.setText(self.session.time_text())
        self._refresh_info_line()

    def _clear_pause_selection(self) -> None:
        self._clear_transient_status_override()
        self.session.select_pause(None)
        self._refresh_info_line()

    def _on_timeline_drag_ended(self) -> None:
        self._clear_transient_status_override()
        self.session.commit_clip_drag()
        self._refresh_status_lines()

    def _on_preview_speed_changed(self, speed_str: str) -> None:
        self.session.set_preview_speed(speed_str or "1x")
        if not self._loading_ui:
            ui_prefs.update_ui_prefs(preview_speed=speed_str or "1x")
        self._refresh_info_line()

    def _on_speed_params_changed(self) -> None:
        if self._cleaned_up:
            return
        self._invalidate_params_cache()
        self.session.refresh_playback_params()
        self._refresh_status_lines()
        self._refresh_canvas_osd_context()

    def _on_ffmpeg_path_changed(self, _ffmpeg_path: str = "") -> None:
        if self._cleaned_up or not self.session.video_path:
            return
        self.session._start_bitrate_probe(self.session.video_path)

    def _on_skip_trimmed_toggled(self, checked: bool) -> None:
        self.session.set_skip_trimmed(bool(checked))
        if not self._loading_ui:
            ui_prefs.update_ui_prefs(skip_trimmed=bool(checked))
        self._refresh_info_line()

    def _on_show_frame_toggled(self, checked: bool) -> None:
        self._sync_osd_to_canvas()
        if not self._loading_ui:
            ui_prefs.update_ui_prefs(show_frame_overlay=bool(checked))

    def _refresh_canvas_osd_context(self, frame_idx: int | None = None) -> None:
        if self._cleaned_up or not hasattr(self, "video_canvas"):
            return
        idx = self.session.preview_cursor() if frame_idx is None else int(frame_idx)
        t_sec = self.session.frame_time_seconds(idx)
        params = self._cached_playback_params() if self.session.states_array is not None else None
        seg_state = self.session.frame_osd_state(idx, params)
        self.video_canvas.set_osd_context(frame_time_sec=t_sec, seg_state=seg_state)

    def _sync_osd_to_canvas(self) -> None:
        self.video_canvas.set_osd_config(
            enabled=self.chk_show_frame.isChecked(),
            position=self._osd_position,
            x_pct=self._osd_x_pct,
            y_pct=self._osd_y_pct,
            font_size=self._osd_font_size,
            color=self._osd_color,
            backdrop=self._osd_backdrop,
            stroke_color=self._osd_stroke_color,
            opacity=self._osd_opacity,
            text_format=self._osd_format,
            font_weight=self._osd_font_weight,
            lock_width=self._osd_lock_width,
        )
        self._refresh_canvas_osd_context()

    def open_osd_style_popup(self) -> OsdStylePopup:
        if self._osd_popup is not None and self._osd_popup.isVisible():
            self._osd_popup.hide()
            return self._osd_popup
        if self._osd_popup is None:
            self._osd_popup = OsdStylePopup(self)
            self._osd_popup.style_changed.connect(self._on_osd_style_changed)
            self._osd_popup.reset_requested.connect(self._on_osd_style_reset)
        self._osd_popup.set_anchor(self.btn_osd_style)
        self._osd_popup.set_state(
            position=self._osd_position,
            x_pct=self._osd_x_pct,
            y_pct=self._osd_y_pct,
            font_size=self._osd_font_size,
            color=self._osd_color,
            backdrop=self._osd_backdrop,
            stroke_color=self._osd_stroke_color,
            opacity=self._osd_opacity,
            text_format=self._osd_format,
            font_weight=self._osd_font_weight,
            lock_width=self._osd_lock_width,
        )
        self._osd_popup.apply_palette(self._palette)
        self._osd_popup._fit_card_size()
        _resolve_hook("place_popup_near", place_popup_near)(
            self._osd_popup,
            self.btn_osd_style,
            prefer="above",
            align="left",
            gap=4,
        )
        self._osd_popup.show()
        return self._osd_popup

    def _on_osd_style_changed(self, cfg: dict[str, Any]) -> None:
        if self._closing or self._cleaned_up:
            return
        self._osd_position = str(cfg.get("osd_position") or "top_left")
        self._osd_x_pct = float(cfg.get("osd_x_pct", 7.0))
        self._osd_y_pct = float(cfg.get("osd_y_pct", 3.0))
        self._osd_font_size = int(cfg.get("osd_font_size", 0))
        self._osd_color = str(cfg.get("osd_color") or "#00E5FF")
        self._osd_backdrop = str(cfg.get("osd_backdrop") or "shadow")
        self._osd_stroke_color = str(cfg.get("osd_stroke_color") or "#000000")
        op = cfg.get("osd_opacity", 100)
        self._osd_opacity = max(20, min(100, op)) if isinstance(op, int) and not isinstance(op, bool) else 100
        self._osd_format = str(cfg.get("osd_format") or "cur_total")
        self._osd_font_weight = str(cfg.get("osd_font_weight") or "bold")
        lw = cfg.get("osd_lock_width", True)
        self._osd_lock_width = lw if isinstance(lw, bool) else True
        self._sync_osd_to_canvas()
        if not self._loading_ui:
            ui_prefs.update_ui_prefs(
                osd_position=self._osd_position,
                osd_x_pct=self._osd_x_pct,
                osd_y_pct=self._osd_y_pct,
                osd_font_size=self._osd_font_size,
                osd_color=self._osd_color,
                osd_backdrop=self._osd_backdrop,
                osd_stroke_color=self._osd_stroke_color,
                osd_opacity=self._osd_opacity,
                osd_format=self._osd_format,
                osd_font_weight=self._osd_font_weight,
                osd_lock_width=self._osd_lock_width,
            )

    def _on_osd_style_reset(self, *, persist: bool = True) -> None:
        self._osd_position = "top_left"
        self._osd_x_pct = 7.0
        self._osd_y_pct = 3.0
        self._osd_font_size = 0
        self._osd_color = "#00E5FF"
        self._osd_backdrop = "shadow"
        self._osd_stroke_color = "#000000"
        self._osd_opacity = 100
        self._osd_format = "cur_total"
        self._osd_font_weight = "bold"
        self._osd_lock_width = True
        self._sync_osd_to_canvas()
        if self._osd_popup is not None:
            self._osd_popup.set_state(
                position=self._osd_position,
                x_pct=self._osd_x_pct,
                y_pct=self._osd_y_pct,
                font_size=self._osd_font_size,
                color=self._osd_color,
                backdrop=self._osd_backdrop,
                stroke_color=self._osd_stroke_color,
                opacity=self._osd_opacity,
                text_format=self._osd_format,
                font_weight=self._osd_font_weight,
                lock_width=self._osd_lock_width,
            )
        if persist and not self._loading_ui:
            ui_prefs.update_ui_prefs(
                osd_position=self._osd_position,
                osd_x_pct=self._osd_x_pct,
                osd_y_pct=self._osd_y_pct,
                osd_font_size=self._osd_font_size,
                osd_color=self._osd_color,
                osd_backdrop=self._osd_backdrop,
                osd_stroke_color=self._osd_stroke_color,
                osd_opacity=self._osd_opacity,
                osd_format=self._osd_format,
                osd_font_weight=self._osd_font_weight,
                osd_lock_width=self._osd_lock_width,
            )

    def _validate_before_action(self) -> dict[str, Any] | None:
        errors = self.settings.validate_params()
        if errors:
            QMessageBox.critical(self, "参数无效", "请修正以下参数后再执行：\n\n" + "\n".join(errors))
            return None
        return self.settings.get_params()

    def start_or_cancel_analysis(self) -> None:
        if self.session.is_task_active("analysis"):
            self.cancel_analysis()
            return
        if not self.session.video_path:
            QMessageBox.critical(self, "错误", "请先加载视频")
            return
        params = self._validate_before_action()
        if params is None:
            return
        if not self.session.start_analysis(params):
            if self.session.is_task_active("export") or self.session.is_task_active("segment_export"):
                self._status_override = "正在导出视频中，请先等待或取消后再开始分析"
            elif self.session.has_active_tasks():
                self._status_override = "当前有其他任务正在运行，请先等待或取消后再开始分析"
            self._refresh_info_line()

    def cancel_analysis(self) -> None:
        self.session.cancel_analysis()

    def export_video(self) -> None:
        params = self._validate_before_action()
        if params is None:
            return
        self.session.export_video(params, confirm_cb=self._confirm_session_action)

    def export_segments(self) -> None:
        params = self._validate_before_action()
        if params is None:
            return
        self.session.export_segments(params, confirm_cb=self._confirm_session_action)

    def _on_single_pause(self, seg_id: int, mode: str) -> None:
        had_override = bool(self._status_override)
        self._clear_transient_status_override()
        if had_override and not self._status_override:
            self._refresh_info_line()
        if not self._validate_before_action():
            return
        self.session.set_single_pause_mode(seg_id, mode, self.settings.get_params())

    def _ask_manual_pause_policy(self, manual_cnt: int, mode: str) -> bool | None:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("保留手动修改？")
        mode_name = {"keep": "全保留", "auto": "按设置裁剪", "all": "全删"}.get(mode, mode)
        box.setText(f"检测到 {manual_cnt} 处手动修改过的暂停段。\n执行「{mode_name}」时如何处理这些手动修改？")
        btn_preserve = box.addButton("保留手动修改", QMessageBox.ButtonRole.AcceptRole)
        btn_overwrite = box.addButton("覆盖全部", QMessageBox.ButtonRole.DestructiveRole)
        btn_cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(btn_preserve)
        box.exec()
        clicked = box.clickedButton()
        if clicked is btn_preserve:
            return True
        if clicked is btn_overwrite:
            return False
        if clicked is btn_cancel:
            return None
        return None

    def _on_apply_pause(self, mode: str) -> None:
        if not self._validate_before_action():
            return
        params = self.settings.get_params()
        manual_cnt = self.session.count_manual_edits(include_clips=False)
        preserve_manual = True
        if manual_cnt > 0 and self.session.pause_segments:
            choice = self._ask_manual_pause_policy(manual_cnt, mode)
            if self._closing or self._cleaned_up or choice is None:
                return
            preserve_manual = choice
        res = self.session.apply_pause_mode(mode, params, preserve_manual=preserve_manual)
        if res.get("total", 0) > 0 and not self._is_active_task_status_override():
            self._status_override = (
                f"批量暂停处理：更新 {res['updated']} 段，"
                f"保留手动修改 {res['skipped_manual']} 段（共 {res['total']} 段）"
            )
            self._refresh_info_line()
