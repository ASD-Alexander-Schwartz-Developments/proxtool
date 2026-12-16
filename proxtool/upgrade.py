# Copyright 2026 A.S.D - Alexander Schwartz Developments
# SPDX-License-Identifier: Apache-2.0
"""`proxtool upgrade`: move one tag to a newer firmware without losing its log.

The order is the point. The log is downloaded first, to a CSV that is kept in
every case, and the count of records written is compared with the count the tag
reported before the download. Only when the two are equal is the firmware
updated. Then the tag is reached again, the version is checked, and its
settings are compared with those before the update.

Works for tags on 01.x firmware too (their log is read destructively, record by
record, which makes the "store before the next read" rule of Tag.download
the only protection: a short or failed download stops the upgrade).
"""
from __future__ import annotations

import asyncio
import datetime as dt
import os
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, Optional, Tuple

from . import dfu
from . import link as L
from . import protocol as P
from .tag import Tag, parse_version

# Registers the 01.x -> 02.x migration may change: the radio schedule, when it still
# holds the old factory values. Proxtit/params.c: ParamsMigrateV1(), run from
# ParamsInit() on the first start after 01.x; the number of changes shows in
# ParamsChangedAtBoot() and in the SETTINGS marker.
MIGRATED_REGS = frozenset({
    0x01,       # beacon_interval_ms
    0x02,       # beacon_duration_x100ms
    0x04,       # scan_interval_ms
    0x07,       # scan_window_ms
})

RECONNECT_S = dfu.RESTART_FIND_S   # how long to keep trying to reach the tag after the update (an add-on
                                   # restarts in standby: up to ~60 s before it advertises)
RETRY_S = 2.0
LEGACY_SCAN_S = 6.0         # a 01.x tag reports its record count only in its beacon
LEGACY_SCAN_TRIES = 3


class UpgradeError(Exception):
    """The upgrade stopped. If a CSV was written it is named in the message."""


@dataclass
class UpgradeResult:
    csv_path: str
    records: int
    fw_before: str
    fw_after: str
    settings_kept: bool
    changed: Dict[int, Tuple[int, int]] = field(default_factory=dict)   # reg -> (before, after), unexpected only
    settings_note: str = ""             # set when the settings could not be compared: "settings not checked: ..."


async def _snapshot(tag: Tag) -> Dict[int, int]:
    regs: Dict[int, int] = {}
    for reg in P.REGS:
        try:
            regs[reg] = await tag.get_cfg(reg)
        except RuntimeError:
            pass                            # older firmware: fewer registers
    return regs


async def _legacy_count(transport, address: str) -> Optional[int]:
    """Records waiting on a 01.x tag, from its beacon. None if it is not heard."""
    want = address.upper()
    for _ in range(LEGACY_SCAN_TRIES):
        seen = await transport.scan(LEGACY_SCAN_S)
        for uid, (b, _rssi, _wall) in seen.items():
            if uid.upper() == want and not b.is_sim:
                return b.count
    return None


def _csv_name(address: str) -> str:
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S")
    return f"{address.upper().replace(':', '')}-{stamp}-before-upgrade.csv"


def compare_settings(before: Dict[int, int], after: Dict[int, int], from_legacy: bool) -> Dict[int, Tuple[int, int]]:
    """Registers that changed and were not expected to. A register missing on one
    side (01.x has fewer) is not a change."""
    allowed = MIGRATED_REGS if from_legacy else frozenset()
    return {r: (before[r], after[r]) for r in before
            if r in after and before[r] != after[r] and r not in allowed}


