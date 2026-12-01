#!/usr/bin/env python3
"""Basic send/receive CLI for USB-CAN adapters (CANalyst-II, ZQWL, CANable).

The adapter is auto-detected (candev.py): a CANalyst-II / USBCAN-2A speaks
through ControlCAN.dll, a ZQWL-UCAN/UCANFD or a CANable 2.0 (slcan firmware)
through its virtual COM port.  Force one with --backend, name the COM port with
--port, and use --fd / --data-bitrate for CANFD (ZQWL and CANable only).

Subcommands:
  info      list attached adapters + board info (versions, serial, channels)
  monitor   receive frames continuously (optionally with ID range filtering)
  send      transmit frames (single shot or periodic)
  loopback  self-test using adapter self-transmit-self-receive mode (no bus needed)
  selftest  offline checks (no hardware)

Examples:
  python canbus.py info
  python canbus.py monitor --bitrate 500K --channel 0 --duration 10
  python canbus.py monitor --bitrate 250K --ranges 0x0CF00000-0x0CFFFFFF --csv log.csv
  python canbus.py monitor --backend zqwl --port COM7 --bitrate 500K --fd --data-bitrate 2M
  python canbus.py monitor --backend canable --port COM5 --bitrate 500K --duration 5
  python canbus.py send --bitrate 500K --id 0x123 --data 1122334455667788
  python canbus.py send --bitrate 500K --id 0x18DAF110 --ext --data "02 3E 00" --cycle 0.5
  python canbus.py send --backend zqwl --fd --data-bitrate 2M --id 0x123 --data 112233445566778899aabbcc
  python canbus.py send --backend canable --fd --data-bitrate 2M --id 0x123 --data 1122334455667788
  python canbus.py loopback --bitrate 125K
  python canbus.py selftest

`loopback` needs a self-transmit-self-receive mode; the CANable slcan firmware
has none, so that combination is refused rather than reported as a pass.
"""

from __future__ import annotations

import argparse
import csv
import datetime
import sys
import time

import candev
from controlcan import (CanFrame, ControlCanError, FILTER_ALL, FILTER_EXT_ONLY,
                        FILTER_STD_ONLY, SEND_NORMAL, SEND_SINGLE,
                        VCI_USBCAN2, selftest as core_selftest)


def pint(s: str) -> int:
    return int(str(s), 0)


def clock_text(epoch: float | None) -> str:
    """`14:23:07.482` - the host clock the driver stamped the frame with.

    `--:--:--.---` when no clock was stamped, so a missing time reads as missing
    rather than as a frame that arrived at midnight.
    """
    if epoch is None:
        return '--:--:--.---'
    return datetime.datetime.fromtimestamp(epoch).strftime('%H:%M:%S.%f')[:-3]


def parse_data(s: str, fd: bool = False) -> bytes:
    if s in ('', '-'):
        return b''
    parts = s.replace(',', ' ').split()
    data = bytes(int(p, 16) for p in parts) if len(parts) > 1 else \
        bytes.fromhex(s)
    limit = 64 if fd else 8
    if len(data) > limit:
        raise ControlCanError(
            f'data longer than {limit} bytes'
            + ('' if fd else ' (CANFD needs --fd, max 64 bytes)'))
    return data


def parse_ranges(spec) -> list:
    """'0x1-0x5,0x18DA00F1-0x18DA00F1' -> [(is_ext, start, end), ...]

    A record is treated as extended-frame when either bound exceeds 0x7FF.
    """
    out = []
    for chunk in str(spec).split(','):
        chunk = chunk.strip()
        if not chunk:
            continue
        if '-' in chunk:
            a, b = chunk.split('-', 1)
            start, end = pint(a), pint(b)
        else:
            start = end = pint(chunk)
        out.append((start > 0x7FF or end > 0x7FF, start, end))
    return out


def open_channel(args, mode='normal'):
    """Open + configure + start one channel on whichever adapter is attached."""
    flt = FILTER_ALL
    if getattr(args, 'std_only', False):
        flt = FILTER_STD_ONLY
    elif getattr(args, 'ext_only', False):
        flt = FILTER_EXT_ONLY
    return candev.open_channel(args, mode=mode, filter=flt)


