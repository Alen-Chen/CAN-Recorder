#!/usr/bin/env python3
"""ZQWL USB-CAN(FD) adapter CLI (virtual COM port, USB VID 0x3562).

Everything here also works through the generic CLIs (`canbus.py monitor
--backend zqwl --port COM7`).  This script adds the ZQWL-only views: the COM
port / PID inventory, the 0x40 device-info and 0x41 serial blocks, the
heartbeat packet with the per-channel bus state, and a raw byte escape hatch
for the parameter fields the vendor PDF publishes only as screenshots.

Commands:
  list      COM ports carrying USB VID 0x3562 and what they are
  info      device info, serial number, channel count, CANFD capability
  status    heartbeat: which channels are open, bus state of each
  monitor   receive frames (CAN and CANFD)
  send      transmit one frame (--fd for CANFD)
  raw       send arbitrary bytes and print the device's config replies
  selftest  offline checks, no hardware needed

Examples:
  python zqwl.py list
  python zqwl.py info --port COM7
  python zqwl.py status --port COM7 --bitrate 500K
  python zqwl.py monitor --port COM7 --bitrate 500K --fd --data-bitrate 2M
  python zqwl.py send --port COM7 --bitrate 500K --id 0x123 --data 11223344
  python zqwl.py raw 49 3B 40 52 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 45 2E --port COM7
"""
from __future__ import annotations

import argparse
import sys
import time

import candev
from controlcan import CanFrame, ControlCanError
from zqwl_device import DEFAULT_SERIAL_BAUD, ZQWLDevice, list_zqwl_ports
from zqwl_protocol import (FUNC_DEVICE_INFO, FUNC_SERIAL, ZqwlError,
                           describe_config, describe_frame)


def pint(s) -> int:
    return int(str(s), 0)


def parse_hex(s) -> bytes:
    """'11 22 33', '11,22,33' or '112233' -> bytes (same rules as canbus.py)."""
    s = str(s).replace(',', ' ').strip()
    if not s:
        return b''
    parts = s.split()
    try:
        if len(parts) > 1:
            return bytes(int(p, 16) for p in parts)
        if len(s) % 2:
            raise ValueError('odd number of hex digits')
        return bytes.fromhex(s)
    except ValueError as e:
        raise ZqwlError(f'cannot parse hex data {s!r}: {e} '
                        '(use "11 22 33" or "112233")') from e


def _device(args) -> ZQWLDevice:
    """Open the ZQWL device.

    ``CANDEV_FAKE_ZQWL=1`` substitutes the loopback fake port from
    ``zqwl_device`` - handy for demos and tests on a machine with no adapter
    plugged in (the same fake the selftest uses).
    """
    import os
    kwargs = {}
    if os.environ.get('CANDEV_FAKE_ZQWL'):
        from zqwl_device import _FakePort
        kwargs['port_obj'] = _FakePort()
    # `or`, not a getattr default: argparse gives --serial-baud the value None
    # when it is absent, and a None baudrate reaches the COM driver and dies.
    dev = ZQWLDevice(port=getattr(args, 'port', None),
                     dev_index=getattr(args, 'dev_index', 0),
                     serial_baud=getattr(args, 'serial_baud', None)
                     or DEFAULT_SERIAL_BAUD,
                     io=getattr(args, 'io', 'auto'), **kwargs)
    dev.open()
    return dev


def cmd_list(args) -> int:
    found = list_zqwl_ports()
    if not found:
        print('no COM port with USB VID 0x3562 (ZQWL) found')
        print('  Plugged in?  Does Device Manager show it as a COM port '
              '(not an unknown device)?  Windows binds usbser.sys to a CDC '
              'device on current builds; if it is unknown, install the '
              'vendor CDC driver.')
        return 1
    for d in found:
        print(f'{d["port"]:8} {d["model"]:24} {d["channels"]} channel(s) '
              f'{"CAN+CANFD" if d["canfd"] else "CAN only"}'
              + (f'  S/N {d["serial"]}' if d.get('serial') else ''))
    return 0


def cmd_info(args) -> int:
    dev = _device(args)
    try:
        for k, v in dev.read_board_info().items():
            if v not in ('', None):
                print(f'  {k:14} {v}')
        for func, name in ((FUNC_DEVICE_INFO, 'device info 0x40'),
                           (FUNC_SERIAL, 'serial    0x41')):
            data = dev._read_block(func)
            print(f'  {name:20} ' + (data.hex(' ').upper() if data
                                     else 'no reply'))
        return 0
    finally:
        dev.close()


