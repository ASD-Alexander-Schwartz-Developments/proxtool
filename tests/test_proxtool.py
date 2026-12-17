# Copyright 2026 A.S.D - Alexander Schwartz Developments
# SPDX-License-Identifier: Apache-2.0
"""proxtool unit tests (no radio): python -m unittest discover -s tests"""
import argparse
import asyncio
import contextlib
import io
import os
import pathlib
import re
import struct
import unittest

from proxtool import cli, gui
from proxtool import link as L
from proxtool import protocol as P
from proxtool import tag
from proxtool import calibrate, dfu, model, ncp, scenario, settings, verify

PEERSIM_C = os.path.join(os.path.dirname(__file__), "..", "..", "..", "Proxtit", "peersim.c")
PEERSIM_H = os.path.join(os.path.dirname(__file__), "..", "..", "..", "Proxtit", "peersim.h")


def beacon_payload(tx=-1, bat=80, sdt=1700000000, uid=bytes([1, 2, 3, 4, 5, 6]), mode=1, flags=1, count=7):
    return struct.pack("<bBI", tx, bat, sdt) + uid + struct.pack("<BBI", mode, flags, count)


def record_bytes(start, dur, uid, rssi, tx):
    return struct.pack("<II", start, dur) + uid + struct.pack("<bb", rssi, tx)


class Protocol(unittest.TestCase):
    def test_beacon(self):
        b = P.parse_beacon({P.COMPANY_ID: beacon_payload()}, "PRX")
        self.assertEqual(b.uid, "06:05:04:03:02:01")
        self.assertEqual((b.tx_power, b.battery_pct, b.time, b.mode, b.flags, b.count),
                         (-1, 80, 1700000000, 1, 1, 7))
        self.assertFalse(b.is_sim)
        self.assertIsNone(P.parse_beacon({P.COMPANY_ID: beacon_payload()}, "XYZ"))
        self.assertIsNone(P.parse_beacon({0x1234: beacon_payload()}, "PRX"))
        self.assertTrue(P.parse_beacon({P.COMPANY_ID: beacon_payload()}, "PRS").is_sim)

    def test_uid_roundtrip(self):
        self.assertEqual(P.uid_str(P.uid_bytes("AA:BB:CC:DD:EE:0F")), "AA:BB:CC:DD:EE:0F")

    def test_log_read(self):
        uid = bytes([0x11, 0x22, 0x33, 0x44, 0x55, 0x66])
        data = bytes([2]) + struct.pack("<I", 41) + record_bytes(100, 5, uid, -50, -1) \
            + record_bytes(200, 6, bytes([2, 255, 255, 255, 255, 255]), 127, 0)
        first, recs = P.parse_log_read(data)
        self.assertEqual(first, 41)
        self.assertEqual([r.seq for r in recs], [41, 42])
        self.assertEqual(recs[0].peer, "66:55:44:33:22:11")
        self.assertIsNone(recs[0].marker)
        self.assertEqual(recs[1].marker, "TIMESET")
        self.assertIn("step +194", recs[1].describe())
        self.assertEqual(P.parse_log_read(bytes([0]) + struct.pack("<I", 9)), (9, []))
        with self.assertRaises(ValueError):
            P.parse_log_read(bytes([3]) + struct.pack("<I", 0) + bytes(16))

    def test_cp_and_replies(self):
        self.assertEqual(len(P.cp(P.CMD_LOGACK, struct.pack("<IH", 1, 2))), P.CP_LEN)
        r = bytes([P.CMD_GETPAGE | 0x80]) + struct.pack("<IIII", 5, 10, 2, 1700000000) + bytes(11)
        self.assertTrue(P.reply_ok(r, P.CMD_GETPAGE))
        self.assertEqual(P.parse_getpage(r), P.Page(5, 10, 2, 1700000000))
        r = bytes([P.CMD_LOGACK | 0x80]) + struct.pack("<HII", 3, 2, 13) + bytes(17)
        self.assertEqual(P.parse_logack(r), (3, 2, 13))
        r = bytes([P.CMD_GETSTATS | 0x80, 1]) + struct.pack("<IIIIIIH", 1, 2, 3, 4, 5, 6, 7)
        self.assertEqual(P.parse_stats(r)["split_rssi"], 7)
        self.assertEqual(P.reg_value(3, 0xFFF6), -10)


class Scenario(unittest.TestCase):
    @unittest.skipUnless(os.path.exists(PEERSIM_C), "firmware sources not here (stand-alone proxtool)")
    def test_matches_peersim_c(self):
        """scenario.py must mirror the simulator firmware's table."""
        src = pathlib.Path(PEERSIM_C).read_text(encoding="utf-8")
        body = src[src.index("segs[] = {"):src.index("};", src.index("segs[] = {"))]
        rows = [tuple(int(x) for x in m.groups())
                for m in re.finditer(r"\{\s*(\d+),\s*(\d+),\s*(\d+),\s*(\d+),\s*(\d+),\s*(\d+),\s*(\d+)\s*\}", body)]
        self.assertEqual(rows, scenario.SEGMENTS)
        hdr = pathlib.Path(PEERSIM_H).read_text(encoding="utf-8")
        self.assertIn(f"#define PEERSIM_VERSION      {scenario.VERSION}", hdr)
        self.assertIn(f"#define PEERSIM_PERIOD_S     {scenario.PERIOD_S}u", hdr)
        self.assertIn(f"#define PEERSIM_PEERS        {scenario.PEERS}", hdr)

    def test_expected(self):
        exp = scenario.expected_encounters()
        by = {}
        for e in exp:
            by.setdefault(e.peer, []).append(e)
        self.assertEqual([(e.start, e.duration) for e in by[1]], [(60, 599)])
        self.assertEqual([(e.start, e.duration) for e in by[2]], [(100, 900), (1000, 900), (1900, 299)])
        self.assertEqual(len(by[3]), 1)                       # 20 s silences merge
        self.assertEqual([e.duration for e in by[4]], [59, 59, 59])   # 60 s silences split
        self.assertNotIn(5, by)                               # always far
        self.assertEqual([e.duration for e in by[6]], [29] * 5)
        self.assertEqual([(e.start, e.duration) for e in by[7]], [(2400, 299)])
        self.assertEqual(sum(1 for p in range(8, 21) if by.get(p)), 13)
        self.assertEqual([(e.start, e.duration) for e in by[21]], [(1300, 799)])   # level changes: one record
        self.assertEqual(len(exp), 28)

    def test_level_split_runs(self):
        """With the level-change split on, peer 21's run ends at each held change,
        not at the 5 s blip; nothing else changes."""
        off = scenario.expected_runs(30)
        on = scenario.expected_runs(30, rssi_split_db=10, split_hold_s=10)
        self.assertEqual([(r.start, r.duration) for r in on if r.peer == 21], [(1300, 399), (1700, 199), (1900, 199)])
        self.assertEqual([r for r in on if r.peer != 21], [r for r in off if r.peer != 21])
        self.assertEqual(scenario.level_cuts(21, 20, 10), [])          # 15 dB < 20 dB step
        self.assertEqual(scenario.level_cuts(21, 10, 300), [])         # 200 s < 300 s hold
        self.assertEqual(scenario.level_cuts(21, 10, 4), [1500, 1505, 1700, 1900])   # the blip counts at 4 s


