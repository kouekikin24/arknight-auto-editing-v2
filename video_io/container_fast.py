"""纯 Python MP4 moov 与 MKV EBML 预览 PTS 快速建表（Fail-Closed）。"""

from __future__ import annotations

from fractions import Fraction
import functools
import io
from math import isfinite
import os
import struct

from media_utils import iter_mp4_boxes

_MP4_TRACK_DUR_EXTS = frozenset({".mp4", ".m4v", ".mov"})
_MP4_FAST_EXTS = _MP4_TRACK_DUR_EXTS
_MKV_FAST_EXTS = frozenset({".mkv", ".webm"})
_MAX_MP4_MOOV_BYTES = 64 * 1024 * 1024
_MAX_MKV_META_BYTES = 16 * 1024 * 1024
_MAX_FAST_SAMPLES = 10_000_000


def _read_mp4_mdhd_times(mv: memoryview, mboxes: dict[bytes, tuple[int, int]]) -> tuple[int, int] | None:
    if b"mdhd" not in mboxes:
        return None
    ms, me = mboxes[b"mdhd"]
    if me - ms < 24:
        return None
    mver = mv[ms]
    if mver == 0:
        media_scale, media_duration = struct.unpack_from(">II", mv, ms + 12)
        if media_duration == 0xFFFFFFFF:
            media_duration = 0
    elif mver == 1:
        if me - ms < 36:
            return None
        media_scale, media_duration = struct.unpack_from(">IQ", mv, ms + 20)
        if media_duration == 0xFFFFFFFFFFFFFFFF:
            media_duration = 0
    else:
        return None
    if media_scale <= 0:
        return None
    return media_scale, media_duration


def _read_mp4_tkhd_duration(mv: memoryview, tboxes: dict[bytes, tuple[int, int]]) -> int:
    if b"tkhd" not in tboxes:
        return 0
    tks, tke = tboxes[b"tkhd"]
    if tke - tks < 24:
        return 0
    tkver = mv[tks]
    if tkver == 0:
        tk_dur = struct.unpack_from(">I", mv, tks + 20)[0]
        return 0 if tk_dur == 0xFFFFFFFF else tk_dur
    if tkver == 1 and tke - tks >= 36:
        tk_dur = struct.unpack_from(">Q", mv, tks + 28)[0]
        return 0 if tk_dur == 0xFFFFFFFFFFFFFFFF else tk_dur
    return 0


def _compute_mp4_track_duration_sec(
    mv: memoryview,
    tboxes: dict[bytes, tuple[int, int]],
    movie_scale: int,
    media_scale: int,
    media_duration: int,
) -> float | None:
    tk_dur = _read_mp4_tkhd_duration(mv, tboxes)
    if tk_dur <= 0 or media_duration <= 0 or movie_scale <= 0 or media_scale <= 0:
        return None
    t_sec = float(min(Fraction(tk_dur, movie_scale), Fraction(media_duration, media_scale)))
    if isfinite(t_sec) and 0.0 < t_sec <= 1e9:
        return t_sec
    return None


