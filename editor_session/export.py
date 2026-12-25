# editor_session/export.py —— 整段与分段导出协调、取消控制与进度上报

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Callable
import concurrent.futures
import math
import os
import tempfile
import threading
import time
import traceback

import numpy as np

import app_core

from .models import _clock_status_pct, _resolve_hook
from .segments import (
    _export_source,
    build_valid_segments_for_export,
    copy_edit_segments,
    copy_jitter_segments,
    eta_text,
    format_export_report,
    format_segment_export_report,
)


_ORIG__CLOCK_STATUS_PCT = _clock_status_pct
_ORIG__EXPORT_SOURCE = _export_source
_ORIG_BUILD_VALID_SEGMENTS_FOR_EXPORT = build_valid_segments_for_export
_ORIG_COPY_EDIT_SEGMENTS = copy_edit_segments
_ORIG_COPY_JITTER_SEGMENTS = copy_jitter_segments
_ORIG_ETA_TEXT = eta_text
_ORIG_FORMAT_EXPORT_REPORT = format_export_report
_ORIG_FORMAT_SEGMENT_EXPORT_REPORT = format_segment_export_report


class _ExportMixin:
    """整段与分段导出调度混入。"""

    @contextmanager
    def _checked_export_source(self, video: str, source_digest: str | None):
        # 预留导出任务后不能切换视频。保护生效后核对打开时的原路径，快照可能在另一处。
        guard = _resolve_hook("_export_source", _export_source, _ORIG__EXPORT_SOURCE, "editor_session.segments")
        with guard(video, source_digest) as source:
            if source_digest is None and not self._preview_source_current():
                raise ValueError(self._SOURCE_CHANGED)
            yield source

    def _scope_export_error(self) -> str | None:
        if self.battle_scope_path:
            if self._scope_analysis_cancel is not None:
                return "本次战斗范围分析仍在进行，请等分析成功后再导出。"
            if self.states_array is None or self._analyzed_source_sha256 is None:
                return "请先对当前录像完成一次成功的战斗范围分析。"
        return None

    def _export_feedback(self, message: str, video_gen: int) -> str:
        if video_gen != self._video_gen and message == self._SOURCE_CHANGED:
            return "上次导出期间源文件发生变化，已停止该次导出，已有文件未被覆盖。"
        return message

    def _use_exact_source_export(
        self,
        ffmpeg_path: str | None,
        *,
        output_path: str | None = None,
    ) -> bool:
        with self._state_lock:
            has_scope = bool(self.battle_scope_path)
            auto_16x9 = bool((self._last_stats or {}).get("auto_16x9"))
        if has_scope:
            return True
        if not auto_16x9:
            return False
        import gpu_caps

        try:
            gpu_caps.resolve_ffmpeg_path(ffmpeg_path)
        except FileNotFoundError as exc:
            app_core.warn(f"未找到可用 ffmpeg，16:9 普通模式导出回退上游链路: {exc}", "preview")
            return False
        return True

    def cancel_export(self) -> bool:
        with self._state_lock:
            if not self._export_running:
                return False
            self._export_cancel.set()
            self.touch_task_progress("export")
        self._emit("on_export_progress", -1.0, "正在取消…")
        return True

    def cancel_segment_export(self) -> bool:
        with self._state_lock:
            if not self._seg_running:
                return False
            self._seg_cancel.set()
            self.touch_task_progress("segment_export")
        self._emit("on_segment_export_progress", -1.0, "正在取消…")
        return True

    def export_video(
        self,
        params: dict[str, Any] | None = None,
        *,
        confirm_cb: Callable[[str, str, str], bool] | None = None,
    ) -> bool:
        import analyzer
        import exporter

        if not self._source_ready_for_task():
            return False
        err_kind: str | None = None
        err_title = ""
        err_msg = ""
        with self._state_lock:
            if self._closing or self._export_running:
                return False
            if self._seg_running:
                err_kind = "on_warning"
                err_title = "导出进行中"
                err_msg = "分段导出正在进行，请先完成或取消后再启动整段导出。"
            elif not self.video_path or self.total_frames <= 0:
                err_kind = "on_error"
                err_title = "错误"
                err_msg = "请先加载视频"
            elif reason := self._scope_export_error():
                err_kind = "on_error"
                err_title = "无法导出"
                err_msg = reason
            elif self._analysis_cancel is not None or self._scope_analysis_cancel is not None:
                err_kind = "on_error"
                err_title = "无法导出"
                err_msg = "视频分析仍在进行，请等分析完成后再导出。"
            else:
                self._preview_error_msg = None
                self._export_cancel.clear()
                self._export_running = True
                self._export_gen += 1
                export_gen = self._export_gen
                self._task_progress_ts["export"] = time.monotonic()
                video = self.video_path
                fps = self._valid_fps() or 30.0
                total_frames = self.total_frames
                scope_path = self.battle_scope_path
                source_digest = self._analyzed_source_sha256 if scope_path else None
                states_arr = self.states_array
                pauses_snap, clips_snap = _resolve_hook("copy_edit_segments", copy_edit_segments, _ORIG_COPY_EDIT_SEGMENTS, "editor_session.segments")(
                    self.pause_segments, self.clip_segments
                )
                jitters_snap = _resolve_hook("copy_jitter_segments", copy_jitter_segments, _ORIG_COPY_JITTER_SEGMENTS, "editor_session.segments")(
                    self.jitter_segments
                )
                speeds_snap = [dict(s) for s in self.speed_segments]
                need_probe_unanalyzed = bool(
                    not scope_path
                    and states_arr is None
                    and not pauses_snap
                    and not clips_snap
                    and not speeds_snap
                    and not jitters_snap
                )
        if err_kind is not None:
            self._emit(err_kind, err_title, err_msg)
            return False

        def _abort_reserved(kind: str | None = None, title: str = "", msg: str = "") -> bool:
            with self._state_lock:
                if self._export_gen == export_gen:
                    self._export_running = False
                closing = self._closing
            if kind is not None and not closing:
                self._emit(kind, title, msg)
            return False

        def _preflight_cancelled() -> bool:
            with self._state_lock:
                closing = self._closing
                cancelled_pf = self._export_cancel.is_set()
                stale = self._export_gen != export_gen
                if (closing or cancelled_pf) and not stale:
                    self._export_running = False
            if closing or cancelled_pf or stale:
                if not closing and cancelled_pf and not stale:
                    self._emit("on_export_cancelled", "已取消", "已取消", "导出已取消。")
                return True
            return not self._source_ready_for_task()

        worker_started = False
        try:
            p = self._get_params(params)
            out_path = (p.get("output") or "").strip()
            if not out_path:
                return _abort_reserved("on_error", "错误", "请先设置输出路径")
            p["output"] = out_path
            use_exact = self._use_exact_source_export(p.get("ffmpeg_path"), output_path=out_path)
            if (scope_path or use_exact) and os.path.splitext(out_path)[1].casefold() != ".mp4":
                err_ext = (
                    "战斗范围导出使用 MP4，请将输出文件名改为 .mp4。"
                    if scope_path
                    else "16:9 精确导出使用 MP4，请将输出文件名改为 .mp4。"
                )
                return _abort_reserved("on_error", "无法导出", err_ext)
            try:
                exporter.check_source_output(video, out_path)
            except ValueError as exc:
                return _abort_reserved("on_error", "导出失败", str(exc))

            if not scope_path and states_arr is None and confirm_cb is not None:
                if not confirm_cb("unanalyzed", "尚未分析", "当前录像尚未执行自动模板分析，将按未裁剪原片导出。确定继续吗？"):
                    return _abort_reserved()
                if _preflight_cancelled():
                    return False
            if os.path.isfile(out_path) and confirm_cb is not None:
                if not confirm_cb("overwrite", "确认覆盖", f"输出文件已存在，是否覆盖？\n{out_path}"):
                    return _abort_reserved()
                if _preflight_cancelled():
                    return False

            if _preflight_cancelled():
                return False
            out_dir = os.path.dirname(os.path.abspath(out_path))
            if out_dir:
                try:
                    os.makedirs(out_dir, exist_ok=True)
                except OSError as exc:
                    return _abort_reserved("on_error", "错误", f"无法创建输出目录：\n{out_dir}\n{exc}")

            states = (
                states_arr if states_arr is not None
                else np.zeros(total_frames, dtype=np.int8)
            )
            try:
                del_kw: dict[str, Any] = {"cut_02": p.get("cut_02", False)}
                if any(s.get("mode") == "cut" for s in jitters_snap):
                    del_kw["jitter_segments"] = jitters_snap
                to_del = analyzer.build_delete_set(
                    total_frames, states, pauses_snap, speeds_snap,
                    clips_snap, p["speedup_1x"], p["speedup_02"], p["speedup_02_factor"],
                    **del_kw,
                )
            except (ValueError, IndexError) as exc:
                return _abort_reserved("on_error", "无法生成剪辑清单", str(exc))

            if _preflight_cancelled():
                return False

            self._pause_io_for_export()
            self._export_t0 = time.perf_counter()
            self.touch_task_progress("export")
            self._emit("on_export_started")
            self._emit("on_export_progress", 0.0, "准备导出…")

            def finish(status: str, ok: bool, title: str, message: str, *, cancelled: bool = False) -> None:
                with self._state_lock:
                    is_latest = self._export_gen == export_gen
                    video_gen = self._video_gen
                    if is_latest:
                        self._export_running = False
                    closing = self._closing
                if closing or not is_latest:
                    return
                self._resume_io_after_export(video, ffmpeg_path=p.get("ffmpeg_path"))

                def _deliver() -> None:
                    with self._state_lock:
                        if self._closing or self._export_gen != export_gen:
                            return
                    if cancelled:
                        self._emit("on_export_cancelled", status, title, message)
                    else:
                        self._emit("on_export_finished", status, title, self._export_feedback(message, video_gen), ok)

                self._run_on_main(_deliver)

            def worker() -> None:
                encode_prog_seen = False
                clock_phase = False
                last_encode_pct: float | None = None
                prog_lock = threading.Lock()

                def _post_prog(pct: float, text: str) -> None:
                    self.touch_task_progress("export")

                    def _deliver() -> None:
                        with self._state_lock:
                            if self._closing or not self._export_running or self._export_gen != export_gen:
                                return
                        self._emit("on_export_progress", pct, text)

                    self._run_on_main(_deliver)

                def _on_status(msg: Any) -> None:
                    nonlocal clock_phase, last_encode_pct
                    text = str(msg)
                    with prog_lock:
                        if text.startswith(("读取原片显示时间", "校对原片精确时间戳")):
                            clock_phase = True
                        elif text.startswith("按源帧编码中") and encode_prog_seen:
                            clock_phase = False
                            self._export_t0 = time.perf_counter()
                            last_encode_pct = 0.0
                        elif clock_phase or (
                            not encode_prog_seen
                            and text.startswith(("按源帧编码中", "滤镜编码中", "分块编码"))
                        ):
                            clock_phase = False
                            self._export_t0 = time.perf_counter()
                        if encode_prog_seen and text.startswith("分块编码") and last_encode_pct is not None:
                            pct = last_encode_pct
                        else:
                            pct = _resolve_hook("_clock_status_pct", _clock_status_pct, _ORIG__CLOCK_STATUS_PCT, "editor_session.models")(text)
                        _post_prog(pct, text)

                def prog(ratio: float, written: int) -> None:
                    nonlocal encode_prog_seen, clock_phase, last_encode_pct
                    with prog_lock:
                        if not encode_prog_seen:
                            encode_prog_seen = True
                            if clock_phase:
                                clock_phase = False
                                self._export_t0 = time.perf_counter()
                        pct = float(ratio) * 100.0
                        last_encode_pct = pct
                        eta = _resolve_hook("eta_text", eta_text, _ORIG_ETA_TEXT, "editor_session.segments")(ratio, self._export_t0)
                        _post_prog(pct, f"写入 {int(ratio * 100)}% | {int(written)} 帧{eta}")

                report: dict[str, Any] = {}
                try:
                    if self._export_cancel.is_set():
                        raise exporter.ExportCancelled()
                    with self._checked_export_source(video, source_digest) as source:
                        if self._export_cancel.is_set():
                            raise exporter.ExportCancelled()
                        exporter.check_source_output(source, out_path)
                        to_del_eff = to_del
                        total_eff = total_frames
                        cached_clock = None
                        if use_exact:
                            cache_key = self._pts_cache_key(video)
                            kept_idx = np.flatnonzero(~np.asarray(to_del_eff, dtype=bool))
                            need_end = int(kept_idx[-1]) + 1 if kept_idx.size > 0 else 0
                            cached_clock = self._get_cached_exact_clock(cache_key, need_end)
                        _post_prog(-1.0, "核对原片完整性…")
                        checked = exporter.verify_export_source(
                            source, p.get("ffmpeg_path"), cancel_event=self._export_cancel,
                            export_audio=p.get("export_audio", True),
                            _keep_clock=cached_clock is None and os.path.splitext(out_path)[1].lower() == ".mp4",
                            heartbeat_cb=lambda: self.touch_task_progress("export"),
                        )
                        if need_probe_unanalyzed and checked.frames != total_eff:
                            total_eff = checked.frames
                            to_del_eff = np.zeros(total_eff, dtype=bool)
                            if use_exact:
                                need_end = total_eff
                                cached_clock = self._get_cached_exact_clock(cache_key, need_end)
                        self._export_t0 = time.perf_counter()
                        if use_exact:
                            with self._state_lock:
                                profile = self.profile
                        else:
                            profile = self.ensure_profile(ffmpeg_path=p.get("ffmpeg_path"))
                        extra_kw: dict[str, Any] = {"_verified_source": checked}
                        if use_exact:
                            need_audio = bool(p.get("export_audio", True))
                            if (
                                cached_clock is not None
                                and need_audio
                                and not getattr(cached_clock, "audio_probed", False)
                            ):
                                _on_status("探测音轨参数…")
                                cached_clock = exporter.ensure_exact_clock_audio(
                                    cached_clock,
                                    source,
                                    ffmpeg_path=p.get("ffmpeg_path"),
                                    cancel_event=self._export_cancel,
                                )
                                self._store_exact_clock(cache_key, cached_clock)
                            if cached_clock is not None:
                                extra_kw["source_clock"] = cached_clock
                            def _on_clock_ready(clk: Any) -> None:
                                nonlocal clock_phase
                                with prog_lock:
                                    clock_phase = False
                                    self._export_t0 = time.perf_counter()
                                self._store_exact_clock(cache_key, clk)

                            extra_kw["on_clock_ready"] = _on_clock_ready
                            eff_clock_total = (
                                min(
                                    int(total_eff),
                                    max(need_end + 1, exporter._HEAD_PTS_ANOMALY_LIMIT + 1),
                                )
                                if (total_eff is not None and total_eff > 0)
                                else total_eff
                            )
                            extra_kw["total_frames"] = eff_clock_total
                        written, total = analyzer.export_video(
                            source, out_path, to_del_eff, fps, p["quality"], prog,
                            use_gpu=p.get("export_use_gpu", False),
                            gpu_encoder=p.get("gpu_encoder", ""),
                            ffmpeg_path=p.get("ffmpeg_path"),
                            export_preset=p.get("export_preset") or None,
                            export_workers=p.get("export_workers") or None,
                            keyframe_copy=p.get("keyframe_copy", True),
                            export_audio=p.get("export_audio", True),
                            exact_source_frames=use_exact,
                            cancel_event=self._export_cancel,
                            profile=profile,
                            status_cb=_on_status,
                            report=report,
                            bitrate_mode=p.get("bitrate_mode", "quality"),
                            bitrate_mbps=p.get("bitrate_mbps"),
                            **extra_kw,
                        )
                except exporter.ExportCancelled:
                    finish("已取消", False, "已取消", "导出已取消，临时文件已清理。", cancelled=True)
                except Exception as exc:
                    app_core.error(f"导出失败：{exc}\n{traceback.format_exc()}", "preview")
                    finish("导出失败", False, "导出失败", str(exc))
                else:
                    with self._state_lock:
                        self.last_export_report = dict(report)
                    status, msg = _resolve_hook("format_export_report", format_export_report, _ORIG_FORMAT_EXPORT_REPORT, "editor_session.segments")(
                        report, p, use_exact=use_exact, total=total, written=written
                    )
                    finish(status, True, "导出完成", msg)

            try:
                t = threading.Thread(target=worker, daemon=True, name="export")
                self._track_worker(t).start()
                worker_started = True
                return True
            except RuntimeError as exc:
                finish("导出失败", False, "导出失败", f"无法启动导出任务：{exc}")
                worker_started = True
                return False
        finally:
            if not worker_started:
                with self._state_lock:
                    if self._export_gen == export_gen:
                        self._export_running = False

    def export_segments(
        self,
        params: dict[str, Any] | None = None,
        *,
        confirm_cb: Callable[[str, str, str], bool] | None = None,
    ) -> bool:
        if not self._source_ready_for_task():
            return False
        err_kind: str | None = None
        err_title = ""
        err_msg = ""
        with self._state_lock:
            if self._closing or self._seg_running:
                return False
            if self._export_running:
                err_kind = "on_warning"
                err_title = "导出进行中"
                err_msg = "整段导出正在进行，请先完成或取消后再启动分段导出。"
            elif not self.video_path or self.total_frames <= 0:
                err_kind = "on_error"
                err_title = "错误"
                err_msg = "请先加载视频"
            elif reason := self._scope_export_error():
                err_kind = "on_error"
                err_title = "无法分段导出"
                err_msg = reason
            elif self._analysis_cancel is not None or self._scope_analysis_cancel is not None:
                err_kind = "on_error"
                err_title = "无法分段导出"
                err_msg = "视频分析仍在进行，请等分析完成后再导出。"
            else:
                self._preview_error_msg = None
                self._seg_cancel.clear()
                self._seg_running = True
                self._seg_export_gen += 1
                seg_export_gen = self._seg_export_gen
                self._task_progress_ts["segment_export"] = time.monotonic()
                video = self.video_path
                fps = self._valid_fps() or 30.0
                total_frames = self.total_frames
                scope_path = self.battle_scope_path
                source_digest = self._analyzed_source_sha256 if scope_path else None
                states_arr = self.states_array
                pauses_snap, clips_snap = _resolve_hook("copy_edit_segments", copy_edit_segments, _ORIG_COPY_EDIT_SEGMENTS, "editor_session.segments")(
                    self.pause_segments, self.clip_segments
                )
                jitters_snap = _resolve_hook("copy_jitter_segments", copy_jitter_segments, _ORIG_COPY_JITTER_SEGMENTS, "editor_session.segments")(
                    self.jitter_segments
                )
                speeds_snap = [dict(s) for s in self.speed_segments]
                need_probe_unanalyzed = bool(
                    not scope_path
                    and states_arr is None
                    and not pauses_snap
                    and not clips_snap
                    and not speeds_snap
                    and not jitters_snap
                )
        if err_kind is not None:
            self._emit(err_kind, err_title, err_msg)
            return False

        def _abort_reserved(kind: str | None = None, title: str = "", msg: str = "") -> bool:
            with self._state_lock:
                if self._seg_export_gen == seg_export_gen:
                    self._seg_running = False
                closing = self._closing
            if kind is not None and not closing:
                self._emit(kind, title, msg)
            return False

        def _preflight_cancelled() -> bool:
            with self._state_lock:
                closing = self._closing
                cancelled_pf = self._seg_cancel.is_set()
                stale = self._seg_export_gen != seg_export_gen
                if (closing or cancelled_pf) and not stale:
                    self._seg_running = False
            if closing or cancelled_pf or stale:
                if not closing and cancelled_pf and not stale:
                    self._emit("on_segment_export_cancelled", "已取消", "已取消", "分段导出已取消。")
                return True
            return not self._source_ready_for_task()

        worker_launched = False
        try:
            p = self._get_params(params)
            use_exact = self._use_exact_source_export(p.get("ffmpeg_path"))
            out_path = (p.get("output") or "").strip()
            if not out_path:
                return _abort_reserved("on_error", "错误", "请先设置导出路径（用于确定分段输出目录）")

            out_root = os.path.dirname(os.path.abspath(out_path)) or os.getcwd()
            base = os.path.splitext(os.path.basename(out_path))[0] or "segments"
            out_dir = os.path.join(out_root, f"{base}_segments")

            if not scope_path and states_arr is None and confirm_cb is not None:
                if not confirm_cb("unanalyzed", "尚未分析", "当前录像尚未执行自动模板分析，将按未裁剪原片导出。确定继续吗？"):
                    return _abort_reserved()
                if _preflight_cancelled():
                    return False
            if os.path.isdir(out_dir) and confirm_cb is not None:
                try:
                    dir_non_empty = bool(os.listdir(out_dir))
                except OSError:
                    dir_non_empty = False
                if dir_non_empty and not confirm_cb(
                    "nonempty_dir", "目录非空",
                    f"分段输出目录非空，可能覆盖同名分段文件：\n{out_dir}\n\n确定继续吗？",
                ):
                    return _abort_reserved()
                if _preflight_cancelled():
                    return False

            states = (
                states_arr if states_arr is not None
                else np.zeros(total_frames, dtype=np.int8)
            )
            split = bool(p.get("split_by_speed", False))
            merge_pause = bool(p.get("merge_pause_ops", True))
            try:
                seg_fn = _resolve_hook("build_valid_segments_for_export", build_valid_segments_for_export, _ORIG_BUILD_VALID_SEGMENTS_FOR_EXPORT, "editor_session.segments")
                seg_kw: dict[str, Any] = {"cut_02": p.get("cut_02", False)}
                if any(s.get("mode") == "cut" for s in jitters_snap):
                    seg_kw["jitter_segments"] = jitters_snap
                segs = seg_fn(
                    total_frames, states, pauses_snap,
                    speeds_snap, clips_snap, split, merge_pause,
                    **seg_kw,
                )
            except (ValueError, IndexError) as exc:
                return _abort_reserved("on_error", "无法生成分段剪辑清单", str(exc))
            if not segs:
                return _abort_reserved("on_warning", "提示", "当前时间轴没有可导出的有效片段。")

            if _preflight_cancelled():
                return False

            worker_launched = True
            return self._launch_segment_export_worker(
                video, fps, source_digest, out_dir, segs, p, use_exact,
                total_frames=total_frames, seg_export_gen=seg_export_gen,
                probe_unanalyzed_total=need_probe_unanalyzed,
            )
        finally:
            if not worker_launched:
                with self._state_lock:
                    if self._seg_export_gen == seg_export_gen:
                        self._seg_running = False

    def _launch_segment_export_worker(
        self,
        video: str,
        fps: float,
        source_digest: str | None,
        out_dir: str,
        segs: list[dict[str, Any]],
        p: dict[str, Any],
        use_exact: bool,
        total_frames: int | None = None,
        seg_export_gen: int | None = None,
        probe_unanalyzed_total: bool = False,
    ) -> bool:
        import analyzer
        import exporter

        self._pause_io_for_export()
        with self._state_lock:
            self._seg_running = True
            if seg_export_gen is None:
                self._seg_export_gen += 1
                seg_export_gen = self._seg_export_gen
        self._seg_t0 = time.perf_counter()
        self.touch_task_progress("segment_export")
        self._emit("on_segment_export_started")
        self._emit("on_segment_export_progress", 0.0, "准备分段导出…")

        delivered_seq = [0]

        def _post_seg_prog(pct: float, text: str, *, seq: int | None = None) -> None:
            if self._seg_cancel.is_set():
                return
            self.touch_task_progress("segment_export")

            def _deliver() -> None:
                with self._state_lock:
                    if (
                        self._closing
                        or not self._seg_running
                        or self._seg_export_gen != seg_export_gen
                        or self._seg_cancel.is_set()
                    ):
                        return
                    if seq is not None:
                        if seq < delivered_seq[0]:
                            return
                        delivered_seq[0] = seq
                self._emit("on_segment_export_progress", pct, text)

            self._run_on_main(_deliver)

        def finish(status: str, severity: str, title: str, message: str, *, cancelled: bool = False) -> None:
            with self._state_lock:
                is_latest = self._seg_export_gen == seg_export_gen
                video_gen = self._video_gen
                if is_latest:
                    self._seg_running = False
                closing = self._closing
            if closing or not is_latest:
                return
            self._resume_io_after_export(video, ffmpeg_path=p.get("ffmpeg_path"))

            def _deliver() -> None:
                with self._state_lock:
                    if self._closing or self._seg_export_gen != seg_export_gen:
                        return
                if cancelled:
                    self._emit("on_segment_export_cancelled", status, title, message)
                else:
                    self._emit("on_segment_export_finished", status, title,
                               self._export_feedback(message, video_gen), severity)

            self._run_on_main(_deliver)

        def export_all(source: str):
            segs_eff = segs
            total_frames_eff = total_frames
            shared_clock = None
            if use_exact:
                max_end = max(int(e) + 1 for seg in segs_eff for _, e in seg["ranges"])
                cache_key = self._pts_cache_key(video)
                shared_clock = self._get_cached_exact_clock(cache_key, max_end)
            _post_seg_prog(-1.0, "核对原片完整性…")
            checked = exporter.verify_export_source(
                source, p.get("ffmpeg_path"), cancel_event=self._seg_cancel,
                export_audio=p.get("export_audio", True),
                _keep_clock=shared_clock is None,
                heartbeat_cb=lambda: self.touch_task_progress("segment_export"),
            )
            if probe_unanalyzed_total and checked.frames != total_frames_eff:
                total_frames_eff = checked.frames
                seg_label = segs[0]["label"] if segs else "normal"
                segs_eff = [{"ranges": [(0, checked.frames - 1)], "label": seg_label}]
                if use_exact:
                    max_end = checked.frames
                    shared_clock = self._get_cached_exact_clock(cache_key, max_end)
            checked.check_ranges(
                [(int(s), int(e) + 1) for seg in segs_eff for s, e in seg["ranges"]]
            )
            self._seg_t0 = time.perf_counter()
            total = len(segs_eff)
            pad = max(1, len(str(total)))
            jobs = []
            for index, seg in enumerate(segs_eff, start=1):
                stem = f"{index:0{pad}d}_{seg['label']}"
                final_path = os.path.join(out_dir, f"{stem}.mp4")
                exporter.check_source_output(video, final_path)
                exporter.check_source_output(source, final_path)
                jobs.append((seg, stem, final_path))

            seg_extra_kw: dict[str, Any] = {"_verified_source": checked}
            if use_exact:
                need_audio = bool(p.get("export_audio", True))
                if shared_clock is not None:
                    if need_audio and not getattr(shared_clock, "audio_probed", False):
                        _post_seg_prog(-1.0, "探测音轨参数…")
                        shared_clock = exporter.ensure_exact_clock_audio(
                            shared_clock,
                            source,
                            ffmpeg_path=p.get("ffmpeg_path"),
                            cancel_event=self._seg_cancel,
                        )
                        self._store_exact_clock(cache_key, shared_clock)
                else:
                    _post_seg_prog(-1.0, "读取原片显示时间…")
                    prep_fn = exporter.prepare_exact_source_clock
                    prep_kw: dict[str, Any] = {
                        "export_audio": need_audio,
                        "ffmpeg_path": p.get("ffmpeg_path"),
                        "cancel_event": self._seg_cancel,
                        "_verified_source": checked,
                    }
                    def _on_seg_status(msg: Any) -> None:
                        text = str(msg)
                        _post_seg_prog(_resolve_hook("_clock_status_pct", _clock_status_pct, _ORIG__CLOCK_STATUS_PCT, "editor_session.models")(text), text)

                    prep_kw["status_cb"] = _on_seg_status
                    eff_tot = (
                        min(
                            int(total_frames_eff),
                            max(max_end + 1, exporter._HEAD_PTS_ANOMALY_LIMIT + 1),
                        )
                        if (total_frames_eff is not None and total_frames_eff > 0)
                        else max(max_end + 1, exporter._HEAD_PTS_ANOMALY_LIMIT + 1)
                    )
                    prep_kw["total_frames"] = eff_tot
                    shared_clock = prep_fn(source, max_end, **prep_kw)
                    self._store_exact_clock(cache_key, shared_clock)
                if cache_key is not None:
                    seg_extra_kw["on_clock_ready"] = lambda clk: self._store_exact_clock(cache_key, clk)
                needs_kf_seek = any(
                    int(seg["ranges"][0][0]) >= 96
                    or any(
                        int(b[0]) - (int(a[1]) + 1) >= 900
                        for a, b in zip(seg["ranges"], seg["ranges"][1:])
                    )
                    for seg in segs_eff
                    if seg.get("ranges")
                )
                if needs_kf_seek and shared_clock is not None:
                    _post_seg_prog(-1.0, "索引关键帧…")
                    shared_kf_pts = exporter.prepare_exact_keyframes(
                        source,
                        shared_clock,
                        max_end,
                        ffmpeg_path=p.get("ffmpeg_path"),
                        cancel_event=self._seg_cancel,
                    )
                    seg_extra_kw["keyframe_pts"] = tuple(shared_kf_pts) if shared_kf_pts else ()
                self._seg_t0 = time.perf_counter()
            os.makedirs(out_dir, exist_ok=True)
            use_gpu = bool(p.get("export_use_gpu", False))
            raw_workers = p.get("export_workers")
            default_w = 1 if use_gpu else max(1, min(8, (os.cpu_count() or 2) // 2))
            if raw_workers is not None and raw_workers != "" and not isinstance(raw_workers, bool):
                try:
                    max_w = max(1, min(8, int(raw_workers)))
                except (TypeError, ValueError, OverflowError):
                    max_w = default_w
            else:
                max_w = default_w
            eff_parallel = min(max_w, max(1, len(jobs)))
            seg_inner_workers = max_w if len(jobs) == 1 else 1
            per_job_threads = (
                max(1, (os.cpu_count() or 4) // eff_parallel)
                if eff_parallel > 1
                else None
            )
            seg_call_kw = dict(seg_extra_kw)
            seg_call_kw["export_workers"] = seg_inner_workers
            if per_job_threads is not None:
                seg_call_kw["encode_threads"] = per_job_threads
            enc = p.get("gpu_encoder") or ("libx264" if not use_gpu else "自动")
            job_totals = [
                max(1, sum(int(e) - int(s) + 1 for s, e in seg["ranges"]))
                for seg, _, _ in jobs
            ]
            total_expected_frames = max(1, sum(job_totals))
            job_done_frames = [0] * total
            completed = 0
            succeeded = 0
            failures: list[tuple[str, str]] = []
            seg_reports: list[dict[str, Any]] = []
            latest_enc = [enc]
            last_sub_post = [0.0]
            prog_seq = [0]
            lock = threading.Lock()
            corrupt_err: list[BaseException] = []
            corrupt_ev = threading.Event()
            from media_utils import CombinedCancelEvent

            seg_job_cancel = CombinedCancelEvent(self._seg_cancel, corrupt_ev)

            prog_seq[0] += 1
            _post_seg_prog(
                0.0,
                f"处理 0/{total}（0/{total_expected_frames} 帧），成功 0，失败 0 | "
                f"并发 {max_w} | 编码器 {enc}",
                seq=prog_seq[0],
            )

            def export_single(job_item) -> None:
                nonlocal completed, succeeded
                job_idx, (seg, stem, final_path) = job_item
                candidate = os.path.join(staging, os.path.basename(final_path))
                if self._seg_cancel.is_set() or corrupt_ev.is_set():
                    return
                job_tot = job_totals[job_idx]
                success = False
                error_text = ""
                rep: dict[str, Any] = {}

                def _on_job_prog(frac, _done=0) -> None:
                    if self._seg_cancel.is_set():
                        return
                    self.touch_task_progress("segment_export")
                    try:
                        val = float(frac)
                    except (TypeError, ValueError):
                        return
                    if not math.isfinite(val):
                        return
                    f_clamped = max(0.0, min(1.0, val))
                    est = min(job_tot, max(0, int(round(f_clamped * job_tot))))
                    now = time.monotonic()
                    payload: tuple[float, str, int] | None = None
                    with lock:
                        if est > job_done_frames[job_idx]:
                            job_done_frames[job_idx] = est
                        if now - last_sub_post[0] >= 0.2:
                            last_sub_post[0] = now
                            prog_seq[0] += 1
                            done_frames = sum(job_done_frames)
                            ratio = 1.0 if completed >= total else min(0.999, done_frames / total_expected_frames)
                            eta = _resolve_hook("eta_text", eta_text, _ORIG_ETA_TEXT, "editor_session.segments")(ratio, self._seg_t0)
                            payload = (
                                ratio * 100.0,
                                f"处理 {completed}/{total}（{done_frames}/{total_expected_frames} 帧），"
                                f"成功 {succeeded}，失败 {completed - succeeded} | "
                                f"并发 {max_w} | 编码器 {latest_enc[0]}{eta}",
                                prog_seq[0],
                            )
                    if payload is not None:
                        _post_seg_prog(payload[0], payload[1], seq=payload[2])

                def _on_job_status(_msg: Any) -> None:
                    if not self._seg_cancel.is_set():
                        self.touch_task_progress("segment_export")

                try:
                    written, _ = analyzer.export_ranges(
                        source, candidate, seg["ranges"], fps, p["quality"],
                        progress_cb=_on_job_prog,
                        status_cb=_on_job_status,
                        use_gpu=use_gpu,
                        gpu_encoder=p.get("gpu_encoder", ""),
                        ffmpeg_path=p.get("ffmpeg_path"),
                        export_preset=p.get("export_preset") or None,
                        keyframe_copy=p.get("keyframe_copy", True),
                        export_audio=p.get("export_audio", True),
                        exact_source_frames=use_exact,
                        source_clock=shared_clock,
                        cancel_event=seg_job_cancel,
                        report=rep,
                        bitrate_mode=p.get("bitrate_mode", "quality"),
                        bitrate_mbps=p.get("bitrate_mbps"),
                        **seg_call_kw,
                    )
                    success = written == job_tot and os.path.isfile(candidate) and os.path.getsize(candidate) > 0
                    if not success:
                        error_text = "未生成有效输出文件"
                except exporter.ExportCancelled:
                    return
                except exporter.SourceCorruptError as exc:
                    with lock:
                        if not corrupt_err:
                            corrupt_err.append(exc)
                    corrupt_ev.set()
                    app_core.error(f"分段 {stem} 检测到源视频损坏，已中止全部分段导出: {exc}", "preview")
                    return
                except Exception as exc:
                    error_text = str(exc)
                    app_core.error(f"分段 {stem} 导出失败: {error_text}\n{traceback.format_exc()}", "preview")

                with lock:
                    completed += 1
                    job_done_frames[job_idx] = job_tot
                    if success:
                        succeeded += 1
                        if rep:
                            seg_reports.append(rep)
                            if rep.get("encoder"):
                                latest_enc[0] = str(rep["encoder"])
                    else:
                        failures.append((stem, error_text))
                    done_frames = sum(job_done_frames)
                    ratio = 1.0 if completed >= total else min(0.999, done_frames / total_expected_frames)
                    eta = _resolve_hook("eta_text", eta_text, _ORIG_ETA_TEXT, "editor_session.segments")(ratio, self._seg_t0)
                    show_enc = rep.get("encoder") or latest_enc[0]
                    last_sub_post[0] = time.monotonic()
                    prog_seq[0] += 1
                    done_seq = prog_seq[0]
                    done_payload = (
                        ratio * 100.0,
                        f"处理 {completed}/{total}（{done_frames}/{total_expected_frames} 帧），"
                        f"成功 {succeeded}，失败 {completed - succeeded} | "
                        f"并发 {max_w} | 编码器 {show_enc}{eta}",
                    )
                _post_seg_prog(*done_payload, seq=done_seq)

            with tempfile.TemporaryDirectory(
                dir=out_dir, prefix="aae_segments_", ignore_cleanup_errors=True
            ) as staging:
                with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as executor:
                    list(executor.map(export_single, enumerate(jobs)))
                if self._seg_cancel.is_set():
                    raise exporter.ExportCancelled()
                if corrupt_err:
                    raise corrupt_err[0]
                if succeeded != total:
                    detail = failures[0][1] if failures else "部分分段未完成"
                    raise RuntimeError(f"分段导出未完成，未替换已有文件。{detail}")
                # 所有分段先在同一文件系统中完成核验。末段发现源损坏时，前段不能覆盖原有成片。
                for index, (_, stem, final_path) in enumerate(jobs):
                    if self._seg_cancel.is_set():
                        succeeded = index
                        break
                    try:
                        os.replace(os.path.join(staging, os.path.basename(final_path)), final_path)
                    except OSError as exc:
                        raise RuntimeError(f"已发布前 {index} 段，写入 {stem} 失败：{exc}") from exc
            encs = [r.get("encoder") for r in seg_reports if r.get("encoder")]
            actual_enc = ", ".join(dict.fromkeys(encs)) if encs else enc
            return succeeded, total, failures, max_w, actual_enc, seg_reports

        def worker() -> None:
            succeeded = 0
            total = len(segs)
            try:
                if self._seg_cancel.is_set():
                    raise exporter.ExportCancelled()
                with self._checked_export_source(video, source_digest) as source:
                    if self._seg_cancel.is_set():
                        raise exporter.ExportCancelled()
                    succeeded, total, failures, max_w, enc, seg_reports = export_all(source)
            except exporter.ExportCancelled:
                finish("已取消", "info", "已取消", "分段导出已取消。", cancelled=True)
                return
            except Exception as exc:
                app_core.error(f"分段导出失败：{exc}\n{traceback.format_exc()}", "preview")
                finish("分段导出失败", "error", "分段导出失败", str(exc))
                return

            if self._seg_cancel.is_set():
                finish("已取消", "info", "已取消", f"分段导出已取消（已发布 {succeeded}/{total}）。", cancelled=True)
                return
            status, message, severity = _resolve_hook("format_segment_export_report", format_segment_export_report, _ORIG_FORMAT_SEGMENT_EXPORT_REPORT, "editor_session.segments")(
                out_dir, succeeded, total, failures, max_w, enc, seg_reports, p, use_exact=use_exact
            )
            finish(status, severity, "分段导出完成", message)

        try:
            t = threading.Thread(target=worker, daemon=True, name="seg-export")
            self._track_worker(t).start()
            return True
        except RuntimeError as exc:
            finish("分段导出失败", "error", "分段导出失败", f"无法启动分段导出任务：{exc}")
            return False
