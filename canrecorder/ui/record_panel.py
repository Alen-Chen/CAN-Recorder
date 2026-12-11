"""Record tab: adapter setup, start/stop, and the live virtual frame list.

The bus threads never touch a widget (see engine.RecorderSession): frames
arrive through the session's UI queue and are drained here by a wx.Timer into
a bounded deque that a virtual wx.ListCtrl renders on demand. A bus flooded
at 1 Mbps therefore costs a handful of visible rows of work per repaint.
"""
from __future__ import annotations

import ctypes
import os
import queue
import subprocess
import time
from collections import deque

import wx

from canrecorder.engine.recorder import RecorderSession
from canrecorder.hw.backend import (BITRATE_CHOICES, BUS_ERRORS, MODES,
                                    ChannelConfig, make_backend)
from canrecorder.hw.detect import (CANALYST, FAMILY_NAMES, AdapterInfo,
                                   detect_adapters)
from canrecorder.hw.frame import CanFrame
from canrecorder.i18n import tr
from canrecorder.record.writer import RotationPolicy, make_session_name
from canrecorder import settings
from canrecorder.ui.widgets import VirtualReportList, grouped

TICK_MS = 100
DRAIN_PER_TICK = 4000
MAX_CHANNELS = 4
COLUMNS = ('Time', 'Ch', 'ID', 'Type', 'RTR', 'DLC', 'Data', 'FD')
COL_WIDTHS = (110, 60, 110, 60, 55, 50, 320, 45)

_SB_VERT = 1
_SIF_ALL = 0x17
_LVM_GETTOPINDEX = 0x1027


class _ScrollInfo(ctypes.Structure):
    _fields_ = [('cbSize', ctypes.c_uint), ('fMask', ctypes.c_uint),
                ('nMin', ctypes.c_int), ('nMax', ctypes.c_int),
                ('nPos', ctypes.c_int), ('nPage', ctypes.c_int),
                ('nTrackPos', ctypes.c_int)]


def column_titles() -> list[str]:
    return [tr('Time'), tr('Ch'), tr('ID'), tr('Type'), tr('RTR'), tr('DLC'),
            tr('Data'), tr('FD')]


def row_of(f: CanFrame) -> tuple[str, ...]:
    from canrecorder.record.logformat import clock_text
    return (clock_text(f.received_at or None, digits=6), f'can{f.channel}',
            f'{f.can_id:08X}' if f.is_ext else f'{f.can_id:03X}',
            'EXT' if f.is_ext else 'STD', 'RTR' if f.is_remote else '',
            str(len(f.data)), f.hex(),
            'FD' if f.is_fd else '')


