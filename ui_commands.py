# ui_commands.py —— 界面无关命令注册表与快捷键规范化（零 Tk / 零 PySide6 依赖）

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable

VALID_KINDS = frozenset({"read", "write", "destructive"})
VALID_INPUT_KINDS = frozenset({"input", "mouse_drag", "wheel_mode"})
VALID_DEVICE_TABS = frozenset({"mouse", "keyboard"})
SOLO_MODIFIER_TOKENS = frozenset({"Ctrl", "Shift", "Alt", "Meta"})
WHEEL_DEFAULT_TOKEN = "Wheel:Default"
WHEEL_MODE_CMD_MAP: dict[str, str] = {
    "wheel_step": "step",
    "wheel_pause": "pause",
    "wheel_zoom": "zoom",
}
WHEEL_MODE_ORDER: tuple[str, ...] = ("step", "pause", "zoom")
_MODE_TO_WHEEL_CMD: dict[str, str] = {v: k for k, v in WHEEL_MODE_CMD_MAP.items()}
WHEEL_DIRECTION_MODES = frozenset({"normal", "reversed"})
DEFAULT_WHEEL_DIRECTIONS: dict[str, str] = {
    "step": "normal",
    "pause": "normal",
    "zoom": "normal",
}
WHEEL_ACTION_PAIRS: dict[str, tuple[tuple[str, str], tuple[str, str]]] = {
    "step": (("step_prev", "上一帧"), ("step_next", "下一帧")),
    "pause": (("jump_prev_pause", "上一暂停"), ("jump_next_pause", "下一暂停")),
    "zoom": (("timeline_zoom_in", "时间轴放大"), ("timeline_zoom_out", "时间轴缩小")),
}

_MODIFIER_ORDER = ("Ctrl", "Shift", "Alt", "Meta")
_MODIFIER_ALIASES = {
    "ctrl": "Ctrl",
    "control": "Ctrl",
    "ctl": "Ctrl",
    "shift": "Shift",
    "shft": "Shift",
    "alt": "Alt",
    "option": "Alt",
    "opt": "Alt",
    "meta": "Meta",
    "win": "Meta",
    "super": "Meta",
    "cmd": "Meta",
    "command": "Meta",
}
_KEY_ALIASES = {
    "return": "Return",
    "enter": "Return",
    "esc": "Escape",
    "escape": "Escape",
    "del": "Delete",
    "delete": "Delete",
    "space": "Space",
    "spacebar": "Space",
    "left": "Left",
    "leftarrow": "Left",
    "right": "Right",
    "rightarrow": "Right",
    "up": "Up",
    "uparrow": "Up",
    "down": "Down",
    "downarrow": "Down",
    "tab": "Tab",
    "backtab": "Backtab",
    "backspace": "Backspace",
    "bksp": "Backspace",
    "insert": "Insert",
    "ins": "Insert",
    "home": "Home",
    "end": "End",
    "pgup": "PgUp",
    "pageup": "PgUp",
    "pgdn": "PgDown",
    "pagedown": "PgDown",
    "plus": "+",
    "minus": "-",
    "equal": "=",
    "comma": ",",
    "period": ".",
    "slash": "/",
    "backslash": "\\",
    "semicolon": ";",
    "apostrophe": "'",
    "grave": "`",
    "bracketleft": "[",
    "bracketright": "]",
    "numpadadd": "Numpad+",
    "numpadsubtract": "Numpad-",
    "numpadmultiply": "Numpad*",
    "numpaddivide": "Numpad/",
    "numpaddecimal": "Numpad.",
    "numpadenter": "NumpadEnter",
    "numpadreturn": "NumpadEnter",
}
_NUMPAD_KEYS = frozenset({
    *(f"Numpad{d}" for d in range(10)),
    "Numpad+", "Numpad-", "Numpad*", "Numpad/", "Numpad.", "NumpadEnter",
})
_NAMED_KEYS = frozenset({
    "Left", "Right", "Up", "Down", "Space", "Return", "Escape",
    "Delete", "Backspace", "Tab", "Backtab", "Insert", "Home", "End",
    "PgUp", "PgDown", *(f"F{i}" for i in range(1, 25)),
})
_WHEEL_DIRECTIONS = {
    "up": "Wheel:Up",
    "down": "Wheel:Down",
    "left": "Wheel:Left",
    "right": "Wheel:Right",
    "default": WHEEL_DEFAULT_TOKEN,
}
_MOUSE_ALIASES = {
    "left": "Mouse:Left",
    "right": "Mouse:Right",
    "middle": "Mouse:Middle",
}
_DISPLAY_KEY_ALIASES = {
    "Left": "←",
    "Right": "→",
    "Up": "↑",
    "Down": "↓",
    "Space": "空格",
    "Delete": "Del",
    "Backspace": "退格",
    "Insert": "Ins",
    "Escape": "Esc",
    "Return": "Enter",
    "Wheel:Up": "滚轮上滑",
    "Wheel:Down": "滚轮下滑",
    "Wheel:Left": "滚轮左摆",
    "Wheel:Right": "滚轮右摆",
    "Wheel:Default": "滚轮默认",
    "Mouse:Left": "左键",
    "Mouse:Right": "右键",
    "Mouse:Middle": "中键",
}


