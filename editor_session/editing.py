# editor_session/editing.py —— Undo/Redo 历史、区段切换、手柄拖拽与暂停导航模式切换

from __future__ import annotations

from typing import Any, Iterable

import numpy as np

from pause_rules import boundary_mode

from .models import MANUAL_EDIT_SOURCES, _resolve_hook
from .segments import (
    copy_edit_segments,
    count_manual_edits,
    move_clip_handle,
    toggle_pause_segment_at,
)


_ORIG_BOUNDARY_MODE = boundary_mode
_ORIG_COPY_EDIT_SEGMENTS = copy_edit_segments
_ORIG_COUNT_MANUAL_EDITS = count_manual_edits
_ORIG_MOVE_CLIP_HANDLE = move_clip_handle
_ORIG_TOGGLE_PAUSE_SEGMENT_AT = toggle_pause_segment_at


class _EditingMixin:
    """时间轴编辑、撤销重做与暂停段模式混入。"""

    def _snapshot_edit_state(self) -> dict[str, Any]:
        p_copy, c_copy = _resolve_hook("copy_edit_segments", copy_edit_segments, _ORIG_COPY_EDIT_SEGMENTS, "editor_session.segments")(self.pause_segments, self.clip_segments)
        return {
            "pause_segments": p_copy,
            "clip_segments": c_copy,
            "selected_pause_id": self.selected_pause_id,
        }

    def _restore_edit_state(self, snap: dict[str, Any]) -> None:
        p_copy, c_copy = _resolve_hook("copy_edit_segments", copy_edit_segments, _ORIG_COPY_EDIT_SEGMENTS, "editor_session.segments")(
            snap.get("pause_segments", []), snap.get("clip_segments", [])
        )
        self.pause_segments = p_copy
        self.clip_segments = c_copy
        sel_id = snap.get("selected_pause_id")
        matched = next((s for s in self.pause_segments if s["id"] == sel_id), None)
        if matched is not None:
            self.selected_pause_id = sel_id
            self._emit("on_pause_selected", sel_id, matched.get("mode", "auto"))
        else:
            self.selected_pause_id = None
            self._emit("on_pause_selected", None, "")
        self._emit("on_pause_counts", self.pause_segments)
        self._invalidate_skip_cache()
        self._emit("on_timeline_changed")

    def _emit_undo_changed(self) -> None:
        self._emit("on_undo_changed", len(self._undo_stack), len(self._redo_stack))

    def _push_undo_snapshot(self, snap: dict[str, Any] | None = None) -> None:
        if snap is None:
            snap = self._snapshot_edit_state()
        self._undo_stack.append(snap)
        if len(self._undo_stack) > self._MAX_UNDO_STEPS:
            self._undo_stack.pop(0)
        self._redo_stack.clear()
        self._emit_undo_changed()

    def clear_undo_history(self) -> None:
        if self.is_task_active("analysis"):
            return
        self._undo_stack.clear()
        self._redo_stack.clear()
        self._drag_start_snapshot = None
        self._emit_undo_changed()

    def undo_count(self) -> int:
        return len(self._undo_stack)

    def redo_count(self) -> int:
        return len(self._redo_stack)

    def can_undo(self) -> bool:
        return bool(self._undo_stack) and not self.is_task_active("analysis")

    def can_redo(self) -> bool:
        return bool(self._redo_stack) and not self.is_task_active("analysis")

    def undo(self) -> bool:
        if self.is_task_active("analysis"):
            return False
        self._preview_error_msg = None
        if not self._undo_stack:
            return False
        self._drag_start_snapshot = None
        self._redo_stack.append(self._snapshot_edit_state())
        snap = self._undo_stack.pop()
        self._restore_edit_state(snap)
        self._emit_undo_changed()
        return True

    def redo(self) -> bool:
        if self.is_task_active("analysis"):
            return False
        self._preview_error_msg = None
        if not self._redo_stack:
            return False
        self._drag_start_snapshot = None
        self._undo_stack.append(self._snapshot_edit_state())
        if len(self._undo_stack) > self._MAX_UNDO_STEPS:
            self._undo_stack.pop(0)
        snap = self._redo_stack.pop()
        self._restore_edit_state(snap)
        self._emit_undo_changed()
        return True

    def select_pause(self, seg_id: int | None) -> dict[str, Any] | None:
        if seg_id is None:
            self.selected_pause_id = None
            self._emit("on_pause_selected", None, "")
            self._emit("on_timeline_changed")
            return None
        for seg in self.pause_segments:
            if seg["id"] == seg_id:
                self.selected_pause_id = seg_id
                self._emit("on_pause_selected", seg_id, seg.get("mode", "auto"))
                self._emit("on_timeline_changed")
                return seg
        return None

    def toggle_pause_subblock_at_frame(self, frame_idx: int) -> bool:
        """切换指定帧所在暂停段（细粒度块或整段 all/keep）的删留状态（不处理普通 clip 段）。"""
        if self.total_frames <= 0 or self.is_task_active("analysis"):
            return False
        tf = max(0, min(int(frame_idx), self.total_frames - 1))
        for seg in self.pause_segments:
            if seg["start"] <= tf <= seg["end"]:
                snap = self._snapshot_edit_state()
                if _resolve_hook("toggle_pause_segment_at", toggle_pause_segment_at, _ORIG_TOGGLE_PAUSE_SEGMENT_AT, "editor_session.segments")(seg, tf):
                    self._push_undo_snapshot(snap)
                    self._emit("on_pause_counts", self.pause_segments)
                    if self.selected_pause_id == seg["id"]:
                        self._emit("on_pause_selected", seg["id"], seg.get("mode", "auto"))
                    self._invalidate_skip_cache()
                    self._emit("on_timeline_changed")
                    return True
                return False
        return False

    def toggle_segment_at_frame(self, frame_idx: int) -> bool:
        """仅切换指定帧所在暂停段的删留状态（普通 clip 段不再响应右键切换）。"""
        return self.toggle_pause_subblock_at_frame(frame_idx)

    def toggle_segment_at_cursor(self) -> bool:
        return self.toggle_pause_subblock_at_frame(self.preview_cursor())

    def begin_clip_drag(self) -> None:
        with self._state_lock:
            if not self.is_task_active("analysis"):
                self._drag_start_snapshot = self._snapshot_edit_state()

    def move_clip_handle(self, seg_id: int, side: str, target_frame: int) -> bool:
        if self.is_task_active("analysis"):
            return False
        self._preview_error_msg = None
        for seg in self.clip_segments:
            if seg["id"] == seg_id:
                old_pair = (seg["keep_in"], seg["keep_out"])
                _resolve_hook("move_clip_handle", move_clip_handle, _ORIG_MOVE_CLIP_HANDLE, "editor_session.segments")(seg, side, target_frame)
                if (seg["keep_in"], seg["keep_out"]) == old_pair:
                    return False
                self._emit("on_timeline_changed")
                return True
        return False

    def commit_clip_drag(self) -> bool:
        if self.is_task_active("analysis"):
            return False
        snap = self._drag_start_snapshot
        self._drag_start_snapshot = None
        if snap is None:
            self._invalidate_skip_cache()
            return False
        changed = snap.get("clip_segments") != self.clip_segments
        if changed:
            self._push_undo_snapshot(snap)
        self._invalidate_skip_cache()
        self._emit("on_timeline_changed")
        return changed

    def cancel_clip_drag(self) -> None:
        if self.is_task_active("analysis"):
            return
        snap = self._drag_start_snapshot
        self._drag_start_snapshot = None
        if snap is not None:
            self._restore_edit_state(snap)

    def _jump_to_pause(self, seg: dict[str, Any]) -> dict[str, Any]:
        target = max(0, min(int(seg["start"]), max(0, self.total_frames - 1)))
        self.selected_pause_id = seg["id"]
        self._emit("on_pause_selected", seg["id"], seg.get("mode", "auto"))
        if self._source_timeline is None:
            self.current_frame_idx = target
            self._emit("on_cursor_changed", target)
        self.seek(target)
        self._emit("on_timeline_changed")
        return seg

    def ordered_pauses(self) -> list[dict[str, Any]]:
        """按起始帧升序返回所有暂停段列表。"""
        return sorted(self.pause_segments, key=lambda s: int(s["start"]))

    def pause_index_of(self, seg_id: int | None) -> int | None:
        """返回指定暂停段在时间序中的 1-based 序号；未找到返回 None。"""
        if seg_id is None:
            return None
        for idx, seg in enumerate(self.ordered_pauses(), start=1):
            if seg["id"] == seg_id:
                return idx
        return None

    def jump_to_pause_index(self, one_based: int) -> dict[str, Any] | None:
        """按 1-based 序号跳转到对应暂停段（自动钳位到有效范围）。"""
        ordered = self.ordered_pauses()
        if not ordered or self.total_frames <= 0:
            return None
        idx = max(1, min(int(one_based), len(ordered)))
        return self._jump_to_pause(ordered[idx - 1])

    def cycle_pause_mode(
        self,
        seg_id: int,
        modes: Iterable[str],
        params: dict[str, Any] | None = None,
    ) -> str | None:
        """按规范顺序 ('keep', 'auto', 'all') 在启用模式子集中循环切换暂停段模式。"""
        raw_set = {str(m).strip() for m in (modes or ()) if isinstance(m, str)}
        canon = [m for m in ("keep", "auto", "all") if m in raw_set]
        if len(canon) < 2:
            canon = ["auto", "all"]
        target_seg = next((s for s in self.pause_segments if s["id"] == seg_id), None)
        if target_seg is None:
            return None
        cur_mode = target_seg.get("mode", "auto")
        if cur_mode in canon:
            next_mode = canon[(canon.index(cur_mode) + 1) % len(canon)]
        else:
            next_mode = canon[0]
        if self.set_single_pause_mode(seg_id, next_mode, params=params):
            return next_mode
        return None

    def cycle_pause_at_frame(
        self,
        frame_idx: int,
        modes: Iterable[str],
        params: dict[str, Any] | None = None,
    ) -> tuple[int, str] | None:
        """命中包含 frame_idx 的暂停段，选中它并按模式循环切换，返回 `(seg_id, new_mode)`。"""
        if self.total_frames <= 0:
            return None
        tf = max(0, min(int(frame_idx), self.total_frames - 1))
        for seg in self.pause_segments:
            if seg["start"] <= tf <= seg["end"]:
                seg_id = int(seg["id"])
                new_mode = self.cycle_pause_mode(seg_id, modes, params=params)
                if new_mode is not None:
                    self.selected_pause_id = seg_id
                    self._emit("on_pause_selected", seg_id, new_mode)
                    self._emit("on_timeline_changed")
                    return (seg_id, new_mode)
                return None
        return None

    def jump_prev_pause(self) -> dict[str, Any] | None:
        if not self.pause_segments or self.total_frames <= 0:
            return None
        cur = self.preview_cursor()
        ordered = sorted(self.pause_segments, key=lambda s: s["start"])
        cands = [s for s in ordered if s["start"] < cur]
        return self._jump_to_pause(cands[-1]) if cands else None

    def jump_next_pause(self) -> dict[str, Any] | None:
        if not self.pause_segments or self.total_frames <= 0:
            return None
        cur = self.preview_cursor()
        ordered = sorted(self.pause_segments, key=lambda s: s["start"])
        cands = [s for s in ordered if s["start"] > cur]
        return self._jump_to_pause(cands[0]) if cands else None

    def count_manual_edits(self, *, include_clips: bool = True) -> int:
        return _resolve_hook("count_manual_edits", count_manual_edits, _ORIG_COUNT_MANUAL_EDITS, "editor_session.segments")(
            self.pause_segments,
            self.clip_segments if include_clips else None,
        )

    def set_single_pause_mode(
        self,
        seg_id: int,
        mode: str,
        params: dict[str, Any] | None = None,
    ) -> bool:
        import analyzer

        if mode not in ("keep", "auto", "all"):
            raise ValueError(f"无效暂停模式: {mode!r}")
        if self.is_task_active("analysis"):
            return False
        self._preview_error_msg = None
        p = self._get_params(params)
        comp = p["compare"]
        motion_thresh = comp.get("motion_thresh", 2.0)
        still_time = comp.get("still_time_thresh", 0.1)
        still_frames = max(2, int((self._valid_fps() or 30.0) * still_time))

        for seg in self.pause_segments:
            if seg["id"] == seg_id:
                old_mode = seg.get("mode")
                old_src = seg.get("edit_source")
                new_mask = None
                mask_unchanged = True
                if mode == "auto" and self.diffs_array is not None:
                    new_mask, _ = analyzer._analyze_pause_mask(
                        seg["start"], seg["end"], self.diffs_array, still_frames, motion_thresh
                    )
                    old_mask = seg.get("local_del_mask")
                    mask_unchanged = old_mask is not None and np.array_equal(old_mask, new_mask)
                if old_mode == mode and old_src == "user_click" and mask_unchanged:
                    return False
                self._push_undo_snapshot()
                if new_mask is not None:
                    seg["local_del_mask"] = new_mask
                seg["mode"] = mode
                seg["edit_source"] = "user_click"
                if self.selected_pause_id == seg_id:
                    self._emit("on_pause_selected", seg_id, seg["mode"])
                self._emit("on_pause_counts", self.pause_segments)
                self._invalidate_skip_cache()
                self._emit("on_timeline_changed")
                return True
        return False

    def apply_pause_mode(
        self,
        mode: str,
        params: dict[str, Any] | None = None,
        *,
        preserve_manual: bool = True,
    ) -> dict[str, int]:
        """批量设置暂停段模式；preserve_manual=True 时保护手动修改（user_click / user_drag）段。"""
        import analyzer

        if mode not in ("keep", "auto", "all"):
            raise ValueError(f"无效暂停模式: {mode!r}")
        if self.is_task_active("analysis"):
            return {"updated": 0, "skipped_manual": 0, "total": len(self.pause_segments)}
        self._preview_error_msg = None
        total = len(self.pause_segments)
        if total == 0:
            return {"updated": 0, "skipped_manual": 0, "total": 0}

        p = self._get_params(params)
        comp = p["compare"]
        boundary_thresh = comp.get("boundary_thresh", 4.0)
        motion_thresh = comp.get("motion_thresh", 2.0)
        still_time = comp.get("still_time_thresh", 0.1)
        still_frames = max(2, int((self._valid_fps() or 30.0) * still_time))

        snap = self._snapshot_edit_state()
        updated = 0
        skipped_manual = 0
        for seg in self.pause_segments:
            if preserve_manual and seg.get("edit_source") in MANUAL_EDIT_SOURCES:
                skipped_manual += 1
                continue
            if mode == "auto":
                if self.diffs_array is not None:
                    new_mask, _ = analyzer._analyze_pause_mask(
                        seg["start"], seg["end"], self.diffs_array, still_frames, motion_thresh
                    )
                    seg["local_del_mask"] = new_mask
                seg["mode"] = _resolve_hook("boundary_mode", boundary_mode, _ORIG_BOUNDARY_MODE)(seg.get("boundary_diff", 0.0), boundary_thresh)
                seg["edit_source"] = "auto"
            else:
                seg["mode"] = mode
                seg["edit_source"] = "batch"
            updated += 1

        if updated > 0:
            self._push_undo_snapshot(snap)
        if self.selected_pause_id is not None:
            for seg in self.pause_segments:
                if seg["id"] == self.selected_pause_id:
                    self._emit("on_pause_selected", self.selected_pause_id, seg.get("mode", "auto"))
                    break
        self._emit("on_pause_counts", self.pause_segments)
        self._invalidate_skip_cache()
        self._emit("on_timeline_changed")
        return {"updated": updated, "skipped_manual": skipped_manual, "total": total}
