#!/usr/bin/env python3
"""Live CAN monitoring with DBC signal decoding (uses cantools).

Mirrors the vendor workflow from the DBC application note (doc/11 / attachment 8):
load a .dbc, then display decoded physical signal values per received frame.
cantools is used ONLY for DBC parsing/encode/decode; the bus itself always goes
through the adapter layer (scripts/candev.py), which drives either a
CANalyst-II/USBCAN-2A via ControlCAN.dll or a ZQWL / CANable adapter via its
COM port.


Subcommands:
  monitor  receive + decode frames against a DBC
  encode   build a frame payload from signal values (optionally transmit it)
  list     list messages/signals defined in a DBC
  selftest offline round-trip on a generated DBC (no hardware)

Examples:
  python dbc_monitor.py list  demo.dbc
  python dbc_monitor.py monitor demo.dbc --bitrate 500K --duration 10
  python dbc_monitor.py monitor demo.dbc --bitrate 500K --only-known --csv sig.csv
  python dbc_monitor.py monitor demo.dbc --backend zqwl --port COM7 --bitrate 500K
  python dbc_monitor.py encode demo.dbc EngineData --set EngineSpeed=1500 --set CoolantTemp=90 --send
  python dbc_monitor.py selftest
"""
from __future__ import annotations

import argparse
import csv
import os
import sys
import tempfile
import time

import candev
from controlcan import CanFrame, ControlCanError
from canable_protocol import CanableError
from zqwl_protocol import ZqwlError



def load_db(path: str, encoding: str | None = None):
    """Load a DBC/ARXML/KCD file. Vendor files are often GBK/GB2312 encoded."""
    try:
        import cantools.database as cdb
    except ImportError:
        raise ControlCanError('cantools is not installed. Run: '
                              'pip install -r requirements.txt')
    errors = []
    ext = os.path.splitext(path)[1].lstrip('.').lower()
    fmt = ext if ext in ('dbc', 'arxml', 'kcd', 'sym', 'cdd') else 'dbc'
    for enc in ([encoding] if encoding else ['utf-8', 'gbk', 'latin-1']):
        try:
            return cdb.load_file(path, fmt, enc, strict=False)
        except Exception as e:  # noqa: BLE001 - report and try the next codec
            errors.append(f'{enc}: {e}')
    raise ControlCanError('could not load DBC ' + path + ':\n  ' + '\n  '.join(errors))


def _decode(msg, data, scaling: bool = True):
    """Message.decode across cantools versions.

    cantools >= 39 dropped the old ``strict`` keyword in favour of
    ``allow_truncated`` / ``allow_excess``; older releases only know ``strict``.
    """
    try:
        return msg.decode(data, allow_truncated=True, allow_excess=True,
                          scaling=scaling)
    except TypeError as e:
        if 'keyword argument' not in str(e):
            raise
        return msg.decode(data, strict=False, scaling=scaling)


def decode_frame(db, f: CanFrame, only_known: bool = False, raw_values: bool = False):
    """Return (message, decoded_dict) or (None, None) for ids absent from the DBC."""
    try:
        msg = db.get_message_by_frame_id(f.id)
    except KeyError:
        msg = None
    if msg is None:
        return None, None
    data = f.data
    if len(data) < msg.length:
        data = data + bytes(msg.length - len(data))
    elif len(data) > msg.length:
        data = data[:msg.length]
    try:
        return msg, _decode(msg, data, scaling=not raw_values)
    except Exception as e:  # noqa: BLE001
        if only_known:
            raise ControlCanError(f'decode of {msg.name} (id 0x{f.id:X}) failed: {e}')
        return msg, None


def print_decoded(msg, signals) -> None:
    parts = ', '.join(f'{k}={v}' for k, v in signals.items())
    print(f'  {msg.name} (0x{msg.frame_id:03X}) {parts}')


def _open(args, mode='normal'):
    """Open + configure + start the channel on whichever adapter is attached."""
    return candev.open_channel(args, mode=mode)


