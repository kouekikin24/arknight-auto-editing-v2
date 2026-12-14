"""Bind dependent readers to the same source recording."""

from contextlib import contextmanager, suppress
import os
import shutil
from tempfile import TemporaryDirectory


class SourceGuardError(OSError):
    """The chosen source could not be protected for a scoped operation."""


if os.name == 'nt':
    import ctypes
    from ctypes import wintypes

    _GENERIC_READ = 0x80000000
    _FILE_SHARE_READ = 1
    _OPEN_EXISTING = 3
    _FILE_ATTRIBUTE_NORMAL = 0x80
    _INVALID_HANDLE = ctypes.c_void_p(-1).value
    _LOCAL_DRIVE_TYPES = {2, 3, 5, 6}
    _SHARING_ERRORS = {32, 33}
    _EXTENDED_PATH = '\\\\?\\'

    _kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    _create_file = _kernel.CreateFileW
    _create_file.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                             wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    _create_file.restype = wintypes.HANDLE
    _close_handle = _kernel.CloseHandle
    _close_handle.argtypes = (wintypes.HANDLE,)
    _close_handle.restype = wintypes.BOOL
    _final_path = _kernel.GetFinalPathNameByHandleW
    _final_path.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
    _final_path.restype = wintypes.DWORD
    _drive_type = _kernel.GetDriveTypeW
    _drive_type.argtypes = (wintypes.LPCWSTR,)
    _drive_type.restype = wintypes.UINT
    _get_file_info = _kernel.GetFileInformationByHandleEx
    _get_file_info.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    _get_file_info.restype = wintypes.BOOL

    class _FileBasicInfo(ctypes.Structure):
        _fields_ = [('created', ctypes.c_longlong), ('accessed', ctypes.c_longlong),
                    ('written', ctypes.c_longlong), ('changed', ctypes.c_longlong),
                    ('attributes', wintypes.DWORD)]


def file_change_time(stream, st):
    """Return a change timestamp from the same open handle as the sampled bytes."""
    if os.name != 'nt':
        return st.st_ctime_ns
    import msvcrt

    info = _FileBasicInfo()
    if _get_file_info(msvcrt.get_osfhandle(stream.fileno()), 0, ctypes.byref(info), ctypes.sizeof(info)):
        return info.changed * 100 if info.changed > 0 else None
    return None


def _windows_local_path(path):
    if path.startswith(_EXTENDED_PATH):
        path = path[len(_EXTENDED_PATH):]
    drive, tail = os.path.splitdrive(path)
    if len(drive) != 2 or drive[1] != ':' or ':' in tail or _drive_type(drive + '\\') not in _LOCAL_DRIVE_TYPES:
        raise SourceGuardError('战斗范围模式需要位于本机磁盘上的原录像，请复制到本机后重试')
    return _EXTENDED_PATH + path


def _path_from_handle(handle, *, local_only=True):
    size = _final_path(handle, None, 0, 0)
    if not size:
        raise ctypes.WinError(ctypes.get_last_error())
    buffer = ctypes.create_unicode_buffer(size)
    copied = _final_path(handle, buffer, size, 0)
    if not copied:
        raise ctypes.WinError(ctypes.get_last_error())
    if copied >= size:
        raise SourceGuardError('保护期间原录像的路径发生变化，请重新加载录像后重试')
    return _windows_local_path(buffer.value) if local_only else buffer.value


@contextmanager
def _windows_source(video_path, *, local_only=True):
    local_path = os.path.abspath(video_path)
    if local_only:
        local_path = _windows_local_path(local_path)
    handle = _create_file(local_path, _GENERIC_READ, _FILE_SHARE_READ, None,
                          _OPEN_EXISTING, _FILE_ATTRIBUTE_NORMAL, None)
    if handle == _INVALID_HANDLE:
        error = ctypes.WinError(ctypes.get_last_error())
        if error.winerror in _SHARING_ERRORS:
            raise SourceGuardError('原录像正在被写入或移动，请结束录制或关闭正在修改它的程序后重试') from error
        raise SourceGuardError(f'无法保护原录像，请检查文件是否存在或可读取。\n{error}') from error
    try:
        try:
            protected_path = _path_from_handle(handle, local_only=local_only)
        except SourceGuardError:
            raise
        except OSError as error:
            raise SourceGuardError(f'无法确认原录像的本机路径，请重新加载录像后重试。\n{error}') from error
        if not local_only:
            # 保留普通模式的规范路径拼写，使已建立的预览和关键帧缓存仍能复用。
            with suppress(OSError):
                canonical = os.path.realpath(local_path)
                if os.path.samefile(protected_path, canonical):
                    protected_path = canonical
        yield protected_path
    finally:
        if not _close_handle(handle):
            raise SourceGuardError('无法释放原录像的读取保护') from ctypes.WinError(ctypes.get_last_error())


@contextmanager
def _snapshot_source(video_path):
    with TemporaryDirectory(prefix='arknight-source-') as directory:
        snapshot = os.path.join(directory, os.path.basename(video_path))
        try:
            shutil.copyfile(video_path, snapshot)
        except OSError as error:
            raise SourceGuardError(f'无法创建原录像的分析副本，请检查读取权限和剩余磁盘空间。\n{error}') from error
        yield snapshot


@contextmanager
def protect_source(video_path, *, local_only=True):
    """Yield a protected path for all readers. Scoped analysis/export require a local Windows file."""
    path = os.fspath(video_path)
    guard = _windows_source(path, local_only=local_only) if os.name == 'nt' else _snapshot_source(path)
    with guard as protected_path:
        yield protected_path
