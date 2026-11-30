"""Round-trip and edge-case tests for the .log line format contract."""
import unittest

from canrecorder.hw.frame import CanFrame
from canrecorder.record.logformat import (LogEntry, clock_text, date_text,
                                          entry_from_frame, format_line,
                                          parse_line)


def entry(**kw):
    base = dict(epoch=1795161938.243921, channel=1, can_id=0x18DA00F1,
                is_ext=True, is_remote=False, is_fd=False, dlc=8,
                data=bytes(range(8)))
    base.update(kw)
    return LogEntry(**base)


class FormatTest(unittest.TestCase):
    def test_canonical_line(self):
        line = format_line(entry())
        self.assertEqual(line, ' (1795161938.243921)  can1  18DA00F1   [8]  '
                               '00 01 02 03 04 05 06 07')

    def test_std_id_and_no_data(self):
        line = format_line(entry(can_id=0x123, is_ext=False, dlc=0,
                                 data=b''))
        self.assertEqual(line, ' (1795161938.243921)  can1       123   [0]')

    def test_remote(self):
        line = format_line(entry(can_id=0x100, is_ext=False, is_remote=True,
                                 dlc=0, data=b''))
        self.assertTrue(line.endswith('  remote request'))

    def test_fd_token(self):
        line = format_line(entry(can_id=0x042, is_ext=False, is_fd=True,
                                 dlc=12, data=bytes(12)))
        self.assertTrue(line.endswith('FD'))


class ParseTest(unittest.TestCase):
    def test_round_trip(self):
        cases = [entry(),
                 entry(can_id=0x7FF, is_ext=False),
                 entry(can_id=0x100, is_ext=False, is_remote=True, dlc=0,
                       data=b''),
                 entry(can_id=0x42, is_ext=False, is_fd=True, dlc=12,
                       data=bytes(range(12))),
                 entry(is_fd=True, dlc=8, data=bytes(8))]
        for e in cases:
            back = parse_line(format_line(e))
            self.assertIsNotNone(back, format_line(e))
            self.assertEqual(back.epoch, e.epoch)
            self.assertEqual(back.channel, e.channel)
            self.assertEqual(back.can_id, e.can_id)
            self.assertEqual(back.is_ext, e.is_ext)
            self.assertEqual(back.is_remote, e.is_remote)
            self.assertEqual(back.is_fd, e.is_fd)
            self.assertEqual(back.data, e.data)

    def test_bad_lines_rejected(self):
        for bad in ('', 'garbage', '(1) can0 123 [0]',
                    ' (1.234567)  can0  1234   [3]  00',
                    ' (1.234567)  can0  123   [4]  00 01',
                    ' (1.234567)  can0  1FF   [0]  remote request  FD',
                    ' (1.234567)  can0  123   [9]  ' + '00 ' * 9,
                    ' (1234567)  can0  123   [0]',
                    ' (1.)  can0  123   [0]'):
            self.assertIsNone(parse_line(bad), bad)

    def test_lenient_stamp_and_spacing(self):
        # Foreign logs (stock candump single spaces, 1-9 fraction digits)
        # must still display instead of rendering as blank rows.
        e = parse_line(' (1795161938.243921) can1 123'
                       ' [8] AA BB CC DD EE FF 11 22')
        self.assertIsNotNone(e)
        self.assertEqual((e.channel, e.can_id, e.dlc), (1, 0x123, 8))
        self.assertEqual(e.data, bytes([0xAA, 0xBB, 0xCC, 0xDD,
                                        0xEE, 0xFF, 0x11, 0x22]))
        e9 = parse_line(' (1795161938.243921123)  can1       123   [2]  AA BB')
        self.assertIsNotNone(e9)
        self.assertAlmostEqual(e9.epoch, 1795161938.243921123, places=6)
        e1 = parse_line(' (1795161938.2)  can0       7FF   [1]  00')
        self.assertIsNotNone(e1)
        self.assertAlmostEqual(e1.epoch, 1795161938.2, places=6)
        # A short fraction is a fraction, not a rejection (regression: the
        # old fixed \d{6} layout rejected it and the row showed blank).
        e2 = parse_line(' (1.23)  can0  123   [0]')
        self.assertIsNotNone(e2)
        self.assertAlmostEqual(e2.epoch, 1.23, places=9)

    def test_frame_to_entry(self):
        f = CanFrame(channel=2, can_id=0x10, data=b'\xaa', is_ext=False,
                     received_at=100.5)
        e = entry_from_frame(f)
        self.assertEqual((e.channel, e.can_id, e.dlc, e.epoch),
                         (2, 0x10, 1, 100.5))

    def test_clock_text(self):
        self.assertEqual(clock_text(None), '--:--:--.---')
        self.assertRegex(clock_text(1795161938.243921),
                         r'^\d\d:\d\d:\d\d\.\d\d\d$')
        # Viewer shows full microsecond resolution in the Time column.
        self.assertRegex(clock_text(1795161938.243921, digits=6),
                         r'^\d\d:\d\d:\d\d\.\d{6}$')
        self.assertEqual(clock_text(None, digits=6), '--:--:--.------')

    def test_date_and_clock_never_raise(self):
        # A nonsensical epoch must yield a placeholder, not an exception:
        # a raise inside OnGetItemText renders the cell blank.
        for bad in (1e30, -1e30, float('inf'), float('nan')):
            self.assertEqual(date_text(bad), '----------')
            self.assertEqual(clock_text(bad), '--:--:--.---')
        self.assertEqual(date_text(None), '----------')
        self.assertRegex(date_text(1795161938.243921), r'^\d{4}-\d\d-\d\d$')

    def test_date_and_clock_survive_system_error(self):
        # Regression: the virtual-list image assertion used to leave a
        # pending wxAssertionError, which made fromtimestamp raise
        # SystemError even for valid epochs. The helpers must swallow it.
        from unittest import mock
        with mock.patch('canrecorder.record.logformat.datetime') as dt:
            dt.datetime.fromtimestamp.side_effect = SystemError(
                'returned a result with an exception set')
            self.assertEqual(date_text(1795770403.077864), '----------')
            self.assertEqual(clock_text(1795770403.077864), '--:--:--.---')
            self.assertEqual(clock_text(1795770403.077864, digits=6),
                             '--:--:--.------')

    def test_fd_data_byte_ambiguity(self):
        # A classic 1-byte frame carrying 0xFD must not be read as an FD
        # token, and a real FD frame keeps its flag.
        classic = CanFrame(can_id=0x1, data=b'\xfd', received_at=1.5)
        e = parse_line(format_line(entry_from_frame(classic)))
        self.assertIsNotNone(e)
        self.assertEqual(e.data, b'\xfd')
        self.assertFalse(e.is_fd)
        fd = CanFrame(can_id=0x1, data=b'\xab', is_fd=True, received_at=1.5)
        e = parse_line(format_line(entry_from_frame(fd)))
        self.assertTrue(e.is_fd)
        self.assertEqual(e.data, b'\xab')



if __name__ == '__main__':
    unittest.main()
