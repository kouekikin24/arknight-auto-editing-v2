# editor_session/analysis.py —— 模板/硬件画像、战斗范围解析与后台分析调度

from __future__ import annotations

from typing import Any, Callable, Iterable
import threading

import cv2

from frame_types import FRAME_TYPE_0_2X
from media_utils import protected_video_read
from source_guard import SourceGuardError, protect_source
from video_io import CMD_SET_TOTAL, CMD_SOURCE_TIMELINE
import app_core
import jitter

from .models import _ScopeAnalysisCancelled, _UNSET, _default_params, _resolve_hook
from .segments import (
    build_clip_segments,
    build_jitter_segments,
    link_jitter_segments_to_clips,
    video_size,
)


_ORIG__DEFAULT_PARAMS = _default_params
_ORIG_BUILD_CLIP_SEGMENTS = build_clip_segments
_ORIG_BUILD_JITTER_SEGMENTS = build_jitter_segments
_ORIG_PROTECT_SOURCE = protect_source
_ORIG_VIDEO_SIZE = video_size


def _format_perf(st: dict[str, Any]) -> str:
    stage = "模板与回正同步分析" if st.get("jitter_inline") else "端到端"
    text = (
        f"{stage} {st.get('ms_per_frame', 0):.3f} ms/帧 | "
        f"匹配 {st.get('match_ms_per_frame', 0):.3f} ms/帧 | "
        f"静止帧跳过 {st.get('skip_ratio', 0) * 100:.0f}%"
    )
    if st.get("jitter_inline"):
        text += f" | 共 {st.get('seconds', 0):.1f} 秒"
    return text


