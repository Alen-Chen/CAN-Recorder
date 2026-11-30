"""Recording session: per-channel RX threads -> queue -> writer + UI feed."""
from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass
from typing import Sequence

from canrecorder.clock import wall_time
from canrecorder.hw.backend import BUS_ERRORS, BusBackend, ChannelConfig
from canrecorder.hw.frame import CanFrame
from canrecorder.record.logformat import entry_from_frame, format_line
from canrecorder.record.writer import RotationPolicy, RotationWriter

RX_QUEUE_MAX = 500_000
UI_QUEUE_MAX = 200_000
DRAIN_PER_TICK = 4000
FLUSH_INTERVAL_S = 0.2
POLL_IDLE_S = 0.002


@dataclass
class RecorderStats:
    frames: int = 0
    bytes_written: int = 0
    files: int = 0
    dropped: int = 0
    errors: int = 0
    last_error: str = ''
    current_file: str = ''
    started_at: float | None = None


class RecorderSession:
    """Owns the threads and the file rotation for one recording run.

    The writer thread is the only caller of RotationWriter; RX threads only
    ever touch the bounded queue, so a stalled disk or a hidden window can
    never back-pressure the adapter (frames are dropped, counted, reported).
    """

    def __init__(self, backend: BusBackend, configs: Sequence[ChannelConfig],
                 policy: RotationPolicy, ui_queue=None):
        self.backend = backend
        self.configs = list(configs)
        self.policy = policy
        self.ui_queue = ui_queue if ui_queue is not None \
            else queue.Queue(maxsize=UI_QUEUE_MAX)
        self._q: queue.Queue = queue.Queue(maxsize=RX_QUEUE_MAX)
        self._stop = threading.Event()
        self._rx_threads: list[threading.Thread] = []
        self._writer_thread: threading.Thread | None = None
        self._writer: RotationWriter | None = None
        self.stats = RecorderStats()

    def start(self) -> None:
        if self._writer_thread is not None:
            return
        self._stop.clear()
        self._writer = RotationWriter(self.policy)
        self._writer.open()
        self.stats = RecorderStats(started_at=time.time(),
                                   current_file=self._writer.current_path)
        self._writer_thread = threading.Thread(target=self._writer_loop,
                                               name='rec-writer', daemon=True)
        self._writer_thread.start()
        for cfg in self.configs:
            t = threading.Thread(target=self._rx_loop, args=(cfg.channel,),
                                 name=f'rec-rx{cfg.channel}', daemon=True)
            t.start()
            self._rx_threads.append(t)
        _keep_awake(True)

    def stop(self) -> RecorderStats:
        self._stop.set()
        for t in self._rx_threads:
            t.join(timeout=1.0)
        self._rx_threads = []
        if self._writer_thread is not None and self._writer_thread.is_alive():
            self._writer_thread.join(timeout=2.0)
        self._writer_thread = None
        if self._writer is not None:
            self._writer.close()
            self.stats.files = self._writer.files_opened
            self.stats.current_file = self._writer.current_path
            self._writer = None
        _keep_awake(False)
        return self.stats_snapshot()

    @property
    def running(self) -> bool:
        return self._writer_thread is not None

    def stats_snapshot(self) -> RecorderStats:
        s = self.stats
        return RecorderStats(frames=s.frames, bytes_written=s.bytes_written,
                             files=s.files,
                             dropped=s.dropped + getattr(self.backend,
                                                         'dropped', 0),
                             errors=s.errors, last_error=s.last_error,
                             current_file=s.current_file,
                             started_at=s.started_at)

    def _rx_loop(self, channel: int) -> None:
        while not self._stop.is_set():
            try:
                frames = self.backend.receive(channel)
            except BUS_ERRORS as e:
                self.stats.errors += 1
                self.stats.last_error = str(e)
                time.sleep(0.05)
                continue
            if not frames:
                time.sleep(POLL_IDLE_S)
                continue
            for f in frames:
                if not f.received_at:
                    f.received_at = wall_time()
                try:
                    self._q.put_nowait(f)
                except queue.Full:
                    self.stats.dropped += 1

    def _writer_loop(self) -> None:
        assert self._writer is not None
        last_flush = time.monotonic()
        while True:
            batch = self._drain()
            if batch:
                lines = [format_line(entry_from_frame(f)) for f in batch]
                try:
                    self._writer.write_lines(lines)
                    self.stats.frames += len(batch)
                    self.stats.bytes_written += sum(len(x) + 1 for x in lines)
                    self.stats.current_file = self._writer.current_path
                    self.stats.files = self._writer.files_opened
                except OSError as e:
                    self.stats.errors += 1
                    self.stats.last_error = str(e)
                for f in batch:
                    try:
                        self.ui_queue.put_nowait(f)
                    except queue.Full:
                        break
            now = time.monotonic()
            if now - last_flush >= FLUSH_INTERVAL_S:
                try:
                    self._writer.flush()
                except OSError as e:
                    self.stats.errors += 1
                    self.stats.last_error = str(e)
                last_flush = now
            if self._stop.is_set() and self._q.empty():
                return
            if not batch:
                time.sleep(0.005)

    def _drain(self) -> list[CanFrame]:
        out: list[CanFrame] = []
        while len(out) < DRAIN_PER_TICK:
            try:
                out.append(self._q.get_nowait())
            except queue.Empty:
                break
        return out


def _keep_awake(on: bool) -> None:
    """Ask Windows not to sleep while recording (ES_CONTINUOUS | ES_SYSTEM_REQUIRED)."""
    try:
        import ctypes
        flags = 0x80000000 | (0x00000002 if on else 0)
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
    except Exception:
        pass

