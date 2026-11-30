# Diagnostics and heavy-duty protocols on this adapter

## ISO15765-2 (CAN transport layer, doc/17)

Every ISO15765 frame is an 8-byte CAN payload whose first byte carries the
frame type in the high nibble:

| Frame | First byte | Carries |
|---|---|---|
| Single Frame (SF) | `0x0L` (L = 1..7 payload bytes) | whole message, padded to 8 with 0xCC/0x00 |
| First Frame (FF) | `0x1NN` (NN = 12-bit total length) | first 6 payload bytes |
| Consecutive Frame (CF) | `0x2SS` (SS = sequence 0..F, wraps) | next 7 payload bytes |
| Flow Control (FC) | `0x3F` | F = 0 CTS / 1 wait-overflow / 2 abort; byte1 = BS, byte2 = STmin |

- Block Size `BS`: number of CFs to send before a new FC is required
  (`0` = send all CFs, no further FC).
- STmin byte: `0x00-0x7F` = milliseconds, `0xF1-0xF9` = 100..900 microseconds,
  `0xFA-0xFF` = 1..255 ms. Values above `0x7F` must not be treated as ms.
- The receiver of a multi-frame message sends the FC; the sender waits for it.
- Timeout: P2 (response) is typically 50 ms for the first response, but a
  server may answer `0x7F <sid> 0x78` (responsePending) and then take much
  longer — keep waiting, do not retransmit.

OBD-II identifier pairs (11-bit): request `0x7DF` functional broadcast, or
`0x7E0` physical (ECU answers on `0x7E8`); other common pairs are 0x7E1/0x7E9,
0x7E6/0x7EE, 0x7F1/0x7F9, 0x7FA/0x7FD. Extended-frame functional broadcast for
J1939-based diagnostics is `0x18DB33F1` (PGN 0xDB33, source 0xF1).

OBD-II modes: `01` current data, `02` freeze frame, `03` stored DTCs,
`04` clear DTCs, `05` O2 sensor tests, `06` on-board monitors, `07` pending
DTCs, `08` control, `09` vehicle information, `0A` evap DTCs, `0B` pending O2,
`0C` engine misfires. Positive response id = request + `0x40`.

DTC encoding (J2012, 2 bytes each, big-endian bit order inside the 16-bit code):
bits 15-14 letter (00 P, 01 C, 10 B, 11 U), bits 13-12 first digit,
bits 11-8 second digit, bits 7-0 remaining two hex digits.
Example: `03 01` = P0301, `41 00` = C0100, `92 34` = B1234, `C1 00` = U0100.
A `00 00` pair is padding, not a fault code.

## UDS (ISO14229) services commonly used over ISO15765-2

| SID | Service |
|---|---|
| 0x10 | diagnostic session control (01 default, 02 programming, 03 extended) |
| 0x11 | ECU reset |
| 0x22 | read data by identifier (e.g. `22 F1 90` = VIN) |
| 0x2E | write data by identifier |
| 0x3E | tester present (keep-alive, `3E 00`) |
| 0x27 | security access (request seed / send key) |
| 0x85 | control DTC setting |
| 0x19 | read DTC information |
| 0x31 | routine control |
| 0x34/0x36/0x37 | request/download/exit transfer |

Negative response: `7F <SID> <NRC>`. Frequent NRCs: `10` generalReject,
`11` serviceNotSupported, `12` subFunctionNotSupported, `13` incorrect length,
`21` busy, `22` conditionsNotCorrect, `24` requestSequenceError,
`31` requestOutOfRange, `33` securityAccessDenied, `35` invalidKey,
`36` exceedNumberOfAttempts, `78` responsePending, `7E`/`7F` not in this session.

## J1939 (SAE J1939-21 / -71, doc/15 and doc/16)

29-bit identifier split:

```
bits 28-26 priority (0-7, lower = higher urgency; 6 is the default class)
bit  25    EDP (extended data page, usually 0)
bit  24    DP  (data page)
bits 23-16 PF  (PDU format)
bits 15-8  PS  (PDU specific)
bits 7-0   SA  (source address, 0x00-0xFF, 0xFE = null, 0xFF = broadcast)
```

- **PDU1** (`PF < 240`): `PS` is the **destination** address, so it is *not*
  part of the PGN: `PGN = (DP << 8) | (PF << 8)`.
- **PDU2** (`PF >= 240`): `PS` is the group extension and *is* part of the PGN:
  `PGN = (DP << 8) | (PF << 8) | PS`.
- Verified PGNs from the vendor's J1939-71 copy: 61444 `0xF004` **EEC1**
  (priority 3, PF 240, PS 4), 61440 `0xF000` ERC1 (priority 6),
  61445 `0xF005` ETC2, 61446 `0xF006` EAC1, plus 61952 `0xF200` EEC2.
- Worked example: id `0x0CF0041A` → priority 3, PF 240, PS 4, SA `0x1A`
  → PGN 61444 EEC1.
- EEC1 payload (8 bytes): byte1 torque mode (SPN 2474, 2 bits),
  byte2 actual % torque (SPN 512, 1 %/bit, offset -125),
  byte3 driver-demand % torque (SPN 521, same scaling),
  byte4-5 engine speed (SPN 190, **0.125 rpm per bit**, little endian),
  byte6 actual % torque high accuracy (SPN 1706, 0.05 %/bit).
- Multi-frame transport: TP.CM PGN 60416 `0xEC00`, TP.DT PGN 60415 `0xEB00`.
  TP.CM byte0 control byte: 0 RTS, 1 CTS, 2 EOM_ACK, 3 abort, **32 BAM**
  (broadcast, no CTS). Bytes 1-2 = message size (little endian),
  bytes 6-7 = the PGN being transported. TP.DT byte0 = sequence number
  starting at 1, bytes 1-7 = payload; the last frame is zero padded.
  BAM frames must be at least 10 ms apart.