def cmd_status(args) -> int:
    dev = _device(args)
    try:
        dev.init_channel(args.channel, bitrate=args.bitrate,
                         data_bitrate=args.data_bitrate, fd=args.fd)
        dev.start(args.channel)
        hb = dev.heartbeat(timeout=2.0)
        if hb is None:
            print('no heartbeat within 2 s. The device only sends heartbeats '
                  'while a channel is open - check wiring, termination and '
                  'that the channel really opened (zqwl.py raw shows the '
                  'config replies).')
            return 1
        print('heartbeat:', hb['raw'])
        for ch, st in sorted(hb['channels'].items()):
            print(f'  CAN{ch}: {"open" if st["open"] else "closed"}, '
                  f'{st["bus_state"]}')
        print('  (bit meanings are from the protocol doc; the byte layout is '
              'published as an image, so trust the raw hex when diagnosing)')
        return 0
    finally:
        dev.close()


def _channel(args, mode='normal'):
    args.backend = 'zqwl'
    return candev.open_channel(args, mode=mode)


def cmd_monitor(args) -> int:
    dev = _channel(args, mode='listen_only')
    try:
        print(f'ZQWL monitor {dev.port} ch{args.channel} @ {args.bitrate}'
              + (f' fd/{args.data_bitrate}' if args.fd else '')
              + ' (Ctrl+C to stop) ...')
        t_end = time.monotonic() + args.duration if args.duration else None
        got = 0
        while True:
            for f in dev.receive(args.channel):
                print(describe_frame(f))
                got += 1
            if args.count and got >= args.count:
                break
            if t_end and time.monotonic() >= t_end:
                break
            time.sleep(0.002)
        print(f'done, {got} frame(s)')
        return 0
    finally:
        dev.close()


def cmd_send(args) -> int:
    dev = _channel(args)
    try:
        data = parse_hex(args.data) if args.data else b''
        f = CanFrame(id=pint(args.id), data=data, is_ext=args.ext,
                     is_fd=bool(args.fd),
                     brs=bool(args.brs) and bool(args.fd))
        n = dev.transmit(args.channel, [f])
        print(f'tx {n} frame: {describe_frame(f)}')
        if dev.heartbeat(timeout=0.5):
            print(f'bus state: {dev.bus_state(args.channel)}')
        return 0 if n else 1
    finally:
        dev.close()


def cmd_raw(args) -> int:
    pkt = parse_hex(args.packet)
    dev = _device(args)
    try:
        dev.raw(pkt)
        time.sleep(0.25)
        replies = [describe_config(p) for p in list(dev._cfg)]
        if not replies:
            print('no config reply (writes are not always echoed - verify '
                  'with `status` or a bus capture)')
        for line in replies:
            print('  reply:', line)
        return 0
    finally:
        dev.close()


def selftest() -> int:
    rc = candev.selftest()
    assert parse_hex('49 3B 40 52') == bytes.fromhex('493B4052')
    assert parse_hex('49,3B') == bytes.fromhex('493B')
    assert pint('0x7E0') == 0x7E0
    print('zqwl selftest PASS (hex/id parsing + every layer below)')
    return rc


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest='cmd', required=True)

    def dev_opts(sp, channel=True):
        sp.add_argument('--port', default=None,
                        help='ZQWL virtual COM port (default: first VID '
                             '0x3562 port)')
        sp.add_argument('--dev-index', type=int, default=0)
        sp.add_argument('--serial-baud', type=int, default=None)
        sp.add_argument('--io', default='auto',
                        choices=['auto', 'pyserial', 'win32'])
        if channel:
            sp.add_argument('--channel', type=int, default=0)
            sp.add_argument('--bitrate', default='500K')
            sp.add_argument('--data-bitrate', default=None,
                            help='CANFD data phase, e.g. 2M')
            sp.add_argument('--fd', action='store_true')
        return sp

    p = sub.add_parser('list', help='ZQWL COM ports and models')
    p.set_defaults(fn=cmd_list)

    p = sub.add_parser('info', help='device info + serial number')
    dev_opts(p, channel=False)
    p.set_defaults(fn=cmd_info)

    p = sub.add_parser('status', help='heartbeat / per-channel bus state')
    dev_opts(p)
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser('monitor', help='receive frames')
    dev_opts(p)
    p.add_argument('--duration', type=float, default=None)
    p.add_argument('--count', type=int, default=None)
    p.set_defaults(fn=cmd_monitor)

    p = sub.add_parser('send', help='transmit one frame')
    dev_opts(p)
    p.add_argument('--id', required=True)
    p.add_argument('--data', default='')
    p.add_argument('--ext', action='store_true')
    p.add_argument('--brs', action='store_true')
    p.set_defaults(fn=cmd_send)

    p = sub.add_parser('raw', help='send arbitrary bytes to the device')
    p.add_argument('packet', nargs='*', help='hex bytes, e.g. 49 3B 40 52 ...')
    dev_opts(p, channel=False)
    p.set_defaults(fn=cmd_raw)

    p = sub.add_parser('selftest', help='offline checks')
    p.set_defaults(fn=lambda a: selftest())

    args = ap.parse_args()
    if args.cmd == 'raw':
        args.packet = ' '.join(args.packet)
    try:
        return args.fn(args)
    except (ControlCanError, ZqwlError) as e:
        print(f'ERROR: {e}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('\nstopped')
        return 0


if __name__ == '__main__':
    sys.exit(main())

