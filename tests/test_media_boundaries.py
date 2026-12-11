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

    def generate(self, audio=False, bframes=0):
        # Encode frame numbers as bars so YUV conversion cannot mask an off-by-one.
        bits = np.unpackbits(np.arange(41, dtype=np.uint8)[:, None], axis=1)
        frames = np.repeat(np.repeat(bits[:, None, :] * 200 + 20, 8, axis=2), 64, axis=1)
        cmd = [FFMPEG, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "gray",
               "-s", "64x64", "-r", "10", "-i", "-"]
        if audio:
            cmd += ["-f", "lavfi", "-i", "sine=duration=4.1", "-c:a", "aac"]
        cmd += ["-c:v", "libx264", "-g", "10", "-sc_threshold", "0",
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
                    exporter.export_ranges(self.source, self.output, [(start, end)], 10, 18,
                                           ffmpeg_path=FFMPEG, profile=object(),
                                           export_audio=False, report=report)
                self.assertEqual(self.frame_ids(self.output), list(range(start, end + 1)))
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
        self.assertEqual(self.frame_ids(self.output), keep)
        self.assertEqual(report["mode"], "exact")
        self.assertTrue(probe._has_audio_stream(self.output, FFMPEG))

    def test_filter_export_noncontiguous_with_audio(self):
        self.generate(audio=True)
        report = {}
        exporter.export_ranges(self.source, self.output, [(1, 1), (4, 6), (40, 40)], 10, 18,
                               ffmpeg_path=FFMPEG, profile=object(), keyframe_copy=False,
                               report=report)
        self.assertEqual(self.frame_ids(self.output), [1, 4, 5, 6, 40])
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
