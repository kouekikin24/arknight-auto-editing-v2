# qt_ui/settings_panel/tab_perf.py —— 性能/GPU 页（Tab 1）、后台硬件探测与事件日志弹窗

from __future__ import annotations

import threading
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

import app_core
import gpu_caps
import pipeline
from qt_ui.theme import ToggleSwitch, apply_dwm_dark_titlebar, style_combo_popup

from .helpers import (
    _compact_combo,
    _default_cpu_threads,
    _mk_card,
    _mk_form_row,
    _mk_hline,
    _mk_label,
    _mk_sec_header,
    _mk_spin_82,
    _mk_toggle_row,
    _resolve_hook,
)


class _PerfTabMixin:
    """性能/GPU 页（Tab 1）、后台硬件探测与事件日志弹窗。"""

    def _build_perf(self, tab: QWidget) -> None:
        self.perf_scroll, content, lay = self._wrap_tab_scroll(tab, spacing=4, margins=(2, 2, 4, 4))

        lay.addWidget(_mk_sec_header("硬件能力（实测，不是查表）", content, first=True))
        cap_card, cap_lay = _mk_card(content, (10, 6, 10, 6))
        self.profile_lbl = _mk_label("尚未探测…", role="info", wrap=True, monospace=True)
        cap_lay.addWidget(self.profile_lbl)
        self.probe_btn = QPushButton("重新探测硬件")
        self.probe_btn.setProperty("role", "subtle")
        self.probe_btn.clicked.connect(lambda: self._detect_gpu_encoder(force=True))
        cap_lay.addWidget(self.probe_btn, alignment=Qt.AlignmentFlag.AlignLeft)
        lay.addWidget(cap_card)

        lay.addWidget(_mk_sec_header("FFmpeg", content))
        ff_card, ff_lay = _mk_card(content, (10, 7, 10, 7))
        ff_lay.setSpacing(5)
        ff_row = QHBoxLayout()
        ff_row.setSpacing(6)
        ff_row.addWidget(_mk_label("路径", muted=True))
        self.ffmpeg_path_edit = QLineEdit("auto")
        self.ffmpeg_path_edit.setMinimumWidth(60)
        self.ffmpeg_path_edit.textChanged.connect(self._on_ffmpeg_text_changed)
        ff_row.addWidget(self.ffmpeg_path_edit, 1)
        self.browse_ffmpeg_btn = QPushButton("浏览…")
        self.browse_ffmpeg_btn.setProperty("role", "subtle")
        self.browse_ffmpeg_btn.clicked.connect(self._browse_ffmpeg)
        ff_row.addWidget(self.browse_ffmpeg_btn)
        ff_lay.addLayout(ff_row)
        ff_lay.addWidget(_mk_hline())

        self.ffmpeg_resolved_lbl = _mk_label("", wrap=True, monospace=True)
        ff_lay.addWidget(self.ffmpeg_resolved_lbl)
        self.ffmpeg_caps_lbl = _mk_label("版本：待探测… | 硬解 - | 硬编 - | 软编 -", muted=True, wrap=True)
        ff_lay.addWidget(self.ffmpeg_caps_lbl)
        self.ffmpeg_hint_lbl = _mk_label(
            "规则：auto 优先程序目录内置版，其次系统 PATH；手动更换请选带硬件编解码的版本。",
            dim=True,
            wrap=True,
        )
        ff_lay.addWidget(self.ffmpeg_hint_lbl)
        self._refresh_ffmpeg_resolved()
        lay.addWidget(ff_card)

        lay.addWidget(_mk_sec_header("解码与匹配后端", content))
        dec_card, dec_lay = _mk_card(content, (6, 6, 6, 6))
        dec_lay.setSpacing(3)

        self.decode_backend_combo = _resolve_hook("style_combo_popup", style_combo_popup)(_compact_combo(QComboBox(), 6))
        self._decode_choices = dict(self._DEFAULT_DECODE_CHOICES)
        for lbl, key in self._decode_choices.items():
            self.decode_backend_combo.addItem(lbl, key)
        dec_lay.addWidget(_mk_form_row("分析解码", self.decode_backend_combo))
        dec_lay.addWidget(_mk_hline())

        self.match_backend_combo = _resolve_hook("style_combo_popup", style_combo_popup)(_compact_combo(QComboBox(), 6))
        self._match_choices = dict(self._DEFAULT_MATCH_CHOICES)
        for lbl, key in self._match_choices.items():
            self.match_backend_combo.addItem(lbl, key)
        dec_lay.addWidget(_mk_form_row("模板匹配", self.match_backend_combo))
        dec_lay.addWidget(_mk_hline())

        self.skip_identical_chk = ToggleSwitch("静止帧跳过（完全相同帧复用上一帧，等价）")
        self.skip_identical_chk.setChecked(True)
        dec_lay.addWidget(_mk_toggle_row("静止帧跳过（完全相同帧复用上一帧，等价）", self.skip_identical_chk))

        self.batch_size_spin = _mk_spin_82(QSpinBox())
        self.batch_size_spin.setRange(1, 512)
        self.batch_size_spin.setValue(128)
        self.proc_w_spin = _mk_spin_82(QSpinBox())
        self.proc_w_spin.setRange(100, 1920)
        self.proc_w_spin.setValue(400)
        self.proc_h_spin = _mk_spin_82(QSpinBox())
        self.proc_h_spin.setRange(100, 1080)
        self.proc_h_spin.setValue(225)
        self.threads_spin = _mk_spin_82(QSpinBox())
        self.threads_spin.setRange(1, 64)
        self.threads_spin.setValue(
            _resolve_hook("_default_cpu_threads", _default_cpu_threads, "qt_ui.settings_panel.helpers")()
        )
        for txt, sp in (
            ("批处理大小", self.batch_size_spin),
            ("处理宽度", self.proc_w_spin),
            ("处理高度", self.proc_h_spin),
            ("线程数", self.threads_spin),
        ):
            dec_lay.addWidget(_mk_hline())
            dec_lay.addWidget(_mk_form_row(txt, sp))
        lay.addWidget(dec_card)

        evt_hdr = QHBoxLayout()
        evt_hdr.setContentsMargins(0, 0, 0, 0)
        evt_hdr.setSpacing(6)
        evt_hdr.addWidget(_mk_sec_header("运行事件（降级/回退原因）", content), 1)
        self.view_log_btn = QPushButton("完整日志")
        self.view_log_btn.setProperty("role", "ghost")
        self.view_log_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.view_log_btn.clicked.connect(self._show_log)
        evt_hdr.addWidget(self.view_log_btn)
        lay.addLayout(evt_hdr)

        evt_card, evt_lay = _mk_card(content, (8, 6, 8, 6))
        self.event_text = QPlainTextEdit()
        self.event_text.setReadOnly(True)
        self.event_text.setMaximumBlockCount(200)
        evt_font = QFont("Cascadia Mono", 9)
        evt_font.setFamilies(["Cascadia Mono", "Consolas", "Microsoft YaHei UI", "monospace"])
        self.event_text.setFont(evt_font)
        self.event_text.setMinimumHeight(76)
        self.event_text.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        evt_lay.addWidget(self.event_text, 1)
        lay.addWidget(evt_card, 1)
        self._refresh_events()

    def _on_status_event(self, event: dict[str, Any]) -> None:
        self._safe_emit(self._status_event_sig, event)

    def _append_event(self, event: dict[str, Any]) -> None:
        if self._closing:
            return
        self.event_text.appendPlainText(app_core.format_event(event))
        sb = self.event_text.verticalScrollBar()
        if sb is not None:
            sb.setValue(sb.maximum())

    def _refresh_events(self) -> None:
        if self._closing:
            return
        self.event_text.clear()
        lines = [app_core.format_event(e) for e in app_core.last_events(40)]
        if lines:
            self.event_text.setPlainText("\n".join(lines))
            sb = self.event_text.verticalScrollBar()
            if sb is not None:
                sb.setValue(sb.maximum())

    def _show_log(self) -> None:
        dlg = QDialog(self)
        dlg.setWindowTitle("运行日志")
        dlg.resize(720, 420)
        _resolve_hook("apply_dwm_dark_titlebar", apply_dwm_dark_titlebar)(dlg, dark=(self._palette.get("mode") == "dark"))
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)
        txt = QPlainTextEdit()
        txt.setReadOnly(True)
        log_font = QFont("Cascadia Mono", 9)
        log_font.setFamilies(["Cascadia Mono", "Consolas", "Microsoft YaHei UI", "monospace"])
        txt.setFont(log_font)
        txt.setPlainText(app_core.history_text(300))
        lay.addWidget(txt, 1)
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(dlg.accept)
        lay.addWidget(close_btn, alignment=Qt.AlignmentFlag.AlignRight)
        dlg.exec()

    def _detect_gpu_encoder(self, force: bool = False) -> None:
        if self._closing:
            return
        self._probe_gen += 1
        gen = self._probe_gen
        self.probe_btn.setEnabled(False)
        self.probe_btn.setText("探测中…")
        self.profile_lbl.setText("正在实测硬件能力（导出编码器）…")
        ffmpeg_path = self._ffmpeg_path()

        def worker() -> None:
            try:
                prof = gpu_caps.detect(ffmpeg_path, force=force)
                if not self._closing:
                    self._safe_emit(self._probe_done_sig, gen, prof, None)
            except Exception as exc:
                if not self._closing:
                    self._safe_emit(self._probe_done_sig, gen, None, exc)

        threading.Thread(target=worker, daemon=True, name="gpu-probe").start()

    def _on_probe_finished(self, gen: int, profile: Any, err: Any) -> None:
        if self._closing or gen != self._probe_gen:
            return
        self._apply_profile(profile, err, gen=gen)

    def _apply_profile(self, profile: Any, err: Any, gen: int | None = None) -> None:
        if self._closing:
            return
        if gen is not None and gen != self._probe_gen:
            return
        self.probe_btn.setEnabled(True)
        self.probe_btn.setText("重新探测硬件")
        if err is not None or profile is None:
            if self.profile is not None and not self._profile_matches_ffmpeg(self._ffmpeg_path()):
                self.profile = None
                self._reset_hw_combos_unprobed()
            self.profile_lbl.setText(f"探测失败：{err}")
            return
        self.profile = profile
        self.profile_lbl.setText("\n".join(gpu_caps.describe(profile)))
        self._refresh_ffmpeg_resolved()
        self._refresh_ffmpeg_caps_from_cache()

        prev_loading = self._loading_prefs
        self._loading_prefs = True
        try:
            self._apply_profile_decode_and_match(profile)
            self._apply_profile_export(profile)
        finally:
            self._loading_prefs = prev_loading
        self.params_changed.emit()

    def _apply_profile_decode_and_match(self, _profile: Any) -> None:
        choices = dict(self._DEFAULT_DECODE_CHOICES)
        self._decode_choices = choices
        self.decode_backend_combo.blockSignals(True)
        self.decode_backend_combo.clear()
        for lbl, key in choices.items():
            self.decode_backend_combo.addItem(lbl, key)
        saved_dec = self._saved_hw_prefs.get("decode_backend")
        idx = self.decode_backend_combo.findData(saved_dec)
        if saved_dec and idx >= 0:
            self.decode_backend_combo.setCurrentIndex(idx)
        else:
            if saved_dec and saved_dec != pipeline.DECODE_BACKEND_AUTO:
                app_core.warn(f"已保存的解码后端 '{saved_dec}' 当前不可用，回退默认项", "settings")
            self._saved_hw_prefs["decode_backend"] = pipeline.DECODE_BACKEND_AUTO
            self.decode_backend_combo.setCurrentIndex(0)
        self.decode_backend_combo.blockSignals(False)

        match_choices = dict(self._DEFAULT_MATCH_CHOICES)
        self._match_choices = match_choices
        self.match_backend_combo.blockSignals(True)
        self.match_backend_combo.clear()
        for lbl, key in match_choices.items():
            self.match_backend_combo.addItem(lbl, key)
        saved_match = self._saved_hw_prefs.get("match_backend")
        m_idx = self.match_backend_combo.findData(saved_match)
        if saved_match and m_idx >= 0:
            self.match_backend_combo.setCurrentIndex(m_idx)
        else:
            if saved_match and saved_match != "auto":
                app_core.warn(f"已保存的匹配后端 '{saved_match}' 当前不可用，回退默认项", "settings")
            self._saved_hw_prefs["match_backend"] = "auto"
            self.match_backend_combo.setCurrentIndex(0)
        self.match_backend_combo.blockSignals(False)

    def _apply_profile_export(self, profile: Any) -> None:
        working = list(profile.encoders_working)
        listed = [e for e in profile.encoders_listed if e not in working]
        values = ["自动"] + working + listed + ["libx264"]
        if gpu_caps.has_encoder("libx265", profile.ffmpeg_path or self._ffmpeg_path()):
            values.append("libx265")

        self.gpu_encoder_combo.blockSignals(True)
        self.gpu_encoder_combo.clear()
        self.gpu_encoder_combo.addItems(values)
        saved_enc = str(self._saved_hw_prefs.get("gpu_encoder") or "自动").strip() or "自动"
        e_idx = self.gpu_encoder_combo.findText(saved_enc)
        if e_idx >= 0:
            self.gpu_encoder_combo.setCurrentIndex(e_idx)
        else:
            if saved_enc != "自动":
                app_core.warn(f"已保存的编码器 '{saved_enc}' 当前不可用，回退自动", "settings")
            self.gpu_encoder_combo.setCurrentIndex(0)
        self.gpu_encoder_combo.blockSignals(False)

        saved_workers = self._saved_hw_prefs.get("export_workers")
        if saved_workers is None:
            self.export_workers_spin.setValue(max(1, min(8, int(profile.export_workers or 1))))
        else:
            self.export_workers_spin.setValue(max(1, min(8, int(saved_workers))))

        saved_use_gpu = self._saved_hw_prefs.get("export_use_gpu")
        if saved_use_gpu is None:
            self.export_use_gpu_chk.setChecked(bool(working))
        else:
            self.export_use_gpu_chk.setChecked(bool(saved_use_gpu))

        self._refresh_presets()
        self._refresh_gpu_hint()

    def _effective_encoder_label(self) -> str:
        raw = (self.gpu_encoder_combo.currentText() or "自动").strip()
        use_gpu = self.export_use_gpu_chk.isChecked()
        if not use_gpu:
            return raw if raw in ("libx264", "libx265") else "libx264"
        if raw in ("", "自动"):
            return (self.profile.encoder if self.profile else "") or "libx264"
        return raw

    def _refresh_presets(self) -> None:
        enc = self._effective_encoder_label()
        opts = gpu_caps.preset_options(enc)
        cur_text = self.export_preset_combo.currentText().strip()
        self.export_preset_combo.blockSignals(True)
        self.export_preset_combo.clear()
        self.export_preset_combo.addItems(opts)
        saved_preset = str(self._saved_hw_prefs.get("export_preset") or "").strip()
        if opts:
            if self._loading_prefs and saved_preset and saved_preset in opts:
                self.export_preset_combo.setCurrentText(saved_preset)
            elif cur_text in opts:
                self.export_preset_combo.setCurrentText(cur_text)
            else:
                default_p = gpu_caps.default_preset(enc) or opts[0]
                if default_p in opts:
                    self.export_preset_combo.setCurrentText(default_p)
        self.export_preset_combo.blockSignals(False)
        self._refresh_gpu_hint()

    def _refresh_gpu_hint(self) -> None:
        if self._closing or not hasattr(self, "gpu_hint_lbl"):
            return
        eff = self._effective_encoder_label()
        workers = self.export_workers_spin.value()
        use_gpu = self.export_use_gpu_chk.isChecked()
        if self.profile is None:
            self.gpu_hint_lbl.setText(
                f"当前预设生效编码器: {eff} | 导出并发 {workers}（硬件未探测，按 CPU/2 预设）"
            )
            return
        working = list(self.profile.encoders_working)
        listed = [e for e in self.profile.encoders_listed if e not in working]
        vendor_reasons = {
            "nvidia": "NVIDIA NVENC 会话上限建议 3",
            "intel": "Intel QSV 并发上限建议 2",
            "amd": "AMD AMF 并发上限建议 1",
        }
        w_reason = vendor_reasons.get(
            self.profile.vendor, f"CPU 并发建议 {self.profile.export_workers}（核数/2）"
        )
        if not use_gpu:
            w_reason = f"未启用 GPU 加速，分段导出并发按 CPU/2（当前设置 {workers}）"
        if working:
            head = "实测可用: " + ", ".join(working)
            if listed:
                head += "；未通过: " + ", ".join(listed)
        elif listed:
            head = "列出编码器均未通过实测 → 自动回退 libx264"
        else:
            head = "FFmpeg 未提供硬件编码器 → 使用 libx264"
        self.gpu_hint_lbl.setText(f"{head}\n实际生效编码器: {eff} | {w_reason}")