def cmd_info(args) -> int:
    det = candev.detect(dev_type=getattr(args, 'dev_type', VCI_USBCAN2))
    print(f'adapters found: {len(det)}')
    for a in det.adapters:
        print(f'  {a}')
        if a.detail:
            print(f'      {a.detail}')
    for n in det.notes:
        print(f'  note: {n}')
    if not det.adapters:
        print('no adapter present (is it plugged in? driver installed? the '
              'vendor GUI closed?)')
        return 1
    dev = candev.open_device(backend=getattr(args, 'backend', candev.AUTO),
                             port=getattr(args, 'port', None),
                             dev_index=getattr(args, 'dev_index', 0),
                             dev_type=getattr(args, 'dev_type', VCI_USBCAN2),
                             serial_baud=getattr(args, 'serial_baud', None),
                             io=getattr(args, 'io', 'auto'))
    try:
        print('board info:', dev.read_board_info())
    finally:
        dev.close()
    return 0


def cmd_monitor(args) -> int:
    dev = open_channel(args, mode=args.mode)
    writer = None
    fh = None
    try:
        if args.csv:
            fh = open(args.csv, 'w', newline='', encoding='utf-8')
            writer = csv.writer(fh)
            # ts is the host wall clock at arrival, which is what a log is for; the
            # adapter's own counter is kept beside it, not in its place - it starts at
            # power-on and wraps at about five days, so on its own it dates nothing,
            # and the two serial families do not have one at all.
            writer.writerow(['ts', 'adapter_ts', 'channel', 'dir', 'ext', 'remote',
                             'fd', 'brs', 'id', 'dlc', 'data'])
        t_end = time.monotonic() + args.duration if args.duration else None
        got = 0
        extra = f', fd={args.fd}' + \
                (f'/{args.data_bitrate}' if args.data_bitrate else '') \
                if getattr(args, 'fd', False) else ''
        print(f'monitoring ch{args.channel} @ {args.bitrate} '
              f'(mode={args.mode}, backend={dev.backend}{extra}, '
              'Ctrl+C to stop) ...')
        while True:
            for f in dev.receive(args.channel, max_frames=2500):
                line = f'{clock_text(f.received_at)} ' + \
                    f'{"EXT" if f.is_ext else "STD "} ' \
                    f'{f.id:08X} [{len(f.data)}] {f.hex()}' \
                    + ('  RTR' if f.is_remote else '') \
                    + ('  FD' if getattr(f, 'is_fd', False) else '') \
                    + ('  BRS' if getattr(f, 'brs', False) else '') \
                    + (f'  ctr={f.timestamp:.4f}' if f.timestamp is not None else '')
                print(line)
                if writer:
                    writer.writerow([f.received_at, f.timestamp, args.channel, 'rx',
                                     int(f.is_ext), int(f.is_remote),
                                     int(getattr(f, 'is_fd', False)),
                                     int(getattr(f, 'brs', False)),
                                     f'{f.id:X}', len(f.data), f.hex()])
                got += 1
            if args.count and got >= args.count:
                break
            if t_end and time.monotonic() >= t_end:
                break
            time.sleep(0.002)  # >=0.15 ms; 2 ms is comfortable and keeps buffer drained
        print(f'done, {got} frame(s) received')
        return 0
    finally:
        if fh:
            fh.close()
        dev.close()


def cmd_send(args) -> int:
    dev = open_channel(args)
    try:
        fd = bool(getattr(args, 'fd', False))
        data = parse_data(args.data, fd=fd)
        stype = SEND_SINGLE if args.send_type == 'single' else SEND_NORMAL
        f = CanFrame(id=pint(args.id), data=data, is_ext=args.ext,
                     is_remote=args.remote, is_fd=fd,
                     brs=bool(getattr(args, 'brs', False)) and fd)
        n_total = 0
        for i in range(args.count):
            n = dev.transmit(args.channel, [f], send_type=stype)
            n_total += n
            ok = 'ok' if n == 1 else f'RET={n} (nack/bus-off? check wiring, termination, other nodes)'
            print(f'tx #{i}: id={f.id:08X} ext={int(f.is_ext)} '
                  f'{"FD" if fd else "CAN"}={int(fd)} brs={int(f.brs)} '
                  f'dlc={len(data)} data={f.hex() or "-"} -> {ok}')
            if n != 1 and stype == SEND_SINGLE:
                return 1
            if i + 1 < args.count:
                time.sleep(max(args.cycle, 0.0002))  # keep >=0.15 ms USB spacing
        return 0 if n_total == args.count else 1
    finally:
        dev.close()


