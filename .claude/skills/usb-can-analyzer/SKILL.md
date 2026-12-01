---
name: usb-can-analyzer
description: "Drive and diagnose a USB-CAN adapter on Windows - either a ZLG/CarThink ControlCAN box (USBCAN-2A/2C/CANalyst-II through ControlCAN.dll), a ZQWL-UCAN/UCANFD stick (through its virtual COM port, including CANFD up to 8 Mbit), or a CANable 2.0 running slcan firmware (Lawicel-style ASCII lines over a virtual COM port, CAN + CANFD). Open the device, monitor or send raw CAN and CANFD frames, run UDS/OBD-II diagnostics, decode J1939, and translate frames through a DBC file. Use when the user mentions USBCAN, ControlCAN.dll, CANalyzer-style USB CAN hardware, ZQWL, CANable, slcan, Lawicel, CANFD/CAN-FD, CAN bus traffic, OBD-II/UDS/DTC, J1939/PGN/SPN, or DBC signal decoding."
---

# USB-CAN Analyzer (ControlCAN / USBCAN-2A + ZQWL + CANable)

Three adapter families are supported, and the scripts pick the right one for you:

| Family | Driver | Channels | Frames |
|---|---|---|---|
| CANalyst-II / USBCAN-2A / 2C / 2E-U | `ControlCAN.dll` via `ctypes` (device type 4) | 2 | classic CAN 11/29-bit, <=8 bytes |
| ZQWL-UCAN / ZQWL-UCANFD (USB VID `0x3562`) | its USB CDC virtual COM port | 1 or 2 | classic CAN **+ CANFD** (<=64 bytes, separate data-phase bitrate) |
| CANable 2.0 with slcan firmware (USB VID `0x16D0`) | its USB CDC virtual COM port, ASCII slcan lines | 1 | classic CAN **+ CANFD** (<=64 bytes, data rate 2M or 5M) |

`scripts/candev.py` is the adapter layer: it probes all three families, opens the
one that is plugged in, and gives every CLI one device API. Application code never
mentions the DLL or a COM port.

```bash
$PY $S/candev.py detect     # what is attached (all three families) + fixes if nothing
$PY $S/candev.py info       # board info of the auto-selected adapter
```

When more than one family is attached at once the scripts refuse to guess and ask
for `--backend canalyst|zqwl|canable` (plus `--port COM7` / `--dev-index N`).
Family-only extras live in `zqwl.py` (device-info blocks, heartbeat bus state, raw
config packets) and `canable.py` (raw slcan commands, version, error register).


## Before touching real hardware

Run the offline self-tests first; they need no adapter and no bus wiring:

```bash
PY=.venv/Scripts/python.exe          # Windows; DLL is 64-bit -> use 64-bit Python
S=.claude/skills/usb-can-analyzer/scripts
$PY $S/candev.py selftest            # everything below + adapter selection logic
$PY $S/clock.py selftest             # wall-clock conversion + sub-microsecond steps
$PY $S/controlcan.py selftest        # struct sizes and baud table; DLL check needs vendor DLL
$PY $S/zqwl_protocol.py selftest     # config packets byte-exact vs the PDF, frame codec
$PY $S/zqwl_device.py selftest       # init/start, CAN + CANFD loopback vs a fake port
$PY $S/comport.py selftest           # COM-port discovery in every pyserial identity shape
$PY $S/canable_protocol.py selftest  # slcan lines byte-exact both ways, deframer
$PY $S/canable_device.py selftest    # C-M-A-S-Y-O ordering, CAN + CANFD vs a fake firmware
$PY $S/canable.py selftest           # argument parsing, payload guards
$PY $S/canbus.py selftest            # argument parsing + loopback refusal on canable
$PY $S/uds.py selftest               # ISO15765-2 framing (SF/FF/CF/FC), DTC decode
$PY $S/j1939.py selftest             # 29-bit id split, EEC1 decode, BAM reassembly
$PY $S/dbc_monitor.py selftest       # DBC load (incl. GBK) + encode/decode round trip
```

`candev.py selftest` runs the whole stack, so it is the one command to cite
when claiming the install is healthy. To include the ControlCAN load check,
obtain the vendor's 64-bit DLL and set `CONTROLCAN_DLL` to its path; the DLL is
not distributed in this repository.

