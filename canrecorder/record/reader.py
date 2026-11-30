"""Large-file log reader: mmap + line-offset index + lazy per-row parsing.

A 4 GB capture indexes to ~240 MB of offsets (array('Q'), 8 B/line) and never
holds more than a small LRU of parsed rows, so opening a file that big costs
one fast byte scan instead of millions of Python objects. The scan runs in a
caller-supplied thread and is cancellable; entry_at() before scan() completes
only sees rows up to the current scan position.
"""
from __future__ import annotations

import mmap
import os
from array import array

from canrecorder.record.logformat import LogEntry, parse_line

CACHE_MAX = 4096


class LogFile:
    """Random-access view over a .log file. Not thread-safe by itself: the
    UI calls entry_at() from the main thread; scan() runs in a worker."""

    def __init__(self, path: str):
        self.path = path
        self.size = os.path.getsize(path)
        self._fh = open(path, 'rb')
        self._map = (mmap.mmap(self._fh.fileno(), 0, access=mmap.ACCESS_READ)
                     if self.size else None)
        self._offsets = array('Q', [0])       # start offset of each line
        self.bad_lines = 0
        self._cache: dict[int, LogEntry | None] = {}
        self._cache_order: list[int] = []

    @property
    def line_count(self) -> int:
        """Rows visible so far (complete lines only)."""
        return len(self._offsets) - 1

    def scan(self, on_progress=None, cancel=None) -> int:
        """Build the offset index; returns the number of lines found."""
        if self._map is None:
            if on_progress is not None:
                on_progress(1.0)
            return self.line_count
        total = max(1, self.size)
        pos = self._offsets[-1] if len(self._offsets) > 1 else 0
        step = max(1, total // 200)
        next_report = step
        while True:
            if cancel is not None and cancel.is_set():
                break
            nl = self._map.find(b'\n', pos)
            if nl < 0:
                break
            self._offsets.append(nl + 1)
            pos = nl + 1
            if pos >= next_report and on_progress is not None:
                next_report = pos + step
                on_progress(min(1.0, pos / total))
        # A trailing partial line (no LF) still counts if it parses.
        rest = self.size - pos
        if rest > 0:
            tail = self._map[pos:self.size].decode('ascii', 'replace')
            if parse_line(tail) is not None:
                self._offsets.append(self.size)
        if on_progress is not None:
            on_progress(1.0)
        return self.line_count

    def line_text(self, index: int) -> str:
        if not 0 <= index < self.line_count:
            return ''
        assert self._map is not None
        start, end = self._offsets[index], self._offsets[index + 1]
        return self._map[start:end].decode('ascii', 'replace').rstrip('\r\n')

    def raw_line(self, index: int) -> bytes:
        """Bytes of one line - search uses this for the cheap text pass."""
        if not 0 <= index < self.line_count:
            return b''
        assert self._map is not None
        start, end = self._offsets[index], self._offsets[index + 1]
        return self._map[start:end]

    def entry_at(self, index: int) -> LogEntry | None:
        """Parse one row on demand, with a small LRU so scrolling is cheap."""
        if index in self._cache:
            return self._cache[index]
        text = self.line_text(index)
        entry = parse_line(text)
        if entry is None and text.strip():
            self.bad_lines += 1
        self._cache[index] = entry
        self._cache_order.append(index)
        if len(self._cache_order) > CACHE_MAX:
            for old in self._cache_order[:CACHE_MAX // 2]:
                self._cache.pop(old, None)
            del self._cache_order[:CACHE_MAX // 2]
        return entry

    def close(self) -> None:
        if self._map is not None:
            self._map.close()
        try:
            self._fh.close()
        except Exception:
            pass
