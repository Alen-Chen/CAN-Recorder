#!/usr/bin/env python3
"""ZQWL USB-CAN(FD) serial protocol codec (testable without hardware).

Source of truth: the vendor's ``ZQWL-USBCANFD二次开发通讯协议_V1.05.pdf``
(智嵌物联 ZQWL-USBCANFD 二次开发通讯协议 V1.05) - a vendor document, not
shipped in this repo.  It covers
ZQWL-UCANFD-100C/100E/200C/200U/400U and ZQWL-UCAN-101C/101E/201C/201U/401U.
These adapters enumerate as a USB CDC **virtual COM port** (N,8,1) - they are
NOT ControlCAN.dll devices, so nothing in this module touches ControlCAN.dll.

Two packet shapes cross the wire:

configuration, fixed 22 bytes (doc section 2.2)::

    49 3B | func | rw | 16 data bytes | 45 2E

    rw   = 0x52 read, 0x57 write
    func = 0x40 device info (read only), 0x41 serial number (read only),
           0x42 CAN channel parameters, 0x43 hardware filter,
           0x44 system control (apply / reset / channel switches)

CAN(FD) frame, length 8 + DLC (doc section 2.4)::

    5A | info1 | info2 | ID[4] | data[DLC] | A5

    info1 = (channel & 1) << 7 | DLC          0xFF / 0xFE mark a heartbeat
    info2 = send_type << 6 | (channel >> 1) << 3 | ext << 2 | remote << 1 | brs
    ID[4] big endian; bit31 of that word selects CAN vs CANFD

Channel number is 3 bits: BYTE2 bit4, BYTE2 bit3, BYTE1 bit7 (msb -> lsb).

This module is pure - bytes in, bytes out - so it can be unit tested with no
adapter attached.  The port/threading layer lives in ``zqwl_device.py``.

Offline selftest (no hardware required):
    python zqwl_protocol.py selftest
"""
from __future__ import annotations

import struct
from dataclasses import dataclass

# ---- configuration packet -------------------------------------------------
CFG_HEAD = (0x49, 0x3B)
CFG_TAIL = (0x45, 0x2E)
CFG_LEN = 22
CFG_DATA_LEN = 16

RW_READ, RW_WRITE = 0x52, 0x57

FUNC_DEVICE_INFO = 0x40
FUNC_SERIAL = 0x41
FUNC_CAN_PARAM = 0x42
FUNC_FILTER = 0x43
FUNC_SYS_CTRL = 0x44

# ---- data frame -----------------------------------------------------------
DATA_HEAD = 0x5A
DATA_TAIL = 0xA5

HB_FUNC_12 = 0xFF      # heartbeat function code, 1- and 2-channel devices
HB_FUNC_4 = 0xFE       # heartbeat function code, 4-channel devices
HB_LEN_12 = 17
HB_LEN_4 = 32

PROTO_CAN, PROTO_CANFD = 0, 1

# BYTE2 bits 7-6.  0/1 are documented in the protocol spec; 2/3 (self
# transmit-self-receive) are documented in the ZQWL-USB-CANFD-Tool manual
# (自发自收 / 单次自发自收) and are what makes a wiring-free loopback test.
SEND_NORMAL, SEND_SINGLE, SEND_SELF, SEND_SELF_SINGLE = 0, 1, 2, 3
SEND_TYPES = {'normal': SEND_NORMAL, 'single': SEND_SINGLE,
              'self': SEND_SELF, 'loopback': SEND_SELF,
              'self_single': SEND_SELF_SINGLE}

# ---- USB identity (doc section 2.1) ---------------------------------------
ZQWL_VID = 0x3562
PID_MODELS = {
    0x0100: ('ZQWL-UCANFD-2xx', 2, True),    # 2 channel CANFD, CAN compatible
    0x0101: ('ZQWL-UCANFD-1xx', 1, True),    # 1 channel CANFD
    0x0102: ('ZQWL-UCAN-2xx', 2, False),     # 2 channel CAN
    0x0103: ('ZQWL-UCAN-1xx', 1, False),     # 1 channel CAN
    0x0104: ('ZQWL-UCAN-4xx', 4, False),     # 4 channel CAN
    0x0105: ('ZQWL-UCANFD-4xx', 4, True),    # 4 channel CANFD
}

