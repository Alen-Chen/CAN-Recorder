"""ctypes binding for ControlCAN.dll (CANalyst-II / USBCAN-2A/2C, device type 4).

Struct layouts and the return-code convention follow the vendor API (see
.claude/skills/usb-can-analyzer/references/api.md). The DLL is 64-bit, so a
64-bit Python is required. Every failure raises ControlCanError carrying the
vendor return code and a concrete fix hint.
"""
from __future__ import annotations

import ctypes
import os
import sys

from canrecorder.clock import wall_time

VCI_USBCAN2 = 4
CHANNELS = 2
RECEIVE_LEN = 2500            # adapter buffer is ~2500 frames per channel
_OK, _FAIL, _ABSENT = 1, 0, 0xFFFFFFFF

# SJA1000 Timing0/Timing1 at 87.5 % sample point (references/baud_rates.md).
BAUD_TIMINGS = {
    20_000: (0x18, 0x1C), 33_330: (0x09, 0x6F), 40_000: (0x87, 0xFF),
    50_000: (0x09, 0x1C), 66_660: (0x04, 0x6F), 80_000: (0x83, 0xFF),
    83_330: (0x03, 0x6F), 100_000: (0x04, 0x1C), 125_000: (0x03, 0x1C),
    200_000: (0x81, 0xFA), 250_000: (0x01, 0x1C), 400_000: (0x80, 0xFA),
    500_000: (0x00, 0x1C), 666_000: (0x80, 0xB6), 800_000: (0x00, 0x16),
    1_000_000: (0x00, 0x14),
}
MODE_VALUES = ('normal', 'listen_only', 'selftest')
_MODE_BYTE = {'normal': 0, 'listen_only': 1, 'selftest': 2}


class ControlCanError(RuntimeError):
    """Any ControlCAN.dll failure, with the vendor code and the likely fix."""


class VCI_INIT_CONFIG(ctypes.Structure):
    _fields_ = [('AccCode', ctypes.c_uint32), ('AccMask', ctypes.c_uint32),
                ('Reserved', ctypes.c_uint32), ('Filter', ctypes.c_uint8),
                ('Timing0', ctypes.c_uint8), ('Timing1', ctypes.c_uint8),
                ('Mode', ctypes.c_uint8)]


class VCI_CAN_OBJ(ctypes.Structure):
    _fields_ = [('ID', ctypes.c_uint32), ('TimeStamp', ctypes.c_uint32),
                ('TimeFlag', ctypes.c_uint8), ('SendType', ctypes.c_uint8),
                ('RemoteFlag', ctypes.c_uint8), ('ExternFlag', ctypes.c_uint8),
                ('DataLen', ctypes.c_uint8), ('Data', ctypes.c_uint8 * 8),
                ('Reserved', ctypes.c_uint8 * 3)]


class VCI_BOARD_INFO(ctypes.Structure):
    _fields_ = [('hw_Version', ctypes.c_uint16), ('fw_Version', ctypes.c_uint16),
                ('dr_Version', ctypes.c_uint16), ('in_Version', ctypes.c_uint16),
                ('irq_Num', ctypes.c_uint16), ('can_Num', ctypes.c_uint16),
                ('str_Serial_Num', ctypes.c_char * 20),
                ('str_hw_Type', ctypes.c_char * 40),
                ('Reserved', ctypes.c_uint16 * 4)]


def parse_bitrate(value) -> int:
    """'500K', '1M', 500000 -> 500000; unknown values raise."""
    if isinstance(value, str):
        s = value.strip().upper().replace('BPS', '').replace(' ', '')
        try:
            if s.endswith('M'):
                bps = int(float(s[:-1]) * 1_000_000)
            elif s.endswith('K'):
                bps = int(float(s[:-1]) * 1000)
            else:
                bps = int(s)
        except ValueError:
            raise ControlCanError(f'cannot parse bitrate {value!r}') from None
    else:
        bps = int(value)
    if bps <= 0:
        raise ControlCanError(f'bitrate must be positive, got {bps}')
    return bps


def bitrate_to_timing(value) -> tuple[int, int]:
    """Bitrate -> (Timing0, Timing1); unsupported values raise with the list."""
    bps = parse_bitrate(value)
    if bps not in BAUD_TIMINGS:
        want = min(BAUD_TIMINGS, key=lambda b: abs(b - bps))
        if abs(want - bps) <= want * 0.005:      # accept near-misses like 500000
            bps = want
        else:
            raise ControlCanError(
                f'bitrate {bps} is not supported; pick one of '
                + ', '.join(f'{b // 1000}K' for b in sorted(BAUD_TIMINGS)))
    return BAUD_TIMINGS[bps]


def _dll_candidates() -> list[str]:
    env = (os.environ.get('CONTROLCAN_DLL') or '').strip()
    if env:
        return [env]
    base = getattr(sys, '_MEIPASS', None)      # frozen: --add-data payload
    if base:
        return [os.path.join(base, 'canrecorder', 'assets', 'ControlCAN.dll'),
                os.path.join(base, 'ControlCAN.dll')]
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(os.path.dirname(os.path.dirname(here)))
    return [os.path.join(here, 'assets', 'ControlCAN.dll'),
            os.path.join(root, 'canrecorder', 'assets', 'ControlCAN.dll'),
            os.path.join(root, 'example', 'CANalyst-II', 'ControlCAN.dll'),
            'ControlCAN.dll']


