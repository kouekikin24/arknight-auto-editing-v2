"""精确源帧时钟（_VideoClock）流式读取、片头 PTS 规范化与缓存辅助。"""

from __future__ import annotations

import contextlib
import os
import re
import struct
import subprocess
import threading
import time
from fractions import Fraction
from typing import Any
from dataclasses import dataclass, fields, is_dataclass, replace

import app_core
import gpu_caps
from media_utils import ffmpeg_log_line, mp4_display_tail_ticks

from .common import (
    ProbeUnavailableError,
    SourceCorruptError,
    _NO_WINDOW,
    _check_export_cancelled,
    _is_source_corrupt_error_text,
    _resolve_hook,
    _video_input_args,
)

_HEAD_PTS_ANOMALY_LIMIT = 32
_NO_TIMESTAMP = -(1 << 63)


_SHOWINFO_TB_RE = re.compile(rb'config in time_base:\s*(\d+/\d+)')


_SHOWINFO_FRAME_RE = re.compile(
    rb'\bn:\s*(\d+)\s+pts:\s*(-?\d+|NOPTS)\b.*?\bduration:\s*(-?\d+|N/A)\b.*?\bs:(\d+)x(\d+)\b'
)


@dataclass
class _VideoClock:
    timescale: int
    pts: list[int]
    dts: list[int]
    durations: list[int]
    audio_rate: int | None
    dimensions: tuple[int, ...]
    audio_time_base: Fraction | None = None
    audio_layout: str | None = None
    head_pts_overrides: dict[int, int] | None = None
    audio_probed: bool = False
    truncated: bool = False
    tail_completed: bool = False
    first_resize: int | None = None


def _probe_audio_stream(ffmpeg, path, cancel_event):
    """Probe audio sample rate, time_base, and channel layout using at most 1 packet."""
    _check_export_cancelled(cancel_event)
    cmd = [ffmpeg, '-hide_banner', '-nostdin', '-v', 'error', '-i', path,
           '-map', '0:a:0?', '-vn', '-c:a', 'copy', '-frames:a', '1',
           '-f', 'framecrc', 'pipe:1']
    res = subprocess.run(cmd, capture_output=True, timeout=30,
                         creationflags=_NO_WINDOW, check=False)
    if res.returncode != 0:
        err = res.stderr.decode('utf-8', errors='replace').strip()
        if 'does not contain any stream' in err:
            return None, None, None
        raise RuntimeError(f'读取音频参数失败（退出码 {res.returncode}）：{err[:300]}')
    audio_rate = None
    audio_time_base = None
    audio_layout = None
    for line in res.stdout.splitlines():
        if line.startswith(b'#tb 0:'):
            audio_time_base = Fraction(line.partition(b':')[2].decode().strip())
        elif line.startswith(b'#sample_rate 0:'):
            audio_rate = int(line.partition(b':')[2])
        elif line.startswith(b'#channel_layout_name 0:'):
            audio_layout = line.partition(b':')[2].decode('utf-8', errors='replace').strip()
    return audio_rate, audio_time_base, audio_layout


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


def _run_clock_probe(cmd, cancel_event, stdout, stderr):
    """Run an FFmpeg timestamp probe subprocess with cancellation and error checking."""
    with subprocess.Popen(cmd, stdout=stdout, stderr=stderr, creationflags=_NO_WINDOW) as proc:
        deadline = time.monotonic() + 14400
        try:
            while proc.poll() is None:
                _check_export_cancelled(cancel_event)
                if time.monotonic() >= deadline:
                    raise RuntimeError('读取视频时间戳超时')
                try:
                    proc.wait(timeout=0.25)
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        stderr.seek(0)
        err_state = ['', '']
        for raw_line in stderr:
            _scan_clock_stderr_line(raw_line, err_state)
        error = err_state[1] or (err_state[0] if proc.returncode else '')
        return proc.returncode, error


