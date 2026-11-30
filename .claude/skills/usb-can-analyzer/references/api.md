# ControlCAN API reference (translated summary of doc/4)

Device type for the adapters shipped with the vendor "CAN Tool" software:
`VCI_USBCAN2 = 4` (USBCAN-2A / 2C / 2E-U / CANalyst-II style, 2 channels).
Other types in the manual: 1 USBCAN-I, 2 USBCAN-II, 3 USBCAN-CE, 4 USBCAN-2A,
5 PC104-CAN, 6 PCI-CAN-A, 7 PC104-CAN-S, 8 PCI-CAN-B, 10 USBCAN-E,
11 USBCAN-2E-U, 12 USBCAN-4E-U, 21 CANet-TCP/UDP-100, 22 CANet-TCP/UDP-200.

Return code convention for every call:

| Value | Meaning |
|---|---|
| `1` | OK |
| `0` | Failed (wrong device type/index, channel not initialised or started, buffer busy) |
| `0xFFFFFFFF` (-1) | Device absent / USB cable unplugged / driver gone |

`VCI_Transmit`, `VCI_Receive` and `VCI_GetReceiveNum` return a **count** of
frames instead (0 = none), and `0xFFFFFFFF` for the device-absent case.

## Prototypes

```c
DWORD VCI_OpenDevice    (DWORD DeviceType, DWORD DeviceIndex, DWORD Reserved);
DWORD VCI_CloseDevice   (DWORD DeviceType, DWORD DeviceIndex);
DWORD VCI_InitCAN       (DWORD DeviceType, DWORD DeviceIndex, DWORD CANIndex,
                         PLVCI_INIT_CONFIG cfg);
DWORD VCI_ReadInitCAN   (DWORD DeviceType, DWORD DeviceIndex, DWORD CANIndex,
                         PLVCI_INIT_CONFIG cfg);   // read back what was set
DWORD VCI_StartCAN      (DWORD DeviceType, DWORD DeviceIndex, DWORD CANIndex);
DWORD VCI_ResetCAN      (DWORD DeviceType, DWORD DeviceIndex, DWORD CANIndex);
DWORD VCI_ClearBuffer   (DWORD DeviceType, DWORD DeviceIndex, DWORD CANIndex);
DWORD VCI_Transmit      (DWORD DeviceType, DWORD DeviceIndex, DWORD CANIndex,
                         PLVCI_CAN_OBJ frames, DWORD Len);   // -> frames queued
DWORD VCI_Receive       (DWORD DeviceType, DWORD DeviceIndex, DWORD CANIndex,
                         PLVCI_CAN_OBJ buffer, DWORD Len, int WaitTime_ms);
DWORD VCI_GetReceiveNum (DWORD DeviceType, DWORD DeviceIndex, DWORD CANIndex);
DWORD VCI_ReadBoardInfo (DWORD DeviceType, DWORD DeviceIndex, PLVCI_BOARD_INFO);
DWORD VCI_ReadCANStatus (DWORD DeviceType, DWORD DeviceIndex, DWORD CANIndex,
                         PLVCI_CAN_STATUS);   // error counters / bus state
DWORD VCI_UsbDeviceReset(DWORD DeviceType, DWORD DeviceIndex, DWORD Reserved);
DWORD VCI_FindUsbDevice2(PLVCI_BOARD_INFO list);   // works without OpenDevice
DWORD VCI_SetReference  (DWORD DeviceType, DWORD DeviceIndex, DWORD CANIndex,
                         DWORD RefType, void* data);   // vendor extension
```

Typical call order: `FindUsbDevice2` (optional) → `OpenDevice` →
`SetReference` (optional filter) → `InitCAN` → `StartCAN` → `Transmit` /
`Receive` loop → `CloseDevice`.

## Structures (x64 layout, verified by scripts/controlcan.py)

`VCI_INIT_CONFIG` (16 bytes)

| Field | Type | Notes |
|---|---|---|
| AccCode | u32 | acceptance code; 0 = accept all with AccMask 0xFFFFFFFF |
| AccMask | u32 | 0xFFFFFFFF = receive everything |
| Reserved | u32 | set 0 |
| Filter | u8 | 1 = all frames, 2 = standard only, 3 = extended only |
| Timing0 | u8 | SJA1000 BTR0 bitrate prescaler (see baud_rates.md) |
| Timing1 | u8 | SJA1000 BTR1 sample point (see baud_rates.md) |
| Mode | u8 | 0 = normal, 1 = listen-only (passive), 2 = self-test (loopback) |

`VCI_CAN_OBJ` (24 bytes)

| Field | Type | Notes |
|---|---|---|
| ID | u32 | 11-bit or 29-bit identifier (as it appears on the bus) |
| TimeStamp | u32 | adapter counter, 0.0001 s units when TimeFlag = 1 |
| TimeFlag | u8 | 1 = TimeStamp valid |
| SendType | u8 | 0 = normal/auto-retry until ACK, 1 = single shot |
| RemoteFlag | u8 | 1 = remote frame (RTR) |
| ExternFlag | u8 | 1 = 29-bit extended frame |
| DataLen | u8 | 0..8 (classic CAN) |
| Data | u8[8] | payload |
| Reserved | u8[3] | set 0 |

`VCI_BOARD_INFO` (80 bytes): `hw_Version, fw_Version, dr_Version, in_Version,
irq_Num, can_Num` as u16, `str_Serial_Num` char[20], `str_hw_Type` char[40],
`Reserved` u16[4]. Version words decode as `V<hi>.<lo>` (e.g. 0x0120 = V1.20).

`VCI_FILTER_RECORD` (12 bytes): `ExtFrame` (u32, 1 = 29-bit), `Start`, `End`
(u32 id range, inclusive).

## VCI_SetReference smart ID filter

`RefType = 21` selects the ID-range filter. Sequence (must run after
`OpenDevice` and **before** `InitCAN`):

1. `VCI_SetReference(21, dev, ch, 3, NULL)` — clear the table
2. `VCI_SetReference(21, dev, ch, 1, &VCI_FILTER_RECORD)` — once per range
3. `VCI_SetReference(21, dev, ch, 2, NULL)` — enable filtering

The table is write-only (it cannot be read back) and is not retained across
power cycles, so re-apply it every session. Range comparison happens on the
full 29-bit id, so remember the priority bits when filtering J1939 PGNs.
