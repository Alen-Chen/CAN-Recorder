#!/usr/bin/env python3
"""SAE J1939 decoding for 29-bit CAN ids (heavy-duty vehicle bus).

Frame layout (J1939-21), 29-bit identifier:
    bits 28-26 priority | bit 25 EDP | bit 24 DP | bits 23-16 PF
    bits 15-8  PS       | bits 7-0  SA
PDU1 (PF < 240): PS is the DESTINATION address and is NOT part of the PGN.
PDU2 (PF >= 240): PS is the group extension and IS part of the PGN.
Broadcast address = 0xFF (255).

Transport protocol (J1939-21): TP.CM PGN 60416 (0xEC00) and TP.DT PGN 60415
(0xEB00). BAM = total size in TP.CM CTO=32, sequence starts at 1 in TP.DT.

PGNs verified against the vendor's J1939-71 copy (doc/15 / doc/16) plus the
J1939-21 transport pair. Anything else decodes as "unknown".

Subcommands:
  decode    decode one 29-bit id + payload from the command line
  monitor   live capture on the adapter (forces 29-bit extended frames)
  file      decode a CSV/hex log produced by canbus.py monitor --csv
  selftest  offline checks, no hardware needed

Examples:
  python j1939.py decode 0x0CF0041A 00 00 00 80 0D 00 00 00
  python j1939.py monitor --bitrate 250K --pgn 61444
  python j1939.py monitor --backend zqwl --port COM7 --bitrate 250K
  python j1939.py file log.csv

The adapter is auto-detected (CANalyst-II via ControlCAN.dll, ZQWL or CANable
2.0 via their COM port); --backend / --port / --dev-index pin it down
explicitly.

"""
from __future__ import annotations

import argparse
import csv
import os
import sys
import time

import candev
from controlcan import CanFrame, ControlCanError, FILTER_EXT_ONLY
from canable_protocol import CanableError
from zqwl_protocol import ZqwlError


# PGN -> (short name, description)
PGNS = {
    0x0000: ('TSC1', 'tractor-to-trailer / vehicle system control #1'),
    0x0100: ('HEC1', 'hybrid/electric comm #1 (TSC1 family)'),
    0xEB00: ('TP.DT', 'transport protocol - data transfer'),
    0xEC00: ('TP.CM', 'transport protocol - connection manage'),
    0xF000: ('ERC1', 'electronic retarder controller #1'),
    0xF003: ('HEC1', 'hybrid/electric comm #1'),
    0xF004: ('EEC1', 'electronic engine controller #1 (engine speed, torque)'),
    0xF005: ('ETC2', 'electronic transmission controller #2'),
    0xF006: ('EAC1', 'electronic axle controller #1'),
    0xF007: ('ETC1', 'electronic transmission controller #1'),
    0xF200: ('EEC2', 'electronic engine controller #2 (idle, hours, fuel rate)'),
    0xFECA: ('FC1', 'fuel consumption / economy information'),
}

# J1939-21 connection-management control bytes (TP.CM data[0])
CTO = {0: 'RTS', 1: 'CTS', 2: 'EOM_ACK', 3: 'Abort', 32: 'BAM'}


def pint(s) -> int:
    return int(str(s), 0)


def split_id(i: int) -> dict:
    if not 0 <= i <= 0x1FFFFFFF:
        raise ControlCanError(f'{hex(i)} does not fit a 29-bit J1939 id')
    pf = (i >> 16) & 0xFF
    ps = (i >> 8) & 0xFF
    dp = (i >> 24) & 1
    pdu1 = pf < 240
    pgn = (dp << 8) | (pf << 8) if pdu1 else (dp << 8) | (pf << 8) | ps
    return {
        'priority': (i >> 26) & 0x07,
        'edp': (i >> 25) & 0x01,
        'dp': dp,
        'pf': pf,
        'ps': ps,
        'sa': i & 0xFF,
        'pdu1': pdu1,
        'dest': ps if pdu1 else 0xFF,   # PDU2 is broadcast/group addressed
        'pgn': pgn,
    }


def name_of(pgn: int) -> tuple[str, str]:
    return PGNS.get(pgn, ('unknown', f'PGN {pgn} not in the built-in table'))


def decode_eec1(data: bytes) -> dict:
    """EEC1 (PGN 61444) - J1939-71 5.3.7, 8 bytes.

    byte1 torque mode (SPN 2474), byte2 actual % torque (SPN 512),
    byte3 driver demand % torque (SPN 521), byte4-5 engine speed
    (SPN 190, 0.125 rpm per bit, little endian).
    """
    if len(data) < 5:
        return {'error': f'EEC1 needs 8 bytes, got {len(data)}'}
    mode = data[0] & 0x03
    modes = {0: 'disengaged', 1: 'actively limiting',
             2: 'driver demand / enabled', 3: 'not available'}
    out = {
        'torque_mode(SPN2474)': modes[mode],
        'actual_pct_torque(SPN512)': data[1] - 125 if data[1] != 0xFF else None,
        'driver_demand_pct_torque(SPN521)':
            data[2] - 125 if data[2] != 0xFF else None,
    }
    rpm_raw = data[3] | (data[4] << 8)
    out['engine_speed_rpm(SPN190)'] = (
        None if rpm_raw == 0xFFFF or data[3] == 0xFF else round(rpm_raw * 0.125, 1))
    if len(data) >= 6 and data[5] != 0xFF:
        out['actual_pct_torque_hi(SPN1706)'] = round((data[5] - 125) * 0.05, 2)
    return out


