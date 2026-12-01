# Vendor application notes (doc/13, "使用要点") — practical limits

These are the points the vendor's own application note calls out, restated for
automation. Ignoring them causes the mysterious "transmit returned 0" and
"frames missing" symptoms.

## Device lifecycle

- `VCI_OpenDevice` and `VCI_CloseDevice` must be paired inside the same process
  run. Do not close a device another process opened, and do not run the vendor
  "CAN Tool" GUI at the same time as a script — the second opener gets `0`
  (or `0xFFFFFFFF`) because the USB handle is exclusive.
- If the adapter stops answering (`0xFFFFFFFF` on every call), the USB link
  dropped: `VCI_UsbDeviceReset` or unplug/replug, then `VCI_OpenDevice` again.
- The vendor's 64-bit `ControlCAN.dll` must be used with a 64-bit Python; a
  32-bit interpreter fails with `OSError 193`
  ("%1 is not a valid Win32 application").

## Receive path

- The adapter's receive buffer holds roughly **2500 frames per channel**.
  Always call `VCI_Receive` with `Len = 2500` (the biggest buffer the API
  accepts) so a full drain happens in one call; smaller values silently
  accumulate and then overflow, and the oldest frames are lost.
- `VCI_Receive` returns immediately when `WaitTime_ms = 0`; use a small sleep
  between polls (the scripts use 2 ms) instead of a blocking call so the buffer
  never fills between polls.
- Timestamps are only meaningful when `TimeFlag = 1`; the unit is 0.0001 s
  since the adapter powered up, not wall-clock time.  `VCI_ResetCAN` zeroes it
  and it wraps at about five days, so it is good for measuring a gap between two
  frames and for nothing outside this tool.  It is carried as `CanFrame.timestamp`.
- The time a log is written with is `CanFrame.received_at` — the host wall clock,
  stamped **once per frame** by the driver thread that read the adapter, from
  `scripts/clock.py` (`GetSystemTimePreciseAsFileTime`, 0.238 µs steps).
  `time.time()` is not used: CPython reads it through `GetSystemTimeAsFileTime`,
  which only advances on the system timer tick (15.6 ms by default; 20 000 tight
  calls on the bench gave 1–3 distinct values, up to 19 ms behind).
  The ZQWL stick and the CANable have no counter at all, so
  `timestamp` stays `None` there and `received_at` is the only time they have.
  `canbus.py monitor --csv` writes both: `ts` is `received_at`, `adapter_ts` is
  the counter.

## Transmit path

- The transmit buffer is small: about **10 frames per `VCI_Transmit` call**, and
  the vendor recommends one frame per call for control loops.
- Keep at least **0.15 ms** between consecutive calls; faster than that the USB
  transfer and the adapter cannot keep up.
- `SendType = 0` (auto-retry until ACKed) is required whenever other nodes are
  on the bus; `SendType = 1` (single shot) discards the frame if the first
  attempt is not ACKed, which is only acceptable for probing.
- Keep bus utilisation below roughly **60-70 %**; beyond that frames start being
  dropped and error frames appear.
- A return value smaller than the requested count means the frames were not
  queued/ACKed: check bitrate, 120 ohm termination at both bus ends, wiring
  polarity (CAN_H/CAN_L), and whether the ECU is powered.
- After error-passive / bus-off the channel stops working; recover with
  `VCI_ResetCAN` followed by `VCI_StartCAN` (no need to re-open the device).

## Filtering

- `VCI_INIT_CONFIG.Filter`: 1 = all frames, 2 = standard (11-bit) only,
  3 = extended (29-bit) only.
- The smart range filter (`VCI_SetReference` with `RefType = 21`) is a vendor
  extension: it is write-only (you cannot read the table back), it is not
  retained after power-down, and it must be programmed after `VCI_OpenDevice`
  but **before** `VCI_InitCAN`. Re-apply it at the start of every session.
- Filtering happens on the complete 29-bit identifier, so J1939 PGN filters must
  widen the range across the priority bits (bits 28-26) and the source address.

## Bench wiring checklist (two-channel test)

1. Channel 0 CAN_H ↔ channel 1 CAN_H, CAN_L ↔ CAN_L (the vendor example uses
   the same pairing).
2. 120 ohm terminator at each end of the stub pair.
3. Identical bitrate on both channels (the example uses 125 kbps:
   Timing0 `0x03`, Timing1 `0x1C`).
4. Send on channel 0, receive on channel 1; a `VCI_Transmit` return of 1 plus a
   matching `VCI_Receive` result proves the whole chain.
5. With nothing wired at all, use `canbus.py loopback` (Mode = 2 self-test) to
   separate adapter faults from bus faults.
