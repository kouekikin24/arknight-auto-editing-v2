"""Portable x86-64 in-process H.264 luma decoder wrapper with strict whitelist and fallback."""
from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
import ctypes as C
import gc
import os
import sys
import threading

import cv2
import numpy as np

import app_core
from frame_types import FRAME_TYPE_0_2X, FRAME_TYPE_1X, FRAME_TYPE_2X, FRAME_TYPE_PAUSE
import gpu_caps
from media_utils import sanitize_cv_total_frames

DLL_NAME = "arknight_luma.dll"
ABI_VERSION = 1
LUMA_W = 400
LUMA_H = 225
LUMA_WH = LUMA_W * LUMA_H

LUMA_ERR_UNSUPPORTED = -1001
LUMA_ERR_CORRUPT = -1002
LUMA_ERR_INVALID = -1004

_LIB_LOCK = threading.Lock()
_LIB_CACHE: dict[str, C.CDLL | None] = {}
_WARNED_PATHS: set[str] = set()


class LumaHeld(C.Structure):
    _fields_ = [
        ("buffer", C.c_void_p),
        ("pixels", C.c_void_p),
        ("pitch", C.c_int),
        ("packed", C.c_int),
        ("index", C.c_int64),
        ("tick", C.c_int64),
        ("witness", C.c_uint64),
    ]


_P_HELD = C.POINTER(LumaHeld)


class NativeLumaUnsupported(RuntimeError):
    """Raised during open when input is outside the strict native whitelist."""