def _parse_mp4_video_trak(
    mv: memoryview,
    tboxes: dict[bytes, tuple[int, int]],
    mboxes: dict[bytes, tuple[int, int]],
    movie_scale: int,
    expected_total: int,
    cancel_event=None,
) -> tuple[float, tuple[int, ...], float | None, float | None] | None:
    if b"minf" not in mboxes:
        return None
    mdhd_times = _read_mp4_mdhd_times(mv, mboxes)
    if mdhd_times is None:
        return None
    media_scale, media_duration = mdhd_times
    tb = Fraction(1, media_scale)
    time_base_ms = float(tb) * 1000.0
    if not isfinite(time_base_ms) or time_base_ms <= 0.0:
        return None

    minf_boxes = dict((t, (s, e)) for t, s, e in iter_mp4_boxes(mv, *mboxes[b"minf"]))
    if b"stbl" not in minf_boxes:
        return None
    stts_list = []
    ctts_list = []
    for t, s, e in iter_mp4_boxes(mv, *minf_boxes[b"stbl"]):
        if t == b"stts":
            stts_list.append((s, e))
        elif t == b"ctts":
            ctts_list.append((s, e))
    if len(stts_list) != 1 or len(ctts_list) > 1:
        return None

    ss, se = stts_list[0]
    if se - ss < 8 or mv[ss] != 0:
        return None
    stts_cnt = struct.unpack_from(">I", mv, ss + 4)[0]
    if 8 + stts_cnt * 8 > se - ss:
        return None
    total_samples = 0
    off = ss + 8
    entries: list[tuple[int, int]] = []
    for _ in range(stts_cnt):
        cnt, delta = struct.unpack_from(">II", mv, off)
        off += 8
        if delta >= 0x80000000:
            return None
        total_samples += cnt
        if total_samples > _MAX_FAST_SAMPLES:
            return None
        if cnt:
            entries.append((cnt, delta))
    if total_samples == 0:
        return None
    if cancel_event is not None and cancel_event.is_set():
        return None

    dts_list: list[int] = []
    dur_list: list[int] = []
    cur_dts = 0
    for cnt, delta in entries:
        if cnt == 1:
            dts_list.append(cur_dts)
            dur_list.append(delta)
            cur_dts += delta
        elif delta > 0:
            dts_list.extend(range(cur_dts, cur_dts + cnt * delta, delta))
            dur_list.extend([delta] * cnt)
            cur_dts += cnt * delta
        else:
            dts_list.extend([cur_dts] * cnt)
            dur_list.extend([0] * cnt)

    has_ctts = bool(ctts_list)
    if has_ctts:
        cs, ce = ctts_list[0]
        if ce - cs < 8:
            return None
        cver = mv[cs]
        if cver not in (0, 1):
            return None
        ctts_cnt = struct.unpack_from(">I", mv, cs + 4)[0]
        if 8 + ctts_cnt * 8 > ce - cs:
            return None
        fmt = ">II" if cver == 0 else ">Ii"
        coff = cs + 8
        pts_list: list[int] = []
        pts_append = pts_list.append
        idx = 0
        for _ in range(ctts_cnt):
            cnt, c_off = struct.unpack_from(fmt, mv, coff)
            coff += 8
            if cver == 0 and c_off >= 0x80000000:
                return None
            if idx + cnt > total_samples:
                return None
            if cnt == 1:
                pts_append(dts_list[idx] + c_off)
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
    if b"edts" in tboxes:
        edts_children = list(iter_mp4_boxes(mv, *tboxes[b"edts"]))
        if len(edts_children) != 1 or edts_children[0][0] != b"elst":
            return None
        es, ee = edts_children[0][1], edts_children[0][2]
        if ee - es < 8:
            return None
        ever = mv[es]
        if ever not in (0, 1):
            return None
        ecnt = struct.unpack_from(">I", mv, es + 4)[0]
        esz = 12 if ever == 0 else 20
        if ecnt != 1 or 8 + ecnt * esz > ee - es:
            return None
        seg_dur, med_t, r_int, r_frac = struct.unpack_from(">IiHH" if ever == 0 else ">QqHH", mv, es + 8)
        if r_int != 1 or r_frac != 0 or med_t < 0 or seg_dur <= 0:
            return None

    min_pts = min(pts_list)
    if (med_t != 0 and med_t != min_pts) or (med_t == 0 and min_pts < 0):
        return None

    if has_ctts:
        order = sorted(range(total_samples), key=pts_list.__getitem__)
        if med_t:
            pts_tuple = tuple(pts_list[i] - med_t for i in order)
        else:
            pts_tuple = tuple(pts_list[i] for i in order)
        last_sample = order[-1]
        last_dur_ticks = dur_list[last_sample]
        # stts measures decode-order intervals. A reordered VFR tail needs the
        # demuxer's packet duration. Compare mdhd in the same presentation origin.
        if any(dur_list[i] != last_dur_ticks for i in range(last_sample + 1, total_samples)):
            return None
        display_span = pts_tuple[-1] - pts_tuple[0] + last_dur_ticks
        if media_duration > 0 and display_span != media_duration:
            return None
    else:
        pts_tuple = tuple(p - med_t for p in pts_list) if med_t else tuple(pts_list)
        last_dur_ticks = dur_list[-1]

    if seg_dur is not None:
        media_span = Fraction(pts_tuple[-1] + last_dur_ticks, media_scale)
        seg_span = Fraction(seg_dur, movie_scale)
        if seg_span + Fraction(2, movie_scale) + Fraction(2, media_scale) < media_span:
            return None

    last_duration_ms: float | None = None
    if last_dur_ticks > 0:
        dur_ms = float(last_dur_ticks) * time_base_ms
        if isfinite(dur_ms) and dur_ms > 0.0:
            last_duration_ms = dur_ms

    track_duration_sec = _compute_mp4_track_duration_sec(
        mv, tboxes, movie_scale, media_scale, media_duration
    )
    return time_base_ms, pts_tuple, last_duration_ms, track_duration_sec


