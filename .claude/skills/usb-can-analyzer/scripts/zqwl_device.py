#!/usr/bin/env python3
"""ZQWL USB-CAN(FD) adapter driver (virtual COM port, USB VID 0x3562).

The ZQWL-UCAN / UCANFD family is a USB CDC device: Windows exposes it as a
plain serial port, and every command is one of the two packet shapes coded in
``zqwl_protocol.py``.  There is no vendor DLL involved - if you are holding a
CANalyst-II / USBCAN-2A (ControlCAN.dll) use ``controlcan.py`` instead, or let
``candev.open_device()`` pick the right one for you.

Serial settings: N,8,1 at any baud - the device "hardware automatically
matches" anything between 9600 and 48 Mbit/s (doc section 1.1).  2 Mbit/s is
the default because it carries the documented worst case (8900 classic-CAN
frames/s, ~145 kB/s) with headroom.

Usage:
    from zqwl_device import ZQWLDevice, list_zqwl_ports
    print(list_zqwl_ports())
    with ZQWLDevice('COM7') as dev:
        dev.init_channel(0, bitrate='500K', data_bitrate='2M', fd=True)
        dev.start(0)
        for f in dev.receive(0):
            print(f)

Offline selftest (no hardware required):
    python zqwl_device.py selftest
"""
from __future__ import annotations

import threading
import time
from collections import deque

from comport import ComError, WinCom, find_usb_ports, open_port as _open_port
from clock import wall_time
from zqwl_protocol import (CFG_HEAD, DATA_HEAD, FUNC_CAN_PARAM,

                           FUNC_DEVICE_INFO, FUNC_FILTER, FUNC_SERIAL,
                           FUNC_SYS_CTRL, HB_FUNC_12, RW_READ, RW_WRITE,
                           SEND_NORMAL, SEND_SELF, SEND_TYPES, ZQWL_VID,
                           PID_MODELS, Frame, PacketReader, ZqwlError,
                           build_config, build_frame, can_param_payload,
                           describe_config, filter_payload, parse_bitrate,
                           solve_custom_baud, sys_ctrl_payload)

DEFAULT_SERIAL_BAUD = 2_000_000
READ_TIMEOUT = 0.2
RX_QUEUE_LEN = 20_000


# ---------------------------------------------------------------------------
# serial transport (shared with the CANable backend through comport.py)
# ---------------------------------------------------------------------------
_WINCOM_HINTS = {2: 'no such COM port - check `zqwl.py list`.',
                 5: 'access denied - close ZQWL-USB-CANFD-Tool or any other '
                    'program holding the port.',
                 33: 'the port is being used by another process.'}

_WinCom = WinCom                       # back-compat name (selftest, demos)


def open_port(port: str, baud: int = DEFAULT_SERIAL_BAUD,
              timeout: float = READ_TIMEOUT, io: str = 'auto'):
    """Open the CDC port.  io: 'auto' (pyserial, then Win32), 'pyserial', 'win32'."""
    try:
        return _open_port(port, baud, timeout, io, port_hints=_WINCOM_HINTS)
    except ComError as e:
        raise ZqwlError(str(e)) from None


# ---------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------
def _model_for_pid(pid):
    return PID_MODELS.get(pid, (f'ZQWL device (PID {pid:#06x})', 2, True))


def list_zqwl_ports() -> list[dict]:
    """Every COM port whose USB identity carries VID 0x3562 (doc 2.1).

    Returns [{'port', 'vid', 'pid', 'model', 'channels', 'canfd', 'serial',
    'hwid'}].  The enumeration itself lives in `comport.py` (pyserial's
    list_ports when installed, otherwise the Windows registry), so detection
    works with no third-party package at all; this function only resolves the
    PID to a model.  pyserial reports the USB identity in more than one shape -
    see `comport._hwid_is_vid`, which is where the three-form matching and its
    regression test live.
    """
    found = find_usb_ports(ZQWL_VID)
    for d in found:
        model, ch, fd = _model_for_pid(d.get('pid'))
        d['model'] = d.get('model') or model
        d['channels'], d['canfd'] = ch, fd
    return sorted(found, key=lambda d: d['port'])