def is_disabled_by_env() -> bool:
    raw = os.environ.get("ARKNIGHT_DISABLE_NATIVE_LUMA", "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def resolve_dll_path() -> str | None:
    if is_disabled_by_env():
        return None
    candidates: list[str] = [os.path.join(app_core.base_dir(), DLL_NAME)]
    bundle = app_core.bundle_dir()
    if bundle and bundle != app_core.base_dir():
        candidates.append(os.path.join(bundle, DLL_NAME))
    for path in candidates:
        if path and os.path.isfile(path):
            return os.path.abspath(path)
    return None


def _bind_symbols(lib: C.CDLL) -> None:
    V, N, I64 = C.c_void_p, C.c_int, C.c_int64
    specs = (
        ("luma_abi_version", N, []),
        ("luma_held_size", N, []),
        ("luma_open", N, [C.POINTER(V), C.c_char_p, N, N, C.POINTER(N)]),
        ("luma_close", None, [V]),
        ("luma_read", N, [V, V, V, V, N]),
        ("luma_read_keep", N, [V, V, _P_HELD, V, V, V, N]),
        ("luma_store_new", V, [N, N, N, N, N]),
        ("luma_store_info", None, [V, C.POINTER(I64)]),
        ("luma_store_close", N, [V]),
        ("luma_drop_many", None, [V, _P_HELD, N]),
        ("luma_pack_one", N, [V, _P_HELD]),
        ("luma_check_one", N, [V, _P_HELD]),
        ("luma_diff", None, [V, V, V, N]),
    )
    for name, restype, argtypes in specs:
        fn = getattr(lib, name)
        fn.restype = restype
        fn.argtypes = argtypes


def load_library(dll_path: str | None = None) -> tuple[C.CDLL, str] | None:
    path = dll_path if dll_path is not None else resolve_dll_path()
    if not path or not os.path.isfile(path):
        return None
    norm = os.path.abspath(path)
    with _LIB_LOCK:
        if norm in _LIB_CACHE:
            cached = _LIB_CACHE[norm]
            return (cached, norm) if cached is not None else None
        try:
            lib = C.CDLL(norm)
            _bind_symbols(lib)
            abi = int(lib.luma_abi_version())
            hsz = int(lib.luma_held_size())
            if abi != ABI_VERSION or hsz != C.sizeof(LumaHeld):
                raise RuntimeError(
                    f"ABI mismatch: abi={abi} (expected {ABI_VERSION}), "
                    f"held_size={hsz} (expected {C.sizeof(LumaHeld)})"
                )
            _LIB_CACHE[norm] = lib
            return lib, norm
        except (OSError, AttributeError, RuntimeError) as exc:
            _LIB_CACHE[norm] = None
            if norm not in _WARNED_PATHS:
                _WARNED_PATHS.add(norm)
                app_core.warn(f"加载 {DLL_NAME} 失败，将回退 FFmpeg 进程解码: {exc}", "native_luma")
            return None


def status_summary() -> tuple[bool, str]:
    if is_disabled_by_env():
        return False, "已由环境变量 ARKNIGHT_DISABLE_NATIVE_LUMA 禁用（使用 ffmpeg.exe 回退）"
    path = resolve_dll_path()
    if not path:
        return False, f"未放置 {DLL_NAME}（将自动使用 ffmpeg.exe 回退）"
    loaded = load_library(path)
    if loaded is None:
        return False, f"{path} 加载失败（将自动使用 ffmpeg.exe 回退）"
    lib, norm = loaded
    return True, f"{norm} (ABI v{lib.luma_abi_version()})"


def luma_batch_diffs(batch_arr: np.ndarray, prev: np.ndarray | None, lib: C.CDLL) -> np.ndarray:
    """SSE2 frame-diff kernel matching pipeline.batch_diffs bit-for-bit on 400x225 uint8 batches."""
    if batch_arr.ndim != 3 or batch_arr.shape[1:] != (LUMA_H, LUMA_W):
        raise ValueError(f"batch_arr shape must be (N, {LUMA_H}, {LUMA_W}), got {batch_arr.shape}")
    if prev is not None and prev.shape != (LUMA_H, LUMA_W):
        raise ValueError(f"prev shape must be ({LUMA_H}, {LUMA_W}), got {prev.shape}")
    n = int(batch_arr.shape[0])
    out = np.zeros(n, dtype=np.float64)
    if n == 0:
        return out
    arr = np.ascontiguousarray(batch_arr, dtype=np.uint8)
    prev_c = None if prev is None else np.ascontiguousarray(prev, dtype=np.uint8)
    prev_ptr = 0 if prev_c is None else prev_c.ctypes.data
    lib.luma_diff(arr.ctypes.data, prev_ptr, out.ctypes.data, n)
    return out


def _adaptive_gap_start(left_pts: int | None, pts_seq, after_pts: int, hz: int) -> int:
    if not pts_seq or not hz:
        return 0
    if left_pts is not None and round((left_pts - after_pts) * 1000 / hz, 4) >= -217:
        return 0
    j = next(
        (n for n, x in enumerate(pts_seq) if round((x - after_pts) * 1000 / hz, 4) >= -217),
        len(pts_seq),
    )
    return max(0, j - 3)


class _CutRoute:
    """24-frame delayed pixel router synchronized with jitter_r11.Stream.

    Tolerates repeated or slightly non-monotonic OBS display timestamps.
    """

    def __init__(self) -> None:
        self.normal = 0
        self.left_tick: int | None = None
        self.until = 0
        self.i = 0
        self.sent = 0
        self.gap: deque[int] = deque(maxlen=24)
        self.want: set[int] = set()

    def push(self, state: int, tick: int, hz: int) -> None:
        i = self.i
        self.i += 1
        if state in (FRAME_TYPE_1X, FRAME_TYPE_2X):
            if self.gap:
                take = len(self.gap) - _adaptive_gap_start(self.left_tick, self.gap, tick, hz)
                self.want.update(range(i - take, i))
                self.until = i + 23
            if i < self.until:
                self.want.add(i)
            self.normal = min(self.normal + 1, 6)
            self.left_tick = tick
            self.gap.clear()
        elif state in (FRAME_TYPE_PAUSE, FRAME_TYPE_0_2X) and (self.gap or self.normal):
            if self.normal:
                self.want.update(range(i - self.normal, i))
            self.normal = 0
            self.until = 0
            self.gap.append(tick)
        else:
            self.normal = 0
            self.left_tick = None
            self.until = 0
            self.gap.clear()

    def drain(self, eof: bool = False) -> list[int]:
        end = self.i if eof else max(0, self.i - 24)
        chosen = [idx for idx in range(self.sent, end) if idx in self.want]
        self.want.difference_update(chosen)
        self.sent = end
        return chosen


class _LumaStore:
    """Owns the native LumaStore* and safely frees it once all live buffers drop to zero."""

    def __init__(self, lib: C.CDLL, region: tuple[int, int, int, int], copy_mode: bool = False) -> None:
        self.lib = lib
        self.region = tuple(int(v) for v in region)
        self.copy_mode = bool(copy_mode)
        self._lock = threading.Lock()
        self._close_pending = False
        self.ptr = lib.luma_store_new(*self.region, 1 if self.copy_mode else 0)
        if not self.ptr:
            raise MemoryError("luma_store_new failed")

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            if not self.ptr:
                return {}
            a = (C.c_int64 * 7)()
            self.lib.luma_store_info(self.ptr, a)
            keys = ("frames", "copies", "live_ref", "live_crop", "peak_ref", "peak_crop", "native_bytes")
            return dict(zip(keys, (int(v) for v in a)))

    def drop_slot(self, slot: LumaHeld) -> None:
        with self._lock:
            if not self.ptr or not slot.buffer:
                return
            self.lib.luma_drop_many(self.ptr, C.byref(slot), 1)
            if self._close_pending:
                if self.lib.luma_store_close(self.ptr) == 0:
                    self.ptr = None
                    self._close_pending = False

    def drop_array(self, arr, count: int) -> None:
        with self._lock:
            if not self.ptr or arr is None or count <= 0:
                return
            self.lib.luma_drop_many(self.ptr, arr, count)

    def close(self) -> dict[str, int]:
        stats = self.snapshot()
        with self._lock:
            if not self.ptr:
                return stats
            if self.lib.luma_store_close(self.ptr) == 0:
                self.ptr = None
                return stats
        gc.collect()
        stats = self.snapshot()
        with self._lock:
            if not self.ptr:
                return stats
            if self.lib.luma_store_close(self.ptr) == 0:
                self.ptr = None
                return stats
            self._close_pending = True
            app_core.warn(f"native_luma 释放时仍有滞留缓冲，延迟回收: {stats}", "native_luma")
        return stats


class _Owner:
    """Keeps one native AVBufferRef alive as long as its NumPy view (or worker job) exists."""

    def __init__(self, store: _LumaStore, entry: LumaHeld) -> None:
        self.store = store
        self.slot = LumaHeld.from_buffer_copy(entry)
        entry.buffer = None

    def __del__(self) -> None:
        slot = getattr(self, "slot", None)
        store = getattr(self, "store", None)
        if slot is not None and store is not None and slot.buffer:
            store.drop_slot(slot)

    def view(self, idx: int, tick: int, compact: bool) -> np.ndarray:
        slot = self.slot
        store = self.store
        w, h = store.region[2], store.region[3]
        if slot.index != idx or slot.tick != tick or not slot.buffer or slot.pitch < w:
            raise RuntimeError(f"native_luma buffer mismatch at frame {idx}")
        if compact and not slot.packed:
            rc = store.lib.luma_pack_one(store.ptr, C.byref(slot))
            if rc != 0:
                raise MemoryError(f"luma_pack_one failed ({rc})")
        if not store.lib.luma_check_one(store.ptr, C.byref(slot)):
            raise RuntimeError(f"native_luma witness check failed at frame {idx}")
        backing = (C.c_uint8 * ((h - 1) * slot.pitch + w)).from_address(slot.pixels)
        backing._luma_owner = self
        y = np.ndarray((h, w), dtype=np.uint8, buffer=backing, strides=(slot.pitch, 1))
        y.setflags(write=False)
        return y


class _Block:
    """One batch of native LumaHeld entries owned by the reader until handed off or freed."""

    def __init__(self, store: _LumaStore, n: int) -> None:
        self.store = store
        self.arr = (LumaHeld * n)()
        self.n = n

    def take_owner(self, offset: int, *, pack_now: bool = False) -> _Owner:
        entry = self.arr[offset]
        if pack_now and not entry.packed:
            rc = self.store.lib.luma_pack_one(self.store.ptr, C.byref(entry))
            if rc != 0:
                raise MemoryError(f"luma_pack_one failed ({rc})")
        return _Owner(self.store, entry)

    def free(self) -> None:
        if self.arr is not None:
            self.store.drop_array(self.arr, self.n)
            self.arr = None


class NativeLumaSource:
    """Single-pass in-process H.264 400x225 gray + optional native-Y R11 frame source."""

    native_inproc = True

    def __init__(
        self,
        video_path: str,
        proc_res: tuple[int, int],
        *,
        total: int | None = None,
        decode_threads: int | None = None,
        dll_path: str | None = None,
        cancel_exc_cls: type[BaseException] = RuntimeError,
    ) -> None:
        self._closed = True
        self._handle: C.c_void_p | None = None
        self._store: _LumaStore | None = None
        self._route: _CutRoute | None = None
        self._pending: deque = deque()
        self._current_block: _Block | None = None
        self._gate: threading.Event | None = None
        self._future = None
        self._cancel = threading.Event()
        self._worker: ThreadPoolExecutor | None = None
        self.store_counts: dict[str, int] = {}

        if tuple(int(v) for v in proc_res) != (LUMA_W, LUMA_H):
            raise NativeLumaUnsupported(f"proc_res={proc_res} != ({LUMA_W}, {LUMA_H})")
        loaded = load_library(dll_path)
        if loaded is None:
            raise NativeLumaUnsupported("native_luma DLL unavailable")
        self.lib, self.dll_path = loaded
        self.video_path = video_path
        self.proc_res = (LUMA_W, LUMA_H)
        self._cancel_exc_cls = cancel_exc_cls
        threads = (
            max(1, int(decode_threads))
            if decode_threads is not None
            else min(16, max(4, os.cpu_count() or 8))
        )
        handle = C.c_void_p()
        meta = (C.c_int * 6)()
        rc = int(self.lib.luma_open(C.byref(handle), video_path.encode("utf-8"), threads, 1, meta))
        if rc != 0 or not handle:
            raise NativeLumaUnsupported(f"luma_open rejected input (rc={rc})")

        self._handle = handle
        self._closed = False
        try:
            self.shape = (int(meta[0]), int(meta[1]))
            self.timescale = int(meta[2])
            self.decode_threads = int(meta[3])
            if total is None:
                cap = gpu_caps.open_video_capture(video_path)
                try:
                    total = sanitize_cv_total_frames(cap.get(cv2.CAP_PROP_FRAME_COUNT)) if cap is not None else 0
                finally:
                    if cap is not None:
                        cap.release()
            self.total = sanitize_cv_total_frames(total)
            self.decoded = 0
            self.decoded_video_clock: dict | None = None
            self._pts: list[int] = []
            self._dur: list[int] = []
            self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="luma-dec")
        except BaseException:
            self.close()
            raise

    def include_detail(
        self,
        region: tuple[int, int, int, int],
        *,
        native_luma: bool = False,
    ) -> None:
        if not native_luma:
            raise ValueError("NativeLumaSource only supports native_luma=True detail observers")
        if self.decoded > 0 or self._future is not None or self._store is not None:
            raise ValueError("须在全片解码前设置原尺寸区域")
        self._store = _LumaStore(self.lib, region, copy_mode=False)
        self._route = _CutRoute()

    def batch_diffs(self, batch_arr: np.ndarray, prev: np.ndarray | None) -> np.ndarray:
        return luma_batch_diffs(batch_arr, prev, self.lib)

    def _fetch(self, n: int, gate: threading.Event | None):
        buf = np.empty(n * LUMA_WH + 128, dtype=np.uint8)
        pts = np.empty(n, dtype=np.int64)
        dur = np.empty(n, dtype=np.int64)
        if self._store is None:
            if self._cancel.is_set():
                return buf[:0].reshape(0, LUMA_H, LUMA_W), pts[:0], dur[:0], None
            got = int(self.lib.luma_read(self._handle, buf.ctypes.data, pts.ctypes.data, dur.ctypes.data, n))
            if got < 0:
                raise RuntimeError(f"进程内解码失败（错误码 {got}，源视频可能损坏或流参数变化）")
            return buf[: got * LUMA_WH].reshape(got, LUMA_H, LUMA_W), pts[:got], dur[:got], None

        if gate is not None:
            gate.wait()
        if self._cancel.is_set():
            return buf[:0].reshape(0, LUMA_H, LUMA_W), pts[:0], dur[:0], None
        blk = _Block(self._store, n)
        try:
            got = int(
                self.lib.luma_read_keep(
                    self._handle,
                    self._store.ptr,
                    blk.arr,
                    buf.ctypes.data,
                    pts.ctypes.data,
                    dur.ctypes.data,
                    n,
                )
            )
            if got < 0:
                raise RuntimeError(f"进程内解码失败（错误码 {got}，源视频可能损坏或流参数变化）")
            return buf[: got * LUMA_WH].reshape(got, LUMA_H, LUMA_W), pts[:got], dur[:got], blk
        except BaseException:
            blk.free()
            raise

    def read_batch_array(self, n: int, cancel_event=None) -> np.ndarray:
        if cancel_event is not None and cancel_event.is_set():
            raise self._cancel_exc_cls()
        if n <= 0 or self.decoded_video_clock is not None:
            return np.empty((0, LUMA_H, LUMA_W), dtype=np.uint8)
        if self._current_block is not None:
            raise RuntimeError("上一批原亮度缓冲尚未交接")
        future, self._future = self._future, None
        arr, pts, dur, blk = self._fetch(n, None) if future is None else future.result()
        if cancel_event is not None and cancel_event.is_set():
            if blk is not None:
                blk.free()
            raise self._cancel_exc_cls()
        count = int(arr.shape[0])
        self.decoded += count
        if count:
            self._pts.extend(pts.tolist())
            self._dur.extend(dur.tolist())
            if blk is not None:
                self._current_block = blk
        elif blk is not None:
            blk.free()
        if count == n:
            self._gate = threading.Event() if self._store is not None else None
            self._future = self._worker.submit(self._fetch, n, self._gate)
        else:
            self._gate = None
            if self.decoded > 0:
                self.decoded_video_clock = {
                    "timescale": self.timescale,
                    "pts": self._pts,
                    "durations": self._dur,
                    "dimensions": self.shape,
                    "truncated": False,
                }
        return arr

    def read_batch(self, n: int, cancel_event=None) -> list[np.ndarray]:
        arr = self.read_batch_array(n, cancel_event=cancel_event)
        return [arr[i] for i in range(arr.shape[0])]

    def _emit_ready(self, observer, chosen: set[int]) -> None:
        route = self._route
        assert route is not None
        while self._pending and self._pending[0][0] < route.sent:
            idx, state, tick, owner = self._pending.popleft()
            if idx in chosen:
                chosen.remove(idx)
                if owner is None:
                    raise RuntimeError(f"native_luma missing frame {idx}")
                field = owner.view(idx, tick, compact=True)
            else:
                field = None
            observer.observe(idx, field, state, tick)
        if chosen:
            raise RuntimeError(f"native_luma unemitted frames: {sorted(chosen)[:5]}")

    def dispatch_detail(self, observer, emitted, cancel_event=None) -> None:
        if self._route is None or self._current_block is None:
            raise RuntimeError("native_luma detail path not initialized")
        blk, self._current_block = self._current_block, None
        gate = self._gate
        try:
            if observer.timescale is None:
                observer.timescale = self.timescale
            start = self._route.i
            for offset, st in enumerate(emitted):
                self._route.push(int(st), self._pts[start + offset], self.timescale)
            chosen = set(self._route.drain(eof=False))
            stop = self._route.i
            keep = set(self._route.want)
            tail = max(self._route.normal, len(self._route.gap))
            if tail > 0:
                keep.update(range(stop - tail, stop))
            for i in range(start, stop):
                owner = (
                    blk.take_owner(i - start, pack_now=True)
                    if (i in chosen or i in keep)
                    else None
                )
                self._pending.append((i, int(emitted[i - start]), self._pts[i], owner))
        finally:
            blk.free()
            if gate is not None:
                gate.set()
        if cancel_event is not None and cancel_event.is_set():
            raise self._cancel_exc_cls()
        self._emit_ready(observer, chosen)

    def finish_detail(self, observer) -> None:
        if self._route is None:
            return
        if observer.timescale is None:
            observer.timescale = self.timescale
        chosen = set(self._route.drain(eof=True))
        self._emit_ready(observer, chosen)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._cancel.set()
        if self._gate is not None:
            self._gate.set()
        if self._worker is not None:
            self._worker.shutdown(wait=True)
            self._worker = None
        if self._current_block is not None:
            self._current_block.free()
            self._current_block = None
        if self._future is not None:
            if not self._future.cancelled() and self._future.exception() is None:
                blk = self._future.result()[3]
                if blk is not None:
                    blk.free()
            self._future = None
        self._pending.clear()
        if self._handle is not None:
            self.lib.luma_close(self._handle)
            self._handle = None
        if self._store is not None:
            self.store_counts = self._store.close()
            self._store = None

    def __del__(self) -> None:
        if not getattr(self, "_closed", True):
            self.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def try_open_source(
    video_path: str,
    proc_res: tuple[int, int],
    *,
    total: int | None = None,
    decode_threads: int | None = None,
    dll_path: str | None = None,
    cancel_exc_cls: type[BaseException] = RuntimeError,
) -> NativeLumaSource | None:
    """Try opening the portable native H.264 decoder; return None to fall back cleanly."""
    try:
        return NativeLumaSource(
            video_path,
            proc_res,
            total=total,
            decode_threads=decode_threads,
            dll_path=dll_path,
            cancel_exc_cls=cancel_exc_cls,
        )
    except NativeLumaUnsupported:
        return None

