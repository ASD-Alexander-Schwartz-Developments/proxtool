# Copyright 2026 A.S.D - Alexander Schwartz Developments
# SPDX-License-Identifier: Apache-2.0
"""proxtool upgrade: unit tests with a fake tag and a fake firmware update (no radio)."""
import asyncio
import contextlib
import csv
import io
import os
import struct
import tempfile
import time
import unittest
from unittest import mock

from proxtool import cli, dfu, upgrade
from proxtool import link as L
from proxtool import protocol as P

ADDR = "C0:FF:EE:00:10:01"


def make_gbl(version: str) -> bytes:
    return (struct.pack("<I", dfu.GBL_HEADER_TAG) + bytes(60) + struct.pack("<I", dfu.GBL_APP_TAG)
            + b"\x00ProxTit " + version.encode() + b"\x00" + bytes(16))


def rec(i: int) -> P.Record:
    return P.Record(i, 1700000000 + i, 5, "01:02:03:04:05:06", -60, -4)


class World:
    """What the fake tag and the fake update share."""

    def __init__(self, fw="02.02.01", pending=10, deliver=None, regs=None, after_regs=None,
                 after_fw="02.03.00"):
        self.fw = fw
        self.pending = pending
        self.deliver = pending if deliver is None else deliver   # records the download really delivers
        self.regs = dict(regs if regs is not None else {0x00: 1, 0x01: 100, 0x0A: 30})
        self.after_regs = after_regs
        self.after_fw = after_fw
        self.calls = []
        self.connect_failures = 0                                # connections that fail before one works
        self.failures_after_update = 0                           # ... set when the update has run


class FakeTag:
    def __init__(self, world):
        self.w = world

    async def __aenter__(self):
        if self.w.connect_failures > 0:
            self.w.connect_failures -= 1
            raise L.LinkError("not connectable yet")
        return self

    async def __aexit__(self, *exc):
        return None

    async def firmware(self):
        return self.w.fw

    async def legacy(self):
        return int(self.w.fw.split(".")[0]) < 2

    async def info(self):
        self.w.calls.append("info")
        return P.TagInfo(ADDR)

    async def page(self):
        return P.Page(self.w.pending, 0, 0, 1700000000)

    async def get_cfg(self, reg):
        if reg not in self.w.regs:
            raise RuntimeError("no such register")
        return self.w.regs[reg]

    async def download(self, sink, ack=True, progress=None, expected=0):
        self.w.calls.append(("download", ack, expected))
        for i in range(self.w.deliver):
            sink([rec(i)])
        return self.w.deliver

    async def set_time(self, unix=None):
        self.w.calls.append("set_time")
        return 1


class FakeTransport:
    def __init__(self, count=None):
        self.count = count

    async def scan(self, seconds, on_beacon=None):
        if self.count is None:
            return {}
        b = P.Beacon("PRX", ADDR, -4, 80, 1700000000, 1, 1, self.count)
        return {ADDR: (b, -60, 0.0)}


