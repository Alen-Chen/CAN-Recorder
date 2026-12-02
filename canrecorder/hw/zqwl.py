"""ZQWL USB-CAN(FD) backend: serial codec plus the device session.

Protocol follows .claude/skills/usb-can-analyzer/references/zqwl_protocol.md
(vendor protocol V1.05). Two packet shapes cross the wire:

  config, fixed 22 bytes:  49 3B | func | rw | 16 data bytes | 45 2E
  frame, 8 + DLC bytes:    5A | info1 | info2 | ID[4 BE] | data | A5

    info1 = (channel & 1) << 7 | DLC        (0xFF/0xFE mark a heartbeat)
    info2 = send_type<<6 | (channel>>1)<<3 | ext<<2 | remote<<1 | brs
    ID word bit31 selects CAN (0) vs CANFD (1)

The codec half is pure; the device half owns the COM port.
"""
from __future__ import annotations

import struct
import time

from canrecorder.clock import wall_time
from canrecorder.hw.comio import ComError, open_com
from canrecorder.hw.frame import CanFrame, FD_DLCS

CFG_HEAD = (0x49, 0x3B)
CFG_TAIL = (0x45, 0x2E)
CFG_LEN = 22
RW_READ, RW_WRITE = 0x52, 0x57
FUNC_DEVICE_INFO, FUNC_SERIAL, FUNC_CAN_PARAM, FUNC_SYS_CTRL = 0x40, 0x41, 0x42, 0x44
DATA_HEAD, DATA_TAIL = 0x5A, 0xA5
HB_FUNC_12, HB_FUNC_4 = 0xFF, 0xFE
HB_LEN_12, HB_LEN_4 = 17, 32

ZQWL_VID = 0x3562
PID_MODELS = {
    0x0100: ('ZQWL-UCANFD-2xx', 2, True),
    0x0101: ('ZQWL-UCANFD-1xx', 1, True),
    0x0102: ('ZQWL-UCAN-2xx', 2, False),
    0x0103: ('ZQWL-UCAN-1xx', 1, False),
    0x0104: ('ZQWL-UCAN-4xx', 4, False),
    0x0105: ('ZQWL-UCANFD-4xx', 4, True),
}

# One-byte preset baud code: high nibble arbitration, low nibble FD data phase.
ARB_CODES = {0x0: 1_000_000, 0x1: 800_000, 0x2: 500_000, 0x3: 400_000,
             0x4: 250_000, 0x5: 200_000, 0x6: 125_000, 0x7: 100_000,
             0x8: 50_000, 0x9: 40_000, 0xA: 25_000, 0xB: 20_000,
             0xC: 15_000, 0xD: 10_000, 0xE: 5_000}
DATA_CODES = {0x0: 5_000_000, 0x1: 4_000_000, 0x2: 2_000_000, 0x3: 1_000_000,
              0x4: 800_000, 0x5: 500_000, 0x6: 400_000, 0x7: 250_000,
              0x8: 200_000, 0x9: 125_000, 0xA: 100_000}


class ZqwlError(RuntimeError):
    """ZQWL protocol or device error, always with the suggested fix."""


def parse_bitrate(value) -> int:
    """'500K', '1M', 500000 -> bps int."""
    if isinstance(value, str):
        s = value.strip().upper().replace('BPS', '').replace(' ', '')
        try:
            if s.endswith('M'):
                bps = int(float(s[:-1]) * 1_000_000)
            elif s.endswith('K'):
                bps = int(float(s[:-1]) * 1000)
            else:
                bps = int(s)
        except ValueError:
            raise ZqwlError(f'cannot parse bitrate {value!r}') from None
    else:
        bps = int(value)
    if bps <= 0:
        raise ZqwlError(f'bitrate must be positive, got {bps}')
    return bps


def arb_code(bitrate) -> int:
    bps = parse_bitrate(bitrate)
    for code, v in ARB_CODES.items():
        if v == bps:
            return code
    raise ZqwlError(f'arbitration bitrate {bps} is not a ZQWL preset '
                    '(5K .. 1M from the table)')


def data_code(bitrate) -> int:
    bps = parse_bitrate(bitrate)
    for code, v in DATA_CODES.items():
        if v == bps:
            return code
    raise ZqwlError(f'FD data-phase bitrate {bps} is not a ZQWL preset '
                    '(100K .. 5M from the table)')


def build_config(func: int, rw: int, data: bytes = b'') -> bytes:
    """One 22-byte parameter packet."""
    data = bytes(data)
    if len(data) > 16:
        raise ZqwlError(f'config payload is {len(data)} bytes, max 16')
    return bytes(CFG_HEAD) + bytes((func, rw)) + data + bytes(16 - len(data)) \
        + bytes(CFG_TAIL)


def can_param_payload(channel: int, bitrate, fd: bool = False,
                      data_bitrate=None) -> bytes:
    """16-byte payload of func 0x42 (channel parameters)."""
    if not 0 <= channel <= 3:
        raise ZqwlError(f'CAN channel must be 0..3, got {channel}')
    code = arb_code(bitrate) << 4
    if data_bitrate is not None:
        code |= data_code(data_bitrate)
    elif fd:
        code |= data_code(bitrate)
    payload = bytearray(16)
    payload[0] = channel
    payload[1] = 1 if fd else 0
    payload[2] = code & 0xFF
    return bytes(payload)


