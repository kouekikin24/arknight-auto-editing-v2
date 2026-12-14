"""精确源帧时钟下的流式 PCM 音频裁剪与 AAC 混流。"""

from __future__ import annotations

import contextlib
import queue
import re
import struct
import subprocess
import tempfile
import threading
import time
from fractions import Fraction

from media_utils import aligned_audio_args

from .common import (
    ExportCancelled,
    SourceCorruptError,
    _NO_WINDOW,
    _check_export_cancelled,
    _is_source_corrupt_error_text,
    _resolve_hook,
)

_LAYOUT_CHANNELS = {
    'mono': 1, 'stereo': 2, '2.1': 3, '3.0': 3, '3.0(back)': 3,
    '4.0': 4, 'quad': 4, 'quad(side)': 4, '3.1': 4,
    '5.0': 5, '5.0(side)': 5, '4.1': 5, '5.1': 6, '5.1(side)': 6,
    '6.0': 6, '6.1': 7, '7.0': 7, '7.1': 8, '7.1(wide)': 8,
}


def _exact_audio_spans(ranges, clock):
    """Quantize cumulative cut edges to sample spans and compute gap tolerance."""
    rate = clock.audio_rate
    origin = round(Fraction(clock.pts[0] * rate, clock.timescale))
    spans = []
    cursor = 0
    for start, end in ranges:
        begin = round(Fraction(clock.pts[start] * rate, clock.timescale)) - origin
        stop = round(Fraction(clock.pts[end] * rate, clock.timescale)) - origin
        next_cursor = cursor + clock.pts[end] - clock.pts[start]
        length = (round(Fraction(next_cursor * rate, clock.timescale))
                  - round(Fraction(cursor * rate, clock.timescale)))
        cursor = next_cursor
        if length:
            spans.append((begin, max(begin + 1, stop), length))
    if not spans:
        raise ValueError('视频时长不足一个音频采样点')
    sample = Fraction(1, rate)
    tick = clock.audio_time_base or sample
    tolerance = float(max(sample / 2, tick - sample / 2))
    return origin, tolerance, spans


def _probe_audio_channels(ffmpeg, video_path, layout):
    """Resolve channel count from layout name, falling back to a 1-frame WAV header."""
    if layout:
        if layout in _LAYOUT_CHANNELS:
            return _LAYOUT_CHANNELS[layout]
        m = re.match(r'^(\d+)\s+channels?$', layout)
        if m:
            return int(m.group(1))
    res = subprocess.run(
        [ffmpeg, '-hide_banner', '-nostdin', '-v', 'error', '-i', video_path,
         '-map', '0:a:0', '-vn', '-frames:a', '1', '-f', 'wav', 'pipe:1'],
        capture_output=True, timeout=15, creationflags=_NO_WINDOW, check=False,
    )
    if res.returncode == 0 and len(res.stdout) >= 24 and res.stdout[:4] == b'RIFF':
        ch = struct.unpack('<H', res.stdout[22:24])[0]
        if ch > 0:
            return ch
    return 2


def _mux_exact_audio(ffmpeg, video_path, video_only, temp_output, ranges, clock,
                     mp4_args, frame_count, progress_cb, cancel_event):
    """Stream exact PCM sample spans O(N) into AAC muxer (avoids FFmpeg asplit/concat hang)."""
    origin, tolerance, spans = _exact_audio_spans(ranges, clock)
    rate = clock.audio_rate
    layout = clock.audio_layout
    channels = _resolve_hook("_probe_audio_channels", _probe_audio_channels, _ORIG_PROBE_AUDIO_CHANNELS)(ffmpeg, video_path, layout)
    frame_bytes = channels * 4
    max_stop = max(stop for _, stop, _ in spans)
    audio_args = aligned_audio_args(
        rate, origin, tolerance, after=f'aformat=sample_fmts=flt,atrim=end_sample={max_stop}')
    dec_cmd = [ffmpeg, '-hide_banner', '-nostdin', '-v', 'error', '-xerror', '-copyts',
               '-err_detect', 'explode', '-i', video_path, '-vn',
               *audio_args,
               '-ac', str(channels), '-f', 'f32le', 'pipe:1']
    ch_args = (['-ch_layout', layout]
               if (layout and layout in _LAYOUT_CHANNELS) else ['-ac', str(channels)])
    mux_cmd = [ffmpeg, '-y', '-nostdin', '-v', 'error', '-xerror', '-copyts',
               '-i', video_only, '-f', 'f32le', '-ar', str(rate), *ch_args, '-i', 'pipe:0',
               '-map', '0:v:0', '-map', '1:a:0', '-c:v', 'copy', '-c:a', 'aac',
               *mp4_args, '-progress', 'pipe:1', temp_output]
    _resolve_hook("_stream_audio_mux", _stream_audio_mux, _ORIG_STREAM_AUDIO_MUX)(dec_cmd, mux_cmd, spans, frame_bytes, frame_count, progress_cb, cancel_event)


