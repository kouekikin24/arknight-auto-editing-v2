"""传统导出路径媒体探测（ffprobe 音轨/时长/帧数）与关键帧索引。"""

from __future__ import annotations

import bisect
import contextlib
from dataclasses import dataclass
from fractions import Fraction
import math
import mmap
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time

import cv2

import app_core
import gpu_caps
from media_utils import VideoFileKey, iter_mp4_boxes, sanitize_cv_total_frames, video_file_key

from .common import (
    ExportCancelled,
    ProbeUnavailableError,
    SourceCorruptError,
    _AUDIO_CACHE,
    _CACHE_LOCK,
    _KEYFRAME_CACHE,
    _KEYFRAME_LOCKS,
    _MAX_GOP_FRAMES,
    _NO_WINDOW,
    _check_export_cancelled,
    _is_source_corrupt_error_text,
    _resolve_hook,
)

_NO_TIMESTAMP = -(1 << 63)
_MAX_MP4_MOOV_BYTES = 64 * 1024 * 1024
_MAX_CFR_SAMPLES = 10_000_000
_CFR_ANCHOR_CACHE: dict[tuple[VideoFileKey, float], tuple[bool, frozenset[int] | None]] = {}
_CFR_ANCHOR_CACHE_MAX = 32
_DURATION_HMS_RE = re.compile(r"^\s*Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", re.MULTILINE)
_START_TIME_RE = re.compile(r"^\s*Duration:\s*[^,\r\n]+,\s*start:\s*(-?\d+(?:\.\d+)?)", re.MULTILINE)


def _run_probe_cmd(
    cmd: list[str],
    *,
    timeout: float,
    cancel_event=None,
    heartbeat_cb=None,
) -> tuple[int, str, str] | None:
    """运行可取消的媒体探测子进程；取消时立刻终止并抛出 ExportCancelled。"""
    _check_export_cancelled(cancel_event)
    if cancel_event is None and heartbeat_cb is None:
        try:
            res = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                creationflags=_NO_WINDOW,
            )
            return res.returncode, (res.stdout or ""), (getattr(res, "stderr", None) or "")
        except (OSError, subprocess.SubprocessError):
            return None
    out_file = tempfile.TemporaryFile()
    err_file = tempfile.TemporaryFile()
    proc = None
    try:
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=out_file,
                stderr=err_file,
                creationflags=_NO_WINDOW,
            )
        except OSError:
            return None
        deadline = time.monotonic() + float(timeout)
        last_hb = time.monotonic()
        while proc.poll() is None:
            _check_export_cancelled(cancel_event)
            now = time.monotonic()
            if now >= deadline:
                return None
            if heartbeat_cb is not None and now - last_hb >= 1.0:
                last_hb = now
                heartbeat_cb()
            try:
                proc.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                continue
        _check_export_cancelled(cancel_event)
        out_file.seek(0)
        err_file.seek(0)
        stdout = out_file.read().decode("utf-8", errors="replace")
        stderr = err_file.read().decode("utf-8", errors="replace")
        return proc.returncode, stdout, stderr
    finally:
        if proc is not None and proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                proc.wait(timeout=5)
        out_file.close()
        err_file.close()


@dataclass(frozen=True)
class _CopyStreamIndex:
    """0:v:0 无损直通安全判定所需的零解码封包索引。"""

    time_base: Fraction
    pkt_pts: tuple[int, ...]
    pkt_crc: tuple[tuple[int, str], ...]
    key_indices: frozenset[int]
    has_reordering: bool
    sorted_pts: tuple[int, ...]
    start_time_sec: float
    pkt_dur: tuple[int, ...] = ()
    sorted_durs: tuple[int, ...] = ()


def _ffprobe_path(ffmpeg: str | None) -> str | None:
    if ffmpeg:
        cand = os.path.join(os.path.dirname(ffmpeg),
                            "ffprobe.exe" if sys.platform == "win32" else "ffprobe")
        if os.path.isfile(cand):
            return cand
    return shutil.which("ffprobe")


def _verify_audio_decode(ffmpeg, video_path, *, cancel_event=None, heartbeat_cb=None) -> None:
    """独立解码音频到 EOF，避免重配输出时钟或交错日志干扰视频帧计数。"""
    result = _run_probe_cmd(
        [ffmpeg, '-hide_banner', '-nostdin', '-v', 'error', '-xerror', '-err_detect', 'explode',
         '-i', video_path, '-map', '0:a:0?', '-vn', '-af', 'aselect=0', '-f', 'null', '-'],
        timeout=14400, cancel_event=cancel_event, heartbeat_cb=heartbeat_cb,
    )
    if result is None:
        raise ProbeUnavailableError('源音频核验工具启动失败或超时')
    status, _, error = result
    if status and 'Output file does not contain any stream' in error.partition('\n')[0]:
        return
    if status or error.strip():
        raise SourceCorruptError(f'源音频完整性核验失败：{error.strip()[:300]}')