def cmd_list(args) -> int:
    db = load_db(args.dbc, args.encoding)
    print(f'{args.dbc}: {len(db.messages)} message(s)')
    for m in db.messages:
        print(f'  0x{m.frame_id:03X} {m.name} dlc={m.length} '
              f'{"ext" if m.is_extended_frame else "std"} '
              f'node={m.senders and ",".join(m.senders) or "-"}')
        for s in m.signals[:40]:
            start = getattr(s, 'start', getattr(s, 'start_bit', '?'))
            order = getattr(s, 'byte_order', '?')
            order = order[0] if isinstance(order, str) else order
            print(f'      {s.name}: {start}|{s.length}@{order}'
                  f'{"-" if s.is_signed else "+"} '
                  f'factor={s.scale} offset={s.offset} '
                  f'[{s.minimum},{s.maximum}] {s.unit or "-"}'
                  + (f' choices={len(s.choices)}' if getattr(s, 'choices', None) else ''))
    return 0


def cmd_monitor(args) -> int:
    db = load_db(args.dbc, args.encoding)
    dev = _open(args, mode=args.mode)
    fh = writer = None
    try:
        if args.csv:
            fh = open(args.csv, 'w', newline='', encoding='utf-8')
            writer = csv.writer(fh)
            writer.writerow(['ts', 'adapter_ts', 'id', 'name', 'signal', 'value',
                             'unit'])
        t_end = time.monotonic() + args.duration if args.duration else None
        n = known = 0
        print(f'monitoring ch{args.channel} @ {args.bitrate} with {args.dbc} '
              f'({len(db.messages)} msgs) ...')
        while True:
            for f in dev.receive(args.channel):
                n += 1
                msg, sigs = decode_frame(db, f, only_known=False)
                if msg is None:
                    if not args.only_known:
                        print(f'0x{f.id:03X} [{len(f.data)}] {f.hex()} '
                              f'(not in DBC)')
                    continue
                known += 1
                print(f'{"EXT " if f.is_ext else ""}0x{f.id:03X} {msg.name}', end='')
                if sigs is None:
                    print(f' (raw {f.hex()})')
                    continue
                print()
                print_decoded(msg, sigs)
                if writer:
                    for k, v in sigs.items():
                        try:
                            unit = msg.get_signal_by_name(k).unit or ''
                        except KeyError:
                            unit = ''
                        # ts is the host clock the driver stamped on arrival; the
                        # adapter counter is kept beside it and never in its place.
                        writer.writerow([f.received_at, f.timestamp, f'{f.id:X}',
                                         msg.name, k, v, unit])
            if args.count and n >= args.count:
                break
            if t_end and time.monotonic() >= t_end:
                break
            time.sleep(0.002)
        print(f'done: {n} frame(s), {known} matched by DBC')
        return 0
    finally:
        if fh:
            fh.close()
        dev.close()
def cmd_encode(args) -> int:
    db = load_db(args.dbc, args.encoding)
    msg = db.get_message_by_name(args.message)
    if msg is None:
        raise ControlCanError(f'no message {args.message!r} in {args.dbc}. '
                              'Run: dbc_monitor.py list <dbc>')
    values = {}
    for kv in args.set or []:
        if '=' not in kv:
            raise ControlCanError(f'--set expects NAME=VALUE, got {kv!r}')
        k, v = kv.split('=', 1)
        raw = v.strip()
        try:
            values[k] = int(raw, 0)          # 1500, 0x1F4
        except ValueError:
            try:
                values[k] = float(raw)       # 1500.0, -40.5
            except ValueError:
                raise ControlCanError(f'value for {k} must be numeric, got {v!r}')
    known_names = [s.name for s in msg.signals]
    for k in values:
        if k not in known_names:
            raise ControlCanError(f'unknown signal {k!r} for {msg.name}. '
                                  f'Signals: {", ".join(known_names)}')
    try:
        data = msg.encode(values, scaling=not args.raw)
    except Exception as e:  # noqa: BLE001
        raise ControlCanError(f'encode failed: {e}. Values must fit each '
                              'signal range; check `list` output.')
    print(f'{msg.name} id=0x{msg.frame_id:X} dlc={len(data)} data={data.hex(" ")}')
    if not args.send:
        print('(add --send to transmit it)')
        return 0
    dev = _open(args)
    try:
        f = CanFrame(id=msg.frame_id, data=data, is_ext=msg.is_extended_frame)
        n = dev.transmit(args.channel, [f])
        print('transmit ' + ('ok' if n == 1 else f'returned {n} (nack?)'))
        return 0 if n == 1 else 1
    finally:
        dev.close()