# ---- bitrate code tables (doc section 2.2) --------------------------------
# One byte: high nibble = arbitration phase (CAN), low nibble = data phase
# (CANFD).  CAN: 5 kbps .. 1 Mbps, CANFD data phase: 100 kbps .. 5 Mbps.
ARB_CODES = {
    0x0: 1_000_000, 0x1: 800_000, 0x2: 500_000, 0x3: 400_000,
    0x4: 250_000, 0x5: 200_000, 0x6: 125_000, 0x7: 100_000,
    0x8: 50_000, 0x9: 40_000, 0xA: 25_000, 0xB: 20_000,
    0xC: 15_000, 0xD: 10_000, 0xE: 5_000,
}
DATA_CODES = {
    0x0: 5_000_000, 0x1: 4_000_000, 0x2: 2_000_000, 0x3: 1_000_000,
    0x4: 800_000, 0x5: 500_000, 0x6: 400_000, 0x7: 250_000,
    0x8: 200_000, 0x9: 125_000, 0xA: 100_000,
}
ARB_TO_CODE = {v: k for k, v in ARB_CODES.items()}
DATA_TO_CODE = {v: k for k, v in DATA_CODES.items()}

CAN_DLC = list(range(0, 9))
FD_DLC = [0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64]

# Custom bitrate math (doc section 2.2):
#   Baud = 60 MHz / (SJW+1 + TSEG1+1 + TSEG2+1) / BRP
#   SMP  = (SJW+1 + TSEG1+1) / (SJW+1 + TSEG1+1 + TSEG2+1)
CANFD_CLK_HZ = 60_000_000
SJW_MAX, TSEG1_MAX, TSEG2_MAX, BRP_MAX = 0x03, 0x0F, 0x07, 0x0400


class ZqwlError(RuntimeError):
    """Protocol or device error, always with the suggested fix."""


# ---------------------------------------------------------------------------
# bitrate helpers
# ---------------------------------------------------------------------------
def parse_bitrate(value) -> int:
    """'500K', '500k', '1M', '1Mbps', 500000 -> 500000."""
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
            raise ZqwlError(f'cannot parse bitrate {value!r}')
    else:
        bps = int(value)
    if bps <= 0:
        raise ZqwlError(f'bitrate must be positive, got {bps}')
    return bps


def _nearest(value: int, table: dict, what: str) -> int:
    best = min(table, key=lambda c: abs(table[c] - value))
    if table[best] != value:
        raise ZqwlError(
            f'{what} bitrate {value} is not a preset code '
            f'({", ".join(str(v) for v in sorted(table.values(), reverse=True))}). '
            'Pick a preset value or pass --custom-baud to derive SJW/TSEG/BRP.')
    return best


def arb_code(bitrate) -> int:
    """Arbitration-phase bitrate -> high nibble of the preset baud code."""
    return _nearest(parse_bitrate(bitrate), ARB_CODES, 'arbitration')


def data_code(bitrate) -> int:
    """CANFD data-phase bitrate -> low nibble of the preset baud code."""
    return _nearest(parse_bitrate(bitrate), DATA_CODES, 'data phase')


def baud_code(arb, data=None) -> int:
    """One-byte preset baud code: high nibble arbitration, low nibble data."""
    code = arb_code(arb) << 4
    if data is not None:
        code |= data_code(data)
    return code


@dataclass
class CustomBaud:
    """Bitrate derived from the 60 MHz CANFD clock (doc section 2.2)."""
    sjw: int
    tseg1: int
    tseg2: int
    brp: int
    bitrate: int
    sample_point: float

    @property
    def tq(self) -> int:
        return self.sjw + 1 + self.tseg1 + 1 + self.tseg2 + 1

    def __str__(self) -> str:
        return (f'SJW={self.sjw} TSEG1={self.tseg1} TSEG2={self.tseg2} '
                f'BRP={self.brp} -> {self.bitrate} bps '
                f'(sample point {self.sample_point * 100:.1f} %)')


