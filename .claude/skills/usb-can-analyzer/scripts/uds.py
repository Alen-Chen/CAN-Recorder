#!/usr/bin/env python3
"""ISO15765-2 (CAN transport protocol) + UDS / OBD-II diagnostics CLI.

Sources: doc/17 (ISO15765 for gasoline cars) and doc/15 workflow.
Framing: SF 0x0L | FF 0x1NNN | CF 0x2NN | FC 0x30 BS STmin (0x31 overflow,
0x32 abort). Functional broadcast request ids: 0x7DF standard / 0x18DB33F1
extended (doc/17). Typical point-to-point: request 0x7E0, response 0x7E8.

Subcommands:
  obd      OBD-II mode/pid quick queries (also --dtc / --clear shortcuts)
  service  send any UDS service, e.g. `service 0x01 0x00` (default session)
  raw      send a raw ISO15765 payload, e.g. raw "02 3E 00"
  selftest offline framing checks, no hardware needed

Examples (device options come after the subcommand):
  python uds.py obd --mode 0x01 --pid 0x0C --bitrate 500K
  python uds.py obd --dtc --bitrate 500K
  python uds.py --help
  python uds.py service 0x22 0xF1 0x90 --req-id 0x7E0 --resp-id 0x7E8
  python uds.py raw "02 3E 00" --ext --req-id 0x18DAF110 --resp-id 0x18DA10F1
  python uds.py obd --backend zqwl --port COM7 --bitrate 500K   # ZQWL adapter

The adapter is auto-detected (CANalyst-II via ControlCAN.dll, ZQWL or CANable
2.0 via their COM port); --backend / --port / --dev-index pin it down
explicitly.

"""
from __future__ import annotations

import argparse
import sys
import time
from collections import deque

import candev
from controlcan import CanFrame, ControlCanError, SEND_NORMAL
from canable_protocol import CanableError
from zqwl_protocol import ZqwlError


NRC = {
    0x10: 'generalReject', 0x11: 'serviceNotSupported',
    0x12: 'subFunctionNotSupported', 0x13: 'incorrectMessageLengthOrFormat',
    0x21: 'busy', 0x22: 'conditionsNotCorrect', 0x24: 'requestSequenceError',
    0x31: 'requestOutOfRange', 0x33: 'securityAccessDenied',
    0x35: 'invalidKey', 0x36: 'exceedNumberOfAttempts',
    0x70: 'uploadDownloadNotAccepted', 0x71: 'transferDataSuspended',
    0x72: 'generalProgrammingFailure', 0x78: 'responsePending',
    0x7E: 'subFunctionNotSupportedInActiveSession',
    0x7F: 'serviceNotSupportedInActiveSession',
}

OBD_MODES = {0x01: 'current_data', 0x02: 'freeze_frame', 0x03: 'stored_dtc',
             0x04: 'clear_dtc', 0x05: 'test_results_o2', 0x06: 'onboard_monitor',
             0x07: 'pending_dtc', 0x08: 'control', 0x09: 'vehicle_info',
             0x0A: 'evap_dtc', 0x0B: 'pending_o2', 0x0C: 'engine_misfire'}


def pint(s) -> int:
    return int(str(s), 0)


def parse_hex(s: str) -> bytes:
    return bytes(int(p, 16) for p in s.replace(',', ' ').split())


def decode_dtc(b: bytes) -> list[str]:
    out = []
    for i in range(0, len(b) - 1, 2):
        hi, lo = b[i], b[i + 1]
        if hi == 0 and lo == 0:
            continue
        prefix = {(0): 'P', (1): 'C', (2): 'B', (3): 'U'}[(hi >> 6) & 3]
        out.append(f'{prefix}{(hi >> 4) & 3}{hi & 0xF:X}{lo:02X}')
    return out


