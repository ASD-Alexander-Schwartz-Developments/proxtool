# Upgrade from the old downloader

This page is for you if your tags still run firmware 01.02.28 and you
download them with the old Python downloader. It moves one tag at a time to
firmware 02.03.00. The upgrade saves every record first and updates the tag
only if all records are safe on your computer.

## What you need

- The new Bluetooth dongle (Thunderboard with the new NCP firmware), or the
  Bluetooth of your computer.
- proxtool 0.5.0 or later.
- The firmware file `.gbl` for 02.03.00 from ASD.
- The tag, within a few metres, with its battery connected.

## Order of work

1. **Dongle.** Flash the new NCP firmware on the dongle. proxtool works only
   with this version. Plug the dongle in.
2. **proxtool.** Install proxtool 0.5.0. Replace the old downloader.
3. **Tags.** Upgrade the tags one at a time (see below).
4. **Vesper.** Update the Vesper to firmware v1.24 only after all its tags
   are upgraded.
5. **Check.** Run `proxtool info` on each tag. Check that the firmware is
   02.03.00 and that the clock is right.

## Upgrade one tag

1. Put the tag next to the dongle.
2. Run the command with your tag address and file name:

   `proxtool --via ncp upgrade C0:FF:EE:00:10:01 proxtit-02.03.00.gbl --out backup --yes`

   Without `--yes` proxtool only shows the plan and changes nothing.
3. Wait for `done`. It takes a few minutes. Keep the tag close.
4. Look at the last lines. They show the firmware change and whether the
   settings are kept.

proxtool does these steps in this order:

1. It checks the file. The file must be newer than the tag's firmware.
2. It downloads all records to `backup/<tag>-<date>-before-upgrade.csv`.
3. It checks that it saved as many records as the tag reported.
4. It updates the firmware.
5. It sets the clock, and checks the firmware version.
6. It compares the settings with the settings before.

## If proxtool refuses or stops

proxtool prints `UPGRADE STOPPED` and the reason. It stops with exit code 2.

- **The download is short.** The link dropped, or fewer records arrived than
  the tag reported. The tag was not updated. The CSV file keeps the records
  that arrived. Move closer and run the command again. A second run makes a
  new file. Keep the first file: those records are no longer on the tag.
- **The file is not newer.** The tag already has this firmware or a newer one.
  Nothing was changed.
- **The tag was not heard.** An old tag shows its record count only in its
  Bluetooth signal. Move closer and try again.
- **The tag does not answer after the update.** Your records are already
  saved. Wait one minute. Run `proxtool info` for the tag. If it does not
  show up, run the update again with the same file. Use `proxtool update`.
- **The settings changed.** proxtool lists them. On a tag from 01.x the radio
  timing (beacon and scan) may move to the new values. That is expected and
  is not listed. Check every other setting before you use the tag.

See also [Firmware Updates](Firmware-Updates) and [Older Firmware](Older-Firmware).