def piece_len(expected, jitter, max_s=900):
    """What the tag stores: a max-length piece is cut on the first beacon after
    max_s (a little longer); other encounters lose a little at the edges."""
    return expected + jitter if expected >= max_s else max(1, expected - jitter)


def tag_log(sim_uid, loop_wall0, loops, jitter=2, drop=None, extra=None):
    """Records a perfect tag would log for `loops` scenario loops."""
    recs, seq = [], 0
    for k in range(loops):
        for e in scenario.expected_encounters():
            if drop and (k, e.peer, e.start) == drop:
                continue
            uid = P.uid_bytes(scenario.peer_uid(sim_uid, e.peer))
            start = int(loop_wall0 + k * scenario.PERIOD_S + e.start + jitter)
            recs.append(P.parse_record(seq, record_bytes(start, piece_len(e.duration, jitter), uid, -50, -1)))
            seq += 1
    for r in extra or []:
        recs.append(r)
    return recs


class Verify(unittest.TestCase):
    SIM = "C0:FF:EE:00:11:22"
    W0 = 1_700_000_000

    def run_check(self, recs, loops=2):
        # Simulator booted at W0 - 100: scenario t = wall - (W0 - 100).
        sim = verify.Clock([(self.W0, 100), (self.W0 + 7200, 7300)])
        tag = verify.Clock([(self.W0, self.W0)])
        window = (self.W0, self.W0 + loops * scenario.PERIOD_S + 400)
        return verify.check(recs, self.SIM, sim, tag, window)

    def test_pass(self):
        rep = self.run_check(tag_log(self.SIM, self.W0 - 100, 3))
        self.assertTrue(rep.passed, rep.summary())
        self.assertGreater(len(rep.matched), 40)

    def test_missing(self):
        rep = self.run_check(tag_log(self.SIM, self.W0 - 100, 3, drop=(1, 4, 1120)))
        self.assertFalse(rep.passed)
        self.assertEqual([(m.expected.peer, m.expected.start) for m in rep.missing], [(4, 1120)])

    def test_fragment_and_far(self):
        frag = P.parse_record(999, record_bytes(self.W0 - 100 + 3600 + 500, 20,
                                                P.uid_bytes(scenario.peer_uid(self.SIM, 1)), -50, -1))
        far = P.parse_record(1000, record_bytes(self.W0 + 100, 20,
                                                P.uid_bytes(scenario.peer_uid(self.SIM, 5)), -50, -1))
        other = P.parse_record(1001, record_bytes(self.W0 + 100, 20, bytes(6), -50, -1))
        rep = self.run_check(tag_log(self.SIM, self.W0 - 100, 3, extra=[frag, far, other]))
        self.assertFalse(rep.passed)
        self.assertEqual(len(rep.unexpected), 1)
        self.assertEqual(len(rep.far_logged), 1)
        self.assertEqual(len(rep.other_peers), 1)

    def test_level_split(self):
        """A tag with the level-change split on logs peer 21 as three touching
        records: they are three runs, not pieces of one (only max-length pieces chain)."""
        recs = [r for r in tag_log(self.SIM, self.W0 - 100, 3) if r.peer != scenario.peer_uid(self.SIM, 21)]
        uid = P.uid_bytes(scenario.peer_uid(self.SIM, 21))
        seq = 5000
        for k in range(3):
            for st, d in ((1300, 399), (1700, 199), (1900, 199)):
                recs.append(P.parse_record(seq, record_bytes(int(self.W0 - 100 + k * 3600 + st + 2), d - 2, uid, -50, -1)))
                seq += 1
        sim = verify.Clock([(self.W0, 100), (self.W0 + 7200, 7300)])
        tag = verify.Clock([(self.W0, self.W0)])
        window = (self.W0, self.W0 + 2 * scenario.PERIOD_S + 400)
        rep = verify.check(recs, self.SIM, sim, tag, window, rssi_split_db=10, split_hold_s=10)
        self.assertTrue(rep.passed, rep.summary())
        rep = verify.check(recs, self.SIM, sim, tag, window)          # split off: these are wrong
        self.assertFalse(rep.passed)

    def test_tag_clock_drift(self):
        """A tag clock running 1 s per 10 min fast is corrected from the two observations."""
        recs = tag_log(self.SIM, self.W0 - 100, 3, jitter=0)
        for r in recs:
            r.start += int((r.start - self.W0) / 600)
        sim = verify.Clock([(self.W0, 100), (self.W0 + 7200, 7300)])
        tag = verify.Clock([(self.W0, self.W0), (self.W0 + 7600, self.W0 + 7600 + 12)])
        rep = verify.check(recs, self.SIM, sim, tag, (self.W0, self.W0 + 7600), tol_start_s=3)
        self.assertTrue(rep.passed, rep.summary())


