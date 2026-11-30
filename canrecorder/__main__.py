"""CLI entry: python -m canrecorder [--simulate] [--start-minimized] [--version]."""
from __future__ import annotations

import argparse
import sys


def build_parser() -> argparse.ArgumentParser:
    from canrecorder.version import format_version_line
    ap = argparse.ArgumentParser(prog='canrecorder',
                                 description=format_version_line())
    ap.add_argument('--simulate', action='store_true',
                    help='use the built-in simulated bus, never touch hardware')
    ap.add_argument('--start-minimized', action='store_true',
                    help='start hidden in the system tray')
    ap.add_argument('--version', action='store_true',
                    help='print the version and exit')
    return ap


def run(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.version:
        from canrecorder.version import format_version_line
        print(format_version_line())
        return 0
    import wx  # deferred so --version stays headless
    from canrecorder.ui.app import RecorderApp
    app = RecorderApp(args)
    return app.MainLoop()


if __name__ == '__main__':
    sys.exit(run())
