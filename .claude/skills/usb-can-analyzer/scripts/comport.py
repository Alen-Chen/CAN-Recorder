#!/usr/bin/env python3
"""Shared COM-port transport and USB-vendor discovery for the serial backends.

Every serial adapter family this skill drives (ZQWL, CANable 2.0) is a USB CDC
device that Windows exposes as a plain COM port, so they all need the same two
things: a way to open a port without demanding pyserial, and a way to ask
"which COM ports belong to USB vendor <vid>?".  That is this module.  The
protocol-aware layers (`zqwl_device.py`, `canable_device.py`) sit on top of it
and never touch Win32 or the registry themselves.

Nothing here imports pyserial at module level: `open_port(..., io='auto')`
prefers it and falls back to the built-in Win32 driver, and `find_usb_ports()`
prefers `serial.tools.list_ports` and falls back to the registry, so the skill
still works on a stdlib-only interpreter.

    from comport import open_port, find_usb_ports
    print(find_usb_ports(0x16D0))            # [{'port': 'COM5', 'vid': ..}, ..]
    with open_port('COM5', 115200) as port:
        port.write(b'V\r')
        print(port.read(200))
"""
from __future__ import annotations

import ctypes
import os
import re

DEFAULT_BAUD = 2_000_000
READ_TIMEOUT = 0.2


class ComError(RuntimeError):
    """Port could not be opened or used; the message carries the suggested fix."""


# ---------------------------------------------------------------------------
# serial transport: pyserial when available, plain Win32 otherwise
# ---------------------------------------------------------------------------
class WinCom:
    """Minimal blocking Win32 COM port (keeps the skill dependency-free)."""

    GENERIC_READ, GENERIC_WRITE = 0x80000000, 0x40000000
    OPEN_EXISTING = 3
    INVALID = ctypes.c_void_p(-1).value

    class DCB(ctypes.Structure):
        _fields_ = [('DCBlength', ctypes.c_uint32), ('BaudRate', ctypes.c_uint32),
                    ('flags', ctypes.c_uint32), ('wBytes', ctypes.c_uint16),
                    ('wParity', ctypes.c_uint16), ('wStopBits', ctypes.c_uint16),
                    ('bEofChar', ctypes.c_uint8), ('bErrorChar', ctypes.c_uint8),
                    ('bParityChar', ctypes.c_uint8), ('bTxChar', ctypes.c_uint8),
                    ('wReserved', ctypes.c_uint16), ('XonLim', ctypes.c_uint16),
                    ('XoffLim', ctypes.c_uint16), ('ByteSize', ctypes.c_uint8),
                    ('Parity', ctypes.c_uint8), ('StopBits', ctypes.c_uint8),
                    ('XonChar', ctypes.c_char), ('XoffChar', ctypes.c_char),
                    ('ErrorChar', ctypes.c_char), ('EofChar', ctypes.c_char),
                    ('EvtChar', ctypes.c_char), ('wReserved1', ctypes.c_uint16)]

    class TIMEOUTS(ctypes.Structure):
        _fields_ = [('ReadIntervalTimeout', ctypes.c_uint32),
                    ('ReadTotalTimeoutMultiplier', ctypes.c_uint32),
                    ('ReadTotalTimeoutConstant', ctypes.c_uint32),
                    ('WriteTotalTimeoutMultiplier', ctypes.c_uint32),
                    ('WriteTotalTimeoutConstant', ctypes.c_uint32)]

    class STAT(ctypes.Structure):
        _fields_ = [('fCts', ctypes.c_uint32), ('fDsr', ctypes.c_uint32),
                    ('fRing', ctypes.c_uint32), ('fDtr', ctypes.c_uint32),
                    ('fXon', ctypes.c_uint32), ('fLsr', ctypes.c_uint32),
                    ('fRlsd', ctypes.c_uint32), ('cbInQue', ctypes.c_uint32),
                    ('cbOutQue', ctypes.c_uint32)]

    DEFAULT_HINTS = {
        2: 'no such COM port - check the plug and the vendor CDC driver, or '
           'name the port with --port.',
        5: 'access denied - close the vendor GUI or any other program holding '
           'the port.',
        33: 'the port is being used by another process.',
    }

    def __init__(self, port: str, baud: int, timeout: float = READ_TIMEOUT,
                 hints: dict = None):
        if os.name != 'nt':
            raise ComError('the built-in COM driver is Windows only; '
                           'run: pip install pyserial')
        k32 = ctypes.windll.kernel32
        k32.CreateFileW.restype = ctypes.c_void_p
        k32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32,
                                    ctypes.c_uint32, ctypes.c_void_p,
                                    ctypes.c_uint32, ctypes.c_uint32,
                                    ctypes.c_void_p]
        k32.GetLastError.restype = ctypes.c_uint32
        name = port if port.startswith('\\\\.\\') else f'\\\\.\\{port}'
        self._k32, self.port, self.baudrate = k32, port, baud
        h = k32.CreateFileW(name, self.GENERIC_READ | self.GENERIC_WRITE, 0,
                            None, self.OPEN_EXISTING, 0, None)
        if h in (None, self.INVALID):
            err = k32.GetLastError()
            table = dict(self.DEFAULT_HINTS)
            table.update(hints or {})
            msg = table.get(err, 'is the CDC driver installed and the device '
                                 'plugged in?')
            raise ComError(f'cannot open {port} (Win32 error {err}): {msg}')

        self._h = h
        k32.SetupComm(h, 0, 1 << 20)
        dcb = self.DCB()
        dcb.DCBlength = ctypes.sizeof(self.DCB)
        if not k32.GetCommState(h, ctypes.byref(dcb)):
            self.close()
            raise ComError(
                f'{port} is not a usable serial port (GetCommState failed, '
                'Win32 error ' + str(k32.GetLastError()) + '). Check the name '
                'against Device Manager and the list command.')
        dcb.BaudRate = baud
        dcb.flags = 0x0001 | (0x01 << 12)          # fBinary | fRtsControl=ENABLE
        dcb.ByteSize, dcb.Parity, dcb.StopBits = 8, 0, 1
        if not k32.SetCommState(h, ctypes.byref(dcb)):
            self.close()
            raise ComError(f'SetCommState({port}, {baud} 8N1) failed')
        k32.SetCommTimeouts(h, ctypes.byref(self.TIMEOUTS(0, 0, 200, 0, 2000)))
        self.purge(0x01 | 0x02)

    def purge(self, mask: int) -> None:
        self._k32.PurgeComm(self._h, mask)

    def reset_input_buffer(self) -> None:
        self.purge(0x01)

    def in_waiting(self) -> int:
        st = self.STAT()
        if not self._k32.ClearCommError(self._h,
                                        ctypes.byref(ctypes.c_uint32()),
                                        ctypes.byref(st)):
            return 0
        return int(st.cbInQue)

    def read(self, n: int = 8192) -> bytes:
        buf = ctypes.create_string_buffer(n)
        got = ctypes.c_uint32()
        if not self._k32.ReadFile(self._h, buf, n, ctypes.byref(got), None):
            return b''
        return buf.raw[:got.value]

    def write(self, data: bytes) -> int:
        put = ctypes.c_uint32()
        if not self._k32.WriteFile(self._h, bytes(data), len(data),
                                   ctypes.byref(put), None):
            raise ComError(f'write to {self.port} failed '
                           '(device unplugged or reset while writing?)')
        return int(put.value)

    def close(self) -> None:
        if getattr(self, '_h', None) not in (None, self.INVALID):
            self._k32.CloseHandle(self._h)
            self._h = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def open_port(port: str, baud: int = DEFAULT_BAUD, timeout: float = READ_TIMEOUT,
              io: str = 'auto', port_hints: dict = None):
    """Open a CDC port.  io: 'auto' (pyserial, then Win32), 'pyserial', 'win32'.

    `port_hints` maps a Win32 error number to a vendor-specific sentence, so
    each backend can name the program that is probably holding its port.
    """
    if io in ('auto', 'pyserial'):
        try:
            import serial
        except ImportError:
            if io == 'pyserial':
                raise ComError('pyserial is not installed. '
                               'Run: pip install pyserial')
        else:
            try:
                return serial.Serial(port=port, baudrate=baud, bytesize=8,
                                     parity='N', stopbits=1, timeout=timeout,
                                     write_timeout=2.0)
            except Exception as e:                       # noqa: BLE001
                if io == 'pyserial':
                    raise ComError(f'cannot open {port}: {e}')
    return WinCom(port, baud, timeout, hints=port_hints)


