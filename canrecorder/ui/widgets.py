"""Shared UI helpers: number formatting, byte sizes, the app icon."""
from __future__ import annotations

import wx
import wx.svg

from canrecorder.ui.icon_art import ICON_ART_SIZE, icon_svg

def grouped(count: int) -> str:
    """10000 -> '10 000'. A plain space, so the look never follows OS locale."""
    return f'{int(count):,}'.replace(',', ' ')


def format_bytes(n: int) -> str:
    """Human byte size for the status bar and viewer header."""
    n = max(0, int(n))
    for unit, div in ((' GB', 1 << 30), (' MB', 1 << 20), (' KB', 1 << 10)):
        if n >= div:
            return f'{n / div:.1f}{unit}'
    return f'{n} B'


class VirtualReportList(wx.ListCtrl):
    """wx.LC_VIRTUAL report list fed by a get_row(index) -> tuple[str] callback.

    Phoenix exposes virtual mode as the OnGetItemText override (there is no
    EVT_LIST_GET_ITEM to bind), so the data source stays a plain callable and
    only visible rows are ever stringified.
    """

    def __init__(self, parent, style, get_row):
        super().__init__(parent, style=style)
        self._get_row = get_row
        self.AssignImageList(wx.ImageList(1, 1), wx.IMAGE_LIST_SMALL)

    def OnGetItemText(self, item: int, col: int) -> str:
        row = self._get_row(item)
        if not row:
            return ''
        return row[col] if 0 <= col < len(row) else ''

    # Virtual mode with an assigned image list makes wxWidgets assert unless
    # the image callbacks are overridden too; -1 means "no image". Without
    # these the assertion leaves a pending wxAssertionError on every paint,
    # and the next C call in OnGetItemText blows up with SystemError.
    def OnGetItemColumnImage(self, item: int, col: int) -> int:
        return -1

    def OnGetItemImage(self, item: int) -> int:
        return -1



def make_icon(size: int = 32, hollow: bool = False) -> wx.Icon:
    """Render the CAN/anime artwork at the requested window or tray size."""
    svg = wx.svg.SVGimage.CreateFromBytes(icon_svg(hollow).encode('utf-8'))
    bmp = svg.ConvertToBitmap(scale=size / ICON_ART_SIZE,
                              width=size, height=size)
    icon = wx.Icon()
    icon.CopyFromBitmap(bmp)
    return icon