def run_log(sim_uid, sim_boot, w_from, w_to, tag_offset=0, seq0=0, jitter=2):
    """Records a correct tag logs while the simulator (booted at wall sim_boot)
    plays between w_from and w_to; tag clock = wall + tag_offset."""
    recs, seq = [], seq0
    k = int((w_from - sim_boot) // scenario.PERIOD_S) - 1
    while sim_boot + k * scenario.PERIOD_S < w_to:
        for e in scenario.expected_encounters():
            w = sim_boot + k * scenario.PERIOD_S + e.start + jitter
            if w < w_from or w + e.duration + 30 > w_to:
                continue
            uid = P.uid_bytes(scenario.peer_uid(sim_uid, e.peer))
            recs.append(P.parse_record(seq, record_bytes(int(w + tag_offset), piece_len(e.duration, jitter),
                                                         uid, -50, -1)))
            seq += 1
        k += 1
    recs.sort(key=lambda r: r.start)
    for i, r in enumerate(recs):
        r.seq = seq0 + i
    return recs


def boot_marker(seq, tag_time, boots):
    return P.parse_record(seq, record_bytes(tag_time, 1, bytes([1, 255, 255, 255, 255, 255]), 127, boots))


class Run(unittest.TestCase):
    """verify.check_run: whole runs with restarts and power cuts."""
    SIM = "C0:FF:EE:00:11:22"
    W0 = 1_700_000_000

    def test_sim_restart_observed(self):
        boot_a, boot_b = self.W0 - 100, self.W0 + 5000
        end = self.W0 + 4 * 3600
        recs = run_log(self.SIM, boot_a, self.W0, boot_b) + run_log(self.SIM, boot_b, boot_b, end, seq0=500)
        sim = [verify.SimObs(self.W0, 100, 5), verify.SimObs(end, end - boot_b, 6)]
        tag = [verify.TagObs(self.W0, self.W0, 3, 50), verify.TagObs(end, end, 3, 50 + end - self.W0)]
        rep = verify.check_run(recs, self.SIM, sim, tag, 3, (self.W0, end))
        self.assertTrue(rep.passed, rep.summary())
        self.assertTrue(any("restarted at" in n for n in rep.notes), rep.notes)
        self.assertGreater(len(rep.matched), 60)

    def test_sim_restart_unobserved(self):
        """Two restarts, one never seen: its stretch is skipped, not failed."""
        boot_a, boot_b, boot_c = self.W0 - 100, self.W0 + 5000, self.W0 + 9000
        end = self.W0 + 5 * 3600
        recs = (run_log(self.SIM, boot_a, self.W0, boot_b) + run_log(self.SIM, boot_b, boot_b, boot_c, seq0=300)
                + run_log(self.SIM, boot_c, boot_c, end, seq0=600))
        sim = [verify.SimObs(self.W0, 100, 5), verify.SimObs(end, end - boot_c, 7)]
        tag = [verify.TagObs(self.W0, self.W0, 3, 50), verify.TagObs(end, end, 3, 50 + end - self.W0)]
        rep = verify.check_run(recs, self.SIM, sim, tag, 3, (self.W0, end))
        self.assertTrue(rep.passed, rep.summary())
        self.assertTrue(any("unobserved" in n for n in rep.notes), rep.notes)

    def test_tag_power_cut(self):
        """Power lost for 2 h; the tag comes back with its clock 2 h behind."""
        boot = self.W0 - 100
        cut, back = self.W0 + 3 * 3600 + 200, self.W0 + 5 * 3600
        end = self.W0 + 8 * 3600
        before = run_log(self.SIM, boot, self.W0, cut)
        lag = back - cut                                   # tag clock restored to ~the cut time
        after = run_log(self.SIM, boot, back, end, tag_offset=-lag, seq0=len(before) + 1)
        recs = before + [boot_marker(len(before), cut, 4)] + after
        sim = [verify.SimObs(self.W0, 100, 5), verify.SimObs(end, end - boot, 5)]
        tag = [verify.TagObs(self.W0, self.W0, 3, 50), verify.TagObs(end, end - lag, 4, end - back)]
        rep = verify.check_run(recs, self.SIM, sim, tag, 3, (self.W0, end))
        self.assertTrue(rep.passed, rep.summary())
        self.assertTrue(any("tag restarted" in n for n in rep.notes), rep.notes)
        self.assertEqual(len(rep.markers), 1)

    def test_tag_boot_never_read(self):
        """A boot with no clock reading cannot be placed in time: reported, not judged."""
        boot = self.W0 - 100
        cut = self.W0 + 2 * 3600 + 200
        before = run_log(self.SIM, boot, self.W0, cut)
        after = run_log(self.SIM, boot, cut + 600, cut + 7200, tag_offset=-600, seq0=len(before) + 1)
        recs = before + [boot_marker(len(before), cut, 4)] + after
        sim = [verify.SimObs(self.W0, 100, 5)]
        tag = [verify.TagObs(self.W0, self.W0, 3, 50)]
        rep = verify.check_run(recs, self.SIM, sim, tag, 3, (self.W0, cut + 7200))
        self.assertTrue(any("not checked" in n for n in rep.notes), rep.notes)
        self.assertEqual(rep.unexpected, [])

    def test_split_detected(self):
        """A crowd encounter logged in two pieces is a failure."""
        boot = self.W0 - 100
        end = self.W0 + 2 * 3600
        recs = run_log(self.SIM, boot, self.W0, end)
        victim = next(r for r in recs if r.peer == scenario.peer_uid(self.SIM, 12))
        half = victim.duration // 2
        tail = P.parse_record(9999, record_bytes(victim.start + half + 40, victim.duration - half - 40,
                                                 P.uid_bytes(victim.peer), -50, -1))
        victim.duration = half
        sim = [verify.SimObs(self.W0, 100, 5)]
        tag = [verify.TagObs(self.W0, self.W0, 3, 50)]
        rep = verify.check_run(recs + [tail], self.SIM, sim, tag, 3, (self.W0, end))
        self.assertFalse(rep.passed)
        self.assertEqual(len(rep.missing), 1)

    def test_soft_split_accepted(self):
        """Peer 3's 20 s silences are 10 s under the gap: a split there is accepted
        (and listed); the same split of peer 1, which has no silence, fails."""
        boot = self.W0 - 100
        end = self.W0 + 2 * 3600
        sim = [verify.SimObs(self.W0, 100, 5)]
        tag = [verify.TagObs(self.W0, self.W0, 3, 50)]

        def split(recs, peer, at_scen, gap):
            v = next(r for r in recs if r.peer == scenario.peer_uid(self.SIM, peer) and r.start > self.W0 + 600)
            cut = int(v.start - (v.start - boot) % scenario.PERIOD_S + at_scen) - v.start
            tail = P.parse_record(9999, record_bytes(v.start + cut + gap, v.duration - cut - gap,
                                                     P.uid_bytes(v.peer), -50, -1))
            v.duration = cut
            return recs + [tail]

        # Peer 3 is on 300-339, silent 340-359: heard until ~337, again from ~365.
        recs = split(run_log(self.SIM, boot, self.W0, end), 3, 337, 28)
        rep = verify.check_run(recs, self.SIM, sim, tag, 3, (self.W0, end))
        self.assertTrue(rep.passed, rep.summary())
        self.assertEqual(len(rep.soft_splits), 1)
        recs = split(run_log(self.SIM, boot, self.W0, end), 1, 337, 31)
        rep = verify.check_run(recs, self.SIM, sim, tag, 3, (self.W0, end))
        self.assertFalse(rep.passed)

    def test_encounter_in_progress_at_start(self):
        """Peer 2 already in range when the run starts: the tag's pieces are offset
        from the scenario's 900 s boundaries; that encounter is not judged."""
        boot = self.W0 - 400                       # scenario t = 400 at the start: peer 2 since t = 100
        end = self.W0 + 2 * 3600
        recs = [r for r in run_log(self.SIM, boot, self.W0 + 3600, end)]
        uid = P.uid_bytes(scenario.peer_uid(self.SIM, 2))
        first = [P.parse_record(800, record_bytes(self.W0 + 2, 906, uid, -50, -1)),
                 P.parse_record(801, record_bytes(self.W0 + 908, 890, uid, -50, -1))]   # peer 2 leaves at W0 + 1799
        sim = [verify.SimObs(self.W0, 400, 5)]
        tag = [verify.TagObs(self.W0, self.W0, 3, 50)]
        rep = verify.check_run(recs + first, self.SIM, sim, tag, 3, (self.W0, end))
        self.assertEqual([r for r in rep.unexpected if r.seq >= 800], [], rep.summary())
        self.assertFalse(any(m.expected.peer == 2 and m.wall_start < self.W0 + 1900 for m in rep.missing))


class Settings(unittest.TestCase):
    def test_parse_and_display(self):
        tx = settings.BY_REG[0x03]
        self.assertEqual(tx.parse("-1.0"), (-10, ""))
        self.assertEqual(tx.parse("2,5")[0], 25)
        self.assertIsNone(tx.parse("7")[0])                 # above +6.0 dBm
        self.assertEqual(tx.to_display(-10), "-1.0")
        gap = settings.BY_REG[0x0A]
        self.assertEqual(gap.parse("45"), (45, ""))
        self.assertIsNone(gap.parse("1")[0])                # floor 2 s
        self.assertIsNone(gap.parse("abc")[0])
        mode = settings.BY_REG[0x00]
        self.assertEqual(mode.parse("off")[0], 0)
        self.assertEqual(mode.to_display(1), "Logger")
        self.assertIn("unknown", mode.to_display(2))

    def test_defaults_match_bench_config(self):
        """The window's defaults are the firmware's (same source as bench start)."""
        for reg, val in P.DEFAULT_BENCH_CONFIG.items():
            s = settings.BY_REG.get(reg)
            if s is not None:
                self.assertEqual(int(round(s.default * s.scale)), val, s.label)

    @unittest.skipUnless(os.path.exists(PEERSIM_C), "firmware sources not here (stand-alone proxtool)")
    def test_defaults_match_firmware(self):
        src = pathlib.Path(PEERSIM_C).with_name("proxtit_types.h").read_text(encoding="utf-8")
        for name, reg in (("PROX_BEACON_IVAL_DEFAULT_MS", 0x01), ("PROX_BEACON_DURN_DEFAULT", 0x02),
                          ("PROX_SCAN_IVAL_DEFAULT_MS", 0x04), ("PROX_SCAN_WINDOW_DEFAULT_MS", 0x07),
                          ("PROX_SILENCE_GAP_DEFAULT", 0x0A), ("PROX_MAX_ENCOUNTER_DEFAULT", 0x06)):
            m = re.search(r"#define\s+" + name + r"\s+(\d+)", src)
            self.assertIsNotNone(m, name)
            self.assertEqual(int(m.group(1)), settings.BY_REG[reg].default, name)

    def test_write_order(self):
        cur = {0x04: 1000, 0x07: 35, 0x00: 1}
        grow = settings.write_order({0x07: 2000, 0x04: 5000, 0x00: 0, 0x0A: 60}, cur)
        self.assertEqual([r for r, _ in grow], [0x0A, 0x04, 0x07, 0x00])   # interval before a bigger window, mode last
        shrink = settings.write_order({0x07: 20, 0x04: 500}, cur)
        self.assertEqual([r for r, _ in shrink], [0x07, 0x04])
        self.assertEqual(settings.changed(cur, {0x04: 1000, 0x07: 50}), {0x07: 50})


class Model(unittest.TestCase):
    def test_rows(self):
        now = 1_700_000_000.0
        tag = P.Beacon("PRX", "AA:BB:CC:DD:EE:01", -1, 90, int(now), 1, P.FLAG_TIME_SET, 12)
        unset = P.Beacon("PRX", "AA:BB:CC:DD:EE:02", -1, 90, 5000, 1, 0, 0)
        late = P.Beacon("PRX", "AA:BB:CC:DD:EE:03", -1, 90, int(now) - 60, 1, P.FLAG_TIME_SET, 0)
        sim = P.Beacon("PRS", "11:22:33:44:55:F1", 0, 8, 100, 0xA5, 2, 3600)
        old = P.Beacon("PRX", "AA:BB:CC:DD:EE:04", -1, 90, int(now), 1, P.FLAG_TIME_SET, 0)
        seen = {b.uid: (b, -60, now) for b in (tag, unset, late, sim)}
        seen[old.uid] = (old, -60, now - 1000)
        rows = {r.uid: r for r in model.tag_rows(seen, now)}
        self.assertEqual(set(rows), {tag.uid, unset.uid, late.uid})          # no simulator, no stale tag
        peer = P.Beacon("PRX", "11:22:33:44:55:07", -1, 0, 100, 1, 0, 0)       # a simulator's virtual peer
        seen[peer.uid] = (peer, -60, now)
        self.assertNotIn(peer.uid, {r.uid for r in model.tag_rows(seen, now)})
        self.assertTrue(rows[tag.uid].clock_ok)
        self.assertEqual(rows[tag.uid].records, 12)
        self.assertEqual(rows[unset.uid].clock, "NOT SET")
        legacy = P.Beacon("PRX", "AA:BB:CC:DD:EE:05", -1, 90, int(now), 1, 0, 3)   # 01.02.x: flag never set
        seen[legacy.uid] = (legacy, -60, now)
        r = {r.uid: r for r in model.tag_rows(seen, now)}[legacy.uid]
        self.assertTrue(r.clock_ok)
        self.assertTrue(model.due(r, now, 0))                                     # records waiting
        self.assertFalse(model.due(r, now, now - 10))                             # visited 10 s ago
        self.assertFalse(model.due(rows[tag.uid].__class__(**{**rows[tag.uid].__dict__, "records": 0}), now, 0))
        self.assertIn("off by", rows[late.uid].clock)


class Dfu(unittest.TestCase):
    GBL = os.path.join(os.path.dirname(__file__), "..", "..", "..", "Proxtit", "cmake_gcc", "build",
                       "images", "proxtit-02.00.01.gbl")

    def fake_gbl(self, version=b"02.00.01"):
        return (struct.pack("<II", dfu.GBL_HEADER_TAG, 8) + bytes(8) + struct.pack("<I", dfu.GBL_APP_TAG)
                + b"\x00" * 40 + b"00.00.00\x00" + version + b"\x00" + bytes(64))

    def test_check(self):
        info = dfu.check_gbl(self.fake_gbl())
        self.assertEqual(info.version, "02.00.01")
        with self.assertRaises(ValueError):
            dfu.check_gbl(b"\x00" * 100)                         # wrong header
        with self.assertRaises(ValueError):
            dfu.check_gbl(self.fake_gbl()[:20])                   # too small
        no_app = self.fake_gbl().replace(struct.pack("<I", dfu.GBL_APP_TAG), bytes(4))
        with self.assertRaises(ValueError):
            dfu.check_gbl(no_app)

    @unittest.skipUnless(os.path.exists(GBL), "built firmware image not present")
    def test_real_image(self):
        with open(self.GBL, "rb") as f:
            self.assertIsNotNone(dfu.check_gbl(f.read()).version)

    def test_chunks_and_address(self):
        self.assertEqual(dfu.chunk_size(247), 244)
        self.assertEqual(dfu.chunk_size(23), 20)
        self.assertEqual(dfu.chunk_size(100) % 4, 0)
        data = bytes(range(250)) * 3
        self.assertEqual(b"".join(dfu.chunks(data, 244)), data)
        self.assertEqual(dfu.address_plus_one("C0:FF:EE:12:34:56"), "C0:FF:EE:12:34:57")
        self.assertEqual(dfu.address_plus_one("C0:FF:EE:12:34:FF"), "C0:FF:EE:12:35:00")


class Calibrate(unittest.TestCase):
    A, B = "C0:FF:EE:00:00:0A", "C0:FF:EE:00:00:0B"
    T0 = 1_800_000_000

    def logs(self):
        """Each tag logs a 10 s record of the other every 10 s: 1 m for 150 s
        (loss 52..58 dB), a 30 s move, then 4 m for 150 s (loss 68..74 dB)."""
        def recs(peer, seq0):
            out, seq = [], seq0
            for k, (t, loss) in enumerate([(self.T0 + i * 10, 52 + (i % 7)) for i in range(15)] +
                                          [(self.T0 + 180 + i * 10, 68 + (i % 7)) for i in range(15)]):
                out.append(P.parse_record(seq, record_bytes(t, 10, P.uid_bytes(peer), -1 - loss, -1)))
                seq += 1
            return out
        return {self.A: (recs(self.B, 0), 0.0), self.B: (recs(self.A, 100), 2.0)}

    def steps(self):
        return [calibrate.Step(1.0, self.T0, self.T0 + 150), calibrate.Step(4.0, self.T0 + 180, self.T0 + 330)]

    def test_table(self):
        rows = calibrate.analyse(self.logs(), self.steps())
        self.assertEqual(len(rows), 4)                                       # 2 steps x 2 directions
        a1 = next(r for r in rows if r.distance_m == 1.0 and r.direction.startswith(self.A))
        self.assertEqual(a1.direction, f"{self.A} hears {self.B}")
        self.assertEqual(a1.n, 13)                                           # starts +10..+130 s: 10 s trimmed at each end
        self.assertTrue(52 <= a1.min_db and a1.max_db <= 58)
        b4 = next(r for r in rows if r.distance_m == 4.0 and r.direction.startswith(self.B))
        self.assertLess(b4.n, 14)                                            # B's clock is 2 s ahead
        self.assertTrue(68 <= b4.median_db <= 74)

    def test_suggest(self):
        rows = calibrate.analyse(self.logs(), self.steps())
        sg = calibrate.suggest(rows, 1.0)
        self.assertTrue(58 <= sg["threshold_db"] <= 59)
        self.assertEqual(sg["farther_counted_close"][4.0], 0.0)              # 4 m never counted close
        self.assertIsNone(calibrate.suggest(rows, 0.1))


class CalibrateSession(unittest.TestCase):
    """2026-11-19 bench study: resumable sessions (T3), notes and real distances (T4),
    warnings (T5)."""

    def test_v1_and_v2_steps(self):
        v1 = {"steps": [[0.5, 10.0, 160.0]]}
        st = calibrate.load_steps(v1)
        self.assertEqual((st[0].distance_m, st[0].start, st[0].end, st[0].note), (0.5, 10.0, 160.0, ""))
        v2 = {"steps": [calibrate.step_json(calibrate.Step(3.0, 1.0, 2.0, "crossed"))]}
        self.assertEqual(calibrate.load_steps(v2)[0].note, "crossed")

    def test_step_answer(self):
        self.assertEqual(calibrate.parse_step_answer("", 4.0), (4.0, ""))
        self.assertEqual(calibrate.parse_step_answer("3", 4.0), (3.0, ""))
        self.assertEqual(calibrate.parse_step_answer("3,5 crossed, 1 m high", 4.0), (3.5, "crossed, 1 m high"))
        self.assertEqual(calibrate.parse_step_answer("crossed", 4.0), (4.0, "crossed"))

    def test_extend_to_next(self):
        st = [calibrate.Step(1.0, 100, 250), calibrate.Step(2.0, 400, 550)]
        ext = calibrate.extend_to_next(st, 700)
        self.assertEqual([(x.start, x.end) for x in ext], [(100, 400), (400, 700)])

    def rows(self, meds):
        return [calibrate.Row(d, "A hears B", 10, m, m - 1, m + 1, m - 2, m + 2) for d, m in meds]

    def test_not_monotonic(self):
        # the study's table: 2 m read 79 dB, 3 m 73-74 dB
        w = calibrate.warnings(self.rows([(0.5, 46), (1.0, 56), (2.0, 79), (3.0, 73.5)]))
        self.assertEqual(len(w), 1)
        self.assertIn("NOT MONOTONIC", w[0])
        self.assertIn("3 m", w[0])
        self.assertEqual(calibrate.warnings(self.rows([(0.5, 46), (1.0, 56), (3.0, 74)])), [])

    def test_spread_and_missing(self):
        rows = [calibrate.Row(1.0, "A hears B", 10, 60, 52, 66, 50, 70),
                calibrate.Row(1.0, "B hears A", 0, None, None, None, None, None)]
        w = calibrate.warnings(rows)
        self.assertTrue(any("WIDE SPREAD" in x for x in w))
        self.assertTrue(any("NO RECORDS" in x for x in w))

    def test_threshold_warning(self):
        sg = {"threshold_db": 81, "contact_m": 2.0, "farther_counted_close": {3.0: 1.0}}
        self.assertEqual(len(calibrate.threshold_warnings(sg)), 1)
        sg["farther_counted_close"] = {3.0: 0.1}
        self.assertEqual(calibrate.threshold_warnings(sg), [])


class Ncp(unittest.TestCase):
    """T1: a definition of the adapter's own major version, or a clear refusal."""

    def test_exact_major(self):
        self.assertIsNone(ncp.xapi_for(9))
        self.assertTrue(ncp.xapi_for(11).endswith("sl_bt-11.0.1.xapi"))
        self.assertIsNone(ncp.xapi_for(12))
        self.assertIsNone(ncp.xapi_for(10))     # a 9.x file reads but every write is refused
        self.assertIn("10.1.1", ncp.unsupported_stack_message("10.1.1"))


class Firmware02_02_01(unittest.TestCase):
    def test_build_id(self):
        reply = bytes([0x94, 2]) + struct.pack("<IIIB", 1, 2, 3, 1) + struct.pack("<IB", 0x92a119f, 1) + bytes(8)
        self.assertEqual(P.parse_stats(reply)["build"], "92a119f (modified)")
        old = bytes([0x94, 2]) + struct.pack("<IIIB", 1, 2, 3, 1) + bytes(13)
        self.assertEqual(P.parse_stats(old)["build"], "unknown")

    def test_battery_unknown(self):
        self.assertEqual(P.battery_text(0xFF), "?")
        self.assertEqual(P.battery_text(80), "80")

    def test_standby_text_new_fw(self):
        self.assertIn("Off cannot be set over Bluetooth", P.STANDBY_TEXT)

    def test_off_text_by_firmware(self):
        self.assertIn("reconnect its battery", P.off_text("02.02.01"))
        self.assertIn("reconnect its battery", P.off_text("02.02.05"))
        old = P.off_text("02.02.00")
        self.assertIn("02.02.00", old)
        self.assertIn("cannot be woken again", old)
        self.assertIn("cannot be woken again", P.off_text("01.02.28"))


class FakeLink(L.Link):
    """Answers the firmware read and the control point; records every write."""

    def __init__(self, fw, replies):
        self.fw = fw
        self.replies = list(replies)
        self.writes = []

    async def read(self, uuid):
        if uuid == P.FW_REV_UUID:
            return self.fw.encode()
        return self.replies.pop(0)

    async def write(self, uuid, data, response=True):
        if uuid == P.DATACP_UUID:
            self.writes.append(bytes(data))

    async def close(self):
        pass


class FakeTransport(L.Transport):
    def __init__(self, link):
        self.link = link

    async def connect(self, address, timeout=20.0):
        return self.link


def run_release(fw, replies, width=500):
    link = FakeLink(fw, replies)

    async def go():
        async with tag.Tag("AA:BB:CC:DD:EE:FF", FakeTransport(link)) as t:
            return await t.release(width)
    ok = asyncio.run(go())
    return ok, [w.rstrip(b"\x00") for w in link.writes]


def marker_record(typ, dur, tx):
    return P.parse_record(0, record_bytes(1700000000, dur, bytes([0xFF] * 5 + [typ])[::-1], 127, tx))


class Release(unittest.TestCase):
    def test_release_payload(self):
        self.assertEqual(P.release_payload(500, 0xBEEF), bytes([0xF4, 0x01, 0xEF, 0xBE]))

    def test_release_arms_on_new_fw(self):
        ok, writes = run_release("02.03.00", [bytes([0x96, 0xEF, 0xBE]), bytes([0x88, 0xF4, 0x01])])
        self.assertTrue(ok)
        self.assertEqual(writes, [bytes([0x16]), bytes([0x08, 0xF4, 0x01, 0xEF, 0xBE])])

    def test_release_old_fw_no_arm(self):
        ok, writes = run_release("02.02.01", [bytes([0x88, 0xF4, 0x01])])
        self.assertTrue(ok)
        self.assertEqual(writes, [bytes([0x08, 0xF4, 0x01])])

    def test_release_arm_refused(self):
        ok, writes = run_release("02.03.00", [bytes([0x16])])
        self.assertFalse(ok)
        self.assertEqual(writes, [bytes([0x16])])

    def test_release_arm_reply_too_short(self):
        ok, writes = run_release("02.03.00", [bytes([0x96, 0x01])])
        self.assertFalse(ok)
        self.assertEqual(writes, [bytes([0x16])])

    def test_release_refused_by_tag(self):
        ok, _ = run_release("02.03.00", [bytes([0x96, 1, 0]), bytes([0x08])])
        self.assertFalse(ok)

    def test_release_written_flag(self):
        # link drops (no reply) after the RELEASE write: the flag says it went out
        link = FakeLink("02.03.00", [bytes([0x96, 1, 0])])

        async def go():
            async with tag.Tag("AA:BB:CC:DD:EE:FF", FakeTransport(link)) as t:
                try:
                    await t.release(500)
                except IndexError:
                    pass
                return t.release_written
        self.assertTrue(asyncio.run(go()))

    def test_release_written_flag_arm_drop(self):
        link = FakeLink("02.03.00", [])

        async def go():
            async with tag.Tag("AA:BB:CC:DD:EE:FF", FakeTransport(link)) as t:
                try:
                    await t.release(500)
                except IndexError:
                    pass
                return t.release_written
        self.assertFalse(asyncio.run(go()))

    def test_release_message_fired(self):
        text, err = gui.release_message("AA:BB", 500, True, None, True)
        self.assertEqual(text, "AA:BB: release fired (500 ms)")
        self.assertFalse(err)

    def test_release_message_refused(self):
        text, err = gui.release_message("AA:BB", 500, False, None, True)
        self.assertIn("REFUSED", text)
        self.assertTrue(err)

    def test_release_message_failed_before_sending(self):
        text, err = gui.release_message("AA:BB", 500, None, OSError("no link"), False)
        self.assertIn("failed before sending", text)
        self.assertIn("no link", text)
        self.assertNotIn("unknown", text)
        self.assertTrue(err)

    def test_release_message_outcome_unknown(self):
        text, err = gui.release_message("AA:BB", 500, None, OSError("link lost"), True)
        self.assertIn("outcome unknown", text)
        self.assertIn("RELEASE marker", text)
        self.assertNotIn("failed before", text)
        self.assertNotIn("REFUSED", text)
        self.assertTrue(err)

    def test_version_is_0_5_0(self):
        import io
        import contextlib
        import proxtool
        from proxtool import cli
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli.main(["--version"])
        self.assertEqual(proxtool.__version__, "0.5.0")
        self.assertIn("0.5.0", out.getvalue())

    def test_marker_names(self):
        self.assertEqual(marker_record(6, 500, 1).marker, "RELEASE")
        self.assertEqual(marker_record(7, 30, 0).marker, "NO HOST")
        self.assertEqual(marker_record(6, 500, 1).describe(), "RELEASE 500 ms via BLE")
        self.assertEqual(marker_record(6, 500, 2).describe(), "RELEASE 500 ms via I2C")
        self.assertEqual(marker_record(7, 30, 0).describe(), "NO HOST (no host seen for 30 s)")


def run_setcfg(fw, value, extra=()):
    link = FakeLink(fw, [bytes([0x90]), bytes([0x91, 0, 0, 1, 0])] * 2)
    old = L._current
    L.use(FakeTransport(link))
    try:
        args = argparse.Namespace(address="AA:BB:CC:DD:EE:FF", register="prox_mode", value=value,
                                  yes="--yes" in extra)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            try:
                cli.cmd_setcfg(args)
                code = 0
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else str(e.code)
    finally:
        L._current = old
    return code, out.getvalue(), [w for w in link.writes if w[0] == P.CMD_SETCFG]


class ModalGrab(unittest.TestCase):
    """grab_set right after Toplevel() raises TclError "window not viewable" on Linux/X11."""

    class Win:
        def __init__(self, fails, exists=True):
            self.fails, self.exists, self.grabbed, self.delays = fails, exists, False, []

        def grab_set(self):
            import tkinter as tk
            if self.fails > 0:
                self.fails -= 1
                raise tk.TclError("grab failed: window not viewable")
            self.grabbed = True

        def after(self, ms, fn):
            self.delays.append(ms)
            fn()

        def winfo_exists(self):
            return self.exists

    def test_grab_when_viewable_retries_until_mapped(self):
        w = self.Win(fails=3)
        gui.grab_when_viewable(w)
        self.assertTrue(w.grabbed)
        self.assertEqual(len(w.delays), 3)

    def test_grab_when_viewable_gives_up_quietly(self):
        w = self.Win(fails=10 ** 6)
        gui.grab_when_viewable(w)                   # no exception, bounded retries
        self.assertFalse(w.grabbed)
        self.assertLess(len(w.delays), 100)

    def test_grab_when_viewable_stops_when_window_closed(self):
        w = self.Win(fails=1, exists=False)
        gui.grab_when_viewable(w)
        self.assertFalse(w.grabbed)


class LoggerOnly(unittest.TestCase):
    def test_mode_choices_new_fw(self):
        self.assertEqual(settings.mode_choices("02.03.00"), ["Logger"])
        self.assertEqual(settings.mode_choices("02.04.01"), ["Logger"])
        mode = [s for s in settings.settings_for("02.03.00") if s.reg == 0x00][0]
        self.assertEqual(list(mode.choices.values()), ["Logger"])
        self.assertIn(P.STANDBY_TEXT, mode.help)

    def test_mode_choices_old_fw(self):
        self.assertEqual(settings.mode_choices("02.02.05"), ["Off", "Logger"])
        mode = [s for s in settings.settings_for("02.02.05") if s.reg == 0x00][0]
        self.assertEqual(list(mode.choices.values()), ["Off", "Logger"])
        self.assertNotIn(P.STANDBY_TEXT, mode.help)

    def test_setcfg_mode0_refused_new_fw(self):
        for value in (0, 2):
            code, _, writes = run_setcfg("02.03.00", value, ["--yes"])
            self.assertIn("not supported by firmware 02.03.00: the tag is always a logger", str(code))
            self.assertEqual(writes, [])

    def test_setcfg_mode0_old_fw_needs_yes(self):
        code, out, writes = run_setcfg("02.02.05", 0)
        self.assertIn("add --yes", str(code))
        self.assertIn("reconnect its battery", out)
        self.assertEqual(writes, [])
        code, _, writes = run_setcfg("02.02.05", 0, ["--yes"])
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0][:5], bytes([P.CMD_SETCFG, 0, 0, 0, 0]))

    def test_setcfg_mode0_old_fw_warning_text(self):
        _, out, _ = run_setcfg("02.02.00", 0)
        self.assertIn("cannot be woken again", out)

    def test_setcfg_mode1_new_fw_writes(self):
        _, _, writes = run_setcfg("02.03.00", 1)
        self.assertEqual(len(writes), 1)

    def test_release_confirm_text(self):
        ok = gui.release_confirm_ok
        self.assertTrue(ok("AA:BB:CC:DD:EE:FF", "eeff"))
        self.assertTrue(ok("AA:BB:CC:DD:EE:FF", "EEFF"))
        self.assertTrue(ok("AA:BB:CC:DD:EE:FF", " EE:FF "))
        self.assertFalse(ok("AA:BB:CC:DD:EE:FF", "EEF"))
        self.assertFalse(ok("AA:BB:CC:DD:EE:FF", "DDEE"))
        self.assertFalse(ok("AA:BB:CC:DD:EE:FF", ""))
        self.assertFalse(ok("", ""))


