"""Build portable generic x86-64 arknight_luma.dll from native/arknight_luma.c and FFmpeg 7.1."""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BUILD_DIR = ROOT / ".cache" / "v22-luma-build"
DEFAULT_OUTPUT = ROOT / "arknight_luma.dll"
DEFAULT_LEGACY_BUILD = ROOT / ".cache" / "p2-cpu-fvqweoyj" / "build"

CONFIGURE_FLAGS = (
    "--disable-everything",
    "--disable-autodetect",
    "--disable-doc",
    "--disable-programs",
    "--disable-network",
    "--disable-debug",
    "--disable-avdevice",
    "--disable-avfilter",
    "--disable-swresample",
    "--enable-swscale",
    "--enable-demuxer=mov,matroska",
    "--enable-parser=h264,aac",
    "--enable-decoder=h264,aac",
    "--enable-protocol=file",
    "--enable-gray",
    "--disable-shared",
    "--enable-static",
    "--arch=x86_64",
    "--target-os=mingw32",
    "--enable-x86asm",
    "--disable-iconv",
    "--disable-schannel",
)

STATIC_LIBS = (
    "libavformat/libavformat.a",
    "libavcodec/libavcodec.a",
    "libswscale/libswscale.a",
    "libavutil/libavutil.a",
)

WIN_LINK_LIBS = (
    "-lbcrypt", "-lole32", "-luuid", "-lws2_32", "-luser32",
    "-lsecur32", "-lpsapi", "-ladvapi32", "-latomic", "-lm",
)

_FORBIDDEN_CFG_RE = re.compile(
    r"(?:znver\d*|-march=(?!x86-64(?:\s|$))|-mavx|-mfma|-mbmi)",
    re.IGNORECASE,
)
_FORBIDDEN_INSN_RE = re.compile(
    r"(?:\b[yz]mm\d+\b|\b(?:vmov|vpadd|vpsub|vpsad|vpxor|vpand|vpor|vpmul|vfmadd|vzeroupper)\w*\b)",
    re.IGNORECASE,
)


def _tool_env(gcc_bin: Path, nasm_dir: Path, tmp_dir: Path) -> dict[str, str]:
    tmp_dir.mkdir(parents=True, exist_ok=True)
    sys_root = os.environ.get("SystemRoot", r"C:\Windows")
    path_parts = [str(gcc_bin), str(nasm_dir), str(Path(sys_root) / "System32"), sys_root]
    return dict(
        os.environ,
        HOME=str(tmp_dir),
        TMPDIR=tmp_dir.as_posix(),
        TMP=str(tmp_dir),
        TEMP=str(tmp_dir),
        PATH=os.pathsep.join(path_parts),
        LC_ALL="C",
    )


