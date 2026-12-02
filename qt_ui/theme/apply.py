# qt_ui/theme/apply.py —— 全局主题应用与字体系同步入口

from __future__ import annotations

from pathlib import Path
import re
import sys

from PySide6.QtCore import QEvent, QLibraryInfo, QObject, QSize, Qt, QTranslator
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication,
    QColorDialog,
    QMessageBox,
    QProxyStyle,
    QPushButton,
    QStyle,
    QStyleFactory,
    QToolTip,
    QWidget,
)

from .icons import _ensure_vector_icon_cache_cleanup, eyedropper_cursor, vector_icon
from .palette import (
    FONT_FAMILIES,
    FONT_POINT_SIZE,
    _resolve_hook,
    _set_current_palette,
    apply_dwm_dark_titlebar,
    current_palette,
    get_palette,
    repolish,
)
from .qss import _get_qpalette, build_stylesheet
from .widgets import ToggleSwitch, _ToolTipPolishFilter


_MNEMONIC_PAREN_RE = re.compile(r"\s*[（(]&[A-Za-z0-9][）)]")
_PICK_COLOR_BTN_TEXTS = frozenset({"屏幕取色", "拾取屏幕颜色", "Pick Screen Color"})

_QT_ZH_OVERRIDES: dict[tuple[str, str], str] = {
    ("QColorDialog", "Select Color"): "选择颜色",
    ("QColorDialog", "&Basic colors"): "基本颜色",
    ("QColorDialog", "&Custom colors"): "自定义颜色",
    ("QColorDialog", "&Pick Screen Color"): "屏幕取色",
    ("QColorDialog", "&Add to Custom Colors"): "添加到自定义颜色",
    ("QColorDialog", "Hu&e:"): "色调：",
    ("QColorDialog", "&Sat:"): "饱和度：",
    ("QColorDialog", "&Val:"): "明度：",
    ("QColorDialog", "&Red:"): "红：",
    ("QColorDialog", "&Green:"): "绿：",
    ("QColorDialog", "&Blue:"): "蓝：",
    ("QColorDialog", "A&lpha channel:"): "透明度：",
    ("QColorDialog", "&HTML:"): "色号：",
    ("QWidgetTextControl", "&Undo"): "撤销",
    ("QWidgetTextControl", "&Redo"): "重做",
    ("QWidgetTextControl", "Cu&t"): "剪切",
    ("QWidgetTextControl", "&Copy"): "复制",
    ("QWidgetTextControl", "&Paste"): "粘贴",
    ("QWidgetTextControl", "Delete"): "删除",
    ("QWidgetTextControl", "Select All"): "全选",
    ("QLineEdit", "&Undo"): "撤销",
    ("QLineEdit", "&Redo"): "重做",
    ("QLineEdit", "Cu&t"): "剪切",
    ("QLineEdit", "&Copy"): "复制",
    ("QLineEdit", "&Paste"): "粘贴",
    ("QLineEdit", "Delete"): "删除",
    ("QLineEdit", "Select All"): "全选",
    ("QAbstractSpinBox", "&Step up"): "增大",
    ("QAbstractSpinBox", "Step &down"): "减小",
    ("QAbstractSpinBox", "&Select All"): "全选",
}

_QT_ZH_COMMON_FALLBACK: dict[str, str] = {
    "OK": "确定", "&OK": "确定",
    "Cancel": "取消", "&Cancel": "取消",
    "Yes": "是", "&Yes": "是",
    "No": "否", "&No": "否",
    "Yes to &All": "全部是", "N&o to All": "全部否",
    "Close": "关闭", "&Close": "关闭",
    "Apply": "应用", "Reset": "重置",
    "Restore Defaults": "恢复默认",
    "Retry": "重试", "Ignore": "忽略",
    "Abort": "中止", "Discard": "放弃",
    "Save": "保存", "Open": "打开", "Help": "帮助",
}


