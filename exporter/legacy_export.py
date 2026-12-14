"""传统阶梯回退导出（无损直通、单遍/并行滤镜、音频混流与逐帧管道）。"""

from __future__ import annotations

import concurrent.futures
import contextlib
from fractions import Fraction
import math
import os
import subprocess
import tempfile
import threading
import time

import cv2
import numpy as np

import app_core
import gpu_caps
from media_utils import CombinedCancelEvent

from .common import (
    ExportCancelled,
    SourceCorruptError,
    _FFmpegPipe,
    _MAX_RANGES_PER_CHUNK,
    _NO_WINDOW,
    _apply_cpu_threads,
    _check_export_cancelled,
    _encode_args,
    _fill_report,
    _hwaccel_input_args,
    _is_source_corrupt_error_text,
    _kept_frame_ranges,
    _no_bframes_args,
    _normalize_bitrate_mode,
    _resolve_hook,
    _resolve_target_bitrate_kbps,
    _run_ffmpeg_progress,
)
from .exact_clock import _display_tail_ticks, _mp4_video_ends, _normalize_head_pts, _read_video_clock_showinfo
from .probe import (
    _CopyStreamIndex,
    _anchor_for,
    _cfr_anchor_safe,
    _duration_ok,
    _has_audio_stream,
    _probe_container_start_sec,
    _probe_copy_packet_crcs,
    _probe_copy_stream_index,
    _run_probe_cmd,
    _verified_seek_keys,
    _video_frame_count,
    keyframe_frames,
    media_duration,
)


def _fps_fraction(fps: float) -> Fraction:
    try:
        val = float(fps)
    except (TypeError, ValueError):
        return Fraction(30, 1)
    if not math.isfinite(val) or val <= 0:
        return Fraction(30, 1)
    return Fraction(val).limit_denominator(100000)


def _copy_ranges_safe(stream_idx: _CopyStreamIndex,
                      ranges: list[tuple[int, int]]) -> bool:
    """判定 0:v:0 各区间是否满足精确关键帧起点与封闭 GOP 无损直通条件。"""
    n_pkts = len(stream_idx.pkt_pts)
    if n_pkts <= 0 or not ranges:
        return False
    # 切点后的首帧可能定义前一帧的停顿长度。即使没有 B 帧，也只直通等间隔源。
    pts = stream_idx.sorted_pts
    step = pts[1] - pts[0] if len(pts) > 1 else 0
    if step <= 0 or any(p - pts[0] != i * step for i, p in enumerate(pts)):
        return False
    if (any(e == n_pkts for _, e in ranges) and stream_idx.sorted_durs
            and stream_idx.sorted_durs[-1] != step):
        return False
    prefix_max: list[int] = []
    cur_max = stream_idx.pkt_pts[0]
    for pts in stream_idx.pkt_pts:
        if pts > cur_max:
            cur_max = pts
        prefix_max.append(cur_max)
    for s, e in ranges:
        if s < 0 or e <= s or e > n_pkts:
            return False
        if s not in stream_idx.key_indices:
            return False
        if stream_idx.pkt_pts[s] != stream_idx.sorted_pts[s]:
            return False
        if s > 0 and prefix_max[s - 1] >= stream_idx.sorted_pts[s]:
            return False
        if stream_idx.has_reordering and e < n_pkts:
            if e not in stream_idx.key_indices:
                return False
            if stream_idx.pkt_pts[e] != stream_idx.sorted_pts[e]:
                return False
            if prefix_max[e - 1] >= stream_idx.sorted_pts[e]:
                return False
    return True


def _publish_video_file(src_path: str, output_path: str,
                        ffmpeg: str | None, tmpdir: str,
                         cancel_event=None, *, fps: float, expected: int) -> bool:
    """按目标扩展名安全发布成片；扩展名不同时经 ffmpeg 流复制重封装。"""
    src_ext = (os.path.splitext(src_path)[1] or ".mp4").lower()
    dst_ext = (os.path.splitext(output_path)[1] or ".mp4").lower()
    if src_ext == dst_ext:
        _check_export_cancelled(cancel_event)
        os.replace(src_path, output_path)
        return True
    if not ffmpeg:
        return False
    remuxed = os.path.join(tmpdir, f"publish{dst_ext}")
    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostats", "-nostdin",
           "-i", src_path, "-map", "0:v:0", "-map", "0:a?", "-c", "copy",
           *_avi_mux_args(dst_ext, fps), remuxed]
    ok, err = _resolve_hook("_run_ffmpeg_progress", _run_ffmpeg_progress, _ORIG_RUN_FFMPEG_PROGRESS, "exporter.common")(
        cmd, 0, cancel_event=cancel_event, timeout=3600.0)
    if not ok or not (os.path.isfile(remuxed) and os.path.getsize(remuxed) > 0):
        app_core.warn(f"目标容器重封装失败（{src_ext} -> {dst_ext}）：{err[:300]}", "exporter")
        return False
    if dst_ext == ".avi" and not _verify_legacy_output(
            remuxed, expected, fps, ffmpeg, cancel_event=cancel_event)[0]:
        return False
    _check_export_cancelled(cancel_event)
    os.replace(remuxed, output_path)
    return True


def _avi_mux_args(ext, fps):
    # AVI 流复制默认可能写入 600 fps。禁止因 AAC 的负起始时间增加一个空视频槽。
    if ext.lower() != ".avi":
        return []
    rate = _fps_fraction(fps)
    return ["-r:v", f"{rate.numerator}/{rate.denominator}", "-avoid_negative_ts", "disabled",
            "-bsf:v", f"setts=pts=N:dts=N:duration=1:time_base={rate.denominator}/{rate.numerator}"]


_VFR_PASSTHROUGH_ENCODERS = frozenset({
    "libx264", "libx265", "h264_nvenc", "hevc_nvenc", "h264_qsv", "hevc_qsv",
})


def _split_audio_runs(ranges, pts, tail_ticks, tick, cancel_event):
    """只把可用同一倍率播放的相邻帧归入一段，单独处理长停顿。

    每个显示边界给出一个允许的帧间隔范围，取交集以容纳容器舍入。
    交集为空时在本帧前截断，禁止将局部停顿分摊到此前的音频。
    """
    tolerance = min(1., .001 / tick)
    runs = []
    for start, stop in ranges:
        lo, hi = 0., math.inf
        for i in range(start, stop):
            if i % 1024 == 0:
                _check_export_cancelled(cancel_event)
            end = pts[i + 1] if i + 1 < len(pts) else pts[i] + tail_ticks
            delta, count = end - pts[start], i + 1 - start
            lo = max(lo, (delta - tolerance) / count)
            hi = min(hi, (delta + tolerance) / count)
            if lo > hi:
                runs.append((start, i))
                start = i
                lo, hi = end - pts[i] - tolerance, end - pts[i] + tolerance
        runs.append((start, stop))
    return runs


