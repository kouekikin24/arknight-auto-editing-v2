# qt_ui/settings_panel/tab_match_pause.py —— 识别阈值页（Tab 2）与暂停处理页（Tab 3）

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from qt_ui.theme import make_selectable, repolish, vector_icon, vector_svg_data_uri

from .helpers import (
    _mk_card,
    _mk_form_row,
    _mk_hline,
    _mk_label,
    _mk_sec_header,
    _mk_spin_82,
    _resolve_hook,
)


class _MatchPauseTabMixin:
    """识别阈值页（Tab 2）与暂停处理页（Tab 3）。"""

    def _build_match(self, tab: QWidget) -> None:
        self.match_scroll, content, lay = self._wrap_tab_scroll(tab, spacing=5, margins=(2, 2, 4, 4))

        lay.addWidget(_mk_sec_header("模板匹配阈值（0.10 – 1.00，越高越严格）", content, first=True))
        c1, c1_lay = _mk_card(content, (6, 6, 6, 6))
        c1_lay.setSpacing(3)

        def _mk_thr(val: float) -> QDoubleSpinBox:
            sp = QDoubleSpinBox()
            sp.setRange(0.10, 1.00)
            sp.setSingleStep(0.01)
            sp.setDecimals(2)
            sp.setValue(val)
            return _mk_spin_82(sp)

        self.thr_1x_spin = _mk_thr(0.70)
        self.thr_2x_spin = _mk_thr(0.70)
        self.thr_02x_spin = _mk_thr(0.70)
        self.thr_pause_spin = _mk_thr(0.70)
        self.thr_battle_triangle_spin = _mk_thr(0.70)
        self.thr_battle_bars_spin = _mk_thr(0.55)

        for idx, (txt, sp) in enumerate((
            ("1× 阈值", self.thr_1x_spin),
            ("2× 阈值", self.thr_2x_spin),
            ("0.2× 阈值", self.thr_02x_spin),
            ("USE 字母阈值", self.thr_pause_spin),
        )):
            if idx > 0:
                c1_lay.addWidget(_mk_hline())
            c1_lay.addWidget(_mk_form_row(txt, sp))

        fg = self._palette.get("fg", "#F2F2F2")
        dpr = max(1.0, float(self.devicePixelRatioF()))
        c1_lay.addWidget(_mk_hline())
        tri_w = QWidget()
        tri_l = QHBoxLayout(tri_w)
        tri_l.setContentsMargins(0, 0, 0, 0)
        tri_l.setSpacing(5)
        self._tri_icon_lbl = QLabel()
        make_selectable(self._tri_icon_lbl)
        self._tri_icon_lbl.setPixmap(_resolve_hook("vector_icon", vector_icon)("tri", fg, 11, dpr=dpr).pixmap(QSize(11, 11), dpr))
        tri_l.addWidget(self._tri_icon_lbl)
        tri_l.addWidget(_mk_label("图标阈值"))
        c1_lay.addWidget(_mk_form_row(tri_w, self.thr_battle_triangle_spin))

        c1_lay.addWidget(_mk_hline())
        bars_w = QWidget()
        bars_l = QHBoxLayout(bars_w)
        bars_l.setContentsMargins(0, 0, 0, 0)
        bars_l.setSpacing(5)
        self._bars_icon_lbl = QLabel()
        make_selectable(self._bars_icon_lbl)
        self._bars_icon_lbl.setPixmap(_resolve_hook("vector_icon", vector_icon)("bars", fg, 11, dpr=dpr).pixmap(QSize(11, 11), dpr))
        bars_l.addWidget(self._bars_icon_lbl)
        bars_l.addWidget(_mk_label("图标阈值"))
        c1_lay.addWidget(_mk_form_row(bars_w, self.thr_battle_bars_spin))
        lay.addWidget(c1)

        lay.addWidget(_mk_sec_header("判定逻辑与调参影响（重新分析生效）", content))
        c2, c2_lay = _mk_card(content, (10, 9, 10, 9))
        c2_lay.setSpacing(6)

        def _mk_badge(label_txt: str, icon_kind: str | None = None) -> tuple[QFrame, QLabel | None]:
            badge = QFrame(c2)
            badge.setProperty("mBadge", True)
            badge.setMinimumWidth(48)
            badge.setFixedHeight(20)
            bl = QHBoxLayout(badge)
            bl.setContentsMargins(5, 0, 5, 0)
            bl.setSpacing(2)
            bl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            ico_lbl: QLabel | None = None
            if icon_kind is not None:
                ico_lbl = QLabel(badge)
                make_selectable(ico_lbl)
                ico_lbl.setPixmap(_resolve_hook("vector_icon", vector_icon)(icon_kind, fg, 11, dpr=dpr).pixmap(QSize(11, 11), dpr))
                bl.addWidget(ico_lbl)
            txt_lbl = _mk_label(label_txt)
            tf = txt_lbl.font()
            tf.setPointSize(9)
            txt_lbl.setFont(tf)
            bl.addWidget(txt_lbl)
            return badge, ico_lbl

        def _mk_m_row(badge_w: QFrame) -> tuple[QHBoxLayout, QLabel]:
            r = QHBoxLayout()
            r.setContentsMargins(0, 0, 0, 0)
            r.setSpacing(7)
            r.addWidget(badge_w, 0, Qt.AlignmentFlag.AlignTop)
            desc = _mk_label("", muted=True, wrap=True, rich=True)
            df = desc.font()
            df.setPointSize(9)
            desc.setFont(df)
            r.addWidget(desc, 1)
            return r, desc

        g1 = _mk_label("倍速匹配（非暂停帧生效）")
        g1.setProperty("mGrp", "true")
        c2_lay.addWidget(g1)

        b_12, _ = _mk_badge("1× / 2×")
        r_12, self._match_desc_12x = _mk_m_row(b_12)
        c2_lay.addLayout(r_12)

        b_02, _ = _mk_badge("0.2×")
        r_02, self._match_desc_02x = _mk_m_row(b_02)
        c2_lay.addLayout(r_02)

        c2_lay.addWidget(_mk_hline())

        g2 = _mk_label("暂停状态机（16:9 零延迟判定）")
        g2.setProperty("mGrp", "true")
        c2_lay.addWidget(g2)

        b_use, _ = _mk_badge("USE")
        r_use, self._match_desc_use = _mk_m_row(b_use)
        c2_lay.addLayout(r_use)

        b_tri, self._match_badge_tri_ico = _mk_badge("图标", "tri")
        r_tri, self._match_desc_tri = _mk_m_row(b_tri)
        c2_lay.addLayout(r_tri)

        b_bars, self._match_badge_bars_ico = _mk_badge("图标", "bars")
        r_bars, self._match_desc_bars = _mk_m_row(b_bars)
        c2_lay.addLayout(r_bars)

        note_box = QFrame(c2)
        note_box.setProperty("mNote", True)
        note_lay = QVBoxLayout(note_box)
        note_lay.setContentsMargins(8, 6, 8, 6)
        self.match_hint_lbl = _mk_label(
            "回退规则：非 16:9 比例跳过双图标状态机，仅按 USE 字母 ≥ 阈值判定。",
            muted=True,
            wrap=True,
        )
        nf = self.match_hint_lbl.font()
        nf.setPointSize(9)
        self.match_hint_lbl.setFont(nf)
        note_lay.addWidget(self.match_hint_lbl)
        c2_lay.addWidget(note_box)

        self._refresh_match_guide()
        lay.addWidget(c2)
        lay.addStretch(1)

    def _refresh_match_guide(self) -> None:
        if not hasattr(self, "_match_desc_12x"):
            return
        fg = self._palette.get("fg", "#FFFFFF")
        muted = self._palette.get("muted_fg", "#A4A4AE")
        dpr = max(1.0, float(self.devicePixelRatioF()))
        if getattr(self, "_match_badge_tri_ico", None) is not None:
            self._match_badge_tri_ico.setPixmap(_resolve_hook("vector_icon", vector_icon)("tri", fg, 11, dpr=dpr).pixmap(QSize(11, 11), dpr))
        if getattr(self, "_match_badge_bars_ico", None) is not None:
            self._match_badge_bars_ico.setPixmap(_resolve_hook("vector_icon", vector_icon)("bars", fg, 11, dpr=dpr).pixmap(QSize(11, 11), dpr))
        tri_img = f'<img src="{_resolve_hook("vector_svg_data_uri", vector_svg_data_uri)("tri", muted)}" width="11" height="11" alt="▶"/>'
        bars_img = f'<img src="{_resolve_hook("vector_svg_data_uri", vector_svg_data_uri)("bars", muted)}" width="11" height="11" alt="Ⅱ"/>'
        self._match_desc_12x.setText("分数 ≥ 阈值且高于另一倍速即命中，控制加速播放与蓝/紫条。")
        self._match_desc_02x.setText(
            f"复用 {bars_img} 模板：非暂停且未判 1×/2× 时，需 ≥ 阈值且高于 1×/2×；与下方 {bars_img} 阈值完全隔离。"
        )
        self._match_desc_use.setText(f"中央 U/S/E 最高分 ≥ 阈值；进入暂停须同时满足 {tri_img} 命中。")
        self._match_desc_tri.setText(f"命中条件：≥ 阈值且 &gt; {bars_img}；调高抑制亮帧误触发，调低减少漏检。")
        self._match_desc_bars.setText(f"否决条件：暂停中 ≥ 阈值且 ≥ {tri_img} 即否决残影退出；不影响 0.2× 慢放判定。")

    def _build_pause(self, tab: QWidget) -> None:
        self.pause_scroll, content, lay = self._wrap_tab_scroll(tab, spacing=5, margins=(2, 2, 4, 4))

        lay.addWidget(_mk_sec_header("当前选中暂停片段（时间轴左键选中）", content, first=True))
        sel_card, sel_lay = _mk_card(content, (10, 6, 10, 6))
        self.lbl_selected_pause = _mk_label(
            "未选中任何暂停片段（请在时间轴左键点击暂停段）",
            muted=True,
            wrap=True,
            align=Qt.AlignmentFlag.AlignCenter,
        )
        sel_lay.addWidget(self.lbl_selected_pause)

        sel_btn_row = QHBoxLayout()
        sel_btn_row.setSpacing(5)
        self.btn_keep_sel = QPushButton("全部保留")
        self.btn_keep_sel.clicked.connect(lambda: self._on_single_pause("keep"))
        self.btn_auto_sel = QPushButton("按设置裁剪")
        self.btn_auto_sel.clicked.connect(lambda: self._on_single_pause("auto"))
        self.btn_all_sel = QPushButton("全部裁剪")
        self.btn_all_sel.clicked.connect(lambda: self._on_single_pause("all"))
        for b in (self.btn_keep_sel, self.btn_auto_sel, self.btn_all_sel):
            b.setProperty("pauseModeBtn", True)
            b.setProperty("active", "false")
            b.setMinimumWidth(0)
            sel_btn_row.addWidget(b, 1)
        sel_lay.addLayout(sel_btn_row)
        self._update_single_buttons(False)
        lay.addWidget(sel_card)

        lay.addWidget(_mk_sec_header("暂停动作检测参数", content))
        p_card, p_lay = _mk_card(content, (6, 6, 6, 6))
        p_lay.setSpacing(3)
        self.still_time_thresh_spin = _mk_spin_82(QDoubleSpinBox())
        self.still_time_thresh_spin.setRange(0.01, 2.00)
        self.still_time_thresh_spin.setSingleStep(0.05)
        self.still_time_thresh_spin.setDecimals(2)
        self.still_time_thresh_spin.setValue(0.10)

        self.motion_thresh_spin = _mk_spin_82(QDoubleSpinBox())
        self.motion_thresh_spin.setRange(0.1, 50.0)
        self.motion_thresh_spin.setSingleStep(0.5)
        self.motion_thresh_spin.setDecimals(1)
        self.motion_thresh_spin.setValue(2.0)

        self.boundary_thresh_spin = _mk_spin_82(QDoubleSpinBox())
        self.boundary_thresh_spin.setRange(0.0, 50.0)
        self.boundary_thresh_spin.setSingleStep(0.5)
        self.boundary_thresh_spin.setDecimals(1)
        self.boundary_thresh_spin.setValue(4.0)

        no_op_w = QWidget()
        no_op_l = QVBoxLayout(no_op_w)
        no_op_l.setContentsMargins(0, 0, 0, 0)
        no_op_l.setSpacing(1)
        no_op_l.addWidget(_mk_label("无操作阈值"))
        no_op_sub = _mk_label("（前后差异 < 该值全删）", dim=True)
        no_op_sf = no_op_sub.font()
        no_op_sf.setPointSize(9)
        no_op_sub.setFont(no_op_sf)
        no_op_l.addWidget(no_op_sub)

        for idx, (lbl_w, sp) in enumerate((
            ("静止无动作缓冲时长（秒）", self.still_time_thresh_spin),
            ("动作检测灵敏度（差异阈值）", self.motion_thresh_spin),
            (no_op_w, self.boundary_thresh_spin),
        )):
            if idx > 0:
                p_lay.addWidget(_mk_hline())
            p_lay.addWidget(_mk_form_row(lbl_w, sp))
        lay.addWidget(p_card)

        b_hdr = QHBoxLayout()
        b_hdr.setContentsMargins(0, 0, 0, 0)
        b_hdr.setSpacing(6)
        b_hdr.addWidget(_mk_sec_header("批量应用", content, wrap=False), 0)
        self.batch_count_lbl = _mk_label(
            "共 0 处 | 自动 0 / 保留 0 / 全删 0",
            muted=True,
            align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )
        self.batch_count_lbl.setMinimumWidth(0)
        self.batch_count_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        b_hdr.addWidget(self.batch_count_lbl, 1)
        lay.addLayout(b_hdr)

        b_card, b_lay = _mk_card(content, (10, 6, 10, 6))
        self.apply_pause_btn_keep = QPushButton("全部保留")
        self.apply_pause_btn_keep.clicked.connect(lambda: self._on_apply_pause("keep"))
        self.apply_pause_btn_auto = QPushButton("全部按设置裁剪 (Auto)")
        self.apply_pause_btn_auto.clicked.connect(lambda: self._on_apply_pause("auto"))
        self.apply_pause_btn_all = QPushButton("全部裁剪")
        self.apply_pause_btn_all.clicked.connect(lambda: self._on_apply_pause("all"))
        for b in (self.apply_pause_btn_keep, self.apply_pause_btn_auto, self.apply_pause_btn_all):
            b.setProperty("role", "subtle")
            b_lay.addWidget(b)
        lay.addWidget(b_card)
        lay.addStretch(1)
        self._pause_edit_cards = (sel_card, b_card)

    def set_pause_editing_enabled(self, enabled: bool) -> None:
        # 锁定父控件，让选择变化仍能更新按钮状态，解锁时无需重建选区。
        for card in self._pause_edit_cards:
            card.setEnabled(enabled)

    def _update_single_buttons(
        self,
        enabled: bool = True,
        mode_str: str = "",
        *,
        ord_idx: int | None = None,
        start_str: str = "",
        end_str: str = "",
    ) -> None:
        btn_modes = (
            ("keep", self.btn_keep_sel),
            ("auto", self.btn_auto_sel),
            ("all", self.btn_all_sel),
        )
        for m, b in btn_modes:
            b.setEnabled(bool(enabled))
            b.setProperty("active", "true" if (enabled and mode_str == m) else "false")
            repolish(b)
        if enabled:
            name_map = {"keep": "全部保留", "auto": "按设置裁剪", "all": "全部裁剪"}
            idx_text = f"第 {ord_idx} 处" if ord_idx is not None else f"ID {self.selected_pause_id}"
            span = f"{start_str} – {end_str}" if (start_str and end_str) else "--:-- – --:--"
            self.lbl_selected_pause.setText(f"{idx_text} | {span} | 当前：{name_map.get(mode_str, mode_str)}")
        else:
            self.lbl_selected_pause.setText("未选中任何暂停片段（请在时间轴左键点击暂停段）")

    def set_selected_pause(
        self,
        seg_id: int | None,
        mode_str: str = "",
        *,
        ord_idx: int | None = None,
        start_str: str = "",
        end_str: str = "",
    ) -> None:
        self.selected_pause_id = seg_id
        self._update_single_buttons(
            seg_id is not None,
            mode_str,
            ord_idx=ord_idx,
            start_str=start_str,
            end_str=end_str,
        )

    def _on_single_pause(self, mode: str) -> None:
        if self.selected_pause_id is None:
            return
        self.single_pause_requested.emit(int(self.selected_pause_id), mode)
        if callable(self.single_pause_callback):
            self.single_pause_callback(self.selected_pause_id, mode)

    def _on_apply_pause(self, mode: str) -> None:
        self.apply_pause_requested.emit(mode)
        if callable(self.apply_pause_callback):
            self.apply_pause_callback(mode)

    def update_pause_counts(self, pauses: list[dict[str, Any]] | None) -> None:
        if not pauses:
            self.batch_count_lbl.setText("共 0 处 | 自动 0 / 保留 0 / 全删 0")
            return
        total = len(pauses)
        n_keep = sum(1 for s in pauses if s.get("mode") == "keep")
        n_auto = sum(1 for s in pauses if s.get("mode", "auto") == "auto")
        n_all = sum(1 for s in pauses if s.get("mode") == "all")
        self.batch_count_lbl.setText(f"共 {total} 处 | 自动 {n_auto} / 保留 {n_keep} / 全删 {n_all}")
