"""EXFS/1 USB bridge: fxlink bulk transport and filesystem RPC.

The ctypes layout follows TheRainbowPhoenix/USB_test/fxlink_py.py and the
fxSDK libfxlink headers. No device is needed for importing this module.
"""
from __future__ import annotations

import ctypes as ct
import ctypes.util
import io
import os
import sys
import struct
import threading
import time
from pathlib import Path

REQUEST = struct.Struct("<IIHHBB")
RESPONSE = struct.Struct("<IiI")
CMD_LIST, CMD_READ, CMD_CREATE, CMD_WRITE, CMD_DELETE, CMD_RENAME, CMD_STAT, CMD_PING, CMD_BEGIN = range(1, 10)
MAX_CHUNK = 2048  # USB EXFS chunk, independent of 512-byte TFTP DATA packets
VOLUMES = ("drv0", "sys0", "data0", "data1", "data2",
           "crd0", "crd1", "crd2")


class CancelledTransfer(Exception):
    """A user-requested stop between filesystem chunks."""


class RemoteError(OSError):
    def __init__(self, status: int):
        detail = {-33: "volume unavailable on this device",
                  -34: "directory enumeration stalled"}.get(status)
        super().__init__(f"EX-word filesystem error {status}" +
                         (f": {detail}" if detail else ""))
        self.status = status


class FxlinkFilter(ct.Structure):
    _fields_ = [("p7", ct.c_bool), ("mass_storage", ct.c_bool),
                ("intf_fxlink", ct.c_bool), ("intf_cesg502", ct.c_bool),
                ("series_cg", ct.c_bool), ("series_g3", ct.c_bool),
                ("serial", ct.c_char_p)]


class FxlinkMessage(ct.Structure):
    _fields_ = [("version", ct.c_uint32), ("size", ct.c_uint32),
                ("transfer_size", ct.c_uint32), ("application", ct.c_char * 16),
                ("type", ct.c_char * 16), ("_padding", ct.c_int),
                ("data", ct.c_void_p)]


class Timeval(ct.Structure):
    _fields_ = [("tv_sec", ct.c_long), ("tv_usec", ct.c_long)]


def remote_path(local: str | bytes) -> bytes:
    r"""Convert a user-visible /drv0/path to native \\drv0\path.
    A TFTP URL cannot access host paths or escape from a device volume.
    """
    if isinstance(local, bytes):
        local = local.decode("utf-8", errors="strict")
    if "\\" in local or "\x00" in local:
        raise ValueError("Use POSIX / separators in remote paths")
    elements = local.strip("/").split("/")
    if not elements or elements[0].lower() not in VOLUMES:
        raise ValueError("Remote path must begin with a recognized EX-word volume")
    if any(part in ("", ".", "..") for part in elements):
        raise ValueError("Empty path segments and parent traversal are forbidden")
    elements[0] = elements[0].lower()
    raw = ("\\\\" + "\\".join(elements)).encode("shift_jis")
    if len(raw) >= 320:
        raise ValueError("EX-word path exceeds 319 bytes")
    return raw


def display_path(native: bytes) -> str:
    """Native paths are Shift-JIS; preserve undecodable byte escapes."""
    shown = native.decode("shift_jis", errors="replace").replace("\\", "/")
    return shown[1:] if shown.startswith("//") else shown


