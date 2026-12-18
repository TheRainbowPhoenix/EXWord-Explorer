# Experimental boot USB Remote

This separate UPDADN2 module is **not** a D01 add-in. The engineering
loader does not map 0x74000000, so the module uses an exact fingerprint
of the native RC10/AC10 ROM file-dispatch table. Unknown ROMs return -33.
The USB function controller is polled directly, using the fxlink
vendor interface and EXFS/1 framing. The existing host bridge provides
localhost TFTP; there is no IP stack or TFTP server on the calculator.

* Select USB Remote on the last line of the volume picker.
* The initial implementation is experimental. It reads supported
  native volumes and permits file creation/append only in crd0/CASIO.
  Delete/rename and internal NOR writes are deliberately disabled.
* SD writes are sequential: the native FAT write service always appends.
* Never flash an actual device to test an unverified updater; the ROM
  update menu may have side effects. Keep full backups.
* The ClassPad Fugue driver has a different NOR span and geometry.
  It is useful for a future independent backend, but its flash-write
  callbacks must not be used on unidentified EX-word hardware.
  No raw Fugue/CFI operations are implemented here.

## ExQlem integration

The test harness `host/boot_exqlem_test.py` creates an expendable FAT16
SD image and uses actual USB bridge frames over loopback TCP. It tests
USB enumeration, EXFS list/read, and actual TFTP uploads/downloads.
It expects a ROM that enters the test menu on boot. A diagnostic ROM
copy may bypass the test-menu entry condition; the actual firmware SD
loader still loads the CI image. Do not use a diagnostic ROM on hardware.
