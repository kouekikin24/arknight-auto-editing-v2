"""Regression cases for preview, stream copy and source replacement."""

import os
from pathlib import Path
import shutil
from queue import Queue
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import cv2
import numpy as np

import analyzer
import exporter
from exporter import probe
from frame_types import FRAME_TYPE_0_2X, FRAME_TYPE_1X, FRAME_TYPE_NORMAL
from video_io import CMD_PLAY, VideoIOThread


class PreviewTests(unittest.TestCase):
    def test_preview_matches_export_at_speed_boundaries(self):
        for kind, factor in [(FRAME_TYPE_1X, 2), (FRAME_TYPE_0_2X, 10),
                             (FRAME_TYPE_0_2X, 1)]:
            for length in (1, 2, 3, 9, 10, 11, 21):
                with self.subTest(kind=kind, factor=factor, length=length):
                    states = np.array([kind] * length + [FRAME_TYPE_NORMAL] * 2)
                    _, speeds = analyzer.build_segments(states, np.zeros(len(states)),
                                                       "", (64, 64), {}, 30)
                    mask = analyzer.build_delete_set(len(states), states, [], speeds,
                                                     [], True, True, factor)
                    segments = [(s["start"], s["end"], s["type"]) for s in speeds]
                    preview = []
                    cur = 0
                    while cur < len(states):
                        preview.append(cur)
                        cur += VideoIOThread.speed_step(cur, segments, True, True, factor)
                    self.assertEqual(preview, np.flatnonzero(~mask).tolist())


class ProbeTests(unittest.TestCase):
    def test_same_size_replacement_with_preserved_mtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "recording.mp4"
            path.write_bytes(b"first")
            stamp = path.stat().st_mtime_ns
            other = Path(tmp) / "next.mp4"
            other.write_bytes(b"later")
            os.utime(other, ns=(stamp, stamp))
            with patch.object(probe, "_mp4_keyframes", side_effect=[[0, 10], [0, 5, 10]]), \
                 patch.object(probe, "_video_frame_total", return_value=10), \
                 patch.object(probe.app_core, "load_keyframes", return_value=None), \
                 patch.object(probe.app_core, "save_keyframes"):
                self.assertEqual(probe.keyframe_frames(str(path), 30), [0, 10])
                os.replace(other, path)
                self.assertEqual(probe.keyframe_frames(str(path), 30), [0, 5, 10])


local_ffmpeg = Path(__file__).resolve().parents[1] / "ffmpeg.exe"
FFMPEG = os.getenv("TEST_FFMPEG") or (
    str(local_ffmpeg) if local_ffmpeg.is_file() else shutil.which("ffmpeg")
)


