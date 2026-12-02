"""精确源帧时钟视频滤镜、GOP 并行/单遍精确导出与成片核验。"""

from __future__ import annotations

import concurrent.futures
import contextlib
import os
import re
import struct
import subprocess
import tempfile
import threading
from fractions import Fraction

import app_core
import gpu_caps
from media_utils import CombinedCancelEvent

from .common import (
    ExportCancelled,
    _NO_WINDOW,
    _apply_cpu_threads,
    _check_export_cancelled,
    _encode_args,
    _fill_report,
    _normalize_bitrate_mode,
    _resolve_hook,
    _resolve_target_bitrate_kbps,
    _run_ffmpeg_progress,
    check_source_output,
)
from .exact_clock import (
    _complete_exact_clock_tail,
    _exact_source_clock,
    _read_video_clock,
    _validate_exact_ranges,
)
from .exact_audio import _mux_exact_audio
from .exact_keyframes import _exact_keyframe_pts, _find_leading_anchor, _plan_exact_chunks

_START_TIME_RE = re.compile(r'\bDuration:\s*[^,\r\n]+,\s*start:\s*(-?\d+(?:\.\d+)?)')


def _clock_expression(variable, cases):
    if len(cases) == 1:
        return cases[0][1]
    middle = len(cases) // 2
    left = _clock_expression(variable, cases[:middle])
    right = _clock_expression(variable, cases[middle:])
    return f'if(lt({variable},{cases[middle][0]}),{left},{right})'


def _exact_video_filter(ranges, clock):
    """Select decoded frames and retime packets without losing encoder frame rate metadata."""
    head_overrides = clock.head_pts_overrides or {}
    max_head = max(head_overrides) if head_overrides else -1
    out_head_overrides = []
    output_pts = []
    offsets = []
    cursor = 0
    for start, end in ranges:
        origin = clock.pts[start]
        out_base = len(output_pts)
        offsets.append((out_base, str(origin - cursor)))
        if start <= max_head:
            for src_idx in range(start, min(end, max_head + 1)):
                if src_idx in head_overrides:
                    out_head_overrides.append((out_base + src_idx - start, head_overrides[src_idx]))
        output_pts.extend(cursor + pts - origin for pts in clock.pts[start:end])
        cursor += clock.pts[end] - origin
    if len(ranges) == 1:
        select = f'trim=start_frame={ranges[0][0]}:end_frame={ranges[0][1]}'
    else:
        keep = _clock_expression('n', [(start, f'between(n,{start},{end - 1})') for start, end in ranges])
        select = f"trim=end_frame={ranges[-1][1]},select='{keep}'"
    graph = f'{select},settb=1/{clock.timescale}'
    if out_head_overrides:
        inner = 'PTS'
        for out_idx, pts_val in reversed(out_head_overrides):
            inner = f'if(eq(N,{out_idx}),{pts_val},{inner})'
        max_out = out_head_overrides[-1][0]
        graph += f",setpts='if(gt(N,{max_out}),PTS,{inner})'"
    last_index = len(output_pts) - 1
    last_duration = cursor - output_pts[-1]
    offset = _clock_expression('N', offsets)
    setts = (f"setts=pts='PTS-({offset})':dts='DTS-({offset})':"
             f"duration='if(eq(N,{last_index}),{last_duration},DURATION)'")
    return graph, setts, output_pts, cursor


def _exact_pts_chunk_filter(chunk_ranges: list[tuple[int, int]], clock):
    """Build PTS-based trim+select+setts filter/bsf strings for an internal chunk (ci >= 1)."""
    output_pts = []
    offsets = []
    cursor = 0
    for start, end in chunk_ranges:
        origin = clock.pts[start]
        out_base = len(output_pts)
        offsets.append((out_base, str(origin - cursor)))
        output_pts.extend(cursor + pts - origin for pts in clock.pts[start:end])
        cursor += clock.pts[end] - origin
    cases = [(clock.pts[start], f'between(pts,{clock.pts[start]},{clock.pts[end - 1]})')
             for start, end in chunk_ranges]
    keep_expr = _clock_expression('pts', cases)
    last_kept_pts = clock.pts[chunk_ranges[-1][1] - 1]
    graph = f'settb=1/{clock.timescale},trim=end_pts={last_kept_pts + 1}'
    graph += f",select='gte(n,32)*({keep_expr})'"
    last_index = len(output_pts) - 1
    last_duration = cursor - output_pts[-1]
    offset = _clock_expression('N', offsets)
    setts = (f"setts=pts='PTS-({offset})':dts='DTS-({offset})':"
             f"duration='if(eq(N,{last_index}),{last_duration},DURATION)'")
    return graph, setts, output_pts, cursor