def sys_ctrl_payload(enabled, apply: bool = False) -> bytes:
    """16-byte payload of func 0x44: switches, and flash-write on apply."""
    payload = bytearray(16)
    payload[0] = 1 if apply else 0
    for ch in enabled:
        if not 0 <= ch <= 3:
            raise ZqwlError(f'CAN channel must be 0..3, got {ch}')
        payload[2 + ch] = 1
    return bytes(payload)


def build_frame_bytes(f: CanFrame) -> bytes:
    """Encode a CanFrame to its 8 + dlc wire bytes (TX path, normal send)."""
    dlc = len(f.data)
    table = FD_DLCS if f.is_fd else tuple(range(9))
    if dlc not in table:
        raise ZqwlError(f'dlc {dlc} invalid for '
                        + ('CANFD' if f.is_fd else 'classic CAN'))
    info1 = ((f.channel & 1) << 7) | (dlc & 0x7F)
    info2 = ((f.channel >> 1 & 3) << 3) | ((1 if f.is_ext else 0) << 2) \
        | ((1 if f.is_remote else 0) << 1) | (1 if f.bitrate_switch else 0)
    word = f.can_id & 0x1FFFFFFF
    if f.is_fd:
        word |= 0x8000_0000
    return (bytes((DATA_HEAD, info1, info2)) + struct.pack('>I', word)
            + f.data + bytes((DATA_TAIL,)))


def parse_frame_bytes(buf: bytes) -> tuple[CanFrame | None, int]:
    """Decode one 5A packet: (frame, consumed) / (None, skip) / (None, 0) more."""
    if not buf or buf[0] != DATA_HEAD:
        nxt = buf.find(bytes((DATA_HEAD,)))
        return None, (len(buf) if nxt < 0 else nxt)
    if len(buf) < 3:
        return None, 0
    info1, info2 = buf[1], buf[2]
    if info1 in (HB_FUNC_12, HB_FUNC_4):        # heartbeat: consume and ignore
        need = HB_LEN_4 if info1 == HB_FUNC_4 else HB_LEN_12
        return (None, 0) if len(buf) < need else (None, need)
    dlc = info1 & 0x7F
    if dlc not in FD_DLCS:
        return None, 1                           # bogus: drop the 0x5A
    total = 8 + dlc
    if len(buf) < total:
        return None, 0
    if buf[total - 1] != DATA_TAIL:
        return None, 1
    word = struct.unpack('>I', buf[3:7])[0]
    frame = CanFrame(
        channel=(((info2 >> 3) & 3) << 1) | ((info1 >> 7) & 1),
        can_id=word & 0x1FFFFFFF,
        data=buf[7:7 + dlc],
        is_ext=bool(info2 & 0x04),
        is_remote=bool(info2 & 0x02),
        is_fd=bool(word & 0x8000_0000),
        bitrate_switch=bool(info2 & 0x01))
    return frame, total


class PacketReader:
    """Stream deframer: feed() chunks, get CanFrames back; resyncs on 5A."""

    def __init__(self):
        self._buf = bytearray()
        self.dropped = 0

    def feed(self, chunk: bytes) -> list[CanFrame]:
        self._buf.extend(chunk)
        out: list[CanFrame] = []
        while self._buf:
            frame, consumed = parse_frame_bytes(bytes(self._buf))
            if consumed == 0:
                if len(self._buf) > 8192:        # runaway guard on garbage
                    del self._buf[0]
                    self.dropped += 1
                break
            if frame is not None:
                out.append(frame)
            del self._buf[:consumed]
        return out


class ZqwlDevice:
    """Owns the COM port of one ZQWL stick: configure channels, poll frames."""

    def __init__(self, port: str, serial_baud: int = 2_000_000):
        self.port = port
        self.serial_baud = serial_baud
        self._com = None
        self._reader = PacketReader()

    def open(self) -> None:
        try:
            self._com = open_com(self.port, self.serial_baud)
        except ComError:
            raise
        except Exception as e:
            raise ZqwlError(f'cannot open {self.port}: {e}') from e

    def close(self) -> None:
        if self._com is not None:
            try:
                self._com.close()
            except Exception:
                pass
            self._com = None

    def _write(self, data: bytes) -> None:
        if self._com is None:
            raise ZqwlError('port is not open')
        self._com.write(data)

    def configure(self, channels: dict[int, tuple], fd: bool = False) -> None:
        """channels: {ch: (bitrate, data_bitrate|None)}; opens the switches."""
        for ch, (bitrate, data_bitrate) in channels.items():
            self._write(build_config(FUNC_CAN_PARAM, RW_WRITE,
                                     can_param_payload(ch, bitrate, fd,
                                                       data_bitrate)))
            time.sleep(0.01)
        self._write(build_config(FUNC_SYS_CTRL, RW_WRITE,
                                 sys_ctrl_payload(channels.keys())))
        time.sleep(0.05)
        self._reader = PacketReader()

    def receive(self) -> list[CanFrame]:
        """One non-blocking poll across all open channels."""
        if self._com is None:
            return []
        chunk = self._com.read(16384)
        if not chunk:
            return []
        frames = self._reader.feed(chunk)
        # The wire format carries no time: stamp on the thread that read
        # the port, not later when a queue drains.
        for f in frames:
            f.received_at = wall_time()
        return frames

    def transmit(self, f: CanFrame) -> int:
        self._write(build_frame_bytes(f))
        return 1

