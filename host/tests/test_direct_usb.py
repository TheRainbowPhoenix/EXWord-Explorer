"""Wire-level tests for the default libusb EXFS transport."""
import ctypes as ct
import struct
import sys
import threading
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from exfs import DirectUSB, USB_HEADER, REQUEST, RESPONSE, CMD_PING, CMD_WRITE, CMD_LIST, RemoteError, remote_path


class FakeLibusb:
    def __init__(self):
        self.sent = []
        self.pending = []
        self.fail_out = False
        self.fail_in = False
    def libusb_error_name(self, rc):
        return b"LIBUSB_ERROR_TIMEOUT"
    def libusb_bulk_transfer(self, dev, ep, buf, size, actual, timeout):
        assert timeout > 0
        actual = ct.cast(actual, ct.POINTER(ct.c_int))
        if ep == 2:
            if self.fail_out:
                return -7
            self.sent.append(ct.string_at(buf,size))
            actual[0] = size
        else:
            if self.fail_in:
                return -7
            data = self.pending.pop(0)
            ct.memmove(buf,data,len(data))
            actual[0] = len(data)
        return 0


def transport():
    usb = DirectUSB.__new__(DirectUSB)
    usb.dev = object()
    usb.verbose = False
    usb.failed = False
    usb.sequence = 0
    usb.out_mps = usb.in_mps = 64
    usb.lock = threading.Lock()
    usb.usb = FakeLibusb()
    return usb


def reply(seq,status=0,data=b"EXFS/1",total=0):
    body = RESPONSE.pack(seq,status,total)+data
    return USB_HEADER.pack(0x100,len(body),2048,b"exfs",b"resp")+body


class DirectUSBTests(unittest.TestCase):
    def test_ping_separate_header_and_payload(self):
        usb=transport()
        usb.usb.pending=[reply(1)[:44],reply(1)[44:]]
        self.assertEqual(usb.exchange(CMD_PING,remote_path("/drv0")),(0,b"EXFS/1"))
        header,payload=usb.usb.sent
        self.assertEqual(USB_HEADER.unpack(header)[:3],(0x100,len(payload),2048))
        self.assertEqual(REQUEST.unpack_from(payload),(1,0,0,6,CMD_PING,0))
        self.assertEqual(payload[14:],remote_path("/drv0"))

    def test_exact_packet_zlp_and_next_sequence(self):
        usb=transport()
        path=remote_path("/drv0/F")
        content=b"x"*(64-14-len(path))
        usb.usb.pending=[reply(1,data=b""),reply(2)]
        usb.exchange(CMD_WRITE,path,length=len(content),data=content)
        self.assertEqual([len(x) for x in usb.usb.sent],[44,64,0])
        self.assertEqual(usb.exchange(CMD_PING,path),(0,b"EXFS/1"))

    def test_timeout_marks_stream_failed_without_retry(self):
        for phase in ("out","in"):
            with self.subTest(phase=phase):
                usb=transport()
                setattr(usb.usb,"fail_"+phase,True)
                with self.assertRaisesRegex(TimeoutError,"USB transfer timed out"):
                    usb.exchange(CMD_PING,remote_path("/drv0"),timeout=.1)
                sent=list(usb.usb.sent)
                with self.assertRaisesRegex(ConnectionError,"restart USB Remote"):
                    usb.exchange(CMD_PING,remote_path("/drv0"))
                self.assertEqual(usb.usb.sent,sent)

    def test_directory_error_does_not_break_transport(self):
        usb=transport()
        usb.usb.pending=[reply(1,-33,b""),reply(2)]
        with self.assertRaises(RemoteError):
            usb.exchange(CMD_LIST,remote_path("/data1"),length=5000)
        self.assertEqual(usb.exchange(CMD_PING,remote_path("/drv0")),(0,b"EXFS/1"))

    def test_wrong_response_id_invalidates_stream(self):
        usb=transport()
        usb.usb.pending=[reply(2)]
        with self.assertRaisesRegex(ConnectionError,"Wrong EXFS response ID"):
            usb.exchange(CMD_PING,remote_path("/drv0"))
        self.assertTrue(usb.failed)
