"""CANable 2.0 (slcan firmware) backend: ASCII codec plus the device session.

Protocol follows .claude/skills/usb-can-analyzer/references/slcan_protocol.md.
One command or one frame per CR-terminated line. Init order is fixed:
C, M<n>, A<n>, S<n>, [Y<n>], O - settings are latched by O and ignored while
the channel is open. Only V and E answer; never wait on anything else, never
send a bare CR (the firmware would repeat the last TX).
"""
from __future__ import annotations

from canrecorder.clock import wall_time
from canrecorder.hw.comio import ComError, open_com
from canrecorder.hw.frame import CanFrame

CANABLE_VID = 0x16D0
CHANNELS = 1                                  # single FDCAN peripheral

SBCODE = {'10K': '0', '20K': '1', '50K': '2', '83.3K': '9', '100K': '3',
          '125K': '4', '250K': '5', '500K': '6', '750K': '7', '1M': '8'}
SBCODE_BPS = {'10000': '0', '20000': '1', '50000': '2', '83300': '9',
              '100000': '3', '125000': '4', '250000': '5', '500000': '6',
              '750000': '7', '1000000': '8'}
DATA_CODES = {'2M': '2', '5M': '5'}
FRAME_STARTS = frozenset('tTrRdDbB')       # str chars: decode_frame input
FRAME_BYTES = frozenset(b'tTrRdDbB')        # byte values: LineReader buffer

# FD length codes from the firmware (hal_dlc_code_to_bytes).
FD_LEN_TO_DLC = {'0': 0, '1': 1, '2': 2, '3': 3, '4': 4, '5': 5, '6': 6,
                 '7': 7, '8': 8, '9': 12, 'A': 16, 'B': 20, 'C': 24,
                 'D': 32, 'E': 48, 'F': 64}
FD_DLC_TO_LEN = {v: k for k, v in FD_LEN_TO_DLC.items()}


class CanableError(RuntimeError):
    """CANable/slcan failure with the firmware-specific fix hint."""


def sbcode_for(bitrate) -> str:
    key = str(bitrate).strip().upper().replace('BPS', '')
    if key in SBCODE:
        return SBCODE[key]
    digits = ''.join(c for c in key if c.isdigit())
    if digits in SBCODE_BPS:
        return SBCODE_BPS[digits]
    raise CanableError(f'bitrate {bitrate!r} is not an slcan preset '
                       '(10K, 20K, 50K, 83.3K, 100K, 125K, 250K, 500K, 1M)')


def ycode_for(data_bitrate) -> str:
    key = str(data_bitrate).strip().upper().replace('BPS', '')
    if key in DATA_CODES:
        return DATA_CODES[key]
    if key == '2000000':
        return '2'
    if key == '5000000':
        return '5'
    raise CanableError('slcan supports only 2M or 5M as the FD data phase')


def encode_frame(f: CanFrame) -> str:
    """One CR-terminated slcan line for a TX frame."""
    hexdata = f.hex().replace(' ', '')
    if f.is_fd:
        if f.is_remote:
            raise CanableError('CANFD has no remote frames')
        if len(f.data) not in FD_DLC_TO_LEN:
            raise CanableError(f'{len(f.data)} bytes is not a legal FD length '
                               '(0-8, 12, 16, 20, 24, 32, 48, 64)')
        kind = ('D' if f.is_ext else 'd') if not f.bitrate_switch \
            else ('B' if f.is_ext else 'b')
        idf = f'{f.can_id:08X}' if f.is_ext else f'{f.can_id:03X}'
        return f'{kind}{idf}{FD_DLC_TO_LEN[len(f.data)]}{hexdata}\r'
    if f.is_remote:
        if f.is_ext:
            return f'R{f.can_id:08X}\r'
        return f'r{f.can_id:03X}\r'
    kind = 'T' if f.is_ext else 't'
    idf = f'{f.can_id:08X}' if f.is_ext else f'{f.can_id:03X}'
    return f'{kind}{idf}{len(f.data):X}{hexdata}\r'


def decode_frame(line: str) -> CanFrame | None:
    """Parse one slcan frame line; None for anything that is not a frame."""
    if not line:
        return None
    kind = line[0]
    if kind not in FRAME_STARTS:
        return None
    body = line[1:]
    is_ext = kind.isupper()
    is_fd = kind in 'dDbB'
    brs = kind in 'bB'
    try:
        if kind in 'rR':
            return CanFrame(can_id=int(body, 16), is_ext=is_ext,
                            is_remote=True)
        id_len = 8 if is_ext else 3
        can_id = int(body[:id_len], 16)
        len_ch = body[id_len].upper()
        if is_fd:
            if len_ch not in FD_LEN_TO_DLC:
                return None
            dlc = FD_LEN_TO_DLC[len_ch]
        else:
            dlc = int(len_ch, 10)
            if dlc > 8:
                return None
        data = bytes.fromhex(body[id_len + 1:id_len + 1 + dlc * 2])
        if len(data) != dlc:
            return None
    except (ValueError, IndexError):
        return None
    return CanFrame(can_id=can_id, data=data, is_ext=is_ext, is_fd=is_fd,
                    bitrate_switch=brs)