NO_LOOPBACK_HELP = (
    'the CANable slcan firmware has no self-transmit-self-receive mode, so a '
    'wiring-free loopback is not possible on this adapter - reporting one '
    'would be a lie.  To prove this backend end to end, cross-connect it with '
    'a second node (e.g. a ZQWL stick: send with `canbus.py send --backend '
    'zqwl`, watch with `canbus.py monitor --backend canable`) and check both '
    'sides, or watch the bus with a scope/logic analyser.  `canable.py raw E` '
    'shows the error register if a transmit failed.')


def cmd_loopback(args) -> int:
    """Self-transmit-self-receive: the frame never leaves the adapter, so this
    validates device + driver + wiring-free path.

    ControlCAN.dll uses VCI_INIT_CONFIG Mode=2; the ZQWL backend uses send
    type 2 (自发自收), which the driver selects for mode='selftest'.  The
    CANable slcan firmware has no such mode, so that combination raises
    instead of printing a pass."""
    if getattr(args, 'backend', None) == candev.CANABLE:
        raise candev.CanDevError(NO_LOOPBACK_HELP)
    dev = open_channel(args, mode='selftest')
    try:
        if dev.backend == candev.CANABLE:
            raise candev.CanDevError(NO_LOOPBACK_HELP)
        tx = CanFrame(id=0x123, data=b'\xDE\xAD\xBE\xEF\x01\x02\x03\x04')

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            n = dev.transmit(args.channel, [tx])
            if n != 1:
                print(f'transmit returned {n}, retrying ...')
                time.sleep(0.02)
                continue
            time.sleep(0.01)
            rxs = dev.receive(args.channel)
            if rxs:
                rx = rxs[0]
                if rx.id == tx.id and rx.data == tx.data:
                    print(f'LOOPBACK PASS ch{args.channel}: '
                          f'tx {tx.hex()} -> rx id=0x{rx.id:X} data={rx.hex()}')
                    return 0
                print(f'LOOPBACK MISMATCH: got id=0x{rx.id:X} data={rx.hex()}')
                return 1
        print('LOOPBACK FAIL: nothing received (device or channel problem)')
        return 1
    finally:
        dev.close()


def offline_selftest() -> int:
    rc = core_selftest()
    assert pint('0x18DAF110') == 0x18DAF110
    assert parse_data('11 22 33') == b'\x11\x22\x33'
    assert parse_data('1122334455667788') == b'\x11\x22\x33\x44\x55\x66\x77\x88'
    assert parse_data('ABCD') == b'\xab\xcd'
    assert parse_data('AA' * 64, fd=True) == bytes([0xAA]) * 64
    try:
        parse_data('AA' * 9)                 # classic CAN ceiling
        raise AssertionError('9-byte classic payload accepted')
    except ControlCanError:
        pass
    rs = parse_ranges('0x001-0x005,0x18DA00F1')
    assert rs == [(False, 0x001, 0x005), (True, 0x18DA00F1, 0x18DA00F1)]
    # the adapter layer is wired in and offers one consistent option set
    assert candev.parse_ranges('0x1-0x5') == [(False, 1, 5)]
    import argparse as _ap
    p = _ap.ArgumentParser()
    candev.add_device_args(p)
    a = p.parse_args(['--backend', 'zqwl', '--port', 'COM3', '--fd',
                      '--data-bitrate', '1M'])
    assert (a.backend, a.port, a.fd, a.data_bitrate) == \
        ('zqwl', 'COM3', True, '1M')
    a2 = p.parse_args(['--backend', 'canable', '--port', 'COM5', '--fd',
                       '--data-bitrate', '2M'])
    assert (a2.backend, a2.port, a2.fd, a2.data_bitrate) == \
        ('canable', 'COM5', True, '2M')
    # A CANable has no self-receive mode: loopback must refuse, and refuse
    # without opening the device (an open here would disturb a live bus).
    lb = p.parse_args(['--backend', 'canable', '--bitrate', '500K'])
    try:
        cmd_loopback(lb)
        raise AssertionError('loopback accepted on the CANable backend')
    except candev.CanDevError as e:
        assert 'no self-transmit-self-receive mode' in str(e), e
    print('canbus selftest PASS (arg parsing, CANFD payload limit, adapter '
          'options, loopback refusal on canable)')
    return rc