def solve_custom_baud(bitrate, target_sp: float = 0.875) -> CustomBaud:
    """Find SJW/TSEG1/TSEG2/BRP giving `bitrate` from the 60 MHz clock.

    Prefers the largest time-quantum count (finest sample point) whose sample
    point sits closest to `target_sp`.  Exact division only, so the result is
    never a silent approximation.
    """
    want = parse_bitrate(bitrate)
    best = None
    for brp in range(1, BRP_MAX + 1):
        for total in range(3, SJW_MAX + TSEG1_MAX + TSEG2_MAX + 6):
            denom = brp * total
            if CANFD_CLK_HZ % denom or CANFD_CLK_HZ // denom != want:
                continue
            for sjw in range(0, SJW_MAX + 1):
                for tseg2 in range(0, TSEG2_MAX + 1):
                    tseg1 = total - 3 - sjw - tseg2
                    if tseg1 < 0 or tseg1 > TSEG1_MAX:
                        continue
                    sp = (sjw + 1 + tseg1 + 1) / total
                    if not 0.50 <= sp <= 0.9375:
                        continue
                    score = (abs(sp - target_sp), -total, brp)
                    cand = (score, CustomBaud(sjw, tseg1, tseg2, brp, want, sp))
                    if best is None or cand[0] < best[0]:
                        best = cand
    if best is None:
        raise ZqwlError(
            f'cannot synthesise {want} bps from the 60 MHz clock. Use a preset '
            'bitrate instead (1M, 800K, 500K, 400K, 250K, 200K, 125K, 100K, '
            '50K, 40K, 25K, 20K, 15K, 10K, 5K for CAN; 5M .. 100K for the '
            'CANFD data phase).')
    return best[1]


# ---------------------------------------------------------------------------
# configuration packet (49 3B ... 45 2E)
# ---------------------------------------------------------------------------
def build_config(func: int, rw: int = RW_WRITE, data: bytes = b'') -> bytes:
    """One 22-byte parameter packet: 49 3B func rw | 16 bytes | 45 2E."""
    data = bytes(data)
    if len(data) > CFG_DATA_LEN:
        raise ZqwlError(f'config payload is {len(data)} bytes, max {CFG_DATA_LEN}')
    if rw not in (RW_READ, RW_WRITE):
        raise ZqwlError(f'rw must be 0x52 (read) or 0x57 (write), got {rw:#04x}')
    pad = bytes(CFG_DATA_LEN - len(data))
    return bytes(CFG_HEAD) + bytes((func & 0xFF, rw & 0xFF)) + data + pad \
        + bytes(CFG_TAIL)


def read_config(func: int, data: bytes = b'') -> bytes:
    """Read request for a parameter block (device info, serial, ...)."""
    return build_config(func, RW_READ, data)


def write_config(func: int, data: bytes) -> bytes:
    """Write request for a parameter block."""
    return build_config(func, RW_WRITE, data)


def parse_config(buf: bytes) -> dict:
    """Decode one 22-byte parameter packet."""
    buf = bytes(buf)
    if len(buf) != CFG_LEN:
        raise ZqwlError(f'config packet must be {CFG_LEN} bytes, got {len(buf)}')
    if tuple(buf[:2]) != CFG_HEAD:
        raise ZqwlError(f'bad config header {buf[:2].hex().upper()} '
                        f'(expected 493B)')
    if tuple(buf[-2:]) != CFG_TAIL:
        raise ZqwlError(f'bad config tail {buf[-2:].hex().upper()} '
                        f'(expected 452E) - misaligned or truncated read')
    return {'func': buf[2], 'rw': buf[3], 'data': bytes(buf[4:20])}


def describe_config(pkt: dict) -> str:
    names = {FUNC_DEVICE_INFO: 'device info', FUNC_SERIAL: 'serial number',
             FUNC_CAN_PARAM: 'CAN parameters', FUNC_FILTER: 'filter',
             FUNC_SYS_CTRL: 'system control',
             HB_FUNC_12: 'heartbeat (1/2 channel)',
             HB_FUNC_4: 'heartbeat (4 channel)'}
    what = names.get(pkt['func'], f'unknown func {pkt["func"]:#04x}')
    mode = 'read' if pkt['rw'] == RW_READ else 'write'
    return f'{what} [{mode}] data={pkt["data"].hex().upper()}'


