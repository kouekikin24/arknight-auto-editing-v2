# -*- mode: python ; coding: utf-8 -*-
# PyInstaller 打包配置（onefile + windowed）
#
# 关键点：
#   * templates_* / source_images_* / qt_ui/assets 内嵌进单文件 EXE（外层 ZIP 只留 97 KB templates_*）；
#   * 显式排除 torch / tensorflow / librosa / pandas / PIL / imageio 等不需要的重型包；
#   * 仅按静态分析按需打包标准库，不再全量打包标准库（D-043 已剥离运行期 torch 动态加载）；
#   * Windows 下动态写入与 pyproject.toml 同步的 EXE 版本元数据。
#
# 由 tools/build_windows.py 调用并传入 AAE_EXE_NAME / AAE_APP_VERSION。

import os
import re
import sys

SPEC_DIR = os.path.abspath(SPECPATH)
ROOT = SPEC_DIR if os.path.isfile(os.path.join(SPEC_DIR, "main.py")) \
    else os.path.dirname(SPEC_DIR)
sys.path.insert(0, os.path.join(ROOT, 'tools'))
from package_components import check_tool_layout


def _read_app_version(root: str) -> str:
    env_ver = (os.environ.get("AAE_APP_VERSION") or "").strip()
    if env_ver:
        return env_ver
    with open(os.path.join(root, "pyproject.toml"), encoding="utf-8") as fh:
        match = re.search(r'^version\s*=\s*"([^"/\\]+)"\s*$', fh.read(), re.M)
    if not match:
        raise ValueError("Cannot find version in pyproject.toml")
    return match.group(1)


def _build_win_version_info(version_str: str, exe_name: str):
    if sys.platform != "win32":
        return None
    from PyInstaller.utils.win32.versioninfo import (
        FixedFileInfo,
        StringFileInfo,
        StringStruct,
        StringTable,
        VarFileInfo,
        VarStruct,
        VSVersionInfo,
    )
    nums = [int(p) for p in re.findall(r"\d+", version_str)[:4]]
    while len(nums) < 4:
        nums.append(0)
    ver_tuple = tuple(nums[:4])
    ver_dotted = ".".join(str(n) for n in ver_tuple)
    return VSVersionInfo(
        ffi=FixedFileInfo(
            filevers=ver_tuple,
            prodvers=ver_tuple,
            mask=0x3F,
            flags=0x0,
            OS=0x40004,
            fileType=0x1,
            subtype=0x0,
            date=(0, 0),
        ),
        kids=[
            StringFileInfo([
                StringTable(
                    "080404B0",
                    [
                        StringStruct("CompanyName", "arknight-auto-editing-v2"),
                        StringStruct("FileDescription", "明日方舟可视化剪暂停与变速工具"),
                        StringStruct("FileVersion", ver_dotted),
                        StringStruct("InternalName", exe_name),
                        StringStruct("LegalCopyright", "MIT License — Based on liemark/arknight-auto-editing"),
                        StringStruct("OriginalFilename", f"{exe_name}.exe"),
                        StringStruct("ProductName", "明日方舟剪辑工具"),
                        StringStruct("ProductVersion", version_str),
                    ],
                )
            ]),
            VarFileInfo([VarStruct("Translation", [0x0804, 1200])]),
        ],
    )


APP_VERSION = _read_app_version(ROOT)
EXE_NAME = os.environ.get("AAE_EXE_NAME") or "剪暂停v2"

DATA_DIRS = [
    "templates_pause", "templates_1x", "templates_2x", "templates_play", "templates_battle",
    "source_images_pause", "source_images_1x", "source_images_2x", "source_images_play",
    "qt_ui/assets",
]

for asset in (
    "templates_battle/triangle.png",
    "templates_play/Screenshot_20251103-024858.png",
):
    if not os.path.isfile(os.path.join(ROOT, asset)):
        raise FileNotFoundError(f"Missing battle icon asset: {asset}")

datas = [(os.path.join(ROOT, d), d) for d in DATA_DIRS
         if os.path.isdir(os.path.join(ROOT, d))]


def _find_qtbase_zh_qm() -> str:
    import PySide6
    from PySide6.QtCore import QLibraryInfo

    candidates = []
    ql_dir = QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)
    if ql_dir:
        candidates.append(os.path.join(ql_dir, "qtbase_zh_CN.qm"))
    candidates.append(
        os.path.join(os.path.dirname(os.path.abspath(PySide6.__file__)), "translations", "qtbase_zh_CN.qm")
    )
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    raise FileNotFoundError("Missing PySide6 Chinese translation file: qtbase_zh_CN.qm")


datas.append((_find_qtbase_zh_qm(), "PySide6/translations"))

EXCLUDES = [
    "imageio", "imageio_ffmpeg", "PIL", "Pillow",
    "torch", "torchvision", "torchaudio", "torch_directml", "torchgen",
    "tensorflow", "keras", "tensorboard", "tensorflow_io",
    "transformers", "tokenizers", "safetensors", "huggingface_hub", "hf_xet",
    "librosa", "soundfile", "audioread", "soxr", "pyloudnorm", "scaper",
    "audiomentations", "pyroomacoustics", "fast_mp3_augment", "loudness",
    "pandas", "narwhals", "pyarrow",
    "scipy", "sklearn", "joblib", "numba", "llvmlite",
    "matplotlib", "contourpy", "fonttools", "kiwisolver", "cycler",
    "networkx", "sympy", "mpmath",
    "UnityPy", "texture2ddecoder", "etcpak", "faiss", "faiss_cpu",
    "IPython", "jupyter", "notebook", "pytest",
    "setuptools", "pip", "pkg_resources",
    # 标准库里用不到的大块头
    "idlelib", "lib2to3", "ensurepip", "venv", "turtledemo", "test", "tkinter", "tkinter.test",
]

hiddenimports = [
    "PySide6.QtSvg",
]

a = Analysis(
    [os.path.join(ROOT, "main.py")],
    pathex=[ROOT],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDES,
    noarchive=False,
    optimize=0,
)
check_tool_layout((name for name, _, _ in [*a.binaries, *a.datas]), (), 'onefile')
pyz = PYZ(a.pure)   # noqa: F821

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name=EXE_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=None,
    version=_build_win_version_info(APP_VERSION, EXE_NAME),
)
