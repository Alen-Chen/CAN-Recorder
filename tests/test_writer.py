"""Rotation, naming and flush behaviour of RotationWriter."""
import glob
import os
import tempfile
import unittest

from canrecorder.record.logformat import parse_line
from canrecorder.record.writer import (RotationPolicy, RotationWriter,
                                       make_session_name, part_name)


class WriterTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='canrec-w-')

    def _lines(self, n, size=60):
        return [' ' + 'x' * (size - 1) for _ in range(n)]

    def test_naming(self):
        self.assertEqual(part_name('CANrec_20261127_143005', 3),
                         'CANrec_20261127_143005_003.log')
        self.assertRegex(make_session_name(),
                         r'^CANrec_\d{8}_\d{6}$')

    def test_rotation(self):
        policy = RotationPolicy(base_dir=self.dir, base_name='S',
                                max_bytes=10_000)
        w = RotationWriter(policy)
        first = w.open()
        self.assertTrue(os.path.isfile(first))
        w.write_lines(self._lines(400))     # ~24 KB -> at least 2 parts
        w.close()
        parts = sorted(glob.glob(os.path.join(self.dir, 'S_*.log')))
        self.assertGreaterEqual(len(parts), 2)
        for p in parts[:-1]:
            self.assertGreaterEqual(os.path.getsize(p), 10_000)
        # LF endings only, no CR anywhere.
        with open(parts[0], 'rb') as fh:
            self.assertNotIn(b'\r', fh.read())

    def test_existing_parts_are_never_overwritten(self):
        policy = RotationPolicy(base_dir=self.dir, base_name='S',
                                max_bytes=10_000)
        first = RotationWriter(policy)
        first_path = first.open()
        first.write_lines(['first session'])
        first.close()

        second = RotationWriter(policy)
        second_path = second.open()
        second.write_lines(['second session'])
        second.close()

        self.assertNotEqual(first_path, second_path)
        with open(first_path, 'rb') as fh:
            self.assertEqual(fh.read(), b'first session\n')
        with open(second_path, 'rb') as fh:
            self.assertEqual(fh.read(), b'second session\n')
        self.assertEqual(second.files_opened, 1)

    def test_min_size_guard(self):
        with self.assertRaises(ValueError):
            RotationPolicy(base_dir=self.dir, base_name='S', max_bytes=10)

    def test_written_lines_parse(self):
        from canrecorder.hw.frame import CanFrame
        from canrecorder.record.logformat import entry_from_frame, format_line
        policy = RotationPolicy(base_dir=self.dir, base_name='P',
                                max_bytes=1 << 20)
        w = RotationWriter(policy)
        path = w.open()
        frames = [CanFrame(channel=i % 3, can_id=i, data=bytes([i & 0xFF]),
                           received_at=1795161938.0 + i / 100)
                  for i in range(300)]
        w.write_lines([format_line(entry_from_frame(f)) for f in frames])
        w.close()
        with open(path, 'r', encoding='ascii') as fh:
            lines = fh.read().splitlines()
        self.assertEqual(len(lines), 300)
        for line in lines:
            self.assertIsNotNone(parse_line(line), line)


if __name__ == '__main__':
    unittest.main()
