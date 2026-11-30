"""The one frame type shared by every backend, the recorder and the log format."""
from __future__ import annotations

from dataclasses import dataclass, field

MAX_CLASSIC_BYTES = 8
MAX_FD_BYTES = 64
FD_DLCS = (0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64)


@dataclass
class CanFrame:
    """One classic-CAN or CANFD frame as seen by the host.

    `received_at` is the host wall clock stamped as the frame is received -
    it is what the log and the UI display.
    `timestamp` keeps the adapter's own counter (0.0001 s units, 0 = absent);
    it starts at power-on and wraps, so it is kept for timing work only.
    """
    channel: int = 0
    can_id: int = 0
    data: bytes = b''
    is_ext: bool = False
    is_remote: bool = False
    is_fd: bool = False
    bitrate_switch: bool = False
    timestamp: int = 0
    received_at: float = 0.0

    def __post_init__(self):
        self.data = bytes(self.data)

    def hex(self) -> str:
        """Data bytes as 'AA BB CC'."""
        return ' '.join(f'{b:02X}' for b in self.data)

    @property
    def dlc(self) -> int:
        return len(self.data)
