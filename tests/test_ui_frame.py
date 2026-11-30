"""Tests for MainFrame close and tray-notification behavior."""
import unittest
from unittest.mock import Mock, patch

import wx

from canrecorder.ui import frame as frame_module


class MainFrameCloseTest(unittest.TestCase):
    def test_close_to_tray_uses_show_balloon_arguments(self):
        tray = Mock()
        frame = Mock()
        frame.record_panel.is_recording.return_value = False
        frame._allow_exit = False
        frame._tray_hinted = False
        frame.tray = tray
        frame.app_title = 'CAN Recorder'
        event = Mock()

        with patch.object(frame_module.settings, 'get', return_value=True):
            frame_module.MainFrame.on_close(frame, event)

        self.assertTrue(frame._tray_hinted)
        frame.hide_to_tray.assert_called_once_with()
        event.Skip.assert_called_once_with()
        args = tray.ShowBalloon.call_args.args
        self.assertEqual(args[0], 'CAN Recorder')
        self.assertIsInstance(args[1], str)
        self.assertEqual(args[2:], (5000, wx.ICON_INFORMATION))


if __name__ == '__main__':
    unittest.main()
