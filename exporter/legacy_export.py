"""传统阶梯回退导出（无损直通、单遍/并行滤镜、音频混流与逐帧管道）。"""

from __future__ import annotations

import concurrent.futures
import contextlib
import os
import subprocess
import tempfile
import threading
import time

import cv2
import numpy as np

import app_core
import gpu_caps

from .common import (
    ExportCancelled,
    _FFmpegPipe,
    _MAX_RANGES_PER_CHUNK,
    _NO_WINDOW,
    _apply_cpu_threads,
    _check_export_cancelled,
    _encode_args,
    _fill_report,
    _hwaccel_input_args,
    _kept_frame_ranges,
    _normalize_bitrate_mode,
    _resolve_hook,
    _resolve_target_bitrate_kbps,
    _run_ffmpeg_progress,
)
from .probe import (
    _anchor_for,
    _count_tolerance,
    _duration_ok,
    _has_audio_stream,
    _video_frame_count,
    _video_frame_total,
    keyframe_frames,
)

def _copy_one_range(video_path: str, out_path: str, start: int, end: int,
                    fps: float, ffmpeg: str, timeout: float = 600.0) -> bool:
    """无损复制一段。

    用 -frames:v 而不是 -t 时长：-t 会因时间戳取整多带 1 帧。
    """
    n = max(0, int(end) - int(start))
    if n <= 0:
        return False
    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
           "-ss", f"{start / fps:.6f}", "-i", video_path,
           "-frames:v", str(n),
           "-c", "copy", "-avoid_negative_ts", "make_zero", "-an", out_path]
    try:
        res = subprocess.run(cmd, check=False, capture_output=True, timeout=timeout,
                             creationflags=_NO_WINDOW)
    except Exception:
        return False
    return res.returncode == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 0


def _concat_parts(parts: list[str], out_path: str, ffmpeg: str,
                  tmpdir: str, copy_streams: bool = True) -> bool:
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
    try:
        res = subprocess.run(cmd, check=False, capture_output=True, timeout=3600,
                             creationflags=_NO_WINDOW)
    except Exception:
        return False
    return res.returncode == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 0