# ---------------------------------------------------------------------------
# device
# ---------------------------------------------------------------------------
class ZQWLDevice:
    """Adapter-agnostic handle to one ZQWL USB-CAN(FD) box (all channels).

    Mirrors the `controlcan.USBCAN` surface so `candev.py` can hand either
    backend to canbus.py / uds.py / j1939.py / dbc_monitor.py unchanged.
    """

    backend = 'zqwl'
    vendor = 'ZQWL'

    @property
    def is_canfd_capable(self) -> bool:
        """False for the classic-CAN PIDs (ZQWL-UCAN-xxx) from the USB table."""
        info = self._info or {}
        if info.get('canfd') is not None:
            return bool(info['canfd'])
        return True

    def __init__(self, port=None, dev_index: int = 0,
                 serial_baud: int = DEFAULT_SERIAL_BAUD, io: str = 'auto',
                 channels: int = None, canfd: bool = None, model: str = None,
                 port_obj=None):
        self.port = port
        self.dev_index = dev_index
        self.serial_baud = serial_baud
        self.io = io
        self._info = None
        self._serial = None
        self._dev_info = None
        self._port_obj = port_obj
        self._attached = False
        self._reader = PacketReader()
        self._rx = {}
        self._cfg = deque(maxlen=64)
        self._lock = threading.Lock()
        self._thread = None
        self._stop = threading.Event()
        self._heartbeat = None
        self._hb_event = threading.Event()
        self._chn = {}
        self._enabled = set()
        self._filters = {}
        self._loopback = set()
        self._persist = False
        self._warned_passive = False
        if channels is not None or canfd is not None or model is not None:
            self._info = {'port': port, 'model': model, 'channels': channels,
                          'canfd': canfd}

    # ---- discovery --------------------------------------------------------
    @staticmethod
    def find_devices() -> list[dict]:
        return list_zqwl_ports()

    def _resolve_port(self) -> dict:
        if self.port:
            for d in list_zqwl_ports():
                if d['port'].upper() == str(self.port).upper():
                    return d
            return {'port': self.port, 'pid': None, 'model': None,
                    'channels': None, 'canfd': None, 'serial': '',
                    'hwid': 'user supplied'}
        found = list_zqwl_ports()
        if not found:
            raise ZqwlError(
                'no ZQWL adapter on any COM port (USB VID 0x3562). Check the '
                'USB cable, install the vendor CDC driver if Device Manager '
                'shows an unknown device (Windows binds usbser.sys to a CDC '
                'device on current builds), and close ZQWL-USB-CANFD-Tool, '
                'which otherwise holds the port. Pass --port COM7 to name the '
                'port explicitly.')
        if self.dev_index >= len(found):
            raise ZqwlError(f'--dev-index {self.dev_index}: only {len(found)} '
                            f'ZQWL adapter(s) present ({found[0]["port"]})')
        return found[self.dev_index]

    # ---- lifecycle --------------------------------------------------------
    def __enter__(self):
        return self.open()

    def __exit__(self, *exc):
        self.close()
        return False

    def open(self) -> 'ZQWLDevice':
        if self._attached:
            return self
        if self._port_obj is None:
            info = self._resolve_port()
            info.update({k: v for k, v in (self._info or {}).items()
                         if v is not None})
            self.port = info['port']
            self._info = info
            self._port_obj = open_port(self.port, self.serial_baud, io=self.io)
        else:
            self._info = self._info or {
                'port': self.port, 'pid': None, 'model': None,
                'channels': None, 'canfd': None, 'serial': '', 'hwid': ''}
            self._info.setdefault('port', self.port)
        self._attached = True
        self._reader = PacketReader()
        self._stop.clear()
        self._thread = threading.Thread(target=self._rx_loop, daemon=True,
                                        name=f'zqwl-{self.port}')
        self._thread.start()
        self._serial = self._read_block(FUNC_SERIAL)
        self._dev_info = self._read_block(FUNC_DEVICE_INFO)
        if not self._serial and not self._dev_info:
            self.close()
            raise ZqwlError(
                f'{self.port} opened but the device answered neither the '
                'device-info (0x40) nor the serial-number (0x41) read. Most '
                'likely that COM port is not a ZQWL adapter, or '
                'ZQWL-USB-CANFD-Tool / another program already holds it.')
        return self

    def close(self) -> None:
        self._attached = False
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        if self._port_obj is not None:
            try:
                self._port_obj.close()
            finally:
                self._port_obj = None

    # ---- receive thread ---------------------------------------------------
    def _rx_loop(self):
        while not self._stop.is_set():
            try:
                chunk = self._port_obj.read(8192)
            except Exception:                          # noqa: BLE001
                if self._stop.is_set():
                    return
                time.sleep(0.01)
                continue
            if not chunk:
                continue
            for kind, obj in self._reader.feed(chunk):
                if kind == 'frame':
                    # Stamped here, on the thread that read the port.  By the time
                    # receive() drains this queue a cyclic send and a 2500-frame poll
                    # may have gone by, and a burst stamped then lands on one tick.
                    # Not `timestamp` - that is the adapter's own counter, and this
                    # stick has none; the wire format carries no time.
                    obj.received_at = wall_time()
                    with self._lock:
                        self._rx.setdefault(
                            obj.channel, deque(maxlen=RX_QUEUE_LEN)).append(obj)
                elif kind == 'heartbeat':
                    self._heartbeat = obj
                    self._hb_event.set()
                else:
                    self._cfg.append(obj)

    def _read_block(self, func: int, timeout: float = 0.8):
        """Read one parameter block; returns its 16-byte payload or None."""
        deadline = time.monotonic() + timeout
        self._port_obj.write(build_config(func, RW_READ))
        while time.monotonic() < deadline:
            for pkt in list(self._cfg):
                if pkt['func'] == func:
                    self._cfg.remove(pkt)
                    return pkt['data'].rstrip(b'\x00')
            time.sleep(0.005)
        return None

    def _write_block(self, func: int, payload: bytes) -> bytes:
        if self._port_obj is None:
            raise ZqwlError('device is not open - call open() first')
        pkt = build_config(func, RW_WRITE, payload)
        self._port_obj.write(pkt)
        return pkt

    def raw(self, packet: bytes) -> list:
        """Send any bytes (escape hatch for fields the PDF shows as images)."""
        if self._port_obj is None:
            raise ZqwlError('device is not open - call open() first')
        self._port_obj.write(bytes(packet))
        return [describe_config(p) for p in list(self._cfg)]

    # ---- channel setup ----------------------------------------------------
    def channels(self) -> int:
        return int((self._info or {}).get('channels') or 2)

    def init_channel(self, can_index: int, bitrate='500K', mode='normal',
                     data_bitrate=None, fd=None, custom_baud: bool = False,
                     acc_code: int = 0, acc_mask: int = 0xFFFFFFFF,
                     filter: int = 1) -> None:
        """Configure one channel (func 0x42).  Call before start().

        fd=True sends CANFD frames on this channel and requires a CANFD model;
        data_bitrate is the CANFD phase-2 bitrate (100k..5M).
        """
        if not 0 <= can_index <= 3:
            raise ZqwlError(f'CAN channel must be 0..3, got {can_index}')
        if can_index >= self.channels():
            raise ZqwlError(f'this adapter has {self.channels()} channel(s); '
                            f'--channel {can_index} does not exist')
        if (fd or data_bitrate is not None) and not self.is_canfd_capable:
            raise ZqwlError(
                f'{self.model_name()} is a classic-CAN model (PID table) - it '
                'cannot do CANFD. Drop --fd/--data-bitrate, or use a '
                'ZQWL-UCANFD-xxx.')
        custom = custom_data = None
        if custom_baud:
            custom = solve_custom_baud(bitrate)
            if data_bitrate is not None:
                custom_data = solve_custom_baud(data_bitrate)
        else:
            from zqwl_protocol import arb_code, data_code     # validates preset
            arb_code(bitrate)
            if data_bitrate is not None:
                data_code(data_bitrate)
        payload = can_param_payload(can_index, bitrate,
                                    data_bitrate=data_bitrate, fd=bool(fd),
                                    custom=custom, custom_data=custom_data)
        self._chn[can_index] = {'bitrate': parse_bitrate(bitrate),
                                'data_bitrate': parse_bitrate(data_bitrate)
                                if data_bitrate else None,
                                'fd': bool(fd), 'custom': custom,
                                'mode': mode}
        self._write_block(FUNC_CAN_PARAM, payload)
        if mode in ('listen_only', 'listen-only', 'monitor') \
                and not self._warned_passive:
            self._warned_passive = True
            print('note: ZQWL has no listen-only/silent mode - the channel '
                  'still ACKs frames on the bus; nothing is transmitted until '
                  'you call transmit().')
        if mode in ('selftest', 'loopback'):
            self._loopback.add(can_index)

    def _apply_sys(self, reset: bool = False) -> None:
        self._write_block(FUNC_SYS_CTRL,
                          sys_ctrl_payload(apply=self._persist, reset=reset,
                                           enabled=sorted(self._enabled)))

    def start(self, can_index: int) -> None:
        """Open the channel switch (func 0x44).  Device starts heartbeats."""
        self._enabled.add(can_index)
        self._apply_sys()

    def stop(self, can_index: int) -> None:
        self._enabled.discard(can_index)
        self._apply_sys()

    def reset(self, can_index: int) -> None:
        """Close then re-open the channel switch - the ZQWL way out of bus-off."""
        self._enabled.discard(can_index)
        self._apply_sys()
        time.sleep(0.05)
        self._enabled.add(can_index)
        self._apply_sys()

    def reset_device(self) -> None:
        """Full MCU reset (func 0x44 reset bit).  All channels must be restarted."""
        self._write_block(FUNC_SYS_CTRL,
                          sys_ctrl_payload(apply=False, reset=True, enabled=()))
        self._enabled.clear()

    def save_parameters(self, enable: bool = True) -> None:
        """Keep current channel parameters after power cycle (writes flash)."""
        self._persist = bool(enable)
        self._apply_sys()

    def set_id_filter(self, can_index: int, ranges) -> None:
        """Software id-range filter (same signature as USBCAN.set_id_filter).

        ZQWL's 14 hardware filter groups exist but their payload layout is only
        published as a screenshot, so filtering is done in software by default;
        use enable_hw_filters() once you have verified the layout on the bench.
        """
        self._filters[can_index] = [(e, s, en) for (e, s, en) in ranges]

    def enable_hw_filters(self, can_index: int, groups) -> int:
        """Program hardware filter groups (func 0x43): [(is_ext, acc, mask), ...]."""
        for group, (is_ext, acc, mask) in enumerate(groups):
            if group > 13:
                raise ZqwlError('the device has 14 filter groups (0..13)')
            self._write_block(FUNC_FILTER,
                              filter_payload(group, is_ext, acc, mask, True))
        self._apply_sys()
        return len(groups)

    # ---- data path --------------------------------------------------------
    def transmit(self, can_index: int, frames, send_type=None) -> int:
        """Send frames.  Returns how many were written to the device.

        The device gives no per-frame ACK: a frame that nobody acknowledges is
        reported by the heartbeat bus state (see `bus_state()`), which is the
        ZQWL equivalent of `VCI_Transmit` returning 0.
        """
        frames = list(frames)
        if not frames:
            return 0
        if send_type is None:
            send_type = SEND_SELF if can_index in self._loopback else SEND_NORMAL
        elif isinstance(send_type, str):
            send_type = SEND_TYPES[send_type]
        blob = b''.join(build_frame(self._to_frame(f, can_index), send_type)
                        for f in frames)
        self._port_obj.write(blob)
        return len(frames)

    def _to_frame(self, f, can_index: int) -> Frame:
        is_fd = bool(getattr(f, 'is_fd', False))
        if is_fd and not self.is_canfd_capable:
            raise ZqwlError('CANFD frame on a classic-CAN adapter - use a '
                            'ZQWL-UCANFD model or drop --fd')
        return Frame(id=f.id, data=f.data, is_ext=f.is_ext,
                     is_remote=f.is_remote, is_fd=is_fd,
                     brs=bool(getattr(f, 'brs', False)), channel=can_index)

    def receive(self, can_index: int, max_frames: int = 2500,
                wait_ms: int = 0) -> list:
        """Drain buffered frames of one channel as controlcan.CanFrame objects.

        Returning the shared CanFrame type is what lets canbus.py / uds.py /
        j1939.py / dbc_monitor.py treat both backends identically.
        """
        from controlcan import CanFrame
        deadline = time.monotonic() + max(0, wait_ms) / 1000.0
        out = []
        while True:
            with self._lock:
                q = self._rx.get(can_index)
                if q:
                    n = min(int(max_frames), len(q))
                    out.extend(q.popleft() for _ in range(n))
            if out or time.monotonic() >= deadline:
                break
            time.sleep(0.001)
        rng = self._filters.get(can_index)
        if rng:
            out = [f for f in out
                   if any(e == f.is_ext and s <= f.id <= en for e, s, en in rng)]
        # Rebuilt as a new type, so every field has to be named: a received_at left
        # out here drops the arrival time with nothing to show for it but a log
        # where a whole burst shares one stamp.
        return [CanFrame(id=f.id, data=f.data, is_ext=f.is_ext,
                         is_remote=f.is_remote, timestamp=f.timestamp,
                         received_at=f.received_at, direction='rx',
                         is_fd=f.is_fd, brs=f.brs)
                for f in out]

    def get_receive_num(self, can_index: int) -> int:
        with self._lock:
            return len(self._rx.get(can_index, ()))

    def clear_buffer(self, can_index: int = None) -> None:
        with self._lock:
            if can_index is None:
                self._rx.clear()
            else:
                self._rx.pop(can_index, None)

    # ---- status -----------------------------------------------------------
    def heartbeat(self, timeout: float = 0.0):
        """Latest heartbeat packet; waits up to `timeout` s for the first one."""
        if timeout and not self._hb_event.wait(timeout):
            return None
        return self._heartbeat

    def bus_state(self, can_index: int = 0) -> str:
        hb = self._heartbeat
        if not hb:
            return 'unknown (no heartbeat yet - open a channel with start())'
        ch = hb.get('channels', {}).get(can_index)
        if not ch:
            return 'unknown (channel not reported)'
        return ch['bus_state'] + ('' if ch['open'] else ' (channel closed)')

    def model_name(self) -> str:
        info = self._info or {}
        if info.get('model'):
            return info['model']
        if self._dev_info:
            from zqwl_protocol import ascii_of
            name = ascii_of(self._dev_info)
            if name:
                return name
        return 'ZQWL USB-CAN(FD)'

    def read_board_info(self) -> dict:
        from zqwl_protocol import ascii_of
        info = dict(self._info or {})
        return {
            'vendor': self.vendor,
            'backend': self.backend,
            'model': self.model_name(),
            'port': self.port,
            'serial_baud': self.serial_baud,
            'serial': ascii_of(self._serial) if self._serial else '',
            'device_info': ascii_of(self._dev_info) if self._dev_info else '',
            'can_channels': self.channels(),
            # is_canfd_capable already resolves "unknown" (PID not in the
            # table) to True; do not AND with a None that means "unknown".
            'canfd': self.is_canfd_capable,
            'pid': info.get('pid'),
            'hw_type': self.model_name(),
            'hw_version': '', 'fw_version': '', 'driver_version': '',
            'library_version': '',
        }