def load_dll() -> ctypes.WinDLL:
    """Load ControlCAN.dll from the known locations; raise with a fix hint."""
    tried = []
    for cand in _dll_candidates():
        try:
            return ctypes.WinDLL(cand)
        except OSError as e:
            tried.append(f'{cand}: {e}')
    raise ControlCanError(
        'ControlCAN.dll could not be loaded. Put the 64-bit DLL next to the exe '
        'or set CONTROLCAN_DLL to its full path. Tried:\n' + '\n'.join(tried))


def find_canalyst_devices() -> int:
    """Number of attached USBCAN-2 style boxes (works without OpenDevice)."""
    try:
        dll = load_dll()
    except ControlCanError:
        return 0
    try:
        fn = dll.VCI_FindUsbDevice2
    except AttributeError:
        return 0
    fn.argtypes = [ctypes.c_void_p]
    fn.restype = ctypes.c_uint32
    arr = (VCI_BOARD_INFO * 50)()
    n = fn(ctypes.byref(arr))
    return n if 0 <= n <= 50 else 0


class USBCAN:
    """One opened USBCAN-2 style box: open / configure / start / receive / close."""

    def __init__(self, dev_index: int = 0, dev_type: int = VCI_USBCAN2):
        self.dev_type = dev_type
        self.dev_index = dev_index
        self._dll: ctypes.WinDLL | None = None
        self._opened = False

    def _check(self, ret: int, what: str) -> int:
        if ret == _ABSENT:
            raise ControlCanError(
                f'{what}: device absent - check USB, reseat the cable, close '
                'the vendor CANTest tool (only one process may hold the box)')
        if ret != _OK:
            raise ControlCanError(f'{what} failed (code {ret}) - wrong device '
                                  'type/index or channel not initialised')
        return ret

    def open(self) -> None:
        if self._opened:
            return
        self._dll = load_dll()
        self._check(self._dll.VCI_OpenDevice(self.dev_type, self.dev_index, 0),
                    'VCI_OpenDevice')
        self._opened = True

    def close(self) -> None:
        if self._dll is not None and self._opened:
            self._dll.VCI_CloseDevice(self.dev_type, self.dev_index)
        self._opened = False

    def init_channel(self, channel: int, bitrate, mode: str = 'listen_only',
                     acc_code: int = 0, acc_mask: int = 0xFFFFFFFF) -> None:
        if mode not in _MODE_BYTE:
            raise ControlCanError(f'unknown mode {mode!r}')
        t0, t1 = bitrate_to_timing(bitrate)
        cfg = VCI_INIT_CONFIG(AccCode=acc_code, AccMask=acc_mask, Reserved=0,
                              Filter=1, Timing0=t0, Timing1=t1,
                              Mode=_MODE_BYTE[mode])
        self._check(self._dll.VCI_InitCAN(self.dev_type, self.dev_index,
                                          channel, ctypes.byref(cfg)),
                    f'VCI_InitCAN(ch{channel})')

    def start_channel(self, channel: int) -> None:
        self._check(self._dll.VCI_StartCAN(self.dev_type, self.dev_index,
                                           channel),
                    f'VCI_StartCAN(ch{channel})')

    def reset_channel(self, channel: int) -> None:
        self._check(self._dll.VCI_ResetCAN(self.dev_type, self.dev_index,
                                           channel),
                    f'VCI_ResetCAN(ch{channel})')

    def receive(self, channel: int) -> list[tuple]:
        """Drain the adapter buffer; returns (id, data, ext, remote, ts,
        received_at) tuples.

        received_at is the host wall clock, stamped per frame as the DLL
        buffer is read; the adapter's own TimeStamp is only a power-on
        counter and dates nothing outside this tool.
        """
        buf = (VCI_CAN_OBJ * RECEIVE_LEN)()
        fn = self._dll.VCI_Receive
        fn.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
                       ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int]
        fn.restype = ctypes.c_uint32
        n = fn(self.dev_type, self.dev_index, channel, ctypes.byref(buf),
               RECEIVE_LEN, 0)
        if n == _ABSENT:
            raise ControlCanError('VCI_Receive: device absent - USB link down')
        if n <= 0:
            return []
        out = []
        for i in range(min(int(n), RECEIVE_LEN)):
            o = buf[i]
            out.append((o.ID, bytes(o.Data[:o.DataLen]), bool(o.ExternFlag),
                        bool(o.RemoteFlag),
                        int(o.TimeStamp) if o.TimeFlag else 0,
                        wall_time()))
        return out

    def board_info(self) -> dict:
        info = VCI_BOARD_INFO()
        self._check(self._dll.VCI_ReadBoardInfo(self.dev_type, self.dev_index,
                                                ctypes.byref(info)),
                    'VCI_ReadBoardInfo')
        return {'hw_version': info.hw_Version, 'fw_version': info.fw_Version,
                'channels': info.can_Num or CHANNELS,
                'serial': info.str_Serial_Num.decode('ascii', 'replace'),
                'model': info.str_hw_Type.decode('ascii', 'replace')}