DECODERS = {0xF004: decode_eec1}


class TpReassembler:
    """J1939-21 broadcast (BAM) reassembly; RTS/CTS needs a reply, so it is
    only supported in the passive sense (we log it, we do not answer)."""

    def __init__(self):
        self._inprogress = {}   # (sa, pgn) -> {'size': int, 'data': bytearray, 'next': int}
        self._done = {}         # pgn -> (sa, payload)

    def feed(self, f: CanFrame):
        s = split_id(f.id)
        if s['pgn'] == 0xEC00 and len(f.data) >= 8:
            cto = f.data[0]
            size = f.data[1] | (f.data[2] << 8)
            msg_pgn = f.data[6] | (f.data[7] << 8)
            key = (s['sa'], (f.id >> 8) & 0xFF)   # PS byte pairs CM with DT frames
            if cto == 32:      # BAM
                self._inprogress[key] = {'size': size, 'data': bytearray(),
                                         'next': 1, 'bam': True, 'pgn': msg_pgn}
            elif cto == 0:     # RTS - noted, no CTS sent (passive tool)
                self._inprogress[key] = {'size': size, 'data': bytearray(),
                                         'next': 1, 'bam': False, 'pgn': msg_pgn}
            elif cto == 3:
                self._inprogress.pop(key, None)
            return None
        if s['pgn'] == 0xEB00 and len(f.data) >= 8:
            key = (s['sa'], (f.id >> 8) & 0xFF)   # PDU2 group ext = dest/PGN low
            job = self._inprogress.get(key)
            if job is None:
                return None
            seq = f.data[0]
            if seq != job['next']:
                self._inprogress.pop(key, None)
                return None
            job['data'] += f.data[1:8]
            job['next'] = (seq + 1) & 0xFF
            if len(job['data']) >= job['size']:
                payload = bytes(job['data'][:job['size']])
                self._inprogress.pop(key, None)
                self._done[job['pgn']] = (s['sa'], payload)
            return None
        return None

    def pop_completed(self):
        out, self._done = self._done, {}
        return out


def describe_lines(f: CanFrame, tp: TpReassembler) -> list[str]:
    """Return one or more printable lines for a frame."""
    s = split_id(f.id)
    tp.feed(f)
    lines = []
    for pgn, (sa, payload) in tp.pop_completed().items():
        nm, _ = name_of(pgn)
        lines.append(f'MULTIPACKET PGN {pgn} {nm} from SA 0x{sa:02X}: '
                     f'{payload.hex(" ")}')
    nm, _desc = name_of(s['pgn'])
    line = (f'prio={s["priority"]} PGN={s["pgn"]}(0x{s["pgn"]:04X}) {nm:6s} '
            f'SA=0x{s["sa"]:02X} ' +
            (f'DA=0x{s["dest"]:02X} ' if s['pdu1'] else 'group ') +
            f'dlc={len(f.data)} data={f.hex()}')
    dec = DECODERS.get(s['pgn'])
    if dec is not None and not f.is_remote:
        try:
            line += ' | ' + ', '.join(f'{k}={v}' for k, v in dec(f.data).items())
        except Exception as e:  # pragma: no cover - defensive
            line += f' | decode error: {e}'
    if s['pgn'] == 0xEC00 and len(f.data) >= 8:
        line += (f' | CTO={f.data[0]}({CTO.get(f.data[0], "?")}) '
                 f'size={f.data[1] | (f.data[2] << 8)} '
                 f'msg_pgn={f.data[6] | (f.data[7] << 8)}')
    lines.append(line)
    return lines
def cmd_decode(args) -> int:
    f = CanFrame(id=pint(args.id),
                 data=bytes(int(x, 16) for x in args.data) if args.data else b'',
                 is_ext=True)
    for line in describe_lines(f, TpReassembler()):
        print(line)
    return 0


def cmd_monitor(args) -> int:
    ranges = None
    if args.pgn is not None:
        s = split_id(args.pgn << 8)   # derive PF/PS window for the PGN
        lo = ((s['pf'] << 16) | (s['ps'] << 8)) & 0x03FFFFFF
        hi = lo | 0x1C00FFFF          # allow any priority + any source addr
        ranges = [(True, lo, hi)]
    args.ranges = ranges
    dev = candev.open_channel(args, mode=args.mode, filter=FILTER_EXT_ONLY)
    try:
        tp = TpReassembler()
        t_end = time.monotonic() + args.duration if args.duration else None
        got = 0
        print(f'J1939 monitor ch{args.channel} @ {args.bitrate} '
              f'(extended frames only, backend={dev.backend}, '
              'Ctrl+C to stop) ...')
        while True:
            for f in dev.receive(args.channel):
                if not f.is_ext:
                    continue
                for line in describe_lines(f, tp):
                    print(line)
                got += 1
            if args.count and got >= args.count:
                break
            if t_end and time.monotonic() >= t_end:
                break
            time.sleep(0.002)
        print(f'done, {got} extended frame(s)')
        return 0
    finally:
        dev.close()


