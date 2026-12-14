# qt_ui/main_window/theme_prefs.py —— 深浅主题切换、过渡遮罩、几何与偏好持久化混入

from __future__ import annotations

import contextlib
import os
from typing import Any

from PySide6.QtCore import QPoint, QRect, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication

import ui_commands
import ui_prefs
from qt_ui.theme import ThemeRevealOverlay, apply_theme, resolve_theme_mode, vector_icon

from .helpers import _GEOMETRY_RE, _main_helpers, _resolve_hook


class _ThemePrefsMixin:
    def _apply_saved_geometry(self, geom: str) -> None:
        m = _GEOMETRY_RE.match(geom or "")
        if not m:
            self.resize(1380, 920)
            return
        rw = max(900, min(16000, int(m.group(1))))
        rh = max(600, min(16000, int(m.group(2))))
        self.resize(rw, rh)
        if m.group(3) is not None and m.group(4) is not None:
            try:
                x = int(m.group(3).lstrip("+"))
                y = int(m.group(4).lstrip("+"))
            except ValueError:
                return
            target = QRect(x, y, rw, rh)
            screens = QGuiApplication.screens()
            if screens:
                best_avail: QRect | None = None
                best_area = 0
                for scr in screens:
                    avail = scr.availableGeometry()
                    inter = target.intersected(avail)
                    if inter.width() >= 80 and inter.height() >= 80:
                        area = inter.width() * inter.height()
                        if area > best_area:
                            best_area = area
                            best_avail = avail
                if best_avail is not None:
                    title_band = QRect(x, y, rw, 32)
                    title_visible = any(
                        (ti := title_band.intersected(scr.availableGeometry())).width() >= 80
                        and ti.height() >= 8
                        for scr in screens
                    )
                    if not title_visible:
                        y = max(y, best_avail.top())
                        y = min(y, max(best_avail.top(), best_avail.bottom() - 32))
                    self.move(x, y)

    def _refresh_icons(self, pal: dict[str, str]) -> None:
        muted = pal.get("muted_fg", "#A4A4AE")
        self.setWindowIcon(_resolve_hook("vector_icon", vector_icon)("app_icon", pal.get("accent", "#4CC2FF"), 32))
        self.btn_prev_pause.setIcon(_resolve_hook("vector_icon", vector_icon)("prev", muted, 10))
        self.btn_next_pause.setIcon(_resolve_hook("vector_icon", vector_icon)("next", muted, 10))
        self._sync_play_button()
        self._sync_audio_ui()

    def _cancel_theme_reveal(self) -> None:
        ov = getattr(self, "_theme_reveal_overlay", None)
        if ov is None:
            return
        self._theme_reveal_overlay = None
        with contextlib.suppress(RuntimeError):
            ov.cancel()

    def _on_theme_reveal_finished(self, overlay: ThemeRevealOverlay) -> None:
        if getattr(self, "_theme_reveal_overlay", None) is overlay:
            self._theme_reveal_overlay = None

    def apply_theme_code(self, code: str, *, persist: bool = True) -> dict[str, str]:
        helpers = _resolve_hook("_main_helpers", _main_helpers, "qt_ui.main_window.helpers")()
        norm_code = helpers._normalize_theme_code(code)
        self._theme_code = norm_code
        idx = self.theme_combo.findData(norm_code)
        if idx >= 0 and self.theme_combo.currentIndex() != idx:
            self._loading_ui = True
            try:
                self.theme_combo.setCurrentIndex(idx)
            finally:
                self._loading_ui = False

        app = QApplication.instance()
        old_mode = self._palette.get("mode", "")
        new_mode = _resolve_hook("resolve_theme_mode", resolve_theme_mode)(norm_code)
        platform_name = app.platformName().strip().lower() if app is not None else ""
        env_platform = os.environ.get("QT_QPA_PLATFORM", "").strip().lower()
        use_reveal = (
            self.isVisible()
            and bool(old_mode)
            and old_mode != new_mode
            and platform_name != "offscreen"
            and env_platform != "offscreen"
        )

        old_pixmap = None
        origin = QPoint(max(0, self.width() - 24), 18)
        if use_reveal:
            self._cancel_theme_reveal()
            old_pixmap = self.grab()
            if hasattr(self, "theme_combo") and self.theme_combo.isVisible():
                origin = self.theme_combo.mapTo(self, self.theme_combo.rect().center())

        overlay: ThemeRevealOverlay | None = None
        prev_updates = self.updatesEnabled()
        self.setUpdatesEnabled(False)
        try:
            if app is not None:
                pal = _resolve_hook("apply_theme", apply_theme)(app, self, norm_code)
            else:
                from qt_ui.theme import get_palette
                pal = get_palette(norm_code)
            self._palette = dict(pal)
            self.video_canvas.apply_palette(pal)
            self.timeline.apply_palette(pal)
            self.settings.apply_palette(pal)
            if self._osd_popup is not None:
                self._osd_popup.apply_palette(pal)
            self._refresh_icons(pal)
            self._sync_wheel_ui()
            if use_reveal and old_pixmap is not None and not old_pixmap.isNull():
                overlay = _resolve_hook("ThemeRevealOverlay", ThemeRevealOverlay)(self, old_pixmap, origin)
                self._theme_reveal_overlay = overlay
                overlay.finished.connect(lambda ov=overlay: self._on_theme_reveal_finished(ov))
                overlay.raise_()
                overlay.show()
        finally:
            self.setUpdatesEnabled(prev_updates)
        if overlay is not None:
            overlay.start()
        if persist:
            ui_prefs.update_ui_prefs(theme=norm_code)
        return pal

    def _on_theme_combo_changed(self, idx: int) -> None:
        if self._loading_ui:
            return
        code = self.theme_combo.itemData(idx)
        self.apply_theme_code(str(code or "system"), persist=True)

    def _restore_sash(self, target_w: int | None = None) -> None:
        w = self._saved_sash_w if target_w is None else ui_prefs._sanitize_sash_width(target_w)
        total = self.splitter.width() or self.width()
        if total > 780:
            right_w = max(320, min(total - 520, w))
            left_w = max(520, total - right_w)
            self.splitter.setSizes([left_w, right_w])
            self._sync_top_bar_widths()
            if self.isVisible():
                self._sync_pause_center_align()
            else:
                self._schedule_pause_align()

    def _current_geometry_str(self) -> str:
        if self.isMaximized() or self.isFullScreen():
            ng = self.normalGeometry()
            w = max(900, ng.width() if ng.isValid() else self.width())
            h = max(600, ng.height() if ng.isValid() else self.height())
            pos = self._last_normal_pos if self._last_normal_pos is not None else ng.topLeft()
            return f"{w}x{h}+{pos.x()}+{pos.y()}"
        pos = self.pos()
        w = max(900, self.width())
        h = max(600, self.height())
        return f"{w}x{h}+{pos.x()}+{pos.y()}"

    def _current_sash_width(self) -> int | None:
        sizes = self.splitter.sizes()
        if len(sizes) >= 2 and sizes[1] > 0:
            return ui_prefs._sanitize_sash_width(sizes[1])
        return None

    def _on_reset_prefs(self) -> None:
        if self.settings._save_timer.isActive():
            self.settings._save_timer.stop()
        geom_before = self._current_geometry_str()
        sash_before = self._current_sash_width()
        self.apply_theme_code("system", persist=False)
        if self.isMaximized() or self.isFullScreen():
            self.showNormal()
        self.resize(1380, 920)
        self._saved_sash_w = 360
        self._layout_reset_state = {"active": True, "geom_before": geom_before, "sash_before": sash_before}
        self._restore_sash(360)
        QTimer.singleShot(0, self, lambda: self._restore_sash(360))

        self._loading_ui = True
        try:
            self.speed_combo.setCurrentText("1x")
            self.chk_skip_trimmed.setChecked(True)
            self.chk_show_frame.setChecked(True)
        finally:
            self._loading_ui = False
        self._invalidate_params_cache()
        self.session.set_preview_speed("1x")
        self.session.set_skip_trimmed(True)
        self._audio_enabled = True
        self._audio_volume = 80
        self.session.set_preview_audio_volume(80)
        self.session.set_preview_audio_enabled(True)
        self._sync_audio_ui()
        self._wheel_mode_pref = None
        self._wheel_mode = "zoom"
        self._wheel_directions = ui_commands.resolve_wheel_directions(None)
        self.timeline.set_zoom_anchor(self.settings.zoom_anchor_key())
        self._solo_mod_pending = None
        self._on_osd_style_reset(persist=False)
        self.apply_shortcut_state(
            {}, None, None, wheel_directions=self._wheel_directions, persist=False
        )
        self.settings.set_shortcuts_state(
            self._bindings,
            self._visible_ids,
            self._pause_cycle_modes,
            wheel_directions=self._wheel_directions,
            emit=False,
        )
        self._invalidate_params_cache()
        self.session.refresh_playback_params()
        self._refresh_status_lines()
        self._sync_wheel_ui()

    def _collect_player_prefs(self) -> dict[str, Any]:
        return {
            "preview_speed": self.speed_combo.currentText() or "1x",
            "preview_audio_enabled": bool(self._audio_enabled),
            "preview_audio_volume": int(self._audio_volume),
            "skip_trimmed": bool(self.chk_skip_trimmed.isChecked()),
            "show_frame_overlay": bool(self.chk_show_frame.isChecked()),
            "osd_position": self._osd_position,
            "osd_x_pct": self._osd_x_pct,
            "osd_y_pct": self._osd_y_pct,
            "osd_font_size": self._osd_font_size,
            "osd_color": self._osd_color,
            "osd_backdrop": self._osd_backdrop,
            "osd_stroke_color": self._osd_stroke_color,
            "osd_opacity": self._osd_opacity,
            "osd_format": self._osd_format,
            "osd_font_weight": self._osd_font_weight,
            "osd_lock_width": self._osd_lock_width,
            "wheel_mode": self._wheel_mode_pref,
            "wheel_directions": dict(self._wheel_directions),
            "keybindings": dict(self._bindings),
            "visible_shortcuts": list(self._visible_ids),
            "pause_cycle_modes": list(self._pause_cycle_modes),
        }