def _read_mp4_moov_bytes(path: str, *, allow_moof: bool = False, cancel_event=None) -> bytes | None:
    with open(path, "rb") as f:
        try:
            fsize = os.fstat(f.fileno()).st_size
        except (AttributeError, OSError, io.UnsupportedOperation):
            f.seek(0, os.SEEK_END)
            fsize = f.tell()
        pos = 0
        moov_bytes: bytes | None = None
        while pos < fsize:
            if cancel_event is not None and cancel_event.is_set():
                return None
            if pos + 8 > fsize:
                return None
            f.seek(pos)
            hdr = f.read(8)
            if len(hdr) < 8:
                return None
            size, tag = struct.unpack(">I4s", hdr)
            hsize = 8
            if size == 1:
                ext = f.read(8)
                if len(ext) < 8:
                    return None
                size = struct.unpack(">Q", ext)[0]
                hsize = 16
            elif size == 0:
                size = fsize - pos
            if size < hsize or pos + size > fsize:
                return None
            if tag == b"moof" and not allow_moof:
                return None
            if tag == b"moov":
                if moov_bytes is not None:
                    return None
                payload_size = size - hsize
                if payload_size <= 0 or payload_size > _MAX_MP4_MOOV_BYTES:
                    return None
                chunks: list[bytes] = []
                rem = payload_size
                while rem > 0:
                    if cancel_event is not None and cancel_event.is_set():
                        return None
                    part = f.read(min(rem, 4 * 1024 * 1024))
                    if not part:
                        return None
                    chunks.append(part)
                    rem -= len(part)
                moov_bytes = chunks[0] if len(chunks) == 1 else b"".join(chunks)
                if allow_moof:
                    return moov_bytes
            pos += size
    return moov_bytes


def _parse_mp4_moov_header(
    mv: memoryview, *, allow_mvex: bool = False
) -> tuple[int, list[tuple[dict[bytes, tuple[int, int]], dict[bytes, tuple[int, int]]]]] | None:
    mvhd_list: list[tuple[int, int]] = []
    traks: list[tuple[int, int]] = []
    for tag, s, e in iter_mp4_boxes(mv, 0, len(mv)):
        if tag == b"mvex" and not allow_mvex:
            return None
        if tag == b"mvhd":
            mvhd_list.append((s, e))
        elif tag == b"trak":
            traks.append((s, e))
    if len(mvhd_list) != 1 or not traks:
        return None
    ms, me = mvhd_list[0]
    if me - ms < 16:
        return None
    mver = mv[ms]
    if mver == 0:
        movie_scale = struct.unpack_from(">I", mv, ms + 12)[0]
    elif mver == 1 and me - ms >= 24:
        movie_scale = struct.unpack_from(">I", mv, ms + 20)[0]
    else:
        return None
    if movie_scale <= 0:
        return None

    video_traks = []
    for ts, te in traks:
        tboxes = dict((t, (s, e)) for t, s, e in iter_mp4_boxes(mv, ts, te))
        if b"mdia" not in tboxes:
            continue
        mboxes = dict((t, (s, e)) for t, s, e in iter_mp4_boxes(mv, *tboxes[b"mdia"]))
        if b"hdlr" not in mboxes:
            continue
        hs, he = mboxes[b"hdlr"]
        if he - hs >= 12 and bytes(mv[hs + 8 : hs + 12]) == b"vide":
            video_traks.append((tboxes, mboxes))
    return movie_scale, video_traks


