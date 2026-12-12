"""精确导出专用 MP4 moov 关键帧 PTS 解析与 GOP 并行分块规划。"""

from __future__ import annotations

import bisect
import math
import os
import struct
import subprocess
from fractions import Fraction

import app_core
import gpu_caps
from media_utils import iter_mp4_boxes

from .common import ExportCancelled, _check_export_cancelled, _resolve_hook
from .exact_clock import _run_streaming_probe, _scan_clock_stderr_line

_EXACT_MAX_MOOV_BYTES = 64 * 1024 * 1024


_EXACT_MAX_SAMPLES = 10_000_000


_NO_TIMESTAMP = -(1 << 63)


def _mp4_exact_keyframe_pts(video_path: str, timescale: int, cancel_event) -> list[int] | None:
    """Fail-Closed MP4/MOV/M4V moov/stss keyframe PTS extractor converted to target timescale."""
    return _mp4_index(video_path, timescale, cancel_event)


def _mp4_index(video_path: str, timescale: int | None, cancel_event, *,
               legacy_fps: float | None = None) -> list[int] | None:
    """精确路径返回时钟刻度；传统路径只接受已核实的 CFR 显示帧号。"""
    if not video_path.lower().endswith(('.mp4', '.mov', '.m4v')):
        return None
    try:
        with open(video_path, 'rb') as f:
            fsize = os.fstat(f.fileno()).st_size
            pos = 0
            moov_bytes: bytes | None = None
            while pos < fsize:
                _check_export_cancelled(cancel_event)
                if pos + 8 > fsize:
                    return None
                f.seek(pos)
                hdr = f.read(8)
                if len(hdr) < 8:
                    return None
                size, tag = struct.unpack('>I4s', hdr)
                hsize = 8
                if size == 1:
                    ext = f.read(8)
                    if len(ext) < 8:
                        return None
                    size = struct.unpack('>Q', ext)[0]
                    hsize = 16
                elif size == 0:
                    size = fsize - pos
                if size < hsize or pos + size > fsize:
                    return None
                if tag == b'moof':
                    return None
                if tag == b'moov':
                    if moov_bytes is not None:
                        return None
                    payload_size = size - hsize
                    if payload_size <= 0 or payload_size > _EXACT_MAX_MOOV_BYTES:
                        return None
                    chunks: list[bytes] = []
                    rem = payload_size
                    while rem > 0:
                        _check_export_cancelled(cancel_event)
                        part = f.read(min(rem, 4 * 1024 * 1024))
                        if not part:
                            return None
                        chunks.append(part)
                        rem -= len(part)
                    moov_bytes = chunks[0] if len(chunks) == 1 else b''.join(chunks)
                pos += size
        if moov_bytes is None:
            return None
        mv = memoryview(moov_bytes)
        mvhd_list: list[tuple[int, int]] = []
        traks: list[tuple[int, int]] = []
        for tag, s, e in iter_mp4_boxes(mv, 0, len(mv)):
            if tag == b'mvex':
                return None
            if tag == b'mvhd':
                mvhd_list.append((s, e))
            elif tag == b'trak':
                traks.append((s, e))
        if len(mvhd_list) != 1 or not traks:
            return None
        ms, me = mvhd_list[0]
        if me - ms < 16:
            return None
        mver = mv[ms]
        if mver == 0:
            movie_scale = struct.unpack_from('>I', mv, ms + 12)[0]
        elif mver == 1 and me - ms >= 24:
            movie_scale = struct.unpack_from('>I', mv, ms + 20)[0]
        else:
            return None
        if movie_scale <= 0:
            return None
        video_traks = []
        for ts, te in traks:
            tboxes = dict((t, (s, e)) for t, s, e in iter_mp4_boxes(mv, ts, te))
            if b'mdia' not in tboxes:
                continue
            mboxes = dict((t, (s, e)) for t, s, e in iter_mp4_boxes(mv, *tboxes[b'mdia']))
            if b'hdlr' not in mboxes:
                continue
            hs, he = mboxes[b'hdlr']
            if he - hs >= 12 and bytes(mv[hs + 8 : hs + 12]) == b'vide':
                video_traks.append((tboxes, mboxes))
        if len(video_traks) != 1:
            return None
        tboxes, mboxes = video_traks[0]
        if b'mdhd' not in mboxes or b'minf' not in mboxes:
            return None
        mds, mde = mboxes[b'mdhd']
        if mde - mds < 24:
            return None
        mdver = mv[mds]
        if mdver == 0:
            media_scale = struct.unpack_from('>I', mv, mds + 12)[0]
        elif mdver == 1 and mde - mds >= 36:
            media_scale = struct.unpack_from('>I', mv, mds + 20)[0]
        else:
            return None
        if media_scale <= 0:
            return None
        minf_boxes = dict((t, (s, e)) for t, s, e in iter_mp4_boxes(mv, *mboxes[b'minf']))
        if b'stbl' not in minf_boxes:
            return None
        stts_list, ctts_list, stss_list = [], [], []
        for t, s, e in iter_mp4_boxes(mv, *minf_boxes[b'stbl']):
            if t == b'stts':
                stts_list.append((s, e))
            elif t == b'ctts':
                ctts_list.append((s, e))
            elif t == b'stss':
                stss_list.append((s, e))
        if len(stts_list) != 1 or len(ctts_list) > 1 or len(stss_list) != 1:
            return None
        ss, se = stts_list[0]
        if se - ss < 8 or mv[ss] != 0:
            return None
        stts_cnt = struct.unpack_from('>I', mv, ss + 4)[0]
        if 8 + stts_cnt * 8 > se - ss:
            return None
        total_samples = 0
        off = ss + 8
        dts_list: list[int] = []
        dur_list: list[int] = []
        cur_dts = 0
        for _ in range(stts_cnt):
            cnt, delta = struct.unpack_from('>II', mv, off)
            off += 8
            if delta >= 0x80000000:
                return None
            total_samples += cnt
            if total_samples > _EXACT_MAX_SAMPLES:
                return None
            if cnt == 1:
                dts_list.append(cur_dts)
                dur_list.append(delta)
                cur_dts += delta
            elif cnt > 1:
                if delta > 0:
                    dts_list.extend(range(cur_dts, cur_dts + cnt * delta, delta))
                    dur_list.extend([delta] * cnt)
                    cur_dts += cnt * delta
                else:
                    dts_list.extend([cur_dts] * cnt)
                    dur_list.extend([0] * cnt)
        if total_samples == 0:
            return None
        _check_export_cancelled(cancel_event)
        if ctts_list:
            cs, ce = ctts_list[0]
            if ce - cs < 8:
                return None
            cver = mv[cs]
            if cver not in (0, 1):
                return None
            ctts_cnt = struct.unpack_from('>I', mv, cs + 4)[0]
            if 8 + ctts_cnt * 8 > ce - cs:
                return None
            fmt = '>II' if cver == 0 else '>Ii'
            coff = cs + 8
            pts_list: list[int] = []
            idx = 0
            for _ in range(ctts_cnt):
                cnt, c_off = struct.unpack_from(fmt, mv, coff)
                coff += 8
                if cver == 0 and c_off >= 0x80000000:
                    return None
                if idx + cnt > total_samples:
                    return None
                if cnt == 1:
                    pts_list.append(dts_list[idx] + c_off)
                    idx += 1
                elif cnt > 1:
                    pts_list.extend(d + c_off for d in dts_list[idx : idx + cnt])
                    idx += cnt
            if idx != total_samples:
                return None
        else:
            pts_list = dts_list
        med_t = 0
        seg_dur: int | None = None
        if b'edts' in tboxes:
            edts_children = list(iter_mp4_boxes(mv, *tboxes[b'edts']))
            if len(edts_children) != 1 or edts_children[0][0] != b'elst':
                return None
            es, ee = edts_children[0][1], edts_children[0][2]
            if ee - es < 8:
                return None
            ever = mv[es]
            if ever not in (0, 1):
                return None
            ecnt = struct.unpack_from('>I', mv, es + 4)[0]
            esz = 12 if ever == 0 else 20
            if ecnt != 1 or 8 + ecnt * esz > ee - es:
                return None
            seg_dur, med_t, r_int, r_frac = struct.unpack_from('>IiHH' if ever == 0 else '>QqHH', mv, es + 8)
            if r_int != 1 or r_frac != 0 or med_t < 0 or seg_dur <= 0:
                return None
        min_pts = min(pts_list)
        if (med_t != 0 and med_t != min_pts) or (med_t == 0 and min_pts < 0):
            return None
        if seg_dur is not None:
            max_idx = max(range(total_samples), key=pts_list.__getitem__) if ctts_list else (total_samples - 1)
            media_span = Fraction(pts_list[max_idx] - med_t + dur_list[max_idx], media_scale)
            seg_span = Fraction(seg_dur, movie_scale)
            if seg_span + Fraction(2, movie_scale) + Fraction(2, media_scale) < media_span:
                return None
        ks, ke = stss_list[0]
        if ke - ks < 8 or mv[ks] != 0:
            return None
        kcnt = struct.unpack_from('>I', mv, ks + 4)[0]
        if kcnt <= 0 or kcnt > _EXACT_MAX_SAMPLES or 8 + kcnt * 4 > ke - ks:
            return None
        samples = struct.unpack_from(f'>{kcnt}I', mv, ks + 8)
        if legacy_fps is not None:
            # stss 以解码顺序编号。只有显示时钟为从零开始的等间隔序列，
            # 且每个关键帧的显示序号都与样本序号相同时，才可用帧号 / fps 定位。
            step = dur_list[0]
            if step <= 0 or not math.isclose(legacy_fps, media_scale / step, rel_tol=1e-10):
                return None
            display = sorted(pts_list) if ctts_list else pts_list
            if any(pts - med_t != i * step for i, pts in enumerate(display)):
                return None
            if any(not 1 <= k <= total_samples or pts_list[k - 1] - med_t != (k - 1) * step
                   for k in samples):
                return None
            return sorted({k - 1 for k in samples})
        assert timescale is not None
        same_scale = (timescale == media_scale)
        out: list[int] = []
        for s_num in samples:
            if s_num < 1 or s_num > total_samples:
                return None
            raw_k = pts_list[s_num - 1] - med_t
            if same_scale:
                out.append(raw_k)
            else:
                scaled_num = raw_k * timescale
                if scaled_num % media_scale != 0:
                    return None
                out.append(scaled_num // media_scale)
        return sorted(set(out)) if out else None
    except ExportCancelled:
        raise
    except (OSError, ValueError, struct.error, ZeroDivisionError, OverflowError, MemoryError):
        return None


def _exact_keyframe_pts(ffmpeg, video_path, timescale: int, cancel_event, *,
                        prefix_pts=None, skip_head: int = 0) -> list[int] | None:
    """Extract sorted keyframe PTS in target timescale (MP4 moov fast-path, else ffmpeg framecrc)."""
    _check_export_cancelled(cancel_event)
    keys = _resolve_hook("_mp4_exact_keyframe_pts", _mp4_exact_keyframe_pts, _ORIG_MP4_EXACT_KEYFRAME_PTS)(video_path, timescale, cancel_event)
    if keys:
        return keys
    cmd = [
        ffmpeg, '-hide_banner', '-nostdin', '-v', 'level+error', '-xerror', '-err_detect', 'explode',
        '-copyts', '-i', video_path, '-map', '0:v:0', '-an', '-c:v', 'copy',
        '-avoid_negative_ts', 'disabled',
    ]
    missing = None
    if prefix_pts is not None:
        # FFmpeg caps copied packets in decode order. Allow bounded read-ahead for
        # B frames, then prove coverage against the decoded presentation clock.
        missing = set(prefix_pts[skip_head:])
        if not missing:
            return None
        cmd += ['-frames:v', str(len(prefix_pts) + 32)]
    cmd += ['-f', 'framecrc', 'pipe:1']
    err_state = ['', '']
    tb: Fraction | None = None
    conv: Fraction | None = None
    key_pts: list[int] = []
    parse_err: Exception | None = None

    def _read_stdout(stream) -> None:
        nonlocal tb, conv, parse_err
        for line in stream:
            if parse_err is not None:
                continue
            try:
                if line.startswith(b'#tb 0:'):
                    tb = Fraction(line.partition(b':')[2].decode().strip())
                    if tb <= 0:
                        raise ValueError('非正视频时间基')
                    conv = tb * timescale
                elif line.startswith(b'0,') and conv is not None:
                    cols = line.split(b',')
                    if len(cols) < 6:
                        raise ValueError('framecrc 数据列不足')
                    is_key = True
                    for col in cols[6:]:
                        c = col.strip()
                        if c.startswith(b'F='):
                            is_key = (int(c[2:], 0) & 0x1) != 0
                            break
                    if is_key or missing is not None:
                        raw_pts = int(cols[2])
                        if raw_pts == _NO_TIMESTAMP:
                            raise ValueError('视频包缺少显示时间戳')
                        scaled_num = raw_pts * conv.numerator
                        if scaled_num % conv.denominator != 0:
                            raise ValueError('视频包时间基无法整除换算')
                        pts = scaled_num // conv.denominator
                        if missing is not None:
                            if pts < prefix_pts[skip_head] or pts > prefix_pts[-1]:
                                continue
                            if pts not in missing:
                                raise ValueError('视频包与解码帧时间戳未一一对应')
                            missing.remove(pts)
                        if is_key:
                            key_pts.append(pts)
            except Exception as exc:
                parse_err = exc

    def _read_stderr(stream) -> None:
        for raw_line in stream:
            _scan_clock_stderr_line(raw_line, err_state)

    try:
        rc = _resolve_hook("_run_streaming_probe", _run_streaming_probe, _ORIG_RUN_STREAMING_PROBE, "exporter.exact_clock")(cmd, cancel_event, subprocess.PIPE, _read_stdout, _read_stderr)
        error = err_state[1] or (err_state[0] if rc != 0 else '')
        if rc != 0 or error:
            raise RuntimeError(f'关键帧探测失败（退出码 {rc}）：{error[:200]}')
        if parse_err is not None:
            raise parse_err
        if missing:
            raise ValueError('有界关键帧探测未覆盖所需的解码帧')
        if not key_pts:
            raise ValueError('未探测到任何关键帧')
        return sorted(set(key_pts))
    except ExportCancelled:
        raise
    except (RuntimeError, ValueError, OSError, ZeroDivisionError) as exc:
        app_core.warn(f'关键帧 PTS 索引不可用，回退单遍顺序导出：{exc}', 'exporter')
        return None


def _find_leading_anchor(s0: int, clock, keyframe_pts: list[int] | tuple[int, ...] | None):
    """Resolve a safe GOP seek anchor before the first kept frame s0.

    Returns (anchor_pts, anchor_frame) only when:
    - s0 >= 96 and within clock.pts;
    - keyframe_pts is non-empty and clock.pts is strictly increasing;
    - anchor_frame >= 64 (genuinely skips decoding work vs frame 0),
      anchor_frame > max(head_pts_overrides), and s0 - anchor_frame >= 64
      with at least one full GOP between anchor and s0.
    """
    if s0 < 96 or s0 >= len(clock.pts) or not keyframe_pts:
        return None
    if any(left >= right for left, right in zip(clock.pts, clock.pts[1:])):
        return None
    min_anchor = max(63, max(getattr(clock, 'head_pts_overrides', None) or (-1,)))
    k_idx = bisect.bisect_right(keyframe_pts, clock.pts[s0]) - 1
    anchor_idx = k_idx - 1
    while anchor_idx >= 0:
        anchor_pts = keyframe_pts[anchor_idx]
        anchor_frame = bisect.bisect_left(clock.pts, anchor_pts)
        if anchor_frame >= len(clock.pts):
            anchor_frame = len(clock.pts) - 1
        if s0 - anchor_frame >= 64:
            if anchor_frame <= min_anchor:
                return None
            return anchor_pts, anchor_frame
        anchor_idx -= 1
    return None


def prepare_exact_keyframes(
    video_path: str,
    clock,
    max_end: int,
    *,
    ffmpeg_path: str | None = None,
    cancel_event=None,
) -> list[int] | None:
    """One-shot keyframe PTS extraction shared across multi-segment exact exports."""
    _check_export_cancelled(cancel_event)
    if clock is None or not getattr(clock, 'pts', None):
        return None
    timescale = getattr(clock, 'timescale', None)
    if not timescale or timescale <= 0:
        return None
    if any(left >= right for left, right in zip(clock.pts, clock.pts[1:])):
        return None
    try:
        ffmpeg = gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
    except FileNotFoundError:
        return None
    max_frames = max(0, len(clock.pts) - 1) if getattr(clock, 'tail_completed', False) else len(clock.pts)
    limit = max(0, min(int(max_end), max_frames))
    skip_head = max(getattr(clock, 'head_pts_overrides', None) or (), default=-1) + 1
    if limit <= skip_head:
        return None
    return _resolve_hook("_exact_keyframe_pts", _exact_keyframe_pts, _ORIG_EXACT_KEYFRAME_PTS)(
        ffmpeg, video_path, clock.timescale, cancel_event,
        prefix_pts=clock.pts[:limit], skip_head=skip_head,
    )


def _find_chunk_anchor(s0: int, prev_anchor: int, prev_end: int, clock, keyframe_pts: list[int]):
    """Resolve an internal chunk GOP anchor (>= 1 full GOP and >= 64 frames before s0)."""
    if s0 < 96 or s0 >= len(clock.pts) or not keyframe_pts:
        return None
    min_anchor = max(prev_anchor, max(getattr(clock, 'head_pts_overrides', None) or (-1,)))
    k_idx = bisect.bisect_right(keyframe_pts, clock.pts[s0]) - 1
    anchor_idx = k_idx - 1
    while anchor_idx >= 0:
        anchor_pts = keyframe_pts[anchor_idx]
        anchor_frame = bisect.bisect_left(clock.pts, anchor_pts)
        if anchor_frame >= len(clock.pts):
            anchor_frame = len(clock.pts) - 1
        if s0 - anchor_frame >= 64:
            if anchor_frame <= min_anchor:
                return None
            if prev_end - anchor_frame > max(0, prev_end - prev_anchor) // 2:
                return None
            return anchor_pts, anchor_frame
        anchor_idx -= 1
    return None


def _plan_exact_chunks(ranges: list[tuple[int, int]], clock, keyframe_pts: list[int] | None, workers: int):
    """Plan GOP-aligned parallel exact chunks; returns [(ranges, anchor_pts, anchor_frame), ...] or None."""
    if not ranges or ranges[-1][1] < 1200:
        return None
    if not keyframe_pts or len(clock.pts) < 300:
        return None
    if any(left >= right for left, right in zip(clock.pts, clock.pts[1:])):
        return None
    if workers <= 1 and not any(b[0] - a[1] >= 900 for a, b in zip(ranges, ranges[1:])):
        return None
    kf_frames = [min(len(clock.pts) - 1, bisect.bisect_left(clock.pts, kp)) for kp in keyframe_pts]
    kf_deltas = [kf_frames[i + 1] - kf_frames[i] for i in range(len(kf_frames) - 1)
                 if kf_frames[i + 1] > kf_frames[i]]
    avg_gop = max(1, round(sum(kf_deltas) / len(kf_deltas))) if kf_deltas else max(120, len(clock.pts))
    big_gap = max(900, 4 * avg_gop)

    groups: list[list[tuple[int, int]]] = [[ranges[0]]]
    for r in ranges[1:]:
        if r[0] - groups[-1][-1][1] >= big_gap:
            groups.append([r])
        else:
            groups[-1].append(r)

    def _span(g, is_first: bool) -> int:
        return g[-1][1] if is_first else (g[-1][1] - g[0][0]) + avg_gop

    total_span = sum(_span(g, i == 0) for i, g in enumerate(groups))
    blocked: set[int] = set()
    while len(groups) < workers and total_span >= 1800:
        cands = [i for i, g in enumerate(groups) if id(g) not in blocked]
        if not cands:
            break
        best_i = max(cands, key=lambda idx: _span(groups[idx], idx == 0))
        g = groups[best_i]
        best_span = _span(g, best_i == 0)
        min_side = max(256, avg_gop)
        if best_span < max(600, min_side * 2):
            blocked.add(id(g))
            continue
        d_start = 0 if best_i == 0 else g[0][0]
        d_end = g[-1][1]
        ideal = max(600, total_span // workers)
        target = d_start + (ideal if best_span >= 2 * ideal else best_span // 2)
        if best_i == 0:
            base_anchor = 0
        else:
            base_res = _find_chunk_anchor(g[0][0], -1, g[0][0], clock, keyframe_pts)
            base_anchor = base_res[1] if base_res is not None else max(0, g[0][0] - avg_gop * 2)

        split_pair = None
        bound_tol = max(avg_gop * 2, best_span // 6)
        best_bi = None
        best_dist = bound_tol + 1
        for bi in range(1, len(g)):
            s0 = g[bi][0]
            dist = abs(s0 - target)
            if dist > bound_tol or dist >= best_dist:
                continue
            if g[bi - 1][1] - d_start < min_side or d_end - s0 < min_side:
                continue
            if _find_chunk_anchor(s0, base_anchor, g[bi - 1][1], clock, keyframe_pts) is None:
                continue
            best_bi = bi
            best_dist = dist
        if best_bi is not None:
            split_pair = (g[:best_bi], g[best_bi:])
        else:
            big_ivs = [(ri, rs, re) for ri, (rs, re) in enumerate(g) if re - rs >= min_side * 2]
            if big_ivs:
                containing = [iv for iv in big_ivs if iv[1] + min_side <= target <= iv[2] - min_side]
                ri, rs, re = containing[0] if containing else max(big_ivs, key=lambda iv: iv[2] - iv[1])
                min_left = max(min_side, 96 + avg_gop - rs) if (best_i == 0 and ri == 0) else min_side
                if rs + min_left <= re - min_side:
                    cut = max(rs + min_left, min(re - min_side, target))
                    if _find_chunk_anchor(cut, base_anchor, cut, clock, keyframe_pts) is not None:
                        split_pair = (
                            g[:ri] + [(rs, cut)],
                            [(cut, re)] + g[ri + 1:],
                        )
        if split_pair is None:
            blocked.add(id(g))
            continue
        groups[best_i : best_i + 1] = [split_pair[0], split_pair[1]]
        total_span = sum(_span(grp, idx == 0) for idx, grp in enumerate(groups))

    max_chunks = max(workers * 4, 16)
    while len(groups) > max_chunks:
        merge_i = min(
            range(len(groups) - 1),
            key=lambda i: (groups[i + 1][0][0] - groups[i][-1][1], groups[i + 1][-1][1] - groups[i][0][0]),
        )
        groups[merge_i] = groups[merge_i] + groups[merge_i + 1]
        del groups[merge_i + 1]

    planned: list[tuple[list[tuple[int, int]], int | None, int]] = [(list(groups[0]), None, 0)]
    for grp in groups[1:]:
        prev_grp, _, prev_anchor = planned[-1]
        prev_end = prev_grp[-1][1]
        anc = _find_chunk_anchor(grp[0][0], prev_anchor, prev_end, clock, keyframe_pts)
        if anc is None:
            prev_grp.extend(grp)
        else:
            planned.append((list(grp), anc[0], anc[1]))
    if len(planned) < 2:
        return None
    lead = _resolve_hook("_find_leading_anchor", _find_leading_anchor, _ORIG_FIND_LEADING_ANCHOR)(
        planned[0][0][0][0], clock, keyframe_pts,
    )
    if lead is not None and lead[1] < planned[1][2]:
        planned[0] = (planned[0][0], lead[0], lead[1])
    return planned


_ORIG_EXACT_KEYFRAME_PTS = _exact_keyframe_pts
_ORIG_FIND_LEADING_ANCHOR = _find_leading_anchor
_ORIG_MP4_EXACT_KEYFRAME_PTS = _mp4_exact_keyframe_pts
_ORIG_RUN_STREAMING_PROBE = _run_streaming_probe