class FxlinkUSB:
    def __init__(self, library: str | None = None, *, verbose: bool = False):
        self.verbose = bool(verbose)
        root = Path(__file__).resolve().parent
        guesses = ([library] if library else [
            str(root / "libfxlink.so"), str(root / "libfxlink.dll"),
            str(root / "libfxlink.dylib"), ctypes_library("fxlink")])
        self.fx = next((ct.CDLL(s) for s in guesses if s and can_load(s)), None)
        if self.fx is None:
            raise RuntimeError("libfxlink not found: install libfxlink or use the CI host artifact")
        usb_names = ([ctypes_library("usb-1.0"), "libusb-1.0.so.0",
                      "libusb-1.0.dll", "libusb-1.0.dylib"])
        self.usb = next((ct.CDLL(s) for s in usb_names if s and can_load(s)), None)
        if self.usb is None:
            raise RuntimeError("libusb-1.0 not found")

        self.usb.libusb_init.argtypes = [ct.POINTER(ct.c_void_p)]
        self.usb.libusb_init.restype = ct.c_int
        self.usb.libusb_exit.argtypes = [ct.c_void_p]
        self.usb.libusb_handle_events_timeout_completed.argtypes = [
            ct.c_void_p, ct.POINTER(Timeval), ct.c_void_p]
        self.usb.libusb_handle_events_timeout_completed.restype = ct.c_int

        self.fx.fxlink_device_find.argtypes = [ct.c_void_p, ct.POINTER(FxlinkFilter)]
        self.fx.fxlink_device_find.restype = ct.c_void_p
        self.fx.fxlink_device_claim_fxlink.argtypes = [ct.c_void_p]
        self.fx.fxlink_device_claim_fxlink.restype = ct.c_bool
        self.fx.fxlink_device_start_bulk_IN.argtypes = [ct.c_void_p]
        self.fx.fxlink_device_start_bulk_IN.restype = ct.c_bool
        self.fx.fxlink_device_finish_bulk_IN.argtypes = [ct.c_void_p]
        self.fx.fxlink_device_finish_bulk_IN.restype = ct.POINTER(FxlinkMessage)
        self.fx.fxlink_device_send_bulk_OUT.argtypes = [
            ct.c_void_p, ct.c_void_p, ct.c_char_p, ct.c_char_p,
            ct.c_void_p, ct.c_int]
        self.fx.fxlink_device_send_bulk_OUT.restype = ct.c_bool
        self.fx.fxlink_message_free.argtypes = [ct.POINTER(FxlinkMessage), ct.c_bool]
        self.fx.fxlink_device_cleanup.argtypes = [ct.c_void_p]
        self.ctx = ct.c_void_p()
        if self.usb.libusb_init(ct.byref(self.ctx)) != 0:
            raise RuntimeError("libusb initialization failed")
        self.dev = None
        self.lock = threading.Lock()
        self.sequence = 0
        self._debug("using libfxlink=%s / libusb=%s",
                    getattr(self.fx, "_name", "<unknown>"),
                    getattr(self.usb, "_name", "<unknown>"))

    def _debug(self, fmt, *args):
        if self.verbose:
            print("[exfs USB] " + (fmt % args), file=sys.stderr, flush=True)

    def _events(self):
        tv = Timeval(0, 100_000)
        rc = self.usb.libusb_handle_events_timeout_completed(
            self.ctx, ct.byref(tv), None)
        if rc < 0:
            self._debug("libusb event-loop error: %d", rc)
            raise ConnectionError(f"libusb event loop failed: {rc}")

    def connect(self, timeout=15):
        self._debug("scanning USB for fxlink interface (timeout=%ss)", timeout)
        deadline = time.monotonic() + timeout
        flt = FxlinkFilter()
        flt.intf_fxlink = True
        while time.monotonic() < deadline:
            self.dev = self.fx.fxlink_device_find(self.ctx, ct.byref(flt))
            if self.dev:
                break
            self._events()
        if not self.dev:
            raise TimeoutError("No fxlink-compatible EX-word found; start USB Remote on device")
        self._debug("fxlink USB device found, claiming interface")
        if not self.fx.fxlink_device_claim_fxlink(self.dev):
            raise ConnectionError("Unable to claim USB interface (check permissions/WinUSB)")
        self._debug("USB interface claimed, starting the bulk-IN receiver once")
        if not self.fx.fxlink_device_start_bulk_IN(self.dev):
            raise ConnectionError("Could not start bulk input")
        self._debug("bulk-IN receiver started; libfxlink automatically keeps it listening")

    def exchange(self, cmd: int, path: bytes, offset=0, length=0, data=b"",
                 flags=0, timeout=15):
        if not self.dev:
            raise ConnectionError("Connect the USB device first")
        if not 0 < len(path) < 320 or not 0 <= length <= MAX_CHUNK:
            raise ValueError("Invalid request path/size")
        if not 0 <= offset < 2**31:
            raise ValueError("File offset outside EX-word range")
        if len(data) > MAX_CHUNK:
            raise ValueError("Payload too large")
        with self.lock:
            self.sequence = (self.sequence + 1) & 0xffffffff
            ident = self.sequence
            payload = REQUEST.pack(ident, offset, length, len(path),
                                   cmd, flags) + path + data
            buffer = ct.create_string_buffer(payload)
            self._debug("request #%d cmd=%d path=%r offset=%d length=%d data=%d bytes",
                        ident, cmd, path, offset, length, len(data))
            ok = self.fx.fxlink_device_send_bulk_OUT(
                self.ctx, self.dev, b"exfs", b"req",
                buffer, len(payload))
            if not ok:
                self._debug("request #%d: bulk-OUT submission failed", ident)
                raise ConnectionError("fxlink USB send failed")
            self._debug("request #%d sent; waiting for response", ident)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                self._events()
                msg_ptr = self.fx.fxlink_device_finish_bulk_IN(self.dev)
                if not msg_ptr:
                    continue
                try:
                    msg = msg_ptr.contents
                    if msg.size > MAX_CHUNK + 12:
                        raise ConnectionError("Oversized EXFS response")
                    raw = ct.string_at(msg.data, msg.size)
                    application = bytes(msg.application).rstrip(b"\x00")
                    typ = bytes(msg.type).rstrip(b"\x00")
                    self._debug("receive packet app=%r type=%r size=%d",
                                application, typ, len(raw))
                finally:
                    # libfxlink's bulk_IN_callback automatically resubmits
                    # the active transfer. A second start here always fails:
                    # the receiver is already running.
                    self.fx.fxlink_message_free(msg_ptr, True)
                if application != b"exfs" or typ != b"resp" or len(raw) < 12:
                    self._debug("discarding unexpected message")
                    continue
                number, status, total = RESPONSE.unpack_from(raw)
                self._debug("reply #%d status=%d total=%d payload=%d bytes",
                            number, status, total, len(raw)-12)
                if number != ident:
                    self._debug("stale/out-of-order reply: expected #%d", ident)
                    continue
                if status < 0:
                    raise RemoteError(status)
                return total, raw[12:]
            self._debug("request #%d timed out after %.1f seconds", ident, timeout)
            raise TimeoutError("No EXFS response; check USB connectivity")

    def close(self):
        self._debug("closing USB bridge")
        try:
            if self.dev:
                self.fx.fxlink_device_cleanup(self.dev)
                self.dev = None
        finally:
            if self.ctx:
                self.usb.libusb_exit(self.ctx)
                self.ctx = None


