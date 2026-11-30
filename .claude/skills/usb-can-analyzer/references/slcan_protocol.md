# slcan protocol as implemented by CANable 2.0 firmware

Source of truth: the firmware sources of
[normaldotcom/canable2-fw](https://github.com/normaldotcom/canable2-fw)
(`src/slcan.c`, `src/can.c`, `src/error.c`) plus measurements taken on the
board attached to this machine.  Implemented by
`scripts/canable_protocol.py` (pure codec, unit-tested) and
`scripts/canable_device.py` (port + receive thread).  Nothing here uses
`ControlCAN.dll` and nothing here uses python-can.

Everything marked **measured** below was run against the real device on
2026-11-26 with `canable.py`; everything else is quoted from the firmware
source.  Anything not covered by either is marked as unverified.

## The device

| | |
|---|---|
| Board | CANable 2.0 (STM32G431CB, single FDCAN peripheral wired to PB8/PB9) |
| Firmware | normaldotcom/canable2-fw, slcan dialect |
| USB identity | `VID_16D0&PID_117E`, S/N `207830905330` |
| Windows name | `CANable2 <git-sha> github.com/normaldotcom/canable2.git` under *Ports (COM & LPT)* |
| Firmware `V` | **measured**: `16e7497-dirty github.com/normaldotcom/canable2.git` |
| Channels | **1** - the driver reports `channels() == 1` and rejects `--channel 1` |
| CANFD | yes, `FDCAN_FRAME_FD_BRS`; data phase 2M (default) or 5M |
| Transport | USB CDC (usbser.sys) - a plain COM port, 8N1, baud rate ignored |

A CANable that enumerates as a *USB device* but shows **no** COM port is
running candleLight or cantact firmware.  Those speak a different protocol;
this backend does not support them (`--backend canable` will simply find
nothing).

## Getting on the wire

One command or one frame per line, terminated by **CR** (`\r`, 0x0D).  The
firmware strips the terminator itself; sending `\n` instead of `\r` leaves the
`\n` inside the command and the line is never executed.

The CDC link is virtual, so the configured baud rate is cosmetic - the driver
passes 115200 and python-can passes whatever you give it; neither matters.

## Commands

| Command | Effect | Answers? | Notes |
|---|---|---|---|
| `O` | open: configure + start the FDCAN peripheral, `bus_state = ON_BUS` | no | settings are latched here |
| `C` | close: stop the peripheral, `bus_state = OFF_BUS` | no | required before M/A/S/Y changes |
| `S0`..`S9` | arbitration bitrate | no | see the table below |
| `Y2` / `Y5` | CANFD data-phase bitrate 2M / 5M | no | `Y2` is the default after `can_init()` |
| `M0` / `M1` | normal / **silent** (`FDCAN_MODE_BUS_MONITORING`) | no | ignored while `ON_BUS` |
| `A0` / `A1` | auto-retransmission off / on | no | ignored while `ON_BUS` |
| `V` | firmware id | **yes** | `GIT_VERSION " " GIT_REMOTE "\r"` |
| `E` | error register | **yes** | **no trailing CR** - see quirks |
| `X` | reserved for firmware update | no | `#warning "TODO"` in the source |
| anything else | - | no | `default: return -1`, silently |

**Measured**: `V` and `E` are the only commands that produced any bytes on the
wire.  `N`, `?`, `v` and `Z` produced nothing at all, so never wait for an
answer from a command that is not `V` or `E` - the driver's `raw()` returns an
empty list instead of hanging.

### Arbitration bitrates (`S<n>`), from `can_set_bitrate()`

| Code | bit/s | `prescaler` | Code | bit/s | `prescaler` |
|---|---|---|---|---|---|
| `S0` | 10 000 | 1000 | `S5` | 250 000 | 40 |
| `S1` | 20 000 | 500 | `S6` | 500 000 | 20 |
| `S2` | 50 000 | 200 | `S7` | 750 000 | 7 |
| `S9` | 83 300 | 120 | `S8` | 1 000 000 | 10 |
| `S3` | 100 000 | 100 | `S4` | 125 000 | 80 |

Bit timing is fixed at `NominalTimeSeg1 = 14`, `NominalTimeSeg2 = 2`,
`NominalSyncJumpWidth = 1`, so the sample point is 15/17 ≈ 88 % at every rate.
`S7` (750 k) carries this comment in the firmware: `// THIS IS VERY
INACCURATE!!! FIXME` - the prescaler cannot divide evenly.  Use 500 k or 1 M.
There is **no** custom-bitrate command: `--custom-baud` is rejected on this
backend with an explanation.

## Frame lines

The first character carries both the frame kind and the id width (upper case =
29-bit extended id).  The character after the id is the length: **decimal** for
classic frames, **hex** (`0`-`F`) for CANFD frames.

| Send | Meaning | Length digit |
|---|---|---|
| `tIIILDD..` | classic data, 11-bit id | decimal `0`-`8` |
| `TIIIIIIIILDD..` | classic data, 29-bit id | decimal `0`-`8` |
| `rIIIL` / `RIIIIIIIIL` | remote frame, no data field | requested dlc |
| `d...` / `D...` | CANFD, BRS off | hex `0`-`F` |
| `b...` / `B...` | CANFD, BRS on | hex `0`-`F` |

CANFD length codes (`hal_dlc_code_to_bytes()`): `0`-`8` are 0-8 bytes, then
`9`=12, `A`=16, `B`=20, `C`=24, `D`=32, `E`=48, `F`=64.  `canable_protocol.py`
keeps those two tables as `FD_LEN_TO_DLC` / `FD_DLC_TO_LEN` and refuses any
other length, so `--fd --data` with 11 bytes fails here instead of producing a
frame the controller would reject.

Received frames come back in the same format (the firmware builds them in
`slcan_parse_frame()`), which is why encode and decode share one table pair and
one test vector set.

Byte-exact examples - what `canable.py send` puts on the wire (asserted by the
selftest, and measured on the board):

```
t123411223344\r                       id 0x123  data 11 22 33 44
t7FF0\r                               id 0x7FF  no data
r1230\r                               remote request, id 0x123
B18DAF11090102030405060708090A0B0C\r   FD+BRS, ext id, 12 bytes (code 9)
d123F<128 hex>\r                      FD, std id, 64 bytes (code F)
```

## Firmware quirks this driver exists to handle

1. **Only `V` and `E` answer.**  Everything else is fire-and-forget, so the
   driver never blocks waiting for a command reply; `open()` proves the port
   is alive with `V` and everything else is trusted.
2. **`E` has no trailing CR.**  Measured: `CANable Error Register: 0` with no
   terminator.  A strict line reader would hold that text forever and then
   glue it onto the front of the next frame; `LineReader` therefore emits
   buffered text as soon as it cannot be the start of a frame (frame lines
   start with `tTrRdDbB`).
3. **`E` is not the CAN error counters.**  It prints `error_reg()` from
   `error.c` - a sticky bitmask of internal asserts since boot
   (`ERR_CAN_TXFAIL`, `ERR_FULLBUF_CANTX`, ...), cleared only by replugging
   the board.  `0` means "the firmware has not complained", not "the last
   frame was ACKed".
4. **Configuration is ignored while the channel is open.**
   `can_set_silent()` and `can_set_autoretransmit()` both begin with
   `if (bus_state == ON_BUS) return;`, and `can_enable()` copies
   `can_autoretransmit` / the silent mode into the peripheral init struct when
   `O` runs.  So the only order that works is `C`, `M<n>`, `A<n>`, `S<n>`,
   [`Y<n>`], `O` - which is exactly what `init_channel()` sends and what the
   selftest asserts.
5. **No transmit acknowledgement of any kind.**  `can_tx()` only appends to a
   ring buffer; `can_process()` pushes it into the FDCAN TX FIFO and asserts
   `ERR_CAN_TXFAIL` only if that push fails.  A frame nobody ACKs retries
   forever with `A1` and is dropped after one attempt with `A0` - in both
   cases the host sees nothing.
6. **No loopback / self-test mode.**  Neither `canbus.py loopback` nor any
   other wiring-free selftest can pass on this adapter, so the command
   refuses instead of printing a fake PASS.
7. **`// FIXME: Pressing enter repeats the previous TX`** is a comment in
   `slcan.c`: an empty line makes the firmware re-send the last frame.  The
   driver never writes a bare CR, and `canable.py raw` strips its argument -
   do not "ping" this device with an empty command.
8. **Unknown commands are silently `-1`.**  No NAK, no text, nothing.  If a
   command "does nothing", assume it was not implemented before assuming the
   bus is broken.

## Cross-checking with python-can

python-can's `slcan` interface drives the same firmware and is a good second
opinion, but it is *not* used by this skill (only by
`example/CANable2/pythoncan_crosscheck.py`):

```python
import can
bus = can.Bus(interface='slcan', channel='COM5', bitrate=500_000,
              data_bitrate=2_000_000, fd=True)
```

Its tables agree with the ones above (`_BITRATES` 10k-1M plus 83.3k,
`_DATA_BITRATES` `{2_000_000: 'Y2', 5_000_000: 'Y5'}`) and its reader parses
`t/T/r/R` and `d/D/b/B`.

**Measured 2026-11-26** with python-can 4.6.1 + pyserial 3.5 on the same board
and the same frame (`example/CANable2/pythoncan_crosscheck.py --port COM5`):
`can.Bus(interface='slcan', channel='COM5', bitrate=500000)` opens and
transmits, so the backend works. What it puts on the wire differs:

```
ours        V, C, M0, A1, S6, O, t123411223344, E
python-can  C, S6, <bare CR>, O, O, t123411223344, V, C
```

* `get_version()` returns `(None, None)`: it waits for a line starting with
  `"V"`, but this firmware answers with the bare git string, so it always times
  out. This driver's `_ask('V')` reads whatever arrives.
* It writes a **bare CR** whenever no data bitrate is set. Combined with the
  firmware's `// FIXME: Pressing enter repeats the previous TX`, that empty line
  can make the board retransmit the last frame. This driver never writes one.
* It opens the channel **twice** (once from its bitrate setup, once from
  `open_all_channels()`), which the firmware tolerates because `O` while already
  `ON_BUS` is a no-op.
* It never sends `M<n>` or `A<n>`, so the board keeps whatever silent mode and
  retransmit setting the previous program left behind - and python-can cannot
  do silent monitoring or single-shot on this board at all.
* In the receive path, a frame that arrives right after the CR-less `E` answer
  is **lost**: python-can glues `CANable Error Register: 0` onto the front of
  `t123411223344`, matches no frame type, and drops the line. `LineReader`
  splits such a segment and reports the text *and* the frame.
* It derives the CANFD length from `msg.dlc`, so a caller who sets `dlc=11`
  (not a legal FD length) gets a frame the firmware rejects; this driver
  refuses it earlier, with a message.

Run `python example/CANable2/pythoncan_crosscheck.py --port COM5` to send the
same frames through both drivers and print a verdict table per case.


## Verification record (2026-11-26, COM5, firmware 16e7497-dirty)

Measured with this driver, nothing else attached to the bus:

| Check | Result |
|---|---|
| `candev.py detect` | `[canable] CANable 2.0 (slcan firmware) - 1 channel(s), CAN+CANFD, port COM5, S/N 207830905330` |
| `canable.py raw V` | `16e7497-dirty github.com/normaldotcom/canable2.git` |
| `canable.py raw E` | `CANable Error Register: 0` (no CR) |
| `canable.py raw N` / `?` | no answer |
| `canable.py status --bitrate 500K` | `CAN0 on-bus @ 500K`, error register 0 |
| `canable.py send --id 0x123 --data 11223344` | `tx 1 frame: t123411223344` |
| `canable.py send --fd --data-bitrate 2M --ext --brs` | `tx 1 frame: B18DAF11090102030405060708090A0B0C` |
| `canable.py monitor --duration 3` | `done, 0 frame(s)` (idle bus) |
| `canbus.py loopback --backend canable` | refused with an explanation, exit 1 |
| `canbus.py info --backend canable` | `1 channel(s), CAN+CANFD, port COM5`, version from `V` |
| `canbus.py monitor --backend canable --duration 2` | `mode=listen_only` -> `M1` written while closed, `done, 0 frame(s)` |
| `canbus.py send --backend canable --id 0x123 --data 11223344` | `tx #0 ... -> ok`, exit 0 |
| `canbus.py send --backend canable ... --send-type single` | `tx #0 ... -> ok` (writes `C, A0, O` then the frame) |
| `uds.py obd --backend canable --pid 0x0c` | `ERROR: no response before timeout` - correct, no ECU attached; the request went out |
| `example/CANable2/canable_raw_demo.py --print-packets` | byte-identical to `canable_protocol.py` |
| `example/CANable2/canable_raw_demo.py --port COM5 --info` | `V` + `E` only; no configuration written |
| `example/CANable2/canable_api_demo.py --all --tx --fd` | all sections pass, `CANDEV_FAKE_CANABLE=1` too |
| `example/CANable2/pythoncan_crosscheck.py` | offline: all codec cases agree, reader differential as documented; live on COM5: both drivers transmit, byte sequences differ as documented above |


**Not proven by that list, and deliberately not claimed:** that a transmitted
frame reaches the wire (no second node was attached to ACK it, and the
firmware reports nothing), and that reception works on real traffic.  To close
both gaps, cross-connect the CANable with a second adapter - e.g. a ZQWL stick
- and run the pair from `example/CANable2/README.md`:

```
# node A                                       # node B
canbus.py monitor --backend canable \          canbus.py send --backend zqwl --port COM7 \
    --port COM5 --bitrate 500K                     --bitrate 500K --id 0x123 --data 1122
```

Termination (120 ohm at both ends) is required; an unterminated bus produces
exactly the same silent "0 frames" as a dead adapter, which is the single most
common false alarm on this backend.