class FlakyTransport(L.Transport):
    """connect() raises LinkError `failures` times, then hands out the link."""

    def __init__(self, link, failures):
        self.link, self.failures, self.attempts = link, failures, 0

    async def connect(self, address, timeout=20.0):
        self.attempts += 1
        if self.attempts <= self.failures:
            raise L.LinkError("connection closed (reason 0x1008)", 0x1008)
        return self.link


class DroppingLink(FakeLink):
    """The write goes out (and is counted), then the link drops."""

    async def write(self, uuid, data, response=True):
        await super().write(uuid, data, response)
        raise L.LinkError("connection closed (reason 0x1008)", 0x1008)


class ConnectRetry(unittest.TestCase):
    def setUp(self):
        old = tag.CONNECT_RETRY_PAUSE_S
        tag.CONNECT_RETRY_PAUSE_S = 0
        self.addCleanup(setattr, tag, "CONNECT_RETRY_PAUSE_S", old)

    def test_one_failure_then_success(self):
        link = FakeLink("02.03.00", [])
        tr = FlakyTransport(link, 1)

        async def go():
            async with tag.Tag("AA:BB:CC:DD:EE:FF", tr) as t:
                return await t.firmware()
        self.assertEqual(asyncio.run(go()), "02.03.00")
        self.assertEqual(tr.attempts, 2)

    def test_two_failures_raise(self):
        tr = FlakyTransport(FakeLink("02.03.00", []), 2)

        async def go():
            async with tag.Tag("AA:BB:CC:DD:EE:FF", tr):
                pass
        with self.assertRaises(L.LinkError):
            asyncio.run(go())
        self.assertEqual(tr.attempts, 2)

    def test_link_error_after_write_is_not_retried(self):
        link = DroppingLink("02.02.01", [])
        tr = FlakyTransport(link, 0)

        async def go():
            async with tag.Tag("AA:BB:CC:DD:EE:FF", tr) as t:
                await t.release(500)
        with self.assertRaises(L.LinkError):
            asyncio.run(go())
        self.assertEqual(tr.attempts, 1)
        self.assertEqual(len(link.writes), 1)       # the RELEASE write went out exactly once


