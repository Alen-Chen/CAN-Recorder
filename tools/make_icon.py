"""Render the shared app artwork into a multi-resolution Windows icon."""
from __future__ import annotations

import os
import struct
import sys

import wx
import wx.svg

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from canrecorder.ui.icon_art import ICON_ART_SIZE, icon_svg

SIZES = (16, 32, 48, 256)


def render(size: int) -> tuple[bytes, bytes]:
    """Render bottom-up BGRA pixels and the ICO transparency mask."""
    svg = wx.svg.SVGimage.CreateFromBytes(icon_svg().encode('utf-8'))
    image = svg.ConvertToBitmap(scale=size / ICON_ART_SIZE,
                                width=size, height=size).ConvertToImage()
    rgb = image.GetData()
    if not image.HasAlpha():
        image.InitAlpha()
    alpha = image.GetAlpha()
    xor_rows = []
    mask_rows = []
    mask_stride = ((size + 31) // 32) * 4
    for y in range(size - 1, -1, -1):
        xor_row = bytearray()
        mask_row = bytearray(mask_stride)
        for x in range(size):
            rgb_index = (y * size + x) * 3
            alpha_index = y * size + x
            pixel_alpha = alpha[alpha_index]
            xor_row.extend((rgb[rgb_index + 2], rgb[rgb_index + 1],
                            rgb[rgb_index], pixel_alpha))
            if pixel_alpha == 0:
                mask_row[x // 8] |= 0x80 >> (x % 8)
        xor_rows.append(bytes(xor_row))
        mask_rows.append(bytes(mask_row))
    return b''.join(xor_rows), b''.join(mask_rows)


def build_ico(path: str) -> None:
    images = [(s, render(s)) for s in SIZES]
    out = bytearray(struct.pack('<HHH', 0, 1, len(images)))
    offset = 6 + 16 * len(images)
    for size, (pixels, mask) in images:
        image_size = len(pixels) + len(mask)
        out += struct.pack('<BBBBHHII', size % 256, size % 256, 0, 0, 1, 32,
                           image_size + 40, offset)
        offset += image_size + 40
    for size, (pixels, mask) in images:
        out += struct.pack('<IiiHHIIiiII', 40, size, size * 2, 1, 32, 0,
                           len(pixels) + len(mask), 0, 0, 0, 0)
        out += pixels
        out += mask
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as fh:
        fh.write(bytes(out))


def main() -> int:
    app = wx.App(False)
    out = os.path.join(ROOT, 'assets', 'icon.ico')
    try:
        build_ico(out)
        print(f'wrote {out} ({os.path.getsize(out)} bytes)')
    finally:
        app.Destroy()
    return 0


if __name__ == '__main__':
    sys.exit(main())
