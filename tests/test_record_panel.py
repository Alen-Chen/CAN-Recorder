"""Tests for recording-panel row formatting."""
import unittest

from canrecorder.hw.frame import CanFrame
from canrecorder.ui.record_panel import row_of


class RecordPanelTest(unittest.TestCase):
    def test_record_row_clock_shows_microseconds(self):
        frame = CanFrame(received_at=1795161938.243921)
        self.assertRegex(row_of(frame)[0], r'^\d{2}:\d{2}:\d{2}\.\d{6}$')


if __name__ == '__main__':
    unittest.main()
