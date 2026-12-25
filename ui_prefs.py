# ui_prefs.py —— GUI 参数与窗口布局偏好原子持久化（零第三方依赖）

from __future__ import annotations

import copy
import math
import os
import sys
import re
import threading
from typing import Any

import app_core
import ui_commands

UI_PREFS_FILE = "ui_prefs.json"

# 瞬态键绝不持久化，防止下次启动误带入上次视频或输出路径
TRANSIENT_KEYS = frozenset({"video_path", "output", "output_path"})
# 历史已废弃键自动剔除，防止残留于 config/ui_prefs.json
DEPRECATED_KEYS = frozenset({"osd_font_family", "osd_style", "match_autotune"})

_CANONICAL_PAUSE_CYCLE_MODES = ("keep", "auto", "all")
_DEFAULT_PAUSE_CYCLE_MODES = ["auto", "all"]
_VALID_OSD_POSITIONS = frozenset({
    "top_left",
    "top_right",
    "bottom_left",
    "bottom_right",
    "top_center",
    "bottom_center",
    "custom",
})
_OSD_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_VALID_OSD_BACKDROPS = frozenset({"none", "shadow", "stroke_thin", "stroke_thick", "pill"})
_VALID_OSD_FORMATS = frozenset({"cur_total", "cur_only", "cur_time", "cur_state"})
_VALID_OSD_FONT_WEIGHTS = frozenset({"bold", "normal"})
_VALID_WHEEL_MODES = frozenset({"zoom", "step", "pause"})
VALID_ZOOM_ANCHORS = frozenset({"mouse", "playhead_pin", "playhead_center"})


_PERSONALIZE_SUBKEY = (
    r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
)

def detect_windows_dark_mode() -> bool:
    """只读查询 HKCU AppsUseLightTheme；0 表示系统深色模式，绝不写注册表。"""
    if sys.platform != "win32":
        return False
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, _PERSONALIZE_SUBKEY, 0, winreg.KEY_READ
        ) as key:
            val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return int(val) == 0
    except OSError:
        return False
    except (ValueError, TypeError, ImportError):
        return False



def prefs_path() -> str:
    """返回 ui_prefs.json 的当前落盘绝对路径。"""
    return os.path.join(app_core.app_home(), UI_PREFS_FILE)


DEFAULT_UI_PREFS: dict[str, Any] = {
    "version": 2,
    "theme": "system",
    "window_geometry": "1380x920",
    "sash_right_width": 360,
    "last_video_dir": "",
    "preview_speed": "1x",
    "preview_audio_enabled": True,
    "preview_audio_volume": 80,
    "skip_trimmed": True,
    "show_frame_overlay": True,
    "osd_position": "top_left",
    "osd_x_pct": 7.0,
    "osd_y_pct": 3.0,
    "osd_font_size": 0,
    "osd_color": "#00E5FF",
    "osd_backdrop": "shadow",
    "osd_stroke_color": "#000000",
    "osd_opacity": 100,
    "osd_format": "cur_total",
    "osd_font_weight": "bold",
    "osd_lock_width": True,
    "wheel_mode": None,
    "wheel_directions": dict(ui_commands.DEFAULT_WHEEL_DIRECTIONS),
    "keybindings": {},
    "visible_shortcuts": None,
    "shortcuts_expanded": True,
    "pause_cycle_modes": list(_DEFAULT_PAUSE_CYCLE_MODES),
    # 第 1 页：基本与加速
    "batch_size": 128,
    "proc_w": 400,
    "proc_h": 225,
    "threads": None,
    "speedup_1x": True,
    "speedup_02x": True,
    "speedup_02x_factor": 10,
    "cut_02x": False,
    "mark_jitter": False,
    "ffmpeg_path": "auto",
    "key_repeat_speed": 30,
    "timeline_zoom_anchor": "mouse",
    # 第 2 页：解码与匹配后端
    "decode_backend": "auto",
    "match_backend": "auto",
    "skip_identical": True,
    # 第 3 页：匹配阈值（方案 A 6 项）
    "thr_1x": 0.70,
    "thr_2x": 0.70,
    "thr_02x": 0.70,
    "thr_pause": 0.70,
    "thr_battle_triangle": 0.70,
    "thr_battle_bars": 0.55,
    # 第 4 页：分段判定
    "still_time_thresh": 0.10,
    "motion_thresh": 2.0,
    "boundary_thresh": 4.0,
    # 第 5 页：导出设置
    "bitrate_mode": "quality",
    "bitrate_mbps": 12.0,
    "quality": 6,
    "gpu_encoder": "自动",
    "export_preset": "",
    "export_workers": None,
    "export_use_gpu": None,
    "keyframe_copy": True,
    "export_audio": True,
    "split_by_speed": False,
    "merge_pause_ops": True,
}