@dataclass(frozen=True)
class CommandSpec:
    id: str
    label: str
    category: str
    default_shortcuts: tuple[str, ...]
    kind: str
    input_kind: str = "input"
    default_visible: bool = True
    hold_repeat: bool = False
    description: str = ""
    device_tab: str = "keyboard"

    def __post_init__(self) -> None:
        if not self.id or not isinstance(self.id, str):
            raise ValueError(f"无效命令 id: {self.id!r}")
        if self.kind not in VALID_KINDS:
            raise ValueError(f"无效命令 kind: {self.kind!r}（仅支持 {sorted(VALID_KINDS)}）")
        if self.input_kind not in VALID_INPUT_KINDS:
            raise ValueError(
                f"无效命令 input_kind: {self.input_kind!r}（仅支持 {sorted(VALID_INPUT_KINDS)}）"
            )
        if self.device_tab not in VALID_DEVICE_TABS:
            raise ValueError(
                f"无效命令 device_tab: {self.device_tab!r}（仅支持 {sorted(VALID_DEVICE_TABS)}）"
            )


COEXISTENT_COMMAND_PAIRS: tuple[frozenset[str], ...] = (
    frozenset({"pause_cycle", "jitter_toggle"}),
)


DEFAULT_COMMANDS: tuple[CommandSpec, ...] = (
    CommandSpec("step_prev", "上一帧", "播放与导航", ("Left",), "read",
                hold_repeat=True, description="后退 1 帧（支持长按连发）", device_tab="keyboard"),
    CommandSpec("step_next", "下一帧", "播放与导航", ("Right",), "read",
                hold_repeat=True, description="前进 1 帧（支持长按连发）", device_tab="keyboard"),
    CommandSpec("jump_prev_pause", "上一暂停", "播放与导航", ("[",), "read",
                description="定位并选中上一个暂停区间", device_tab="keyboard"),
    CommandSpec("jump_next_pause", "下一暂停", "播放与导航", ("]",), "read",
                description="定位并选中下一个暂停区间", device_tab="keyboard"),
    CommandSpec("jump_prev_jitter", "上一回正", "播放与导航", ("Alt+[",), "read",
                description="定位并选中上一个回正区间", device_tab="keyboard"),
    CommandSpec("jump_next_jitter", "下一回正", "播放与导航", ("Alt+]",), "read",
                description="定位并选中下一个回正区间", device_tab="keyboard"),
    CommandSpec("timeline_zoom_in", "时间轴放大", "时间轴", ("Ctrl+Wheel:Up",), "read",
                description="围绕当前位置放大时间轴", device_tab="keyboard"),
    CommandSpec("timeline_zoom_out", "时间轴缩小", "时间轴", ("Ctrl+Wheel:Down",), "read",
                description="围绕当前位置缩小时间轴", device_tab="keyboard"),
    CommandSpec("timeline_pan", "时间轴平移", "时间轴", ("Mouse:Middle",), "read",
                input_kind="mouse_drag", description="按住拖动平移已放大的时间轴", device_tab="mouse"),
    CommandSpec("pause_cycle", "暂停切换", "暂停/回正", ("Mouse:Right",), "write",
                description="按设定模式序列循环切换暂停段模式（可与回正切换共用按键）", device_tab="mouse"),
    CommandSpec("jitter_toggle", "回正切换", "暂停/回正", ("Mouse:Right",), "write",
                description="在保留与裁剪之间切换回正段（可与暂停切换共用按键）", device_tab="mouse"),
    CommandSpec("undo", "撤销", "时间轴与编辑", ("Ctrl+Z",), "write",
                description="撤销上一步时间轴/暂停/回正修改", device_tab="keyboard"),
    CommandSpec("redo", "重做", "时间轴与编辑", ("Ctrl+Y",), "write",
                description="重做已撤销的修改", device_tab="keyboard"),
    CommandSpec("pause_keep", "暂停：全部保留", "暂停/回正", (), "write",
                default_visible=False, description="将当前选中暂停段设为全部保留", device_tab="keyboard"),
    CommandSpec("pause_auto", "暂停：按设置裁剪", "暂停/回正", (), "write",
                default_visible=False, description="将当前选中暂停段设为按设置裁剪", device_tab="keyboard"),
    CommandSpec("pause_all", "暂停：全部裁剪", "暂停/回正", (), "write",
                default_visible=False, description="将当前选中暂停段设为全部裁剪", device_tab="keyboard"),
    CommandSpec("pause_toggle_subblock", "暂停：切小块删留", "暂停/回正", (), "write",
                default_visible=False, description="切换暂停段内部小块的删除/保留状态", device_tab="keyboard"),
    CommandSpec("cycle_preview_speed", "切换预览倍速", "播放与导航", (), "read",
                default_visible=False, description="循环切换预览播放倍速", device_tab="keyboard"),
    CommandSpec("timeline_zoom_reset", "重置时间轴缩放", "时间轴", (), "read",
                default_visible=False, description="恢复时间轴 1.0× 全览", device_tab="keyboard"),
    CommandSpec("clear_pause_selection", "取消暂停选中", "暂停/回正", (), "read",
                default_visible=False, description="清除当前暂停段选中状态", device_tab="keyboard"),
    CommandSpec("wheel_step", "滚轮切过帧", "时间轴", ("Mouse:X1",), "read",
                input_kind="wheel_mode", default_visible=True,
                description="轻按切换裸滚轮为逐帧步进，再按返回缩放", device_tab="mouse"),
    CommandSpec("wheel_pause", "滚轮切过暂停", "时间轴", ("Mouse:X2",), "read",
                input_kind="wheel_mode", default_visible=True,
                description="轻按切换裸滚轮为切换暂停段，再按返回缩放", device_tab="mouse"),
    CommandSpec("wheel_zoom", "滚轮缩放", "时间轴", ("Wheel:Default",), "read",
                input_kind="wheel_mode", default_visible=True,
                description="裸滚轮默认缩放时间轴（Home-Base）", device_tab="mouse"),
)