def _read_exact_pcm(stream, n_bytes: int) -> bytes:
    """Read up to n_bytes from a binary pipe, returning short bytes only at EOF."""
    if n_bytes <= 0:
        return b''
    chunks = []
    rem = n_bytes
    while rem > 0:
        part = stream.read(rem)
        if not part:
            break
        chunks.append(part)
        rem -= len(part)
    return chunks[0] if len(chunks) == 1 else b''.join(chunks)


def _stream_audio_mux(dec_cmd, mux_cmd, spans, frame_bytes, frame_count, progress_cb, cancel_event):
    """Pipe exact decoded PCM sample ranges into the MP4 audio muxer in O(N) time/O(1) RAM."""
    zero_blk = b'\x00' * (frame_bytes * 4096)

    stop_ev = threading.Event()

    def _should_stop() -> bool:
        return stop_ev.is_set() or (cancel_event is not None and cancel_event.is_set())

    def _write_zeros(dst, n_samples: int):
        rem = n_samples * frame_bytes
        while rem > 0:
            if _should_stop():
                return
            step = min(rem, len(zero_blk))
            dst.write(zero_blk[:step])
            rem -= step

    with tempfile.TemporaryFile() as dec_log, tempfile.TemporaryFile() as mux_log:
        dec = subprocess.Popen(
            dec_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=dec_log, creationflags=_NO_WINDOW)
        mux = subprocess.Popen(
            mux_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=mux_log, creationflags=_NO_WINDOW)
        feed_err: list[Exception] = []

        def _check_dec_ok_at_eof() -> None:
            if _should_stop():
                return
            rc = dec.poll()
            if rc is None:
                try:
                    rc = dec.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    rc = None
            if rc is not None and rc != 0:
                raise RuntimeError(f'音频解码提前异常退出（退出码 {rc}）')

        def _feeder():
            pos = 0
            eof = False
            tail = bytearray()
            tail_max = 16 * frame_bytes
            try:
                assert dec.stdout is not None and mux.stdin is not None
                for begin, stop, length in spans:
                    if _should_stop():
                        return
                    take = min(stop - begin, length)
                    pad = length - take
                    if begin < pos:
                        tail_samples = len(tail) // frame_bytes
                        tail_start = pos - tail_samples
                        cur = begin
                        if cur < tail_start:
                            missing = min(take, tail_start - cur)
                            _write_zeros(mux.stdin, missing)
                            if _should_stop():
                                return
                            take -= missing
                            cur += missing
                        if take > 0 and cur < pos:
                            start = (cur - tail_start) * frame_bytes
                            use = min((pos - cur) * frame_bytes, take * frame_bytes)
                            if use > 0:
                                mux.stdin.write(tail[start:start + use])
                                take -= use // frame_bytes
                    elif begin > pos and not eof:
                        skip = (begin - pos) * frame_bytes
                        while skip > 0:
                            if _should_stop():
                                return
                            step = min(skip, 4096 * frame_bytes)
                            part = _read_exact_pcm(dec.stdout, step)
                            if part:
                                tail.extend(part[-tail_max:])
                                if len(tail) > tail_max:
                                    del tail[:-tail_max]
                                skip -= len(part)
                            if len(part) < step:
                                _check_dec_ok_at_eof()
                                eof = True
                                tail.clear()
                                break
                        pos = begin
                    else:
                        if begin > pos:
                            tail.clear()
                        pos = begin
                    if take > 0:
                        if eof:
                            _write_zeros(mux.stdin, take)
                        else:
                            rem_samples = take
                            while rem_samples > 0:
                                if _should_stop():
                                    return
                                step_samples = min(rem_samples, 4096)
                                step_bytes = step_samples * frame_bytes
                                part = _read_exact_pcm(dec.stdout, step_bytes)
                                if part:
                                    mux.stdin.write(part)
                                    tail.extend(part[-tail_max:])
                                    if len(tail) > tail_max:
                                        del tail[:-tail_max]
                                got_samples = len(part) // frame_bytes
                                pos += got_samples
                                rem_samples -= got_samples
                                if len(part) < step_bytes:
                                    _check_dec_ok_at_eof()
                                    eof = True
                                    tail.clear()
                                    zero_bytes = (rem_samples * frame_bytes) - (len(part) % frame_bytes)
                                    pos += rem_samples
                                    while zero_bytes > 0:
                                        if _should_stop():
                                            return
                                        z_step = min(zero_bytes, len(zero_blk))
                                        mux.stdin.write(zero_blk[:z_step])
                                        zero_bytes -= z_step
                                    break
                    if pad > 0:
                        _write_zeros(mux.stdin, pad)
                while not eof:
                    if _should_stop():
                        return
                    if not dec.stdout.read(65536):
                        break
            except Exception as exc:
                feed_err.append(exc)
            finally:
                with contextlib.suppress(OSError, ValueError):
                    if mux.stdin:
                        mux.stdin.close()

        mux_lines: queue.Queue = queue.Queue()

        def _mux_reader() -> None:
            try:
                with contextlib.suppress(OSError, ValueError):
                    if mux.stdout is not None:
                        for raw in mux.stdout:
                            mux_lines.put(raw)
            finally:
                mux_lines.put(None)

        t = threading.Thread(target=_feeder, daemon=True, name='exact-audio-feeder')
        mux_pump = threading.Thread(target=_mux_reader, daemon=True, name='exact-audio-mux-reader')
        t.start()
        mux_pump.start()
        try:
            assert mux.stdout is not None
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    stop_ev.set()
                    with contextlib.suppress(OSError):
                        dec.kill()
                    with contextlib.suppress(OSError):
                        mux.kill()
                    raise ExportCancelled('已取消导出')
                if feed_err:
                    stop_ev.set()
                    with contextlib.suppress(OSError):
                        dec.kill()
                    with contextlib.suppress(OSError):
                        mux.kill()
                    break
                try:
                    raw = mux_lines.get(timeout=0.05)
                except queue.Empty:
                    if mux.poll() is not None and mux_lines.empty():
                        break
                    continue
                if raw is None:
                    break
                if raw.startswith(b'frame=') and progress_cb and frame_count > 0:
                    with contextlib.suppress(ValueError):
                        _ = int(raw.split(b'=', 1)[1])
                        progress_cb(0.9 + 0.05 * min(1.0, _ / frame_count), frame_count)
            mux_deadline = (time.monotonic() + 5.0) if feed_err else None
            mux_rc = -1
            while True:
                _check_export_cancelled(cancel_event)
                if feed_err and mux_deadline is None:
                    mux_deadline = time.monotonic() + 5.0
                step = 0.05
                if mux_deadline is not None:
                    rem = mux_deadline - time.monotonic()
                    if rem <= 0:
                        mux_rc = -1
                        break
                    step = min(step, rem)
                try:
                    mux_rc = mux.wait(timeout=step)
                    break
                except subprocess.TimeoutExpired:
                    continue
            if mux_rc != 0 or feed_err:
                stop_ev.set()
                with contextlib.suppress(OSError):
                    dec.kill()
                t.join(timeout=5.0)
                _check_export_cancelled(cancel_event)
                try:
                    dec_rc = dec.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    dec_rc = -1
            else:
                join_deadline = time.monotonic() + 30.0
                while t.is_alive() and time.monotonic() < join_deadline:
                    _check_export_cancelled(cancel_event)
                    t.join(timeout=0.05)
                _check_export_cancelled(cancel_event)
                if feed_err or t.is_alive():
                    stop_ev.set()
                    with contextlib.suppress(OSError):
                        dec.kill()
                    try:
                        dec_rc = dec.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        dec_rc = -1
                else:
                    dec_deadline = time.monotonic() + 30.0
                    while True:
                        _check_export_cancelled(cancel_event)
                        rem = dec_deadline - time.monotonic()
                        if rem <= 0:
                            with contextlib.suppress(OSError):
                                dec.kill()
                            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                                dec.wait(timeout=5.0)
                            raise RuntimeError('音频解码进程结束超时')
                        try:
                            dec_rc = dec.wait(timeout=min(0.05, rem))
                            break
                        except subprocess.TimeoutExpired:
                            continue
        finally:
            stop_ev.set()
            for p in (dec, mux):
                if p.poll() is None:
                    with contextlib.suppress(OSError):
                        p.kill()
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    p.wait(timeout=5)
            t.join(timeout=5.0)
            mux_pump.join(timeout=5.0)
            if not t.is_alive():
                for s in (dec.stdout, mux.stdin):
                    if s is not None:
                        with contextlib.suppress(OSError, ValueError, RuntimeError):
                            s.close()
            if not mux_pump.is_alive() and mux.stdout is not None:
                with contextlib.suppress(OSError, ValueError, RuntimeError):
                    mux.stdout.close()
            if dec.stdin is not None:
                with contextlib.suppress(OSError, ValueError, RuntimeError):
                    dec.stdin.close()
        _check_export_cancelled(cancel_event)
        dec_log.seek(0)
        mux_log.seek(0)
        dec_msg = dec_log.read().decode('utf-8', errors='replace').strip()
        mux_msg = mux_log.read().decode('utf-8', errors='replace').strip()
        if _is_source_corrupt_error_text(dec_msg) or _is_source_corrupt_error_text(mux_msg):
            raise SourceCorruptError(
                f'源视频音频已损坏或被截断，已中止导出：{(dec_msg or mux_msg)[:300]}'
            )
        if feed_err:
            raise RuntimeError(f'音频流式剪接失败：{feed_err[0]} | {dec_msg or mux_msg}')
        if dec_rc or dec_msg:
            raise RuntimeError(f'音频解码剪接失败（退出码 {dec_rc}）：{dec_msg[:300]}')
        if mux_rc or mux_msg:
            raise RuntimeError(f'音频封装失败（退出码 {mux_rc}）：{mux_msg[:300]}')

_ORIG_PROBE_AUDIO_CHANNELS = _probe_audio_channels
_ORIG_STREAM_AUDIO_MUX = _stream_audio_mux
