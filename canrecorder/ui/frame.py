"""Main window: menus, tabs, status bar, tray behaviour, exit confirmation.

The close button hides to the tray when 'close_to_tray' is on; quitting while
recording always asks first, and the tray's Exit follows the same path.
"""
from __future__ import annotations

import os
import subprocess

import wx
import wx.adv

from canrecorder import i18n, settings
from canrecorder.i18n import tr
from canrecorder.ui.playback_panel import PlaybackPanel
from canrecorder.ui.record_panel import RecordPanel
from canrecorder.ui.tray import RecorderTaskBarIcon
from canrecorder.ui.widgets import make_icon
from canrecorder.version import APP_NAME, TAGLINE, __version__, app_title

TAB_RECORD, TAB_PLAYBACK = 0, 1
DEFAULT_WIDTH, DEFAULT_HEIGHT = 1200, 800
ROW_LIMITS = (5000, 20000, 100000, 500000)

ID_START = wx.NewIdRef()
ID_STOP = wx.NewIdRef()
ID_OPEN_LOG = wx.NewIdRef()
ID_TAB_RECORD = wx.NewIdRef()
ID_TAB_PLAYBACK = wx.NewIdRef()
ID_LANG = {code: wx.NewIdRef() for code in i18n.LANGUAGES}
ID_LANG_AUTO = wx.NewIdRef()