def _format_clock_status(read_frames: int, total_frames: int | None) -> str:
    if total_frames is not None and total_frames > 0 and read_frames <= total_frames:
        pct = min(100, max(0, int(read_frames * 100 // total_frames)))
        return f'校对原片精确时间戳… {read_frames}/{total_frames} 帧 ({pct}%)'
    return f'校对原片精确时间戳… 已读 {read_frames} 帧'


_LOG_LEVEL = re.compile(r"^\s*(?:\[[^\]]+\]\s*)?\[(info|verbose|debug|trace|warning|error|fatal|panic)\]\s*")


def _scan_clock_stderr_line(raw_line: bytes, err_state: list[str]) -> None:
    """Record first non-empty stderr text and first fatal/error marker (corrupt markers take precedence)."""
    for part in raw_line.split(b'\r'):
        # FFmpeg 多行元数据的续行只有缩进和冒号，没有日志级别。
        if part.startswith(b' ') and part.lstrip().startswith(b':'):
            continue
        text = ffmpeg_log_line(part).decode('utf-8', errors='replace').strip()
        if not text:
            continue
        level = _LOG_LEVEL.match(text)
        if level and level[1] in ('info', 'verbose', 'debug', 'trace'):
            continue
        if not err_state[0]:
            err_state[0] = text
        if _is_source_corrupt_error_text(text):
            if not _is_source_corrupt_error_text(err_state[1]):
                err_state[1] = text
        elif not err_state[1] and level and level[1] in ('error', 'fatal', 'panic'):
            err_state[1] = text


def _run_streaming_probe(cmd, cancel_event, stdout_target, stdout_reader_fn, stderr_reader_fn):
    """Run an FFmpeg probe subprocess with cancellation and daemon streaming readers."""
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=stdout_target,
        stderr=subprocess.PIPE,
        creationflags=_NO_WINDOW,
    )
    t_out: threading.Thread | None = None
    t_err: threading.Thread | None = None
    readers: list[threading.Thread] = []
    readers_joined = False
    try:
        if stdout_reader_fn is not None and proc.stdout is not None:
            t_out = threading.Thread(
                target=stdout_reader_fn,
                args=(proc.stdout,),
                daemon=True,
                name='clock-stdout',
            )
            t_out.start()
            readers.append(t_out)
        if stderr_reader_fn is not None and proc.stderr is not None:
            t_err = threading.Thread(
                target=stderr_reader_fn,
                args=(proc.stderr,),
                daemon=True,
                name='clock-stderr',
            )
            t_err.start()
            readers.append(t_err)

        deadline = time.monotonic() + 14400
        while proc.poll() is None:
            _check_export_cancelled(cancel_event)
            if time.monotonic() >= deadline:
                raise ProbeUnavailableError('读取视频时间戳超时')
            try:
                proc.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                continue
        for t in readers:
            t.join(timeout=5.0)
        readers_joined = True
        _check_export_cancelled(cancel_event)
        if any(t.is_alive() for t in readers):
            raise ProbeUnavailableError('读取视频时间戳管道线程超时未退出')
        return proc.returncode
    finally:
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=5.0)
        if not readers_joined:
            for t in readers:
                t.join(timeout=5.0)
        stream_pairs: list[tuple[Any, threading.Thread | None]] = [
            (getattr(proc, 'stdin', None), None),
            (getattr(proc, 'stdout', None), t_out),
            (getattr(proc, 'stderr', None), t_err),
        ]
        for stream, reader in stream_pairs:
            if stream is not None and (reader is None or not reader.is_alive()):
                with contextlib.suppress(OSError, ValueError):
                    stream.close()


def _read_video_clock_showinfo(ffmpeg, path, cancel_event, *, frame_limit=None,
                               probe_audio=False, status_cb=None, total_frames=None):
    """Read raw decoded frame PTS via showinfo=checksum=0,setpts=N when wrapped_avframe rejects head PTS."""
    _check_export_cancelled(cancel_event)
    cmd = [ffmpeg, '-hide_banner', '-nostdin', '-nostats', '-v', 'level+info', '-xerror', '-err_detect', 'explode',
           '-copyts', '-reinit_filter:v', '0', *_video_input_args(path), '-i', path, '-map', '0:v:0', '-an']
    if frame_limit is not None:
        cmd += ['-frames:v', str(frame_limit)]
    # showinfo 读取源显示刻度。空输出也沿用滤镜时基，避免 FFmpeg 9 把相邻 DTS 舍入到同一格。
    cmd += ['-vf', 'showinfo=checksum=0,setpts=N', '-fps_mode:v', 'passthrough',
            '-enc_time_base:v', 'filter', '-f', 'null', '-']

    err_state = ['', '']
    time_base = None
    dimensions: tuple[bytes, ...] = ()
    first_resize = None
    pts, dts, durations = [], [], []
    parse_err: Exception | None = None
    last_report: float | None = None
    probe_done = threading.Event()

    def _read_stderr(stream) -> None:
        nonlocal time_base, dimensions, first_resize, parse_err, last_report
        for raw_line in stream:
            _scan_clock_stderr_line(raw_line, err_state)
            if parse_err is not None:
                continue
            for line in raw_line.split(b'\r'):
                if not line.startswith(b'[Parsed_showinfo'):
                    continue
                try:
                    if time_base is None:
                        tb_match = _SHOWINFO_TB_RE.search(line)
                        if tb_match:
                            time_base = Fraction(tb_match.group(1).decode())
                            continue
                    match = _SHOWINFO_FRAME_RE.search(line)
                    if match and time_base:
                        frame_idx = int(match.group(1))
                        if frame_idx != len(pts):
                            raise RuntimeError(
                                f'解析视频帧时间戳序号不连续：期望 {len(pts)}，实际 {frame_idx}')
                        raw_pts, raw_dur = match.group(2), match.group(3)
                        if raw_pts == b'NOPTS':
                            raise ValueError('源视频帧缺少显示时间戳')
                        pts_val = int(raw_pts) * time_base.numerator
                        dur_val = 0 if raw_dur == b'N/A' else int(raw_dur) * time_base.numerator
                        pts.append(pts_val)
                        dts.append(pts_val)
                        durations.append(dur_val)
                        size = match.group(4, 5)
                        if not dimensions:
                            dimensions = size
                        elif first_resize is None and dimensions != size:
                            first_resize = frame_idx
                        if (
                            status_cb is not None
                            and not probe_done.is_set()
                            and (cancel_event is None or not cancel_event.is_set())
                        ):
                            now = time.monotonic()
                            if last_report is None or (now - last_report) >= 0.5:
                                last_report = now
                                if not probe_done.is_set():
                                    status_cb(_format_clock_status(len(pts), total_frames))
                except Exception as exc:
                    parse_err = exc
                    break

    try:
        rc = _resolve_hook("_run_streaming_probe", _run_streaming_probe, _ORIG_RUN_STREAMING_PROBE)(cmd, cancel_event, subprocess.DEVNULL, None, _read_stderr)
    finally:
        probe_done.set()
    error = err_state[1] or (err_state[0] if rc != 0 else '')
    if rc != 0 or error:
        if _is_source_corrupt_error_text(error):
            raise SourceCorruptError(f'源视频已损坏或被截断（退出码 {rc}）：{error}')
        raise RuntimeError(f'读取视频时间戳失败（退出码 {rc}）：{error}')
    if parse_err is not None:
        raise parse_err
    if not time_base or not pts:
        raise ValueError('无法读取视频轨的显示时间戳')
    audio_rate = audio_time_base = audio_layout = None
    if probe_audio:
        audio_rate, audio_time_base, audio_layout = _resolve_hook("_probe_audio_stream", _probe_audio_stream, _ORIG_PROBE_AUDIO_STREAM)(ffmpeg, path, cancel_event)
    _check_export_cancelled(cancel_event)
    return _VideoClock(
        time_base.denominator, pts, dts, durations, audio_rate,
        tuple(map(int, dimensions)), audio_time_base, audio_layout, audio_probed=probe_audio,
        first_resize=first_resize, truncated=bool(frame_limit is not None and len(pts) >= frame_limit),
    )


def _read_video_clock(ffmpeg, path, cancel_event, *, decode, frame_limit=None,
                      probe_audio=False, allow_nonmono_fallback=False,
                      status_cb=None, total_frames=None):
    """Read integer frame or packet timestamps in units of 1/timescale of a second."""
    _check_export_cancelled(cancel_event)
    cmd = [ffmpeg, '-hide_banner', '-nostdin', '-v', 'level+warning', '-xerror', '-err_detect', 'explode',
           '-copyts', *_video_input_args(path), '-i', path, '-map', '0:v:0', '-an']
    if frame_limit is not None:
        cmd += ['-frames:v', str(frame_limit)]
    cmd += (['-c:v', 'wrapped_avframe', '-enc_time_base:v', 'demux', '-fps_mode:v', 'passthrough']
            if decode else ['-c:v', 'copy'])
    cmd += ['-avoid_negative_ts', 'disabled', '-f', 'framecrc', 'pipe:1']

    err_state = ['', '']
    time_base = None
    audio_rate = None
    audio_time_base = None
    audio_layout = None
    dimensions = ()
    pts, dts, durations = [], [], []
    ok_rows = 0
    parse_err: Exception | None = None
    last_report: float | None = None
    probe_done = threading.Event()

    def _read_stdout(stream) -> None:
        nonlocal time_base, dimensions, ok_rows, parse_err, last_report
        for line in stream:
            if line.startswith(b'0,'):
                ok_rows += 1
            if parse_err is not None:
                continue
            try:
                if line.startswith(b'#tb 0:'):
                    time_base = Fraction(line.partition(b':')[2].decode().strip())
                elif line.startswith(b'#dimensions 0:'):
                    dimensions = tuple(map(int, line.partition(b':')[2].strip().split(b'x')))
                elif line.startswith(b'0,') and time_base:
                    raw_dts, raw_pts, raw_duration = map(int, line.split(b',', 4)[1:4])
                    pts.append(raw_pts if raw_pts == _NO_TIMESTAMP else raw_pts * time_base.numerator)
                    dts.append(raw_dts if raw_dts == _NO_TIMESTAMP else raw_dts * time_base.numerator)
                    durations.append(raw_duration * time_base.numerator)
                    if (
                        decode
                        and status_cb is not None
                        and not probe_done.is_set()
                        and (cancel_event is None or not cancel_event.is_set())
                    ):
                        now = time.monotonic()
                        if last_report is None or (now - last_report) >= 0.5:
                            last_report = now
                            if not probe_done.is_set():
                                status_cb(_format_clock_status(len(pts), total_frames))
            except Exception as exc:
                parse_err = exc

    def _read_stderr(stream) -> None:
        for raw_line in stream:
            _scan_clock_stderr_line(raw_line, err_state)

    run_probe = _resolve_hook("_run_streaming_probe", _run_streaming_probe, _ORIG_RUN_STREAMING_PROBE)
    try:
        rc = run_probe(cmd, cancel_event, subprocess.PIPE, _read_stdout, _read_stderr)
        # 部分 MP4 必须探测首包才能得到画面尺寸。只在尚未产生任何包、且无损坏证据时
        # 退回完整探测，已读到的包或解码错误一律不重试。
        if (not decode and rc and not ok_rows and parse_err is None and '-nofind_stream_info' in cmd
                and not _is_source_corrupt_error_text(err_state[1])):
            _check_export_cancelled(cancel_event)
            cmd.remove('-nofind_stream_info')
            time_base, dimensions, err_state = None, (), ['', '']
            rc = run_probe(cmd, cancel_event, subprocess.PIPE, _read_stdout, _read_stderr)
    finally:
        probe_done.set()
    error = err_state[1] or (err_state[0] if rc != 0 else '')
    if rc != 0 or error:
        if _is_source_corrupt_error_text(error):
            raise SourceCorruptError(f'源视频已损坏或被截断（退出码 {rc}）：{error}')
        if decode and allow_nonmono_fallback and 'Non-monotonic DTS' in error:
            if ok_rows >= _HEAD_PTS_ANOMALY_LIMIT:
                raise ValueError(
                    f'源视频帧的显示时间戳未递增，无法确定原速裁剪时长（异常位于第 {ok_rows} 帧之后）')
            return _resolve_hook("_read_video_clock_showinfo", _read_video_clock_showinfo, _ORIG_READ_VIDEO_CLOCK_SHOWINFO)(
                ffmpeg, path, cancel_event, frame_limit=frame_limit, probe_audio=probe_audio,
                status_cb=status_cb, total_frames=total_frames)
        raise RuntimeError(f'读取视频时间戳失败（退出码 {rc}）：{error}')

    if parse_err is not None:
        raise parse_err
    if not time_base or not pts:
        raise ValueError('无法读取视频轨的显示时间戳')
    if probe_audio:
        audio_rate, audio_time_base, audio_layout = _resolve_hook("_probe_audio_stream", _probe_audio_stream, _ORIG_PROBE_AUDIO_STREAM)(ffmpeg, path, cancel_event)
    _check_export_cancelled(cancel_event)
    return _VideoClock(
        time_base.denominator, pts, dts, durations, audio_rate,
        dimensions, audio_time_base, audio_layout, audio_probed=probe_audio,
        truncated=bool(frame_limit is not None and len(pts) >= frame_limit),
    )


def _validate_exact_ranges(ranges):
    prior_end = 0
    for start, end in ranges:
        if not prior_end <= start < end:
            raise ValueError('导出区间必须按原片顺序排列且互不重叠')
        prior_end = end
    return prior_end


def _normalize_head_pts(pts: list[int], *, limit: int = _HEAD_PTS_ANOMALY_LIMIT) -> tuple[list[int], dict[int, int]]:
    """Interpolate head-window (n < limit) duplicate/backward PTS between valid anchors."""
    if not pts:
        return [], {}
    run_max = pts[0]
    first_bad = None
    last_bad = None
    for idx in range(1, len(pts)):
        if pts[idx] <= run_max:
            if first_bad is None:
                first_bad = idx
            last_bad = idx
        else:
            run_max = pts[idx]
    if last_bad is None:
        return list(pts), {}
    if last_bad >= limit:
        raise ValueError(f'源视频帧的显示时间戳未递增（第 {last_bad} 帧超出片头容忍范围），无法确定原速裁剪时长')
    right_idx = last_bad + 1
    if right_idx >= len(pts):
        raise ValueError('源视频片头显示时间戳异常且缺少后续有效锚点，无法确定原速裁剪时长')
    low_val = min(pts[first_bad:right_idx])
    left_idx = first_bad - 1
    while left_idx >= 0 and pts[left_idx] >= low_val:
        left_idx -= 1
    fixed = list(pts)
    overrides: dict[int, int] = {}
    if left_idx >= 0:
        anchor_left = pts[left_idx]
        anchor_right = pts[right_idx]
        steps = right_idx - left_idx
        span = anchor_right - anchor_left
        if span < steps:
            raise ValueError('源视频片头显示时间戳间距过窄，无法重排为递增时序')
        for idx in range(left_idx + 1, right_idx):
            val = anchor_left + round(Fraction(span * (idx - left_idx), steps))
            fixed[idx] = overrides[idx] = val
    else:
        anchor_left = min(pts[:right_idx])
        anchor_right = pts[right_idx]
        steps = right_idx
        span = anchor_right - anchor_left
        if span < steps:
            raise ValueError('源视频片头显示时间戳间距过窄，无法重排为递增时序')
        for idx in range(0, right_idx):
            val = anchor_left + round(Fraction(span * idx, steps))
            fixed[idx] = overrides[idx] = val
    return fixed, overrides


def _display_tail_ticks(path, first_pts, last_pts, duration, packet_pts, packet_durations, time_base):
    packet_duration = packet_durations[-1]
    if (packet_pts < last_pts and 0 < packet_duration < duration
            and os.path.splitext(path)[1].lower() in ('.mp4', '.mov', '.m4v')):
        track_ticks = min(_mp4_video_ends(path)) / time_base
        return mp4_display_tail_ticks(first_pts, last_pts, duration, packet_pts, packet_duration,
                                      track_ticks, packet_durations)
    return duration


def _complete_exact_clock_tail(ffmpeg, video_path, clock, export_audio, cancel_event):
    """Probe packet durations and append pts[N] to a cloned _VideoClock without mutating input."""
    if getattr(clock, 'truncated', False) or getattr(clock, 'tail_completed', False):
        raise ValueError('待导出的区间超过了源视频的实际帧数')
    need_audio_probe = bool(export_audio and not getattr(clock, 'audio_probed', False))
    packets = _resolve_hook("_read_video_clock", _read_video_clock, _ORIG_READ_VIDEO_CLOCK)(
        ffmpeg, video_path, cancel_event, decode=False, probe_audio=need_audio_probe,
    )
    scale = Fraction(packets.timescale, clock.timescale)
    last = clock.pts[-1] * scale
    if os.path.splitext(video_path)[1].lower() == '.avi' and _NO_TIMESTAMP in packets.pts:
        # AVI 的部分 B 帧包无显示时间戳。要求每张画面对应一个包，且全部时长印证末帧。
        if not (len(clock.durations) == len(clock.pts) == len(packets.pts) == len(packets.durations)
                and clock.durations[-1] > 0 and len(set(packets.durations)) == 1
                and packets.durations[-1] == clock.durations[-1] * scale):
            raise ValueError('无法从源视频轨确定末帧显示时长')
        tail = packets.durations[-1]
    else:
        tails = [d for p, d in zip(packets.pts, packets.durations) if p == last and d > 0]
        if len(tails) != 1:
            raise ValueError('无法从源视频轨确定末帧显示时长')
        tail = _display_tail_ticks(video_path, clock.pts[0] * scale, last, tails[0],
                                   packets.pts[-1], packets.durations, Fraction(1, packets.timescale))
    if (tail / scale).denominator != 1:
        raise ValueError('无法从源视频轨确定末帧显示时长')
    new_pts = list(clock.pts)
    new_pts.append(new_pts[-1] + int(tail / scale))
    if clock.timescale > 2**31 - 1 or any(abs(pts) >= 2**52 for pts in (new_pts[0], new_pts[-1])):
        raise ValueError('源视频时间戳超出 MP4 精确导出范围')
    audio_rate = packets.audio_rate if need_audio_probe else getattr(clock, 'audio_rate', None)
    audio_tb = packets.audio_time_base if need_audio_probe else getattr(clock, 'audio_time_base', None)
    audio_layout = packets.audio_layout if need_audio_probe else getattr(clock, 'audio_layout', None)
    audio_probed = bool(export_audio) if need_audio_probe else bool(getattr(clock, 'audio_probed', False))
    overrides = getattr(clock, 'head_pts_overrides', None)
    return _VideoClock(
        timescale=int(clock.timescale),
        pts=new_pts,
        dts=list(getattr(clock, 'dts', ()) or ()),
        durations=list(getattr(clock, 'durations', ()) or ()),
        audio_rate=audio_rate,
        dimensions=tuple(getattr(clock, 'dimensions', ()) or ()),
        audio_time_base=audio_tb,
        audio_layout=audio_layout,
        head_pts_overrides=dict(overrides) if overrides else None,
        audio_probed=audio_probed,
        truncated=False,
        tail_completed=True,
    )


def build_exact_clock_from_decoded(
    timescale: int,
    pts: list[int],
    durations: list[int],
    dimensions: tuple[int, ...],
    truncated: bool = False,
    tail_completed: bool = False,
) -> _VideoClock:
    """Validate and normalize decoded showinfo clock into an unprobed _VideoClock."""
    if type(timescale) is not int or timescale <= 0 or timescale > 2**31 - 1:
        raise ValueError(f'无效视频时间基分母：{timescale!r}')
    if not isinstance(pts, (list, tuple)) or not isinstance(durations, (list, tuple)):
        raise ValueError('解码时间戳与时长必须是序列')
    if not pts or len(pts) != len(durations):
        raise ValueError('解码时间戳与时长数量不匹配或为空')
    if not isinstance(dimensions, (tuple, list)) or len(dimensions) != 2:
        raise ValueError(f'无效视频尺寸：{dimensions!r}')
    w, h = dimensions[0], dimensions[1]
    if type(w) is not int or type(h) is not int or w <= 0 or h <= 0:
        raise ValueError(f'无效视频尺寸：{dimensions!r}')
    raw_pts: list[int] = []
    for p in pts:
        if type(p) is not int or abs(p) >= 2**52:
            raise ValueError('源视频时间戳超出 MP4 精确导出范围')
        raw_pts.append(p)
    raw_durs: list[int] = []
    for d in durations:
        if type(d) is not int or d < 0 or d >= 2**52:
            raise ValueError('源视频帧时长无效')
        raw_durs.append(d)
    fixed_pts, overrides = _normalize_head_pts(raw_pts)
    if overrides:
        lo, hi = min(overrides), max(overrides)
        app_core.warn(
            f'检测到片头第 {lo}–{hi} 帧显示时间戳异常（共 {len(overrides)} 帧），已按邻近有效帧单调重排',
            'exporter',
        )
    if any(abs(p) >= 2**52 for p in (fixed_pts[0], fixed_pts[-1])):
        raise ValueError('源视频时间戳超出 MP4 精确导出范围')
    return _VideoClock(
        timescale=timescale,
        pts=fixed_pts,
        dts=list(fixed_pts),
        durations=raw_durs,
        audio_rate=None,
        dimensions=(w, h),
        audio_time_base=None,
        audio_layout=None,
        head_pts_overrides=overrides or None,
        audio_probed=False,
        truncated=bool(truncated),
        tail_completed=bool(tail_completed),
    )


def _exact_source_clock(ffmpeg, video_path, ranges, export_audio, cancel_event,
                        *, status_cb=None, total_frames=None, _verified_source=None):
    prior_end = _validate_exact_ranges(ranges)
    read_limit = max(prior_end + 1, _HEAD_PTS_ANOMALY_LIMIT + 1)
    clock_total = (
        min(int(total_frames), read_limit)
        if (total_frames is not None and total_frames > 0)
        else total_frames
    )
    # 两条路径使用相同的前缀长度，保留选区后一帧并覆盖片头异常窗口。
    _check_export_cancelled(cancel_event)
    clock = None
    if _verified_source is not None:
        clock = _verified_source.clock_prefix(video_path, ffmpeg, read_limit, export_audio)
    if clock is None:
        clock = _resolve_hook("_read_video_clock", _read_video_clock, _ORIG_READ_VIDEO_CLOCK)(
            ffmpeg, video_path, cancel_event, decode=True,
            frame_limit=read_limit, allow_nonmono_fallback=True,
            status_cb=status_cb, total_frames=clock_total,
        )
    elif status_cb:
        status_cb(_format_clock_status(len(clock.pts), clock_total))
    _check_export_cancelled(cancel_event)
    if len(clock.pts) < prior_end:
        raise ValueError('待导出的区间超过了源视频的实际帧数')
    if any(left >= right for left, right in zip(clock.pts, clock.pts[1:])):
        clock.pts, overrides = _normalize_head_pts(clock.pts)
        clock.head_pts_overrides = overrides
        lo, hi = min(overrides), max(overrides)
        app_core.warn(
            f'检测到片头第 {lo}–{hi} 帧显示时间戳异常（共 {len(overrides)} 帧），已按邻近有效帧单调重排',
            'exporter',
        )
    if len(clock.pts) == prior_end:
        return _resolve_hook("_complete_exact_clock_tail", _complete_exact_clock_tail, _ORIG_COMPLETE_EXACT_CLOCK_TAIL)(ffmpeg, video_path, clock, export_audio, cancel_event)
    if export_audio:
        clock.audio_rate, clock.audio_time_base, clock.audio_layout = _resolve_hook("_probe_audio_stream", _probe_audio_stream, _ORIG_PROBE_AUDIO_STREAM)(
            ffmpeg, video_path, cancel_event)
        clock.audio_probed = True
    if clock.timescale > 2**31 - 1 or any(abs(pts) >= 2**52 for pts in (clock.pts[0], clock.pts[-1])):
        raise ValueError('源视频时间戳超出 MP4 精确导出范围')
    return clock


def ensure_exact_clock_audio(clock: _VideoClock, video_path: str, *,
                             ffmpeg_path: str | None = None,
                             cancel_event: threading.Event | None = None) -> _VideoClock:
    """Probe audio metadata into a new _VideoClock copy if cached clock skipped audio probing."""
    if getattr(clock, 'audio_probed', False):
        return clock
    _check_export_cancelled(cancel_event)
    ffmpeg = gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
    audio_rate, audio_time_base, audio_layout = _resolve_hook("_probe_audio_stream", _probe_audio_stream, _ORIG_PROBE_AUDIO_STREAM)(ffmpeg, video_path, cancel_event)
    _check_export_cancelled(cancel_event)
    if (
        isinstance(clock, _VideoClock)
        or (
            is_dataclass(clock)
            and not isinstance(clock, type)
            and {'audio_rate', 'audio_time_base', 'audio_layout', 'audio_probed'}.issubset(
                {f.name for f in fields(clock) if f.init}
            )
        )
    ):
        return replace(
            clock,
            audio_rate=audio_rate,
            audio_time_base=audio_time_base,
            audio_layout=audio_layout,
            audio_probed=True,
        )
    return _VideoClock(
        timescale=clock.timescale,
        pts=list(clock.pts),
        dts=list(getattr(clock, 'dts', ()) or ()),
        durations=list(getattr(clock, 'durations', ()) or ()),
        audio_rate=audio_rate,
        dimensions=tuple(getattr(clock, 'dimensions', ()) or ()),
        audio_time_base=audio_time_base,
        audio_layout=audio_layout,
        head_pts_overrides=getattr(clock, 'head_pts_overrides', None),
        audio_probed=True,
        truncated=bool(getattr(clock, 'truncated', False)),
        tail_completed=bool(getattr(clock, 'tail_completed', False)),
    )


def prepare_exact_source_clock(video_path: str, max_end_frame: int, *,
                               export_audio: bool = True, ffmpeg_path: str | None = None,
                               cancel_event: threading.Event | None = None,
                               status_cb=None, total_frames: int | None = None, _verified_source=None):
    """Pre-read and validate an immutable source video clock once for multi-segment exact exports."""
    ffmpeg = gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
    eff_total = (
        max(int(max_end_frame) + 1, _HEAD_PTS_ANOMALY_LIMIT + 1)
        if total_frames is None
        else total_frames
    )
    return _resolve_hook("_exact_source_clock", _exact_source_clock, _ORIG_EXACT_SOURCE_CLOCK)(
        ffmpeg, video_path, [(0, int(max_end_frame))], export_audio, cancel_event,
        status_cb=status_cb, total_frames=eff_total, _verified_source=_verified_source,
    )

_ORIG_COMPLETE_EXACT_CLOCK_TAIL = _complete_exact_clock_tail
_ORIG_EXACT_SOURCE_CLOCK = _exact_source_clock
_ORIG_PROBE_AUDIO_STREAM = _probe_audio_stream
_ORIG_READ_VIDEO_CLOCK = _read_video_clock
_ORIG_READ_VIDEO_CLOCK_SHOWINFO = _read_video_clock_showinfo
_ORIG_RUN_STREAMING_PROBE = _run_streaming_probe