async def upgrade(address: str, gbl: bytes, out_dir: str, transport=None,
                  progress: Callable[[str], None] = print) -> UpgradeResult:
    from .cli import append_csv

    # 1. The file, and whether it is newer than what the tag runs.
    try:
        gbl_info = dfu.check_gbl(gbl)
    except ValueError as e:
        raise UpgradeError(f"the firmware file is not usable: {e}")
    want = gbl_info.version
    if want is None or parse_version(want) is None:
        raise UpgradeError("the firmware file does not say which version it holds; nothing was changed")

    # 2. What the tag runs now. Any failure to reach it is a refusal: nothing was changed.
    expected: Optional[int] = None
    try:
        async with Tag(address, transport) as tag:
            fw_before = await tag.firmware()
            have = parse_version(fw_before)
            if have is None:
                raise UpgradeError(f"cannot read the tag's firmware version ({fw_before}); nothing was changed")
            if parse_version(want) <= have:
                raise UpgradeError(f"the file holds firmware {want}, the tag already runs {fw_before}; "
                                   "nothing was changed")
            legacy = await tag.legacy()
            await tag.info()
        progress(f"tag {address}: firmware {fw_before}, update to {want}")
        if legacy:
            # 01.x has no way to ask for the count over a connection: read it from the beacon.
            expected = await _legacy_count(transport or L.current(), address)
    except UpgradeError:
        raise
    except Exception as e:
        raise UpgradeError(f"could not reach the tag ({e}); nothing was changed. Move closer and try again")
    if legacy and expected is None:
        raise UpgradeError("cannot tell how many records the tag holds (its beacon was not heard); "
                           "nothing was changed. Move closer and try again")

    # 3. Download everything, to a file that is kept whatever happens next.
    os.makedirs(out_dir, exist_ok=True)
    csv_path = os.path.join(out_dir, _csv_name(address))
    append_csv(csv_path, [])                # the file exists, with its header, even for an empty log
    written = 0
    snapshot_error = ""

    def sink(recs):
        nonlocal written
        append_csv(csv_path, recs)          # on disk before Tag.download lets the tag delete them
        written += len(recs)

    try:
        async with Tag(address, transport) as tag:
            if not legacy:
                expected = (await tag.page()).pending
            progress(f"downloading {expected} record(s) to {csv_path}")
            await tag.download(sink, ack=True, expected=expected)
            # 5. Settings before the update. A failure here must not stop the update:
            # the download is complete and the records are safe.
            try:
                regs_before: Optional[Dict[int, int]] = await _snapshot(tag)
            except Exception as e:
                regs_before, snapshot_error = None, str(e) or type(e).__name__
    except Exception as e:                  # link dropped, tag out of range, refused ack ...
        raise UpgradeError(f"the download stopped after {written} of {expected} record(s): {e}. "
                           f"The tag was not updated. What was read is kept in {csv_path}")

    # 4. At least the reported count must be saved (a tag keeps logging during the download).
    if written < expected:
        raise UpgradeError(f"only {written} of {expected} record(s) were read. "
                           f"The tag was not updated. What was read is kept in {csv_path}")
    progress(f"{written} record(s) saved; updating the firmware")

    # 6. Update. dfu.update also reconnects and sets the tag clock; if it fails after
    # the file was sent, the tag may well be on the new firmware, so look before giving up.
    last_stage = [""]

    def stage(text: str, frac: float) -> None:
        head = text.split(" (")[0]
        if head != last_stage[0]:
            last_stage[0] = head
            progress(head)

    clock_set = False
    update_error: Optional[Exception] = None
    try:
        await dfu.update(address, gbl, stage, transport)
        clock_set = True
    except Exception as e:
        update_error = e

    # 7. Reach the tag again (retry), read version and settings; set the clock only
    # if dfu.update did not get to it.
    # dfu.update already listened RESTART_FIND_S for the restarted tag: one more try, not a second wait.
    wait = 0.0 if isinstance(update_error, dfu.TagNotHeard) else RECONNECT_S
    deadline = time.monotonic() + wait
    fw_after, regs_after, last = "?", {}, update_error      # regs_after None: snapshot failed
    while True:
        try:
            async with Tag(address, transport) as tag:
                fw_after = await tag.firmware()
                if not clock_set and fw_after != "?" and parse_version(fw_after) == parse_version(want):
                    await tag.set_time()
                    clock_set = True
                try:
                    regs_after = await _snapshot(tag)
                except Exception as e:      # the version is what matters here: do not retry the connection
                    regs_after, snapshot_error = None, snapshot_error or str(e) or type(e).__name__
            break
        except Exception as e:
            last = e
            if time.monotonic() >= deadline:
                why = f" ({update_error})" if update_error else f" ({last})"
                raise UpgradeError(f"the tag could not be reached after the update{why}. Your records are saved in "
                                   f"{csv_path}. Check the tag with `proxtool info {address}`, and run the update "
                                   "again if it is in update mode")
            await asyncio.sleep(RETRY_S)

    # 8. Version.
    if parse_version(fw_after) != parse_version(want):
        raise UpgradeError(f"the tag reports firmware {fw_after}, expected {want}"
                           + (f" ({update_error})" if update_error else "")
                           + f". Your records are saved in {csv_path}")

    # 9. Settings.
    if regs_before is None or regs_after is None:
        note = f"settings not checked: {snapshot_error}"
        progress(f"firmware {fw_after}")
        return UpgradeResult(csv_path, written, fw_before, fw_after, False, {}, note)
    changed = compare_settings(regs_before, regs_after, have[0] < 2)
    progress(f"firmware {fw_after}, clock set" if clock_set else f"firmware {fw_after}")
    return UpgradeResult(csv_path, written, fw_before, fw_after, not changed, changed)
