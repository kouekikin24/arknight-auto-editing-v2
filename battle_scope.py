"""Confirmed normal-battle ranges are in decoded source frames, [start, end)."""

import hashlib
import json
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from media_utils import ffmpeg_log_line


_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0
_NO_TIMESTAMP = -(1 << 63)
_SHORT_VIDEO = '原录像的视频轨不足 60 秒，不能作为战斗分析素材'
_UNCONFIRMED_MINUTE = '无法从视频轨确认达到 60 秒'
_FFMPEG_ERROR = re.compile(rb'^(?:\[[^\]]+\] )?\[(?:error|fatal|panic)\] ')
_SHOWINFO_CLOCK = re.compile(rb'\[info\] config in time_base: (\d+/\d+),')
_SHOWINFO_FRAME = re.compile(rb'\[info\] n:\s*\d+ pts:\s*(\S+).*?\bduration:\s*(\S+)')


@dataclass(frozen=True)
class VideoTimeline:
    time_base: Fraction
    pts: tuple[int, ...]
    last_duration: int

    @property
    def span(self):
        return (self.pts[-1] + self.last_duration - self.pts[0]) * self.time_base


def validate_ranges(ranges):
    if not isinstance(ranges, (list, tuple)) or not ranges:
        raise ValueError('战斗范围必须是非空的 [起始帧, 结束帧) 列表')
    result = []
    for pair in ranges:
        if (not isinstance(pair, (list, tuple)) or len(pair) != 2
                or any(type(value) is not int for value in pair)):
            raise ValueError('战斗范围只接受整数源帧号')
        start, end = pair
        if start < 0 or end <= start or (result and start < result[-1][1]):
            raise ValueError('战斗范围必须递增、不重叠，且起点小于终点')
        result.append((start, end))
    return tuple(result)


def verify_source(video_path, expected_sha256):
    with open(video_path, 'rb') as source:
        digest = hashlib.file_digest(source, 'sha256').hexdigest()
    if digest != expected_sha256:
        raise ValueError('战斗范围文件与所选原录像不匹配（SHA-256）')


def read_bound_scope(manifest_path, video_path):
    data = json.loads(Path(manifest_path).read_text(encoding='utf-8'))
    if (not isinstance(data, dict) or set(data) != {'version', 'source_sha256', 'normal_battle_ranges'}
            or type(data['version']) is not int or data['version'] != 1):
        raise ValueError('战斗范围文件格式或版本不正确')
    ranges = validate_ranges(data['normal_battle_ranges'])
    verify_source(video_path, data['source_sha256'])
    return data['source_sha256'], ranges


def load_battle_scope(manifest_path, video_path):
    return read_bound_scope(manifest_path, video_path)[1]


def _packet_timeline(video_path, ffmpeg):
    command = [ffmpeg, '-nostdin', '-v', 'error', '-copyts', '-i', video_path, '-map', '0:v',
               '-c:v', 'copy', '-copytb', '1', '-avoid_negative_ts', 'disabled', '-f', 'framecrc', 'pipe:1']
    time_base = None
    durations = {}
    with tempfile.TemporaryFile() as log, subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=log, creationflags=_NO_WINDOW) as proc:
        try:
            for line in proc.stdout:
                if line.startswith(b'#tb 0:'):
                    time_base = Fraction(line.split(b':', 1)[1].decode().strip())
                elif line.startswith(b'#tb '):
                    raise ValueError('战斗范围只支持单视频轨原片，以免预览、分析与导出选择不同画面')
                elif line.startswith(b'0,'):
                    fields = line.split(b',', 4)
                    pts, duration = int(fields[2]), int(fields[3])
                    if pts == _NO_TIMESTAMP:
                        raise ValueError('视频包缺少显示时间戳，无法确定源帧顺序')
                    if pts in durations:
                        raise ValueError(f'原录像有重复的显示时间戳（{pts} tick）')
                    durations[pts] = duration
            status = proc.wait()
            log.seek(0)
            errors = log.read(500).decode(errors='replace').strip()
            if status or errors:
                raise ValueError(f'读取原录像视频包失败：{errors or f"FFmpeg 退出码 {status}"}')
        finally:
            if proc.poll() is None:
                proc.kill()
    if not durations or not time_base or time_base <= 0:
        raise ValueError('无法读取原录像的视频轨时长')
    pts = tuple(sorted(durations))
    return VideoTimeline(time_base, pts, durations[pts[-1]])


def _possibly_rounded_minute(timeline):
    """Distinguish an ambiguous clock rounding case from a measured short clip."""
    ticks_per_frame = 60 / (len(timeline.pts) * timeline.time_base)
    if ticks_per_frame.denominator == 1 or timeline.last_duration != int(ticks_per_frame):
        return False
    interval = ticks_per_frame.numerator
    divisor = ticks_per_frame.denominator
    start = timeline.pts[0]
    return all(2 * abs((pts - start) * divisor - index * interval) <= divisor
               for index, pts in enumerate(timeline.pts))


def require_minute_of_video(video_path, ffmpeg):
    """Check the video-only span and return the candidate presentation timeline for decoding."""
    timeline = _packet_timeline(video_path, ffmpeg)
    if timeline.last_duration <= 0:
        raise ValueError(f'{_UNCONFIRMED_MINUTE}：末帧没有有效时长')
    span = timeline.span
    if span >= 60:
        return timeline
    if 60 - span <= timeline.time_base and _possibly_rounded_minute(timeline):
        raise ValueError(_UNCONFIRMED_MINUTE)
    raise ValueError(_SHORT_VIDEO)


def verify_decoded_timeline(timeline, log, decoded):
    """Compare the production decoder's display order with the packet PTS candidates."""
    log.seek(0)
    count = 0
    time_base = duration = None
    mismatch = None
    for line in log:
        line = ffmpeg_log_line(line)
        if _FFMPEG_ERROR.match(line):
            raise ValueError(line.decode(errors='replace').strip()[:300])
        if not line.startswith(b'[Parsed_showinfo_'):
            continue
        clock = _SHOWINFO_CLOCK.search(line)
        if clock:
            time_base = Fraction(clock[1].decode())
        frame = _SHOWINFO_FRAME.search(line)
        if frame:
            if (mismatch is None and (time_base != timeline.time_base or count >= len(timeline.pts)
                    or frame[1] != str(timeline.pts[count]).encode())):
                mismatch = count
            duration = frame[2]
            count += 1
    if mismatch is not None:
        raise ValueError(f'无法确认源帧顺序：第 {mismatch} 帧的显示时间戳与视频包不符')
    if count != decoded or count != len(timeline.pts):
        raise ValueError(f'无法确认源帧顺序：预检 {len(timeline.pts)} 帧，实际解码 {decoded} 帧，'
                         f'其中 {count} 帧有显示时间戳')
    if duration != str(timeline.last_duration).encode():
        raise ValueError('原录像末帧的实际显示时长与视频包不符')
