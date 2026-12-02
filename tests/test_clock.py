"""Tests for high-resolution wall-clock conversion and receive timestamps.

received_at is stamped once per frame at the adapter boundary (device
layer), on the thread that read the frame.
"""
import ctypes
import unittest
from unittest.mock import patch
from typing import cast

from canrecorder import clock
from canrecorder.hw.backend import CanalystBackend
from canrecorder.hw.controlcan import USBCAN, VCI_CAN_OBJ
from canrecorder.hw.frame import CanFrame
from canrecorder.hw.slcan import CanableDevice, LineReader
from canrecorder.hw.zqwl import PacketReader, ZqwlDevice, build_frame_bytes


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

    def test_selftest_passes(self):
        self.assertEqual(clock.selftest(), 0)


class _FakeCom:
    """Hands out one buffered chunk, then silence."""

    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self, _size):
        data, self._payload = self._payload, b''
        return data


class DeviceStampTest(unittest.TestCase):
    """Every hardware family stamps received_at at the adapter boundary."""

    def test_controlcan_stamps_while_reading_the_dll_buffer(self):
        def fake_receive(dev_type, dev_index, channel, buf, maxlen, wait):
            arr = ctypes.cast(buf, ctypes.POINTER(VCI_CAN_OBJ * 2)).contents
            for i, (can_id, byte) in enumerate(((0x123, 0x11), (0x124, 0x22))):
                arr[i].ID = can_id
                arr[i].DataLen = 1
                arr[i].Data[0] = byte
                arr[i].TimeFlag = 1
                arr[i].TimeStamp = 100 + i
            return 2

        dev = USBCAN()
        dev._dll = type('FakeDll', (),
                        {'VCI_Receive': staticmethod(fake_receive)})()
        with patch('canrecorder.hw.controlcan.wall_time',
                   side_effect=[100.000001, 100.000002]):
            rows = dev.receive(0)
        self.assertEqual([r[5] for r in rows], [100.000001, 100.000002])
        self.assertEqual([r[0] for r in rows], [0x123, 0x124])
        self.assertEqual([r[4] for r in rows], [100, 101])

    def test_canalyst_backend_passes_the_stamp_through(self):
        class FakeDevice:
            def receive(self, _channel):
                if _channel != 0:
                    return []
                return [(0x123, b'\x01', False, False, 1, 100.000001),
                        (0x124, b'\x02', False, False, 2, 100.000002)]

        backend = CanalystBackend.__new__(CanalystBackend)
        backend._dev = cast(USBCAN, FakeDevice())
        frames = backend.receive(0)
        self.assertEqual([f.received_at for f in frames],
                         [100.000001, 100.000002])

    def test_zqwl_stamps_as_the_packet_leaves_the_port(self):
        payload = (build_frame_bytes(CanFrame(can_id=0x123, data=b'\x01'))
                   + build_frame_bytes(CanFrame(can_id=0x124, data=b'\x02')))
        dev = ZqwlDevice.__new__(ZqwlDevice)
        dev._com = _FakeCom(payload)
        dev._reader = PacketReader()
        with patch('canrecorder.hw.zqwl.wall_time',
                   side_effect=[200.000001, 200.000002]):
            frames = dev.receive()
        self.assertEqual([f.can_id for f in frames], [0x123, 0x124])
        self.assertEqual([f.received_at for f in frames],
                         [200.000001, 200.000002])

    def test_slcan_stamps_as_the_line_comes_off_the_port(self):
        dev = CanableDevice.__new__(CanableDevice)
        dev._com = _FakeCom(b't123111\rt124122\r')
        dev._lines = LineReader()
        with patch('canrecorder.hw.slcan.wall_time',
                   side_effect=[300.000001, 300.000002]):
            frames = dev.receive()
        self.assertEqual([f.can_id for f in frames], [0x123, 0x124])
        self.assertEqual([f.data for f in frames], [b'\x11', b'\x22'])
        self.assertEqual([f.received_at for f in frames],
                         [300.000001, 300.000002])


if __name__ == '__main__':
    unittest.main()
