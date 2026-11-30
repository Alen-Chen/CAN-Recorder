#!/usr/bin/env python3
"""slcan (Lawicel-style) wire codec for the CANable 2.0 firmware.

Pure codec - bytes in, bytes out, no ports and no threads, so every rule here
is unit-tested offline (`python canable_protocol.py selftest`).  The port and
the receive thread live in `canable_device.py`; application code should use
`candev.py`.

The board is flashed with normaldotcom/canable2-fw, which speaks a LAWICEL
slcan dialect over the USB CDC port plus non-standard extensions for CANFD.
One command or one frame per line, terminated by CR:

    O / C            open (join the bus, ACKs what it hears) / close
    S0..S9           arbitration bitrate 10k,20k,50k,100k,125k,250k,500k,
                     750k,1M,83.3k
    Y2 / Y5          CANFD data-phase bitrate 2M (default) / 5M
    M0 / M1          normal / silent (bus monitoring) - IGNORED while open
    A0 / A1          auto-retransmission off / on      - IGNORED while open
    tIIILDD..        transmit classic, standard id   (L = 1 decimal digit)
    TIIIIIIIILDD..   transmit classic, extended id
    rIIIL / RIIIIIIIIL   transmit remote (no data field)
    d/D/b/B...       transmit CANFD (no BRS / with BRS), L is a HEX digit
    V                firmware version string, E error register

The device answers received frames with the same t/T/r/R/d/D/b/B lines.  CANFD
lengths are the raw codes 0-F: 0-8 as usual, then 9=12, A=16, B=20, C=24,
D=32, E=48, F=64 bytes.

Two firmware facts shape this module (both measured, see references/
slcan_protocol.md): configuration commands are dropped while the channel is
open, so `build_config_commands()` must be sent before `O`; and the firmware
never ACKs a command - only `V` and `E` answer, and `E`'s answer has no
trailing CR, which is why `LineReader` has to cope with unterminated text.
"""
from __future__ import annotations

from controlcan import CanFrame

CANABLE_VID = 0x16D0
CANABLE_PID = 0x117E                      # canable2-fw; 0x117A would be cantact
VENDOR = 'CANable 2.0 (slcan firmware)'
# pid -> (model, channels, canfd).  Only the slcan firmware is supported:
# the same board with candleLight or cantact firmware speaks a different
# protocol and must not be mistaken for this one.
CANABLE_PIDS = {0x117E: (VENDOR, 1, True)}

ARBITRATION_CODES = {10_000: 'S0', 20_000: 'S1', 50_000: 'S2', 100_000: 'S3',
                     125_000: 'S4', 250_000: 'S5', 500_000: 'S6',
                     750_000: 'S7', 1_000_000: 'S8', 83_300: 'S9'}
DATA_BITRATE_CODES = {2_000_000: 'Y2', 5_000_000: 'Y5'}
MODE_COMMANDS = {'normal': 'M0', 'silent': 'M1', 'listen_only': 'M1',
                 'listen-only': 'M1', 'monitor': 'M1', 'selftest': 'M0'}
RETRANS_COMMANDS = {'normal': 'A1', 'auto': 'A1', 'retry': 'A1',
                    'single': 'A0', 'single_shot': 'A0'}
LINE_TERMINATOR = b'\r'
FRAME_STARTERS = frozenset(b'tTrRdDbB')
FD_LEN_TO_DLC = {**{n: n for n in range(9)}, 12: 9, 16: 0xA, 20: 0xB,
                 24: 0xC, 32: 0xD, 48: 0xE, 64: 0xF}
FD_DLC_TO_LEN = {v: k for k, v in FD_LEN_TO_DLC.items()}


class CanableError(RuntimeError):
    """Protocol or device error; the message carries the suggested fix."""


