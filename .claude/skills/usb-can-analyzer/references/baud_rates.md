# Bitrate timing table (SJA1000 @ 16 MHz crystal)

`Timing0` = BTR0, `Timing1` = BTR1. Sample point 87.5 %, SJW = 0 for every row
below, which is what the vendor toolchain uses. Copy the pair into
`VCI_INIT_CONFIG`, or just pass a name such as `500K` to the scripts.

| Bitrate | Timing0 | Timing1 |
|---|---|---|
| 20 kbps | 0x18 | 0x1C |
| 33.33 kbps | 0x09 | 0x6F |
| 40 kbps | 0x87 | 0xFF |
| 50 kbps | 0x09 | 0x1C |
| 66.66 kbps | 0x04 | 0x6F |
| 80 kbps | 0x83 | 0xFF |
| 83.33 kbps | 0x03 | 0x6F |
| 100 kbps | 0x04 | 0x1C |
| 125 kbps | 0x03 | 0x1C |
| 200 kbps | 0x81 | 0xFA |
| 250 kbps | 0x01 | 0x1C |
| 400 kbps | 0x80 | 0xFA |
| 500 kbps | 0x00 | 0x1C |
| 666 kbps | 0x80 | 0xB6 |
| 800 kbps | 0x00 | 0x16 |
| 1000 kbps | 0x00 | 0x14 |

Notes from the vendor manual:

- Below 20 kbps is **not supported** (transceiver and controller limits); for a
  slower bus use a gateway or a different adapter.
- Both ends of the bus must use the identical Timing0/Timing1 pair; a mismatch
  shows up as transmits returning 0 (no ACK) and no received frames.
- Typical deployments: passenger car OBD-II powertrain 500 kbps, comfort bus
  125 kbps, heavy truck J1939 250 kbps, older ISO11898 diagnostics 125/250 kbps.
- `scripts/controlcan.py:bitrate_to_timing()` accepts `20K … 1M`, plain bps
  integers, and the odd rates 33330/66660/83330; anything else raises with the
  supported list.