def _audio_cache_key(video_path: str) -> str | None:
    vkey = video_file_key(video_path)
    if vkey is not None:
        return "|".join(map(str, vkey))
    try:
        st = os.stat(video_path)
    except OSError:
        return None
    return f"{os.path.normcase(os.path.abspath(video_path))}|{st.st_mtime_ns}|{st.st_size}"


def _has_audio_stream(video_path: str, ffmpeg_path: str | None = None) -> bool:
    key = _audio_cache_key(video_path)
    if key is not None:
        with _CACHE_LOCK:
            if key in _AUDIO_CACHE:
                return _AUDIO_CACHE[key]

    result = False
    probe_ok = False
    try:
        resolved_ff = gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
    except FileNotFoundError:
        resolved_ff = None
    probe = _resolve_hook("_ffprobe_path", _ffprobe_path, _ORIG_FFPROBE_PATH)(resolved_ff)
    if probe:
        try:
            res = subprocess.run(
                [probe, "-v", "error", "-select_streams", "a:0",
                 "-show_entries", "stream=index", "-of", "csv=p=0", video_path],
                stdin=subprocess.DEVNULL, check=False, capture_output=True, text=True,
                timeout=20, creationflags=_NO_WINDOW)
            if res.returncode == 0:
                probe_ok = True
                result = bool((res.stdout or "").strip())
        except Exception:
            result = False
    if not result:
        try:
            ffmpeg = gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
            res = subprocess.run(
                [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", video_path,
                 "-map", "0:a:0", "-frames:a", "1", "-f", "null", "-"],
                stdin=subprocess.DEVNULL, check=False, capture_output=True,
                timeout=30, creationflags=_NO_WINDOW)
            probe_ok = True
            result = res.returncode == 0
        except Exception:
            result = False
    if (result or probe_ok) and key is not None:
        with _CACHE_LOCK:
            _AUDIO_CACHE[key] = result
    return result


def _video_frame_count(video_path: str, ffmpeg_path: str | None = None,
                       *, cancel_event=None, heartbeat_cb=None) -> int:
    """精确帧数（全文件解码计数，长片很贵；优先 ffprobe，缺 ffprobe 时回退 ffmpeg）。"""
    _check_export_cancelled(cancel_event)
    try:
        resolved_ff = gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
    except FileNotFoundError:
        resolved_ff = None
    probe = _resolve_hook("_ffprobe_path", _ffprobe_path, _ORIG_FFPROBE_PATH)(resolved_ff)
    if probe:
        res = _run_probe_cmd(
            [probe, "-v", "error", "-select_streams", "v:0", "-count_frames",
             "-show_entries", "stream=nb_read_frames", "-of", "default=nw=1:nk=1", video_path],
            timeout=900, cancel_event=cancel_event, heartbeat_cb=heartbeat_cb,
        )
        if res is None or res[0] != 0 or res[2].strip():
            return -1
        text = res[1].strip().splitlines()
        return int(text[0]) if text and text[0].strip().isdigit() else -1
    if not resolved_ff:
        return -1
    res = _run_probe_cmd(
        [resolved_ff, "-hide_banner", "-nostdin", "-nostats", "-v", "error",
         "-xerror", "-i", video_path, "-map", "0:v:0", "-an",
         "-enc_time_base:v", "demux", "-fps_mode:v", "passthrough",
         "-progress", "pipe:1", "-f", "null", "-"],
        timeout=900, cancel_event=cancel_event, heartbeat_cb=heartbeat_cb,
    )
    if res is None or res[0] != 0 or res[2].strip():
        return -1
    out = res[1]
    if "progress=end" not in out.splitlines():
        return -1
    frames = re.findall(r"^frame=(\d+)$", out, flags=re.MULTILINE)
    return int(frames[-1]) if frames else 0


def media_duration(video_path: str, ffmpeg_path: str | None = None) -> float:
    """容器时长（O(1)；缺 ffprobe 时回退解析 ffmpeg 头部信息）。"""
    try:
        resolved_ff = gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
    except FileNotFoundError:
        resolved_ff = None
    probe = _resolve_hook("_ffprobe_path", _ffprobe_path, _ORIG_FFPROBE_PATH)(resolved_ff)
    if probe:
        try:
            res = subprocess.run(
                [probe, "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=nw=1:nk=1", video_path],
                stdin=subprocess.DEVNULL, check=False, capture_output=True, text=True,
                timeout=60, creationflags=_NO_WINDOW)
            if res.returncode != 0:
                return -1.0
            line = (res.stdout or "").strip().splitlines()
            return float(line[0]) if line else -1.0
        except Exception:
            return -1.0
    if not resolved_ff:
        return -1.0
    try:
        res = subprocess.run(
            [resolved_ff, "-hide_banner", "-nostdin", "-i", video_path],
            stdin=subprocess.DEVNULL, check=False, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30,
            creationflags=_NO_WINDOW)
        m = _DURATION_HMS_RE.search(res.stderr or "")
        if not m:
            return -1.0
        return int(m.group(1)) * 3600.0 + int(m.group(2)) * 60.0 + float(m.group(3))
    except Exception:
        return -1.0


