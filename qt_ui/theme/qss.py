# qt_ui/theme/qss.py —— Win11 Fluent QSS 样式表与 QPalette 构建及缓存

from __future__ import annotations

from typing import Any

from PySide6.QtGui import QColor, QPalette

from .palette import (
    DARK_PALETTE,
    FONT_FAMILY_QSS,
    FONT_POINT_SIZE,
    LIGHT_PALETTE,
    STYLE_METRICS,
    _set_current_palette,
)


_QSS_CACHE: dict[str, str] = {}


_QPALETTE_CACHE: dict[str, QPalette] = {}


def _build_qpalette(pal: dict[str, str]) -> QPalette:
    qp = QPalette()
    bg = QColor(pal["bg"])
    surface = QColor(pal["surface"])
    fg = QColor(pal["fg"])
    muted = QColor(pal["muted_fg"])
    accent = QColor(pal["accent"])
    accent_fg = QColor(pal["accent_fg"])
    disabled_fg = QColor(pal["disabled_fg"])
    disabled_bg = QColor(pal["disabled_bg"])

    qp.setColor(QPalette.ColorRole.Window, bg)
    qp.setColor(QPalette.ColorRole.WindowText, fg)
    qp.setColor(QPalette.ColorRole.Base, surface)
    qp.setColor(QPalette.ColorRole.AlternateBase, QColor(pal["hover_bg"]))
    qp.setColor(QPalette.ColorRole.ToolTipBase, QColor(pal["tooltip_bg"]))
    qp.setColor(QPalette.ColorRole.ToolTipText, QColor(pal["tooltip_fg"]))
    qp.setColor(QPalette.ColorRole.Text, fg)
    qp.setColor(QPalette.ColorRole.Button, QColor(pal["btn_bg"]))
    qp.setColor(QPalette.ColorRole.ButtonText, fg)
    qp.setColor(QPalette.ColorRole.Highlight, accent)
    qp.setColor(QPalette.ColorRole.HighlightedText, accent_fg)
    qp.setColor(QPalette.ColorRole.Link, accent)
    qp.setColor(QPalette.ColorRole.PlaceholderText, muted)
    qp.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, disabled_fg)
    qp.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, disabled_fg)
    qp.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, disabled_fg)
    qp.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Base, disabled_bg)
    qp.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Button, disabled_bg)
    return qp


build_palette = _build_qpalette


def _qss_part_containers(p: dict[str, Any]) -> str:
    return f"""
QWidget {{
    font-family: {FONT_FAMILY_QSS};
    font-size: {FONT_POINT_SIZE}pt;
    color: {p['fg']};
}}
QMainWindow, QDialog {{
    background-color: {p['bg']};
}}
QScrollArea {{
    background-color: transparent;
    border: none;
}}
QFrame[card="true"] {{
    background-color: {p['card_bg']};
    border: {p['bw']}px solid {p['card_border']};
    border-radius: {p['radius_card']};
}}
QFrame[panel="true"] {{
    background-color: {p['surface']};
    border: {p['bw']}px solid {p['card_border']};
    border-radius: {p['r_md']}px;
}}
QFrame[popup="true"] {{
    background-color: {p['raised_bg']};
    border: {p['bw']}px solid {p['raised_border']};
    border-radius: {p['r_pop']}px;
}}
QFrame[ctrlGroup="true"] {{
    background-color: {p['tray_bg']};
    border: {p['bw']}px solid {p['divider']};
    border-radius: {p['r_md']}px;
}}
QFrame[formRow="true"] {{
    background-color: transparent;
    border: none;
    border-radius: {p['r_md']}px;
    min-height: 28px;
}}
QFrame[formRow="true"]:hover {{
    background-color: {p['row_hover']};
}}
QFrame[mNote="true"] {{
    background-color: {p['tray_bg']};
    border: {p['bw']}px solid {p['divider']};
    border-radius: {p['r_md']}px;
}}
QFrame[mBadge="true"] {{
    background-color: {p['tray_bg']};
    border: {p['bw']}px solid {p['divider']};
    border-radius: {p['r_sm']}px;
}}
QFrame[hline="true"] {{
    background-color: {p['divider']};
    border: none;
    min-height: 1px;
    max-height: 1px;
}}
QFrame[vline="true"] {{
    background-color: {p['divider']};
    border: none;
    min-width: 1px;
    max-width: 1px;
}}
QFrame[stage="true"] {{
    background-color: {p['stage_bg']};
    border: {p['bw']}px solid {p['stage_border']};
    border-radius: {p['radius_card']};
}}
QFrame[tlcard="true"] {{
    background-color: transparent;
    border: {p['bw']}px solid transparent;
    border-radius: {p['radius_card']};
}}
QWidget[tlHintBar="true"] {{
    background-color: transparent;
}}
QFrame[statusstrip="true"] {{
    background-color: {p['status_bg']};
    border: {p['bw']}px solid {p['status_border']};
    border-radius: {p['radius_card']};
}}
QFrame[segnav="true"] {{
    background-color: transparent;
    border: none;
    border-bottom: 1px solid {p['divider']};
    border-radius: 0px;
}}
QLabel {{
    background-color: transparent;
    color: {p['fg']};
}}
QLabel[muted="true"] {{
    color: {p['muted_fg']};
}}
QLabel[dim="true"], QLabel[tlHint="true"] {{
    color: {p['dim_fg']};
}}
QLabel[secHeader="true"] {{
    color: {p['muted_fg']};
    font-size: 9pt;
    font-weight: 400;
    padding: 10px 2px 2px 2px;
}}
QLabel[secHeader="true"][first="true"] {{
    padding: 2px 2px 2px 2px;
}}
QLabel[mGrp="true"] {{
    color: {p['accent_text']};
    font-size: 9pt;
    font-weight: 400;
}}
QLabel[role="info"] {{
    color: {p['info_fg']};
    font-weight: 400;
}}
QLabel[role="danger"] {{
    color: {p['danger_text']};
}}
QGroupBox {{
    background-color: {p['card_bg']};
    border: {p['bw']}px solid {p['card_border']};
    border-radius: {p['r_md']}px;
    margin-top: 10px;
    padding: 10px 8px 8px 8px;
    font-weight: 400;
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 10px;
    padding: 0px 4px;
    color: {p['fg']};
}}
QTabWidget::pane {{
    background-color: {p['card_bg']};
    border: {p['bw']}px solid {p['card_border']};
    border-radius: {p['r_md']}px;
    top: -1px;
}}
QTabBar::tab {{
    background-color: {p['tab_bg']};
    color: {p['muted_fg']};
    border: {p['bw']}px solid transparent;
    border-bottom: {p['tab_bb']}px solid transparent;
    border-top-left-radius: {p['r_sm']}px;
    border-top-right-radius: {p['r_sm']}px;
    padding: {p['tab_pv']}px {p['tab_ph']}px;
    margin-right: 2px;
}}
QTabBar::tab:hover {{
    background-color: {p['hover_bg']};
    color: {p['fg']};
}}
QTabBar::tab:selected {{
    background-color: {p['tab_selected_bg']};
    color: {p['fg']};
    font-weight: 400;
    border: {p['bw']}px solid {p['card_border']};
    border-bottom: {p['tab_bb']}px solid {p['accent']};
}}
"""