WHEEL_MODE_CMDS = frozenset({
    "timeline_zoom_in",
    "timeline_zoom_out",
    "step_prev",
    "step_next",
    "jump_prev_pause",
    "jump_next_pause",
})


def _split_shortcut_tokens(raw: str) -> list[str]:
    text = raw.strip()
    if not text:
        return []
    if text == "+":
        return ["+"]
    low = text.lower()
    if low == "numpad+":
        return ["Numpad+"]
    if low.endswith("numpad+"):
        prefix = text[:-7].strip()
        if not prefix.endswith("+"):
            return []
        head = prefix[:-1].strip()
        parts = [p.strip() for p in head.split("+")] if head else []
        if any(not p for p in parts):
            return []
        return [*parts, "Numpad+"]
    if text.endswith("+"):
        if text.endswith("++"):
            head = text[:-2].strip()
            parts = [p.strip() for p in head.split("+")] if head else []
            if any(not p for p in parts):
                return []
            return [*parts, "+"]
        return []
    parts = [p.strip() for p in text.split("+")]
    if any(not p for p in parts):
        return []
    return parts


def _normalize_key_token(token: str) -> str:
    low = token.lower()
    if low in _KEY_ALIASES:
        return _KEY_ALIASES[low]
    if low.startswith("wheel:"):
        return _WHEEL_DIRECTIONS.get(low[6:], "")
    if low.startswith("mouse:"):
        btn = low[6:]
        if btn in _MOUSE_ALIASES:
            return _MOUSE_ALIASES[btn]
        if btn.startswith("x") and btn[1:].isascii() and btn[1:].isdigit():
            num = int(btn[1:])
            if num >= 1:
                return f"Mouse:X{num}"
        return ""
    if low.startswith("numpad"):
        rest = token[6:]
        if len(rest) == 1 and rest.isascii() and rest.isdigit():
            return f"Numpad{rest}"
        if rest in {"+", "-", "*", "/", "."}:
            return f"Numpad{rest}"
        if rest.lower() == "enter":
            return "NumpadEnter"
        return ""
    if low.startswith("f") and low[1:].isascii() and low[1:].isdigit():
        num = int(low[1:])
        if 1 <= num <= 24:
            return f"F{num}"
        return ""
    if len(token) == 1:
        if token.isalpha() and "a" <= token.lower() <= "z":
            return token.upper()
        if 33 <= ord(token) <= 126:
            return token
    if token in _NAMED_KEYS or token in _NUMPAD_KEYS:
        return token
    return ""


