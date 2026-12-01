"""ControlCAN ctypes bindings for Zhuhai CarThink / ZLG-compatible USB-CAN adapters.

Device type 4 (VCI_USBCAN2) covers USBCAN-2A / 2C / 2E-U / CANalyst-II style
adapters that ship with the vendor "CAN Tool" software.

This module is the **classic-CAN / ControlCAN.dll backend only**.  To write
code that works on either a CANalyst-II or a ZQWL USB-CAN(FD) adapter, import
``candev`` instead - it picks the right driver for you (see candev.py).

Return-code convention (from doc/4 API manual):
    1            = OK
    0            = operation failed
    0xFFFFFFFF   = device absent / USB link down (-1 as signed)

Key limits (from doc/13 usage notes):
    - VCI_OpenDevice / VCI_CloseDevice must be paired in the same process.
    - receive buffer: ~2500 frames per channel; read with Len=2500.
    - transmit buffer: ~10 frames per call; call interval >= 0.15 ms.
    - SendType=0 (auto-retry) is mandatory on multi-node buses.

Offline selftest (no hardware required):
    python controlcan.py selftest
"""
from __future__ import annotations

import argparse
import ctypes
import os
import sys
from dataclasses import dataclass

from clock import wall_time

VCI_USBCAN2 = 4
STATUS_OK = 1
STATUS_FAIL = 0
STATUS_NO_DEVICE = 0xFFFFFFFF

MODE_NORMAL, MODE_LISTEN_ONLY, MODE_SELFTEST = 0, 1, 2
MODES = {'normal': MODE_NORMAL, 'listen_only': MODE_LISTEN_ONLY,
         'listen-only': MODE_LISTEN_ONLY, 'monitor': MODE_LISTEN_ONLY,
         'selftest': MODE_SELFTEST, 'loopback': MODE_SELFTEST}

FILTER_ALL, FILTER_STD_ONLY, FILTER_EXT_ONLY = 1, 2, 3

SEND_NORMAL, SEND_SINGLE = 0, 1  # 0=auto-retry, 1=single shot

# Valid CANFD payload lengths.  ControlCAN.dll cannot send these; the list is
# here so that one CanFrame type can serve every backend of candev.py and be
# validated before it reaches a driver.  (Authoritative copy: zqwl_protocol.)
FD_DLC = [0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64]

# Timing0 (BTR0) / Timing1 (BTR1) for SJA1000 @16 MHz, sample point 87.5%, SJW=0.
# Source: doc/4 section 2.1.4. Do NOT go below 20 kbps (transceiver limit).
BAUD_RATES = {
    20000: (0x18, 0x1C), 33330: (0x09, 0x6F), 40000: (0x87, 0xFF),
    50000: (0x09, 0x1C), 66660: (0x04, 0x6F), 80000: (0x83, 0xFF),
    83330: (0x03, 0x6F), 100000: (0x04, 0x1C), 125000: (0x03, 0x1C),
    200000: (0x81, 0xFA), 250000: (0x01, 0x1C), 400000: (0x80, 0xFA),
    500000: (0x00, 0x1C), 666000: (0x80, 0xB6), 800000: (0x00, 0x16),
    1000000: (0x00, 0x14),
}


class ControlCanError(RuntimeError):
    pass


class VCI_INIT_CONFIG(ctypes.Structure):
    _fields_ = [("AccCode", ctypes.c_uint32),
                ("AccMask", ctypes.c_uint32),
                ("Reserved", ctypes.c_uint32),
                ("Filter", ctypes.c_uint8),
                ("Timing0", ctypes.c_uint8),
                ("Timing1", ctypes.c_uint8),
                ("Mode", ctypes.c_uint8)]


