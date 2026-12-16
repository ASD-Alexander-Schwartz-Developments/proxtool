# Changelog

## 0.5.0

Works with tag firmware 02.03.00 and the VT04 add-on.

- Release: firmware 02.03.00 needs an ARM before RELEASE. `Tag.release`, `proxtool release` and the window's Release dialog do it for you. Older firmware still takes the plain RELEASE. The Release dialog asks you to type the last 4 characters of the tag address, is modal, and says "outcome unknown" (not "failed") when the link drops after RELEASE was sent: download the tag and look for the RELEASE marker.
- Log markers: RELEASE (width, BLE or I2C) and NO HOST (the add-on saw no host for 30 s) show in downloads.
- New command `proxtool upgrade`: downloads the tag, checks that the whole log arrived, then updates the firmware, sets the clock and checks the version and settings. It stops on a short download and keeps the CSV. You give it the `.gbl` path; no firmware is in this repository.
- NCP dongle: Bluetooth stack 11 only. Reflash the dongle with the NCP image (see NCP-README).
- Settings: firmware 02.03.00 is Logger only (proximity mode 1). Off stays available, with its wake warning, for older firmware.
- Update: after the firmware is sent, proxtool listens up to 75 s for the restarted tag (was 30 s). An add-on on 02.03.00 restarts in standby and advertises only when its host starts it or after 30 s without a host.
- Window: the Release dialog no longer fails to open on Linux/X11 ("grab failed: window not viewable").

## 0.4.0

See the Git history.
