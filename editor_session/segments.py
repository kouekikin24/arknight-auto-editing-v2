# editor_session/segments.py —— 纯函数区段操作、时间基换算、源保护与导出报告拼装

from __future__ import annotations

from contextlib import contextmanager
from typing import Any
import time

import cv2
import numpy as np

from media_utils import resolve_time_base_ratio as _resolve_time_base_ratio
from frame_types import (
    FRAME_TYPE_0_2X,
    FRAME_TYPE_1X,
    FRAME_TYPE_2X,
    FRAME_TYPE_NORMAL,
    FRAME_TYPE_PAUSE,
)
from source_guard import protect_source
import app_core

from .models import MANUAL_EDIT_SOURCES, _resolve_hook


@contextmanager
def _export_source(video: str, source_digest: str | None):
    guard = _resolve_hook("protect_source", protect_source, _ORIG_PROTECT_SOURCE)
    with (guard(video) if source_digest is not None else guard(video, local_only=False)) as source:
        if source_digest is not None:
            from battle_scope import verify_source
            try:
                verify_source(source, source_digest)
            except ValueError as exc:
                raise ValueError("原录像与本次分析不一致（SHA-256），请重新加载并分析后再导出") from exc
            except OSError as exc:
                raise OSError(f"无法再次读取原录像，请检查录像文件后重试。\n{exc}") from exc
        yield source


def build_clip_segments(pauses: list[dict[str, Any]], total_frames: int) -> list[dict[str, Any]]:
    """根据暂停区间切分出普通 clip 区间，初始 edit_source 为 'auto'。"""
    if total_frames <= 0:
        return []
    occupied = sorted((int(seg["start"]), int(seg["end"])) for seg in pauses)
    clips: list[dict[str, Any]] = []
    clip_id = 0
    prev_end = -1
    for ps, pe in occupied:
        gap_start, gap_end = prev_end + 1, ps - 1
        if gap_end >= gap_start:
            clips.append({
                "id": clip_id,
                "start": gap_start,
                "end": gap_end,
                "keep_in": gap_start,
                "keep_out": gap_end,
                "edit_source": "auto",
            })
            clip_id += 1
        prev_end = pe
    tail_start, tail_end = prev_end + 1, total_frames - 1
    if tail_end >= tail_start:
        clips.append({
            "id": clip_id,
            "start": tail_start,
            "end": tail_end,
            "keep_in": tail_start,
            "keep_out": tail_end,
            "edit_source": "auto",
        })
    return clips


def build_jitter_segments(report: Any, total_frames: int) -> list[dict[str, Any]]:
    """将回正扫描报告转为可编辑回正区段列表（默认全部保留 mode='keep'）。"""
    if report is None or total_frames <= 0:
        return []
    markers = getattr(report, "markers", None) or ()
    ordered = sorted(markers, key=lambda m: (int(m.start), int(m.stop)))
    out: list[dict[str, Any]] = []
    for mark in ordered:
        start = max(0, int(mark.start))
        stop = min(int(total_frames), max(start, int(mark.stop)))
        if stop <= start:
            continue
        review_txt = str(getattr(mark, "review", "") or "").strip()
        out.append({
            "id": len(out),
            "start": start,
            "stop": stop,
            "end": stop - 1,
            "frames": stop - start,
            "mode": "keep",
            "edit_source": "auto",
            "note": "末尾未稳" if review_txt else "",
        })
    return out


