"""wx.App: single instance, language boot, tray creation, start minimized."""
from __future__ import annotations

import wx

from canrecorder import i18n, settings
from canrecorder.ui.frame import MainFrame
from canrecorder.ui.tray import RecorderTaskBarIcon
from canrecorder.version import APP_NAME


class RecorderApp(wx.App):
    """One window, one tray icon, one instance per user session."""

    def __init__(self, args=None):
        # OnInit() runs inside wx.App.__init__, so everything it reads must
        # exist before the super call.
        self.args = args
        self.frame = None
        self._checker = None
        super().__init__(False)

    def OnInit(self) -> bool:
        self.SetAppName(APP_NAME)
        # Reject a second copy: the tray icon of the first is the way back.
        self._checker = wx.SingleInstanceChecker(
            f'{APP_NAME}-{wx.GetUserId()}')
        if self._checker.IsAnotherRunning():
            wx.MessageBox(
                i18n.tr('{app} is already running - check the system tray '
                        'or the task bar.', app=APP_NAME),
                APP_NAME, wx.OK | wx.ICON_INFORMATION)
            return False
        i18n.set_language(settings.get('language'))
        self.frame = MainFrame(self.args)
        self.frame.tray = RecorderTaskBarIcon(self.frame)
        minimized = (bool(getattr(self.args, 'start_minimized', False))
                     or bool(settings.get('start_minimized')))
        if minimized:
            self.frame.hide_to_tray()
        else:
            self.frame.Show()
        self.SetTopWindow(self.frame)
        return True

    def OnExit(self) -> int:
        if self.frame is not None:
            self.frame._teardown()
        return super().OnExit()