With the adapter plugged in, prove the device works before blaming the bus:

```bash
$PY $S/candev.py detect              # which family is attached (or what is missing)
$PY $S/canbus.py info                # board list, serial, firmware / device info
$PY $S/canbus.py loopback --bitrate 125K --channel 0   # self-test mode, no wiring
$PY $S/zqwl.py status --port COM7    # ZQWL: per-channel bus state from the heartbeat
$PY $S/canable.py status --port COM5 # CANable: version, config, error register
```

`loopback` uses adapter self-transmit-self-receive (`Mode=2` on ControlCAN,
send type 2 on ZQWL): the frame never leaves the box, so a PASS means
driver/DLL/device are healthy and a later failure is a wiring, termination,
bitrate or node problem. **The slcan firmware has no such mode** -
`loopback --backend canable` refuses and tells you to cross-connect a second
node rather than printing a false PASS.


## Choosing a tool

| Task | Command |
|---|---|
| What is plugged in | `candev.py detect` |
| List adapters, firmware/serial | `canbus.py info` |
| Watch raw traffic | `canbus.py monitor --bitrate 500K --channel 0` |
| Log to file | `canbus.py monitor --csv log.csv --duration 30` (`ts` = host clock at arrival, `adapter_ts` = the adapter's own counter) |
| Send one / periodic frames | `canbus.py send --id 0x123 --data 11223344` |
| Send a CANFD frame (ZQWL/CANable) | `canbus.py send --fd --data-bitrate 2M --id 0x123 --data AA..(<=64B)` |
| Force an adapter | `canbus.py monitor --backend zqwl --port COM7` / `--backend canable --port COM5` / `--backend canalyst --dev-index 1` |
| Prove the adapter works | `canbus.py loopback` (not on CANable - no self-test mode) |
| Readiness / self-test mode | `canbus.py monitor --mode listen_only` (default) |
| Emissions / UDS diagnostics | `uds.py obd --dtc --bitrate 500K`, `uds.py service 0x22 0xF1 0x90` |
| Trucks / heavy duty (29-bit) | `j1939.py monitor --bitrate 250K`, `j1939.py decode 0x0CF0041A ...` |
| Human-readable signal values | `dbc_monitor.py monitor msg.dbc --bitrate 500K` |
| Build a frame from signals | `dbc_monitor.py encode msg.dbc MsgName --set Sig=1` |
| ZQWL inventory / device info | `zqwl.py list`, `zqwl.py info --port COM7` |
| ZQWL bus state | `zqwl.py status --port COM7 --bitrate 500K` |
| ZQWL raw config packet | `zqwl.py raw 49 3B 40 52 ... --port COM7` |
| CANable inventory / firmware | `canable.py list`, `canable.py info --port COM5` |
| CANable true bus tap (`M1`) | `canable.py monitor --port COM5 --bitrate 500K` |
| CANable raw slcan command | `canable.py raw V --port COM5`, `canable.py raw E --port COM5` |


## Rules that prevent silent failures

1. **Detect before you decide.** Run `candev.py detect` first. It names the
   family, channel count, CANFD capability and the port/DevIndex, and it
   prints the actual fix (missing DLL, driver, vendor GUI holding the port)
   when nothing is found. Never guess a backend when both are attached — the
   scripts refuse, and they should.
2. **Bitrate must match the bus.** Unsupported values are rejected; the
   ControlCAN adapter cannot go below 20 kbps, ZQWL presets stop at 5 kbps
   (use `--custom-baud` beyond the tables), and the CANable accepts only its
   `S0..S8`/`S9` presets (10 k, 20 k, 50 k, 100 k, 125 k, 250 k, 500 k, 750 k,
   1 M, 83.3 k) with FD data rates of 2 M or 5 M only - `S7` (750 k) is marked
   inaccurate in the firmware itself. Tables:
   `references/baud_rates.md`, `references/zqwl_protocol.md`,
   `references/slcan_protocol.md`.
3. **CANFD is ZQWL- and CANable-only.** `--fd` / `--data-bitrate` on a
   ControlCAN adapter raises instead of silently truncating to 8 bytes.
   Payloads must be 0-8, 12, 16, 20, 24, 32, 48 or 64 bytes, and CANFD has no
   remote frames. On the CANable the FD length code is sent as hex (`9..F`) and
   `Y2`/`Y5` are the only data-phase rates.
4. **Open/Close must be paired in one process.** The scripts do this; never
   kill a session while another process holds the device, and never call
   `VCI_CloseDevice` from a second process. On the COM-port backends the
   equivalent is the vendor GUI or `canable-gui` holding the COM port.
5. **Transmit pacing:** at most ~10 frames per `VCI_Transmit` call and >=0.15 ms
   between calls; keep total bus load under ~60 %.
6. **`SendType`:** use auto-retry (default, value 0) on a multi-node bus;
   single-shot (1) is only for probing, otherwise a lost ACK drops the frame.
   On the CANable this is the `A1`/`A0` command, which - like every setting -
   is read **only while the channel is closed** (`init_channel` handles this).
7. **Receive buffer is ~2500 frames per channel.** Always drain with
   `Len=2500`; otherwise the adapter overwrites and frames are lost.
8. **Passive first:** monitoring defaults to `listen_only` so a scan cannot
   disturb an unknown vehicle bus. Sending (`normal` mode) is a deliberate act.
   ZQWL has **no silent mode** — the channel still ACKs what it hears; the
   scripts warn about this once. The CANable does have one (`M1`), and
   `monitor` uses it, so a CANable monitor is a real bus tap.
9. **A transmit that returns 0 means no ACK** — wrong bitrate, missing 120 ohm
   termination, unpowered ECU, or bus-off (recover with `VCI_ResetCAN` +
   `VCI_StartCAN`, i.e. `dev.reset()` then `dev.start()`). Neither COM-port
   backend reports per-frame ACK: ZQWL exposes only the heartbeat bus state
   (`zqwl.py status`), and slcan answers *nothing at all* to a frame - its `E`
   command is a sticky internal error bitmask, not the TEC/REC counters
   (`canable.py status`).

10. **DBC files from this vendor are GBK encoded**; decoding is automatic, force
    one with `--encoding gb18030` if a file fails to load.
11. **Extended vs standard:** J1939 and heavy-truck buses need 29-bit ids;
    `j1939.py` sets `Filter=3` (extended only) itself. On ZQWL and on the
    CANable the same ranges are filtered in software (the ZQWL hardware filter
    layout is undocumented, and slcan has no filter command at all).

## Return codes and errors

ControlCAN: `1` = OK, `0` = failed, `0xFFFFFFFF` = device absent / USB link
down. ZQWL: config writes are usually not echoed, and `transmit()` only counts
bytes handed to the device. CANable: slcan answers nothing to a frame, so
`transmit()` counts lines written to the port and `E` is a sticky internal
bitmask, not an ACK. Each family raises `ControlCanError` / `ZqwlError` /
`CanableError` (and `CanDevError` from the adapter layer, which is a
`ControlCanError`) with the meaning and the suggested fix, so surface the
message verbatim to the user.

## References (read only what the task needs)

- `references/api.md` — every VCI_* prototype, parameter and return code.
- `references/baud_rates.md` — Timing0/Timing1 values for all bitrates.
- `references/zqwl_protocol.md` — ZQWL packet formats, PID table, bitrate codes, heartbeat, pitfalls.
- `references/slcan_protocol.md` — CANable/slcan command table, frame lines, bitrate presets, measured firmware quirks, python-can comparison.
- `references/protocols.md` — ISO15765-2 byte layout, UDS services/NRC, J1939 id/PGN/TP.
- `references/usage_notes.md` — vendor application notes: buffers, pacing, filters, driver quirks.
- `assets/demo.dbc` — small DBC for trying `dbc_monitor.py` without a vehicle.

## Multi-channel and two-adapters

`--channel 0` is CAN1, `--channel 1` is CAN2 (ZQWL 4-channel models go to 3);
`--dev-index N` selects between several identical adapters, `--port COM7`
between several ZQWL sticks or CANables. The CANable 2.0 slcan build is
**single-channel** - `--channel 1` raises. A common bench setup is: channel 0
transmits while channel 1 records, both at the same bitrate, with CAN_H/CAN_L
crossed plus 120 ohm at both ends; with a CANable that means pairing it with a
second adapter (e.g. `send --backend zqwl` against `monitor --backend canable`).