def _duration_ok(path: str, expected_frames: int, fps: float,
                 tolerance_frames: float = 4.0,
                 ffmpeg_path: str | None = None) -> tuple[bool, str]:
    if fps <= 0 or expected_frames <= 0:
        return True, ""
    got = _resolve_hook("media_duration", media_duration, _ORIG_MEDIA_DURATION)(path, ffmpeg_path=ffmpeg_path)
    if got <= 0:
        return True, ""
    want = expected_frames / fps
    tol = max(0.5, tolerance_frames / fps)
    if abs(got - want) > tol:
        return False, f"时长校验不符（{got:.3f}s vs 期望 {want:.3f}s，容差 {tol:.3f}s）"
    return True, ""


def _count_tolerance(n_ranges: int) -> int:
    """帧数校验容差。

    区间多时也不能放宽到几十帧，否则「只出了 8 帧」这种截断成品会被当成
    「存疑但正确」放行。
    """
    return max(2, min(16, n_ranges))


def _mp4_keyframes(path: str) -> list[int] | None:
    """从 MP4/MOV 容器的 stss 索引直接读关键帧帧号（0 基）。

    只读 moov 里的小索引表，不开解码器、不扫全片，长片也是毫秒级；
    ffprobe 的 -skip_frame nokey 需要读完整个文件的包，既慢又可能中途出错
    只拿到前半段（实测 56 分钟素材只扫到前 17 分钟，导致靠后的分块拿不到
    锚点、只能从第 0 帧开始解码）。读不到就返回 None，调用方回退 ffprobe。
    """
    if not path.lower().endswith(('.mp4', '.mov', '.m4v', '.m4a')):
        return None
    containers = {b'moov', b'trak', b'mdia', b'minf', b'stbl', b'edts', b'dinf',
                  b'udta', b'meta', b'ilst'}

    def find(fh, start: int, end: int, want: bytes, depth: int = 0) -> list:
        out = []
        fh.seek(start)
        while fh.tell() + 8 <= end:
            pos = fh.tell()
            head = fh.read(8)
            if len(head) < 8:
                break
            size, typ = struct.unpack('>I4s', head)
            if size == 1:
                size = struct.unpack('>Q', fh.read(8))[0]
            if size == 0:
                size = end - pos
            if size < 8 or pos + size > end:
                break
            if typ == want:
                out.append((pos, size))
            if typ in containers and depth < 8:
                inner = pos + (12 if typ == b'meta' else 8)
                out.extend(find(fh, inner, pos + size, want, depth + 1))
            fh.seek(pos + size)
        return out

    try:
        with open(path, 'rb') as fh:
            total = os.fstat(fh.fileno()).st_size
            if find(fh, 0, total, b'moof'):
                return None
            moovs = find(fh, 0, total, b'moov')
            if len(moovs) != 1:
                return None
            for moov_at, moov_size in moovs:
                if find(fh, moov_at + 8, moov_at + moov_size, b'mvex'):
                    return None
                for trak_at, trak_size in find(fh, moov_at + 8, moov_at + moov_size,
                                               b'trak'):
                    hdlrs = find(fh, trak_at + 8, trak_at + trak_size, b'hdlr')
                    is_video = False
                    for hp, _hs in hdlrs:
                        fh.seek(hp + 16)
                        if fh.read(4) == b'vide':
                            is_video = True
                            break
                    if not is_video:
                        continue
                    stss = find(fh, trak_at + 8, trak_at + trak_size, b'stss')
                    if not stss:
                        return None
                    fh.seek(stss[0][0] + 12)          # box: size+type+version/flags+count
                    data = fh.read(4)
                    if len(data) < 4:
                        return None
                    count = struct.unpack('>I', data)[0]
                    if count <= 0 or count > 5_000_000:
                        return None
                    raw_nums = fh.read(4 * count)
                    if len(raw_nums) < 4 * count:
                        return None
                    nums = struct.unpack('>%dI' % count, raw_nums)
                    if any(x <= 0 for x in nums):
                        return None
                    return [int(x) - 1 for x in nums]
    except Exception as exc:
        app_core.warn(f"读取 MP4 关键帧索引失败，回退 ffprobe: {exc}", "exporter")
    return None


# 音频裁切会用到帧号 / fps。只允许 FFmpeg 微秒时间轴的半格舍入误差。
_CFR_ROUNDING_SEC = 0.5e-6


