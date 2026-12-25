# qt_ui/main_window/bridge.py —— EditorSession 后台回调到 Qt 主线程信号桥

from __future__ import annotations

from PySide6.QtCore import QObject, Signal

from editor_session import SessionCallbacks


class _SessionBridge(QObject):
    """将 EditorSession 后台回调安全桥接为 Qt Signal 到主线程。"""

    io_output = Signal()
    video_loaded = Signal(object)
    thumbnails_updated = Signal(int, object)
    waveform_updated = Signal(object)
    pts_index_ready = Signal(object)
    bitrate_probed = Signal(object)
    play_state = Signal(bool)
    audio_info = Signal(object)
    audio_auto_muted = Signal(bool)
    frame_ready = Signal(int, object)
    preview_error = Signal(str)
    cursor_changed = Signal(int)
    timeline_changed = Signal()
    undo_changed = Signal(int, int)
    pause_selected = Signal(object, str)
    pause_counts = Signal(object)
    jitter_selected = Signal(object, str)
    jitter_counts = Signal(object)
    perf_updated = Signal(object)
    analysis_started = Signal()
    analysis_progress = Signal(int)
    analysis_finished = Signal(str, object)
    analysis_failed = Signal(str)
    analysis_cancelled = Signal()
    export_started = Signal()
    export_progress = Signal(float, str)
    export_finished = Signal(str, str, str, bool)
    export_cancelled = Signal(str, str, str)
    segment_export_started = Signal()
    segment_export_progress = Signal(float, str)
    segment_export_finished = Signal(str, str, str, str)
    segment_export_cancelled = Signal(str, str, str)
    warning_msg = Signal(str, str)
    error_msg = Signal(str, str)
    invoke_on_main = Signal(object)

    def make_callbacks(self) -> SessionCallbacks:
        return SessionCallbacks(
            on_io_output=self.io_output.emit,
            on_video_loaded=self.video_loaded.emit,
            on_thumbnails_updated=self.thumbnails_updated.emit,
            on_waveform_updated=self.waveform_updated.emit,
            on_pts_index_ready=self.pts_index_ready.emit,
            on_bitrate_probed=self.bitrate_probed.emit,
            on_play_state=self.play_state.emit,
            on_audio_info=self.audio_info.emit,
            on_audio_auto_muted=self.audio_auto_muted.emit,
            on_frame=self.frame_ready.emit,
            on_preview_error=self.preview_error.emit,
            on_cursor_changed=self.cursor_changed.emit,
            on_timeline_changed=self.timeline_changed.emit,
            on_undo_changed=self.undo_changed.emit,
            on_pause_selected=self.pause_selected.emit,
            on_pause_counts=self.pause_counts.emit,
            on_jitter_selected=self.jitter_selected.emit,
            on_jitter_counts=self.jitter_counts.emit,
            on_perf_updated=self.perf_updated.emit,
            on_analysis_started=self.analysis_started.emit,
            on_analysis_progress=self.analysis_progress.emit,
            on_analysis_finished=self.analysis_finished.emit,
            on_analysis_failed=self.analysis_failed.emit,
            on_analysis_cancelled=self.analysis_cancelled.emit,
            on_export_started=self.export_started.emit,
            on_export_progress=self.export_progress.emit,
            on_export_finished=self.export_finished.emit,
            on_export_cancelled=self.export_cancelled.emit,
            on_segment_export_started=self.segment_export_started.emit,
            on_segment_export_progress=self.segment_export_progress.emit,
            on_segment_export_finished=self.segment_export_finished.emit,
            on_segment_export_cancelled=self.segment_export_cancelled.emit,
            on_warning=self.warning_msg.emit,
            on_error=self.error_msg.emit,
        )
