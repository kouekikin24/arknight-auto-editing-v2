# qt_ui/settings_panel/panel.py —— QtSettingsPanel 主类装配与信号/生命周期入口

from __future__ import annotations

import contextlib
from typing import Any

from PySide6.QtCore import QSize, QTimer, Qt, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QFrame, QScrollArea, QSizePolicy, QVBoxLayout, QWidget

import app_core
import gpu_caps
import matcher
import pipeline
import ui_commands
import ui_prefs
from qt_ui.theme import DARK_PALETTE, vector_icon

from .controls import SegmentedTabWidget, ShortcutCaptureWidget
from .helpers import _resolve_hook
from .prefs import _PrefsParamsMixin
from .shortcuts import _ShortcutsMixin
from .tab_basic import _BasicTabMixin
from .tab_export import _ExportTabMixin
from .tab_match_pause import _MatchPauseTabMixin
from .tab_perf import _PerfTabMixin


class QtSettingsPanel(
    QWidget,
    _BasicTabMixin,
    _ShortcutsMixin,
    _PerfTabMixin,
    _MatchPauseTabMixin,
    _ExportTabMixin,
    _PrefsParamsMixin,
):
    """PySide6 紧凑 360px 5 页设置面板（全部文本可划选复制）。"""

    _DEFAULT_DECODE_CHOICES: dict[str, str] = {
        "自动（FFmpeg A_PT 优先）": pipeline.DECODE_BACKEND_AUTO,
        "FFmpeg 软件(A_PT)": pipeline.DECODE_BACKEND_FFMPEG_SW,
        "OpenCV（兼容回退）": pipeline.DECODE_BACKEND_OPENCV,
    }
    _DEFAULT_MATCH_CHOICES: dict[str, str] = {
        "自动（CPU 批量）": "auto",
        matcher.backend_label(matcher.BACKEND_CPU_BATCH): matcher.BACKEND_CPU_BATCH,
        matcher.backend_label(matcher.BACKEND_CV2_DIRECT): matcher.BACKEND_CV2_DIRECT,
    }

    shortcuts_changed = Signal(dict, list, list)
    wheel_directions_changed = Signal(dict)
    zoom_anchor_changed = Signal(str)
    speed_params_changed = Signal()
    params_changed = Signal()
    ffmpeg_path_changed = Signal(str)
    reset_prefs_requested = Signal()
    prev_pause_requested = Signal()
    next_pause_requested = Signal()
    jump_pause_requested = Signal(int)
    single_pause_requested = Signal(int, str)
    apply_pause_requested = Signal(str)
    prev_jitter_requested = Signal()
    next_jitter_requested = Signal()
    jump_jitter_requested = Signal(int)
    single_jitter_requested = Signal(int, str)
    apply_jitter_requested = Signal(str)
    export_requested = Signal()
    cancel_export_requested = Signal()
    segment_export_requested = Signal()
    cancel_segment_export_requested = Signal()

    _status_event_sig = Signal(object)
    _probe_done_sig = Signal(int, object, object)
    _ff_info_done_sig = Signal(int, object)

    def __init__(self, parent: QWidget | None = None, *, auto_probe: bool = True) -> None:
        super().__init__(parent)
        self.setMinimumWidth(320)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)

        self.export_callback = None
        self.segment_export_callback = None
        self.cancel_export_callback = None
        self.cancel_segment_export_callback = None
        self.reset_prefs_callback = None
        self.single_pause_callback = None
        self.apply_pause_callback = None
        self.single_jitter_callback = None
        self.apply_jitter_callback = None

        self.selected_pause_id: int | None = None
        self.selected_jitter_id: int | None = None
        self._pause_params_open: bool = False
        self._cut_02x: bool = False
        self._export_running: bool = False
        self._seg_export_running: bool = False
        self._jitter_total_count: int = 0
        self.profile: gpu_caps.GpuProfile | None = None
        self._palette: dict[str, str] = dict(DARK_PALETTE)
        self._closing = False
        self._cleaned_up = False
        self._loading_prefs = False
        self._auto_probe = bool(auto_probe)
        self._probe_gen = 0
        self._ff_info_gen = 0
        self._decode_choices: dict[str, str] = {}
        self._match_choices: dict[str, str] = {}
        self._source_bitrate_kbps: int | None = None
        self._source_bitrate_state = "idle"
        self._saved_threads: int | None = None
        self._saved_hw_prefs: dict[str, object] = {
            "decode_backend": "auto",
            "match_backend": "auto",
            "gpu_encoder": "自动",
            "export_preset": "",
            "export_workers": None,
            "export_use_gpu": None,
        }

        self._bindings: dict[str, list[str]] = ui_commands.resolve_keybindings()
        self._visible_ids: list[str] = ui_commands.default_visible_ids()
        self._pause_cycle_modes: list[str] = list(ui_prefs.DEFAULT_UI_PREFS["pause_cycle_modes"])
        self._wheel_directions: dict[str, str] = dict(ui_commands.DEFAULT_WHEEL_DIRECTIONS)
        self._sc_open: bool = True
        self._sc_tab: str = "mouse"
        self._capture_target: tuple[str, int] | None = None
        self._sc_tip: str = ""
        self._sc_highlight_id: str | None = None
        self._active_sc_popup: QWidget | None = None
        self._active_capture: ShortcutCaptureWidget | None = None
        self._rebuilding_sc: bool = False

        self._sc_highlight_timer = QTimer(self)
        self._sc_highlight_timer.setSingleShot(True)
        self._sc_highlight_timer.setInterval(1800)
        self._sc_highlight_timer.timeout.connect(self._clear_sc_highlight)

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(250)
        self._save_timer.timeout.connect(self.persist_prefs)

        self._detect_timer = QTimer(self)
        self._detect_timer.setSingleShot(True)
        self._detect_timer.setInterval(300)
        self._detect_timer.timeout.connect(lambda: self._detect_gpu_encoder(force=False))

        self._ff_caps_timer = QTimer(self)
        self._ff_caps_timer.setSingleShot(True)
        self._ff_caps_timer.setInterval(200)
        self._ff_caps_timer.timeout.connect(self._on_ff_caps_timer)

        self._status_event_sig.connect(self._append_event)
        self._probe_done_sig.connect(self._on_probe_finished)
        self._ff_info_done_sig.connect(self._on_ffmpeg_info_ready)

        self._build()
        self.apply_prefs(ui_prefs.load_ui_prefs())
        self._bind_pref_signals()
        app_core.register(self._on_status_event)
        self.resize(360, 740)

        if self._auto_probe:
            self._detect_timer.start()
            self._refresh_ffmpeg_caps_async()
        else:
            self._refresh_gpu_hint()
            self._refresh_ffmpeg_caps_from_cache()

    def sizeHint(self) -> QSize:
        return QSize(360, 740)

    def closeEvent(self, event: QCloseEvent) -> None:
        self.cleanup()
        super().closeEvent(event)

    def cleanup(self) -> None:
        """停止后台定时器、刷新挂起偏好落盘并注销事件订阅。"""
        if self._cleaned_up:
            return
        self._cleaned_up = True
        if self._save_timer.isActive():
            self._save_timer.stop()
            self.persist_prefs()
        self._closing = True
        self._probe_gen += 1
        self._ff_info_gen += 1
        self._detect_timer.stop()
        self._ff_caps_timer.stop()
        self._sc_highlight_timer.stop()
        if self._active_capture is not None:
            with contextlib.suppress(RuntimeError):
                self._active_capture._stop_mouse_release_wait()
            self._active_capture = None
        if self._active_sc_popup is not None:
            with contextlib.suppress(RuntimeError):
                self._active_sc_popup.close()
            self._active_sc_popup = None
        app_core.unregister(self._on_status_event)

    def apply_palette(self, pal: dict[str, str]) -> None:
        self._palette = dict(pal)
        self.tab_widget.apply_palette(pal)
        fg = pal.get("fg", "#F2F2F2")
        muted = pal.get("muted_fg", "#A4A4AE")
        dpr = max(1.0, float(self.devicePixelRatioF()))
        if hasattr(self, "_tri_icon_lbl"):
            self._tri_icon_lbl.setPixmap(_resolve_hook("vector_icon", vector_icon)("tri", fg, 11, dpr=dpr).pixmap(QSize(11, 11), dpr))
        if hasattr(self, "_bars_icon_lbl"):
            self._bars_icon_lbl.setPixmap(_resolve_hook("vector_icon", vector_icon)("bars", fg, 11, dpr=dpr).pixmap(QSize(11, 11), dpr))
        self._refresh_match_guide()
        if hasattr(self, "btn_toggle_sc"):
            self.btn_toggle_sc.setIcon(_resolve_hook("vector_icon", vector_icon)("chev_down" if self._sc_open else "chev_right", fg, 11, dpr=dpr))
        if hasattr(self, "btn_toggle_pause_params"):
            self.btn_toggle_pause_params.setIcon(_resolve_hook("vector_icon", vector_icon)("chev_down" if self._pause_params_open else "chev_right", fg, 11, dpr=dpr))
        if hasattr(self, "btn_prev_pause"):
            self.btn_prev_pause.setIcon(_resolve_hook("vector_icon", vector_icon)("prev", muted, 10, dpr=dpr))
        if hasattr(self, "btn_next_pause"):
            self.btn_next_pause.setIcon(_resolve_hook("vector_icon", vector_icon)("next", muted, 10, dpr=dpr))
        if hasattr(self, "btn_prev_jitter"):
            self.btn_prev_jitter.setIcon(_resolve_hook("vector_icon", vector_icon)("prev", muted, 10, dpr=dpr))
        if hasattr(self, "btn_next_jitter"):
            self.btn_next_jitter.setIcon(_resolve_hook("vector_icon", vector_icon)("next", muted, 10, dpr=dpr))
        if hasattr(self, "_sync_pause_swatch_style"):
            self._sync_pause_swatch_style()
        if hasattr(self, "btn_reset_sc_all"):
            self.btn_reset_sc_all.setIcon(_resolve_hook("vector_icon", vector_icon)("reset", muted, 12, dpr=dpr))
        if hasattr(self, "reset_prefs_btn"):
            self.reset_prefs_btn.setIcon(_resolve_hook("vector_icon", vector_icon)("reset", muted, 12, dpr=dpr))
        if hasattr(self, "zoom_anchor_combo"):
            self.zoom_anchor_combo.update()
            self.zoom_anchor_combo.view().viewport().update()
        if hasattr(self, "_sync_export_button_icons"):
            self._sync_export_button_icons()
        if hasattr(self, "seg_hint_lbl"):
            self.seg_hint_lbl.update()
        self._update_shortcut_rows_palette(pal)

    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.tab_widget = SegmentedTabWidget(self)
        self.tab_widget.currentChanged.connect(self._on_tab_changed)
        outer.addWidget(self.tab_widget)

        self._tab_basic = QWidget()
        self._tab_perf = QWidget()
        self._tab_match = QWidget()
        self._tab_pause = QWidget()
        self._tab_export = QWidget()

        self.tab_widget.addTab(self._tab_basic, "基本")
        self.tab_widget.addTab(self._tab_perf, "性能/GPU")
        self.tab_widget.addTab(self._tab_match, "匹配阈值")
        self.tab_widget.addTab(self._tab_pause, "暂停/回正")
        self.tab_widget.addTab(self._tab_export, "导出")

        self._build_basic(self._tab_basic)
        self._build_perf(self._tab_perf)
        self._build_match(self._tab_match)
        self._build_pause(self._tab_pause)
        self._build_export(self._tab_export)

    @staticmethod
    def _wrap_tab_scroll(
        tab: QWidget,
        *,
        spacing: int = 4,
        margins: tuple[int, int, int, int] = (2, 2, 4, 4),
    ) -> tuple[QScrollArea, QWidget, QVBoxLayout]:
        tab_lay = QVBoxLayout(tab)
        tab_lay.setContentsMargins(0, 0, 0, 0)
        tab_lay.setSpacing(0)

        scroll = QScrollArea(tab)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        tab_lay.addWidget(scroll, 1)

        content = QWidget(scroll)
        scroll.setWidget(content)
        lay = QVBoxLayout(content)
        lay.setContentsMargins(*margins)
        lay.setSpacing(spacing)
        return scroll, content, lay

    def _on_tab_changed(self, _idx: int) -> None:
        if not self._closing and self._capture_target is not None:
            self.cancel_capture()

    def _safe_emit(self, sig: Any, *args: Any) -> None:
        if self._closing:
            return
        try:
            sig.emit(*args)
        except RuntimeError:
            return
