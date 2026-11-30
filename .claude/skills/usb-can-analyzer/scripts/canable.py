#!/usr/bin/env python3
"""CANable 2.0 (slcan firmware) adapter CLI - COM port, USB VID 0x16D0.

Everything here also works through the generic CLIs (`canbus.py monitor
--backend canable --port COM5`).  This script adds the CANable-only views: the
COM port inventory for VID 0x16D0, the firmware's `V` and `E` answers (the only
two commands the firmware ever replies to), the exact slcan line a frame turns
into, and a raw command escape hatch.

Commands:
  list      COM ports carrying USB VID 0x16D0 and what firmware is on them
  info      firmware version string, channel count, CANFD capability
  status    version, error register, channel open/closed state
  monitor   receive frames (CAN and CANFD)
  send      transmit one frame (--fd for CANFD, prints the slcan line)
  raw       send an arbitrary slcan command and print what came back
  selftest  offline checks, no hardware needed

Examples:
  python canable.py list
  python canable.py info --port COM5
  python canable.py status --port COM5
  python canable.py monitor --port COM5 --bitrate 500K --duration 5
  python canable.py send --port COM5 --bitrate 500K --id 0x123 --data 11223344
  python canable.py send --port COM5 --bitrate 500K --fd --data-bitrate 2M \\
      --id 0x18DAF110 --ext --brs --data 0102030405060708090a0b0c
  python canable.py raw --port COM5 E

Read references/slcan_protocol.md before debugging: this firmware answers only
`V` and `E`, ignores every configuration command while the channel is open, and
gives **no** transmit acknowledgement - a frame sent to a bus with no other
node simply disappears without an error here.  (`E` is the firmware's sticky
internal error bitmask, not the CAN error counters.)
"""

from __future__ import annotations

import argparse
import sys
import time

import candev
from canable_device import DEFAULT_SERIAL_BAUD, CanableDevice, \
    list_canable_ports
from canable_protocol import (CanableError, build_frame, describe_line,
                              parse_bitrate)
from controlcan import CanFrame, ControlCanError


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
        raise CanableError(f'cannot parse hex data {s!r}: {e} '
                           '(use "11 22 33" or "112233")') from e


def _device(args) -> CanableDevice:
    """Open the CANable device.

    ``CANDEV_FAKE_CANABLE=1`` substitutes the slcan fake port from
    ``canable_device`` - handy for demos and tests on a machine with no
    adapter plugged in (the same fake the selftest uses).
    """
    import os
    kwargs = {}
    if os.environ.get('CANDEV_FAKE_CANABLE'):
        from canable_device import _FakePort
        kwargs['port_obj'] = _FakePort()
    dev = CanableDevice(port=getattr(args, 'port', None),
                        dev_index=getattr(args, 'dev_index', 0),
                        serial_baud=getattr(args, 'serial_baud', None)
                        or DEFAULT_SERIAL_BAUD,
                        io=getattr(args, 'io', 'auto'), **kwargs)
    dev.open()
    return dev


def _channel(args, mode='normal'):
    args.backend = 'canable'
    return candev.open_channel(args, mode=mode)


def cmd_list(args) -> int:
    found = list_canable_ports()
    if not found:
        print('no COM port with USB VID 0x16D0 (CANable) found')
        print('  Plugged in?  A CANable 2.0 with the slcan firmware shows up '
              'as "CANable2 <git-sha> github.com/normaldotcom/canable2.git" '
              'under Ports (COM & LPT) in Device Manager.  No COM port at all '
              'means it is running candleLight or cantact firmware, which '
              'speaks a different protocol and needs a different driver.')
        return 1
    for d in found:
        print(f'{d["port"]:8} {d["model"]:38} {d["channels"]} channel(s) '
              f'{"CAN+CANFD" if d["canfd"] else "CAN only"}'
              + (f'  S/N {d["serial"]}' if d.get('serial') else ''))
    return 0


def cmd_info(args) -> int:
    dev = _device(args)
    try:
        for k, v in dev.read_board_info().items():
            if v not in ('', None):
                print(f'  {k:14} {v}')
        if not dev.version():
            print('  note: the firmware did not answer "V". Check the port '
                  'name and that no serial monitor is holding it.')
        return 0
    finally:
        dev.close()


def cmd_status(args) -> int:
    dev = _device(args)
    try:
        print(f'  port           {dev.port}')
        print(f'  firmware       {dev.version() or "(no reply to V)"}')
        dev.init_channel(args.channel, bitrate=args.bitrate,
                         data_bitrate=args.data_bitrate, fd=args.fd,
                         mode=args.mode)
        print(f'  channel        CAN{args.channel} {dev.bus_state(args.channel)}'
              f' @ {args.bitrate}'
              + (f' fd/{args.data_bitrate or "2M"}' if args.fd else ''))
        print(f'  mode           {args.mode}'
              + ('  (silent: the adapter does not ACK frames it receives)'
                 if args.mode == 'listen_only' else ''))
        err = dev.error_register()
        print(f'  error register {err or "(no reply to E)"}')
        print('  (slcan has no bus-state command; the error register is the '
              'only bus health the firmware reports)')
        return 0
    finally:
        dev.close()


