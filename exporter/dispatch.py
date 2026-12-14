"""对外导出入口：export_video 与 export_ranges（统一编排精确导出与回退阶梯）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import wraps
import os
import threading

import numpy as np

import app_core
import gpu_caps
from media_utils import VideoFileKey, video_file_key
from source_guard import protect_source

from .common import (
    ExportCancelled,
    ProbeUnavailableError,
    SourceCorruptError,
    _MAX_RANGES_PER_CHUNK,
    _check_export_cancelled,
    _fill_report,
    _kept_frame_ranges,
    _normalize_bitrate_mode,
    _resolve_hook,
    _resolve_target_bitrate_kbps,
    _video_input_args,
    check_source_output,
)
from .probe import _cfr_anchor_safe, _has_audio_stream, keyframe_frames
from . import probe
from .exact_clock import (
    _HEAD_PTS_ANOMALY_LIMIT, _VideoClock, _normalize_head_pts, _read_video_clock_showinfo, _scan_clock_stderr_line,
)
from .legacy_export import (
    _VFR_PASSTHROUGH_ENCODERS,
    _export_chunks_parallel,
    _export_per_frame,
    _export_ranges_with_ffmpeg_filters,
    _try_copy_export,
)
from .exact_export import _export_exact_ranges


def _verification_tools(ffmpeg_path):
    try:
        ff = gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
    except FileNotFoundError:
        ff = None
    return ff, _resolve_hook("_ffprobe_path", probe._ffprobe_path, probe._ORIG_FFPROBE_PATH)(ff)


def _probe_exact_total_frames(video_path: str, ffmpeg_path: str | None = None, *,
                             cancel_event=None, heartbeat_cb=None, raise_on_corrupt: bool = False,
                             verify_audio: bool = False, _tools=None, _on_decoded=None, _on_resize=None) -> int:
    """解码到 EOF，保留原始显示时间戳以应用项目的片头容忍范围。"""
    _check_export_cancelled(cancel_event)
    if not os.path.isfile(video_path):
        return -1
    ff, ffprobe = _tools or _verification_tools(ffmpeg_path)
    try:
        allow_cv = probe._check_container_extent(video_path, cancel_event)
        if not ff and not ffprobe:
            # OpenCV 在 TS 切换分辨率后可能重复旧画面，连报告的宽高也不变。
            if not allow_cv:
                raise ProbeUnavailableError("无法核实 TS 或未识别容器的画面，请配置 FFmpeg 后再导出")
            return probe._cv_count_frames(video_path, cancel_event=cancel_event, heartbeat_cb=heartbeat_cb)
        stamps = None
        clock = None
        if ffprobe:
            def decode_stream(stream, *options):
                video_args = _video_input_args(video_path) if stream == 'v:0' else []
                result = probe._run_probe_cmd(
                    [ffprobe, "-v", "level+warning", "-err_detect", "explode", *video_args, "-select_streams", stream,
                     *options, "-of", "default=nw=1", video_path],
                    timeout=900, cancel_event=cancel_event, heartbeat_cb=heartbeat_cb,
                )
                # TS 丢包可能仅产生 warning，解码器仍返回 0。与 FFmpeg 时钟探针共用分级。
                if result is None:
                    raise ProbeUnavailableError("源媒体核验工具启动失败或超时")
                errors = ['', '']
                for line in result[2].splitlines():
                    _scan_clock_stderr_line(line.encode('utf-8'), errors)
                if result[0] or errors[1]:
                    detail = (errors[1] or errors[0] or "探测未完成")[:300]
                    raise SourceCorruptError(f"源媒体完整性核验失败（{stream}）：{detail}")
                return result[1]

            frames = decode_stream("v:0", "-show_entries", "frame=best_effort_timestamp,width,height")
            if verify_audio:
                decode_stream("a:0", "-count_frames", "-show_entries", "stream=nb_read_frames")
            lines = frames.splitlines()
            stamps = [line.partition("=")[2] for line in lines if line.startswith("best_effort_timestamp=")]
            if _on_resize is not None:
                # ffprobe 的字段顺序不固定，宽和高各自按显示帧计数。
                for field in ("width=", "height="):
                    values = (line for line in lines if line.startswith(field))
                    first = next(values, None)
                    for i, value in enumerate(values, 1):
                        if value != first:
                            _on_resize(i)
                            break
        if stamps is not None and "N/A" not in stamps:
            pts = list(map(int, stamps))
        else:
            # AVI 的重排尾帧可能没有包时间戳。仅在探测无解码错误时交叉核对显示时钟。
            if not ff:
                raise ProbeUnavailableError("视频缺少显示时间戳，需要 FFmpeg 解码核对")
            clock = _read_video_clock_showinfo(
                ff, video_path, cancel_event,
                status_cb=(lambda _msg: heartbeat_cb()) if heartbeat_cb else None,
            )
            pts = clock.pts
            if _on_resize is not None and clock.first_resize is not None:
                _on_resize(clock.first_resize)
            if stamps is not None and len(pts) != len(stamps):
                raise SourceCorruptError("视频解码帧数与探测结果不符")
            if verify_audio and not ffprobe:
                probe._verify_audio_decode(ff, video_path, cancel_event=cancel_event, heartbeat_cb=heartbeat_cb)
        if not pts:
            raise SourceCorruptError("原录像没有可解码的视频帧")
        _normalize_head_pts(pts)
        # 无 ffprobe 时保留本次完整解码的原始显示刻度。末帧时长仍需单独核对。
        if _on_decoded is not None and not ffprobe and clock is not None:
            _on_decoded(clock)
        return len(pts)
    except (ValueError, RuntimeError) as exc:
        if raise_on_corrupt:
            if isinstance(exc, (ProbeUnavailableError, SourceCorruptError)):
                raise
            raise SourceCorruptError(f"源视频完整性核验失败：{exc}") from exc
        return -1


@dataclass(frozen=True)
class _DecodedClock:
    ffmpeg: str
    timescale: int
    pts: tuple[int, ...]
    durations: tuple[int, ...]
    dimensions: tuple[int, ...]


@dataclass(frozen=True)
class _VerifiedSource:
    key: VideoFileKey | None
    frames: int
    with_audio: bool
    decoded: _DecodedClock | None = field(default=None, repr=False, compare=False)
    first_resize: int | None = None
    count_only: bool = False

    def check_ranges(self, ranges) -> None:
        # 变尺寸会重置滤镜序号，OpenCV 也可能继续返回旧画面。只放行变化前的前缀。
        if self.first_resize is not None and any(end > self.first_resize for _, end in ranges):
            raise RuntimeError(f"源视频在第 {self.first_resize} 帧改变分辨率，无法保证选区画面正确，请先统一分辨率")

    def clock_prefix(self, video_path, ffmpeg, limit, export_audio) -> _VideoClock | None:
        """只借用同一核验任务的原始显示时间，不让下游修正或补尾改写共享数据。"""
        raw = self.decoded
        if (raw is None or self.key is None or raw.ffmpeg != ffmpeg
                or (export_audio and not self.with_audio)):
            return None
        if video_file_key(video_path) != self.key:
            raise SourceCorruptError("核验后原录像已变更，请重新加载后导出")
        pts = list(raw.pts[:limit])
        return _VideoClock(raw.timescale, pts, pts.copy(), list(raw.durations[:limit]),
                           None, raw.dimensions, truncated=self.frames >= limit)


def verify_export_source(video_path, ffmpeg_path=None, *, cancel_event=None, heartbeat_cb=None,
                         export_audio=True, verified_source: _VerifiedSource | None = None,
                         _keep_clock=True) -> _VerifiedSource:
    """在启动分段写入前核验一次；仅同一任务、同一文件可复用结果。"""
    _check_export_cancelled(cancel_event)
    key = video_file_key(video_path)
    tools = None
    if verified_source is not None and verified_source.key is not None:
        if key != verified_source.key:
            raise SourceCorruptError("核验后原录像已变更，请重新加载后导出")
        if not export_audio or verified_source.with_audio:
            if not verified_source.count_only:
                return verified_source
            tools = _verification_tools(ffmpeg_path)
            if not any(tools):
                return verified_source
    tools = tools or _verification_tools(ffmpeg_path)
    count_fn = _resolve_hook("_probe_exact_total_frames", _probe_exact_total_frames, _ORIG_PROBE_EXACT_TOTAL_FRAMES)
    verify_audio = export_audio and any(tools)
    decoded: list[_VideoClock] = []
    resizes: list[int] = []
    count = count_fn(video_path, ffmpeg_path=ffmpeg_path, cancel_event=cancel_event, heartbeat_cb=heartbeat_cb,
                     raise_on_corrupt=True, verify_audio=verify_audio, _tools=tools,
                     _on_decoded=decoded.append if _keep_clock and key is not None else None,
                     _on_resize=resizes.append)
    _check_export_cancelled(cancel_event)
    if count <= 0 or video_file_key(video_path) != key:
        raise SourceCorruptError("原录像不可读或在核验期间已变更")
    snapshot = None
    if decoded:
        raw = decoded[0]
        # showinfo 可能给出 0 时长，而 framecrc 能从解码结果补出时长。
        # 例如 AVI 缺包 PTS 时，末帧必须有独立的正时长才能印证末包。
        if (not raw.truncated and not raw.tail_completed and raw.timescale > 0
                and len(raw.pts) == len(raw.durations) == count
                and all(duration > 0 for duration in raw.durations)
                and len(raw.dimensions) == 2 and min(raw.dimensions) > 0):
            snapshot = _DecodedClock(tools[0], raw.timescale, tuple(raw.pts),
                                     tuple(raw.durations), raw.dimensions)
    return _VerifiedSource(key, count, verify_audio, snapshot, min(resizes, default=None), count_only=not any(tools))


_ORIG_PROBE_EXACT_TOTAL_FRAMES = _probe_exact_total_frames


def _protect_direct_export(fn):
    """会话在外层持有读保护；直接调用者从核验至发布同样读取固定源。"""
    @wraps(fn)
    def guarded(video_path, output_path, *args, _verified_source=None, **kwargs):
        check_output = _resolve_hook("check_source_output", check_source_output,
                                     _ORIG_CHECK_SOURCE_OUTPUT, "exporter.common")
        check_output(video_path, output_path)
        if _verified_source is not None:
            return fn(video_path, output_path, *args, _verified_source=_verified_source, **kwargs)
        with protect_source(video_path, local_only=False) as source:
            return fn(source, output_path, *args, **kwargs)
    return guarded


def _try_vfr_exact_mp4(
    video_path: str, output_path: str, ranges: list[tuple[int, int]],
    fps: float, quality: int, use_gpu: bool, gpu_encoder: str,
    ffmpeg_bin: str, export_preset: str | None, export_audio: bool,
    progress_cb, cancel_event, status_cb, report: dict | None,
    mode_norm: str, bitrate_mbps: float | None, target_kbps: int | None,
    *, total_frames: int | None = None, export_workers: int = 1,
    encode_threads: int | None = None, _verified_source=None,
) -> bool:
    """非 CFR 源的 MP4 重编码优先复用精确源帧时钟，保持音画同轴与真实编码报告。"""
    if not (
        os.path.isfile(video_path)
        and os.path.splitext(output_path)[1].casefold() == ".mp4"
    ):
        return False
    if _resolve_hook("_cfr_anchor_safe", _cfr_anchor_safe, _ORIG_CFR_ANCHOR_SAFE, "exporter.probe")(
        video_path, fps, ffmpeg_path=ffmpeg_bin, cancel_event=cancel_event
    ):
        return False
    eff_use_gpu, eff_gpu_encoder = use_gpu, gpu_encoder
    vfr_fb_reason: str | None = None
    req_enc, _ = gpu_caps.resolve_video_encoder(use_gpu, gpu_encoder, ffmpeg_path=ffmpeg_bin)
    if req_enc not in _VFR_PASSTHROUGH_ENCODERS:
        vfr_fb_reason = f"变帧率精确导出：{req_enc} 不在安全白名单，已改用 libx264"
        app_core.info(vfr_fb_reason, "exporter")
        eff_use_gpu = False
        eff_gpu_encoder = ""
    exact_kw: dict = {"export_workers": min(4, max(1, int(export_workers)))}
    if encode_threads is not None:
        exact_kw["encode_threads"] = encode_threads
    try:
        _resolve_hook("_export_exact_ranges", _export_exact_ranges, _ORIG_EXPORT_EXACT_RANGES, "exporter.exact_export")(
            video_path, output_path, ranges, quality, eff_use_gpu, eff_gpu_encoder,
            export_audio, progress_cb, ffmpeg_bin, export_preset, cancel_event,
            status_cb, report=report, bitrate_mode=mode_norm,
            bitrate_mbps=bitrate_mbps, target_bitrate_kbps=target_kbps,
            total_frames=total_frames, _verified_source=_verified_source, **exact_kw,
        )
    except (ExportCancelled, SourceCorruptError):
        raise
    except Exception as exc:
        app_core.warn(f"变帧率 MP4 精确时钟导出失败，回退传统滤镜: {exc}", "exporter")
        return False
    if report is not None and vfr_fb_reason and not report.get("fallback_reason"):
        report["fallback_reason"] = vfr_fb_reason
    return True

@_protect_direct_export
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
                 on_clock_ready=None, *, _verified_source=None):
    """整段剪辑导出。返回 (written, total)。export_audio=False 则不处理音频。"""
    mode_norm = _normalize_bitrate_mode(bitrate_mode)
    target_kbps = (
        _resolve_hook("_resolve_target_bitrate_kbps", _resolve_target_bitrate_kbps, _ORIG_RESOLVE_TARGET_BITRATE_KBPS, "exporter.common")(video_path, mode_norm, bitrate_mbps, ffmpeg_path)
        if mode_norm == "custom" else None
    )
    checked = verify_export_source(video_path, ffmpeg_path, cancel_event=cancel_event,
                                   export_audio=export_audio, verified_source=_verified_source,
                                   _keep_clock=source_clock is None and os.path.splitext(output_path)[1].lower() == ".mp4")
    if isinstance(to_del, set):
        total = checked.frames
        mask = np.zeros(total, dtype=bool)
        for idx in to_del:
            if 0 <= idx < total:
                mask[idx] = True
        to_del = mask

    total = len(to_del)
    ranges = _kept_frame_ranges(to_del)
    if not ranges:
        raise RuntimeError("没有可导出的帧")
    if ranges[-1][1] > checked.frames:
        raise ValueError("保留区间超过了源视频的实际帧数")
    checked.check_ranges(ranges)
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
                             on_clock_ready=on_clock_ready, export_workers=eff_workers, _verified_source=checked)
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
            except (ExportCancelled, SourceCorruptError):
                raise
            except Exception as exc:
                app_core.warn(f"无损直通异常，回退重编码: {exc}", "exporter")

        if target_kbps is None:
            target_kbps = _resolve_hook("_resolve_target_bitrate_kbps", _resolve_target_bitrate_kbps, _ORIG_RESOLVE_TARGET_BITRATE_KBPS, "exporter.common")(
                video_path, mode_norm, bitrate_mbps, ffmpeg_path)

        eff_total_vfr = (
            min(total, max(ranges[-1][1] + 1, _HEAD_PTS_ANOMALY_LIMIT + 1))
            if total_frames is None
            else total_frames
        )
        if _try_vfr_exact_mp4(
            video_path, output_path, ranges, fps, quality, use_gpu, gpu_encoder,
            ffmpeg_bin, export_preset, export_audio, progress_cb, cancel_event,
            status_cb, report, mode_norm, bitrate_mbps, target_kbps,
            total_frames=eff_total_vfr, export_workers=workers if use_gpu else 1, _verified_source=checked,
        ):
            return written_fast, total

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
            except (ExportCancelled, SourceCorruptError):
                raise
            except Exception as exc:
                app_core.warn(f"分块并行导出异常，回退单遍滤镜: {exc}", "exporter")

        flt_fn = _resolve_hook(
            "_export_ranges_with_ffmpeg_filters",
            _export_ranges_with_ffmpeg_filters,
            _ORIG_EXPORT_RANGES_WITH_FFMPEG_FILTERS,
            "exporter.legacy_export",
        )
        flt_enc: dict = {}
        flt_kw = {"encoder_out": flt_enc} if flt_fn is _ORIG_EXPORT_RANGES_WITH_FFMPEG_FILTERS else {}
        if flt_fn(
                video_path, output_path, ranges, fps, quality, use_gpu,
                gpu_encoder, export_audio, progress_cb, ffmpeg_path=ffmpeg_bin,
                preset=export_preset, cancel_event=cancel_event, profile=profile,
                keyframes=keys, status_cb=status_cb,
                bitrate_mode=mode_norm, bitrate_mbps=bitrate_mbps,
                target_bitrate_kbps=target_kbps, **flt_kw):
            if flt_enc.get("encoder"):
                enc, reason = flt_enc["encoder"], flt_enc.get("fallback_reason")
            else:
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
        target_bitrate_kbps=target_kbps, expected_frames=written_fast)
    if written != written_fast:
        raise RuntimeError(f"逐帧导出帧数不符（实际 {written} 帧 vs 期望 {written_fast} 帧）")
    return written, tot


@_protect_direct_export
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
                  keyframe_pts=None, *, _verified_source=None):
    """导出一组区间为一个文件（ranges 为左闭右闭的 (start, end)）。

    分段导出走这里：起点对齐关键帧时用无损 copy；否则滤镜编码会先 seek 到
    该段之前的关键帧，只解码这一段，而不是从视频第 0 帧解到段尾。
    """
    mode_norm = _normalize_bitrate_mode(bitrate_mode)
    target_kbps = (
        _resolve_hook("_resolve_target_bitrate_kbps", _resolve_target_bitrate_kbps, _ORIG_RESOLVE_TARGET_BITRATE_KBPS, "exporter.common")(video_path, mode_norm, bitrate_mbps, ffmpeg_path)
        if mode_norm == "custom" else None
    )
    if not ranges:
        return 0, 0

    checked = verify_export_source(video_path, ffmpeg_path, cancel_event=cancel_event,
                                   export_audio=export_audio, verified_source=_verified_source,
                                   _keep_clock=source_clock is None and os.path.splitext(output_path)[1].lower() == ".mp4")
    exclusive = [(int(s), int(e) + 1) for s, e in ranges]
    if any(s < 0 or e <= s or e > checked.frames for s, e in exclusive):
        raise ValueError("导出区间无效或超过了源视频的实际帧数")
    checked.check_ranges(exclusive)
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
                             on_clock_ready=on_clock_ready, _verified_source=checked, **exact_kw)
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
        except (ExportCancelled, SourceCorruptError):
            raise
        except Exception as exc:
            app_core.warn(f"分段无损直通异常，回退滤镜编码: {exc}", "exporter")

    if target_kbps is None:
        target_kbps = _resolve_hook("_resolve_target_bitrate_kbps", _resolve_target_bitrate_kbps, _ORIG_RESOLVE_TARGET_BITRATE_KBPS, "exporter.common")(
            video_path, mode_norm, bitrate_mbps, ffmpeg_path)

    if ffmpeg_bin:
        eff_total_vfr = (
            max(exclusive[-1][1] + 1, _HEAD_PTS_ANOMALY_LIMIT + 1)
            if total_frames is None
            else total_frames
        )
        eff_w = min(4, max(1, int(export_workers))) if export_workers is not None else 1
        if _try_vfr_exact_mp4(
            video_path, output_path, exclusive, fps, quality, use_gpu, gpu_encoder,
            ffmpeg_bin, export_preset, export_audio, progress_cb, cancel_event,
            status_cb, report, mode_norm, bitrate_mbps, target_kbps,
            total_frames=eff_total_vfr, export_workers=eff_w,
            encode_threads=encode_threads, _verified_source=checked,
        ):
            return total_frames_to_export, total_frames_to_export

    flt_extra = {"encode_threads": encode_threads} if encode_threads is not None else {}
    flt_fn = _resolve_hook(
        "_export_ranges_with_ffmpeg_filters",
        _export_ranges_with_ffmpeg_filters,
        _ORIG_EXPORT_RANGES_WITH_FFMPEG_FILTERS,
        "exporter.legacy_export",
    )
    flt_enc_r: dict = {}
    if flt_fn is _ORIG_EXPORT_RANGES_WITH_FFMPEG_FILTERS:
        flt_extra["encoder_out"] = flt_enc_r
    if ffmpeg_bin and flt_fn(
            video_path, output_path, exclusive, fps, quality,
            use_gpu, gpu_encoder, export_audio, progress_cb, ffmpeg_path=ffmpeg_bin,
            preset=export_preset, cancel_event=cancel_event, profile=profile,
            ratio_base=0.02, ratio_span=0.96, keyframes=keys, status_cb=status_cb,
            bitrate_mode=mode_norm, bitrate_mbps=bitrate_mbps,
            target_bitrate_kbps=target_kbps, **flt_extra):
        if flt_enc_r.get("encoder"):
            enc, reason = flt_enc_r["encoder"], flt_enc_r.get("fallback_reason")
        else:
            enc, reason = gpu_caps.resolve_video_encoder(use_gpu, gpu_encoder, ffmpeg_path=ffmpeg_bin)
        _fill_report(report, mode="filter", encoder=enc, workers=1,
                     ffmpeg_used=True,
                     audio_preserved=bool(export_audio and src_audio),
                     source_has_audio=src_audio, fallback_reason=reason,
                     bitrate_mode=mode_norm, target_bitrate_kbps=target_kbps)
        return total_frames_to_export, total_frames_to_export

    mask = np.ones(checked.frames, dtype=bool)
    for s, e in exclusive:
        if s < 0 or e <= s:
            raise RuntimeError(f"无效导出区间: ({s}, {e})")
        mask[s:min(e, len(mask))] = False
    if int(np.count_nonzero(~mask)) != total_frames_to_export:
        raise RuntimeError(
            f"导出区间存在重叠或越界（去重后 {int(np.count_nonzero(~mask))} 帧 vs 计划 {total_frames_to_export} 帧），拒绝发布不完整成片"
        )
    written, _ = _resolve_hook("_export_per_frame", _export_per_frame, _ORIG_EXPORT_PER_FRAME, "exporter.legacy_export")(
        video_path, output_path, mask, fps, quality, progress_cb,
        use_gpu=use_gpu, gpu_encoder=gpu_encoder, ffmpeg_path=ffmpeg_path,
        preset=export_preset, include_audio=export_audio,
        cancel_event=cancel_event, report=report,
        bitrate_mode=mode_norm, bitrate_mbps=bitrate_mbps,
        target_bitrate_kbps=target_kbps, expected_frames=total_frames_to_export)
    if written != total_frames_to_export:
        raise RuntimeError(f"逐帧导出帧数不符（实际 {written} 帧 vs 期望 {total_frames_to_export} 帧）")
    return written, total_frames_to_export

_ORIG_CFR_ANCHOR_SAFE = _cfr_anchor_safe
_ORIG_EXPORT_CHUNKS_PARALLEL = _export_chunks_parallel
_ORIG_EXPORT_EXACT_RANGES = _export_exact_ranges
_ORIG_EXPORT_PER_FRAME = _export_per_frame
_ORIG_EXPORT_RANGES_WITH_FFMPEG_FILTERS = _export_ranges_with_ffmpeg_filters
_ORIG_HAS_AUDIO_STREAM = _has_audio_stream
_ORIG_RESOLVE_TARGET_BITRATE_KBPS = _resolve_target_bitrate_kbps
_ORIG_TRY_COPY_EXPORT = _try_copy_export
_ORIG_CHECK_SOURCE_OUTPUT = check_source_output
_ORIG_KEYFRAME_FRAMES = keyframe_frames