def _read_mp4_track_duration_from_moov(moov: bytes | memoryview) -> float | None:
    """从 moov（完整 box 或内部载荷）读取首个视频轨时长（秒），过滤 v0/v1 未知时长哨兵后取 min(tkhd, mdhd)。"""
    try:
        mv = moov if isinstance(moov, memoryview) else memoryview(moov)
        top = list(iter_mp4_boxes(mv, 0, len(mv)))
        if len(top) == 1 and top[0][0] == b"moov":
            mv = mv[top[0][1] : top[0][2]]
        parsed = _parse_mp4_moov_header(mv, allow_mvex=True)
        if parsed is None:
            return None
        movie_scale, video_traks = parsed
        if not video_traks:
            return None
        tboxes, mboxes = video_traks[0]
        mdhd_times = _read_mp4_mdhd_times(mv, mboxes)
        if mdhd_times is None:
            return None
        media_scale, media_duration = mdhd_times
        return _compute_mp4_track_duration_sec(mv, tboxes, movie_scale, media_scale, media_duration)
    except (ValueError, struct.error, ZeroDivisionError, OverflowError):
        return None


def _read_mp4_track_duration_sec(path: str) -> float | None:
    """从 MP4/MOV/M4V 文件流读取首个视频轨时长（秒），严格过滤未知时长哨兵。"""
    try:
        moov_bytes = _read_mp4_moov_bytes(path, allow_moof=True)
        if moov_bytes is None:
            return None
        return _read_mp4_track_duration_from_moov(moov_bytes)
    except (OSError, ValueError, struct.error, ZeroDivisionError, OverflowError, MemoryError):
        return None


def _fast_parse_mp4_pts_index(
    path: str,
    expected_total: int,
    *,
    cancel_event=None,
) -> tuple[float, tuple[int, ...], float | None, float | None] | None:
    """Fail-Closed 纯 Python MP4/MOV/M4V moov 解析，任何不支持或异常一律返回 None 回退 ffmpeg。"""
    try:
        moov_bytes = _read_mp4_moov_bytes(path, allow_moof=False, cancel_event=cancel_event)
        if moov_bytes is None:
            return None
        mv = memoryview(moov_bytes)
        parsed = _parse_mp4_moov_header(mv, allow_mvex=False)
        if parsed is None:
            return None
        movie_scale, video_traks = parsed
        if len(video_traks) != 1:
            return None
        tboxes, mboxes = video_traks[0]
        return _parse_mp4_video_trak(
            mv, tboxes, mboxes, movie_scale, expected_total, cancel_event=cancel_event
        )
    except (OSError, ValueError, struct.error, ZeroDivisionError, OverflowError, MemoryError):
        return None


def _ebml_read_exact(read_fn, n: int) -> bytes | None:
    if n <= 0:
        return b""
    chunks: list[bytes] = []
    rem = n
    while rem > 0:
        part = read_fn(rem)
        if not part:
            return None
        chunks.append(part)
        rem -= len(part)
    return chunks[0] if len(chunks) == 1 else b"".join(chunks)


def _ebml_read_id(buf: bytes, pos: int, end: int) -> tuple[int | None, int]:
    if pos >= end:
        return None, pos
    b0 = buf[pos]
    if b0 == 0:
        return None, pos
    mask = 0x80
    length = 1
    while length <= 4 and not (b0 & mask):
        mask >>= 1
        length += 1
    if length > 4 or pos + length > end:
        return None, pos
    val = b0
    for i in range(1, length):
        val = (val << 8) | buf[pos + i]
    return val, pos + length


def _ebml_read_size(buf: bytes, pos: int, end: int) -> tuple[int | None, int, bool]:
    if pos >= end:
        return None, pos, False
    b0 = buf[pos]
    if b0 == 0:
        return None, pos, False
    mask = 0x80
    length = 1
    while length <= 8 and not (b0 & mask):
        mask >>= 1
        length += 1
    if length > 8 or pos + length > end:
        return None, pos, False
    first = b0 & (mask - 1)
    val = first
    all_ones = first == (mask - 1)
    for i in range(1, length):
        nb = buf[pos + i]
        if nb != 0xFF:
            all_ones = False
        val = (val << 8) | nb
    return val, pos + length, all_ones


def _ebml_read_uint_vint(buf: bytes, pos: int, end: int) -> tuple[int | None, int]:
    if pos >= end:
        return None, pos
    b0 = buf[pos]
    if b0 == 0:
        return None, pos
    mask = 0x80
    length = 1
    while length <= 8 and not (b0 & mask):
        mask >>= 1
        length += 1
    if length > 8 or pos + length > end:
        return None, pos
    val = b0 & (mask - 1)
    for i in range(1, length):
        val = (val << 8) | buf[pos + i]
    return val, pos + length