# ---------------------------------------------------------------------------
# parameter payloads
#
# Byte order of the 16-byte payload is taken from the two worked examples in
# the protocol PDF (they are the only byte-exact material the vendor ships as
# text; the field tables themselves are screenshots):
#
#   set CAN0 to 250k/500k : 49 3B 42 57 00 00 45 00 00 ... 45 2E
#   apply + open CAN0     : 49 3B 44 57 01 00 01 00 00 ... 45 2E
#
# Everything beyond those examples is marked UNVERIFIED below and can be
# overridden with `zqwl.py raw 49 3B ...` without editing this file.
# ---------------------------------------------------------------------------
def can_param_payload(channel: int, bitrate, data_bitrate=None, fd=None,
                      custom: CustomBaud = None,
                      custom_data: CustomBaud = None) -> bytes:
    """16-byte payload of func 0x42 (CAN channel parameters).

    d0  CAN channel            0x00..0x03 (doc)
    d1  protocol type          0x00 CAN, 0x01 CANFD   [position UNVERIFIED; the
                               PDF example leaves it 0x00, so it is only set
                               to 0x01 when fd=True is passed explicitly]
    d2  preset baud code       high nibble arbitration, low nibble data (doc)
    d3  custom-baud flag       0x00 preset, 0x01 custom   (doc)
    d4  SJW<<6 | TSEG1<<2 | TSEG2                          [UNVERIFIED packing]
    d5  BRP high byte, d6 BRP low byte (BRP is 2 bytes, big endian, doc)
    """
    if not 0 <= channel <= 3:
        raise ZqwlError(f'CAN channel must be 0..3, got {channel}')
    arb = parse_bitrate(bitrate)
    code = 0 if custom is not None else (arb_code(arb) << 4)
    if fd or data_bitrate is not None:
        if custom_data is None:
            code |= data_code(data_bitrate if data_bitrate is not None else arb)
    payload = bytearray(16)
    payload[0] = channel
    payload[1] = PROTO_CANFD if fd else PROTO_CAN
    payload[2] = code & 0xFF
    if custom is not None:
        if channel == 3:
            raise ZqwlError('CAN3 only supports the preset baud codes '
                            '(doc section 2.2) - pick 5k..1M from the table.')
        payload[3] = 0x01
        payload[4] = ((custom.sjw & 3) << 6) | ((custom.tseg1 & 0xF) << 2) \
            | (custom.tseg2 & 7)
        payload[5] = (custom.brp >> 8) & 0xFF
        payload[6] = custom.brp & 0xFF
    return bytes(payload)


def sys_ctrl_payload(apply: bool = True, reset: bool = False,
                     enabled=()) -> bytes:
    """16-byte payload of func 0x44 (system control).

    d0 生效参数  1 = keep parameters after power cycle (write to flash)
    d1 系统复位  1 = reset the device
    d2..d5 CAN0..CAN3 switch, 1 = channel open
    The CAN0/CAN1 switches are documented; d4/d5 for CAN2/CAN3 are inferred.
    Pass apply=False for a RAM-only change (the safe default on a live bus).
    """
    payload = bytearray(16)
    payload[0] = 1 if apply else 0
    payload[1] = 1 if reset else 0
    for ch in enabled:
        if not 0 <= ch <= 3:
            raise ZqwlError(f'CAN channel must be 0..3, got {ch}')
        payload[2 + ch] = 1
    return bytes(payload)