def cmd_monitor(args) -> int:
    dev = _channel(args, mode='listen_only')
    try:
        print(f'CANable monitor {dev.port} ch{args.channel} @ {args.bitrate}'
              + (f' fd/{args.data_bitrate or "2M"}' if args.fd else '')
              + ' (silent mode: the adapter will not ACK what it hears; '
                'Ctrl+C to stop) ...')
        t_end = time.monotonic() + args.duration if args.duration else None
        got = 0
        while True:
            for f in dev.receive(args.channel):
                print(describe_line(build_frame(f)))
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
                     is_remote=bool(args.rtr),
                     is_fd=bool(args.fd),
                     brs=bool(args.brs) and bool(args.fd))
        line = build_frame(f).decode('ascii').strip()
        n = dev.transmit(args.channel, [f],
                         send_type='single' if args.single else None)
        print(f'tx {n} frame: {line}')
        if not args.no_verify:
            err = dev.error_register()
            print(f'  firmware error register: {err or "(no reply to E)"}')
            digits = ''.join(c for c in err.split(':')[-1] if c.isdigit())
            if digits and int(digits):
                print('  non-zero: the firmware has asserted an internal '
                      'error bit since boot (ERR_CAN_TXFAIL, '
                      'ERR_FULLBUF_CANTX, ...). Replug the board to clear it.')
            print('  (that register is the firmware\'s sticky internal error '
                  'bits, not the CAN TEC/REC counters - 0 does not mean the '
                  'frame was ACKed. Only a second node on the bus proves '
                  'that.)')
        return 0 if n else 1

    finally:
        dev.close()


def cmd_raw(args) -> int:
    dev = _device(args)
    try:
        for line in args.command:
            replies = dev.raw(line, wait=args.wait)
            print(f'  >> {line}')
            if not replies:
                print('     (no answer - this firmware replies to V and E '
                      'only; everything else is accepted silently or '
                      'ignored, e.g. while the channel is open)')
            for r in replies:
                print(f'     << {r}')
        return 0
    finally:
        dev.close()


def selftest() -> int:
    rc = candev.selftest()
    assert parse_hex('11 22 33') == b'\x11\x22\x33'
    assert parse_hex('11,22') == b'\x11\x22'
    assert parse_hex('DEADBEEF') == b'\xde\xad\xbe\xef'
    assert parse_hex('') == b''
    assert pint('0x7E0') == 0x7E0 and pint('500') == 500
    assert parse_bitrate('500K') == 500_000
    # the exact bytes `send` puts on the wire, for the two documented cases
    assert build_frame(CanFrame(id=0x123, data=b'\x11\x22\x33\x44')) == \
        b't123411223344\r'
    assert build_frame(CanFrame(id=0x18DAF110, data=bytes(64), is_ext=True,
                               is_fd=True, brs=True)) == \
        b'B18DAF110F' + b'00' * 64 + b'\r'
    for bad in (dict(id=0x123, data=bytes(65), is_fd=True),
                dict(id=0x123, data=bytes(9))):
        try:
            build_frame(CanFrame(**bad))
            raise AssertionError(f'accepted {bad}')
        except (CanableError, ControlCanError, ValueError):
            pass
    print('canable selftest PASS (hex/id parsing, wire format of send, '
          'payload guards + every layer below)')
    return rc


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest='cmd', required=True)

    def dev_opts(sp, channel=True):
        sp.add_argument('--port', default=None,
                        help='CANable COM port (default: first VID 0x16D0 '
                             'port)')
        sp.add_argument('--dev-index', type=int, default=0,
                        help='which adapter when several are plugged in')
        sp.add_argument('--serial-baud', type=int, default=None,
                        help='CDC baud; the CANable ignores it (USB CDC)')
        sp.add_argument('--io', default='auto',
                        choices=['auto', 'pyserial', 'win32'])
        if channel:
            sp.add_argument('--channel', type=int, default=0,
                            help='this firmware has channel 0 only')
            sp.add_argument('--bitrate', default='500K')
            sp.add_argument('--data-bitrate', default=None,
                            help='CANFD data phase: 2M or 5M')
            sp.add_argument('--fd', action='store_true')
        return sp

    p = sub.add_parser('list', help='CANable COM ports and firmware')
    p.set_defaults(fn=cmd_list)

    p = sub.add_parser('info', help='firmware version and capabilities')
    dev_opts(p, channel=False)
    p.set_defaults(fn=cmd_info)

    p = sub.add_parser('status', help='version, error register, channel state')
    dev_opts(p)
    p.add_argument('--mode', default='normal',
                   choices=['normal', 'listen_only'],
                   help='listen_only sends M1 (silent, never ACKs)')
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
    p.add_argument('--rtr', action='store_true', help='remote frame')
    p.add_argument('--brs', action='store_true', help='CANFD bit-rate switch')
    p.add_argument('--single', action='store_true',
                   help='single shot: no auto-retransmission (A0)')
    p.add_argument('--no-verify', action='store_true',
                   help='skip the error-register read after sending')
    p.set_defaults(fn=cmd_send)

    p = sub.add_parser('raw', help='send arbitrary slcan commands')
    p.add_argument('command', nargs='+', help='e.g. V E O C S6 Y2 M1 A0')
    p.add_argument('--wait', type=float, default=0.5,
                   help='seconds to wait for an answer (only V and E answer)')
    dev_opts(p, channel=False)
    p.set_defaults(fn=cmd_raw)

    p = sub.add_parser('selftest', help='offline checks')
    p.set_defaults(fn=lambda a: selftest())

    args = ap.parse_args()
    try:
        return args.fn(args)
    except (ControlCanError, CanableError, candev.CanDevError) as e:
        print(f'ERROR: {e}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('\nstopped')
        return 0


if __name__ == '__main__':
    sys.exit(main())