def _try_copy_export(video_path: str, output_path: str,
                     ranges: list[tuple[int, int]], fps: float,
                     profile, ffmpeg: str, progress_cb=None,
                     cancel_event=None, workers: int = 4,
                     keyframes=None, status_cb=None, include_audio: bool = True) -> bool:
    expected = sum(e - s for s, e in ranges)
    if expected <= 0:
        return False
    keys = set(keyframes) if keyframes else set(_resolve_hook("keyframe_frames", keyframe_frames, _ORIG_KEYFRAME_FRAMES, "exporter.probe")(
        video_path, fps, ffmpeg_path=ffmpeg, status_cb=status_cb))
    if not keys:
        return False

    # 输入 seek 会回退到关键帧，不能把相邻帧当作命中。含 B 帧时包顺序
    # 不同于显示顺序，按包数在 GOP 内截断也会取错画面，即使帧数完全相同。
    if any(start not in keys for start, _ in ranges):
        app_core.info("无损直通未命中：起点未对齐关键帧，改用重编码", "exporter")
        return False
    unaligned_ends = {end for _, end in ranges if end not in keys}
    if unaligned_ends and unaligned_ends != {_video_frame_total(video_path)}:
        app_core.info("无损直通未命中：终点截断 GOP，改用重编码", "exporter")
        return False

    out_dir = os.path.dirname(os.path.abspath(output_path)) or "."
    with tempfile.TemporaryDirectory(prefix="aae_copy_", dir=out_dir, ignore_cleanup_errors=True) as tmpdir:
        parts = [os.path.join(tmpdir, f"p{i:05d}.mp4") for i in range(len(ranges))]
        done = 0
        lock = threading.Lock()

        def _one(i: int) -> bool:
            nonlocal done
            if cancel_event is not None and cancel_event.is_set():
                return False
            s, e = ranges[i]
            ok = _copy_one_range(video_path, parts[i], s, e, fps, ffmpeg)
            with lock:
                done += 1
                if progress_cb:
                    progress_cb(0.02 + 0.86 * done / len(ranges), 0)
            return ok

        max_w = max(1, min(int(workers), 8, len(ranges)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as ex:
            results = list(ex.map(_one, range(len(ranges))))
        if cancel_event is not None and cancel_event.is_set():
            raise ExportCancelled("已取消导出")
        if not all(results):
            app_core.warn("逐段无损复制失败，改用重编码路径", "exporter")
            return False

        video_only = os.path.join(tmpdir, "video_only.mp4")
        if not _concat_parts(parts, video_only, ffmpeg, tmpdir):
            app_core.warn("无损直通 concat 失败，改用重编码路径", "exporter")
            return False

        # 先做 O(1) 的时长校验，只有存疑时才全解码计数
        ok_dur, why = _resolve_hook("_duration_ok", _duration_ok, _ORIG_DURATION_OK, "exporter.probe")(video_only, expected, fps, ffmpeg_path=ffmpeg)
        if not ok_dur:
            got = _resolve_hook("_video_frame_count", _video_frame_count, _ORIG_VIDEO_FRAME_COUNT, "exporter.probe")(video_only, ffmpeg_path=ffmpeg)
            if got > 0 and abs(got - expected) <= _count_tolerance(len(ranges)):
                app_core.info(f"时长校验存疑但帧数正确（{got} vs {expected}），继续", "exporter")
            else:
                app_core.warn(f"无损直通{why}，改用重编码路径", "exporter")
                return False

        if include_audio and _resolve_hook("_has_audio_stream", _has_audio_stream, _ORIG_HAS_AUDIO_STREAM, "exporter.probe")(video_path, ffmpeg_path=ffmpeg):
            _resolve_hook("_mux_audio_for_ranges", _mux_audio_for_ranges, _ORIG_MUX_AUDIO_FOR_RANGES)(video_path, video_only, output_path, ranges, fps,
                                  ffmpeg_path=ffmpeg, cancel_event=cancel_event,
                                  status_cb=status_cb, keyframes=keys)
        else:
            _check_export_cancelled(cancel_event)
            os.replace(video_only, output_path)
    if progress_cb:
        progress_cb(1.0, expected)
    return True


def _write_filter_script(path: str, ranges: list[tuple[int, int]], fps: float,
                         has_audio: bool, audio_idx: int = 0,
                         audio_sink: bool = False) -> None:
    lines = []
    labels = []
    for idx, (start, end) in enumerate(ranges):
        lines.append(f"[0:v]trim=start_frame={start}:end_frame={end},"
                     f"setpts=PTS-STARTPTS[v{idx}]")
        labels.append(f"[v{idx}]")
        if has_audio:
            lines.append(f"[{audio_idx}:a]atrim=start={start / fps:.9f}:end={end / fps:.9f},"
                         f"asetpts=PTS-STARTPTS[a{idx}]")
            labels.append(f"[a{idx}]")
    lines.append("".join(labels) + f"concat=n={len(ranges)}:v=1:a={1 if has_audio else 0}"
                 + ("[outv][outa]" if has_audio else "[outv]"))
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
                      encode_threads: int | None = None) -> list[str]:
    """组装 trim+concat 滤镜命令。

    graph_audio 必须为 True：concat 滤镜在 a=0 且分支较多时只输出极少数帧
    （实测 100 个单帧分支只出 2 帧）。源没有音频时用 anullsrc 补一路静音，
    音频是否写进成品由 map_audio 决定。
    """
    audio_idx = 1 if silent_audio else 0
    _write_filter_script(script_path, rel, fps, graph_audio, audio_idx, audio_sink=not map_audio)

    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostats", "-nostdin",
           *_hwaccel_input_args(profile, use_gpu=use_gpu)]
    if base > 0:
        cmd += ["-ss", f"{base / fps:.6f}"]
    cmd += ["-i", video_path]
    if silent_audio:
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
    cmd += ["-/filter_complex", script_path, "-map", "[outv]"]
    if map_audio:
        cmd += ["-map", "[outa]"]
    cmd += _apply_cpu_threads(
        _encode_args(quality, use_gpu, gpu_encoder, ffmpeg, preset,
                     target_bitrate_kbps=target_bitrate_kbps),
        encode_threads,
    )
    cmd += ["-c:a", "aac"] if map_audio else ["-an"]
    # concat 的输出帧率可能未定义。传统路径按固定 fps 裁剪音频，显式指定
    # 对应视频帧率，避免部分 FFmpeg 版本写出末帧不可播放的 MP4。
    cmd += ["-r:v", str(fps), "-progress", "pipe:1", out_path]
    return cmd