class Iso15765:
    """Minimal ISO15765-2 transport over one USBCAN channel."""

    def __init__(self, dev, can_index, req_id, resp_id, ext=False,
                 bs=0, stmin_ms=0, pad=0xCC):
        self.dev = dev
        self.ch = can_index
        self.req_id = req_id
        self.resp_id = resp_id
        self.ext = ext
        self.bs = bs
        self.stmin_ms = stmin_ms
        self.pad = pad
        self._pending = deque()

    def _pull(self):
        """Move matching response frames from the driver into a local queue.

        Frames that arrive while we are waiting for a flow-control (or a
        consecutive frame) must not be dropped: the driver drains its whole
        buffer on every VCI_Receive call.
        """
        for f in self.dev.receive(self.ch):
            if f.id == self.resp_id and not f.is_remote and f.data:
                self._pending.append(f)

    def _peek(self):
        self._pull()
        return self._pending[0] if self._pending else None

    @staticmethod
    def _stmin_ms(b):
        if b <= 0x7F:
            return b
        if 0xF1 <= b <= 0xF9:
            return 1
        return 1000 if b >= 0xFA else 0

    def _send_one(self, data, id=None):
        while len(data) < 8:
            data += bytes([self.pad])
        f = CanFrame(id=id if id is not None else self.req_id, data=data,
                     is_ext=self.ext)
        if self.dev.transmit(self.ch, [f], send_type=SEND_NORMAL) != 1:
            raise ControlCanError('transmit failed (no ACK? check bitrate, '
                                  'termination and wiring)')

    def _send_fc(self, status=0):
        self._send_one(bytes([0x30 | status, self.bs, self.stmin_ms]))

    def _tx(self, payload):
        n = len(payload)
        if n <= 7:
            self._send_one(bytes([n & 0x0F]) + payload)
            return
        self._send_one(bytes([0x10 | ((n >> 8) & 0x0F), n & 0xFF]) + payload[:6])
        self._wait_fc()
        i, seq, since_fc = 6, 0, 0
        while i < n:
            chunk = payload[i:i + 7]
            self._send_one(bytes([0x20 | (seq & 0x0F)]) + chunk)
            i += len(chunk)
            seq = (seq + 1) & 0x0F
            since_fc += 1
            if i < n:
                if self.bs and since_fc >= self.bs:
                    self._wait_fc()
                    since_fc = 0
                if self.stmin_ms:
                    time.sleep(self.stmin_ms / 1000.0)

    def _wait_fc(self, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            f = self._peek()
            if f is not None and (f.data[0] >> 4) == 3:
                self._pending.popleft()
                fs = f.data[0] & 0x0F
                if fs == 2:
                    raise ControlCanError('peer sent flow-control ABORT (0x32)')
                if fs == 1:
                    raise ControlCanError('peer sent flow-control OVERFLOW (0x31)')
                self.bs = f.data[1]
                self.stmin_ms = self._stmin_ms(f.data[2] if len(f.data) > 2 else 0)
                return
            time.sleep(0.001)
        raise ControlCanError('timeout waiting for flow control (FC) frame')

    def request(self, payload, timeout=3.0):
        """Send one request payload, return the complete response payload.

        Handles SF / FF+CF+FC both directions, and keeps waiting past
        0x7F <sid> 0x78 (responsePending) by extending the deadline.
        """
        self.dev.clear_buffer(self.ch)
        self._tx(payload)
        return self._recv(timeout)

    def _recv(self, timeout):
        deadline = time.monotonic() + timeout
        buf = bytearray()
        total = None
        since_fc = 0
        while time.monotonic() < deadline:
            f = self._peek()
            if f is not None:
                self._pending.popleft()
                pci = f.data[0]
                typ, ln = pci >> 4, pci & 0x0F
                if typ == 0 and 1 <= ln <= 7:  # single frame
                    msg = bytes(f.data[1:1 + ln])
                    if len(msg) >= 3 and msg[0] == 0x7F and msg[2] == 0x78:
                        deadline = time.monotonic() + timeout  # responsePending
                        continue
                    return msg
                elif typ == 1:  # first frame
                    total = ((pci & 0x0F) << 8) | f.data[1]
                    buf += f.data[2:8]
                    self._send_fc()
                    since_fc = 0
                elif typ == 2:  # consecutive frame
                    want = 7 if total is None else min(7, total - len(buf))
                    buf += f.data[1:1 + want]
                    since_fc += 1
                    if total is not None and len(buf) >= total:
                        return bytes(buf[:total])
                    if self.bs and since_fc >= self.bs:
                        self._send_fc()
                        since_fc = 0
                # stray frame type (e.g. unexpected FC): already discarded
            time.sleep(0.001)
        if buf:
            raise ControlCanError(f'incomplete response: {len(buf)} of {total} bytes')
        raise ControlCanError('no response before timeout. Are req/resp ids right '
                              '(OBD-II: 0x7E0/0x7E8), and is the ECU powered?')


def _open(args, mode='normal'):
    """Open + configure + start the channel on whichever adapter is attached."""
    return candev.open_channel(args, mode=mode)


def _run(args, payload):
    dev = _open(args)
    try:
        tp = Iso15765(dev, args.channel, args.req_id, args.resp_id, ext=args.ext)
        resp = tp.request(payload, timeout=args.timeout)
        pos = len(resp) >= 1 and resp[0] == (payload[0] + 0x40) & 0xFF
        sid = payload[0]
        print(f'RESP {resp.hex(" ")}')
        if len(resp) >= 3 and resp[0] == 0x7F:
            print(f'  NEGATIVE RESPONSE service=0x{resp[1]:02X} '
                  f'NRC=0x{resp[2]:02X} {NRC.get(resp[2], "unknown NRC")}')
            return 1
        if pos and sid in (0x03, 0x07) and len(resp) > 2:
            dtcs = decode_dtc(resp[2:])
            print(f'  {len(dtcs)} DTC(s): ' + (' '.join(dtcs) if dtcs else 'none'))
        return 0
    finally:
        dev.close()


def cmd_service(args):
    payload = bytes([args.service] + list(args.sub))
    return _run(args, payload)


def cmd_raw(args):
    return _run(args, parse_hex(args.payload))


def cmd_obd(args):
    if args.dtc:
        return _run(args, bytes([0x03]))
    if args.clear:
        return _run(args, bytes([0x04]))
    mode, pid = args.mode, args.pid
    if mode is None or pid is None:
        raise ControlCanError('obd needs --mode/--pid, or --dtc, or --clear')
    rc = _run(args, bytes([mode, pid]))
    return rc


class _FakeDev:
    """Stand-in USBCAN used to exercise ISO15765 framing without hardware."""

    def __init__(self, inbound):
        self.tx = []
        self.inbound = list(inbound)

    def clear_buffer(self, ch):
        pass

    def transmit(self, ch, frames, send_type=0):
        for f in frames:
            self.tx.append(f)
        return len(frames)

    def receive(self, ch, max_frames=2500, wait_ms=0):
        out, self.inbound = self.inbound, []
        return out

    @staticmethod
    def frame(_id, data):
        return CanFrame(id=_id, data=bytes(data))


def framing_selftest():
    # 1) single-frame request + single-frame response
    dev = _FakeDev([_FakeDev.frame(0x7E8,
                                   [0x06, 0x41, 0x0C, 0x1F, 0x00, 0x00, 0x00, 0x00])])
    tp = Iso15765(dev, 0, 0x7E0, 0x7E8)
    r = tp.request(bytes([0x01, 0x0C]))
    assert dev.tx[0].id == 0x7E0 and dev.tx[0].data[0] == 0x02
    assert dev.tx[0].data[1] == 0x01 and dev.tx[0].data[2] == 0x0C
    assert dev.tx[0].data[3] == 0xCC  # padding byte
    assert r == bytes([0x41, 0x0C, 0x1F, 0x00, 0x00, 0x00])

    # 2) multi-frame request (10 bytes): FF, then FC from peer, then CFs
    dev = _FakeDev([_FakeDev.frame(0x7E8, [0x30, 0x00, 0x00, 0xCC, 0xCC, 0xCC, 0xCC, 0xCC]),
                    _FakeDev.frame(0x7E8, [0x02, 0x6E, 0xB4, 0xCC, 0xCC, 0xCC, 0xCC, 0xCC])])
    tp = Iso15765(dev, 0, 0x7E0, 0x7E8)
    req = bytes([0x2E, 0xF4, 0x90]) + bytes(range(11))          # 14 bytes total
    r = tp.request(req)
    kinds = [f.data[0] >> 4 for f in dev.tx]
    assert kinds == [1, 2, 2], kinds          # FF, CF0, CF1
    assert dev.tx[0].data[0] == 0x10 and dev.tx[0].data[1] == 0x0E
    assert dev.tx[1].data[0] == 0x20 and dev.tx[1].data[1] == 0x03
    assert dev.tx[2].data[0] == 0x21 and dev.tx[2].data[1] == 0x0A
    assert r == bytes([0x6E, 0xB4])

    # 3) multi-frame response (FF + CF): we must answer with a flow-control frame
    dev = _FakeDev([_FakeDev.frame(0x7E8, [0x10, 0x0A, 0x62, 0xF1, 0x90, 0x56, 0x69, 0x6E]),
                    _FakeDev.frame(0x7E8, [0x21, 0x6E, 0x65, 0x72, 0x00, 0x00, 0x00, 0x00])])
    tp = Iso15765(dev, 0, 0x7E0, 0x7E8)
    r = tp.request(bytes([0x22, 0xF1, 0x90]))
    assert r == bytes.fromhex('62F19056696E6E657200'), r  # 62 F1 90 "Ver" + 00
    assert dev.tx[1].data[0] >> 4 == 3, 'expected a flow-control reply'

    # 4) responsePending (0x7F sid 0x78) extends the deadline instead of returning
    dev = _FakeDev([_FakeDev.frame(0x7E8, [0x03, 0x7F, 0x22, 0x78, 0xCC, 0xCC, 0xCC, 0xCC])])
    tp = Iso15765(dev, 0, 0x7E0, 0x7E8)
    try:
        tp.request(bytes([0x22, 0xF1, 0x90]), timeout=0.05)
        raise AssertionError('should have timed out after responsePending')
    except ControlCanError as e:
        assert 'no response' in str(e), e
    print('  ISO15765 framing: SF / FF-CF-FC both directions / responsePending OK')



def offline_selftest():
    from controlcan import selftest as core_selftest
    rc = core_selftest()
    # J2012: bits15-14 letter (00 P, 01 C, 10 B, 11 U), bits13-12 + bits11-8
    # + bits7-0 give the four digits.  P0301=03 01, C0100=41 00, B1234=92 34,
    # U0100=C1 00.  A 00 00 pair is padding and must be skipped.
    assert decode_dtc(bytes.fromhex('030141009234C100')) == \
        ['P0301', 'C0100', 'B1234', 'U0100']
    assert decode_dtc(bytes.fromhex('00000301')) == ['P0301']
    assert Iso15765._stmin_ms(0x0A) == 10
    assert Iso15765._stmin_ms(0xF5) == 1
    assert Iso15765._stmin_ms(0xFA) == 1000
    framing_selftest()
    print('uds selftest PASS (DTC decode, STmin mapping, ISO15765 framing)')
    return rc


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    # device options live on the subcommand so they can follow it
    dev = argparse.ArgumentParser(add_help=False)
    candev.add_device_args(dev, default_bitrate='500K')
    dev.add_argument('--req-id', type=pint, default=0x7E0,
                     help='request id (OBD-II 0x7E0; J1939/UDS 11-bit or 29-bit)')
    dev.add_argument('--resp-id', type=pint, default=0x7E8,
                     help='response id (OBD-II 0x7E8)')
    dev.add_argument('--ext', action='store_true', help='use 29-bit extended ids')
    dev.add_argument('--timeout', type=float, default=3.0)

    p = sub.add_parser('obd', help='OBD-II mode/pid', parents=[dev])
    p.add_argument('--mode', type=pint, default=0x01)
    p.add_argument('--pid', type=pint, default=None)
    p.add_argument('--dtc', action='store_true', help='shortcut for mode 0x03')
    p.add_argument('--clear', action='store_true', help='shortcut for mode 0x04')
    p.set_defaults(fn=cmd_obd)

    p = sub.add_parser('service', help='UDS service + subfunction/params',
                       parents=[dev])
    p.add_argument('service', type=pint)
    p.add_argument('sub', nargs='*', type=pint)
    p.set_defaults(fn=cmd_service)

    p = sub.add_parser('raw', help='raw ISO15765 payload', parents=[dev])
    p.add_argument('payload')
    p.set_defaults(fn=cmd_raw)

    p = sub.add_parser('selftest', help='offline checks')
    p.set_defaults(fn=lambda a: offline_selftest())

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