# ---------------------------------------------------------------------------
# discovery: which COM ports belong to a given USB vendor?
# ---------------------------------------------------------------------------
def _hwid_is_vid(hwid: str, parsed_vid, want_vid: int) -> bool:
    """Does this pyserial port description refer to USB vendor `want_vid`?

    pyserial reports the USB identity in three different shapes depending on
    version and driver, and all three occur in the field:

        .vid / .pid parsed ints          vid=0x3562 pid=0x0100
        raw instance path                USB\\VID_3562&PID_0100\\777A6DAF0434
        Linux-style description string   USB VID:PID=3562:0100 SER=... LOCATION=1-2.1

    pyserial 3.5 on Windows uses the **third** form for usbser.sys CDC devices,
    which is what both supported serial adapters are.  Matching only the
    instance path therefore reported "no adapter" on a healthy, driver-correct
    device - the bug this three-way test exists to prevent.  The parsed ints
    are preferred because they are facts, not substrings a serial number could
    fake.
    """
    if parsed_vid is not None:
        return parsed_vid == want_vid
    return (f'VID_{want_vid:04X}' in hwid
            or f'VID:PID={want_vid:04X}' in hwid)


def _hwid_pid(hwid: str, pid):
    """PID from pyserial's parsed value, else from either textual form.

    'USB\\VID_3562&PID_0102\\...' (instance path) and 'USB VID:PID=3562:0100'
    (Linux-style) both occur.  The Linux-style form must be matched as a pair:
    a bare `PID=....` search would return the **vendor** id from `VID:PID=`.
    """
    if pid is not None:
        return pid
    m = re.search(r'VID:PID=[0-9A-F]{4}:([0-9A-F]{4})', hwid)
    if m:
        return int(m.group(1), 16)
    m = re.search(r'PID[_=]([0-9A-F]{4})', hwid)
    return int(m.group(1), 16) if m else None