def normalize_shortcut(seq: str | None) -> str:
    """将快捷键/鼠键/滚轮字符串规范化为 `Ctrl+Shift+Alt+Meta+Key`（或单修饰键、`Wheel:Default`）；空或无效（含裸 Mouse:Left）返回空串。"""
    if not isinstance(seq, str):
        return ""
    tokens = _split_shortcut_tokens(seq)
    if not tokens:
        return ""
    mods: set[str] = set()
    key_tokens: list[str] = []
    for tok in tokens:
        mod = _MODIFIER_ALIASES.get(tok.lower())
        if mod is not None:
            mods.add(mod)
        else:
            key_tokens.append(tok)
    if not key_tokens:
        if len(mods) == 1 and len(tokens) == 1:
            return next(iter(mods))
        return ""
    if len(key_tokens) != 1:
        return ""
    base = _normalize_key_token(key_tokens[0])
    if not base:
        return ""
    if base == WHEEL_DEFAULT_TOKEN and mods:
        return ""
    if base == "Backtab":
        mods.add("Shift")
        base = "Tab"
    if base == "Mouse:Left" and not mods:
        return ""
    ordered_mods = [m for m in _MODIFIER_ORDER if m in mods]
    return "+".join([*ordered_mods, base])


def _split_norm_token(norm: str) -> tuple[str, str]:
    if not norm:
        return ("", "")
    if norm == "+":
        return ("", "+")
    if norm.endswith("Numpad+"):
        return (norm[:-7], "Numpad+")
    if norm.endswith("++"):
        return (norm[:-1], "+")
    idx = norm.rfind("+")
    if idx < 0:
        return ("", norm)
    return (norm[:idx + 1], norm[idx + 1:])


def is_solo_modifier_token(tok: str) -> bool:
    """判断 Token 是否为单个裸修饰键（Ctrl/Shift/Alt/Meta）。"""
    return normalize_shortcut(tok) in SOLO_MODIFIER_TOKENS


def is_wheel_default_token(tok: str) -> bool:
    """判断 Token 是否为 `Wheel:Default`（滚轮默认）。"""
    return normalize_shortcut(tok) == WHEEL_DEFAULT_TOKEN


