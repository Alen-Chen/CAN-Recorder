#!/usr/bin/env python3
"""CANable 2.0 adapter driver - COM port, receive thread, channel configuration.

`CanableDevice` is the third adapter handle in this skill and deliberately has
the same surface as `ZQWLDevice` / `USBCAN`, so `canbus.py`, `uds.py`,
`j1939.py` and `dbc_monitor.py` drive it without knowing which family they are
talking to:

    from canable_device import CanableDevice
    with CanableDevice(port='COM5') as dev:
        dev.init_channel(0, '500K')
        dev.transmit(0, [CanFrame(id=0x123, data=b'\x01')])
        print(dev.receive(0, wait_ms=200))

Application code should use `candev.py` instead (`open_device(Backend.CANABLE)`),
which also honours the --backend / CANDEV_BACKEND override.

What this backend has to cope with, and where the code deals with it:

* One CAN channel only (the single-CAN STM32G431 build of canable2-fw).
  `channels()` reports 1 and `--channel 1` is rejected with that message.
* No acknowledgement feedback: slcan has no "TX ok" answer.  The firmware's
  `can_tx()` only queues the frame into a ring buffer and stays silent, so
  `transmit()` counts what the firmware accepted on the wire and nothing more.
  `error_register()` is a sticky bitmask of internal firmware asserts
  (ERR_CAN_TXFAIL, ERR_FULLBUF_CANTX), **not** the CAN TEC/REC counters - it
  will not tell you that a frame went unACKed.

* Commands are ignored while the channel is open, so `init_channel()` closes
  first, writes C/M/A/S/Y, then opens again with O.
* Only `V` and `E` ever answer, and `E`'s answer has no trailing CR - the
  reason the receive path goes through `LineReader` instead of a plain line
  splitter.
* There is no loopback or self-test mode, so a hardware pass needs a second
  node on the bus; `canbus.py loopback --backend canable` refuses rather than
  pretending to pass.
"""
from __future__ import annotations

import threading
import time
from collections import deque

from canable_protocol import (CANABLE_PIDS, CANABLE_VID, VENDOR,
                              CanableError, LineReader, build_config_commands,
                              build_frame, describe_line, encode_command)
from clock import wall_time
from comport import ComError, find_usb_ports
from comport import open_port as _open_port
from controlcan import CanFrame

DEFAULT_SERIAL_BAUD = 115_200        # CDC ignores it; kept for pyserial users
READ_TIMEOUT = 0.2
RX_QUEUE_LEN = 20_000
CMD_REPLY_TIMEOUT = 0.5
_PORT_HINTS = {
    2: 'no such COM port - run `canable.py list` to see what is there.',
    5: 'access denied - close the serial monitor, python-can, or any other '
       'program holding the port.',
    33: 'the port is being used by another process.'}


def open_port(port: str, baud: int = DEFAULT_SERIAL_BAUD,
              timeout: float = READ_TIMEOUT, io: str = 'auto'):
    """Open the CDC port.  io: 'auto' (pyserial, then Win32), 'pyserial', 'win32'."""
    try:
        return _open_port(port, baud, timeout, io, port_hints=_PORT_HINTS)
    except ComError as e:
        raise CanableError(str(e)) from None


def list_canable_ports() -> list[dict]:
    """Every COM port whose USB identity carries VID 0x16D0 (CANable family).

    Returns [{'port', 'vid', 'pid', 'model', 'channels', 'canfd', 'serial',
    'hwid'}].  Enumeration lives in `comport.py`.  PID 0x117E is the
    normaldotcom/canable2-fw slcan build this driver speaks; the same VID with
    another PID is a Lawicel/candleLight/cantact device speaking a different
    protocol, so it is listed with an honest model name and left to the caller
    to warn about.
    """
    found = []
    for d in find_usb_ports(CANABLE_VID):
        pid = d.get('pid')
        model, ch, fd = CANABLE_PIDS.get(
            pid, ('slcan-family device (unrecognised PID)', 1, True))
        d['model'], d['channels'], d['canfd'] = model, ch, fd
        found.append(d)
    return sorted(found, key=lambda d: d['port'])