def _mp4_cfr_check(video_path: str, fps: float) -> bool | None:
    """严格白名单零进程检查单段 MP4/MOV 视频轨是否匹配名义 fps（Fail-Closed）。

    仅接受单 moov、无 moof/mvex、恰好 1 条视频轨、无视频 edts/ctts 且 mdhd/stts 规范的容器；
    检测到 VFR 时立即返回 False，存在任意轨 edts 或非常规结构时返回 None 交由 FFmpeg 真源校核。
    """
    if not video_path.lower().endswith((".mp4", ".mov", ".m4v")):
        return None
    if not os.path.isfile(video_path):
        return None
    try:
        moov_bytes: bytes | None = None
        with open(video_path, "rb") as fh:
            total = os.fstat(fh.fileno()).st_size
            pos = 0
            while pos < total:
                if pos + 8 > total:
                    return None
                fh.seek(pos)
                head = fh.read(8)
                if len(head) < 8:
                    return None
                size, typ = struct.unpack(">I4s", head)
                hsize = 8
                if size == 1:
                    ext_sz = fh.read(8)
                    if len(ext_sz) < 8:
                        return None
                    size = struct.unpack(">Q", ext_sz)[0]
                    hsize = 16
                elif size == 0:
                    size = total - pos
                if size < hsize or pos + size > total:
                    return None
                if typ == b"moof":
                    return None
                if typ == b"moov":
                    if moov_bytes is not None:
                        return None
                    payload_size = size - hsize
                    if payload_size <= 0 or payload_size > _MAX_MP4_MOOV_BYTES:
                        return None
                    moov_bytes = fh.read(payload_size)
                    if len(moov_bytes) != payload_size:
                        return None
                pos += size
        if moov_bytes is None:
            return None

        mv = memoryview(moov_bytes)
        traks: list[tuple[int, int]] = []
        for tag, s, e in iter_mp4_boxes(mv, 0, len(mv)):
            if tag == b"mvex":
                return None
            if tag == b"trak":
                traks.append((s, e))

        video_traks: list[tuple[dict[bytes, tuple[int, int]], dict[bytes, tuple[int, int]]]] = []
        any_edts = False
        for ts, te in traks:
            tboxes = {t: (s, e) for t, s, e in iter_mp4_boxes(mv, ts, te)}
            if b"edts" in tboxes:
                any_edts = True
            if b"mdia" not in tboxes:
                continue
            mboxes = {t: (s, e) for t, s, e in iter_mp4_boxes(mv, *tboxes[b"mdia"])}
            if b"hdlr" not in mboxes:
                continue
            hs, he = mboxes[b"hdlr"]
            if he - hs >= 12 and bytes(mv[hs + 8:hs + 12]) == b"vide":
                video_traks.append((tboxes, mboxes))
        if len(video_traks) != 1:
            return None

        vtboxes, vmboxes = video_traks[0]
        if b"edts" in vtboxes or b"mdhd" not in vmboxes or b"minf" not in vmboxes:
            return None
        ms, me = vmboxes[b"mdhd"]
        if me - ms < 20:
            return None
        ver = mv[ms]
        if ver == 0:
            timescale = struct.unpack_from(">I", mv, ms + 12)[0]
        elif ver == 1 and me - ms >= 28:
            timescale = struct.unpack_from(">I", mv, ms + 20)[0]
        else:
            return None
        if timescale <= 0:
            return None

        minf_boxes = {t: (s, e) for t, s, e in iter_mp4_boxes(mv, *vmboxes[b"minf"])}
        if b"stbl" not in minf_boxes:
            return None
        stts_list: list[tuple[int, int]] = []
        for t, s, e in iter_mp4_boxes(mv, *minf_boxes[b"stbl"]):
            if t == b"ctts":
                return None
            if t == b"stts":
                stts_list.append((s, e))
        if len(stts_list) != 1:
            return None

        ss, se = stts_list[0]
        if se - ss < 8 or mv[ss] != 0:
            return None
        entry_count = struct.unpack_from(">I", mv, ss + 4)[0]
        if entry_count <= 0 or entry_count > 2_000_000 or 8 + entry_count * 8 > se - ss:
            return None
        entries: list[tuple[int, int]] = []
        total_samples = 0
        off = ss + 8
        for _ in range(entry_count):
            cnt, delta = struct.unpack_from(">II", mv, off)
            off += 8
            if delta >= 0x80000000:
                return None
            total_samples += cnt
            if total_samples > _MAX_CFR_SAMPLES:
                return None
            if cnt > 0:
                entries.append((cnt, delta))
        if not entries:
            return False

        tol_sec = _CFR_ROUNDING_SEC
        cum_frames = 0
        cum_ticks = 0
        for cnt, delta in entries:
            if delta == 0:
                return False
            # 当前条目末帧 PTS 仅依赖前 cum_frames + cnt - 1 个 delta（末帧自身时长不影响任何帧 PTS）
            end_idx = cum_frames + cnt - 1
            end_ticks = cum_ticks + (cnt - 1) * delta
            if abs(end_ticks / timescale - end_idx / fps) > tol_sec:
                return False
            cum_frames += cnt
            cum_ticks += cnt * delta
            # 末帧没有下一个起点可核对，仍要检查它的显示终点。
            if abs(cum_ticks / timescale - cum_frames / fps) > tol_sec:
                return False
        if cum_frames <= 0:
            return False
        return None if any_edts else True
    except (OSError, struct.error, ValueError, ZeroDivisionError, OverflowError, MemoryError) as exc:
        app_core.warn(f"读取 MP4 时基白名单检查失败，回退 FFmpeg 校核: {exc}", "exporter")
        return None