_prefs_lock = threading.RLock()


def _sanitize_sash_width(val: Any) -> int:
    if isinstance(val, bool) or val is None or not isinstance(val, (int, float, str)):
        return 360
    try:
        f = float(val)
        if not math.isfinite(f):
            return 360
        return max(320, min(720, int(f)))
    except (TypeError, ValueError, OverflowError):
        return 360


def _has_nonfinite_float(val: Any) -> bool:
    """迭代检测嵌套结构中是否包含 NaN / ±Infinity，避免写入 allow_nan=False 失败。"""
    stack: list[Any] = [val]
    seen: set[int] = set()
    while stack:
        cur = stack.pop()
        if isinstance(cur, float):
            if not math.isfinite(cur):
                return True
        elif isinstance(cur, dict):
            cid = id(cur)
            if cid in seen:
                continue
            seen.add(cid)
            stack.extend(cur.keys())
            stack.extend(cur.values())
        elif isinstance(cur, (list, tuple)):
            cid = id(cur)
            if cid in seen:
                continue
            seen.add(cid)
            stack.extend(cur)
    return False


def _sanitize_prefs(raw: dict[str, Any] | None) -> dict[str, Any]:
    out = copy.deepcopy(DEFAULT_UI_PREFS)
    if not isinstance(raw, dict):
        return out
    for key, val in raw.items():
        if key in TRANSIENT_KEYS or key in DEPRECATED_KEYS:
            continue
        out[key] = val

    out["sash_right_width"] = _sanitize_sash_width(out.get("sash_right_width"))

    kb = out.get("keybindings")
    clean_kb: dict[str, list[str]] = {}
    raw_legacy_toggle: Any = None
    if isinstance(kb, dict):
        for k, v in kb.items():
            if not isinstance(k, str) or not k.strip():
                continue
            key_id = k.strip()
            if key_id == "wheel_mode_toggle":
                raw_legacy_toggle = v
            if isinstance(v, str):
                s = v.strip()
                clean_kb[key_id] = [s] if s else []
            elif isinstance(v, (list, tuple)):
                dedup: list[str] = []
                for item in v:
                    if isinstance(item, str):
                        s = item.strip()
                        if s and s not in dedup:
                            dedup.append(s)
                clean_kb[key_id] = dedup

    has_legacy_toggle = "wheel_mode_toggle" in clean_kb
    if has_legacy_toggle:
        legacy_toks = clean_kb.pop("wheel_mode_toggle")
        if "wheel_step" not in clean_kb:
            is_explicit_empty = (
                isinstance(raw_legacy_toggle, str) and not raw_legacy_toggle.strip()
            ) or (
                isinstance(raw_legacy_toggle, (list, tuple))
                and all(isinstance(x, str) and not x.strip() for x in raw_legacy_toggle)
            )
            if legacy_toks:
                step_spec = next((sp for sp in ui_commands.DEFAULT_COMMANDS if sp.id == "wheel_step"), None)
                migrated: list[str] = []
                for tok in legacy_toks:
                    norm = ui_commands.normalize_shortcut(tok)
                    if norm and norm not in migrated and (
                        step_spec is None or ui_commands.validate_token_for_command(step_spec, norm)[0]
                    ):
                        migrated.append(norm)
                if migrated:
                    clean_kb["wheel_step"] = migrated
            elif is_explicit_empty:
                clean_kb["wheel_step"] = []

    vis = out.get("visible_shortcuts")
    has_legacy_vis = False
    if vis is None:
        out["visible_shortcuts"] = None
    elif isinstance(vis, (list, tuple)):
        raw_items = [item.strip() for item in vis if isinstance(item, str) and item.strip()]
        has_legacy_vis = "wheel_mode_toggle" in raw_items
        has_any_new_wheel = any(x in raw_items for x in ("wheel_step", "wheel_pause", "wheel_zoom"))
        dedup_vis: list[str] = []
        for s in raw_items:
            if s == "wheel_mode_toggle":
                if not has_any_new_wheel:
                    for new_id in ("wheel_step", "wheel_pause", "wheel_zoom"):
                        if new_id not in dedup_vis:
                            dedup_vis.append(new_id)
                continue
            if s not in dedup_vis:
                dedup_vis.append(s)
        out["visible_shortcuts"] = dedup_vis
    else:
        out["visible_shortcuts"] = None

    vis_list = out.get("visible_shortcuts")
    if (
        has_legacy_toggle
        and isinstance(vis_list, list)
        and not any(x in vis_list for x in ("wheel_step", "wheel_pause", "wheel_zoom"))
    ):
        if clean_kb.get("wheel_step"):
            vis_list.append("wheel_step")
        elif clean_kb.get("wheel_zoom") != []:
            vis_list.append("wheel_zoom")

    if (has_legacy_toggle or has_legacy_vis) and ui_commands.active_wheel_modes(
        clean_kb, out.get("visible_shortcuts")
    ):
        for cid, old_pair, new_tok in (
            ("timeline_zoom_in", ["Wheel:Up", "Ctrl+Wheel:Up"], "Ctrl+Wheel:Up"),
            ("timeline_zoom_out", ["Wheel:Down", "Ctrl+Wheel:Down"], "Ctrl+Wheel:Down"),
        ):
            cur = clean_kb.get(cid)
            if cur is not None:
                normed = [ui_commands.normalize_shortcut(t) for t in cur]
                if normed == old_pair:
                    clean_kb[cid] = [new_tok]

    raw_ver = raw.get("version")
    if (
        isinstance(raw_ver, int)
        and not isinstance(raw_ver, bool)
        and raw_ver < 2
        and isinstance(vis_list, list)
    ):
        resolved_cur = ui_commands.resolve_keybindings(clean_kb)
        for cid in ("jump_prev_jitter", "jump_next_jitter", "jitter_toggle"):
            if cid in vis_list:
                continue
            if cid in clean_kb and clean_kb[cid] == []:
                continue
            vis_list.append(cid)
            other_occ = {
                tok
                for oid in vis_list
                if oid != cid and not (cid == "jitter_toggle" and oid == "pause_cycle")
                for tok in resolved_cur.get(oid, ())
            }
            eff_toks = resolved_cur.get(cid, [])
            if any(t in other_occ for t in eff_toks):
                if cid == "jitter_toggle" and "pause_cycle" in vis_list:
                    pc_toks = [t for t in resolved_cur.get("pause_cycle", ()) if t not in other_occ]
                    clean_kb[cid] = pc_toks if pc_toks else []
                else:
                    clean_kb[cid] = []
                resolved_cur = ui_commands.resolve_keybindings(clean_kb)

    out["keybindings"] = clean_kb

    pcm = out.get("pause_cycle_modes")
    if isinstance(pcm, (list, tuple)):
        pcm_set = {str(x).strip() for x in pcm if isinstance(x, str)}
        canon = [m for m in _CANONICAL_PAUSE_CYCLE_MODES if m in pcm_set]
        out["pause_cycle_modes"] = canon if len(canon) >= 2 else list(_DEFAULT_PAUSE_CYCLE_MODES)
    else:
        out["pause_cycle_modes"] = list(_DEFAULT_PAUSE_CYCLE_MODES)

    pos = out.get("osd_position")
    out["osd_position"] = (
        pos.strip() if isinstance(pos, str) and pos.strip() in _VALID_OSD_POSITIONS else "top_left"
    )

    for pct_key, pct_def in (("osd_x_pct", 7.0), ("osd_y_pct", 3.0)):
        pv = out.get(pct_key)
        if isinstance(pv, (int, float)) and not isinstance(pv, bool):
            try:
                pf = float(pv)
            except (TypeError, ValueError, OverflowError):
                pf = float("nan")
            out[pct_key] = max(0.0, min(100.0, pf)) if math.isfinite(pf) else pct_def
        else:
            out[pct_key] = pct_def

    fs = out.get("osd_font_size")
    if isinstance(fs, int) and not isinstance(fs, bool):
        out["osd_font_size"] = 0 if fs == 0 else max(10, min(72, fs))
    else:
        out["osd_font_size"] = 0

    col = out.get("osd_color")
    out["osd_color"] = (
        col.strip().upper()
        if isinstance(col, str) and _OSD_HEX_COLOR_RE.match(col.strip())
        else "#00E5FF"
    )

    bd = out.get("osd_backdrop")
    bd_norm = bd.strip().lower() if isinstance(bd, str) else ""
    out["osd_backdrop"] = bd_norm if bd_norm in _VALID_OSD_BACKDROPS else "shadow"

    scol = out.get("osd_stroke_color")
    out["osd_stroke_color"] = (
        scol.strip().upper()
        if isinstance(scol, str) and _OSD_HEX_COLOR_RE.match(scol.strip())
        else "#000000"
    )

    op = out.get("osd_opacity")
    if isinstance(op, int) and not isinstance(op, bool):
        out["osd_opacity"] = max(20, min(100, op))
    else:
        out["osd_opacity"] = 100

    fmt = out.get("osd_format")
    fmt_norm = fmt.strip().lower() if isinstance(fmt, str) else ""
    out["osd_format"] = fmt_norm if fmt_norm in _VALID_OSD_FORMATS else "cur_total"

    fw = out.get("osd_font_weight")
    fw_norm = fw.strip().lower() if isinstance(fw, str) else ""
    out["osd_font_weight"] = fw_norm if fw_norm in _VALID_OSD_FONT_WEIGHTS else "bold"

    lw = out.get("osd_lock_width")
    out["osd_lock_width"] = lw if isinstance(lw, bool) else True

    wm = out.get("wheel_mode")
    out["wheel_mode"] = wm if isinstance(wm, str) and wm in _VALID_WHEEL_MODES else None
    out["wheel_directions"] = ui_commands.resolve_wheel_directions(out.get("wheel_directions"))
    za = out.get("timeline_zoom_anchor")
    za_norm = za.strip().lower() if isinstance(za, str) else ""
    out["timeline_zoom_anchor"] = za_norm if za_norm in VALID_ZOOM_ANCHORS else "mouse"

    sc_exp = out.get("shortcuts_expanded")
    out["shortcuts_expanded"] = sc_exp if isinstance(sc_exp, bool) else True

    for bkey in (
        "preview_audio_enabled",
        "skip_trimmed",
        "show_frame_overlay",
        "speedup_1x",
        "speedup_02x",
        "cut_02x",
        "mark_jitter",
        "skip_identical",
        "keyframe_copy",
        "export_audio",
        "split_by_speed",
        "merge_pause_ops",
    ):
        bv = out.get(bkey)
        if not isinstance(bv, bool):
            out[bkey] = DEFAULT_UI_PREFS[bkey]

    eug = out.get("export_use_gpu")
    if eug is not None and not isinstance(eug, bool):
        out["export_use_gpu"] = None

    for skey in (
        "theme",
        "window_geometry",
        "last_video_dir",
        "preview_speed",
        "ffmpeg_path",
        "decode_backend",
        "match_backend",
        "bitrate_mode",
        "gpu_encoder",
        "export_preset",
    ):
        sv = out.get(skey)
        if not isinstance(sv, str):
            out[skey] = DEFAULT_UI_PREFS[skey]

    for fkey in (
        "thr_1x",
        "thr_2x",
        "thr_02x",
        "thr_pause",
        "thr_battle_triangle",
        "thr_battle_bars",
        "still_time_thresh",
        "motion_thresh",
        "boundary_thresh",
        "bitrate_mbps",
    ):
        fv_raw = out.get(fkey)
        if isinstance(fv_raw, (int, float)) and not isinstance(fv_raw, bool):
            try:
                fv = float(fv_raw)
            except (TypeError, ValueError, OverflowError):
                fv = float("nan")
            out[fkey] = fv if math.isfinite(fv) else DEFAULT_UI_PREFS[fkey]
        else:
            out[fkey] = DEFAULT_UI_PREFS[fkey]

    pav_raw = out.get("preview_audio_volume")
    if isinstance(pav_raw, (int, float)) and not isinstance(pav_raw, bool):
        try:
            pav_f = float(pav_raw)
            out["preview_audio_volume"] = (
                max(1, min(100, int(round(pav_f))))
                if math.isfinite(pav_f)
                else DEFAULT_UI_PREFS["preview_audio_volume"]
            )
        except (TypeError, ValueError, OverflowError):
            out["preview_audio_volume"] = DEFAULT_UI_PREFS["preview_audio_volume"]
    else:
        out["preview_audio_volume"] = DEFAULT_UI_PREFS["preview_audio_volume"]

    for ikey in (
        "batch_size",
        "proc_w",
        "proc_h",
        "speedup_02x_factor",
        "key_repeat_speed",
        "quality",
    ):
        iv_raw = out.get(ikey)
        if isinstance(iv_raw, (int, float)) and not isinstance(iv_raw, bool):
            try:
                fv = float(iv_raw)
                out[ikey] = int(fv) if math.isfinite(fv) else DEFAULT_UI_PREFS[ikey]
            except (TypeError, ValueError, OverflowError):
                out[ikey] = DEFAULT_UI_PREFS[ikey]
        else:
            out[ikey] = DEFAULT_UI_PREFS[ikey]

    for nkey in ("threads", "export_workers"):
        nv_raw = out.get(nkey)
        if nv_raw is None:
            continue
        if isinstance(nv_raw, (int, float)) and not isinstance(nv_raw, bool):
            try:
                fv = float(nv_raw)
                out[nkey] = int(fv) if math.isfinite(fv) else None
            except (TypeError, ValueError, OverflowError):
                out[nkey] = None
        else:
            out[nkey] = None

    for extra_k in list(out):
        if extra_k not in DEFAULT_UI_PREFS:
            if _has_nonfinite_float(out[extra_k]):
                out.pop(extra_k, None)

    out["version"] = DEFAULT_UI_PREFS["version"]
    return out


