"""Tests for high-resolution wall-clock conversion and receive timestamps."""
import ctypes
import unittest
from unittest.mock import patch
from typing import cast

from canrecorder import clock
from canrecorder.hw.backend import CanalystBackend
from canrecorder.hw.controlcan import USBCAN


class ClockTest(unittest.TestCase):
    def test_wall_time_converts_windows_filetime(self):
        expected = 1_795_161_938 * clock._FILETIME_TICKS_PER_SECOND + 2_439_210
        filetime = expected + clock._FILETIME_UNIX_EPOCH

        def fake_system_time(output):
            value = ctypes.cast(
                output, ctypes.POINTER(clock._FileTime)).contents
            value.low = filetime & 0xFFFFFFFF
            value.high = filetime >> 32

        with patch.object(clock, '_get_system_time_precise',
                          fake_system_time):
            self.assertAlmostEqual(clock.wall_time(), 1_795_161_938.243921,
                                   places=6)

    def test_batch_frames_get_individual_receive_times(self):
        class FakeDevice:
            def receive(self, _channel):
                if _channel != 0:
                    return []
                return [(0x123, b'\x01', False, False, 1),
                        (0x124, b'\x02', False, False, 2)]

        backend = CanalystBackend.__new__(CanalystBackend)
        backend._dev = cast(USBCAN, FakeDevice())
        with patch('canrecorder.hw.backend.wall_time',
                   side_effect=[100.000001, 100.000002]):
            frames = backend.receive(0)

        self.assertEqual([frame.received_at for frame in frames],
                         [100.000001, 100.000002])


if __name__ == '__main__':
    unittest.main()