# ---------------------------------------------------------------------------
# bitrates
# ---------------------------------------------------------------------------
def parse_bitrate(value) -> int:
    """'500K', '500k', '0.5M', '1M', 500000 or '500000' -> bits per second."""
    if value is None:
        raise CanableError('no bitrate given (e.g. --bitrate 500K)')
    if isinstance(value, (int, float)):
        bps = int(value)
    else:
        s = str(value).strip().upper().replace('BPS', '').replace(' ', '')
        try:
            if s.endswith('M'):
                bps = int(float(s[:-1]) * 1_000_000)
            elif s.endswith('K'):
                bps = int(float(s[:-1]) * 1000)
            else:
                bps = int(s)
        except ValueError:
            raise CanableError(f'cannot parse bitrate {value!r} '
                               '(use 500K, 1M or 500000)')
    if abs(bps - 83_300) <= 40:            # 83333 / 83.33K spellings
        bps = 83_300
    return bps


def arb_code(bitrate) -> str:
    """Arbitration-phase bitrate -> the `S<n>` command."""
    bps = parse_bitrate(bitrate)
    if bps not in ARBITRATION_CODES:
        want = ', '.join(str(b) for b in sorted(ARBITRATION_CODES))
        raise CanableError(
            f'unsupported bitrate {bps} bit/s. The slcan firmware has presets '
            f'for: {want}. 750 k is listed but the firmware marks its '
            'prescaler inaccurate - prefer 500 k or 1 M on a real bus.')
    return ARBITRATION_CODES[bps]


def data_code(data_bitrate) -> str:
    """CANFD data-phase bitrate -> the `Y<n>` command."""
    bps = parse_bitrate(data_bitrate)
    if bps not in DATA_BITRATE_CODES:
        want = ', '.join(str(b) for b in sorted(DATA_BITRATE_CODES))
        raise CanableError(f'unsupported CANFD data bitrate {bps} bit/s; this '
                           f'firmware only accepts: {want} (2M is the default)')
    return DATA_BITRATE_CODES[bps]


def fd_dlc(n_bytes: int) -> int:
    """Payload length -> the hex CANFD length code the firmware expects."""
    if n_bytes not in FD_LEN_TO_DLC:
        raise CanableError('CANFD payload must be 0-8, 12, 16, 20, 24, 32, 48 '
                           f'or 64 bytes, got {n_bytes}')
    return FD_LEN_TO_DLC[n_bytes]


def fd_len(dlc: int) -> int:
    """Hex CANFD length code -> payload bytes."""
    if dlc not in FD_DLC_TO_LEN:
        raise CanableError(f'invalid CANFD length code {dlc:#04x} '
                           '(valid: 0-8, 9, A, B, C, D, E, F)')
    return FD_DLC_TO_LEN[dlc]


# ---------------------------------------------------------------------------
# transmit side
# ---------------------------------------------------------------------------
def build_frame(frame: CanFrame) -> bytes:
    """One CanFrame -> one CR-terminated slcan line.

    Letter case carries the id width (upper = extended) and the letter itself
    the frame kind: t/r classic data/remote, d/D CANFD, b/B CANFD with BRS.
    The length field is a decimal digit on classic frames and a hex digit
    (0-F) on CANFD frames, exactly as the firmware parses it.
    """
    is_fd = bool(getattr(frame, 'is_fd', False))
    brs = bool(getattr(frame, 'brs', False))
    if is_fd:
        letter = 'b' if brs else 'd'
        length = f'{fd_dlc(len(frame.data)):X}'
    elif frame.is_remote:
        letter, length = 'r', '0'
    else:
        letter, length = 't', str(len(frame.data))
    if frame.is_ext:
        letter = letter.upper()
        ident = f'{frame.id:08X}'
    else:
        ident = f'{frame.id:03X}'
    line = letter + ident + length + frame.data.hex().upper()
    return line.encode('ascii') + LINE_TERMINATOR