def run_cli(fn, args, link, failures=2):
    old = L._current
    L.use(FlakyTransport(link, failures))
    old_pause = tag.CONNECT_RETRY_PAUSE_S
    tag.CONNECT_RETRY_PAUSE_S = 0
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                fn(args)
                code = 0
            except SystemExit as e:
                code = e.code
    finally:
        L._current = old
        tag.CONNECT_RETRY_PAUSE_S = old_pause
    return code, out.getvalue() + err.getvalue()


class Unreachable(unittest.TestCase):
    ADDR = "AA:BB:CC:DD:EE:FF"

    def test_info_plain_message_exit_2(self):
        code, text = run_cli(cli.cmd_info, argparse.Namespace(address=self.ADDR), FakeLink("02.03.00", []))
        self.assertEqual(code, 2)
        self.assertNotIn("Traceback", text)
        self.assertIn(f"could not reach the tag {self.ADDR} (connection closed (reason 0x1008)). "
                      "Move closer and try again.", text)
        self.assertEqual(len(text.strip().splitlines()), 1)

    def test_release_link_lost_before_write_says_nothing_fired(self):
        code, text = run_cli(cli.cmd_release, argparse.Namespace(address=self.ADDR, ms=500, yes=True),
                             FakeLink("02.03.00", []))
        self.assertEqual(code, 2)
        self.assertNotIn("Traceback", text)
        self.assertNotIn("outcome unknown", text)
        self.assertIn("could not reach the tag", text)

    def test_release_link_lost_after_write_keeps_outcome_unknown(self):
        link = DroppingLink("02.02.01", [])
        code, text = run_cli(cli.cmd_release, argparse.Namespace(address=self.ADDR, ms=500, yes=True),
                             link, failures=0)
        self.assertEqual(code, 2)
        self.assertNotIn("Traceback", text)
        self.assertIn("outcome unknown", text)
        self.assertIn("RELEASE marker", text)
        self.assertEqual(len(link.writes), 1)