def filter_payload(group: int, is_ext: bool, acc: int, mask: int,
                   enable: bool = True) -> bytes:
    """16-byte payload of func 0x43 (one of the 14 hardware filter groups).

    d0 group number 0..13, d1 group enable, d2 frame type (0 std / 1 ext),
    d3..d6 acceptance id, d7..d10 mask (mask bit 1 = that id bit must match).
    Positions beyond d0..d2 are UNVERIFIED - see the note above.
    """
    if not 0 <= group <= 13:
        raise ZqwlError(f'filter group must be 0..13, got {group}')
    limit = 0x1FFFFFFF if is_ext else 0x7FF
    if acc > limit or mask > limit:
        raise ZqwlError(f'acc/mask must fit {"29" if is_ext else "11"} bits '
                        f'for a {"extended" if is_ext else "standard"} filter')
    payload = bytearray(16)
    payload[0] = group
    payload[1] = 1 if enable else 0
    payload[2] = 1 if is_ext else 0
    payload[3:7] = struct.pack('>I', acc)
    payload[7:11] = struct.pack('>I', mask)
    return bytes(payload)


# ---------------------------------------------------------------------------
# CAN(FD) frame  5A | info1 | info2 | ID[4] | data | A5
# ---------------------------------------------------------------------------
@dataclass
class Frame:
    """One classic-CAN or CANFD frame on its way to/from a ZQWL adapter."""
    id: int
    data: bytes = b''
    is_ext: bool = False
    is_remote: bool = False
    is_fd: bool = False
    brs: bool = False
    channel: int = 0
    send_type: int = SEND_NORMAL
    dlc: int = None
    # Adapter counter, kept only for parity with controlcan.CanFrame; the ZQWL
    # wire format carries no timestamp, so this stays None.
    timestamp: float = None
    # Host wall clock at the moment the frame left the COM port (clock.wall_time()),
    # set by the receive thread.  Copied across when receive() rebuilds the frame as
    # a controlcan.CanFrame - dropping it there silently loses the arrival time.
    received_at: float = None
    direction: str = 'rx'

    def __post_init__(self):
        self.data = bytes(self.data)
        if self.is_fd and self.is_remote:
            raise ZqwlError('CANFD has no remote frames - drop is_remote')
        if self.is_ext and self.id > 0x1FFFFFFF:
            raise ZqwlError('extended id max 0x1FFFFFFF')
        if not self.is_ext and self.id > 0x7FF:
            raise ZqwlError('standard id max 0x7FF')
        if self.dlc is None:
            self.dlc = len(self.data)
        table = FD_DLC if self.is_fd else CAN_DLC
        if self.dlc not in table:
            raise ZqwlError(
                f'dlc {self.dlc} is not valid for '
                f'{"CANFD (use 0-8,12,16,20,24,32,48,64)" if self.is_fd else "CAN (0-8)"}')
        if len(self.data) > self.dlc:
            raise ZqwlError(f'{len(self.data)} data bytes do not fit dlc {self.dlc}')
        if self.is_fd and len(self.data) < self.dlc:
            self.data = self.data + bytes(self.dlc - len(self.data))
        if not 0 <= self.channel <= 7:
            raise ZqwlError(f'channel must be 0..7, got {self.channel}')

    def hex(self) -> str:
        return ' '.join(f'{b:02X}' for b in self.data)


def build_frame(frame: Frame, send_type: int = None) -> bytes:
    """Encode one Frame into its 8 + DLC wire bytes."""
    st = frame.send_type if send_type is None else send_type
    if st not in (SEND_NORMAL, SEND_SINGLE, SEND_SELF, SEND_SELF_SINGLE):
        raise ZqwlError(f'unknown send type {st}')
    info1 = ((frame.channel & 1) << 7) | (frame.dlc & 0x7F)
    info2 = ((st & 3) << 6) | (((frame.channel >> 1) & 3) << 3) \
        | ((1 if frame.is_ext else 0) << 2) | ((1 if frame.is_remote else 0) << 1) \
        | (1 if frame.brs else 0)
    word = frame.id & 0x1FFFFFFF
    if frame.is_fd:
        word |= 0x8000_0000            # BYTE3 bit7 = CANFD frame marker
    return (bytes((DATA_HEAD, info1, info2)) + struct.pack('>I', word)
            + frame.data + bytes((DATA_TAIL,)))


BUS_STATES = {0: 'error-active', 1: 'error warning', 2: 'error passive',
              3: 'bus off (device offline, cannot transmit)'}


