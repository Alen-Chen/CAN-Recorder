"""System-tray presence: hide to background, restore, quick actions."""
from __future__ import annotations

import wx
import wx.adv

from canrecorder.i18n import tr
from canrecorder.ui.widgets import make_icon

ID_SHOW = wx.NewIdRef()
ID_HIDE = wx.NewIdRef()
ID_START = wx.NewIdRef()
ID_STOP = wx.NewIdRef()
ID_FOLDER = wx.NewIdRef()
ID_EXIT = wx.NewIdRef()


class RecorderTaskBarIcon(wx.adv.TaskBarIcon):
    """Menu: Show/Hide, Start/Stop recording, Open log folder, Exit.

    Every handler delegates to MainFrame, so the tray and the menus can never
    drift apart in behaviour.
    """

    def __init__(self, frame):
        super().__init__()
        self.frame = frame
        self.SetIcon(make_icon(16, hollow=True), frame.GetTitle())
        self.Bind(wx.adv.EVT_TASKBAR_LEFT_DCLICK, self.on_show)
        self.Bind(wx.EVT_MENU, lambda e: self.on_show(e), id=ID_SHOW)
        self.Bind(wx.EVT_MENU, lambda e: self.frame.hide_to_tray(), id=ID_HIDE)
        self.Bind(wx.EVT_MENU, lambda e: self.frame.tray_start(), id=ID_START)
        self.Bind(wx.EVT_MENU, lambda e: self.frame.tray_stop(), id=ID_STOP)
        self.Bind(wx.EVT_MENU, lambda e: self.frame.tray_open_folder(),
                  id=ID_FOLDER)
        self.Bind(wx.EVT_MENU, lambda e: self.frame.quit_app(), id=ID_EXIT)

    def BuildMenu(self) -> wx.Menu:
        menu = wx.Menu()
        menu.Append(ID_SHOW, tr('Show {app}', app=self.frame.app_name))
        menu.Append(ID_HIDE, tr('Hide to tray'))
        menu.AppendSeparator()
        menu.Append(ID_START, tr('Start Recording'))
        menu.Append(ID_STOP, tr('Stop Recording'))
        menu.AppendSeparator()
        menu.Append(ID_FOLDER, tr('Open Log Folder'))
        menu.Append(ID_EXIT, tr('Exit'))
        return menu

    def OnPopupMenu(self) -> wx.Menu:
        return self.BuildMenu()

    def refresh_icon(self, recording: bool) -> None:
        tip = self.frame.app_title
        if recording:
            tip += ' - ' + tr('Recording')
        self.SetIcon(make_icon(16, hollow=not recording), tip)

    def on_show(self, _event) -> None:
        self.frame.restore_from_tray()
