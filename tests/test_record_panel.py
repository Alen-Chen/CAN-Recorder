"""Tests for recording-panel row formatting and the live-view refresh path."""
import queue
import unittest
from collections import deque
from unittest import mock

import wx

from canrecorder.engine.recorder import RecorderStats
from canrecorder.hw.frame import CanFrame
from canrecorder.ui.record_panel import RecordPanel, row_of


class RecordPanelTest(unittest.TestCase):
    def test_record_row_clock_shows_microseconds(self):
        frame = CanFrame(received_at=1795161938.243921)
        self.assertRegex(row_of(frame)[0], r'^\d{2}:\d{2}:\d{2}\.\d{6}$')


class _MockFrame:
    """The minimal MainFrame surface RecordPanel touches."""

    simulate = True
    app_name = 'CAN Recorder (test)'

    def set_status(self, text, field=0):
        pass

    def set_counts(self, frames, files):
        pass

    def on_recording_changed(self):
        pass


class _FakeSession:
    """Hands a fixed number of frames to the panel, then reports idle stats."""

    def __init__(self, n_frames, base_id=0x100):
        self.ui_queue = queue.Queue()
        for i in range(n_frames):
            self.ui_queue.put(CanFrame(channel=0, can_id=base_id + i,
                                       data=bytes([i & 0xFF]),
                                       received_at=1795161938.0 + i))

    def stats_snapshot(self):
        return RecorderStats(frames=0)


class LiveViewRefreshTest(unittest.TestCase):
    """The live list must re-query its rows once the deque slides under a
    constant item count.

    ``self.rows`` is a ``deque(maxlen=display_limit)``. Before it fills, every
    tick grows ``len(self.rows)``, so ``SetItemCount`` refreshes the view. Once
    it is full the deque slides (old frames popped left, new ones appended
    right) while ``len`` stays constant - and ``SetItemCount`` is a no-op when
    the count has not changed. Without an explicit invalidate the virtual list
    keeps rendering stale rows: the live view freezes mid-recording.
    """

    @classmethod
    def setUpClass(cls):
        cls._app = wx.GetApp() or wx.App(False)

    def setUp(self):
        self.parent = wx.Frame(None)
        self.panel = RecordPanel(self.parent, _MockFrame())

    def tearDown(self):
        try:
            self.panel.timer.Stop()
        except RuntimeError:
            pass
        self.panel.Destroy()
        self.parent.Destroy()

    def _fill_rows(self, n, limit=50):
        self.panel.rows = deque(maxlen=limit)
        for i in range(n):
            self.panel.rows.append(CanFrame(channel=0, can_id=i,
                                            data=bytes([i & 0xFF]),
                                            received_at=1795161938.0 + i))

    def test_refreshes_when_deque_slides_under_constant_count(self):
        self._fill_rows(50)                       # deque is full
        self.panel.list.SetItemCount(50)          # control count matches len
        self.panel.session = _FakeSession(10)     # 10 more -> deque slides
        with mock.patch.object(self.panel.list, 'Refresh') as refresh, \
                mock.patch.object(self.panel.list, 'RefreshItems') as items:
            self.panel.on_timer(None)
        self.assertTrue(
            refresh.called or items.called,
            'live list was not refreshed after the deque slid under a '
            'constant item count')

    def test_sets_item_count_when_rows_grow(self):
        self._fill_rows(10)                       # deque not yet full
        self.panel.list.SetItemCount(10)
        self.panel.session = _FakeSession(5, base_id=0x200)   # 10 -> 15
        with mock.patch.object(self.panel.list, 'SetItemCount') as set_count:
            self.panel.on_timer(None)
        set_count.assert_called_with(15)


if __name__ == '__main__':
    unittest.main()