def _cfr_anchor_safe(video_path: str, fps: float,
                     ffmpeg_path: str | None = None,
                     *, cancel_event=None) -> bool:
    """是否可按给定帧率导出。非零定位还需单独核对对应的显示时间戳。"""
    return _cfr_timing(video_path, fps, ffmpeg_path, cancel_event)[0]


def _verified_seek_keys(video_path, fps, ffmpeg, keyframes, cancel_event):
    """仅允许已核对的定位点。分块线程共享同一份只读结果。"""
    if not keyframes or not any(keyframes):
        return ()
    _, approved = _cfr_timing(video_path, fps, ffmpeg, cancel_event, need_keys=True)
    return sorted(approved.intersection(keyframes)) if approved else ()


def _cfr_timing(video_path, fps, ffmpeg_path, cancel_event, *, need_keys=False):
    _check_export_cancelled(cancel_event)
    if isinstance(fps, bool) or not isinstance(fps, (int, float)) or not math.isfinite(fps) or fps <= 0:
        return False, None
    identity = video_file_key(video_path)
    if identity is None:
        return False, None
    cache_key = (identity, fps)
    with _CACHE_LOCK:
        cached = _CFR_ANCHOR_CACHE.get(cache_key)
    if cached is not None and (not need_keys or cached[1] is not None or not cached[0]):
        return cached

    def store(safe, keys=None):
        with _CACHE_LOCK:
            if len(_CFR_ANCHOR_CACHE) >= _CFR_ANCHOR_CACHE_MAX and cache_key not in _CFR_ANCHOR_CACHE:
                _CFR_ANCHOR_CACHE.pop(next(iter(_CFR_ANCHOR_CACHE)), None)
            _CFR_ANCHOR_CACHE[cache_key] = (safe, keys)
        return safe, keys

    if not need_keys:
        mp4_res = _mp4_cfr_check(video_path, fps)
        if mp4_res is not None:
            return store(mp4_res)
    idx = _probe_copy_stream_index(video_path, ffmpeg_path=ffmpeg_path, cancel_event=cancel_event)
    if idx is None or not idx.sorted_pts or not math.isfinite(idx.start_time_sec):
        return False, None
    tb = float(idx.time_base)
    pts0 = idx.sorted_pts[0]
    tolerance = _CFR_ROUNDING_SEC
    if (not math.isfinite(tb) or tb <= 0 or abs(pts0 * tb - idx.start_time_sec) > tolerance
            or any(abs((p - pts0) * tb - i / fps) > tolerance for i, p in enumerate(idx.sorted_pts))):
        return store(False)

    # 帧起点等距不代表最后一帧也只停留一个周期。
    if idx.sorted_durs and idx.sorted_durs[-1] > 0:
        end = (idx.sorted_pts[-1] - pts0 + idx.sorted_durs[-1]) * tb
        if abs(end - len(idx.sorted_pts) / fps) > tolerance:
            return store(False)

    # 对于 -ss，只接受从零开始、微秒舍入后仍指向
    # 同一个显示刻度，且前序封包没有跨越该边界的关键帧。
    keys = set()
    if pts0 == 0 and idx.start_time_sec == 0:
        previous_max = -1
        for i, p in enumerate(idx.pkt_pts):
            if i in idx.key_indices and p == idx.sorted_pts[i] and previous_max < p:
                seek_us = round(Fraction(i / fps) * 1_000_000)
                source_tick = Fraction(seek_us, 1_000_000) / idx.time_base
                if abs(source_tick - p) < Fraction(1, 2):
                    keys.add(i)
            previous_max = max(previous_max, p)
    return store(True, frozenset(keys))


