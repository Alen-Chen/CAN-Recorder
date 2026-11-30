"""Regression tests for the live-list auto-scroll position check."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from typing import cast

from canrecorder.ui import record_panel


class AutoScrollTest(unittest.TestCase):
    def test_bottom_check_reads_list_view_top_index(self):
        first_visible = [80]

        class FakeUser32:
            def SendMessageW(self, _handle, message, _wparam, _lparam):
                if message == 0x1027 and _handle == 1 and not _wparam \
                        and not _lparam:
                    return first_visible[0]
                return 0

        class FakeList:
            def GetHandle(self):
                return 1

            def GetItemCount(self):
                return 100

            def GetClientSize(self):
                return SimpleNamespace(height=200)

            def GetItemRect(self, _index):
                return SimpleNamespace(GetHeight=lambda: 10 if _index == 0
                                       else 0)

        class FakePanel:
            def __init__(self):
                self.list = FakeList()

            def _first_visible_row(self):
                return record_panel.RecordPanel._first_visible_row(
                    cast(record_panel.RecordPanel, self))

            def _visible_row_count(self):
                return record_panel.RecordPanel._visible_row_count(
                    cast(record_panel.RecordPanel, self))

        panel = FakePanel()

        with patch.object(record_panel.ctypes, 'windll',
                          SimpleNamespace(user32=FakeUser32())):
            self.assertTrue(record_panel.RecordPanel._at_bottom(
                cast(record_panel.RecordPanel, panel)))
            first_visible[0] = 10
            self.assertFalse(record_panel.RecordPanel._at_bottom(
                cast(record_panel.RecordPanel, panel)))


if __name__ == '__main__':
    unittest.main()
