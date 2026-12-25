# main.py —— 程序入口（PySide6 桌面界面与无界面自检）

import contextlib
import math
import multiprocessing   # PyInstaller Windows 冻结入口保留 freeze_support
import os
import re
import sys

_THEME_LABEL_TO_CODE = {
    "跟随 Windows 系统": "system",
    "深色": "dark",
    "浅色": "light",
}
_THEME_CODE_TO_LABEL = {v: k for k, v in _THEME_LABEL_TO_CODE.items()}
_VIDEO_DROP_EXTS = frozenset({".mp4", ".mkv", ".avi", ".mov", ".flv", ".wmv", ".webm", ".ts", ".m4v"})
_GEOMETRY_RE = re.compile(r"^\s*(\d+)x(\d+)(?:((?:\+-?|-)\d+)((?:\+-?|-)\d+))?\s*$")


def _normalize_path_input(raw: str) -> str:
    """去除首尾空白与成对引号/花括号，便于拖放或粘贴路径后直接回车加载。"""
    s = (raw or "").strip() if isinstance(raw, str) else str(raw or "").strip()
    while len(s) >= 2 and (
        (s[0] == '"' and s[-1] == '"')
        or (s[0] == "'" and s[-1] == "'")
        or (s[0] == "{" and s[-1] == "}")
    ):
        s = s[1:-1].strip()
    return s


def _parse_safe_geometry(raw: str | None) -> str:
    """校验 WxH[+X+Y] 几何串，越界宽高（<900x600 或 >16000）或异常坐标时回退默认 1380x920。"""
    if not isinstance(raw, str):
        return "1380x920"
    m = _GEOMETRY_RE.match(raw)
    if not m:
        return "1380x920"
    w, h = int(m.group(1)), int(m.group(2))
    if w < 900 or h < 600 or w > 16000 or h > 16000:
        return "1380x920"
    if m.group(3) is not None and m.group(4) is not None:
        try:
            x = int(m.group(3).lstrip("+"))
            y = int(m.group(4).lstrip("+"))
        except ValueError:
            return "1380x920"
        # 允许主屏左侧/上方多屏负坐标（如 -1920/-3840），同时过滤 Windows 最小化哨兵 (-32000,-32000)
        # 统一保留 +- 格式（如 +-1920+-100），供 Qt 窗口几何解析与历史配置兼容
        if -16000 <= x < 16000 and -16000 <= y < 16000:
            return f"{w}x{h}+{x}+{y}"
    return f"{w}x{h}"


def _clamp_sash_width(raw) -> int:
    if isinstance(raw, bool):
        return 360
    try:
        f = float(raw)
        if not math.isfinite(f):
            return 360
        val = int(round(f))
    except (TypeError, ValueError, OverflowError):
        return 360
    return max(260, min(600, val))


def _normalize_theme_code(raw) -> str:
    return raw if isinstance(raw, str) and raw in _THEME_CODE_TO_LABEL else "system"


def _pick_dropped_video(paths) -> str | None:
    if not paths:
        return None
    existing = [p for p in paths if isinstance(p, str) and p and os.path.isfile(p)]
    for p in existing:
        if os.path.splitext(p)[1].lower() in _VIDEO_DROP_EXTS:
            return p
    return existing[0] if existing else None


