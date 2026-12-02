"""对外导出入口：export_video 与 export_ranges（统一编排精确导出与回退阶梯）。"""

from __future__ import annotations

import threading

import cv2
import numpy as np

import app_core
import gpu_caps
from media_utils import sanitize_cv_total_frames

from .common import (
    ExportCancelled,
    _MAX_RANGES_PER_CHUNK,
    _fill_report,
    _kept_frame_ranges,
    _normalize_bitrate_mode,
    _resolve_hook,
    _resolve_target_bitrate_kbps,
    check_source_output,
)
from .probe import _has_audio_stream, keyframe_frames
from .exact_clock import _HEAD_PTS_ANOMALY_LIMIT
from .legacy_export import (
    _export_chunks_parallel,
    _export_per_frame,
    _export_ranges_with_ffmpeg_filters,
    _try_copy_export,
)
from .exact_export import _export_exact_ranges

def export_video(video_path: str, output_path: str, to_del,
                 fps: float, quality: int, progress_cb=None,
                 use_gpu: bool = False, gpu_encoder: str = "",
                 ffmpeg_path: str | None = None,
                 export_preset: str | None = None,
                 export_workers: int | None = None,
                 keyframe_copy: bool = True,
                 cancel_event: threading.Event | None = None,
                 profile=None, status_cb=None, export_audio: bool = True,
                 exact_source_frames: bool = False,
                 source_clock=None,
                 report: dict | None = None,
                 bitrate_mode: str = "quality",
                 bitrate_mbps: float | None = None,
                 total_frames: int | None = None,
                 on_clock_ready=None):
    """整段剪辑导出。返回 (written, total)。export_audio=False 则不处理音频。"""
    _resolve_hook("check_source_output", check_source_output, _ORIG_CHECK_SOURCE_OUTPUT, "exporter.common")(video_path, output_path)
    mode_norm = _normalize_bitrate_mode(bitrate_mode)
    target_kbps = (
        _resolve_hook("_resolve_target_bitrate_kbps", _resolve_target_bitrate_kbps, _ORIG_RESOLVE_TARGET_BITRATE_KBPS, "exporter.common")(video_path, mode_norm, bitrate_mbps, ffmpeg_path)
        if mode_norm == "custom" else None
    )
    if isinstance(to_del, set):
        cap = cv2.VideoCapture(video_path)
        try:
            total = sanitize_cv_total_frames(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        finally:
            cap.release()
        mask = np.zeros(total, dtype=bool)
        for idx in to_del:
            if 0 <= idx < total:
                mask[idx] = True
        to_del = mask

    total = len(to_del)
    ranges = _kept_frame_ranges(to_del)
    if not ranges:
        raise RuntimeError("没有可导出的帧")
    written_fast = sum(end - start for start, end in ranges)

    if exact_source_frames:
        eff_total = (
            min(total, max(ranges[-1][1] + 1, _HEAD_PTS_ANOMALY_LIMIT + 1))
            if total_frames is None
            else total_frames
        )
        if export_workers is not None:
            eff_workers = min(4, max(1, int(export_workers)))
        elif use_gpu:
            prof = profile
            if prof is None:
                try:
                    prof = gpu_caps.detect(ffmpeg_path)
                except Exception as exc:
                    app_core.warn(f"探测硬件并发建议失败，使用默认并发 1: {exc}", "exporter")
                    prof = None
            eff_workers = min(4, max(1, int(getattr(prof, "export_workers", 1) or 1)))
        else:
            eff_workers = 1
        _resolve_hook("_export_exact_ranges", _export_exact_ranges, _ORIG_EXPORT_EXACT_RANGES, "exporter.exact_export")(video_path, output_path, ranges, quality, use_gpu, gpu_encoder,
                             export_audio, progress_cb, ffmpeg_path, export_preset, cancel_event,
                             status_cb, source_clock=source_clock, report=report,
                             bitrate_mode=mode_norm, bitrate_mbps=bitrate_mbps,
                             target_bitrate_kbps=target_kbps, total_frames=eff_total,
                             on_clock_ready=on_clock_ready, export_workers=eff_workers)
        return written_fast, total

    if profile is None:
        try:
            profile = gpu_caps.detect(ffmpeg_path)
        except Exception:
            profile = None
    workers = int(export_workers or (profile.export_workers if profile else 1) or 1)

    try:
        ffmpeg_bin = gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
    except FileNotFoundError:
        ffmpeg_bin = None
    if ffmpeg_bin is None and mode_norm in ("source", "custom"):
        raise RuntimeError(
            "未找到可用 FFmpeg，无法按「原片比特率」或「自定义比特率」导出；请先配置 FFmpeg 或改用「质量优先」"
        )

    if ffmpeg_bin:
        src_audio = _resolve_hook("_has_audio_stream", _has_audio_stream, _ORIG_HAS_AUDIO_STREAM, "exporter.probe")(video_path, ffmpeg_path=ffmpeg_bin)
        keys = None
        if keyframe_copy:
            try:
                keys = _resolve_hook("keyframe_frames", keyframe_frames, _ORIG_KEYFRAME_FRAMES, "exporter.probe")(video_path, fps, ffmpeg_path=ffmpeg_bin,
                                       status_cb=status_cb)
            except Exception as exc:
                app_core.warn(f"关键帧索引不可用，跳过无损直通: {exc}", "exporter")

        if keys and mode_norm != "custom":
            copy_w = max(2, workers)
            try:
                if _resolve_hook("_try_copy_export", _try_copy_export, _ORIG_TRY_COPY_EXPORT, "exporter.legacy_export")(video_path, output_path, ranges, fps, profile,
                                    ffmpeg_bin, progress_cb, cancel_event,
                                    workers=copy_w, keyframes=keys,
                                    status_cb=status_cb, include_audio=export_audio):
                    _fill_report(report, mode="copy", encoder="copy", workers=copy_w,
                                 ffmpeg_used=True,
                                 audio_preserved=bool(export_audio and src_audio),
                                 source_has_audio=src_audio, fallback_reason=None,
                                 bitrate_mode=mode_norm, target_bitrate_kbps=None)
                    return written_fast, total
            except ExportCancelled:
                raise
            except Exception as exc:
                app_core.warn(f"无损直通异常，回退重编码: {exc}", "exporter")

        if target_kbps is None:
            target_kbps = _resolve_hook("_resolve_target_bitrate_kbps", _resolve_target_bitrate_kbps, _ORIG_RESOLVE_TARGET_BITRATE_KBPS, "exporter.common")(
                video_path, mode_norm, bitrate_mbps, ffmpeg_path)

        if workers > 1 and len(ranges) > _MAX_RANGES_PER_CHUNK:
            try:
                if _resolve_hook("_export_chunks_parallel", _export_chunks_parallel, _ORIG_EXPORT_CHUNKS_PARALLEL, "exporter.legacy_export")(video_path, output_path, ranges, fps,
                                           quality, use_gpu, gpu_encoder, ffmpeg_bin,
                                           workers, export_preset, progress_cb,
                                           cancel_event, profile, keyframes=keys,
                                           status_cb=status_cb,
                                           include_audio=export_audio, report=report,
                                           bitrate_mode=mode_norm,
                                           bitrate_mbps=bitrate_mbps,
                                           target_bitrate_kbps=target_kbps):
                    return written_fast, total
            except ExportCancelled:
                raise
            except Exception as exc:
                app_core.warn(f"分块并行导出异常，回退单遍滤镜: {exc}", "exporter")

        if _resolve_hook("_export_ranges_with_ffmpeg_filters", _export_ranges_with_ffmpeg_filters, _ORIG_EXPORT_RANGES_WITH_FFMPEG_FILTERS, "exporter.legacy_export")(
                video_path, output_path, ranges, fps, quality, use_gpu,
                gpu_encoder, export_audio, progress_cb, ffmpeg_path=ffmpeg_bin,
                preset=export_preset, cancel_event=cancel_event, profile=profile,
                keyframes=keys, status_cb=status_cb,
                bitrate_mode=mode_norm, bitrate_mbps=bitrate_mbps,
                target_bitrate_kbps=target_kbps):
            enc, reason = gpu_caps.resolve_video_encoder(use_gpu, gpu_encoder, ffmpeg_path=ffmpeg_bin)
            _fill_report(report, mode="filter", encoder=enc, workers=1,
                         ffmpeg_used=True,
                         audio_preserved=bool(export_audio and src_audio),
                         source_has_audio=src_audio, fallback_reason=reason,
                         bitrate_mode=mode_norm, target_bitrate_kbps=target_kbps)
            return written_fast, total

    if target_kbps is None:
        target_kbps = _resolve_hook("_resolve_target_bitrate_kbps", _resolve_target_bitrate_kbps, _ORIG_RESOLVE_TARGET_BITRATE_KBPS, "exporter.common")(
            video_path, mode_norm, bitrate_mbps, ffmpeg_path)

    written, tot = _resolve_hook("_export_per_frame", _export_per_frame, _ORIG_EXPORT_PER_FRAME, "exporter.legacy_export")(
        video_path, output_path, to_del, fps, quality, progress_cb,
        use_gpu=use_gpu, gpu_encoder=gpu_encoder, ffmpeg_path=ffmpeg_path,
        preset=export_preset, include_audio=export_audio,
        cancel_event=cancel_event, report=report,
        bitrate_mode=mode_norm, bitrate_mbps=bitrate_mbps,
        target_bitrate_kbps=target_kbps)
    return written, tot


def export_ranges(video_path: str, output_path: str, ranges: list,
                  fps: float, quality: int, progress_cb=None,
                  use_gpu: bool = False, gpu_encoder: str = "",
                  ffmpeg_path: str | None = None,
                  export_preset: str | None = None,
                  keyframe_copy: bool = True,
                  cancel_event: threading.Event | None = None,
                  profile=None, status_cb=None, export_audio: bool = True,
                  exact_source_frames: bool = False,
                  source_clock=None,
                  report: dict | None = None,
                  bitrate_mode: str = "quality",
                  bitrate_mbps: float | None = None,
                  total_frames: int | None = None,
                  on_clock_ready=None,
                  export_workers: int | None = None,
                  encode_threads: int | None = None,
                  keyframe_pts=None):
    """导出一组区间为一个文件（ranges 为左闭右闭的 (start, end)）。

    分段导出走这里：起点对齐关键帧时用无损 copy；否则滤镜编码会先 seek 到
    该段之前的关键帧，只解码这一段，而不是从视频第 0 帧解到段尾。
    """
    _resolve_hook("check_source_output", check_source_output, _ORIG_CHECK_SOURCE_OUTPUT, "exporter.common")(video_path, output_path)
    mode_norm = _normalize_bitrate_mode(bitrate_mode)
    target_kbps = (
        _resolve_hook("_resolve_target_bitrate_kbps", _resolve_target_bitrate_kbps, _ORIG_RESOLVE_TARGET_BITRATE_KBPS, "exporter.common")(video_path, mode_norm, bitrate_mbps, ffmpeg_path)
        if mode_norm == "custom" else None
    )
    if not ranges:
        return 0, 0

    exclusive = [(int(s), int(e) + 1) for s, e in ranges]
    total_frames_to_export = sum(e - s for s, e in exclusive)
    if exact_source_frames:
        eff_total = (
            max(exclusive[-1][1] + 1, _HEAD_PTS_ANOMALY_LIMIT + 1)
            if total_frames is None
            else total_frames
        )
        eff_workers = min(4, max(1, int(export_workers))) if export_workers is not None else 1
        exact_kw = {"export_workers": eff_workers}
        if encode_threads is not None:
            exact_kw["encode_threads"] = encode_threads
        if keyframe_pts is not None:
            exact_kw["keyframe_pts"] = keyframe_pts
        _resolve_hook("_export_exact_ranges", _export_exact_ranges, _ORIG_EXPORT_EXACT_RANGES, "exporter.exact_export")(video_path, output_path, exclusive, quality, use_gpu, gpu_encoder,
                             export_audio, progress_cb, ffmpeg_path, export_preset, cancel_event,
                             status_cb, source_clock=source_clock, report=report,
                             bitrate_mode=mode_norm, bitrate_mbps=bitrate_mbps,
                             target_bitrate_kbps=target_kbps, total_frames=eff_total,
                             on_clock_ready=on_clock_ready, **exact_kw)
        return total_frames_to_export, total_frames_to_export
    try:
        ffmpeg_bin = gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
    except FileNotFoundError:
        ffmpeg_bin = None
    if ffmpeg_bin is None and mode_norm in ("source", "custom"):
        raise RuntimeError(
            "未找到可用 FFmpeg，无法按「原片比特率」或「自定义比特率」导出；请先配置 FFmpeg 或改用「质量优先」"
        )

    if profile is None:
        try:
            profile = gpu_caps.detect(ffmpeg_path)
        except Exception:
            profile = None

    src_audio = _resolve_hook("_has_audio_stream", _has_audio_stream, _ORIG_HAS_AUDIO_STREAM, "exporter.probe")(video_path, ffmpeg_path=ffmpeg_bin) if ffmpeg_bin else False
    keys = None
    if ffmpeg_bin and keyframe_copy:
        try:
            keys = _resolve_hook("keyframe_frames", keyframe_frames, _ORIG_KEYFRAME_FRAMES, "exporter.probe")(video_path, fps, ffmpeg_path=ffmpeg_bin,
                                   status_cb=status_cb)
        except Exception as exc:
            app_core.warn(f"关键帧索引不可用: {exc}", "exporter")

    if ffmpeg_bin and keys and mode_norm != "custom":
        try:
            if _resolve_hook("_try_copy_export", _try_copy_export, _ORIG_TRY_COPY_EXPORT, "exporter.legacy_export")(video_path, output_path, exclusive, fps, profile,
                                ffmpeg_bin, progress_cb, cancel_event, workers=2,
                                keyframes=keys, status_cb=status_cb,
                                include_audio=export_audio):
                _fill_report(report, mode="copy", encoder="copy", workers=2,
                             ffmpeg_used=True,
                             audio_preserved=bool(export_audio and src_audio),
                             source_has_audio=src_audio, fallback_reason=None,
                             bitrate_mode=mode_norm, target_bitrate_kbps=None)
                return total_frames_to_export, total_frames_to_export
        except ExportCancelled:
            raise
        except Exception as exc:
            app_core.warn(f"分段无损直通异常，回退滤镜编码: {exc}", "exporter")

    if target_kbps is None:
        target_kbps = _resolve_hook("_resolve_target_bitrate_kbps", _resolve_target_bitrate_kbps, _ORIG_RESOLVE_TARGET_BITRATE_KBPS, "exporter.common")(
            video_path, mode_norm, bitrate_mbps, ffmpeg_path)

    flt_extra = {"encode_threads": encode_threads} if encode_threads is not None else {}
    if ffmpeg_bin and _resolve_hook("_export_ranges_with_ffmpeg_filters", _export_ranges_with_ffmpeg_filters, _ORIG_EXPORT_RANGES_WITH_FFMPEG_FILTERS, "exporter.legacy_export")(
            video_path, output_path, exclusive, fps, quality,
            use_gpu, gpu_encoder, export_audio, progress_cb, ffmpeg_path=ffmpeg_bin,
            preset=export_preset, cancel_event=cancel_event, profile=profile,
            ratio_base=0.02, ratio_span=0.96, keyframes=keys, status_cb=status_cb,
            bitrate_mode=mode_norm, bitrate_mbps=bitrate_mbps,
            target_bitrate_kbps=target_kbps, **flt_extra):
        enc, reason = gpu_caps.resolve_video_encoder(use_gpu, gpu_encoder, ffmpeg_path=ffmpeg_bin)
        _fill_report(report, mode="filter", encoder=enc, workers=1,
                     ffmpeg_used=True,
                     audio_preserved=bool(export_audio and src_audio),
                     source_has_audio=src_audio, fallback_reason=reason,
                     bitrate_mode=mode_norm, target_bitrate_kbps=target_kbps)
        return total_frames_to_export, total_frames_to_export

    cap = cv2.VideoCapture(video_path)
    try:
        total = sanitize_cv_total_frames(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    finally:
        cap.release()
    mask = np.zeros(max(total, exclusive[-1][1]), dtype=bool)
    mask[:] = True
    for s, e in exclusive:
        mask[s:min(e, len(mask))] = False
    written, _ = _resolve_hook("_export_per_frame", _export_per_frame, _ORIG_EXPORT_PER_FRAME, "exporter.legacy_export")(
        video_path, output_path, mask, fps, quality, progress_cb,
        use_gpu=use_gpu, gpu_encoder=gpu_encoder, ffmpeg_path=ffmpeg_path,
        preset=export_preset, include_audio=export_audio,
        cancel_event=cancel_event, report=report,
        bitrate_mode=mode_norm, bitrate_mbps=bitrate_mbps,
        target_bitrate_kbps=target_kbps)
    return written, total_frames_to_export

_ORIG_EXPORT_CHUNKS_PARALLEL = _export_chunks_parallel
_ORIG_EXPORT_EXACT_RANGES = _export_exact_ranges
_ORIG_EXPORT_PER_FRAME = _export_per_frame
_ORIG_EXPORT_RANGES_WITH_FFMPEG_FILTERS = _export_ranges_with_ffmpeg_filters
_ORIG_HAS_AUDIO_STREAM = _has_audio_stream
_ORIG_RESOLVE_TARGET_BITRATE_KBPS = _resolve_target_bitrate_kbps
_ORIG_TRY_COPY_EXPORT = _try_copy_export
_ORIG_CHECK_SOURCE_OUTPUT = check_source_output
_ORIG_KEYFRAME_FRAMES = keyframe_frames
