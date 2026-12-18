"""Evidence checks for the pinned EXWord Explorer release and its TFTP bridge."""
import hashlib
import re

VOLUMES = ("drv0", "sys0", "data0", "data1", "data2", "crd0", "crd1", "crd2")
# Fixed title/selected-row crops from the successful release 1.0.0 CI run.
# Exclude the USB request counter and changing transfer details.
SCREENS = {
    "explorer": ((0, 0, 200, 30), "c0504f1f9235c9b82656c74011470b886067b7f19e7342960a8c13fb8e2bec5e"),
    "remote-selected": ((0, 195, 528, 215), "bf4ad622e2f635107f3de2342354acf0a72a92800fe25ed75fcc97cdf3e62f27"),
    "usb-remote": ((0, 0, 200, 30), "3b55c35f32ca6b6d0dcaf3acd310e3a88698f5da3f1cfb5c40f323e91976b99b"),
}


class TftpRemoteError(IOError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def assert_screen(im, name):
    bounds, expected = SCREENS[name]
    assert im.size == (528, 320), im.size
    actual = hashlib.sha256(im.convert("RGB").crop(bounds).tobytes()).hexdigest()
    assert actual == expected, f"{name} screen not reached (crop sha256={actual})"


def parse_listing(data):
    lines = data.decode("utf-8").splitlines()
    entries = [line for line in lines if line]
    assert all(line.startswith(("[DIR]  ", "[FILE] ")) and len(line) > 7
               for line in entries), f"malformed listing: {entries!r}"
    return entries


def probe_volumes(get, report=print):
    """Probe all named backends without writing to system/card volumes.

    Explorer 1.0.0 maps native findfirst -1 to an empty listing, so empty
    does not establish that media is mounted. Only an explicit filesystem
    error on an optional volume is tolerated; transport errors are fatal.
    """
    volumes = {}
    for volume in VOLUMES:
        try:
            data = get(f"{volume}/.exword-list")
            entries = parse_listing(data)
            status = "listed" if entries else "empty-or-unavailable"
            volumes[volume] = {"status": status, "entries": entries}
        except TftpRemoteError as exc:
            if (volume == "drv0" or exc.code != 2 or
                    not re.fullmatch(r"EX-word filesystem error -[0-9]+(?:: .+)?", str(exc))):
                raise
            volumes[volume] = {"status": "filesystem-error", "error": str(exc)}
        report(f"TFTP volume {volume}: {volumes[volume]['status']}, "
               f"{len(volumes[volume].get('entries', []))} entries")
    assert "[DIR]  EXPLR" in volumes["drv0"]["entries"], volumes["drv0"]
    return volumes


def registry_ids(data):
    assert len(data) % 180 == 0, "malformed registry"
    return [data[i:i+32].split(b"\0", 1)[0].decode("ascii")
            for i in range(0, len(data), 180)]


def verify_remote_registry(remote, obex):
    expected = registry_ids(obex)
    actual = registry_ids(remote)
    assert actual == expected, (actual, expected)
    assert actual.count("EXPLR") == 1, actual
    # The firmware may update metadata when launching a dictionary. Compare
    # the record identities strictly and record the full byte comparison.
    return {"ids": actual, "bytes": len(remote),
            "sha256": hashlib.sha256(remote).hexdigest(),
            "obex_sha256": hashlib.sha256(obex).hexdigest(),
            "byte_identical_to_obex": remote == obex}

