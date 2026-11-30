"""The .log line format: candump-shaped, one frame per line, LF, ASCII.

     (1795161938.243921)  can1  18DA00F1   [8]  11 22 33 44 55 66 77 88
     (1795161938.244001)  can0  123   [0]  remote request
     (1795161938.244500)  can2  042   [12]  00 11 .. BB FD

Layout follows candump so third-party tooling reads our captures: a leading
space, the epoch to the microsecond, two spaces, the interface name (canN is
how a multi-channel capture stays identifiable per line), two spaces, the id
right-aligned in eight columns (3 hex digits = standard, 8 = extended), three
spaces, the length in brackets, two spaces, hex data bytes.

Two deliberate departures from stock candump:
* RTR lines end with 'remote request' (same idea, our reader is the authority).
* FD frames carry a trailing 'FD' token - an FD frame of <=8 bytes is otherwise
  indistinguishable from a classic one. Readers ignore trailing tokens they do
  not know.

Pure module: no wx, no hardware.
"""
from __future__ import annotations

import datetime
import re
from dataclasses import dataclass

from canrecorder.hw.frame import FD_DLCS, CanFrame

CHANNEL_PREFIX = 'can'
MISSING_CLOCK = '--:--:--.---'

# Reading is deliberately lenient: 1-9 fraction digits (our writers emit 6,
# other tools emit 1-9) and any run of spaces where the canonical writer uses
# 2/3 - stock candump writes single spaces, and a fixed layout here showed up
# as blank rows in the viewer for foreign logs.
_LINE_RE = re.compile(
    r'^ \((?P<sec>\d+)\.(?P<frac>\d{1,9})\)'
    r' +can(?P<ch>\d+)'
    r' +(?P<id>[0-9A-Fa-f]{1,8})'
    r' +\[(?P<dlc>\d{1,2})\]'
    r'(?: +(?P<body>.*))?$')


@dataclass
class LogEntry:
    """One parsed log line."""
    epoch: float
    channel: int
    can_id: int
    is_ext: bool
    is_remote: bool
    is_fd: bool
    dlc: int
    data: bytes

    def hex(self) -> str:
        return ' '.join(f'{b:02X}' for b in self.data)


def channel_name(channel: int) -> str:
    return f'{CHANNEL_PREFIX}{int(channel)}'


def epoch_to_stamp(epoch: float) -> str:
    """1795161938.243921 - whole seconds and six microseconds digits."""
    micros = round(float(epoch) * 1_000_000)
    return f'{micros // 1_000_000}.{micros % 1_000_000:06d}'


def stamp_to_epoch(sec: str, frac: str) -> float:
    """'1795161938', '243921' (1-9 digits) -> epoch seconds."""
    return int(sec) + int(frac) / 10 ** len(frac)


def clock_text(epoch: float | None, digits: int = 3) -> str:
    """Local 'HH:MM:SS.mmm' (digits = fraction digits) for the UI.

    Never raises: a nonsensical epoch yields the dashed placeholder, so a
    bad line can never blank a cell by throwing inside OnGetItemText.
    """
    gap = MISSING_CLOCK if digits == 3 else '--:--:--.' + '-' * digits
    if not epoch:
        return gap
    try:
        text = datetime.datetime.fromtimestamp(epoch).strftime('%H:%M:%S.%f')
    except Exception:
        # Broad on purpose: besides bad epochs this runs inside wx's
        # OnGetItemText, where a stray pending exception turns even valid
        # calls into SystemError. A placeholder beats a traceback per cell.
        return gap
    return text[:8] + '.' + text[9:9 + digits]


def date_text(epoch: float | None) -> str:
    """Local 'YYYY-MM-DD' beside the clock for the viewer's date column.

    Never raises (see clock_text): the dashed placeholder beats a blank cell.
    """
    if not epoch:
        return '----------'
    try:
        return datetime.datetime.fromtimestamp(epoch).strftime('%Y-%m-%d')
    except Exception:
        # Broad on purpose, see clock_text.
        return '----------'


def entry_from_frame(f: CanFrame) -> LogEntry:
    return LogEntry(epoch=f.received_at, channel=f.channel, can_id=f.can_id,
                    is_ext=f.is_ext, is_remote=f.is_remote, is_fd=f.is_fd,
                    dlc=len(f.data), data=f.data)


def format_line(e: LogEntry) -> str:
    """One canonical line. Round-trips through parse_line."""
    id_field = f'{e.can_id:08X}' if e.is_ext else f'{e.can_id:03X}'
    line = (f' ({epoch_to_stamp(e.epoch)})  {channel_name(e.channel)}'
            f'  {id_field:>8}   [{e.dlc}]')
    if e.is_remote:
        return line + '  remote request'
    if e.data:
        line += '  ' + ' '.join(f'{b:02X}' for b in e.data)
    if e.is_fd:
        line += '  FD'
    return line


def parse_line(text: str) -> LogEntry | None:
    """Decode one line; None for anything malformed (the reader counts skips)."""
    m = _LINE_RE.match(text)
    if m is None:
        return None
    dlc = int(m['dlc'])
    is_fd = False
    is_remote = False
    data = b''
    body = m['body']
    if body is not None and body != '':
        if body == 'remote request':
            is_remote = True
        else:
            parts = body.split()
            # A trailing 'FD' is the frame-type token only when what remains
            # still fills dlc bytes; otherwise it is the data byte 0xFD.
            if parts and parts[-1] == 'FD':
                try:
                    cand = bytes.fromhex(''.join(parts[:-1]))
                except ValueError:
                    cand = None
                if cand is not None and len(cand) == dlc:
                    is_fd = True
                    parts = parts[:-1]
            try:
                data = bytes.fromhex(''.join(parts))
            except ValueError:
                return None
    id_text = m['id']
    is_ext = len(id_text) == 8
    if not is_ext and len(id_text) > 3:
        return None
    can_id = int(id_text, 16)
    if can_id > (0x1FFFFFFF if is_ext else 0x7FF):
        return None
    if is_remote:
        if dlc > 8 or is_fd:
            return None
    else:
        if (is_fd or dlc > 8) and dlc not in FD_DLCS:
            return None
        if not is_fd and dlc > 8:
            return None
        if len(data) != dlc:
            return None
    return LogEntry(epoch=stamp_to_epoch(m['sec'], m['frac']),
                    channel=int(m['ch']), can_id=can_id, is_ext=is_ext,
                    is_remote=is_remote, is_fd=is_fd, dlc=dlc, data=data)
