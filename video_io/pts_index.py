"""FFmpeg framecrc 兜底、门禁 B/C 首尾帧探针与预览 PTS 索引编排。"""

from __future__ import annotations

import contextlib
from fractions import Fraction
from math import isfinite
import os
import statistics
import subprocess
import threading
from typing import Any

import cv2

import app_core
from media_utils import CombinedCancelEvent, mp4_display_tail_ticks

from .common import (
    PreviewPtsIndex,
    _NO_TIMESTAMP,
    _NO_WINDOW,
    _hit_matches_frame,
    _normalize_ffmpeg_arg,
    _resolve_hook,
)
from .container_fast import (
    _MKV_FAST_EXTS,
    _MP4_FAST_EXTS,
    _MP4_TRACK_DUR_EXTS,
    _fast_parse_mkv_pts_index,
    _fast_parse_mp4_pts_index,
    _read_mp4_track_duration_sec,
)

def _probe_fresh_frame0_ms(path: str | None) -> float | None:
    """打开全新未 set 的 VideoCapture 直接 grab 第 0 帧取 POS_MSEC，防 .ts/.m2ts set(0) 跳 GOP 毒化。"""
    if not path or not os.path.isfile(path):
        return None
    cap = None
    try:
        cap = cv2.VideoCapture(path)
        if cap is None or not cap.isOpened():
            return None
        if not cap.grab():
            return None
        m0 = cap.get(cv2.CAP_PROP_POS_MSEC)
        return float(m0) if isfinite(m0) else None
    except (cv2.error, OSError, RuntimeError) as exc:
        app_core.warn(f"探测首帧时间戳失败: {exc}", "video_io")
        return None
    finally:
        if cap is not None:
            try:
                cap.release()
            except (cv2.error, OSError, RuntimeError) as exc:
                app_core.warn(f"释放首帧探测句柄失败: {exc}", "video_io")


_TAIL_CHECK_EXTS = frozenset({".mp4", ".m4v", ".mov", ".mkv", ".webm"})


