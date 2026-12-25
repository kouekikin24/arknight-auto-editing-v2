# qt_ui/main_window/shortcuts.py —— 命令注册、快捷键映射、滚轮模式与长按连发混入

from __future__ import annotations

from typing import Any

from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QComboBox,
    QLineEdit,
    QPlainTextEdit,
    QTextEdit,
    QWidget,
)

import ui_commands
import ui_prefs
from qt_ui.settings_panel import ShortcutCaptureWidget
from qt_ui.theme import repolish
from ui_commands import normalize_shortcut

from .helpers import (
    _PREVIEW_SPEEDS,
    _WRITE_CMD_IDS,
    _home_wheel_mode,
    _resolve_hook,
    _resolve_wheel_mode,
)


class _ShortcutsMixin:
    def _register_commands(self) -> None:
        r = self.registry
        r.bind("step_prev", lambda: self._step_single(-1))
        r.bind("step_next", lambda: self._step_single(+1))
        r.bind("jump_prev_pause", self.jump_prev_pause)
        r.bind("jump_next_pause", self.jump_next_pause)
        r.bind("jump_prev_jitter", self.jump_prev_jitter)
        r.bind("jump_next_jitter", self.jump_next_jitter)
        r.bind("timeline_zoom_in", self.timeline.zoom_in)
        r.bind("timeline_zoom_out", self.timeline.zoom_out)
        r.bind("timeline_zoom_reset", self.timeline.zoom_reset)
        r.bind("pause_cycle", lambda: self._trigger_pause_cmd("cycle"))
        r.bind("jitter_toggle", lambda: self._trigger_jitter_cmd())
        r.bind("pause_keep", lambda: self._trigger_pause_cmd("keep"))
        r.bind("pause_auto", lambda: self._trigger_pause_cmd("auto"))
        r.bind("pause_all", lambda: self._trigger_pause_cmd("all"))
        r.bind("pause_toggle_subblock", lambda: self._trigger_pause_cmd("subblock"))
        r.bind("cycle_preview_speed", self._cycle_preview_speed)
        r.bind("clear_pause_selection", self._clear_pause_selection)
        r.bind("undo", self.undo)
        r.bind("redo", self.redo)
        r.bind("wheel_step", lambda: self.toggle_wheel_mode("step"))
        r.bind("wheel_pause", lambda: self.toggle_wheel_mode("pause"))
        r.bind("wheel_zoom", lambda: self.toggle_wheel_mode("zoom"))

    def _sync_wheel_ui(self) -> None:
        if hasattr(self, "inp_pause_jump"):
            self.inp_pause_jump.setProperty(
                "wheelHighlight", "pause" if self._wheel_mode == "pause" else ""
            )
            repolish(self.inp_pause_jump)
        self._last_wheel_avail = tuple(ui_commands.active_wheel_modes(self._bindings, self._visible_ids))

    def _refresh_shortcut_map(self) -> None:
        self._token_to_cmds = {}
        vis = set(self._visible_ids)
        for spec in ui_commands.DEFAULT_COMMANDS:
            cid = spec.id
            if cid not in vis:
                continue
            for raw in self._bindings.get(cid, ()):
                norm = _resolve_hook("normalize_shortcut", normalize_shortcut)(raw)
                if norm:
                    self._token_to_cmds.setdefault(norm, [])
                    if cid not in self._token_to_cmds[norm]:
                        self._token_to_cmds[norm].append(cid)
        self.timeline.set_shortcut_bindings(
            self._bindings,
            self._visible_ids,
            self._pause_cycle_modes,
            wheel_mode=self._wheel_mode,
            wheel_directions=self._wheel_directions,
        )
        self._sync_wheel_ui()

    def _on_settings_shortcuts_changed(
        self,
        bindings: dict[str, list[str]],
        visible_ids: list[str],
        pause_cycle_modes: list[str],
    ) -> None:
        dirs = (
            self.settings.get_wheel_directions()
            if hasattr(self.settings, "get_wheel_directions")
            else self._wheel_directions
        )
        self.apply_shortcut_state(
            bindings,
            visible_ids,
            pause_cycle_modes,
            wheel_directions=dirs,
            persist=False,
        )

    def _on_settings_wheel_directions_changed(self, directions: dict[str, Any]) -> None:
        self._wheel_directions = ui_commands.resolve_wheel_directions(directions)
        self.timeline.set_wheel_directions(self._wheel_directions)

    def _on_zoom_anchor_changed(self, anchor: str) -> None:
        if self._cleaned_up:
            return
        self.timeline.set_zoom_anchor(anchor)

    def apply_shortcut_state(
        self,
        bindings: dict[str, Any] | None,
        visible_ids: list[str] | None,
        pause_cycle_modes: list[str] | None,
        *,
        wheel_directions: dict[str, Any] | None = None,
        persist: bool = True,
    ) -> None:
        self._bindings = ui_commands.resolve_keybindings(bindings)
        self._visible_ids = ui_commands.resolve_visible_ids(visible_ids)
        raw_modes = {str(m).strip() for m in (pause_cycle_modes or ())}
        canon = [m for m in ("keep", "auto", "all") if m in raw_modes]
        self._pause_cycle_modes = canon if len(canon) >= 2 else ["auto", "all"]
        if wheel_directions is not None:
            self._wheel_directions = ui_commands.resolve_wheel_directions(wheel_directions)
        avail = ui_commands.active_wheel_modes(self._bindings, self._visible_ids)
        self._wheel_mode = _resolve_hook("_resolve_wheel_mode", _resolve_wheel_mode, "qt_ui.main_window.helpers")(self._wheel_mode_pref, avail)
        self._refresh_shortcut_map()
        if persist:
            ui_prefs.update_ui_prefs(
                keybindings=self._bindings,
                visible_shortcuts=self._visible_ids,
                pause_cycle_modes=self._pause_cycle_modes,
                wheel_directions=self._wheel_directions,
            )

    def apply_shortcut_overrides(
        self, overrides: dict[str, Any], *, persist: bool = True
    ) -> None:
        self.apply_shortcut_state(overrides, self._visible_ids, self._pause_cycle_modes, persist=persist)
        self.settings.set_shortcuts_state(
            self._bindings,
            self._visible_ids,
            self._pause_cycle_modes,
            wheel_directions=self._wheel_directions,
            emit=False,
        )

    @staticmethod
    def _is_capture_widget(widget: QWidget | None) -> bool:
        cur = widget
        while cur is not None:
            if isinstance(cur, ShortcutCaptureWidget):
                return True
            cur = cur.parentWidget()
        return False

    @staticmethod
    def _is_text_editable(widget: QWidget | None) -> bool:
        cur = widget
        while cur is not None:
            if isinstance(cur, QLineEdit) and not cur.isReadOnly():
                return True
            if isinstance(cur, QAbstractSpinBox) and not cur.isReadOnly():
                return True
            if isinstance(cur, (QPlainTextEdit, QTextEdit)) and not cur.isReadOnly():
                return True
            if isinstance(cur, QComboBox) and cur.isEditable():
                return True
            cur = cur.parentWidget()
        return False

    @classmethod
    def _is_editable_focused(cls, widget: QWidget | None) -> bool:
        return cls._is_capture_widget(widget) or cls._is_text_editable(widget)

    def _sync_jump_box(self) -> None:
        pauses = self.session.ordered_pauses()
        p_ord = self.session.pause_index_of(self.session.selected_pause_id)
        self.settings.sync_pause_nav(len(pauses), p_ord)
        jitters = self.session.ordered_jitters()
        j_ord = self.session.jitter_index_of(self.session.selected_jitter_id)
        self.settings.sync_jitter_nav(len(jitters), j_ord)

    def _on_pause_jump_index(self, idx: int) -> None:
        self._clear_transient_status_override()
        if idx >= 1:
            seg = self.session.jump_to_pause_index(idx)
            if seg is not None:
                self.timeline.ensure_pointer_visible()
        self.inp_pause_jump.clearFocus()
        self.video_canvas.setFocus()
        self._sync_jump_box()
        self._refresh_info_line()

    def _on_pause_jump_return(self) -> None:
        raw = self.inp_pause_jump.text().strip()
        self._on_pause_jump_index(int(raw) if (raw.isascii() and raw.isdigit()) else -1)

    def _on_jitter_jump_index(self, idx: int) -> None:
        self._clear_transient_status_override()
        if idx >= 1:
            seg = self.session.jump_to_jitter_index(idx)
            if seg is not None:
                self.timeline.ensure_pointer_visible()
        self.inp_jitter_jump.clearFocus()
        self.video_canvas.setFocus()
        self._sync_jump_box()
        self._refresh_info_line()

    def _trigger_pause_cmd(self, action: str, frame_idx: int | None = None) -> None:
        had_override = bool(self._status_override)
        self._clear_transient_status_override()
        if had_override and not self._status_override:
            self._refresh_info_line()
        if not self._validate_before_action():
            return
        params = self.settings.get_params()
        if frame_idx is not None:
            if action == "cycle":
                self.session.cycle_pause_at_frame(frame_idx, self._pause_cycle_modes, params)
                return
            if action == "subblock":
                self.session.toggle_pause_subblock_at_frame(frame_idx)
                return
            for seg in self.session.pause_segments:
                if seg["start"] <= frame_idx <= seg["end"]:
                    self.session.select_pause(int(seg["id"]))
                    self.session.set_single_pause_mode(int(seg["id"]), action, params)
                    return
            return

        seg_id = self.session.selected_pause_id
        if seg_id is None and self.session.total_frames > 0:
            cur = self.session.preview_cursor()
            for seg in self.session.pause_segments:
                if seg["start"] <= cur <= seg["end"]:
                    seg_id = int(seg["id"])
                    self.session.select_pause(seg_id)
                    break
        if action == "subblock":
            self.session.toggle_pause_subblock_at_frame(self.session.preview_cursor())
            return
        if seg_id is None:
            return
        if action == "cycle":
            self.session.cycle_pause_mode(seg_id, self._pause_cycle_modes, params)
        else:
            self.session.set_single_pause_mode(seg_id, action, params)

    def _trigger_jitter_cmd(self, frame_idx: int | None = None) -> None:
        had_override = bool(self._status_override)
        self._clear_transient_status_override()
        if had_override and not self._status_override:
            self._refresh_info_line()
        if frame_idx is not None:
            self.session.toggle_jitter_at_frame(frame_idx)
            return
        seg_id = None
        if self.session.total_frames > 0:
            cur = self.session.preview_cursor()
            for seg in self.session.jitter_segments:
                if int(seg["start"]) <= cur <= int(seg["end"]):
                    seg_id = int(seg["id"])
                    if self.session.selected_jitter_id != seg_id:
                        self.session.select_jitter(seg_id)
                    break
        if seg_id is None:
            seg_id = self.session.selected_jitter_id
        if seg_id is None:
            return
        self.session.toggle_jitter_mode(seg_id)

    def _dispatch_shortcut_cmds(self, cids: list[str]) -> None:
        eff = list(cids)
        if "pause_cycle" in eff and "jitter_toggle" in eff:
            cur = self.session.preview_cursor() if self.session.total_frames > 0 else -1
            in_jitter = any(int(s["start"]) <= cur <= int(s["end"]) for s in self.session.jitter_segments)
            in_pause = any(int(s["start"]) <= cur <= int(s["end"]) for s in self.session.pause_segments)
            if in_jitter:
                drop = "pause_cycle"
            elif in_pause:
                drop = "jitter_toggle"
            elif getattr(self, "_last_selected_kind", "pause") == "jitter" and self.session.selected_jitter_id is not None:
                drop = "pause_cycle"
            elif self.session.selected_pause_id is not None:
                drop = "jitter_toggle"
            elif self.session.selected_jitter_id is not None:
                drop = "pause_cycle"
            else:
                drop = "jitter_toggle"
            eff = [c for c in eff if c != drop]
        for cid in eff:
            self.registry.execute(cid)

    def _cycle_preview_speed(self) -> None:
        cur = self.speed_combo.currentText() or "1x"
        idx = _PREVIEW_SPEEDS.index(cur) if cur in _PREVIEW_SPEEDS else _PREVIEW_SPEEDS.index("1x")
        nxt = _PREVIEW_SPEEDS[(idx + 1) % len(_PREVIEW_SPEEDS)]
        self.speed_combo.setCurrentText(nxt)

    def _on_timeline_shortcut(self, cmd_id: str, frame_idx: Any) -> None:
        if self._cleaned_up:
            return
        if cmd_id in {"timeline_zoom_in", "timeline_zoom_out", "timeline_zoom_reset"}:
            return
        if cmd_id in _WRITE_CMD_IDS:
            self._cancel_timeline_drag_if_active()
        tf = int(frame_idx) if frame_idx is not None else None
        if cmd_id == "pause_cycle":
            self._trigger_pause_cmd("cycle", tf)
        elif cmd_id == "jitter_toggle":
            self._trigger_jitter_cmd(tf)
        elif cmd_id in {"pause_keep", "pause_auto", "pause_all"}:
            self._trigger_pause_cmd(cmd_id.split("_", 1)[1], tf)
        elif cmd_id == "pause_toggle_subblock":
            self._trigger_pause_cmd("subblock", tf)
        else:
            self.registry.execute(cmd_id)

    def _on_app_focus_changed(self, _old: QWidget | None, new: QWidget | None) -> None:
        self._solo_mod_pending = None
        if self._hold_cmd_id is not None and (new is None or new.window() is not self):
            self._stop_key_hold(flush_seek=True)

    def _solo_mod_cmds(self, mod_name: str) -> list[str]:
        return [
            cid
            for cid in self._token_to_cmds.get(mod_name, ())
            if cid in ui_commands.WHEEL_MODE_CMD_MAP
        ]

    def _start_hold_key(self, cmd_id: str, key_code: int, scan_code: int = 0) -> None:
        self._stop_key_hold(flush_seek=False)
        self._hold_cmd_id = cmd_id
        self._hold_key_code = key_code
        self._hold_scan_code = int(scan_code or 0)
        self._hold_fired = False
        delta = -1 if cmd_id == "step_prev" else +1
        self._step_single(delta, seek=True)
        self._hold_delay_timer.start()

    def _start_key_repeat(self) -> None:
        if self._hold_cmd_id is None or self._cleaned_up:
            return
        self._hold_fired = True
        self.session._key_hold_active = True
        self._hold_preview_timer.start()
        self._on_repeat_tick()
        speed = int(self.settings.get_params().get("key_repeat_speed", 30))
        interval = max(16, int(1000 / max(1, min(120, speed))))
        self._hold_repeat_timer.start(interval)

    def _on_repeat_tick(self) -> None:
        if self._hold_cmd_id is None or self._cleaned_up:
            return
        delta = -1 if self._hold_cmd_id == "step_prev" else +1
        self._step_single(delta, seek=False)

    def _on_hold_preview_tick(self) -> None:
        if self._hold_cmd_id is None or self._cleaned_up:
            return
        self.session.seek_preview_only()

    def _stop_key_hold(self, *, flush_seek: bool) -> None:
        self._hold_delay_timer.stop()
        self._hold_repeat_timer.stop()
        self._hold_preview_timer.stop()
        fired = self._hold_fired
        self._hold_cmd_id = None
        self._hold_key_code = None
        self._hold_scan_code = 0
        self._hold_fired = False
        self.session._key_hold_active = False
        if flush_seek and fired:
            self.session.flush_frame_queue()
            self.session.seek_preview_only()

    def _on_timeline_wheel_mode_selected(self, mode: str) -> None:
        self.set_wheel_mode(mode, persist=True)

    def set_wheel_mode(self, mode: str | None, *, persist: bool = True) -> str:
        avail = ui_commands.active_wheel_modes(self._bindings, self._visible_ids)
        if not avail:
            norm = "none"
        elif mode in avail:
            norm = str(mode)
        else:
            norm = _resolve_hook("_home_wheel_mode", _home_wheel_mode, "qt_ui.main_window.helpers")(avail)
        self._wheel_mode = norm
        if persist:
            self._wheel_mode_pref = None if norm == "none" else norm
        self.timeline.set_wheel_mode(norm)
        self._sync_wheel_ui()
        if persist and not self._loading_ui and norm != "none":
            ui_prefs.update_ui_prefs(wheel_mode=norm)
        return norm

    def toggle_wheel_mode(self, target: str = "step") -> str:
        avail = ui_commands.active_wheel_modes(self._bindings, self._visible_ids)
        if not avail:
            return self.set_wheel_mode("none", persist=False)
        if target == "zoom":
            nxt = "zoom" if "zoom" in avail else avail[0]
        elif target in ("step", "pause"):
            if target not in avail:
                return self._wheel_mode
            if self._wheel_mode == target and "zoom" in avail:
                nxt = "zoom"
            else:
                nxt = target
        else:
            nxt = _resolve_hook("_home_wheel_mode", _home_wheel_mode, "qt_ui.main_window.helpers")(avail)
        return self.set_wheel_mode(nxt, persist=True)