def _fast_parse_mkv_cluster(
    read_fn,
    seek_fn,
    cpos: int,
    cl_end: int,
    v_tnum: int,
    pts_list: list[int],
) -> bool:
    cur = cpos
    cl_ts: int | None = None
    saw_block = False
    seek_fn(cur, 0)
    while cur < cl_end:
        want = min(24, cl_end - cur)
        bhdr = _ebml_read_exact(read_fn, want)
        if bhdr is None:
            return False
        bid, bo = _ebml_read_id(bhdr, 0, want)
        if bid is None:
            return False
        bs, bo, bunk = _ebml_read_size(bhdr, bo, want)
        if bs is None or bunk:
            return False
        bpos = cur + bo
        if bpos + bs > cl_end:
            return False
        if bid == 0xE7:  # Cluster Timestamp
            if cl_ts is not None or saw_block or bs > 8 or bo + bs > want:
                return False
            cl_ts = int.from_bytes(bhdr[bo : bo + bs], "big") if bs > 0 else 0
        elif bid == 0xA3:  # SimpleBlock
            saw_block = True
            if cl_ts is None or bs < 4:
                return False
            tnum, to = _ebml_read_uint_vint(bhdr, bo, want)
            if tnum is None or (to - bo) + 3 > bs or to + 3 > want:
                return False
            if tnum == v_tnum:
                flags = bhdr[to + 2]
                if (flags & 0x06) or (flags & 0x08):
                    return False
                rel_ts = struct.unpack_from(">h", bhdr, to)[0]
                pts_list.append(cl_ts + rel_ts)
                if len(pts_list) > _MAX_FAST_SAMPLES:
                    return False
        elif bid == 0xA0:  # BlockGroup（仅跳过非视频 BlockGroup；视频 BlockGroup 交回 ffmpeg）
            saw_block = True
            bg_end = bpos + bs
            gcur = bpos
            seek_fn(gcur, 0)
            while gcur < bg_end:
                gwant = min(24, bg_end - gcur)
                ghdr = _ebml_read_exact(read_fn, gwant)
                if ghdr is None:
                    return False
                gid, go = _ebml_read_id(ghdr, 0, gwant)
                if gid is None:
                    return False
                gs, go, gunk = _ebml_read_size(ghdr, go, gwant)
                if gs is None or gunk or gcur + go + gs > bg_end:
                    return False
                if gid == 0xA1:
                    if gs < 4 or go + 4 > gwant:
                        return False
                    gtnum, gto = _ebml_read_uint_vint(ghdr, go, gwant)
                    if gtnum is None or (gto - go) + 3 > gs or gtnum == v_tnum:
                        return False
                gnxt = gcur + go + gs
                gskip = gnxt - (gcur + gwant)
                if gskip != 0:
                    seek_fn(gskip, 1)
                gcur = gnxt
            if gcur != bg_end:
                return False
            seek_fn(bpos + bs, 0)
            cur = bpos + bs
            continue
        elif bid not in (0xA7, 0xAB, 0x5854, 0xEC, 0xBF):
            return False
        nxt = bpos + bs
        skip = nxt - (cur + want)
        if skip != 0:
            seek_fn(skip, 1)
        cur = nxt
    return cur == cl_end


