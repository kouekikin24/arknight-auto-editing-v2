# qt_ui/settings_panel/tab_match_pause.py —— 识别阈值页（Tab 2）与暂停/回正页（Tab 3）

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QIntValidator
from PySide6.QtWidgets import (
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from editor_session import jitter_effective_state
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
    """识别阈值页（Tab 2）与暂停/回正处理页（Tab 3）。"""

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
        self.pause_scroll, content, lay = self._wrap_tab_scroll(tab, spacing=6, margins=(2, 2, 4, 4))
        muted = self._palette.get("muted_fg", "#A4A4AE")
        fg = self._palette.get("fg", "#F2F2F2")
        dpr = max(1.0, float(self.devicePixelRatioF()))
        mk_ico = _resolve_hook("vector_icon", vector_icon)

        def _mk_nav_row(
            prev_txt: str, next_txt: str, on_prev, on_next, on_jump
        ) -> tuple[QHBoxLayout, QPushButton, QLineEdit, QLabel, QLabel, QPushButton]:
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(4)
            btn_p = QPushButton(prev_txt)
            btn_p.setProperty("role", "subtleOutlined")
            btn_p.setIcon(mk_ico("prev", muted, 10, dpr=dpr))
            btn_p.setMinimumWidth(0)
            btn_p.clicked.connect(on_prev)
            inp = QLineEdit()
            inp.setProperty("jumpInput", True)
            inp.setFixedWidth(40)
            inp.setAlignment(Qt.AlignmentFlag.AlignCenter)
            inp.setValidator(QIntValidator(1, 99999, self))
            inp.returnPressed.connect(on_jump)
            lbl_s = _mk_label("/", muted=True, monospace=True)
            lbl_t = _mk_label(" 0", muted=True, monospace=True)
            btn_n = QPushButton(next_txt)
            btn_n.setProperty("role", "subtleOutlined")
            btn_n.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
            btn_n.setIcon(mk_ico("next", muted, 10, dpr=dpr))
            btn_n.setMinimumWidth(0)
            btn_n.clicked.connect(on_next)
            row.addWidget(btn_p, 1)
            row.addWidget(inp, 0)
            row.addWidget(lbl_s, 0)
            row.addWidget(lbl_t, 0)
            row.addWidget(btn_n, 1)
            return row, btn_p, inp, lbl_s, lbl_t, btn_n

        lay.addWidget(_mk_sec_header("暂停导航与单段处理", content, first=True))
        sel_card, sel_lay = _mk_card(content, (8, 7, 8, 7))
        sel_lay.setSpacing(5)
        (
            p_nav_row,
            self.btn_prev_pause,
            self.inp_pause_jump,
            self.lbl_pause_slash,
            self.lbl_pause_total,
            self.btn_next_pause,
        ) = _mk_nav_row(
            "上一暂停",
            "下一暂停",
            self.prev_pause_requested.emit,
            self.next_pause_requested.emit,
            self._on_pause_jump_entered,
        )
        sel_lay.addLayout(p_nav_row)
        sel_lay.addWidget(_mk_hline())
        self.lbl_selected_pause = _mk_label(
            "未选中暂停段（点击时间轴或用上方按钮切换）",
            muted=True,
            wrap=True,
            rich=True,
            align=Qt.AlignmentFlag.AlignCenter,
        )
        sel_lay.addWidget(self.lbl_selected_pause)

        sel_btn_row = QHBoxLayout()
        sel_btn_row.setSpacing(5)
        self.btn_keep_sel = QPushButton("保留")
        self.btn_keep_sel.clicked.connect(lambda: self._on_single_pause("keep"))
        self.btn_auto_sel = QPushButton("按设置裁剪")
        self.btn_auto_sel.clicked.connect(lambda: self._on_single_pause("auto"))
        self.btn_all_sel = QPushButton("裁剪")
        self.btn_all_sel.clicked.connect(lambda: self._on_single_pause("all"))
        for b, tone in (
            (self.btn_keep_sel, "pause_keep"),
            (self.btn_auto_sel, "pause_cut"),
            (self.btn_all_sel, "pause_cut"),
        ):
            b.setProperty("pauseModeBtn", True)
            b.setProperty("tone", tone)
            b.setProperty("active", "false")
            b.setMinimumWidth(0)
            sel_btn_row.addWidget(b, 1)
        sel_lay.addLayout(sel_btn_row)
        self._update_single_buttons(False)
        lay.addWidget(sel_card)

        lay.addWidget(_mk_sec_header("回正导航与单段处理", content))
        j_card, j_lay = _mk_card(content, (8, 7, 8, 7))
        j_lay.setSpacing(5)
        (
            j_nav_row,
            self.btn_prev_jitter,
            self.inp_jitter_jump,
            self.lbl_jitter_slash,
            self.lbl_jitter_total,
            self.btn_next_jitter,
        ) = _mk_nav_row(
            "上一回正",
            "下一回正",
            self.prev_jitter_requested.emit,
            self.next_jitter_requested.emit,
            self._on_jitter_jump_entered,
        )
        j_lay.addLayout(j_nav_row)
        j_lay.addWidget(_mk_hline())
        self.lbl_selected_jitter = _mk_label(
            "未选中回正段（开启「分析时标记回正」后可用）",
            muted=True,
            wrap=True,
            rich=True,
            align=Qt.AlignmentFlag.AlignCenter,
        )
        j_lay.addWidget(self.lbl_selected_jitter)

        j_btn_row = QHBoxLayout()
        j_btn_row.setSpacing(5)
        self.btn_jitter_keep_sel = QPushButton("保留")
        self.btn_jitter_keep_sel.clicked.connect(lambda: self._on_single_jitter("keep"))
        self.btn_jitter_cut_sel = QPushButton("裁剪")
        self.btn_jitter_cut_sel.clicked.connect(lambda: self._on_single_jitter("cut"))
        for b, tone in (
            (self.btn_jitter_keep_sel, "jitter_keep"),
            (self.btn_jitter_cut_sel, "jitter_cut"),
        ):
            b.setProperty("pauseModeBtn", True)
            b.setProperty("tone", tone)
            b.setProperty("active", "false")
            b.setMinimumWidth(0)
            j_btn_row.addWidget(b, 1)
        j_lay.addLayout(j_btn_row)
        self._update_single_jitter_buttons(False)
        self._sync_jitter_nav_enabled()
        lay.addWidget(j_card)

        p_card, p_lay = _mk_card(content, (8, 6, 8, 6))
        p_lay.setSpacing(4)
        p_hdr = QHBoxLayout()
        p_hdr.setContentsMargins(0, 0, 0, 0)
        p_hdr.setSpacing(6)
        self.btn_toggle_pause_params = QPushButton("暂停动作检测参数")
        self.btn_toggle_pause_params.setProperty("scTitleGhost", True)
        self.btn_toggle_pause_params.setIcon(mk_ico("chev_right", fg, 11, dpr=dpr))
        self.btn_toggle_pause_params.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_toggle_pause_params.clicked.connect(self._toggle_pause_params)
        p_hdr.addWidget(self.btn_toggle_pause_params)
        p_hdr.addStretch(1)
        self.lbl_pause_params_summary = _mk_label("0.10s · 2.0 · 4.0", muted=True, monospace=True)
        p_hdr.addWidget(self.lbl_pause_params_summary)
        p_lay.addLayout(p_hdr)

        self._pause_params_body = QWidget(p_card)
        pb_lay = QVBoxLayout(self._pause_params_body)
        pb_lay.setContentsMargins(0, 2, 0, 0)
        pb_lay.setSpacing(3)
        pb_lay.addWidget(_mk_hline())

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

        for sp in (self.still_time_thresh_spin, self.motion_thresh_spin, self.boundary_thresh_spin):
            sp.valueChanged.connect(lambda _v: self._update_pause_params_summary())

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
                pb_lay.addWidget(_mk_hline())
            pb_lay.addWidget(_mk_form_row(lbl_w, sp))
        self._pause_params_body.setVisible(self._pause_params_open)
        p_lay.addWidget(self._pause_params_body)
        lay.addWidget(p_card)

        self._build_pause_batch_section(content, lay)
        lay.addStretch(1)

    def _build_pause_batch_section(self, content: QWidget, lay: QVBoxLayout) -> None:
        lay.addWidget(_mk_sec_header("批量应用", content))

        def _mk_batch_hdr(
            color: str, title: str, right_lbl: QLabel, *, dark_swatch: bool = False
        ) -> tuple[QHBoxLayout, QFrame]:
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(6)
            sw = QFrame()
            sw.setFixedSize(10, 10)
            if not dark_swatch:
                sw.setStyleSheet(f"background-color: {color}; border-radius: 2px;")
            row.addWidget(sw, 0, Qt.AlignmentFlag.AlignVCenter)
            row.addWidget(_mk_label(title, bold=True), 0, Qt.AlignmentFlag.AlignVCenter)
            right_lbl.setMinimumWidth(0)
            right_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            row.addWidget(right_lbl, 1)
            return row, sw

        bp_card, bp_lay = _mk_card(content, (8, 7, 8, 7))
        bp_lay.setSpacing(5)
        self.batch_count_lbl = _mk_label(
            "共 0 处 · 自动 0 / 保留 0 / 裁剪 0",
            muted=True,
            align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )
        bp_hdr, self._pause_batch_swatch = _mk_batch_hdr("#443300", "暂停", self.batch_count_lbl, dark_swatch=True)
        self._sync_pause_swatch_style()
        bp_lay.addLayout(bp_hdr)
        bp_row = QHBoxLayout()
        bp_row.setSpacing(5)
        self.apply_pause_btn_keep = QPushButton("全部保留")
        self.apply_pause_btn_keep.clicked.connect(lambda: self._on_apply_pause("keep"))
        self.apply_pause_btn_auto = QPushButton("按设置裁剪")
        self.apply_pause_btn_auto.clicked.connect(lambda: self._on_apply_pause("auto"))
        self.apply_pause_btn_all = QPushButton("全部裁剪")
        self.apply_pause_btn_all.clicked.connect(lambda: self._on_apply_pause("all"))
        for b, tone in (
            (self.apply_pause_btn_keep, "pause_keep"),
            (self.apply_pause_btn_auto, "pause_cut"),
            (self.apply_pause_btn_all, "pause_cut"),
        ):
            b.setProperty("pauseModeBtn", True)
            b.setProperty("tone", tone)
            b.setProperty("active", "false")
            b.setMinimumWidth(0)
            bp_row.addWidget(b, 1)
        bp_lay.addLayout(bp_row)
        lay.addWidget(bp_card)

        bj_card, bj_lay = _mk_card(content, (8, 7, 8, 7))
        bj_lay.setSpacing(5)
        self.batch_jitter_count_lbl = _mk_label(
            "共 0 处 · 保留 0 / 裁剪 0",
            muted=True,
            align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )
        bj_hdr, _ = _mk_batch_hdr("#FF872B", "回正", self.batch_jitter_count_lbl)
        bj_lay.addLayout(bj_hdr)
        bj_row = QHBoxLayout()
        bj_row.setSpacing(5)
        self.apply_jitter_btn_keep = QPushButton("全部保留")
        self.apply_jitter_btn_keep.clicked.connect(lambda: self._on_apply_jitter("keep"))
        self.apply_jitter_btn_cut = QPushButton("全部裁剪")
        self.apply_jitter_btn_cut.clicked.connect(lambda: self._on_apply_jitter("cut"))
        for b, tone in (
            (self.apply_jitter_btn_keep, "jitter_keep"),
            (self.apply_jitter_btn_cut, "jitter_cut"),
        ):
            b.setProperty("pauseModeBtn", True)
            b.setProperty("tone", tone)
            b.setProperty("active", "false")
            b.setMinimumWidth(0)
            bj_row.addWidget(b, 1)
        bj_lay.addLayout(bj_row)
        lay.addWidget(bj_card)

        b02_card, b02_lay = _mk_card(content, (8, 7, 8, 7))
        b02_lay.setSpacing(5)
        self.batch_02x_state_lbl = _mk_label(
            "当前：按设置加速 (10×)",
            muted=True,
            align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )
        b02_hdr, _ = _mk_batch_hdr("#3CB371", "0.2×", self.batch_02x_state_lbl)
        b02_lay.addLayout(b02_hdr)
        b02_row = QHBoxLayout()
        b02_row.setSpacing(5)
        self.btn_02x_keep = QPushButton("全部保留")
        self.btn_02x_keep.clicked.connect(lambda: self.set_02x_mode("keep"))
        self.btn_02x_speedup = QPushButton("按设置加速")
        self.btn_02x_speedup.clicked.connect(lambda: self.set_02x_mode("speedup"))
        self.btn_02x_cut = QPushButton("全部裁剪")
        self.btn_02x_cut.clicked.connect(lambda: self.set_02x_mode("cut"))
        for b, tone in (
            (self.btn_02x_keep, "green"),
            (self.btn_02x_speedup, "green"),
            (self.btn_02x_cut, "pause_cut"),
        ):
            b.setProperty("pauseModeBtn", True)
            b.setProperty("tone", tone)
            b.setProperty("active", "false")
            b.setMinimumWidth(0)
            b02_row.addWidget(b, 1)
        b02_lay.addLayout(b02_row)
        lay.addWidget(b02_card)
        self._sync_02x_batch_ui()

    def _sync_pause_swatch_style(self) -> None:
        if not hasattr(self, "_pause_batch_swatch"):
            return
        bd = "rgba(68, 51, 0, 120)" if self._palette.get("mode") == "light" else "rgba(255, 213, 79, 115)"
        self._pause_batch_swatch.setStyleSheet(
            f"background-color: #443300; border: 1px solid {bd}; border-radius: 2px;"
        )

    def _toggle_pause_params(self) -> None:
        self._pause_params_open = not self._pause_params_open
        self._pause_params_body.setVisible(self._pause_params_open)
        fg = self._palette.get("fg", "#F2F2F2")
        dpr = max(1.0, float(self.devicePixelRatioF()))
        self.btn_toggle_pause_params.setIcon(
            _resolve_hook("vector_icon", vector_icon)(
                "chev_down" if self._pause_params_open else "chev_right", fg, 11, dpr=dpr
            )
        )

    def _update_pause_params_summary(self) -> None:
        if self._closing or not hasattr(self, "lbl_pause_params_summary"):
            return
        st = self.still_time_thresh_spin.value()
        mt = self.motion_thresh_spin.value()
        bt = self.boundary_thresh_spin.value()
        self.lbl_pause_params_summary.setText(f"{st:.2f}s · {mt:.1f} · {bt:.1f}")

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
            name_map = {"keep": "保留", "auto": "按设置裁剪", "all": "裁剪"}
            idx_text = f"第 {ord_idx} 处" if ord_idx is not None else f"ID {self.selected_pause_id}"
            span = f"{start_str} – {end_str}" if (start_str and end_str) else "--:-- – --:--"
            self.lbl_selected_pause.setText(f"<b>{idx_text}</b> · {span} · {name_map.get(mode_str, mode_str)}")
        else:
            self.lbl_selected_pause.setText("未选中暂停段（点击时间轴或用上方按钮切换）")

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

    def _on_pause_jump_entered(self) -> None:
        raw = self.inp_pause_jump.text().strip()
        self.jump_pause_requested.emit(int(raw) if (raw.isascii() and raw.isdigit()) else -1)

    def _on_jitter_jump_entered(self) -> None:
        raw = self.inp_jitter_jump.text().strip()
        self.jump_jitter_requested.emit(int(raw) if (raw.isascii() and raw.isdigit()) else -1)

    def sync_pause_nav(self, total: int, ord_idx: int | None) -> None:
        self.lbl_pause_total.setText(f" {max(0, int(total))}")
        if not self.inp_pause_jump.hasFocus():
            self.inp_pause_jump.setText(str(ord_idx) if ord_idx is not None else "")

    def sync_jitter_nav(self, total: int, ord_idx: int | None) -> None:
        self._jitter_total_count = max(0, int(total))
        self.lbl_jitter_total.setText(f" {self._jitter_total_count}")
        if not self.inp_jitter_jump.hasFocus():
            self.inp_jitter_jump.setText(str(ord_idx) if ord_idx is not None else "")
        self._sync_jitter_nav_enabled()

    def _sync_jitter_nav_enabled(self) -> None:
        if self._closing or not hasattr(self, "btn_prev_jitter"):
            return
        locked = bool(self._export_running or self._seg_export_running)
        can_nav = (not locked) and (self._jitter_total_count > 0)
        self.btn_prev_jitter.setEnabled(can_nav)
        self.btn_next_jitter.setEnabled(can_nav)
        self.inp_jitter_jump.setEnabled(can_nav)

    def _update_single_jitter_buttons(
        self,
        enabled: bool = True,
        mode_str: str = "",
        *,
        ord_idx: int | None = None,
        start_str: str = "",
        frames: int = 0,
        review: bool = False,
        cut_frames: int | None = None,
    ) -> None:
        for m, b in (("keep", self.btn_jitter_keep_sel), ("cut", self.btn_jitter_cut_sel)):
            b.setEnabled(bool(enabled))
            b.setProperty("active", "true" if (enabled and mode_str == m) else "false")
            repolish(b)
        if enabled:
            if mode_str == "partial" and frames > 0 and cut_frames is not None:
                mode_label = f"手柄微调 (裁 {int(cut_frames)}/{int(frames)} 帧)"
            else:
                mode_label = {"keep": "保留", "cut": "裁剪", "partial": "手柄微调"}.get(mode_str, mode_str)
            idx_text = f"第 {ord_idx} 处" if ord_idx is not None else f"ID {self.selected_jitter_id}"
            pos_text = start_str or "--:--"
            tail = " · 末尾未稳" if review else ""
            f_text = f" · {int(frames)} 帧" if frames > 0 else ""
            self.lbl_selected_jitter.setText(
                f"<b>{idx_text}</b> · {pos_text}{f_text} · {mode_label}{tail}"
            )
        elif self._jitter_total_count > 0:
            self.lbl_selected_jitter.setText("未选中回正段（点击橙条或用上方按钮切换）")
        else:
            self.lbl_selected_jitter.setText("未选中回正段（开启「分析时标记回正」后可用）")

    def set_selected_jitter(
        self,
        seg_id: int | None,
        mode_str: str = "",
        *,
        ord_idx: int | None = None,
        start_str: str = "",
        frames: int = 0,
        review: bool = False,
        cut_frames: int | None = None,
    ) -> None:
        self.selected_jitter_id = seg_id
        self._update_single_jitter_buttons(
            seg_id is not None,
            mode_str,
            ord_idx=ord_idx,
            start_str=start_str,
            frames=frames,
            review=review,
            cut_frames=cut_frames,
        )

    def _on_single_jitter(self, mode: str) -> None:
        if self.selected_jitter_id is None:
            return
        self.single_jitter_requested.emit(int(self.selected_jitter_id), mode)
        if callable(self.single_jitter_callback):
            self.single_jitter_callback(self.selected_jitter_id, mode)

    def _on_apply_jitter(self, mode: str) -> None:
        self.apply_jitter_requested.emit(mode)
        if callable(self.apply_jitter_callback):
            self.apply_jitter_callback(mode)

    def _sync_batch_pause_active(self, active_mode: str = "") -> None:
        for m, b in (
            ("keep", self.apply_pause_btn_keep),
            ("auto", self.apply_pause_btn_auto),
            ("all", self.apply_pause_btn_all),
        ):
            want = "true" if active_mode == m else "false"
            if b.property("active") != want:
                b.setProperty("active", want)
                repolish(b)

    def _sync_batch_jitter_active(self, active_mode: str = "") -> None:
        for m, b in (
            ("keep", self.apply_jitter_btn_keep),
            ("cut", self.apply_jitter_btn_cut),
        ):
            want = "true" if active_mode == m else "false"
            if b.property("active") != want:
                b.setProperty("active", want)
                repolish(b)

    @staticmethod
    def _jitter_item_mode(
        seg: dict[str, Any],
        clip_segments: list[dict[str, Any]] | None,
    ) -> str:
        eff_mode, _, _ = jitter_effective_state(seg, clip_segments)
        return eff_mode

    def update_pause_counts(self, pauses: list[dict[str, Any]] | None) -> None:
        if not pauses:
            self.batch_count_lbl.setText("共 0 处 · 自动 0 / 保留 0 / 裁剪 0")
            self._sync_batch_pause_active("")
            return
        total = len(pauses)
        n_keep = sum(1 for s in pauses if s.get("mode") == "keep")
        n_auto = sum(1 for s in pauses if s.get("mode", "auto") == "auto")
        n_all = sum(1 for s in pauses if s.get("mode") == "all")
        self.batch_count_lbl.setText(f"共 {total} 处 · 自动 {n_auto} / 保留 {n_keep} / 裁剪 {n_all}")
        if n_keep == total:
            active_mode = "keep"
        elif n_all == total:
            active_mode = "all"
        elif n_keep == 0 and n_auto > 0 and all(s.get("edit_source", "auto") == "auto" for s in pauses):
            active_mode = "auto"
        else:
            active_mode = ""
        self._sync_batch_pause_active(active_mode)

    def update_jitter_counts(
        self,
        jitters: list[dict[str, Any]] | None,
        clip_segments: list[dict[str, Any]] | None = None,
    ) -> None:
        items = jitters if isinstance(jitters, list) else []
        self._jitter_total_count = len(items)
        self._sync_jitter_nav_enabled()
        if not items:
            self.batch_jitter_count_lbl.setText("共 0 处 · 保留 0 / 裁剪 0")
            self._sync_batch_jitter_active("")
            if self.selected_jitter_id is None:
                self._update_single_jitter_buttons(False)
            return
        total = len(items)
        modes = [self._jitter_item_mode(s, clip_segments) for s in items]
        n_keep = sum(1 for m in modes if m == "keep")
        n_cut = sum(1 for m in modes if m == "cut")
        n_partial = total - n_keep - n_cut
        if n_partial > 0:
            self.batch_jitter_count_lbl.setText(
                f"共 {total} 处 · 保留 {n_keep} / 裁剪 {n_cut} / 微调 {n_partial}"
            )
            active_mode = ""
        else:
            self.batch_jitter_count_lbl.setText(f"共 {total} 处 · 保留 {n_keep} / 裁剪 {n_cut}")
            active_mode = "keep" if n_keep == total else ("cut" if n_cut == total else "")
        self._sync_batch_jitter_active(active_mode)
        if self.selected_jitter_id is None:
            self._update_single_jitter_buttons(False)

    def get_02x_mode(self) -> str:
        if self._cut_02x:
            return "cut"
        if hasattr(self, "speedup_02x_chk") and self.speedup_02x_chk.isChecked():
            return "speedup"
        return "keep"

    def set_02x_mode(self, mode: str, *, notify: bool = True) -> None:
        norm = mode if mode in ("keep", "speedup", "cut") else "keep"
        prev = self.get_02x_mode()
        self._cut_02x = norm == "cut"
        want_speedup = norm == "speedup"
        if hasattr(self, "speedup_02x_chk") and self.speedup_02x_chk.isChecked() != want_speedup:
            self.speedup_02x_chk.blockSignals(True)
            self.speedup_02x_chk.setChecked(want_speedup)
            self.speedup_02x_chk.blockSignals(False)
        self._sync_speedup_02x_state()
        if notify and not self._loading_prefs and not self._closing and norm != prev:
            self._on_pref_changed("cut_02x")

    def _sync_02x_batch_ui(self) -> None:
        if self._closing or not hasattr(self, "btn_02x_keep"):
            return
        mode = self.get_02x_mode()
        for m, b in (
            ("keep", self.btn_02x_keep),
            ("speedup", self.btn_02x_speedup),
            ("cut", self.btn_02x_cut),
        ):
            b.setProperty("active", "true" if mode == m else "false")
            repolish(b)
        factor = int(self.speedup_02x_factor_spin.value()) if hasattr(self, "speedup_02x_factor_spin") else 10
        if mode == "cut":
            self.batch_02x_state_lbl.setText("当前：全部裁剪")
        elif mode == "speedup":
            self.batch_02x_state_lbl.setText(f"当前：按设置加速 ({factor}×)")
        else:
            self.batch_02x_state_lbl.setText("当前：全部保留")