def is_mouse_button_token(tok: str) -> bool:
    norm = normalize_shortcut(tok)
    if not norm:
        return False
    _, base = _split_norm_token(norm)
    return base.startswith("Mouse:")


def is_wheel_token(tok: str) -> bool:
    norm = normalize_shortcut(tok)
    if not norm:
        return False
    _, base = _split_norm_token(norm)
    return base.startswith("Wheel:")


def is_keyboard_token(tok: str) -> bool:
    norm = normalize_shortcut(tok)
    if not norm or norm in SOLO_MODIFIER_TOKENS:
        return False
    _, base = _split_norm_token(norm)
    return not base.startswith("Mouse:") and not base.startswith("Wheel:")


def validate_token_for_command(cmd_spec: CommandSpec, tok: str) -> tuple[bool, str]:
    """校验输入 Token 是否适用于指定命令，返回 `(ok, reason)`。"""
    raw = (tok or "").strip() if isinstance(tok, str) else ""
    if raw.lower() == "mouse:left":
        return (False, "裸左键固定用于选段与拖动，请加 Ctrl/Shift/Alt 或改用其他鼠键")
    norm = normalize_shortcut(raw)
    if not norm:
        return (False, "无效的按键或鼠键格式")
    if norm == "Space":
        return (False, "裸空格固定用于播放/暂停，请加 Ctrl/Shift/Alt 或改用其他按键")
    if norm == WHEEL_DEFAULT_TOKEN and cmd_spec.id != "wheel_zoom":
        return (False, "「滚轮默认」仅适用于「滚轮缩放」命令")
    if norm in SOLO_MODIFIER_TOKENS and cmd_spec.input_kind != "wheel_mode":
        return (False, "单独修饰键（Ctrl/Shift/Alt/Meta）仅可用于滚轮模式切换命令")
    if cmd_spec.input_kind == "mouse_drag" and not is_mouse_button_token(norm):
        return (False, f"「{cmd_spec.label}」仅支持鼠标按键（中键/右键/侧键或修饰键+左键）")
    return (True, "")


def format_token(tok: str) -> str:
    """将规范化或原始快捷键 Token 格式化为用户可读的中文/符号展示文本。"""
    norm = normalize_shortcut(tok)
    if not norm:
        raw = (tok or "").strip() if isinstance(tok, str) else ""
        return "未绑定" if not raw else raw
    mod_prefix, base = _split_norm_token(norm)
    if base in _DISPLAY_KEY_ALIASES:
        return f"{mod_prefix}{_DISPLAY_KEY_ALIASES[base]}"
    if base.startswith("Mouse:X") and base[7:].isdigit():
        return f"{mod_prefix}侧键{int(base[7:]) + 3}"
    if base.startswith("Numpad"):
        return f"{mod_prefix}小键盘{base[6:]}"
    return f"{mod_prefix}{base}"


def default_visible_ids(commands: Iterable[CommandSpec] = DEFAULT_COMMANDS) -> list[str]:
    """返回默认展示在快捷键面板中的命令 id 列表。"""
    return [spec.id for spec in commands if spec.default_visible]


def resolve_visible_ids(
    saved: Iterable[str] | None,
    commands: Iterable[CommandSpec] = DEFAULT_COMMANDS,
) -> list[str]:
    """解析可见命令 id 列表；兼容迁移旧 `wheel_mode_toggle`，saved 为 None 时回退默认。"""
    specs = list(commands)
    if saved is None:
        return default_visible_ids(specs)
    valid = {spec.id for spec in specs}
    saved_items = [item for item in saved if isinstance(item, str)]
    has_any_new_wheel = any(item in ("wheel_step", "wheel_pause", "wheel_zoom") for item in saved_items)
    out: list[str] = []
    for item in saved_items:
        if item == "wheel_mode_toggle" and item not in valid:
            if not has_any_new_wheel:
                for new_id in ("wheel_step", "wheel_pause", "wheel_zoom"):
                    if new_id in valid and new_id not in out:
                        out.append(new_id)
            continue
        if item in valid and item not in out:
            out.append(item)
    return out