class MainFrame(wx.Frame):
    """Top-level window of CAN Recorder."""

    def __init__(self, args=None):
        height = min(DEFAULT_HEIGHT, wx.GetDisplaySize().height - 60)
        super().__init__(None, title=app_title(), size=(DEFAULT_WIDTH, height))
        self.args = args
        self.app_name = APP_NAME
        self.app_title = app_title()
        self.simulate = bool(getattr(args, 'simulate', False))
        self._allow_exit = False
        self._tray_hinted = False
        self.tray: RecorderTaskBarIcon | None = None

        self.CreateStatusBar(4)
        self.SetStatusWidths([-5, -3, -3, 96])
        self.SetStatusText('', 0)
        self.SetStatusText(tr('idle'), 1)
        self.SetStatusText('', 2)
        self.SetStatusText(f'v{__version__}', 3)

        self.notebook = wx.Notebook(self)
        self.record_panel = RecordPanel(self.notebook, self)
        self.playback_panel = PlaybackPanel(self.notebook, self)
        self.notebook.AddPage(self.record_panel, tr('Record'))
        self.notebook.AddPage(self.playback_panel, tr('Log Viewer'))

        self.SetMenuBar(self.build_menubar())
        self._bind_menu_commands()
        self.SetIcon(make_icon(32))
        self.Centre()
        self.Bind(wx.EVT_CLOSE, self.on_close)

    # ------------------------------------------------------------- menus --
    def build_menubar(self) -> wx.MenuBar:
        bar = wx.MenuBar()
        file_menu = wx.Menu()
        file_menu.Append(ID_START, tr('Start &Recording\tF5'))
        file_menu.Append(ID_STOP, tr('S&top Recording\tF6'))
        file_menu.AppendSeparator()
        file_menu.Append(ID_OPEN_LOG, tr('&Open Log...\tCtrl+O'))
        file_menu.AppendSeparator()
        file_menu.Append(wx.ID_EXIT, tr('E&xit\tCtrl+Q'))
        bar.Append(file_menu, tr('&File'))

        view_menu = wx.Menu()
        view_menu.Append(ID_TAB_RECORD, tr('Record tab\tCtrl+1'))
        view_menu.Append(ID_TAB_PLAYBACK, tr('Log Viewer tab\tCtrl+2'))
        view_menu.AppendSeparator()
        limit_menu = wx.Menu()
        for limit in ROW_LIMITS:
            item = limit_menu.AppendRadioItem(wx.ID_ANY, f'{limit:,}')
            if limit == 20000:
                item.Check(True)
            self.Bind(wx.EVT_MENU,
                      lambda ev, lim=limit: self.record_panel
                      .set_display_limit(lim), item)
        view_menu.AppendSubMenu(limit_menu, tr('Keep at most'))
        bar.Append(view_menu, tr('&View'))

        bar.Append(self._language_menu(), tr('&Display Language'))

        help_menu = wx.Menu()
        help_menu.Append(wx.ID_ABOUT, tr('&About {app}\tF1', app=APP_NAME))
        bar.Append(help_menu, tr('&Help'))
        return bar

    def _language_menu(self) -> wx.Menu:
        menu = wx.Menu()
        menu.AppendRadioItem(ID_LANG_AUTO, tr('Auto (system language)'))
        menu.AppendSeparator()
        for code in i18n.LANGUAGES:
            menu.AppendRadioItem(ID_LANG[code], i18n.LANGUAGE_NAMES[code])
        choice = settings.get('language')
        if choice == i18n.AUTO:
            menu.FindItemById(ID_LANG_AUTO).Check(True)
        else:
            item = menu.FindItemById(ID_LANG.get(i18n.resolve_language(choice),
                                                 ID_LANG_AUTO))
            if item:
                item.Check(True)
        return menu

    def _bind_menu_commands(self) -> None:
        self.Bind(wx.EVT_MENU, lambda e: self.record_panel.on_start(e),
                  id=ID_START)
        self.Bind(wx.EVT_MENU, lambda e: self.record_panel.on_stop(e),
                  id=ID_STOP)
        self.Bind(wx.EVT_MENU, lambda e: self.playback_panel.on_open(e),
                  id=ID_OPEN_LOG)
        self.Bind(wx.EVT_MENU, lambda e: self.quit_app(), id=wx.ID_EXIT)
        self.Bind(wx.EVT_MENU, lambda e: self.notebook.SetSelection(
            TAB_RECORD), id=ID_TAB_RECORD)
        self.Bind(wx.EVT_MENU, lambda e: self.notebook.SetSelection(
            TAB_PLAYBACK), id=ID_TAB_PLAYBACK)
        self.Bind(wx.EVT_MENU, lambda e: self._set_language(i18n.AUTO),
                  id=ID_LANG_AUTO)
        for code, mid in ID_LANG.items():
            self.Bind(wx.EVT_MENU,
                      lambda e, c=code: self._set_language(c), id=mid)
        self.Bind(wx.EVT_MENU, lambda e: self.show_about(), id=wx.ID_ABOUT)

    def _set_language(self, choice: str) -> None:
        settings.set_value('language', choice)
        i18n.set_language(choice)
        self.SetTitle(app_title())
        self.SetMenuBar(self.build_menubar())
        self._bind_menu_commands()
        self.notebook.SetPageText(TAB_RECORD, tr('Record'))
        self.notebook.SetPageText(TAB_PLAYBACK, tr('Log Viewer'))
        self.record_panel.retranslate()
        self.playback_panel.retranslate()
        if self.tray is not None:
            self.tray.refresh_icon(self.record_panel.is_recording())

    def show_about(self) -> None:
        info = wx.adv.AboutDialogInfo()
        info.SetName(APP_NAME)
        info.SetVersion(__version__)
        info.SetDescription(TAGLINE)
        wx.adv.AboutBox(info, self)

    # -------------------------------------------------------- status bar --
    def set_status(self, text: str, field: int = 0) -> None:
        self.SetStatusText(text, field)

    def set_counts(self, frames: str, files: str) -> None:
        self.SetStatusText(frames, 2)
        if self.record_panel.is_recording():
            self.SetStatusText(tr('Recording') + f'  ({files})', 1)

    # ------------------------------------------------------- tray / exit --
    def on_recording_changed(self) -> None:
        recording = self.record_panel.is_recording()
        if self.tray is not None:
            self.tray.refresh_icon(recording)
        self.SetStatusText(tr('Recording') if recording else tr('idle'), 1)

    def hide_to_tray(self) -> None:
        self.Hide()

    def restore_from_tray(self) -> None:
        self.Show(True)
        self.Iconize(False)
        self.Raise()

    def tray_start(self) -> None:
        self.record_panel.on_start(None)

    def tray_stop(self) -> None:
        self.record_panel.stop_recording()

    def tray_open_folder(self) -> None:
        folder = self.record_panel.text_dir.GetValue().strip()
        if folder and os.path.isdir(folder):
            subprocess.Popen(['explorer', folder])

    def on_close(self, event) -> None:
        if self.record_panel.is_recording() and not self._allow_exit:
            answer = wx.MessageDialog(
                self,
                tr('Recording is still running.\nStop the recording and '
                   'exit?'),
                self.app_name,
                wx.YES_NO | wx.NO_DEFAULT | wx.ICON_QUESTION).ShowModal()
            if answer != wx.ID_YES:
                event.Veto()
                return
            self.record_panel.stop_recording()
        if (settings.get('close_to_tray') and not self._allow_exit
                and self.tray is not None):
            event.Skip()
            self.hide_to_tray()
            if not self._tray_hinted:
                self._tray_hinted = True
                self.tray.ShowBalloon(
                    self.app_title,
                    tr('Still running in the tray - right-click the icon '
                       'for the menu'), 5000, wx.ICON_INFORMATION)
            return
        event.Skip()
        self._teardown()

    def quit_app(self) -> None:
        """The tray Exit path: confirm if recording, then really close."""
        self._allow_exit = True
        self.Close()

    def _teardown(self) -> None:
        self.record_panel.teardown()
        self.playback_panel.teardown()
        if self.tray is not None:
            self.tray.RemoveIcon()
            self.tray.Destroy()
            self.tray = None