def fake_update_factory(world):
    async def fake_update(address, gbl, progress, transport=None):
        world.calls.append("update")
        world.fw = world.after_fw
        if world.after_regs is not None:
            world.regs = dict(world.after_regs)
        world.connect_failures = world.failures_after_update
        world.calls.append("set_time")          # the real dfu.update sets the clock itself
        return world.fw
    return fake_update


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = self.tmp.name

    def run_upgrade(self, world, gbl_version="02.03.00", transport=None):
        patches = [
            mock.patch.object(upgrade, "Tag", lambda address, transport=None: FakeTag(world)),
            mock.patch.object(dfu, "update", fake_update_factory(world)),
            mock.patch.object(upgrade, "RETRY_S", 0.01),
            mock.patch.object(upgrade, "RECONNECT_S", 0.3),
        ]
        with contextlib.ExitStack() as st:
            for p in patches:
                st.enter_context(p)
            return asyncio.run(upgrade.upgrade(ADDR, make_gbl(gbl_version), self.out,
                                               transport=transport, progress=lambda s: None))

    def csv_rows(self, path):
        with open(path, newline="") as f:
            return list(csv.DictReader(f))

    def test_upgrade_happy_path(self):
        w = World()
        res = self.run_upgrade(w)
        self.assertEqual(len(self.csv_rows(res.csv_path)), 10)
        self.assertEqual(res.records, 10)
        self.assertEqual(w.calls.count("update"), 1)
        self.assertEqual(w.calls.count("set_time"), 1)
        self.assertGreater(w.calls.index("set_time"), w.calls.index("update"))
        self.assertLess(w.calls.index(("download", True, 10)), w.calls.index("update"))
        self.assertEqual((res.fw_before, res.fw_after), ("02.02.01", "02.03.00"))
        self.assertTrue(res.settings_kept)
        base = os.path.basename(res.csv_path)
        self.assertRegex(base, r"^C0FFEE001001-\d{8}T\d{6}-before-upgrade\.csv$")

    def test_upgrade_refuses_short_download(self):
        w = World(pending=10, deliver=7)
        with self.assertRaises(upgrade.UpgradeError) as cm:
            self.run_upgrade(w)
        self.assertNotIn("update", w.calls)
        files = os.listdir(self.out)
        self.assertEqual(len(files), 1)
        self.assertEqual(len(self.csv_rows(os.path.join(self.out, files[0]))), 7)
        self.assertIn(files[0], str(cm.exception))

    def test_upgrade_proceeds_when_tag_logged_more_during_download(self):
        w = World(pending=10, deliver=11)
        res = self.run_upgrade(w)
        self.assertEqual(res.records, 11)
        self.assertEqual(w.calls.count("update"), 1)

    def test_upgrade_refuses_when_download_stops_with_an_error(self):
        w = World(pending=10)

        async def dying(self_, sink, ack=True, progress=None, expected=0):
            for i in range(4):
                sink([rec(i)])
            raise L.LinkError("link lost")
        with mock.patch.object(FakeTag, "download", dying):
            with self.assertRaises(upgrade.UpgradeError):
                self.run_upgrade(w)
        self.assertNotIn("update", w.calls)
        files = os.listdir(self.out)
        self.assertEqual(len(self.csv_rows(os.path.join(self.out, files[0]))), 4)

    def test_upgrade_unreachable_tag_is_an_upgrade_error(self):
        w = World()
        w.connect_failures = 1                           # the first connection fails
        with self.assertRaises(upgrade.UpgradeError) as cm:
            self.run_upgrade(w)
        self.assertIn("nothing was changed", str(cm.exception))
        self.assertEqual(w.calls, [])

    def test_upgrade_legacy_scan_failure_is_an_upgrade_error(self):
        class Broken(FakeTransport):
            async def scan(self, seconds, on_beacon=None):
                raise L.LinkError("radio gone")
        w = World(fw="01.02.28", pending=0)
        with self.assertRaises(upgrade.UpgradeError):
            self.run_upgrade(w, transport=Broken())
        self.assertEqual(w.calls, ["info"])

    def test_upgrade_snapshot_failure_does_not_stop_the_update(self):
        w = World()

        async def bad_cfg(self_, reg):
            raise L.LinkError("no answer")
        with mock.patch.object(FakeTag, "get_cfg", bad_cfg):
            res = self.run_upgrade(w)
        self.assertEqual(w.calls.count("update"), 1)
        self.assertFalse(res.settings_kept)
        self.assertTrue(res.settings_note.startswith("settings not checked: "))
        self.assertEqual(res.records, 10)

    def test_upgrade_refuses_older_gbl(self):
        w = World(fw="02.03.00")
        with self.assertRaises(upgrade.UpgradeError):
            self.run_upgrade(w, gbl_version="02.02.01")
        self.assertEqual(w.calls, [])                       # no download, no update
        self.assertEqual(os.listdir(self.out), [])

    def test_upgrade_refuses_same_version(self):
        w = World(fw="02.03.00")
        with self.assertRaises(upgrade.UpgradeError):
            self.run_upgrade(w)
        self.assertEqual(w.calls, [])

    def test_upgrade_refuses_unreadable_firmware(self):
        w = World(fw="?")
        with self.assertRaises(upgrade.UpgradeError):
            self.run_upgrade(w)
        self.assertEqual(w.calls, [])

    def test_upgrade_legacy_tag(self):
        w = World(fw="01.02.28", pending=0, deliver=6,
                  regs={0x00: 1, 0x01: 1500, 0x02: 6, 0x04: 1000, 0x07: 100, 0x0A: 30},
                  after_regs={0x00: 1, 0x01: 100, 0x02: 1, 0x04: 1000, 0x07: 35, 0x0A: 30,
                              0x0B: 0, 0x0C: 10})
        res = self.run_upgrade(w, transport=FakeTransport(count=6))
        self.assertIn(("download", True, 6), w.calls)        # the beacon count sized the legacy reader
        self.assertEqual(res.records, 6)
        self.assertEqual(res.fw_before, "01.02.28")
        self.assertTrue(res.settings_kept)                   # the radio schedule may move, new registers appear

    def test_upgrade_legacy_unknown_count_refuses(self):
        w = World(fw="01.02.28", pending=0, deliver=6)
        with self.assertRaises(upgrade.UpgradeError):
            self.run_upgrade(w, transport=FakeTransport(count=None))
        self.assertFalse([c for c in w.calls if isinstance(c, tuple)])     # nothing was downloaded
        self.assertNotIn("update", w.calls)

    def test_upgrade_legacy_short_download_refuses(self):
        w = World(fw="01.02.28", pending=0, deliver=3)
        with self.assertRaises(upgrade.UpgradeError):
            self.run_upgrade(w, transport=FakeTransport(count=6))
        self.assertNotIn("update", w.calls)

    def test_upgrade_reports_changed_settings(self):
        w = World(after_regs={0x00: 1, 0x01: 100, 0x0A: 45})   # silence gap changed by the update
        res = self.run_upgrade(w)
        self.assertFalse(res.settings_kept)
        self.assertEqual(res.changed, {0x0A: (30, 45)})

    def test_upgrade_radio_schedule_change_only_allowed_from_01(self):
        w = World(after_regs={0x00: 1, 0x01: 200, 0x0A: 30})
        self.assertFalse(self.run_upgrade(w).settings_kept)

    def test_upgrade_wrong_version_after_update(self):
        w = World(after_fw="02.02.01")
        with self.assertRaises(upgrade.UpgradeError):
            self.run_upgrade(w)

    def test_upgrade_reconnect_retries(self):
        w = World()
        w.failures_after_update = 3
        res = self.run_upgrade(w)
        self.assertEqual(res.fw_after, "02.03.00")

    def test_upgrade_tag_never_comes_back(self):
        w = World()
        w.failures_after_update = 10 ** 6
        with self.assertRaises(upgrade.UpgradeError) as cm:
            self.run_upgrade(w)
        self.assertIn("before-upgrade.csv", str(cm.exception))

    def test_upgrade_update_fails_late_but_tag_is_new(self):
        """dfu.update raises after the file was sent (clock step failed): the clock is set here."""
        w = World()
        orig = fake_update_factory(w)

        async def update_raises(*a, **k):
            await orig(*a, **k)
            w.calls.remove("set_time")
            raise RuntimeError("update sent, but the tag did not answer afterwards")

        with mock.patch.object(upgrade, "Tag", lambda address, transport=None: FakeTag(w)), \
                mock.patch.object(dfu, "update", update_raises), \
                mock.patch.object(upgrade, "RETRY_S", 0.01), mock.patch.object(upgrade, "RECONNECT_S", 0.3):
            res = asyncio.run(upgrade.upgrade(ADDR, make_gbl("02.03.00"), self.out, progress=lambda s: None))
        self.assertEqual(res.fw_after, "02.03.00")
        self.assertEqual(w.calls.count("set_time"), 1)

    def test_upgrade_does_not_wait_twice_when_dfu_did_not_hear_the_tag(self):
        """dfu.update already listened RESTART_FIND_S for the restarted tag: one more try, not another wait."""
        w = World()

        async def not_heard(*a, **k):
            w.connect_failures = 10 ** 6                # the tag never answers after the update
            raise dfu.TagNotHeard("update sent, but the tag was not heard afterwards")

        with mock.patch.object(upgrade, "Tag", lambda address, transport=None: FakeTag(w)), \
                mock.patch.object(dfu, "update", not_heard), \
                mock.patch.object(upgrade, "RETRY_S", 0.01), mock.patch.object(upgrade, "RECONNECT_S", 30.0):
            start = time.monotonic()
            with self.assertRaises(upgrade.UpgradeError) as cm:
                asyncio.run(upgrade.upgrade(ADDR, make_gbl("02.03.00"), self.out, progress=lambda s: None))
        self.assertLess(time.monotonic() - start, 5.0)
        self.assertIn("could not be reached", str(cm.exception))

    def test_upgrade_reconnect_covers_an_addon_restart(self):
        self.assertGreaterEqual(upgrade.RECONNECT_S, dfu.RESTART_FIND_S)

    def test_migrated_regs_are_the_radio_schedule(self):
        self.assertEqual({P.REGS[r] for r in upgrade.MIGRATED_REGS},
                         {"beacon_interval_ms", "beacon_duration_x100ms", "scan_interval_ms", "scan_window_ms"})


