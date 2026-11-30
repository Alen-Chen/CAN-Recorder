"""mmap reader index + search filters."""
import os
import tempfile
import threading
import unittest

from canrecorder.hw.frame import CanFrame
from canrecorder.record.logformat import entry_from_frame, format_line
from canrecorder.record.reader import LogFile
from canrecorder.record.search import SearchQuery, search


def make_log(n=5000):
    fd, path = tempfile.mkstemp(prefix='canrec-r-', suffix='.log')
    os.close(fd)
    with open(path, 'wb') as fh:
        for i in range(n):
            f = CanFrame(channel=i % 3, can_id=i % 0x800,
                         data=bytes([i & 0xFF]),
                         is_ext=(i % 7 == 0),
                         is_remote=(i % 50 == 0),
                         received_at=1795161938.0 + i / 1000)
            fh.write((format_line(entry_from_frame(f)) + '\n').encode())
        fh.write(b'this line is garbage\n')
    return path, n


class ReaderSearchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.path, cls.n = make_log()
        cls.log = LogFile(cls.path)
        cls.log.scan()

    @classmethod
    def tearDownClass(cls):
        cls.log.close()
        os.unlink(cls.path)

    def test_index_counts(self):
        self.assertEqual(self.log.line_count, self.n + 1)
        self.assertEqual(self.log.entry_at(0).can_id, 0)
        self.assertIsNone(self.log.entry_at(self.n))    # the garbage line

    def test_lazy_parse(self):
        e = self.log.entry_at(4999)
        self.assertEqual(e.channel, 4999 % 3)
        self.assertEqual(e.can_id, 4999 % 0x800)

    def test_text_search(self):
        hits = search(self.log, SearchQuery(text='remote request'))
        self.assertEqual(len(hits), len(range(0, self.n, 50)))

    def test_regex_search(self):
        hits = search(self.log, SearchQuery(text=r'FFFAA',
                                            match_regex=True))
        self.assertEqual(hits, [])   # no 5-hex-char run exists in these rows


    def test_id_range_and_channel(self):
        q = SearchQuery(id_from=0x10, id_to=0x1F, channels={1})
        hits = search(self.log, q)
        for i in hits:
            e = self.log.entry_at(i)
            self.assertTrue(0x10 <= e.can_id <= 0x1F)
            self.assertEqual(e.channel, 1)
        self.assertTrue(hits)

    def test_time_window(self):
        q = SearchQuery(t_from=1795161938.1, t_to=1795161938.2)
        hits = search(self.log, q)
        self.assertTrue(hits)
        for i in hits[:20]:
            e = self.log.entry_at(i)
            self.assertGreaterEqual(e.epoch, 1795161938.1)
            self.assertLessEqual(e.epoch, 1795161938.2)

    def test_cancel(self):
        cancel = threading.Event()
        cancel.set()
        self.assertEqual(search(self.log, SearchQuery(text='can'),
                                cancel=cancel), [])

    def test_empty_file(self):
        fd, path = tempfile.mkstemp(prefix='canrec-empty-', suffix='.log')
        os.close(fd)
        try:
            log = LogFile(path)
            self.assertEqual(log.scan(), 0)
            self.assertEqual(log.line_count, 0)
            self.assertEqual(log.raw_line(0), b'')
            log.close()
        finally:
            os.unlink(path)


if __name__ == '__main__':
    unittest.main()