def resolve_keybindings(
    overrides: dict[str, Any] | None = None,
    commands: Iterable[CommandSpec] = DEFAULT_COMMANDS,
) -> dict[str, list[str]]:
    """合并默认多键绑定与用户覆盖（兼容旧 str 与 `wheel_mode_toggle` 迁移），返回 `{cmd_id: [normalized_token, ...]}`。"""
    specs = list(commands)
    spec_map = {spec.id: spec for spec in specs}
    bindings: dict[str, list[str]] = {}
    for spec in specs:
        toks: list[str] = []
        for raw in spec.default_shortcuts:
            norm = normalize_shortcut(raw)
            if norm and norm not in toks and validate_token_for_command(spec, norm)[0]:
                toks.append(norm)
        bindings[spec.id] = toks
    if not isinstance(overrides, dict):
        return bindings
    for cmd_id, raw_val in overrides.items():
        spec = spec_map.get(cmd_id)
        if spec is None:
            continue
        if isinstance(raw_val, str):
            norm = normalize_shortcut(raw_val)
            if norm and validate_token_for_command(spec, norm)[0]:
                bindings[cmd_id] = [norm]
            else:
                bindings[cmd_id] = []
        elif isinstance(raw_val, (list, tuple)):
            dedup: list[str] = []
            for item in raw_val:
                if not isinstance(item, str):
                    continue
                norm = normalize_shortcut(item)
                if norm and norm not in dedup and validate_token_for_command(spec, norm)[0]:
                    dedup.append(norm)
            bindings[cmd_id] = dedup
    if "wheel_mode_toggle" in overrides and "wheel_step" not in overrides:
        step_spec = spec_map.get("wheel_step")
        raw_legacy = overrides.get("wheel_mode_toggle")
        if step_spec is not None:
            is_explicit_empty = (isinstance(raw_legacy, str) and not raw_legacy.strip()) or (
                isinstance(raw_legacy, (list, tuple))
                and all(isinstance(x, str) and not x.strip() for x in raw_legacy)
            )
            seq_list = (
                [raw_legacy]
                if isinstance(raw_legacy, str)
                else list(raw_legacy)
                if isinstance(raw_legacy, (list, tuple))
                else []
            )
            migrated: list[str] = []
            for item in seq_list:
                if not isinstance(item, str):
                    continue
                norm = normalize_shortcut(item)
                if norm and norm not in migrated and validate_token_for_command(step_spec, norm)[0]:
                    migrated.append(norm)
            if migrated:
                bindings["wheel_step"] = migrated
            elif is_explicit_empty:
                bindings["wheel_step"] = []
    return bindings


def active_wheel_modes(
    bindings: dict[str, Any] | None = None,
    visible_ids: Iterable[str] | None = None,
) -> list[str]:
    """返回当前在可见面板中启用且至少有一组有效绑定的滚轮模式有序子集（`step`/`pause`/`zoom`）。"""
    vis = set(resolve_visible_ids(visible_ids))
    resolved = resolve_keybindings(bindings)
    out: list[str] = []
    for mode in WHEEL_MODE_ORDER:
        cid = _MODE_TO_WHEEL_CMD[mode]
        if cid in vis and len(resolved.get(cid, ())) > 0:
            out.append(mode)
    return out


def resolve_wheel_directions(raw: dict[str, Any] | None = None) -> dict[str, str]:
    """清洗并补全三种滚轮模式的互斥方向配置（normal / reversed）。"""
    out = dict(DEFAULT_WHEEL_DIRECTIONS)
    if not isinstance(raw, dict):
        return out
    for mode in WHEEL_MODE_ORDER:
        val = raw.get(mode)
        if isinstance(val, str) and val.strip().lower() == "reversed":
            out[mode] = "reversed"
        else:
            out[mode] = "normal"
    return out