class UpgradeCli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.gbl = os.path.join(self.tmp.name, "fw.gbl")
        with open(self.gbl, "wb") as f:
            f.write(make_gbl("02.03.00"))

    def run_cli(self, world, *extra):
        argv = ["upgrade", ADDR, self.gbl, "--out", self.tmp.name, *extra]
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(upgrade, "Tag", lambda address, transport=None: FakeTag(world)), \
                mock.patch.object(dfu, "update", fake_update_factory(world)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as cm:
                cli.main(argv)
                raise SystemExit(0)
        return cm.exception.code, out.getvalue(), err.getvalue()

    def test_upgrade_cli_exit_codes(self):
        w = World(pending=10, deliver=7)
        code, out, err = self.run_cli(w, "--yes")
        self.assertEqual(code, 2)
        self.assertNotIn("update", w.calls)
        self.assertIn("7 of 10", out + err)

    def test_upgrade_cli_without_yes_prints_plan_and_exits_1(self):
        w = World()
        code, out, err = self.run_cli(w)
        self.assertEqual(code, 1)
        self.assertEqual(w.calls, [])
        self.assertIn("02.03.00", out + err)

    def test_upgrade_cli_warns_when_settings_not_checked(self):
        w = World()

        async def bad_cfg(self_, reg):
            raise L.LinkError("no answer")
        with mock.patch.object(FakeTag, "get_cfg", bad_cfg):
            code, out, err = self.run_cli(w, "--yes")
        self.assertEqual(code, 0)
        self.assertIn("settings not checked", out)

    def test_upgrade_cli_success_exits_0(self):
        w = World()
        code, out, err = self.run_cli(w, "--yes")
        self.assertEqual(code, 0)
        self.assertIn("02.03.00", out)


if __name__ == "__main__":
    unittest.main()


class DfuRestartWait(unittest.TestCase):
    """After the file is sent, an add-on 02.03.00+ restarts in standby and advertises only after its
    30 s no-host fallback, or when its Vesper starts it (next poll, up to 60 s)."""

    class Link:
        mtu = 247

        def has(self, uuid):
            return True                                 # already in AppLoader mode

        async def write(self, uuid, data, response=True):
            pass

        async def close(self):
            pass

    class Transport:
        def __init__(self):
            self.finds = []

        async def connect(self, address):
            return DfuRestartWait.Link()

        async def find(self, addresses, timeout):
            self.finds.append(timeout)
            return None if len(self.finds) > 1 else addresses[0]

    def test_dfu_waits_for_an_addon_in_standby(self):
        t = self.Transport()
        texts = []

        async def no_sleep(_s):
            pass

        with mock.patch.object(dfu.asyncio, "sleep", no_sleep):
            with self.assertRaises(dfu.TagNotHeard):
                asyncio.run(dfu.update(ADDR, make_gbl("02.03.00"), lambda s, f: texts.append(s), t))
        self.assertGreaterEqual(dfu.RESTART_FIND_S, 75.0)
        self.assertEqual(t.finds[-1], dfu.RESTART_FIND_S)
        self.assertTrue(any("restart" in s and "up to a minute" in s and "add-on" not in s for s in texts), texts)
