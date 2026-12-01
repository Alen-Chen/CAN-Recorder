# CAN Recorder

CAN Recorder is a Windows desktop application for recording and reviewing
classic CAN and CAN FD traffic. It writes candump-style `.log` files, rotates
large recordings, and provides a live view and searchable playback.

This repository also includes the `usb-can-analyzer` agent skill under
`.claude/skills/usb-can-analyzer/`. See its [skill guide](.claude/skills/usb-can-analyzer/SKILL.md)
for the skill's separate command-line tools and protocol references.

Skill captures are timestamped with the host wall clock from
`scripts/clock.py` (`GetSystemTimePreciseAsFileTime` through ctypes,
sub-microsecond steps), not `time.time()`, which only advances on the system
timer tick. In CSV logs written by `canbus.py monitor --csv`, `ts` is that
host arrival time and `adapter_ts` is the adapter's own power-on counter.
The clock is pure and testable offline:
`python .claude\skills\usb-can-analyzer\scripts\clock.py selftest`.

## Features

- Adapters: CANalyst-II / ControlCAN, ZQWL USB-CAN(FD), and CANable 2.0.
- Listen-only is the default recording mode. Confirm the adapter mode and bus
  setup before connecting to a live vehicle or equipment.
- Per-channel capture, bounded live display, size-based log rotation, and a
  log viewer with text, CAN ID, channel, and time filters.
- English, Simplified Chinese, and Traditional Chinese UI.
- Simulation mode for trying the application without a CAN adapter.

## Requirements

- Windows and 64-bit Python 3.10 or later.
- Adapter drivers appropriate for the device.
- For CANalyst-II / ControlCAN, the vendor's 64-bit `ControlCAN.dll`. The
  application can load it from the path in `CONTROLCAN_DLL`. For local builds,
  place the DLL at `.claude\skills\usb-can-analyzer\assets\ControlCAN.dll` or
  `example\CANalyst-II\ControlCAN.dll`; the build script bundles it when found.

The vendor DLL is ignored by Git and is not included in the public source.
CANalyst-II users can download the device driver and library from the
[official website of Zhuhai Chuangxin Technology Co., Ltd.](https://www.cxcan.com/).
Check the package for your adapter model and its applicable terms; do not
redistribute the library unless its license permits it.

## Install and run from source

In PowerShell, from the repository root:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe run_recorder.py
```

To open the application with a simulated bus and no adapter:

```powershell
.\.venv\Scripts\python.exe run_recorder.py --simulate
```

The equivalent module entry point is `python -m canrecorder`. Use
`--version` to print the version without starting the GUI.

## Build the Windows executable

```powershell
powershell -ExecutionPolicy Bypass -File tools\build.ps1 `
  -Python .venv\Scripts\python.exe
```

The build produces `dist\CANRecorder.exe`. The icon and version resource are
generated during the build. If the optional ControlCAN DLL is not available at
the path above, the executable will require users to provide it separately.

## Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -q
```

## Logs and privacy

Recordings contain raw CAN identifiers, timestamps, and payload bytes. These
may reveal vehicle, device, or operational information; choose an appropriate
output folder and do not publish captures without reviewing and sanitizing
them. The application stores user settings in
`%APPDATA%\CANRecorder\settings.json` (or `%LOCALAPPDATA%` when `APPDATA` is
not set). Keep local settings and build artifacts out of source archives.

## Third-party materials

The application source is licensed under the MIT License in [LICENSE](LICENSE).
Third-party vendor materials may have separate terms; check their licenses
before redistribution.