class LineReader:
    """CR-line deframer that also emits the CR-less 'E' answer.

    Frame lines start with tTrRdDbB; buffered text that cannot be the start of
    a frame (the firmware's CR-less 'CANable Error Register: N') is emitted
    immediately so it never glues onto the next frame.
    """

    def __init__(self):
        self._buf = bytearray()

    def _next_frame_start(self) -> int:
        """Index >0 where a real frame line begins, or -1 when unknown."""
        for k in range(1, len(self._buf)):
            if self._buf[k] not in FRAME_BYTES:
                continue
            seg = bytes(self._buf[k:]).split(b'\r', 1)[0]
            if decode_frame(seg.decode('ascii', 'replace')) is not None:
                return k
        return -1

    def feed(self, chunk: bytes) -> list[str]:
        self._buf.extend(chunk)
        out: list[str] = []
        while self._buf:
            if self._buf[0] not in FRAME_BYTES:
                # Text (the CR-less 'E' answer): split it off before the next
                # real frame so it can never glue onto a frame line.
                k = self._next_frame_start()
                if k > 0:
                    line = bytes(self._buf[:k]).decode('ascii', 'replace')
                    del self._buf[:k]
                    if line:
                        out.append(line)
                    continue
                i = self._buf.find(b'\r')
                if i >= 0:
                    line = bytes(self._buf[:i]).decode('ascii', 'replace')
                    del self._buf[:i + 1]
                    if line:
                        out.append(line)
                    continue
                if not any(b in FRAME_BYTES for b in self._buf):
                    out.append(bytes(self._buf).decode('ascii', 'replace'))
                    self._buf.clear()
                break                     # maybe a partial frame: wait
            i = self._buf.find(b'\r')
            if i < 0:
                break
            line = bytes(self._buf[:i]).decode('ascii', 'replace')
            del self._buf[:i + 1]
            if line:
                out.append(line)
        return out


class CanableDevice:
    """Owns the COM port of one CANable 2.0 running slcan firmware."""

    def __init__(self, port: str):
        self.port = port
        self._com = None
        self._lines = LineReader()

    def open(self) -> None:
        try:
            self._com = open_com(self.port, 115_200)
        except ComError:
            raise
        except Exception as e:
            raise CanableError(f'cannot open {self.port}: {e}') from e
        # 'V' is the one proof the link is alive (firmware answers with text).
        self._cmd('V')
        if not self._read_lines(0.3):
            raise CanableError(f'{self.port} did not answer "V" - is this a '
                               'CANable running slcan firmware (not '
                               'candleLight/cantact)?')

    def close(self) -> None:
        if self._com is not None:
            try:
                self._cmd('C')
                self._com.close()
            except Exception:
                pass
            self._com = None

    def _cmd(self, line: str) -> None:
        if self._com is None:
            raise CanableError('port is not open')
        self._com.write((line + '\r').encode('ascii'))

    def _read_lines(self, wait_s: float) -> list[str]:
        import time
        out: list[str] = []
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            chunk = self._com.read(4096)
            if chunk:
                out += self._lines.feed(chunk)
                deadline = time.monotonic() + 0.05
            elif out:
                break
        return out

    def configure(self, bitrate, silent: bool = True,
                  fd: bool = False, data_bitrate=None) -> None:
        """The only order that works: C, M, A, S, [Y], O."""
        self._cmd('C')
        self._cmd('M1' if silent else 'M0')
        self._cmd('A1')                       # auto-retransmission on
        self._cmd('S' + sbcode_for(bitrate))
        if fd:
            self._cmd('Y' + ycode_for(data_bitrate if data_bitrate
                                       else '2M'))
        self._cmd('O')
        self._lines = LineReader()

    def receive(self) -> list[CanFrame]:
        """One non-blocking poll; frames carry channel 0."""
        if self._com is None:
            return []
        chunk = self._com.read(16384)
        if not chunk:
            return []
        out: list[CanFrame] = []
        for line in self._lines.feed(chunk):
            f = decode_frame(line)
            if f is not None:
                # slcan carries no time: stamp as the line leaves the port.
                f.received_at = wall_time()
                out.append(f)
        return out

    def transmit(self, f: CanFrame) -> int:
        if self._com is None:
            raise CanableError('port is not open')
        self._com.write(encode_frame(f).encode('ascii'))
        return 1

