#!/usr/bin/env python
"""Launch the CAN Recorder GUI from the repository root.

    python run_recorder.py                  # real adapter if present
    python run_recorder.py --simulate       # built-in simulated bus, no hardware
    python run_recorder.py --version        # print the edition and exit
"""
import sys

from canrecorder import main

if __name__ == '__main__':
    sys.exit(main())
