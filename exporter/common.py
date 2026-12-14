"""exporter 公共常量、异常、共享缓存、编码参数与带进度 FFmpeg 运行器。"""

from __future__ import annotations

import math
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from dataclasses import dataclass

import numpy as np

import gpu_caps

_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


# 单次 ffmpeg 滤镜图里最多放多少个区间：区间数一多，滤镜图初始化会变得极慢
# 而且期间 ffmpeg 不输出 -progress，界面上看就是「卡住」
_MAX_RANGES_PER_CHUNK = 200


_MAX_GOP_FRAMES = 900          # 关键帧间隔上限（15s@60fps），超过就认为索引不可信


_KEYFRAME_CACHE: dict[str, tuple[float, list[int]]] = {}


_KEYFRAME_LOCKS: dict[str, threading.Lock] = {}


_AUDIO_CACHE: dict[str, bool] = {}


_CACHE_LOCK = threading.Lock()


class ExportCancelled(Exception):
    """用户取消导出。"""


class SourceCorruptError(RuntimeError):
    """源视频已损坏或被截断，禁止静默回退并立即中止导出。"""


class ProbeUnavailableError(RuntimeError):
    """工具未启动或未在时限内完成，不能据此判定媒体损坏。"""


def _video_input_args(path: str) -> list[str]:
    # MP4 系列从容器头取得轨道信息。仅处理视频时避免预解码未选中的音轨。
    # TS 等依赖流探测的格式仍沿用默认行为，选中的轨道始终严格解码。
    return ['-nofind_stream_info'] if os.path.splitext(path)[1].lower() in ('.mp4', '.mov', '.m4v') else []


_SOURCE_TRUNCATION_MARKERS = (
    "file ended prematurely",
    "unexpected eof",
    "premature end",
    "truncating packet",
    "partial file",
    "corrupt input packet",
    "packet corrupt",
    "ebml header parsing failed",
    "moov atom not found",
)

_SOURCE_CORRUPT_MARKERS = _SOURCE_TRUNCATION_MARKERS + (
    "invalid data found when processing input",
    "invalid nal unit size",
)


def _is_source_corrupt_error_text(text: str | None, *, truncation_only: bool = False) -> bool:
    """判定 FFmpeg/ffprobe 报错文本是否指向源媒体截断或容器损坏。"""
    if not text:
        return False
    low = str(text).lower()
    markers = _SOURCE_TRUNCATION_MARKERS if truncation_only else _SOURCE_CORRUPT_MARKERS
    return any(marker in low for marker in markers)


def _no_bframes_args(enc: str | None) -> list[str]:
    """返回禁用 B 帧参数（h264_amf 需额外显式传 -max_b_frames 0，防止 stderr 告警阻断精确导出）。"""
    if (enc or "").strip().lower() == "h264_amf":
        return ["-bf:v", "0", "-max_b_frames", "0"]
    return ["-bf:v", "0"]


def _check_export_cancelled(cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        raise ExportCancelled('已取消导出')


def check_source_output(video_path: str, output_path: str) -> None:
    """拦截输出路径指向原录像，防止导出覆盖或清理误删源文件。"""
    same_path = (
        os.path.normcase(os.path.realpath(video_path))
        == os.path.normcase(os.path.realpath(output_path))
    )
    if not same_path:
        try:
            same_path = os.path.samefile(video_path, output_path)
        except OSError:
            same_path = False
    if same_path:
        raise ValueError(f"输出会覆盖原录像，请选择其他输出路径：{output_path}")


@dataclass
class _FFmpegPipe:
    process: subprocess.Popen
    stderr_file: Any

    @property
    def stdin(self):
        if self.process.stdin is None:
            raise RuntimeError("FFmpeg stdin 不可用")
        return self.process.stdin


def _kept_frame_ranges(to_del: np.ndarray) -> list[tuple[int, int]]:
    """删除掩码 → 左闭右开的保留帧区间。"""
    ranges = []
    i = 0
    total = len(to_del)
    while i < total:
        if to_del[i]:
            i += 1
            continue
        start = i
        while i < total and not to_del[i]:
            i += 1
        ranges.append((start, i))
    return ranges


def _run_ffmpeg_progress(cmd: list[str], total_frames: int,
                         progress_cb=None, cancel_event=None,
                         ratio_base: float = 0.0, ratio_span: float = 1.0,
                         done_offset: int = 0,
                         timeout: float = 7200.0) -> tuple[bool, str]:
    """跑一个 ffmpeg，解析 `-progress pipe:1`，支持取消。

    输出用独立线程读进队列：ffmpeg 在滤镜图初始化阶段完全不输出，
    直接阻塞读 stdout 会让「取消」和「超时」都失效。
    """
    _check_export_cancelled(cancel_event)
    stderr_file = tempfile.TemporaryFile()
    try:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=stderr_file, text=True, encoding="utf-8", errors="replace",
            creationflags=_NO_WINDOW)
    except Exception as exc:
        stderr_file.close()
        return False, f"{type(exc).__name__}: {exc}"

    lines: queue.Queue = queue.Queue()

    def _pump():
        try:
            if proc.stdout is not None:
                for raw in proc.stdout:
                    lines.put(raw)
        finally:
            lines.put(None)

    pump = threading.Thread(target=_pump, daemon=True, name="ffmpeg-progress")
    pump.start()

    deadline = time.perf_counter() + timeout
    try:
        while True:
            _check_export_cancelled(cancel_event)
            if time.perf_counter() > deadline:
                return False, f"ffmpeg 超时（{timeout:.0f}s）"
            try:
                raw = lines.get(timeout=0.5)
            except queue.Empty:
                if proc.poll() is not None and lines.empty():
                    break
                continue
            if raw is None:
                break
            line = raw.strip()
            if not line or "=" not in line:
                continue
            key, _, value = line.partition("=")
            if progress_cb and key == "frame" and total_frames > 0:
                try:
                    done = int(value)
                except ValueError:
                    continue
                progress_cb(ratio_base + min(1.0, done / total_frames) * ratio_span,
                            done_offset + done)
        rc = proc.wait(timeout=30)
        stderr_file.seek(0)
        err = stderr_file.read().decode("utf-8", errors="replace").strip()
    except ExportCancelled:
        raise
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        with stderr_file:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            pump.join()
            if proc.stdout:
                proc.stdout.close()
    if rc != 0:
        return False, err[:1200] if err else f"ffmpeg 退出码 {rc}"
    return True, err