def _qss_part_controls(p: dict[str, Any]) -> str:
    return f"""
QPushButton {{
    min-height: {p['mh']}px;
    padding: 0px 10px;
    background-color: {p['ctrl_bg']};
    color: {p['fg']};
    border: {p['bw']}px solid {p['ctrl_border']};
    border-top-color: {p['ctrl_border_t']};
    border-bottom-color: {p['ctrl_border_b']};
    border-radius: {p['radius_ctrl']};
}}
QPushButton:hover {{
    background-color: {p['ctrl_hover']};
}}
QPushButton:pressed {{
    background-color: {p['ctrl_press']};
}}
QPushButton:disabled {{
    background-color: {p['disabled_bg']};
    color: {p['disabled_fg']};
    border-color: {p['disabled_border']};
}}
QPushButton[role="accent"],
QPushButton[role="primary"] {{
    background-color: {p['accent']};
    color: {p['accent_fg']};
    border: {p['bw']}px solid {p['accent']};
    font-weight: 400;
}}
QPushButton[role="accent"]:hover,
QPushButton[role="primary"]:hover {{
    background-color: {p['accent_hover']};
    border-color: {p['accent_hover']};
}}
QPushButton[role="accent"]:pressed,
QPushButton[role="primary"]:pressed {{
    background-color: {p['accent_pressed']};
    border-color: {p['accent_pressed']};
}}
QPushButton[role="accent"]:disabled,
QPushButton[role="primary"]:disabled {{
    background-color: {p['disabled_bg']};
    color: {p['disabled_fg']};
    border-color: {p['disabled_border']};
}}
QPushButton[audioBtn="true"] {{
    padding: 0px;
    min-width: 30px;
    max-width: 30px;
    min-height: {p['mh']}px;
    border-radius: {p['r_md']}px;
    background-color: {p['ctrl_bg']};
    border: {p['bw']}px solid {p['ctrl_border']};
}}
QPushButton[audioBtn="true"]:hover {{
    background-color: {p['ctrl_hover']};
}}
QPushButton[audioBtn="true"][audioState="active"] {{
    background-color: {p['accent_soft_bg']};
    border-color: {p['accent_soft_border']};
}}
QPushButton[audioBtn="true"][audioState="active"]:hover {{
    background-color: {p['accent_soft_hover']};
    border-color: {p['accent']};
}}
QPushButton[audioBtn="true"][audioState="autoMuted"] {{
    background-color: {p['ctrl_bg']};
    border-color: {'#F5B041' if p.get('mode') == 'dark' else '#D97706'};
}}
QPushButton[audioBtn="true"][audioState="autoMuted"]:hover {{
    background-color: {p['ctrl_hover']};
}}
QPushButton[audioBtn="true"]:disabled {{
    background-color: {p['disabled_bg']};
    border-color: {p['disabled_border']};
}}
QFrame[volPopupCard="true"] {{
    background-color: {p['raised_bg']};
    border: {p['bw']}px solid {p['raised_border']};
    border-radius: {p['r_pop']}px;
}}
QPushButton[role="accentSoft"] {{
    background-color: {p['accent_soft_bg']};
    color: {p['accent_soft_fg']};
    border: {p['bw']}px solid {p['accent_soft_border']};
    font-weight: 400;
}}
QPushButton[role="accentSoft"]:hover {{
    background-color: {p['accent_soft_hover']};
    border-color: {p['accent']};
}}
QPushButton[role="accentSoft"]:pressed {{
    background-color: {p['accent_soft_pressed']};
    border-color: {p['accent']};
}}
QPushButton[role="accentSoft"]:disabled {{
    background-color: {p['disabled_bg']};
    color: {p['disabled_fg']};
    border-color: {p['disabled_border']};
}}
QPushButton[role="danger"] {{
    background-color: {p['danger']};
    color: {p['danger_fg']};
    border: {p['bw']}px solid {p['danger']};
    font-weight: 400;
}}
QPushButton[role="danger"]:hover {{
    background-color: {p['danger_hover']};
    border-color: {p['danger_hover']};
}}
QPushButton[role="danger"]:pressed {{
    background-color: {p['danger_pressed']};
    border-color: {p['danger_pressed']};
}}
QPushButton[role="danger"]:disabled {{
    background-color: {p['disabled_bg']};
    color: {p['disabled_fg']};
    border-color: {p['disabled_border']};
}}
QPushButton[role="subtle"] {{
    background-color: {p['subtle_bg']};
    color: {p['fg']};
    border: {p['bw']}px solid {p['subtle_border']};
}}
QPushButton[role="subtle"]:hover {{
    background-color: {p['subtle_hover']};
}}
QPushButton[role="subtle"]:pressed {{
    background-color: {p['subtle_pressed']};
}}
QPushButton[role="subtle"]:disabled {{
    background-color: {p['disabled_bg']};
    color: {p['disabled_fg']};
    border-color: {p['disabled_border']};
}}
QPushButton[role="subtleOutlined"] {{
    background-color: transparent;
    color: {p['muted_fg']};
    border: {p['bw']}px solid {p['ctrl_border']};
}}
QPushButton[role="subtleOutlined"]:hover:enabled {{
    background-color: {p['ctrl_hover']};
    color: {p['fg']};
}}
QPushButton[role="subtleOutlined"]:pressed:enabled {{
    background-color: {p['ctrl_press']};
    color: {p['fg']};
}}
QPushButton[role="subtleOutlined"]:disabled {{
    background-color: {p['disabled_bg']};
    color: {p['disabled_fg']};
    border-color: {p['disabled_border']};
}}
QPushButton[role="ghost"] {{
    background-color: transparent;
    color: {p['muted_fg']};
    border: {p['bw']}px solid transparent;
    min-width: 0px;
    padding: 0px 6px;
}}
QPushButton[role="ghost"]:hover:enabled {{
    background-color: {p['ctrl_hover']};
    color: {p['fg']};
}}
QPushButton[role="ghost"]:pressed:enabled {{
    background-color: {p['ctrl_press']};
    color: {p['fg']};
}}
QPushButton[role="ghost"]:disabled {{
    background-color: transparent;
    color: {p['disabled_fg']};
}}
QPushButton[calmDanger="true"] {{
    background-color: transparent;
    color: {p['muted_fg']};
    border: {p['bw']}px solid {p['ctrl_border']};
    min-width: 0px;
    padding: 0px 8px;
}}
QPushButton[calmDanger="true"]:hover:enabled {{
    background-color: {p['danger_soft_bg']};
    border-color: {p['danger_soft_border']};
    color: {p['danger_text']};
}}
QPushButton[calmDanger="true"]:pressed:enabled {{
    background-color: {p['danger_hover_soft']};
    border-color: {p['danger_soft_border']};
    color: {p['danger_text']};
}}
QPushButton[ctrlGroupBtn="true"] {{
    min-height: 22px;
    max-height: 22px;
    padding: 0px 8px;
    border-radius: {p['r_sm']}px;
    border: none;
    background-color: transparent;
    color: {p['fg']};
}}
QPushButton[ctrlGroupBtn="true"]:hover:enabled {{
    background-color: {p['ctrl_hover']};
}}
QPushButton[ctrlGroupBtn="true"]:pressed:enabled {{
    background-color: {p['ctrl_press']};
}}
QPushButton[ctrlGroupBtn="true"]:disabled {{
    background-color: transparent;
    color: {p['disabled_fg']};
}}
QPushButton[active="true"] {{
    background-color: {p['accent']};
    color: {p['accent_fg']};
    border: {p['bw']}px solid {p['accent']};
    font-weight: 400;
}}
QPushButton[active="true"]:hover {{
    background-color: {p['accent_hover']};
    border-color: {p['accent_hover']};
}}
QPushButton[active="true"]:pressed {{
    background-color: {p['accent_pressed']};
    border-color: {p['accent_pressed']};
}}
QPushButton[active="true"]:disabled {{
    background-color: {p['accent']};
    color: {p['accent_fg']};
    border: {p['bw']}px solid {p['accent']};
}}
QPushButton[segtab="true"] {{
    min-height: 28px;
    max-height: 28px;
    padding: 0px 4px;
    border: none;
    border-bottom: 2px solid transparent;
    border-radius: 0px;
    background-color: transparent;
    color: {p['muted_fg']};
}}
QPushButton[segtab="true"]:hover {{
    color: {p['fg']};
    background-color: transparent;
}}
QPushButton[segtab="true"][active="true"],
QPushButton[segtab="true"][active="true"]:hover,
QPushButton[segtab="true"][active="true"]:pressed {{
    background-color: transparent;
    color: {p['accent_text']};
    font-weight: 400;
    border: none;
    border-bottom: 2px solid {p['accent']};
}}
QPushButton[scSubTab="true"] {{
    min-height: 26px;
    padding: 0px 10px;
    border-radius: {p['radius_ctrl']};
    background-color: {p['sub_ctrl_bg']};
    border: {p['bw']}px solid {p['divider']};
    color: {p['muted_fg']};
}}
QPushButton[scSubTab="true"]:hover {{
    background-color: {p['ctrl_hover']};
    color: {p['fg']};
}}
QPushButton[scSubTab="true"][active="true"],
QPushButton[scSubTab="true"][active="true"]:hover,
QPushButton[scSubTab="true"][active="true"]:pressed {{
    background-color: {p['accent']};
    border-color: {p['accent']};
    color: {p['accent_fg']};
    font-weight: 400;
}}
QPushButton[pauseModeBtn="true"] {{
    min-height: 26px;
    padding: 0px 8px;
    border-radius: {p['radius_ctrl']};
    background-color: {p['ctrl_bg']};
    border: {p['bw']}px solid {p['ctrl_border']};
    color: {p['fg']};
}}
QPushButton[pauseModeBtn="true"]:hover:enabled {{
    background-color: {p['ctrl_hover']};
}}
QPushButton[pauseModeBtn="true"][active="true"],
QPushButton[pauseModeBtn="true"][active="true"]:hover:enabled {{
    background-color: {p['accent_soft_bg']};
    border-color: {p['accent_soft_border']};
    color: {p['accent_soft_fg']};
    font-weight: 400;
}}
QPushButton[pauseModeBtn="true"][tone="pause_keep"][active="true"],
QPushButton[pauseModeBtn="true"][tone="pause_keep"][active="true"]:hover:enabled {{
    background-color: {'rgba(100, 200, 50, 42)' if p.get('mode') == 'light' else 'rgba(100, 200, 50, 56)'};
    border-color: {'rgba(74, 158, 30, 165)' if p.get('mode') == 'light' else 'rgba(100, 200, 50, 175)'};
    color: {'#2B7510' if p.get('mode') == 'light' else '#8CE45C'};
    font-weight: 400;
}}
QPushButton[pauseModeBtn="true"][tone="pause_cut"][active="true"],
QPushButton[pauseModeBtn="true"][tone="pause_cut"][active="true"]:hover:enabled {{
    background-color: {'rgba(138, 104, 0, 44)' if p.get('mode') == 'light' else '#443300'};
    border-color: {'rgba(116, 86, 0, 165)' if p.get('mode') == 'light' else 'rgba(196, 152, 24, 175)'};
    color: {'#5C4500' if p.get('mode') == 'light' else '#F2D27A'};
    font-weight: 400;
}}
QPushButton[pauseModeBtn="true"][tone="jitter_keep"][active="true"],
QPushButton[pauseModeBtn="true"][tone="jitter_keep"][active="true"]:hover:enabled,
QPushButton[pauseModeBtn="true"][tone="orange"][active="true"],
QPushButton[pauseModeBtn="true"][tone="orange"][active="true"]:hover:enabled {{
    background-color: {'rgba(235, 108, 12, 38)' if p.get('mode') == 'light' else 'rgba(255, 135, 43, 56)'};
    border-color: {'rgba(217, 95, 2, 155)' if p.get('mode') == 'light' else 'rgba(255, 135, 43, 180)'};
    color: {'#C25100' if p.get('mode') == 'light' else '#FFA861'};
    font-weight: 400;
}}
QPushButton[pauseModeBtn="true"][tone="jitter_cut"][active="true"],
QPushButton[pauseModeBtn="true"][tone="jitter_cut"][active="true"]:hover:enabled {{
    background-color: {'rgba(115, 58, 16, 46)' if p.get('mode') == 'light' else 'rgba(115, 58, 16, 220)'};
    border-color: {'rgba(115, 58, 16, 165)' if p.get('mode') == 'light' else 'rgba(184, 98, 36, 180)'};
    color: {'#6E340B' if p.get('mode') == 'light' else '#F2BA8E'};
    font-weight: 400;
}}
QPushButton[pauseModeBtn="true"][tone="green"][active="true"],
QPushButton[pauseModeBtn="true"][tone="green"][active="true"]:hover:enabled {{
    background-color: {'rgba(42, 157, 94, 36)' if p.get('mode') == 'light' else 'rgba(60, 179, 113, 52)'};
    border-color: {'rgba(42, 157, 94, 140)' if p.get('mode') == 'light' else 'rgba(60, 179, 113, 155)'};
    color: {'#1D7A46' if p.get('mode') == 'light' else '#5CE094'};
    font-weight: 400;
}}
QPushButton[pauseModeBtn="true"]:disabled,
QPushButton[pauseModeBtn="true"][active="true"]:disabled,
QPushButton[pauseModeBtn="true"][tone][active="true"]:disabled {{
    background-color: {p['disabled_bg']};
    border-color: {p['disabled_border']};
    color: {p['disabled_fg']};
    font-weight: 400;
}}
QPushButton[osdPill="true"] {{
    min-height: 22px;
    padding: 1px 7px;
    border-radius: {p['r_sm']}px;
    background-color: transparent;
    border: {p['bw']}px solid {p['ctrl_border']};
    color: {p['muted_fg']};
    font-size: 9pt;
    font-weight: 400;
}}
QPushButton[osdPill="true"]:hover {{
    background-color: {p['subtle_hover']};
    color: {p['fg']};
}}
QPushButton[osdPill="true"][active="true"],
QPushButton[osdPill="true"][active="true"]:hover,
QPushButton[osdPill="true"][active="true"]:pressed {{
    background-color: {p['accent_soft_bg']};
    border: {p['bw']}px solid {p['accent_soft_border']};
    color: {p['accent_soft_fg']};
    font-weight: 400;
}}
QFrame[wheelSegWrap="true"], QWidget[wheelSegWrap="true"] {{
    background-color: {p['tray_bg']};
    border: {p['bw']}px solid {p['divider']};
    border-radius: {p['radius_ctrl']};
}}
QPushButton[wheelSegBtn="true"] {{
    min-height: 22px;
    padding: 1px 8px;
    border-radius: {p['r_sm']}px;
    border: 1px solid transparent;
    background-color: transparent;
    color: {p['muted_fg']};
}}
QPushButton[wheelSegBtn="true"]:hover {{
    color: {p['fg']};
    background-color: transparent;
}}
QPushButton[wheelSegBtn="true"][wheelActive="step"],
QPushButton[wheelSegBtn="true"][wheelActive="step"]:hover,
QPushButton[wheelSegBtn="true"][wheelActive="pause"],
QPushButton[wheelSegBtn="true"][wheelActive="pause"]:hover,
QPushButton[wheelSegBtn="true"][wheelActive="zoom"],
QPushButton[wheelSegBtn="true"][wheelActive="zoom"]:hover {{
    background-color: {p['pill_on_bg']};
    border-color: {p['pill_on_bd']};
    color: {p['fg']};
    font-weight: 400;
}}
QLabel[wheelAnchor="step"] {{
    border: none;
    border-radius: 5px;
    padding: 2px 7px;
    background-color: transparent;
    color: {p['muted_fg']};
}}
QLabel[wheelAnchor="step"][wheelHighlight="step"] {{
    background-color: {p['wheel_step_bg']};
    color: {p['wheel_step_fg']};
    font-weight: 400;
}}
QFrame[wheelAnchor="pause"] {{
    border: none;
    padding: 0px;
    background-color: transparent;
}}
QPushButton[wheelAnchor="zoom"] {{
    min-height: 22px;
    border: none;
    border-radius: 5px;
    padding: 0px 8px;
    background-color: transparent;
    color: {p['muted_fg']};
}}
QPushButton[wheelAnchor="zoom"]:hover {{
    background-color: {p['ctrl_hover']};
    color: {p['fg']};
}}
QPushButton[wheelAnchor="zoom"][wheelHighlight="zoom"],
QPushButton[wheelAnchor="zoom"][wheelHighlight="zoom"]:hover {{
    border: none;
    background-color: {p['wheel_zoom_bg']};
    color: {p['wheel_zoom_fg']};
    font-weight: 400;
}}
"""