def resolve_wheel_commands(
    wheel_mode: str,
    wheel_base: str,
    wheel_directions: dict[str, Any] | None = None,
) -> list[str]:
    """根据当前滚轮模式与方向配置，解析裸滚轮上/下滚应派发的固定命令。"""
    pair = WHEEL_ACTION_PAIRS.get(wheel_mode)
    if pair is None or wheel_base not in ("Wheel:Up", "Wheel:Down"):
        return []
    (up_cmd, _), (dn_cmd, _) = pair
    is_rev = resolve_wheel_directions(wheel_directions).get(wheel_mode) == "reversed"
    use_first = wheel_base == "Wheel:Up"
    if is_rev:
        use_first = not use_first
    return [up_cmd if use_first else dn_cmd]


def format_wheel_mode_tooltip(
    mode: str,
    direction: str = "normal",
    shortcuts: Iterable[str] | None = None,
) -> str:
    """按滚轮模式与当前上下滚方向生成底部分段按钮动态 Tooltip。"""
    pair = WHEEL_ACTION_PAIRS.get(mode)
    if pair is None:
        return ""
    (_, first_lbl), (_, second_lbl) = pair
    is_rev = isinstance(direction, str) and direction.strip().lower() == "reversed"
    up_lbl, dn_lbl = (second_lbl, first_lbl) if is_rev else (first_lbl, second_lbl)
    prefix_map = {
        "step": "切换裸滚轮为逐帧步进",
        "pause": "切换裸滚轮为跳转暂停段",
        "zoom": "裸滚轮缩放时间轴",
    }
    desc = f"{prefix_map[mode]}（上滚{up_lbl} / 下滚{dn_lbl}）"
    toks = [t for t in (shortcuts or ()) if isinstance(t, str) and t]
    if toks:
        keys_txt = " / ".join(format_token(t) for t in toks)
        return f"{desc}\n快捷键：{keys_txt}"
    return desc


def find_conflicts(
    bindings: dict[str, Any],
    visible_ids: Iterable[str] | None = None,
) -> dict[str, list[str]]:
    """检测重复绑定，返回 `{normalized_token: [cmd_id, ...]}`（仅含 >=2 项冲突）。"""
    grouped: dict[str, list[str]] = {}
    if not isinstance(bindings, dict):
        return {}
    allowed = set(visible_ids) if visible_ids is not None else None
    for cmd_id, raw_val in bindings.items():
        if allowed is not None and cmd_id not in allowed:
            continue
        seq_list = [raw_val] if isinstance(raw_val, str) else list(raw_val) if isinstance(raw_val, (list, tuple)) else []
        for seq in seq_list:
            if not isinstance(seq, str):
                continue
            norm = normalize_shortcut(seq)
            if not norm:
                continue
            grouped.setdefault(norm, [])
            if cmd_id not in grouped[norm]:
                grouped[norm].append(cmd_id)
    return {
        tok: ids
        for tok, ids in grouped.items()
        if len(ids) >= 2 and not (len(ids) == 2 and frozenset(ids) in COEXISTENT_COMMAND_PAIRS)
    }


_MODE_ORDER = ("keep", "auto", "all")
_MODE_SHORT = {"keep": "保留", "auto": "按设置", "all": "裁剪"}


def _join_cn(head: str, tail: str) -> str:
    if head and "\u4e00" <= head[-1] <= "\u9fff":
        return f"{head}{tail}"
    return f"{head} {tail}" if head else tail