def cmd_file(args) -> int:
    """Decode canbus.py --csv output (ts,adapter_ts,channel,dir,ext,remote,fd,brs,
    id,dlc,data); only id and data are required, so older captures still read."""
    tp = TpReassembler()
    n = 0
    with open(args.path, newline='', encoding='utf-8') as fh:
        reader = csv.DictReader(fh)
        cols = set(reader.fieldnames or [])
        if {'id', 'data'} <= cols:
            for row in reader:
                if row.get('ext') and row['ext'] == '0':
                    continue
                f = CanFrame(id=pint(row['id']),
                             data=bytes.fromhex(row['data'].replace(' ', '')),
                             is_ext=True)
                for line in describe_lines(f, tp):
                    print(line)
                n += 1
        else:
            raise ControlCanError('CSV must have at least id and data columns '
                                  '(canbus.py monitor --csv produces them)')
    print(f'{n} frame(s) decoded')
    return 0


def selftest() -> int:
    from controlcan import selftest as core_selftest
    rc = core_selftest()
    # The vendor J1939-71 copy uses 0x0CF0041A as the EEC1 example:
    # priority 3, PF 240, PS 4, SA 0x1A -> PGN 61444 EEC1.
    s = split_id(0x0CF0041A)
    assert s['priority'] == 3 and s['pf'] == 240 and s['ps'] == 4
    assert s['sa'] == 0x1A and s['pgn'] == 61444 and not s['pdu1']
    assert name_of(s['pgn'])[0] == 'EEC1'
    # PDU1 example: 0x1800FFF9 -> PF 0 (<240) => PS is the destination address
    s1 = split_id(0x1800FFF9)
    assert s1['pdu1'] and s1['pgn'] == 0 and s1['dest'] == 0xFF and s1['sa'] == 0xF9
    # EEC1 payload: torque mode 2, actual 50 % (0x7F-125=2 ...), 1000 rpm
    # (SPN 190 = 0.125 rpm/bit -> 1000 rpm = 8000 = 0x1F40, little endian)
    d = decode_eec1(bytes([0x02, 0x7F, 0x7F, 0x40, 0x1F, 0xFF, 0xFF, 0xFF]))
    assert d['engine_speed_rpm(SPN190)'] == 1000.0, d
    assert d['actual_pct_torque(SPN512)'] == 2, d
    assert d['torque_mode(SPN2474)'] == 'driver demand / enabled', d
    # BAM reassembly of a 16-byte PGN 61444 payload over TP.CM/TP.DT
    tp = TpReassembler()
    cm = CanFrame(id=0x18ECFF1A, data=bytes([32, 16, 0, 0xFF, 0xFF, 0xFF, 0x04, 0xF0]),
                  is_ext=True)
    dt1 = CanFrame(id=0x18EBFF1A, data=bytes([1]) + bytes(range(1, 8)), is_ext=True)
    dt2 = CanFrame(id=0x18EBFF1A, data=bytes([2]) + bytes(range(8, 15)), is_ext=True)
    dt3 = CanFrame(id=0x18EBFF1A, data=bytes([3]) + bytes(range(15, 22)), is_ext=True)
    for fr in (cm, dt1, dt2, dt3):
        tp.feed(fr)
    done = tp.pop_completed()
    assert 61444 in done, done
    assert done[61444][0] == 0x1A and len(done[61444][1]) == 16
    print('j1939 selftest PASS (id split PDU1/PDU2, EEC1 decode, BAM reassembly)')
    return rc


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    # device options live on the subcommand so they can follow it
    dev = argparse.ArgumentParser(add_help=False)
    dev.add_argument('--bitrate', default='250K',
                     help='J1939 buses are normally 250K (sometimes 500K/125K)')
    candev.add_device_args(dev, default_bitrate='250K', skip=('--bitrate',))

    p = sub.add_parser('decode', help='decode a single id + payload')
    p.add_argument('id')
    p.add_argument('data', nargs='*')
    p.set_defaults(fn=cmd_decode)

    p = sub.add_parser('monitor', help='live J1939 capture', parents=[dev])
    p.add_argument('--mode', default='listen_only',
                   choices=['normal', 'listen_only', 'selftest'])
    p.add_argument('--pgn', type=pint, default=None,
                   help='hardware ID-range filter narrowed to one PGN')
    p.add_argument('--duration', type=float, default=None)
    p.add_argument('--count', type=int, default=None)
    p.set_defaults(fn=cmd_monitor)

    p = sub.add_parser('file', help='decode a canbus.py CSV log')
    p.add_argument('path')
    p.set_defaults(fn=cmd_file)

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