def _qss_part_inputs(p: dict[str, Any]) -> str:
    return f"""
QLineEdit, QKeySequenceEdit {{
    min-height: {p['mh']}px;
    padding: 0px 8px;
    background-color: {p['ctrl_bg']};
    color: {p['fg']};
    border: {p['bw']}px solid {p['ctrl_border']};
    border-top-color: {p['ctrl_border_t']};
    border-bottom-color: {p['ctrl_border_b']};
    border-radius: {p['r_md']}px;
    selection-background-color: {p['select_bg']};
    selection-color: {p['select_fg']};
}}
QLineEdit:focus, QKeySequenceEdit:focus {{
    border: {p['bw']}px solid {p['accent']};
}}
QLineEdit:disabled, QKeySequenceEdit:disabled {{
    background-color: {p['disabled_bg']};
    color: {p['disabled_fg']};
    border-color: {p['divider']};
}}
QLineEdit[readOnly="true"] {{
    background-color: {p['sub_ctrl_bg']};
}}
QLineEdit[jumpInput="true"] {{
    min-height: 26px;
    max-height: 26px;
    padding: 0px 4px;
    border-radius: {p['r_md']}px;
}}
QLineEdit[jumpInput="true"][wheelHighlight="pause"] {{
    background-color: {p['wheel_pause_bg']};
    border-color: transparent;
    color: {p['wheel_pause_fg']};
    font-weight: 400;
}}
QLineEdit[jumpInput="true"]:focus {{
    border: {p['bw']}px solid {p['accent']};
}}
QSpinBox, QDoubleSpinBox {{
    min-height: {p['mh']}px;
    padding: 0px 22px 0px 8px;
    background-color: {p['ctrl_bg']};
    color: {p['fg']};
    border: {p['bw']}px solid {p['ctrl_border']};
    border-top-color: {p['ctrl_border_t']};
    border-bottom-color: {p['ctrl_border_b']};
    border-radius: {p['r_md']}px;
    selection-background-color: {p['select_bg']};
    selection-color: {p['select_fg']};
}}
QSpinBox:focus, QDoubleSpinBox:focus {{
    border: {p['bw']}px solid {p['accent']};
}}
QSpinBox:disabled, QDoubleSpinBox:disabled {{
    background-color: {p['disabled_bg']};
    color: {p['disabled_fg']};
    border-color: {p['divider']};
}}
QSpinBox::up-button, QDoubleSpinBox::up-button {{
    subcontrol-origin: border;
    subcontrol-position: top right;
    width: 18px;
    border: none;
    border-top-right-radius: {p['r_md']}px;
    background-color: transparent;
}}
QSpinBox::down-button, QDoubleSpinBox::down-button {{
    subcontrol-origin: border;
    subcontrol-position: bottom right;
    width: 18px;
    border: none;
    border-bottom-right-radius: {p['r_md']}px;
    background-color: transparent;
}}
QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover,
QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover {{
    background-color: {p['hover_bg']};
}}
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{
    image: url("{p['icon_arrow_up']}");
    width: 10px;
    height: 10px;
}}
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{
    image: url("{p['icon_arrow_down']}");
    width: 10px;
    height: 10px;
}}
QSpinBox::up-arrow:disabled, QDoubleSpinBox::up-arrow:disabled {{
    image: url("{p['icon_arrow_up_disabled']}");
}}
QSpinBox::down-arrow:disabled, QDoubleSpinBox::down-arrow:disabled {{
    image: url("{p['icon_arrow_down_disabled']}");
}}
"""


