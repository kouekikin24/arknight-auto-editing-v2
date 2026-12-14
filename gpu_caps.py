# gpu_caps.py —— GPU / FFmpeg 能力探测、导出硬编与编码参数

from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field, asdict

import cv2

import app_core
from media_utils import VideoFileKey, video_file_key

_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

# ===============================================================
#  编码器清单
# ===============================================================

# 顺序 = 能力优先级（新编码器在前，便于用户手动挑更高压缩率）
ENCODER_ORDER = [
    "av1_nvenc", "hevc_nvenc", "h264_nvenc",
    "av1_qsv", "hevc_qsv", "h264_qsv",
    "av1_amf", "hevc_amf", "h264_amf",
    "h264_videotoolbox", "hevc_videotoolbox",
]

VENDOR_OF_ENCODER = {
    "av1_nvenc": "nvidia", "hevc_nvenc": "nvidia", "h264_nvenc": "nvidia",
    "av1_qsv": "intel", "hevc_qsv": "intel", "h264_qsv": "intel",
    "av1_amf": "amd", "hevc_amf": "amd", "h264_amf": "amd",
    "h264_videotoolbox": "apple", "hevc_videotoolbox": "apple",
}

VENDOR_LABEL = {"nvidia": "NVIDIA", "amd": "AMD", "intel": "Intel",
                "apple": "Apple", "none": "无硬件加速"}

# 「自动」选默认编码器时的偏好：h264 兼容性最好，其次 hevc、av1。
# 列表顺序仍按压缩率排，供用户手动选择。
DEFAULT_ENCODER_PREFERENCE = [
    "h264_nvenc", "hevc_nvenc", "av1_nvenc",
    "h264_qsv", "hevc_qsv", "av1_qsv",
    "h264_amf", "hevc_amf", "av1_amf",
    "h264_videotoolbox", "hevc_videotoolbox",
]

_PRESET_SETS = {
    "nvenc": ["p1", "p2", "p3", "p4", "p5", "p6", "p7"],
    "qsv": ["veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"],
    "amf": ["speed", "balanced", "quality"],
    "x26x": ["ultrafast", "superfast", "veryfast", "faster", "fast", "medium",
             "slow", "slower", "veryslow"],
}

# ===============================================================
#  FFmpeg 定位与信息
# ===============================================================

_PROBE_LOCK = threading.Lock()          # 探测串行化，避免并发抢 GPU 造成假阴性
_INFO_LOCK = threading.Lock()
_FFMPEG_INFO_CACHE: dict[str, dict] = {}
_ENCODER_CACHE: dict[str, bool] = {}
_BITRATE_PROBE_LOCK = threading.Lock()
_BITRATE_PROBE_CACHE: dict[tuple[VideoFileKey, str], int] = {}
_PROFILE_LOCK = threading.Lock()
_PROFILE_MEM: "GpuProfile | None" = None
_PROFILE_MEM_KEY: str | None = None

_BUNDLED_FFMPEG_NAMES = ("ffmpeg.exe", "ffmpeg") if sys.platform == "win32" else ("ffmpeg",)


def resolve_ffmpeg_path(ffmpeg_path: str | None = None) -> str:
    """显式路径 → 内置(exe 目录/解包目录) → PATH。"""
    if ffmpeg_path:
        p = os.path.expanduser(str(ffmpeg_path).strip())
        if p and os.path.isfile(p):
            return os.path.abspath(p)
        found = shutil.which(p) if p else None
        if found:
            return found
        raise FileNotFoundError(f"FFmpeg not found: {ffmpeg_path}")

    for base in (app_core.base_dir(), app_core.bundle_dir()):
        for name in _BUNDLED_FFMPEG_NAMES:
            cand = os.path.join(base, name)
            if os.path.isfile(cand):
                return os.path.abspath(cand)

    found = shutil.which("ffmpeg")
    if found:
        return found

    raise FileNotFoundError(
        "未找到 FFmpeg：程序目录和 PATH 中都没有。"
        "请在「基本」页指定 ffmpeg.exe 路径（硬件编码需要完整构建，"
        "例如 Gyan/BtbN 的 full/gpl 版本）。"
    )