def _strip_qt_mnemonic(text: str, *, keep_escaped_amp: bool = False) -> str:
    """去除 Qt 官翻中的 (&X) 尾巴与单 & 快捷键标记；翻译路径保留 && 转义防 Qt 吞字面 &。"""
    cleaned = _MNEMONIC_PAREN_RE.sub("", text)
    if "&" in cleaned:
        amp_restore = "&&" if keep_escaped_amp else "&"
        cleaned = cleaned.replace("&&", "\x00").replace("&", "").replace("\x00", amp_restore)
    return cleaned.replace("撤消", "撤销")


def find_qt_zh_translation_file() -> Path | None:
    """按冻结包 _MEIPASS → QLibraryInfo → PySide6 包目录顺序查找 qtbase_zh_CN.qm。"""
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "PySide6" / "translations" / "qtbase_zh_CN.qm")
    ql_dir = QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)
    if ql_dir:
        candidates.append(Path(ql_dir) / "qtbase_zh_CN.qm")
    pyside_mod = sys.modules.get("PySide6")
    pyside_file = getattr(pyside_mod, "__file__", None) if pyside_mod is not None else None
    if pyside_file:
        candidates.append(Path(pyside_file).resolve().parent / "translations" / "qtbase_zh_CN.qm")
    for path in candidates:
        if path.is_file():
            return path
    return None


class _CleanZhTranslator(QTranslator):
    """封装 qtbase_zh_CN.qm 与静态中文兜底，去除 (&X) 尾巴并润色术语。"""

    def __init__(self, parent: QObject | None = None, *, qm_path: Path | None = None) -> None:
        super().__init__(parent)
        self._base = QTranslator(self)
        resolved = qm_path if qm_path is not None else find_qt_zh_translation_file()
        self._qm_path: Path | None = resolved
        self._qm_loaded: bool = bool(resolved is not None and self._base.load(str(resolved)))

    def isEmpty(self) -> bool:  # noqa: N802
        return False

    def translate(  # noqa: N802
        self,
        context: str,
        sourceText: str,
        disambiguation: str | None = None,
        n: int = -1,
    ) -> str:
        override = _QT_ZH_OVERRIDES.get((context, sourceText))
        if override is not None:
            return override
        if self._qm_loaded:
            translated = self._base.translate(context, sourceText, disambiguation, n)
            if translated:
                return _strip_qt_mnemonic(translated, keep_escaped_amp=True)
        if context in ("QPlatformTheme", "QDialogButtonBox", "QMessageBox", "QColorDialog"):
            fallback = _QT_ZH_COMMON_FALLBACK.get(sourceText)
            if fallback is not None:
                return fallback
        return ""


def install_qt_zh_translator(app: QApplication) -> _CleanZhTranslator:
    """幂等安装全应用 Qt 内置控件简体中文翻译器（挂在 app 上防被 GC）。"""
    existing = getattr(app, "_aae_zh_translator", None)
    if isinstance(existing, _CleanZhTranslator):
        return existing
    translator = _CleanZhTranslator(app)
    app.installTranslator(translator)
    setattr(app, "_aae_zh_translator", translator)
    return translator


class _NoUnderlineFusionStyle(QProxyStyle):
    """在 Fusion 样式上关闭全局 SH_UnderlineShortcut，并保持 objectName='fusion'。"""

    def __init__(self, base_style: QStyle | None = None) -> None:
        super().__init__(base_style)
        self.setObjectName("fusion")

    def styleHint(  # noqa: N802
        self,
        hint: QStyle.StyleHint,
        option=None,
        widget=None,
        returnData=None,
    ) -> int:
        if hint == QStyle.StyleHint.SH_UnderlineShortcut:
            return 0
        return super().styleHint(hint, option, widget, returnData)


def _has_no_underline_fusion(style: QStyle | None) -> bool:
    """穿透 QStyleSheetStyle（QObject 子对象）与 QProxyStyle 包装链，判断底层是否为 _NoUnderlineFusionStyle。"""
    seen: set[int] = set()
    cur = style
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, _NoUnderlineFusionStyle):
            return True
        meta_fn = getattr(cur, "metaObject", None)
        if callable(meta_fn) and meta_fn().className() == "QStyleSheetStyle":
            find_fn = getattr(cur, "findChild", None)
            if callable(find_fn) and find_fn(_NoUnderlineFusionStyle) is not None:
                return True
        base_fn = getattr(cur, "baseStyle", None)
        cur = base_fn() if callable(base_fn) else None
    return False


