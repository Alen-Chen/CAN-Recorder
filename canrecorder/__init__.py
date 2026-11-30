"""CAN Recorder: record CAN/CANFD buses to candump-style .log files (Windows)."""
from canrecorder.version import __version__


def main(argv=None) -> int:
    """Entry point used by run_recorder.py and python -m canrecorder."""
    from canrecorder.__main__ import run
    return run(argv)
