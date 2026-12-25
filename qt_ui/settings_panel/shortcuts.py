# qt_ui/settings_panel/shortcuts.py —— 快捷键折叠卡、键鼠/四向滚轮录制与芯片编辑

from __future__ import annotations

import contextlib
import copy
from typing import Any

from PySide6.QtCore import QPoint, QTimer, Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QPushButton, QSizePolicy, QVBoxLayout, QWidget

import ui_commands
import ui_prefs
from qt_ui.theme import place_popup_near, repolish, vector_icon

from .controls import ShortcutCaptureWidget, _FlowLayout, _WheelDirBar
from .helpers import _PAUSE_CYCLE_LABELS, _PAUSE_CYCLE_ORDER, _mk_hline, _mk_label, _resolve_hook


class _ShortcutsMixin:
    """快捷键折叠卡、键鼠/四向滚轮录制与芯片编辑。"""

    def _update_shortcut_rows_palette(self, pal: dict[str, str]) -> None:
        muted = pal.get("muted_fg", "#A0A0A0")
        dpr = max(1.0, float(self.devicePixelRatioF()))
        soft_bg = pal.get("accent_soft_bg", "rgba(76, 141, 255, 38)")
        soft_bd = pal.get("accent_soft_border", "rgba(76, 141, 255, 102)")
        menu_btns = getattr(self, "_sc_menu_btns", {})
        menu_icon = _resolve_hook("vector_icon", vector_icon)("chev_down", muted, 10, dpr=dpr)
        for cid, row in getattr(self, "_sc_rows", {}).items():
            if cid == self._sc_highlight_id:
                row.setStyleSheet(
                    f'QFrame[scRow="true"] {{ background-color: {soft_bg}; border: 1px solid {soft_bd}; }}'
                )
            elif row.styleSheet():
                row.setStyleSheet("")
            btn_menu = menu_btns.get(cid)
            if btn_menu is not None:
                btn_menu.setIcon(menu_icon)
            for bar in row.findChildren(_WheelDirBar):
                bar.btn_left.update()
                bar.btn_mid.update()
                bar.btn_right.update()
                bar.update()
            row.update()

    def _set_sc_open(self, expanded: bool, *, persist: bool = False) -> None:
        self._sc_open = bool(expanded)
        self._sc_body.setVisible(self._sc_open)
        fg = self._palette.get("fg", "#F2F2F2")
        self.btn_toggle_sc.setIcon(_resolve_hook("vector_icon", vector_icon)("chev_down" if self._sc_open else "chev_right", fg, 11))
        if persist:
            self._schedule_persist()

    def _toggle_sc_section(self) -> None:
        self._set_sc_open(not self._sc_open, persist=True)
        if self._capture_target is not None:
            self.cancel_capture()

    def get_shortcuts_state(self) -> tuple[dict[str, list[str]], list[str], list[str]]:
        return (
            copy.deepcopy(self._bindings),
            list(self._visible_ids),
            list(self._pause_cycle_modes),
        )

    def get_wheel_directions(self) -> dict[str, str]:
        return dict(self._wheel_directions)

    def set_shortcuts_state(
        self,
        bindings: dict[str, Any] | None = None,
        visible_ids: list[str] | None = None,
        pause_cycle_modes: list[str] | None = None,
        *,
        wheel_directions: dict[str, Any] | None = None,
        emit: bool = False,
    ) -> None:
        self._bindings = ui_commands.resolve_keybindings(bindings)
        self._visible_ids = ui_commands.resolve_visible_ids(visible_ids)
        raw_modes = {str(m).strip() for m in (pause_cycle_modes or ())}
        canon = [m for m in _PAUSE_CYCLE_ORDER if m in raw_modes]
        self._pause_cycle_modes = canon if len(canon) >= 2 else list(ui_prefs.DEFAULT_UI_PREFS["pause_cycle_modes"])
        if wheel_directions is not None:
            self._wheel_directions = ui_commands.resolve_wheel_directions(wheel_directions)
        self._capture_target = None
        self._sc_tip = ""
        self._rebuild_shortcut_rows()
        if emit:
            self._emit_shortcuts_changed()

    def _emit_shortcuts_changed(self) -> None:
        if not self._loading_prefs and not self._closing:
            self.shortcuts_changed.emit(
                copy.deepcopy(self._bindings),
                list(self._visible_ids),
                list(self._pause_cycle_modes),
            )
            self.wheel_directions_changed.emit(dict(self._wheel_directions))
            self._schedule_persist()

    def set_shortcut_device_tab(self, tab: str) -> None:
        norm = "keyboard" if tab == "keyboard" else "mouse"
        if self._sc_tab == norm:
            return
        self._sc_tab = norm
        if self._capture_target is not None:
            self._capture_target = None
        self._rebuild_shortcut_rows()

    def _clear_sc_highlight(self) -> None:
        hid = self._sc_highlight_id
        if hid is None:
            return
        self._sc_highlight_id = None
        if self._closing:
            return
        row = getattr(self, "_sc_rows", {}).get(hid)
        if row is not None:
            with contextlib.suppress(RuntimeError):
                row.setStyleSheet("")
                repolish(row)

    def _scroll_to_sc_row(self, cmd_id: str) -> None:
        if self._closing or not hasattr(self, "basic_scroll"):
            return
        row = getattr(self, "_sc_rows", {}).get(cmd_id)
        if row is not None and row.isVisible():
            self.basic_scroll.ensureWidgetVisible(row, 8, 12)

    def _open_add_sc_menu(self) -> None:
        if not self.add_sc_menu.actions():
            return
        pos = self.btn_add_sc.mapToGlobal(QPoint(0, self.btn_add_sc.height() + 2))
        self.add_sc_menu.popup(pos)

    def add_shortcut_command(self, cmd_id: str) -> bool:
        spec = next((s for s in ui_commands.DEFAULT_COMMANDS if s.id == cmd_id), None)
        if spec is None:
            return False
        if cmd_id not in self._visible_ids:
            self._visible_ids.append(cmd_id)
        if not self._bindings.get(cmd_id):
            self._bindings[cmd_id] = [
                t for t in (ui_commands.normalize_shortcut(x) for x in spec.default_shortcuts) if t
            ]
        self._sc_tab = spec.device_tab
        if not self._sc_open:
            self._set_sc_open(True, persist=False)
        self._sc_tip = ""
        self._sc_highlight_id = cmd_id
        self._sc_highlight_timer.start()
        self._capture_target = (cmd_id, -1) if not self._bindings.get(cmd_id) else None
        self._rebuild_shortcut_rows()
        self._emit_shortcuts_changed()
        QTimer.singleShot(0, self, lambda cid=cmd_id: self._scroll_to_sc_row(cid))
        return True

    def remove_shortcut_command(self, cmd_id: str) -> None:
        self._visible_ids = [x for x in self._visible_ids if x != cmd_id]
        self._bindings[cmd_id] = []
        if self._capture_target and self._capture_target[0] == cmd_id:
            self._capture_target = None
        self._sc_tip = ""
        self._rebuild_shortcut_rows()
        self._emit_shortcuts_changed()

    def reset_shortcut_command(self, cmd_id: str) -> None:
        spec = next((s for s in ui_commands.DEFAULT_COMMANDS if s.id == cmd_id), None)
        if spec is None:
            return
        self._bindings[cmd_id] = [
            t for t in (ui_commands.normalize_shortcut(x) for x in spec.default_shortcuts) if t
        ]
        if cmd_id == "pause_cycle":
            self._pause_cycle_modes = list(ui_prefs.DEFAULT_UI_PREFS["pause_cycle_modes"])
        elif cmd_id in ui_commands.WHEEL_MODE_CMD_MAP:
            wm = ui_commands.WHEEL_MODE_CMD_MAP[cmd_id]
            self._wheel_directions[wm] = "normal"
        self._capture_target = None
        self._sc_tip = ""
        self._rebuild_shortcut_rows()
        self._emit_shortcuts_changed()

    def reset_all_shortcuts(self) -> None:
        self._bindings = ui_commands.resolve_keybindings({})
        self._visible_ids = ui_commands.default_visible_ids()
        self._pause_cycle_modes = list(ui_prefs.DEFAULT_UI_PREFS["pause_cycle_modes"])
        self._wheel_directions = ui_commands.resolve_wheel_directions(None)
        self._capture_target = None
        self._sc_tip = ""
        self._rebuild_shortcut_rows()
        self._emit_shortcuts_changed()

    def toggle_wheel_direction(self, mode: str) -> str:
        if mode not in ui_commands.WHEEL_MODE_ORDER:
            return "normal"
        cur = self._wheel_directions.get(mode, "normal")
        nxt = "normal" if cur == "reversed" else "reversed"
        self._wheel_directions[mode] = nxt
        need_rebuild = (self._capture_target is not None) or bool(self._sc_tip)
        self._capture_target = None
        self._sc_tip = ""
        row = self._sc_rows.get(f"wheel_{mode}")
        bars = row.findChildren(_WheelDirBar) if row is not None else []
        if need_rebuild or not bars:
            self._rebuild_shortcut_rows()
        else:
            for bar in bars:
                bar.set_direction(nxt)
        self._emit_shortcuts_changed()
        return nxt

    def toggle_pause_cycle_mode(self, mode: str) -> bool:
        if mode not in _PAUSE_CYCLE_ORDER:
            return False
        if mode in self._pause_cycle_modes:
            if len(self._pause_cycle_modes) <= 2:
                self._sc_tip = "「暂停切换」至少需保留 2 种模式；若只需单模式触发，请点右上角「+ 添加…」单独添加。"
                self._rebuild_shortcut_rows()
                return False
            self._pause_cycle_modes = [m for m in self._pause_cycle_modes if m != mode]
        else:
            self._pause_cycle_modes = [m for m in _PAUSE_CYCLE_ORDER if m == mode or m in self._pause_cycle_modes]
        self._sc_tip = ""
        self._rebuild_shortcut_rows()
        self._emit_shortcuts_changed()
        return True

    def start_capture(self, cmd_id: str, chip_idx: int = -1) -> None:
        spec = next((s for s in ui_commands.DEFAULT_COMMANDS if s.id == cmd_id), None)
        if spec is not None:
            self._sc_tab = spec.device_tab
        if not self._sc_open:
            self._set_sc_open(True, persist=True)
        self._capture_target = (cmd_id, chip_idx)
        self._sc_tip = ""
        self._rebuild_shortcut_rows()

    def cancel_capture(self) -> None:
        if self._capture_target is not None:
            self._capture_target = None
            self._rebuild_shortcut_rows()

    def _on_capture_rejected(self, reason: str) -> None:
        self._sc_tip = reason
        if hasattr(self, "sc_tip_lbl"):
            self.sc_tip_lbl.setText(self._sc_tip)
            self.sc_tip_lbl.setVisible(bool(self._sc_tip))

    def commit_captured_token(self, cmd_id: str, chip_idx: int, raw_tok: str) -> bool:
        spec = next((s for s in ui_commands.DEFAULT_COMMANDS if s.id == cmd_id), None)
        if spec is None:
            return False
        ok, reason = ui_commands.validate_token_for_command(spec, raw_tok)
        if not ok:
            self._on_capture_rejected(reason)
            return False
        norm = ui_commands.normalize_shortcut(raw_tok)
        cur = list(self._bindings.get(cmd_id) or [])
        if 0 <= chip_idx < len(cur):
            cur[chip_idx] = norm
        elif norm not in cur:
            cur.append(norm)
        dedup: list[str] = []
        for t in cur:
            if t and t not in dedup:
                dedup.append(t)
        self._bindings[cmd_id] = dedup
        self._capture_target = None
        tip = ""
        if spec.input_kind != "mouse_drag" and "Mouse:" in norm:
            base_tok = norm.split("+")[-1]
            if not base_tok.startswith("Mouse:X"):
                tip = "提示：非侧键鼠标绑定仅在时间轴区域生效（侧键 Mouse:X* 全局生效）。"
        elif (
            cmd_id in ui_commands.WHEEL_MODE_CMDS
            and norm in ("Wheel:Up", "Wheel:Down")
            and ui_commands.active_wheel_modes(self._bindings, self._visible_ids)
        ):
            tip = "提示：三态滚轮已启用，裸上下滚轮将优先按当前滚轮模式触发。"
        self._sc_tip = tip
        self._rebuild_shortcut_rows()
        self._emit_shortcuts_changed()
        return True

    def remove_shortcut_chip(self, cmd_id: str, chip_idx: int) -> None:
        cur = list(self._bindings.get(cmd_id) or [])
        if 0 <= chip_idx < len(cur):
            cur.pop(chip_idx)
        self._bindings[cmd_id] = cur
        self._capture_target = None
        self._sc_tip = ""
        self._rebuild_shortcut_rows()
        self._emit_shortcuts_changed()

    def open_row_menu(self, cmd_id: str, anchor: QWidget | None = None) -> QWidget:
        if self._active_sc_popup is not None:
            self._active_sc_popup.close()
            self._active_sc_popup = None
        spec = next(s for s in ui_commands.DEFAULT_COMMANDS if s.id == cmd_id)
        cur = list(self._bindings.get(cmd_id) or [])
        defs = [t for t in (ui_commands.normalize_shortcut(x) for x in spec.default_shortcuts) if t]
        wm_mode = ui_commands.WHEEL_MODE_CMD_MAP.get(cmd_id)
        is_def = (
            cur == defs
            and (
                cmd_id != "pause_cycle"
                or self._pause_cycle_modes == list(ui_prefs.DEFAULT_UI_PREFS["pause_cycle_modes"])
            )
            and (wm_mode is None or self._wheel_directions.get(wm_mode, "normal") == "normal")
        )

        popup = QWidget(
            self,
            Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint | Qt.WindowType.NoDropShadowWindowHint,
        )
        popup.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        popup.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        shell_lay = QVBoxLayout(popup)
        shell_lay.setContentsMargins(0, 0, 0, 0)
        shell_lay.setSpacing(0)

        card = QFrame(popup)
        card.setProperty("scMenu", True)
        shell_lay.addWidget(card)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(5, 5, 5, 5)
        lay.setSpacing(2)

        btn_rst = QPushButton("重置默认", card)
        btn_rst.setProperty("scMenuItem", True)
        rst_col = self._palette.get("disabled_fg", "#777777") if is_def else self._palette.get("fg", "#F2F2F2")
        btn_rst.setIcon(_resolve_hook("vector_icon", vector_icon)("reset", rst_col, 12))
        btn_rst.setEnabled(not is_def)
        btn_rst.clicked.connect(lambda: (popup.close(), self.reset_shortcut_command(cmd_id)))
        lay.addWidget(btn_rst)

        lay.addWidget(_mk_hline())

        btn_del = QPushButton("删除此项", card)
        btn_del.setProperty("scMenuItem", True)
        btn_del.setProperty("danger", "true")
        del_col = self._palette.get("danger_text", "#F47A72")
        btn_del.setIcon(_resolve_hook("vector_icon", vector_icon)("trash", del_col, 12))
        btn_del.clicked.connect(lambda: (popup.close(), self.remove_shortcut_command(cmd_id)))
        lay.addWidget(btn_del)

        def _clear_popup_ref(_obj=None, p: QWidget = popup) -> None:
            if self._active_sc_popup is p:
                self._active_sc_popup = None

        popup.destroyed.connect(_clear_popup_ref)
        self._active_sc_popup = popup
        if anchor is not None:
            _resolve_hook("place_popup_near", place_popup_near)(popup, anchor, prefer="below", align="right", gap=2)
        else:
            popup.adjustSize()
        popup.show()
        return popup

    def _rebuild_shortcut_rows(self) -> None:
        if self._closing or self._rebuilding_sc or not hasattr(self, "_sc_list_lay"):
            return
        self._rebuilding_sc = True
        try:
            old_cap = self._active_capture
            self._active_capture = None
            if old_cap is not None:
                with contextlib.suppress(RuntimeError):
                    old_cap.blockSignals(True)
                    old_cap._stop_mouse_release_wait()
            self._sc_rows: dict[str, QFrame] = {}
            self._sc_menu_btns: dict[str, QPushButton] = {}

            spec_map = {s.id: s for s in ui_commands.DEFAULT_COMMANDS}
            vis_set = set(self._visible_ids)
            m_cnt = sum(1 for cid in self._visible_ids if cid in spec_map and spec_map[cid].device_tab == "mouse")
            k_cnt = sum(1 for cid in self._visible_ids if cid in spec_map and spec_map[cid].device_tab == "keyboard")
            self.btn_sc_tab_mouse.setText(f"鼠标 ({m_cnt})")
            self.btn_sc_tab_kb.setText(f"键盘 ({k_cnt})")
            self.btn_sc_tab_mouse.setProperty("active", "true" if self._sc_tab == "mouse" else "false")
            self.btn_sc_tab_kb.setProperty("active", "true" if self._sc_tab == "keyboard" else "false")
            repolish(self.btn_sc_tab_mouse)
            repolish(self.btn_sc_tab_kb)

            self.add_sc_menu.clear()
            hidden_specs = [s for s in ui_commands.DEFAULT_COMMANDS if s.id not in vis_set]
            for s in hidden_specs:
                tag = "鼠标" if s.device_tab == "mouse" else "键盘"
                act = self.add_sc_menu.addAction(f"[{tag}] {s.label}")
                act.setData(s.id)
                act.triggered.connect(lambda _=False, cid=s.id: self.add_shortcut_command(cid))
            self.btn_add_sc.setEnabled(bool(hidden_specs))

            conflicts = ui_commands.find_conflicts(self._bindings, self._visible_ids)
            if conflicts:
                lines = [
                    f"• 按键冲突 {ui_commands.format_token(tok)}：{' / '.join(spec_map[cid].label for cid in cids if cid in spec_map)}"
                    for tok, cids in conflicts.items()
                ]
                self.sc_conflict_lbl.setText("\n".join(lines))
                self.sc_conflict_box.setVisible(True)
            else:
                self.sc_conflict_box.setVisible(False)

            while self._sc_quick_lay.count():
                qitem = self._sc_quick_lay.takeAt(0)
                qw = qitem.widget()
                if qw is not None:
                    qw.hide()
                    qw.setParent(None)
                    qw.deleteLater()

            if self._capture_target is not None:
                cap_cid, cap_idx = self._capture_target
                cap_spec = spec_map.get(cap_cid)
                if cap_spec and cap_spec.input_kind == "mouse_drag":
                    self.sc_rec_bar.setText("正在录制平移键：请按中键 / 右键 / 任意鼠标侧键，或修饰键+左键（Esc 取消）")
                elif cap_spec and cap_spec.input_kind == "wheel_mode":
                    self.sc_rec_bar.setText("正在录制：可按键盘键、轻按松开 Ctrl/Shift/Alt、鼠键或点下方快捷录入（Esc 取消）")
                else:
                    self.sc_rec_bar.setText("正在录制：请按具体键盘键、滚轮、右键、中键或任意鼠标侧键（Esc 取消）")
                self.sc_rec_bar.setVisible(True)
                if cap_spec and cap_spec.input_kind == "wheel_mode":
                    self._sc_quick_lay.addWidget(_mk_label("快捷录入：", muted=True))
                    quick_items: list[tuple[str, str]] = [("Ctrl", "Ctrl"), ("Shift", "Shift"), ("Alt", "Alt")]
                    if cap_cid == "wheel_zoom":
                        quick_items.append(("滚轮默认", ui_commands.WHEEL_DEFAULT_TOKEN))
                    for lbl, tok in quick_items:
                        qb = QPushButton(lbl, self.sc_quick_bar)
                        qb.setProperty("scCyclePill", "true")
                        qb.setProperty("on", "false")
                        qb.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                        qb.clicked.connect(
                            lambda _=False, a=cap_cid, b=cap_idx, t=tok: self.commit_captured_token(a, b, t)
                        )
                        self._sc_quick_lay.addWidget(qb)
                    self._sc_quick_lay.invalidate()
                    self.sc_quick_bar.updateGeometry()
                    self.sc_quick_bar.setVisible(True)
                else:
                    self.sc_quick_bar.setVisible(False)
            else:
                self.sc_rec_bar.setVisible(False)
                self.sc_quick_bar.setVisible(False)

            self.sc_tip_lbl.setText(self._sc_tip)
            self.sc_tip_lbl.setVisible(bool(self._sc_tip))

            while self._sc_list_lay.count():
                item = self._sc_list_lay.takeAt(0)
                w = item.widget()
                if w is not None:
                    w.hide()
                    w.setParent(None)
                    w.deleteLater()

            if not self._visible_ids:
                self._sc_list_lay.addWidget(_mk_label("已清空全部项，可点右上角「+ 添加 ▾」或「全部重置」", muted=True, wrap=True))
                return

            shown_in_tab = 0
            for cid in self._visible_ids:
                spec = spec_map.get(cid)
                if spec is not None:
                    row_w = self._build_shortcut_row_widget(cid, spec, conflicts)
                    in_tab = spec.device_tab == self._sc_tab
                    row_w.setVisible(in_tab)
                    if in_tab:
                        if shown_in_tab > 0:
                            self._sc_list_lay.addWidget(_mk_hline())
                        shown_in_tab += 1
                    self._sc_rows[cid] = row_w
                    self._sc_list_lay.addWidget(row_w)
            if shown_in_tab == 0:
                tab_name = "鼠标" if self._sc_tab == "mouse" else "键盘"
                self._sc_list_lay.addWidget(_mk_label(f"「{tab_name}」标签暂无绑定项，可点右上角「+ 添加 ▾」添加", muted=True, wrap=True))
        finally:
            self._rebuilding_sc = False

    def _build_shortcut_row_widget(
        self,
        cid: str,
        spec: ui_commands.CommandSpec,
        conflicts: dict[str, list[str]],
    ) -> QFrame:
        row_frame = QFrame(self.sc_list_container)
        row_frame.setProperty("scRow", True)
        if cid == self._sc_highlight_id:
            soft_bg = self._palette.get("accent_soft_bg", "rgba(76, 141, 255, 38)")
            soft_bd = self._palette.get("accent_soft_border", "rgba(76, 141, 255, 102)")
            row_frame.setStyleSheet(
                f'QFrame[scRow="true"] {{ background-color: {soft_bg}; border: 1px solid {soft_bd}; }}'
            )
        row_v = QVBoxLayout(row_frame)
        row_v.setContentsMargins(6, 5, 4, 5)
        row_v.setSpacing(3)

        top_h = QHBoxLayout()
        top_h.setContentsMargins(0, 0, 0, 0)
        top_h.setSpacing(4)
        name_lbl = _mk_label(spec.label)
        name_lbl.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Preferred)
        top_h.addWidget(name_lbl, 0, Qt.AlignmentFlag.AlignTop)

        chips_host = QWidget(row_frame)
        chips_host.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        chips_box = _FlowLayout(chips_host, spacing=3, align_right=True)
        toks = list(self._bindings.get(cid) or [])
        cap_idx = self._capture_target[1] if (self._capture_target and self._capture_target[0] == cid) else None

        def _make_cap(c_id: str, c_idx: int, sp: ui_commands.CommandSpec) -> ShortcutCaptureWidget:
            cap = ShortcutCaptureWidget(sp, chips_host)
            cap.token_captured.connect(lambda tok, a=c_id, b=c_idx: self.commit_captured_token(a, b, tok))
            cap.cancelled.connect(self.cancel_capture)
            cap.rejected.connect(self._on_capture_rejected)
            self._active_capture = cap
            QTimer.singleShot(0, cap, cap.setFocus)
            return cap

        for idx, tok in enumerate(toks):
            if cap_idx == idx:
                chips_box.addWidget(_make_cap(cid, idx, spec))
                continue
            is_bad = tok in conflicts
            chip = QFrame(chips_host)
            chip.setProperty("scChip", True)
            if is_bad:
                chip.setProperty("conflict", "true")
            c_lay = QHBoxLayout(chip)
            c_lay.setContentsMargins(0, 0, 0, 0)
            c_lay.setSpacing(0)
            btn_tok = QPushButton(ui_commands.format_token(tok), chip)
            btn_tok.setProperty("scChipBtn", True)
            if is_bad:
                btn_tok.setProperty("conflict", "true")
            btn_tok.clicked.connect(lambda _=False, a=cid, b=idx: self.start_capture(a, b))
            btn_del = QPushButton("×", chip)
            btn_del.setProperty("scChipDel", True)
            btn_del.clicked.connect(lambda _=False, a=cid, b=idx: self.remove_shortcut_chip(a, b))
            c_lay.addWidget(btn_tok)
            c_lay.addWidget(btn_del)
            chips_box.addWidget(chip)

        if cap_idx == -1:
            chips_box.addWidget(_make_cap(cid, -1, spec))
        elif not toks and cap_idx is None:
            chips_box.addWidget(_mk_label("未绑定", muted=True))

        top_h.addWidget(chips_host, 1)
        btn_add = QPushButton("+", row_frame)
        btn_add.setProperty("scGhost", True)
        btn_add.setToolTip("追加一组绑定")
        btn_add.clicked.connect(lambda _=False, a=cid: self.start_capture(a, -1))
        top_h.addWidget(btn_add, 0, Qt.AlignmentFlag.AlignTop)

        btn_menu = QPushButton("", row_frame)
        btn_menu.setProperty("scGhost", True)
        btn_menu.setIcon(_resolve_hook("vector_icon", vector_icon)("chev_down", self._palette.get("muted_fg", "#A0A0A0"), 10))
        btn_menu.setToolTip("展开重置或删除")
        btn_menu.clicked.connect(lambda _=False, a=cid, anchor=btn_menu: self.open_row_menu(a, anchor))
        self._sc_menu_btns[cid] = btn_menu
        top_h.addWidget(btn_menu, 0, Qt.AlignmentFlag.AlignTop)
        row_v.addLayout(top_h)

        if cid == "pause_cycle":
            bar = QFrame(row_frame)
            bar.setProperty("scCycleBar", True)
            bar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            b_lay = _FlowLayout(bar, spacing=4, align_right=False)
            b_lay.setContentsMargins(8, 1, 0, 1)
            b_lay.addWidget(_mk_label("切换项：", muted=True))
            for m in _PAUSE_CYCLE_ORDER:
                on = m in self._pause_cycle_modes
                pill = QPushButton(_PAUSE_CYCLE_LABELS[m], bar)
                pill.setProperty("scCyclePill", True)
                pill.setProperty("on", "true" if on else "false")
                pill.clicked.connect(lambda _=False, mode=m: self.toggle_pause_cycle_mode(mode))
                b_lay.addWidget(pill)
            row_v.addWidget(bar)
        elif cid == "jitter_toggle":
            bar = QFrame(row_frame)
            bar.setProperty("scCycleBar", True)
            b_lay = QHBoxLayout(bar)
            b_lay.setContentsMargins(8, 1, 0, 1)
            b_lay.setSpacing(4)
            b_lay.addWidget(_mk_label("切换项：保留 ⇄ 裁剪（可与暂停同键）", muted=True, wrap=True), 1)
            row_v.addWidget(bar)
        elif cid in ui_commands.WHEEL_MODE_CMD_MAP:
            wm_mode = ui_commands.WHEEL_MODE_CMD_MAP[cid]
            dir_bar = _WheelDirBar(
                wm_mode,
                self._wheel_directions.get(wm_mode, "normal"),
                row_frame,
            )
            dir_bar.direction_toggled.connect(self.toggle_wheel_direction)
            row_v.addWidget(dir_bar)
        return row_frame
