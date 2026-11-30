"""Background search over an indexed LogFile.

The text filter runs on raw bytes (no parsing at all); only rows that survive
it are parsed for the id/channel/time filters. Fully cancellable, reports
progress, and returns plain row indices the virtual list can adopt as its view.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable


@dataclass
class SearchQuery:
    text: str = ''                 # substring of the raw line (hex, ids...)
    id_from: int | None = None
    id_to: int | None = None
    channels: set[int] | None = None    # None = every channel
    t_from: float | None = None         # epoch seconds, inclusive
    t_to: float | None = None
    match_regex: bool = False


def needs_parse(q: SearchQuery) -> bool:
    return (q.id_from is not None or q.id_to is not None
            or q.channels is not None or q.t_from is not None
            or q.t_to is not None)


def matches_entry(e, q: SearchQuery) -> bool:
    if e is None:
        return False
    if q.channels is not None and e.channel not in q.channels:
        return False
    if q.id_from is not None and e.can_id < q.id_from:
        return False
    if q.id_to is not None and e.can_id > q.id_to:
        return False
    if q.t_from is not None and e.epoch < q.t_from:
        return False
    if q.t_to is not None and e.epoch > q.t_to:
        return False
    return True


def search(log, q: SearchQuery, on_progress: Callable[[float], None] | None
           = None, cancel=None, report_every: int = 50_000) -> list[int]:
    """Row indices matching q. Call from a worker thread, never the UI."""
    total = max(1, log.line_count)
    needle: bytes | None = None
    pattern: re.Pattern | None = None
    if q.text:
        if q.match_regex:
            try:
                pattern = re.compile(q.text, re.IGNORECASE)
            except re.error:
                return []
        else:
            needle = q.text.lower().encode('ascii', 'ignore')
    parse = needs_parse(q)
    hits: list[int] = []
    for i in range(log.line_count):
        if cancel is not None and cancel.is_set():
            break
        raw = log.raw_line(i)
        if needle is not None and needle not in raw.lower():
            continue
        if pattern is not None and pattern.search(
                raw.decode('ascii', 'replace')) is None:
            continue
        if parse and not matches_entry(log.entry_at(i), q):
            continue
        hits.append(i)
        if on_progress is not None and i % report_every == 0:
            on_progress(i / total)
    if on_progress is not None:
        on_progress(1.0)
    return hits
