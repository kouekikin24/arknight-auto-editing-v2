# editor_session/session.py —— EditorSession 主类装配、生命周期、回调分发与任务状态

from __future__ import annotations

from queue import Queue
from typing import Any, Callable
import contextlib
import threading
import time

from video_io import PreviewPtsIndex, VideoFileKey, VideoIOThread
import app_core
from jitter import ScanReport

from .models import MAX_UNDO_STEPS, SessionCallbacks, _default_params, _resolve_hook
from .analysis import _AnalysisMixin
from .editing import _EditingMixin
from .export import _ExportMixin
from .playback import _PlaybackMixin
from .timeline import _TimelineMixin


_ORIG__DEFAULT_PARAMS = _default_params


class EditorSession(_PlaybackMixin, _TimelineMixin, _EditingMixin, _AnalysisMixin, _ExportMixin):
    """界面无关的视频剪辑会话引擎（支持 Qt / CLI / 无头单测）。"""

    _MAX_UNDO_STEPS = MAX_UNDO_STEPS

    def __init__(
        self,
        params_provider: Callable[[], dict[str, Any]] | None = None,
        callbacks: SessionCallbacks | dict[str, Any] | None = None,
        *,
        battle_scope_path: str | None = None,
        on_io_output: Callable[[], None] | None = None,
    ) -> None:
        self._params_provider = params_provider
        self._callbacks = callbacks
        self._explicit_on_io_output = on_io_output
        self.battle_scope_path = battle_scope_path

        self.video_path: str | None = None
        self.total_frames: int = 0
        self.fps: float = 30.0
        self.current_frame_idx: int = 0
        self.source_wh: tuple[int, int] | None = None
        self._source_timeline = None
        self._scope_ranges: list[tuple[int, int]] | None = None
        self._scope_seek_target: int | None = None
        self._analyzed_source_sha256: str | None = None

        self.pause_segments: list[dict[str, Any]] = []
        self.speed_segments: list[dict[str, Any]] = []
        self.clip_segments: list[dict[str, Any]] = []
        self.jitter_report: ScanReport | None = None
        self.jitter_segments: list[dict[str, Any]] = []
        self.states_array = None
        self.diffs_array = None
        self.selected_pause_id: int | None = None
        self.selected_jitter_id: int | None = None

        self.is_playing: bool = False
        self.skip_trimmed: bool = True
        self.preview_speed: str = "1x"
        self.preview_audio_enabled: bool = True
        self.preview_audio_volume: int = 80
        self.has_audio_track: bool | None = None
        self.audio_auto_muted: bool = False
        self.canvas_wh: tuple[int, int] = (800, 450)
        self._key_hold_active: bool = False
        self._play_ended_at_eof: bool = False
        self._preview_error_msg: str | None = None
        self._preview_source_key: VideoFileKey | None = None
        self._preview_stale = False
        self._last_auto_output: str = ""
        self._suggested_output: str = ""

        self._io: VideoIOThread | None = None
        self._frame_q: Queue = Queue(maxsize=2)
        self._preview_request: int = 0
        self._checked_frame_request: int | None = None
        self._skip_segs_cache: list[tuple[int, int]] | None = None
        self._skip_cut_02 = False
        self._pts_index_cache: tuple[VideoFileKey, PreviewPtsIndex] | None = None
        self._audio_info_cache: tuple[VideoFileKey, Any] | None = None
        self._exact_clock_cache: tuple[VideoFileKey, Any] | None = None
        self._last_ffmpeg_path: str | None = None

        self._undo_stack: list[dict[str, Any]] = []
        self._redo_stack: list[dict[str, Any]] = []
        self._drag_start_snapshot: dict[str, Any] | None = None

        self.profile = None
        self._template_cache: dict[tuple[int, int], Any] = {}
        self._last_stats: dict[str, Any] = {}
        self.effective_decode: str = ""
        self.effective_match: str = ""
        self.non_16x9_fallback_reason: str = ""
        self.last_export_report: dict[str, Any] = {}

        self._closing: bool = False
        self._state_lock = threading.RLock()
        self._ui_dispatcher: Callable[[Callable[[], None]], None] | None = None
        self._load_gen: int = 0
        self._video_gen: int = 0
        self._io_swap_gen: int = 0
        self._bitrate_probe_gen: int = 0
        self._thumb_strip_complete = False
        self._thumb_gen: int = 0
        self._thumb_cancel: threading.Event | None = None
        self._thumb_tracker: Any = None
        self._wave_gen: int = 0
        self._wave_cancel: threading.Event | None = None
        self._wave_tracker: Any = None
        self._wave_loading: bool = False
        self._wave_ready_path: str | None = None
        self._analysis_gen: int = 0
        self._export_gen: int = 0
        self._seg_export_gen: int = 0
        self._analysis_cancel: threading.Event | None = None
        self._scope_analysis_cancel: threading.Event | None = None
        self._export_cancel = threading.Event()
        self._export_running: bool = False
        self._export_t0: float = 0.0
        self._seg_cancel = threading.Event()
        self._seg_running: bool = False
        self._seg_t0: float = 0.0
        self._active_workers: list[threading.Thread] = []
        self._task_progress_ts: dict[str, float] = {}

    def _emit(self, name: str, *args: Any, **kwargs: Any) -> None:
        cbs = self._callbacks
        if cbs is None:
            return
        fn = cbs.get(name) if isinstance(cbs, dict) else getattr(cbs, name, None)
        if callable(fn):
            try:
                fn(*args, **kwargs)
            except (RuntimeError, TypeError, ValueError, OSError, AttributeError) as exc:
                app_core.warn(f"会话回调 {name} 异常: {exc}", "session")

    def _handle_io_output(self) -> None:
        if self._explicit_on_io_output is not None:
            self._explicit_on_io_output()
        self._emit("on_io_output")

    def set_callbacks(self, callbacks: SessionCallbacks | dict[str, Any] | None) -> None:
        self._callbacks = callbacks

    def set_params_provider(self, provider: Callable[[], dict[str, Any]] | None) -> None:
        self._params_provider = provider

    def set_ui_dispatcher(self, dispatcher: Callable[[Callable[[], None]], None] | None) -> None:
        """设置将回调切回 UI 主线程的调度器；None 时同步直调以兼容无头测试。"""
        with self._state_lock:
            self._ui_dispatcher = dispatcher

    def _run_on_main(self, fn: Callable[[], None]) -> bool:
        with self._state_lock:
            if self._closing:
                return False
            dispatcher = self._ui_dispatcher
        if dispatcher is None:
            fn()
            return True
        try:
            dispatcher(fn)
            return True
        except RuntimeError as exc:
            app_core.warn(f"主线程调度器已失效: {exc}", "session")
            return False

    def _get_params(self, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
        merged = _resolve_hook("_default_params", _default_params, _ORIG__DEFAULT_PARAMS, "editor_session.models")()
        if callable(self._params_provider):
            raw = self._params_provider() or {}
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if k in ("thresholds", "compare") and isinstance(v, dict) and isinstance(merged.get(k), dict):
                        merged[k] = {**merged[k], **v}
                    else:
                        merged[k] = v
        if isinstance(overrides, dict):
            for k, v in overrides.items():
                if k in ("thresholds", "compare") and isinstance(v, dict) and isinstance(merged.get(k), dict):
                    merged[k] = {**merged[k], **v}
                else:
                    merged[k] = v
        return merged

    def _track_worker(self, thread: threading.Thread) -> threading.Thread:
        with self._state_lock:
            self._active_workers = [t for t in self._active_workers if t.is_alive()]
            self._active_workers.append(thread)
        return thread

    def touch_task_progress(self, task_name: str) -> None:
        with self._state_lock:
            self._task_progress_ts[task_name] = time.monotonic()

    def is_task_active(self, task_name: str) -> bool:
        with self._state_lock:
            if task_name == "analysis":
                return self._analysis_cancel is not None or self._scope_analysis_cancel is not None
            if task_name == "export":
                return self._export_running
            if task_name == "segment_export":
                return self._seg_running
            return False

    def is_task_cancelling(self, task_name: str) -> bool:
        with self._state_lock:
            if task_name == "analysis":
                return bool(
                    (self._analysis_cancel is not None and self._analysis_cancel.is_set())
                    or (self._scope_analysis_cancel is not None and self._scope_analysis_cancel.is_set())
                )
            if task_name == "export":
                return bool(self._export_running and self._export_cancel.is_set())
            if task_name == "segment_export":
                return bool(self._seg_running and self._seg_cancel.is_set())
            return False

    def task_stall_seconds(self, task_name: str) -> float:
        """返回活动任务距上次进度更新的停滞秒数；未运行则返回 0.0。"""
        with self._state_lock:
            if not self.is_task_active(task_name):
                return 0.0
            ts = self._task_progress_ts.get(task_name)
            if ts is None:
                return 0.0
            return max(0.0, time.monotonic() - ts)

    def has_active_tasks(self) -> bool:
        with self._state_lock:
            return bool(
                self._analysis_cancel is not None
                or self._scope_analysis_cancel is not None
                or self._export_running
                or self._seg_running
            )

    def cancel_all_tasks(self, wait_timeout: float = 1.5) -> None:
        with self._state_lock:
            self._closing = True
            self._bitrate_probe_gen += 1
            self._discard_scope_analysis()
            self._export_cancel.set()
            self._seg_cancel.set()
            io = self._io
            if io is not None:
                self._io = None
                io.stop_and_quit()
            thumb_cancel, thumb_tracker = self._detach_thumbnails_locked()
            wave_cancel, wave_tracker, _wave_loading = self._detach_waveform_locked()
            threads = [t for t in self._active_workers if t.is_alive()]
        self._stop_detached_thumbnails(thumb_cancel, thumb_tracker, wait=True)
        self._stop_detached_waveform(wave_cancel, wave_tracker, wait=True)
        deadline = time.monotonic() + max(0.0, float(wait_timeout))
        if io is not None and io.is_alive():
            threads.append(io)
        for t in threads:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            with contextlib.suppress(RuntimeError):
                t.join(timeout=rem)

    def close(self, wait_timeout: float = 1.5) -> None:
        self.cancel_all_tasks(wait_timeout=wait_timeout)