class _AnalysisMixin:
    """视频分析管线与战斗范围工作线程混入。"""

    def _proc_res_for_video(self, params: dict[str, Any] | None = None) -> tuple[int, int]:
        p = self._get_params(params)
        proc_res = list(p["proc_res"])
        if not self.video_path:
            return (int(proc_res[0]), int(proc_res[1]))
        cap_tmp = None
        try:
            cap_tmp = cv2.VideoCapture(self.video_path)
            ret, f = cap_tmp.read()
            if ret and f is not None and proc_res[1] == 225:
                h, ww = f.shape[:2]
                if ww > 0 and not (proc_res[0] == 400 and app_core.is_standard_16x9((ww, h))):
                    proc_res[1] = int(proc_res[0] * h / ww)
        except (cv2.error, OSError, ValueError, TypeError, ZeroDivisionError) as exc:
            app_core.warn(f"读取视频比例失败，沿用默认分析分辨率: {exc}", "preview")
        finally:
            if cap_tmp is not None:
                cap_tmp.release()
        return (int(proc_res[0]), int(proc_res[1]))

    def get_templates(self, proc_res: tuple[int, int]):
        key = (int(proc_res[0]), int(proc_res[1]))
        with self._state_lock:
            cached = self._template_cache.get(key)
        if cached is None:
            import analyzer
            loaded_tpl = analyzer.load_templates(key)
            with self._state_lock:
                cached = self._template_cache.get(key)
                if cached is None:
                    cached = loaded_tpl
                    self._template_cache[key] = cached
        return cached

    def ensure_profile(self, force: bool = False, ffmpeg_path: Any = _UNSET):
        import gpu_caps

        if ffmpeg_path is _UNSET:
            if threading.current_thread() is threading.main_thread():
                ffmpeg_path = self._get_params().get("ffmpeg_path")
            else:
                ffmpeg_path = _resolve_hook("_default_params", _default_params, _ORIG__DEFAULT_PARAMS, "editor_session.models")().get("ffmpeg_path")
        try:
            prof = gpu_caps.detect(ffmpeg_path, force=force)
            with self._state_lock:
                self.profile = prof
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            app_core.error(f"硬件探测失败: {exc}", "preview")
        with self._state_lock:
            return self.profile

    def perf_text(self) -> str:
        import matcher
        import pipeline

        with self._state_lock:
            st = dict(self._last_stats)
        if not st:
            return "性能：尚未分析"
        dec = pipeline.decode_backend_label(st.get("decode_backend", "?"))
        mb = matcher.backend_label(st.get("match_backend", "?"))
        return f"性能：{dec} + {mb} | {_format_perf(st)}"

    def _discard_scope_analysis(self) -> None:
        with self._state_lock:
            self._analyzed_source_sha256 = None
            self._scope_ranges = None
            if self._analysis_cancel is not None:
                self._analysis_cancel.set()
                self._analysis_cancel = None
            if self._scope_analysis_cancel is not None:
                self._scope_analysis_cancel.set()
                self._scope_analysis_cancel = None

    def cancel_analysis(self) -> bool:
        with self._state_lock:
            if self._analysis_cancel is None and self._scope_analysis_cancel is None:
                return False
            self._discard_scope_analysis()
            video_gen, analysis_gen = self._video_gen, self._analysis_gen
            closing = self._closing
            if not closing:
                self._preview_error_msg = "分析已取消"
        if not closing:
            self._emit("on_preview_error", "分析已取消")
            self._emit("on_analysis_cancelled")
            # 工作线程可能已把提交排入主线程队列，取消后不会再进入其异常分支。
            self._run_on_main(lambda: self._restore_base_track(video_gen, analysis_gen))
        return True

    def _run_analysis_core(
        self,
        source: str,
        scope_path: str | None,
        fps: float,
        p: dict[str, Any],
        proc_res: tuple[int, int],
        cancel: threading.Event,
        is_current: Callable[[], bool],
        emit_current: Callable[..., None] | None = None,
    ) -> tuple[Any, ...]:
        from battle_scope import read_bound_scope
        import pipeline

        def check_cancelled() -> None:
            if self._closing or cancel.is_set():
                raise _ScopeAnalysisCancelled()

        def warn_ui(title: str, msg: str) -> None:
            if emit_current is not None:
                emit_current("on_warning", title, msg)
            elif is_current():
                self._emit("on_warning", title, msg)

        check_cancelled()
        try:
            digest, ranges = read_bound_scope(scope_path, source) if scope_path else (None, None)
        except OSError as exc:
            raise ValueError(f"无法读取战斗范围文件或原录像：{exc}") from exc
        check_cancelled()

        ffmpeg_path = p.get("ffmpeg_path")
        profile = None if scope_path else self.ensure_profile(ffmpeg_path=ffmpeg_path)
        configs, loaded = self.get_templates(proc_res)
        if loaded == 0 and not scope_path:
            warn_ui("模板缺失", "未找到可用模板，将标记所有帧为普通帧。")

        _video_wh = _resolve_hook("video_size", video_size, _ORIG_VIDEO_SIZE, "editor_session.segments")(source)
        _scale_msg = None
        try:
            _tpl_source_res = None
            for _entries in configs.values():
                if _entries:
                    _tpl_source_res = _entries[0].get("source_res")
                    break
            _scale_msg = app_core.video_scale_warning(_video_wh, _tpl_source_res)
        except (TypeError, ValueError, KeyError, IndexError) as _scale_exc:
            app_core.error(f"比例检查失败（不影响分析）：{_scale_exc}", "preview")
        if _scale_msg:
            app_core.warn(_scale_msg, "preview")
            warn_ui("素材比例与模板不一致", _scale_msg)

        decode_backend = pipeline.DECODE_BACKEND_FFMPEG_SW if scope_path else p.get("decode_backend", "auto")
        backend_note = ""
        try:
            backend_key = pipeline.normalize_decode_backend(decode_backend)
        except ValueError as norm_exc:
            backend_key = pipeline.DECODE_BACKEND_AUTO
            backend_note = f"（设置无效，已回退自动选择：{norm_exc}）"

        _will_auto_16x9 = (
            not scope_path
            and tuple(proc_res) == (400, 225)
            and bool(configs.get("pause"))
            and app_core.is_standard_16x9(_video_wh)
        )
        fallback_reason = ""
        if not scope_path and _video_wh is not None and not app_core.is_standard_16x9(_video_wh):
            fallback_reason = (
                f"素材尺寸 {_video_wh[0]}×{_video_wh[1]} 非标准 16:9"
                f"（分析尺寸 {proc_res[0]}×{proc_res[1]}），已回退旧字母判定"
            )
            app_core.warn(fallback_reason, "preview")
        elif not scope_path and tuple(proc_res) != (400, 225):
            fallback_reason = f"分析尺寸 {proc_res[0]}×{proc_res[1]} 非 400×225，已回退旧字母判定"

        if _will_auto_16x9:
            resolved_decode = pipeline.resolve_area_decode_backend(
                backend_key, profile=profile, ffmpeg_path=ffmpeg_path
            )
        else:
            resolved_decode = pipeline.resolve_decode_backend(
                backend_key, profile=profile, ffmpeg_path=ffmpeg_path
            )
        decode_label = pipeline.decode_backend_label(resolved_decode) + backend_note
        return (
            digest, ranges, configs, proc_res, resolved_decode,
            decode_label, _will_auto_16x9, profile, ffmpeg_path, fallback_reason,
        )

    def start_analysis(self, params: dict[str, Any] | None = None) -> bool:
        import analyzer
        import exporter
        import matcher
        import pipeline

        if not self._source_ready_for_task():
            return False
        with self._state_lock:
            if (self._closing or self._analysis_cancel is not None
                    or self._scope_analysis_cancel is not None
                    or self._export_running or self._seg_running or not self.video_path):
                return False
            scope_path, video, source_io = (
                self.battle_scope_path, self.video_path, self._io
            )
            source_key = self._preview_source_key
            fps = self._valid_fps() or 30.0
            self._analysis_gen += 1
            analysis_gen = self._analysis_gen
            video_gen = self._video_gen
            self._preview_error_msg = None
            cancel = threading.Event()
            self._analysis_cancel = cancel
            old_thumb_cancel, old_thumb_tracker = self._detach_thumbnails_locked()
            old_wave_cancel, old_wave_tracker, wave_was_loading = self._detach_waveform_locked()
            was_playing = False
            cur_cursor = 0
            if scope_path:
                self._scope_analysis_cancel = cancel
                self._analyzed_source_sha256 = None
                self._scope_ranges = None
                self._wave_ready_path = None
                self._undo_stack.clear()
                self._redo_stack.clear()
                self._drag_start_snapshot = None
                self.states_array = self.diffs_array = None
                self.pause_segments = []
                self.speed_segments = []
                self.jitter_report = None
                self.jitter_segments = []
                self.clip_segments = []
                self.selected_pause_id = None
                self.selected_jitter_id = None
                self._skip_segs_cache = None
                self._last_stats = {}
                was_playing = self.is_playing
                cur_cursor = self.preview_cursor()

        self._stop_detached_thumbnails(old_thumb_cancel, old_thumb_tracker)
        self._stop_detached_waveform(old_wave_cancel, old_wave_tracker)
        if wave_was_loading:
            self._emit("on_waveform_updated", None)

        def is_current() -> bool:
            with self._state_lock:
                return (
                    not self._closing
                    and self._video_gen == video_gen
                    and self._analysis_gen == analysis_gen
                    and self.video_path == video
                    and self.battle_scope_path == scope_path
                    and self._analysis_cancel is cancel
                )

        def check_cancelled() -> None:
            if self._closing or cancel.is_set():
                raise _ScopeAnalysisCancelled()

        def can_deliver() -> bool:
            # 这里已在主线程。换源时必须在释放取消令牌前通知 UI 丢弃分析。
            return is_current() and (bool(scope_path) or self._preview_source_current(on_main=True))

        def _release_cancel() -> None:
            with self._state_lock:
                if self._analysis_cancel is cancel:
                    self._analysis_cancel = None
                if self._scope_analysis_cancel is cancel:
                    self._scope_analysis_cancel = None

        def _emit_current(name: str, *args: Any) -> None:
            def _deliver() -> None:
                if is_current():
                    self._emit(name, *args)

            self._run_on_main(_deliver)

        def show_failure(exc: Exception) -> None:
            _release_cancel()
            self._restore_base_track(video_gen, analysis_gen)
            err_msg = f"分析失败：\n{exc}"
            if "截断或损坏" in str(exc):
                err_msg += "\n\n请检查原录像文件是否完整，再重新加载分析。"
            elif not scope_path and not isinstance(exc, SourceGuardError):
                err_msg += "\n\n可改回「OpenCV（兼容回退）」+「cv2 直算」后重试。"
            app_core.error(err_msg, "preview")
            with self._state_lock:
                closing = self._closing
            if not closing:
                self._emit("on_analysis_failed", err_msg)

        def worker() -> None:
            dispatched = False
            try:
                check_cancelled()
                guard = (_resolve_hook("protect_source", protect_source, _ORIG_PROTECT_SOURCE)(video)
                         if scope_path else protected_video_read(video, source_key))
                with guard as source:
                    check_cancelled()
                    (
                        digest, ranges, configs, res, resolved_decode,
                        decode_label, _will_auto_16x9, profile, ffmpeg_path,
                        fallback_reason,
                    ) = self._run_analysis_core(
                        source, scope_path, fps, p, proc_res, cancel, is_current,
                        emit_current=_emit_current,
                    )
                    match_choice = p.get("match_backend", "auto")
                    check_cancelled()
                    if scope_path:
                        resolved_match = matcher.BACKEND_CPU_BATCH
                    elif _will_auto_16x9:
                        resolved_match = pipeline.resolve_auto_16x9_match_backend(match_choice)
                    else:
                        resolved_match = matcher.resolve_backend(match_choice, profile)
                    match_label = matcher.backend_label(resolved_match)

                    last_pct = -1

                    def report_progress(ratio: float) -> None:
                        nonlocal last_pct
                        check_cancelled()
                        self.touch_task_progress("analysis")
                        pct = max(last_pct, min(100, int(max(0.0, min(1.0, ratio)) * 100)))
                        if pct != last_pct:
                            last_pct = pct
                            if is_current():
                                _emit_current("on_analysis_progress", pct)

                    mark_jitter = p.get("mark_jitter") is True

                    def prog_decode(r: float) -> None:
                        report_progress(r * 0.92)

                    def prog_seg(r: float) -> None:
                        frac = (r - 0.5) * 2.0 if r >= 0.5 else r
                        report_progress(0.92 + max(0.0, min(1.0, frac)) * 0.08)

                    source_timeline = None
                    analysis_stats: dict[str, Any] = {}

                    def receive_timeline(timeline) -> None:
                        nonlocal source_timeline
                        source_timeline = timeline

                    def _on_stats(st: dict[str, Any]) -> None:
                        self.touch_task_progress("analysis")
                        analysis_stats.update(st)
                        if is_current():
                            _emit_current("on_perf_updated", dict(analysis_stats))

                    app_core.info(
                        f"开始分析：解码={pipeline.decode_backend_label(resolved_decode)} "
                        f"匹配={match_label} proc_res={res} batch={p['batch']} "
                        f"线程={p['threads']} 静止帧跳过={p.get('skip_identical', True)}",
                        "preview",
                    )
                    check_cancelled()
                    try:
                        clock_cache_key = self._pts_cache_key(video)
                        analyze_extra: dict[str, Any] = {}
                        if not scope_path:
                            analyze_extra["capture_video_clock"] = True
                            def _on_video_clock(raw_clock: dict[str, Any]) -> None:
                                if not is_current() or cancel.is_set():
                                    return
                                if clock_cache_key is None or self._pts_cache_key(video) != clock_cache_key:
                                    return
                                try:
                                    built = exporter.build_exact_clock_from_decoded(
                                        raw_clock["timescale"],
                                        raw_clock["pts"],
                                        raw_clock["durations"],
                                        raw_clock["dimensions"],
                                        truncated=bool(raw_clock.get("truncated", False)),
                                    )
                                except (ValueError, TypeError, KeyError) as clk_exc:
                                    app_core.warn(
                                        f"构建分析解码视频时钟失败（不影响分析）：{clk_exc}",
                                        "preview",
                                    )
                                    return
                                if is_current() and self._pts_cache_key(video) == clock_cache_key:
                                    self._store_exact_clock(clock_cache_key, built)

                            analyze_extra["on_video_clock"] = _on_video_clock
                        stream = None
                        jitter_fallback_note = ""
                        if mark_jitter:
                            size = pipeline._probe_video_wh(source)
                            if not size:
                                raise RuntimeError("无法获取原片尺寸，请关闭回正标记后重试")
                            jitter_fallback_note = jitter.r11_fallback_reason(size, resolved_decode)
                            if jitter_fallback_note:
                                app_core.info(jitter_fallback_note, "jitter")
                            stream = jitter.analysis_stream(size, ranges, cancel, backend=resolved_decode)
                            analyze_extra["detail_observer"] = stream
                        try:
                            states, diffs, context = analyzer.analyze_video_with_context(
                                source, configs, p["thresholds"],
                                res, p["batch"], p["threads"], prog_decode,
                                decode_backend=resolved_decode,
                                ffmpeg_path=ffmpeg_path,
                                match_backend=resolved_match,
                                skip_identical=p.get("skip_identical", True),
                                on_stats=_on_stats,
                                confirmed_battle_ranges=ranges,
                                on_source_timeline=receive_timeline if scope_path else None,
                                cancel_event=cancel,
                                **analyze_extra,
                            )
                        finally:
                            if stream is not None:
                                stream.close()
                        check_cancelled()
                        pauses, speeds = analyzer.build_segments(
                            states, diffs, source, res, p["compare"], fps, prog_seg,
                            analysis_context=context, cancel_event=cancel,
                        )
                        used_ctx = analyzer.analysis_context_skips_second_scan(
                            context, pauses, len(states)
                        )
                    except (_ScopeAnalysisCancelled, analyzer.AnalysisCancelled):
                        raise
                    except Exception as exc:
                        raise RuntimeError(f"解码 {decode_label} / 匹配 {match_label}\n{exc}") from exc

                    check_cancelled()
                    if (scope_path or self.battle_scope_path) and (
                        source_timeline is None or len(source_timeline.pts) != len(states)
                    ):
                        raise ValueError("分析结果缺少完整的源帧时间戳")
                    jitter_report = jitter.analysis_report(stream) if stream is not None else None
                    if is_current():
                        def _commit() -> None:
                            committed = False

                            def _mark_committed() -> None:
                                nonlocal committed
                                committed = True

                            try:
                                if not can_deliver():
                                    return
                                self._finish_analysis(
                                    states, diffs, pauses, speeds,
                                    decode_label, match_label, used_ctx,
                                    digest, source_timeline, analysis_stats,
                                    commit_guard=is_current,
                                    fallback_reason=fallback_reason,
                                    cancel_token=cancel,
                                    on_state_committed=_mark_committed,
                                    scope_ranges=ranges,
                                    jitter_report=jitter_report,
                                    jitter_fallback_note=jitter_fallback_note,
                                )
                            except Exception as exc:
                                if not committed and is_current():
                                    show_failure(exc)
                            finally:
                                _release_cancel()

                        dispatched = self._run_on_main(_commit)
                    else:
                        _release_cancel()
            except (_ScopeAnalysisCancelled, analyzer.AnalysisCancelled):
                owned = is_current()
                _release_cancel()
                if owned:
                    self._run_on_main(lambda: self._restore_base_track(video_gen, analysis_gen))
                return
            except Exception as exc:
                def _fail(err: Exception = exc) -> None:
                    if can_deliver():
                        show_failure(err)
                    else:
                        _release_cancel()

                dispatched = self._run_on_main(_fail)
            finally:
                if not dispatched:
                    _release_cancel()

        try:
            p = self._get_params(params)
            proc_res = (400, 225) if scope_path else self._proc_res_for_video(p)
            self.touch_task_progress("analysis")
            if scope_path:
                self._emit_undo_changed()
                if was_playing and source_io is not None:
                    self._send_play(cur_cursor)
                self._emit("on_pause_selected", None, "")
                self._emit("on_pause_counts", [])
                self._emit("on_jitter_selected", None, "")
                self._emit("on_jitter_counts", [])
                self._emit("on_perf_updated", {})
                self._emit("on_timeline_changed")
            self._emit("on_analysis_started")
            t = threading.Thread(target=worker, daemon=True, name="analyze")
            self._track_worker(t).start()
            return True
        except Exception as exc:
            _release_cancel()
            show_failure(exc)
            return False

    def _finish_analysis(
        self,
        states,
        diffs,
        pauses: list[dict[str, Any]],
        speeds: list[dict[str, Any]],
        decode_label: str = "",
        match_label: str = "",
        used_ctx: bool = False,
        source_digest: str | None = None,
        source_timeline=None,
        analysis_stats: dict[str, Any] | None = None,
        *,
        commit_guard: Callable[[], bool] | None = None,
        fallback_reason: str = "",
        cancel_token: threading.Event | None = None,
        on_state_committed: Callable[[], None] | None = None,
        scope_ranges: Iterable[tuple[int, int]] | None = None,
        jitter_report: jitter.ScanReport | None = None,
        jitter_fallback_note: str = "",
    ) -> None:
        import matcher
        import pipeline

        if self.battle_scope_path and (source_timeline is None or len(source_timeline.pts) != len(states)):
            raise ValueError("分析结果缺少完整的源帧时间戳")

        st = dict(analysis_stats or {})
        new_total = len(states)
        for seg in pauses:
            seg.setdefault("edit_source", "auto")
        clips = _resolve_hook("build_clip_segments", build_clip_segments, _ORIG_BUILD_CLIP_SEGMENTS, "editor_session.segments")(pauses, new_total) if new_total > 0 else []
        jitters = _resolve_hook("build_jitter_segments", build_jitter_segments, _ORIG_BUILD_JITTER_SEGMENTS, "editor_session.segments")(jitter_report, new_total) if new_total > 0 else []
        link_jitter_segments_to_clips(jitters, clips)
        boundary_note = (
            "边界: 第一遍上下文（已跳过二次扫片）" if used_ctx else "边界: 回退二次扫片或无暂停"
        )
        actual_decode = (
            pipeline.decode_backend_label(st["decode_backend"])
            if st.get("decode_backend") else decode_label
        )
        actual_match = (
            matcher.backend_label(st["match_backend"])
            if st.get("match_backend") else match_label
        )
        if self.battle_scope_path:
            scope_note = "已确认的战斗范围内按按钮识别；范围外原速保留。\n"
        elif st.get("auto_16x9"):
            scope_note = "标准 16:9 单趟因果状态机自动判定。\n"
        else:
            scope_note = ""
        perf = f"\n实测：{_format_perf(st)}" if st else ""
        summary_msg = (
            f"解码后端: {actual_decode}\n"
            f"匹配后端: {actual_match}\n"
            f"{boundary_note}{perf}\n{scope_note}"
            f"识别到 {len(pauses)} 处暂停，{len(speeds)} 个变速区间。"
        )
        pauses_snap = list(pauses)
        jitters_snap = list(jitters)
        slow = [s for s in speeds if s.get("type") == FRAME_TYPE_0_2X]
        if slow:
            slow_count = sum(s["end"] - s["start"] + 1 for s in slow)
            summary_msg += f"\n其中 0.2× 共 {len(slow)} 处，{slow_count} 帧。"
        if jitter_report is not None:
            summary_msg += "\n" + jitter_report.summary()
        if jitter_fallback_note:
            summary_msg += f"\n回正提示：{jitter_fallback_note}"

        with self._state_lock:
            if self._closing or (commit_guard is not None and not commit_guard()):
                return
            self._last_stats = dict(st)
            self._scope_ranges = (
                [(int(s), int(e)) for s, e in scope_ranges]
                if scope_ranges is not None
                else None
            )
            if self.battle_scope_path:
                self._source_timeline = source_timeline
            had_no_frames = self.total_frames <= 0 and new_total > 0
            cursor_clamped = new_total > 0 and not 0 <= self.current_frame_idx < new_total
            if new_total > 0:
                self.total_frames = new_total
                self.current_frame_idx = max(0, min(self.current_frame_idx, self.total_frames - 1))
                if source_timeline is None:
                    self._send_io({"type": CMD_SET_TOTAL, "total": self.total_frames})
            self.states_array = states
            self.diffs_array = diffs
            self.pause_segments = pauses
            self.speed_segments = speeds
            self.jitter_report = jitter_report
            self.jitter_segments = jitters
            self.clip_segments = clips
            self._skip_segs_cache = None
            self.selected_pause_id = None
            self.selected_jitter_id = None
            self._undo_stack.clear()
            self._redo_stack.clear()
            self._drag_start_snapshot = None
            self.effective_decode = actual_decode
            self.effective_match = actual_match
            self.non_16x9_fallback_reason = fallback_reason
            self._analyzed_source_sha256 = source_digest
            if cancel_token is None:
                self._analysis_cancel = None
                self._scope_analysis_cancel = None
            else:
                if self._analysis_cancel is cancel_token:
                    self._analysis_cancel = None
                if self._scope_analysis_cancel is cancel_token:
                    self._scope_analysis_cancel = None
            if source_timeline is not None:
                self._send_io({"type": CMD_SOURCE_TIMELINE, "timeline": source_timeline})
            was_playing = self.is_playing
            cur_idx = max(0, min(self.preview_cursor(), max(0, self.total_frames - 1)))
            has_io = self._io is not None

        if on_state_committed is not None:
            on_state_committed()
        self._emit_undo_changed()
        if has_io:
            if was_playing:
                self._send_play(cur_idx)
            elif source_timeline is not None or cursor_clamped or had_no_frames:
                self.seek(cur_idx)
        self._emit("on_pause_selected", None, "")
        self._emit("on_pause_counts", pauses_snap)
        self._emit("on_jitter_selected", None, "")
        self._emit("on_jitter_counts", jitters_snap)
        self._emit("on_perf_updated", st)
        self._emit("on_timeline_changed")
        self._emit("on_analysis_finished", summary_msg, {
            "decode_label": actual_decode,
            "match_label": actual_match,
            "pauses": len(pauses_snap),
            "speeds": len(speeds),
            "used_ctx": used_ctx,
            "stats": dict(st),
        })