class FakeBleakError(Exception):
    """Stands in for bleak.exc.BleakError (bleak is not needed to run the tests)."""


class BleakStyleTransport(L.Transport):
    """What BleakTransport.connect does for an absent tag: not a LinkError."""

    def __init__(self, link=None):
        self.link = link

    async def connect(self, address, timeout=20.0):
        if self.link is not None:
            return self.link
        raise FakeBleakError("Device with address AA:BB:CC:DD:EE:FF was not found.")


def run_cli_with(transport, fn, args):
    import sys
    import types
    from unittest import mock
    bleak = types.ModuleType("bleak")
    exc = types.ModuleType("bleak.exc")
    exc.BleakError = FakeBleakError
    bleak.exc = exc
    old = L._current
    L.use(transport)
    out, err = io.StringIO(), io.StringIO()
    try:
        with mock.patch.dict(sys.modules, {"bleak": bleak, "bleak.exc": exc}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                fn(args)
                code = 0
            except SystemExit as e:
                code = e.code
    finally:
        L._current = old
    return code, out.getvalue() + err.getvalue()


class BleakUnreachable(unittest.TestCase):
    ADDR = "AA:BB:CC:DD:EE:FF"

    def test_info_bleak_not_found_plain_line(self):
        code, text = run_cli_with(BleakStyleTransport(), cli.cmd_info, argparse.Namespace(address=self.ADDR))
        self.assertEqual(code, 2)
        self.assertNotIn("Traceback", text)
        self.assertIn(f"could not reach the tag {self.ADDR}", text)
        self.assertIn("Move closer and try again.", text)

    def test_info_timeout_plain_line(self):
        class Slow(L.Transport):
            async def connect(self, address, timeout=20.0):
                raise asyncio.TimeoutError()
        code, text = run_cli_with(Slow(), cli.cmd_info, argparse.Namespace(address=self.ADDR))
        self.assertEqual(code, 2)
        self.assertNotIn("Traceback", text)
        self.assertIn("could not reach the tag", text)

    def test_release_bleak_error_before_write_nothing_fired(self):
        code, text = run_cli_with(BleakStyleTransport(), cli.cmd_release,
                                  argparse.Namespace(address=self.ADDR, ms=500, yes=True))
        self.assertEqual(code, 2)
        self.assertNotIn("Traceback", text)
        self.assertNotIn("outcome unknown", text)
        self.assertIn("RELEASE was not sent; nothing fired.", text)

    def test_release_bleak_error_after_write_outcome_unknown(self):
        class DropsBleak(FakeLink):
            async def write(self, uuid, data, response=True):
                await super().write(uuid, data, response)
                raise FakeBleakError("disconnected")
        link = DropsBleak("02.02.01", [])
        code, text = run_cli_with(BleakStyleTransport(link), cli.cmd_release,
                                  argparse.Namespace(address=self.ADDR, ms=500, yes=True))
        self.assertEqual(code, 2)
        self.assertIn("outcome unknown", text)
        self.assertIn("RELEASE marker", text)
        self.assertEqual(len(link.writes), 1)

    def test_update_tag_not_heard_plain_line(self):
        import os
        import tempfile
        from unittest import mock
        from proxtool import dfu
        f = tempfile.NamedTemporaryFile(delete=False, suffix=".gbl")
        f.write(b"x")
        f.close()
        self.addCleanup(os.unlink, f.name)

        async def not_heard(*a, **k):
            raise dfu.TagNotHeard("no beacon from the tag")
        args = argparse.Namespace(address=self.ADDR, file=f.name, yes=True)
        with mock.patch.object(dfu, "check_gbl", return_value=argparse.Namespace(size=1, version="02.03.00")), \
                mock.patch.object(dfu, "update", not_heard):
            code, text = run_cli_with(FakeTransport(None), cli.cmd_update, args)
        self.assertEqual(code, 2)
        self.assertNotIn("Traceback", text)
        self.assertIn(f"could not reach the tag {self.ADDR} (no beacon from the tag). Move closer and try again.", text)


class InfoClockState(unittest.TestCase):
    """info must say when the tag reports its clock as not set since the last restart."""

    def _run(self, stats):
        import time as _t
        from unittest import mock
        i = P.TagInfo("AA:BB:CC:DD:EE:FF", firmware="02.03.00", time=int(_t.time()) - 90,
                      page=P.Page(0, 0, 0, int(_t.time()) - 90), stats=dict(stats))

        class FakeTagCM:
            def __init__(self, addr):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def info(self):
                return i
        out = io.StringIO()
        with mock.patch("proxtool.ble.Tag", FakeTagCM), contextlib.redirect_stdout(out):
            cli.cmd_info(argparse.Namespace(address=i.address))
        return out.getvalue()

    def test_clock_not_set_is_shown(self):
        text = self._run({"uptime_s": 34, "flags": 0})
        clock_line = [l for l in text.splitlines() if l.startswith("clock ")][0]
        self.assertIn("CLOCK NOT SET", clock_line)
        self.assertIn("settime", clock_line)

    def test_clock_set_has_no_warning(self):
        text = self._run({"uptime_s": 34, "flags": P.FLAG_TIME_SET})
        self.assertNotIn("NOT SET", text)

    def test_no_flags_no_claim(self):
        # 01.02.x (legacy) tags have no stats: say nothing either way.
        text = self._run({})
        self.assertNotIn("NOT SET", text)


class PlainMessages(unittest.TestCase):
    def test_reason_not_nested(self):
        m = cli.unreachable_message("AA", L.LinkError("no answer within 20 s"))
        self.assertEqual(m, "could not reach the tag AA (no answer within 20 s). Move closer and try again.")

    def test_bleak_style_args_use_first_text(self):
        class BleakLike(Exception):
            pass
        m = cli.unreachable_message("AA", BleakLike("Bluetooth radio is not powered on. Turn on Bluetooth and try again.", 3))
        self.assertIn("(Bluetooth radio is not powered on; turn on Bluetooth and try again)", m)
        self.assertNotIn("((", m)

    def test_empty_timeout_has_a_reason(self):
        m = cli.unreachable_message("AA", asyncio.TimeoutError())
        self.assertIn("(no answer in time)", m)

    def test_version_shows_build(self):
        import proxtool
        old = proxtool.BUILD
        try:
            proxtool.BUILD = "abc1234"
            self.assertEqual(cli.version_text(), "proxtool 0.5.0 (build abc1234)")
            proxtool.BUILD = ""
            self.assertEqual(cli.version_text(), "proxtool 0.5.0")
        finally:
            proxtool.BUILD = old


if __name__ == "__main__":
    unittest.main()