def _mp4_video_ends(path):
    """Read the video track duration from the movie and media headers."""
    with open(path, 'rb') as stream:
        def boxes(bounds):
            offset, end = bounds
            while offset + 8 <= end:
                stream.seek(offset)
                size, tag = struct.unpack('>I4s', stream.read(8))
                if size == 1:
                    size, = struct.unpack('>Q', stream.read(8))
                elif size == 0:
                    size = end - offset
                if offset + size > end or offset + size < stream.tell():
                    raise ValueError('MP4 box size')
                yield tag, (stream.tell(), offset + size)
                offset += size

        def header(bounds):
            start, end = bounds
            stream.seek(start)
            data = stream.read(min(40, end - start))
            if data[0] not in (0, 1):
                raise ValueError('MP4 header version')
            return data

        def times(data):
            if data[0] == 0:
                return struct.unpack_from('>II', data, 12)
            return struct.unpack_from('>IQ', data, 20)

        try:
            movie = dict(boxes((0, os.fstat(stream.fileno()).st_size)))[b'moov']
            children = list(boxes(movie))
            movie_scale, _ = times(header(dict(children)[b'mvhd']))
            for tag, bounds in children:
                if tag != b'trak':
                    continue
                track = dict(boxes(bounds))
                media = dict(boxes(track[b'mdia']))
                if header(media[b'hdlr'])[8:12] != b'vide':
                    continue
                media_scale, media_duration = times(header(media[b'mdhd']))
                track_header = header(track[b'tkhd'])
                fmt, pos = ('>I', 20) if track_header[0] == 0 else ('>Q', 28)
                track_duration, = struct.unpack_from(fmt, track_header, pos)
                return Fraction(track_duration, movie_scale), Fraction(media_duration, media_scale)
        except (KeyError, ValueError, IndexError, ZeroDivisionError, struct.error) as exc:
            raise RuntimeError('无法读取成片 MP4 视频轨的结束时间') from exc
    raise RuntimeError('成片 MP4 中没有视频轨')


def _verify_clock_pass(ffmpeg, path, timescale, expected_pts, end, cancel_event, *, decode: bool) -> None:
    clock = _resolve_hook("_read_video_clock", _read_video_clock, _ORIG_READ_VIDEO_CLOCK, "exporter.exact_clock")(ffmpeg, path, cancel_event, decode=decode)
    if len(clock.pts) != len(expected_pts):
        raise RuntimeError(f'成片实数 {len(clock.pts)} 帧，删除清单应保留 {len(expected_pts)} 帧')
    if clock.timescale == timescale:
        for index, (actual, expected) in enumerate(zip(clock.pts, expected_pts)):
            if actual != expected:
                raise RuntimeError(f'成片第 {index + 1} 帧显示时间不符 '
                                   f'（{actual}/{clock.timescale}s vs {expected}/{timescale}s）')
    else:
        for index, (actual, expected) in enumerate(zip(clock.pts, expected_pts)):
            if actual * timescale != expected * clock.timescale:
                raise RuntimeError(f'成片第 {index + 1} 帧显示时间不符 '
                                   f'（{actual}/{clock.timescale}s vs {expected}/{timescale}s）')
    actual_end = clock.pts[-1] + clock.durations[-1]
    if actual_end * timescale != end * clock.timescale:
        raise RuntimeError(f'成片视频结束时间不符（{actual_end}/{clock.timescale}s vs {end}/{timescale}s）')
    if not decode and clock.pts != clock.dts:
        raise RuntimeError('成片的视频封包顺序与显示顺序不一致')


def _verify_exact_video(ffmpeg, path, timescale, expected_pts, end, cancel_event):
    for decode in (True, False):
        _resolve_hook("_verify_clock_pass", _verify_clock_pass, _ORIG_VERIFY_CLOCK_PASS)(ffmpeg, path, timescale, expected_pts, end, cancel_event, decode=decode)
    expected_end = Fraction(end, timescale)
    if any(actual != expected_end for actual in _resolve_hook("_mp4_video_ends", _mp4_video_ends, _ORIG_MP4_VIDEO_ENDS)(path)):
        raise RuntimeError(f'成片 MP4 视频轨结束时间与期望的 {expected_end}s 不符')