def _run_check(video=None, battle_scope_path=None) -> int:
    """无界面自检：打包后的 exe 用它验证依赖/模板/ffmpeg 是否都带全了。

    windowed exe 没有控制台，所以结果写进程序目录的 check-report.txt 并以退出码表示成败。
    """
    lines = []
    ok = True

    def add(name, good, detail=""):
        nonlocal ok
        ok = ok and bool(good)
        lines.append(f"[{'PASS' if good else 'FAIL'}] {name}" + (f"  {detail}" if detail else ""))

    try:
        import app_core
        add("版本", True, app_core.APP_VERSION)
    except Exception as exc:
        add("版本", False, repr(exc))
    add("Python", True, sys.version.split()[0])
    # frozen 只作信息：源码运行时为 False 属于正常，不算失败
    lines.append(f"[INFO] frozen={bool(getattr(sys, 'frozen', False))} "
                 f"meipass={getattr(sys, '_MEIPASS', '')}")

    try:
        import numpy
        add("numpy", True, numpy.__version__)
    except Exception as exc:
        add("numpy", False, repr(exc))
    try:
        import cv2
        add("cv2", True, cv2.__version__)
    except Exception as exc:
        add("cv2", False, repr(exc))
    try:
        import PySide6
        from PySide6 import QtCore
        try:
            import PySide6.QtSvg  # noqa: F401
            from PySide6.QtGui import QImageReader
            fmts = {bytes(f).decode("ascii", "ignore").lower() for f in QImageReader.supportedImageFormats()}
        except ImportError:
            fmts = set()
        if "svg" not in fmts:
            add("PySide6", False, "缺少 QtSvg / svg imageformat 插件")
        else:
            add("PySide6", True, f"{PySide6.__version__} (Qt {QtCore.qVersion()})")
    except Exception as exc:
        add("PySide6", False, repr(exc))

    try:
        from PySide6 import QtCore
        from qt_ui.theme import find_qt_zh_translation_file
        qm_file = find_qt_zh_translation_file()
        qm_ok = bool(qm_file is not None and QtCore.QTranslator().load(str(qm_file)))
        add("Qt 中文翻译包", qm_ok, str(qm_file) if qm_ok else "缺少或无法加载 qtbase_zh_CN.qm")
    except Exception as exc:
        add("Qt 中文翻译包", False, repr(exc))

    try:
        import analyzer
        configs, loaded = analyzer.load_templates((400, 225))
        per = {k: len(v) for k, v in configs.items()}
        add("模板加载", loaded > 0, f"共 {loaded} 个 {per}")
    except Exception as exc:
        add("模板加载", False, repr(exc))

    try:
        import analyzer
        analyzer.load_battle_icons((400, 225))
        add("战斗双按钮模板", True, "三角与双竖线可用")
    except Exception as exc:
        add("战斗双按钮模板", False, repr(exc))

    try:
        import gpu_caps
        path = gpu_caps.resolve_ffmpeg_path()
        info = gpu_caps.ffmpeg_info(path)
        add("ffmpeg", True, f"{path} | hwaccels={','.join(info.get('hwaccels') or [])}")
        working = gpu_caps.list_working_gpu_encoders(path)
        add("硬件编码器实测", True, ", ".join(working) or "无（将用 libx264）")
    except Exception as exc:
        add("ffmpeg", False, f"{type(exc).__name__}: {exc}")

    try:
        import matcher
        add("匹配后端可用性", True, ", ".join(matcher.available_backends()))
    except Exception as exc:
        add("匹配后端可用性", False, repr(exc))

    try:
        import native_luma
        _ok_native, _native_detail = native_luma.status_summary()
        lines.append(f"[INFO] 进程内亮度解码  {'可用: ' if _ok_native else ''}{_native_detail}")
    except Exception as exc:
        lines.append(f"[INFO] 进程内亮度解码  不可用（回退 FFmpeg）: {exc}")

    # 可选：给一段视频就真的跑一次完整分析（打包后的端到端验收）
    if video and os.path.isfile(video):
        try:
            import time as _time
            import analyzer
            from battle_scope import load_battle_scope
            from contextlib import nullcontext
            from source_guard import protect_source
            configs, _loaded = analyzer.load_templates((400, 225))
            thr = {"pause": 0.7, "speed_1x": 0.7, "speed_2x": 0.7, "speed_0_2x": 0.7}
            stats = {}
            t0 = _time.perf_counter()
            with protect_source(video) if battle_scope_path else nullcontext(video) as source:
                ranges = load_battle_scope(battle_scope_path, source) if battle_scope_path else None
                states, diffs, ctx = analyzer.analyze_video_with_context(
                    source, configs, thr, (400, 225), 128, 8,
                    decode_backend="auto", match_backend="auto",
                    skip_identical=True, on_stats=stats.update, confirmed_battle_ranges=ranges)
            dt = _time.perf_counter() - t0
            uniq = {int(k): int(v) for k, v in zip(*__import__("numpy").unique(states, return_counts=True))}
            add("端到端分析", len(states) > 0,
                f"{len(states)} 帧 / {dt:.2f}s / {dt / max(1, len(states)) * 1000:.3f} ms/帧 / "
                f"解码={stats.get('decode_backend')} 匹配={stats.get('match_backend')} "
                f"进程内解码={bool(stats.get('native_inproc'))} / "
                f"状态分布={uniq} / context完整={ctx.get('complete')}")
        except Exception as exc:
            add("端到端分析", False, f"{type(exc).__name__}: {exc}")
    elif video:
        add("端到端分析", False, f"视频不存在: {video}")

    add("multiprocessing.freeze_support", True)

    report = os.path.join(os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False)
                                                          else __file__)), "check-report.txt")
    try:
        with open(report, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + f"\n\n结果: {'全部通过' if ok else '有失败项'}\n")
    except OSError:
        pass
    for line in lines:
        print(line, flush=True)
    return 0 if ok else 1


