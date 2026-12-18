#!/usr/bin/env python3
"""Export a live ExQlem USB device over standard USB/IP 1.1.1.

Linux: sudo modprobe vhci_hcd; sudo usbip attach -r 127.0.0.1 -b 1-1.
The OS and libusb see a real virtual USB bus. Descriptors and all control
and bulk payloads come from the guest. No OBEX or EXFS emulation.
Localhost only. One attached client, non-isochronous devices.
"""
import argparse
import asyncio
import errno
import socket
import struct
import time

from usbhost import UsbHost, read_guest_descriptors, valid_descriptor_reply

VERSION = 0x0111
BUSID = b"1-1"
COMMON = struct.Struct("!HHI")
DEVICE = struct.Struct("!256s32sIIIHHHBBBBBB")
SUBMIT = struct.Struct("!IIIIIiiiii8s")
REPLY = struct.Struct("!IIIIIiiiii8s")
MAX_URB = 16 * 1024 * 1024


class USBError(Exception):
    def __init__(self, status):
        self.status = status


def descriptors(device, config):
    if len(device) != 18 or device[:2] != b"\x12\x01":
        raise ValueError("invalid guest USB device descriptor")
    if len(config) < 9 or config[1] != 2 or len(config) != int.from_bytes(config[2:4], "little"):
        raise ValueError("invalid guest USB configuration descriptor")
    endpoints = {}
    interfaces = {}
    pos = 0
    while pos < len(config):
        n = config[pos]
        if n < 2 or pos + n > len(config):
            raise ValueError("truncated descriptor")
        d = config[pos:pos+n]
        if d[1] == 4 and n >= 9 and d[3] == 0:
            interfaces[d[2]] = d[5:8] + b"\0"
        if d[1] == 5 and n >= 7:
            if d[3] & 3 not in (2, 3):
                raise ValueError("only bulk and interrupt endpoints supported")
            endpoints[d[2]] = int.from_bytes(d[4:6], "little") & 0x7ff
        pos += n
    if len(interfaces) != config[4] or any(n not in (8, 16, 32, 64, 512) for n in endpoints.values()):
        raise ValueError("unsupported USB configuration")
    vid, pid, revision = struct.unpack_from("<HHH", device, 8)
    speed = 3 if any(n == 512 for n in endpoints.values()) else 2
    export = DEVICE.pack(b"/sys/devices/virtual/exqlem/1-1", BUSID, 1, 1, speed,
                         vid, pid, revision, *device[4:7], config[5], device[17], config[4])
    return export, b"".join(interfaces.values()), endpoints


