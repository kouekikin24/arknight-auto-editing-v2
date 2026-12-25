# qt_ui/settings_panel/tab_basic.py —— 基础页（Tab 0：变速与回正、时间轴与预览、快捷键）与 FFmpeg 辅助

from __future__ import annotations

import os
import threading
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

import gpu_caps
import ui_prefs
from qt_ui.theme import ToggleSwitch, style_combo_popup, style_popup_menu, vector_icon

from .controls import _FlowLayout, _RichComboDelegate, _RightAlignedComboBox
from .helpers import (
    _ZOOM_ANCHOR_ITEMS,
    _format_ffmpeg_caps,
    _mk_card,
    _mk_form_row,
    _mk_hline,
    _mk_label,
    _mk_sec_header,
    _mk_spin_82,
    _mk_toggle_row,
    _resolve_hook,
)


class _BasicTabMixin:
    """基础页（Tab 0：变速与回正、时间轴与预览、快捷键）与 FFmpeg 路径解析辅助。"""

    def _build_basic(self, tab: QWidget) -> None:
        self.basic_scroll, content, lay = self._wrap_tab_scroll(tab, spacing=6, margins=(2, 2, 4, 4))

        lay.addWidget(_mk_sec_header("变速与回正", content, first=True))
        c1, c1_lay = _mk_card(content, (6, 6, 6, 6))
        c1_lay.setSpacing(3)

        self.speedup_1x_chk = ToggleSwitch("1× 区域以 2× 播放")
        self.speedup_1x_chk.setChecked(True)
        c1_lay.addWidget(_mk_toggle_row("1× 区域以 2× 播放", self.speedup_1x_chk))
        c1_lay.addWidget(_mk_hline())

        self.speedup_02x_chk = ToggleSwitch("0.2× 区域加速")
        self.speedup_02x_chk.setChecked(True)
        self.speedup_02x_chk.setToolTip(
            "开启后按下方倍率加速 0.2× 片段；如需裁剪 0.2×，请在「暂停/回正」页底部批量切换。"
        )
        self.speedup_02x_chk.toggled.connect(self._on_speedup_02x_toggled)
        c1_lay.addWidget(_mk_toggle_row("0.2× 区域加速", self.speedup_02x_chk))
        c1_lay.addWidget(_mk_hline())

        self.speedup_02x_factor_spin = _mk_spin_82(QSpinBox())
        self.speedup_02x_factor_spin.setRange(2, 20)
        self.speedup_02x_factor_spin.setValue(10)
        self.speedup_02x_factor_spin.valueChanged.connect(lambda _v: self._sync_speedup_02x_state())
        c1_lay.addWidget(_mk_form_row("0.2× 加速倍率", self.speedup_02x_factor_spin))
        c1_lay.addWidget(_mk_hline())

        self.mark_jitter_chk = ToggleSwitch("分析时标记回正")
        self.mark_jitter_chk.setToolTip(
            "与模板同步检测镜头回正，默认全部保留；分析后可在时间轴或「暂停/回正」页切换裁剪。"
        )
        c1_lay.addWidget(_mk_toggle_row("分析时标记回正", self.mark_jitter_chk))
        lay.addWidget(c1)

        lay.addWidget(_mk_sec_header("时间轴与预览", content))
        c2, c2_lay = _mk_card(content, (6, 6, 6, 6))
        c2_lay.setSpacing(3)

        self.key_repeat_speed_spin = _mk_spin_82(QSpinBox())
        self.key_repeat_speed_spin.setRange(1, 120)
        self.key_repeat_speed_spin.setValue(30)
        c2_lay.addWidget(_mk_form_row("←→ 连续步进速度（帧/秒）", self.key_repeat_speed_spin))
        c2_lay.addWidget(_mk_hline())

        self.zoom_anchor_combo = _RightAlignedComboBox()
        _resolve_hook("style_combo_popup", style_combo_popup)(self.zoom_anchor_combo)
        for z_lbl, z_key, z_desc in _ZOOM_ANCHOR_ITEMS:
            self.zoom_anchor_combo.addItem(z_lbl, z_key)
            self.zoom_anchor_combo.setItemData(self.zoom_anchor_combo.count() - 1, z_desc, _RichComboDelegate.DESC_ROLE)
        c2_lay.addWidget(_mk_form_row("时间轴缩放中心", self.zoom_anchor_combo))
        lay.addWidget(c2)

        lay.addSpacing(6)
        c3, c3_lay = _mk_card(content, (9, 7, 9, 7))
        c3_lay.setSpacing(5)
        sc_hdr = QHBoxLayout()
        sc_hdr.setSpacing(4)
        self.btn_toggle_sc = QPushButton("快捷键与鼠标")
        self.btn_toggle_sc.setProperty("scTitleGhost", True)
        self.btn_toggle_sc.setIcon(_resolve_hook("vector_icon", vector_icon)("chev_down", self._palette.get("fg", "#F2F2F2"), 11))
        self.btn_toggle_sc.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_toggle_sc.clicked.connect(self._toggle_sc_section)
        sc_hdr.addWidget(self.btn_toggle_sc)
        sc_hdr.addStretch(1)

        self.add_sc_menu = QMenu(self)
        _resolve_hook("style_popup_menu", style_popup_menu)(self.add_sc_menu)
        self.btn_add_sc = QPushButton("+ 添加 ▾")
        self.btn_add_sc.setProperty("role", "ghost")
        self.btn_add_sc.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_add_sc.clicked.connect(self._open_add_sc_menu)
        sc_hdr.addWidget(self.btn_add_sc)

        self.btn_reset_sc_all = QPushButton("全部重置")
        self.btn_reset_sc_all.setProperty("calmDanger", "true")
        self.btn_reset_sc_all.setIcon(_resolve_hook("vector_icon", vector_icon)("reset", self._palette.get("muted_fg", "#A4A4AE"), 12))
        self.btn_reset_sc_all.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_reset_sc_all.clicked.connect(self.reset_all_shortcuts)
        sc_hdr.addWidget(self.btn_reset_sc_all)
        c3_lay.addLayout(sc_hdr)

        self._sc_body = QWidget(c3)
        sc_body_lay = QVBoxLayout(self._sc_body)
        sc_body_lay.setContentsMargins(0, 2, 0, 0)
        sc_body_lay.setSpacing(5)

        sc_tabs_row = QHBoxLayout()
        sc_tabs_row.setContentsMargins(0, 2, 0, 5)
        sc_tabs_row.setSpacing(5)
        self.btn_sc_tab_mouse = QPushButton("鼠标 (0)", self._sc_body)
        self.btn_sc_tab_mouse.setProperty("scSubTab", "true")
        self.btn_sc_tab_mouse.setProperty("active", "true")
        self.btn_sc_tab_mouse.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_sc_tab_mouse.clicked.connect(lambda: self.set_shortcut_device_tab("mouse"))
        self.btn_sc_tab_kb = QPushButton("键盘 (0)", self._sc_body)
        self.btn_sc_tab_kb.setProperty("scSubTab", "true")
        self.btn_sc_tab_kb.setProperty("active", "false")
        self.btn_sc_tab_kb.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_sc_tab_kb.clicked.connect(lambda: self.set_shortcut_device_tab("keyboard"))
        sc_tabs_row.addWidget(self.btn_sc_tab_mouse, 1)
        sc_tabs_row.addWidget(self.btn_sc_tab_kb, 1)
        sc_body_lay.addLayout(sc_tabs_row)

        self.sc_coexist_note = QFrame(self._sc_body)
        self.sc_coexist_note.setProperty("mNote", True)
        co_lay = QVBoxLayout(self.sc_coexist_note)
        co_lay.setContentsMargins(8, 5, 8, 5)
        co_lbl = _mk_label(
            "「暂停切换」与「回正切换」允许共用同一按键（默认鼠标右键），按时间轴点击对象自动识别，不报冲突。",
            muted=True,
            wrap=True,
        )
        co_f = co_lbl.font()
        co_f.setPointSize(9)
        co_lbl.setFont(co_f)
        co_lay.addWidget(co_lbl)
        sc_body_lay.addWidget(self.sc_coexist_note)

        self.sc_conflict_box = QFrame(self._sc_body)
        self.sc_conflict_box.setProperty("scConflictBox", True)
        conf_lay = QVBoxLayout(self.sc_conflict_box)
        conf_lay.setContentsMargins(8, 6, 8, 6)
        conf_lay.setSpacing(2)
        self.sc_conflict_lbl = _mk_label("", wrap=True)
        conf_lay.addWidget(self.sc_conflict_lbl)
        self.sc_conflict_box.setVisible(False)
        sc_body_lay.addWidget(self.sc_conflict_box)

        self.sc_list_container = QWidget(self._sc_body)
        self._sc_list_lay = QVBoxLayout(self.sc_list_container)
        self._sc_list_lay.setContentsMargins(0, 0, 0, 0)
        self._sc_list_lay.setSpacing(4)
        sc_body_lay.addWidget(self.sc_list_container)

        self.sc_rec_bar = _mk_label("", role="info", wrap=True)
        self.sc_rec_bar.setVisible(False)
        sc_body_lay.addWidget(self.sc_rec_bar)

        self.sc_quick_bar = QWidget(self._sc_body)
        self.sc_quick_bar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._sc_quick_lay = _FlowLayout(self.sc_quick_bar, spacing=3, align_right=False)
        self._sc_quick_lay.setContentsMargins(0, 0, 0, 0)
        self.sc_quick_bar.setVisible(False)
        sc_body_lay.addWidget(self.sc_quick_bar)

        self.sc_tip_lbl = _mk_label("", role="danger", wrap=True)
        self.sc_tip_lbl.setVisible(False)
        sc_body_lay.addWidget(self.sc_tip_lbl)

        c3_lay.addWidget(self._sc_body)
        lay.addWidget(c3)

        footer = QVBoxLayout()
        footer.setContentsMargins(2, 2, 2, 0)
        footer.setSpacing(4)
        self.prefs_path_lbl = _mk_label(
            f"自动保存：{ui_prefs.prefs_path()}",
            dim=True,
            wrap=True,
            monospace=True,
        )
        footer.addWidget(self.prefs_path_lbl)
        footer_btn_row = QHBoxLayout()
        footer_btn_row.setContentsMargins(0, 0, 0, 0)
        footer_btn_row.addStretch(1)
        self.reset_prefs_btn = QPushButton("恢复全部默认")
        self.reset_prefs_btn.setProperty("calmDanger", "true")
        self.reset_prefs_btn.setIcon(_resolve_hook("vector_icon", vector_icon)("reset", self._palette.get("muted_fg", "#A4A4AE"), 12))
        self.reset_prefs_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reset_prefs_btn.clicked.connect(self._on_reset_prefs)
        footer_btn_row.addWidget(self.reset_prefs_btn)
        footer.addLayout(footer_btn_row)
        lay.addLayout(footer)
        lay.addStretch(1)
        self._rebuild_shortcut_rows()

    def _ffmpeg_path(self) -> str | None:
        raw = (self.ffmpeg_path_edit.text() or "auto").strip()
        return None if raw.lower() in ("", "auto") else raw

    def _on_ffmpeg_text_changed(self) -> None:
        if hasattr(self, "_detect_timer") and self._detect_timer.isActive():
            self._detect_timer.stop()
        if not self._loading_prefs and not self._closing:
            self._probe_gen += 1
            self._ff_info_gen += 1
            if not self._auto_probe:
                self.probe_btn.setEnabled(True)
                self.probe_btn.setText("重新探测硬件")
                if self.profile_lbl.text().startswith("正在实测"):
                    if self.profile is not None and self._profile_matches_ffmpeg(self._ffmpeg_path()):
                        self._apply_profile(self.profile, None)
                    else:
                        self.profile_lbl.setText("尚未探测…")
        self._refresh_ffmpeg_resolved()
        if self._auto_probe and not self._loading_prefs and not self._closing:
            self._ff_caps_timer.start()
        else:
            self._refresh_ffmpeg_caps_from_cache()

    def _refresh_ffmpeg_resolved(self) -> None:
        if self._closing or not hasattr(self, "ffmpeg_resolved_lbl"):
            return
        try:
            resolved = gpu_caps.resolve_ffmpeg_path(self._ffmpeg_path())
            text = f"生效：{resolved}"
        except (FileNotFoundError, OSError):
            text = "生效：未找到可用 FFmpeg"
        self.ffmpeg_resolved_lbl.setText(text)

    def _refresh_ffmpeg_caps_from_cache(self) -> None:
        if self._closing or not hasattr(self, "ffmpeg_caps_lbl"):
            return
        try:
            exe = gpu_caps.resolve_ffmpeg_path(self._ffmpeg_path())
            key = os.path.normcase(exe)
            with gpu_caps._INFO_LOCK:
                info = gpu_caps._FFMPEG_INFO_CACHE.get(key)
        except (FileNotFoundError, OSError, AttributeError):
            info = None
        self.ffmpeg_caps_lbl.setText(_resolve_hook("_format_ffmpeg_caps", _format_ffmpeg_caps, "qt_ui.settings_panel.helpers")(info))

    def _refresh_ffmpeg_caps_async(self) -> None:
        if self._closing or not hasattr(self, "ffmpeg_caps_lbl"):
            return
        self._ff_info_gen += 1
        gen = self._ff_info_gen
        ff_path = self._ffmpeg_path()

        def worker() -> None:
            try:
                info = gpu_caps.ffmpeg_info(ff_path)
            except (FileNotFoundError, OSError, RuntimeError):
                info = None
            if not self._closing:
                self._safe_emit(self._ff_info_done_sig, gen, info)

        threading.Thread(target=worker, daemon=True, name="ffmpeg-info").start()

    def _on_ff_caps_timer(self) -> None:
        if self._closing:
            return
        self._refresh_ffmpeg_caps_async()
        if self._auto_probe:
            self._detect_timer.start()
        self.ffmpeg_path_changed.emit(self._ffmpeg_path() or "auto")

    def _on_ffmpeg_info_ready(self, gen: int, info: Any) -> None:
        if self._closing or gen != self._ff_info_gen or not hasattr(self, "ffmpeg_caps_lbl"):
            return
        self.ffmpeg_caps_lbl.setText(_resolve_hook("_format_ffmpeg_caps", _format_ffmpeg_caps, "qt_ui.settings_panel.helpers")(info))

    def _browse_ffmpeg(self) -> None:
        cur = (self.ffmpeg_path_edit.text() or "").strip()
        start_dir = ""
        if not cur or cur.lower() == "auto":
            try:
                resolved = gpu_caps.resolve_ffmpeg_path(None)
            except (FileNotFoundError, OSError):
                resolved = ""
            if resolved:
                start_dir = resolved
        else:
            start_dir = os.path.abspath(os.path.expanduser(cur))
        p, _ = QFileDialog.getOpenFileName(
            self,
            "选择 FFmpeg 可执行文件",
            start_dir,
            "FFmpeg 可执行文件 (ffmpeg.exe ffmpeg);;可执行文件 (*.exe);;所有文件 (*.*)",
        )
        if self._closing:
            return
        if p:
            self.ffmpeg_path_edit.setText(p)

    def _on_speedup_02x_toggled(self, checked: bool) -> None:
        if self._closing:
            return
        if checked and self._cut_02x:
            self._cut_02x = False
        self._sync_speedup_02x_state()

    def _sync_speedup_02x_state(self) -> None:
        if self._closing or not hasattr(self, "speedup_02x_factor_spin"):
            return
        if self._cut_02x and self.speedup_02x_chk.isChecked():
            self.speedup_02x_chk.blockSignals(True)
            self.speedup_02x_chk.setChecked(False)
            self.speedup_02x_chk.blockSignals(False)
        self.speedup_02x_factor_spin.setEnabled(self.speedup_02x_chk.isChecked())
        if hasattr(self, "_sync_02x_batch_ui"):
            self._sync_02x_batch_ui()
