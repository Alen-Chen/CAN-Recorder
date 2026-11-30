"""Codec tests for the three adapter families (pure, no hardware)."""
import unittest

from canrecorder.hw import controlcan, slcan, zqwl
from canrecorder.hw.frame import CanFrame


class ControlCanTest(unittest.TestCase):
    def test_bitrate_timing(self):
        self.assertEqual(controlcan.bitrate_to_timing('500K'), (0x00, 0x1C))
        self.assertEqual(controlcan.bitrate_to_timing('1M'), (0x00, 0x14))
        self.assertEqual(controlcan.bitrate_to_timing(250000), (0x01, 0x1C))
        with self.assertRaises(controlcan.ControlCanError):
            controlcan.bitrate_to_timing('333K')


class ZqwlCodecTest(unittest.TestCase):
    def test_config_packet_examples(self):
        # The two byte-exact examples from the vendor PDF.
        pkt = zqwl.build_config(zqwl.FUNC_CAN_PARAM, zqwl.RW_WRITE,
                                zqwl.can_param_payload(0, '250K',
                                                       data_bitrate='500K'))
        self.assertEqual(pkt.hex().upper(),
                         ('493B4257000045' + '00' * 13 + '452E'))
        pkt = zqwl.build_config(zqwl.FUNC_SYS_CTRL, zqwl.RW_WRITE,
                                zqwl.sys_ctrl_payload(enabled=[0],
                                                       apply=True))
        self.assertEqual(pkt.hex().upper(),
                         ('493B4457010001' + '00' * 13 + '452E'))

    def test_frame_round_trip(self):
        for f in (CanFrame(can_id=0x123, data=b'\x11\x22'),
                  CanFrame(can_id=0x18DB33F1, data=bytes(64), is_ext=True,
                           is_fd=True, bitrate_switch=True, channel=3),
                  CanFrame(can_id=0x100, is_remote=True, channel=1)):
            raw = zqwl.build_frame_bytes(f)
            back, used = zqwl.parse_frame_bytes(raw)
            self.assertEqual(used, len(raw))
            self.assertEqual(back.can_id, f.can_id)
            self.assertEqual(back.data, f.data)
            self.assertEqual(back.channel, f.channel)
            self.assertEqual(back.is_ext, f.is_ext)
            self.assertEqual(back.is_remote, f.is_remote)
            self.assertEqual(back.is_fd, f.is_fd)
            self.assertEqual(back.bitrate_switch, f.bitrate_switch)

    def test_deframer_resync(self):
        good = zqwl.build_frame_bytes(CanFrame(can_id=7, data=b'\xAB'))
        rdr = zqwl.PacketReader()
        out = rdr.feed(b'\x00\xff\x10' + good + good[:5])
        self.assertEqual(len(out), 1)
        out = rdr.feed(good[5:])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].can_id, 7)

    def test_heartbeat_consumed(self):
        hb = bytes((0x5A, 0xFF)) + bytes(15)
        rdr = zqwl.PacketReader()
        self.assertEqual(rdr.feed(hb), [])

    def test_bad_bitrate(self):
        with self.assertRaises(zqwl.ZqwlError):
            zqwl.arb_code('333K')


class SlcanCodecTest(unittest.TestCase):
    def test_encode_vectors(self):
        # Byte-exact lines from the firmware documentation.
        self.assertEqual(slcan.encode_frame(
            CanFrame(can_id=0x123, data=b'\x11\x22\x33\x44')),
            't123411223344\r')
        self.assertEqual(slcan.encode_frame(CanFrame(can_id=0x7FF)),
                         't7FF0\r')
        self.assertEqual(slcan.encode_frame(
            CanFrame(can_id=0x123, is_remote=True)), 'r123\r')
        self.assertEqual(slcan.encode_frame(
            CanFrame(can_id=0x18DAF110, data=bytes(range(12)), is_ext=True,
                     is_fd=True, bitrate_switch=True)),
            'B18DAF1109000102030405060708090A0B\r')

    def test_decode_round_trip(self):
        for f in (CanFrame(can_id=0x321, data=b'\xDE\xAD'),
                  CanFrame(can_id=0x1ABCDEF, data=b'\x01' * 6, is_ext=True),
                  CanFrame(can_id=0x123, is_remote=True),
                  CanFrame(can_id=0x321, data=bytes(48), is_fd=True)):
            line = slcan.encode_frame(f).rstrip('\r')
            back = slcan.decode_frame(line)
            self.assertIsNotNone(back, line)
            self.assertEqual(back.can_id, f.can_id)
            self.assertEqual(back.data, f.data)
            self.assertEqual(back.is_ext, f.is_ext)
            self.assertEqual(back.is_remote, f.is_remote)
            self.assertEqual(back.is_fd, f.is_fd)

    def test_line_reader_cr_less_answer(self):
        rdr = slcan.LineReader()
        # 'E' answer has no CR; a following frame must not be glued to it.
        out = rdr.feed(b'CANable Error Register: 0'
                       + b't123411223344\r')
        self.assertEqual(out, ['CANable Error Register: 0',
                               't123411223344'])

    def test_bad_inputs(self):
        self.assertIsNone(slcan.decode_frame('Z123'))
        self.assertIsNone(slcan.decode_frame('t1239'))     # dlc>8 classic
        with self.assertRaises(slcan.CanableError):
            slcan.sbcode_for('75K')
        with self.assertRaises(slcan.CanableError):
            slcan.encode_frame(CanFrame(can_id=1, data=bytes(11),
                                        is_fd=True))


if __name__ == '__main__':
    unittest.main()
