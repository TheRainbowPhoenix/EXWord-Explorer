"""EXFS transport for ExQlem's raw USB host bridge (not a filesystem mock).

Use with the real TFTP server by passing a Filesystem(ExQlemUSB(...)).
USB setup, OUT and IN traffic all go through the emulated controller.
"""
from __future__ import annotations
import socket
import struct
import threading
import time
from exfs import REQUEST, RESPONSE, MAX_CHUNK, RemoteError

HEADER = struct.Struct("<III16s16s")
class ExQlemUSB:
    def __init__(self, address=("127.0.0.1", 5555), timeout=15):
        self.socket = socket.create_connection(address, timeout)
        self.socket.settimeout(timeout)
        self.lock = threading.Lock()
        self.sequence = 0
        self.buf = bytearray()

    def close(self):
        self.socket.close()

    def _send(self, typ, data=b""):
        self.socket.sendall(struct.pack(">BH", typ, len(data)) + data)

    def _recv(self):
        while True:
            if len(self.buf) >= 3:
                typ, n = struct.unpack_from(">BH", self.buf)
                if len(self.buf) >= 3+n:
                    body = bytes(self.buf[3:3+n])
                    del self.buf[:3+n]
                    return typ, body
            chunk = self.socket.recv(4096)
            if not chunk:
                raise EOFError("ExQlem USB bridge disconnected")
            self.buf.extend(chunk)

    def control(self, typ, req, value=0, index=0, size=0):
        self._send(2, struct.pack("<BBHHH",typ,req,value,index,size))
        data = bytearray()
        ack = False
        if typ & 0x80 and size:
            while len(data) < size:
                self._send(4, struct.pack(">BH",0,64))
                while True:
                    code, body = self._recv()
                    if code == 0x82:
                        raise IOError("USB control endpoint STALL")
                    if code == 0x83:
                        ack=True
                        break
                    if code == 0x81 and body[0] == 0:
                        data.extend(body[1:])
                        break
                if ack or len(body)-1 < 64:break
        while not ack:
            code, body = self._recv()
            if code == 0x82:raise IOError("USB control endpoint STALL")
            if code == 0x83:ack=True
        return bytes(data[:size])

    def connect(self):
        self._send(1)
        time.sleep(.15)
        self.control(0,5,7)
        device=self.control(0x80,6,0x100,size=18)
        cfg=self.control(0x80,6,0x200,size=32)
        if len(device)!=18 or len(cfg)!=32 or bytes([0xff,0x77,0]) not in cfg:
            raise IOError(f"Unexpected USB descriptors: {device.hex()} {cfg.hex()}")
        self.control(0,9,1)
        return device,cfg

    def exchange(self, cmd, path, offset=0, length=0, data=b"", flags=0):
        with self.lock:
            self.sequence=(self.sequence+1)&0xffffffff
            req=REQUEST.pack(self.sequence,offset,length,len(path),cmd,flags)+path+data
            header=HEADER.pack(0x100,len(req),2048,b"exfs",b"req")
            for part in (header,req):
                for i in range(0,len(part),64):
                    # ExQlem checked OUT: only advance after ACK. A guest
                    # with a busy single-buffer FIFO NAKs instead of dropping
                    # the packet. Match the simulator's USB/IP adapter.
                    deadline=time.monotonic()+self.socket.gettimeout()
                    while True:
                        self._send(5,b"\x02"+part[i:i+64])
                        code,body=self._recv()
                        if code==0x83:break
                        if code!=0x85:raise IOError(f"USB OUT error {code:#x} {body.hex()}")
                        if time.monotonic()>=deadline:raise TimeoutError("USB OUT remained NAK")
                        time.sleep(.001)
            raw=bytearray()
            expected=None
            while expected is None or len(raw)<expected:
                self._send(4,struct.pack(">BH",1,64))
                while True:
                    code, body=self._recv()
                    if code==0x82:raise IOError("USB bulk endpoint STALL")
                    if code==0x81 and body[0]==1:
                        raw.extend(body[1:]);break
                if expected is None and len(raw)>=HEADER.size:
                    version,n,_,app,kind=HEADER.unpack_from(raw)
                    if version!=0x100 or n>MAX_CHUNK+12 or app.rstrip(b"\0")!=b"exfs" or kind.rstrip(b"\0")!=b"resp":
                        raise IOError("Invalid fxlink response")
                    expected=HEADER.size+n
            if len(raw)!=expected:raise IOError("Unexpected trailing frame bytes")
            if expected%64==0:
                self._send(4,struct.pack(">BH",1,64))
                while True:
                    code, body=self._recv()
                    if code==0x82:raise IOError("USB bulk ZLP STALL")
                    if code==0x81 and body[0]==1:
                        if len(body)!=1:raise IOError("Expected USB ZLP")
                        break
            seq,status,total=RESPONSE.unpack_from(raw,HEADER.size)
            if seq!=self.sequence:raise IOError("Wrong EXFS response ID")
            if status<0:raise RemoteError(status)
            return total,bytes(raw[HEADER.size+12:])
