"""Log Viewer tab: open a .log, browse it, search it.

Large-file strategy: LogFile mmaps the file and a worker thread builds a
line-offset index; the virtual list parses rows only for what is on screen.
Search runs in its own cancellable thread over raw bytes first, parsing only
the survivors. The UI never blocks on either.
"""
from __future__ import annotations

import datetime
import threading

import wx

from canrecorder.i18n import tr
from canrecorder.record.logformat import clock_text, date_text
from canrecorder.record.reader import LogFile
from canrecorder.record.search import SearchQuery, search
from canrecorder.ui.widgets import VirtualReportList, format_bytes, grouped

COLUMNS = ('No.', 'Date', 'Time', 'Ch', 'ID', 'Type', 'RTR', 'DLC', 'Data',
           'FD')
COL_WIDTHS = (70, 90, 135, 60, 110, 60, 55, 50, 320, 45)


def column_titles() -> list[str]:
    return [tr(c) for c in COLUMNS]


def parse_time(text: str) -> float | None:
    """'HH:MM:SS' (today) or 'YYYY-MM-DD HH:MM:SS' -> epoch; '' -> None."""
    text = (text or '').strip()
    if not text:
        return None
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S', '%H:%M:%S'):
        try:
            return datetime.datetime.strptime(text, fmt).timestamp()
        except ValueError:
            continue
    raise ValueError(text)


def parse_hex(text: str) -> int | None:
    text = (text or '').strip().replace('0x', '').replace('0X', '')
    if not text:
        return None
    return int(text, 16)