def _probe_stream_start_sec(ffmpeg: str, video_path: str, clock) -> float:
    if clock.pts[0] == 0:
        return 0.0
    try:
        res = subprocess.run(
            [ffmpeg, '-hide_banner', '-nostdin', '-i', video_path],
            capture_output=True, text=True, encoding='utf-8', errors='replace',
            timeout=15, creationflags=_NO_WINDOW, check=False,
        )
        m = _START_TIME_RE.search(res.stderr or '')
        if m:
            return float(m.group(1))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        app_core.warn(f'读取源流 start_time 失败，回退首帧偏移：{exc}', 'exporter')
    return float(Fraction(clock.pts[0], clock.timescale))


def _export_exact_parallel(
    ffmpeg: str,
    video_path: str,
    video_only: str,
    ranges: list[tuple[int, int]],
    clock,
    expected_pts: list[int],
    end: int,
    encode_args: list[str],
    base_cmd: list[str],
    mp4_args: list[str],
    tmpdir: str,
    workers: int,
    progress_cb,
    cancel_event,
    status_cb,
    *,
    keyframe_pts=None,
) -> tuple[bool, int]:
    """Attempt GOP-skipping parallel exact encode + lossless concat + packet verification."""
    # Before keyframe I/O, rule out both ways the planner can split: a large
    # deleted gap, or parallel subdivision of the first decode span from frame 0.
    has_gap = any(b[0] - a[1] >= 900 for a, b in zip(ranges, ranges[1:]))
    if not has_gap and (workers <= 1 or ranges[-1][1] < 1800):
        return False, 1
    frame_count = len(expected_pts)
    scale = str(clock.timescale)
    if keyframe_pts is None:
        kf_pts = _resolve_hook("_exact_keyframe_pts", _exact_keyframe_pts, _ORIG_EXACT_KEYFRAME_PTS, "exporter.exact_keyframes")(
            ffmpeg, video_path, clock.timescale, cancel_event, prefix_pts=clock.pts[:ranges[-1][1]],
            skip_head=max(clock.head_pts_overrides or (), default=-1) + 1,
        )
    else:
        kf_pts = list(keyframe_pts) if keyframe_pts else None
    chunks = _resolve_hook("_plan_exact_chunks", _plan_exact_chunks, _ORIG_PLAN_EXACT_CHUNKS, "exporter.exact_keyframes")(ranges, clock, kf_pts, workers)
    if not chunks or len(chunks) < 2:
        return False, 1

    concurrency = max(1, min(workers, len(chunks)))
    start_sec = _resolve_hook("_probe_stream_start_sec", _probe_stream_start_sec, _ORIG_PROBE_STREAM_START_SEC)(ffmpeg, video_path, clock)
    n_chunks = len(chunks)
    parts = [os.path.join(tmpdir, f'chunk_{ci:03d}.mp4') for ci in range(n_chunks)]
    chunk_done = [0] * n_chunks
    finished = [0]
    lock = threading.Lock()
    abort_ev = threading.Event()
    comb_cancel = CombinedCancelEvent(cancel_event, abort_ev)

    app_core.info(f'精确导出分块并行：{n_chunks} 块 / 并发 {concurrency} / 编码器 {encode_args[1]}', 'exporter')
    if concurrency > 1:
        chunk_threads = max(1, (os.cpu_count() or 4) // concurrency)
        if '-threads' in encode_args:
            t_idx = encode_args.index('-threads')
            if t_idx + 1 < len(encode_args):
                tok = str(encode_args[t_idx + 1])
                if tok.isascii() and tok.isdigit() and int(tok) >= 1:
                    chunk_threads = min(int(tok), chunk_threads)
        chunk_encode_args = _apply_cpu_threads(encode_args, chunk_threads)
    else:
        chunk_encode_args = list(encode_args)
    if status_cb:
        status_cb(f'分块编码 0/{n_chunks}（{encode_args[1]} ×{concurrency}）…')

    def _run_chunk(ci: int) -> tuple[bool, str]:
        try:
            _check_export_cancelled(comb_cancel)
            grp, anchor_pts, _ = chunks[ci]
            if anchor_pts is None:
                c_graph, c_setts, c_pts, _ = _exact_video_filter(grp, clock)
            else:
                c_graph, c_setts, c_pts, _ = _exact_pts_chunk_filter(grp, clock)
            c_total = len(c_pts)
            script = os.path.join(tmpdir, f'chunk_{ci:03d}.ffgraph')
            with open(script, 'w', encoding='utf-8', newline='\n') as fh:
                fh.write(f'[0:v:0]{c_graph}[outv]')
            timing = os.path.join(tmpdir, f'chunk_{ci:03d}.bsf')
            with open(timing, 'w', encoding='utf-8', newline='\n') as fh:
                fh.write(c_setts)
            cmd = [*base_cmd, '-err_detect', 'explode']
            if concurrency > 1:
                cmd += ['-threads', str(max(2, (os.cpu_count() or 4) // concurrency))]
            if anchor_pts is not None:
                ss_sec = max(0.0, float(Fraction(anchor_pts, clock.timescale)) - start_sec)
                cmd += ['-ss', f'{ss_sec:.6f}']
            cmd += ['-i', video_path, '-filter_complex_script', script, '-map', '[outv]', '-an',
                    *chunk_encode_args, '-bf:v', '0', '-fps_mode:v', 'passthrough',
                    '-enc_time_base:v', f'1/{scale}', '-/bsf:v', timing,
                    *mp4_args, '-progress', 'pipe:1', parts[ci]]

            def _prog(_frac, done, _ci=ci, _tot=c_total):
                with lock:
                    chunk_done[_ci] = max(chunk_done[_ci], min(_tot, max(0, int(done))))
                    total_done = sum(chunk_done)
                    if progress_cb and frame_count > 0:
                        progress_cb(0.9 * min(1.0, total_done / frame_count), total_done)

            ok, err = _resolve_hook("_run_ffmpeg_progress", _run_ffmpeg_progress, _ORIG_RUN_FFMPEG_PROGRESS, "exporter.common")(
                cmd, c_total, progress_cb=_prog, cancel_event=comb_cancel,
                ratio_base=0.0, ratio_span=1.0, timeout=14400.0,
            )
            if not ok or err:
                abort_ev.set()
                return False, (err[:240] if err else '块编码失败')
            with lock:
                if chunk_done[ci] < c_total:
                    chunk_done[ci] = c_total
                    total_done = sum(chunk_done)
                    if progress_cb and frame_count > 0:
                        progress_cb(0.9 * min(1.0, total_done / frame_count), total_done)
                finished[0] += 1
                done_n = finished[0]
                if status_cb:
                    status_cb(f'分块编码 {done_n}/{n_chunks}（{encode_args[1]} ×{concurrency}）…')
            return True, ''
        except BaseException:
            abort_ev.set()
            raise

    def _cleanup_parts() -> None:
        for p in parts:
            if os.path.isfile(p):
                with contextlib.suppress(OSError):
                    os.remove(p)

    try:
        real_errors: list[str] = []
        abort_errors: list[str] = []
        dispatch_order = sorted(
            range(n_chunks),
            key=lambda idx: chunks[idx][0][-1][1] - chunks[idx][2],
            reverse=True,
        )
        with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as ex:
            futures = [ex.submit(_run_chunk, ci) for ci in dispatch_order]
            for fut in futures:
                try:
                    ok, err = fut.result()
                    if not ok:
                        real_errors.append(err)
                except ExportCancelled:
                    if cancel_event is not None and cancel_event.is_set():
                        raise
                    abort_errors.append('兄弟块失败已中止')
        _check_export_cancelled(cancel_event)
        chunk_errors = real_errors or abort_errors
        if chunk_errors or any(not os.path.isfile(p) or os.path.getsize(p) <= 0 for p in parts):
            raise RuntimeError(chunk_errors[0] if chunk_errors else '分块输出文件缺失')

        if status_cb:
            status_cb('合并视频分块…')
        list_file = os.path.join(tmpdir, 'concat.txt')
        tmpdir_norm = os.path.normcase(os.path.abspath(tmpdir))
        with open(list_file, 'w', encoding='utf-8', newline='\n') as fh:
            for p in parts:
                entry = (
                    os.path.basename(p)
                    if os.path.normcase(os.path.dirname(os.path.abspath(p))) == tmpdir_norm
                    else p.replace('\\', '/')
                )
                fh.write("file '" + entry.replace("'", "'\\''") + "'\n")
        concat_cmd = [
            ffmpeg, '-y', '-nostdin', '-v', 'error', '-xerror',
            '-f', 'concat', '-safe', '0', '-i', list_file,
            '-c:v', 'copy', *mp4_args, '-progress', 'pipe:1', video_only,
        ]
        ok_cat, err_cat = _resolve_hook("_run_ffmpeg_progress", _run_ffmpeg_progress, _ORIG_RUN_FFMPEG_PROGRESS, "exporter.common")(
            concat_cmd, 0, cancel_event=cancel_event, timeout=3600.0,
        )
        if not ok_cat or err_cat:
            raise RuntimeError(f'无损拼接失败：{err_cat[:240] if err_cat else "ffmpeg 错误"}')

        _resolve_hook("_verify_clock_pass", _verify_clock_pass, _ORIG_VERIFY_CLOCK_PASS)(ffmpeg, video_only, clock.timescale, expected_pts, end, cancel_event, decode=False)
        expected_end = Fraction(end, clock.timescale)
        if any(actual != expected_end for actual in _resolve_hook("_mp4_video_ends", _mp4_video_ends, _ORIG_MP4_VIDEO_ENDS)(video_only)):
            raise RuntimeError(f'拼接后 MP4 视频轨结束时间与期望的 {expected_end}s 不符')
        _cleanup_parts()
        return True, concurrency
    except ExportCancelled:
        _cleanup_parts()
        raise
    except Exception as exc:
        app_core.warn(f'并行精确导出失败，自动回退单遍顺序编码：{exc}', 'exporter')
        _cleanup_parts()
        if os.path.isfile(video_only):
            with contextlib.suppress(OSError):
                os.remove(video_only)
        return False, 1


def _export_exact_seek_single(
    ffmpeg: str,
    video_path: str,
    video_only: str,
    ranges: list[tuple[int, int]],
    clock,
    expected_pts: list[int],
    end: int,
    encode_args: list[str],
    base_cmd: list[str],
    mp4_args: list[str],
    tmpdir: str,
    encode_threads: int | None,
    progress_cb,
    cancel_event,
    status_cb,
    *,
    keyframe_pts=None,
) -> bool:
    """Attempt single-pass GOP-seeking exact encode (Fail-Closed with frame-0 fallback)."""
    s0 = ranges[0][0]
    if s0 < 96 or s0 >= len(clock.pts):
        return False
    if keyframe_pts is None:
        if s0 < 300:
            return False
        kf_pts = _resolve_hook("_exact_keyframe_pts", _exact_keyframe_pts, _ORIG_EXACT_KEYFRAME_PTS, "exporter.exact_keyframes")(
            ffmpeg, video_path, clock.timescale, cancel_event,
            prefix_pts=clock.pts[:s0 + 1],
            skip_head=max(clock.head_pts_overrides or (), default=-1) + 1,
        )
    else:
        kf_pts = list(keyframe_pts) if keyframe_pts else None
    lead = _resolve_hook("_find_leading_anchor", _find_leading_anchor, _ORIG_FIND_LEADING_ANCHOR, "exporter.exact_keyframes")(
        s0, clock, kf_pts,
    )
    if lead is None:
        return False
    anchor_pts, anchor_frame = lead
    c_graph, c_setts, c_pts, c_end = _exact_pts_chunk_filter(ranges, clock)
    if c_pts != expected_pts or c_end != end:
        return False

    try:
        _check_export_cancelled(cancel_event)
        start_sec = _resolve_hook("_probe_stream_start_sec", _probe_stream_start_sec, _ORIG_PROBE_STREAM_START_SEC)(
            ffmpeg, video_path, clock,
        )
        ss_sec = max(0.0, float(Fraction(anchor_pts, clock.timescale)) - start_sec)
        scale = str(clock.timescale)
        frame_count = len(expected_pts)
        script = os.path.join(tmpdir, 'seek_video.ffgraph')
        with open(script, 'w', encoding='utf-8', newline='\n') as stream:
            stream.write(f'[0:v:0]{c_graph}[outv]')
        timing = os.path.join(tmpdir, 'seek_timing.bsf')
        with open(timing, 'w', encoding='utf-8', newline='\n') as stream:
            stream.write(c_setts)
        in_threads = (
            ['-threads', str(max(2, int(encode_threads)))]
            if (
                encode_threads is not None
                and int(encode_threads) >= 1
                and encode_args[1] in ('libx264', 'libx265')
            )
            else []
        )
        cmd = [
            *base_cmd, '-err_detect', 'explode', *in_threads,
            '-ss', f'{ss_sec:.6f}', '-i', video_path,
            '-filter_complex_script', script, '-map', '[outv]', '-an', *encode_args,
            '-bf:v', '0', '-fps_mode:v', 'passthrough', '-enc_time_base:v', f'1/{scale}',
            '-/bsf:v', timing, *mp4_args, '-progress', 'pipe:1', video_only,
        ]
        app_core.info(
            f'单段关键帧跳转精确导出：锚点帧 {anchor_frame} -> 目标帧 {s0} / 编码器 {encode_args[1]}',
            'exporter',
        )
        _check_export_cancelled(cancel_event)
        if status_cb:
            status_cb(f'按源帧编码中（{encode_args[1]}）…')
        ok, error = _resolve_hook("_run_ffmpeg_progress", _run_ffmpeg_progress, _ORIG_RUN_FFMPEG_PROGRESS, "exporter.common")(
            cmd, frame_count, progress_cb, cancel_event, ratio_span=0.9, timeout=14400.0,
        )
        if not ok or error:
            raise RuntimeError(error[:240] if error else '跳转编码失败')
        _resolve_hook("_verify_clock_pass", _verify_clock_pass, _ORIG_VERIFY_CLOCK_PASS)(
            ffmpeg, video_only, clock.timescale, expected_pts, end, cancel_event, decode=False,
        )
        expected_end = Fraction(end, clock.timescale)
        if any(actual != expected_end for actual in _resolve_hook("_mp4_video_ends", _mp4_video_ends, _ORIG_MP4_VIDEO_ENDS)(video_only)):
            raise RuntimeError(f'跳转后 MP4 视频轨结束时间与期望的 {expected_end}s 不符')
        return True
    except ExportCancelled:
        if os.path.isfile(video_only):
            with contextlib.suppress(OSError):
                os.remove(video_only)
        raise
    except Exception as exc:
        app_core.warn(f'单段关键帧跳转精确导出失败，自动回退从头顺序编码：{exc}', 'exporter')
        if os.path.isfile(video_only):
            with contextlib.suppress(OSError):
                os.remove(video_only)
        return False


def _export_exact_ranges(video_path, output_path, ranges, quality, use_gpu, gpu_encoder,
                         export_audio, progress_cb, ffmpeg_path, preset, cancel_event, status_cb,
                         *, source_clock=None, report: dict | None = None,
                         bitrate_mode: str = "quality",
                         bitrate_mbps: float | None = None,
                         target_bitrate_kbps: int | None = None,
                         total_frames: int | None = None,
                         on_clock_ready=None,
                         export_workers: int | None = None,
                         encode_threads: int | None = None,
                         keyframe_pts=None):
    if os.path.splitext(output_path)[1].casefold() != '.mp4':
        raise ValueError('精确源帧导出需要 MP4，请将输出文件扩展名设为 .mp4')
    _resolve_hook("check_source_output", check_source_output, _ORIG_CHECK_SOURCE_OUTPUT, "exporter.common")(video_path, output_path)
    mode_norm = _normalize_bitrate_mode(bitrate_mode)
    prior_end = _validate_exact_ranges(ranges)
    ffmpeg = gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
    if target_bitrate_kbps is None:
        target_bitrate_kbps = _resolve_hook("_resolve_target_bitrate_kbps", _resolve_target_bitrate_kbps, _ORIG_RESOLVE_TARGET_BITRATE_KBPS, "exporter.common")(
            video_path, mode_norm, bitrate_mbps, ffmpeg)
    if source_clock is not None:
        is_truncated = bool(getattr(source_clock, 'truncated', False))
        is_tail_completed = bool(getattr(source_clock, 'tail_completed', False))
        if (
            len(source_clock.pts) < prior_end
            or ((is_truncated or is_tail_completed) and len(source_clock.pts) <= prior_end)
        ):
            raise ValueError('待导出的区间超过了源视频的实际帧数')
        if export_audio and not source_clock.audio_probed:
            raise ValueError('共享视频时钟未探测音轨，无法用于含音频精确导出')
        if not is_truncated and not is_tail_completed and len(source_clock.pts) == prior_end:
            clock = _resolve_hook("_complete_exact_clock_tail", _complete_exact_clock_tail, _ORIG_COMPLETE_EXACT_CLOCK_TAIL, "exporter.exact_clock")(
                ffmpeg, video_path, source_clock, export_audio, cancel_event,
            )
            if callable(on_clock_ready):
                on_clock_ready(clock)
        else:
            clock = source_clock
    else:
        if status_cb:
            status_cb('读取原片显示时间…')
        clock = _resolve_hook("_exact_source_clock", _exact_source_clock, _ORIG_EXACT_SOURCE_CLOCK, "exporter.exact_clock")(
            ffmpeg, video_path, ranges, export_audio, cancel_event,
            status_cb=status_cb, total_frames=total_frames,
        )
        if callable(on_clock_ready):
            on_clock_ready(clock)
    graph, setts, expected_pts, end = _exact_video_filter(ranges, clock)
    frame_count = len(expected_pts)
    scale = str(clock.timescale)
    mp4_args = ['-video_track_timescale', scale, '-movie_timescale', scale,
                '-avoid_negative_ts', 'disabled', '-f', 'mp4']
    base_cmd = [ffmpeg, '-y', '-nostdin', '-v', 'error', '-xerror', '-copyts']
    eff_workers = min(4, max(1, int(export_workers))) if export_workers is not None else 1
    used_workers = 1
    with tempfile.TemporaryDirectory(
        dir=os.path.dirname(os.path.abspath(output_path)),
        ignore_cleanup_errors=True,
    ) as tmpdir:
        video_only = os.path.join(tmpdir, 'video.mp4')
        encode_args = _encode_args(quality, use_gpu, gpu_encoder, ffmpeg, preset,
                                   target_bitrate_kbps=target_bitrate_kbps)
        if encode_threads is not None:
            encode_args = _apply_cpu_threads(encode_args, encode_threads)
        if encode_args[1] == 'h264_nvenc' and sorted(clock.dimensions) in ([2160, 3840], [2160, 4096]):
            encode_args += ['-level:v', '5.2']
        eff_kf = tuple(sorted(set(keyframe_pts))) if keyframe_pts is not None else None
        has_gap = any(b[0] - a[1] >= 900 for a, b in zip(ranges, ranges[1:]))
        will_probe_parallel = (
            ranges[-1][1] >= 1200
            and len(clock.pts) >= 300
            and (has_gap or (eff_workers > 1 and ranges[-1][1] >= 1800))
        )
        if eff_kf is None and will_probe_parallel:
            probed_kf = _resolve_hook("_exact_keyframe_pts", _exact_keyframe_pts, _ORIG_EXACT_KEYFRAME_PTS, "exporter.exact_keyframes")(
                ffmpeg, video_path, clock.timescale, cancel_event,
                prefix_pts=clock.pts[:ranges[-1][1]],
                skip_head=max(clock.head_pts_overrides or (), default=-1) + 1,
            )
            eff_kf = tuple(probed_kf) if probed_kf else ()
        parallel_ok = False
        if ranges[-1][1] >= 1200 and len(clock.pts) >= 300:
            par_kw = {'keyframe_pts': eff_kf} if eff_kf is not None else {}
            parallel_ok, used_workers = _resolve_hook("_export_exact_parallel", _export_exact_parallel, _ORIG_EXPORT_EXACT_PARALLEL)(
                ffmpeg, video_path, video_only, ranges, clock, expected_pts, end,
                encode_args, base_cmd, mp4_args, tmpdir, eff_workers,
                progress_cb, cancel_event, status_cb, **par_kw,
            )
        seek_ok = False
        if not parallel_ok and ranges[0][0] >= 96:
            seek_kw = {'keyframe_pts': eff_kf} if eff_kf is not None else {}
            seek_ok = _resolve_hook("_export_exact_seek_single", _export_exact_seek_single, _ORIG_EXPORT_EXACT_SEEK_SINGLE)(
                ffmpeg, video_path, video_only, ranges, clock, expected_pts, end,
                encode_args, base_cmd, mp4_args, tmpdir, encode_threads,
                progress_cb, cancel_event, status_cb, **seek_kw,
            )
        if not parallel_ok and not seek_ok:
            used_workers = 1
            script = os.path.join(tmpdir, 'video.ffgraph')
            with open(script, 'w', encoding='utf-8', newline='\n') as stream:
                stream.write(f'[0:v:0]{graph}[outv]')
            timing = os.path.join(tmpdir, 'timing.bsf')
            with open(timing, 'w', encoding='utf-8', newline='\n') as stream:
                stream.write(setts)
            in_threads = (
                ['-threads', str(max(2, int(encode_threads)))]
                if (
                    encode_threads is not None
                    and int(encode_threads) >= 1
                    and encode_args[1] in ('libx264', 'libx265')
                )
                else []
            )
            cmd = [*base_cmd, '-err_detect', 'explode', *in_threads, '-i', video_path,
                   '-filter_complex_script', script, '-map', '[outv]', '-an', *encode_args,
                   '-bf:v', '0', '-fps_mode:v', 'passthrough', '-enc_time_base:v', f'1/{scale}',
                   '-/bsf:v', timing, *mp4_args, '-progress', 'pipe:1', video_only]
            _check_export_cancelled(cancel_event)
            if status_cb:
                status_cb(f'按源帧编码中（{encode_args[1]}）…')
            ok, error = _resolve_hook("_run_ffmpeg_progress", _run_ffmpeg_progress, _ORIG_RUN_FFMPEG_PROGRESS, "exporter.common")(cmd, frame_count, progress_cb, cancel_event,
                                             ratio_span=0.9, timeout=14400.0)
            if not ok or error:
                raise RuntimeError(f'按原片绝对帧号导出失败：{error}')

        temp_output = video_only
        if export_audio and clock.audio_rate:
            if status_cb:
                status_cb('剪接音频…')
            temp_output = os.path.join(tmpdir, 'with-audio.mp4')
            _resolve_hook("_mux_exact_audio", _mux_exact_audio, _ORIG_MUX_EXACT_AUDIO, "exporter.exact_audio")(ffmpeg, video_path, video_only, temp_output, ranges, clock,
                             mp4_args, frame_count, progress_cb, cancel_event)

        if status_cb:
            status_cb('复核成片帧数与显示时间…')
        _resolve_hook("_verify_exact_video", _verify_exact_video, _ORIG_VERIFY_EXACT_VIDEO)(ffmpeg, temp_output, clock.timescale, expected_pts, end, cancel_event)
        _check_export_cancelled(cancel_event)
        os.replace(temp_output, output_path)
    _, enc_reason = gpu_caps.resolve_video_encoder(use_gpu, gpu_encoder, ffmpeg_path=ffmpeg)
    _fill_report(report, mode="exact", encoder=encode_args[1], workers=used_workers,
                 ffmpeg_used=True,
                 audio_preserved=bool(export_audio and clock.audio_rate),
                 source_has_audio=bool(clock.audio_rate),
                 fallback_reason=enc_reason,
                 bitrate_mode=mode_norm, target_bitrate_kbps=target_bitrate_kbps)
    if progress_cb:
        progress_cb(1.0, frame_count)

_ORIG_COMPLETE_EXACT_CLOCK_TAIL = _complete_exact_clock_tail
_ORIG_EXACT_KEYFRAME_PTS = _exact_keyframe_pts
_ORIG_EXACT_SOURCE_CLOCK = _exact_source_clock
_ORIG_EXPORT_EXACT_PARALLEL = _export_exact_parallel
_ORIG_EXPORT_EXACT_SEEK_SINGLE = _export_exact_seek_single
_ORIG_FIND_LEADING_ANCHOR = _find_leading_anchor
_ORIG_MP4_VIDEO_ENDS = _mp4_video_ends
_ORIG_MUX_EXACT_AUDIO = _mux_exact_audio
_ORIG_PLAN_EXACT_CHUNKS = _plan_exact_chunks
_ORIG_PROBE_STREAM_START_SEC = _probe_stream_start_sec
_ORIG_READ_VIDEO_CLOCK = _read_video_clock
_ORIG_RESOLVE_TARGET_BITRATE_KBPS = _resolve_target_bitrate_kbps
_ORIG_RUN_FFMPEG_PROGRESS = _run_ffmpeg_progress
_ORIG_VERIFY_CLOCK_PASS = _verify_clock_pass
_ORIG_VERIFY_EXACT_VIDEO = _verify_exact_video
_ORIG_CHECK_SOURCE_OUTPUT = check_source_output