class CanableDevice:
    """Adapter-agnostic handle to one CANable 2.0 running slcan firmware."""

    backend = 'canable'

    def __init__(self, port=None, dev_index=0, serial_baud=DEFAULT_SERIAL_BAUD,
                 io='auto', channels=None, canfd=None, model=None,
                 port_obj=None):
        self.port = port
        self.dev_index = dev_index
        self.serial_baud = serial_baud
        self.io = io
        self._channels = int(channels or 1)
        self._is_canfd_capable = True if canfd is None else bool(canfd)
        self._model = model or VENDOR
        self._serial = port_obj
        self._serial_str = ''
        self._version = ''
        self._lock = threading.Lock()
        self._rx = deque(maxlen=RX_QUEUE_LEN)
        self._texts = deque(maxlen=64)
        self._filters = {}
        self._cfg = {}
        self._open = False
        self._opened = False
        self._stop = threading.Event()
        self._thread = None

    # ------------------------------------------------------------------ open
    @property
    def is_canfd_capable(self) -> bool:
        """Common CanDevice attribute (candev.py checks it before --fd)."""
        return self._is_canfd_capable

    @property
    def vendor(self) -> str:
        return VENDOR

    def open(self):
        if self._opened:

            return self
        if self._serial is None:
            if not self.port:
                ports = list_canable_ports()
                if not ports:
                    raise CanableError(
                        'no CANable adapter found (USB VID 0x16D0). Plug it in, '
                        'install the USB CDC driver, or name the port with '
                        '--port COM5.  Run: python candev.py detect')
                if len(ports) > 1 and self.dev_index is None:
                    raise CanableError(
                        f'{len(ports)} CANable adapters present '
                        f'({", ".join(p["port"] for p in ports)}); select one '
                        'with --port')
                self.port = ports[min(self.dev_index or 0,
                                      len(ports) - 1)]['port']
            self._serial = open_port(self.port, self.serial_baud,
                                     timeout=READ_TIMEOUT, io=self.io)
        self._opened = True
        self._stop.clear()
        self._thread = threading.Thread(target=self._rx_loop, daemon=True)
        self._thread.start()
        self._version = self.version()          # 'V' also proves the port talks
        return self

    def close(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        if self._serial is not None:
            try:
                self._serial.close()
            except Exception:
                pass
            self._serial = None
        self._open = self._opened = False

    def __enter__(self):
        return self.open()

    def __exit__(self, *exc):
        self.close()
        return False

    # --------------------------------------------------------- receive path
    def _rx_loop(self):
        reader = LineReader()
        while not self._stop.is_set():
            ser = self._serial
            if ser is None:
                return
            try:
                chunk = ser.read(4096)
            except Exception:
                return                          # unplugged while running
            if not chunk:
                # Real ports block up to their read timeout; a simulated one
                # returns instantly, and spinning here burns a core and starves
                # the main thread of the GIL (measured: 40k+ reads before the
                # writer got scheduled).  Yield instead.
                time.sleep(0.001)
                continue

            for kind, item in reader.feed(chunk):
                if kind == 'frame':
                    # slcan carries no time at all, so this is the only clock a CANable
                    # capture can have - taken as the line comes off the port, not later
                    # when receive() happens to drain the queue.
                    item.received_at = wall_time()
                    with self._lock:
                        self._rx.append(item)
                elif item.strip():
                    with self._lock:
                        self._texts.append(item.strip())

    def _texts_since(self, mark: int, timeout: float = CMD_REPLY_TIMEOUT):
        """Text lines the firmware sent after queue position `mark`."""
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                got = list(self._texts)[mark:]
            if got or time.monotonic() >= deadline:
                return got
            time.sleep(0.01)

    def _ask(self, cmd: str, timeout: float = CMD_REPLY_TIMEOUT) -> str:
        """Send one command and return the device's text answer, or ''."""
        if self._serial is None:
            raise CanableError('device not open - call open() first')
        with self._lock:
            mark = len(self._texts)
        self._serial.write(encode_command(cmd))
        got = self._texts_since(mark, timeout)
        return got[-1] if got else ''

    def _send(self, data: bytes) -> None:
        if self._serial is None:
            raise CanableError('device not open - call open() first')
        self._serial.write(data)

    def _check_channel(self, can_index: int) -> None:
        if not 0 <= int(can_index) < self._channels:
            raise CanableError(
                f'channel {can_index} does not exist: this firmware is the '
                f'single-channel CANable 2.0 build ({self._channels} channel). '
                'Use --channel 0, or a second adapter for a second bus.')

    # ------------------------------------------------------ channel handling
    def channels(self) -> int:
        return self._channels

    def model_name(self) -> str:
        return self._model

    _retransmit = 'normal'

    def init_channel(self, can_index=0, bitrate='500K', mode='normal',
                     data_bitrate=None, fd=None, custom_baud=False,
                     acc_code=0, acc_mask=0xFFFFFFFF, filter=1,
                     open_bus: bool = True) -> None:
        """Configure the channel: C, M?, A?, S?, [Y?], then O.

        The order matters twice over: the firmware ignores M/A/S while the
        channel is open, and `O` latches the settings - so everything is
        written between a `C` and an `O`.  Unlike the ZQWL stick this device
        cannot emit or accept anything until `O` has been sent, hence
        `open_bus=True` by default; `start()`/`stop()` stay available and are
        idempotent.
        """
        self._check_channel(can_index)
        if custom_baud:
            raise CanableError(
                'slcan has no custom-bitrate command - this firmware only '
                'accepts its S0-S8/S9 presets (10k to 1M, plus 83.3k)')
        if (fd or data_bitrate) and not self._is_canfd_capable:
            raise CanableError(f'{self._model} has no CANFD; drop --fd')
        if fd is False and data_bitrate:
            raise CanableError('a data bitrate was given without CANFD; drop '
                               '--data-bitrate or add --fd')
        cmds = build_config_commands(bitrate, data_bitrate, mode=mode,
                                     retransmit=self._retransmit)
        for cmd in cmds:
            self._send(cmd)
            time.sleep(0.005)                   # keep the firmware's UART calm
        self._cfg = {'bitrate': bitrate, 'data_bitrate': data_bitrate,
                     'mode': mode, 'fd': bool(fd or data_bitrate)}
        self._open = False
        if open_bus:
            self.start(can_index)

    _SEND_ALIASES = {None: None, 'normal': 'normal', 'auto': 'normal',
                     'retry': 'normal', 'single': 'single',
                     'single_shot': 'single',
                     # canbus.py passes controlcan's int constants
                     '0': 'normal', '1': 'single', 0: 'normal', 1: 'single'}

    def _norm_send_type(self, send_type):
        """`normal`/`single` from the many spellings the CLIs use."""
        if send_type in (None, 'None'):
            return None
        try:
            name = self._SEND_ALIASES[send_type]
        except (KeyError, TypeError):
            name = self._SEND_ALIASES.get(str(send_type).lower(),
                                          str(send_type).lower())
        if name not in ('normal', 'single'):
            raise CanableError(f'unknown send type {send_type!r}; use normal '
                               '(auto-retry) or single (single shot)')
        return name

    def _set_retransmit(self, send_type) -> None:
        """Switch auto-retry on/off; only legal while the channel is closed."""
        name = self._norm_send_type(send_type) or 'normal'
        code = 'A0' if name == 'single' else 'A1'
        self.stop()
        self._send(encode_command(code))
        self._retransmit = name
        time.sleep(0.005)
        self.start()


    def start(self, can_index=0) -> None:
        """Open the channel ('O'): join the bus and start ACKing frames."""
        self._check_channel(can_index)
        if not self._open:
            self._send(encode_command('O'))
            self._open = True
            time.sleep(0.02)

    def stop(self, can_index=0) -> None:
        """Close the channel ('C'); required before any M/A/S change."""
        self._check_channel(can_index)
        if self._open:
            self._send(encode_command('C'))
            self._open = False

    def reset(self, can_index=0) -> None:
        """Close and reopen - the slcan equivalent of a channel restart."""
        self.stop(can_index)
        time.sleep(0.05)
        self.start(can_index)

    def set_id_filter(self, can_index=0, ranges=None) -> None:
        """Software id/mask filter: [(is_ext, id, mask), ...] or [(id, mask), ...].

        The firmware has no hardware acceptance-filter command, so matching
        happens on this side after the frames have been received.
        """
        self._check_channel(can_index)
        if not ranges:
            self._filters[int(can_index)] = None
            return
        rules = []
        for item in ranges:
            if len(item) == 3:
                is_ext, ident, mask = item
            else:
                is_ext, ident, mask = False, item[0], item[1]
            rules.append((bool(is_ext), int(ident), int(mask)))
        self._filters[int(can_index)] = rules

    def _accept(self, can_index: int, frame) -> bool:
        rules = self._filters.get(int(can_index))
        if not rules:
            return True
        for is_ext, ident, mask in rules:
            if is_ext != frame.is_ext:
                continue
            if (frame.id & mask) == (ident & mask):
                return True
        return False

    # ------------------------------------------------------------ data path
    def transmit(self, can_index=0, frames=(), send_type=None) -> int:
        """Write frames; returns how many the firmware accepted on the wire.

        slcan gives no TX confirmation: `can_tx()` only queues into the
        firmware's TX ring and answers nothing, so this is **not** an ACK
        count.  On a bus with no other node the frame sits in the FDCAN
        controller retrying (or is dropped once, with `--single`) and no error
        is reported anywhere.  Proving a frame really went out needs a second
        node on the bus - see example/CANable2/.
        """

        self._check_channel(can_index)
        frames = list(frames)
        if not self._is_canfd_capable:
            for f in frames:
                if getattr(f, 'is_fd', False):
                    raise CanableError(f'{self._model} has no CANFD; drop --fd')
        want = self._norm_send_type(send_type)
        if want is not None and want != self._retransmit:
            self._set_retransmit(send_type)
        if not self._open:
            raise CanableError(
                'the channel is closed - the firmware discards frames until it '
                'is opened with O.  Call start() (or drop --no-start).')
        for f in frames:
            self._send(build_frame(f))
        return len(frames)

    def receive(self, can_index=0, max_frames=2500, wait_ms=0) -> list:
        """Frames queued by the receive thread, oldest first."""
        self._check_channel(can_index)
        deadline = time.monotonic() + max(0, int(wait_ms)) / 1000.0
        out = []
        while len(out) < max_frames:
            with self._lock:
                if self._rx:
                    out.append(self._rx.popleft())
                    continue
            if time.monotonic() >= deadline:
                break
            time.sleep(0.002)
        if not self._filters.get(int(can_index)):
            return out
        return [f for f in out if self._accept(can_index, f)]

    def get_receive_num(self, can_index=0) -> int:
        self._check_channel(can_index)
        with self._lock:
            return len(self._rx)

    def clear_buffer(self, can_index=0) -> None:
        self._check_channel(can_index)
        with self._lock:
            self._rx.clear()

    # -------------------------------------------------------- device queries
    def version(self) -> str:
        """The firmware's answer to 'V' - e.g. '16e7497-dirty github.com/...'."""
        if not self._serial_str:
            self._serial_str = self._ask('V')
        return self._serial_str

    def error_register(self) -> str:
        """The firmware's answer to 'E'.

        Read the fine print: this is `error_reg()` from the firmware's
        error.c - a **sticky bitmask of internal error asserts since boot**
        (ERR_CAN_TXFAIL, ERR_FULLBUF_CANTX, ...), not the CAN controller's
        TEC/REC counters.  `0` therefore means "the firmware has not
        complained", it does **not** prove a frame was ACKed, and the value
        only clears on a reboot.  Note the line has **no trailing CR** in
        canable2-fw, which is why the deframer treats un-terminated text as a
        complete answer instead of waiting for a delimiter that never comes.
        """
        return self._ask('E')


    def bus_state(self, can_index=0) -> str:
        return 'on-bus' if self._open else 'off-bus'

    def raw(self, line: str, wait: float = CMD_REPLY_TIMEOUT) -> list:
        """Send one arbitrary line (CR added) and return the device's answer."""
        self._send(encode_command(str(line).strip()))
        with self._lock:
            mark = len(self._texts)
        return self._texts_since(mark, wait)

    def describe_raw(self, line: str) -> str:
        return describe_line(line.encode('ascii', 'replace'))

    def read_board_info(self) -> dict:
        """Adapter-agnostic description consumed by candev.py / canbus.py."""
        return {'vendor': VENDOR, 'model': self._model,
                'backend': self.backend, 'can_channels': self._channels,
                'canfd': self._is_canfd_capable, 'serial': self._serial_str,
                'hw_version': -1, 'fw_version': -1,
                'bitrate': self._cfg.get('bitrate'),
                'data_bitrate': self._cfg.get('data_bitrate'),
                'mode': self._cfg.get('mode', 'normal'),
                'serial_baud': self.serial_baud,
                'version': self._version, 'port': self.port}


# ---------------------------------------------------------------------------
# offline selftest
# ---------------------------------------------------------------------------
class _FakePort:
    """A small slcan firmware simulator so the driver is testable with nothing
    plugged in.

    It answers `V` and `E` (and, like the real firmware, the `E` answer has no
    trailing CR), records every command line it is given, and echoes
    transmitted frames back.  The echo is a test convenience that real
    hardware does **not** provide - a CANable has no loopback mode - so the
    selftest uses it only to prove the encode/decode path round-trips, and the
    hardware bring-up in example/CANable2 checks the wire for real instead.
    """

    VERSION = '16e7497-dirty github.com/normaldotcom/canable2.git'

    def __init__(self, echo: bool = True):
        self.lines = []
        self._cmd = bytearray()
        self._pending = bytearray()
        self.closed = False
        self.echo = echo
        self.open_bus = False

    def write(self, data: bytes) -> int:
        self._cmd.extend(bytes(data))
        while True:
            i = self._cmd.find(b'\r')
            if i < 0:
                break
            self._handle(bytes(self._cmd[:i]).strip())
            del self._cmd[:i + 1]
        return len(data)

    def _handle(self, line: bytes) -> None:
        self.lines.append(line.decode('latin1'))
        if line == b'V':
            self._pending += self.VERSION.encode() + b'\r'
        elif line == b'E':
            self._pending += b'CANable Error Register: 0'   # no CR, like fw
        elif line == b'O':
            self.open_bus = True
        elif line == b'C':
            self.open_bus = False
        elif line[:1] in (b't', b'T', b'r', b'R', b'd', b'D', b'b', b'B'):
            if self.echo:
                self._pending += line + b'\r'

    def read(self, n: int = 4096) -> bytes:
        out = bytes(self._pending[:n])
        del self._pending[:n]
        return out

    def in_waiting(self) -> int:
        return len(self._pending)

    def reset_input_buffer(self) -> None:
        self._pending.clear()

    def close(self) -> None:
        self.closed = True


def _wait_for(fn, timeout: float = 1.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        got = fn()
        if got:
            return got
    return fn()


def selftest() -> int:
    from canable_protocol import selftest as codec_selftest
    rc = codec_selftest()

    fake = _FakePort()
    dev = CanableDevice(port='COM-FAKE', port_obj=fake)
    dev.open()
    assert dev.channels() == 1, 'this firmware is single-channel'
    assert 'canable2' in dev.version().lower(), dev.version()
    assert 'Error Register' in dev.error_register(), dev.error_register()
    assert fake.lines[:2] == ['V', 'E'], fake.lines[:2]

    # ---- configuration order is the whole trick: C M A S [Y] then O -------
    mark = len(fake.lines)
    dev.init_channel(0, '500K', data_bitrate='2M', fd=True)
    assert fake.lines[mark:] == ['C', 'M0', 'A1', 'S6', 'Y2', 'O'], \
        fake.lines[mark:]
    assert dev.bus_state(0) == 'on-bus'
    mark = len(fake.lines)
    dev.init_channel(0, '250K', mode='listen_only')
    assert fake.lines[mark:] == ['C', 'M1', 'A1', 'S5', 'O'], fake.lines[mark:]
    assert dev._open, 'init_channel must leave the channel opened with O'

    # ---- data path ---------------------------------------------------------
    assert dev.transmit(0, [CanFrame(id=0x123, data=b'\x01\x02')]) == 1
    assert fake.lines[-1] == 't12320102', fake.lines[-1]
    rxs = _wait_for(lambda: dev.receive(0, wait_ms=50))
    assert rxs and rxs[0].id == 0x123 and rxs[0].data == b'\x01\x02', rxs

    fd_f = CanFrame(id=0x18DAF110, data=bytes(range(16)), is_ext=True,
                    is_fd=True, brs=True)
    dev.transmit(0, [fd_f])
    assert fake.lines[-1] == 'B18DAF110A' + bytes(range(16)).hex().upper(), \
        fake.lines[-1]
    rxs = _wait_for(lambda: dev.receive(0, wait_ms=50))
    assert rxs and rxs[0].is_fd and rxs[0].brs and rxs[0].id == 0x18DAF110 \
        and len(rxs[0].data) == 16, rxs

    # ---- software id filter (the firmware has no hardware filter) ---------
    dev.clear_buffer()
    dev.set_id_filter(0, [(False, 0x200, 0x300)])
    dev.transmit(0, [CanFrame(id=0x123, data=b'\x01'),
                     CanFrame(id=0x250, data=b'\x02')])
    seen = []

    def poll():
        seen.extend(dev.receive(0, wait_ms=20))
        return seen

    _wait_for(poll)
    assert [f.id for f in seen] == [0x250], seen
    dev.set_id_filter(0, [])

    # ---- single-shot closes, writes A0, reopens, then sends ---------------
    mark = len(fake.lines)
    dev.transmit(0, [CanFrame(id=0x321, data=b'\x99')], send_type='single')
    assert fake.lines[mark:] == ['C', 'A0', 'O', 't321199'], fake.lines[mark:]
    assert dev.bus_state(0) == 'on-bus'

    # ---- canbus.py passes controlcan's int constants, not strings ---------
    # (SEND_NORMAL, SEND_SINGLE = 0, 1).  Accepting only the words made
    # `canbus.py send --backend canable` die with "unknown send type 0".
    # The device is in single-shot mode from the case above, so int 1 is a
    # no-op and int 0 has to reconfigure.
    mark = len(fake.lines)
    dev.transmit(0, [CanFrame(id=0x322, data=b'\x98')], send_type=1)
    assert fake.lines[mark:] == ['t322198'], fake.lines[mark:]
    mark = len(fake.lines)
    dev.transmit(0, [CanFrame(id=0x323, data=b'\x97')], send_type=0)
    assert fake.lines[mark:] == ['C', 'A1', 'O', 't323197'], fake.lines[mark:]
    # asking for the mode it is already in must not churn the channel
    mark = len(fake.lines)
    dev.transmit(0, [CanFrame(id=0x324, data=b'\x96')], send_type=0)
    assert fake.lines[mark:] == ['t324196'], fake.lines[mark:]
    try:
        dev.transmit(0, [CanFrame(id=1, data=b'')], send_type='bogus')
        raise AssertionError('bogus send type accepted')
    except CanableError:
        pass
    dev.transmit(0, [CanFrame(id=0x325, data=b'\x95')], send_type='normal')


    # ---- guards ------------------------------------------------------------
    for bad, why in ((lambda: dev.init_channel(1, '500K'), 'channel 1'),
                     (lambda: dev.init_channel(0, '500K',
                                               custom_baud=True),
                      'custom bitrate'),
                     (lambda: dev.init_channel(0, '15K'),
                      'unsupported bitrate'),
                     (lambda: dev.init_channel(0, '500K', fd=False,
                                               data_bitrate='2M'),
                      'data bitrate without --fd'),
                     (lambda: dev.transmit(0, [CanFrame(id=1, data=b'')],
                                           send_type='bogus'), 'send type')):
        try:
            bad()
            raise AssertionError(f'accepted {why}')
        except CanableError:
            pass
    dev.stop()
    try:
        dev.transmit(0, [CanFrame(id=1, data=b'')])
        raise AssertionError('transmit accepted while the channel is closed')
    except CanableError:
        pass
    dev.start()
    assert isinstance(dev.raw('N'), list), 'silent commands must not hang'
    dev.close()
    assert fake.closed

    # a classic-CAN-only board must refuse --fd
    can_only = _FakePort()
    d2 = CanableDevice(port='COM-FAKE2', canfd=False,
                       model='CANable (classic CAN only)', port_obj=can_only)
    d2.open()
    try:
        d2.init_channel(0, '500K', fd=True)
        raise AssertionError('classic-CAN board accepted --fd')
    except CanableError:
        pass
    d2.close()
    print('canable_device selftest PASS (V/E queries, C-M-A-S-Y-O ordering '
          'with silent mode written while closed, CAN + CANFD round trip, '
          'software id filter, single-shot reconfigure, channel/bitrate/FD '
          'guards, closed-channel transmit refusal)')
    return rc


if __name__ == '__main__':
    import argparse
    import sys
    ap = argparse.ArgumentParser(description='CANable driver selftest')
    ap.add_argument('cmd', choices=['selftest', 'list'])
    args = ap.parse_args()
    if args.cmd == 'list':
        for d in list_canable_ports():
            print(f'{d["port"]:8} {d["model"]:34} {d["channels"]} channel(s) '
                  f'{"CANFD" if d["canfd"] else "CAN"} {d["serial"] or ""}')
        sys.exit(0)
    sys.exit(selftest())