def _qss_part_combo_and_checks(p: dict[str, Any]) -> str:
    return f"""
QComboBox {{
    min-height: {p['mh']}px;
    padding: 0px 26px 0px 8px;
    background-color: {p['ctrl_bg']};
    color: {p['fg']};
    border: {p['bw']}px solid {p['ctrl_border']};
    border-top-color: {p['ctrl_border_t']};
    border-bottom-color: {p['ctrl_border_b']};
    border-radius: {p['r_md']}px;
}}
QComboBox:hover {{
    background-color: {p['ctrl_hover']};
}}
QComboBox:focus, QComboBox:on {{
    border: {p['bw']}px solid {p['accent']};
}}
QComboBox:disabled {{
    background-color: {p['disabled_bg']};
    color: {p['disabled_fg']};
    border-color: {p['divider']};
}}
QComboBox::drop-down {{
    subcontrol-origin: border;
    subcontrol-position: top right;
    width: 24px;
    border: none;
    background-color: transparent;
}}
QComboBox::down-arrow {{
    image: url("{p['icon_arrow_down']}");
    width: 12px;
    height: 12px;
}}
QComboBox::down-arrow:disabled {{
    image: url("{p['icon_arrow_down_disabled']}");
}}
QComboBox[alignRight82="true"] {{
    min-height: 29px;
    padding: 0px 22px 0px 6px;
}}
QComboBox[alignRight82="true"]::drop-down {{
    width: 18px;
}}
QComboBox[alignRight82="true"]::down-arrow {{
    width: 10px;
    height: 10px;
}}
QComboBox[compactSpeed="true"] {{
    padding: 0px 18px 0px 8px;
}}
QComboBox[compactSpeed="true"]::drop-down {{
    width: 18px;
}}
QComboBox[compactSpeed="true"]::down-arrow {{
    width: 10px;
    height: 10px;
}}
QFrame[comboPopupShell="true"], QWidget[comboPopupShell="true"] {{
    background-color: transparent;
    border: none;
    padding: 0px;
    margin: 0px;
}}
QComboBox QAbstractItemView {{
    background-color: {p['raised_bg']};
    color: {p['fg']};
    border: {p['bw']}px solid {p['raised_border']};
    border-radius: {p['r_pop']}px;
    padding: 4px;
    outline: 0px;
    selection-background-color: {p['accent_soft_bg']};
    selection-color: {p['accent_soft_fg']};
}}
QComboBox QAbstractItemView::item {{
    min-height: 24px;
    padding: 2px 8px;
    border-radius: 5px;
    color: {p['fg']};
}}
QComboBox QAbstractItemView::item:hover {{
    background-color: {p['ctrl_hover']};
    color: {p['fg']};
}}
QComboBox QAbstractItemView::item:selected {{
    background-color: {p['accent_soft_bg']};
    color: {p['accent_soft_fg']};
    font-weight: 400;
}}
QMenu {{
    background-color: {p['raised_bg']};
    color: {p['fg']};
    border: {p['bw']}px solid {p['raised_border']};
    border-radius: {p['r_pop']}px;
    padding: 5px;
}}
QMenu::item {{
    height: 26px;
    padding: 0px 10px;
    border-radius: 5px;
    background-color: transparent;
    color: {p['fg']};
}}
QMenu::item:selected {{
    background-color: {p['ctrl_hover']};
    color: {p['fg']};
}}
QMenu::item:disabled {{
    color: {p['disabled_fg']};
}}
QMenu::separator {{
    height: 1px;
    background-color: {p['divider']};
    margin: 3px 4px;
}}
QSlider::groove:horizontal {{
    border: none;
    height: 4px;
    background-color: {p['tray_bg']};
    border-radius: 2px;
}}
QSlider::sub-page:horizontal {{
    background-color: {p['accent']};
    border-radius: 2px;
}}
QSlider::add-page:horizontal {{
    background-color: {p['tray_bg']};
    border-radius: 2px;
}}
QSlider::handle:horizontal {{
    width: 10px;
    height: 10px;
    margin: -5px 0px;
    border-radius: 7px;
    background-color: {p['raised_bg']};
    border: 2px solid {p['accent']};
}}
QSlider::handle:horizontal:hover {{
    border-color: {p['accent_hover']};
}}
QSlider::sub-page:horizontal:disabled {{
    background-color: {p['disabled_fg']};
}}
QSlider::handle:horizontal:disabled {{
    background-color: {p['disabled_bg']};
    border-color: {p['disabled_fg']};
}}
QSlider::groove:vertical {{
    border: none;
    width: 4px;
    background-color: {p['tray_bg']};
    border-radius: 2px;
}}
QSlider::sub-page:vertical {{
    background-color: {p['tray_bg']};
    border-radius: 2px;
}}
QSlider::add-page:vertical {{
    background-color: {p['accent']};
    border-radius: 2px;
}}
QSlider[volState="autoMuted"]::add-page:vertical {{
    background-color: {'#F5B041' if p.get('mode') == 'dark' else '#D97706'};
}}
QSlider[volState="muted"]::add-page:vertical {{
    background-color: {p['muted_fg']};
}}
QSlider::handle:vertical {{
    width: 10px;
    height: 10px;
    margin: 0px -5px;
    border-radius: 7px;
    background-color: {p['raised_bg']};
    border: 2px solid {p['accent']};
}}
QSlider::handle:vertical:hover {{
    border-color: {p['accent_hover']};
}}
QSlider[volState="autoMuted"]::handle:vertical {{
    border-color: {'#F5B041' if p.get('mode') == 'dark' else '#D97706'};
}}
QSlider[volState="muted"]::handle:vertical {{
    border-color: {p['muted_fg']};
}}
QCheckBox {{
    spacing: 6px;
    min-height: 24px;
    color: {p['fg']};
    background-color: transparent;
}}
QCheckBox:disabled {{
    color: {p['disabled_fg']};
}}
QCheckBox::indicator {{
    width: {p['cb_sz']}px;
    height: {p['cb_sz']}px;
    border-radius: {p['r_sm']}px;
    border: {p['bw']}px solid {p['chk_bd']};
    background-color: {p['chk_bg']};
}}
QCheckBox::indicator:hover {{
    border-color: {p['accent']};
}}
QCheckBox::indicator:checked {{
    border-color: {p['chk_checked_bg']};
    background-color: {p['chk_checked_bg']};
    image: url("{p['icon_check']}");
}}
QCheckBox::indicator:disabled {{
    background-color: {p['disabled_bg']};
    border-color: {p['divider']};
}}
"""