def ctypes_library(name):
    return ctypes.util.find_library(name)


def can_load(name):
    try:
        ct.CDLL(name)
        return True
    except OSError:
        return False


# The fxlink wire protocol does not require the libfxlink asynchronous C ABI.
# Use native libusb with finite transfer deadlines and explicit transaction
# boundaries by default. In particular, ADD_ZERO_PACKET is Linux-specific
# and libfxlink's synchronous OUT wait has no deadline on callback errors.
USB_HEADER = struct.Struct("<III16s16s")


class _UsbDeviceDescriptor(ct.Structure):
    _fields_ = [(name, typ) for name, typ in (
        ("bLength", ct.c_uint8), ("bDescriptorType", ct.c_uint8),
        ("bcdUSB", ct.c_uint16), ("bDeviceClass", ct.c_uint8),
        ("bDeviceSubClass", ct.c_uint8), ("bDeviceProtocol", ct.c_uint8),
        ("bMaxPacketSize0", ct.c_uint8), ("idVendor", ct.c_uint16),
        ("idProduct", ct.c_uint16), ("bcdDevice", ct.c_uint16),
        ("iManufacturer", ct.c_uint8), ("iProduct", ct.c_uint8),
        ("iSerialNumber", ct.c_uint8), ("bNumConfigurations", ct.c_uint8))]