def _run_filter_export(ffmpeg: str, video_path: str, output_path: str, base: int,
                       rel_ranges: list[tuple[int, int]], fps: float, quality: int,
                       use_gpu: bool, gpu_encoder: str, has_audio: bool,
                       progress_cb=None, preset: str | None = None,
                       cancel_event=None, profile=None,
                       ratio_base: float = 0.02, ratio_span: float = 0.96,
                       target_bitrate_kbps: int | None = None,
                       encode_threads: int | None = None) -> bool:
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
        cmd = _resolve_hook("_build_filter_cmd", _build_filter_cmd, _ORIG_BUILD_FILTER_CMD)(ffmpeg, video_path, tmp_out, filter_file, base,
                                rel_ranges, fps, quality, use_gpu, gpu_encoder,
                                preset, profile, graph_audio=True,
                                map_audio=bool(has_audio) and src_audio,
                                silent_audio=not src_audio,
                                **build_kw)

        ok, err = _resolve_hook("_run_ffmpeg_progress", _run_ffmpeg_progress, _ORIG_RUN_FFMPEG_PROGRESS, "exporter.common")(
            cmd, total_frames, progress_cb=progress_cb, cancel_event=cancel_event,
            ratio_base=ratio_base, ratio_span=ratio_span, timeout=14400.0)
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
        encode_threads: int | None = None) -> bool:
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
    anchor = _anchor_for(ranges[0][0], fps, keyframes)
    out_dir = os.path.dirname(os.path.abspath(output_path)) or "."
    ext = os.path.splitext(output_path)[1] or ".mp4"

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
            if not _resolve_hook("_run_filter_export", _run_filter_export, _ORIG_RUN_FILTER_EXPORT)(ffmpeg, video_path, cand, base, rel, fps,
                                      quality, use_gpu, gpu_encoder, has_audio,
                                      progress_cb, preset, cancel_event, profile,
                                      ratio_base, ratio_span,
                                      **run_kw):
                return False
            if base == 0:
                _check_export_cancelled(cancel_event)
                os.replace(cand, output_path)
                return True
            ok_dur, why = _resolve_hook("_duration_ok", _duration_ok, _ORIG_DURATION_OK, "exporter.probe")(cand, total_frames, fps, ffmpeg_path=ffmpeg)
            if ok_dur:
                _check_export_cancelled(cancel_event)
                os.replace(cand, output_path)
                return True
            app_core.warn(f"定位导出{why}，改用从头解码重试", "exporter")
            if os.path.isfile(cand):
                with contextlib.suppress(OSError):
                    os.remove(cand)
    return False