def format_timeline_hint(
    bindings: dict[str, Any] | None = None,
    visible_ids: Iterable[str] | None = None,
    pause_cycle_modes: Iterable[str] | None = None,
    wheel_mode: str | None = None,
) -> str:
    """根据当前可见绑定与暂停循环模式动态生成 Plan B 精简时间轴底部提示文案。"""
    _ = wheel_mode  # 保留参数签名兼容；右侧分段按钮已展示当前滚轮模式
    vis = set(resolve_visible_ids(visible_ids))
    resolved = resolve_keybindings(bindings)

    def active_toks(cid: str) -> list[str]:
        return resolved.get(cid, []) if cid in vis else []

    parts: list[str] = []
    pan_toks = active_toks("timeline_pan")
    if pan_toks:
        parts.append(_join_cn(" / ".join(format_token(t) for t in pan_toks), "平移"))
    parts.append("左键选段")
    cycle_toks = active_toks("pause_cycle")
    jitter_toks = active_toks("jitter_toggle")
    if cycle_toks:
        raw_modes = set(pause_cycle_modes) if pause_cycle_modes is not None else {"auto", "all"}
        canon = [m for m in _MODE_ORDER if m in raw_modes]
        if len(canon) < 2:
            canon = ["auto", "all"]
        chain = "⇄".join(_MODE_SHORT[m] for m in canon)
        head = _join_cn("/".join(format_token(t) for t in cycle_toks), "切暂停")
        piece = f"{head}({chain})"
        if jitter_toks and set(jitter_toks) == set(cycle_toks):
            piece += "/回正(保留⇄裁剪)"
            jitter_toks = []
        parts.append(piece)
    if jitter_toks:
        jhead = _join_cn("/".join(format_token(t) for t in jitter_toks), "切回正")
        parts.append(f"{jhead}(保留⇄裁剪)")
    parts.append("拖青条调边缘")
    return " | ".join(parts)


class CommandRegistry:
    """界面无关的命令规格与动作绑定注册表。"""

    def __init__(self, commands: Iterable[CommandSpec] = DEFAULT_COMMANDS) -> None:
        self._specs: dict[str, CommandSpec] = {}
        self._handlers: dict[str, Callable[..., Any]] = {}
        for spec in commands:
            if spec.id in self._specs:
                raise ValueError(f"重复命令 id: {spec.id}")
            self._specs[spec.id] = spec

    def specs(
        self,
        category: str | None = None,
        *,
        device_tab: str | None = None,
    ) -> list[CommandSpec]:
        out = list(self._specs.values())
        if category is not None:
            out = [s for s in out if s.category == category]
        if device_tab is not None:
            out = [s for s in out if s.device_tab == device_tab]
        return out

    def categories(self) -> list[str]:
        return list(dict.fromkeys(s.category for s in self._specs.values()))

    def get(self, cmd_id: str) -> CommandSpec | None:
        return self._specs.get(cmd_id)

    def default_visible_ids(self) -> list[str]:
        return default_visible_ids(self._specs.values())

    def resolve_visible_ids(self, saved: Iterable[str] | None) -> list[str]:
        return resolve_visible_ids(saved, self._specs.values())

    @staticmethod
    def normalize_shortcut(seq: str | None) -> str:
        return normalize_shortcut(seq)

    def resolve_keybindings(self, overrides: dict[str, Any] | None = None) -> dict[str, list[str]]:
        return resolve_keybindings(overrides, self._specs.values())

    @staticmethod
    def find_conflicts(
        bindings: dict[str, Any],
        visible_ids: Iterable[str] | None = None,
    ) -> dict[str, list[str]]:
        return find_conflicts(bindings, visible_ids)

    def bind(self, cmd_id: str, fn: Callable[..., Any] | None) -> None:
        if cmd_id not in self._specs:
            raise KeyError(f"未知命令: {cmd_id}")
        if fn is None:
            self._handlers.pop(cmd_id, None)
        else:
            if not callable(fn):
                raise TypeError(f"命令处理器必须可调用: {cmd_id}")
            self._handlers[cmd_id] = fn

    def is_bound(self, cmd_id: str) -> bool:
        return cmd_id in self._handlers

    def execute(self, cmd_id: str, *args: Any, **kwargs: Any) -> Any:
        if cmd_id not in self._specs:
            raise KeyError(f"未知命令: {cmd_id}")
        fn = self._handlers.get(cmd_id)
        if fn is None:
            return None
        return fn(*args, **kwargs)

    def format_timeline_hint(
        self,
        bindings: dict[str, Any] | None = None,
        visible_ids: Iterable[str] | None = None,
        pause_cycle_modes: Iterable[str] | None = None,
        wheel_mode: str | None = None,
    ) -> str:
        return format_timeline_hint(bindings, visible_ids, pause_cycle_modes, wheel_mode=wheel_mode)