def _resolve_vfr_bounds_and_tail(video_path: str, ranges: list[tuple[int, int]],
                                 fps: float, ffmpeg: str, cancel_event=None, *, conform_audio=False):
    """按源视频显示 PTS 计算各左闭右开区间的音频边界、末帧精确时长（微秒）与片头重排。"""
    if not ranges:
        return ranges, None, None, None
    idx_fn = _resolve_hook(
        "_probe_copy_stream_index", _probe_copy_stream_index,
        _ORIG_PROBE_COPY_STREAM_INDEX, "exporter.probe",
    )
    idx_kw = {"cancel_event": cancel_event}
    if idx_fn is _ORIG_PROBE_COPY_STREAM_INDEX:
        idx_kw["raise_on_corrupt"] = True
    idx = idx_fn(video_path, ffmpeg_path=ffmpeg, **idx_kw)
    head_fix: tuple[int, dict[int, int], list[int], list[int]] | None = None
    if idx is None:
        # AVI 重排和 MP4 裁头预滚都可能缺少可靠的包序号。按解码顺序的显示时间裁音频。
        clock = _read_video_clock_showinfo(ffmpeg, video_path, cancel_event)
        raw_pts = list(clock.pts)
        pts, overrides = _normalize_head_pts(raw_pts)
        if overrides:
            max_ov = max(overrides) + 1
            head_fix = (int(clock.timescale), dict(overrides), list(pts[:max_ov]), raw_pts[:max_ov])
        tb = 1.0 / clock.timescale
        # 音频输入以容器起点为零。AVI 的 B 帧重排可能让首画面晚于首个音频包。
        start_off = _probe_container_start_sec(video_path, ffmpeg, cancel_event=cancel_event)
        durs = clock.durations
    elif idx is not None and idx.sorted_pts:
        pts = idx.sorted_pts
        tb = float(idx.time_base)
        start_off = float(idx.start_time_sec)
        durs = getattr(idx, "sorted_durs", ()) or ()
    else:
        return ranges, None, None, None
    if not (math.isfinite(tb) and tb > 0.0 and math.isfinite(start_off)):
        return ranges, None, None, None
    n = len(pts)
    raw_fps = float(fps) if not isinstance(fps, bool) else 30.0
    eff_fps = raw_fps if (math.isfinite(raw_fps) and raw_fps > 0.0) else 30.0
    inv_fps = 1.0 / max(eff_fps, 1.0)
    if len(durs) == n and durs[-1] > 0:
        ticks = durs[-1]
        if idx is not None and idx.has_reordering and idx.pkt_dur:
            ticks = _display_tail_ticks(video_path, pts[0], pts[-1], ticks, idx.pkt_pts[-1],
                                        idx.pkt_dur, idx.time_base)
        tail_dur = max(1e-3, float(ticks) * tb)
    else:
        tail_dur = max(1e-3, (pts[-1] - pts[-2]) * tb) if n >= 2 else inv_fps
    if any(s < 0 or e <= s or e > n for s, e in ranges):
        return ranges, None, None, None
    if conform_audio:
        ranges = _split_audio_runs(ranges, pts, tail_dur / tb, tb, cancel_event)
    bounds: list[tuple[float, float]] = []
    for s, e in ranges:
        a_s = max(0.0, float(pts[s]) * tb - start_off)
        a_e = max(0.0, float(pts[e]) * tb - start_off) if e < n else max(0.0, float(pts[-1]) * tb - start_off) + tail_dur
        if a_e <= a_s:
            a_e = a_s + max(1e-3, (e - s) * inv_fps)
        bounds.append((a_s, a_e))
    last_e = ranges[-1][1]
    if last_e < n:
        last_sec = (pts[last_e] - pts[last_e - 1]) * tb
        if not (math.isfinite(last_sec) and last_sec > 0.0):
            last_sec = inv_fps
    else:
        last_sec = tail_dur
    last_dur_us = max(1000, int(round(last_sec * 1_000_000)))
    return ranges, bounds, last_dur_us, head_fix


def _verify_legacy_output(path: str, expected_frames: int, fps: float,
                          ffmpeg: str, *,
                          cancel_event=None,
                          tolerance_frames: float = 4.0,
                          require_duration: bool = True,
                          expected_duration_sec: float | None = None) -> tuple[bool, str]:
    """核验传统导出候选文件的精确可解帧数与时长（禁止少帧放行）。"""
    if expected_duration_sec is None:
        ok_dur, why = _resolve_hook("_duration_ok", _duration_ok, _ORIG_DURATION_OK, "exporter.probe")(
            path, expected_frames, fps, tolerance_frames=tolerance_frames, ffmpeg_path=ffmpeg)
    else:
        got_dur = _resolve_hook("media_duration", media_duration, _ORIG_MEDIA_DURATION, "exporter.probe")(
            path, ffmpeg_path=ffmpeg)
        tol = max(0.5, tolerance_frames / max(fps, 1.0))
        if got_dur > 0 and abs(got_dur - expected_duration_sec) > tol:
            ok_dur, why = False, f"时长校验不符（{got_dur:.3f}s vs 期望 {expected_duration_sec:.3f}s，容差 {tol:.3f}s）"
        else:
            ok_dur, why = True, ""
    counter = _resolve_hook("_video_frame_count", _video_frame_count, _ORIG_VIDEO_FRAME_COUNT, "exporter.probe")
    got = counter(path, ffmpeg_path=ffmpeg, cancel_event=cancel_event)
    if got != expected_frames:
        return False, f"帧数校验不符（实解 {got} 帧 vs 期望 {expected_frames} 帧）"
    if path.lower().endswith(".avi"):
        cap = cv2.VideoCapture(path)
        try:
            rate = cap.get(cv2.CAP_PROP_FPS)
            count = cap.get(cv2.CAP_PROP_FRAME_COUNT)
        finally:
            cap.release()
        if count != expected_frames or not math.isclose(rate, fps, abs_tol=.001):
            return False, f"AVI 回读信息不符（{rate:g} fps，{count:g} 帧）"
    if require_duration and path.lower().endswith(".mp4"):
        # 容器时长会被较长的音轨掩盖。直接核对成片视频轨，防止等帧数的时钟压缩。
        try:
            fps_val = float(fps)
        except (TypeError, ValueError):
            fps_val = 0.0
        valid_fps = math.isfinite(fps_val) and fps_val > 0.0
        if expected_duration_sec is not None or valid_fps:
            target = expected_duration_sec if expected_duration_sec is not None else expected_frames / fps_val
            tol_fps = fps_val if valid_fps else 1.0
            try:
                video_ends = _mp4_video_ends(path)
            except (OSError, RuntimeError) as exc:
                return False, str(exc)
            for video_end in video_ends:
                if abs(float(video_end) - target) > max(.002, tolerance_frames / tol_fps):
                    return False, f"视频轨时长不符（{float(video_end):.6f}s vs 期望 {target:.6f}s）"
    if not ok_dur:
        if require_duration:
            return False, why
        app_core.info(f"无损直通{why}，但实解帧数与封包校验精确一致（{got} 帧），继续", "exporter")
    return True, ""


def _copy_one_range(video_path: str, out_path: str, start: int, end: int,
                    fps: float, ffmpeg: str, timeout: float = 600.0,
                    seek_sec: float | None = None,
                    expected_crcs: tuple[tuple[int, str], ...] | None = None,
                    cancel_event=None) -> bool:
    """无损复制一段 0:v:0 视频流，并可校验输出封包与源封包一一对应。

    用 -frames:v 而不是 -t 时长：-t 会因时间戳取整多带 1 帧。
    """
    n = max(0, int(end) - int(start))
    if n <= 0:
        return False
    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostdin"]
    if seek_sec is not None:
        if seek_sec > 0.0:
            cmd += ["-ss", f"{seek_sec:.6f}"]
    elif start > 0:
        cmd += ["-ss", f"{start / fps:.6f}"]
    cmd += ["-i", video_path, "-map", "0:v:0",
            "-frames:v", str(n),
            "-c:v", "copy", "-avoid_negative_ts", "make_zero", "-an", out_path]
    res = _run_probe_cmd(cmd, timeout=timeout, cancel_event=cancel_event)
    if res is None:
        return False
    rc, _, stderr_txt = res
    stderr_txt = stderr_txt.strip()
    if _is_source_corrupt_error_text(stderr_txt):
        raise SourceCorruptError(f"源视频已损坏或被截断，已中止无损复制：{stderr_txt[:300]}")
    if not (rc == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 0):
        return False
    if expected_crcs is not None:
        crc_fn = _resolve_hook(
            "_probe_copy_packet_crcs", _probe_copy_packet_crcs,
            _ORIG_PROBE_COPY_PACKET_CRCS, "exporter.probe",
        )
        crc_kw = {"timeout": min(timeout, 120.0)}
        if crc_fn is _ORIG_PROBE_COPY_PACKET_CRCS:
            crc_kw["cancel_event"] = cancel_event
        got_crcs = crc_fn(out_path, ffmpeg, **crc_kw)
        if got_crcs is None or len(got_crcs) != len(expected_crcs) or tuple(got_crcs) != expected_crcs:
            return False
    return True


def _concat_parts(parts: list[str], out_path: str, ffmpeg: str,
                  tmpdir: str, copy_streams: bool = True,
                  cancel_event=None) -> bool:
    list_file = os.path.join(tmpdir, "concat.txt")
    tmpdir_norm = os.path.normcase(os.path.abspath(tmpdir))
    with open(list_file, "w", encoding="utf-8", newline="\n") as fh:
        for p in parts:
            entry = (
                os.path.basename(p)
                if os.path.normcase(os.path.dirname(os.path.abspath(p))) == tmpdir_norm
                else p.replace("\\", "/")
            )
            fh.write("file '" + entry.replace("'", "'\\''") + "'\n")
    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
           "-f", "concat", "-safe", "0", "-i", list_file]
    cmd += ["-c", "copy"] if copy_streams else []
    cmd.append(out_path)
    res = _run_probe_cmd(cmd, timeout=3600.0, cancel_event=cancel_event)
    if res is None:
        return False
    return res[0] == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 0