class RecordPanel(wx.Panel):
    """The recorder front-end; MainFrame owns tray/exit, this owns the session."""

    def __init__(self, parent, frame):
        super().__init__(parent)
        self.frame = frame
        self.backend = None
        self.session: RecorderSession | None = None
        self.rows: deque[CanFrame] = deque(
            maxlen=int(settings.get('display_limit') or 20000))
        self.paused = False
        self._adapters: list[AdapterInfo] = []
        self._statics: list[wx.StaticText] = []
        self._build()
        self.timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.on_timer, self.timer)
        self.timer.Start(TICK_MS)
        self.refresh_adapters()

    def _label(self, _parent, text) -> wx.StaticText:
        st = wx.StaticText(self, label=tr(text))
        self._statics.append(st)
        return st

    def _build(self) -> None:
        outer = wx.BoxSizer(wx.VERTICAL)
        grid = wx.FlexGridSizer(cols=6, vgap=6, hgap=8)
        grid.AddGrowableCol(1, 1)

        self.choice_adapter = wx.ComboBox(self, choices=[],
                                          style=wx.CB_READONLY)
        self.choice_adapter.Bind(wx.EVT_COMBOBOX, self.on_adapter_changed)
        grid.Add(self._label(grid, 'Adapter'), 0, wx.ALIGN_CENTER_VERTICAL)
        grid.Add(self.choice_adapter, 1, wx.EXPAND)
        self.btn_detect = wx.Button(self, label=tr('Detect'))
        grid.Add(self.btn_detect, 0)
        grid.Add(self._label(grid, 'Bitrate'), 0, wx.ALIGN_CENTER_VERTICAL)
        self.choice_bitrate = wx.ComboBox(self, choices=list(BITRATE_CHOICES),
                                          value=str(settings.get('bitrate')),
                                          style=wx.CB_READONLY)
        grid.Add(self.choice_bitrate, 0)
        grid.AddStretchSpacer()

        grid.Add(self._label(grid, 'Mode'), 0, wx.ALIGN_CENTER_VERTICAL)
        self.choice_mode = wx.ComboBox(
            self, choices=[tr('listen-only (passive)'), tr('normal')],
            value=tr('listen-only (passive)'), style=wx.CB_READONLY)
        grid.Add(self.choice_mode, 0)
        grid.Add(self._label(grid, 'Channels'), 0, wx.ALIGN_CENTER_VERTICAL)
        ch_box = wx.BoxSizer(wx.HORIZONTAL)
        self.ch_boxes: list[wx.CheckBox] = []
        for i in range(MAX_CHANNELS):
            box = wx.CheckBox(self, label=tr('CAN{n}', n=i + 1))
            box.SetValue(i == 0)
            self.ch_boxes.append(box)
            ch_box.Add(box, 0, wx.RIGHT, 8)
        grid.Add(ch_box, 0, wx.ALIGN_CENTER_VERTICAL)
        grid.AddStretchSpacer()
        grid.AddStretchSpacer()

        grid.Add(self._label(grid, 'Output folder'), 0,
                 wx.ALIGN_CENTER_VERTICAL)
        self.text_dir = wx.TextCtrl(self, value=settings.default_output_dir(),
                                    size=(260, -1))
        grid.Add(self.text_dir, 1, wx.EXPAND)
        self.btn_browse = wx.Button(self, label=tr('Browse...'))
        grid.Add(self.btn_browse, 0)

        grid.Add(self._label(grid, 'Max file size (MB)'), 0,
                 wx.ALIGN_CENTER_VERTICAL)
        self.spin_max = wx.SpinCtrl(self, min=1, max=4096,
                                    initial=int(settings.get('max_file_mb')))
        grid.Add(self.spin_max, 0)
        grid.AddStretchSpacer()
        outer.Add(grid, 0, wx.ALL, 8)

        btns = wx.BoxSizer(wx.HORIZONTAL)
        self.btn_start = wx.Button(self, label=tr('Start Recording'))
        self.btn_stop = wx.Button(self, label=tr('Stop'))
        self.btn_pause = wx.Button(self, label=tr('Pause display'))
        self.btn_clear = wx.Button(self, label=tr('Clear rows'))
        self.btn_folder = wx.Button(self, label=tr('Open Log Folder'))
        self.chk_autoscroll = wx.CheckBox(self, label=tr('Auto-scroll'))
        self.chk_autoscroll.SetValue(True)
        self.chk_autoscroll.SetToolTip(tr('Follow the newest frames'))
        for b in (self.btn_start, self.btn_stop, self.btn_pause,
                  self.btn_clear, self.btn_folder):
            btns.Add(b, 0, wx.RIGHT, 6)
        btns.Add(self.chk_autoscroll, 0, wx.ALIGN_CENTER_VERTICAL)
        outer.Add(btns, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)

        self.list = VirtualReportList(
            self, wx.LC_REPORT | wx.LC_VIRTUAL, self._row_text)
        for i, title in enumerate(column_titles()):
            self.list.InsertColumn(i, title, width=COL_WIDTHS[i])
        outer.Add(self.list, 1, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        self.SetSizer(outer)

        self.btn_start.Bind(wx.EVT_BUTTON, self.on_start)
        self.btn_stop.Bind(wx.EVT_BUTTON, self.on_stop)
        self.btn_pause.Bind(wx.EVT_BUTTON, self.on_pause)
        self.btn_clear.Bind(wx.EVT_BUTTON, lambda e: self.clear_rows())
        self.btn_folder.Bind(wx.EVT_BUTTON, self.on_folder)
        self.btn_browse.Bind(wx.EVT_BUTTON, self.on_browse)
        self.btn_detect.Bind(wx.EVT_BUTTON, lambda e: self.refresh_adapters())
        self._set_running_ui(False)

    # ----------------------------------------------------------- adapters --
    def refresh_adapters(self) -> None:
        self._adapters = [] if self.frame.simulate else detect_adapters()
        names = [tr('Simulated bus')] if self.frame.simulate else [
            f'{FAMILY_NAMES[a.family]}  {a.port or ("dev " + str(a.dev_index))}'
            for a in self._adapters]
        self.choice_adapter.Set(names)
        if names:
            self.choice_adapter.SetSelection(0)
            self.on_adapter_changed(None)
        else:
            self.frame.set_status(tr(
                'No adapter found - connect one and press Detect'), 0)

    def selected_adapter(self) -> AdapterInfo | None:
        if self.frame.simulate:
            return AdapterInfo('sim', tr('Simulated bus'), 4, True)
        i = self.choice_adapter.GetSelection()
        if i == wx.NOT_FOUND:
            return None
        return self._adapters[i]

    def on_adapter_changed(self, _event) -> None:
        a = self.selected_adapter()
        count = a.channels if a else 1
        for i, box in enumerate(self.ch_boxes):
            box.Show(i < count)
            if i >= count:
                box.SetValue(False)
        self.Layout()

    # ------------------------------------------------------- start / stop --
    def is_recording(self) -> bool:
        return self.session is not None and self.session.running

    def on_start(self, _event) -> None:
        if self.is_recording():
            return
        a = self.selected_adapter()
        if a is None:
            self._error(tr('No adapter selected - press Detect'))
            return
        channels = [i for i, box in enumerate(self.ch_boxes)
                    if box.IsShown() and box.GetValue()]
        if not channels:
            self._error(tr('Select at least one channel'))
            return
        out_dir = self.text_dir.GetValue().strip()
        if not out_dir:
            self._error(tr('Choose an output folder first'))
            return
        bitrate = self.choice_bitrate.GetValue()
        mode = MODES[self.choice_mode.GetSelection()]
        configs = [ChannelConfig(channel=c, bitrate=bitrate, mode=mode)
                   for c in channels]
        try:
            self.backend = make_backend(
                a.family, port=a.port, dev_index=a.dev_index,
                channels=a.channels, simulate=self.frame.simulate)
            self.backend.open()
            self.backend.configure(configs)
        except BUS_ERRORS as e:
            self._teardown_backend()
            self._error(str(e))
            return
        except (ValueError, OSError) as e:
            self._teardown_backend()
            self._error(str(e))
            return
        policy = RotationPolicy(base_dir=out_dir,
                                base_name=make_session_name(),
                                max_bytes=int(self.spin_max.GetValue())
                                << 20)
        settings.set_value('output_dir', out_dir)
        settings.set_value('max_file_mb', int(self.spin_max.GetValue()))
        settings.set_value('bitrate', bitrate)
        self.session = RecorderSession(self.backend, configs, policy)
        try:
            self.session.start()
        except OSError as e:
            self.session = None
            self._teardown_backend()
            self._error(tr('Could not open the output file: {err}', err=e))
            return
        self._set_running_ui(True)
        self.frame.on_recording_changed()
        self.frame.set_status(tr('Recording to {path}',
                                 path=policy.base_dir), 0)

    def on_stop(self, _event) -> None:
        self.stop_recording()

    def stop_recording(self) -> None:
        if self.session is None:
            return
        stats = self.session.stop()
        self.session = None
        self._teardown_backend()
        self._set_running_ui(False)
        self.frame.on_recording_changed()
        self.frame.set_status(tr(
            'Recording stopped - {frames} frames, {files} file(s) saved',
            frames=grouped(stats.frames), files=stats.files), 0)

    def _teardown_backend(self) -> None:
        if self.backend is not None:
            try:
                self.backend.close()
            except BUS_ERRORS:
                pass
            self.backend = None

    def _set_running_ui(self, running: bool) -> None:
        self.btn_start.Enable(not running)
        self.btn_stop.Enable(running)
        self.choice_adapter.Enable(not running)
        self.btn_detect.Enable(not running)
        self.choice_bitrate.Enable(not running)
        self.choice_mode.Enable(not running)
        self.text_dir.Enable(not running)
        self.btn_browse.Enable(not running)
        self.spin_max.Enable(not running)
        for box in self.ch_boxes:
            box.Enable(not running)

    # ---------------------------------------------------------- live view --
    def on_timer(self, _event) -> None:
        if self.session is None:
            return
        drained = 0
        while drained < DRAIN_PER_TICK:
            try:
                f = self.session.ui_queue.get_nowait()
            except queue.Empty:
                break
            drained += 1
            if not self.paused:
                self.rows.append(f)
        if drained and not self.paused:
            # Decide "was at the bottom" BEFORE SetItemCount: once the
            # count grows, the old bottom position no longer satisfies the
            # bottom test and following would never engage.
            follow = self.chk_autoscroll.GetValue() and self._at_bottom()
            n = len(self.rows)
            if n != self.list.GetItemCount():
                self.list.SetItemCount(n)
            if follow:
                self.list.EnsureVisible(n - 1)
            # Once the deque reaches display_limit it slides under a constant
            # item count, and SetItemCount is a no-op when the count has not
            # changed - the list would keep rendering stale rows. Invalidate
            # explicitly so the visible rows are re-queried via OnGetItemText.
            self.list.Refresh()
            self.list.Update()
        s = self.session.stats_snapshot()
        self.frame.set_counts(
            tr('frames {n}', n=grouped(s.frames)),
            tr('files {n}', n=s.files))
        if s.dropped:
            self.frame.set_status(tr('{n} frame(s) dropped - disk or bus too '
                                     'slow', n=grouped(s.dropped)), 0)
        if s.last_error:
            self.frame.set_status(s.last_error, 0)

    def _row_text(self, index: int) -> tuple[str, ...]:
        try:
            return row_of(self.rows[index])
        except IndexError:
            return ()

    def _at_bottom(self) -> bool:
        """True when the viewport already shows the newest row.

        Auto-follow only engages from the bottom, so a user scrolling up
        into history is never yanked back; scrolling back down resumes it.
        Read the first visible row straight from the native control:
        wxMSW's GetScrollPos/GetScrollThumb report 0 for the list view and
        even GetScrollInfo's nPos/nPage proved unreliable in virtual mode,
        so LVM_GETTOPINDEX + viewport height is the dependable
        signal. GetScrollInfo is kept as a fallback.
        """
        count = self.list.GetItemCount()
        if count <= 0:
            return True
        fv = self._first_visible_row()
        if fv is None:
            return self._at_bottom_via_scrollinfo()
        return fv + self._visible_row_count() >= count - 2

    def _first_visible_row(self) -> int | None:
        try:
            fv = int(ctypes.windll.user32.SendMessageW(
                self.list.GetHandle(), _LVM_GETTOPINDEX, 0, 0))
        except Exception:
            return None
        return fv if fv >= 0 else None

    def _visible_row_count(self) -> int:
        height = max(1, self.list.GetClientSize().height)
        rowh = 0
        try:
            rect = self.list.GetItemRect(0)
            if rect is not None and rect.GetHeight() > 0:
                rowh = rect.GetHeight()
        except Exception:
            pass
        if rowh <= 0:
            rowh = max(10, self.list.GetCharHeight() + 6)
        return max(1, height // rowh)

    def _at_bottom_via_scrollinfo(self) -> bool:
        try:
            si = _ScrollInfo()
            si.cbSize = ctypes.sizeof(_ScrollInfo)
            si.fMask = _SIF_ALL
            if not ctypes.windll.user32.GetScrollInfo(
                    self.list.GetHandle(), _SB_VERT, ctypes.byref(si)):
                raise OSError('GetScrollInfo failed')
            if si.nMax <= 0:
                return True                      # no scrollbar: all visible
            return si.nPos + si.nPage >= si.nMax - 1
        except Exception:
            pos = self.list.GetScrollPos(wx.VERTICAL)
            thumb = self.list.GetScrollThumb(wx.VERTICAL)
            rng = self.list.GetScrollRange(wx.VERTICAL)
            return rng <= 0 or pos + thumb >= rng - 1

    def on_pause(self, _event) -> None:
        self.paused = not self.paused
        self.btn_pause.SetLabel(tr('Resume display') if self.paused
                                else tr('Pause display'))

    def clear_rows(self) -> None:
        self.rows.clear()
        self.list.SetItemCount(0)
        self.list.Update()

    def set_display_limit(self, limit: int) -> None:
        self.rows = deque(self.rows, maxlen=limit)
        settings.set_value('display_limit', limit)
        self.list.SetItemCount(len(self.rows))
        self.list.Update()

    # -------------------------------------------------------------- misc --
    def on_browse(self, _event) -> None:
        with wx.DirDialog(self, tr('Select output folder'),
                          defaultPath=self.text_dir.GetValue()) as dlg:
            if dlg.ShowModal() == wx.ID_OK:
                self.text_dir.SetValue(dlg.GetPath())

    def on_folder(self, _event) -> None:
        folder = self.text_dir.GetValue().strip()
        if folder and os.path.isdir(folder):
            subprocess.Popen(['explorer', folder])

    def _error(self, message: str) -> None:
        self.frame.set_status(message, 0)
        wx.MessageBox(message, self.frame.app_name, wx.OK | wx.ICON_WARNING)

    def teardown(self) -> None:
        """Stop everything before the frame is destroyed."""
        try:
            self.timer.Stop()
        except RuntimeError:
            pass
        if self.session is not None:
            try:
                self.session.stop()
            except Exception:
                pass
            self.session = None
        self._teardown_backend()

    def retranslate(self) -> None:
        labels = ['Adapter', 'Bitrate', 'Mode', 'Channels', 'Output folder',
                  'Max file size (MB)']
        for st, text in zip(self._statics, labels):
            st.SetLabel(tr(text))
        self.btn_detect.SetLabel(tr('Detect'))
        self.btn_browse.SetLabel(tr('Browse...'))
        self.btn_start.SetLabel(tr('Start Recording'))
        self.btn_stop.SetLabel(tr('Stop'))
        self.btn_pause.SetLabel(tr('Resume display') if self.paused
                                else tr('Pause display'))
        self.btn_clear.SetLabel(tr('Clear rows'))
        self.btn_folder.SetLabel(tr('Open Log Folder'))
        self.chk_autoscroll.SetLabel(tr('Auto-scroll'))
        self.chk_autoscroll.SetToolTip(tr('Follow the newest frames'))
        for i, box in enumerate(self.ch_boxes):
            box.SetLabel(tr('CAN{n}', n=i + 1))
        self.choice_mode.SetItems([tr('listen-only (passive)'), tr('normal')])
        for i, title in enumerate(column_titles()):
            col = self.list.GetColumn(i)
            col.SetText(title)
            self.list.SetColumn(i, col)