def build_config_commands(bitrate='500K', data_bitrate=None, mode='normal',
                          retransmit='normal', close_first: bool = True):
    """The command lines that configure a channel, in the order that works.

    `M1` (silent) and `A0/A1` (auto-retransmission) are **ignored while the
    channel is open** - the firmware checks `bus_state == ON_BUS` and returns -
    so `close_first` sends `C` and the caller must `start()` afterwards.
    Configuration must also precede `O`, which is why `start()` is separate
    from `init_channel()` in `canable_device.py`.
    """
    mode = str(mode).lower()
    if mode not in MODE_COMMANDS:
        raise CanableError(f'unknown mode {mode!r}; use one of '
                           + ', '.join(sorted(set(MODE_COMMANDS))))
    retransmit = str(retransmit).lower()
    if retransmit not in RETRANS_COMMANDS:
        raise CanableError(f'unknown send type {retransmit!r}; use normal '
                           '(auto-retry) or single (single shot)')
    cmds = (['C'] if close_first else []) + [MODE_COMMANDS[mode],
                                             RETRANS_COMMANDS[retransmit],
                                             arb_code(bitrate)]
    if data_bitrate is not None:
        cmds.append(data_code(data_bitrate))
    return [encode_command(c) for c in cmds]


def encode_command(cmd: str) -> bytes:
    """'O' -> b'O\\r'.  Commands are ASCII and CR-terminated."""
    return str(cmd).encode('ascii') + LINE_TERMINATOR


# ---------------------------------------------------------------------------
# receive side
# ---------------------------------------------------------------------------
def decode_line(line: bytes):
    """One slcan line -> a `controlcan.CanFrame`, or None if it is not a frame.

    Returning the shared CanFrame type is what lets canbus.py / uds.py /
    j1939.py / dbc_monitor.py treat this backend like the other two.
    """
    if isinstance(line, str):
        line = line.encode('ascii', 'replace')
    line = line.strip(b'\r\n \t')
    if not line or line[0] not in FRAME_STARTERS:
        return None

    letter = chr(line[0])
    is_ext = letter.isupper()
    is_fd = letter in 'dDbB'
    is_remote = letter in 'rR'
    id_len = 8 if is_ext else 3
    try:
        ident = int(line[1:1 + id_len], 16)
        code = int(chr(line[1 + id_len]), 16 if is_fd else 10)
    except (ValueError, IndexError):
        raise CanableError(f'malformed slcan line from the device: {line!r} '
                           f'(expected {letter}<id><len><data>)')
    nbytes = fd_len(code) if is_fd else code
    hexpart = line[2 + id_len:]
    if len(hexpart) < nbytes * 2:
        raise CanableError(f'truncated slcan line: {line!r} promises '
                           f'{nbytes} data byte(s)')
    data = bytes.fromhex(hexpart[:nbytes * 2].decode('ascii'))
    return CanFrame(id=ident, data=data, is_ext=is_ext, is_remote=is_remote,
                    is_fd=is_fd, brs=is_fd and letter in 'bB')


def describe_line(line: bytes) -> str:
    """One raw line -> a short human description (for `canable.py raw`)."""
    f = decode_line(line)
    if f is None:
        return f'text {bytes(line).strip()!r}'
    kind = ('FD-BRS' if f.brs else 'FD') if f.is_fd else \
           ('REMOTE' if f.is_remote else 'DATA')
    return (f'{kind:6} {"EXT" if f.is_ext else "STD"} id=0x{f.id:08X} '
            f'[{len(f.data)}] {f.hex() or "-"}')