def _run(args: list[str], timeout: float = 20.0, text: bool = True):
    return subprocess.run(
        args, check=False, capture_output=True, timeout=timeout,
        text=text, encoding="utf-8" if text else None,
        errors="replace" if text else None,
        creationflags=_NO_WINDOW,
    )


def ffmpeg_info(ffmpeg_path: str | None = None, force: bool = False) -> dict:
    """{path, version, hwaccels, encoders_text}（按路径缓存）。"""
    exe = resolve_ffmpeg_path(ffmpeg_path)
    key = os.path.normcase(exe)
    with _INFO_LOCK:
        cached = _FFMPEG_INFO_CACHE.get(key)
    if cached is not None and not force:
        return cached

    info = {"path": exe, "version": "", "hwaccels": [], "encoders_text": "", "error": ""}
    try:
        res = _run([exe, "-hide_banner", "-version"], timeout=15)
        first = (res.stdout or "").splitlines()
        info["version"] = (first[0].strip() if first else "")[:200]
    except Exception as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"

    try:
        res = _run([exe, "-hide_banner", "-hwaccels"], timeout=15)
        names = []
        for line in (res.stdout or "").splitlines():
            line = line.strip()
            if not line or line.lower().startswith("hardware acceleration"):
                continue
            names.append(line)
        info["hwaccels"] = names
    except Exception as exc:
        info["error"] = info["error"] or f"{type(exc).__name__}: {exc}"

    try:
        res = _run([exe, "-hide_banner", "-encoders"], timeout=20)
        info["encoders_text"] = res.stdout or ""
    except Exception as exc:
        info["error"] = info["error"] or f"{type(exc).__name__}: {exc}"

    with _INFO_LOCK:
        _FFMPEG_INFO_CACHE[key] = info
    return info


def _encoder_listed(info: dict, enc: str) -> bool:
    text = info.get("encoders_text") or ""
    return bool(text) and re.search(rf"^\s*\S+\s+{re.escape(enc)}\s", text, re.MULTILINE) is not None


def has_encoder(enc: str, ffmpeg_path: str | None = None) -> bool:
    try:
        return _encoder_listed(ffmpeg_info(ffmpeg_path), enc)
    except FileNotFoundError:
        return False


# ===============================================================
#  编码器实测
# ===============================================================

def encoder_probe_args(enc: str) -> list[str]:
    if enc.endswith("_nvenc"):
        return ["-c:v", enc, "-preset", "p4", "-cq", "24"]
    if enc.endswith("_qsv"):
        return ["-c:v", enc, "-global_quality", "24"]
    if enc.endswith("_amf"):
        return ["-c:v", enc, "-usage", "transcoding", "-quality", "speed",
                "-rc", "cqp", "-qp_i", "24", "-qp_p", "24"]
    if enc.endswith("_videotoolbox"):
        return ["-c:v", enc, "-q:v", "50"]
    return ["-c:v", enc]


def probe_encoder(enc: str, ffmpeg_path: str | None = None,
                  timeout: float = 12.0, use_cache: bool = True) -> bool:
    """实测编码器能否初始化。

    只有「ffmpeg 正常退出并报错」才缓存 False；超时/驱动初始化等瞬时失败
    不缓存，下次重试。
    """
    try:
        exe = resolve_ffmpeg_path(ffmpeg_path)
    except FileNotFoundError:
        return False
    cache_key = f"{enc}|{os.path.normcase(exe)}"
    with _PROBE_LOCK:
        if use_cache and cache_key in _ENCODER_CACHE:
            return _ENCODER_CACHE[cache_key]
        try:
            res = subprocess.run(
                [exe, "-hide_banner", "-loglevel", "error",
                 "-f", "lavfi", "-i", "testsrc2=s=1280x720:r=30:d=0.1",
                 *encoder_probe_args(enc), "-f", "null", "-"],
                check=False, capture_output=True, timeout=timeout,
                creationflags=_NO_WINDOW)
        except FileNotFoundError:
            _ENCODER_CACHE[cache_key] = False
            return False
        except Exception:
            return False
        ok = res.returncode == 0
        _ENCODER_CACHE[cache_key] = ok
        return ok