class Bridge:
    def __init__(self, reader, writer, device, config):
        self.reader, self.writer = reader, writer
        self.export, self.interfaces, self.endpoints = descriptors(device, config)
        self.max0 = device[7]
        self.queues = [asyncio.Queue() for _ in range(16)]
        self.locks = [asyncio.Lock() for _ in range(16)]
        self.client = False
        self.closed = asyncio.Event()

    def send(self, code, payload=b""):
        self.writer.write(struct.pack("!BH", code, len(payload)) + payload)

    async def receive(self, ep):
        result = await self.queues[ep].get()
        if result is None:
            raise USBError(-errno.ENODEV)
        return result

    async def pump(self):
        try:
            while True:
                code, length = struct.unpack("!BH", await self.reader.readexactly(3))
                data = await self.reader.readexactly(length)
                if not data or data[0] >= 16:
                    raise ValueError("invalid QEMU USB frame")
                await self.queues[data[0]].put((code, data[1:]))
        except (OSError, EOFError, ValueError):
            for q in self.queues:
                q.put_nowait(None)
            self.closed.set()

    async def control(self, setup, data):
        bm, req, val, idx, length = struct.unpack("<BBHHH", setup)
        self.send(2, setup)
        if not bm & 0x80:
            for i in range(0, len(data), self.max0):
                self.send(3, b"\0" + data[i:i+self.max0])
        result = bytearray()
        if bm & 0x80 and length:
            while len(result) < length:
                self.send(4, struct.pack("!BH", 0, self.max0))
                code, packet = await self.receive(0)
                if code == 0x82:
                    raise USBError(-errno.EPIPE)
                if code == 0x83:
                    return bytes(result)
                if code != 0x81:
                    raise USBError(-errno.EPROTO)
                result += packet
                if len(packet) < self.max0:
                    break
        code, packet = await self.receive(0)
        if code != 0x83:
            raise USBError(-errno.EPIPE if code == 0x82 else -errno.EPROTO)
        return bytes(result[:length])

    async def out_packet(self, ep, data):
        while True:
            self.send(5, bytes([ep]) + data)
            code, _ = await self.receive(ep)
            if code == 0x83:
                return
            if code != 0x85:
                raise USBError(-errno.EPIPE if code == 0x82 else -errno.EPROTO)
            # NAK means the real guest FIFO is not ready. Retry the packet,
            # without claiming to have transferred it.
            await asyncio.sleep(.001)

    async def transfer(self, ep, direction, length, flags, setup, data):
        async with self.locks[ep]:
            if ep == 0:
                # The guest can occasionally complete a descriptor SETUP
                # with no or partial data. Repeat only this read-only request,
                # not a timed-out transaction or any state-changing request.
                value, _, requested = struct.unpack_from("<HHH", setup, 2)
                for attempt in range(1, 4):
                    result = await asyncio.wait_for(self.control(setup, data), 4)
                    if (setup[:2] != b"\x80\x06" or
                            valid_descriptor_reply(value, requested, result)):
                        return result
                    print(f"descriptor retry {attempt}/3 setup={setup.hex()} "
                          f"data={result.hex() or '<empty>'}", flush=True)
                    if not self.queues[0].empty():
                        raise USBError(-errno.EPROTO)
                    if attempt < 3:
                        await asyncio.sleep(.05)
                raise USBError(-errno.EPROTO)
            maxp = self.endpoints.get(ep | (0x80 if direction else 0))
            if not maxp:
                raise USBError(-errno.EPIPE)
            if not direction:
                for i in range(0, len(data), maxp):
                    await self.out_packet(ep, data[i:i+maxp])
                if not data or (flags & 0x40 and len(data) % maxp == 0):
                    await self.out_packet(ep, b"")
                return b""
            result = bytearray()
            try:
                while len(result) < length:
                    self.send(4, struct.pack("!BH", ep, min(maxp, length-len(result))))
                    code, packet = await self.receive(ep)
                    if code != 0x81:
                        raise USBError(-errno.EPIPE if code == 0x82 else -errno.EPROTO)
                    if len(packet) > length-len(result):
                        raise USBError(-errno.EOVERFLOW)
                    result += packet
                    if len(packet) < maxp:
                        break
            except asyncio.CancelledError:
                # The ordered cancellation ACK follows any already-sent
                # packets. Drain them before allowing another IN URB.
                self.send(6, bytes([ep]))
                try:
                    while True:
                        code, _ = await asyncio.wait_for(self.receive(ep), 2)
                        if code == 0x83:
                            break
                except (USBError, asyncio.TimeoutError):
                    self.closed.set()
                raise
            if flags & 1 and len(result) < length:
                raise USBError(-errno.EREMOTEIO)
            return bytes(result)

    async def serve(self, reader, writer):
        active = {}
        imported = False
        try:
            version, code, status = COMMON.unpack(await reader.readexactly(8))
            if version != VERSION or status:
                return
            if code == 0x8005:
                writer.write(COMMON.pack(VERSION, 5, 0) +
                             struct.pack("!I", int(not self.client)) +
                             (b"" if self.client else self.export + self.interfaces))
                await writer.drain()
                return
            if code != 0x8003:
                return
            busid = (await reader.readexactly(32)).split(b"\0")[0]
            if self.client or busid != BUSID:
                writer.write(COMMON.pack(VERSION, 3, 1))
                await writer.drain()
                return
            self.client = imported = True
            writer.write(COMMON.pack(VERSION, 3, 0) + self.export)
            await writer.drain()
            print("USB/IP device imported", flush=True)

            async def submit(seq, ep, direction, length, flags, setup, data):
                status = 0
                actual = 0
                result = b""
                try:
                    result = await self.transfer(ep, direction, length, flags, setup, data)
                    actual = len(result) if direction else len(data)
                except USBError as exc:
                    status = exc.status
                except asyncio.TimeoutError:
                    status = -errno.ETIMEDOUT
                except asyncio.CancelledError:
                    return
                except Exception as exc:
                    print("USB/IP transfer failure", repr(exc), flush=True)
                    status = -errno.EIO
                # Preserve successful bulk completions too: sequence ACK and
                # OBEX response are separate URBs and failures can follow an ACK.
                print(f"{time.monotonic():.6f} URB {seq} ep={ep} dir={direction} len={length} setup={setup.hex()} status={status} actual={actual}", flush=True)
                writer.write(REPLY.pack(3, seq, 0, 0, 0, status, actual, 0, -1, 0,
                                        b"\0"*8) + (result if direction else b""))
                await writer.drain()

            while True:
                header = await reader.readexactly(48)
                cmd, seq, devid, direction, ep, flags, length, start, packets, interval, setup = SUBMIT.unpack(header)
                if cmd == 2:
                    task = active.pop(flags, None)
                    cancelled = task is not None and not task.done()
                    print(f"{time.monotonic():.6f} UNLINK {seq} target={flags} pending={cancelled}", flush=True)
                    if cancelled:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                    writer.write(REPLY.pack(4, seq, 0, 0, 0,
                                            -errno.ECONNRESET if cancelled else 0,
                                            0, 0, 0, 0, b"\0"*8))
                    await writer.drain()
                    continue
                if (cmd != 1 or devid != 0x10001 or ep > 15 or direction > 1
                        or not 0 <= length <= MAX_URB or packets not in (-1, 0)):
                    raise ValueError("unsupported USB/IP URB")
                data = b"" if direction else await reader.readexactly(length)
                task = asyncio.create_task(submit(seq, ep, direction, length, flags, setup, data))
                active[seq] = task
                task.add_done_callback(lambda t, seq=seq: active.pop(seq, None))
        except (EOFError, OSError, ValueError) as exc:
            print("USB/IP session ended:", repr(exc), flush=True)
        finally:
            if imported:
                for task in list(active.values()):
                    task.cancel()
                await asyncio.gather(*list(active.values()), return_exceptions=True)
                self.client = False
                self.closed.set()
            writer.close()
            await writer.wait_closed()


