"""Buffered .log writer with size-based automatic rotation.

File names are 'CANrec_YYYYMMDD_HHMMSS_NNN.log' so the capture time reads off
the name at a glance and parts stay in order. The writer is single-threaded by
contract: the RecorderSession's writer thread is its only caller.
"""
from __future__ import annotations

import datetime
import os
from dataclasses import dataclass

SESSION_STEM_FMT = 'CANrec_%Y%m%d_%H%M%S'
LOG_SUFFIX = '.log'
FLUSH_BYTES = 1 << 20          # append to disk every ~1 MB of pending text
MIN_FILE_BYTES = 4096          # sanity floor; the UI itself never offers < 1 MB


def make_session_name(now: datetime.datetime | None = None) -> str:
    """Local-time base name for one recording session."""
    return (now or datetime.datetime.now()).strftime(SESSION_STEM_FMT)


def part_name(base_name: str, part: int) -> str:
    """'CANrec_20261127_143005' + 3 -> 'CANrec_20261127_143005_003.log'."""
    return f'{base_name}_{part:03d}{LOG_SUFFIX}'


@dataclass
class RotationPolicy:
    """Where and how big: rotation settings for one session."""
    base_dir: str
    base_name: str
    max_bytes: int = 100 * (1 << 20)

    def __post_init__(self):
        if self.max_bytes < MIN_FILE_BYTES:
            raise ValueError(f'max file size must be at least '
                             f'{MIN_FILE_BYTES >> 20} MB')


class RotationWriter:
    """Append-only .log writer that rolls to a new part at max_bytes."""

    def __init__(self, policy: RotationPolicy):
        self.policy = policy
        self.part = 0
        self.files_opened = 0
        self._fh = None
        self._buf = bytearray()
        self._file_bytes = 0
        self._path = ''

    @property
    def current_path(self) -> str:
        return self._path

    def open(self) -> str:
        """Create the output directory and the first part; return its path."""
        os.makedirs(self.policy.base_dir, exist_ok=True)
        self.part = 0
        self.files_opened = 0
        return self._open_part()

    def _open_part(self) -> str:
        while True:
            self.part += 1
            self._path = os.path.join(
                self.policy.base_dir,
                part_name(self.policy.base_name, self.part))
            try:
                self._fh = open(self._path, 'xb')
            except FileExistsError:
                continue
            self.files_opened += 1
            self._file_bytes = 0
            return self._path

    def write_lines(self, lines: list[str]) -> int:
        """Queue whole lines (LF-terminated on disk); return bytes accepted."""
        if self._fh is None:
            raise OSError('writer is not open')
        n = 0
        for line in lines:
            data = (line + '\n').encode('ascii')
            self._buf += data
            n += len(data)
        if len(self._buf) >= FLUSH_BYTES or \
                self._file_bytes + len(self._buf) >= self.policy.max_bytes:
            self.flush()
            if self._file_bytes >= self.policy.max_bytes:
                self._rotate()
        return n

    def flush(self) -> None:
        """Push the pending buffer to disk; bounds loss on a crash to ~1 MB."""
        if self._fh is None or not self._buf:
            return
        self._fh.write(self._buf)
        self._file_bytes += len(self._buf)
        self._buf.clear()
        self._fh.flush()

    def _rotate(self) -> None:
        fh = self._fh
        if fh is None:
            raise OSError('writer is not open')
        self.flush()
        fh.close()
        self._open_part()

    def close(self) -> None:
        fh = self._fh
        if fh is not None:
            try:
                self.flush()
            finally:
                fh.close()
                self._fh = None
