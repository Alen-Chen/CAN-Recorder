"""End-to-end: SimulatedBackend -> RecorderSession -> .log on disk."""
import glob
import os
import queue
import tempfile
import time
import unittest
from unittest.mock import patch

from canrecorder.engine.recorder import RecorderSession
from canrecorder.hw.backend import (ChannelConfig, SimulatedBackend,
                                    ZqwlBackend)
from canrecorder.hw.frame import CanFrame
from canrecorder.record.logformat import parse_line
from canrecorder.record.writer import RotationPolicy, make_session_name


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='canrec-e-')

    def test_record_stop_and_parse(self):
        backend = SimulatedBackend(channels=2, rate_per_s=500)
        backend.open()
        configs = [ChannelConfig(channel=0, bitrate='500K'),
                   ChannelConfig(channel=1, bitrate='500K')]
        backend.configure(configs)
        policy = RotationPolicy(base_dir=self.dir,
                                base_name=make_session_name(),
                                max_bytes=5 * (1 << 20))
        session = RecorderSession(backend, configs, policy)
        session.start()
        self.assertTrue(session.running)
        time.sleep(1.2)
        stats = session.stop()
        backend.close()
        self.assertGreater(stats.frames, 50)
        self.assertEqual(stats.dropped, 0)
        parts = sorted(glob.glob(os.path.join(self.dir, 'CANrec_*.log')))
        self.assertEqual(len(parts), stats.files)
        total = 0
        seen_channels = set()
        for part in parts:
            with open(part, 'r', encoding='ascii') as fh:
                for line in fh.read().splitlines():
                    e = parse_line(line)
                    self.assertIsNotNone(e, line)
                    seen_channels.add(e.channel)
                    total += 1
        self.assertEqual(total, stats.frames)
        self.assertEqual(seen_channels, {0, 1})

    def test_rotation_during_record(self):
        backend = SimulatedBackend(channels=1, rate_per_s=20000)
        backend.open()
        configs = [ChannelConfig(channel=0)]
        backend.configure(configs)
        policy = RotationPolicy(base_dir=self.dir, base_name='R',
                                max_bytes=1 << 20)      # 1 MB parts
        session = RecorderSession(backend, configs, policy)
        session.start()
        time.sleep(2.0)
        stats = session.stop()
        self.assertGreater(stats.files, 1)

    def test_zqwl_queue_drops_are_reported(self):
        backend = ZqwlBackend('COM1')
        backend._queues = {0: queue.Queue(maxsize=1)}
        backend._stop.clear()

        def receive():
            backend._stop.set()
            return [CanFrame(), CanFrame()]

        with patch.object(backend._dev, 'receive', side_effect=receive):
            backend._pump()

        session = RecorderSession(
            backend, [], RotationPolicy(self.dir, 'drops', 4096))
        self.assertEqual(backend.dropped, 1)
        self.assertEqual(session.stats_snapshot().dropped, 1)


if __name__ == '__main__':
    unittest.main()
