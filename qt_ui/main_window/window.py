# qt_ui/main_window/window.py —— MainWindow 主窗口装配、Qt 事件入口与 run_qt_app 启动入口

from __future__ import annotations

import contextlib
import os
import sys
from typing import Any

from PySide6.QtCore import QEvent, QObject, QPoint, QTimer, Qt
from PySide6.QtGui import (
    QCloseEvent,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDropEvent,
    QKeyEvent,
    QMouseEvent,
    QMoveEvent,
    QResizeEvent,
    QShowEvent,
    QWheelEvent,
)
from PySide6.QtWidgets import QApplication, QMainWindow, QMessageBox, QWidget

import app_core
import ui_commands
import ui_prefs
from editor_session import EditorSession
from qt_ui.theme import (
    DARK_PALETTE,
    ThemeRevealOverlay,
    qt_key_event_token,
    qt_mods_prefix,
    qt_mouse_button_token,
)
from qt_ui.video_canvas import VIDEO_EXTENSIONS
from ui_commands import CommandRegistry, normalize_shortcut

from .actions import _ActionsMixin
from .bridge import _SessionBridge
from .helpers import (
    _MODIFIER_KEYS,
    _OS_REPEAT_ALLOWED,
    _REPEATABLE_CMDS,
    _SOLO_MOD_KEY_MAP,
    _WRITE_CMD_IDS,
    _main_helpers,
    _resolve_hook,
    _resolve_wheel_mode,
)
from .layout import _LayoutMixin
from .osd_popup import OsdStylePopup
from .session_callbacks import _SessionCallbacksMixin
from .shortcuts import _ShortcutsMixin
from .theme_prefs import _ThemePrefsMixin


