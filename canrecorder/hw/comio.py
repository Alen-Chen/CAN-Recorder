"""Small Win32 COM-port driver so the serial backends need no third-party package.

pyserial is used when installed; otherwise CreateFileW/ReadFile/WriteFile via
ctypes. Reads are non-blocking: the timeouts ask for 'whatever is buffered,
right now' so the RX threads keep their own cadence.
"""
from __future__ import annotations


class ComError(RuntimeError):
    """COM open/read/write failure with a Windows-flavoured hint."""


def _open_win32(port: str, baud: int):
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.windll.kernel32
    GENERIC_READ, GENERIC_WRITE = 0x80000000, 0x40000000
    OPEN_EXISTING = 3
    INVALID = ctypes.c_void_p(-1).value
    name = port if port.startswith('\\\\') else f'\\\\.\\{port}'
    handle = kernel32.CreateFileW(name, GENERIC_READ | GENERIC_WRITE, 0,
                                  None, OPEN_EXISTING, 0, None)
    if handle in (None, INVALID):
        err = kernel32.GetLastError()
        raise ComError(
            f'cannot open {port} (error {err}) - the port is held by another '
            'program (vendor tool?) or does not exist')
    try:
        dcb = ctypes.create_string_buffer(128)   # DCB is < 128 bytes on x64

        class Commtimeouts(ctypes.Structure):
            _fields_ = [(n, wintypes.DWORD) for n in (
                'ReadIntervalTimeout', 'ReadTotalTimeoutMultiplier',
                'ReadTotalTimeoutConstant', 'WriteTotalTimeoutMultiplier',
                'WriteTotalTimeoutConstant')]

        MAXDWORD = 0xFFFFFFFF
        # Interval+TotalMultiplier MAXDWORD + constant 1 ms: return immediately
        # with whatever is buffered.
        t = Commtimeouts(MAXDWORD, MAXDWORD, 1, 0, 0)
        kernel32.GetCommState(handle, dcb)
        import struct as _s
        # DCB layout: DWORD DCBlength; DWORD BaudRate; ... - baud lives at offset 4.
        _s.pack_into('<I', dcb, 4, baud)
        kernel32.SetCommState(handle, dcb)
        kernel32.SetupComm(handle, 64 * 1024, 4 * 1024)
        kernel32.SetCommTimeouts(handle, ctypes.byref(t))
    except Exception:
        kernel32.CloseHandle(handle)
        raise
    return _Win32Com(kernel32, handle)


class _Win32Com:
    def __init__(self, kernel32, handle):
        import ctypes
        self._k = kernel32
        self._h = handle
        self._ctypes = ctypes
        self._buf = (ctypes.c_char * 65536)()
        self._got = ctypes.c_uint32(0)

    def read(self, n: int) -> bytes:
        import ctypes
        n = min(n, 65536)
        ok = self._k.ReadFile(self._h, self._buf, n,
                              ctypes.byref(self._got), None)
        if not ok:
            return b''
        return bytes(self._buf[:self._got.value])

    def write(self, data: bytes) -> int:
        import ctypes
        done = ctypes.c_uint32(0)
        ok = self._k.WriteFile(self._h, data, len(data),
                               ctypes.byref(done), None)
        if not ok:
            raise ComError('COM write failed - device unplugged?')
        return done.value

    def close(self) -> None:
        try:
            self._k.CloseHandle(self._h)
        except Exception:
            pass


def open_com(port: str, baud: int = 2_000_000):
    """Return a {read, write, close} object for the given COM port."""
    try:
        import serial
    except ImportError:
        return _open_win32(port, baud)
    try:
        return serial.Serial(port=port, baudrate=baud, timeout=0.001,
                             write_timeout=1.0)
    except Exception as e:      # pyserial errors are class soup; normalise
        raise ComError(f'cannot open {port}: {e} - close the vendor tool '
                       'holding the port and retry') from e