class VCI_CAN_OBJ(ctypes.Structure):
    _fields_ = [("ID", ctypes.c_uint32),
                ("TimeStamp", ctypes.c_uint32),
                ("TimeFlag", ctypes.c_uint8),
                ("SendType", ctypes.c_uint8),
                ("RemoteFlag", ctypes.c_uint8),
                ("ExternFlag", ctypes.c_uint8),
                ("DataLen", ctypes.c_uint8),
                ("Data", ctypes.c_uint8 * 8),
                ("Reserved", ctypes.c_uint8 * 3)]


class VCI_BOARD_INFO(ctypes.Structure):
    _fields_ = [("hw_Version", ctypes.c_uint16),
                ("fw_Version", ctypes.c_uint16),
                ("dr_Version", ctypes.c_uint16),
                ("in_Version", ctypes.c_uint16),
                ("irq_Num", ctypes.c_uint16),
                ("can_Num", ctypes.c_uint16),
                ("str_Serial_Num", ctypes.c_char * 20),
                ("str_hw_Type", ctypes.c_char * 40),
                ("Reserved", ctypes.c_uint16 * 4)]


class VCI_FILTER_RECORD(ctypes.Structure):
    _fields_ = [("ExtFrame", ctypes.c_uint32),
                ("Start", ctypes.c_uint32),
                ("End", ctypes.c_uint32)]


@dataclass
class CanFrame:
    """One frame on the wire.

    ``is_fd`` / ``brs`` exist so that the same frame object can travel through
    the CANFD-capable ZQWL backend (see ``candev.py``).  The ControlCAN.dll
    backend is classic CAN only: sending an ``is_fd`` frame there is refused
    with an explanatory error instead of silently truncating to 8 bytes.
    """
    id: int
    data: bytes = b''
    is_ext: bool = False
    is_remote: bool = False
    # The adapter's own counter, 0.0001 s units, None when TimeFlag = 0.  It starts
    # at power-on, is zeroed by VCI_ResetCAN and wraps at about five days, so it is
    # good for bus timing and for nothing outside this tool.
    timestamp: float | None = None
    # Host wall clock, taken once per frame on the thread that read the adapter
    # (clock.wall_time()).  This is the column a log and a list show: unlike
    # `timestamp` it lines up with anything off this tool, and unlike time.time()
    # it moves in 0.238 µs steps rather than ~0.5 ms ones.
    received_at: float | None = None
    direction: str = 'rx'
    is_fd: bool = False
    brs: bool = False

    def __post_init__(self):
        self.data = bytes(self.data)
        if self.is_fd:
            if self.is_remote:
                raise ValueError('CANFD has no remote frames')
            if len(self.data) not in FD_DLC:
                raise ValueError(
                    'CANFD payload must be 0-8, 12, 16, 20, 24, 32, 48 or 64 '
                    f'bytes, got {len(self.data)}')
        elif len(self.data) > 8:
            raise ValueError('CAN data field max 8 bytes (classic CAN)')
        if self.is_ext and self.id > 0x1FFFFFFF:
            raise ValueError('extended id max 0x1FFFFFFF')
        if not self.is_ext and self.id > 0x7FF:
            raise ValueError('standard id max 0x7FF')

    def to_obj(self, send_type: int = SEND_NORMAL) -> VCI_CAN_OBJ:
        if self.is_fd:
            raise ControlCanError(
                'CANFD frame on a classic-CAN adapter: ControlCAN.dll '
                '(VCI_USBCAN2) has no CANFD support. Use a ZQWL-UCANFD '
                'adapter (--backend zqwl) or the ZLG zlgcan.dll backend.')
        o = VCI_CAN_OBJ()
        o.ID = self.id
        o.SendType = send_type
        o.RemoteFlag = 1 if self.is_remote else 0
        o.ExternFlag = 1 if self.is_ext else 0
        o.DataLen = len(self.data)
        for i, b in enumerate(self.data):
            o.Data[i] = b
        return o

    @classmethod
    def from_obj(cls, o: VCI_CAN_OBJ) -> 'CanFrame':
        return cls(
            id=o.ID,
            data=bytes(o.Data[:o.DataLen]),
            is_ext=bool(o.ExternFlag),
            is_remote=bool(o.RemoteFlag),
            timestamp=(o.TimeStamp * 0.0001 if o.TimeFlag else None),
            # Read from the DLL buffer right now, so now is the arrival time.  The
            # adapter's TimeStamp is a power-on counter and cannot be compared with
            # anything outside this tool; received_at is what logs and lists show.
            received_at=wall_time(),
            direction='rx',
        )

    def hex(self) -> str:
        return ' '.join(f'{b:02X}' for b in self.data)