def copy_jitter_segments(jitters: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """浅拷贝回正区段字典列表。"""
    return [dict(s) for s in (jitters or ())]


def find_linked_clip_for_jitter(
    jseg: dict[str, Any],
    clip_segments: list[dict[str, Any]] | None,
) -> dict[str, Any] | None:
    """查找与回正段左沿对齐的所属 clip 段（c['start'] == j['start'] 且回正落于 c 内）。"""
    if not clip_segments:
        return None
    js = int(jseg["start"])
    je = int(jseg["stop"]) if "stop" in jseg else int(jseg["end"]) + 1
    cid = jseg.get("clip_id")
    if cid is not None:
        for c in clip_segments:
            if c.get("id") == cid and int(c["start"]) == js and je <= int(c["end"]) + 1:
                return c
    for c in clip_segments:
        if int(c["start"]) == js and je <= int(c["end"]) + 1:
            return c
    return None


def find_containing_clip_for_jitter(
    jseg: dict[str, Any],
    clip_segments: list[dict[str, Any]] | None,
) -> dict[str, Any] | None:
    """查找包含回正段的所属 clip 段（同时覆盖贴左沿与 0.2× 后落在 clip 中段的回正）。"""
    if not clip_segments:
        return None
    linked = find_linked_clip_for_jitter(jseg, clip_segments)
    if linked is not None:
        return linked
    js = int(jseg["start"])
    je = int(jseg["stop"]) if "stop" in jseg else int(jseg["end"]) + 1
    for c in clip_segments:
        if int(c["start"]) <= js and je <= int(c["end"]) + 1:
            return c
    return None


def is_manual_jitter_edit(
    jseg: dict[str, Any],
    clip_segments: list[dict[str, Any]] | None = None,
) -> bool:
    """判断回正段是否存在用户手动编辑（含关联青色手柄越过回正区间的手拖裁剪）。"""
    if jseg.get("edit_source") in MANUAL_EDIT_SOURCES:
        return True
    if not clip_segments or not jseg.get("clip_linked"):
        return False
    clip = find_linked_clip_for_jitter(jseg, clip_segments)
    if clip is None or clip.get("edit_source") not in MANUAL_EDIT_SOURCES:
        return False
    je = int(jseg["stop"]) if "stop" in jseg else int(jseg["end"]) + 1
    c_end = int(clip["end"])
    ki, ko = int(clip["keep_in"]), int(clip["keep_out"])
    return ki > je or ko < min(je - 1, c_end) or (ki > ko and ko < c_end)


def count_manual_jitter_edits(
    jitter_segments: list[dict[str, Any]],
    clip_segments: list[dict[str, Any]] | None = None,
) -> int:
    """统计用户手动编辑过的回正区段数（含关联青色手柄手拖裁剪）。"""
    return sum(1 for seg in (jitter_segments or ()) if is_manual_jitter_edit(seg, clip_segments))


def link_jitter_segments_to_clips(
    jitter_segments: list[dict[str, Any]] | None,
    clip_segments: list[dict[str, Any]] | None,
) -> None:
    """将紧贴 clip 左沿的回正段标记为 clip_linked，由青色手柄作为唯一删留边界。"""
    if not jitter_segments:
        return
    for jseg in jitter_segments:
        clip = find_linked_clip_for_jitter(jseg, clip_segments)
        if clip is not None:
            jseg["clip_linked"] = True
            jseg["clip_id"] = int(clip["id"])
        else:
            jseg["clip_linked"] = False
            jseg.pop("clip_id", None)


def jitter_effective_state(
    jseg: dict[str, Any],
    clip_segments: list[dict[str, Any]] | None = None,
) -> tuple[str, int, int]:
    """返回回正段实际生效状态 (mode: 'keep'|'cut'|'partial', cut_frames, total_frames)。"""
    js = int(jseg["start"])
    je = int(jseg["stop"]) if "stop" in jseg else int(jseg["end"]) + 1
    total = max(0, je - js)
    if total <= 0:
        return ("keep", 0, 0)
    if jseg.get("clip_linked"):
        clip = find_linked_clip_for_jitter(jseg, clip_segments)
    else:
        if jseg.get("mode", "keep") == "cut":
            return ("cut", total, total)
        clip = find_containing_clip_for_jitter(jseg, clip_segments)
    if clip is not None:
        ki, ko = int(clip["keep_in"]), int(clip["keep_out"])
        if ki > ko:
            kept = 0
        else:
            kept = max(0, min(je, ko + 1) - max(js, ki))
        cut = total - kept
        if cut <= 0:
            return ("keep", 0, total)
        if cut >= total:
            return ("cut", total, total)
        return ("partial", cut, total)
    if jseg.get("mode", "keep") == "cut":
        return ("cut", total, total)
    return ("keep", 0, total)


def sync_clip_for_jitter_mode(
    jseg: dict[str, Any],
    mode: str,
    clip_segments: list[dict[str, Any]] | None,
) -> bool:
    """回正切换裁剪/保留时同步推进或收回对应青色手柄（不改动 clip.edit_source）。"""
    clip = find_linked_clip_for_jitter(jseg, clip_segments)
    if clip is None:
        return False
    jseg["clip_linked"] = True
    jseg["clip_id"] = int(clip["id"])
    js = int(jseg["start"])
    je = int(jseg["stop"]) if "stop" in jseg else int(jseg["end"]) + 1
    c_end = int(clip["end"])
    old_ki, old_ko = int(clip["keep_in"]), int(clip["keep_out"])
    if mode == "cut":
        target_ki = min(je, c_end + 1)
        if old_ki < target_ki:
            clip["keep_in"] = target_ki
            if target_ki > old_ko:
                clip["keep_out"] = min(target_ki - 1, c_end)
    else:
        if old_ki > js:
            clip["keep_in"] = js
        min_ko = min(je - 1, c_end)
        if int(clip["keep_out"]) < min_ko:
            clip["keep_out"] = min_ko
    return (int(clip["keep_in"]), int(clip["keep_out"])) != (old_ki, old_ko)


def sync_jitters_for_clip(
    clip: dict[str, Any],
    jitter_segments: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """青色手柄移动后同步关联回正段的模式，返回受关联的回正段列表。"""
    if not jitter_segments:
        return []
    cs = int(clip["start"])
    ce = int(clip["end"])
    matched: list[dict[str, Any]] = []
    for jseg in jitter_segments:
        js = int(jseg["start"])
        je = int(jseg["stop"]) if "stop" in jseg else int(jseg["end"]) + 1
        if js == cs and je <= ce + 1:
            jseg["clip_linked"] = True
            jseg["clip_id"] = int(clip["id"])
            eff, _, _ = jitter_effective_state(jseg, [clip])
            if eff in ("keep", "cut"):
                jseg["mode"] = eff
            matched.append(jseg)
    return matched


def compute_skip_segs(
    pause_segments: list[dict[str, Any]],
    clip_segments: list[dict[str, Any]],
    jitter_segments: list[dict[str, Any]] | None = None,
) -> list[tuple[int, int]]:
    """计算预览跳过区间 [(start, end_exclusive), ...]。"""
    segs: list[tuple[int, int]] = []
    for s in pause_segments:
        mode = s.get("mode", "auto")
        start = int(s["start"])
        if mode == "all":
            segs.append((start, int(s["end"]) + 1))
        elif mode == "auto" and "local_del_mask" in s and s["local_del_mask"] is not None:
            mask = np.asarray(s["local_del_mask"])
            if mask.size == 0:
                continue
            is_del = (mask == 1) | (mask == 2)
            d = np.diff(is_del.astype(np.int8))
            starts = np.flatnonzero(d == 1) + 1
            ends = np.flatnonzero(d == -1) + 1
            if is_del[0]:
                starts = np.concatenate(([0], starts))
            if is_del[-1]:
                ends = np.concatenate((ends, [mask.size]))
            for a, b in zip(starts, ends):
                if int(b) > int(a):
                    segs.append((start + int(a), start + int(b)))
    for s in clip_segments:
        ki, ko = int(s["keep_in"]), int(s["keep_out"])
        st, ed = int(s["start"]), int(s["end"])
        if ki > ko:
            segs.append((st, ed + 1))
        else:
            if ki > st:
                segs.append((st, ki))
            if ko < ed:
                segs.append((ko + 1, ed + 1))
    if jitter_segments:
        has_clips = bool(clip_segments)
        for s in jitter_segments:
            if has_clips and s.get("clip_linked"):
                continue
            if s.get("mode", "keep") != "cut":
                continue
            st = max(0, int(s["start"]))
            ed_ex = int(s["stop"]) if "stop" in s else int(s["end"]) + 1
            if ed_ex > st:
                segs.append((st, ed_ex))
    return segs


def copy_edit_segments(
    pauses: list[dict[str, Any]],
    clips: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """深拷贝暂停段（含 local_del_mask）与 clip 段（含 _prev_keep / edit_source）。"""
    p_copy: list[dict[str, Any]] = []
    for s in pauses:
        item = dict(s)
        if "local_del_mask" in item and item["local_del_mask"] is not None:
            item["local_del_mask"] = np.array(item["local_del_mask"], copy=True)
        p_copy.append(item)
    c_copy: list[dict[str, Any]] = []
    for s in clips:
        item = dict(s)
        prev = item.get("_prev_keep")
        if isinstance(prev, (tuple, list)):
            item["_prev_keep"] = tuple(int(v) for v in prev)
        c_copy.append(item)
    return p_copy, c_copy


def toggle_pause_segment_at(seg: dict[str, Any], frame_idx: int) -> bool:
    """在指定帧切换暂停段（细粒度块或整段 all/keep）的删留状态并标记 user_click。"""
    mode = seg.get("mode", "auto")
    mask = seg.get("local_del_mask")
    if mode == "auto" and mask is not None and len(mask) > 0:
        local_idx = int(frame_idx) - int(seg["start"])
        if 0 <= local_idx < len(mask):
            curr_val = mask[local_idx]
            target_val = 2 if curr_val in (0, 3) else 3
            s_i = local_idx
            while s_i > 0 and mask[s_i - 1] == curr_val:
                s_i -= 1
            e_i = local_idx
            while e_i < len(mask) - 1 and mask[e_i + 1] == curr_val:
                e_i += 1
            mask[s_i:e_i + 1] = target_val
            seg["edit_source"] = "user_click"
            return True
        return False
    if mode == "all":
        seg["mode"] = "keep"
    elif mode == "keep":
        seg["mode"] = "all"
    else:
        seg["mode"] = "all"
    seg["edit_source"] = "user_click"
    return True


def move_clip_handle(seg: dict[str, Any], side: str, target_frame: int) -> bool:
    """拖动普通段青条手柄，限制边界并在区间真实变化时标记 edit_source='user_drag'。"""
    s0, s1 = int(seg["start"]), int(seg["end"])
    old_ki, old_ko = int(seg["keep_in"]), int(seg["keep_out"])
    tf = int(target_frame)
    if side == "in":
        new_ki = max(s0, min(tf, s1 + 1))
        new_ko = old_ko
        if new_ki > new_ko:
            new_ko = min(new_ki - 1, s1)
    elif side == "out":
        new_ko = max(s0 - 1, min(s1, tf - 1))
        new_ki = old_ki
        if new_ko < new_ki:
            new_ki = max(new_ko + 1, s0)
    else:
        raise ValueError(f"未知 clip 手柄方向: {side!r}")
    if (new_ki, new_ko) == (old_ki, old_ko):
        return False
    seg["keep_in"] = new_ki
    seg["keep_out"] = new_ko
    seg["edit_source"] = "user_drag"
    return True


def count_manual_edits(
    pause_segments: list[dict[str, Any]],
    clip_segments: list[dict[str, Any]] | None = None,
) -> int:
    """统计用户手动编辑（user_click / user_drag）过的区段数。"""
    total = 0
    for seg in pause_segments:
        if seg.get("edit_source") in MANUAL_EDIT_SOURCES:
            total += 1
    if clip_segments:
        for seg in clip_segments:
            if seg.get("edit_source") in MANUAL_EDIT_SOURCES:
                total += 1
    return total


def _speed_label(state: int) -> str:
    return {
        FRAME_TYPE_2X: "2x",
        FRAME_TYPE_1X: "1x",
        FRAME_TYPE_0_2X: "0.2x",
        FRAME_TYPE_NORMAL: "other",
    }.get(state, "other")


def build_valid_segments_for_export(
    total_frames: int,
    states: np.ndarray,
    pause_segments: list[dict[str, Any]],
    speed_segments: list[dict[str, Any]],
    clip_segments: list[dict[str, Any]],
    split_by_speed: bool,
    merge_pause: bool,
    *,
    cut_02: bool = False,
    jitter_segments: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """生成分段独立导出的有效帧范围清单。"""
    import analyzer

    del_kw: dict[str, Any] = {"cut_02": cut_02}
    if jitter_segments:
        del_kw["jitter_segments"] = jitter_segments
    to_del = analyzer.build_delete_set(
        total_frames, states, pause_segments, speed_segments,
        clip_segments, speedup_1x=False, speedup_02=False, speedup_02_factor=1,
        **del_kw,
    )
    valid = ~to_del
    segs: list[dict[str, Any]] = []
    i = 0
    while i < total_frames:
        if not valid[i]:
            i += 1
            continue
        cur_state = int(states[i])
        is_pause = cur_state == FRAME_TYPE_PAUSE
        speed_label = _resolve_hook("_speed_label", _speed_label, _ORIG__SPEED_LABEL)(cur_state)
        if is_pause and merge_pause:
            p_end = None
            for pseg in pause_segments:
                if pseg["start"] <= i <= pseg["end"]:
                    p_end = min(int(pseg["end"]), total_frames - 1)
                    break
            if p_end is None:
                # 防御兜底：未落入 pause_segments 的孤立暂停帧仅覆盖连续有效暂停区间，
                # 严禁退回 total_frames - 1 吞掉后续非暂停有效帧。
                k = i
                while k < total_frames and valid[k] and int(states[k]) == FRAME_TYPE_PAUSE:
                    k += 1
                p_end = k - 1
            ranges = []
            j = i
            while j <= p_end and j < total_frames:
                if valid[j] and int(states[j]) == FRAME_TYPE_PAUSE:
                    rs = j
                    while j <= p_end and j < total_frames and valid[j] and int(states[j]) == FRAME_TYPE_PAUSE:
                        j += 1
                    ranges.append((rs, j - 1))
                else:
                    j += 1
            segs.append({"ranges": ranges, "label": "pause_merged"})
            i = p_end + 1
        else:
            s = i
            while i < total_frames and valid[i]:
                st = int(states[i])
                if is_pause:
                    if st != FRAME_TYPE_PAUSE:
                        break
                else:
                    if st == FRAME_TYPE_PAUSE:
                        break
                    if split_by_speed and _resolve_hook("_speed_label", _speed_label, _ORIG__SPEED_LABEL)(st) != speed_label:
                        break
                i += 1
            e = i - 1
            label = "pause" if is_pause else (speed_label if split_by_speed else "normal")
            segs.append({"ranges": [(s, e)], "label": label})

    merged: list[dict[str, Any]] = []
    for seg in segs:
        if not merged:
            merged.append(seg)
        else:
            last_seg = merged[-1]
            is_contiguous = bool(
                last_seg["ranges"]
                and seg["ranges"]
                and int(last_seg["ranges"][-1][1]) + 1 == int(seg["ranges"][0][0])
            )
            if last_seg["label"] == seg["label"] and "pause" not in seg["label"] and is_contiguous:
                last_seg["ranges"].extend(seg["ranges"])
            else:
                merged.append(seg)
    return merged


def format_bitrate_note(bitrate_mode: str, target_kbps: float | None = None) -> str:
    if bitrate_mode == "source":
        return f"原片比特率 ({target_kbps / 1000.0:.1f} Mbps)" if target_kbps else "原片比特率"
    if bitrate_mode == "custom":
        return f"自定义比特率 ({target_kbps / 1000.0:.1f} Mbps)" if target_kbps else "自定义比特率"
    return "质量优先"


def eta_text(ratio: float, t0: float) -> str:
    if ratio <= 0.01 or t0 <= 0:
        return ""
    elapsed = time.perf_counter() - t0
    remain = elapsed * (1.0 - ratio) / ratio
    if remain < 1 or remain > 86400:
        return ""
    m, s = divmod(int(remain), 60)
    return f" | 剩余约 {m:02d}:{s:02d}"


def fmt_time(sec: float) -> str:
    m, s = divmod(max(0, int(sec)), 60)
    return f"{m:02d}:{s:02d}"


def video_size(video_path: str | None) -> tuple[int, int] | None:
    """返回视频首帧 (宽, 高)；读不到返回 None。"""
    if not video_path:
        return None
    cap_tmp = None
    try:
        cap_tmp = cv2.VideoCapture(video_path)
        ret, f = cap_tmp.read()
        if ret and f is not None:
            h, w = f.shape[:2]
            return (int(w), int(h))
    except (cv2.error, OSError, ValueError, TypeError) as exc:
        app_core.error(f"读取视频尺寸失败: {exc}", "preview")
    finally:
        if cap_tmp is not None:
            cap_tmp.release()
    return None


def format_export_report(
    report: dict[str, Any],
    params: dict[str, Any],
    *,
    use_exact: bool,
    total: int,
    written: int,
) -> tuple[str, str]:
    """构建整段导出的 (状态栏文案, 完成报告弹窗正文)。"""
    enc = report.get("encoder") or params.get("gpu_encoder", "") or "自动"
    workers = report.get("workers") or params.get("export_workers") or "自动"
    fb_reason = report.get("fallback_reason")
    export_audio = bool(params.get("export_audio", True))
    b_mode = report.get("bitrate_mode") or params.get("bitrate_mode", "quality")
    b_note = _resolve_hook("format_bitrate_note", format_bitrate_note, _ORIG_FORMAT_BITRATE_NOTE)(b_mode, report.get("target_bitrate_kbps"))
    if "audio_preserved" in report:
        if report["audio_preserved"]:
            if use_exact:
                audio_note = "已保留原片音频（按原片源帧精确时钟导出）。"
            elif b_mode == "custom":
                audio_note = "已保留原片音频（自定义目标比特率已按设定重编码视频）。"
            else:
                audio_note = "已保留原片音频。无损直通命中时不重编码视频。"
        elif not export_audio:
            audio_note = "已按设置关闭音频导出（仅视频）。"
        elif report.get("mode") == "per_frame" and report.get("ffmpeg_used") is False:
            audio_note = (
                f"无 FFmpeg，本地兜底未保留音频（{fb_reason}）。"
                if fb_reason else "无 FFmpeg，本地兜底未保留音频。"
            )
        elif report.get("source_has_audio") is False:
            audio_note = "原片无音频流，已导出纯视频。"
        else:
            audio_note = "未保留音频。"
    elif not export_audio:
        audio_note = "已按设置关闭音频导出（仅视频）。"
    elif report.get("mode") == "per_frame" and report.get("ffmpeg_used") is False:
        audio_note = (
            f"无 FFmpeg，本地兜底未保留音频（{fb_reason}）。"
            if fb_reason else "无 FFmpeg，本地兜底未保留音频。"
        )
    elif use_exact:
        audio_note = "原片有音频时随画面裁剪（按原片源帧精确时钟导出）。"
    else:
        audio_note = "原片有音频时随画面裁剪。无损直通命中时不重编码视频。"
    if fb_reason and report.get("ffmpeg_used") is not False:
        audio_note += f"\n回退说明：{fb_reason}"
    status = f"完成！{written}/{total} 帧（编码器 {enc}）"
    msg = (
        f"输出：{params['output']}\n总帧：{total}，保留：{written}\n"
        f"编码器：{enc} | 并发 {workers} | 码率：{b_note}\n{audio_note}"
    )
    return status, msg


def format_segment_export_report(
    out_dir: str,
    succeeded: int,
    total: int,
    failures: list[tuple[str, str]],
    max_w: int,
    enc: str,
    seg_reports: list[dict[str, Any]],
    params: dict[str, Any],
    *,
    use_exact: bool,
) -> tuple[str, str, str]:
    """构建分段导出的 (状态栏文案, 完成报告正文, 严重级 'info'|'warning')。"""
    failed = len(failures)
    status = f"完成：成功 {succeeded}/{total}，失败 {failed}（并发 {max_w} | 编码器 {enc}）"
    message = f"输出目录：{out_dir}\n成功：{succeeded}/{total}\n失败：{failed}/{total}"
    severity = "info"
    if failed:
        details = "\n".join(f"- {name}: {error[:500]}" for name, error in failures[:3])
        message += f"\n\n部分错误：\n{details}"
        severity = "warning"
    export_audio = bool(params.get("export_audio", True))
    b_mode = next((r.get("bitrate_mode") for r in seg_reports if r.get("bitrate_mode")),
                  params.get("bitrate_mode", "quality"))
    b_kbps = next((r.get("target_bitrate_kbps") for r in seg_reports if r.get("target_bitrate_kbps")), None)
    b_note = _resolve_hook("format_bitrate_note", format_bitrate_note, _ORIG_FORMAT_BITRATE_NOTE)(b_mode, b_kbps)
    if not export_audio:
        seg_note = "已按设置关闭音频导出（仅视频）。"
    elif seg_reports and all(
            r.get("mode") == "per_frame" and r.get("ffmpeg_used") is False
            for r in seg_reports):
        seg_note = "无 FFmpeg，本地兜底未保留音频。"
    elif seg_reports and all("audio_preserved" in r and not r["audio_preserved"] for r in seg_reports):
        if all(r.get("source_has_audio") is False for r in seg_reports):
            seg_note = "原片无音频流，已导出纯视频。"
        else:
            seg_note = "未保留音频。"
    elif use_exact:
        seg_note = "原片有音频时随画面裁剪（已保留音频，按原片源帧精确时钟导出）。"
    else:
        seg_note = "原片有音频时随画面裁剪（已保留音频）。"
    fb_reasons = list(dict.fromkeys(
        r.get("fallback_reason")
        for r in seg_reports
        if r.get("fallback_reason") and r.get("ffmpeg_used") is not False
    ))
    if fb_reasons:
        seg_note += "\n回退说明：" + "；".join(fb_reasons)
    message += f"\n并发：{max_w} | 编码器：{enc} | 码率：{b_note}\n{seg_note}"
    return status, message, severity


_ORIG__SPEED_LABEL = _speed_label
_ORIG_FORMAT_BITRATE_NOTE = format_bitrate_note
_ORIG_PROTECT_SOURCE = protect_source