def _run(cmd: list[str], *, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    print("[build_luma]", " ".join(cmd), flush=True)
    return subprocess.run(cmd, cwd=str(cwd), env=env, check=True)


def _copy_clean_ffmpeg_src(src_dir: Path, dst_dir: Path) -> None:
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    skip_suffixes = {".o", ".d", ".a", ".dll", ".exe", ".pc"}

    def _ignore(_cur: str, names: list[str]) -> set[str]:
        return {n for n in names if Path(n).suffix.lower() in skip_suffixes}

    print(f"[build_luma] Copying FFmpeg source {src_dir} -> {dst_dir} ...", flush=True)
    shutil.copytree(src_dir, dst_dir, ignore=_ignore)


def _check_config_mak_portable(config_mak: Path) -> None:
    text = config_mak.read_text(encoding="utf-8", errors="replace")
    for line in text.splitlines():
        if line in ("CONFIG_GPL=yes", "CONFIG_NONFREE=yes"):
            raise RuntimeError(f"Forbidden license config {line!r} found in {config_mak}")
        if line.startswith("FFMPEG_CONFIGURATION=") and (
            "--enable-gpl" in line or "--enable-nonfree" in line
        ):
            raise RuntimeError(f"Forbidden license flag in {config_mak}: {line}")
        if line.startswith(("FFMPEG_CONFIGURATION=", "CFLAGS=", "OPTFLAGS=", "CPUFLAGS=")):
            m = _FORBIDDEN_CFG_RE.search(line)
            if m:
                raise RuntimeError(
                    f"Non-portable CPU flag {m.group(0)!r} found in {config_mak}: {line}"
                )


def ensure_ffmpeg_libs(
    ffmpeg_src: Path,
    ffmpeg_build: Path,
    gcc_bin: Path,
    nasm_dir: Path,
    tmp_dir: Path,
    *,
    jobs: int,
    rebuild: bool = False,
) -> Path:
    env = _tool_env(gcc_bin, nasm_dir, tmp_dir)
    libs = [ffmpeg_build / rel for rel in STATIC_LIBS]
    config_mak = ffmpeg_build / "ffbuild" / "config.mak"
    if not rebuild and config_mak.is_file() and all(p.is_file() for p in libs):
        _check_config_mak_portable(config_mak)
        print(f"[build_luma] Reusing portable FFmpeg libs in {ffmpeg_build}", flush=True)
        return ffmpeg_build

    if not ffmpeg_src.is_dir() or not (ffmpeg_src / "configure").is_file():
        raise FileNotFoundError(f"FFmpeg source tree not found: {ffmpeg_src}")
    _copy_clean_ffmpeg_src(ffmpeg_src, ffmpeg_build)
    if (ffmpeg_build / "ffbuild" / "config.mak").is_file():
        _run([str(gcc_bin / "make.exe"), "distclean"], cwd=ffmpeg_build, env=env)
    _run([str(gcc_bin / "sh.exe"), "./configure", *CONFIGURE_FLAGS], cwd=ffmpeg_build, env=env)
    _check_config_mak_portable(config_mak)
    _run([str(gcc_bin / "make.exe"), f"-j{max(1, int(jobs))}", "-s"], cwd=ffmpeg_build, env=env)
    missing = [str(p) for p in libs if not p.is_file()]
    if missing:
        raise FileNotFoundError(f"FFmpeg static libs missing after build: {missing}")
    return ffmpeg_build


def verify_portable_object(obj_path: Path, objdump_exe: Path, env: dict[str, str]) -> None:
    res = subprocess.run(
        [str(objdump_exe), "-d", str(obj_path)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    hits = _FORBIDDEN_INSN_RE.findall(res.stdout)
    if hits:
        sample = ", ".join(sorted(set(hits))[:10])
        raise RuntimeError(f"Non-portable SIMD instructions found in {obj_path.name}: {sample}")
    print(f"[build_luma] Portable x86-64 disassembly check PASS ({obj_path.name})", flush=True)


def smoke_test_dll(dll_path: Path) -> None:
    code = (
        "import ctypes, sys, numpy as np\n"
        "lib = ctypes.CDLL(sys.argv[1])\n"
        "lib.luma_abi_version.restype = ctypes.c_int\n"
        "lib.luma_held_size.restype = ctypes.c_int\n"
        "lib.luma_diff.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]\n"
        "lib.luma_diff.restype = None\n"
        "abi, hsz = lib.luma_abi_version(), lib.luma_held_size()\n"
        "assert abi == 1 and hsz > 0, (abi, hsz)\n"
        "a = np.full((2, 225, 400), 10, dtype=np.uint8); a[1] = 25\n"
        "out = np.zeros(2, dtype=np.float64)\n"
        "lib.luma_diff(a.ctypes.data, None, out.ctypes.data, 2)\n"
        "assert out[0] == 0.0 and out[1] == 15.0, out.tolist()\n"
        "print(f'abi={abi}, held_size={hsz}')\n"
    )
    res = subprocess.run(
        [sys.executable, "-B", "-c", code, str(dll_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=True,
    )
    print(f"[build_luma] Smoke test PASS ({res.stdout.strip()})", flush=True)


def build_dll(
    *,
    c_src: Path,
    ffmpeg_build: Path,
    gcc_bin: Path,
    nasm_dir: Path,
    tmp_dir: Path,
    output: Path,
) -> Path:
    env = _tool_env(gcc_bin, nasm_dir, tmp_dir)
    gcc = str(gcc_bin / "gcc.exe")
    objdump = gcc_bin / "objdump.exe"
    libs = [(ffmpeg_build / rel).as_posix() for rel in STATIC_LIBS]
    common_flags = [
        "-O3", "-march=x86-64", "-fno-fast-math",
        "-Wall", "-Wextra", "-Werror=implicit-function-declaration",
        "-I" + ffmpeg_build.as_posix(),
    ]
    with tempfile.TemporaryDirectory(dir=str(tmp_dir)) as work:
        work_dir = Path(work)
        obj_file = work_dir / "arknight_luma.o"
        _run([gcc, *common_flags, "-c", str(c_src), "-o", str(obj_file)], cwd=work_dir, env=env)
        if objdump.is_file():
            verify_portable_object(obj_file, objdump, env)
        staged = work_dir / output.name
        _run(
            [
                gcc, "-O3", "-march=x86-64", "-fno-fast-math", "-static", "-shared",
                str(obj_file), "-o", str(staged),
                "-Wl,--start-group", *libs, "-Wl,--end-group",
                *WIN_LINK_LIBS,
            ],
            cwd=work_dir,
            env=env,
        )
        smoke_test_dll(staged)
        output.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staged, output)
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    size_mb = output.stat().st_size / (1024 * 1024)
    print(f"[build_luma] Built {output} ({size_mb:.2f} MiB, sha256={digest[:16]}...)", flush=True)
    return output


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ffmpeg-src", type=Path, default=DEFAULT_LEGACY_BUILD / "ffmpeg-7.1")
    ap.add_argument("--toolchain", type=Path, default=DEFAULT_LEGACY_BUILD / "w64devkit" / "bin")
    ap.add_argument("--nasm-dir", type=Path, default=DEFAULT_LEGACY_BUILD)
    ap.add_argument("--build-dir", type=Path, default=DEFAULT_BUILD_DIR)
    ap.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    ap.add_argument("--jobs", type=int, default=min(12, os.cpu_count() or 8))
    ap.add_argument("--rebuild-libs", action="store_true")
    args = ap.parse_args(argv)

    tmp_dir = args.build_dir / "tmp"
    ffmpeg_build = ensure_ffmpeg_libs(
        args.ffmpeg_src,
        args.build_dir / "ffmpeg-x86_64",
        args.toolchain,
        args.nasm_dir,
        tmp_dir,
        jobs=args.jobs,
        rebuild=args.rebuild_libs,
    )
    build_dll(
        c_src=ROOT / "native" / "arknight_luma.c",
        ffmpeg_build=ffmpeg_build,
        gcc_bin=args.toolchain,
        nasm_dir=args.nasm_dir,
        tmp_dir=tmp_dir,
        output=args.output,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