def _try_copy_export(video_path: str, output_path: str,
                     ranges: list[tuple[int, int]], fps: float,
                     profile, ffmpeg: str, progress_cb=None,
                     cancel_event=None, workers: int = 4,
                     keyframes=None, status_cb=None, include_audio: bool = True) -> bool:
    expected = sum(e - s for s, e in ranges)
    if expected <= 0:
        return False
    if os.path.splitext(output_path)[1].lower() == '.avi' and not _cfr_anchor_safe(
        video_path, fps, ffmpeg_path=ffmpeg, cancel_event=cancel_event
    ):
        return False
    keys = set(keyframes) if keyframes else set(_resolve_hook("keyframe_frames", keyframe_frames, _ORIG_KEYFRAME_FRAMES, "exporter.probe")(
        video_path, fps, ffmpeg_path=ffmpeg, status_cb=status_cb))
    if not keys:
        return False

    # 必须精确命中关键帧（取消 ±1 放宽，避免 -ss 回退到上一关键帧导致整段提前）
    bad = [s for s, _ in ranges if s not in keys]
    if bad:
        app_core.info(
            f"无损直通未命中：{len(bad)}/{len(ranges)} 段起点不是精确关键帧，改用重编码",
            "exporter")
        return False

    _check_export_cancelled(cancel_event)
    idx_fn = _resolve_hook(
        "_probe_copy_stream_index", _probe_copy_stream_index,
        _ORIG_PROBE_COPY_STREAM_INDEX, "exporter.probe",
    )
    idx_kw = {"cancel_event": cancel_event}
    if idx_fn is _ORIG_PROBE_COPY_STREAM_INDEX:
        idx_kw["raise_on_corrupt"] = True
    stream_idx = idx_fn(video_path, ffmpeg_path=ffmpeg, **idx_kw)
    if stream_idx is None or not _copy_ranges_safe(stream_idx, ranges):
        app_core.info(
            "无损直通未命中：无法确认等间隔显示时间或独立解码边界，改用重编码",
            "exporter")
        return False
    if output_path.lower().endswith(".avi") and stream_idx.has_reordering:
        return False

    out_dir = os.path.dirname(os.path.abspath(output_path)) or "."
    with tempfile.TemporaryDirectory(prefix="aae_copy_", dir=out_dir, ignore_cleanup_errors=True) as tmpdir:
        parts = [os.path.join(tmpdir, f"p{i:05d}.mp4") for i in range(len(ranges))]
        done = 0
        lock = threading.Lock()
        abort_ev = threading.Event()
        worker_cancel = CombinedCancelEvent(cancel_event, abort_ev)
        corrupt_holder: list[SourceCorruptError] = []

        def _one(i: int) -> bool:
            nonlocal done
            if worker_cancel.is_set():
                return False
            s, e = ranges[i]
            seek_sec = (
                0.0 if s == 0
                else max(0.0, float(stream_idx.pkt_pts[s] * stream_idx.time_base) - stream_idx.start_time_sec)
            )
            try:
                ok = _copy_one_range(
                    video_path, parts[i], s, e, fps, ffmpeg,
                    seek_sec=seek_sec, expected_crcs=stream_idx.pkt_crc[s:e],
                    cancel_event=worker_cancel,
                )
            except ExportCancelled:
                return False
            except SourceCorruptError as exc:
                with lock:
                    if not corrupt_holder:
                        corrupt_holder.append(exc)
                abort_ev.set()
                return False
            if not ok:
                abort_ev.set()
                return False
            with lock:
                done += 1
                if progress_cb:
                    progress_cb(0.02 + 0.86 * done / len(ranges), 0)
            return True

        max_w = max(1, min(int(workers), 8, len(ranges)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as ex:
            results = list(ex.map(_one, range(len(ranges))))
        _check_export_cancelled(cancel_event)
        if corrupt_holder:
            raise corrupt_holder[0]
        if not all(results):
            app_core.warn("逐段无损复制失败或封包校验不符，改用重编码路径", "exporter")
            return False

        video_only = os.path.join(tmpdir, "video_only.mp4")
        if not _concat_parts(parts, video_only, ffmpeg, tmpdir, cancel_event=cancel_event):
            app_core.warn("无损直通 concat 失败，改用重编码路径", "exporter")
            return False

        ok_ver, why = _verify_legacy_output(video_only, expected, fps, ffmpeg, require_duration=False,
                                            cancel_event=cancel_event)
        if not ok_ver:
            app_core.warn(f"无损直通{why}，改用重编码路径", "exporter")
            return False

        if include_audio and _resolve_hook("_has_audio_stream", _has_audio_stream, _ORIG_HAS_AUDIO_STREAM, "exporter.probe")(video_path, ffmpeg_path=ffmpeg):
            _resolve_hook("_mux_audio_for_ranges", _mux_audio_for_ranges, _ORIG_MUX_AUDIO_FOR_RANGES)(video_path, video_only, output_path, ranges, fps,
                                  ffmpeg_path=ffmpeg, cancel_event=cancel_event,
                                  status_cb=status_cb, keyframes=keys)
        else:
            if not _publish_video_file(video_only, output_path, ffmpeg, tmpdir, cancel_event,
                                       fps=fps, expected=expected):
                return False
    if progress_cb:
        progress_cb(1.0, expected)
    return True


# Matroska 常见时间刻度为 1 ms；超过舍入抖动的实际缺口要在源位置补静音。
_AUDIO_TIMELINE_FILTER = "aresample=async=1:first_pts=0:min_comp=0.001:min_hard_comp=0.001,apad"


def _audio_input_graph(ranges, fps, bounds):
    # 输入图在格式变化时重建。跨图 EOF 会提前终止下游 apad，须先在输入侧补到最后一个选区。
    end = max(e for _, e in bounds) if bounds else max(e for _, e in ranges) / fps
    return f"[0:a:0]apad=whole_dur={end:.9f}[stable_audio]"


def _audio_cut_filter(start_sec: float, end_sec: float, samples: int | None = None) -> str:
    """先按源时钟裁剪，再将选区内的声音保调变速至对应的固定帧率片长。"""
    filters = [f"atrim=start={start_sec:.9f}:end={end_sec:.9f}", "asetpts=PTS-STARTPTS"]
    if samples is None:
        return ','.join(filters)
    output_sec = samples / 48000
    duration = end_sec - start_sec
    if abs(duration - output_sec) > 0.001:
        ratio = duration / output_sec
        stages = max(1, math.ceil(abs(math.log2(ratio))))
        # atempo 需要足够的分析窗口。只补已裁选区的尾部，不借用被删除片段的声音。
        if min(duration, output_sec) < .1:
            filters.append("apad=pad_dur=0.1")
        filters.extend([f"atempo={ratio ** (1 / stages):.12g}"] * stages)
    # 低于变速阈值的舍入差也必须对齐，避免短选区逐个累积误差。
    filters.extend(["aresample=48000", "apad", f"atrim=end_sample={samples}", "asetpts=N/SR/TB"])
    return ','.join(filters)


def _write_filter_script(path: str, ranges: list[tuple[int, int]], fps: float,
                         has_audio: bool, audio_idx: int = 0,
                         audio_sink: bool = False,
                         audio_bounds: list[tuple[float, float]] | None = None,
                         vfr_passthrough: bool = False,
                         head_pts_fix: tuple[int, dict[int, int], list[int], list[int]] | None = None) -> None:
    fr = _fps_fraction(fps)
    lines = []
    labels = []
    use_src_audio_split = has_audio and audio_idx == 0 and len(ranges) > 1
    if use_src_audio_split:
        split_labels = "".join(f"[ain{i}]" for i in range(len(ranges)))
        lines.append(f"[stable_audio]{_AUDIO_TIMELINE_FILTER},asplit={len(ranges)}{split_labels}")
    fix_info = head_pts_fix if (vfr_passthrough and head_pts_fix is not None) else None
    max_head = max(fix_info[1]) if (fix_info is not None and fix_info[1]) else -1
    for idx, (start, end) in enumerate(ranges):
        # FFmpeg 已按显示矩阵自动转正像素，7.1 的多输入滤镜可能再次传递原矩阵。
        if fix_info is not None:
            fix_ts, fix_overrides, fix_pts, raw_pts = fix_info
            local_ov = (
                [
                    (src_i - start, fix_overrides[src_i] - fix_pts[start])
                    for src_i in range(start, min(end, max_head + 1))
                    if src_i in fix_overrides
                ]
                if start <= max_head and start < len(fix_pts)
                else []
            )
            if local_ov:
                shift = raw_pts[start] - fix_pts[start]
                if shift == 0:
                    base_expr = "PTS-STARTPTS"
                elif shift > 0:
                    base_expr = f"PTS-STARTPTS+{shift}"
                else:
                    base_expr = f"PTS-STARTPTS-{abs(shift)}"
                inner = base_expr
                for local_i, val in reversed(local_ov):
                    inner = f"if(eq(N,{local_i}),{val},{inner})"
                v_pts = f"settb=1/{fix_ts},setpts='if(gt(N,{local_ov[-1][0]}),{base_expr},{inner})'"
            else:
                v_pts = f"settb=1/{fix_ts},setpts=PTS-STARTPTS"
        else:
            v_pts = "setpts=PTS-STARTPTS"
        lines.append(f"[0:v:0]trim=start_frame={start}:end_frame={end},{v_pts},"
                     f"sidedata=mode=delete:type=DISPLAYMATRIX[v{idx}]")
        labels.append(f"[v{idx}]")
        if has_audio:
            a_start, a_end = audio_bounds[idx] if audio_bounds is not None else (start / fps, end / fps)
            if audio_idx == 1:
                duration = a_end - a_start
                lines.append(f"[1:a:0]atrim=duration={duration:.9f},asetpts=PTS-STARTPTS[a{idx}]")
            else:
                audio_input = f"[ain{idx}]" if use_src_audio_split else f"[stable_audio]{_AUDIO_TIMELINE_FILTER},"
                lines.append(f"{audio_input}{_audio_cut_filter(a_start, a_end)}[a{idx}]")
            labels.append(f"[a{idx}]")
    if vfr_passthrough:
        lines.append("".join(labels) + f"concat=n={len(ranges)}:v=1:a={1 if has_audio else 0}"
                     + ("[outv][outa]" if has_audio else "[outv]"))
    else:
        lines.append("".join(labels) + f"concat=n={len(ranges)}:v=1:a={1 if has_audio else 0}"
                     + ("[vcat][outa]" if has_audio else "[vcat]"))
        lines.append(f"[vcat]settb=expr={fr.denominator}/{fr.numerator},setpts=N[outv]")
    if has_audio and audio_sink:
        # 不要音频也要留在滤镜图里（见 _build_filter_cmd 注释），用 anullsink 吃掉，
        # 否则 ffmpeg 会报 "Error binding filtergraph inputs/outputs"
        lines.append("[outa]anullsink")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(";\n".join(lines))


def _build_filter_cmd(ffmpeg: str, video_path: str, out_path: str, script_path: str,
                      base: int, rel: list[tuple[int, int]], fps: float, quality: int,
                      use_gpu: bool, gpu_encoder: str, preset: str | None, profile,
                      graph_audio: bool, map_audio: bool, silent_audio: bool,
                      target_bitrate_kbps: int | None = None,
                      encode_threads: int | None = None,
                      audio_bounds: list[tuple[float, float]] | None = None,
                      vfr_passthrough: bool = False,
                      last_frame_dur_us: int | None = None, avi_chunk: bool = False,
                      head_pts_fix: tuple[int, dict[int, int], list[int], list[int]] | None = None) -> list[str]:
    """组装 trim+concat 滤镜命令。

    graph_audio 必须为 True：concat 滤镜在 a=0 且分支较多时只输出极少数帧
    （实测 100 个单帧分支只出 2 帧）。源没有音频时用 anullsrc 补一路静音，
    音频是否写进成品由 map_audio 决定。
    """
    audio_idx = 1 if silent_audio else 0
    _write_filter_script(
        script_path, rel, fps, graph_audio, audio_idx,
        audio_sink=not map_audio,
        audio_bounds=audio_bounds,
        vfr_passthrough=vfr_passthrough,
        head_pts_fix=head_pts_fix if base == 0 else None,
    )
    fr = _fps_fraction(fps)

    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostats", "-nostdin",
           *_hwaccel_input_args(profile, use_gpu=use_gpu)]
    if base > 0:
        cmd += ["-ss", f"{base / fps:.6f}"]
    cmd += ["-reinit_filter:v", "0", "-i", video_path]
    if silent_audio:
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
    elif graph_audio:
        cmd += ["-filter_complex", _audio_input_graph(rel, fps, audio_bounds)]
    cmd += ["-/filter_complex", script_path, "-map", "[outv]"]
    if map_audio:
        cmd += ["-map", "[outa]", "-abort_on", "empty_output_stream"]
    enc_args = _apply_cpu_threads(
        _encode_args(quality, use_gpu, gpu_encoder, ffmpeg, preset,
                     target_bitrate_kbps=target_bitrate_kbps),
        encode_threads,
    )
    cmd += enc_args
    if vfr_passthrough:
        total_out = sum(e - s for s, e in rel)
        if last_frame_dur_us is not None and int(last_frame_dur_us) > 0:
            last_dur_us = max(1000, int(last_frame_dur_us))
        elif audio_bounds is not None and rel:
            last_seg_n = max(1, rel[-1][1] - rel[-1][0])
            last_dur_us = max(
                1000,
                int(round((audio_bounds[-1][1] - audio_bounds[-1][0]) / last_seg_n * 1_000_000)),
            )
        else:
            last_dur_us = max(1000, int(round(1_000_000 / max(float(fps), 1.0))))
        enc_name = enc_args[1] if len(enc_args) > 1 else ""
        cmd += [
            *_no_bframes_args(enc_name),
            "-fps_mode", "passthrough",
            "-enc_time_base:v", "1/1000000",
            "-bsf:v", f"setts=duration=if(eq(N\\,{max(0, total_out - 1)})\\,{last_dur_us}\\,NEXT_PTS-PTS)",
        ]
    else:
        if avi_chunk or os.path.splitext(out_path)[1].lower() == ".avi":
            cmd += [*_no_bframes_args(enc_args[1]), "-avoid_negative_ts", "disabled"]
            # 已按 N 重建固定间隔，不让同步器按源帧时长再次补帧。
            cmd += ["-fps_mode:v", "passthrough", "-enc_time_base:v", "filter",
                    "-bsf:v", "setts=pts=PTS:dts=DTS:duration=1"]
        else:
            cmd += ["-fps_mode", "cfr", "-r", f"{fr.numerator}/{fr.denominator}"]
    cmd += ["-c:a", "aac"] if map_audio else ["-an"]
    cmd += ["-progress", "pipe:1", out_path]
    return cmd


def _run_filter_export(ffmpeg: str, video_path: str, output_path: str, base: int,
                       rel_ranges: list[tuple[int, int]], fps: float, quality: int,
                       use_gpu: bool, gpu_encoder: str, has_audio: bool,
                       progress_cb=None, preset: str | None = None,
                       cancel_event=None, profile=None,
                       ratio_base: float = 0.02, ratio_span: float = 0.96,
                       target_bitrate_kbps: int | None = None,
                       encode_threads: int | None = None,
                       audio_bounds: list[tuple[float, float]] | None = None,
                       vfr_passthrough: bool = False,
                       last_frame_dur_us: int | None = None,
                       head_pts_fix: tuple[int, dict[int, int], list[int], list[int]] | None = None) -> bool:
    """跑一次 trim+concat 滤镜导出；base>0 时先 seek 到该帧再解。

    has_audio 只表示「音频要不要写进成品」，滤镜图始终带音频分支。
    """
    total_frames = sum(e - s for s, e in rel_ranges)
    src_audio = _resolve_hook("_has_audio_stream", _has_audio_stream, _ORIG_HAS_AUDIO_STREAM, "exporter.probe")(video_path, ffmpeg_path=ffmpeg)
    out_dir = os.path.dirname(os.path.abspath(output_path)) or "."
    ext = os.path.splitext(output_path)[1] or ".mp4"
    with tempfile.TemporaryDirectory(prefix="aae_flt_", dir=out_dir, ignore_cleanup_errors=True) as tmpdir:
        filter_file = os.path.join(tmpdir, "filter.txt")
        tmp_out = os.path.join(tmpdir, f"filter{ext}")
        build_kw: dict = {"target_bitrate_kbps": target_bitrate_kbps}
        if encode_threads is not None:
            build_kw["encode_threads"] = encode_threads
        if audio_bounds is not None:
            build_kw["audio_bounds"] = audio_bounds
        if vfr_passthrough:
            build_kw["vfr_passthrough"] = True
            if last_frame_dur_us is not None:
                build_kw["last_frame_dur_us"] = last_frame_dur_us
            if head_pts_fix is not None:
                build_kw["head_pts_fix"] = head_pts_fix
        cmd = _resolve_hook("_build_filter_cmd", _build_filter_cmd, _ORIG_BUILD_FILTER_CMD)(ffmpeg, video_path, tmp_out, filter_file, base,
                                rel_ranges, fps, quality, use_gpu, gpu_encoder,
                                preset, profile, graph_audio=True,
                                map_audio=bool(has_audio) and src_audio,
                                silent_audio=not (has_audio and src_audio),
                                **build_kw)

        ok, err = _resolve_hook("_run_ffmpeg_progress", _run_ffmpeg_progress, _ORIG_RUN_FFMPEG_PROGRESS, "exporter.common")(
            cmd, total_frames, progress_cb=progress_cb, cancel_event=cancel_event,
            ratio_base=ratio_base, ratio_span=ratio_span, timeout=14400.0)
        if _is_source_corrupt_error_text(err):
            raise SourceCorruptError(f"源视频已损坏或被截断，已中止滤镜导出：{err[:300]}")
        if not ok:
            enc, _ = gpu_caps.resolve_video_encoder(use_gpu, gpu_encoder, ffmpeg_path=ffmpeg)
            app_core.warn(f"滤镜导出失败（编码器 {enc}）：{err[:300]}", "exporter")
            return False
        if not (os.path.isfile(tmp_out) and os.path.getsize(tmp_out) > 0):
            return False
        _check_export_cancelled(cancel_event)
        os.replace(tmp_out, output_path)
    return os.path.isfile(output_path) and os.path.getsize(output_path) > 0


def _export_ranges_with_ffmpeg_filters(
        video_path: str, output_path: str, ranges: list[tuple[int, int]],
        fps: float, quality: int, use_gpu: bool, gpu_encoder: str,
        include_audio: bool, progress_cb=None,
        ffmpeg_path: str | None = None, preset: str | None = None,
        cancel_event=None, profile=None,
        ratio_base: float = 0.02, ratio_span: float = 0.96,
        keyframes=None, status_cb=None,
        bitrate_mode: str = "quality",
        bitrate_mbps: float | None = None,
        target_bitrate_kbps: int | None = None,
        encode_threads: int | None = None,
        encoder_out: dict | None = None) -> bool:
    """滤镜 trim+concat 导出（左闭右开区间）。

    区间起点靠后时以最近关键帧为锚点做输入 seek，只解码自己那一段；
    不对齐就从头解。锚点跑到偏差时会自动退回从头解的版本。
    """
    if not ranges:
        return False
    try:
        ffmpeg = gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
    except FileNotFoundError:
        return False
    if target_bitrate_kbps is None:
        target_bitrate_kbps = _resolve_hook("_resolve_target_bitrate_kbps", _resolve_target_bitrate_kbps, _ORIG_RESOLVE_TARGET_BITRATE_KBPS, "exporter.common")(
            video_path, bitrate_mode, bitrate_mbps, ffmpeg)

    has_audio = include_audio and _resolve_hook("_has_audio_stream", _has_audio_stream, _ORIG_HAS_AUDIO_STREAM, "exporter.probe")(video_path, ffmpeg_path=ffmpeg)
    total_frames = sum(e - s for s, e in ranges)
    out_dir = os.path.dirname(os.path.abspath(output_path)) or "."
    ext = os.path.splitext(output_path)[1] or ".mp4"
    separate_audio = has_audio and ext.lower() == ".avi"
    vfr_bounds: list[tuple[float, float]] | None = None
    vfr_last_dur_us: int | None = None
    vfr_head_fix: tuple[int, dict[int, int], list[int], list[int]] | None = None
    vfr_passthrough = False
    eff_use_gpu = use_gpu
    eff_gpu_encoder = gpu_encoder
    vfr_fb_reason: str | None = None
    cfr_safe = _resolve_hook("_cfr_anchor_safe", _cfr_anchor_safe, _ORIG_CFR_ANCHOR_SAFE, "exporter.probe")(
        video_path, fps, ffmpeg_path=ffmpeg, cancel_event=cancel_event
    )
    anchor = 0
    if cfr_safe and ranges[0][0] > 0:
        keys = _verified_seek_keys(video_path, fps, ffmpeg, keyframes, cancel_event)
        anchor = _anchor_for(ranges[0][0], fps, keys)
    if not cfr_safe and ext.lower() != ".avi":
        ranges, vfr_bounds, vfr_last_dur_us, vfr_head_fix = _resolve_vfr_bounds_and_tail(
            video_path, ranges, fps, ffmpeg, cancel_event=cancel_event,
        )
        vfr_passthrough = vfr_bounds is not None
        if vfr_passthrough:
            enc, _ = gpu_caps.resolve_video_encoder(use_gpu, gpu_encoder, ffmpeg_path=ffmpeg)
            if enc not in _VFR_PASSTHROUGH_ENCODERS:
                vfr_fb_reason = f"变帧率直通滤镜导出：{enc} 不在 VFR 直通白名单，改用 libx264 编码"
                app_core.info(vfr_fb_reason, "exporter")
                eff_use_gpu = False
                eff_gpu_encoder = ""

    with tempfile.TemporaryDirectory(prefix="aae_fltr_", dir=out_dir, ignore_cleanup_errors=True) as tmpdir:
        cand = os.path.join(tmpdir, f"out{ext}")
        for base in ([anchor, 0] if anchor else [0]):
            if status_cb:
                status_cb("滤镜编码中…" if base == 0
                          else f"滤镜编码中（从第 {base} 帧起解）…")
            rel = [(s - base, e - base) for s, e in ranges]
            run_kw: dict = {"target_bitrate_kbps": target_bitrate_kbps}
            if encode_threads is not None:
                run_kw["encode_threads"] = encode_threads
            if base == 0 and vfr_bounds is not None:
                run_kw["audio_bounds"] = vfr_bounds
            if vfr_passthrough:
                run_kw["vfr_passthrough"] = True
                if vfr_last_dur_us is not None:
                    run_kw["last_frame_dur_us"] = vfr_last_dur_us
                if base == 0 and vfr_head_fix is not None:
                    run_kw["head_pts_fix"] = vfr_head_fix
            if not _resolve_hook("_run_filter_export", _run_filter_export, _ORIG_RUN_FILTER_EXPORT)(ffmpeg, video_path, cand, base, rel, fps,
                                      quality, eff_use_gpu, eff_gpu_encoder, has_audio and not separate_audio,
                                      progress_cb, preset, cancel_event, profile,
                                      ratio_base, ratio_span,
                                      **run_kw):
                _check_export_cancelled(cancel_event)
                if base:
                    continue
                if vfr_passthrough:
                    raise RuntimeError("源时钟滤镜导出失败，已停止固定帧率回退以保护原片时长")
                return False
            exp_dur = sum(e - s for s, e in vfr_bounds) if (base == 0 and vfr_passthrough and vfr_bounds is not None) else None
            ok_ver, why = _verify_legacy_output(
                cand, total_frames, fps, ffmpeg,
                expected_duration_sec=exp_dur, cancel_event=cancel_event,
            )
            if ok_ver:
                _check_export_cancelled(cancel_event)
                if separate_audio:
                    _mux_audio_for_ranges(video_path, cand, output_path, ranges, fps, ffmpeg,
                                          cancel_event, status_cb, keyframes)
                else:
                    os.replace(cand, output_path)
                if encoder_out is not None:
                    act_enc, act_reason = gpu_caps.resolve_video_encoder(
                        eff_use_gpu, eff_gpu_encoder, ffmpeg_path=ffmpeg,
                    )
                    encoder_out["encoder"] = act_enc
                    encoder_out["fallback_reason"] = vfr_fb_reason or act_reason
                return True
            if base == 0:
                if vfr_passthrough:
                    raise RuntimeError(f"源时钟滤镜校验未通过，已保留原目标：{why}")
                app_core.warn(f"滤镜导出{why}，拒绝发布不完整成片", "exporter")
                return False
            app_core.warn(f"定位导出{why}，改用从头解码重试", "exporter")
            if os.path.isfile(cand):
                with contextlib.suppress(OSError):
                    os.remove(cand)
    return False


def _mux_audio_for_ranges(video_path: str, video_only_path: str,
                          output_path: str, ranges: list[tuple[int, int]],
                          fps: float, ffmpeg_path: str | None = None,
                          cancel_event=None, status_cb=None,
                          keyframes=None, *,
                          video_is_cfr: bool = False) -> None:
    """把原片对应区间的音频剪出来，与 video_only_path 合成 output_path。

    区间多时必须分组：音频滤镜里每个 atrim 分支都会过一遍所有音频帧，
    几千个区间塞进一张图会慢到几十分钟（而且没有任何输出）。
    """
    if not _resolve_hook("_has_audio_stream", _has_audio_stream, _ORIG_HAS_AUDIO_STREAM, "exporter.probe")(video_path, ffmpeg_path=ffmpeg_path):
        out_dir = os.path.dirname(os.path.abspath(output_path)) or "."
        try:
            ff_bin = gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
        except FileNotFoundError:
            ff_bin = None
        with tempfile.TemporaryDirectory(prefix="aae_pub_", dir=out_dir, ignore_cleanup_errors=True) as tmpdir:
            if not _publish_video_file(video_only_path, output_path, ff_bin, tmpdir, cancel_event,
                                       fps=fps, expected=sum(e - s for s, e in ranges)):
                raise RuntimeError(f"无法将成片封装为目标容器：{output_path}")
        return

    ffmpeg = gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
    out_dir = os.path.dirname(os.path.abspath(output_path)) or "."
    ext = os.path.splitext(output_path)[1] or ".mp4"
    video_is_cfr = video_is_cfr or ext.lower() == ".avi"
    mux_keys = None
    vfr_bounds: list[tuple[float, float]] | None = None
    cfr_safe = _resolve_hook("_cfr_anchor_safe", _cfr_anchor_safe, _ORIG_CFR_ANCHOR_SAFE, "exporter.probe")(
        video_path, fps, ffmpeg_path=ffmpeg, cancel_event=cancel_event
    )
    # 固定帧率成片按源 PTS 裁音，避免把删区声音带进选区。
    if cfr_safe and not video_is_cfr:
        mux_keys = _verified_seek_keys(video_path, fps, ffmpeg, keyframes, cancel_event)
    else:
        ranges, vfr_bounds, _, _ = _resolve_vfr_bounds_and_tail(
            video_path, ranges, fps, ffmpeg, cancel_event=cancel_event, conform_audio=video_is_cfr)
        if video_is_cfr and vfr_bounds is None:
            raise RuntimeError('无法确定选区的源音频边界，已中止混流')
    # 每段长度取整片累计采样位置的差。分组或重试都不重置取整误差。
    targets = []
    if video_is_cfr:
        frames = previous = 0
        samples_per_frame = 48000 / _fps_fraction(fps)
        for start, stop in ranges:
            frames += stop - start
            boundary = round(frames * samples_per_frame)
            targets.append(boundary - previous)
            previous = boundary
    n_groups = max(1, -(-len(ranges) // _MAX_RANGES_PER_CHUNK))
    per = -(-len(ranges) // n_groups)
    with tempfile.TemporaryDirectory(prefix="aae_amux_", dir=out_dir, ignore_cleanup_errors=True) as tmpdir:
        parts: list[str] = []
        for gi in range(n_groups):
            group = ranges[gi * per:(gi + 1) * per]
            if not group:
                continue
            if cancel_event is not None and cancel_event.is_set():
                raise ExportCancelled("已取消导出")
            anchor = _anchor_for(group[0][0], fps, mux_keys) if mux_keys else 0
            for base in ([anchor, 0] if anchor else [0]):
                _check_export_cancelled(cancel_event)
                rel = [(s - base, e - base) for s, e in group]
                grp_bounds = (
                    vfr_bounds[gi * per:(gi + 1) * per]
                    if (base == 0 and vfr_bounds is not None)
                    else None
                )
                script = os.path.join(tmpdir, f"a{gi:03d}.txt")
                lines, labels = [], []
                use_asplit = len(rel) > 1
                if use_asplit:
                    split_labels = "".join(f"[ain{i}]" for i in range(len(rel)))
                    lines.append(f"[stable_audio]{_AUDIO_TIMELINE_FILTER},asplit={len(rel)}{split_labels}")
                for i, (s, e) in enumerate(rel):
                    a_s, a_e = grp_bounds[i] if grp_bounds is not None else (s / fps, e / fps)
                    samples = targets[gi * per + i] if video_is_cfr else None
                    audio_input = f"[ain{i}]" if use_asplit else f"[stable_audio]{_AUDIO_TIMELINE_FILTER},"
                    lines.append(f"{audio_input}{_audio_cut_filter(a_s, a_e, samples)}[a{i}]")
                    labels.append(f"[a{i}]")
                lines.append("".join(labels) + f"concat=n={len(rel)}:v=0:a=1[outa]")
                with open(script, "w", encoding="utf-8") as fh:
                    fh.write(";\n".join(lines))

                # 中间音轨不按块编码 AAC，以免每个块引入一次编码延时。
                part = os.path.join(tmpdir, f"a{gi:03d}.nut")
                cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostats",
                       "-nostdin"]
                if base > 0:
                    cmd += ["-ss", f"{base / fps:.6f}"]
                cmd += ["-i", video_path, "-filter_complex", _audio_input_graph(rel, fps, grp_bounds),
                        "-/filter_complex", script, "-abort_on", "empty_output_stream",
                        "-map", "[outa]", "-c:a", "pcm_s16le", part]
                ok, err = _resolve_hook("_run_ffmpeg_progress", _run_ffmpeg_progress, _ORIG_RUN_FFMPEG_PROGRESS, "exporter.common")(cmd, 0, cancel_event=cancel_event,
                                               timeout=7200.0)
                if _is_source_corrupt_error_text(err):
                    raise SourceCorruptError(f"源视频已损坏或被截断，音频切片中止：{err[:300]}")
                if ok:
                    break
                _check_export_cancelled(cancel_event)
                if not base:
                    raise RuntimeError(f"音频切片失败: {err[:300]}")
                app_core.warn("音频定位切片失败，从头解码重试", "exporter")
            parts.append(part)
            if status_cb:
                status_cb(f"混流音频 {gi + 1}/{n_groups}…")

        if len(parts) == 1:
            audio_input_args = ["-i", parts[0]]
        else:
            list_file = os.path.join(tmpdir, "alist.txt")
            tmpdir_norm = os.path.normcase(os.path.abspath(tmpdir))
            with open(list_file, "w", encoding="utf-8", newline="\n") as fh:
                for p in parts:
                    entry = (
                        os.path.basename(p)
                        if os.path.normcase(os.path.dirname(os.path.abspath(p))) == tmpdir_norm
                        else p.replace("\\", "/")
                    )
                    fh.write("file '" + entry.replace("'", "'\\''") + "'\n")
            audio_input_args = ["-f", "concat", "-safe", "0", "-i", list_file]

        # 不能用 -shortest：音频按 AAC 包粒度会比视频略短，会把尾部视频帧裁掉
        muxed = os.path.join(tmpdir, f"muxed{ext}")
        ok, err = _resolve_hook("_run_ffmpeg_progress", _run_ffmpeg_progress, _ORIG_RUN_FFMPEG_PROGRESS, "exporter.common")(
            [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostats", "-nostdin",
             "-i", video_only_path, *audio_input_args,
             "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
             "-af", "asetpts=N/SR/TB", "-c:a", "aac", "-b:a", "192k",
             *_avi_mux_args(ext, fps), muxed],
            0, cancel_event=cancel_event, timeout=3600.0)
        if not ok:
            raise RuntimeError(f"音频混流失败: {err[:300]}")
        if ext.lower() == ".avi":
            ok, why = _verify_legacy_output(muxed, sum(e - s for s, e in ranges), fps, ffmpeg,
                                            cancel_event=cancel_event)
            if not ok:
                raise RuntimeError(f"AVI 混流校验失败：{why}")
        _check_export_cancelled(cancel_event)
        os.replace(muxed, output_path)


def _open_ffmpeg_pipe_writer(output_path: str, fps: float, w: int, h: int, quality: int,
                             use_gpu: bool, gpu_encoder: str = "",
                             ffmpeg_path: str | None = None,
                             preset: str | None = None,
                             target_bitrate_kbps: int | None = None, *, for_avi: bool = False):
    ffmpeg = gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
    base_cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostats", "-nostdin",
        "-f", "rawvideo", "-pix_fmt", "bgr24",
        "-s", f"{w}x{h}", "-r", f"{fps}", "-i", "-", "-an",
    ]
    enc = _encode_args(quality, use_gpu, gpu_encoder, ffmpeg, preset,
                       target_bitrate_kbps=target_bitrate_kbps)
    cmd = base_cmd + enc
    if for_avi:
        cmd += _no_bframes_args(enc[1])
    cmd += ["-pix_fmt", "yuv420p", output_path]
    return _spawn_ffmpeg_pipe(cmd)


def _spawn_ffmpeg_pipe(cmd: list[str]):
    stderr_file = tempfile.TemporaryFile()
    try:
        process = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stderr=stderr_file,
            creationflags=_NO_WINDOW)
    except Exception:
        stderr_file.close()
        raise
    return _FFmpegPipe(process, stderr_file)


def _close_video_writer(writer_kind, writer, ffmpeg_proc):
    if writer_kind == "ffmpeg" and ffmpeg_proc:
        try:
            ffmpeg_proc.stdin.close()
        except OSError:
            pass
        stderr_file = ffmpeg_proc.stderr_file
        timed_out = False
        try:
            returncode = ffmpeg_proc.process.wait(timeout=1800)
        except subprocess.TimeoutExpired:
            ffmpeg_proc.process.kill()
            try:
                returncode = ffmpeg_proc.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                returncode = -1
            timed_out = True
        try:
            stderr_file.seek(0)
            err = stderr_file.read()
        finally:
            stderr_file.close()
        if timed_out:
            raise RuntimeError("ffmpeg 编码超时")
        if returncode != 0:
            raise RuntimeError(f"ffmpeg 编码失败: {err.decode('utf-8', errors='ignore')}")
    elif writer_kind == "cv2" and writer:
        writer.release()


def _export_per_frame(video_path: str, output_path: str, to_del: np.ndarray,
                      fps: float, quality: int, progress_cb=None,
                      use_gpu: bool = False, gpu_encoder: str = "",
                      ffmpeg_path: str | None = None, preset: str | None = None,
                      avoid_seek: bool = False, include_audio: bool = True,
                      cancel_event=None, report: dict | None = None,
                      bitrate_mode: str = "quality",
                      bitrate_mbps: float | None = None,
                      target_bitrate_kbps: int | None = None,
                      expected_frames: int | None = None):
    mode_norm = _normalize_bitrate_mode(bitrate_mode)
    total = len(to_del)
    ranges = _kept_frame_ranges(to_del)
    try:
        ffmpeg_bin = gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
    except FileNotFoundError:
        ffmpeg_bin = None
    if ffmpeg_bin is None and mode_norm in ("source", "custom"):
        raise RuntimeError(
            "未找到可用 FFmpeg，无法按「原片比特率」或「自定义比特率」导出；请先配置 FFmpeg 或改用「质量优先」"
        )
    if target_bitrate_kbps is None:
        target_bitrate_kbps = _resolve_hook("_resolve_target_bitrate_kbps", _resolve_target_bitrate_kbps, _ORIG_RESOLVE_TARGET_BITRATE_KBPS, "exporter.common")(
            video_path, mode_norm, bitrate_mbps, ffmpeg_path)

    out_dir = os.path.dirname(os.path.abspath(output_path)) or "."
    with tempfile.TemporaryDirectory(dir=out_dir, ignore_cleanup_errors=True) as tmpdir:
        candidate = os.path.join(tmpdir, 'export' + os.path.splitext(output_path)[1])
        video_only = os.path.join(tmpdir, 'video.mp4') if ffmpeg_bin else candidate
        writer_kind = writer = ffmpeg_proc = None
        cap = cv2.VideoCapture(video_path)
        written = 0
        enc_label = "libx264"
        reason = None
        aborted = True
        try:
            ret, sample = cap.read()
            if not ret:
                raise RuntimeError("无法读取视频帧")
            height, width = sample.shape[:2]

            if ffmpeg_bin:
                enc_label, reason = gpu_caps.resolve_video_encoder(
                    use_gpu, gpu_encoder, ffmpeg_path=ffmpeg_bin)
                ffmpeg_proc = _open_ffmpeg_pipe_writer(
                    video_only, fps, width, height, quality,
                    use_gpu=use_gpu, gpu_encoder=gpu_encoder, ffmpeg_path=ffmpeg_bin,
                    preset=preset, target_bitrate_kbps=target_bitrate_kbps,
                    for_avi=output_path.lower().endswith(".avi"))
                writer_kind = "ffmpeg"
            else:
                reason = "未找到可用 FFmpeg，使用本地兜底编码且无法保留音频"
                fourcc = cv2.VideoWriter_fourcc(*'mp4v')
                writer = cv2.VideoWriter(video_only, fourcc, fps, (width, height))
                if not writer.isOpened():
                    writer.release()
                    raise RuntimeError("cv2.VideoWriter 无法打开输出文件进行写入")
                writer_kind = "cv2"
                enc_label = "cv2/mp4v"

            pending_frame = sample
            idx = 0
            while idx < total:
                _check_export_cancelled(cancel_event)
                if to_del[idx]:
                    next_keep = idx + 1
                    while next_keep < total and to_del[next_keep]:
                        next_keep += 1
                    if next_keep >= total:
                        break
                    gap = next_keep - idx
                    if pending_frame is not None:
                        pending_frame = None
                        gap -= 1
                    # 缺乏可靠帧位索引时禁用 CAP_PROP_POS_FRAMES 盲跳，顺序 grab 保证 VFR 帧身份精确
                    for step_i in range(gap):
                        if (step_i & 63) == 0:
                            _check_export_cancelled(cancel_event)
                        if not cap.grab():
                            raise RuntimeError(f"第 {next_keep} 帧应保留，但解码提前结束")
                    idx = next_keep
                    continue

                if pending_frame is not None:
                    frame = pending_frame
                    pending_frame = None
                else:
                    ret, frame = cap.read()
                    if not ret:
                        raise RuntimeError(f"第 {idx} 帧应保留，但解码提前结束")
                if writer_kind == "ffmpeg":
                    try:
                        ffmpeg_proc.stdin.write(frame.tobytes())
                    except (BrokenPipeError, OSError) as exc:
                        with contextlib.suppress(OSError):
                            ffmpeg_proc.stdin.close()
                        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                            ffmpeg_proc.process.wait(timeout=5)
                        stderr_text = ""
                        try:
                            ffmpeg_proc.stderr_file.seek(0)
                            stderr_text = ffmpeg_proc.stderr_file.read().decode("utf-8", errors="ignore").strip()
                        except OSError:
                            stderr_text = ""
                        if stderr_text:
                            raise RuntimeError(f"ffmpeg 编码失败: {stderr_text[:1000]}") from exc
                        raise
                else:
                    writer.write(frame)
                written += 1
                idx += 1
                if progress_cb and written % 60 == 0:
                    progress_cb(idx / max(1, total), written)
            aborted = False
        finally:
            cap.release()
            if aborted:
                if ffmpeg_proc:
                    if ffmpeg_proc.stdin is not None:
                        with contextlib.suppress(OSError):
                            ffmpeg_proc.stdin.close()
                    if ffmpeg_proc.process.poll() is None:
                        with contextlib.suppress(OSError):
                            ffmpeg_proc.process.kill()
                        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                            ffmpeg_proc.process.wait(timeout=5)
                    with contextlib.suppress(OSError):
                        ffmpeg_proc.stderr_file.close()
                if writer_kind == "cv2" and writer:
                    with contextlib.suppress(Exception):
                        writer.release()
            else:
                _close_video_writer(writer_kind, writer, ffmpeg_proc)

        _check_export_cancelled(cancel_event)
        want_frames = written if expected_frames is None else int(expected_frames)
        if written != want_frames:
            raise RuntimeError(f"逐帧导出帧数不符（实际 {written} 帧 vs 期望 {want_frames} 帧）")
        if ffmpeg_bin:
            ok_ver, why = _verify_legacy_output(video_only, want_frames, fps, ffmpeg_bin,
                                                cancel_event=cancel_event)
            if not ok_ver:
                raise RuntimeError(f"逐帧导出校验失败：{why}")
        src_audio = bool(ffmpeg_bin and _resolve_hook("_has_audio_stream", _has_audio_stream, _ORIG_HAS_AUDIO_STREAM, "exporter.probe")(video_path, ffmpeg_path=ffmpeg_bin))
        mux_audio = bool(include_audio and src_audio)
        if mux_audio:
            _resolve_hook("_mux_audio_for_ranges", _mux_audio_for_ranges, _ORIG_MUX_AUDIO_FOR_RANGES)(video_path, video_only, candidate, ranges, fps,
                                  ffmpeg_path=ffmpeg_bin, cancel_event=cancel_event,
                                  video_is_cfr=True)
            _check_export_cancelled(cancel_event)
            ok_mux, why_mux = _verify_legacy_output(candidate, want_frames, fps, ffmpeg_bin,
                                                    cancel_event=cancel_event)
            if not ok_mux:
                raise RuntimeError(f"逐帧混流后校验失败：{why_mux}")
            _check_export_cancelled(cancel_event)
            os.replace(candidate, output_path)
        elif ffmpeg_bin:
            if not _publish_video_file(video_only, output_path, ffmpeg_bin, tmpdir, cancel_event,
                                       fps=fps, expected=want_frames):
                raise RuntimeError(f"无法将逐帧成片封装为目标容器：{output_path}")
        else:
            os.replace(video_only, output_path)
        _fill_report(report, mode="per_frame", encoder=enc_label, workers=1,
                     ffmpeg_used=bool(ffmpeg_bin),
                     audio_preserved=mux_audio, source_has_audio=src_audio,
                     fallback_reason=reason,
                     bitrate_mode=mode_norm,
                     target_bitrate_kbps=target_bitrate_kbps if ffmpeg_bin else None)
    return written, total


def _export_chunks_parallel(video_path: str, output_path: str,
                            ranges: list[tuple[int, int]], fps: float,
                            quality: int, use_gpu: bool, gpu_encoder: str,
                            ffmpeg: str, workers: int, preset: str | None,
                            progress_cb, cancel_event, profile,
                            keyframes=None, status_cb=None,
                            include_audio: bool = True,
                            report: dict | None = None,
                            bitrate_mode: str = "quality",
                            bitrate_mbps: float | None = None,
                            target_bitrate_kbps: int | None = None) -> bool:
    """按块并行重编码再 concat。

    块大小按「最多 _MAX_RANGES_PER_CHUNK 个区间」切，而不是按并发数切：
    区间一多滤镜图初始化就极慢且期间没有任何进度输出。每块以关键帧为锚点
    做输入 seek，块内 trim 用相对帧号，因此只解码自己那一段。
    """
    mode_norm = _normalize_bitrate_mode(bitrate_mode)
    if target_bitrate_kbps is None:
        target_bitrate_kbps = _resolve_hook("_resolve_target_bitrate_kbps", _resolve_target_bitrate_kbps, _ORIG_RESOLVE_TARGET_BITRATE_KBPS, "exporter.common")(
            video_path, mode_norm, bitrate_mbps, ffmpeg)
    expected = sum(e - s for s, e in ranges)
    # 块数同时受两头约束：至少要够喂满并发（每块固定开销不小），
    # 每块区间数又不能太多（每个 trim 分支都要过一遍解码流）
    n_chunks = max(workers, -(-len(ranges) // _MAX_RANGES_PER_CHUNK))
    per = -(-len(ranges) // n_chunks)
    chunks = [ranges[i:i + per] for i in range(0, len(ranges), per)]
    n_chunks = len(chunks)
    if n_chunks < 2:
        return False
    if _resolve_hook("_cfr_anchor_safe", _cfr_anchor_safe, _ORIG_CFR_ANCHOR_SAFE, "exporter.probe")(
        video_path, fps, ffmpeg_path=ffmpeg, cancel_event=cancel_event
    ):
        keyframes = _verified_seek_keys(video_path, fps, ffmpeg, keyframes, cancel_event)
    elif output_path.lower().endswith(".avi"):
        # AVI 每块按帧号重建固定间隔，声音另按源 PTS 裁剪。不能按平均帧率定位。
        keyframes = ()
    else:
        app_core.info("检测到变帧率或时基偏差，分块并行导出回退单遍从头滤镜", "exporter")
        return False
    src_audio = _resolve_hook("_has_audio_stream", _has_audio_stream, _ORIG_HAS_AUDIO_STREAM, "exporter.probe")(video_path, ffmpeg_path=ffmpeg)
    has_audio = include_audio and src_audio
    separate_audio = has_audio and output_path.lower().endswith(".avi")
    enc, reason = gpu_caps.resolve_video_encoder(use_gpu, gpu_encoder, ffmpeg_path=ffmpeg)
    concurrency = max(1, min(workers, n_chunks))
    app_core.info(f"分块并行导出：{n_chunks} 块 / 并发 {concurrency} / "
                  f"编码器 {enc}", "exporter")
    if status_cb:
        status_cb(f"分块编码 0/{n_chunks}（并发 {concurrency}）")
    chunk_t0 = time.perf_counter()

    out_dir = os.path.dirname(os.path.abspath(output_path)) or "."
    with tempfile.TemporaryDirectory(prefix="aae_chunk_", dir=out_dir, ignore_cleanup_errors=True) as tmpdir:
        parts = [os.path.join(tmpdir, f"c{i:03d}.mp4") for i in range(n_chunks)]
        progress = [0.0] * n_chunks
        finished = [0]
        lock = threading.Lock()
        corrupt_ev = threading.Event()
        corrupt_err: list[SourceCorruptError] = []

        chunk_cancel = CombinedCancelEvent(cancel_event, corrupt_ev)

        def run_chunk(ci: int) -> bool:
            if corrupt_ev.is_set():
                return False
            chunk = chunks[ci]
            base = _anchor_for(chunk[0][0], fps, keyframes)
            rel = [(s - base, e - base) for s, e in chunk]
            filter_file = os.path.join(tmpdir, f"f{ci:03d}.txt")
            cmd = _resolve_hook("_build_filter_cmd", _build_filter_cmd, _ORIG_BUILD_FILTER_CMD)(ffmpeg, video_path, parts[ci], filter_file, base,
                                    rel, fps, quality, use_gpu, gpu_encoder, preset,
                                    profile, graph_audio=True, map_audio=has_audio and not separate_audio,
                                    silent_audio=not has_audio or separate_audio, avi_chunk=output_path.lower().endswith(".avi"),
                                    target_bitrate_kbps=target_bitrate_kbps)

            chunk_total = sum(e - s for s, e in rel)

            def _prog(frac, done, _ci=ci):
                with lock:
                    progress[_ci] = frac
                    if progress_cb:
                        progress_cb(0.02 + 0.88 * (sum(progress) / len(progress)), done)

            try:
                ok, err = _resolve_hook("_run_ffmpeg_progress", _run_ffmpeg_progress, _ORIG_RUN_FFMPEG_PROGRESS, "exporter.common")(
                    cmd, chunk_total, progress_cb=_prog, cancel_event=chunk_cancel,
                    ratio_base=0.0, ratio_span=1.0, timeout=14400.0)
            except ExportCancelled:
                if corrupt_ev.is_set() and not (cancel_event is not None and cancel_event.is_set()):
                    return False
                raise
            with lock:
                finished[0] += 1
                done_n = finished[0]
            if _is_source_corrupt_error_text(err):
                exc = SourceCorruptError(f"源视频已损坏或被截断，分块 {ci + 1}/{n_chunks} 中止：{err[:200]}")
                with lock:
                    if not corrupt_err:
                        corrupt_err.append(exc)
                corrupt_ev.set()
                raise exc
            if not ok:
                app_core.warn(f"块 {ci + 1}/{n_chunks} 编码失败：{err[:200]}", "exporter")
            elif status_cb:
                used = time.perf_counter() - chunk_t0
                status_cb(f"分块编码 {done_n}/{n_chunks}（并发 {concurrency}，"
                          f"已用 {int(used // 60)}:{int(used % 60):02d}）")
            return ok

        with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as ex:
            results = list(ex.map(run_chunk, range(n_chunks)))
        if corrupt_err and not (cancel_event is not None and cancel_event.is_set()):
            raise corrupt_err[0]
        if cancel_event is not None and cancel_event.is_set():
            raise ExportCancelled("已取消导出")
        if not all(results):
            return False

        video_only = os.path.join(tmpdir, "merged.mp4")
        if not _concat_parts(parts, video_only, ffmpeg, tmpdir, cancel_event=cancel_event):
            app_core.warn("分块 concat 失败，回退单遍滤镜", "exporter")
            return False
        ok_ver, why = _verify_legacy_output(video_only, expected, fps, ffmpeg, tolerance_frames=1.5,
                                            cancel_event=cancel_event)
        if not ok_ver:
            app_core.warn(f"分块导出{why}，回退单遍滤镜", "exporter")
            return False

        # AVI 和单遍共用一次音频编码，其他容器沿用每块自带的音频。
        if status_cb:
            status_cb("写入文件…")
        if separate_audio:
            _mux_audio_for_ranges(video_path, video_only, output_path, ranges, fps, ffmpeg,
                                  cancel_event, status_cb, keyframes)
        elif not _publish_video_file(video_only, output_path, ffmpeg, tmpdir, cancel_event,
                                     fps=fps, expected=expected):
            app_core.warn("分块导出目标容器封装失败，回退单遍滤镜", "exporter")
            return False
    _fill_report(report, mode="chunks", encoder=enc, workers=concurrency,
                 ffmpeg_used=True,
                 audio_preserved=has_audio, source_has_audio=src_audio,
                 fallback_reason=reason,
                 bitrate_mode=mode_norm, target_bitrate_kbps=target_bitrate_kbps)
    if progress_cb:
        progress_cb(1.0, expected)
    return True

_ORIG_BUILD_FILTER_CMD = _build_filter_cmd
_ORIG_CFR_ANCHOR_SAFE = _cfr_anchor_safe
_ORIG_DURATION_OK = _duration_ok
_ORIG_HAS_AUDIO_STREAM = _has_audio_stream
_ORIG_MUX_AUDIO_FOR_RANGES = _mux_audio_for_ranges
_ORIG_PROBE_COPY_PACKET_CRCS = _probe_copy_packet_crcs
_ORIG_PROBE_COPY_STREAM_INDEX = _probe_copy_stream_index
_ORIG_RESOLVE_TARGET_BITRATE_KBPS = _resolve_target_bitrate_kbps
_ORIG_RUN_FFMPEG_PROGRESS = _run_ffmpeg_progress
_ORIG_RUN_FILTER_EXPORT = _run_filter_export
_ORIG_VIDEO_FRAME_COUNT = _video_frame_count
_ORIG_KEYFRAME_FRAMES = keyframe_frames
_ORIG_MEDIA_DURATION = media_duration
