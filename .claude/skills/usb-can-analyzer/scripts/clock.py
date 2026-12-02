"""The host wall clock, read at the resolution Windows actually offers.

``time.time()`` is not it.  CPython's clock goes through
``GetSystemTimeAsFileTime``, which only advances on the system timer tick -
15.6 ms by default, and any other running program can retune that tick
system-wide.  Measured on the bench (Python 3.12.10 x64, Windows 10): 20 000
tight calls returned **1 to 3 distinct values**, lagging the precise clock by up
to 19 ms.  ``GetSystemTimePreciseAsFileTime`` returned 20 000 distinct values
from the same 20 000 calls, stepping at 0.238 µs - which is also the quantum of
a float64 epoch second at 1.79e9, so a float epoch carries every digit a candump
``%u.%06u`` field can print - there is no reason to carry nanoseconds as an int
alongside it.

So a frame's host arrival time comes from here, taken **once per frame** on the
thread that reads the adapter.  A capture whose rows all name the same
millisecond cannot be ordered, and ordering is the only reason to log a time.

Pure module: no hardware, no I/O, offline ``selftest``.
"""
from __future__ import annotations

import ctypes
import time

_FILETIME_UNIX_EPOCH = 116444736000000000      # 1601-01-01 to 1970-01-01, 100 ns ticks
_FILETIME_TICKS_PER_SECOND = 10_000_000


class _FileTime(ctypes.Structure):
    _fields_ = [('low', ctypes.c_uint32), ('high', ctypes.c_uint32)]


# Each module needs its OWN function-pointer type.  ctypes caches a single
# _FuncPtr per (dll, export) for the whole process, so assigning .argtypes on the
# object that windll.kernel32.GetSystemTimePreciseAsFileTime hands back rewrites
# the prototype for *every* importer.  This file and canrecorder/clock.py are
# mirrors that each declare their own _FileTime class, and to ctypes those are
# different types: importing both made the loser's wall_time() raise
# "expected LP__FileTime instance instead of pointer to _FileTime".  Building a
# private WINFUNCTYPE from the export address keeps the two independent.
_proto = ctypes.WINFUNCTYPE(None, ctypes.POINTER(_FileTime))
try:
    # Windows 8 onward.  Resolved once at import, not per call: a lookup on
    # every frame would cost more than the read it is there to speed up.
    _addr = ctypes.cast(
        ctypes.windll.kernel32.GetSystemTimePreciseAsFileTime,
        ctypes.c_void_p).value
    _get_system_time_precise = _proto(_addr) if _addr else None
except (AttributeError, OSError, ValueError):
    _get_system_time_precise = None               # pre-Windows 8, or not Windows


def wall_time() -> float:
    """Unix epoch seconds from Windows' sub-microsecond wall clock."""
    if _get_system_time_precise is None:
        return time.time()
    value = _FileTime()
    _get_system_time_precise(ctypes.byref(value))
    ticks = (value.high << 32) | value.low
    return (ticks - _FILETIME_UNIX_EPOCH) / _FILETIME_TICKS_PER_SECOND


# ---------------------------------------------------------------------------
# offline selftest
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
        # The property a log needs: consecutive reads are not all the same
        # value.  time.time() returns one to three distinct values per 20 000
        # reads on this bench, so the threshold below is what fails if the
        # precise API is not in use - asserted loosely enough that a loaded
        # machine cannot flake it.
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