def _fast_parse_mkv_tracks(buf: bytes) -> tuple[int, int | None] | None:
    pos = 0
    end = len(buf)
    v_tnum: int | None = None
    v_defdur: int | None = None
    while pos < end:
        tid, pos = _ebml_read_id(buf, pos, end)
        if tid is None:
            return None
        ts, pos, tunk = _ebml_read_size(buf, pos, end)
        if ts is None or tunk or pos + ts > end:
            return None
        if tid == 0xAE:  # TrackEntry
            ep = pos
            eend = pos + ts
            tnum = ttype = defdur = flag_enabled = None
            has_bad = False
            while ep < eend:
                fid, ep = _ebml_read_id(buf, ep, eend)
                if fid is None:
                    return None
                fs, ep, funk = _ebml_read_size(buf, ep, eend)
                if fs is None or funk or ep + fs > eend:
                    return None
                val_slice = buf[ep : ep + fs]
                if fid == 0xD7:
                    tnum = int.from_bytes(val_slice, "big") if fs > 0 else 0
                elif fid == 0x83:
                    ttype = int.from_bytes(val_slice, "big") if fs > 0 else 0
                elif fid == 0x23E383:
                    defdur = int.from_bytes(val_slice, "big") if fs > 0 else 0
                elif fid == 0x6D80:  # ContentEncodings
                    return None
                elif fid == 0x56AA:  # CodecDelay（任一轨道非零会影响 ffmpeg 整体时间平移，Fail-Closed 回退）
                    if fs > 0 and int.from_bytes(val_slice, "big") != 0:
                        return None
                elif fid == 0x56BB:  # SeekPreRoll
                    if fs > 0 and int.from_bytes(val_slice, "big") != 0:
                        has_bad = True
                elif fid == 0x23314F:  # TrackTimestampScale (float != 1.0)
                    if fs == 4 and struct.unpack(">f", val_slice)[0] != 1.0:
                        has_bad = True
                    elif fs == 8 and struct.unpack(">d", val_slice)[0] != 1.0:
                        has_bad = True
                    elif fs not in (0, 4, 8):
                        has_bad = True
                elif fid == 0xB9:  # FlagEnabled
                    flag_enabled = int.from_bytes(val_slice, "big") if fs > 0 else 0
                ep += fs
            if ttype == 1:
                if v_tnum is not None or has_bad or tnum is None or tnum <= 0 or flag_enabled == 0:
                    return None
                v_tnum = tnum
                v_defdur = defdur
        pos += ts
    if v_tnum is None:
        return None
    return v_tnum, v_defdur


