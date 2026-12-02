# app_core.py —— 应用级基础设施：配置/缓存持久化 + 运行事件出口

from __future__ import annotations

import json
import math
import os
import shutil
import sys
import tempfile
import threading
import time
from collections import deque

# ===============================================================
#  一、目录与文件路径
# ===============================================================

_ENV_HOME = "ARKNIGHT_AUTO_EDITING_HOME"
_APP_DIR_NAME = "arknight-auto-editing"
APP_VERSION = "2.0.0"
APP_DISPLAY_NAME = "明日方舟剪辑工具"

CONFIG_FILE = "config.json"
GPU_PROFILE_FILE = "gpu_profile.json"
BENCH_FILE = "bench.json"
KEYFRAMES_FILE = "keyframes.json"

_lock = threading.RLock()
_home_cache: str | None = None


def _env_home() -> str | None:
    raw = (os.environ.get(_ENV_HOME) or "").strip()
    if not raw:
        return None
    try:
        return os.path.abspath(os.path.expanduser(raw))
    except Exception:
        return None


def base_dir() -> str:
    """程序所在目录（冻结包为 exe 目录）。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def bundle_dir() -> str:
    """PyInstaller onefile 解包目录（未冻结时等同程序目录）。"""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return os.path.abspath(meipass)
    return base_dir()


def _candidates() -> list[str]:
    out: list[str] = []
    env = _env_home()
    if env:
        out.append(env)
    out.append(os.path.join(base_dir(), "config"))
    local = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME")
    if local:
        out.append(os.path.join(local, _APP_DIR_NAME))
    out.append(os.path.join(tempfile.gettempdir(), _APP_DIR_NAME))
    seen: set[str] = set()
    uniq: list[str] = []
    for c in out:
        k = os.path.normcase(c)
        if k not in seen:
            seen.add(k)
            uniq.append(c)
    return uniq


def _writable(directory: str) -> bool:
    try:
        os.makedirs(directory, exist_ok=True)
        probe = os.path.join(directory, ".write-test")
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("ok")
        os.remove(probe)
        return True
    except OSError:
        return False


def legacy_local_dir() -> str | None:
    """未设置环境变量覆盖目录时，返回旧版 LOCALAPPDATA/XDG 缓存目录。"""
    if _env_home():
        return None
    local = (os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME") or "").strip()
    return os.path.join(local, _APP_DIR_NAME) if local else None


def _maybe_migrate_legacy_ui_prefs(target_dir: str) -> None:
    """默认配置落到 base_dir()/config 时，只读拷贝旧 LOCALAPPDATA 配置文件（不删旧文件）。"""
    leg = legacy_local_dir()
    if not leg:
        return
    cfg_dir = os.path.join(base_dir(), "config")
    if os.path.normcase(os.path.abspath(target_dir)) != os.path.normcase(os.path.abspath(cfg_dir)):
        return
    for name in ("ui_prefs.json", CONFIG_FILE):
        dst = os.path.join(target_dir, name)
        src = os.path.join(leg, name)
        if os.path.isfile(dst) or not os.path.isfile(src):
            continue
        if os.path.normcase(os.path.abspath(src)) == os.path.normcase(os.path.abspath(dst)):
            continue
        try:
            shutil.copy2(src, dst)
        except OSError as exc:
            warn(f"迁移旧配置 {name} 失败（忽略继续）: {exc}", "app_core")


def app_home() -> str:
    """可写的配置根目录（首次调用做一次写测试并缓存）。"""
    global _home_cache
    with _lock:
        if _home_cache:
            return _home_cache
        for cand in _candidates():
            if _writable(cand):
                _maybe_migrate_legacy_ui_prefs(cand)
                _home_cache = cand
                return cand
        _home_cache = tempfile.gettempdir()
        return _home_cache


def set_home(path: str | None) -> None:
    """覆盖配置根目录（测试用；None 恢复自动探测）。"""
    global _home_cache, _config_cache
    with _lock:
        _home_cache = os.path.abspath(path) if path else None
        _config_cache = None


# ===============================================================
#  二、JSON 原子读写
# ===============================================================

def _path(name: str) -> str:
    return os.path.join(app_home(), name)


def _read_json(name: str) -> dict:
    try:
        with _lock:
            with open(_path(name), "r", encoding="utf-8") as fh:
                data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, UnicodeDecodeError):
        return {}


def _write_json(name: str, data: dict) -> bool:
    p = _path(name)
    tmp = None
    try:
        with _lock:
            parent = os.path.dirname(p) or "."
            os.makedirs(parent, exist_ok=True)
            fd, tmp = tempfile.mkstemp(
                prefix=name + ".", suffix=".tmp", dir=parent)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(
                    data, fh, ensure_ascii=False, indent=2,
                    sort_keys=True, allow_nan=False,
                )
                fh.flush()
                os.fsync(fh.fileno())
            for attempt in range(5):
                try:
                    os.replace(tmp, p)
                    break
                except PermissionError:
                    if attempt >= 4:
                        raise
                    time.sleep(0.02 * (2 ** attempt))
            tmp = None
        return True
    except (OSError, TypeError, ValueError):
        return False
    finally:
        if tmp and os.path.isfile(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


# ===============================================================
#  三、配置 / 探测缓存
# ===============================================================

_config_cache: dict | None = None


def load_config(force: bool = False) -> dict:
    global _config_cache
    with _lock:
        if _config_cache is None or force:
            _config_cache = _read_json(CONFIG_FILE)
        return dict(_config_cache)


def save_config(cfg: dict | None = None) -> bool:
    global _config_cache
    with _lock:
        if cfg is not None:
            _config_cache = dict(cfg)
        return _write_json(CONFIG_FILE, load_config())


def get(key: str, default=None):
    with _lock:
        return load_config().get(key, default)


def set_value(key: str, value) -> bool:
    with _lock:
        cfg = load_config()
        if cfg.get(key) == value:
            return True
        cfg[key] = value
        return save_config(cfg)


def update_config(**kw) -> bool:
    with _lock:
        cfg = load_config()
        cfg.update(kw)
        return save_config(cfg)


def load_gpu_profile() -> dict:
    return _read_json(GPU_PROFILE_FILE)


def save_gpu_profile(profile: dict) -> bool:
    return _write_json(GPU_PROFILE_FILE, profile)


def load_keyframes(key: str) -> list[int] | None:
    """关键帧索引缓存（长片扫描很慢，重启后不该重扫）。"""
    entry = _read_json(KEYFRAMES_FILE).get(key)
    if not isinstance(entry, dict):
        return None
    frames = entry.get("frames")
    return list(frames) if isinstance(frames, list) and frames else None


def _keyframe_entry_when(entry) -> float:
    if not isinstance(entry, dict):
        return -1.0
    raw = entry.get("when", 0)
    if isinstance(raw, bool):
        return -1.0
    try:
        val = float(raw)
        return val if math.isfinite(val) else -1.0
    except (TypeError, ValueError, OverflowError):
        return -1.0


def _sanitize_keyframe_entry(entry) -> dict | None:
    if not isinstance(entry, dict):
        return None
    raw_frames = entry.get("frames")
    if not isinstance(raw_frames, list) or not raw_frames:
        return None
    if not all(isinstance(x, int) and not isinstance(x, bool) for x in raw_frames):
        return None
    return {"when": _keyframe_entry_when(entry), "frames": list(raw_frames)}


def save_keyframes(key: str, frames: list[int]) -> bool:
    with _lock:
        raw_data = _read_json(KEYFRAMES_FILE)
        data: dict[str, dict] = {}
        for k, v in raw_data.items():
            clean = _sanitize_keyframe_entry(v)
            if clean is not None:
                data[k] = clean
        data[key] = {"when": time.time(), "frames": list(frames)}
        if len(data) > 8:
            for k in sorted(data, key=lambda x: _keyframe_entry_when(data.get(x)))[:-8]:
                data.pop(k, None)
        return _write_json(KEYFRAMES_FILE, data)


def clear_caches() -> None:
    for name in (GPU_PROFILE_FILE, BENCH_FILE, KEYFRAMES_FILE):
        p = _path(name)
        try:
            if os.path.isfile(p):
                os.remove(p)
        except OSError:
            pass


# ===============================================================
#  四、运行事件
#
#  冻结为 windowed exe 后没有 stdout，降级/回退原因若只 print 就完全不可见，
#  因此统一走这里：环形缓冲留历史，订阅者即时收到（UI 自行切回主线程）。
# ===============================================================

LEVEL_INFO = "info"
LEVEL_WARN = "warn"
LEVEL_ERROR = "error"

_LEVEL_LABEL = {LEVEL_INFO: "信息", LEVEL_WARN: "降级", LEVEL_ERROR: "错误"}
_MAX_EVENTS = 300

_events: deque = deque(maxlen=_MAX_EVENTS)
_callbacks: list = []
_echo_to_stdout = True


def set_echo(enabled: bool) -> None:
    global _echo_to_stdout
    with _lock:
        _echo_to_stdout = bool(enabled)


def report(level: str, message: str, source: str = "") -> dict:
    level = level if level in _LEVEL_LABEL else LEVEL_INFO
    event = {"level": level, "message": str(message),
             "source": str(source or ""), "time": time.time()}
    with _lock:
        _events.append(event)
        callbacks = list(_callbacks)
        echo = _echo_to_stdout
    if echo:
        try:
            prefix = f"[{_LEVEL_LABEL.get(level, level)}]"
            if source:
                prefix += f"[{source}]"
            print(f"{prefix} {message}", flush=True)
        except Exception:
            pass
    for cb in callbacks:
        try:
            cb(event)
        except Exception:
            pass
    return event


def info(message: str, source: str = "") -> dict:
    return report(LEVEL_INFO, message, source)


def warn(message: str, source: str = "") -> dict:
    return report(LEVEL_WARN, message, source)


def error(message: str, source: str = "") -> dict:
    return report(LEVEL_ERROR, message, source)


def register(callback) -> None:
    with _lock:
        if callback not in _callbacks:
            _callbacks.append(callback)


def unregister(callback) -> None:
    with _lock:
        if callback in _callbacks:
            _callbacks.remove(callback)


def last_events(limit: int = 60) -> list[dict]:
    with _lock:
        items = list(_events)
    return items[-limit:] if limit and limit > 0 else items


def has_error() -> bool:
    with _lock:
        return any(e["level"] == LEVEL_ERROR for e in _events)


def clear() -> None:
    with _lock:
        _events.clear()


def format_event(event: dict, with_time: bool = True) -> str:
    level = _LEVEL_LABEL.get(event.get("level"), event.get("level", ""))
    ts = ""
    if with_time:
        try:
            ts = time.strftime("%H:%M:%S", time.localtime(float(event.get("time", 0))))
        except Exception:
            ts = "--:--:--"
    src = event.get("source") or ""
    head = f"{ts} [{level}]" if ts else f"[{level}]"
    return f"{head} {src + ': ' if src else ''}{event.get('message', '')}"


def history_text(limit: int = 60) -> str:
    events = last_events(limit)
    return "\n".join(format_event(e) for e in events) if events else "（暂无运行事件）"


# ===============================================================
#  五、输入校验
# ===============================================================

def video_scale_warning(video_res, source_res, tol: float = 0.02) -> str | None:
    """素材比例与模板源图比例不一致时返回提示文案，否则 None。

    不变量是「**素材比例 == 模板源图比例**」，不是「proc_res 比例 == 源图比例」：
    帧被缩放到 proc_res，模板也按 proc_res/源图 缩放到同一块画布，
    画布比例在两侧同时抵消。比例不同时画面与模板会被**不同程度**拉伸
    （实测量级：16:9 素材 0.92–0.94；居中裁成 9:16 掉到 0.36–0.43；补黑边回 16:9 回到 0.93）。

    注意本函数**只比较比例**，覆盖不到两类真实坏法（2026-11-15 评审补充）：
      ① 比例一致但内容带黑边（如 16:9 画布里 4:3 内容左右补边）——分数会掉到 0.78 甚至 0.61，本函数静默；
      ② 真实 4:3 素材两种形态分别是「上下补边 0.756」「居中裁切 0.673」，已接近 0.7 阈值。

    影响四类模板（暂停 / 1x / 2x / 0.2x）共用同一套缩放，不止暂停。
    这里只产出一句提示，不改变任何判定行为。
    """
    try:
        vw, vh = float(video_res[0]), float(video_res[1])
        sw, sh = float(source_res[0]), float(source_res[1])
    except (TypeError, ValueError, IndexError, KeyError):
        return None
    if not all(math.isfinite(v) for v in (vw, vh, sw, sh)):
        return None
    if min(vw, vh, sw, sh) <= 0:
        return None
    vr, sr = vw / vh, sw / sh
    if abs(vr - sr) <= tol * max(vr, sr):
        return None
    return ("素材比例 %.3f（%d×%d）与模板源图比例 %.3f（%d×%d）不一致："
            "画面与四类模板（暂停/1x/2x/0.2x）会被不同程度拉伸，匹配分可能掉到阈值以下，"
            "表现为该判暂停的帧被判成普通帧、发呆留在成片里。"
            "建议把素材补边或裁切到与模板源图相同的比例后再分析。"
            % (vr, int(vw), int(vh), sr, int(sw), int(sh)))


def is_standard_16x9(video_res, tol: float = 0.02) -> bool:
    """判断素材分辨率是否接近标准 16:9（允许 <=2% 比例误差，如 1920×1088）。"""
    try:
        vw, vh = float(video_res[0]), float(video_res[1])
    except (TypeError, ValueError, IndexError, KeyError):
        return False
    if not (math.isfinite(vw) and math.isfinite(vh)) or vw <= 0 or vh <= 0:
        return False
    target = 16.0 / 9.0
    return abs((vw / vh) - target) <= float(tol) * target