def bitrate_to_timing(bitrate) -> tuple[int, int]:
    """Resolve a bitrate like '500K', '500k', 500000 or '1M' to (Timing0, Timing1)."""
    if isinstance(bitrate, str):
        s = bitrate.strip().upper().replace('BPS', '').replace(' ', '')
        try:
            if s.endswith('M'):
                bps = int(float(s[:-1]) * 1_000_000)
            elif s.endswith('K'):
                bps = int(float(s[:-1]) * 1000)
            else:
                bps = int(s)
        except ValueError:
            raise ControlCanError(f'cannot parse bitrate {bitrate!r}')
    else:
        bps = int(bitrate)
    # tolerate 33333/66666/83333 style spellings
    for near in (33330, 66660, 83330):
        if abs(bps - near) <= 5:
            bps = near
    if bps not in BAUD_RATES:
        supported = ', '.join(f'{b}' for b in sorted(BAUD_RATES))
        raise ControlCanError(
            f'unsupported bitrate {bps}; use one of: {supported} '
            '(adapter does not support below 20 kbps)')
    return BAUD_RATES[bps]


def _candidate_paths():
    env = os.environ.get('CONTROLCAN_DLL')
    if env:
        yield env
    name = 'ControlCAN.dll' if os.name == 'nt' else 'libcontrolcan.so'
    here = os.path.dirname(os.path.abspath(__file__))
    yield os.path.normpath(os.path.join(here, '..', 'assets', name))
    yield os.path.join(here, name)
    yield os.path.normpath(os.path.join(here, '..', '..', '..', '..',
                                        'example', 'CANalyst-II', name))
    yield name  # current working directory / system PATH


def load_dll() -> ctypes.WinDLL:
    """Load ControlCAN.dll. Search order: $CONTROLCAN_DLL, skill assets/, script dir, repo example/, cwd."""
    tried, last_err = [], None
    factory = ctypes.WinDLL if os.name == 'nt' else ctypes.CDLL
    for p in _candidate_paths():
        tried.append(p)
        try:
            dll = factory(p)
        except OSError as e:
            last_err = e
            if getattr(e, 'winerror', None) == 193:  # not a valid Win32 app
                last_err = OSError(
                    str(e) + ' -- bitness mismatch? The vendor ControlCAN.dll '
                    'is 64-bit; you must run it under 64-bit Python.')
            continue
        _configure(dll)
        return dll
    raise ControlCanError('could not load ControlCAN library. Tried:\n  '
                          + '\n  '.join(tried) + f'\nlast error: {last_err}')


def _configure(dll) -> None:
    for name in ('VCI_OpenDevice', 'VCI_CloseDevice', 'VCI_InitCAN',
                 'VCI_StartCAN', 'VCI_ResetCAN', 'VCI_ClearBuffer',
                 'VCI_ReadBoardInfo', 'VCI_GetReceiveNum', 'VCI_Transmit',
                 'VCI_Receive', 'VCI_UsbDeviceReset', 'VCI_FindUsbDevice2',
                 'VCI_SetReference'):
        getattr(dll, name).restype = ctypes.c_uint32
    dll.VCI_Receive.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
                                ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int32]