def list_gpu_encoders(ffmpeg_path: str | None = None) -> list[str]:
    """ffmpeg 里「存在」的硬件编码器（未实测）。"""
    try:
        info = ffmpeg_info(ffmpeg_path)
    except FileNotFoundError:
        return []
    return [enc for enc in ENCODER_ORDER if _encoder_listed(info, enc)]


def list_working_gpu_encoders(ffmpeg_path: str | None = None) -> list[str]:
    return [e for e in list_gpu_encoders(ffmpeg_path)
            if probe_encoder(e, ffmpeg_path=ffmpeg_path)]


def default_encoder(working: list[str]) -> str:
    for enc in DEFAULT_ENCODER_PREFERENCE:
        if enc in working:
            return enc
    return "libx264"


def resolve_gpu_encoder(gpu_encoder: str | None,
                        ffmpeg_path: str | None = None) -> str | None:
    """把用户选择解析成实测可用的编码器；不可用返回 None（调用方回退 CPU）。"""
    selected = (gpu_encoder or "").strip()
    if selected and selected.startswith("libx"):
        return None
    if selected:
        return selected if probe_encoder(selected, ffmpeg_path=ffmpeg_path) else None
    working = list_working_gpu_encoders(ffmpeg_path)
    return default_encoder(working) if working else None


def resolve_video_encoder(use_gpu: bool, gpu_encoder: str | None,
                          ffmpeg_path: str | None = None) -> tuple[str, str | None]:
    """统一解析最终视频编码器，返回 (encoder, fallback_reason)。"""
    selected = (gpu_encoder or "").strip()
    if selected in ("", "自动"):
        if not use_gpu:
            return "libx264", None
        working = list_working_gpu_encoders(ffmpeg_path)
        if working:
            return default_encoder(working), None
        return "libx264", "未检测到实测可用的硬件编码器，回退 libx264"
    if selected == "libx265":
        if has_encoder("libx265", ffmpeg_path) and probe_encoder("libx265", ffmpeg_path=ffmpeg_path):
            return "libx265", None
        return "libx264", "当前 FFmpeg 不支持 libx265，回退 libx264"
    if selected == "libx264":
        return "libx264", None
    if not use_gpu:
        return "libx264", f"已关闭 GPU 导出加速，{selected} 改用 libx264"
    if probe_encoder(selected, ffmpeg_path=ffmpeg_path):
        return selected, None
    return "libx264", f"硬件编码器 {selected} 不可用，回退 libx264"


# ===============================================================
#  编码参数
# ===============================================================

def preset_options(enc: str) -> list[str]:
    if enc.endswith("_nvenc"):
        return list(_PRESET_SETS["nvenc"])
    if enc.endswith("_qsv"):
        return list(_PRESET_SETS["qsv"])
    if enc.endswith("_amf"):
        return list(_PRESET_SETS["amf"])
    if enc.startswith("libx"):
        return list(_PRESET_SETS["x26x"])
    return []


def default_preset(enc: str) -> str:
    if enc.endswith("_nvenc"):
        return "p4"
    if enc.endswith("_qsv"):
        return "veryfast"
    if enc.endswith("_amf"):
        return "speed"
    if enc.startswith("libx"):
        return "veryfast"
    return ""


def _qp_from_quality(quality: int) -> int:
    """UI 的「质量 0-10」→ 量化参数（18 最好 … 28 最省）。"""
    q = max(0, min(10, int(quality)))
    return 18 + (10 - q)