def _apply_eyedropper_override_cursor() -> None:
    """在 QColorDialog 触发屏幕取色后，将 Qt 原生十字光标原地替换为高对比吸管光标。"""
    oc = QApplication.overrideCursor()
    if oc is not None and oc.shape() == Qt.CursorShape.CrossCursor:
        QApplication.changeOverrideCursor(eyedropper_cursor())


def _polish_color_dialog(dialog: QColorDialog) -> None:
    """为 QColorDialog 的「屏幕取色」按钮补齐主题自适应高清矢量吸管图标与取色吸管光标。"""
    pal = current_palette()
    icon = vector_icon("eyedropper", pal.get("text", pal.get("fg", "#F5F5F7")), 15)
    for btn in dialog.findChildren(QPushButton):
        norm = _strip_qt_mnemonic(btn.text()).strip()
        if norm in _PICK_COLOR_BTN_TEXTS:
            btn.setIcon(icon)
            btn.setIconSize(QSize(15, 15))
            if not btn.property("_aae_pick_cursor_hooked"):
                btn.setProperty("_aae_pick_cursor_hooked", True)
                btn.clicked.connect(_apply_eyedropper_override_cursor)


class _DialogPolishFilter(QObject):
    """在 QColorDialog / QMessageBox 显示时自动补齐吸管图标与 Win11 DWM 标题栏。"""

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.Show:
            if isinstance(obj, QColorDialog):
                _polish_color_dialog(obj)
                pal = current_palette()
                _resolve_hook(
                    "apply_dwm_dark_titlebar",
                    apply_dwm_dark_titlebar,
                    _ORIG_APPLY_DWM_DARK_TITLEBAR,
                    "qt_ui.theme.palette",
                )(obj, dark=(pal.get("mode") == "dark"))
            elif isinstance(obj, QMessageBox):
                pal = current_palette()
                _resolve_hook(
                    "apply_dwm_dark_titlebar",
                    apply_dwm_dark_titlebar,
                    _ORIG_APPLY_DWM_DARK_TITLEBAR,
                    "qt_ui.theme.palette",
                )(obj, dark=(pal.get("mode") == "dark"))
        return False


_LAST_APPLIED_PALETTE_MODE: str = ""
_LAST_SYNCED_PALETTE_MODE: str = ""


def _get_last_applied_palette_mode() -> str:
    """读取上次应用的主题模式，兼容对子模块或 qt_ui.theme 门面的外部重置/打桩。"""
    if _LAST_APPLIED_PALETTE_MODE != _LAST_SYNCED_PALETTE_MODE:
        return _LAST_APPLIED_PALETTE_MODE
    pkg = sys.modules.get("qt_ui.theme")
    if pkg is not None:
        pkg_val = getattr(pkg, "_LAST_APPLIED_PALETTE_MODE", _LAST_SYNCED_PALETTE_MODE)
        if pkg_val != _LAST_SYNCED_PALETTE_MODE:
            return pkg_val
    return _LAST_APPLIED_PALETTE_MODE


def _set_last_applied_palette_mode(mode_key: str) -> None:
    """同步写入子模块与 qt_ui.theme 门面的 _LAST_APPLIED_PALETTE_MODE。"""
    global _LAST_APPLIED_PALETTE_MODE, _LAST_SYNCED_PALETTE_MODE
    _LAST_APPLIED_PALETTE_MODE = mode_key
    _LAST_SYNCED_PALETTE_MODE = mode_key
    pkg = sys.modules.get("qt_ui.theme")
    if pkg is not None:
        setattr(pkg, "_LAST_APPLIED_PALETTE_MODE", mode_key)


def _ensure_app_font(app: QApplication) -> None:
    cur = app.font()
    if (
        cur.pointSize() == FONT_POINT_SIZE
        and tuple(cur.families()[: len(FONT_FAMILIES)]) == FONT_FAMILIES
    ):
        return
    font = QFont()
    font.setFamilies(list(FONT_FAMILIES))
    font.setPointSize(FONT_POINT_SIZE)
    app.setFont(font)


