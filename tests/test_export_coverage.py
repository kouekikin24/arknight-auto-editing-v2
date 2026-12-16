"""从 EditorSession 验证分析覆盖范围；需 PATH 中的 FFmpeg（含 libx264）和 ffprobe。"""

import hashlib
import json
import queue
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import pipeline
from editor_session import EditorSession


FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


@unittest.skipUnless(FFMPEG and FFPROBE, "需要 ffmpeg 和 ffprobe")
class ExportCoverageTest(unittest.TestCase):
    def load_source(self, *, scoped=False):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        source = root / "source.mp4"
        # 战斗范围分析要求至少一分钟；两种素材都是 120 帧。
        rate, seconds = (2, 60) if scoped else (30, 4)
        subprocess.run([
            FFMPEG, "-v", "error", "-f", "lavfi", "-i",
            f"testsrc2=size=160x90:rate={rate}:duration={seconds}",
            "-f", "lavfi", "-i", f"sine=frequency=700:sample_rate=48000:duration={seconds}",
            "-c:v", "libx264", "-bf", "0", "-g", "30", "-preset", "ultrafast",
            "-c:a", "aac", str(source),
        ], check=True)
        scope = None
        if scoped:
            scope = root / "scope.json"
            scope.write_text(json.dumps({
                "version": 1, "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "normal_battle_ranges": [[4, 8], [12, 16]],
            }), encoding="utf-8")

        self.output = root / "out.mp4"
        self.segment = root / "out_segments" / "1_normal.mp4"
        params = dict(ffmpeg_path=FFMPEG, output=str(self.output), decode_backend="opencv",
                      threads=2, export_workers=1)
        self.events = {}
        callbacks = {
            name: lambda *args, key=name: self.events.__setitem__(key, args)
            for name in ("on_video_loaded", "on_analysis_finished", "on_analysis_failed",
                         "on_export_finished", "on_segment_export_finished", "on_error")
        }
        self.session = EditorSession(callbacks=callbacks, params_provider=lambda: params,
                                     battle_scope_path=str(scope) if scope else None)
        self.addCleanup(self.session.close)
        self.pending = queue.Queue()
        self.session.set_ui_dispatcher(self.pending.put)
        self.assertTrue(self.session.load_video(str(source)))
        self.wait_for("on_video_loaded")
        self.assertEqual(self.session.total_frames, 120)

    def wait_for(self, event):
        deadline = time.monotonic() + 60
        while event not in self.events:
            for failure in ("on_error", "on_analysis_failed"):
                if failure in self.events:
                    self.fail(str(self.events[failure]))
            if time.monotonic() >= deadline:
                self.fail(f"等待 {event} 超时")
            try:
                callback = self.pending.get(timeout=0.1)
            except queue.Empty:
                continue
            callback()
        return self.events.pop(event)

    def analyze(self):
        self.assertTrue(self.session.start_analysis())
        self.wait_for("on_analysis_finished")

    def check_exports(self, expected):
        for start, event, path, success, failure in (
            (self.session.export_video, "on_export_finished", self.output, True, False),
            (self.session.export_segments, "on_segment_export_finished", self.segment, "info", "error"),
        ):
            with self.subTest(event=event):
                self.assertTrue(start())
                _, _, message, result = self.wait_for(event)
                if expected is None:
                    self.assertEqual(result, failure, message)
                    self.assertIn("90 帧", message)
                    self.assertIn("120 帧", message)
                    self.assertEqual(path.read_bytes(), b"old output")
                else:
                    self.assertEqual(result, success, message)
                    frames = subprocess.check_output([
                        FFPROBE, "-v", "error", "-select_streams", "v:0", "-count_frames",
                        "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", str(path),
                    ])
                    self.assertEqual(int(frames), expected)

    def test_early_eof_preserves_previous_outputs(self):
        self.load_source()
        self.segment.parent.mkdir()
        for path in (self.output, self.segment):
            path.write_bytes(b"old output")
        # 只让分析用的 OpenCV 在第 91 次读取时报告 EOF，不影响预览或源核验。
        init = pipeline.OpenCvGraySource.__init__

        def inject_eof(src, *args, **kwargs):
            init(src, *args, **kwargs)
            cap = src.cap
            src.cap = Mock(wraps=cap)

            def read():
                if src.cap.read.call_count == 91:
                    return False, None
                return cap.read()

            src.cap.read.side_effect = read

        with patch.object(pipeline.OpenCvGraySource, "__init__", inject_eof):
            self.analyze()
        self.assertEqual(len(self.session.states_array), 90)
        self.check_exports(None)

    def test_complete_analysis(self):
        self.load_source()
        self.analyze()
        self.check_exports(120)

    def test_manual_trim_is_not_incomplete_analysis(self):
        self.load_source()
        self.analyze()
        self.assertEqual(len(self.session.states_array), 120)
        self.session.begin_clip_drag()
        self.assertTrue(self.session.move_clip_handle(self.session.clip_segments[0]["id"], "out", 90))
        self.assertTrue(self.session.commit_clip_drag())
        self.check_exports(90)

    def test_direct_export_corrects_underestimated_total(self):
        self.load_source()
        self.session.total_frames = 90
        self.check_exports(120)

    @unittest.skipUnless(hasattr(hashlib, "file_digest"), "战斗范围核验依赖 hashlib.file_digest")
    def test_scoped_analysis_retains_frames_outside_ranges(self):
        self.load_source(scoped=True)
        self.analyze()
        self.assertEqual(len(self.session.states_array), 120)
        self.check_exports(120)
