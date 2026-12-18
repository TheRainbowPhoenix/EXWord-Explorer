# Normal D01 USB regression

The upstream ExQlem native USB integration harness is adapted from
TheRainbowPhoenix/ExQlem commit 062d0d01e5801755dcc090dcc93b2aa198ca5eee
(exword/tools). It uses the owner's pinned public XD-A8500 fixture from
EXeXS_test, authenticates the disposable library, installs the current run's
EXPLR via real libusb/OBEX, and validates the current host bridge over USB/IP.
No ROM or NAND dump is committed in this repository. The fixture is downloaded
and checksum-verified at runtime. The fixture credential in the upstream
harness is solely for this disposable test fixture.

The GitHub Actions job downloads this run's Japanese package and Linux host
artifact, pulls the tested ExQlem image from GHCR, and fails on a missing
PING, bad directory listing, incorrect file contents or failure to cleanly
exit back to the library. USB/IP requires Linux vhci_hcd and sudo on the runner.
The repository must have read access to ghcr.io/therainbowphoenix/exqlem;
configure EXQLEM_TEST_IMAGE with a pinned digest or tag to pin a specific image.
Logs and screenshots are retained on failures. This job is not a mock and
must not be treated as passed when the runner cannot obtain its prerequisites.