_VIDEO_BITRATE_RE = re.compile(
    r"Stream\s+#0:\d+[^\r\n]*\bVideo:[^\r\n]*?[\s,](\d+(?:\.\d+)?)\s*(kb/s|Mb/s)(?=\s|,|$)",
    re.IGNORECASE,
)
_AUDIO_BITRATE_RE = re.compile(
    r"Stream\s+#0:\d+[^\r\n]*\bAudio:[^\r\n]*?[\s,](\d+(?:\.\d+)?)\s*(kb/s|Mb/s)(?=\s|,|$)",
    re.IGNORECASE,
)
_DURATION_RE = re.compile(r"\bDuration:\s*(\d+):(\d{2}):(\d+(?:\.\d+)?)")
_CONTAINER_BITRATE_RE = re.compile(
    r"\bDuration:[^\r\n]*?\bbitrate:\s*(\d+(?:\.\d+)?)\s*(kb/s|Mb/s)(?=\s|,|$)",
    re.IGNORECASE,
)


def _bitrate_to_kbps(val_str: str, unit_str: str) -> float:
    val = float(val_str)
    return val * 1000.0 if unit_str.lower() == "mb/s" else val


def parse_ffmpeg_bitrate_kbps(
    stderr_text: str,
    file_size_bytes: int | None = None,
) -> int | None:
    """从 ffmpeg -i stderr 文本解析视频流比特率（kb/s）。

    优先级：
    1. Video 流直接标注的 kb/s 或 Mb/s；
    2. 容器 Duration 行 bitrate 扣除已识别 Audio 流码率（结果 > 0 时）；
    3. 容器 bitrate 为 N/A 时用 file_size_bytes / Duration 估算再扣减音频码率。
    """
    text = stderr_text or ""
    for m in _VIDEO_BITRATE_RE.finditer(text):
        kbps = int(round(_bitrate_to_kbps(m.group(1), m.group(2))))
        if kbps > 0:
            return kbps

    audio_kbps = sum(
        _bitrate_to_kbps(m.group(1), m.group(2))
        for m in _AUDIO_BITRATE_RE.finditer(text)
    )
    m_br = _CONTAINER_BITRATE_RE.search(text)
    if m_br:
        total_kbps = _bitrate_to_kbps(m_br.group(1), m_br.group(2))
        if total_kbps > 0:
            raw_val = (
                total_kbps - audio_kbps
                if audio_kbps > 0 and (total_kbps - audio_kbps) > 0
                else total_kbps
            )
            val = int(round(raw_val))
            if val > 0:
                return val

    m_dur = _DURATION_RE.search(text)
    if m_dur and file_size_bytes is not None and file_size_bytes > 0:
        h, mi, s = int(m_dur.group(1)), int(m_dur.group(2)), float(m_dur.group(3))
        dur_sec = h * 3600.0 + mi * 60.0 + s
        if dur_sec > 0:
            est_kbps = round(float(file_size_bytes) * 8.0 / dur_sec / 1000.0)
            if audio_kbps > 0 and (est_kbps - audio_kbps) > 0:
                est_kbps = round(est_kbps - audio_kbps)
            if est_kbps > 0:
                return int(est_kbps)
    return None


