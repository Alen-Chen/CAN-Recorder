# Changelog

All notable changes to the CAN Recorder are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.1.0] - 2026-12-11

### Added

- **Offline clock self-test.** `canrecorder/clock.py` gained a `selftest`
  command (`python canrecorder\clock.py selftest`) that verifies the
  FILETIME-to-Unix conversion, the pre-Windows 8 `time.time()` fallback, and
  that consecutive wall-clock reads advance in sub-microsecond steps. It runs
  without hardware or the vendor DLL.

### Changed

- **Receive timestamps are captured at the port.** Each backend now stamps
  `received_at` with the high-resolution host wall clock
  (`GetSystemTimePreciseAsFileTime`) at the moment a frame is read from the
  adapter buffer or serial port, instead of when the receive queue is drained
  later by the reader thread. Logged and displayed arrival times now reflect
  true hardware reception even under bus load. This affects the ControlCAN
  (CANalyst-II), ZQWL USB-CAN(FD), and CANable 2.0 (slcan) backends.
- **ControlCAN `receive()` reports host arrival time.** The ControlCAN driver
  wrapper now returns the host `received_at` alongside each frame. The
  adapter's own `TimeStamp` field is documented as a power-on counter only and
  is no longer treated as a wall-clock time.

### Fixed

- **Live view no longer freezes mid-recording.** The live frame list is backed
  by a fixed-capacity ring buffer (`deque`) that slides once the display limit
  is reached. Because `wx.ListCtrl.SetItemCount` is a no-op when the item
  count is unchanged, the virtual list stopped repainting and kept showing
  stale rows. The record panel now explicitly refreshes the list on every tick
  that delivers frames, so the view keeps scrolling past the limit.
- **Wall-clock modules no longer clash over a shared ctypes prototype.**
  Importing both `canrecorder.clock` and the `usb-can-analyzer` skill's
  `scripts/clock.py` in one process used to raise
  `expected LP__FileTime instance instead of pointer to _FileTime`, because
  ctypes caches a single function-pointer type per `(dll, export)` and the
  second importer overwrote the first's prototype. Each module now builds a
  private `WINFUNCTYPE` from the export address, keeping them independent.

### Repository

- Extended `.gitignore` to keep machine-local files (vendor SDK drops, staging
  directories, generated assets) out of the published repository.
- `usb-can-analyzer` skill: CSV monitor logs now distinguish `ts` (host
  arrival time) from `adapter_ts` (adapter power-on counter); documented in
  the README.

## [1.0.0] - 2026-11-30

- Initial release: multi-channel CAN/CANFD recorder for ControlCAN, ZQWL and
  CANable adapters, with live view, playback, search, and rotating logs.