def _qss_part_views(p: dict[str, Any]) -> str:
    return f"""
QProgressBar {{
    min-height: 6px;
    max-height: 8px;
    border: none;
    border-radius: 3px;
    background-color: {p['progress_bg']};
    text-align: center;
    color: {p['fg']};
}}
QProgressBar::chunk {{
    background-color: {p['accent']};
    border-radius: 3px;
}}
QPlainTextEdit, QTextEdit {{
    border: {p['bw']}px solid {p['divider']};
    border-radius: {p['r_md']}px;
    background-color: {p['tray_bg']};
    color: {p['muted_fg']};
    padding: 5px 6px;
    selection-background-color: {p['select_bg']};
    selection-color: {p['select_fg']};
}}
QPlainTextEdit:focus, QTextEdit:focus {{
    border: {p['bw']}px solid {p['accent']};
}}
QSplitter::handle {{
    background-color: {p['splitter_bg']};
    width: {p['sp_w']}px;
    height: {p['sp_w']}px;
}}
QSplitter::handle:hover {{
    background-color: {p['accent']};
}}
QScrollBar:vertical {{
    background-color: {p['scrollbar_bg']};
    width: {p['sb_w']}px;
    margin: 0px;
}}
QScrollBar::handle:vertical {{
    background-color: {p['scrollbar_handle']};
    min-height: 24px;
    border-radius: 3px;
    margin: 1px;
}}
QScrollBar::handle:vertical:hover {{
    background-color: {p['scrollbar_hover']};
}}
QScrollBar:horizontal {{
    background-color: {p['scrollbar_bg']};
    height: {p['sb_w']}px;
    margin: 0px;
}}
QScrollBar::handle:horizontal {{
    background-color: {p['scrollbar_handle']};
    min-width: 24px;
    border-radius: 3px;
    margin: 1px;
}}
QScrollBar::handle:horizontal:hover {{
    background-color: {p['scrollbar_hover']};
}}
QScrollBar::add-line, QScrollBar::sub-line,
QScrollBar::add-page, QScrollBar::sub-page {{
    background: none;
    border: none;
    width: 0px;
    height: 0px;
}}
QToolTip {{
    background-color: {p['tooltip_bg']};
    color: {p['tooltip_fg']};
    border: {p['bw']}px solid {p['tooltip_border']};
    border-radius: {p['r_md']}px;
    padding: 5px 8px;
    font-family: {FONT_FAMILY_QSS};
    font-size: {FONT_POINT_SIZE}pt;
}}
"""