class _UsbEndpoint(ct.Structure):
    _fields_ = [("bLength", ct.c_uint8), ("bDescriptorType", ct.c_uint8),
                ("bEndpointAddress", ct.c_uint8), ("bmAttributes", ct.c_uint8),
                ("wMaxPacketSize", ct.c_uint16), ("bInterval", ct.c_uint8),
                ("bRefresh", ct.c_uint8), ("bSynchAddress", ct.c_uint8),
                ("extra", ct.c_void_p), ("extra_length", ct.c_int)]


class _UsbInterfaceDescriptor(ct.Structure):
    _fields_ = [(n, ct.c_uint8) for n in (
        "bLength", "bDescriptorType", "bInterfaceNumber", "bAlternateSetting",
        "bNumEndpoints", "bInterfaceClass", "bInterfaceSubClass",
        "bInterfaceProtocol", "iInterface")] + [
        ("endpoint", ct.POINTER(_UsbEndpoint)),
        ("extra", ct.c_void_p), ("extra_length", ct.c_int)]


class _UsbInterface(ct.Structure):
    _fields_ = [("altsetting", ct.POINTER(_UsbInterfaceDescriptor)),
                ("num_altsetting", ct.c_int)]


class _UsbConfig(ct.Structure):
    _fields_ = [("bLength", ct.c_uint8), ("bDescriptorType", ct.c_uint8),
                ("wTotalLength", ct.c_uint16), ("bNumInterfaces", ct.c_uint8),
                ("bConfigurationValue", ct.c_uint8), ("iConfiguration", ct.c_uint8),
                ("bmAttributes", ct.c_uint8), ("MaxPower", ct.c_uint8),
                ("interface", ct.POINTER(_UsbInterface)),
                ("extra", ct.c_void_p), ("extra_length", ct.c_int)]