SAMPLE_DBC = '''VERSION ""

BU_: EngineECU TransECU

BO_ 2015 EngineData: 4 EngineECU
 SG_ EngineSpeed : 0|16@1+ (0.125,0) [0|8031.875] "rpm" TransECU
 SG_ CoolantTemp : 16|8@1+ (1,-40) [-40|215] "degC" TransECU
 SG_ OilPressure : 24|8@1+ (3,0) [0|765] "kPa" TransECU

BO_ 1879 TransData: 2 TransECU
 SG_ Gear : 0|4@1+ (1,0) [0|15] "-" EngineECU
 SG_ TurbineRpm : 4|12@1+ (1,0) [0|4095] "rpm" EngineECU

CM_ SG_ 2015 EngineSpeed "发动机转速（ECU 原始值乘 0.125）";
'''


def selftest() -> int:
    from controlcan import selftest as core_selftest
    rc = core_selftest()
    try:
        import cantools.database as cdb
    except ImportError:
        print('dbc_monitor selftest SKIP: cantools not installed '
              '(pip install -r requirements.txt)')
        return rc
    fd, path = tempfile.mkstemp(suffix='.dbc')
    os.close(fd)
    try:
        with open(path, 'w', encoding='utf-8') as fh:
            fh.write(SAMPLE_DBC)
        db = load_db(path)
        assert len(db.messages) == 2, len(db.messages)
        m = db.get_message_by_name('EngineData')
        assert m.frame_id == 2015 and m.length == 4
        # 1500 rpm -> 1500/0.125 = 12000 = 0x2EE0 (little endian), 90 degC -> 130
        data = m.encode({'EngineSpeed': 1500, 'CoolantTemp': 90, 'OilPressure': 300})
        assert data == bytes([0xE0, 0x2E, 130, 100]), data.hex()
        sigs = m.decode(data)
        assert abs(sigs['EngineSpeed'] - 1500.0) < 1e-6, sigs
        assert sigs['CoolantTemp'] == 90, sigs
        assert sigs['OilPressure'] == 300, sigs
        f = CanFrame(id=2015, data=data)
        msg, sigs2 = decode_frame(db, f)
        assert msg is m and abs(sigs2['EngineSpeed'] - 1500.0) < 1e-6
        # unknown id must not raise
        assert decode_frame(db, CanFrame(id=0x321, data=b'\x00'))[0] is None
        # GBK-encoded vendor DBC (Chinese comments) still loads
        gbk = path + '.gbk'
        with open(gbk, 'wb') as fh:
            fh.write(SAMPLE_DBC.encode('gbk'))
        assert len(load_db(gbk).messages) == 2
    finally:
        for p in (path, path + '.gbk'):
            if os.path.exists(p):
                os.remove(p)
    print('dbc_monitor selftest PASS (DBC load incl. GBK, encode/decode round-trip)')
    return rc


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest='cmd', required=True)

    def common(sp):
        sp.add_argument('--encoding', default=None,
                        help='DBC text codec (e.g. gbk, gb18030, utf-8)')
        candev.add_device_args(sp)

    p = sub.add_parser('list', help='list DBC messages and signals')
    p.add_argument('dbc')
    p.add_argument('--encoding', default=None)
    p.set_defaults(fn=cmd_list)

    p = sub.add_parser('monitor', help='receive and decode')
    p.add_argument('dbc')
    common(p)
    p.add_argument('--mode', default='listen_only',
                   choices=['normal', 'listen_only', 'selftest'])
    p.add_argument('--only-known', action='store_true',
                   help='hide frames whose id is not in the DBC')
    p.add_argument('--duration', type=float, default=None)
    p.add_argument('--count', type=int, default=None)
    p.add_argument('--csv', default=None)
    p.set_defaults(fn=cmd_monitor)

    p = sub.add_parser('encode', help='build a payload from signal values')
    p.add_argument('dbc')
    p.add_argument('message')
    p.add_argument('--set', action='append', metavar='NAME=VALUE')
    p.add_argument('--raw', action='store_true',
                   help='treat values as raw bus units (no factor/offset)')
    p.add_argument('--send', action='store_true', help='transmit the result')
    common(p)
    p.set_defaults(fn=cmd_encode)

    p = sub.add_parser('selftest', help='offline checks')
    p.set_defaults(fn=lambda a: selftest())

    args = ap.parse_args()
    try:
        return args.fn(args)
    except (ControlCanError, ZqwlError, CanableError) as e:

        print(f'ERROR: {e}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('\nstopped')
        return 0


if __name__ == '__main__':
    sys.exit(main())