class MainWindow(QMainWindow, _LayoutMixin, _ShortcutsMixin, _SessionCallbacksMixin, _ActionsMixin, _ThemePrefsMixin):
    """PySide6 Win11 Fluent 主窗口（零 60Hz 空转、全局快捷键与安全会话调度）。"""

    def __init__(
        self,
        video: str | None = None,
        battle_scope_path: str | None = None,
        *,
        auto_probe: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        helpers = _resolve_hook("_main_helpers", _main_helpers, "qt_ui.main_window.helpers")()
        prefs = ui_prefs.load_ui_prefs()

        self.setWindowTitle(f"{app_core.APP_DISPLAY_NAME} v{app_core.APP_VERSION}")
        self.setMinimumSize(900, 600)
        self.setAcceptDrops(True)

        self._auto_probe = bool(auto_probe)
        self._saved_sash_w: int = ui_prefs._sanitize_sash_width(prefs.get("sash_right_width"))
        self._theme_code: str = helpers._normalize_theme_code(prefs.get("theme"))
        self._initial_sash_applied = False
        self._cached_params: dict[str, Any] | None = None
        self._cleaned_up = False
        self._closing = False
        self._closing_confirmed = False
        self._close_prompt_open = False
        self._loading_ui = False
        self._playing = False
        self._palette: dict[str, str] = dict(DARK_PALETTE)
        self._status_override: str = ""
        self._last_analysis_pct: int = 0
        self._last_selected_kind: str = "pause"
        self._solo_mod_pending: str | None = None
        self._theme_reveal_overlay: ThemeRevealOverlay | None = None
        self._last_wheel_avail: tuple[str, ...] | None = None
        self._last_normal_pos: QPoint | None = None
        self._layout_reset_state: dict[str, Any] = {
            "active": False,
            "geom_before": None,
            "sash_before": None,
        }

        self.registry = CommandRegistry()
        self._bindings: dict[str, list[str]] = ui_commands.resolve_keybindings(prefs.get("keybindings"))
        self._visible_ids: list[str] = ui_commands.resolve_visible_ids(prefs.get("visible_shortcuts"))
        raw_modes = prefs.get("pause_cycle_modes") or []
        canon_modes = [m for m in ("keep", "auto", "all") if m in raw_modes]
        self._pause_cycle_modes: list[str] = canon_modes if len(canon_modes) >= 2 else ["auto", "all"]
        self._wheel_directions: dict[str, str] = ui_commands.resolve_wheel_directions(
            prefs.get("wheel_directions")
        )
        self._token_to_cmds: dict[str, list[str]] = {}

        self._osd_position: str = str(prefs.get("osd_position") or "top_left")
        self._osd_x_pct: float = float(prefs.get("osd_x_pct", 7.0))
        self._osd_y_pct: float = float(prefs.get("osd_y_pct", 3.0))
        self._osd_font_size: int = int(prefs.get("osd_font_size", 0))
        self._osd_color: str = str(prefs.get("osd_color") or "#00E5FF")
        self._osd_backdrop: str = str(prefs.get("osd_backdrop") or "shadow")
        self._osd_stroke_color: str = str(prefs.get("osd_stroke_color") or "#000000")
        op_raw = prefs.get("osd_opacity", 100)
        self._osd_opacity: int = (
            max(20, min(100, op_raw))
            if isinstance(op_raw, int) and not isinstance(op_raw, bool)
            else 100
        )
        self._osd_format: str = str(prefs.get("osd_format") or "cur_total")
        self._osd_font_weight: str = str(prefs.get("osd_font_weight") or "bold")
        lw_raw = prefs.get("osd_lock_width", True)
        self._osd_lock_width: bool = lw_raw if isinstance(lw_raw, bool) else True
        self._osd_popup: OsdStylePopup | None = None
        pa_en = prefs.get("preview_audio_enabled", True)
        self._audio_enabled: bool = pa_en if isinstance(pa_en, bool) else True
        pa_vol = prefs.get("preview_audio_volume", 80)
        self._audio_volume: int = (
            max(1, min(100, int(pa_vol)))
            if isinstance(pa_vol, int) and not isinstance(pa_vol, bool)
            else 80
        )
        self._audio_has_track: bool | None = None
        self._audio_auto_muted_io: bool = False
        self._vol_popup_pinned: bool = False
        raw_wm = prefs.get("wheel_mode")
        self._wheel_mode_pref: str | None = raw_wm if raw_wm in ("zoom", "step", "pause") else None
        avail_wm = ui_commands.active_wheel_modes(self._bindings, self._visible_ids)
        self._wheel_mode: str = _resolve_hook("_resolve_wheel_mode", _resolve_wheel_mode, "qt_ui.main_window.helpers")(self._wheel_mode_pref, avail_wm)

        self._hold_cmd_id: str | None = None
        self._hold_key_code: int | None = None
        self._hold_scan_code: int = 0
        self._hold_fired = False
        self._hold_delay_timer = QTimer(self)
        self._hold_delay_timer.setSingleShot(True)
        self._hold_delay_timer.setInterval(400)
        self._hold_delay_timer.timeout.connect(self._start_key_repeat)
        self._hold_repeat_timer = QTimer(self)
        self._hold_repeat_timer.timeout.connect(self._on_repeat_tick)
        self._hold_preview_timer = QTimer(self)
        self._hold_preview_timer.setInterval(150)
        self._hold_preview_timer.timeout.connect(self._on_hold_preview_tick)

        self._stall_timer = QTimer(self)
        self._stall_timer.setInterval(1000)
        self._stall_timer.timeout.connect(self._on_stall_tick)

        self._bridge = _SessionBridge(self)
        self.session = EditorSession(
            callbacks=self._bridge.make_callbacks(),
            battle_scope_path=battle_scope_path,
        )
        self.session.set_preview_audio_volume(self._audio_volume)
        self.session.set_preview_audio_enabled(self._audio_enabled)
        self.session.set_ui_dispatcher(self._dispatch_to_main)

        self._apply_saved_geometry(helpers._parse_safe_geometry(prefs.get("window_geometry")))
        self._build_ui(prefs)
        self.session.set_params_provider(self._cached_playback_params)
        self._connect_session()
        self._connect_ui()
        self._register_commands()
        self.settings.set_shortcuts_state(
            self._bindings,
            self._visible_ids,
            self._pause_cycle_modes,
            wheel_directions=self._wheel_directions,
            emit=False,
        )
        self._refresh_shortcut_map()
        self.timeline.set_zoom_anchor(self.settings.zoom_anchor_key())
        self._sync_osd_to_canvas()
        self.apply_theme_code(self._theme_code, persist=False)

        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
            app.focusChanged.connect(self._on_app_focus_changed)

        if video:
            QTimer.singleShot(0, self, lambda v=video: self.load_with_input(v))

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        if self._cleaned_up:
            return False
        etype = event.type()
        is_self_widget = isinstance(obj, QWidget) and obj.window() is self
        stopped_non_mod_release = False
        if (
            etype == QEvent.Type.KeyRelease
            and isinstance(event, QKeyEvent)
            and not event.isAutoRepeat()
            and self._hold_cmd_id is not None
        ):
            scan = event.nativeScanCode()
            is_mod = event.key() in _MODIFIER_KEYS
            if (
                event.key() == self._hold_key_code
                or (self._hold_scan_code > 0 and scan == self._hold_scan_code)
                or is_mod
            ):
                if is_self_widget:
                    self._stop_key_hold(flush_seek=True)
                    stopped_non_mod_release = not is_mod
                elif isinstance(obj, QWidget):
                    self._stop_key_hold(flush_seek=True)
        modal = QApplication.activeModalWidget()
        has_modal = modal is not None and modal is not self
        has_popup = QApplication.activePopupWidget() is not None
        if has_modal or has_popup:
            self._solo_mod_pending = None
            if self._hold_cmd_id is not None:
                self._stop_key_hold(flush_seek=True)

        if obj is getattr(self, "inp_pause_jump", None):
            if etype == QEvent.Type.FocusIn:
                QTimer.singleShot(0, self.inp_pause_jump, self.inp_pause_jump.selectAll)
                return False
            if etype == QEvent.Type.KeyPress and isinstance(event, QKeyEvent):
                if event.key() == Qt.Key.Key_Escape:
                    ord_idx = self.session.pause_index_of(self.session.selected_pause_id)
                    self.inp_pause_jump.setText(str(ord_idx) if ord_idx is not None else "")
                    self.video_canvas.setFocus()
                    return True
                return False
        if obj is getattr(self, "inp_jitter_jump", None):
            if etype == QEvent.Type.FocusIn:
                QTimer.singleShot(0, self.inp_jitter_jump, self.inp_jitter_jump.selectAll)
                return False
            if etype == QEvent.Type.KeyPress and isinstance(event, QKeyEvent):
                if event.key() == Qt.Key.Key_Escape:
                    ord_idx = self.session.jitter_index_of(self.session.selected_jitter_id)
                    self.inp_jitter_jump.setText(str(ord_idx) if ord_idx is not None else "")
                    self.video_canvas.setFocus()
                    return True
                return False
        if etype == QEvent.Type.WindowDeactivate and obj is self:
            self._solo_mod_pending = None
            self._stop_key_hold(flush_seek=True)
            self._cancel_timeline_drag_if_active()
            self._vol_popup_pinned = False
            if hasattr(self, "_vol_popup"):
                self._vol_popup.hide()
            return False
        if etype == QEvent.Type.Shortcut:
            self._solo_mod_pending = None
            return False
        if etype not in (
            QEvent.Type.KeyPress,
            QEvent.Type.KeyRelease,
            QEvent.Type.MouseButtonPress,
            QEvent.Type.Wheel,
        ):
            return False
        if not is_self_widget:
            return False
        if has_modal or has_popup:
            return False

        focus_w = QApplication.focusWidget()
        target_w = focus_w if (focus_w is not None and focus_w.window() is self) else obj
        if self._is_capture_widget(target_w) or self._is_capture_widget(obj):
            self._solo_mod_pending = None
            if etype == QEvent.Type.MouseButtonPress and self._hold_cmd_id is not None:
                self._stop_key_hold(flush_seek=True)
            elif etype == QEvent.Type.KeyPress:
                self._stop_key_hold(flush_seek=False)
            elif etype == QEvent.Type.KeyRelease and isinstance(event, QKeyEvent) and not event.isAutoRepeat():
                self._stop_key_hold(flush_seek=True)
            return False

        if etype in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease) and self._is_text_editable(target_w):
            self._solo_mod_pending = None
            if etype == QEvent.Type.KeyPress:
                self._stop_key_hold(flush_seek=False)
                if (
                    isinstance(event, QKeyEvent)
                    and event.key() == Qt.Key.Key_Escape
                    and event.modifiers() == Qt.KeyboardModifier.NoModifier
                    and not event.isAutoRepeat()
                    and self.session.is_task_active("analysis")
                ):
                    self.cancel_analysis()
                    return True
            elif isinstance(event, QKeyEvent) and not event.isAutoRepeat():
                self._stop_key_hold(flush_seek=True)
            return False

        if etype == QEvent.Type.Wheel and isinstance(event, QWheelEvent):
            self._solo_mod_pending = None
            if obj is not self.video_canvas:
                return False
            ad = event.angleDelta()
            dy, dx = ad.y(), ad.x()
            base = ""
            if dy != 0:
                base = "Wheel:Up" if dy > 0 else "Wheel:Down"
            elif dx != 0:
                base = "Wheel:Left" if dx > 0 else "Wheel:Right"
            if not base:
                return False
            mods = event.modifiers()
            tok = _resolve_hook("normalize_shortcut", normalize_shortcut)(f"{_resolve_hook('qt_mods_prefix', qt_mods_prefix)(mods)}{base}")
            bound_cmds = (
                [c for c in self._token_to_cmds.get(tok, ()) if c != "timeline_pan"]
                if tok
                else []
            )
            if (
                mods == Qt.KeyboardModifier.NoModifier
                and base in ("Wheel:Up", "Wheel:Down")
                and self._wheel_mode != "none"
            ):
                if any(c not in ui_commands.WHEEL_MODE_CMDS for c in bound_cmds):
                    cmds = bound_cmds
                else:
                    cmds = ui_commands.resolve_wheel_commands(
                        self._wheel_mode, base, self._wheel_directions
                    )
            else:
                cmds = bound_cmds
            if not cmds:
                return False
            if self._hold_cmd_id is not None:
                self._stop_key_hold(flush_seek=False)
            if any(c in _WRITE_CMD_IDS for c in cmds):
                self._cancel_timeline_drag_if_active()
            self._dispatch_shortcut_cmds(cmds)
            event.accept()
            return True

        if etype == QEvent.Type.MouseButtonPress and isinstance(event, QMouseEvent):
            if hasattr(self, "_vol_popup") and self._vol_popup.isVisible():
                in_vol = (
                    obj is self.btn_audio
                    or obj is self._vol_popup
                    or self.btn_audio.isAncestorOf(obj)
                    or self._vol_popup.isAncestorOf(obj)
                )
                if not in_vol:
                    self._vol_popup_pinned = False
                    self._vol_popup.hide()
            self._solo_mod_pending = None
            if obj is self.timeline.canvas or self.timeline.canvas.isAncestorOf(obj):
                if self._hold_cmd_id is not None:
                    self._stop_key_hold(flush_seek=True)
                return False
            btn_tok = _resolve_hook("qt_mouse_button_token", qt_mouse_button_token)(event.button())
            if btn_tok and btn_tok.startswith("Mouse:X"):
                full_tok = _resolve_hook("normalize_shortcut", normalize_shortcut)(f"{_resolve_hook('qt_mods_prefix', qt_mods_prefix)(event.modifiers())}{btn_tok}")
                cids = [c for c in self._token_to_cmds.get(full_tok, ()) if c != "timeline_pan"]
                if cids:
                    if self._hold_cmd_id is not None:
                        self._stop_key_hold(flush_seek=False)
                    if any(c in _WRITE_CMD_IDS for c in cids):
                        self._cancel_timeline_drag_if_active()
                    self._dispatch_shortcut_cmds(cids)
                    return True
            if self._hold_cmd_id is not None:
                self._stop_key_hold(flush_seek=True)
            return False

        if not isinstance(event, QKeyEvent):
            return False
        key_int = int(event.key())
        if etype == QEvent.Type.KeyRelease:
            if not event.isAutoRepeat() and key_int in _SOLO_MOD_KEY_MAP:
                mod_name, _ = _SOLO_MOD_KEY_MAP[key_int]
                pending = self._solo_mod_pending
                self._solo_mod_pending = None
                if pending == mod_name:
                    solo_cids = self._solo_mod_cmds(mod_name)
                    if solo_cids:
                        if self._hold_cmd_id is not None:
                            self._stop_key_hold(flush_seek=True)
                        for cid in solo_cids:
                            self.registry.execute(cid)
                        return True
            if stopped_non_mod_release:
                return True
            return False

        if key_int in _SOLO_MOD_KEY_MAP:
            mod_name, mod_flag = _SOLO_MOD_KEY_MAP[key_int]
            other = event.modifiers() & ~mod_flag & ~Qt.KeyboardModifier.KeypadModifier
            if (
                not event.isAutoRepeat()
                and other == Qt.KeyboardModifier.NoModifier
                and self._solo_mod_pending is None
                and self._solo_mod_cmds(mod_name)
            ):
                self._solo_mod_pending = mod_name
            elif self._solo_mod_pending != mod_name:
                self._solo_mod_pending = None
            return False
        self._solo_mod_pending = None

        if (
            event.key() == Qt.Key.Key_Space
            and event.modifiers() == Qt.KeyboardModifier.NoModifier
        ):
            if not event.isAutoRepeat():
                if self._hold_cmd_id is not None:
                    self._stop_key_hold(flush_seek=False)
                self.toggle_play()
            return True
        if (
            event.key() == Qt.Key.Key_M
            and event.modifiers() == Qt.KeyboardModifier.NoModifier
            and not self._token_to_cmds.get("M")
        ):
            if not event.isAutoRepeat():
                self.toggle_preview_audio_mute()
            return True
        if (
            event.key() == Qt.Key.Key_Escape
            and event.modifiers() == Qt.KeyboardModifier.NoModifier
            and not event.isAutoRepeat()
        ):
            if self.session.is_task_active("analysis"):
                if self._hold_cmd_id is not None:
                    self._stop_key_hold(flush_seek=False)
                self.cancel_analysis()
                return True
            if hasattr(self, "_vol_popup") and self._vol_popup.isVisible():
                self._vol_popup_pinned = False
                self._vol_popup.hide()
                return True

        tok = _resolve_hook("normalize_shortcut", normalize_shortcut)(_resolve_hook("qt_key_event_token", qt_key_event_token)(event))
        if not tok:
            return False
        cids = self._token_to_cmds.get(tok, [])
        if not cids:
            return False
        if event.isAutoRepeat():
            for cid in cids:
                if cid in _OS_REPEAT_ALLOWED:
                    self.registry.execute(cid)
            return True
        if len(cids) == 1 and cids[0] in _REPEATABLE_CMDS:
            self._start_hold_key(cids[0], event.key(), event.nativeScanCode())
            return True
        if self._hold_cmd_id is not None:
            self._stop_key_hold(flush_seek=False)
        if any(c in _WRITE_CMD_IDS for c in cids):
            self._cancel_timeline_drag_if_active()
        self._dispatch_shortcut_cmds(cids)
        return True

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._initial_sash_applied:
            self._initial_sash_applied = True
            QTimer.singleShot(0, self, lambda: self._restore_sash())
        if not (self.isMaximized() or self.isFullScreen() or self.isMinimized()):
            self._last_normal_pos = self.pos()

    def moveEvent(self, event: QMoveEvent) -> None:  # noqa: N802
        super().moveEvent(event)
        if hasattr(self, "_vol_popup") and self._vol_popup.isVisible():
            self._vol_popup_pinned = False
            self._vol_popup.hide()
        if not (self.isMaximized() or self.isFullScreen() or self.isMinimized()):
            self._last_normal_pos = self.pos()

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        super().resizeEvent(event)
        if hasattr(self, "_vol_popup") and self._vol_popup.isVisible():
            self._vol_popup_pinned = False
            self._vol_popup.hide()
        self._cancel_theme_reveal()
        if not (self.isMaximized() or self.isFullScreen() or self.isMinimized()):
            self._last_normal_pos = self.pos()
        self._sync_top_bar_widths()

    @staticmethod
    def _extract_dropped_paths(event: QDropEvent | QDragEnterEvent) -> list[str]:
        mime = event.mimeData()
        if mime is None or not mime.hasUrls():
            return []
        return [u.toLocalFile() for u in mime.urls() if u.isLocalFile() and u.toLocalFile()]

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if self._extract_dropped_paths(event):
            event.acceptProposedAction()
            return
        event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:  # noqa: N802
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        paths = self._extract_dropped_paths(event)
        if not paths:
            event.ignore()
            return
        chosen = _resolve_hook("_main_helpers", _main_helpers, "qt_ui.main_window.helpers")()._pick_dropped_video(paths)
        if not chosen:
            chosen = next((p for p in paths if os.path.splitext(p)[1].lower() in VIDEO_EXTENSIONS), paths[0])
        if chosen:
            self.load_with_input(chosen)
            event.acceptProposedAction()
            return
        event.ignore()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        if self._close_prompt_open:
            event.ignore()
            return
        if not self._closing_confirmed and self.session.has_active_tasks():
            msg = "仍有分析或导出任务正在运行，确定取消并退出吗？"
            self._close_prompt_open = True
            try:
                reply = QMessageBox.question(
                    self,
                    "确认退出",
                    msg,
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
            finally:
                self._close_prompt_open = False
            if self._cleaned_up:
                event.accept()
                return
            if reply != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self._closing_confirmed = True

        self._closing = True
        self.settings._closing = True

        helpers = _resolve_hook("_main_helpers", _main_helpers, "qt_ui.main_window.helpers")()
        merged = ui_prefs.load_ui_prefs()
        merged["theme"] = self._theme_code
        if not self.isMinimized():
            cur_geom = self._current_geometry_str()
            if self._layout_reset_state["active"] and cur_geom == self._layout_reset_state["geom_before"]:
                merged["window_geometry"] = "1380x920"
            else:
                merged["window_geometry"] = helpers._parse_safe_geometry(cur_geom)
        cur_sw = self._current_sash_width()
        if cur_sw is not None:
            if self._layout_reset_state["active"] and cur_sw == self._layout_reset_state["sash_before"]:
                merged["sash_right_width"] = 360
            else:
                merged["sash_right_width"] = cur_sw

        with contextlib.suppress(RuntimeError):
            merged.update(self.settings.collect_prefs())
        merged.update(self._collect_player_prefs())

        self.cleanup()
        ui_prefs.save_ui_prefs(merged)
        event.accept()

    def cleanup(self) -> None:
        if self._cleaned_up:
            return
        self._cleaned_up = True
        self._cancel_theme_reveal()
        self._solo_mod_pending = None
        self._stop_key_hold(flush_seek=False)
        self._stall_timer.stop()
        if hasattr(self, "_vol_hide_timer"):
            self._vol_hide_timer.stop()
        if hasattr(self, "_vol_popup"):
            with contextlib.suppress(RuntimeError):
                self._vol_popup.close()
        if self._osd_popup is not None:
            with contextlib.suppress(RuntimeError):
                self._osd_popup.close()
            self._osd_popup = None
        app = QApplication.instance()
        if app is not None:
            with contextlib.suppress(RuntimeError):
                app.removeEventFilter(self)
            with contextlib.suppress(RuntimeError, TypeError):
                app.focusChanged.disconnect(self._on_app_focus_changed)
        self.session.cancel_all_tasks(wait_timeout=1.5)
        self.settings.cleanup()


def run_qt_app(video: str | None = None, battle_scope_path: str | None = None) -> int:
    """启动 PySide6 Win11 Fluent 主窗口事件循环。"""
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv)
    app.setApplicationName(app_core.APP_DISPLAY_NAME)
    app.setApplicationVersion(app_core.APP_VERSION)
    win = MainWindow(video=video, battle_scope_path=battle_scope_path)
    win.show()
    return int(app.exec())