def _check_container_extent(video_path: str, cancel_event=None) -> bool:
    """校验容器边界。只对已识别的 MP4、Matroska 和 AVI 允许无工具计数。"""
    with open(video_path, 'rb') as stream:
        end = os.fstat(stream.fileno()).st_size
        header = stream.read(12)
        if header[4:8] in (b'ftyp', b'moov', b'mdat', b'wide', b'free'):
            with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
                for _ in iter_mp4_boxes(data, 0, end):
                    _check_export_cancelled(cancel_event)
        elif header.startswith(b'\x1a\x45\xdf\xa3'):
            from video_io.container_fast import _ebml_read_id, _ebml_read_size

            pos = 0
            while pos < end:
                _check_export_cancelled(cancel_event)
                stream.seek(pos)
                head = stream.read(16)
                eid, offset = _ebml_read_id(head, 0, len(head))
                length, offset, unknown = _ebml_read_size(head, offset, len(head))
                if eid is None or length is None or (not unknown and pos + offset + length > end):
                    raise ValueError('Matroska 元素超出文件末尾')
                if unknown and eid not in (0x18538067, 0x1F43B675):
                    return True
                pos += offset + (0 if unknown else length)
        elif header[:4] == b'RIFF' and header[8:12] == b'AVI ':
            pos = 0
            while header[:4] == b'RIFF' and header[8:12] in (b'AVI ', b'AVIX'):
                _check_export_cancelled(cancel_event)
                length = int.from_bytes(header[4:8], 'little')
                if length == 0xffffffff:  # 管道录制无法回填长度，交由严格解码核验。
                    break
                if length < 4 or pos + 8 + length > end:
                    raise ValueError('AVI 声明长度无效或录像被截断')
                pos += 8 + length + (length & 1)
                stream.seek(pos)
                header = stream.read(12)
        else:
            # TS 可能从半包开始或带有前导数据。用同步字节步长与文件尾包共同确定包长和相位。
            # M2TS 的同步字节在包内偏移 4，204 字节 TS 的纠错码位于包尾。
            stream.seek(0)
            prefix = stream.read(8192)
            candidates: list[tuple[int, int, int, int]] = []
            for sync in re.finditer(b'\x47', prefix):
                pos = sync.start()
                for stride, offset in ((188, 0), (192, 4), (204, 0)):
                    steps = prefix[pos::stride]
                    if len(steps) < 5 or steps != b'\x47' * len(steps):
                        continue
                    candidates.append((len(steps), pos, stride, offset))
            if candidates:
                max_hits = max(c[0] for c in candidates)
                for hits, pos, stride, offset in candidates:
                    if hits < max_hits:
                        continue
                    if (end - pos + offset) % stride != 0:
                        continue
                    num_pkts = (end - pos + offset) // stride
                    check_indices = {
                        k for k in (
                            num_pkts // 4,
                            num_pkts // 2,
                            (3 * num_pkts) // 4,
                            num_pkts - 2,
                            num_pkts - 1,
                        )
                        if 0 <= k < num_pkts
                    }
                    if check_indices:
                        sync_ok = True
                        for pkt_idx in sorted(check_indices):
                            stream.seek(pos + pkt_idx * stride)
                            if stream.read(1) != b'\x47':
                                sync_ok = False
                                break
                        if sync_ok:
                            return False
                raise ValueError('MPEG-TS 末尾包不完整，录像可能被截断')
            return False
        return True


def _cv_count_frames(video_path: str, *, cancel_event=None, heartbeat_cb=None) -> int:
    """无 FFmpeg 时使用 OpenCV 顺序 grab 精确计数（可取消并定期心跳）。"""
    _check_export_cancelled(cancel_event)
    cap = None
    try:
        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            return -1
        count = 0
        last_hb = time.monotonic()
        while True:
            if (count & 63) == 0:
                _check_export_cancelled(cancel_event)
                if heartbeat_cb is not None:
                    now = time.monotonic()
                    if now - last_hb >= 1.0:
                        last_hb = now
                        heartbeat_cb()
            if not cap.grab():
                break
            count += 1
        _check_export_cancelled(cancel_event)
        return count if count > 0 else -1
    except ExportCancelled:
        raise
    except Exception:
        return -1
    finally:
        if cap is not None:
            with contextlib.suppress(Exception):
                cap.release()