async def run(sock, device, config, port):
    sock.setblocking(False)
    reader, writer = await asyncio.open_connection(sock=sock)
    bridge = Bridge(reader, writer, device, config)
    pump = asyncio.create_task(bridge.pump())
    try:
        async with await asyncio.start_server(bridge.serve, "127.0.0.1", port):
            print("USB/IP READY", port, device.hex(), config.hex(), flush=True)
            await bridge.closed.wait()
    finally:
        pump.cancel()
        await asyncio.gather(pump, return_exceptions=True)
        writer.close()
        await writer.wait_closed()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qemu-port", type=int, default=5555)
    parser.add_argument("--port", type=int, default=3240)
    parser.add_argument("--fd", type=int, help="already-connected QEMU USB chardev")
    parser.add_argument("--device", help="live device descriptor from enumeration, hex")
    parser.add_argument("--config", help="live configuration descriptor, hex")
    args = parser.parse_args()
    if args.fd is not None:
        if not args.device or not args.config:
            parser.error("--fd needs --device and --config")
        sock = socket.socket(fileno=args.fd)
        device, config = bytes.fromhex(args.device), bytes.fromhex(args.config)
    else:
        sock = socket.create_connection(("127.0.0.1", args.qemu_port), 10)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        h = UsbHost(sock, timeout=20)
        time.sleep(2)
        device, config = read_guest_descriptors(h)
        if h.buf:
            raise RuntimeError("unconsumed descriptor response")
    asyncio.run(run(sock, device, config, args.port))


if __name__ == "__main__":
    main()