@unittest.skipUnless(FFMPEG, "requires FFmpeg with libx264")
class MediaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source = str(Path(tmp.name) / "input.mp4")
        self.output = str(Path(tmp.name) / "output.mp4")
        self.generate()

    def generate(self, audio=False, bframes=0, *, count=41, fps=10, gop=10,
                 pts_gap=0, open_gop=False, audio_seconds=None):
        # Encode frame numbers as bars so YUV conversion cannot mask an off-by-one.
        bits = np.unpackbits(np.arange(count, dtype=np.uint8)[:, None], axis=1)
        frames = np.repeat(np.repeat(bits[:, None, :] * 200 + 20, 8, axis=2), 64, axis=1)
        cmd = [os.getenv("FIXTURE_FFMPEG") or FFMPEG, "-v", "error", "-y",
               "-f", "rawvideo", "-pix_fmt", "gray", "-s", "64x64", "-r", str(fps), "-i", "-"]
        if audio or audio_seconds is not None:
            duration = audio_seconds if audio_seconds is not None else (count + pts_gap) / fps
            cmd += ["-f", "lavfi", "-i", f"sine=duration={duration}", "-c:a", "aac"]
        if pts_gap:
            # 指明末包时长，避免 FFmpeg 7.1 生成的测试源本身就少一帧。
            cmd += ["-vf", f"setpts=PTS+{pts_gap}*gte(N\\,120)", "-fps_mode:v", "passthrough"]
            cmd += ["-bsf:v", "setts=pts=PTS:dts=DTS:duration=1"]
        if open_gop:
            cmd += ["-x264-params", "open-gop=1"]
        cmd += ["-c:v", "libx264", "-g", str(gop), "-sc_threshold", "0",
                "-bf", str(bframes), "-b_strategy", "0", "-pix_fmt", "yuv420p", self.source]
        subprocess.run(cmd, input=frames.tobytes(), check=True, timeout=30)

    @staticmethod
    def frame_ids(path):
        cap = cv2.VideoCapture(path)
        try:
            ids = []
            while True:
                ok, frame = cap.read()
                if not ok:
                    return ids
                ids.append(int(np.packbits(frame[32, 4::8, 0] > 128)[0]))
        finally:
            cap.release()

    def assert_output(self, expected, result):
        actual = self.frame_ids(self.output)
        raw = subprocess.run(
            [FFMPEG, "-v", "error", "-i", self.output, "-map", "0:v:0",
             "-fps_mode:v", "passthrough", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
            check=True, capture_output=True, timeout=30,
        ).stdout
        frames = np.frombuffer(raw, np.uint8).reshape(-1, 64, 64)
        decoded = np.packbits(frames[:, 32, 4::8] > 128, axis=1).ravel().tolist()
        self.assertEqual(decoded, actual)
        self.assertEqual(result[0], len(actual))
        self.assertEqual(actual, expected)

    def check_filter(self, count, ranges, *, audio=False, source_audio=True):
        self.assertEqual(self.frame_ids(self.source), list(range(count)))
        cap = cv2.VideoCapture(self.source)
        try:
            fps = cap.get(cv2.CAP_PROP_FPS)
        finally:
            cap.release()
        expected = [i for start, end in ranges for i in range(start, end + 1)]
        report = {}
        with patch.object(probe.app_core, "load_keyframes", return_value=None), \
             patch.object(probe.app_core, "save_keyframes"):
            result = exporter.export_ranges(
                self.source, self.output, ranges, fps, 18, ffmpeg_path=FFMPEG, profile=object(),
                exact_source_frames=False, keyframe_copy=True, export_audio=audio, report=report,
            )
        self.assert_output(expected, result)
        self.assertEqual(report["mode"], "filter")
        self.assertEqual(probe._has_audio_stream(self.output, FFMPEG), audio and source_audio)
        return fps

    def test_vfr_discontinuous_selections(self):
        for gap, ranges in [(10, [(2, 6), (118, 125), (134, 140)]),
                            (3, [(0, 102), (118, 129), (146, 170)])]:
            with self.subTest(gap=gap):
                self.generate(count=241, fps=60, gop=30, pts_gap=gap, audio=True)
                fps = self.check_filter(241, ranges, audio=True)
                self.assertAlmostEqual(fps, 60 * 241 / (241 + gap), places=4)
                if gap == 10:
                    self.check_filter(241, [(151, 171), (230, 240)], audio=True)

    def test_display_order_with_open_and_closed_gop(self):
        for open_gop in (True, False):
            with self.subTest(open_gop=open_gop):
                self.generate(count=101, fps=30, gop=10, bframes=3, open_gop=open_gop)
                self.check_filter(101, [(10, 10), (20, 20), (30, 30)])
                keys = probe._mp4_keyframes(self.source, 30)
                if open_gop:
                    self.assertIsNone(keys)
                else:
                    self.assertIn(10, keys)

    def test_single_frame_selections_beyond_audio_end(self):
        for seconds, enabled in [(1, True), (1, False), (4, True), (None, True)]:
            with self.subTest(seconds=seconds, enabled=enabled):
                self.generate(count=100, fps=25, gop=5, audio_seconds=seconds)
                self.check_filter(100, [(i, i) for i in range(0, 100, 10)],
                                  audio=enabled, source_audio=seconds is not None)
                if enabled and seconds == 1:
                    pcm = subprocess.run(
                        [FFMPEG, "-v", "error", "-i", self.output, "-map", "0:a:0",
                         "-ar", "8000", "-ac", "1", "-f", "s16le", "-"],
                        check=True, capture_output=True, timeout=30,
                    ).stdout
                    samples = np.frombuffer(pcm, dtype="<i2")
                    self.assertGreaterEqual(len(samples), 3200)
                    self.assertGreater(np.abs(samples[:640]).max(), 100)
                    self.assertLess(np.abs(samples[1600:3200]).max(), 100)

    def test_all_selections_after_audio_end(self):
        self.generate(count=100, fps=25, gop=5, audio_seconds=1)
        self.check_filter(100, [(60, 60), (80, 80)], audio=True)

    def test_truncated_filter_output_does_not_replace_existing_file(self):
        # 41 帧的源文件只剩 2 帧可读，但请求保留 7 帧。
        original = b"previous export"
        Path(self.output).write_bytes(original)
        report = {}
        with self.assertRaisesRegex(RuntimeError, "预期 7 帧.*实际可解码 2 帧"):
            exporter.export_ranges(self.source, self.output, [(39, 45)], 10, 18,
                                   ffmpeg_path=FFMPEG, profile=object(), keyframe_copy=False,
                                   export_audio=False, report=report)
        self.assertEqual(Path(self.output).read_bytes(), original)
        self.assertNotIn("mode", report)

    def test_chunked_video_with_short_audio(self):
        self.generate(count=100, fps=25, gop=5, audio_seconds=1)
        deleted = np.ones(100, dtype=bool)
        deleted[::10] = False
        report = {}
        with patch("exporter.dispatch._MAX_RANGES_PER_CHUNK", 5):
            result = exporter.export_video(
                self.source, self.output, deleted, 25, 18, ffmpeg_path=FFMPEG,
                profile=object(), export_workers=2, keyframe_copy=False, report=report,
            )
        self.assert_output(list(range(0, 100, 10)), result)
        self.assertEqual(report["mode"], "chunks")

    def test_replace_silent_video_with_audio_within_one_second(self):
        stamp = 1700000000
        os.utime(self.source, (stamp, stamp))
        self.assertFalse(probe._has_audio_stream(self.source, FFMPEG))
        self.generate(audio=True)
        os.utime(self.source, (stamp + 0.1, stamp + 0.1))
        self.assertTrue(probe._has_audio_stream(self.source, FFMPEG))

    def test_copy_boundaries_by_decoded_content(self):
        for start, end, bf in [(9, 19, 0), (11, 19, 0), (10, 19, 0), (10, 12, 3)]:
            with self.subTest(start=start, end=end, bframes=bf):
                if bf:
                    self.generate(bframes=bf)
                report = {}
                with patch.object(probe.app_core, "load_keyframes", return_value=None), \
                     patch.object(probe.app_core, "save_keyframes"):
                    result = exporter.export_ranges(
                        self.source, self.output, [(start, end)], 10, 18,
                        ffmpeg_path=FFMPEG, profile=object(), export_audio=False, report=report,
                    )
                self.assert_output(list(range(start, end + 1)), result)
                if (start, end) == (10, 19):
                    self.assertEqual(report["mode"], "copy")
                else:
                    self.assertEqual(report["mode"], "filter")

    def test_exact_export_with_audio_and_last_frame(self):
        self.generate(audio=True)
        deleted = np.ones(41, dtype=bool)
        keep = [1, 2, 3, 22, 40]
        deleted[keep] = False
        report = {}
        result = exporter.export_video(self.source, self.output, deleted, 10, 18,
                                       ffmpeg_path=FFMPEG, exact_source_frames=True,
                                       report=report)
        self.assertEqual(result, (len(keep), 41))
        self.assert_output(keep, result)
        self.assertEqual(report["mode"], "exact")
        self.assertTrue(probe._has_audio_stream(self.output, FFMPEG))

    def test_filter_export_noncontiguous_with_audio(self):
        self.generate(audio=True)
        report = {}
        result = exporter.export_ranges(
            self.source, self.output, [(1, 1), (4, 6), (40, 40)], 10, 18,
            ffmpeg_path=FFMPEG, profile=object(), keyframe_copy=False, report=report,
        )
        self.assert_output([1, 4, 5, 6, 40], result)
        self.assertEqual(report["mode"], "filter")
        self.assertTrue(probe._has_audio_stream(self.output, FFMPEG))

    def test_playback_thread_crosses_short_speed_segment(self):
        for step in (1, 2):
            with self.subTest(step=step):
                output = Queue()
                reader = VideoIOThread(self.source, output, enable_pts_index=False,
                                       enable_prefetch=False)
                reader.start()
                try:
                    reader.send({"type": CMD_PLAY, "params": {
                        "start_frame": 34, "preview_step": step, "speed_multiplier": 0.1,
                        "skip_trimmed": True, "pause_segs": [], "canvas_wh": (64, 64),
                        "speed_segs": [(34, 36, FRAME_TYPE_0_2X)],
                        "speedup_1x": True, "speedup_02": True, "speedup_02_factor": 10,
                    }})
                    seen = []
                    while True:
                        idx, rgb, _ = output.get(timeout=5)
                        if idx is None:
                            self.assertIsNone(rgb)
                            break
                        self.assertEqual(int(np.packbits(rgb[32, 4::8, 0] > 128)[0]), idx)
                        seen.append(idx)
                    self.assertEqual(seen, [34, 37, 38, 39, 40][::step])
                finally:
                    reader.stop_and_quit()
                    reader.join(timeout=5)
                    self.assertFalse(reader.is_alive())