def _qss_part_shortcuts(p: dict[str, Any]) -> str:
    return f"""
QFrame[scRow="true"] {{
    background-color: transparent;
    border: none;
    border-radius: {p['r_md']}px;
}}
QFrame[scRow="true"]:hover {{
    background-color: {p['row_hover']};
}}
QFrame[scChip="true"] {{
    background-color: {p['ctrl_bg']};
    border: {p['bw']}px solid {p['ctrl_border']};
    border-radius: {p['r_sm']}px;
}}
QFrame[scChip="true"][conflict="true"] {{
    border-color: {p['danger']};
    background-color: {p['danger_chip_bg']};
}}
QPushButton[scChipBtn="true"] {{
    background-color: transparent;
    border: none;
    color: {p['fg']};
    padding: 0px 7px;
    min-height: 22px;
    border-top-left-radius: {p['r_chip_in']}px;
    border-bottom-left-radius: {p['r_chip_in']}px;
    border-top-right-radius: 0px;
    border-bottom-right-radius: 0px;
    font-family: {FONT_FAMILY_QSS};
    font-size: 9pt;
}}
QPushButton[scChipBtn="true"]:hover {{
    background-color: {p['ctrl_hover']};
}}
QPushButton[scChipBtn="true"][conflict="true"] {{
    color: {p['danger_text']};
    font-weight: 400;
}}
QPushButton[scChipDel="true"] {{
    background-color: transparent;
    border: none;
    border-left: 1px solid {p['divider']};
    color: {p['muted_fg']};
    min-width: 18px;
    max-width: 18px;
    min-height: 22px;
    padding: 0px;
    border-top-left-radius: 0px;
    border-bottom-left-radius: 0px;
    border-top-right-radius: {p['r_chip_in']}px;
    border-bottom-right-radius: {p['r_chip_in']}px;
}}
QPushButton[scChipDel="true"]:hover {{
    background-color: {p['danger_hover_soft']};
    color: {p['danger_text']};
}}
QPushButton[scGhost="true"] {{
    background-color: transparent;
    border: 1px solid transparent;
    border-radius: {p['r_sm']}px;
    color: {p['muted_fg']};
    min-height: 24px;
    min-width: 22px;
    padding: 0px 4px;
}}
QPushButton[scGhost="true"]:hover {{
    background-color: {p['ctrl_hover']};
    border-color: transparent;
    color: {p['fg']};
}}
QPushButton[scTitleGhost="true"] {{
    background-color: transparent;
    border: 1px solid transparent;
    border-radius: {p['r_sm']}px;
    color: {p['fg']};
    font-weight: 400;
    min-height: 24px;
    min-width: 0px;
    padding: 0px 4px;
}}
QPushButton[scTitleGhost="true"]:hover {{
    background-color: {p['ctrl_hover']};
    color: {p['fg']};
}}
QWidget[scCapture="true"], QFrame[scCapture="true"], QLabel[scCapture="true"] {{
    background-color: {p['accent_soft_bg']};
    border: 1px solid {p['accent']};
    border-radius: {p['r_sm']}px;
    color: {p['accent_soft_fg']};
    padding: 0px 5px;
    font-size: 9pt;
    min-height: 24px;
}}
QFrame[scConflictBox="true"] {{
    background-color: {p['danger_soft_bg']};
    border: 1px solid {p['danger_soft_border']};
    border-radius: {p['r_md']}px;
}}
QFrame[scConflictBox="true"] QLabel {{
    color: {p['danger_text']};
}}
QFrame[scCycleBar="true"] {{
    background-color: transparent;
    border: none;
    border-left: 2px solid {p['divider']};
    border-radius: 0px;
}}
QPushButton[scCyclePill="true"] {{
    min-height: 22px;
    padding: 1px 7px;
    border-radius: {p['r_sm']}px;
    background-color: transparent;
    border: 1px solid {p['divider']};
    color: {p['muted_fg']};
    font-size: 9pt;
}}
QPushButton[scCyclePill="true"]:hover {{
    background-color: {p['subtle_hover']};
    color: {p['fg']};
}}
QPushButton[scCyclePill="true"][on="true"],
QPushButton[scCyclePill="true"][on="true"]:hover {{
    background-color: {p['accent_soft_bg']};
    border: 1px solid {p['accent_soft_border']};
    color: {p['accent_soft_fg']};
    font-weight: 400;
}}
QFrame[wheelDirBar="true"] {{
    background-color: {p['sub_ctrl_bg']};
    border: 1px solid {p['divider']};
    border-radius: {p['r_md']}px;
}}
QFrame[wheelDirBar="true"]:hover {{
    border-color: {p['ctrl_border']};
}}
QFrame[scMenu="true"] {{
    background-color: {p['raised_bg']};
    border: 1px solid {p['raised_border']};
    border-radius: {p['r_pop']}px;
}}
QPushButton[scMenuItem="true"] {{
    min-height: 26px;
    max-height: 26px;
    padding: 0px 9px;
    border-radius: 5px;
    background-color: transparent;
    border: none;
    color: {p['fg']};
    text-align: left;
}}
QPushButton[scMenuItem="true"]:hover:enabled {{
    background-color: {p['ctrl_hover']};
}}
QPushButton[scMenuItem="true"]:disabled {{
    color: {p['disabled_fg']};
}}
QPushButton[scMenuItem="true"][danger="true"] {{
    color: {p['danger_text']};
}}
QPushButton[scMenuItem="true"][danger="true"]:hover:enabled {{
    background-color: {p['danger_soft_bg']};
    color: {p['danger_text']};
}}
"""


