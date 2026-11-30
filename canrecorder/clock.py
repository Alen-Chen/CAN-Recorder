"""High-resolution host wall-clock timestamps."""
from __future__ import annotations

import ctypes
import time

_FILETIME_UNIX_EPOCH = 116444736000000000
_FILETIME_TICKS_PER_SECOND = 10_000_000


class _FileTime(ctypes.Structure):
    _fields_ = [('low', ctypes.c_uint32), ('high', ctypes.c_uint32)]


try:
    _get_system_time_precise = (
        ctypes.windll.kernel32.GetSystemTimePreciseAsFileTime)
    _get_system_time_precise.argtypes = [ctypes.POINTER(_FileTime)]
    _get_system_time_precise.restype = None
except AttributeError:
    _get_system_time_precise = None


def wall_time() -> float:
    """Return Unix epoch seconds using Windows' sub-microsecond wall clock."""
    if _get_system_time_precise is None:
        return time.time()
    value = _FileTime()
    _get_system_time_precise(ctypes.byref(value))
    ticks = (value.high << 32) | value.low
    return (ticks - _FILETIME_UNIX_EPOCH) / _FILETIME_TICKS_PER_SECOND
