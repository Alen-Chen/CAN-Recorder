# ZQWL USB-CAN(FD) serial protocol

Source of truth: the vendor's `ZQWL-USBCANFD二次开发通讯协议_V1.05.pdf` plus
`ZQWL-USB-CANFD-Tool 使用手册V1.0.4.pdf` - vendor documents, not shipped in
this repo. Implemented by
`scripts/zqwl_protocol.py` (pure codec, unit-tested) and
`scripts/zqwl_device.py` (port + threads). Nothing here uses `ControlCAN.dll`.

Models covered: ZQWL-UCANFD-100C/100E/200C/200U/400U and
ZQWL-UCAN-101C/101E/201C/201U/401U.

## Getting on the wire

The adapter enumerates as a USB CDC **virtual COM port** (8N1), not as a
ControlCAN device. USB **VID 0x3562**; the PID decides the model:

| PID | Model | Channels | CANFD |
|---|---|---|---|
| 0x0100 | ZQWL-UCANFD-2xx | 2 | yes |
| 0x0101 | ZQWL-UCANFD-1xx | 1 | yes |
| 0x0102 | ZQWL-UCAN-2xx | 2 | no |
| 0x0103 | ZQWL-UCAN-1xx | 1 | no |
| 0x0104 | ZQWL-UCAN-4xx | 4 | no |
| 0x0105 | ZQWL-UCANFD-4xx | 4 | yes |

`zqwl.py list` (or `candev.detect()`) enumerates them. Windows binds
`usbser.sys` to the CDC device on current builds; if Device Manager shows an
unknown device instead of a COM port, install the vendor CDC driver
(`usbser.inf` / `usbser.sys`) from the vendor's download page. Close
**ZQWL-USB-CANFD-Tool** before running: Windows lets only one process hold the
COM port.

Serial baud is irrelevant to CAN timing — it is the USB-CDC pipe speed.
Default `2_000_000`; the device auto-matches anything from 9600 to 48M, so
`--serial-baud` almost never needs changing.

## Configuration packet — fixed 22 bytes

```
49 3B | func | rw | 16 data bytes | 45 2E
```

`rw` = `0x52` read, `0x57` write. Function codes:

| func | meaning | notes |
|---|---|---|
| 0x40 | device info | read only; carries the channel count and CANFD capability |
| 0x41 | serial number | read only |
| 0x42 | CAN channel parameters | bitrate, CANFD mode, sample-point registers |
| 0x43 | hardware filter | 14 groups; payload layout published only as a screenshot |
| 0x44 | system control | apply settings, MCU reset, per-channel enable switches |

Reads are answered with the same 22-byte shape; writes usually are not echoed,
which is why `zqwl.py raw` warns instead of failing silently.

## Bitrates

One byte in the 0x42 payload: **high nibble = arbitration phase, low nibble =
CANFD data phase.**

Arbitration (CAN): 1M 800k 500k 400k 250k 200k 125k 100k 50k 40k 25k 20k 15k
10k 5k → codes `0x0..0xE`.
CANFD data phase: 5M 4M 2M 1M 800k 500k 400k 250k 200k 125k 100k → codes
`0x0..0xA`.

Anything outside those presets needs `--custom-baud`, which solves the
controller registers from the 60 MHz clock:

```
Baud = 60 MHz / (SJW+1 + TSEG1+1 + TSEG2+1) / BRP
SMP  = (SJW+1 + TSEG1+1) / (SJW+1 + TSEG1+1 + TSEG2+1)
```

Limits: SJW ≤ 3, TSEG1 ≤ 15, TSEG2 ≤ 7, BRP ≤ 1024. `solve_custom_baud()`
picks the combination closest to the target sample point (~87.5 %) and raises
`ZqwlError` when the target is unreachable.

## CAN(FD) frame — 8 + DLC bytes

```
5A | info1 | info2 | ID[4] | data[DLC] | A5
```

* `info1 = (channel & 1) << 7 | DLC`; `0xFF` / `0xFE` in that byte mark a
  heartbeat instead of a frame.
* `info2 = send_type << 6 | (channel >> 1) << 3 | ext << 2 | remote << 1 | brs`
* Channel is 3 bits spread over three places: BYTE2 bit4, BYTE2 bit3,
  BYTE1 bit7 (msb → lsb). That is why a 4-channel model needs all of them.
* `ID[4]` is big endian; bit31 of that word selects CAN (0) vs CANFD (1).
* Valid DLC: 0–8, 12, 16, 20, 24, 32, 48, 64. CANFD has no remote frame.

Send types (BYTE2 bits 7-6): `0` normal, `1` single-shot, `2` self-transmit-
self-receive, `3` single-shot self-receive. Types 2/3 are the wiring-free
loopback and are what `canbus.py loopback` uses on this backend.

The deframer resynchronises on `5A` after garbage, so a torn read never
corrupts the next frame.

## Heartbeat

While at least one channel is enabled the device pushes a heartbeat (17 bytes
for 1/2-channel models, 32 for 4-channel) carrying, per channel, whether the
channel switch is open and the bus state (error-active / error-passive /
bus-off). `dev.heartbeat()` / `dev.bus_state()` expose it; `zqwl.py status`
prints it.

**This is the only ACK feedback.** `transmit()` returns how many bytes reached
the device, not whether the bus accepted them — a frame that nobody
acknowledges shows up as a bus-off / error-passive heartbeat, not as a return
code. That is the ZQWL counterpart of `VCI_Transmit` returning 0.

## Device API (same surface as `controlcan.USBCAN`)

`open` / `close`, `init_channel(ch, bitrate, mode, data_bitrate, fd,
custom_baud)`, `start`, `stop`, `reset`, `reset_device`, `save_parameters`,
`set_id_filter`, `enable_hw_filters`, `transmit`, `receive`, `get_receive_num`,
`clear_buffer`, `heartbeat`, `bus_state`, `read_board_info`, `channels`,
plus `backend`, `vendor`, `is_canfd_capable`. `receive()` returns the shared
`controlcan.CanFrame` type, which is what lets one CLI drive both families.

## Pitfalls

1. **No silent / listen-only mode.** The channel still ACKs frames it hears.
   `mode='listen_only'` is accepted (and warns) because nothing is transmitted
   until `transmit()`; it is not a bus-tap.
2. **Filters are software by default.** The 14 hardware filter groups (func
   0x43) work, but their byte layout is published only as a screenshot, so
   `set_id_filter()` filters in Python. Use `enable_hw_filters()` only after
   verifying the layout on the bench.
3. **No heartbeat before a channel is opened** — `status` on a cold device
   times out by design; `start()` first.
4. **Classic-CAN PIDs reject `--fd`** with an explanatory error instead of
   silently truncating to 8 bytes.
5. **`reset()` = close + reopen the channel switch**; `reset_device()` resets
   the MCU and requires re-init of every channel.
6. **`save_parameters()` writes flash** — parameters then survive a power
   cycle. Only call it when that is what the user asked for.
7. **pyserial is optional.** Without it, port discovery reads the Windows
   registry and I/O uses the built-in ctypes COM driver (`--io win32`).
