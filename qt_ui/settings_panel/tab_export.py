# qt_ui/settings_panel/tab_export.py —— 导出页（Tab 4：输出路径、码率模式与双导出进度控制）

from __future__ import annotations

import os
import subprocess
import sys

from PySide6.QtWidgets import (
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QHBoxLayout,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

import app_core
from qt_ui.theme import ToggleSwitch, repolish, style_combo_popup

from .helpers import (
    _BITRATE_MODE_ITEMS,
    _compact_combo,
    _default_export_workers,
    _mk_card,
    _mk_form_row,
    _mk_hline,
    _mk_label,
    _mk_sec_header,
    _mk_spin_82,
    _mk_toggle_row,
    _resolve_hook,
)


class _ExportTabMixin:
    """导出页（Tab 4：输出路径、码率模式与双导出进度控制）。"""

    def _build_export(self, tab: QWidget) -> None:
        self.export_scroll, content, lay = self._wrap_tab_scroll(tab, spacing=4, margins=(2, 2, 4, 4))

        lay.addWidget(_mk_sec_header("整段剪辑导出", content, first=True))
        c1, c1_lay = _mk_card(content, (6, 6, 6, 6))
        c1_lay.setSpacing(3)

        out_row = QHBoxLayout()
        out_row.setContentsMargins(4, 1, 4, 1)
        out_row.setSpacing(6)
        out_row.addWidget(_mk_label("输出路径"))
        self.output_edit = QLineEdit()
        self.output_edit.setMinimumWidth(60)
        self.output_edit.setPlaceholderText("默认：原视频同目录 _clipped.mp4")
        out_row.addWidget(self.output_edit, 1)
        self.browse_output_btn = QPushButton("浏览")
        self.browse_output_btn.setProperty("role", "subtle")
        self.browse_output_btn.clicked.connect(self._browse_output)
        out_row.addWidget(self.browse_output_btn)
        c1_lay.addLayout(out_row)
        c1_lay.addWidget(_mk_hline())

        self.bitrate_mode_combo = _resolve_hook("style_combo_popup", style_combo_popup)(_compact_combo(QComboBox(), 6))
        for label, code in _BITRATE_MODE_ITEMS:
            self.bitrate_mode_combo.addItem(label, code)
        self.bitrate_mode_combo.currentIndexChanged.connect(self._sync_bitrate_mode_ui)
        c1_lay.addWidget(_mk_form_row("码率模式", self.bitrate_mode_combo))
        c1_lay.addWidget(_mk_hline())

        self.quality_spin = _mk_spin_82(QSpinBox())
        self.quality_spin.setRange(0, 10)
        self.quality_spin.setValue(6)
        self.quality_label = _mk_label("视频质量（0–10）")
        c1_lay.addWidget(_mk_form_row(self.quality_label, self.quality_spin))
        c1_lay.addWidget(_mk_hline())

        self.bitrate_label = _mk_label("目标码率（Mbps）")
        self.bitrate_row_widget = QWidget()
        br_lay = QHBoxLayout(self.bitrate_row_widget)
        br_lay.setContentsMargins(0, 0, 0, 0)
        br_lay.setSpacing(4)
        self.source_bitrate_hint_lbl = _mk_label("", muted=True, monospace=True)
        br_lay.addWidget(self.source_bitrate_hint_lbl)
        self.bitrate_spin = _mk_spin_82(QDoubleSpinBox())
        self.bitrate_spin.setRange(0.1, 500.0)
        self.bitrate_spin.setSingleStep(0.5)
        self.bitrate_spin.setDecimals(1)
        self.bitrate_spin.setValue(12.0)
        br_lay.addWidget(self.bitrate_spin)
        c1_lay.addWidget(_mk_form_row(self.bitrate_label, self.bitrate_row_widget))
        c1_lay.addWidget(_mk_hline())

        self.gpu_encoder_combo = _resolve_hook("style_combo_popup", style_combo_popup)(_compact_combo(QComboBox(), 6))
        self.gpu_encoder_combo.addItem("自动")
        self.gpu_encoder_combo.currentIndexChanged.connect(self._refresh_presets)
        c1_lay.addWidget(_mk_form_row("编码器", self.gpu_encoder_combo))
        c1_lay.addWidget(_mk_hline())

        self.export_preset_combo = _resolve_hook("style_combo_popup", style_combo_popup)(_compact_combo(QComboBox(), 6))
        c1_lay.addWidget(_mk_form_row("编码速度预设", self.export_preset_combo))
        c1_lay.addWidget(_mk_hline())

        self.export_workers_spin = _mk_spin_82(QSpinBox())
        self.export_workers_spin.setRange(1, 8)
        self.export_workers_spin.setValue(_resolve_hook("_default_export_workers", _default_export_workers, "qt_ui.settings_panel.helpers")())
        c1_lay.addWidget(_mk_form_row("导出并发数", self.export_workers_spin))

        self.gpu_hint_lbl = _mk_label("正在实际测试编码器…", dim=True, wrap=True)
        self.gpu_hint_lbl.setContentsMargins(4, 1, 4, 1)
        c1_lay.addWidget(self.gpu_hint_lbl)
        c1_lay.addWidget(_mk_hline())

        self.export_use_gpu_chk = ToggleSwitch("启用 GPU 导出加速 (FFmpeg)")
        self.export_use_gpu_chk.toggled.connect(self._refresh_presets)
        c1_lay.addWidget(_mk_toggle_row("启用 GPU 导出加速 (FFmpeg)", self.export_use_gpu_chk))
        c1_lay.addWidget(_mk_hline())
        self.keyframe_copy_chk = ToggleSwitch("极速无损模式（关键帧对齐时自动启用）")
        self.keyframe_copy_chk.setChecked(True)
        c1_lay.addWidget(_mk_toggle_row("极速无损模式（关键帧对齐时自动启用）", self.keyframe_copy_chk))
        c1_lay.addWidget(_mk_hline())
        self.export_audio_chk = ToggleSwitch("导出时保留音频")
        self.export_audio_chk.setChecked(True)
        c1_lay.addWidget(_mk_toggle_row("导出时保留音频", self.export_audio_chk))

        exp_btn_row = QHBoxLayout()
        exp_btn_row.setContentsMargins(4, 2, 4, 1)
        exp_btn_row.setSpacing(5)
        self.export_btn = QPushButton("导出整段剪辑视频")
        self.export_btn.setProperty("role", "primary")
        self.export_btn.clicked.connect(self._on_export)
        exp_btn_row.addWidget(self.export_btn, 1)
        self.cancel_export_btn = QPushButton("取消")
        self.cancel_export_btn.setProperty("role", "subtle")
        self.cancel_export_btn.setEnabled(False)
        self.cancel_export_btn.clicked.connect(self._on_cancel_export)
        exp_btn_row.addWidget(self.cancel_export_btn)
        self.open_folder_btn = QPushButton("打开目录")
        self.open_folder_btn.setProperty("role", "subtle")
        self.open_folder_btn.clicked.connect(self._open_output_folder)
        exp_btn_row.addWidget(self.open_folder_btn)
        c1_lay.addLayout(exp_btn_row)

        p1_col = QVBoxLayout()
        p1_col.setContentsMargins(4, 2, 4, 2)
        p1_col.setSpacing(3)
        self.export_progress_bar = QProgressBar()
        self.export_progress_bar.setRange(0, 100)
        self.export_progress_bar.setValue(0)
        self.export_progress_bar.setTextVisible(False)
        p1_col.addWidget(self.export_progress_bar)
        self.export_status_lbl = _mk_label("就绪", muted=True, wrap=True)
        self.export_status_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.export_status_lbl.setMinimumWidth(0)
        p1_col.addWidget(self.export_status_lbl)
        c1_lay.addLayout(p1_col)
        lay.addWidget(c1)

        lay.addWidget(_mk_sec_header("碎片化分段独立导出（多线程极速秒切）", content))
        c2, c2_lay = _mk_card(content, (6, 6, 6, 6))
        c2_lay.setSpacing(3)
        self.seg_hint_lbl = _mk_label("不合并，保存至「原片名_segments/」", muted=True, wrap=True)
        self.seg_hint_lbl.setContentsMargins(4, 1, 4, 1)
        c2_lay.addWidget(self.seg_hint_lbl)
        c2_lay.addWidget(_mk_hline())
        self.split_by_speed_chk = ToggleSwitch("按变速类型进一步区分碎片")
        c2_lay.addWidget(_mk_toggle_row("按变速类型进一步区分碎片", self.split_by_speed_chk))
        c2_lay.addWidget(_mk_hline())
        self.merge_pause_ops_chk = ToggleSwitch("合并同一暂停区内的所有零碎操作（推荐）")
        self.merge_pause_ops_chk.setChecked(True)
        c2_lay.addWidget(_mk_toggle_row("合并同一暂停区内的所有零碎操作（推荐）", self.merge_pause_ops_chk))

        seg_btn_row = QHBoxLayout()
        seg_btn_row.setContentsMargins(4, 2, 4, 1)
        seg_btn_row.setSpacing(5)
        self.segment_export_btn = QPushButton("一键导出所有分段碎片")
        self.segment_export_btn.clicked.connect(self._on_segment_export)
        seg_btn_row.addWidget(self.segment_export_btn, 1)
        self.cancel_segment_btn = QPushButton("取消")
        self.cancel_segment_btn.setProperty("role", "subtle")
        self.cancel_segment_btn.setEnabled(False)
        self.cancel_segment_btn.clicked.connect(self._on_cancel_segment_export)
        seg_btn_row.addWidget(self.cancel_segment_btn)
        c2_lay.addLayout(seg_btn_row)

        p2_col = QVBoxLayout()
        p2_col.setContentsMargins(4, 2, 4, 2)
        p2_col.setSpacing(3)
        self.seg_progress_bar = QProgressBar()
        self.seg_progress_bar.setRange(0, 100)
        self.seg_progress_bar.setValue(0)
        self.seg_progress_bar.setTextVisible(False)
        p2_col.addWidget(self.seg_progress_bar)
        self.seg_status_lbl = _mk_label("就绪", muted=True, wrap=True)
        self.seg_status_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.seg_status_lbl.setMinimumWidth(0)
        p2_col.addWidget(self.seg_status_lbl)
        c2_lay.addLayout(p2_col)
        lay.addWidget(c2)
        lay.addStretch(1)

        self._refresh_presets()
        self._sync_bitrate_mode_ui()

    def set_output_path(self, path: str) -> None:
        self.output_edit.setText(str(path or ""))

    def output_path(self) -> str:
        return self.output_edit.text().strip()

    def _browse_output(self) -> None:
        p, _ = QFileDialog.getSaveFileName(
            self,
            "选择输出路径",
            self.output_path(),
            "MP4 (*.mp4);;AVI (*.avi);;所有文件 (*.*)",
        )
        if self._closing:
            return
        if p:
            self.output_edit.setText(p)

    def _open_output_folder(self) -> None:
        out = self.output_path()
        try:
            if out and os.path.isfile(out):
                abs_out = os.path.normpath(os.path.abspath(out))
                if sys.platform == "win32":
                    if '"' not in abs_out:
                        subprocess.Popen(f'explorer /select,"{abs_out}"')
                    else:
                        parent = os.path.dirname(abs_out)
                        if parent and os.path.isdir(parent):
                            os.startfile(parent)
                else:
                    parent = os.path.dirname(abs_out)
                    if parent and os.path.isdir(parent):
                        QMessageBox.information(self, "所在文件夹", parent)
                return
            target_dir = ""
            if out:
                abs_out = os.path.abspath(out)
                if os.path.isdir(abs_out):
                    target_dir = abs_out
                else:
                    parent = os.path.dirname(abs_out)
                    if parent and os.path.isdir(parent):
                        target_dir = parent
            if target_dir:
                if sys.platform == "win32":
                    os.startfile(target_dir)
                else:
                    QMessageBox.information(self, "所在文件夹", target_dir)
                return
        except OSError as exc:
            app_core.warn(f"打开输出文件夹失败：{exc}", "settings")
            QMessageBox.critical(self, "无法打开文件夹", f"无法打开输出文件夹：\n{exc}")
            return
        QMessageBox.information(self, "提示", "输出文件或所在目录尚不存在。")

    def _bitrate_mode_key(self) -> str:
        data = self.bitrate_mode_combo.currentData()
        if isinstance(data, str) and data in {"quality", "source", "custom"}:
            return data
        return "quality"

    def _sync_bitrate_mode_ui(self) -> None:
        if self._closing or not hasattr(self, "quality_spin"):
            return
        mode = self._bitrate_mode_key()
        self.quality_spin.setEnabled(mode == "quality")
        self.bitrate_spin.setEnabled(mode == "custom")
        if self._source_bitrate_kbps is not None and self._source_bitrate_kbps > 0:
            self.source_bitrate_hint_lbl.setText(f"原片 {self._source_bitrate_kbps / 1000.0:.1f}M")
        elif mode == "source":
            if self._source_bitrate_state == "missing":
                self.source_bitrate_hint_lbl.setText("未探测到")
            else:
                self.source_bitrate_hint_lbl.setText("自动探测")
        else:
            self.source_bitrate_hint_lbl.setText("")

    def reset_source_bitrate(self) -> None:
        self._source_bitrate_kbps = None
        self._source_bitrate_state = "idle"
        self._sync_bitrate_mode_ui()

    def update_source_bitrate(self, kbps: int | float | None, *, pending: bool = False) -> None:
        if pending and kbps is None:
            self.reset_source_bitrate()
            return
        if kbps is not None and int(kbps) > 0:
            self._source_bitrate_kbps = int(kbps)
            self._source_bitrate_state = "ok"
        else:
            self._source_bitrate_kbps = None
            self._source_bitrate_state = "missing"
        self._sync_bitrate_mode_ui()

    def _on_export(self) -> None:
        self.export_requested.emit()
        if callable(self.export_callback):
            self.export_callback()

    def _on_cancel_export(self) -> None:
        self.cancel_export_requested.emit()
        if callable(self.cancel_export_callback):
            self.cancel_export_callback()

    def _on_segment_export(self) -> None:
        self.segment_export_requested.emit()
        if callable(self.segment_export_callback):
            self.segment_export_callback()

    def _on_cancel_segment_export(self) -> None:
        self.cancel_segment_export_requested.emit()
        if callable(self.cancel_segment_export_callback):
            self.cancel_segment_export_callback()

    def set_export_running(self, running: bool) -> None:
        self.export_btn.setEnabled(not running)
        self.export_btn.setProperty("active", "true" if running else "false")
        repolish(self.export_btn)
        self.cancel_export_btn.setEnabled(bool(running))
        if not running and self.export_progress_bar.maximum() == 0:
            self.export_progress_bar.setRange(0, 100)

    def set_export_progress(self, pct: float, status: str = "") -> None:
        if pct < 0:
            self.export_progress_bar.setRange(0, 0)
        else:
            if self.export_progress_bar.maximum() == 0:
                self.export_progress_bar.setRange(0, 100)
            self.export_progress_bar.setValue(int(round(max(0.0, min(100.0, pct)))))
        if status:
            self.export_status_lbl.setText(status)

    def set_segment_export_running(self, running: bool) -> None:
        self.segment_export_btn.setEnabled(not running)
        self.segment_export_btn.setProperty("active", "true" if running else "false")
        repolish(self.segment_export_btn)
        self.cancel_segment_btn.setEnabled(bool(running))
        if not running and self.seg_progress_bar.maximum() == 0:
            self.seg_progress_bar.setRange(0, 100)

    def set_segment_export_progress(self, pct: float, status: str = "") -> None:
        if pct < 0:
            self.seg_progress_bar.setRange(0, 0)
        else:
            if self.seg_progress_bar.maximum() == 0:
                self.seg_progress_bar.setRange(0, 100)
            self.seg_progress_bar.setValue(int(round(max(0.0, min(100.0, pct)))))
        if status:
            self.seg_status_lbl.setText(status)