def load_ui_prefs() -> dict[str, Any]:
    """从 app_home()/ui_prefs.json 读取偏好并回填缺失默认值。"""
    with _prefs_lock:
        raw = app_core._read_json(UI_PREFS_FILE)
        return _sanitize_prefs(raw)


def save_ui_prefs(prefs: dict[str, Any]) -> bool:
    """过滤瞬态键后原子写入 app_home()/ui_prefs.json。"""
    if not isinstance(prefs, dict):
        raise TypeError(f"prefs 必须为 dict，收到 {type(prefs).__name__}")
    with _prefs_lock:
        clean = _sanitize_prefs(prefs)
        return app_core._write_json(UI_PREFS_FILE, clean)


def update_ui_prefs(**patch: Any) -> bool:
    """读取当前偏好，合并补丁（自动过滤瞬态键）并原子落盘。"""
    with _prefs_lock:
        current = load_ui_prefs()
        for key, val in patch.items():
            if key in TRANSIENT_KEYS or key in DEPRECATED_KEYS:
                continue
            current[key] = val
        return app_core._write_json(UI_PREFS_FILE, _sanitize_prefs(current))


def reset_ui_prefs() -> dict[str, Any]:
    """重置为 DEFAULT_UI_PREFS 并原子落盘，返回新副本。"""
    with _prefs_lock:
        fresh = copy.deepcopy(DEFAULT_UI_PREFS)
        app_core._write_json(UI_PREFS_FILE, fresh)
        return copy.deepcopy(fresh)
