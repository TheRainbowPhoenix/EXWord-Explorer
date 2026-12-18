#!/usr/bin/env python3
"""Mandatory stock firmware -> libusb OBEX install -> native Explorer -> TFTP E2E."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
import time
import sys
import struct
from contextlib import contextmanager

from PIL import Image
from usbhost import UsbHost, read_guest_descriptors
from usb_library_nav import return_to_internal_library
from usb_remote_checks import (TftpRemoteError, assert_screen, probe_volumes,
                               verify_remote_registry)
from reconcile_admini import reconcile

# Public credential belonging to the pinned, disposable XD-A8500 fixture.
FIXTURE_KEY = "67CA67CA62FB62FB61AC61AC6D556D55218C218C"
HERE = Path(__file__).resolve().parent


def install_capacity(output):
    """Decode the stock ROM's real _Cap GET during dict install.

    The pinned client logs the OBEX response after verifying its sequence.
    Only accept a complete successful response to the exact capacity request.
    """
    request = bytes.fromhex("83 00 10 01 00 0D 00 5F 00 43 00 61 00 70 00 00")
    installs = output.split(">> dict install EXPLR", 1)
    assert len(installs) == 2, "dict install not reached; see client.log"
    phase = installs[1].split(">> dict list", 1)[0]
    for transaction in re.split(r"(?m)^Tx: ", phase)[1:]:
        tx = bytes.fromhex(transaction.splitlines()[0])
        if tx[1:] != request:
            continue
        rx = b"".join(bytes.fromhex(line) for line in
                      re.findall(r"(?m)^Rx: ([0-9A-Fa-f ]+)$", transaction))
        # Stock XD-A8500: Success, Length, End-of-Body, 24-byte capacity.
        # The ROM's Length field includes the three-byte body header.
        if len(rx) == 35 and rx[:11] == bytes.fromhex("A0 00 23 C3 00 00 00 1B 49 00 1B"):
            return struct.unpack_from("!II", rx, 11)
    raise AssertionError("install _Cap did not return capacity; see client.log")


def await_condition(predicate, timeout, message):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.2)
    raise RuntimeError(message)


def stop_process(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def usb_devices(pid):
    return [p for p in Path("/sys/bus/usb/devices").iterdir()
            if (p / "idVendor").is_file() and (p / "idProduct").is_file()
            and (p / "idVendor").read_text().strip() == "07cf"
            and (p / "idProduct").read_text().strip() == pid]


def usbip_status(usbip):
    return subprocess.check_output(["sudo", "-n", usbip, "port"], text=True,
                                   stderr=subprocess.STDOUT, timeout=10)


def imported_port(status):
    # usbip port hides VDEV_ST_NOTASSIGNED during kernel enumeration.
    # An empty listing after attach is normal, not a failed import.
    for block in re.split(r"(?=^Port \d+:)", status, flags=re.M):
        m = re.match(r"Port (\d+):", block)
        if m and "127.0.0.1" in block:
            return int(m[1])
    ports = re.findall(r"^Port (\d+): <Port in Use>", status, flags=re.M)
    return int(ports[0]) if len(ports) == 1 else None


def vhci_status():
    # Capture raw kernel port state, including NOTASSIGNED ports hidden by
    # usbip port. Discover controllers rather than assuming a fixed name.
    return "\n".join(f"{p}:\n{p.read_text()}" for p in sorted(
        Path("/sys/bus/platform/devices").glob("vhci_hcd.*/status*"))
        if p.is_file())


def pending_import_ports(status):
    # Linux vhci status: hub port sta spd dev sockfd local_busid.
    # 4 = NULL, 5 = NOTASSIGNED, 6 = USED, 7 = ERROR.
    ports = set()
    for line in status.splitlines():
        fields = line.split()
        if (len(fields) >= 6 and fields[0] in ("hs", "ss")
                and fields[1].isdigit() and fields[2].isdigit()):
            if int(fields[2]) != 4:
                ports.add(int(fields[1]))
    return ports


@contextmanager
def native_usb(args, usb, host, device, config, out, name):
    """Export the actual enumerated guest over USB/IP, then use Linux vhci."""
    pid = f"{int.from_bytes(device[10:12], 'little'):04x}"
    assert not usb_devices(pid), "a physical or stale USB device would invalidate the test"
    assert not host.buf, "unconsumed USB control response"
    usbip = str(args.usbip.resolve())
    with (out / (name + "-usbip.log")).open("w") as log:
        proc = subprocess.Popen([sys.executable, "-u", str(HERE / "usbip_bridge.py"),
                                 "--fd", str(usb.fileno()), "--device", device.hex(),
                                 "--config", config.hex()], stdout=log, stderr=subprocess.STDOUT,
                                pass_fds=(usb.fileno(),))
        port = None
        before = pending_import_ports(vhci_status())
        attach_started = False
        try:
            await_condition(lambda: "USB/IP READY" in (out / (name + "-usbip.log")).read_text()
                            or proc.poll() is not None, 10, "USB/IP export not ready")
            assert proc.poll() is None, "USB/IP export exited"
            subprocess.run([usbip, "list", "-r", "127.0.0.1"], check=True, timeout=15)
            attach_started = True
            subprocess.run(["sudo", "-n", usbip, "attach", "-r", "127.0.0.1", "-b", "1-1"],
                           check=True, timeout=30)
            # attach only hands the TCP socket to vhci. The kernel enumerates
            # asynchronously; keep the server alive while it sends URBs.
            deadline = time.monotonic() + 60
            status = ""
            dev = None
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(f"USB/IP server exited during enumeration: {proc.returncode}")
                status = usbip_status(usbip)
                port = imported_port(status)
                devices = usb_devices(pid)
                if port is not None and len(devices) == 1:
                    dev = devices[0]
                    break
                time.sleep(.5)
            if dev is None:
                raise RuntimeError("Linux did not enumerate the imported USB device within 60 seconds")
            print(status, flush=True)
            busnum = int((dev / "busnum").read_text())
            devnum = int((dev / "devnum").read_text())
            node = Path(f"/dev/bus/usb/{busnum:03d}/{devnum:03d}")
            await_condition(node.exists, 10, "usbfs node missing")
            subprocess.run(["sudo", "-n", "chmod", "0666", str(node)], check=True)
            listing = subprocess.check_output(["lsusb", "-d", "07cf:" + pid], text=True)
            print("NATIVE USB", listing, flush=True)
            (out / (name + "-lsusb.txt")).write_text(listing + status)
            yield
        except Exception:
            # Preserve the actual kernel and bridge evidence before detach;
            # otherwise the useful transient port state disappears.
            (out / (name + "-vhci-status.txt")).write_text(vhci_status())
            with (out / (name + "-kernel.log")).open("w") as kernel:
                subprocess.run(["sudo", "-n", "dmesg"], stdout=kernel,
                               stderr=subprocess.STDOUT, timeout=10, check=False)
            print((out / (name + "-usbip.log")).read_text(), flush=True)
            raise
        finally:
            try:
                # A failed enumeration can leave a NOTASSIGNED port that
                # usbip port never listed. Detach only our new ports.
                if attach_started:
                    new = pending_import_ports(vhci_status()) - before
                    if port is not None and port not in before:
                        new.add(port)
                    for owned in sorted(new):
                        subprocess.run(["sudo", "-n", usbip, "detach", "-p", str(owned)],
                                       timeout=15, check=False)
            finally:
                stop_process(proc)


def tftp_get(path, port):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(30)
        sock.sendto(b"\0\1" + path.encode() + b"\0octet\0", ("127.0.0.1", port))
        result, seq, peer = bytearray(), 1, None
        while True:
            data, source = sock.recvfrom(1024)
            opcode, block = struct.unpack_from("!HH", data)
            if opcode == 5:
                raise TftpRemoteError(block, data[4:].rstrip(b"\0").decode(errors="replace"))
            if peer is None:
                peer = source
            if source != peer or opcode != 3:
                raise IOError("invalid TFTP response")
            if block == (seq-1) & 65535:
                sock.sendto(struct.pack("!HH", 4, block), peer)
                continue
            assert block == seq, (block, seq)
            result += data[4:]
            sock.sendto(struct.pack("!HH", 4, block), peer)
            if len(data) < 516:
                return bytes(result)
            seq = (seq+1) & 65535


def tftp_put(path, content, port):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(30)
        sock.sendto(b"\0\2" + path.encode() + b"\0octet\0", ("127.0.0.1", port))
        data, peer = sock.recvfrom(1024)
        assert data == b"\0\4\0\0", data
        for seq, off in enumerate(range(0, len(content)+1, 512), 1):
            chunk = content[off:off+512]
            packet = struct.pack("!HH", 3, seq & 65535) + chunk
            for _ in range(4):
                sock.sendto(packet, peer)
                response, source = sock.recvfrom(1024)
                if response[:2] == b"\0\5":
                    raise IOError(response[4:].rstrip(b"\0").decode(errors="replace"))
                if source == peer and response == struct.pack("!HH", 4, seq & 65535):
                    break
            else:
                raise IOError("no TFTP write ACK")
            if len(chunk) < 512:
                break


def remote_test(args, out, expected, registry, shot, env):
    # Execute the freshly built Explorer host bridge via native libusb, not a shim.
    port = 6969
    with (out / "explorer-host.log").open("w") as log:
        proc = subprocess.Popen([sys.executable, "-u", str(args.host.resolve() / "bridge.py"),
                                 "--no-gui", "--allow-write", "--verbose", "--port", str(port),
                                 "--timeout", "30"], cwd=args.host.resolve(), env=env,
                                stdout=log, stderr=subprocess.STDOUT)
        try:
            await_condition(lambda: "TFTP serving" in (out / "explorer-host.log").read_text()
                            or proc.poll() is not None, 60, "Explorer host bridge not ready")
            assert proc.poll() is None, "Explorer libusb connection failed"
            assert_screen(shot("remote-connected"), "usb-remote")
            listing = tftp_get("drv0/.exword-list", port).decode()
            (out / "root-list.txt").write_text(listing)
            assert "[DIR]  EXPLR" in listing.splitlines(), listing
            # Verify a real USB command/reply for each named backend.
            volumes = probe_volumes(lambda path: tftp_get(path, port),
                                    report=lambda message: print(message, flush=True))
            (out / "volume-probe.json").write_text(json.dumps(volumes, indent=2))
            remote_registry = tftp_get("drv0/admini.inf", port)
            registry_report = verify_remote_registry(remote_registry, registry)
            (out / "tftp-registry.json").write_text(json.dumps(registry_report, indent=2))
            original = tftp_get("drv0/EXPLR/_CONTENT/explorer.d01", port)
            assert original == expected, "Explorer download differs from release payload"
            # Deterministic binary data crossing many 512-byte TFTP blocks
            # and 2048-byte EXFS chunks; include an exact-block-length case.
            results = {"release_download": {"bytes": len(original),
                        "sha256": hashlib.sha256(original).hexdigest()}}
            for name, size in (("CI5003.BIN", 5003), ("CI4096.BIN", 4096)):
                content = bytes((i*37 + 19) & 255 for i in range(size))
                path = "drv0/EXPLR/_USER/" + name
                tftp_put(path, content, port)
                got = tftp_get(path, port)
                assert got == content, f"TFTP round trip failed for {name}"
                results[name] = {"bytes": size, "sha256": hashlib.sha256(got).hexdigest()}
            listing = tftp_get("drv0/EXPLR/_USER/.exword-list", port).decode()
            assert all(name in listing for name in ("CI5003.BIN", "CI4096.BIN")), listing
            (out / "uploaded-list.txt").write_text(listing)
            (out / "tftp-verified.json").write_text(json.dumps(results, indent=2))
            assert_screen(shot("remote-complete"), "usb-remote")
            print("NATIVE LIBUSB / TFTP PASS", results, flush=True)
        finally:
            stop_process(proc)



def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--qemu", type=Path, required=True)
    p.add_argument("--plugin", type=Path, required=True)
    p.add_argument("--client", type=Path, required=True)
    p.add_argument("--fixture", type=Path, required=True)
    p.add_argument("--explorer", type=Path, required=True)
    p.add_argument("--host", type=Path, required=True, help="fresh Explorer Linux host artifact")
    p.add_argument("--usbip", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--timescale", type=float, default=1.0)
    args = p.parse_args()
    qemu, plugin, client = (x.resolve() for x in (args.qemu, args.plugin, args.client))
    root, out = args.fixture.resolve(), args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    key = FIXTURE_KEY
    assert (args.host / "bridge.py").is_file() and (args.host / "libfxlink.so").is_file()
    # Keep mutable images, the CLI's history and downloaded payload outside evidence.
    with tempfile.TemporaryDirectory(prefix="exword-usb-") as tmp:
        work = Path(tmp)
        nand, sd, ovl = work / "nand.img", work / "sd.img", work / "ovl"
        shutil.copyfile(root / "sd/tiny.img", sd)
        with nand.open("wb") as stream:
            block = b"\xff" * (4 << 20)
            remaining = 4247552 * 528
            while remaining:
                n = min(len(block), remaining)
                stream.write(block[:n])
                remaining -= n
        # Repair only the disposable index, never the source backup.
        index_report = reconcile(root / "store" / "DRV0", ovl / "DRV0")
        (out / "index-reconciliation.json").write_text(json.dumps(index_report, indent=2))
        home = work / "home"
        home.mkdir()
        (work / "client").mkdir()
        local = work / "client"
        shutil.copytree(args.explorer.resolve(), local / "EXPLR")
        env = dict(os.environ, EXW_FSM_TRACE="1", SPU_FSI_NATIVE="1", SPU_FSI_CHANNELS="2",
                   SPU_FSI_RATE="16000", SPU_FSI_CLOCK_HZ="117964800",
                   SPU_FSI_IRQ_VECTOR="1", SPU_MAILBOX_IRQ="1", SPU_START_MODE="vector")
        env.pop("EXWORD_USB_BRIDGE_FD", None)
        # The test credential belongs to internal storage, not the fixture SD.
        sd_arg = ""
        machine = (f"exword,rom=rom/ROM32A.BIN,{sd_arg}fsmirror=store,"
                   f"fsmirror-overlay={ovl},nand={nand},nand-class=6,nand-spb=1024,"
                   "nand-id=0x98d7000200,usbbridge=usb0,fsi-audiodev=fsi,fsi-sample-rate=16000")
        # Keep the known-good stock boot clock. align=on accumulates large
        # guest/host time debt during Library scans on shared CI runners.
        # Disable Nagle on both sides of the USB transport independently.
        cmd = [str(qemu), "-machine", machine, "-display", "none", "-serial", "null",
               "-chardev", "socket,id=usb0,host=127.0.0.1,port=5555,server=on,wait=off,nodelay=on",
               "-qmp", "tcp:127.0.0.1:4456,server=on,wait=off",
               "-icount", "shift=4,align=off,sleep=on", "-audiodev", "none,id=fsi",
               "-plugin", str(plugin), "-d", "unimp,guest_errors", "-D", str(out / "qemu.log")]
        def wait(sec):
            time.sleep(sec * args.timescale)
        with (out / "qemu.err").open("w") as err:
            proc = subprocess.Popen(cmd, cwd=root, env=env, stderr=err)
            try:
                for _ in range(150):
                    if proc.poll() is not None:
                        raise RuntimeError(f"QEMU exited {proc.returncode}")
                    try:
                        qsock = socket.create_connection(("127.0.0.1", 4456), 1)
                        break
                    except OSError:
                        time.sleep(.2)
                else:
                    raise RuntimeError("QMP unavailable")
                with qsock, qsock.makefile("rw") as stream:
                    qsock.settimeout(20)
                    stream.readline()
                    def qmp(command, **kw):
                        stream.write(json.dumps({"execute": command, "arguments": kw}) + "\n")
                        stream.flush()
                        while True:
                            line = stream.readline()
                            if not line:
                                raise EOFError("QMP closed")
                            response = json.loads(line)
                            if "error" in response:
                                raise RuntimeError(response)
                            if "return" in response:
                                return response["return"]
                    def press(k, gap=2):
                        for down in (True, False):
                            qmp("input-send-event", events=[{"type": "key", "data": {
                                "down": down, "key": {"type": "qcode", "data": k}}}])
                            wait(.25)
                        wait(gap)
                    def shot(name):
                        target = out / (name + ".ppm")
                        qmp("screendump", filename=str(target))
                        with Image.open(target) as source:
                            image = source.convert("RGB")
                        image.save(out / (name + ".png"))
                        target.unlink()
                        return image
                    qmp("qmp_capabilities")
                    wait(50)
                    shot("boot")
                    # The stock first-boot wizard has two confirmation pages.
                    # Its subsequent storage initialization can take much longer
                    # on a cold CI runner. Do not send navigation keys into it.
                    for i, gap in enumerate((4, 5)):
                        press("ret", gap)
                        shot(f"setup-{i}")

                    def library_screen(im):
                        # Fixed Japanese ROM fixture: match the Library title
                        # only, independent of capacity, selected tab and rows.
                        return im.size == (528, 320) and hashlib.sha256(
                            im.crop((0, 0, 180, 18)).tobytes()
                        ).hexdigest() == "f9c5f0be2d3c42d1504a5d403819f4a9d24c222ec00d7471d2b639dc0d682b81"

                    def library_modal(im):
                        # The actual guidance dialog spans y=74..245. Normal
                        # empty/new-card status is a SHORT box at y=134..184.
                        # Two black pixels on its side cannot distinguish them.
                        def horizontal_border(y):
                            return sum(max(im.getpixel((x, y))) < 50
                                       for x in range(80, 448)) > 300
                        return (any(horizontal_border(y) for y in range(72, 81)) and
                                any(horizontal_border(y) for y in range(239, 248)))

                    def loading_screen(im):
                        # Match the text area only: the same status box appears
                        # during initial boot and while individual tabs are read.
                        # These two hashes are the actual Japanese "Loading" and
                        # "Please wait" messages from the pinned fixture.
                        return hashlib.sha256(
                            im.crop((130, 145, 400, 175)).tobytes()
                        ).hexdigest() in {
                            "74cf6379aa6e975ed6bc879e3168d141ea8b86861b85ef508e90caef13fc28e2",
                            "c577e328bb5a8c83df17f3bccb0fd66a79b6650a899524c26e5e6702ad3d1c47",
                        }

                    def communication_selected(im):
                        w, h = im.size
                        return sum(1 for x in range(int(w*.94), int(w*.99))
                                   for y in range(int(h*.06), int(h*.15))
                                   if (lambda c: c[1] > c[0]+45 and c[1] > c[2]+10)(
                                       im.getpixel((x, y)))) > 100

                    # Wait for a real UI (Library, or a colored home/dictionary
                    # screen), rather than counting a fixed number of sleeps.
                    deadline = time.monotonic() + 180 * args.timescale
                    i = 0
                    while time.monotonic() < deadline:
                        im = shot(f"startup-ready-{i}")
                        if not loading_screen(im) and (library_screen(im) or sum(
                                count for count, color in im.getcolors(im.width * im.height)
                                if max(color) - min(color) > 15) > 300):
                            break
                        wait(2)
                        i += 1
                    else:
                        raise RuntimeError("stock firmware did not finish loading")

                    # F8 cycles Favorites and Library. Only use it when the
                    # firmware is not already in Library.
                    for i in range(8):
                        im = shot(f"library-entry-{i}")
                        if library_screen(im):
                            break
                        press("f8", 3)
                    else:
                        raise RuntimeError("Library screen not reached")

                    # Count active navigation keys separately from time spent
                    # in slow tab initialization. Never restart a busy scan
                    # by sending another key while the Loading box is visible.
                    deadline = time.monotonic() + 240 * args.timescale
                    i = keys = 0
                    while time.monotonic() < deadline and keys < 24:
                        im = shot(f"nav-{i}")
                        i += 1
                        if not library_screen(im) or loading_screen(im):
                            wait(2)
                            continue
                        if library_modal(im):
                            print(f"navigation {i}: dismiss Library guidance", flush=True)
                            press("ret")
                            keys += 1
                        elif communication_selected(im):
                            print(f"navigation {i}: Communication reached", flush=True)
                            break
                        else:
                            print(f"navigation {i}: next Library tab", flush=True)
                            press("right")
                            keys += 1
                    else:
                        raise RuntimeError("communication tab not reached")
                    shot("communication")
                    with socket.create_connection(("127.0.0.1", 5555), 10) as usb:
                        usb.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        host = UsbHost(usb, timeout=20)
                        wait(.4)
                        press("ret", 4)
                        # Give the firmware time to enable the USB pull-up.
                        for _ in range(20):
                            reg = qmp("human-monitor-command", **{"command-line": "xp /1hx 0x04d80000"})
                            if re.search(r":\s+0x[0-9a-fA-F]+", reg) and int(reg.split()[-1], 16) & 0x10:
                                break
                            wait(.5)
                        else:
                            shot("usb-not-enabled")
                            raise RuntimeError("guest did not enable USB DPRPU")
                        with (out / "stock-probe.log").open("w") as probe:
                            def report(message):
                                print(message, flush=True)
                                print(message, file=probe, flush=True)
                            device, config = read_guest_descriptors(
                                host, pid=0x6101, required_bulk={0x01, 0x82},
                                report=report)
                        # Stock configuration is set by the kernel on import.
                        (out / "descriptors.json").write_text(json.dumps({
                            "device": device.hex(), "config": config.hex()}, indent=2))
                        with native_usb(args, usb, host, device, config, out, "stock"):
                            wait(.5)
                            press("ret")
                            shot("waiting")
                            client_env = dict(env, HOME=str(home), XDG_DATA_HOME=str(home))
                            # The ROM advertises _SD_00 even with no SD image.
                            # This credential belongs to internal storage; do not
                            # enter an unavailable card volume during authentication.
                            # Capacity is checked by dict install in the ROM's normal
                            # installation transaction, after the registry read. A
                            # standalone _Cap/_Unlock immediately after internal-only
                            # authentication can still be forbidden by the stock ROM.
                            commands = ("connect library ja\nmodel\nsetpath mem:///\n"
                                        f"dict auth-internal phoebe 0x{key}\n"
                                        "list\ndict remove EXPLR\ndict install EXPLR\ndict list\n"
                                        "setpath mem:///EXPLR/_CONTENT\nget explorer.d01\n"
                                        "setpath mem:///\nget admini.inf\n"
                                        "disconnect\nexit\n")
                            with (out / "client.log").open("w") as logfile:
                                result = subprocess.run([str(client), "--keep-alt", "--verbose"], cwd=local,
                                    env=client_env, input=commands, stdout=logfile,
                                    stderr=subprocess.STDOUT, text=True, timeout=300)
                            output = (out / "client.log").read_text(errors="replace")
                            print(output[-12000:], flush=True)
                            assert "Extended: CY101" in output, "connect/model failed"
                            assert result.returncode == 0, f"libexword process exited {result.returncode}; see client.log"
                            total, available = install_capacity(output)
                            (out / "obex-capacity.json").write_text(json.dumps({
                                "total": total, "free": available}, indent=2))
                            print(f"OBEX install capacity: {total} / {available}", flush=True)
                            assert total == 100 * 1024**2 and 80 * 1024**2 < available <= total, (total, available)
                            assert "Authentication sucessful." in output, "dict auth failed"
                            assert "No dictionary with id EXPLR installed." in output, "stale EXPLR not removed"
                            for source in (local / "EXPLR").iterdir():
                                if source.is_file():
                                    assert f"Transferring {source.name}...Done" in output, f"transfer failed: {source.name}"
                            registry = (local / "admini.inf").read_bytes()
                            assert len(registry) % 180 == 0, "malformed registry"
                            ids = [registry[i:i+32].split(b"\x00", 1)[0].decode("ascii")
                                   for i in range(0, len(registry), 180)]
                            expected_ids = set(index_report["kept"]) | {"EXPLR"}
                            assert set(ids) == expected_ids and len(ids) == len(expected_ids), ids
                            expected = (local / "EXPLR/explorer.d01").read_bytes()
                            received = (local / "explorer.d01").read_bytes()
                            assert received == expected, "EXPLR payload round-trip mismatch"
                            assert "disconnecting...done" in output, "OBEX disconnect failed"
                            (out / "verified.json").write_text(json.dumps({
                                "bytes": len(received), "sha256": hashlib.sha256(received).hexdigest(),
                                "registry": ids}, indent=2))
                    # Disconnect physically (closing the chardev socket) and
                    # navigate the live guest to the installed dictionary.
                    wait(3)
                    return_to_internal_library(
                        shot, press, wait, timeout=240 * args.timescale,
                        report=lambda message: print(message, flush=True))
                    # Four records in order, EXPLR appended last. Up resets
                    # the selection to the first row; Down selects EXPLR.
                    for _ in range(len(ids)+1):
                        press("up", .35)
                    for _ in range(ids.index("EXPLR")):
                        press("down", .5)
                    shot("explorer-selected")
                    press("ret", 5)
                    im = shot("explorer-home")
                    assert_screen(im, "explorer")
                    for _ in range(8):
                        press("down", .4)
                    assert_screen(shot("remote-selected"), "remote-selected")
                    press("ret", 3)
                    im = shot("remote-start")
                    assert_screen(im, "usb-remote")
                    with socket.create_connection(("127.0.0.1",5555),10) as usb:
                        usb.setsockopt(socket.IPPROTO_TCP,socket.TCP_NODELAY,1)
                        host = UsbHost(usb,timeout=20)
                        wait(2)
                        with (out / "remote-probe.log").open("w") as probe:
                            def report(message):
                                print(message, flush=True)
                                print(message, file=probe, flush=True)
                            device, config = read_guest_descriptors(
                                host, pid=0x6102, required_bulk={0x02, 0x81},
                                report=report)
                        (out / "remote-descriptors.json").write_text(json.dumps({
                            "device":device.hex(),"config":config.hex()},indent=2))
                        with native_usb(args,usb,host,device,config,out,"remote"):
                            remote_test(args,out,expected,registry,shot,env)
                    shot("result")
                    # Exit USB Remote, then exit Explorer. A normal main D01
                    # must return to the firmware Library, not reboot.
                    press("esc", 2)
                    assert_screen(shot("remote-exited"), "explorer")
                    # The USB close path may still be draining input when
                    # the volume screen is first drawn. Allow missed keys,
                    # but only retry while the actual Explorer home is visible.
                    deadline = time.monotonic() + 30 * args.timescale
                    attempt = 0
                    while time.monotonic() < deadline:
                        im = shot(f"normal-exit-{attempt}")
                        if library_screen(im):
                            break
                        assert_screen(im, "explorer")
                        press("esc", 5)
                        attempt += 1
                    else:
                        raise AssertionError("normal D01 did not return to Library")
                    shot("normal-exit")
                    print("NORMAL D01 CLEAN EXIT PASS", flush=True)
                    log = (out / "qemu.log").read_text(errors="replace")
                    free_values = [int(x) for x in re.findall(r"LIBRARY free bytes=(\d+)", log)]
                    assert free_values and all(80 * 1024**2 < n <= 100 * 1024**2 for n in free_values), free_values
                    (out / "capacity.json").write_text(json.dumps({"free_bytes": free_values}, indent=2))
                    try:
                        qmp("quit")
                    except (EOFError, ConnectionResetError):
                        pass
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(15)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()


if __name__ == "__main__":
    main()