class DirectUSB:
    """fxlink wire framing via libusb, with no libfxlink DLL dependency."""

    def __init__(self, library=None, *, verbose=False):
        self.verbose = verbose
        root = Path(__file__).resolve().parent
        # The former --libfxlink option remains accepted as a directory hint
        # for finding the matching libusb DLL, not as a library to call.
        dirs = ([Path(library).resolve().parent] if library else []) + [root]
        names = [str(d / name) for d in dirs for name in
                 ("libusb-1.0.dll", "libusb-1.0.so.0", "libusb-1.0.dylib")]
        names += [ctypes_library("usb-1.0"), "libusb-1.0.dll",
                  "libusb-1.0.so.0", "libusb-1.0.dylib"]
        loader = ct.WinDLL if os.name == "nt" else ct.CDLL
        self.usb = None
        for name in names:
            if not name:
                continue
            try:
                self.usb = loader(name)
                break
            except OSError:
                pass
        if self.usb is None:
            raise RuntimeError("libusb-1.0 not found; use the matching CI host artifact")
        ptr, integer = ct.c_void_p, ct.c_int
        functions = {
            "init": ([ct.POINTER(ptr)], integer),
            "exit": ([ptr], None),
            "get_device_list": ([ptr, ct.POINTER(ct.POINTER(ptr))], ct.c_ssize_t),
            "free_device_list": ([ct.POINTER(ptr), integer], None),
            "get_device_descriptor": ([ptr, ct.POINTER(_UsbDeviceDescriptor)], integer),
            "get_active_config_descriptor": ([ptr, ct.POINTER(ct.POINTER(_UsbConfig))], integer),
            "free_config_descriptor": ([ct.POINTER(_UsbConfig)], None),
            "open": ([ptr, ct.POINTER(ptr)], integer),
            "close": ([ptr], None),
            "claim_interface": ([ptr, integer], integer),
            "release_interface": ([ptr, integer], integer),
            "set_interface_alt_setting": ([ptr, integer, integer], integer),
            "bulk_transfer": ([ptr, ct.c_ubyte, ptr, integer,
                               ct.POINTER(integer), ct.c_uint], integer),
            "error_name": ([integer], ct.c_char_p),
        }
        for name, (args, ret) in functions.items():
            fn = getattr(self.usb, "libusb_" + name)
            fn.argtypes, fn.restype = args, ret
        self.ctx, self.dev = ptr(), None
        self.lock = threading.Lock()
        self.sequence = 0
        self.failed = False
        self._check(self.usb.libusb_init(ct.byref(self.ctx)), "initializing libusb")
        self._debug("using direct libusb=%s (fxlink wire protocol)", self.usb._name)

    def _debug(self, fmt, *args):
        if self.verbose:
            print("[exfs USB] " + (fmt % args), file=sys.stderr, flush=True)

    def _check(self, rc, action):
        if rc < 0:
            name = self.usb.libusb_error_name(rc).decode("ascii", "replace")
            if rc == -7:
                raise TimeoutError(f"{action}: USB transfer timed out ({name})")
            raise ConnectionError(f"{action}: {name} ({rc})")

    def _find(self):
        devices = ct.POINTER(ct.c_void_p)()
        n = self.usb.libusb_get_device_list(self.ctx, ct.byref(devices))
        self._check(n, "enumerating USB devices")
        try:
            for i in range(n):
                d = devices[i]
                desc = _UsbDeviceDescriptor()
                if self.usb.libusb_get_device_descriptor(d, ct.byref(desc)) < 0:
                    continue
                if desc.idVendor != 0x07cf:
                    continue
                cfg = ct.POINTER(_UsbConfig)()
                if self.usb.libusb_get_active_config_descriptor(d, ct.byref(cfg)) < 0:
                    continue
                try:
                    for iface in range(cfg.contents.bNumInterfaces):
                        interface = cfg.contents.interface[iface]
                        for alt in range(interface.num_altsetting):
                            a = interface.altsetting[alt]
                            if (a.bInterfaceClass, a.bInterfaceSubClass,
                                a.bInterfaceProtocol) != (0xff, 0x77, 0):
                                continue
                            eps = {e.bEndpointAddress: e.wMaxPacketSize & 0x7ff
                                   for e in (a.endpoint[k] for k in range(a.bNumEndpoints))
                                   if e.bmAttributes & 3 == 2}
                            if not eps.get(0x02) or not eps.get(0x81):
                                continue
                            handle = ct.c_void_p()
                            self._check(self.usb.libusb_open(d, ct.byref(handle)),
                                        "opening fxlink USB device")
                            try:
                                self._check(self.usb.libusb_claim_interface(handle, a.bInterfaceNumber),
                                            "claiming fxlink interface (check WinUSB/permissions)")
                                if a.bAlternateSetting:
                                    self._check(self.usb.libusb_set_interface_alt_setting(
                                        handle, a.bInterfaceNumber, a.bAlternateSetting),
                                        "selecting fxlink alternate setting")
                            except BaseException:
                                self.usb.libusb_close(handle)
                                raise
                            self.dev = handle
                            self.interface = a.bInterfaceNumber
                            self.out_mps, self.in_mps = eps[0x02], eps[0x81]
                            return True
                finally:
                    self.usb.libusb_free_config_descriptor(cfg)
        finally:
            self.usb.libusb_free_device_list(devices, 1)
        return False

    def connect(self, timeout=15):
        self._debug("scanning for fxlink USB interface (timeout=%ss)", timeout)
        deadline = time.monotonic() + timeout
        while not self._find():
            if time.monotonic() >= deadline:
                raise TimeoutError("No fxlink-compatible EX-word found; start USB Remote on device")
            time.sleep(.1)
        self._debug("claimed interface %d, OUT 02/%d IN 81/%d",
                    self.interface, self.out_mps, self.in_mps)

    def _remaining(self, deadline):
        ms = int((deadline - time.monotonic()) * 1000)
        if ms <= 0:
            raise TimeoutError("EXFS request deadline expired; reconnect USB Remote")
        return ms

    def _out(self, data, deadline, label):
        buffer = ct.create_string_buffer(data, max(len(data), 1))
        actual = ct.c_int()
        rc = self.usb.libusb_bulk_transfer(self.dev, 0x02, buffer, len(data),
                                          ct.byref(actual), self._remaining(deadline))
        self._check(rc, label)
        if actual.value != len(data):
            raise ConnectionError(f"{label}: short USB OUT ({actual.value}/{len(data)})")

    def _transaction(self, data, deadline, label):
        self._out(data, deadline, label)
        # fxlink uses short packets to end its separate header and data
        # transactions. Explicit zero transfer works on WinUSB and Linux.
        if data and len(data) % self.out_mps == 0:
            self._out(b"", deadline, label + " ZLP")

    def _in(self, deadline):
        size = ((MAX_CHUNK + USB_HEADER.size + RESPONSE.size + self.in_mps - 1)
                // self.in_mps + 1) * self.in_mps
        buf = ct.create_string_buffer(size)
        actual = ct.c_int()
        rc = self.usb.libusb_bulk_transfer(self.dev, 0x81, buf, size,
                                          ct.byref(actual), self._remaining(deadline))
        if rc < 0:
            self._debug("USB IN failed: rc=%d, received=%d bytes (requested=%d)",
                        rc, actual.value, size)
        self._check(rc, "receiving EXFS response")
        return buf.raw[:actual.value]

    def exchange(self, cmd, path, offset=0, length=0, data=b"", flags=0, timeout=15):
        if not self.dev or self.failed:
            raise ConnectionError("USB stream unavailable; restart USB Remote and reconnect")
        # LIST may pass the 16-bit cached directory count, not a byte length.
        limit = 65535 if cmd == CMD_LIST else MAX_CHUNK
        if not 0 < len(path) < 320 or not 0 <= length <= limit:
            raise ValueError("Invalid request path/size")
        if not 0 <= offset < 2**31 or len(data) > MAX_CHUNK:
            raise ValueError("Invalid request offset/data")
        with self.lock:
            self.sequence = (self.sequence + 1) & 0xffffffff
            ident = self.sequence
            payload = REQUEST.pack(ident, offset, length, len(path), cmd, flags) + path + data
            header = USB_HEADER.pack(0x100, len(payload), MAX_CHUNK, b"exfs", b"req")
            deadline = time.monotonic() + timeout
            self._debug("request #%d cmd=%d path=%r offset=%d length=%d data=%d bytes",
                        ident, cmd, path, offset, length, len(data))
            try:
                self._transaction(header, deadline, "sending fxlink header")
                self._debug("request #%d header sent", ident)
                self._transaction(payload, deadline, "sending EXFS payload")
                self._debug("request #%d payload sent; waiting for response", ident)
                raw = bytearray()
                while len(raw) < USB_HEADER.size:
                    raw.extend(self._in(deadline))
                ver, n, _, app, typ = USB_HEADER.unpack_from(raw)
                if (ver != 0x100 or not RESPONSE.size <= n <= MAX_CHUNK + RESPONSE.size
                    or app.rstrip(b"\0") != b"exfs" or typ.rstrip(b"\0") != b"resp"):
                    raise ConnectionError("Invalid fxlink response header")
                while len(raw) < USB_HEADER.size + n:
                    raw.extend(self._in(deadline))
                if len(raw) != USB_HEADER.size + n:
                    raise ConnectionError("Unexpected trailing bytes in EXFS response")
                seq, status, total = RESPONSE.unpack_from(raw, USB_HEADER.size)
                if seq != ident:
                    raise ConnectionError(f"Wrong EXFS response ID {seq}, expected {ident}")
            except (OSError, ValueError):
                # A partially sent mutation must never be retried on a
                # potentially desynchronized stream.
                self.failed = True
                raise
            self._debug("reply #%d status=%d total=%d payload=%d bytes",
                        seq, status, total, n - RESPONSE.size)
            if status < 0:
                raise RemoteError(status)
            return total, bytes(raw[USB_HEADER.size + RESPONSE.size:])

    def close(self):
        if self.dev:
            self.usb.libusb_release_interface(self.dev, self.interface)
            self.usb.libusb_close(self.dev)
            self.dev = None
        if self.ctx:
            self.usb.libusb_exit(self.ctx)
            self.ctx = None


class Filesystem:
    def __init__(self, transport):
        self.transport = transport

    def command(self, command, path, offset=0, length=0, data=b"", flags=0):
        raw = remote_path(path) if not isinstance(path, bytes) else path
        return self.transport.exchange(command, raw, offset, length, data, flags)

    def list(self, directory):
        names = []
        offset = 0
        total = 0
        while True:
            # First page counts the directory; later requests reuse the count.
            known = total if offset and total <= 65535 else 0
            total, body = self.command(CMD_LIST, directory,
                                       offset=offset, length=known)
            pointer = 0
            while pointer < len(body):
                if pointer+2 > len(body):
                    raise IOError("Truncated listing")
                kind, n = body[pointer], body[pointer+1]
                pointer += 2
                if pointer+n > len(body):
                    raise IOError("Truncated entry")
                name_bytes = body[pointer:pointer+n]
                pointer += n
                names.append((bool(kind), name_bytes.decode("shift_jis",
                                errors="replace"), name_bytes))
            if len(names) >= total:
                return names
            if len(names) == offset:
                raise IOError("Directory listing made no progress")
            offset = len(names)

    def stat(self, path):
        size, _ = self.command(CMD_STAT, path)
        return size

    def begin_transfer(self, path, size, writing=False):
        """Announce byte total so the EX-word can draw accurate progress.
        Legacy EXFS/1 endpoints may not implement command 9; the updated
        device package is required for the progress dashboard.
        """
        if size is None:
            size = 0
        if not 0 <= size < 2**31:
            raise ValueError("File too large for EX-word transfer counter")
        self.command(CMD_BEGIN, path, offset=size, flags=int(writing))

    def read(self, path, offset, length=512):
        size, content = self.command(CMD_READ, path, offset,
                                     min(length, MAX_CHUNK))
        return size, content

    def download(self, path, target, progress=None, cancelled=None):
        total = self.stat(path)
        self.begin_transfer(path, total, writing=False)
        count = 0
        if progress:
            progress(0, total)
        while count < total:
            if cancelled and cancelled():
                raise CancelledTransfer("Download cancelled")
            _, chunk = self.read(path, count, min(MAX_CHUNK, total-count))
            if not chunk:
                raise IOError("Unexpected EOF during USB download")
            target.write(chunk)
            count += len(chunk)
            if progress:
                progress(count, total)
        return count

    def upload(self, path, source, progress=None, cancelled=None, size=None):
        # No overwriting. To replace a file, explicitly delete it first.
        if cancelled and cancelled():
            raise CancelledTransfer("Upload cancelled")
        self.command(CMD_CREATE, path)
        try:
            self.begin_transfer(path, size, writing=True)
        except Exception:
            try:
                self.remove(path)
            except Exception:
                pass
            raise
        done = 0
        if progress:
            progress(0, size)
        try:
            while True:
                if cancelled and cancelled():
                    raise CancelledTransfer("Upload cancelled")
                chunk = source.read(MAX_CHUNK)
                if not chunk:
                    break
                self.command(CMD_WRITE, path, offset=done,
                             length=len(chunk), data=chunk)
                done += len(chunk)
                if progress:
                    progress(done, size)
            if (size is not None and done != size) or self.stat(path) != done:
                raise IOError('Remote upload size verification failed')
        except Exception:
            try:
                self.remove(path)
            except Exception:
                pass
            raise
        return done

    def mkdir(self, path):
        self.command(CMD_CREATE, path, flags=1)

    def remove(self, path):
        self.command(CMD_DELETE, path)

    def rename(self, old, new):
        target = new if isinstance(new, bytes) else remote_path(new)
        if len(target) > MAX_CHUNK:
            raise ValueError("Destination path too large")
        self.command(CMD_RENAME, old, length=len(target), data=target)

    def ping(self):
        return self.command(CMD_PING, "/drv0")[1] == b"EXFS/1"