def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--dev-type', type=pint, default=VCI_USBCAN2,
                    help='device type, 4 = USBCAN-2A/2C/CANalyst-II (default)')
    ap.add_argument('--dev-index', type=int, default=0,
                    help='adapter index when several are plugged in')
    sub = ap.add_subparsers(dest='cmd', required=True)

    p = sub.add_parser('info', help='list adapters and board info')
    candev.add_device_args(p, skip=('--channel', '--bitrate'))
    p.set_defaults(fn=cmd_info)

    def common(sp, bitrate=True):
        sp.add_argument('--channel', type=int, default=0, help='CAN1=0, CAN2=1')
        if bitrate:
            sp.add_argument('--bitrate', default='500K',
                            help='20K..1M, see references/baud_rates.md')
        sp.add_argument('--std-only', action='store_true',
                        help='Filter=2: drop extended frames')
        sp.add_argument('--ext-only', action='store_true',
                        help='Filter=3: drop standard frames')
        sp.add_argument('--ranges', default=None,
                        help='smart ID filter e.g. "0x1-0x5,0x18DA00F1-0x18DA00F1" '
                             '(applied before init)')
        candev.add_device_args(sp, skip=('--channel', '--bitrate'))

    p = sub.add_parser('monitor', help='receive frames')
    common(p)
    p.add_argument('--mode', default='listen_only',
                   choices=['normal', 'listen_only', 'selftest'],
                   help='listen_only (default) never disturbs the bus; on ZQWL '
                        'there is no silent mode, and on CANable it is the M1 '
                        'command (see references/)')

    p.add_argument('--duration', type=float, default=None,
                   help='stop after N seconds')
    p.add_argument('--count', type=int, default=None, help='stop after N frames')
    p.add_argument('--csv', default=None, help='also log to CSV file')
    p.set_defaults(fn=cmd_monitor)

    p = sub.add_parser('send', help='transmit frames')
    common(p)
    p.add_argument('--id', required=True, help='frame id, e.g. 0x123 or 0x18DAF110')
    p.add_argument('--data', default='', help='hex bytes "11 22 33" or "112233"')
    p.add_argument('--ext', action='store_true', help='29-bit extended frame')
    p.add_argument('--remote', action='store_true', help='remote frame (RTR)')
    p.add_argument('--brs', action='store_true',
                   help='bit-rate switch (CANFD only, needs --fd)')
    p.add_argument('--cycle', type=float, default=1.0,
                   help='seconds between sends (min 0.0002; keep bus load <60%%)')
    p.add_argument('--count', type=int, default=1, help='number of sends')
    p.add_argument('--send-type', default='normal', choices=['normal', 'single'],
                   help='normal=auto-retry (use on multi-node bus), single=single shot')
    p.set_defaults(fn=cmd_send)

    p = sub.add_parser('loopback', help='device self-test (no bus wiring required)')
    common(p)
    p.set_defaults(fn=cmd_loopback)

    p = sub.add_parser('selftest', help='offline checks, no hardware needed')
    p.set_defaults(fn=lambda a: offline_selftest())

    args = ap.parse_args()
    try:
        return args.fn(args)
    except ControlCanError as e:
        print(f'ERROR: {e}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('\nstopped')
        return 0


if __name__ == '__main__':
    sys.exit(main())

