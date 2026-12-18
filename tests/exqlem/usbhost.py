"""Host side of the exword USB bridge (see hw/sh4/exword.c, "USB function controller").

Frames on the wire: type:u8 len:u16be payload, len counts the payload.
  host->dev  01 RESET | 02 SETUP[8] | 03 OUT[ep, data] | 04 INREQ[ep, max:u16be]
  dev->host  81 IN[ep, data] | 82 STALL[ep] | 83 ACK[ep]
"""
import socket, struct, time


class Stall(Exception):
    pass


class UsbHost:
    def __init__(self, sock, timeout=5.0):
        self.s = sock
        self.s.settimeout(timeout)
        self.buf = b''

    def _send(self, typ, payload=b''):
        self.s.sendall(bytes([typ]) + struct.pack('>H', len(payload)) + payload)

    def _recv(self):
        while True:
            if len(self.buf) >= 3:
                n = struct.unpack('>H', self.buf[1:3])[0]
                if len(self.buf) >= 3 + n:
                    typ, body = self.buf[0], self.buf[3:3 + n]
                    self.buf = self.buf[3 + n:]
                    return typ, body[0], body[1:]
            d = self.s.recv(4096)
            if not d:
                raise EOFError('device closed the bridge')
            self.buf += d

    def reset(self):
        self._send(0x01)
        time.sleep(0.1)

    def control(self, bm, req, val=0, idx=0, length=0, data=b''):
        """One control transfer.  Returns the IN data (b'' for OUT / no-data)."""
        self._send(0x02, struct.pack('<BBHHH', bm, req, val, idx, length))
        out = b''
        if not (bm & 0x80) and data:
            for i in range(0, len(data), 64):
                self._send(0x03, bytes([0]) + data[i:i + 64])
        got_ack = False
        if (bm & 0x80) and length:
            while len(out) < length:
                self._send(0x04, struct.pack('>BH', 0, 64))
                while True:
                    typ, ep, d = self._recv()
                    if typ == 0x81:
                        out += d
                        break
                    if typ == 0x82:
                        raise Stall('control %02x/%02x' % (bm, req))
                    if typ == 0x83:
                        got_ack = True
                        break
                if got_ack or len(d) < 64:
                    break
        while not got_ack:
            typ, ep, d = self._recv()
            if typ == 0x83:
                got_ack = True
            elif typ == 0x82:
                raise Stall('control %02x/%02x' % (bm, req))
        return out[:length]

    def bulk_out(self, ep, data):
        for i in range(0, max(len(data), 1), 64):
            self._send(0x03, bytes([ep]) + data[i:i + 64])

    def bulk_in(self, ep, maxlen=64):
        self._send(0x04, struct.pack('>BH', ep, maxlen))
        while True:
            typ, e, d = self._recv()
            if typ == 0x81:
                return d
            if typ == 0x82:
                raise Stall('bulk ep %d' % ep)

    # --- standard requests -------------------------------------------------
    def get_descriptor(self, typ, idx=0, length=255):
        return self.control(0x80, 6, (typ << 8) | idx, 0, length)

    def set_address(self, a):
        self.control(0x00, 5, a)

    def set_configuration(self, c):
        self.control(0x00, 9, c)

def valid_descriptor_reply(value, length, data):
    """Check a standard descriptor response, including intentionally short reads."""
    kind = value >> 8
    if kind not in (1, 2, 3) or not length:
        return True
    if len(data) < min(length, 2):
        return False
    if len(data) >= 2 and data[1] != kind:
        return False
    if kind == 1:
        return data[0] == 18 and len(data) == min(length, 18)
    if kind == 2:
        if data[0] != 9 or len(data) < min(length, 4):
            return False
        if length < 4:
            return len(data) == length
        total = int.from_bytes(data[2:4], "little")
        return total >= 9 and len(data) == min(length, total)
    return data[0] >= 2 and data[0] % 2 == 0 and len(data) == min(length, data[0])


def configuration_bulk_endpoints(config):
    if not valid_descriptor_reply(0x0200, 65535, config):
        raise ValueError("incomplete USB configuration descriptor")
    endpoints = set()
    offset = 0
    while offset < len(config):
        n = config[offset]
        if n < 2 or offset + n > len(config):
            raise ValueError("invalid USB descriptor at offset %d" % offset)
        if config[offset + 1] == 5:
            if n < 7:
                raise ValueError("truncated USB endpoint descriptor")
            if config[offset + 3] & 3 == 2:
                endpoints.add(config[offset + 2])
        offset += n
    return endpoints


def read_guest_descriptors(host, pid=None, required_bulk=(), attempts=5,
                           report=print, settle=time.sleep):
    """Read live descriptors; retry only completed, invalid enumeration probes.

    A timeout is not retried on the same connection: the previous transaction
    may still have outstanding frames. No configuration or data is synthesized.
    """
    host.reset()
    settle(.25)
    host.set_address(7)
    settle(.25)
    for attempt in range(1, attempts + 1):
        try:
            device = host.get_descriptor(1, 0, 18)
            report(f"USB probe {attempt}: device={device.hex() or '<empty>'}")
            if not valid_descriptor_reply(0x0100, 18, device):
                raise ValueError("invalid device descriptor")
            if pid is not None and device[8:12] != struct.pack("<HH", 0x07cf, pid):
                raise ValueError("unexpected VID/PID")
            header = host.get_descriptor(2, 0, 9)
            report(f"USB probe {attempt}: config header={header.hex() or '<empty>'}")
            if not valid_descriptor_reply(0x0200, 9, header):
                raise ValueError("invalid configuration header")
            total = int.from_bytes(header[2:4], "little")
            config = host.get_descriptor(2, 0, total)
            report(f"USB probe {attempt}: config={config.hex() or '<empty>'}")
            if config[:9] != header:
                raise ValueError("configuration header changed or incomplete read")
            endpoints = configuration_bulk_endpoints(config)
            if not set(required_bulk) <= endpoints:
                raise ValueError("required bulk endpoints missing: %s" % sorted(endpoints))
            if host.buf:
                raise RuntimeError("unexpected trailing USB frames after enumeration")
            return device, config
        except (ValueError, Stall) as exc:
            report(f"USB probe {attempt}/{attempts} rejected: {exc}")
            if host.buf:
                raise RuntimeError("unexpected trailing USB frames; cannot safely retry") from exc
            if attempt == attempts:
                raise RuntimeError("live USB descriptor enumeration failed") from exc
            # A completed SETUP transaction is safe to repeat. Do not reset
            # or send another key into the ROM's active communication dialog.
            settle(.25)
    raise RuntimeError("no USB enumeration attempts configured")