# ---------------------------------------------------------------------------
# offline selftest (fake serial port, no hardware)
# ---------------------------------------------------------------------------
class _FakePort:
    """Answers the config reads and echoes data frames back, like the device."""

    def __init__(self):
        self.written = []
        self._rx = deque()
        self.closed = False

    def read(self, n: int = 8192) -> bytes:
        if self._rx:
            return self._rx.popleft()
        time.sleep(0.002)
        return b''

    def write(self, data: bytes) -> int:
        data = bytes(data)
        self.written.append(data)
        if data[:2] == bytes(CFG_HEAD) and data[3] == RW_READ:
            payload = (b'ZQWL-UCANFD-200C' if data[2] == FUNC_DEVICE_INFO
                       else b'SN-20250101')
            self._rx.append(build_config(data[2], RW_READ, payload))
        elif (data[:2] == bytes(CFG_HEAD) and data[3] == RW_WRITE
              and data[2] == FUNC_SYS_CTRL):
            # The device pushes a heartbeat whenever channels are switched;
            # status byte bit5/bit4 = CAN0/CAN1 open, bits 3-2/1-0 bus state.
            body = data[4:]
            st = ((0x20 if len(body) > 2 and body[2] else 0) |
                  (0x10 if len(body) > 3 and body[3] else 0))
            self._rx.append(bytes((DATA_HEAD, HB_FUNC_12, st)) + bytes(14))
        elif data[:1] == bytes((DATA_HEAD,)):
            self._rx.append(data)                 # loop every frame back
        return len(data)

    def reset_input_buffer(self) -> None:
        self._rx.clear()

    def close(self) -> None:
        self.closed = True