def _check(ret: int, what: str) -> int:
    if ret == STATUS_OK:
        return ret
    if ret == STATUS_NO_DEVICE:
        raise ControlCanError(
            f'{what}: device absent or USB link down (return 0xFFFFFFFF). '
            'Check USB connection / driver, or reopen the device.')
    if what == 'VCI_OpenDevice':
        raise ControlCanError(
            'VCI_OpenDevice found no adapter at DevType=4, DevIndex=0 (return 0). '
            'Check: USB cable and driver installed (device manager shows the '
            'adapter), no other program (vendor CAN Tool GUI) already holding the '
            'device, and try --dev-index 1 when several adapters are attached. '
            'VCI_FindUsbDevice2 (canbus.py info) lists what is actually present.')
    raise ControlCanError(
        f'{what} failed (return {ret}). Check DevType/DevIndex/CANIndex and '
        'whether the channel was initialized and started.')


def _check_count(ret: int, what: str) -> int:
    if ret == STATUS_NO_DEVICE:
        raise ControlCanError(
            f'{what}: device absent or USB link down (return 0xFFFFFFFF).')
    if ret > 0x7FFFFFFF:  # defensive: treat other negative-looking codes as errors
        raise ControlCanError(f'{what} failed (return {ret}).')
    return int(ret)


def _cstr(raw) -> str:
    """Decode a fixed-size char[] field of a ctypes structure.

    ctypes hands a c_char * N field back as bytes (already cut at the first NUL),
    not as an object with .value - .value only exists on c_char_p. Vendor firmware
    is inconsistent about NUL termination and about leaving junk in the field, so
    cut at the first NUL again, tolerate non-UTF8 bytes and drop padding spaces.
    """
    if isinstance(raw, ctypes.Array):        # defensive: some paths hand back the array
        raw = bytes(raw)
    if not isinstance(raw, (bytes, bytearray)):
        return str(raw).strip().strip('\x00')
    return bytes(raw).split(b'\x00', 1)[0].decode('latin1', 'replace').strip()