class LineReader:
    """Byte-stream deframer: feed() any chunk, get ('frame', CanFrame) or
    ('text', str) back.

    Frames are CR-terminated, but the firmware's `E` answer is **not** - it is
    plain text with no terminator.  A strict line reader would sit on that
    text forever and then glue it onto the front of the next frame, so
    anything in the buffer that cannot be the start of a frame is handed back
    as text immediately.
    """

    def __init__(self):
        self._buf = bytearray()

    def feed(self, chunk: bytes) -> list:
        out = []
        if not chunk:
            return out
        self._buf.extend(chunk)
        while True:
            i = self._buf.find(LINE_TERMINATOR)
            if i < 0:
                break
            line = bytes(self._buf[:i])
            del self._buf[:i + 1]
            for item in self._split(line):
                if item[1]:                        # skip bare CR / blank lines
                    out.append(item)

        if self._buf and self._buf[0] not in FRAME_STARTERS:
            out.append(('text', bytes(self._buf).decode('latin1', 'replace')))
            self._buf.clear()
        return out

    def flush(self) -> list:
        """Hand back whatever is buffered without a terminator."""
        if not self._buf:
            return []
        line = bytes(self._buf)
        self._buf.clear()
        return [i for i in self._split(line) if i[1]]

    def reset(self) -> None:
        self._buf.clear()

    @classmethod
    def _split(cls, line: bytes) -> list:
        """One CR-delimited segment -> [('frame'|'text', payload), ...].

        The firmware's `E` answer carries no CR, so a frame that arrives right
        after one lands in the same segment:
        `CANable Error Register: 0t123411223344`.  Handing that back as text
        silently swallows the frame - measured, python-can's reader does
        exactly that and loses the frame.  So a segment that is not itself a
        frame is scanned for the first position whose remainder decodes as a
        complete frame: that becomes the frame, everything before it is text.
        """
        line = line.strip(b'\r\n \t')
        if not line:
            return [('text', '')]
        text = line.decode('latin1', 'replace')
        try:
            f = decode_line(line)
        except CanableError:
            f = None
        if f is not None:
            return [('frame', f)]
        if line[0] in FRAME_STARTERS:
            return [('text', text)]           # looked like a frame, is not one
        for i in range(1, len(line)):
            if line[i] not in FRAME_STARTERS:
                continue
            try:
                f = decode_line(line[i:])
            except CanableError:
                continue
            if f is not None:
                head = text[:i].strip()
                return ([('text', head)] if head else []) + [('frame', f)]
        return [('text', text)]