class _ProcGroup:
    """Thread-safe Popen-like proxy managing concurrent probe subprocesses."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._procs: list[Any] = []
        self._closed_action: str | None = None

    @staticmethod
    def _stop_proc(proc: Any, action: str) -> None:
        if proc.poll() is not None:
            return
        try:
            if action == "kill":
                proc.kill()
            else:
                proc.terminate()
        except (OSError, subprocess.SubprocessError) as exc:
            verb = "强杀" if action == "kill" else "终止"
            app_core.warn(f"{verb} PTS 索引子进程异常: {exc}", "video_io")

    def make_setter(self):
        slot: list[Any] = [None]

        def _set(proc) -> None:
            with self._lock:
                old = slot[0]
                if old is not None:
                    self._procs = [p for p in self._procs if p is not old]
                slot[0] = proc
                if proc is not None:
                    self._procs.append(proc)
                action = self._closed_action
            if proc is not None and action is not None:
                self._stop_proc(proc, action)

        return _set

    def poll(self):
        with self._lock:
            for p in self._procs:
                if p.poll() is None:
                    return None
        return 0

    def terminate(self) -> None:
        with self._lock:
            if self._closed_action != "kill":
                self._closed_action = "terminate"
            procs = list(self._procs)
        for p in procs:
            self._stop_proc(p, "terminate")

    def kill(self) -> None:
        with self._lock:
            self._closed_action = "kill"
            procs = list(self._procs)
        for p in procs:
            self._stop_proc(p, "kill")


def _parse_framecrc_tb_ms(raw: bytes) -> tuple[float | None, str | None]:
    tb_str = raw.split(b":", 1)[1].decode("ascii", "replace").strip()
    try:
        tb = Fraction(tb_str)
        if tb <= 0:
            return None, f"非正 time_base ({tb_str})"
        tb_ms = float(tb) * 1000.0
    except (ValueError, ZeroDivisionError, OverflowError):
        return None, f"无效 time_base ({tb_str})"
    if not isfinite(tb_ms) or tb_ms <= 0.0:
        return None, f"非法 time_base_ms ({tb_str})"
    return tb_ms, None


def _run_framecrc_proc(
    cmd: list[str],
    on_line,
    *,
    cancel_event: threading.Event | None = None,
    proc_lock: threading.Lock | None = None,
    on_proc=None,
    timeout_s: float | None = None,
    warn_prefix: str = "预览 PTS 索引",
) -> bool:
    proc = None
    lock_ctx = proc_lock if proc_lock is not None else contextlib.nullcontext()
    try:
        with lock_ctx:
            if cancel_event is not None and cancel_event.is_set():
                return False
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=_NO_WINDOW,
            )
            if on_proc is not None:
                on_proc(proc)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        app_core.warn(f"启动 ffmpeg {warn_prefix}失败，降级原逻辑: {exc}", "video_io")
        return False

    timed_out = threading.Event()
    bad_reason: str | None = None
    try:
        timer: threading.Timer | None = None
        if timeout_s is not None and timeout_s > 0.0:
            def _kill_on_timeout() -> None:
                timed_out.set()
                with lock_ctx:
                    if proc is not None and proc.poll() is None:
                        try:
                            proc.kill()
                        except (OSError, subprocess.SubprocessError) as exc:
                            app_core.warn(f"{warn_prefix}超时终止失败: {exc}", "video_io")

            timer = threading.Timer(timeout_s, _kill_on_timeout)
            timer.daemon = True
            timer.start()

        stdout = proc.stdout
        if stdout is None:
            bad_reason = "ffmpeg stdout 管道为空"
        else:
            for raw in stdout:
                if cancel_event is not None and cancel_event.is_set():
                    return False
                reason = on_line(raw)
                if reason is not None:
                    bad_reason = reason
                    break
        if cancel_event is not None and cancel_event.is_set():
            return False
        if bad_reason is not None:
            app_core.warn(f"{warn_prefix}构建异常，降级原逻辑: {bad_reason}", "video_io")
            return False
        if timed_out.is_set():
            app_core.warn(f"{warn_prefix}子进程超时，降级原逻辑", "video_io")
            return False
        rc = proc.wait()
        if cancel_event is not None and cancel_event.is_set():
            return False
        if timed_out.is_set():
            app_core.warn(f"{warn_prefix}子进程超时，降级原逻辑", "video_io")
            return False
        if rc != 0:
            app_core.warn(f"{warn_prefix}命令退出异常 (rc={rc})，降级原逻辑", "video_io")
            return False
        return True
    except (OSError, subprocess.SubprocessError) as exc:
        if cancel_event is not None and cancel_event.is_set():
            return False
        app_core.warn(f"{warn_prefix}读取/子进程异常，降级原逻辑: {exc}", "video_io")
        return False
    finally:
        if timer is not None:
            timer.cancel()
        with lock_ctx:
            if on_proc is not None:
                on_proc(None)
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except (OSError, ValueError) as exc:
                app_core.warn(f"关闭 {warn_prefix} stdout 失败: {exc}", "video_io")
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=0.5)
            except (OSError, subprocess.SubprocessError):
                if proc.poll() is None:
                    try:
                        proc.kill()
                        proc.wait(timeout=0.5)
                    except (OSError, subprocess.SubprocessError) as exc:
                        app_core.warn(f"清理 {warn_prefix}子进程失败: {exc}", "video_io")
        proc.poll()


def _probe_decoded_frame0_ms(
    exe: str,
    path: str,
    *,
    cancel_event: threading.Event | None = None,
    proc_lock: threading.Lock | None = None,
    on_proc=None,
) -> float | None:
    """解码第 0 个可显示视频帧并读取其时间戳（毫秒），用于排查预滚包/首帧错位。"""
    cmd = [
        exe, "-v", "error", "-i", path, "-map", "0:v:0",
        "-frames:v", "1", "-c:v", "wrapped_avframe",
        "-enc_time_base:v", "demux", "-fps_mode:v", "passthrough",
        "-avoid_negative_ts", "disabled", "-f", "framecrc", "-",
    ]
    tb_ms: float | None = None
    dec0_pts: int | None = None

    def _on_line(raw: bytes) -> str | None:
        nonlocal tb_ms, dec0_pts
        if raw.startswith(b"#tb 0:"):
            parsed_tb, tb_err = _parse_framecrc_tb_ms(raw)
            if tb_err is not None:
                return tb_err
            tb_ms = parsed_tb
        elif raw.startswith(b"0,") and dec0_pts is None:
            fields = raw.split(b",")
            if len(fields) < 4:
                return "首帧解码 framecrc 数据行字段不足"
            pts_raw = fields[2].strip()
            if pts_raw in (b"N/A", b"n/a", b"NOPTS", b""):
                return "首帧解码缺少 PTS"
            try:
                val = int(pts_raw)
            except ValueError:
                return "首帧解码 PTS 非整数"
            if val == _NO_TIMESTAMP:
                return "首帧解码 PTS 为 AV_NOPTS_VALUE"
            dec0_pts = val
        return None

    ok = _run_framecrc_proc(
        cmd,
        _on_line,
        cancel_event=cancel_event,
        proc_lock=proc_lock,
        on_proc=on_proc,
        timeout_s=15.0,
        warn_prefix="首帧解码对齐探针",
    )
    if cancel_event is not None and cancel_event.is_set() or not ok:
        return None
    if tb_ms is None or dec0_pts is None:
        app_core.warn("首帧解码对齐探针未读取到有效首帧，降级原逻辑", "video_io")
        return None
    try:
        dec0_ms = float(dec0_pts) * tb_ms
    except OverflowError:
        return None
    return dec0_ms if isfinite(dec0_ms) else None


def _verify_fresh_cap_tail(
    cap,
    idx: PreviewPtsIndex,
    m0: float,
    has_f1: bool,
    m1: float | None,
    ext: str,
    *,
    cancel_event=None,
) -> tuple[PreviewPtsIndex | None, str | None]:
    """基于已预抓首两帧的新鲜 VideoCapture 完成 0→1 校准与尾帧可达校验。"""
    origin_off = float(m0) - idx.pts[0] * idx.time_base_ms
    if not isfinite(origin_off):
        return None, None
    cal_idx = idx.with_origin_offset(origin_off)

    if len(cal_idx.pts) >= 2:
        if cancel_event is not None and cancel_event.is_set():
            return None, None
        if not has_f1:
            return None, "预览 PTS 第 0→1 帧顺抓失败，降级原逻辑"
        if m1 is None or not isfinite(m1) or not _hit_matches_frame(cal_idx.lookup_ms(float(m1)), 1):
            return None, "预览 PTS 第 0→1 帧时间戳不对齐，降级原逻辑"

    if ext in _TAIL_CHECK_EXTS and len(cal_idx.pts) >= 4:
        if not _verify_cap_tail_reachable(cap, cal_idx, cancel_event=cancel_event):
            if cancel_event is None or not cancel_event.is_set():
                return None, "预览 PTS 尾帧不可达或不对齐，降级原逻辑"
            return None, None
        cal_idx = cal_idx.with_origin_offset(origin_off, tail_verified=True)
    elif (cal_idx.last_duration_ms is not None and isfinite(cal_idx.last_duration_ms)
          and cal_idx.last_duration_ms > 0):
        # 短片及 TS/AVI 等容器复用当前句柄补验尾帧并确认其后确为 EOF；验不到仍只用于导航。
        reachable = (not has_f1 and not cap.grab()) if len(cal_idx.pts) == 1 else (
            _verify_cap_tail_reachable(cap, cal_idx, cancel_event=cancel_event, require_eof=True)
        )
        if reachable:
            cal_idx = cal_idx.with_origin_offset(origin_off, tail_verified=True)
    return cal_idx, None


def _probe_fresh_cap_and_verify(
    path: str,
    idx: PreviewPtsIndex,
    *,
    cancel_event: threading.Event | None = None,
) -> PreviewPtsIndex | None:
    """打开新鲜 VideoCapture 完成第 0→1 帧对齐与非 TS 容器尾帧可达校验。"""
    cap = None
    try:
        cap = cv2.VideoCapture(path)
        if cap is None or not cap.isOpened() or not cap.grab():
            app_core.warn("预览 PTS 首帧探测失败，降级原逻辑", "video_io")
            return None
        m0 = cap.get(cv2.CAP_PROP_POS_MSEC)
        if not isfinite(m0):
            app_core.warn("预览 PTS 首帧 POS_MSEC 无效，降级原逻辑", "video_io")
            return None
        has_f1 = False
        m1: float | None = None
        if len(idx.pts) >= 2:
            if cancel_event is not None and cancel_event.is_set():
                return None
            has_f1 = bool(cap.grab())
            if has_f1:
                m1 = float(cap.get(cv2.CAP_PROP_POS_MSEC))
        ext = os.path.splitext(path)[1].casefold()
        cal_idx, err = _verify_fresh_cap_tail(
            cap, idx, float(m0), has_f1, m1, ext, cancel_event=cancel_event
        )
        if err is not None:
            app_core.warn(err, "video_io")
        return cal_idx
    except (cv2.error, OSError, RuntimeError, OverflowError) as exc:
        app_core.warn(f"预览 PTS 新鲜句柄校验失败，降级原逻辑: {exc}", "video_io")
        return None
    finally:
        if cap is not None:
            try:
                cap.release()
            except (cv2.error, OSError, RuntimeError) as exc:
                app_core.warn(f"释放首帧探测句柄失败: {exc}", "video_io")


def _verify_cap_tail_reachable(
    cap,
    cal_idx: PreviewPtsIndex,
    *,
    cancel_event: threading.Event | None = None,
    require_eof: bool = False,
) -> bool:
    if not cal_idx.pts:
        return False
    last_idx = len(cal_idx.pts) - 1

    def _forward_to_tail(first_m: float, max_steps: int) -> bool:
        last_m = first_m
        reached_eof = False
        for _ in range(max_steps):
            if cancel_event is not None and cancel_event.is_set():
                return False
            if not cap.grab():
                reached_eof = True
                break
            m_next = cap.get(cv2.CAP_PROP_POS_MSEC)
            if isfinite(m_next):
                last_m = float(m_next)
        if not _hit_matches_frame(cal_idx.lookup_ms(last_m), last_idx):
            return False
        if require_eof and not reached_eof:
            return not cap.grab()
        return True

    if cancel_event is not None and cancel_event.is_set():
        return False

    if cap.set(cv2.CAP_PROP_POS_FRAMES, last_idx) and cap.grab():
        m_tail = cap.get(cv2.CAP_PROP_POS_MSEC)
        if isfinite(m_tail):
            hit_t = cal_idx.lookup_ms(float(m_tail))
            if _hit_matches_frame(hit_t, last_idx):
                if not require_eof or not cap.grab():
                    return True
                return False
            if hit_t is not None:
                hit_lo = hit_t[0] if isinstance(hit_t, tuple) else hit_t
                if 0 <= last_idx - hit_lo <= 256:
                    if _forward_to_tail(float(m_tail), min(256, (last_idx - hit_lo) + 16)):
                        return True

    for back in (8, 24, 64):
        if cancel_event is not None and cancel_event.is_set():
            return False
        pos = max(0, last_idx - back)
        if cap.set(cv2.CAP_PROP_POS_FRAMES, pos) and cap.grab():
            m_cur = cap.get(cv2.CAP_PROP_POS_MSEC)
            if not isfinite(m_cur):
                continue
            if _forward_to_tail(float(m_cur), back + 32):
                return True

    try:
        tail_ms = cal_idx.pts[last_idx] * cal_idx.time_base_ms + cal_idx.origin_offset_ms
    except OverflowError:
        return False
    if isfinite(tail_ms):
        for lead in (0.0, 200.0, 1000.0):
            if cancel_event is not None and cancel_event.is_set():
                return False
            if cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, tail_ms - lead)) and cap.grab():
                m_cur = cap.get(cv2.CAP_PROP_POS_MSEC)
                if not isfinite(m_cur):
                    continue
                if _forward_to_tail(float(m_cur), 256):
                    return True
    return False


def _finalize_preview_pts_index(
    time_base_ms: float,
    pts_tuple: tuple[int, ...],
    last_duration_ms: float | None,
    track_duration_sec: float | None,
) -> PreviewPtsIndex | None:
    if not pts_tuple:
        return None
    try:
        total_span_ms = float(pts_tuple[-1] - pts_tuple[0]) * time_base_ms
    except OverflowError:
        total_span_ms = float("inf")
    if not isfinite(total_span_ms) or total_span_ms > 1e12:
        app_core.warn(
            f"预览 PTS 索引跨度异常 ({total_span_ms}ms > 1e12ms)，降级原逻辑",
            "video_io",
        )
        return None
    # F-4 防护：缺末帧时长且首包相对零点存在正向空隙时，避免容器轨总长误含片头空隙
    if last_duration_ms is None and pts_tuple[0] > 0:
        track_duration_sec = None
    return PreviewPtsIndex(
        time_base_ms=time_base_ms,
        pts=pts_tuple,
        last_duration_ms=last_duration_ms,
        track_duration_sec=track_duration_sec,
    )


def _check_gate_b_alignment(
    idx: PreviewPtsIndex,
    dec0_ms: float | None,
    *,
    emit_warn: bool = True,
) -> bool:
    if dec0_ms is None:
        return False
    try:
        pkt0_ms = float(idx.pts[0]) * idx.time_base_ms
        head_n = min(len(idx.pts), 16)
        pos_diffs = [
            idx.pts[i + 1] - idx.pts[i]
            for i in range(head_n - 1)
            if idx.pts[i + 1] > idx.pts[i]
        ]
        if pos_diffs:
            raw_tick_ms = float(statistics.median(pos_diffs)) * idx.time_base_ms
            tick_ms = min(raw_tick_ms, 1000.0) if raw_tick_ms > 0.0 else 16.67
        else:
            tick_ms = 16.67
    except OverflowError:
        return False
    tol_ms = max(60.0, 2.5 * tick_ms)
    if not isfinite(pkt0_ms) or not isfinite(tol_ms) or abs(dec0_ms - pkt0_ms) > tol_ms:
        if emit_warn:
            app_core.warn(
                f"预览 PTS 首包与首个可显示帧不对齐 (pkt0={pkt0_ms:.1f}ms, dec0={dec0_ms:.1f}ms)，降级原逻辑",
                "video_io",
            )
        return False
    return True


def _parse_stage1_framecrc(
    exe: str,
    path: str,
    expected_total: int,
    *,
    is_real_file: bool,
    ext: str,
    cancel_event=None,
    proc_lock: threading.Lock | None = None,
    on_proc=None,
) -> PreviewPtsIndex | None:
    cmd = [exe, "-v", "error", "-i", path, "-map", "0:v:0", "-c:v", "copy", "-f", "framecrc", "-"]
    time_base_ms: float | None = None
    keep_rows: list[tuple[int, int]] = []
    discard_pts: list[tuple[int, str]] = []

    def _on_line(raw: bytes) -> str | None:
        nonlocal time_base_ms
        if raw.startswith(b"0,"):
            fields = raw.split(b",")
            if len(fields) < 4:
                return "framecrc 数据行字段不足"
            is_discard = False
            flag_label = ""
            for extra in fields[4:]:
                tok = extra.strip()
                if tok.startswith(b"F="):
                    flag_raw = tok[2:].strip()
                    try:
                        if int(flag_raw, 0) & 0x4:
                            is_discard = True
                            flag_label = flag_raw.decode("ascii", "replace")
                            break
                    except ValueError:
                        return f"存在非法帧标志 ({tok.decode('ascii', 'replace')})"
            pts_raw = fields[2].strip()
            if pts_raw in (b"N/A", b"n/a", b"NOPTS", b""):
                return f"存在无效 PTS ({pts_raw.decode('ascii', 'replace')})"
            try:
                pts_val = int(pts_raw)
            except ValueError:
                return f"存在非整数 PTS ({pts_raw.decode('ascii', 'replace')})"
            if pts_val == _NO_TIMESTAMP:
                return "存在 AV_NOPTS_VALUE"
            try:
                dur_val = max(0, int(fields[3].strip()))
            except ValueError:
                dur_val = 0
            if is_discard:
                discard_pts.append((pts_val, flag_label))
            else:
                keep_rows.append((pts_val, dur_val))
        elif raw.startswith(b"#tb 0:"):
            parsed_tb, tb_err = _parse_framecrc_tb_ms(raw)
            if tb_err is not None:
                return tb_err
            time_base_ms = parsed_tb
        return None

    ok = _run_framecrc_proc(
        cmd,
        _on_line,
        cancel_event=cancel_event,
        proc_lock=proc_lock,
        on_proc=on_proc,
        warn_prefix="预览 PTS 索引",
    )
    if cancel_event is not None and cancel_event.is_set() or not ok:
        return None

    if time_base_ms is None or (not keep_rows and not discard_pts):
        app_core.warn("预览 PTS 索引为空或缺少 #tb 0:，降级原逻辑", "video_io")
        return None

    # 门禁 A：拦截片头/片中或成片批量 AV_PKT_FLAG_DISCARD (0x4) 预滚/丢弃包；
    # 仅容忍极少数 B 帧末尾超出 edit-list 截断的 <=2 个尾包剔除后继续由门禁 B/C 验证。
    if discard_pts:
        if not keep_rows:
            app_core.warn(
                f"预览 PTS 索引构建异常，降级原逻辑: 存在丢弃/预滚视频包 (F={discard_pts[0][1]})",
                "video_io",
            )
            return None
        max_keep_pts = max(p for p, _ in keep_rows)
        bad_discards = [(p, lbl) for p, lbl in discard_pts if p <= max_keep_pts]
        if bad_discards or len(discard_pts) > 2:
            lbl = bad_discards[0][1] if bad_discards else discard_pts[0][1]
            app_core.warn(
                f"预览 PTS 索引构建异常，降级原逻辑: 存在丢弃/预滚视频包 (F={lbl})",
                "video_io",
            )
            return None

    if (
        not (is_real_file and ext in _TAIL_CHECK_EXTS)
        and expected_total > 0
        and abs(len(keep_rows) - expected_total) > max(16, int(expected_total * 0.01))
    ):
        app_core.warn(
            f"预览 PTS 索引包数 ({len(keep_rows)}) 与总帧数 ({expected_total}) 偏差过大，降级原逻辑",
            "video_io",
        )
        return None

    packet_pts, packet_duration = keep_rows[-1]
    keep_rows.sort()
    pts_tuple = tuple(p for p, _ in keep_rows)
    last_dur_ticks = keep_rows[-1][1]
    track_duration_sec: float | None = None
    if is_real_file and ext in _MP4_TRACK_DUR_EXTS:
        track_duration_sec = _read_mp4_track_duration_sec(path)
        if not discard_pts:
            try:
                last_dur_ticks = mp4_display_tail_ticks(
                    pts_tuple[0], pts_tuple[-1], last_dur_ticks, packet_pts, packet_duration,
                    (track_duration_sec or 0) * 1000 / time_base_ms, (d for _, d in keep_rows))
            except ValueError as exc:
                app_core.warn(str(exc), "video_io")
                return None
    last_duration_ms: float | None = None
    if last_dur_ticks > 0:
        try:
            dur_ms = float(last_dur_ticks) * time_base_ms
        except OverflowError:
            dur_ms = float("nan")
        if isfinite(dur_ms) and dur_ms > 0.0:
            last_duration_ms = dur_ms

    return _finalize_preview_pts_index(time_base_ms, pts_tuple, last_duration_ms, track_duration_sec)


def _build_preview_pts_index(
    path: str,
    expected_total: int,
    *,
    ffmpeg_path: str | None = None,
    cancel_event: threading.Event | None = None,
    proc_lock: threading.Lock | None = None,
    on_proc=None,
) -> PreviewPtsIndex | None:
    """无解码流式解析视频轨包级 PTS 并并发执行可显示帧与尾帧校验，任何异常严格 Fail-Closed 返回 None。"""
    if cancel_event is not None and cancel_event.is_set():
        return None
    import gpu_caps

    try:
        exe = gpu_caps.resolve_ffmpeg_path(_normalize_ffmpeg_arg(ffmpeg_path))
    except (FileNotFoundError, OSError, ValueError) as exc:
        app_core.warn(f"未找到可用 ffmpeg，预览 PTS 索引降级原逻辑: {exc}", "video_io")
        return None

    is_real_file = bool(path and os.path.isfile(path))
    ext = os.path.splitext(path)[1].casefold() if path else ""
    if not is_real_file:
        return _resolve_hook("_parse_stage1_framecrc", _parse_stage1_framecrc, _ORIG_PARSE_STAGE1_FRAMECRC)(
            exe,
            path,
            expected_total,
            is_real_file=False,
            ext=ext,
            cancel_event=cancel_event,
            proc_lock=proc_lock,
            on_proc=on_proc,
        )

    local_abort = threading.Event()
    ab_done = threading.Event()
    comb_cancel = CombinedCancelEvent(cancel_event, local_abort)
    proc_group = _ProcGroup()
    lock_ctx = proc_lock if proc_lock is not None else contextlib.nullcontext()
    if on_proc is not None:
        with lock_ctx:
            on_proc(proc_group)

    b_out: list[float | None] = [None]
    c_payload: dict[str, Any] = {"idx": None, "result": None, "warn": None}

    def _run_gate_b() -> None:
        b_out[0] = _resolve_hook("_probe_decoded_frame0_ms", _probe_decoded_frame0_ms, _ORIG_PROBE_DECODED_FRAME0_MS)(
            exe,
            path,
            cancel_event=comb_cancel,
            proc_lock=proc_lock,
            on_proc=proc_group.make_setter(),
        )

    def _run_gate_c() -> None:
        cap = None
        try:
            cap = cv2.VideoCapture(path)
            if cap is None or not cap.isOpened() or not cap.grab():
                c_payload["warn"] = "预览 PTS 首帧探测失败，降级原逻辑"
                return
            m0 = cap.get(cv2.CAP_PROP_POS_MSEC)
            if not isfinite(m0):
                c_payload["warn"] = "预览 PTS 首帧 POS_MSEC 无效，降级原逻辑"
                return
            if comb_cancel.is_set():
                return
            pre_f1 = False
            has_f1 = False
            m1: float | None = None
            if expected_total <= 0 or expected_total >= 2:
                pre_f1 = True
                has_f1 = bool(cap.grab())
                if has_f1:
                    m1 = float(cap.get(cv2.CAP_PROP_POS_MSEC))

            while not ab_done.wait(timeout=0.05):
                if comb_cancel.is_set():
                    return
            idx_ready: PreviewPtsIndex | None = c_payload["idx"]
            if idx_ready is None or comb_cancel.is_set():
                return
            if len(idx_ready.pts) >= 2 and not pre_f1:
                has_f1 = bool(cap.grab())
                if has_f1:
                    m1 = float(cap.get(cv2.CAP_PROP_POS_MSEC))
            cal_idx, warn_msg = _verify_fresh_cap_tail(
                cap,
                idx_ready,
                float(m0),
                has_f1,
                m1,
                ext,
                cancel_event=comb_cancel,
            )
            c_payload["result"] = cal_idx
            c_payload["warn"] = warn_msg
        except (cv2.error, OSError, RuntimeError, OverflowError) as exc:
            c_payload["warn"] = f"预览 PTS 新鲜句柄校验失败，降级原逻辑: {exc}"
        finally:
            if cap is not None:
                try:
                    cap.release()
                except (cv2.error, OSError, RuntimeError) as exc:
                    app_core.warn(f"释放首帧探测句柄失败: {exc}", "video_io")

    t_b = threading.Thread(target=_run_gate_b, daemon=True, name="pts-gate-b")
    t_c = threading.Thread(target=_run_gate_c, daemon=True, name="pts-gate-c")
    b_started = False
    c_started = False
    try:
        try:
            t_b.start()
            b_started = True
        except RuntimeError:
            b_started = False
        try:
            t_c.start()
            c_started = True
        except RuntimeError:
            c_started = False

        def _run_stage1_crc() -> PreviewPtsIndex | None:
            return _resolve_hook("_parse_stage1_framecrc", _parse_stage1_framecrc, _ORIG_PARSE_STAGE1_FRAMECRC)(
                exe,
                path,
                expected_total,
                is_real_file=True,
                ext=ext,
                cancel_event=comb_cancel,
                proc_lock=proc_lock,
                on_proc=proc_group.make_setter(),
            )

        idx: PreviewPtsIndex | None = None
        fast_res = None
        if ext in _MP4_FAST_EXTS:
            fast_res = _resolve_hook("_fast_parse_mp4_pts_index", _fast_parse_mp4_pts_index, _ORIG_FAST_PARSE_MP4, "video_io.container_fast")(path, expected_total, cancel_event=comb_cancel)
        elif ext in _MKV_FAST_EXTS:
            fast_res = _resolve_hook("_fast_parse_mkv_pts_index", _fast_parse_mkv_pts_index, _ORIG_FAST_PARSE_MKV, "video_io.container_fast")(path, expected_total, cancel_event=comb_cancel)
        # 能定位末帧并不意味着知道它显示多久。缺时长时复用下方的包级读取，
        # 让预览、波形和时间轴共用一份经过首尾校验的索引。
        if fast_res is not None and fast_res[2] is not None and isfinite(fast_res[2]) and fast_res[2] > 0:
            idx = _finalize_preview_pts_index(*fast_res)
        used_fast = fast_res is not None and idx is not None
        if idx is None and not comb_cancel.is_set():
            idx = _run_stage1_crc()
        if idx is None or comb_cancel.is_set():
            local_abort.set()
            ab_done.set()
            proc_group.terminate()
            return None

        if b_started:
            while t_b.is_alive():
                if comb_cancel.is_set():
                    proc_group.terminate()
                    break
                t_b.join(timeout=0.05)
            dec0_ms = b_out[0]
        else:
            dec0_ms = _resolve_hook("_probe_decoded_frame0_ms", _probe_decoded_frame0_ms, _ORIG_PROBE_DECODED_FRAME0_MS)(
                exe,
                path,
                cancel_event=comb_cancel,
                proc_lock=proc_lock,
                on_proc=proc_group.make_setter(),
            )

        if comb_cancel.is_set():
            local_abort.set()
            ab_done.set()
            return None
        if not _check_gate_b_alignment(idx, dec0_ms, emit_warn=not used_fast):
            if used_fast and dec0_ms is not None and not comb_cancel.is_set():
                idx = _run_stage1_crc()
            else:
                idx = None
            if idx is None or comb_cancel.is_set() or not _check_gate_b_alignment(idx, dec0_ms):
                local_abort.set()
                ab_done.set()
                return None

        if c_started:
            c_payload["idx"] = idx
            ab_done.set()
            while t_c.is_alive():
                if comb_cancel.is_set():
                    break
                t_c.join(timeout=0.05)
            if comb_cancel.is_set():
                return None
            if c_payload["result"] is not None:
                return c_payload["result"]
            if c_payload["warn"] is not None:
                app_core.warn(c_payload["warn"], "video_io")
            return None
        return _probe_fresh_cap_and_verify(path, idx, cancel_event=cancel_event)
    finally:
        local_abort.set()
        ab_done.set()
        proc_group.terminate()
        if b_started and t_b.is_alive():
            t_b.join(timeout=1.0)
        if c_started and t_c.is_alive():
            t_c.join(timeout=1.0)
        if (b_started and t_b.is_alive()) or (c_started and t_c.is_alive()):
            proc_group.kill()
        if on_proc is not None:
            with lock_ctx:
                on_proc(None)


_ORIG_PARSE_STAGE1_FRAMECRC = _parse_stage1_framecrc
_ORIG_PROBE_DECODED_FRAME0_MS = _probe_decoded_frame0_ms
_ORIG_FAST_PARSE_MP4 = _fast_parse_mp4_pts_index
_ORIG_FAST_PARSE_MKV = _fast_parse_mkv_pts_index