def _fast_parse_mkv_pts_index(
    path: str,
    expected_total: int,
    *,
    cancel_event=None,
) -> tuple[float, tuple[int, ...], float | None, float | None] | None:
    """Fail-Closed 纯 Python MKV/WebM 无缓冲 EBML 块头扫描，跳过帧负载，遇异常一律返回 None 回退 ffmpeg。"""
    try:
        with open(path, "rb", buffering=0) as f:
            try:
                fsize = os.fstat(f.fileno()).st_size
                fd = f.fileno()
                read_fn = functools.partial(os.read, fd)
                seek_fn = functools.partial(os.lseek, fd)
            except (AttributeError, OSError, io.UnsupportedOperation):
                f.seek(0, os.SEEK_END)
                fsize = f.tell()
                f.seek(0, os.SEEK_SET)
                read_fn = f.read
                seek_fn = f.seek
            if fsize < 16:
                return None

            hdr = _ebml_read_exact(read_fn, min(16, fsize))
            if hdr is None:
                return None
            eid, off = _ebml_read_id(hdr, 0, len(hdr))
            if eid != 0x1A45DFA3:
                return None
            esize, off, eunk = _ebml_read_size(hdr, off, len(hdr))
            if esize is None or eunk or esize > 1_048_576 or off + esize > fsize:
                return None
            seek_fn(off, 0)
            ebml_buf = _ebml_read_exact(read_fn, esize)
            if ebml_buf is None:
                return None
            ep = 0
            while ep < len(ebml_buf):
                sub_id, ep = _ebml_read_id(ebml_buf, ep, len(ebml_buf))
                if sub_id is None:
                    return None
                sub_sz, ep, sub_unk = _ebml_read_size(ebml_buf, ep, len(ebml_buf))
                if sub_sz is None or sub_unk or ep + sub_sz > len(ebml_buf):
                    return None
                if sub_id == 0x4282:
                    dtype = ebml_buf[ep : ep + sub_sz].rstrip(b"\x00").lower()
                    if dtype not in (b"matroska", b"webm"):
                        return None
                ep += sub_sz

            pos = off + esize
            seg_pos = seg_end = None
            while pos < fsize:
                seek_fn(pos, 0)
                thdr = _ebml_read_exact(read_fn, min(16, fsize - pos))
                if thdr is None:
                    return None
                tid, toff = _ebml_read_id(thdr, 0, len(thdr))
                if tid is None:
                    return None
                tsize, toff, tunk = _ebml_read_size(thdr, toff, len(thdr))
                if tsize is None or tunk or pos + toff + tsize > fsize:
                    return None
                if tid == 0x18538067:  # Segment
                    seg_pos = pos + toff
                    seg_end = seg_pos + tsize
                    break
                if tid not in (0xEC, 0xBF):
                    return None
                pos = pos + toff + tsize
            if seg_pos is None or seg_end is None:
                return None
            if seg_end < fsize:
                # 若 Segment 后面仍有非 Void/CRC-32 内容（如多段链接 MKV），Fail-Closed 回退
                tail_pos = seg_end
                while tail_pos < fsize:
                    seek_fn(tail_pos, 0)
                    thdr = _ebml_read_exact(read_fn, min(16, fsize - tail_pos))
                    if thdr is None:
                        return None
                    tid, toff = _ebml_read_id(thdr, 0, len(thdr))
                    if tid is None:
                        return None
                    tsize, toff, tunk = _ebml_read_size(thdr, toff, len(thdr))
                    if tsize is None or tunk or tail_pos + toff + tsize > fsize or tid not in (0xEC, 0xBF):
                        return None
                    tail_pos += toff + tsize

            ts_scale = 1_000_000
            saw_info = False
            saw_tracks = False
            saw_cluster = False
            v_tnum: int | None = None
            v_defdur: int | None = None
            pts_list: list[int] = []

            pos = seg_pos
            while pos < seg_end:
                seek_fn(pos, 0)
                chdr = _ebml_read_exact(read_fn, min(16, seg_end - pos))
                if chdr is None:
                    return None
                cid, coff = _ebml_read_id(chdr, 0, len(chdr))
                if cid is None:
                    return None
                csize, coff, cunk = _ebml_read_size(chdr, coff, len(chdr))
                if csize is None or cunk:
                    return None
                cpos = pos + coff
                if cpos + csize > seg_end:
                    return None
                if cid == 0x1549A966:  # Info
                    if saw_cluster or saw_info or csize > _MAX_MKV_META_BYTES:
                        return None
                    seek_fn(cpos, 0)
                    ibuf = _ebml_read_exact(read_fn, csize)
                    if ibuf is None:
                        return None
                    ip = 0
                    while ip < len(ibuf):
                        sid, ip = _ebml_read_id(ibuf, ip, len(ibuf))
                        if sid is None:
                            return None
                        ss, ip, sunk = _ebml_read_size(ibuf, ip, len(ibuf))
                        if ss is None or sunk or ip + ss > len(ibuf):
                            return None
                        if sid == 0x2AD7B1:
                            if ss < 1 or ss > 8:
                                return None
                            ts_scale = int.from_bytes(ibuf[ip : ip + ss], "big")
                            if ts_scale <= 0:
                                return None
                        ip += ss
                    saw_info = True
                elif cid == 0x1654AE6B:  # Tracks
                    if saw_cluster or saw_tracks or csize > _MAX_MKV_META_BYTES:
                        return None
                    seek_fn(cpos, 0)
                    tbuf = _ebml_read_exact(read_fn, csize)
                    if tbuf is None:
                        return None
                    parsed_tr = _fast_parse_mkv_tracks(tbuf)
                    if parsed_tr is None:
                        return None
                    v_tnum, v_defdur = parsed_tr
                    saw_tracks = True
                elif cid == 0x1F43B675:  # Cluster
                    if cancel_event is not None and cancel_event.is_set():
                        return None
                    if not saw_tracks or v_tnum is None:
                        return None
                    saw_cluster = True
                    if not _fast_parse_mkv_cluster(
                        read_fn, seek_fn, cpos, cpos + csize, v_tnum, pts_list
                    ):
                        return None
                elif cid not in (0x114D9B74, 0x1C53BB6B, 0x1043A770, 0x1254C367, 0x1941A469, 0xEC, 0xBF):
                    return None
                pos = cpos + csize
            if pos != seg_end or not pts_list or v_tnum is None:
                return None
            tb = Fraction(ts_scale, 1_000_000_000)
            time_base_ms = float(tb) * 1000.0
            if not isfinite(time_base_ms) or time_base_ms <= 0.0:
                return None
            pts_list.sort()
            pts_tuple = tuple(pts_list)
            last_duration_ms: float | None = None
            if v_defdur is not None and v_defdur > 0:
                dur_ms = float(v_defdur) / 1_000_000.0
                if isfinite(dur_ms) and dur_ms > 0.0:
                    last_duration_ms = dur_ms
            return time_base_ms, pts_tuple, last_duration_ms, None
    except (OSError, ValueError, struct.error, ZeroDivisionError, OverflowError, MemoryError):
        return None