def _video_frame_total(path: str) -> int:
    cap = None
    try:
        cap = cv2.VideoCapture(path)
        return sanitize_cv_total_frames(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    except Exception:
        return 0
    finally:
        if cap is not None:
            with contextlib.suppress(Exception):
                cap.release()


def _index_partial(frames, video_path: str, fps: float = 0.0,
                   ratio: float = 0.95,
                   ffmpeg_path: str | None = None) -> bool:
    """索引是否只覆盖了前一段（扫全片中途出错时会只拿到前半段）。

    帧数拿不到时用「时长×fps」兜底，避免因为取不到总帧数就把截断索引当成完整的。
    """
    if not frames:
        return True
    total = _video_frame_total(video_path)
    if not total and fps > 0:
        dur = _resolve_hook("media_duration", media_duration, _ORIG_MEDIA_DURATION)(video_path, ffmpeg_path=ffmpeg_path)
        total = int(dur * fps) if dur > 0 else 0
    return bool(total) and int(frames[-1]) < total * ratio


def keyframe_frames(video_path: str, fps: float,
                    ffmpeg_path: str | None = None,
                    status_cb=None) -> list[int]:
    """关键帧帧号列表（时间戳×fps 折算，CFR 下准确）。

    仅完整扫描写入新缓存。最后一个关键帧距片尾多远并不代表扫描是否完整。
    """
    identity = video_file_key(video_path)
    if identity is None:
        return []
    key = repr(("full-keyframes-v2", identity, float(fps)))
    with _CACHE_LOCK:
        cached = _KEYFRAME_CACHE.get(key)
    if cached is not None:
        return list(cached[1])

    # 单飞：并发导出（分段导出有多个 worker）时只让一个线程去扫
    with _CACHE_LOCK:
        scan_lock = _KEYFRAME_LOCKS.setdefault(key, threading.Lock())
    with scan_lock:
        with _CACHE_LOCK:
            cached = _KEYFRAME_CACHE.get(key)
        if cached is not None:
            return list(cached[1])
        disk = app_core.load_keyframes(key)
        if (disk and all(type(k) is int and k >= 0 for k in disk)
                and all(a < b for a, b in zip(disk, disk[1:]))):
            with _CACHE_LOCK:
                _KEYFRAME_CACHE[key] = (time.time(), list(disk))
            return list(disk)

        if status_cb:
            status_cb("扫描关键帧（长片较慢，只做一次并会记住）…")
        mp4_frames = _mp4_keyframes(video_path)
        frames: list[int] = list(mp4_frames) if mp4_frames else []
        scan_complete = bool(frames)
        probe = None
        if not frames:
            probe = _resolve_hook("_ffprobe_path", _ffprobe_path, _ORIG_FFPROBE_PATH)(
                gpu_caps.resolve_ffmpeg_path(ffmpeg_path) if ffmpeg_path else None)
        if probe and fps > 0:
            try:
                res = subprocess.run(
                    [probe, "-v", "error", "-select_streams", "v:0", "-skip_frame", "nokey",
                     "-show_entries", "frame=best_effort_timestamp_time",
                     "-of", "csv=p=0", video_path],
                    check=False, capture_output=True, text=True, timeout=3600,
                    creationflags=_NO_WINDOW)
                for line in (res.stdout or "").splitlines():
                    line = line.strip().rstrip(",")
                    if not line:
                        continue
                    try:
                        frames.append(int(round(float(line) * fps)))
                    except ValueError:
                        continue
                err_txt = (getattr(res, "stderr", "") or "").strip()
                if frames and res.returncode == 0 and not err_txt:
                    scan_complete = True
            except Exception as exc:
                app_core.warn(f"关键帧探测失败，无损直通不可用: {exc}", "exporter")
                frames = []
        if frames and not scan_complete and _resolve_hook("_index_partial", _index_partial, _ORIG_INDEX_PARTIAL)(
            frames, video_path, fps, ffmpeg_path=ffmpeg_path
        ):
            app_core.warn(
                f"关键帧索引只覆盖到第 {frames[-1] if frames else 0} 帧"
                f"（全片约 {_video_frame_total(video_path)} 帧），已丢弃，"
                f"靠后的片段将无法定位锚点", "exporter")
            frames = []
        if video_file_key(video_path) != identity:
            return []
        if scan_complete:
            with _CACHE_LOCK:
                _KEYFRAME_CACHE[key] = (time.time(), list(frames))
            app_core.save_keyframes(key, frames)
        return frames


def _anchor_for(index: int, fps: float, keyframes) -> int:
    """返回 ≤ index 的最近关键帧帧号，用于把绝对帧号换成相对帧号。

    以关键帧为锚点做输入 seek 才是精确的：seek 到某个关键帧的时间戳后，
    解码出的第一帧就是该关键帧本身。锚点缺失或跨度异常时返回 0（从头解码）。
    """
    if index <= 0 or not keyframes:
        return 0
    ks = sorted(keyframes) if isinstance(keyframes, (set, frozenset)) else keyframes
    i = bisect.bisect_right(ks, index) - 1
    if i < 0:
        return 0
    k = int(ks[i])
    if k < 0 or index - k > _MAX_GOP_FRAMES:
        return 0
    return k

def _probe_container_start_sec(video_path: str, ffmpeg: str,
                               *, cancel_event=None) -> float:
    """读取容器 start_time（秒）；缺省返回 0.0。"""
    res = _run_probe_cmd(
        [ffmpeg, "-hide_banner", "-nostdin", "-i", video_path],
        timeout=20, cancel_event=cancel_event,
    )
    if res is None:
        return 0.0
    m = _START_TIME_RE.search(res[2])
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            return 0.0
    return 0.0


def _probe_copy_packet_crcs(video_path: str, ffmpeg: str,
                            timeout: float = 120.0,
                            cancel_event=None) -> list[tuple[int, str]] | None:
    """零解码读取 0:v:0 封包 (size, crc) 列表；含 DISCARD 或异常时返回 None。"""
    res = _run_probe_cmd(
        [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-copyts",
         "-i", video_path, "-map", "0:v:0", "-an", "-c:v", "copy",
         "-avoid_negative_ts", "disabled", "-f", "framecrc", "pipe:1"],
        timeout=timeout,
        cancel_event=cancel_event,
    )
    if res is None or res[0] != 0 or res[2].strip():
        return None
    out: list[tuple[int, str]] = []
    for line in res[1].splitlines():
        if not line.startswith("0,"):
            continue
        cols = [c.strip() for c in line.split(",")]
        if len(cols) < 6:
            return None
        for col in cols[6:]:
            if col.startswith("F="):
                try:
                    if int(col[2:], 0) & 0x6:
                        return None
                except ValueError:
                    return None
                break
        try:
            out.append((int(cols[4]), cols[5]))
        except ValueError:
            return None
    return out or None


def _probe_copy_stream_index(video_path: str,
                             ffmpeg_path: str | None = None,
                             timeout: float = 300.0,
                             *, cancel_event=None, heartbeat_cb=None,
                             raise_on_corrupt: bool = False) -> _CopyStreamIndex | None:
    """零解码构建 0:v:0 无损直通封包索引（Fail-Closed：任一异常即返回 None）。"""
    _check_export_cancelled(cancel_event)
    try:
        ffmpeg = gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
    except FileNotFoundError:
        return None
    res = _run_probe_cmd(
        [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-copyts",
         "-i", video_path, "-map", "0:v:0", "-an", "-c:v", "copy",
         "-avoid_negative_ts", "disabled", "-f", "framecrc", "pipe:1"],
        timeout=timeout, cancel_event=cancel_event, heartbeat_cb=heartbeat_cb,
    )
    if res is None:
        return None
    if raise_on_corrupt and _is_source_corrupt_error_text(res[2], truncation_only=True):
        raise SourceCorruptError(f"源视频已损坏或被截断，已中止导出：{res[2].strip()[:300]}")
    if res[0] != 0 or res[2].strip():
        return None
    tb: Fraction | None = None
    pkt_pts: list[int] = []
    pkt_dur: list[int] = []
    pkt_crc: list[tuple[int, str]] = []
    key_indices: list[int] = []
    for line in res[1].splitlines():
        if line.startswith("#tb 0:"):
            try:
                tb = Fraction(line.partition(":")[2].strip())
            except (ValueError, ZeroDivisionError):
                return None
            if tb <= 0:
                return None
            continue
        if not line.startswith("0,"):
            continue
        cols = [c.strip() for c in line.split(",")]
        if len(cols) < 6:
            return None
        try:
            pts = int(cols[2])
            size = int(cols[4])
        except ValueError:
            return None
        try:
            dur = int(cols[3])
        except ValueError:
            dur = 0
        if pts == _NO_TIMESTAMP:
            return None
        is_key = True
        for col in cols[6:]:
            if col.startswith("F="):
                try:
                    flags = int(col[2:], 0)
                except ValueError:
                    return None
                if flags & 0x6:
                    return None
                is_key = (flags & 0x1) != 0
                break
        if is_key:
            key_indices.append(len(pkt_pts))
        pkt_pts.append(pts)
        pkt_dur.append(dur if dur > 0 else 0)
        pkt_crc.append((size, cols[5]))
    if tb is None or not pkt_pts or len(set(pkt_pts)) != len(pkt_pts):
        return None
    has_reordering = any(pkt_pts[i] > pkt_pts[i + 1] for i in range(len(pkt_pts) - 1))
    if has_reordering:
        paired = sorted(zip(pkt_pts, pkt_dur), key=lambda pair: pair[0])
        sorted_pts = tuple(p for p, _ in paired)
        sorted_durs = tuple(d for _, d in paired)
    else:
        sorted_pts = tuple(pkt_pts)
        sorted_durs = tuple(pkt_dur)
    start_sec = _probe_container_start_sec(video_path, ffmpeg, cancel_event=cancel_event)
    return _CopyStreamIndex(
        time_base=tb,
        pkt_pts=tuple(pkt_pts),
        pkt_crc=tuple(pkt_crc),
        key_indices=frozenset(key_indices),
        has_reordering=has_reordering,
        sorted_pts=sorted_pts,
        start_time_sec=start_sec,
        pkt_dur=tuple(pkt_dur),
        sorted_durs=sorted_durs,
    )


_ORIG_FFPROBE_PATH = _ffprobe_path
_ORIG_INDEX_PARTIAL = _index_partial
_ORIG_MEDIA_DURATION = media_duration