class USBCAN:
    """Context-managed handle to one USB-CAN adapter (all channels)."""

    backend = 'canalyst'
    vendor = 'ZLG / CarThink compatible (ControlCAN.dll)'
    is_canfd_capable = False      # classic CAN only

    def __init__(self, dev_type: int = VCI_USBCAN2, dev_index: int = 0, dll=None):
        self.dll = dll if dll is not None else load_dll()
        self.dev_type = dev_type
        self.dev_index = dev_index
        self._opened = False
        self._channels = None

    # ---- lifecycle -------------------------------------------------------
    def __enter__(self):
        return self.open()

    def __exit__(self, *exc):
        self.close()
        return False

    def open(self) -> 'USBCAN':
        if not self._opened:
            _check(self.dll.VCI_OpenDevice(self.dev_type, self.dev_index, 0),
                   'VCI_OpenDevice')
            self._opened = True
        return self

    def close(self) -> None:
        if self._opened:
            _check(self.dll.VCI_CloseDevice(self.dev_type, self.dev_index),
                   'VCI_CloseDevice')
            self._opened = False

    # ---- discovery / info (FindUsbDevice2 works before open) --------------
    def find_devices(self) -> list[dict]:
        arr = (VCI_BOARD_INFO * 50)()
        n = _check_count(self.dll.VCI_FindUsbDevice2(arr), 'VCI_FindUsbDevice2')
        return [self._board_info_dict(arr[i]) for i in range(min(n, 50))]

    def read_board_info(self) -> dict:
        info = VCI_BOARD_INFO()
        _check(self.dll.VCI_ReadBoardInfo(self.dev_type, self.dev_index,
                                          ctypes.byref(info)),
               'VCI_ReadBoardInfo')
        d = self._board_info_dict(info)
        if d['can_channels']:
            self._channels = int(d['can_channels'])
        return d

    board_info = read_board_info          # candev.py / zlgcan naming

    def channels(self) -> int:
        """Number of CAN channels (board info when the device is open)."""
        if self._channels:
            return int(self._channels)
        try:
            return int(self.read_board_info()['can_channels']) or 2
        except ControlCanError:
            return 2

    @staticmethod
    def _board_info_dict(info: VCI_BOARD_INFO) -> dict:
        return {
            'hw_version': f'V{info.hw_Version >> 8}.{info.hw_Version & 0xFF:02d}',
            'fw_version': f'V{info.fw_Version >> 8}.{info.fw_Version & 0xFF:02d}',
            'driver_version': f'V{info.dr_Version >> 8}.{info.dr_Version & 0xFF:02d}',
            'library_version': f'V{info.in_Version >> 8}.{info.in_Version & 0xFF:02d}',
            'can_channels': int(info.can_Num),
            'serial': _cstr(info.str_Serial_Num),
            'hw_type': _cstr(info.str_hw_Type),
        }

    # ---- channel setup ----------------------------------------------------
    def init_channel(self, can_index: int, bitrate='500K', mode='normal',
                     acc_code: int = 0, acc_mask: int = 0xFFFFFFFF,
                     filter: int = FILTER_ALL) -> None:
        t0, t1 = bitrate_to_timing(bitrate)
        cfg = VCI_INIT_CONFIG(acc_code, acc_mask, 0, filter, t0, t1,
                              MODES[mode])
        _check(self.dll.VCI_InitCAN(self.dev_type, self.dev_index, can_index,
                                    ctypes.byref(cfg)), 'VCI_InitCAN')

    def start(self, can_index: int) -> None:
        _check(self.dll.VCI_StartCAN(self.dev_type, self.dev_index, can_index),
               'VCI_StartCAN')

    def reset(self, can_index: int) -> None:
        """Recover a bus-off channel without re-init (pair with start())."""
        _check(self.dll.VCI_ResetCAN(self.dev_type, self.dev_index, can_index),
               'VCI_ResetCAN')

    def clear_buffer(self, can_index: int) -> None:
        _check(self.dll.VCI_ClearBuffer(self.dev_type, self.dev_index, can_index),
               'VCI_ClearBuffer')

    def set_id_filter(self, can_index: int, ranges) -> None:
        """Smart ID range filter (VCI_SetReference, vendor extension).

        ranges: iterable of (is_ext: bool, start: int, end: int).
        Call AFTER open() and BEFORE init_channel(). The filter table is
        write-only and not power-retentive; re-apply it every session.
        """
        recs = [VCI_FILTER_RECORD(1 if e else 0, s, en)
                for (e, s, en) in ranges]
        _check(self.dll.VCI_SetReference(21, self.dev_index, can_index, 3, None),
               'VCI_SetReference(clear)')
        for rec in recs:
            _check(self.dll.VCI_SetReference(21, self.dev_index, can_index, 1,
                                             ctypes.byref(rec)),
                   'VCI_SetReference(add)')
        _check(self.dll.VCI_SetReference(21, self.dev_index, can_index, 2, None),
               'VCI_SetReference(enable)')



    # ---- data path ---------------------------------------------------------
    def transmit(self, can_index: int, frames, send_type: int = SEND_NORMAL) -> int:
        frames = list(frames)
        if not frames:
            return 0
        if len(frames) > 10:
            # doc/13: the transmit buffer holds ~10 frames per call
            raise ControlCanError('transmit at most 10 frames per call '
                                  '(recommended: 1 frame, pace the loop)')
        arr = (VCI_CAN_OBJ * len(frames))()
        for i, f in enumerate(frames):
            arr[i] = f.to_obj(send_type)
        ret = self.dll.VCI_Transmit(self.dev_type, self.dev_index, can_index,
                                    arr, len(frames))
        return _check_count(ret, 'VCI_Transmit')

    def receive(self, can_index: int, max_frames: int = 2500,
                wait_ms: int = 0) -> list[CanFrame]:
        max_frames = max(1, min(int(max_frames), 2500))
        arr = (VCI_CAN_OBJ * max_frames)()
        ret = self.dll.VCI_Receive(self.dev_type, self.dev_index, can_index,
                                   arr, max_frames, wait_ms)
        ret = _check_count(ret, 'VCI_Receive')
        return [CanFrame.from_obj(arr[i]) for i in range(ret)]

    def get_receive_num(self, can_index: int) -> int:
        ret = self.dll.VCI_GetReceiveNum(self.dev_type, self.dev_index, can_index)
        return _check_count(ret, 'VCI_GetReceiveNum')


