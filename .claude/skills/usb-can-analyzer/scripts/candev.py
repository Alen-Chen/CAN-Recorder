#!/usr/bin/env python3
"""One API, three USB-CAN backends: CANalyst-II, ZQWL, CANable 2.0 (slcan).

``candev`` is the entry point every script here uses.  It answers two questions
for you - *which adapter family is plugged in* and *which driver object talks to
it* - so application code never mentions ControlCAN.dll or a COM port:

    import candev
    for a in candev.detect():
        print(a)                       # model, channels, CANFD, port / devIndex
    dev = candev.open_device()         # auto-detect, opens the device
    dev.init_channel(0, bitrate='500K')
    dev.start(0)
    dev.transmit(0, [CanFrame(id=0x123, data=b'\x01')])
    frames = dev.receive(0)
    dev.close()

Backends
    canalyst  ControlCAN.dll, VCI_USBCAN2 (USBCAN-2A/2C/2E-U/CANalyst-II).
              Classic CAN only - 11/29-bit, <=8 data bytes.
    zqwl      ZQWL-UCAN / ZQWL-UCANFD over its USB CDC virtual COM port.
              Classic CAN and CANFD (<=64 bytes, separate data-phase bitrate).
    canable   CANable 2.0 running the normaldotcom/canable2-fw slcan firmware
              (USB VID 0x16D0 / PID 0x117E) on its CDC COM port.  One channel,
              classic CAN and CANFD (<=64 bytes, 2M/5M data phase), and no TX
              acknowledgement - see references/slcan_protocol.md.

All drivers expose the same surface: open/close, init_channel, start, reset,
clear_buffer, set_id_filter, transmit, receive, get_receive_num,
read_board_info, plus the attributes `backend`, `vendor`, `is_canfd_capable`.
CANFD frames ride on the shared `CanFrame` type via `is_fd` / `brs`.

Commands:
    python candev.py detect     what is plugged in (all three families)
    python candev.py info       board info of the auto-selected adapter
    python candev.py selftest   offline checks of every layer, no hardware
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass, field

from controlcan import (CanFrame, ControlCanError, USBCAN, VCI_USBCAN2,
                        FILTER_ALL)

CANALYST, ZQWL, CANABLE, AUTO = 'canalyst', 'zqwl', 'canable', 'auto'


class CanDevError(ControlCanError):
    """Raised by the adapter layer (also catchable as ControlCanError)."""



@dataclass
class Adapter:
    """One physical adapter found on the machine, backend-agnostic."""
    backend: str
    model: str
    channels: int
    canfd: bool
    port: str = None          # zqwl / canable: COM port
    dev_index: int = 0        # canalyst: VCI DevIndex
    dev_type: int = None      # canalyst: VCI DevType

    serial: str = ''
    detail: str = ''

    def __str__(self) -> str:
        where = f'port {self.port}' if self.port else \
            f'DevIndex {self.dev_index}'
        return (f'[{self.backend}] {self.model} - {self.channels} channel(s), '
                f'{"CAN+CANFD" if self.canfd else "CAN only"}, {where}'
                + (f', S/N {self.serial}' if self.serial else ''))


@dataclass
class Detection:
    """Result of detect(): iterable list of adapters plus probe notes."""
    adapters: list = field(default_factory=list)
    notes: list = field(default_factory=list)

    def __iter__(self):
        return iter(self.adapters)

    def __len__(self):
        return len(self.adapters)

    def __bool__(self):
        return bool(self.adapters)

    def __getitem__(self, i):
        return self.adapters[i]


# ---------------------------------------------------------------------------
# detection
# ---------------------------------------------------------------------------
def _probe_canalyst(dev_type=VCI_USBCAN2, notes=None) -> list:
    try:
        from controlcan import load_dll
        dll = load_dll()
    except ControlCanError as e:
        if notes is not None:
            notes.append(f'canalyst: {str(e).splitlines()[-1]}')
        return []
    try:
        found = USBCAN(dev_type=dev_type, dll=dll).find_devices()
    except ControlCanError as e:
        if notes is not None:
            notes.append(f'canalyst: {e}')
        return []
    out = []
    for i, info in enumerate(found):
        out.append(Adapter(
            backend=CANALYST,
            model=info.get('hw_type') or 'USBCAN-2A / CANalyst-II',
            channels=int(info.get('can_channels') or 2),
            canfd=False,
            dev_index=i, dev_type=dev_type,
            serial=info.get('serial', ''),
            detail=f'hw {info.get("hw_version")} fw {info.get("fw_version")} '
                   f'drv {info.get("driver_version")} lib '
                   f'{info.get("library_version")}'))
    return out


def _probe_zqwl(notes=None) -> list:
    try:
        from zqwl_device import list_zqwl_ports
        found = list_zqwl_ports()
    except Exception as e:                          # noqa: BLE001
        if notes is not None:
            notes.append(f'zqwl: {e}')
        return []
    return [Adapter(backend=ZQWL, model=d.get('model') or 'ZQWL USB-CAN(FD)',
                    channels=int(d.get('channels') or 2),
                    canfd=bool(d.get('canfd')), port=d['port'],
                    serial=d.get('serial') or '',
                    detail=f'PID {d["pid"]:#06x}' if d.get('pid') else '')
            for d in found]


def _probe_canable(notes=None) -> list:
    try:
        from canable_device import list_canable_ports
        found = list_canable_ports()
    except Exception as e:                          # noqa: BLE001
        if notes is not None:
            notes.append(f'canable: {e}')
        return []
    out = []
    for d in found:
        detail = f'PID {d["pid"]:#06x}' if d.get('pid') else ''
        if d.get('pid') != 0x117E:
            detail += ('  [not the 0x117E slcan build - candleLight/cantact '
                       'firmware speaks a different protocol]')
        out.append(Adapter(backend=CANABLE,
                           model=d.get('model') or 'CANable 2.0 (slcan)',
                           channels=int(d.get('channels') or 1),
                           canfd=bool(d.get('canfd')), port=d['port'],
                           serial=d.get('serial') or '', detail=detail.strip()))
    return out


def detect(include_controlcan: bool = True, include_zqwl: bool = True,
           include_canable: bool = True,
           dev_type: int = VCI_USBCAN2) -> Detection:
    """Every supported adapter currently attached, whatever the family.

    Probing never raises: a missing ControlCAN.dll or an unreadable registry
    key turns into a note, which is what makes `candev.py detect` a usable
    diagnostic on a fresh machine.
    """
    det = Detection()
    if include_controlcan:
        det.adapters += _probe_canalyst(dev_type, det.notes)
    if include_zqwl:
        det.adapters += _probe_zqwl(det.notes)
    if include_canable:
        det.adapters += _probe_canable(det.notes)
    return det



# ---------------------------------------------------------------------------
# opening a device
# ---------------------------------------------------------------------------
def _open_canalyst(adapter: Adapter, dev_type: int):
    dev = USBCAN(dev_type=adapter.dev_type or dev_type,
                 dev_index=adapter.dev_index)
    dev.open()
    dev.adapter = adapter
    return dev


def _open_zqwl(adapter: Adapter, port, dev_index, serial_baud, io):
    from zqwl_device import ZQWLDevice
    kwargs = {}
    if os.environ.get('CANDEV_FAKE_ZQWL'):
        # Test/demo seam: talk to the loopback fake port instead of hardware,
        # so the CLIs can be exercised on a machine with no adapter attached.
        from zqwl_device import _FakePort
        kwargs['port_obj'] = _FakePort()
    dev = ZQWLDevice(port=port or (adapter.port if adapter else None),
                     dev_index=dev_index if adapter is None
                     else adapter.dev_index,
                     serial_baud=serial_baud, io=io,
                     channels=adapter.channels if adapter else None,
                     canfd=adapter.canfd if adapter else None,
                     model=adapter.model if adapter else None, **kwargs)
    dev.open()
    dev.adapter = adapter or Adapter(ZQWL, dev.model_name(), dev.channels(),
                                     dev.is_canfd_capable, port=dev.port)
    return dev


def _open_canable(adapter: Adapter, port, dev_index, serial_baud, io):
    from canable_device import CanableDevice
    from canable_device import DEFAULT_SERIAL_BAUD as CAN_BAUD
    kwargs = {}
    if os.environ.get('CANDEV_FAKE_CANABLE'):
        # Test/demo seam: talk to the slcan fake port instead of hardware, so
        # the CLIs and examples run on a machine with no adapter attached.
        from canable_device import _FakePort
        kwargs['port_obj'] = _FakePort()
    dev = CanableDevice(port=port or (adapter.port if adapter else None),
                        dev_index=dev_index if adapter is None
                        else adapter.dev_index,
                        serial_baud=serial_baud or CAN_BAUD, io=io,
                        channels=adapter.channels if adapter else None,
                        canfd=adapter.canfd if adapter else None,
                        model=adapter.model if adapter else None, **kwargs)
    dev.open()
    dev.adapter = adapter or Adapter(CANABLE, dev.model_name(), dev.channels(),
                                     dev.is_canfd_capable, port=dev.port)
    return dev


def _pick_by_port(adapters, port, what: str) -> list:
    """Filter a same-family list down to the one unit the user named."""
    wanted = [a for a in adapters
              if port is None or str(a.port).upper() == str(port).upper()]
    if not wanted:
        raise CanDevError(f'no {what} adapter on {port}; found: '
                          + ', '.join(str(a.port) for a in adapters))
    if len(wanted) > 1 and port is None:
        raise CanDevError(f'several {what} adapters present, name one with '
                          '--port: ' + ', '.join(str(a.port) for a in wanted))
    return wanted


def open_device(backend: str = AUTO, port: str = None, dev_index: int = 0,
                dev_type: int = VCI_USBCAN2, serial_baud: int = None,
                io: str = 'auto', detect_first: bool = True):
    """Return an opened device object with the common CanDevice surface.

    backend='auto' looks at what is actually plugged in:
      * exactly one family present  -> that one is used, no questions asked
      * several families present    -> CanDevError listing them, so the user
        picks with --backend instead of the script guessing at a live bus
      * nothing present             -> CanDevError carrying the probe notes
        (missing DLL, missing driver, vendor GUI holding the port, ...)
    """
    if backend not in (AUTO, CANALYST, ZQWL, CANABLE):
        raise CanDevError(f'unknown --backend {backend!r} '
                          '(auto | canalyst | zqwl | canable)')
    from zqwl_device import DEFAULT_SERIAL_BAUD

    if backend == CANALYST:
        return _open_canalyst(Adapter(CANALYST, 'USBCAN-2A / CANalyst-II', 2,
                                      False, dev_index=dev_index,
                                      dev_type=dev_type), dev_type)
    if backend == ZQWL:
        return _open_zqwl(None, port, dev_index,
                          serial_baud or DEFAULT_SERIAL_BAUD, io)
    if backend == CANABLE:
        return _open_canable(None, port, dev_index, serial_baud, io)

    det = detect(dev_type=dev_type) if detect_first else Detection()
    kinds = {a.backend for a in det.adapters}
    if not det.adapters:
        raise CanDevError(
            'no supported USB-CAN adapter found.\n  '
            + '\n  '.join(det.notes or ['every probe came back empty'])
            + '\n  Expected either a CANalyst-II / USBCAN-2A (ControlCAN.dll, '
              'device type 4), a ZQWL-UCAN(FD) on a COM port (USB VID 0x3562), '
              'or a CANable 2.0 with slcan firmware on a COM port (USB VID '
              '0x16D0). Close the vendor GUI (CAN Tool / ZQWL-USB-CANFD-Tool) '
              'and any serial monitor, then retry, or force one with '
              '--backend canalyst|zqwl|canable.')
    if len(kinds) > 1:
        raise CanDevError(
            'multiple adapter families are plugged in, refusing to guess:\n  '
            + '\n  '.join(str(a) for a in det.adapters)
            + '\n  Re-run with --backend canalyst, zqwl or canable '
              '(plus --port COM7 / --dev-index N to pick the exact unit).')
    kind = kinds.pop()
    if kind == CANALYST:
        if dev_index >= len(det.adapters):
            raise CanDevError(f'--dev-index {dev_index}: only '
                              f'{len(det.adapters)} CANalyst adapter(s) found')
        return _open_canalyst(det.adapters[dev_index], dev_type)
    # Both serial families address their units by COM port.
    if kind == CANABLE:
        wanted = _pick_by_port(det.adapters, port, 'CANable')
        return _open_canable(wanted[0], port, dev_index, serial_baud, io)
    wanted = _pick_by_port(det.adapters, port, 'ZQWL')
    return _open_zqwl(wanted[0], port, dev_index,
                      serial_baud or DEFAULT_SERIAL_BAUD, io)



# ---------------------------------------------------------------------------
# one-call channel setup (what the CLIs use)
# ---------------------------------------------------------------------------
def parse_ranges(spec) -> list:
    """'0x1-0x5,0x18DA00F1' -> [(is_ext, start, end), ...]; passthrough lists."""
    if spec is None or isinstance(spec, (list, tuple)):
        return list(spec) if spec else None
    out = []
    for chunk in str(spec).split(','):
        chunk = chunk.strip()
        if not chunk:
            continue
        if '-' in chunk:
            a, b = chunk.split('-', 1)
            start, end = int(a, 0), int(b, 0)
        else:
            start = end = int(chunk, 0)
        out.append((start > 0x7FF or end > 0x7FF, start, end))
    return out


def init_channel(dev, channel: int, bitrate='500K', mode='normal',
                 data_bitrate=None, fd=None, custom_baud: bool = False,
                 ranges=None, acc_code: int = 0, acc_mask: int = 0xFFFFFFFF,
                 filter: int = FILTER_ALL) -> None:
    """Configure + start one channel on any backend, then apply filters.

    The classic-CAN backend gets acc/mask and the vendor ID-range filter; the
    ZQWL and CANable backends get the CANFD parameters, and their ID filters
    are applied in software (neither firmware has a hardware acceptance
    filter).
    """
    if (data_bitrate is not None or fd) and not dev.is_canfd_capable:
        model = getattr(getattr(dev, 'adapter', None), 'model', dev.backend)
        raise CanDevError(
            f'{model} cannot do CANFD (ControlCAN.dll / USBCAN-2A is classic '
            'CAN only). Drop --fd/--data-bitrate, or plug in a ZQWL-UCANFD or '
            'CANable 2.0 (slcan) adapter.')

    ranges = parse_ranges(ranges)
    if dev.backend == CANALYST:
        if ranges:
            dev.set_id_filter(channel, ranges)
        dev.init_channel(channel, bitrate=bitrate, mode=mode,
                         acc_code=acc_code, acc_mask=acc_mask, filter=filter)
    else:
        dev.init_channel(channel, bitrate=bitrate, mode=mode,
                         data_bitrate=data_bitrate, fd=fd,
                         custom_baud=custom_baud)
        if ranges:
            dev.set_id_filter(channel, ranges)
    dev.start(channel)


def open_channel(args, mode: str = 'normal', filter: int = FILTER_ALL):
    """open_device() + init_channel() + start() from parsed argparse options."""
    backend = getattr(args, 'backend', AUTO)
    # Refuse CANFD before touching a classic-CAN device: no point opening an
    # adapter that cannot do what was asked (and the answer is known already).
    if backend == CANALYST and (getattr(args, 'fd', False)
                                or getattr(args, 'data_bitrate', None)):
        raise CanDevError(
            'CANFD requested, but --backend canalyst is classic CAN only '
            '(ControlCAN.dll / USBCAN-2A). Drop --fd/--data-bitrate, or use '
            '--backend zqwl with a ZQWL-UCANFD adapter.')
    dev = open_device(backend=backend,
                      port=getattr(args, 'port', None),
                      dev_index=getattr(args, 'dev_index', 0),
                      dev_type=getattr(args, 'dev_type', VCI_USBCAN2),
                      serial_baud=getattr(args, 'serial_baud', None),
                      io=getattr(args, 'io', 'auto'))
    try:
        init_channel(dev, getattr(args, 'channel', 0),
                     bitrate=getattr(args, 'bitrate', '500K'), mode=mode,
                     data_bitrate=getattr(args, 'data_bitrate', None),
                     fd=getattr(args, 'fd', False),
                     custom_baud=getattr(args, 'custom_baud', False),
                     ranges=getattr(args, 'ranges', None), filter=filter)
    except BaseException:
        dev.close()
        raise
    return dev


def add_device_args(parser, default_bitrate: str = '500K', skip=()):
    """Attach the shared adapter options to an argparse (sub)parser.

    `skip` names options the caller already defines (e.g. a top-level
    --dev-index), so the same flags can be offered before and after a
    subcommand without an argparse conflict.
    """
    have = set(skip) | {a for a in parser._option_string_actions}
    g = parser.add_argument_group(
        'adapter', 'auto-detected: CANalyst-II/USBCAN-2A (ControlCAN.dll), '
                   'ZQWL-UCAN/UCANFD or CANable 2.0 slcan (virtual COM port)')
    # --dev-type/--dev-index default to SUPPRESS: scripts that also declare
    # them on the top-level parser (`canbus.py --dev-index 1 monitor ...`)
    # would otherwise see the subparser default silently overwrite the value.
    opts = [
        (('--backend',), dict(default=AUTO,
                              choices=[AUTO, CANALYST, ZQWL, CANABLE],
                              help='which adapter family to use '
                                   '(default: detect)')),
        (('--port',), dict(default=None,
                           help='virtual COM port of the ZQWL or CANable '
                                'adapter, e.g. COM7 (default: first port of '
                                'the family USB VID)')),
        (('--dev-index',), dict(type=int, default=argparse.SUPPRESS,
                                help='adapter index when several are plugged '
                                     'in')),
        (('--dev-type',), dict(type=int, default=argparse.SUPPRESS,
                               help='ControlCAN device type, 4 = '
                                    'USBCAN-2A/CANalyst-II')),
        (('--channel',), dict(type=int, default=0, help='CAN channel index')),
        (('--bitrate',), dict(default=default_bitrate,
                              help='arbitration-phase bitrate, e.g. 500K')),
        (('--data-bitrate',), dict(default=None,
                                   help='CANFD data-phase bitrate (100K..5M); '
                                        'the CANable slcan firmware only has '
                                        '2M and 5M')),
        (('--fd',), dict(action='store_true',
                         help='mark the channel CANFD (ZQWL / CANable '
                              'backends)')),
        (('--custom-baud',), dict(action='store_true',
                                  help='derive SJW/TSEG/BRP from the 60 MHz '
                                       'clock instead of the preset bitrate '
                                       'codes (ZQWL only - slcan has no '
                                       'custom-bitrate command)')),
        (('--serial-baud',), dict(type=int, default=None,
                                  help='CDC baud of the serial backends '
                                       '(ZQWL default 2000000; a CANable CDC '
                                       'port ignores it)')),
        (('--io',), dict(default='auto',
                         choices=['auto', 'pyserial', 'win32'],
                         help='serial implementation for the COM-port '
                              'backends (default: auto)')),
    ]

    for names, kw in opts:
        if set(names) & have:
            continue
        g.add_argument(*names, **kw)
        have |= set(names)
    return parser


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def cmd_detect(args) -> int:
    det = detect(include_controlcan=not args.no_canalyst,
                 include_zqwl=not args.no_zqwl,
                 include_canable=not getattr(args, 'no_canable', False),
                 dev_type=args.dev_type)
    if not det.adapters:
        print('no supported adapter found')
    for a in det.adapters:
        print(a)
        if a.detail:
            print(f'    {a.detail}')
    for n in det.notes:
        print(f'  note: {n}')
    if not det.adapters:
        print('\nChecklist:\n'
              '  CANalyst-II / USBCAN-2A: vendor ControlCAN.dll reachable '
              '($CONTROLCAN_DLL or user-provided assets/), driver installed, '
              'the vendor CAN '
              'Tool closed, 64-bit Python for the 64-bit DLL.\n'
              '  ZQWL: USB VID 0x3562 visible in Device Manager as a COM port '
              '(Windows binds usbser.sys to a CDC device; install the vendor '
              'CDC driver if it shows as an unknown device), '
              'ZQWL-USB-CANFD-Tool closed, `pip install pyserial` for faster '
              'enumeration.\n'
              '  CANable 2.0: USB VID 0x16D0 PID 0x117E listed as a COM port '
              '(usbser.sys CDC; the board enumerates as "CANable2 <git-sha> '
              'github.com/normaldotcom/canable2.git"), no serial monitor or '
              'python-can session holding the port. A CANable showing no COM '
              'port at all is running candleLight/cantact firmware, which this '
              'backend does not speak.')
        return 1
    return 0



def cmd_info(args) -> int:
    dev = open_device(backend=args.backend,
                      port=getattr(args, 'port', None),
                      dev_index=getattr(args, 'dev_index', 0),
                      dev_type=getattr(args, 'dev_type', VCI_USBCAN2),
                      serial_baud=getattr(args, 'serial_baud', None),
                      io=getattr(args, 'io', 'auto'))
    try:
        print(getattr(dev, 'adapter', dev.backend))
        for k, v in dev.read_board_info().items():
            if v not in ('', None):
                print(f'  {k:16} {v}')
        return 0
    finally:
        dev.close()


def selftest() -> int:
    from controlcan import selftest as cc_selftest
    from zqwl_device import selftest as zd_selftest
    from zqwl_protocol import selftest as zp_selftest
    from canable_protocol import selftest as cp_selftest
    from canable_device import selftest as cd_selftest
    rc = (cc_selftest() + zp_selftest() + zd_selftest()
          + cp_selftest() + cd_selftest())


    class _FakeDev:
        def __init__(self, backend, canfd, model='fake'):
            self.backend, self.is_canfd_capable = backend, canfd
            self.adapter = Adapter(backend, model, 2, canfd)
            self.calls = []

        def init_channel(self, ch, **kw):
            self.calls.append(('init', ch, kw))

        def start(self, ch):
            self.calls.append(('start', ch))

        def set_id_filter(self, ch, r):
            self.calls.append(('filter', ch, r))

        def close(self):
            self.calls.append(('close',))

    saved = {}

    def _set(name, fn):
        saved.setdefault(name, globals()[name])
        globals()[name] = fn

    try:
        _set('_probe_canalyst', lambda *a, **k: [])
        _set('_probe_zqwl', lambda *a, **k: [])
        _set('_probe_canable', lambda *a, **k: [])
        try:
            open_device('auto')
            raise AssertionError('open_device must fail with nothing attached')

        except CanDevError as e:
            assert 'no supported USB-CAN adapter' in str(e), e

        _set('_probe_canalyst', lambda *a, **k: [
            Adapter(CANALYST, 'CANalyst-II', 2, False, dev_index=0,
                    dev_type=VCI_USBCAN2)])
        seen = []
        _set('_open_canalyst', lambda ad, dt: (seen.append(ad),
                                               _FakeDev(CANALYST, False,
                                                        ad.model))[1])
        d = open_device('auto')
        assert d.backend == CANALYST and seen[-1].model == 'CANalyst-II'

        _set('_probe_zqwl', lambda *a, **k: [
            Adapter(ZQWL, 'ZQWL-UCANFD-200C', 2, True, port='COM7'),
            Adapter(ZQWL, 'ZQWL-UCANFD-100C', 1, True, port='COM8')])
        try:
            open_device('auto')
            raise AssertionError('ambiguous detection must raise')
        except CanDevError as e:
            assert 'refusing to guess' in str(e), e

        _set('_probe_canalyst', lambda *a, **k: [])
        _set('_open_zqwl', lambda ad, p, di, sb, io: (seen.append(ad),
                                                       _FakeDev(ZQWL, ad.canfd,
                                                                ad.model))[1])
        try:
            open_device('auto')
            raise AssertionError('two ZQWL ports without --port must raise')
        except CanDevError as e:
            assert '--port' in str(e), e
        d = open_device('auto', port='COM8')
        assert d.is_canfd_capable and seen[-1].port == 'COM8'

        # --- the third family: CANable 2.0 (slcan) --------------------------
        _set('_probe_zqwl', lambda *a, **k: [])
        _set('_probe_canable', lambda *a, **k: [
            Adapter(CANABLE, 'CANable 2.0 (slcan)', 1, True, port='COM5',
                    serial='207830905330')])
        _set('_open_canable', lambda ad, p, di, sb, io: (
            seen.append(ad), _FakeDev(CANABLE, ad.canfd, ad.model))[1])
        d = open_device('auto')
        assert d.backend == CANABLE and seen[-1].port == 'COM5', seen[-1]
        _set('_probe_canalyst', lambda *a, **k: [
            Adapter(CANALYST, 'CANalyst-II', 2, False, dev_index=0,
                    dev_type=VCI_USBCAN2)])
        _set('_probe_zqwl', lambda *a, **k: [
            Adapter(ZQWL, 'ZQWL-UCANFD-200C', 2, True, port='COM7')])
        try:
            open_device('auto')
            raise AssertionError('three families plugged in must not be guessed')
        except CanDevError as e:
            assert 'refusing to guess' in str(e) and 'canable' in str(e), e
        _set('_probe_canalyst', lambda *a, **k: [])
        _set('_probe_zqwl', lambda *a, **k: [])
        _set('_probe_canable', lambda *a, **k: [
            Adapter(CANABLE, 'CANable 2.0 (slcan)', 1, True, port='COM5'),
            Adapter(CANABLE, 'CANable 2.0 (slcan)', 1, True, port='COM6')])
        try:
            open_device('auto')
            raise AssertionError('two CANables without --port must raise')
        except CanDevError as e:
            assert 'COM6' in str(e) and '--port' in str(e), e
        d = open_device('auto', port='COM6')
        assert seen[-1].port == 'COM6'
        try:
            open_device('auto', port='COM9')
            raise AssertionError('a port with nothing on it must be refused')
        except CanDevError as e:
            assert 'no CANable adapter on COM9' in str(e), e

        # CANFD against the classic-CAN backend must be refused, not truncated

        try:
            init_channel(_FakeDev(CANALYST, False), 0, fd=True)
            raise AssertionError('CANFD accepted on the ControlCAN backend')
        except CanDevError as e:
            assert 'CANFD' in str(e), e
        fd_dev = _FakeDev(ZQWL, True)
        init_channel(fd_dev, 1, bitrate='500K', data_bitrate='2M', fd=True,
                     ranges=[(True, 0x700, 0x7FF)])
        assert [c[0] for c in fd_dev.calls] == ['init', 'filter', 'start'], \
            fd_dev.calls
        assert fd_dev.calls[0][2]['data_bitrate'] == '2M'
        cl = _FakeDev(CANALYST, False)
        init_channel(cl, 0, bitrate='250K', mode='listen_only',
                     ranges=[(False, 0x100, 0x1FF)])
        assert [c[0] for c in cl.calls] == ['filter', 'init', 'start']

        # CANFD against a forced classic-CAN backend must be refused *before*
        # the device is opened.
        seen.clear()

        def _boom(*a, **k):
            raise AssertionError('device opened for an impossible request')
        _set('_open_canalyst', _boom)
        _set('_open_zqwl', lambda ad, p, di, sb, io: (
            seen.append(getattr(ad, 'port', None) or p),
            _FakeDev(ZQWL, True, 'fake'))[1])
        ap2 = argparse.ArgumentParser()
        add_device_args(ap2)
        bad = ap2.parse_args(['--backend', 'canalyst', '--fd',
                              '--data-bitrate', '2M'])
        try:
            open_channel(bad)
            raise AssertionError('CANFD on canalyst backend must raise')
        except CanDevError as e:
            assert 'CANFD' in str(e), e
        ok = ap2.parse_args(['--backend', 'zqwl', '--fd',
                             '--data-bitrate', '2M', '--port', 'COM7'])
        d = open_channel(ok, mode='listen_only')
        assert d.backend == ZQWL and seen and seen[-1] == 'COM7'

        # CANable: CANFD is legal here, so it must reach init_channel
        _set('_open_canable', lambda ad, p, di, sb, io: (
            seen.append(getattr(ad, 'port', None) or p),
            _FakeDev(CANABLE, True, 'CANable 2.0 (slcan)'))[1])
        ca = ap2.parse_args(['--backend', 'canable', '--fd',
                             '--data-bitrate', '2M', '--port', 'COM5'])
        d = open_channel(ca, mode='normal')
        assert d.backend == CANABLE and seen and seen[-1] == 'COM5'
        ca_dev = _FakeDev(CANABLE, True, 'CANable 2.0 (slcan)')
        init_channel(ca_dev, 0, bitrate='500K', data_bitrate='2M', fd=True,
                     ranges=[(False, 0x100, 0x1FF)])
        assert [c[0] for c in ca_dev.calls] == ['init', 'filter', 'start'], \
            ca_dev.calls
        assert ca_dev.calls[0][2]['fd'] and ca_dev.calls[0][2]['data_bitrate']

        ap = argparse.ArgumentParser()
        add_device_args(ap, default_bitrate='250K')
        a = ap.parse_args(['--backend', 'zqwl', '--port', 'COM7', '--fd',
                           '--data-bitrate', '2M'])
        assert a.backend == 'zqwl' and a.port == 'COM7' and a.fd
        assert a.data_bitrate == '2M' and a.bitrate == '250K' and a.io == 'auto'
        a = ap.parse_args(['--backend', 'canable', '--port', 'COM5'])
        assert a.backend == 'canable' and a.channel == 0
        try:
            import contextlib
            import io as _io
            with contextlib.redirect_stderr(_io.StringIO()):
                ap.parse_args(['--backend', 'cantact'])
            raise AssertionError('an unsupported backend was accepted')
        except SystemExit:
            pass

    finally:
        globals().update(saved)
    print('candev selftest PASS (detection stubs for all three families, '
          'backend selection, ambiguity and --port errors, CANFD refusal on '
          'classic CAN, CANFD accepted on canable, filter ordering, CLI '
          'options)')
    return rc



def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest='cmd', required=True)

    p = sub.add_parser('detect', help='list every supported adapter attached')
    p.add_argument('--dev-type', type=int, default=VCI_USBCAN2)
    p.add_argument('--no-canalyst', action='store_true')
    p.add_argument('--no-zqwl', action='store_true')
    p.add_argument('--no-canable', action='store_true')
    p.set_defaults(fn=cmd_detect)


    p = sub.add_parser('info', help='board info of the selected adapter')
    add_device_args(p)
    p.set_defaults(fn=cmd_info)

    p = sub.add_parser('selftest', help='offline checks of every layer')
    p.set_defaults(fn=lambda a: selftest())

    args = ap.parse_args()
    try:
        return args.fn(args)
    except (ControlCanError, CanDevError) as e:
        print(f'ERROR: {e}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())




