# qt_ui/settings_panel/prefs.py —— 偏好防抖持久化、读写、恢复默认与分析/导出参数汇总

from __future__ import annotations

import copy
import math
import os
from typing import Any

from PySide6.QtWidgets import QMessageBox

import gpu_caps
import pipeline
import ui_prefs

from .helpers import (
    _clamp_flt,
    _clamp_int,
    _default_cpu_threads,
    _default_export_workers,
    _resolve_hook,
)


class _PrefsParamsMixin:
    """偏好防抖持久化、读写、恢复默认与分析/导出参数汇总。"""

    def _bind_pref_signals(self) -> None:
        spin_map = (
            ("batch_size", self.batch_size_spin),
            ("proc_w", self.proc_w_spin),
            ("proc_h", self.proc_h_spin),
            ("threads", self.threads_spin),
            ("speedup_02x_factor", self.speedup_02x_factor_spin),
            ("key_repeat_speed", self.key_repeat_speed_spin),
            ("thr_1x", self.thr_1x_spin),
            ("thr_2x", self.thr_2x_spin),
            ("thr_02x", self.thr_02x_spin),
            ("thr_pause", self.thr_pause_spin),
            ("thr_battle_triangle", self.thr_battle_triangle_spin),
            ("thr_battle_bars", self.thr_battle_bars_spin),
            ("still_time_thresh", self.still_time_thresh_spin),
            ("motion_thresh", self.motion_thresh_spin),
            ("boundary_thresh", self.boundary_thresh_spin),
            ("bitrate_mbps", self.bitrate_spin),
            ("quality", self.quality_spin),
            ("export_workers", self.export_workers_spin),
        )
        for key, sp in spin_map:
            sp.valueChanged.connect(lambda _v, k=key: self._on_pref_changed(k))

        chk_map = (
            ("speedup_1x", self.speedup_1x_chk),
            ("speedup_02x", self.speedup_02x_chk),
            ("mark_jitter", self.mark_jitter_chk),
            ("skip_identical", self.skip_identical_chk),
            ("export_use_gpu", self.export_use_gpu_chk),
            ("keyframe_copy", self.keyframe_copy_chk),
            ("export_audio", self.export_audio_chk),
            ("split_by_speed", self.split_by_speed_chk),
            ("merge_pause_ops", self.merge_pause_ops_chk),
        )
        for key, chk in chk_map:
            chk.toggled.connect(lambda _v, k=key: self._on_pref_changed(k))

        self.ffmpeg_path_edit.textChanged.connect(lambda _t: self._on_pref_changed("ffmpeg_path"))
        self.output_edit.textChanged.connect(lambda _t: self.params_changed.emit())
        self.zoom_anchor_combo.currentIndexChanged.connect(
            lambda _i: self._on_pref_changed("timeline_zoom_anchor")
        )
        self.decode_backend_combo.currentIndexChanged.connect(
            lambda _i: self._on_pref_changed("decode_backend")
        )
        self.match_backend_combo.currentIndexChanged.connect(
            lambda _i: self._on_pref_changed("match_backend")
        )
        self.bitrate_mode_combo.currentIndexChanged.connect(
            lambda _i: self._on_pref_changed("bitrate_mode")
        )
        self.gpu_encoder_combo.currentIndexChanged.connect(
            lambda _i: self._on_pref_changed("gpu_encoder")
        )
        self.export_preset_combo.currentIndexChanged.connect(
            lambda _i: self._on_pref_changed("export_preset")
        )

    def _on_pref_changed(self, key: str) -> None:
        if self._loading_prefs or self._closing:
            return
        if key == "decode_backend":
            self._saved_hw_prefs["decode_backend"] = self._decode_backend_key()
        elif key == "match_backend":
            self._saved_hw_prefs["match_backend"] = self._match_backend_key()
        elif key == "gpu_encoder":
            self._saved_hw_prefs["gpu_encoder"] = (
                (self.gpu_encoder_combo.currentText() or "自动").strip() or "自动"
            )
            self._refresh_gpu_hint()
        elif key == "export_preset":
            self._saved_hw_prefs["export_preset"] = (
                self.export_preset_combo.currentText() or ""
            ).strip()
        elif key == "export_workers":
            self._saved_hw_prefs["export_workers"] = _clamp_int(
                self.export_workers_spin.value(), _resolve_hook("_default_export_workers", _default_export_workers, "qt_ui.settings_panel.helpers")(), 1, 8
            )
            self._refresh_gpu_hint()
        elif key == "export_use_gpu":
            self._saved_hw_prefs["export_use_gpu"] = self.export_use_gpu_chk.isChecked()
            self._refresh_gpu_hint()
        elif key == "threads":
            self._saved_threads = _clamp_int(
                self.threads_spin.value(), _resolve_hook("_default_cpu_threads", _default_cpu_threads, "qt_ui.settings_panel.helpers")(), 1, 64
            )
        self.params_changed.emit()
        if key in ("speedup_1x", "speedup_02x", "speedup_02x_factor", "cut_02x"):
            self.speed_params_changed.emit()
        elif key == "timeline_zoom_anchor":
            self.zoom_anchor_changed.emit(self.zoom_anchor_key())
        self._schedule_persist()

    def _schedule_persist(self) -> None:
        if self._closing or self._loading_prefs:
            return
        self._save_timer.start()

    def persist_prefs(self) -> None:
        if self._save_timer.isActive():
            self._save_timer.stop()
        ui_prefs.update_ui_prefs(**self.collect_prefs())

    def collect_prefs(self) -> dict[str, Any]:
        dec_key = self._decode_backend_key()
        match_key = self._match_backend_key()

        enc_val = (self.gpu_encoder_combo.currentText() or "").strip()
        cur_evals = tuple(
            self.gpu_encoder_combo.itemText(i) for i in range(self.gpu_encoder_combo.count())
        )
        if self.profile is None and self._saved_hw_prefs.get("gpu_encoder"):
            saved_enc = str(self._saved_hw_prefs["gpu_encoder"]).strip()
            if saved_enc and (not enc_val or (enc_val == "自动" and saved_enc not in cur_evals)):
                enc_val = saved_enc
        if not enc_val:
            enc_val = str(self._saved_hw_prefs.get("gpu_encoder") or "自动")

        preset_val = (self.export_preset_combo.currentText() or "").strip()
        cur_pvals = tuple(
            self.export_preset_combo.itemText(i) for i in range(self.export_preset_combo.count())
        )
        if self.profile is None and self._saved_hw_prefs.get("export_preset"):
            saved_preset = str(self._saved_hw_prefs["export_preset"]).strip()
            if saved_preset and (not preset_val or saved_preset not in cur_pvals):
                preset_val = saved_preset

        workers_val = (
            None
            if self._saved_hw_prefs.get("export_workers") is None
            else _clamp_int(self.export_workers_spin.value(), 1, 1, 8)
        )
        use_gpu_val = (
            None
            if self._saved_hw_prefs.get("export_use_gpu") is None
            else self.export_use_gpu_chk.isChecked()
        )
        threads_val = (
            None
            if self._saved_threads is None
            else _clamp_int(self.threads_spin.value(), 4, 1, 64)
        )
        return {
            "batch_size": _clamp_int(self.batch_size_spin.value(), 128, 1, 512),
            "proc_w": _clamp_int(self.proc_w_spin.value(), 400, 100, 1920),
            "proc_h": _clamp_int(self.proc_h_spin.value(), 225, 100, 1080),
            "threads": threads_val,
            "speedup_1x": self.speedup_1x_chk.isChecked(),
            "speedup_02x": self.speedup_02x_chk.isChecked(),
            "cut_02x": bool(self._cut_02x),
            "mark_jitter": self.mark_jitter_chk.isChecked(),
            "speedup_02x_factor": _clamp_int(self.speedup_02x_factor_spin.value(), 10, 2, 20),
            "ffmpeg_path": (self.ffmpeg_path_edit.text() or "auto").strip() or "auto",
            "key_repeat_speed": _clamp_int(self.key_repeat_speed_spin.value(), 30, 1, 120),
            "timeline_zoom_anchor": self.zoom_anchor_key(),
            "keybindings": copy.deepcopy(self._bindings),
            "visible_shortcuts": list(self._visible_ids),
            "shortcuts_expanded": bool(self._sc_open),
            "pause_cycle_modes": list(self._pause_cycle_modes),
            "wheel_directions": dict(self._wheel_directions),
            "decode_backend": dec_key,
            "match_backend": match_key,
            "skip_identical": self.skip_identical_chk.isChecked(),
            "thr_1x": _clamp_flt(self.thr_1x_spin.value(), 0.70, 0.1, 1.0),
            "thr_2x": _clamp_flt(self.thr_2x_spin.value(), 0.70, 0.1, 1.0),
            "thr_02x": _clamp_flt(self.thr_02x_spin.value(), 0.70, 0.1, 1.0),
            "thr_pause": _clamp_flt(self.thr_pause_spin.value(), 0.70, 0.1, 1.0),
            "thr_battle_triangle": _clamp_flt(self.thr_battle_triangle_spin.value(), 0.70, 0.1, 1.0),
            "thr_battle_bars": _clamp_flt(self.thr_battle_bars_spin.value(), 0.55, 0.1, 1.0),
            "still_time_thresh": _clamp_flt(self.still_time_thresh_spin.value(), 0.10, 0.01, 2.0),
            "motion_thresh": _clamp_flt(self.motion_thresh_spin.value(), 2.0, 0.1, 50.0),
            "boundary_thresh": _clamp_flt(self.boundary_thresh_spin.value(), 4.0, 0.0, 50.0),
            "bitrate_mode": self._bitrate_mode_key(),
            "bitrate_mbps": _clamp_flt(self.bitrate_spin.value(), 12.0, 0.1, 500.0),
            "quality": _clamp_int(self.quality_spin.value(), 6, 0, 10),
            "gpu_encoder": enc_val,
            "export_preset": preset_val,
            "export_workers": workers_val,
            "export_use_gpu": use_gpu_val,
            "keyframe_copy": self.keyframe_copy_chk.isChecked(),
            "export_audio": self.export_audio_chk.isChecked(),
            "split_by_speed": self.split_by_speed_chk.isChecked(),
            "merge_pause_ops": self.merge_pause_ops_chk.isChecked(),
        }

    def apply_prefs(self, prefs: dict[str, Any]) -> None:
        if not isinstance(prefs, dict):
            return
        prev_loading = self._loading_prefs
        self._loading_prefs = True
        try:
            self._apply_basic_prefs(prefs)
            self._apply_perf_and_match_prefs(prefs)
            self._apply_export_prefs(prefs)
            self._sync_speedup_02x_state()
            self._refresh_presets()
            self._sync_bitrate_mode_ui()
            self._refresh_ffmpeg_resolved()
        finally:
            self._loading_prefs = prev_loading
        self.params_changed.emit()

    def _apply_basic_prefs(self, prefs: dict[str, Any]) -> None:
        if "batch_size" in prefs:
            self.batch_size_spin.setValue(_clamp_int(prefs["batch_size"], 128, 1, 512))
        if "proc_w" in prefs:
            self.proc_w_spin.setValue(_clamp_int(prefs["proc_w"], 400, 100, 1920))
        if "proc_h" in prefs:
            self.proc_h_spin.setValue(_clamp_int(prefs["proc_h"], 225, 100, 1080))
        if "threads" in prefs:
            if prefs["threads"] is None:
                self._saved_threads = None
                self.threads_spin.setValue(_resolve_hook("_default_cpu_threads", _default_cpu_threads, "qt_ui.settings_panel.helpers")())
            else:
                tv = _clamp_int(prefs["threads"], 4, 1, 64)
                self._saved_threads = tv
                self.threads_spin.setValue(tv)

        if "speedup_1x" in prefs:
            self.speedup_1x_chk.setChecked(bool(prefs["speedup_1x"]))
        if "cut_02x" in prefs:
            self._cut_02x = prefs["cut_02x"] is True
        if "speedup_02x" in prefs:
            self.speedup_02x_chk.setChecked(bool(prefs["speedup_02x"]) and not self._cut_02x)
        elif self._cut_02x:
            self.speedup_02x_chk.setChecked(False)
        if "mark_jitter" in prefs:
            self.mark_jitter_chk.setChecked(prefs["mark_jitter"] is True)
        if "speedup_02x_factor" in prefs:
            self.speedup_02x_factor_spin.setValue(_clamp_int(prefs["speedup_02x_factor"], 10, 2, 20))
        if "ffmpeg_path" in prefs:
            self.ffmpeg_path_edit.setText(str(prefs["ffmpeg_path"] or "auto").strip() or "auto")
        if "key_repeat_speed" in prefs:
            self.key_repeat_speed_spin.setValue(_clamp_int(prefs["key_repeat_speed"], 30, 1, 120))
        if "timeline_zoom_anchor" in prefs:
            za_raw = str(prefs["timeline_zoom_anchor"] or "mouse").strip().lower()
            za_idx = self.zoom_anchor_combo.findData(za_raw)
            self.zoom_anchor_combo.setCurrentIndex(za_idx if za_idx >= 0 else 0)
        if "shortcuts_expanded" in prefs:
            exp = prefs["shortcuts_expanded"]
            self._set_sc_open(exp if isinstance(exp, bool) else True, persist=False)
        if any(
            k in prefs for k in ("keybindings", "visible_shortcuts", "pause_cycle_modes", "wheel_directions")
        ):
            self.set_shortcuts_state(
                prefs["keybindings"] if "keybindings" in prefs else self._bindings,
                prefs["visible_shortcuts"] if "visible_shortcuts" in prefs else self._visible_ids,
                prefs["pause_cycle_modes"] if "pause_cycle_modes" in prefs else self._pause_cycle_modes,
                wheel_directions=(
                    prefs["wheel_directions"]
                    if "wheel_directions" in prefs
                    else self._wheel_directions
                ),
                emit=False,
            )

    def _apply_perf_and_match_prefs(self, prefs: dict[str, Any]) -> None:
        if "decode_backend" in prefs:
            saved_dec = str(prefs["decode_backend"] or "auto")
            self._saved_hw_prefs["decode_backend"] = saved_dec
            idx = self.decode_backend_combo.findData(saved_dec)
            self.decode_backend_combo.setCurrentIndex(idx if idx >= 0 else 0)
        if "match_backend" in prefs:
            saved_match = str(prefs["match_backend"] or "auto")
            self._saved_hw_prefs["match_backend"] = saved_match
            idx = self.match_backend_combo.findData(saved_match)
            self.match_backend_combo.setCurrentIndex(idx if idx >= 0 else 0)
        if "skip_identical" in prefs:
            self.skip_identical_chk.setChecked(bool(prefs["skip_identical"]))

        if "thr_1x" in prefs:
            self.thr_1x_spin.setValue(_clamp_flt(prefs["thr_1x"], 0.70, 0.1, 1.0))
        if "thr_2x" in prefs:
            self.thr_2x_spin.setValue(_clamp_flt(prefs["thr_2x"], 0.70, 0.1, 1.0))
        if "thr_02x" in prefs:
            self.thr_02x_spin.setValue(_clamp_flt(prefs["thr_02x"], 0.70, 0.1, 1.0))
        if "thr_pause" in prefs:
            self.thr_pause_spin.setValue(_clamp_flt(prefs["thr_pause"], 0.70, 0.1, 1.0))
        if "thr_battle_triangle" in prefs:
            self.thr_battle_triangle_spin.setValue(
                _clamp_flt(prefs["thr_battle_triangle"], 0.70, 0.1, 1.0)
            )
        if "thr_battle_bars" in prefs:
            self.thr_battle_bars_spin.setValue(_clamp_flt(prefs["thr_battle_bars"], 0.55, 0.1, 1.0))
        if "still_time_thresh" in prefs:
            self.still_time_thresh_spin.setValue(
                _clamp_flt(prefs["still_time_thresh"], 0.10, 0.01, 2.0)
            )
        if "motion_thresh" in prefs:
            self.motion_thresh_spin.setValue(_clamp_flt(prefs["motion_thresh"], 2.0, 0.1, 50.0))
        if "boundary_thresh" in prefs:
            self.boundary_thresh_spin.setValue(_clamp_flt(prefs["boundary_thresh"], 4.0, 0.0, 50.0))

    def _apply_export_prefs(self, prefs: dict[str, Any]) -> None:
        if "bitrate_mode" in prefs:
            mode_code = str(prefs["bitrate_mode"] or "quality")
            idx = self.bitrate_mode_combo.findData(mode_code)
            self.bitrate_mode_combo.setCurrentIndex(idx if idx >= 0 else 0)
        if "bitrate_mbps" in prefs:
            self.bitrate_spin.setValue(_clamp_flt(prefs["bitrate_mbps"], 12.0, 0.1, 500.0))
        if "quality" in prefs:
            self.quality_spin.setValue(_clamp_int(prefs["quality"], 6, 0, 10))

        if "gpu_encoder" in prefs:
            saved_enc = str(prefs["gpu_encoder"] or "自动").strip() or "自动"
            self._saved_hw_prefs["gpu_encoder"] = saved_enc
            idx = self.gpu_encoder_combo.findText(saved_enc)
            if idx >= 0:
                self.gpu_encoder_combo.setCurrentIndex(idx)
            elif self.profile is not None and self.gpu_encoder_combo.count() > 0:
                self.gpu_encoder_combo.setCurrentIndex(0)

        if "export_preset" in prefs:
            saved_preset = str(prefs["export_preset"] or "").strip()
            self._saved_hw_prefs["export_preset"] = saved_preset
            idx = self.export_preset_combo.findText(saved_preset)
            if idx >= 0:
                self.export_preset_combo.setCurrentIndex(idx)

        if "export_workers" in prefs:
            if prefs["export_workers"] is None:
                self._saved_hw_prefs["export_workers"] = None
                self.export_workers_spin.setValue(_resolve_hook("_default_export_workers", _default_export_workers, "qt_ui.settings_panel.helpers")())
            else:
                wv = _clamp_int(prefs["export_workers"], 1, 1, 8)
                self._saved_hw_prefs["export_workers"] = wv
                self.export_workers_spin.setValue(wv)

        if "export_use_gpu" in prefs:
            if prefs["export_use_gpu"] is None:
                self._saved_hw_prefs["export_use_gpu"] = None
                self.export_use_gpu_chk.setChecked(False)
            else:
                ug = bool(prefs["export_use_gpu"])
                self._saved_hw_prefs["export_use_gpu"] = ug
                self.export_use_gpu_chk.setChecked(ug)

        if "keyframe_copy" in prefs:
            self.keyframe_copy_chk.setChecked(bool(prefs["keyframe_copy"]))
        if "export_audio" in prefs:
            self.export_audio_chk.setChecked(bool(prefs["export_audio"]))
        if "split_by_speed" in prefs:
            self.split_by_speed_chk.setChecked(bool(prefs["split_by_speed"]))
        if "merge_pause_ops" in prefs:
            self.merge_pause_ops_chk.setChecked(bool(prefs["merge_pause_ops"]))

    def _profile_matches_ffmpeg(self, ff_path: str | None) -> bool:
        if self.profile is None:
            return True
        prof_ff = str(getattr(self.profile, "ffmpeg_path", "") or "").strip()
        try:
            cur_resolved = gpu_caps.resolve_ffmpeg_path(ff_path)
        except (FileNotFoundError, OSError):
            return not prof_ff
        cur_str = str(cur_resolved or "").strip()
        if not prof_ff:
            return not cur_str
        if not cur_str:
            return False
        return os.path.normcase(os.path.abspath(prof_ff)) == os.path.normcase(
            os.path.abspath(cur_str)
        )

    def _reset_hw_combos_unprobed(self) -> None:
        self._decode_choices = dict(self._DEFAULT_DECODE_CHOICES)
        self.decode_backend_combo.blockSignals(True)
        self.decode_backend_combo.clear()
        for lbl, key in self._decode_choices.items():
            self.decode_backend_combo.addItem(lbl, key)
        self.decode_backend_combo.setCurrentIndex(0)
        self.decode_backend_combo.blockSignals(False)

        self._match_choices = dict(self._DEFAULT_MATCH_CHOICES)
        self.match_backend_combo.blockSignals(True)
        self.match_backend_combo.clear()
        for lbl, key in self._match_choices.items():
            self.match_backend_combo.addItem(lbl, key)
        self.match_backend_combo.setCurrentIndex(0)
        self.match_backend_combo.blockSignals(False)

        self.gpu_encoder_combo.blockSignals(True)
        self.gpu_encoder_combo.clear()
        self.gpu_encoder_combo.addItem("自动")
        self.gpu_encoder_combo.setCurrentIndex(0)
        self.gpu_encoder_combo.blockSignals(False)
        self._refresh_presets()
        self.params_changed.emit()

    def _on_reset_prefs(self) -> None:
        reply = QMessageBox.question(
            self,
            "恢复全部默认",
            "确定将全部处理参数、匹配阈值、快捷键与外观布局恢复为默认值吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if self._closing or reply != QMessageBox.StandardButton.Yes:
            return
        if self._save_timer.isActive():
            self._save_timer.stop()
        if self._ff_caps_timer.isActive():
            self._ff_caps_timer.stop()
        if self._detect_timer.isActive():
            self._detect_timer.stop()
        self._probe_gen += 1
        self._ff_info_gen += 1
        old_ff = self._ffmpeg_path()
        fresh = ui_prefs.reset_ui_prefs()
        self._saved_threads = None
        self._saved_hw_prefs = {
            "decode_backend": "auto",
            "match_backend": "auto",
            "gpu_encoder": "自动",
            "export_preset": "",
            "export_workers": None,
            "export_use_gpu": None,
        }
        self.apply_prefs(fresh)
        new_ff = self._ffmpeg_path()
        ff_changed = new_ff != old_ff
        profile_stale = self.profile is not None and not self._profile_matches_ffmpeg(new_ff)
        if ff_changed or profile_stale:
            self.profile = None
            self.probe_btn.setEnabled(True)
            self.probe_btn.setText("重新探测硬件")
            self.profile_lbl.setText("尚未探测…")
            self._reset_hw_combos_unprobed()
            self.ffmpeg_path_changed.emit(new_ff or "auto")
            if self._auto_probe and not self._closing:
                self._detect_timer.start()
                self._refresh_ffmpeg_caps_async()
        elif self.profile is not None:
            self._apply_profile(self.profile, None)
        else:
            self.probe_btn.setEnabled(True)
            self.probe_btn.setText("重新探测硬件")
            self.profile_lbl.setText("尚未探测…")
            if self._auto_probe and not self._closing:
                self._detect_timer.start()
                self._refresh_ffmpeg_caps_async()
        self.reset_prefs_requested.emit()
        self.params_changed.emit()
        if callable(self.reset_prefs_callback):
            self.reset_prefs_callback()

    def zoom_anchor_key(self) -> str:
        data = self.zoom_anchor_combo.currentData()
        if isinstance(data, str) and data in ui_prefs.VALID_ZOOM_ANCHORS:
            return data
        return "mouse"

    def _decode_backend_key(self) -> str:
        data = self.decode_backend_combo.currentData()
        if isinstance(data, str) and data:
            return data
        label = (self.decode_backend_combo.currentText() or "").strip()
        if label in self._decode_choices:
            return self._decode_choices[label]
        if "A_PT" in label or "软件" in label:
            return pipeline.DECODE_BACKEND_FFMPEG_SW
        if "自动" in label:
            return pipeline.DECODE_BACKEND_AUTO
        return pipeline.DECODE_BACKEND_OPENCV

    def _match_backend_key(self) -> str:
        data = self.match_backend_combo.currentData()
        if isinstance(data, str) and data:
            return data
        label = (self.match_backend_combo.currentText() or "").strip()
        return self._match_choices.get(label, "auto")

    def get_speed_params(self) -> dict[str, Any]:
        return {
            "cut_02": bool(self._cut_02x),
            "speedup_1x": self.speedup_1x_chk.isChecked(),
            "speedup_02": self.speedup_02x_chk.isChecked() and not self._cut_02x,
            "speedup_02_factor": _clamp_int(self.speedup_02x_factor_spin.value(), 10, 2, 20),
        }

    def validate_params(self) -> list[str]:
        specs: list[tuple[str, Any, type, float, float]] = [
            ("批处理大小", self.batch_size_spin, int, 1, 512),
            ("处理宽度", self.proc_w_spin, int, 100, 1920),
            ("处理高度", self.proc_h_spin, int, 100, 1080),
            ("线程数", self.threads_spin, int, 1, 64),
        ]
        if self.speedup_02x_chk.isChecked():
            specs.append(("0.2× 加速倍率", self.speedup_02x_factor_spin, int, 2, 20))
        specs.extend([
            ("方向键连续步进速度", self.key_repeat_speed_spin, int, 1, 120),
            ("暂停阈值 (USE 字母)", self.thr_pause_spin, float, 0.1, 1.0),
            ("1× 阈值", self.thr_1x_spin, float, 0.1, 1.0),
            ("2× 阈值", self.thr_2x_spin, float, 0.1, 1.0),
            ("0.2× 阈值", self.thr_02x_spin, float, 0.1, 1.0),
            ("▶ 图标阈值", self.thr_battle_triangle_spin, float, 0.1, 1.0),
            ("Ⅱ 图标阈值", self.thr_battle_bars_spin, float, 0.1, 1.0),
            ("静止无动作缓冲时长", self.still_time_thresh_spin, float, 0.01, 2.0),
            ("动作检测灵敏度", self.motion_thresh_spin, float, 0.1, 50.0),
            ("无操作阈值", self.boundary_thresh_spin, float, 0.0, 50.0),
        ])
        mode = self._bitrate_mode_key()
        if mode == "quality":
            specs.append(("视频质量", self.quality_spin, int, 0, 10))
        elif mode == "custom":
            specs.append(("目标码率(Mbps)", self.bitrate_spin, float, 0.1, 500.0))
        specs.append(("导出并发数", self.export_workers_spin, int, 1, 8))

        errors: list[str] = []
        for label, spin, kind, mn, mx in specs:
            s = spin.cleanText().strip()
            if not s:
                errors.append(f"{label} 不能为空")
                continue
            loc = spin.locale()
            val: int | float = 0
            if kind is int:
                val, ok = loc.toInt(s)
            else:
                val, ok = loc.toDouble(s)
            if not ok:
                errors.append(f"{label} 必须是{'整数' if kind is int else '数字'}（当前: {s}）")
                continue
            if not math.isfinite(val) or val < mn or val > mx:
                errors.append(f"{label} 超出有效范围 [{mn}, {mx}]（当前: {s}）")
        return errors

    def get_params(self) -> dict[str, Any]:
        enc_raw = (self.gpu_encoder_combo.currentText() or "").strip()
        return {
            "batch": _clamp_int(self.batch_size_spin.value(), 128, 1, 512),
            "proc_res": (
                _clamp_int(self.proc_w_spin.value(), 400, 100, 1920),
                _clamp_int(self.proc_h_spin.value(), 225, 100, 1080),
            ),
            "threads": _clamp_int(self.threads_spin.value(), _resolve_hook("_default_cpu_threads", _default_cpu_threads, "qt_ui.settings_panel.helpers")(), 1, 64),
            **self.get_speed_params(),
            "mark_jitter": self.mark_jitter_chk.isChecked(),
            "key_repeat_speed": _clamp_int(self.key_repeat_speed_spin.value(), 30, 1, 120),
            "timeline_zoom_anchor": self.zoom_anchor_key(),
            "decode_backend": self._decode_backend_key(),
            "match_backend": self._match_backend_key(),
            "skip_identical": self.skip_identical_chk.isChecked(),
            "ffmpeg_path": self._ffmpeg_path(),
            "thresholds": {
                "pause": _clamp_flt(self.thr_pause_spin.value(), 0.70, 0.1, 1.0),
                "speed_1x": _clamp_flt(self.thr_1x_spin.value(), 0.70, 0.1, 1.0),
                "speed_2x": _clamp_flt(self.thr_2x_spin.value(), 0.70, 0.1, 1.0),
                "speed_0_2x": _clamp_flt(self.thr_02x_spin.value(), 0.70, 0.1, 1.0),
                "battle_triangle": _clamp_flt(self.thr_battle_triangle_spin.value(), 0.70, 0.1, 1.0),
                "battle_bars": _clamp_flt(self.thr_battle_bars_spin.value(), 0.55, 0.1, 1.0),
            },
            "compare": {
                "still_time_thresh": _clamp_flt(self.still_time_thresh_spin.value(), 0.10, 0.01, 2.0),
                "motion_thresh": _clamp_flt(self.motion_thresh_spin.value(), 2.0, 0.1, 50.0),
                "boundary_thresh": _clamp_flt(self.boundary_thresh_spin.value(), 4.0, 0.0, 50.0),
            },
            "output": self.output_path(),
            "bitrate_mode": self._bitrate_mode_key(),
            "bitrate_mbps": _clamp_flt(self.bitrate_spin.value(), 12.0, 0.1, 500.0),
            "quality": _clamp_int(self.quality_spin.value(), 6, 0, 10),
            "export_use_gpu": self.export_use_gpu_chk.isChecked(),
            "gpu_encoder": "" if enc_raw == "自动" else enc_raw,
            "export_preset": (self.export_preset_combo.currentText() or "").strip(),
            "export_workers": _clamp_int(
                self.export_workers_spin.value(), _resolve_hook("_default_export_workers", _default_export_workers, "qt_ui.settings_panel.helpers")(), 1, 8
            ),
            "keyframe_copy": self.keyframe_copy_chk.isChecked(),
            "export_audio": self.export_audio_chk.isChecked(),
            "split_by_speed": self.split_by_speed_chk.isChecked(),
            "merge_pause_ops": self.merge_pause_ops_chk.isChecked(),
        }