def _report_startup_error(msg: str) -> None:
    """上报启动期致命错误：有控制台写 stderr，无控制台冻结包落盘并弹窗提示。"""
    if sys.stderr is not None:
        with contextlib.suppress(OSError):
            sys.stderr.write(msg)
            sys.stderr.flush()
        return
    if not getattr(sys, "frozen", False):
        return
    err_path = os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "startup-error.txt")
    with contextlib.suppress(OSError):
        with open(err_path, "w", encoding="utf-8") as fh:
            fh.write(msg)
    if os.name == "nt" and os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen":
        with contextlib.suppress(Exception):
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, msg, "明日方舟剪辑工具", 0x10)


def main_qt(video=None, battle_scope_path=None) -> int:
    """启动 PySide6 Win11 Fluent 主界面。"""
    try:
        from qt_ui.main_window import run_qt_app
    except ImportError as exc:
        _report_startup_error(
            f"无法加载 PySide6 主界面（{exc}）。\n"
            "请安装 PySide6-Essentials（pip install PySide6-Essentials）。\n"
        )
        return 1
    return run_qt_app(video=video, battle_scope_path=battle_scope_path)


def main(video=None, battle_scope_path=None):
    """程序入口：启动 PySide6 界面。"""
    return main_qt(video=video, battle_scope_path=battle_scope_path)


def _parse_cli_args(argv=None):
    """解析命令行参数；支持直接拖放视频到 EXE，并在无控制台冻结包下安全上报参数错误。"""
    import argparse

    class _SafeArgumentParser(argparse.ArgumentParser):
        def _print_message(self, message, file=None):
            if not message:
                return
            if file is None:
                file = sys.stderr
            if file is None:
                _report_startup_error(message)
                return
            super()._print_message(message, file)

        def error(self, message):
            msg = f"{self.format_usage()}{self.prog}: error: {message}\n"
            if sys.stderr is None:
                _report_startup_error(msg)
                self.exit(2)
            super().error(message)

    parser = _SafeArgumentParser(description="明日方舟剪辑工具")
    parser.add_argument('--check', action='store_true', help='运行无界面自检')
    parser.add_argument('--video', help='打开原录像（自检时分析此录像）')
    parser.add_argument('--battle-scope', metavar='JSON', help='仅在与原片绑定的正常战斗区间启用双按钮')
    parser.add_argument('files', nargs='*', help='直接拖放到程序上的视频路径')
    args = parser.parse_args(argv)
    if args.video:
        args.video = _normalize_path_input(args.video)
    elif args.files:
        norm_files = [_normalize_path_input(p) for p in args.files]
        norm_files = [p for p in norm_files if p]
        picked = _pick_dropped_video(norm_files)
        args.video = picked if picked is not None else (norm_files[0] if norm_files else None)
    if args.battle_scope:
        args.battle_scope = _normalize_path_input(args.battle_scope)
    return parser, args


if __name__ == "__main__":
    # Windows 下 PyInstaller 冻结入口保留 freeze_support，防止子进程递归启动
    multiprocessing.freeze_support()
    parser, args = _parse_cli_args()
    if args.check:
        if args.battle_scope and not args.video:
            parser.error('--check 使用 --battle-scope 时也需要 --video')
        raise SystemExit(_run_check(args.video, args.battle_scope))
    rc = main(args.video, args.battle_scope)
    if isinstance(rc, int) and rc != 0:
        raise SystemExit(rc)