# ---------------------------------------------------------------------------
# offline selftest (no hardware, no port)
# ---------------------------------------------------------------------------
def selftest() -> int:
    # --- transmit: byte-exact against the firmware's documented grammar ----
    assert build_frame(CanFrame(id=0x123, data=b'\x11\x22')) == b't12321122\r'
    assert build_frame(CanFrame(id=0x7FF, data=b'')) == b't7FF0\r'
    assert build_frame(CanFrame(id=0x18DAF110, data=bytes(range(8)),
                               is_ext=True)) == \
        b'T18DAF11080001020304050607\r'
    assert build_frame(CanFrame(id=0x123, data=b'', is_remote=True)) == \
        b'r1230\r'
    assert build_frame(CanFrame(id=0x18DAF110, data=b'', is_ext=True,
                               is_remote=True)) == b'R18DAF1100\r'
    assert build_frame(CanFrame(id=0x123, data=bytes(64), is_fd=True)) == \
        b'd123F' + b'00' * 64 + b'\r'
    assert build_frame(CanFrame(id=0x18DAF110, data=bytes(12), is_ext=True,
                               is_fd=True, brs=True)) == \
        b'B18DAF1109' + b'00' * 12 + b'\r'
    # CANFD length codes, straight out of the firmware README
    assert [fd_dlc(n) for n in (8, 12, 16, 20, 24, 32, 48, 64)] == \
        [8, 9, 0xA, 0xB, 0xC, 0xD, 0xE, 0xF]
    assert fd_len(0xF) == 64 and fd_len(9) == 12
    for bad in (9, 10, 11, 13, 65):
        try:
            fd_dlc(bad)
            raise AssertionError(f'{bad}-byte CANFD payload accepted')
        except CanableError:
            pass
    try:
        fd_len(0x10)
        raise AssertionError('invalid CANFD length code accepted')
    except CanableError:
        pass

    # --- receive: the same lines coming back off the wire ------------------
    f = decode_line(b't123411223344\r')
    assert (f.id, f.data, f.is_ext, f.is_fd) == (0x123, b'\x11\x22\x33\x44',
                                                 False, False)
    f = decode_line(b'T18DAF11080001020304050607')
    assert f.is_ext and f.id == 0x18DAF110 and len(f.data) == 8
    f = decode_line(b'b123F' + b'AA' * 64)
    assert f.is_fd and f.brs and len(f.data) == 64
    f = decode_line(b'D18DAF1109' + b'00' * 12)
    assert f.is_fd and not f.brs and f.is_ext and len(f.data) == 12
    assert decode_line(b'CANable Error Register: 0') is None
    assert decode_line(b'') is None
    for bad in (b't12', b't123', b'd123A1122', b'x12341122'):
        try:
            r = decode_line(bad)
            if r is not None:
                raise AssertionError(f'malformed line accepted: {bad}')
        except CanableError:
            pass

    # --- bitrate / command tables ------------------------------------------
    assert arb_code('500K') == 'S6' and arb_code(1_000_000) == 'S8'
    assert arb_code('83.3K') == 'S9' and arb_code('83333') == 'S9'
    assert arb_code('750k') == 'S7' and arb_code('10k') == 'S0'
    assert data_code('2M') == 'Y2' and data_code(5_000_000) == 'Y5'
    for bad in ('15K', '0', '2.5M'):
        try:
            arb_code(bad)
            raise AssertionError(f'bitrate {bad} accepted')
        except CanableError:
            pass
    try:
        data_code('1M')
        raise AssertionError('1M data bitrate accepted')
    except CanableError:
        pass
    assert build_config_commands('500K', '2M') == \
        [b'C\r', b'M0\r', b'A1\r', b'S6\r', b'Y2\r']
    assert build_config_commands('250K', mode='listen_only',
                                 retransmit='single', close_first=False) == \
        [b'M1\r', b'A0\r', b'S5\r']
    for bad in (dict(mode='bogus'), dict(retransmit='bogus')):
        try:
            build_config_commands('500K', **bad)
            raise AssertionError(f'{bad} accepted')
        except CanableError:
            pass

    # --- deframer: split chunks, the CR-less `E` answer, junk --------------
    r = LineReader()
    assert r.feed(b't123211') == []                 # partial frame is held
    got = r.feed(b'22\rt7FF0\r')
    assert [k for k, _ in got] == ['frame', 'frame'], got
    assert got[0][1].id == 0x123 and got[1][1].id == 0x7FF
    assert r.feed(b'CANable Error Register: 0') == \
        [('text', 'CANable Error Register: 0')]     # never terminated by CR
    assert r.feed(b'noise\r') == [('text', 'noise')]
    assert r.feed(b'd1232') == [] and r.flush()[0][0] == 'text'
    assert r.feed(b'') == []
    # the case that matters: the CR-less `E` answer and a frame in ONE chunk.
    # Handing the whole segment back as text loses the frame (python-can's
    # reader does exactly that); the segment has to be split.
    glued = LineReader().feed(b'CANable Error Register: 0t123411223344\r')
    assert [k for k, _ in glued] == ['text', 'frame'], glued
    assert glued[0][1].startswith('CANable Error Register'), glued
    assert glued[1][1].id == 0x123 and glued[1][1].data == b'\x11\x22\x33\x44', glued
    # ... and a real `V` answer must NOT be mistaken for a frame + text
    ver = LineReader().feed(b'16e7497-dirty github.com/normaldotcom/'
                            b'canable2.git\r')
    assert ver == [('text', '16e7497-dirty github.com/normaldotcom/'
                            'canable2.git')], ver
    assert describe_line(b't12321122\r').startswith('DATA')

    assert 'FD-BRS' in describe_line(b'b1232' + b'AA' * 2)
    assert describe_line(b'hello').startswith('text')
    print('canable_protocol selftest PASS (t/T/r/R/d/D/b/B byte-exact both '
          'ways, CANFD length codes, bitrate and mode commands, deframer '
          'across chunk boundaries, CR-less device answers)')
    return 0


if __name__ == '__main__':
    import argparse
    import sys
    ap = argparse.ArgumentParser(description='slcan codec selftest')
    ap.add_argument('cmd', choices=['selftest'])
    args = ap.parse_args()
    sys.exit(selftest() if args.cmd == 'selftest' else 2)