def decode_heartbeat(raw: bytes) -> dict:
    """Best-effort decode of the device heartbeat (doc section 2.3).

    The vendor PDF documents the *bit meaning* of the status byte but shows the
    field offsets only as a screenshot, so `raw` is always returned untouched
    and `status_verified` is False: use it as a live hint, and read `raw` when
    diagnosing.  Status byte: bit5 CAN0 open, bit4 CAN1 open, bit3-2 CAN0 bus
    state, bit1-0 CAN1 bus state (bit4-5 shift by two for CAN2/CAN3 status).
    """
    raw = bytes(raw)
    func = raw[1] if len(raw) > 1 else None
    out = {'raw': raw.hex(' ').upper(), 'func': func,
           'four_channel': func == HB_FUNC_4, 'status_verified': False,
           'channels': {}}
    base = 2 if raw[:1] == bytes((DATA_HEAD,)) else 3
    groups = 2 if out['four_channel'] else 1
    for g in range(groups):
        if base + g >= len(raw):
            break
        st = raw[base + g]
        for half in (0, 1):                       # half 0 -> CAN0, 1 -> CAN1
            ch = g * 2 + half
            out['channels'][ch] = {
                'open': bool(st & (0x20 >> half)),      # bit5 CAN0, bit4 CAN1
                'bus_state': BUS_STATES[(st >> (2 * (1 - half))) & 3],
            }
    return out


def parse_frame(buf: bytes) -> tuple:
    """Decode one 5A packet.  Returns (frame, consumed) or (None, skip).

    `skip` is 0 when more bytes are needed and >0 when the leading bytes are
    garbage that must be dropped before the next resynchronisation attempt.
    Heartbeat packets are reported as (dict-with-'raw', consumed) - callers
    distinguish them with `isinstance(obj, dict)`.
    """
    buf = bytes(buf)
    if not buf:
        return None, 0
    if buf[0] != DATA_HEAD:
        nxt = buf.find(bytes((DATA_HEAD,)))
        return None, (len(buf) if nxt < 0 else nxt)
    if len(buf) < 3:
        return None, 0
    info1, info2 = buf[1], buf[2]
    if info1 in (HB_FUNC_12, HB_FUNC_4):          # heartbeat, not a CAN frame
        need = HB_LEN_4 if info1 == HB_FUNC_4 else HB_LEN_12
        if len(buf) < need:
            return None, 0
        return decode_heartbeat(buf[:need]), need
    dlc = info1 & 0x7F
    if dlc not in FD_DLC:
        return None, 1                             # bogus: drop the 0x5A
    total = 8 + dlc
    if len(buf) < total:
        return None, 0
    if buf[total - 1] != DATA_TAIL:
        return None, 1
    word = struct.unpack('>I', buf[3:7])[0]
    is_fd = bool(word & 0x8000_0000)
    channel = (((info2 >> 3) & 3) << 1) | ((info1 >> 7) & 1)
    frame = Frame(id=word & 0x1FFFFFFF,
                  data=buf[7:7 + dlc],
                  is_ext=bool(info2 & 0x04),
                  is_remote=bool(info2 & 0x02),
                  is_fd=is_fd,
                  brs=bool(info2 & 0x01),
                  channel=channel,
                  send_type=(info2 >> 6) & 3,
                  dlc=dlc)
    return frame, total


class PacketReader:
    """Byte-stream deframer: feed() any chunk, get complete packets back.

    Yields ('frame', Frame), ('heartbeat', dict) or ('config', dict).  Unknown
    leading bytes are discarded, which is what makes a partially received
    packet after a reconnect harmless.
    """

    def __init__(self):
        self._buf = bytearray()
        self.dropped = 0

    def feed(self, chunk: bytes) -> list:
        self._buf.extend(chunk)
        out = []
        while True:
            if not self._buf:
                break
            if self._buf[0] == CFG_HEAD[0]:
                if len(self._buf) < CFG_LEN:
                    break
                try:
                    out.append(('config', parse_config(bytes(self._buf[:CFG_LEN]))))
                    del self._buf[:CFG_LEN]
                    continue
                except ZqwlError:
                    del self._buf[0]
                    self.dropped += 1
                    continue
            obj, consumed = parse_frame(bytes(self._buf))
            if consumed == 0:
                if obj is None and len(self._buf) > 4096:
                    del self._buf[0]              # runaway guard
                    self.dropped += 1
                break
            if obj is None:
                del self._buf[:consumed]
                self.dropped += consumed
                continue
            kind = 'heartbeat' if isinstance(obj, dict) else 'frame'
            out.append((kind, obj))
            del self._buf[:consumed]
        return out