def _standard_palette_key(pal: dict[str, str]) -> str | None:
    if pal == DARK_PALETTE:
        return "dark"
    if pal == LIGHT_PALETTE:
        return "light"
    return None


def _get_qpalette(pal: dict[str, str]) -> QPalette:
    key = _standard_palette_key(pal)
    if key is not None:
        cached = _QPALETTE_CACHE.get(key)
        if cached is not None:
            return QPalette(cached)
    qp = _build_qpalette(pal)
    if key is not None:
        _QPALETTE_CACHE[key] = QPalette(qp)
    return qp


def build_stylesheet(pal: dict[str, str]) -> str:
    """基于调色板与固定尺寸 Token 构造对称 Win11 Fluent QSS，并同步当前调色板供自绘控件使用。"""
    _set_current_palette(pal)
    std_key = _standard_palette_key(pal)
    if std_key is not None:
        cached_qss = _QSS_CACHE.get(std_key)
        if cached_qss is not None:
            return cached_qss
    base_defaults = DARK_PALETTE if pal.get("mode") == "dark" else LIGHT_PALETTE
    tokens: dict[str, Any] = {
        **base_defaults,
        **pal,
        "mh": STYLE_METRICS["control_min_height"],
        "r_sm": STYLE_METRICS["radius_sm"],
        "r_chip_in": max(1, STYLE_METRICS["radius_sm"] - STYLE_METRICS["border_width"]),
        "r_md": STYLE_METRICS["radius_md"],
        "r_lg": STYLE_METRICS["radius_lg"],
        "r_pop": STYLE_METRICS["radius_popup"],
        "bw": STYLE_METRICS["border_width"],
        "cb_sz": STYLE_METRICS["checkbox_size"],
        "sp_w": STYLE_METRICS["splitter_width"],
        "sb_w": STYLE_METRICS["scrollbar_width"],
        "tab_pv": STYLE_METRICS["tab_pad_v"],
        "tab_ph": STYLE_METRICS["tab_pad_h"],
        "tab_bb": STYLE_METRICS["tab_border_bottom"],
    }
    qss = (
        _qss_part_containers(tokens)
        + _qss_part_controls(tokens)
        + _qss_part_inputs(tokens)
        + _qss_part_combo_and_checks(tokens)
        + _qss_part_views(tokens)
        + _qss_part_shortcuts(tokens)
    )
    if std_key is not None:
        _QSS_CACHE[std_key] = qss
    return qss


build_qss = build_stylesheet