def probe_video_bitrate_kbps(
    video_path: str,
    ffmpeg_path: str | None = None,
    timeout: float = 15.0,
) -> int | None:
    """仅调用 ffmpeg -i 探测原片视频比特率（kb/s），不依赖可选 ffprobe。"""
    try:
        exe = resolve_ffmpeg_path(ffmpeg_path)
    except FileNotFoundError:
        return None
    identity = video_file_key(video_path)
    cache_key = (identity, os.path.normcase(exe)) if identity is not None else None
    if cache_key is not None:
        with _BITRATE_PROBE_LOCK:
            cached = _BITRATE_PROBE_CACHE.get(cache_key)
        if cached is not None and cached > 0:
            return cached
    try:
        res = _run([exe, "-hide_banner", "-nostdin", "-i", video_path], timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    if identity is not None and video_file_key(video_path) != identity:
        return None
    try:
        file_size = identity[4] if identity is not None else os.path.getsize(video_path)
    except OSError:
        file_size = None
    kbps = parse_ffmpeg_bitrate_kbps(res.stderr or "", file_size_bytes=file_size)
    if cache_key is not None and kbps is not None and kbps > 0:
        with _BITRATE_PROBE_LOCK:
            _BITRATE_PROBE_CACHE[cache_key] = kbps
    return kbps


def encoder_cmd_args(enc: str, quality: int, preset: str | None = None,
                     *, target_bitrate_kbps: int | None = None) -> list[str]:
    valid = preset_options(enc)
    if preset and valid and preset not in valid:
        fallback = default_preset(enc)
        app_core.warn(
            f"编码器 {enc} 不支持预设 {preset!r}，已回退默认预设 {fallback!r}",
            "gpu",
        )
        preset = fallback
    if target_bitrate_kbps is not None:
        if isinstance(target_bitrate_kbps, bool) or not math.isfinite(target_bitrate_kbps) or target_bitrate_kbps <= 0:
            raise ValueError(f"目标比特率必须为正数：{target_bitrate_kbps!r}")
        kbps = max(100, int(round(target_bitrate_kbps)))
        maxrate = max(kbps + 100, int(round(kbps * 1.5)))
        bufsize = max(kbps * 2, int(round(kbps * 2.0)))
        vbr = ["-b:v", f"{kbps}k", "-maxrate", f"{maxrate}k", "-bufsize", f"{bufsize}k"]
        if enc.endswith("_nvenc"):
            args = ["-c:v", enc, "-preset", preset or default_preset(enc),
                    "-tune", "hq", "-rc", "vbr", *vbr]
            if enc != "av1_nvenc":
                args += ["-spatial-aq", "1", "-rc-lookahead", "20"]
            return args
        if enc.endswith("_qsv"):
            return ["-c:v", enc, "-preset", preset or default_preset(enc), *vbr]
        if enc.endswith("_amf"):
            return ["-c:v", enc, "-usage", "transcoding",
                    "-quality", preset or default_preset(enc),
                    "-rc", "vbr_peak", *vbr]
        if enc.endswith("_videotoolbox"):
            return ["-c:v", enc, *vbr]
        if enc == "libx265":
            return ["-c:v", "libx265", "-preset", preset or default_preset(enc),
                    *vbr, "-tag:v", "hvc1", "-x265-params", "log-level=error"]
        if enc == "libx264":
            return ["-c:v", "libx264", "-preset", preset or default_preset(enc), *vbr]
        return ["-c:v", enc, *vbr]

    qp = str(_qp_from_quality(quality))
    if enc.endswith("_nvenc"):
        args = ["-c:v", enc, "-preset", preset or default_preset(enc),
                "-tune", "hq", "-rc", "vbr", "-cq", qp, "-b:v", "0"]
        if enc != "av1_nvenc":
            args += ["-spatial-aq", "1", "-rc-lookahead", "20"]
        return args
    if enc.endswith("_qsv"):
        return ["-c:v", enc, "-preset", preset or default_preset(enc),
                "-global_quality", qp]
    if enc.endswith("_amf"):
        args = ["-c:v", enc, "-usage", "transcoding",
                "-quality", preset or default_preset(enc),
                "-rc", "cqp", "-qp_i", qp, "-qp_p", qp]
        if enc == "h264_amf":
            args += ["-qp_b", qp]
        return args
    if enc.endswith("_videotoolbox"):
        return ["-c:v", enc, "-q:v", qp]
    if enc == "libx265":
        return ["-c:v", "libx265", "-preset", preset or default_preset(enc),
                "-crf", qp, "-tag:v", "hvc1", "-x265-params", "log-level=error"]
    if enc == "libx264":
        return ["-c:v", "libx264", "-preset", preset or default_preset(enc), "-crf", qp]
    return ["-c:v", enc, "-q:v", qp]


def video_encoder_args(quality: int, use_gpu: bool, gpu_encoder: str,
                       ffmpeg_path: str | None = None,
                       preset: str | None = None,
                       *, target_bitrate_kbps: int | None = None) -> list[str]:
    enc, reason = resolve_video_encoder(use_gpu, gpu_encoder, ffmpeg_path=ffmpeg_path)
    if reason:
        app_core.warn(reason, "gpu")
    return encoder_cmd_args(enc, quality, preset, target_bitrate_kbps=target_bitrate_kbps) + \
        ["-pix_fmt", "yuv420p", "-threads", "0"]



# ===============================================================
#  计算设备
# ===============================================================

def cpu_count() -> int:
    return max(1, os.cpu_count() or 1)


def open_video_capture(path: str):
    """打开视频采集器，优先硬件解码（Windows 上 D3D11VA 对三家通用）。

    失败自动回退普通打开，像素语义不变。
    """
    try:
        cap = cv2.VideoCapture(path, cv2.CAP_FFMPEG,
                               [cv2.CAP_PROP_HW_ACCELERATION, cv2.VIDEO_ACCELERATION_ANY])
        if cap.isOpened():
            return cap
        cap.release()
    except Exception:
        pass
    return cv2.VideoCapture(path)



# ===============================================================
#  GpuProfile
# ===============================================================

@dataclass
class GpuProfile:
    vendor: str = "none"
    device_name: str = ""
    ffmpeg_path: str = ""
    ffmpeg_version: str = ""
    hwaccels: list[str] = field(default_factory=list)
    encoders_listed: list[str] = field(default_factory=list)
    encoders_working: list[str] = field(default_factory=list)
    encoder: str = ""
    export_workers: int = 1
    notes: list[str] = field(default_factory=list)
    probed_at: float = 0.0
    from_cache: bool = False

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "GpuProfile":
        known = set(cls.__dataclass_fields__)  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in (data or {}).items() if k in known})