def _mux_audio_for_ranges(video_path: str, video_only_path: str,
                          output_path: str, ranges: list[tuple[int, int]],
                          fps: float, ffmpeg_path: str | None = None,
                          cancel_event=None, status_cb=None,
                          keyframes=None) -> None:
    """把原片对应区间的音频剪出来，与 video_only_path 合成 output_path。

    区间多时必须分组：音频滤镜里每个 atrim 分支都会过一遍所有音频帧，
    几千个区间塞进一张图会慢到几十分钟（而且没有任何输出）。
    """
    if not _resolve_hook("_has_audio_stream", _has_audio_stream, _ORIG_HAS_AUDIO_STREAM, "exporter.probe")(video_path, ffmpeg_path=ffmpeg_path):
        _check_export_cancelled(cancel_event)
        os.replace(video_only_path, output_path)
        return

    ffmpeg = gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
    n_groups = max(1, -(-len(ranges) // _MAX_RANGES_PER_CHUNK))
    per = -(-len(ranges) // n_groups)

    out_dir = os.path.dirname(os.path.abspath(output_path)) or "."
    ext = os.path.splitext(output_path)[1] or ".mp4"
    with tempfile.TemporaryDirectory(prefix="aae_amux_", dir=out_dir, ignore_cleanup_errors=True) as tmpdir:
        parts: list[str] = []
        for gi in range(n_groups):
            group = ranges[gi * per:(gi + 1) * per]
            if not group:
                continue
            if cancel_event is not None and cancel_event.is_set():
                raise ExportCancelled("已取消导出")
            base = _anchor_for(group[0][0], fps, keyframes) if keyframes else 0
            rel = [(s - base, e - base) for s, e in group]
            script = os.path.join(tmpdir, f"a{gi:03d}.txt")
            lines, labels = [], []
            for i, (s, e) in enumerate(rel):
                lines.append(f"[0:a]atrim=start={s / fps:.9f}:end={e / fps:.9f},"
                             f"asetpts=PTS-STARTPTS[a{i}]")
                labels.append(f"[a{i}]")
            lines.append("".join(labels) + f"concat=n={len(rel)}:v=0:a=1[outa]")
            with open(script, "w", encoding="utf-8") as fh:
                fh.write(";\n".join(lines))

            part = os.path.join(tmpdir, f"a{gi:03d}.m4a")
            cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostats",
                   "-nostdin"]
            if base > 0:
                cmd += ["-ss", f"{base / fps:.6f}"]
            cmd += ["-i", video_path, "-/filter_complex", script,
                    "-map", "[outa]", "-c:a", "aac", "-b:a", "192k", part]
            ok, err = _resolve_hook("_run_ffmpeg_progress", _run_ffmpeg_progress, _ORIG_RUN_FFMPEG_PROGRESS, "exporter.common")(cmd, 0, cancel_event=cancel_event,
                                           timeout=7200.0)
            if not ok:
                raise RuntimeError(f"音频切片失败: {err[:300]}")
            parts.append(part)
            if status_cb:
                status_cb(f"混流音频 {gi + 1}/{n_groups}…")

        if len(parts) == 1:
            audio_all = parts[0]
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
            audio_all = os.path.join(tmpdir, "audio.m4a")
            ok, err = _resolve_hook("_run_ffmpeg_progress", _run_ffmpeg_progress, _ORIG_RUN_FFMPEG_PROGRESS, "exporter.common")(
                [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostats",
                 "-nostdin", "-f", "concat", "-safe", "0", "-i", list_file,
                 "-c", "copy", audio_all],
                0, cancel_event=cancel_event, timeout=3600.0)
            if not ok:
                raise RuntimeError(f"音频拼接失败: {err[:300]}")

        # 不能用 -shortest：音频按 AAC 包粒度会比视频略短，会把尾部视频帧裁掉
        muxed = os.path.join(tmpdir, f"muxed{ext}")
        ok, err = _resolve_hook("_run_ffmpeg_progress", _run_ffmpeg_progress, _ORIG_RUN_FFMPEG_PROGRESS, "exporter.common")(
            [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostats", "-nostdin",
             "-i", video_only_path, "-i", audio_all,
             "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "copy",
             muxed],
            0, cancel_event=cancel_event, timeout=3600.0)
        if not ok:
            raise RuntimeError(f"音频混流失败: {err[:300]}")
        _check_export_cancelled(cancel_event)
        os.replace(muxed, output_path)


def _open_ffmpeg_pipe_writer(output_path: str, fps: float, w: int, h: int, quality: int,
                             use_gpu: bool, gpu_encoder: str = "",
                             ffmpeg_path: str | None = None,
                             preset: str | None = None,
                             target_bitrate_kbps: int | None = None):
    ffmpeg = gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
    base_cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostats", "-nostdin",
        "-f", "rawvideo", "-pix_fmt", "bgr24",
        "-s", f"{w}x{h}", "-r", f"{fps}", "-i", "-", "-an",
    ]
    cmd = base_cmd + _encode_args(quality, use_gpu, gpu_encoder, ffmpeg, preset,
                                  target_bitrate_kbps=target_bitrate_kbps) + \
        ["-pix_fmt", "yuv420p", output_path]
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
                      target_bitrate_kbps: int | None = None):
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
            cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
            if not ret:
                raise RuntimeError("无法读取视频帧")
            height, width = sample.shape[:2]

            if ffmpeg_bin:
                enc_label, reason = gpu_caps.resolve_video_encoder(
                    use_gpu, gpu_encoder, ffmpeg_path=ffmpeg_bin)
                ffmpeg_proc = _open_ffmpeg_pipe_writer(
                    video_only, fps, width, height, quality,
                    use_gpu=use_gpu, gpu_encoder=gpu_encoder, ffmpeg_path=ffmpeg_bin,
                    preset=preset, target_bitrate_kbps=target_bitrate_kbps)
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

            idx = 0
            while idx < total:
                _check_export_cancelled(cancel_event)
                if to_del[idx]:
                    next_keep = idx + 1
                    while next_keep < total and to_del[next_keep]:
                        next_keep += 1
                    gap = next_keep - idx
                    if gap > 30 and not avoid_seek:
                        cap.set(cv2.CAP_PROP_POS_FRAMES, next_keep)
                    else:
                        for _ in range(gap):
                            if not cap.grab():
                                break
                    idx = next_keep
                    continue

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
        src_audio = bool(ffmpeg_bin and _resolve_hook("_has_audio_stream", _has_audio_stream, _ORIG_HAS_AUDIO_STREAM, "exporter.probe")(video_path, ffmpeg_path=ffmpeg_bin))
        mux_audio = bool(include_audio and src_audio)
        if mux_audio:
            _resolve_hook("_mux_audio_for_ranges", _mux_audio_for_ranges, _ORIG_MUX_AUDIO_FOR_RANGES)(video_path, video_only, candidate, ranges, fps,
                                  ffmpeg_path=ffmpeg_bin, cancel_event=cancel_event)
            _check_export_cancelled(cancel_event)
            os.replace(candidate, output_path)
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

    src_audio = _resolve_hook("_has_audio_stream", _has_audio_stream, _ORIG_HAS_AUDIO_STREAM, "exporter.probe")(video_path, ffmpeg_path=ffmpeg)
    has_audio = include_audio and src_audio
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

        def run_chunk(ci: int) -> bool:
            chunk = chunks[ci]
            base = _anchor_for(chunk[0][0], fps, keyframes)
            rel = [(s - base, e - base) for s, e in chunk]
            filter_file = os.path.join(tmpdir, f"f{ci:03d}.txt")
            cmd = _resolve_hook("_build_filter_cmd", _build_filter_cmd, _ORIG_BUILD_FILTER_CMD)(ffmpeg, video_path, parts[ci], filter_file, base,
                                    rel, fps, quality, use_gpu, gpu_encoder, preset,
                                    profile, graph_audio=True, map_audio=has_audio,
                                    silent_audio=not src_audio,
                                    target_bitrate_kbps=target_bitrate_kbps)

            chunk_total = sum(e - s for s, e in rel)

            def _prog(frac, done, _ci=ci):
                with lock:
                    progress[_ci] = frac
                    if progress_cb:
                        progress_cb(0.02 + 0.88 * (sum(progress) / len(progress)), done)

            ok, err = _resolve_hook("_run_ffmpeg_progress", _run_ffmpeg_progress, _ORIG_RUN_FFMPEG_PROGRESS, "exporter.common")(
                cmd, chunk_total, progress_cb=_prog, cancel_event=cancel_event,
                ratio_base=0.0, ratio_span=1.0, timeout=14400.0)
            with lock:
                finished[0] += 1
                done_n = finished[0]
            if not ok:
                app_core.warn(f"块 {ci + 1}/{n_chunks} 编码失败：{err[:200]}", "exporter")
            elif status_cb:
                used = time.perf_counter() - chunk_t0
                status_cb(f"分块编码 {done_n}/{n_chunks}（并发 {concurrency}，"
                          f"已用 {int(used // 60)}:{int(used % 60):02d}）")
            return ok

        with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as ex:
            results = list(ex.map(run_chunk, range(n_chunks)))
        if cancel_event is not None and cancel_event.is_set():
            raise ExportCancelled("已取消导出")
        if not all(results):
            return False

        video_only = os.path.join(tmpdir, "merged.mp4")
        if not _concat_parts(parts, video_only, ffmpeg, tmpdir):
            app_core.warn("分块 concat 失败，回退单遍滤镜", "exporter")
            return False
        ok_dur, why = _resolve_hook("_duration_ok", _duration_ok, _ORIG_DURATION_OK, "exporter.probe")(video_only, expected, fps, tolerance_frames=1.5, ffmpeg_path=ffmpeg)
        if not ok_dur:
            got = _resolve_hook("_video_frame_count", _video_frame_count, _ORIG_VIDEO_FRAME_COUNT, "exporter.probe")(video_only, ffmpeg_path=ffmpeg)
            if got > 0 and abs(got - expected) <= _count_tolerance(len(ranges)):
                app_core.info(f"时长校验存疑但帧数正确（{got} vs {expected}），继续", "exporter")
            else:
                app_core.warn(f"分块导出{why}，回退单遍滤镜", "exporter")
                return False

        # 每块已经带了音频，合好的文件就是成品；这里绝不能再用整段音频滤镜
        # 重新剪音频：那会让每个音频帧都过一遍全部区间分支（几千个 atrim）。
        if status_cb:
            status_cb("写入文件…")
        _check_export_cancelled(cancel_event)
        os.replace(video_only, output_path)
    _fill_report(report, mode="chunks", encoder=enc, workers=concurrency,
                 ffmpeg_used=True,
                 audio_preserved=has_audio, source_has_audio=src_audio,
                 fallback_reason=reason,
                 bitrate_mode=mode_norm, target_bitrate_kbps=target_bitrate_kbps)
    if progress_cb:
        progress_cb(1.0, expected)
    return True

_ORIG_BUILD_FILTER_CMD = _build_filter_cmd
_ORIG_DURATION_OK = _duration_ok
_ORIG_HAS_AUDIO_STREAM = _has_audio_stream
_ORIG_MUX_AUDIO_FOR_RANGES = _mux_audio_for_ranges
_ORIG_RESOLVE_TARGET_BITRATE_KBPS = _resolve_target_bitrate_kbps
_ORIG_RUN_FFMPEG_PROGRESS = _run_ffmpeg_progress
_ORIG_RUN_FILTER_EXPORT = _run_filter_export
_ORIG_VIDEO_FRAME_COUNT = _video_frame_count
_ORIG_KEYFRAME_FRAMES = keyframe_frames