def find_usb_ports(vid: int) -> list[dict]:
    """Every COM port whose USB identity carries vendor `vid`.

    Returns [{'port', 'vid', 'pid', 'serial', 'hwid'}] sorted by port name.
    pyserial's list_ports is used when installed, otherwise the registry
    (HKLM\\HARDWARE\\DEVICEMAP\\SERIALCOMM + the USB enum keys), so detection
    works with no third-party package at all.
    """
    found = []
    try:
        from serial.tools import list_ports
    except ImportError:
        found = _list_ports_from_registry(vid)
    else:
        for p in list_ports.comports():
            hwid = (p.hwid or '').upper()
            if not _hwid_is_vid(hwid, getattr(p, 'vid', None), vid):
                continue
            found.append({'port': p.device, 'vid': vid,
                          'pid': _hwid_pid(hwid, getattr(p, 'pid', None)),
                          'serial': p.serial_number or '', 'hwid': p.hwid})
    return sorted(found, key=lambda d: d['port'])


def _list_ports_from_registry(vid: int) -> list[dict]:
    """Stdlib-only COM enumeration: SERIALCOMM map + USB enum for VID/PID."""
    if os.name != 'nt':
        return []
    import winreg
    out = []
    try:
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                             r'HARDWARE\DEVICEMAP\SERIALCOMM')
    except OSError:
        return []
    known = []
    i = 0
    while True:
        try:
            name, value, _ = winreg.EnumValue(key, i)
        except OSError:
            break
        i += 1
        known.append((str(name).upper(), str(value)))
    winreg.CloseKey(key)
    base = r'SYSTEM\CurrentControlSet\Enum\USB'
    want = f'VID_{vid:04X}'
    try:
        usb = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base)
    except OSError:
        usb = None
    matched = {}
    if usb is not None:
        j = 0
        while True:
            try:
                dev = winreg.EnumKey(usb, j)
            except OSError:
                break
            j += 1
            if not dev.upper().startswith(want):
                continue
            pid = None
            for tok in dev.upper().split('&'):
                if tok.startswith('PID_'):
                    pid = int(tok[4:], 16)
            try:
                dk = winreg.OpenKey(usb, dev)
            except OSError:
                continue
            k = 0
            while True:
                try:
                    inst = winreg.EnumKey(dk, k)
                except OSError:
                    break
                k += 1
                try:
                    sub = winreg.OpenKey(dk, inst + r'\Device Parameters')
                    pname, _ = winreg.QueryValueEx(sub, 'PortName')
                    winreg.CloseKey(sub)
                except OSError:
                    continue
                matched[str(pname).upper()] = pid
            winreg.CloseKey(dk)
        winreg.CloseKey(usb)
    for _name, port in known:
        if port.upper() in matched:
            out.append({'port': port, 'vid': vid, 'pid': matched[port.upper()],
                        'serial': '', 'hwid': f'USB VID:PID={vid:04x}:'
                                              f'{matched[port.upper()] or 0:04x}'})
    return out


def selftest() -> int:
    """Offline checks of the discovery matching - no hardware, no port opened."""
    assert ctypes.sizeof(WinCom.DCB) == 40, ctypes.sizeof(WinCom.DCB)
    # the pyserial shapes, including the one a real CANable 2.0 reports here
    assert _hwid_is_vid('USB VID:PID=16D0:117E SER=207830905330', None, 0x16D0)
    assert _hwid_is_vid('USB\\VID_16D0&PID_117E\\0001', None, 0x16D0)
    assert _hwid_is_vid('', 0x16D0, 0x16D0)
    assert not _hwid_is_vid('USB VID:PID=3562:0100', None, 0x16D0)
    assert not _hwid_is_vid('BTHENUM\\{00001101}', None, 0x16D0)
    assert not _hwid_is_vid('', 0x1234, 0x16D0)
    assert _hwid_pid('USB VID:PID=16D0:117E', None) == 0x117E
    assert _hwid_pid('USB\\VID_16D0&PID_117E\\1', None) == 0x117E
    assert _hwid_pid('nothing', 0x117E) == 0x117E
    assert _hwid_pid('nothing', None) is None
    assert isinstance(find_usb_ports(0x16D0), list)
    print('comport selftest PASS (Win32 DCB layout, discovery in every pyserial '
          'identity shape, registry fallback, pid extraction)')
    return 0


if __name__ == '__main__':
    import argparse
    import sys
    ap = argparse.ArgumentParser(description='COM transport selftest')
    ap.add_argument('cmd', choices=['selftest'])
    args = ap.parse_args()
    sys.exit(selftest() if args.cmd == 'selftest' else 2)




