"""One small backend interface over the three families plus a simulator.

The recorder never touches ctypes, COM ports or vendor packets - it only calls
open/configure/receive/close on a BusBackend. The three hardware families
raise sibling exception classes, so catch BUS_ERRORS, never one class alone.
"""
from __future__ import annotations

import queue
import random
import threading
from dataclasses import dataclass
from typing import Protocol, Sequence

from canrecorder.clock import wall_time
from canrecorder.hw.controlcan import (CHANNELS as CC_CHANNELS,
                                       ControlCanError, USBCAN)
from canrecorder.hw.detect import CANABLE, CANALYST, ZQWL
from canrecorder.hw.frame import CanFrame
from canrecorder.hw.slcan import CanableDevice, CanableError
from canrecorder.hw.zqwl import ZqwlDevice, ZqwlError

BUS_ERRORS = (ControlCanError, ZqwlError, CanableError)
MODES = ('listen_only', 'normal')
BITRATE_CHOICES = ('125K', '250K', '500K', '1M')


@dataclass
class ChannelConfig:
    """What the record panel asks for, per selected channel."""
    channel: int = 0
    bitrate: str = '500K'
    mode: str = 'listen_only'
    fd: bool = False
    data_bitrate: str | None = None


class BusBackend(Protocol):
    name: str
    channels: int

    def open(self) -> None: ...
    def close(self) -> None: ...
    def configure(self, configs: Sequence[ChannelConfig]) -> None: ...
    def receive(self, channel: int) -> list[CanFrame]: ...


class CanalystBackend:
    """CANalyst-II / USBCAN-2A/2C through ControlCAN.dll (2 channels)."""

    name = 'CANalyst-II'

    def __init__(self, dev_index: int = 0):
        self._dev = USBCAN(dev_index=dev_index)
        self.channels = CC_CHANNELS

    def open(self) -> None:
        self._dev.open()

    def close(self) -> None:
        self._dev.close()

    def configure(self, configs: Sequence[ChannelConfig]) -> None:
        for cfg in configs:
            self._dev.init_channel(cfg.channel, cfg.bitrate, mode=cfg.mode)
            self._dev.start_channel(cfg.channel)

    def receive(self, channel: int) -> list[CanFrame]:
        # received_at is stamped by USBCAN.receive(); pass it through.
        out = []
        for can_id, data, ext, remote, ts, received_at in \
                self._dev.receive(channel):
            out.append(CanFrame(channel=channel, can_id=can_id, data=data,
                                is_ext=ext, is_remote=remote, timestamp=ts,
                                received_at=received_at))
        return out


class ZqwlBackend:
    """ZQWL-UCAN/UCANFD through its CDC COM port (1/2/4 channels).

    One internal reader thread owns the port and demultiplexes frames into
    per-channel queues: several poll threads must never read the same COM
    port, or frames get torn between them.
    """

    name = 'ZQWL'

    def __init__(self, port: str, channels: int = 2):
        self._dev = ZqwlDevice(port)
        self.channels = channels
        self.dropped = 0
        self._queues: dict[int, queue.Queue] = {}
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def open(self) -> None:
        self._dev.open()

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._thread = None
        self._dev.close()

    def configure(self, configs: Sequence[ChannelConfig]) -> None:
        import threading
        fd = any(c.fd for c in configs)
        channels = {c.channel: (c.bitrate, c.data_bitrate) for c in configs}
        self._dev.configure(channels, fd=fd)
        self.dropped = 0
        self._queues = {c.channel: queue.Queue(maxsize=100_000)
                        for c in configs}
        self._stop.clear()
        self._thread = threading.Thread(target=self._pump, name='zqwl-rx',
                                        daemon=True)
        self._thread.start()

    def _pump(self) -> None:
        import time
        while not self._stop.is_set():
            try:
                frames = self._dev.receive()
            except ZqwlError:
                break
            if not frames:
                time.sleep(0.002)
                continue
            # received_at was stamped by ZqwlDevice.receive() on this thread.
            for f in frames:
                q = self._queues.get(f.channel)
                if q is not None:
                    try:
                        q.put_nowait(f)
                    except queue.Full:
                        self.dropped += 1

    def receive(self, channel: int) -> list[CanFrame]:
        q = self._queues.get(channel)
        if q is None:
            return []
        out: list[CanFrame] = []
        while len(out) < 4000:
            try:
                out.append(q.get_nowait())
            except queue.Empty:
                break
        return out


class CanableBackend:
    """CANable 2.0 with slcan firmware through its CDC COM port (1 channel)."""

    name = 'CANable 2.0'

    def __init__(self, port: str):
        self._dev = CanableDevice(port)
        self.channels = 1

    def open(self) -> None:
        self._dev.open()

    def close(self) -> None:
        self._dev.close()

    def configure(self, configs: Sequence[ChannelConfig]) -> None:
        if any(c.channel != 0 for c in configs):
            raise CanableError('the CANable 2.0 slcan build is single-channel')
        cfg = configs[0] if configs else ChannelConfig()
        self._dev.configure(cfg.bitrate, silent=cfg.mode == 'listen_only',
                            fd=cfg.fd, data_bitrate=cfg.data_bitrate)

    def receive(self, channel: int) -> list[CanFrame]:
        if channel != 0:
            return []
        # CanableDevice.receive() stamps received_at at the port.
        return self._dev.receive()


class SimulatedBackend:
    """A synthetic bus so the tool is demo- and testable without hardware."""

    name = 'SIM'

    def __init__(self, channels: int = 2, rate_per_s: float = 200.0):
        self.channels = channels
        self._rate = rate_per_s
        self._configs: list[ChannelConfig] = []
        self._next = 0.0
        self._rng = random.Random(1234)

    def open(self) -> None:
        pass

    def close(self) -> None:
        pass

    def configure(self, configs: Sequence[ChannelConfig]) -> None:
        self._configs = list(configs)
        self._next = wall_time()

    def receive(self, channel: int) -> list[CanFrame]:
        if not self._configs or channel not in [c.channel
                                                for c in self._configs]:
            return []
        now = wall_time()
        if now < self._next:
            return []
        period = 1.0 / max(1.0, self._rate)
        # Emit the whole overdue batch so a 2 ms poll loop can keep up with
        # any requested rate (and tests can produce MBs in seconds).
        n = min(1000, int((now - self._next) / period) + 1)
        self._next += n * period
        if self._next < now:
            self._next = now
        rng = self._rng
        out = []
        for k in range(n):
            ext = rng.random() < 0.3
            data = bytes(rng.randrange(256)
                         for _ in range(rng.randrange(9)))
            out.append(CanFrame(
                channel=channel,
                can_id=rng.randrange(0x1FFFFFFF if ext else 0x7FF),
                data=data, is_ext=ext,
                received_at=now - (n - 1 - k) * period))
        return out


def make_backend(family: str, *, port: str = '', dev_index: int = 0,
                 channels: int = 2, simulate: bool = False) -> BusBackend:
    """Build the backend for one detected adapter (or the simulator)."""
    if simulate or family == 'sim':
        return SimulatedBackend(channels=max(1, channels))
    if family == CANALYST:
        return CanalystBackend(dev_index=dev_index)
    if family == ZQWL:
        return ZqwlBackend(port, channels=max(1, channels))
    if family == CANABLE:
        return CanableBackend(port)
    raise ValueError(f'unknown adapter family {family!r}')