def _default_workers(vendor: str) -> int:
    if vendor == "nvidia":
        return 3
    if vendor == "intel":
        return 2
    if vendor == "amd":
        return 1
    return max(1, min(8, cpu_count() // 2))


_CACHE_VERSION = 3          # 变更探测内容/键格式时递增，旧缓存自动失效


def _cache_key(ffmpeg_path: str, version: str, device: str) -> str:
    return f"v{_CACHE_VERSION}|" + "|".join(
        [os.path.normcase(ffmpeg_path or ""), version or "", device or ""])


def _device_name(vendor: str) -> str:
    if vendor == "nvidia":
        exe = shutil.which("nvidia-smi")
        if exe:
            try:
                res = _run([exe, "--query-gpu=name,driver_version",
                            "--format=csv,noheader"], timeout=8)
                line = (res.stdout or "").strip().splitlines()
                if line:
                    return line[0].strip()[:120]
            except Exception:
                pass
    if vendor == "none":
        return ""
    return f"{VENDOR_LABEL.get(vendor, vendor)}（型号未知）"


def _probe_impl(ffmpeg_path: str | None = None) -> GpuProfile:
    profile = GpuProfile(probed_at=time.time())
    try:
        exe = resolve_ffmpeg_path(ffmpeg_path)
    except FileNotFoundError as exc:
        profile.notes.append(str(exc))
        app_core.error(f"未找到 FFmpeg：{exc}", "gpu")
        return profile

    info = ffmpeg_info(exe)
    profile.ffmpeg_path = exe
    profile.ffmpeg_version = info.get("version", "")
    profile.hwaccels = list(info.get("hwaccels") or [])
    if info.get("error"):
        profile.notes.append(f"ffmpeg 信息读取异常: {info['error']}")

    listed = list_gpu_encoders(exe)
    profile.encoders_listed = listed
    working = [e for e in listed if probe_encoder(e, ffmpeg_path=exe)]
    profile.encoders_working = working
    if working:
        profile.encoder = default_encoder(working)
        profile.vendor = VENDOR_OF_ENCODER.get(working[0], "none")
    profile.device_name = _device_name(profile.vendor)
    profile.export_workers = _default_workers(profile.vendor)

    if not profile.hwaccels:
        profile.notes.append("ffmpeg 未报告任何硬件加速方式（可能是精简构建）")
    if profile.vendor == "none" and listed:
        profile.notes.append("列出了硬件编码器但实测均不可用（驱动/构建不匹配），导出将走 CPU")
    return profile


def _ffmpeg_mem_key(ffmpeg_path: str | None) -> str:
    try:
        return os.path.normcase(os.path.realpath(resolve_ffmpeg_path(ffmpeg_path)))
    except FileNotFoundError:
        return f"missing:{(ffmpeg_path or '').strip()}"


def detect(ffmpeg_path: str | None = None, force: bool = False,
           use_cache: bool = True) -> GpuProfile:
    """探测并返回 GpuProfile（缓存命中条件：ffmpeg 路径+版本+设备名）。"""
    global _PROFILE_MEM, _PROFILE_MEM_KEY
    mem_key = _ffmpeg_mem_key(ffmpeg_path)
    with _PROFILE_LOCK:
        if (not force and _PROFILE_MEM is not None and use_cache
                and _PROFILE_MEM_KEY == mem_key):
            return _PROFILE_MEM

    cached = app_core.load_gpu_profile() if (use_cache and not force) else {}
    if cached:
        prof = GpuProfile.from_dict(cached)
        try:
            exe = resolve_ffmpeg_path(ffmpeg_path)
            info = ffmpeg_info(exe)
            device = _device_name(prof.vendor)
            key = _cache_key(exe, info.get("version", ""), device)
            if cached.get("_key") == key:
                prof.from_cache = True
                with _PROFILE_LOCK:
                    _PROFILE_MEM = prof
                    _PROFILE_MEM_KEY = mem_key
                return prof
        except FileNotFoundError:
            pass

    prof = _probe_impl(ffmpeg_path)
    data = prof.to_dict()
    data["_key"] = _cache_key(prof.ffmpeg_path, prof.ffmpeg_version, prof.device_name)
    app_core.save_gpu_profile(data)
    with _PROFILE_LOCK:
        _PROFILE_MEM = prof
        _PROFILE_MEM_KEY = mem_key
    return prof


def detect_async(callback, ffmpeg_path: str | None = None,
                 force: bool = False) -> threading.Thread:
    """异步探测（UI 用）。callback(profile, error) 在后台线程调用。"""
    def _worker():
        try:
            prof = detect(ffmpeg_path, force=force)
        except Exception as exc:
            app_core.error(f"硬件探测失败: {type(exc).__name__}: {exc}", "gpu")
            callback(None, exc)
            return
        callback(prof, None)

    t = threading.Thread(target=_worker, daemon=True, name="gpu-probe")
    t.start()
    return t


def describe(profile: GpuProfile) -> list[str]:
    """能力摘要（多行，供 UI 显示）。"""
    if profile is None:
        return ["尚未探测硬件能力"]
    lines: list[str] = []
    vendor = VENDOR_LABEL.get(profile.vendor, profile.vendor)
    lines.append(f"{vendor} · {profile.device_name}" if profile.device_name else vendor)
    if profile.ffmpeg_path:
        lines.append("分析管线: FFmpeg 软件(A_PT) + CPU 批量")
        if profile.encoders_working:
            lines.append("编码: " + ", ".join(profile.encoders_working))
        elif profile.encoders_listed:
            lines.append("编码: 列出的硬件编码器均未通过实测 → 使用 libx264")
        else:
            lines.append("编码: libx264（未发现硬件编码器）")
    else:
        lines.append("分析管线: OpenCV（未找到 FFmpeg，兼容回退）+ CPU 批量")
        lines.append("编码: cv2/mp4v（未找到 FFmpeg，无法保留音频）")

    lines.append(f"导出并发建议: {profile.export_workers}")
    if profile.ffmpeg_path:
        lines.append(f"ffmpeg: {profile.ffmpeg_path}")
        ver = profile.ffmpeg_version.split(" Copyright")[0][:60]
        if ver:
            lines.append(f"        {ver}")
    else:
        lines.append("ffmpeg: 未找到")
    for n in profile.notes:
        lines.append(f"⚠ {n}")
    return lines
