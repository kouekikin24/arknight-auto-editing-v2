# qt_ui/main_window/layout.py —— 主窗口界面搭建、顶栏/左栏、分隔条同步与信号接线混入

from __future__ import annotations

import math
from typing import Any

from PySide6.QtCore import QPoint, QTimer, Qt
from PySide6.QtGui import QFont, QIntValidator
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from qt_ui.settings_panel import QtSettingsPanel
from qt_ui.theme import STYLE_METRICS, style_combo_popup
from qt_ui.timeline import QtTimelineWidget
from qt_ui.video_canvas import VideoCanvas

from .helpers import (
    _LEGEND_ITEMS,
    _PREVIEW_SPEEDS,
    _THEME_LABEL_TO_CODE,
    _mk_label,
    _mk_vline,
    _resolve_hook,
)
from .widgets import _AudioSpeakerButton, _CompactSpeedComboBox, _TransportFlowLayout, _VolumePopup


class _LayoutMixin:
    def _build_ui(self, prefs: dict[str, Any]) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)
        root_lay = QVBoxLayout(central)
        root_lay.setContentsMargins(8, 6, 8, 6)
        root_lay.setSpacing(6)

        root_lay.addWidget(self._build_top_bar())

        self.splitter = QSplitter(Qt.Orientation.Horizontal, central)
        self.splitter.setChildrenCollapsible(False)

        self._left_panel = self._build_left_panel(prefs)
        self.settings = QtSettingsPanel(self.splitter, auto_probe=self._auto_probe)
        self.splitter.addWidget(self._left_panel)
        self.splitter.addWidget(self.settings)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 0)
        self.splitter.splitterMoved.connect(self._on_splitter_moved)

        root_lay.addWidget(self.splitter, 1)

    def _build_top_bar(self) -> QWidget:
        bar = QWidget(self)
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        self._top_left_bar = QWidget(bar)
        left_lay = QHBoxLayout(self._top_left_bar)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(6)
        left_lay.addWidget(_mk_label("视频", muted=True))
        self.input_edit = QLineEdit(self._top_left_bar)
        self.input_edit.setPlaceholderText("输入视频路径或拖放视频文件到窗口…")
        self.input_edit.setMaximumWidth(460)
        left_lay.addWidget(self.input_edit, 100)
        self.btn_open = QPushButton("打开视频", self._top_left_bar)
        left_lay.addWidget(self.btn_open)
        left_lay.addStretch(1)
        lay.addWidget(self._top_left_bar, 1)

        gap = QWidget(bar)
        gap.setFixedWidth(STYLE_METRICS["splitter_width"])
        lay.addWidget(gap)

        self._top_right_bar = QWidget(bar)
        self._top_right_bar.setFixedWidth(self._saved_sash_w)
        right_lay = QHBoxLayout(self._top_right_bar)
        right_lay.setContentsMargins(0, 0, 0, 0)
        right_lay.setSpacing(6)
        right_lay.addStretch(1)
        right_lay.addWidget(_mk_label("外观", muted=True))
        self.theme_combo = QComboBox(self._top_right_bar)
        _resolve_hook("style_combo_popup", style_combo_popup)(self.theme_combo)
        for label, code in _THEME_LABEL_TO_CODE.items():
            self.theme_combo.addItem(label, code)
        idx = self.theme_combo.findData(self._theme_code)
        if idx >= 0:
            self.theme_combo.setCurrentIndex(idx)
        right_lay.addWidget(self.theme_combo)
        lay.addWidget(self._top_right_bar, 0)
        return bar

    def _on_splitter_moved(self, _pos: int, _idx: int) -> None:
        self._sync_top_bar_widths()
        self._schedule_pause_align()

    def _sync_top_bar_widths(self) -> None:
        if self._cleaned_up or not hasattr(self, "splitter") or not hasattr(self, "_top_right_bar"):
            return
        sizes = self.splitter.sizes()
        if len(sizes) >= 2 and sizes[1] > 0:
            self._top_right_bar.setFixedWidth(sizes[1])

    def _invalidate_params_cache(self) -> None:
        self._cached_params = None

    def _cached_playback_params(self) -> dict[str, Any]:
        if self._cached_params is None:
            self._cached_params = self.settings.get_params()
        return self._cached_params

    def _schedule_pause_align(self) -> None:
        if self._cleaned_up or not hasattr(self, "_align_timer"):
            return
        self._align_timer.start()

    def _sync_pause_center_align(self) -> None:
        if self._cleaned_up or self._syncing_align:
            return
        if not hasattr(self, "pause_nav_group") or not hasattr(self, "timeline"):
            return
        self._syncing_align = True
        try:
            self.btn_prev_pause.setMinimumWidth(0)
            self.btn_next_pause.setMinimumWidth(0)
            self.timeline.bot_align_spacer.setFixedWidth(0)
            if not self.isVisible() or not self._left_panel.isVisible():
                return
            btn_bot = self.timeline.wheel_pause_button()
            if not btn_bot.isVisible():
                return
            legend_wrap = getattr(self, "_legend_wrap", None)
            for w_lay in (
                legend_wrap.layout() if legend_wrap is not None else None,
                self.pause_nav_group.layout(),
                getattr(self, "_above_tl_lay", None),
                self.timeline._hint_bar.layout(),
                self._left_panel.layout(),
            ):
                if w_lay is not None:
                    w_lay.activate()
            if self.lbl_pause_slash.width() <= 0 or btn_bot.width() <= 0 or self._left_panel.width() <= 0:
                return
            above_lay = getattr(self, "_above_tl_lay", None)
            if above_lay is not None:
                m = above_lay.contentsMargins()
                sp = max(0, above_lay.spacing())
                right_widgets = [
                    w
                    for w in (
                        getattr(self, "undo_redo_group", None),
                        getattr(self, "_above_tl_vline", None),
                        self.pause_nav_group,
                    )
                    if w is not None
                ]
                right_controls_min_w = (
                    m.left()
                    + m.right()
                    + sp * max(0, above_lay.count() - 1)
                    + sum(max(w.minimumSizeHint().width(), w.sizeHint().width()) for w in right_widgets)
                )
                right_controls_min_w = max(right_controls_min_w, above_lay.minimumSize().width())
            else:
                right_controls_min_w = self.pause_nav_group.sizeHint().width()
            left_w = self._left_panel.width()
            slack = left_w - right_controls_min_w
            slash_cx = self.lbl_pause_slash.mapTo(self._left_panel, QPoint(0, 0)).x() + self.lbl_pause_slash.width() * 0.5
            bot_cx = btn_bot.mapTo(self._left_panel, QPoint(0, 0)).x() + btn_bot.width() * 0.5
            diff = slash_cx - bot_cx
            if diff > 0.5:
                max_pad = max(0, slack // 2)
                pad = min(math.ceil(diff), max_pad)
                if pad > 0:
                    w_prev = self.btn_prev_pause.sizeHint().width()
                    w_next = self.btn_next_pause.sizeHint().width()
                    self.btn_prev_pause.setMinimumWidth(w_prev + pad)
                    self.btn_next_pause.setMinimumWidth(w_next + pad)
            elif diff < -0.5:
                hint_lay = self.timeline._hint_bar.layout()
                hint_min_w = hint_lay.minimumSize().width() if hint_lay is not None else 0
                bot_slack = max(0, self.timeline._hint_bar.width() - hint_min_w)
                bot_pad = min(math.ceil(-diff), bot_slack)
                if bot_pad > 0:
                    self.timeline.bot_align_spacer.setFixedWidth(bot_pad)
            for w_lay in (
                self.pause_nav_group.layout(),
                getattr(self, "_above_tl_lay", None),
                self.timeline._hint_bar.layout(),
                self._left_panel.layout(),
            ):
                if w_lay is not None:
                    w_lay.activate()
        finally:
            self._syncing_align = False

    def _build_left_panel(self, prefs: dict[str, Any]) -> QWidget:
        panel = QWidget(self)
        panel.setMinimumWidth(520)
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        self.stage_frame = QFrame(panel)
        self.stage_frame.setProperty("stage", True)
        stage_lay = QVBoxLayout(self.stage_frame)
        stage_lay.setContentsMargins(0, 0, 0, 0)
        stage_lay.setSpacing(0)
        self.video_canvas = VideoCanvas(self.stage_frame)
        stage_lay.addWidget(self.video_canvas, 1)
        lay.addWidget(self.stage_frame, 1)

        above_tl = QHBoxLayout()
        above_tl.setContentsMargins(2, 0, 0, 0)
        above_tl.setSpacing(6)
        self._above_tl_lay = above_tl
        self._legend_wrap = QWidget(panel)
        self._legend_wrap.setMinimumWidth(0)
        self._legend_wrap.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        legend_row = QHBoxLayout(self._legend_wrap)
        legend_row.setContentsMargins(0, 0, 0, 0)
        legend_row.setSpacing(8)
        for color, text in _LEGEND_ITEMS:
            item = QWidget(self._legend_wrap)
            item_lay = QHBoxLayout(item)
            item_lay.setContentsMargins(0, 0, 0, 0)
            item_lay.setSpacing(3)
            swatch = QFrame(item)
            swatch.setFixedSize(10, 10)
            swatch.setStyleSheet(f"background-color: {color}; border-radius: 2px;")
            item_lay.addWidget(swatch)
            item_lay.addWidget(_mk_label(text, muted=True))
            legend_row.addWidget(item)
        legend_row.addStretch(1)
        above_tl.addWidget(self._legend_wrap, 1)

        self.undo_redo_group = QFrame(panel)
        self.undo_redo_group.setProperty("ctrlGroup", True)
        ur_lay = QHBoxLayout(self.undo_redo_group)
        ur_lay.setContentsMargins(2, 2, 2, 2)
        ur_lay.setSpacing(2)
        self.btn_redo = QPushButton("重做", self.undo_redo_group)
        self.btn_redo.setProperty("ctrlGroupBtn", True)
        self.btn_redo.setEnabled(False)
        self.btn_undo = QPushButton("撤销", self.undo_redo_group)
        self.btn_undo.setProperty("ctrlGroupBtn", True)
        self.btn_undo.setEnabled(False)
        ur_lay.addWidget(self.btn_redo)
        ur_lay.addWidget(self.btn_undo)
        self._above_tl_vline = _mk_vline(panel)
        above_tl.addWidget(self.undo_redo_group)
        above_tl.addWidget(self._above_tl_vline)

        self.pause_nav_group = QFrame(panel)
        self.pause_nav_group.setProperty("wheelAnchor", "pause")
        png_lay = QHBoxLayout(self.pause_nav_group)
        png_lay.setContentsMargins(0, 0, 0, 0)
        png_lay.setSpacing(4)
        self.btn_prev_pause = QPushButton("上一暂停", self.pause_nav_group)
        self.btn_prev_pause.setProperty("role", "subtleOutlined")
        self.inp_pause_jump = QLineEdit(self.pause_nav_group)
        self.inp_pause_jump.setProperty("jumpInput", True)
        self.inp_pause_jump.setProperty("wheelHighlight", "pause" if self._wheel_mode == "pause" else "")
        self.inp_pause_jump.setFixedWidth(40)
        self.inp_pause_jump.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.inp_pause_jump.setValidator(QIntValidator(1, 99999, self))
        self.lbl_pause_slash = _mk_label("/", muted=True, monospace=True)
        self.lbl_pause_total = _mk_label(" 0", muted=True, monospace=True)
        self.btn_next_pause = QPushButton("下一暂停", self.pause_nav_group)
        self.btn_next_pause.setProperty("role", "subtleOutlined")
        self.btn_next_pause.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        for w in (
            self.btn_prev_pause,
            self.inp_pause_jump,
            self.lbl_pause_slash,
            self.lbl_pause_total,
            self.btn_next_pause,
        ):
            png_lay.addWidget(w)
        above_tl.addWidget(self.pause_nav_group)
        lay.addLayout(above_tl)

        self.timeline = QtTimelineWidget(panel)
        lay.addWidget(self.timeline)

        self._ctrl_bar = QWidget(panel)
        self._ctrl_bar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        ctrl_row = _TransportFlowLayout(self._ctrl_bar, spacing=6)
        self._ctrl_row = ctrl_row
        self.btn_play = QPushButton("播放", self._ctrl_bar)
        self.btn_play.setMinimumWidth(74)
        ctrl_row.add_widget(self.btn_play)
        lbl_speed = _mk_label("倍速", muted=True)
        lbl_speed.setParent(self._ctrl_bar)
        ctrl_row.add_widget(lbl_speed, keep_with_next=True)
        self.speed_combo = _CompactSpeedComboBox(self._ctrl_bar, fixed_w=78, popup_min_w=88)
        for sp in _PREVIEW_SPEEDS:
            self.speed_combo.addItem(sp)
        init_speed = str(prefs.get("preview_speed") or "1x")
        if init_speed not in _PREVIEW_SPEEDS:
            init_speed = "1x"
        self.speed_combo.setCurrentText(init_speed)
        self.session.preview_speed = init_speed
        ctrl_row.add_widget(self.speed_combo)

        self.btn_audio = _AudioSpeakerButton(self._ctrl_bar)
        ctrl_row.add_widget(self.btn_audio)
        self._vol_popup = _VolumePopup(self)
        self._vol_hide_timer = QTimer(self)
        self._vol_hide_timer.setSingleShot(True)
        self._vol_hide_timer.setInterval(180)

        ctrl_row.add_widget(_mk_vline(self._ctrl_bar), separator=True)
        self.btn_analyze = QPushButton("自动模板分析", self._ctrl_bar)
        ctrl_row.add_widget(self.btn_analyze)
        ctrl_row.add_widget(_mk_vline(self._ctrl_bar), separator=True)

        init_skip = bool(prefs.get("skip_trimmed", True))
        self.chk_skip_trimmed = QCheckBox("跳过裁剪区", self._ctrl_bar)
        self.chk_skip_trimmed.setChecked(init_skip)
        self.session.skip_trimmed = init_skip
        ctrl_row.add_widget(self.chk_skip_trimmed)

        init_overlay = bool(prefs.get("show_frame_overlay", True))
        self.chk_show_frame = QCheckBox("显示帧号", self._ctrl_bar)
        self.chk_show_frame.setChecked(init_overlay)
        ctrl_row.add_widget(self.chk_show_frame)
        self.btn_osd_style = QPushButton("样式", self._ctrl_bar)
        self.btn_osd_style.setProperty("role", "subtleOutlined")
        ctrl_row.add_widget(self.btn_osd_style)

        self.lbl_time = _mk_label("00:00 / 00:00", muted=True, monospace=True)
        self.lbl_time.setParent(self._ctrl_bar)
        ctrl_row.add_widget(self.lbl_time, tail=True)
        lay.addWidget(self._ctrl_bar)

        self.status_strip = QFrame(panel)
        self.status_strip.setProperty("statusstrip", True)
        st_lay = QVBoxLayout(self.status_strip)
        st_lay.setContentsMargins(8, 6, 8, 6)
        st_lay.setSpacing(2)
        self.lbl_info = _mk_label("就绪", role="info")
        info_font = QFont(self.lbl_info.font())
        info_font.setPointSize(10)
        info_font.setWeight(QFont.Weight.Normal)
        self.lbl_info.setFont(info_font)

        self.lbl_perf_hint = _mk_label("性能：尚未分析", muted=True)
        sub_font = QFont(self.lbl_perf_hint.font())
        sub_font.setPointSize(9)
        self.lbl_perf_hint.setFont(sub_font)

        self.lbl_summary = _mk_label("未加载视频", monospace=True)
        sum_font = QFont(self.lbl_summary.font())
        sum_font.setPointSize(9)
        self.lbl_summary.setFont(sum_font)

        for lbl in (self.lbl_info, self.lbl_perf_hint, self.lbl_summary):
            lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            st_lay.addWidget(lbl)
        lay.addWidget(self.status_strip)
        return panel

    def _connect_ui(self) -> None:
        self.input_edit.returnPressed.connect(self._on_entry_return)
        self.btn_open.clicked.connect(self.open_video)
        self.theme_combo.currentIndexChanged.connect(self._on_theme_combo_changed)

        self.video_canvas.video_dropped.connect(self.load_with_input)
        self.video_canvas.double_clicked.connect(self.toggle_play)
        self.video_canvas.resized.connect(self.session.set_canvas_wh)

        self.btn_prev_pause.clicked.connect(self.jump_prev_pause)
        self.btn_next_pause.clicked.connect(self.jump_next_pause)
        self.inp_pause_jump.returnPressed.connect(self._on_pause_jump_return)
        self.btn_undo.clicked.connect(self.undo)
        self.btn_redo.clicked.connect(self.redo)

        self.timeline.seek_requested.connect(self._on_timeline_seek)
        self.timeline.pause_selected.connect(self.session.select_pause)
        self.timeline.shortcut_triggered.connect(self._on_timeline_shortcut)
        self.timeline.clip_drag_started.connect(self.session.begin_clip_drag)
        self.timeline.clip_handle_moved.connect(self.session.move_clip_handle)
        self.timeline.drag_ended.connect(self._on_timeline_drag_ended)
        self.timeline.drag_cancelled.connect(self.session.cancel_clip_drag)
        self.timeline.wheel_mode_selected.connect(self._on_timeline_wheel_mode_selected)
        self.timeline.thumbnail_viewport_requested.connect(self._on_timeline_viewport_thumbs)

        self.btn_play.clicked.connect(self.toggle_play)
        self.speed_combo.currentTextChanged.connect(self._on_preview_speed_changed)
        self.btn_audio.clicked.connect(self.toggle_preview_audio_mute)
        self.btn_audio.hover_entered.connect(self._on_audio_hover_enter)
        self.btn_audio.hover_left.connect(self._on_audio_hover_leave)
        self.btn_audio.popup_toggle_requested.connect(self._on_audio_popup_toggle)
        self.btn_audio.wheel_step.connect(self._on_audio_wheel_step)
        self._vol_popup.slider_value_changed.connect(self._on_audio_slider_changed)
        self._vol_popup.slider_released.connect(self._on_audio_slider_released)
        self._vol_popup.wheel_step.connect(self._on_audio_wheel_step)
        self._vol_popup.hover_entered.connect(self._on_audio_hover_enter)
        self._vol_popup.hover_left.connect(self._on_audio_hover_leave)
        self._vol_hide_timer.timeout.connect(self._hide_volume_popup_if_idle)
        self.btn_analyze.clicked.connect(self.start_or_cancel_analysis)
        self.chk_skip_trimmed.toggled.connect(self._on_skip_trimmed_toggled)
        self.chk_show_frame.toggled.connect(self._on_show_frame_toggled)
        self.btn_osd_style.clicked.connect(self.open_osd_style_popup)

        self.settings.export_callback = self.export_video
        self.settings.segment_export_callback = self.export_segments
        self.settings.cancel_export_callback = self.session.cancel_export
        self.settings.cancel_segment_export_callback = self.session.cancel_segment_export
        self.settings.single_pause_callback = self._on_single_pause
        self.settings.apply_pause_callback = self._on_apply_pause
        self.settings.reset_prefs_callback = self._on_reset_prefs
        self.settings.shortcuts_changed.connect(self._on_settings_shortcuts_changed)
        self.settings.wheel_directions_changed.connect(self._on_settings_wheel_directions_changed)
        self.settings.zoom_anchor_changed.connect(self._on_zoom_anchor_changed)
        self.settings.speed_params_changed.connect(self._on_speed_params_changed)
        self.settings.params_changed.connect(self._invalidate_params_cache)
        self.settings.ffmpeg_path_changed.connect(self._on_ffmpeg_path_changed)
