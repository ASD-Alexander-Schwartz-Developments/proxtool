# Changelog

## 0.5.0

Works with tag firmware 02.03.00 and the VT04 add-on.

- Release: firmware 02.03.00 needs an ARM before RELEASE. `Tag.release`, `proxtool release` and the window's Release dialog do it for you. Older firmware still takes the plain RELEASE. The Release dialog asks you to type the last 4 characters of the tag address, is modal, and says "outcome unknown" (not "failed") when the link drops after RELEASE was sent: download the tag and look for the RELEASE marker.
- Log markers: RELEASE (width, BLE or I2C) and NO HOST (the add-on saw no host for 30 s) show in downloads.
- New command `proxtool upgrade`: downloads the tag, checks that the whole log arrived, then updates the firmware, sets the clock and checks the version and settings. It stops on a short download and keeps the CSV. You give it the `.gbl` path; no firmware is in this repository.
- NCP dongle: Bluetooth stack 11 only. Reflash the dongle with the NCP image (see NCP-README).
- Settings: firmware 02.03.00 is Logger only (proximity mode 1). Off stays available, with its wake warning, for older firmware.
- Update: after the firmware is sent, proxtool listens up to 75 s for the restarted tag (was 30 s). An add-on on 02.03.00 restarts in standby and advertises only when its host starts it or after 30 s without a host.
- USB adapter (NCP): connections use a 5 s supervision timeout (was 1 s), and a connection that fails while it is set up is tried once more after 1 s. A tag with a weak cell that pauses for a few seconds no longer drops the link. Nothing is ever retried once a command was sent.
- A tag that cannot be reached gives one plain line ("could not reach the tag ... Move closer and try again.") and exit code 2, instead of a traceback.
- `info` and the window's details say "CLOCK NOT SET" when the tag's clock has not been set since it restarted. After a restart the clock carries on from the newest record and runs late: run `settime`.
- `--version` of a packaged build also prints its build id (short commit), so two 0.5.0 builds can be told apart. The "could not reach the tag" line gives one plain reason.
- Window: the Release dialog no longer fails to open on Linux/X11 ("grab failed: window not viewable").

## 0.4.0

See the Git history.
