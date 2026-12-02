"""High-resolution host wall-clock timestamps."""
from __future__ import annotations

import ctypes
import time

_FILETIME_UNIX_EPOCH = 116444736000000000
_FILETIME_TICKS_PER_SECOND = 10_000_000


class _FileTime(ctypes.Structure):
    _fields_ = [('low', ctypes.c_uint32), ('high', ctypes.c_uint32)]


# Each module needs its OWN function-pointer type.  ctypes caches a single
# _FuncPtr per (dll, export) for the whole process, so assigning .argtypes on
# the object that windll.kernel32.GetSystemTimePreciseAsFileTime hands back
# rewrites the prototype for *every* importer.  canrecorder.clock and the skill's
# scripts/clock.py are mirrors that each declare their own _FileTime class, and
# to ctypes those are different types: importing both made the loser's
# wall_time() raise "expected LP__FileTime instance instead of pointer to
# _FileTime".  Building a private WINFUNCTYPE from the export address keeps the
# two modules independent.
_proto = ctypes.WINFUNCTYPE(None, ctypes.POINTER(_FileTime))
try:
    _addr = ctypes.cast(
        ctypes.windll.kernel32.GetSystemTimePreciseAsFileTime,
        ctypes.c_void_p).value
    _get_system_time_precise = _proto(_addr) if _addr else None
except (AttributeError, OSError, ValueError):
    _get_system_time_precise = None


def wall_time() -> float:
    """Return Unix epoch seconds using Windows' sub-microsecond wall clock."""
    if _get_system_time_precise is None:
        return time.time()
    value = _FileTime()
    _get_system_time_precise(ctypes.byref(value))
    ticks = (value.high << 32) | value.low
    return (ticks - _FILETIME_UNIX_EPOCH) / _FILETIME_TICKS_PER_SECOND


# ---------------------------------------------------------------------------
# offline selftest (mirrors .claude/skills/usb-can-analyzer/scripts/clock.py)
# ---------------------------------------------------------------------------
def selftest() -> int:
    """The FileTime conversion, the pre-Win8 fallback, and the step size."""
    global _get_system_time_precise

    expected = 1_795_161_938 * _FILETIME_TICKS_PER_SECOND + 2_439_210
    filetime = expected + _FILETIME_UNIX_EPOCH

    def fake(output):
        got = ctypes.cast(output, ctypes.POINTER(_FileTime)).contents
        got.low = filetime & 0xFFFFFFFF
        got.high = filetime >> 32

    real = _get_system_time_precise
    try:
        _get_system_time_precise = fake
        assert abs(wall_time() - 1_795_161_938.243921) < 1e-9, wall_time()

        _get_system_time_precise = None         # pretend it is Windows 7
        assert abs(wall_time() - time.time()) < 1.0, \
            'the fallback is not the wall clock'
    finally:
        _get_system_time_precise = real

    if real is not None:
        # Consecutive reads must differ: time.time() gives 1-3 distinct
        # values per 20 000 reads, so this fails without the precise API.
        stamps = [wall_time() for _ in range(2000)]
        assert stamps == sorted(stamps), 'the wall clock went backwards'
        assert len(set(stamps)) > 1900, \
            f'only {len(set(stamps))}/2000 distinct stamps - coarse ticks'
    print('clock selftest PASS (FileTime conversion, pre-Win8 fallback, '
          'sub-microsecond steps)')
    return 0


if __name__ == '__main__':
    import argparse
    import sys
    ap = argparse.ArgumentParser(description='wall clock selftest')
    ap.add_argument('cmd', choices=['selftest'])
    args = ap.parse_args()
    sys.exit(selftest() if args.cmd == 'selftest' else 2)