def apply_theme(
    app: QApplication,
    window: QWidget | None = None,
    mode_code: str | None = "system",
) -> dict[str, str]:
    """应用 Fluent 样式表、统一字体、QToolTip 调色板与原生 DWM 标题栏，返回当前调色板副本。"""
    pal = _resolve_hook("get_palette", get_palette, _ORIG_GET_PALETTE, "qt_ui.theme.palette")(mode_code)
    _set_current_palette(pal)
    is_real_app = isinstance(app, QApplication)
    if is_real_app:
        install_qt_zh_translator(app)
    current_style = app.style()
    if is_real_app:
        style_changed = not _has_no_underline_fusion(current_style)
    else:
        style_changed = current_style is None or current_style.objectName().lower() != "fusion"
    if style_changed:
        base_style = QStyleFactory.create("Fusion") if is_real_app else None
        if base_style is not None:
            app.setStyle(_NoUnderlineFusionStyle(base_style))
        else:
            app.setStyle("Fusion")
    _resolve_hook("_ensure_app_font", _ensure_app_font, _ORIG__ENSURE_APP_FONT)(app)
    qpal = _resolve_hook("_get_qpalette", _get_qpalette, _ORIG__GET_QPALETTE, "qt_ui.theme.qss")(pal)
    qss = _resolve_hook("build_stylesheet", build_stylesheet, _ORIG_BUILD_STYLESHEET, "qt_ui.theme.qss")(pal)
    mode_key = pal.get("mode", "")
    last_mode = _get_last_applied_palette_mode()

    if window is not None:
        if app.styleSheet():
            app.setStyleSheet("")
        if style_changed or last_mode != mode_key:
            app.setPalette(qpal)
            _set_last_applied_palette_mode(mode_key)
        qss_changed = window.styleSheet() != qss
        if qss_changed:
            window.setStyleSheet(qss)
    else:
        qss_changed = app.styleSheet() != qss
        if style_changed or qss_changed or last_mode != mode_key:
            app.setPalette(qpal)
            _set_last_applied_palette_mode(mode_key)
        if qss_changed:
            app.setStyleSheet(qss)

    QToolTip.setPalette(qpal)
    if not isinstance(app.findChild(_ToolTipPolishFilter), _ToolTipPolishFilter):
        app.installEventFilter(_ToolTipPolishFilter(app))
    if is_real_app and not isinstance(app.findChild(_DialogPolishFilter), _DialogPolishFilter):
        app.installEventFilter(_DialogPolishFilter(app))
    _resolve_hook("_ensure_vector_icon_cache_cleanup", _ensure_vector_icon_cache_cleanup, _ORIG__ENSURE_VECTOR_ICON_CACHE_CLEANUP, "qt_ui.theme.icons")(app)
    if window is not None:
        _resolve_hook("apply_dwm_dark_titlebar", apply_dwm_dark_titlebar, _ORIG_APPLY_DWM_DARK_TITLEBAR, "qt_ui.theme.palette")(window, dark=(pal["mode"] == "dark"))
        if not qss_changed and window.isVisible():
            _resolve_hook("repolish", repolish, _ORIG_REPOLISH, "qt_ui.theme.palette")(window)
        for sw in window.findChildren(ToggleSwitch):
            sw.update()
    else:
        for top in app.topLevelWidgets():
            for sw in top.findChildren(ToggleSwitch):
                sw.update()
    return pal


_ORIG__ENSURE_APP_FONT = _ensure_app_font
_ORIG__ENSURE_VECTOR_ICON_CACHE_CLEANUP = _ensure_vector_icon_cache_cleanup
_ORIG__GET_QPALETTE = _get_qpalette
_ORIG_APPLY_DWM_DARK_TITLEBAR = apply_dwm_dark_titlebar
_ORIG_BUILD_STYLESHEET = build_stylesheet
_ORIG_GET_PALETTE = get_palette
_ORIG_REPOLISH = repolish