class _FakeListPorts:
    """Stand-in for serial.tools.list_ports so discovery is testable offline.

    pyserial hands back the USB identity in different shapes depending on
    version and driver, and `list_zqwl_ports()` has to cope with all of them.
    The only way to test that without owning a stick in every shape is to feed
    it ports - which is exactly what was missing when detection silently
    stopped working for pyserial's Windows CDC output.
    """

    def __init__(self, ports=()):
        self._ports = list(ports)

    def comports(self, include_links=False):
        return list(self._ports)


def _port_info(device, hwid, vid=None, pid=None, serial=''):
    from types import SimpleNamespace
    return SimpleNamespace(device=device, hwid=hwid, vid=vid, pid=pid,
                           serial_number=serial)


def _selftest_discovery() -> None:
    """Every pyserial identity shape must resolve to the right model."""
    import sys
    import types

    cases = [
        # pyserial 3.5 on Windows for a usbser.sys CDC device - the shape that
        # used to be missed entirely (measured on a real stick: COM8,
        # S/N 777A6DAF0434, vid 0x3562 / pid 0x0100).
        ([_port_info('COM8', 'USB VID:PID=3562:0100 SER=777A6DAF0434 '
                            'LOCATION=1-2.1', vid=ZQWL_VID, pid=0x0100,
                     serial='777A6DAF0434')],
         [('COM8', 'ZQWL-UCANFD-2xx', 2, True, 0x0100)]),
        # raw instance path, nothing parsed for us: pid must come from text
        ([_port_info('COM9', 'USB\\VID_3562&PID_0102\\0001')],
         [('COM9', 'ZQWL-UCAN-2xx', 2, False, 0x0102)]),
        # two sticks at once, and the Linux-style 'PID=' spelling, sorted by port
        ([_port_info('COM12', 'USB VID:PID=3562:0105', vid=ZQWL_VID,
                     pid=0x0105),
          _port_info('COM8', 'USB VID:PID=3562:0101', vid=ZQWL_VID,
                     pid=0x0101)],
         [('COM12', 'ZQWL-UCANFD-4xx', 4, True, 0x0105),
          ('COM8', 'ZQWL-UCANFD-1xx', 1, True, 0x0101)]),
        # not ours: bluetooth SPP with no USB identity, and another vendor
        ([_port_info('COM3', 'BTHENUM\\{00001101-0000-1000-8000-00805F9B34FB}'
                       '_LOCALMFG&0046\\9&28A1A762&0'),
          _port_info('COM7', 'USB VID:PID=1234:5678 SER=1', vid=0x1234,
                     pid=0x5678)],
         []),
    ]

    names = ('serial', 'serial.tools', 'serial.tools.list_ports')
    saved = {n: sys.modules.get(n) for n in names}
    try:
        for ports, want in cases:
            pkg = types.ModuleType('serial.tools')
            pkg.list_ports = _FakeListPorts(ports)
            sys.modules.setdefault('serial', types.ModuleType('serial'))
            sys.modules['serial.tools'] = pkg
            sys.modules['serial.tools.list_ports'] = pkg.list_ports
            got = [(d['port'], d['model'], d['channels'], d['canfd'], d['pid'])
                   for d in list_zqwl_ports()]
            assert got == want, \
                f'{[p.device for p in ports]} -> {got}, want {want}'
    finally:
        for name, mod in saved.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod


def selftest() -> int:
    from controlcan import CanFrame
    from zqwl_protocol import (FUNC_CAN_PARAM, FUNC_SYS_CTRL, RW_WRITE, Frame,
                               arb_code, data_code, parse_config)
    from zqwl_protocol import selftest as codec_selftest
    rc = codec_selftest()

    fake = _FakePort()
    dev = ZQWLDevice(port='COM-FAKE', channels=2, canfd=True,
                     model='ZQWL-UCANFD-200C', port_obj=fake)
    dev.open()
    assert dev._serial == b'SN-20250101', dev._serial
    info = dev.read_board_info()
    assert info['can_channels'] == 2 and info['canfd'] and info['vendor'] == 'ZQWL'

    dev.init_channel(0, bitrate='500K', data_bitrate='2M', fd=True)

    def cfgs():
        return [parse_config(b) for b in fake.written
                if b[:2] == bytes(CFG_HEAD) and b[3] == RW_WRITE]

    p42 = [c for c in cfgs() if c['func'] == FUNC_CAN_PARAM][0]['data']
    assert p42[0] == 0 and p42[1] == 1, p42.hex()
    assert p42[2] == (arb_code('500K') << 4) | data_code('2M'), hex(p42[2])
    dev.start(0)
    assert any(c['func'] == FUNC_SYS_CTRL and c['data'][0] == 0
               and c['data'][2] == 1 for c in cfgs()), 'start() must open CAN0'
    hb = dev.heartbeat(timeout=1.0)
    assert hb and hb['channels'][0]['open'], hb
    assert dev.bus_state(0) == 'error-active', dev.bus_state(0)

    n = dev.transmit(0, [CanFrame(id=0x123, data=b'\x01\x02')])
    assert n == 1
    deadline = time.monotonic() + 1.0
    rxs = []
    while time.monotonic() < deadline and not rxs:
        rxs = dev.receive(0, wait_ms=50)
    assert rxs and rxs[0].id == 0x123 and rxs[0].data == b'\x01\x02', rxs

    fd_f = CanFrame(id=0x18DAF110, data=bytes(range(16)), is_ext=True,
                    is_fd=True, brs=True)
    dev.transmit(0, [fd_f])
    deadline = time.monotonic() + 1.0
    rxs = []
    while time.monotonic() < deadline and not rxs:
        rxs = dev.receive(0, wait_ms=50)
    assert rxs[0].is_fd and rxs[0].brs and rxs[0].id == 0x18DAF110, rxs[0]

    dev.clear_buffer()
    dev.set_id_filter(0, [(False, 0x200, 0x300)])
    fake._rx.append(build_frame(Frame(id=0x123, data=b'\x01')))
    fake._rx.append(build_frame(Frame(id=0x250, data=b'\x02')))
    deadline = time.monotonic() + 1.0
    rxs = []
    while time.monotonic() < deadline and len(rxs) < 1:
        rxs = dev.receive(0, wait_ms=50)
    assert [f.id for f in rxs] == [0x250], rxs
    dev.set_id_filter(0, [])

    for bad, why in ((lambda: dev.init_channel(2, '500K'), 'channel 2 missing'),
                     (lambda: dev.init_channel(0, '33K'), 'non-preset bitrate')):
        try:
            bad()
            raise AssertionError(f'accepted {why}')
        except ZqwlError:
            pass
    dev.close()
    assert fake.closed

    can_only = _FakePort()
    d2 = ZQWLDevice(port='COM-FAKE2', channels=1, canfd=False,
                    model='ZQWL-UCAN-101C', port_obj=can_only)
    d2.open()
    try:
        d2.init_channel(0, '500K', fd=True)
        raise AssertionError('classic-CAN model accepted --fd')
    except ZqwlError:
        pass
    d2.close()
    _selftest_discovery()
    print('zqwl_device selftest PASS (device info read, 0x42/0x44 config '
          'bytes, init/start, CAN + CANFD transmit/receive loopback, software '
          'id filter, channel/FD guards, COM-port discovery in every pyserial '
          'identity shape)')
    return rc


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description='ZQWL driver selftest')
    ap.add_argument('cmd', choices=['selftest', 'list'])
    args = ap.parse_args()
    if args.cmd == 'list':
        for d in list_zqwl_ports():
            print(f'{d["port"]:8} {d["model"]:22} '
                  f'{d["channels"]} channel(s) '
                  f'{"CANFD" if d["canfd"] else "CAN"}')
        return 0
    return selftest()


if __name__ == '__main__':
    import sys
    sys.exit(main())