# ---------------------------------------------------------------------------
# human-readable helpers
# ---------------------------------------------------------------------------
def ascii_of(data: bytes) -> str:
    """Printable view of a 16-byte parameter payload (device info, serial)."""
    return ''.join(chr(b) if 32 <= b < 127 else '.'
                   for b in bytes(data)).rstrip('.')


def describe_frame(f) -> str:
    """One-line rendering of a zqwl Frame or a controlcan.CanFrame."""
    dlc = getattr(f, 'dlc', None) or len(f.data)
    return (f'{"CANFD" if getattr(f, "is_fd", False) else "CAN"} '
            f'ch{getattr(f, "channel", 0)} '
            f'{"EXT" if f.is_ext else "STD"} '
            f'{f.id:08X} [{dlc}] {f.hex() if hasattr(f, "hex") else bytes(f.data).hex(" ").upper() or "-"}'
            + ('  RTR' if f.is_remote else '')
            + ('  BRS' if getattr(f, 'brs', False) else ''))


# ---------------------------------------------------------------------------
# offline selftest
# ---------------------------------------------------------------------------
def selftest() -> int:
    # --- config packet, byte-exact against the two examples in the PDF -----
    pad13 = '00 ' * 13                      # 16-byte payload = 3 shown + 13 zeros
    pad16 = '00 ' * 16
    doc_set_can0 = ('49 3B 42 57 00 00 45 ' + pad13 + '45 2E').replace(' ', '')
    mine = can_param_payload(0, '250K', data_bitrate='500K')
    assert build_config(FUNC_CAN_PARAM, RW_WRITE, mine).hex().upper() \
        == doc_set_can0, build_config(FUNC_CAN_PARAM, RW_WRITE, mine).hex()
    doc_apply = ('49 3B 44 57 01 00 01 ' + pad13 + '45 2E').replace(' ', '')
    assert build_config(FUNC_SYS_CTRL, RW_WRITE,
                        sys_ctrl_payload(apply=True, enabled=[0])
                        ).hex().upper() == doc_apply
    doc_read_info = ('49 3B 40 52 ' + pad16 + '45 2E').replace(' ', '')
    assert read_config(FUNC_DEVICE_INFO).hex().upper() == doc_read_info
    doc_read_sn = ('49 3B 41 52 ' + pad16 + '45 2E').replace(' ', '')
    assert read_config(FUNC_SERIAL).hex().upper() == doc_read_sn
    pkt = parse_config(build_config(FUNC_FILTER, RW_WRITE,
                                    filter_payload(3, True, 0x18DAF110,
                                                   0x1FFFFFFF)))
    assert pkt['func'] == FUNC_FILTER and pkt['rw'] == RW_WRITE
    assert pkt['data'][0] == 3 and pkt['data'][1] == 1 and pkt['data'][2] == 1
    assert pkt['data'][3:7] == bytes.fromhex('18DAF110')
    for bad in (b'\x00' * CFG_LEN,
                bytes((0x49, 0x3B)) + b'\x00' * 19 + b'\x45\x2A'):
        try:
            parse_config(bad)
            raise AssertionError('bad config packet accepted')
        except ZqwlError:
            pass

    # --- bitrate tables ----------------------------------------------------
    assert arb_code('250K') == 0x4 and data_code('500K') == 0x5
    assert baud_code('250K', '500K') == 0x45          # the PDF's own example
    assert arb_code(1000000) == 0x0 and arb_code('5K') == 0xE
    assert data_code('5M') == 0x0 and data_code('100K') == 0xA
    for wrong in ('33K', 123456):
        try:
            arb_code(wrong)
            raise AssertionError('non-preset bitrate accepted')
        except ZqwlError:
            pass
    cb = solve_custom_baud('500K')
    assert CANFD_CLK_HZ // (cb.tq * cb.brp) == 500_000, str(cb)
    assert 0.75 <= cb.sample_point <= 0.9375, str(cb)
    assert cb.sjw <= SJW_MAX and cb.tseg1 <= TSEG1_MAX and cb.tseg2 <= TSEG2_MAX
    try:
        solve_custom_baud('123K')
        raise AssertionError('unsynthesizable bitrate accepted')
    except ZqwlError:
        pass
    # --- frame codec -------------------------------------------------------
    f = Frame(id=0x123, data=b'\x11\x22\x33\x44')
    raw = build_frame(f)
    assert raw[0] == DATA_HEAD and raw[-1] == DATA_TAIL and len(raw) == 12
    back, used = parse_frame(raw)
    assert used == len(raw) and (back.id, back.data, back.channel) == \
        (0x123, b'\x11\x22\x33\x44', 0)
    fd_f = Frame(id=0x18DB33F1, data=bytes(range(64)), is_ext=True, is_fd=True,
                 brs=True, channel=3)
    raw = build_frame(fd_f)
    assert len(raw) == 8 + 64
    back, used = parse_frame(raw)
    assert back.is_fd and back.brs and back.is_ext and back.channel == 3
    assert back.id == 0x18DB33F1 and back.data == bytes(range(64))
    rtr, _ = parse_frame(build_frame(Frame(id=0x100, data=b'', is_remote=True)))
    assert rtr.is_remote and rtr.dlc == 0
    for bad in (dict(id=0x800, data=b''), dict(id=0x100, data=bytes(9)),
                dict(id=0x100, data=bytes(11), is_fd=True),
                dict(id=0x100, data=b'', is_fd=True, is_remote=True),
                dict(id=0x100, data=b'\x01', channel=8)):
        try:
            Frame(**bad)
            raise AssertionError(f'invalid frame accepted: {bad}')
        except ZqwlError:
            pass
    padded = Frame(id=0x100, data=b'\xAA', is_fd=True, dlc=12)
    assert len(padded.data) == 12 and padded.data[1] == 0

    # --- stream deframing / resynchronisation ------------------------------
    rdr = PacketReader()
    hb = bytes((DATA_HEAD, HB_FUNC_12)) + bytes(15)
    got = rdr.feed(b'\x00\xff' + build_frame(f) + hb + build_frame(fd_f)[:6])
    assert [k for k, _ in got] == ['frame', 'heartbeat'], got
    assert rdr.dropped == 2, rdr.dropped
    got2 = rdr.feed(build_frame(fd_f)[6:])
    assert [k for k, _ in got2] == ['frame'] and got2[0][1].data == bytes(range(64))
    cfg = rdr.feed(build_config(FUNC_DEVICE_INFO, RW_READ, b'ZQWL-UCANFD-200C'))
    assert cfg[0][0] == 'config' and cfg[0][1]['func'] == FUNC_DEVICE_INFO
    assert ascii_of(b'ZQWL-UCANFD-200C') == 'ZQWL-UCANFD-200C'
    hbi = decode_heartbeat(bytes((DATA_HEAD, HB_FUNC_12, 0x30)) + bytes(14))
    assert hbi['channels'][0]['open'] and hbi['channels'][1]['open']
    assert hbi['channels'][0]['bus_state'] == 'error-active'
    off = decode_heartbeat(bytes((DATA_HEAD, HB_FUNC_12, 0x3C)) + bytes(14))
    assert off['channels'][0]['bus_state'].startswith('bus off')
    assert describe_frame(fd_f).startswith('CANFD ch3 EXT 18DB33F1 [64]')
    print('zqwl_protocol selftest PASS (config packets byte-exact vs the PDF '
          'examples, bitrate tables, custom-baud solver, CAN/CANFD frame '
          'codec, deframer resync, heartbeat decode)')
    return 0


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description='ZQWL protocol codec selftest')
    ap.add_argument('cmd', choices=['selftest'])
    ap.parse_args()
    return selftest()


if __name__ == '__main__':
    import sys
    sys.exit(main())