def selftest() -> int:
    assert ctypes.sizeof(VCI_INIT_CONFIG) == 16, ctypes.sizeof(VCI_INIT_CONFIG)
    assert ctypes.sizeof(VCI_CAN_OBJ) == 24, ctypes.sizeof(VCI_CAN_OBJ)
    assert ctypes.sizeof(VCI_BOARD_INFO) == 80, ctypes.sizeof(VCI_BOARD_INFO)
    assert ctypes.sizeof(VCI_FILTER_RECORD) == 12
    assert bitrate_to_timing('500K') == (0x00, 0x1C)
    assert bitrate_to_timing('125k') == (0x03, 0x1C)
    assert bitrate_to_timing(1000000) == (0x00, 0x14)
    assert bitrate_to_timing('33.33K') == (0x09, 0x6F)
    f = CanFrame(id=0x123, data=b'\x01\x02\x03', is_ext=False)
    o = f.to_obj()
    f2 = CanFrame.from_obj(o)
    assert (f2.id, f2.data, f2.is_ext) == (0x123, b'\x01\x02\x03', False)
    fe = CanFrame(id=0x18DB33F1, data=b'', is_ext=True, is_remote=True)
    oe = fe.to_obj()
    assert oe.ExternFlag == 1 and oe.RemoteFlag == 1
    bi = VCI_BOARD_INFO()                            # board info decodes without a bus
    bi.hw_Version, bi.fw_Version = 0x0109, 0x0205
    bi.dr_Version, bi.in_Version, bi.can_Num = 0x0305, 0x0102, 2
    bi.str_Serial_Num = b'CT-0001\x00junk'           # NUL-terminated, junk behind it
    bi.str_hw_Type = b'USBCAN-2A'
    d = USBCAN._board_info_dict(bi)
    assert d['serial'] == 'CT-0001' and d['hw_type'] == 'USBCAN-2A', d
    assert (d['hw_version'], d['fw_version']) == ('V1.09', 'V2.05'), d
    assert (d['driver_version'], d['library_version']) == ('V3.05', 'V1.02'), d
    assert d['can_channels'] == 2, d
    # CANFD frames are representable (so one frame type serves candev.py's
    # CANFD backend) but must never reach the classic-CAN VCI_CAN_OBJ.
    ffd = CanFrame(id=0x100, data=bytes(64), is_fd=True, brs=True)
    assert ffd.is_fd and ffd.brs and len(ffd.data) == 64
    for bad in (dict(id=0x100, data=bytes(11), is_fd=True),
                dict(id=0x100, data=b'', is_fd=True, is_remote=True),
                dict(id=0x100, data=bytes(9))):
        try:
            CanFrame(**bad)
            raise AssertionError(f'invalid CanFrame accepted: {bad}')
        except ValueError:
            pass
    try:
        ffd.to_obj()
        raise AssertionError('CANFD frame reached the classic-CAN struct')
    except ControlCanError:
        pass
    assert USBCAN.is_canfd_capable is False
    try:
        dll = load_dll()
        assert hasattr(dll, 'VCI_OpenDevice')
        print('controlcan selftest PASS (structs, baud table, frames incl. CANFD '
              'guards, board info, DLL loaded)')

    except ControlCanError as e:
        print('controlcan selftest PASS-with-warning (DLL not loadable here):')
        print(' ', e)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description='ControlCAN ctypes bindings selftest')
    ap.add_argument('cmd', choices=['selftest'])
    args = ap.parse_args()
    return selftest() if args.cmd == 'selftest' else 2


if __name__ == '__main__':
    sys.exit(main())