def _hwaccel_input_args(profile: gpu_caps.GpuProfile | None, *, use_gpu: bool = True) -> list[str]:
    """导出用的硬解输入参数（只取 -hwaccel，不指定 hwaccel_output_format，
    让 trim/concat 在内存帧上跑）。

    FFmpeg -hwaccels 仅反映编译期支持列表；必须结合实测的 profile.vendor 与 use_gpu
    约束候选，避免非 NVIDIA 主机误传 -hwaccel cuda 硬失败。
    """
    if profile is None or not use_gpu:
        return []
    vendor = (getattr(profile, "vendor", "") or "").strip().lower()
    candidates = {
        "nvidia": ("cuda", "d3d11va", "dxva2"),
        "intel": ("qsv", "d3d11va", "dxva2"),
        "amd": ("d3d11va", "dxva2"),
    }.get(vendor, ())
    if not candidates:
        return []
    have = {h.lower() for h in (profile.hwaccels or [])}
    for name in candidates:
        if name in have:
            return ["-hwaccel", name]
    return []


def _normalize_bitrate_mode(bitrate_mode: str | None) -> str:
    if bitrate_mode is None:
        return "quality"
    if not isinstance(bitrate_mode, str):
        raise ValueError(f"未知比特率模式：{bitrate_mode!r}")
    mode = bitrate_mode.strip().lower()
    if not mode:
        return "quality"
    if mode not in ("quality", "source", "custom"):
        raise ValueError(f"未知比特率模式：{bitrate_mode!r}")
    return mode


def _resolve_target_bitrate_kbps(
    video_path: str,
    bitrate_mode: str | None = "quality",
    bitrate_mbps: float | None = None,
    ffmpeg_path: str | None = None,
) -> int | None:
    mode = _normalize_bitrate_mode(bitrate_mode)
    if mode == "quality":
        return None
    if mode == "custom":
        if bitrate_mbps is None or isinstance(bitrate_mbps, bool):
            raise ValueError(f"自定义比特率必须为 0.1–500.0 Mbps 之间的有限数值：{bitrate_mbps!r}")
        try:
            val = float(bitrate_mbps)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"自定义比特率必须为有限数值：{bitrate_mbps!r}") from exc
        if not math.isfinite(val) or val < 0.1 or val > 500.0:
            raise ValueError(f"自定义比特率必须在 0.1–500.0 Mbps 之间：{bitrate_mbps!r}")
        return int(round(val * 1000.0))
    kbps = gpu_caps.probe_video_bitrate_kbps(video_path, ffmpeg_path=ffmpeg_path)
    if kbps is None or kbps <= 0:
        raise RuntimeError(
            "无法探测原片视频比特率，无法按原片比特率重编码；请改用「质量优先」或「自定义比特率」"
        )
    return kbps


def _encode_args(quality: int, use_gpu: bool, gpu_encoder: str,
                 ffmpeg: str, preset: str | None,
                 target_bitrate_kbps: int | None = None) -> list[str]:
    return gpu_caps.video_encoder_args(quality, use_gpu, gpu_encoder,
                                       ffmpeg_path=ffmpeg, preset=preset,
                                       target_bitrate_kbps=target_bitrate_kbps)


def _apply_cpu_threads(encode_args: list[str], threads: int | None) -> list[str]:
    """为软件编码器（libx264/libx265）设置 -threads，避免多路并发线程争抢。"""
    args = list(encode_args)
    if threads is None or threads < 1:
        return args
    enc_name = args[1] if len(args) > 1 else ""
    if enc_name not in ("libx264", "libx265"):
        return args
    t_str = str(int(threads))
    if "-threads" in args:
        idx = args.index("-threads")
        if idx + 1 < len(args):
            args[idx + 1] = t_str
        else:
            args.append(t_str)
    else:
        args += ["-threads", t_str]
    return args


def _fill_report(report: dict | None, **fields) -> None:
    if report is not None:
        report.update(fields)


def _resolve_hook(name: str, local_obj, orig_obj, owner_mod: str | None = None):
    """允许测试在当前子模块、定义子模块或包门面 exporter.<name> 上打补丁。"""
    if local_obj is not orig_obj:
        return local_obj
    if owner_mod:
        owner = sys.modules.get(owner_mod)
        if owner is not None:
            owner_obj = getattr(owner, name, orig_obj)
            if owner_obj is not orig_obj:
                return owner_obj
    pkg = sys.modules.get("exporter")
    if pkg is not None:
        pkg_obj = getattr(pkg, name, orig_obj)
        if pkg_obj is not orig_obj:
            return pkg_obj
    return local_obj