class PlaybackPanel(wx.Panel):
    """Read-only viewer over one LogFile with a filtered virtual view."""

    def __init__(self, parent, frame):
        super().__init__(parent)
        self.frame = frame
        self.log: LogFile | None = None
        self.view: list[int] = []
        self.hits: list[int] = []
        self.hit_pos = -1
        self._scan_cancel = threading.Event()
        self._search_cancel = threading.Event()
        self._busy = False
        self._statics: list[wx.StaticText] = []
        self._build()

    def _label(self, _parent, text) -> wx.StaticText:
        st = wx.StaticText(self, label=tr(text))
        self._statics.append(st)
        return st

    def _build(self) -> None:
        outer = wx.BoxSizer(wx.VERTICAL)
        top = wx.BoxSizer(wx.HORIZONTAL)
        self.btn_open = wx.Button(self, label=tr('Open Log...'))
        top.Add(self.btn_open, 0, wx.RIGHT, 8)
        self.text_info = wx.StaticText(self, label=tr('No file loaded'))
        top.Add(self.text_info, 1, wx.ALIGN_CENTER_VERTICAL)
        self.gauge = wx.Gauge(self, range=100, size=(160, 16))
        top.Add(self.gauge, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 8)
        outer.Add(top, 0, wx.ALL, 8)

        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(self._label(row, 'Text'), 0, wx.ALIGN_CENTER_VERTICAL
                | wx.RIGHT, 4)
        self.text_find = wx.TextCtrl(self, size=(180, -1))
        row.Add(self.text_find, 0, wx.RIGHT, 10)
        row.Add(self._label(row, 'ID from'), 0, wx.ALIGN_CENTER_VERTICAL
                | wx.RIGHT, 4)
        self.text_id_from = wx.TextCtrl(self, size=(80, -1))
        row.Add(self.text_id_from, 0, wx.RIGHT, 6)
        row.Add(self._label(row, 'ID to'), 0, wx.ALIGN_CENTER_VERTICAL
                | wx.RIGHT, 4)
        self.text_id_to = wx.TextCtrl(self, size=(80, -1))
        row.Add(self.text_id_to, 0, wx.RIGHT, 10)
        row.Add(self._label(row, 'Channel'), 0, wx.ALIGN_CENTER_VERTICAL
                | wx.RIGHT, 4)
        self.choice_channel = wx.ComboBox(self, choices=[tr('All')],
                                          size=(80, -1), style=wx.CB_READONLY)
        row.Add(self.choice_channel, 0, wx.RIGHT, 10)
        row.Add(self._label(row, 'From'), 0, wx.ALIGN_CENTER_VERTICAL
                | wx.RIGHT, 4)
        self.text_tfrom = wx.TextCtrl(self, size=(110, -1))
        row.Add(self.text_tfrom, 0, wx.RIGHT, 6)
        row.Add(self._label(row, 'To'), 0, wx.ALIGN_CENTER_VERTICAL
                | wx.RIGHT, 4)
        self.text_tto = wx.TextCtrl(self, size=(110, -1))
        row.Add(self.text_tto, 0, wx.RIGHT, 10)
        self.check_regex = wx.CheckBox(self, label=tr('Regex'))
        row.Add(self.check_regex, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 10)
        self.btn_search = wx.Button(self, label=tr('Search'))
        row.Add(self.btn_search, 0, wx.RIGHT, 6)
        self.btn_cancel = wx.Button(self, label=tr('Cancel'))
        self.btn_cancel.Enable(False)
        row.Add(self.btn_cancel, 0, wx.RIGHT, 6)
        self.btn_clear = wx.Button(self, label=tr('Clear'))
        row.Add(self.btn_clear, 0, wx.RIGHT, 10)
        self.text_hits = wx.StaticText(self, label='')
        row.Add(self.text_hits, 1, wx.ALIGN_CENTER_VERTICAL)
        self.btn_prev = wx.Button(self, label=tr('Prev'))
        row.Add(self.btn_prev, 0, wx.RIGHT, 4)
        self.btn_next = wx.Button(self, label=tr('Next'))
        row.Add(self.btn_next, 0)
        outer.Add(row, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)

        self.list = VirtualReportList(
            self, wx.LC_REPORT | wx.LC_VIRTUAL | wx.LC_SINGLE_SEL,
            self._row_text)
        for i, title in enumerate(column_titles()):
            self.list.InsertColumn(i, title, width=COL_WIDTHS[i])
        outer.Add(self.list, 1, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        self.SetSizer(outer)

        self.btn_open.Bind(wx.EVT_BUTTON, self.on_open)
        self.btn_search.Bind(wx.EVT_BUTTON, self.on_search)
        self.btn_cancel.Bind(wx.EVT_BUTTON, lambda e: self._cancel())
        self.btn_clear.Bind(wx.EVT_BUTTON, self.on_clear)
        self.btn_prev.Bind(wx.EVT_BUTTON, lambda e: self._step(-1))
        self.btn_next.Bind(wx.EVT_BUTTON, lambda e: self._step(1))

    # -------------------------------------------------------------- open --
    def on_open(self, _event) -> None:
        with wx.FileDialog(self, tr('Open log file'),
                           wildcard='LOG files (*.log)|*.log|'
                                    'All files (*.*)|*.*',
                           style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST) as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return
            path = dlg.GetPath()
        self.load(path)

    def load(self, path: str) -> None:
        """Open one file and index it in the background (testable entry)."""
        self._cancel_threads()
        if self.log is not None:
            self.log.close()
        try:
            self.log = LogFile(path)
        except OSError as e:
            wx.MessageBox(tr('Could not open {path}: {err}', path=path,
                             err=e), self.frame.app_name,
                          wx.OK | wx.ICON_WARNING)
            self.log = None
            return
        self.view = []
        self.hits = []
        self.hit_pos = -1
        self.list.SetItemCount(0)
        self.text_hits.SetLabel('')
        self.text_info.SetLabel(tr('Indexing {path} ...', path=path))
        self._set_busy(True)
        channels = set()
        self._scan_cancel = threading.Event()
        cancel = self._scan_cancel

        def worker():
            def progress(frac):
                wx.CallAfter(self.gauge.SetValue, int(frac * 100))
            log = self.log
            log.scan(on_progress=progress, cancel=cancel)
            for i in range(min(log.line_count, 200_000)):
                e = log.entry_at(i)
                if e is not None:
                    channels.add(e.channel)
            wx.CallAfter(self._scan_done, sorted(channels), cancel.is_set())

        threading.Thread(target=worker, name='log-scan', daemon=True).start()

    def _scan_done(self, channels: list[int], cancelled: bool) -> None:
        self._set_busy(False)
        if self.log is None:
            return
        self.view = list(range(self.log.line_count))
        self.list.SetItemCount(len(self.view))
        self.list.Update()
        names = [tr('All')] + [f'can{c}' for c in channels]
        self.choice_channel.Set(names)
        self.choice_channel.SetSelection(0)
        info = tr('Loaded {lines} lines ({size})',
                  lines=grouped(self.log.line_count),
                  size=format_bytes(self.log.size))
        if self.log.bad_lines:
            info += tr('  |  bad lines skipped: {n}', n=grouped(
                self.log.bad_lines))
        self.text_info.SetLabel(info)
        if cancelled:
            self.frame.set_status(tr('Indexing cancelled'), 0)

    # ------------------------------------------------------------ search --
    def _query(self) -> SearchQuery:
        q = SearchQuery(text=self.text_find.GetValue().strip(),
                        match_regex=self.check_regex.GetValue())
        q.id_from = parse_hex(self.text_id_from.GetValue())
        q.id_to = parse_hex(self.text_id_to.GetValue())
        sel = self.choice_channel.GetSelection()
        if sel > 0:
            label = self.choice_channel.GetString(sel)
            q.channels = {int(label[3:])}
        q.t_from = parse_time(self.text_tfrom.GetValue())
        q.t_to = parse_time(self.text_tto.GetValue())
        return q

    def on_search(self, _event) -> None:
        if self.log is None or self._busy:
            return
        try:
            q = self._query()
        except ValueError:
            wx.MessageBox(tr('Time must be HH:MM:SS or '
                             'YYYY-MM-DD HH:MM:SS'), self.frame.app_name,
                          wx.OK | wx.ICON_WARNING)
            return
        if (q.id_from is not None and q.id_to is not None
                and q.id_from > q.id_to):
            q.id_from, q.id_to = q.id_to, q.id_from
        self._set_busy(True)
        self.text_hits.SetLabel(tr('Searching...'))
        self._search_cancel = threading.Event()
        cancel = self._search_cancel
        log = self.log

        def worker():
            def progress(frac):
                wx.CallAfter(self.gauge.SetValue, int(frac * 100))
            hits = search(log, q, on_progress=progress, cancel=cancel)
            wx.CallAfter(self._search_done, hits, cancel.is_set())

        threading.Thread(target=worker, name='log-search',
                         daemon=True).start()

    def _search_done(self, hits: list[int], cancelled: bool) -> None:
        self._set_busy(False)
        self.hits = hits
        self.hit_pos = -1
        self.view = hits
        self.list.SetItemCount(len(hits))
        self.list.Update()
        if cancelled:
            self.text_hits.SetLabel(tr('Search cancelled'))
        else:
            self.text_hits.SetLabel(tr('{n} match(es)',
                                       n=grouped(len(hits))))

    def on_clear(self, _event) -> None:
        for ctrl in (self.text_find, self.text_id_from, self.text_id_to,
                     self.text_tfrom, self.text_tto):
            ctrl.SetValue('')
        self.check_regex.SetValue(False)
        if self.choice_channel.GetCount():
            self.choice_channel.SetSelection(0)
        if self.log is not None:
            self.view = list(range(self.log.line_count))
            self.list.SetItemCount(len(self.view))
            self.list.Update()
        self.hits = []
        self.hit_pos = -1
        self.text_hits.SetLabel('')

    def _step(self, delta: int) -> None:
        if not self.hits:
            return
        self.hit_pos = (self.hit_pos + delta) % len(self.hits)
        self.list.EnsureVisible(self.hit_pos)
        self.list.SetItemState(self.hit_pos, wx.LIST_STATE_SELECTED,
                               wx.LIST_STATE_SELECTED)

    # ------------------------------------------------------------ helpers --
    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.btn_search.Enable(not busy and self.log is not None)
        self.btn_open.Enable(not busy)
        self.btn_cancel.Enable(busy)
        if not busy:
            self.gauge.SetValue(0)

    def _cancel(self) -> None:
        self._scan_cancel.set()
        self._search_cancel.set()

    def _cancel_threads(self) -> None:
        self._scan_cancel.set()
        self._search_cancel.set()

    def _row_text(self, view_index: int) -> tuple[str, ...]:
        if self.log is None:
            return ()
        try:
            index = self.view[view_index]
        except IndexError:
            return ()
        e = self.log.entry_at(index)
        row1 = str(index + 1)
        if e is None:
            return (row1, '', '', '', '', '', '', '', '', '')
        return (row1, date_text(e.epoch), clock_text(e.epoch, digits=6),
                f'can{e.channel}',
                f'{e.can_id:08X}' if e.is_ext else f'{e.can_id:03X}',
                'EXT' if e.is_ext else 'STD', 'RTR' if e.is_remote else '',
                str(e.dlc), e.hex(), 'FD' if e.is_fd else '')

    def teardown(self) -> None:
        self._cancel_threads()
        if self.log is not None:
            self.log.close()
            self.log = None

    def retranslate(self) -> None:
        for st, text in zip(self._statics,
                            ('Text', 'ID from', 'ID to', 'Channel',
                             'From', 'To')):
            st.SetLabel(tr(text))
        self.btn_open.SetLabel(tr('Open Log...'))
        self.btn_search.SetLabel(tr('Search'))
        self.btn_cancel.SetLabel(tr('Cancel'))
        self.btn_clear.SetLabel(tr('Clear'))
        self.btn_prev.SetLabel(tr('Prev'))
        self.btn_next.SetLabel(tr('Next'))
        self.check_regex.SetLabel(tr('Regex'))
        for i, title in enumerate(column_titles()):
            col = self.list.GetColumn(i)
            col.SetText(title)
            self.list.SetColumn(i, col)


