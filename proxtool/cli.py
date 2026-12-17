# Copyright 2026 A.S.D - Alexander Schwartz Developments
# SPDX-License-Identifier: Apache-2.0
"""proxtool command line. `proxtool -h` lists the commands."""
from __future__ import annotations

import argparse
import asyncio
import csv
import datetime as dt
import json
import os
import re
import struct
import sys
import time
from typing import Dict, List

from . import protocol as P
from . import scenario
from . import verify

CSV_FIELDS = ["seq", "start_unix", "start_utc", "duration_s", "peer", "rssi", "tx_power", "type", "detail"]


def iso(t: int) -> str:
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def csv_path(outdir: str, uid: str) -> str:
    return os.path.join(outdir, uid.replace(":", "") + ".csv")


def append_csv(path: str, recs: List[P.Record]) -> None:
    """Append and flush to disk: called before the records are acknowledged."""
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(CSV_FIELDS)
        for r in recs:
            w.writerow([r.seq, r.start, iso(r.start), r.duration, r.peer, r.rssi, r.tx_power,
                        "marker" if r.marker else "encounter", r.describe()])
        f.flush()
        os.fsync(f.fileno())


def read_csv(path: str) -> List[P.Record]:
    out = []
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            out.append(P.Record(int(row["seq"]), int(row["start_unix"]), int(row["duration_s"]),
                                row["peer"], int(row["rssi"]), int(row["tx_power"])))
    # A record downloaded twice (no ack reached the tag) has the same seq: keep one.
    # Records from firmware 01.02.x have no sequence number (seq -1): keep all.
    uniq = {r.seq: r for r in out if r.seq >= 0}
    legacy = [r for r in out if r.seq < 0]
    return legacy + [uniq[k] for k in sorted(uniq)]


def unreachable_message(address: str, err) -> str:
    # One flat reason: bleak errors carry (text, code) args, and a timeout has no text.
    args = getattr(err, "args", ())
    reason = args[0] if args and isinstance(args[0], str) else str(err)
    reason = re.sub(r"\. (\w)", lambda m: "; " + m.group(1).lower(), reason.strip().rstrip(".")) or "no answer in time"
    return f"could not reach the tag {address} ({reason}). Move closer and try again."


def version_text() -> str:
    import proxtool
    return f"proxtool {proxtool.__version__}" + (f" (build {proxtool.BUILD})" if proxtool.BUILD else "")


def _tag_errors():
    from . import dfu, link as L
    errs = [L.LinkError, dfu.TagNotHeard, asyncio.TimeoutError]
    try:                                    # the computer's Bluetooth (bleak) raises its own errors
        from bleak.exc import BleakError
        errs.append(BleakError)
    except ImportError:
        pass
    return tuple(errs)


def reachable(fn):
    """A command that connects to a tag: a lost or missing link is one plain line
    on stderr and exit code 2, no traceback."""
    import functools

    @functools.wraps(fn)
    def wrapper(a):
        try:
            return fn(a)
        except _tag_errors() as e:
            addr = getattr(a, "address", None) or " ".join(getattr(a, "tags", None) or []) or "the tag"
            print(unreachable_message(addr, e), file=sys.stderr)
            sys.exit(2)
    return wrapper


# ---- commands ------------------------------------------------------------------

def cmd_scan(a) -> None:
    from . import ble
    seen = asyncio.run(ble.scan(a.seconds))
    if not seen:
        print("no ProxTit beacons heard")
        return
    for uid, (b, rssi, _) in sorted(seen.items()):
        if b.is_sim:
            print(f"{uid}  SIMULATOR v{b.flags}  uptime {b.time} s  scenario t={b.time % max(b.count, 1)}/{b.count} s"
                  f"  boot {b.battery_pct}  late {b.tx_power} %  rssi {rssi}")
        else:
            print(f"{uid}  {P.MODES.get(b.mode, b.mode):6}  bat {P.battery_text(b.battery_pct):>3}%  log {b.count:4}  "
                  f"clock {iso(b.time)}  tx {b.tx_power:+d} dBm  rssi {rssi}  {b.flag_text()}")


def cmd_monitor(a) -> None:
    from . import ble

    def show(b, rssi, now):
        if a.address and b.uid != a.address.upper():
            return
        kind = "SIM" if b.is_sim else P.MODES.get(b.mode, b.mode)
        print(f"{time.strftime('%H:%M:%S')} {b.uid} {kind} t={b.time} log={b.count} "
              f"bat={P.battery_text(b.battery_pct)}% flags={b.flag_text()} rssi={rssi}", flush=True)

    asyncio.run(ble.scan(a.seconds, show))


@reachable
def cmd_info(a) -> None:
    from . import ble

    async def run():
        async with ble.Tag(a.address) as t:
            return await t.info()
    i = asyncio.run(run())
    drift = i.time - int(time.time())
    build = i.stats.get("build")
    print(f"tag {i.address}  firmware {i.firmware}" + (f"  build {build}" if build else ""))
    # The tag's "clock set since this boot" flag (02.00.00+; 01.02.x sends no stats).
    # After a restart the clock resumes from the newest record and runs late.
    unset = "flags" in i.stats and not (i.stats["flags"] & P.FLAG_TIME_SET)
    print(f"clock {iso(i.time)} UTC ({drift:+d} s vs this PC)"
          + ("  CLOCK NOT SET since the tag restarted: run settime" if unset else ""))
    print(f"log: {i.page.pending} waiting, head seq {i.page.head_seq}, {i.page.overwritten} overwritten (lifetime)")
    print("config:")
    for k, v in i.config.items():
        print(f"  {k:24} {v}")
    print("stats:")
    for k, v in i.stats.items():
        if k == "build":
            continue
        if k in ("vbat_mv", "vbat_min_mv") and v == 0:
            v = "unknown (no plausible reading)"
        print(f"  {k:24} {P.reset_cause_text(v) if k == 'reset_cause' else v}")


@reachable
def cmd_settime(a) -> None:
    from . import ble

    async def run():
        async with ble.Tag(a.address) as t:
            return await t.set_time()
    tt = asyncio.run(run())
    print(f"clock set to {iso(tt)} UTC")


@reachable
def cmd_getcfg(a) -> None:
    from . import ble

    async def run():
        async with ble.Tag(a.address) as t:
            return {P.REGS[r]: await t.get_cfg(r) for r in P.REGS}
    for k, v in asyncio.run(run()).items():
        print(f"{k:24} {v}")


@reachable
def cmd_setcfg(a) -> None:
    from . import ble
    reg = P.REG_BY_NAME.get(a.register)
    if reg is None:
        reg = int(a.register, 0)

    off = reg == 0x00 and a.value == 0

    async def run():
        async with ble.Tag(a.address) as t:
            if reg == 0x00 and a.value != 1:
                fw = await t.firmware()
                if P.fw_at_least(fw, P.NO_OFF_FW):
                    raise SystemExit(f"prox_mode {a.value} {P.NO_MODE_TEXT}")
                if off:
                    print(P.off_text(fw))
                    if not a.yes:
                        raise SystemExit("not switched Off: add --yes to confirm")
            ok = await t.set_cfg(reg, a.value)
            return ok, await t.get_cfg(reg)
    ok, now = asyncio.run(run())
    print(("accepted" if ok else "REJECTED") + f"; {P.REGS.get(reg, hex(reg))} = {now}")
    if not ok:
        sys.exit(1)


def download_one(address: str, outdir: str, ack: bool = True) -> str:
    from . import ble
    os.makedirs(outdir, exist_ok=True)
    path = csv_path(outdir, address.upper())

    async def run():
        async with ble.Tag(address) as t:
            def prog(n, total):
                print(f"\r  {n}/{total} records", end="", flush=True)
            n = await t.download(lambda recs: append_csv(path, recs), ack=ack, progress=prog)
            print()
            tag_time = (await t.page()).time
            return n, tag_time
    n, tag_time = asyncio.run(run())
    print(f"{n} records -> {path}  (tag clock {tag_time - int(time.time()):+d} s vs this PC)")
    return path


@reachable
def cmd_download(a) -> None:
    download_one(a.address, a.out, ack=not a.no_ack)


def cmd_release(a) -> None:
    from . import ble
    if not a.yes:
        sys.exit("RELEASE fires the drop-off output. Repeat with --yes to do it.")

    held = {}

    async def run():
        async with ble.Tag(a.address) as t:
            held["tag"] = t
            return await t.release(a.ms)
    try:
        ok = asyncio.run(run())
    except _tag_errors() as e:
        if held.get("tag") is not None and held["tag"].release_written:
            print(f"{a.address}: release outcome unknown ({e}). The link failed after RELEASE was sent, "
                  "so the pulse may have fired. Download the tag and look for the RELEASE marker in its "
                  "log: that is the evidence.", file=sys.stderr)
        else:
            print(unreachable_message(a.address, e) + " RELEASE was not sent; nothing fired.", file=sys.stderr)
        sys.exit(2)
    print("pulse started" if ok else "REFUSED (0 ms, a pulse running, or no ARM)")


@reachable
def cmd_update(a) -> None:
    from . import dfu
    with open(a.file, "rb") as f:
        data = f.read()
    info = dfu.check_gbl(data)
    print(f"{a.file}: {info.size} bytes, firmware {info.version or 'version unknown'}")
    if not a.yes:
        sys.exit("A firmware update restarts the tag; settings and log are kept. "
                 "Download the tag first, then repeat with --yes.")

    def prog(stage, frac):
        print(f"\r{stage:<40} {frac * 100:5.1f} %", end="", flush=True)
    fw = asyncio.run(dfu.update(a.address, data, prog))
    print(f"\nthe tag now reports firmware {fw}; its clock is set from this PC")


def cmd_upgrade(a) -> None:
    """Download everything, check the count, update, set the clock, check version and settings.
    Exit 0 done, 1 not confirmed (plan only), 2 the upgrade stopped (see the message)."""
    from . import dfu, protocol as P, upgrade as U
    with open(a.file, "rb") as f:
        data = f.read()
    try:
        info = dfu.check_gbl(data)
    except ValueError as e:
        sys.exit(f"{a.file}: {e}")
    print(f"upgrade {a.address} to firmware {info.version or 'version unknown'} ({a.file}):")
    print(f"  1. download every record to a CSV in {os.path.abspath(a.out)} and check the count")
    print("  2. update the firmware over Bluetooth (stops here if the count is wrong)")
    print("  3. set the clock, check the version and the settings")
    if not a.yes:
        print("Nothing was done. Repeat with --yes to start.")
        sys.exit(1)
    try:
        res = asyncio.run(U.upgrade(a.address, data, a.out))
    except U.UpgradeError as e:
        print(f"UPGRADE STOPPED: {e}", file=sys.stderr)
        sys.exit(2)
    print(f"done: {res.records} record(s) in {res.csv_path}; firmware {res.fw_before} -> {res.fw_after}; "
          "clock set from this PC")
    if res.settings_kept:
        print("settings: kept")
    elif res.settings_note:
        print(f"WARNING: {res.settings_note}. Check the tag's settings with `proxtool getcfg {a.address}`.")
    else:
        print("WARNING: these settings are not what they were before the update:")
        for reg, (was, now) in sorted(res.changed.items()):
            print(f"  {P.REGS.get(reg, hex(reg))}: {was} -> {now}")


def cmd_gateway(a) -> None:
    """Unattended collection, as the earlier NCP downloader did: keep scanning;
    every tag in range with records waiting or a wrong clock gets its clock set
    and its log downloaded (each tag at most once per --revisit seconds)."""
    from . import link as L, model as M
    from .tag import Tag
    t = L.current()
    os.makedirs(a.out, exist_ok=True)
    visited: Dict[str, float] = {}
    print(f"gateway via {t.description}; files in {os.path.abspath(a.out)}; Ctrl-C stops", flush=True)

    async def visit(uid: str, row) -> None:
        path = csv_path(a.out, uid)
        async with Tag(uid, t) as tag:
            fw = await tag.firmware()
            if not row.clock_ok:
                await tag.set_time()
            n = await tag.download(lambda recs: append_csv(path, recs), expected=row.records)
        print(f"{iso(int(time.time()))} {uid} fw {fw}: {n} record(s) -> {path}"
              + ("" if row.clock_ok else f"; clock was {row.clock}, set"), flush=True)

    async def loop():
        while True:
            seen = await t.scan(a.seconds)
            now = time.time()
            for row in M.tag_rows(seen, now):
                if M.due(row, now, visited.get(row.uid, 0)):
                    visited[row.uid] = now
                    try:
                        await visit(row.uid, row)
                    except Exception as e:
                        print(f"{iso(int(time.time()))} {row.uid}: {type(e).__name__}: {e}", flush=True)
    M.REVISIT_S = a.revisit
    try:
        asyncio.run(loop())
    except KeyboardInterrupt:
        pass


# ---- calibrate ---------------------------------------------------------------------

def _calib_save(path: str, session: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(session, f, indent=1)
    os.replace(tmp, path)                   # never a half-written session


def _calib_load(path: str) -> dict:
    with open(path) as f:
        return json.load(f)


def _calib_add_step(path: str, session: dict, st) -> None:
    from . import calibrate as C
    session["version"] = C.SESSION_VERSION
    session["steps"] = [C.step_json(x) for x in C.load_steps(session)] + [C.step_json(st)]
    _calib_save(path, session)


def _calib_time_step(path: str, session: dict, distance: float, note: str, step_s: float) -> None:
    """Time one step and append it to the session at once."""
    from . import calibrate as C
    t0 = time.time()
    print(f"  measuring {distance:g} m{f' ({note})' if note else ''} for {step_s:.0f} s; "
          f"if this stops, carry on with: proxtool calibrate step {path} <distance>", flush=True)
    time.sleep(step_s)
    _calib_add_step(path, session, C.Step(distance, t0, time.time(), note))
    print("  done")


@reachable
def cmd_calibrate_start(a) -> None:
    """Set both tags up for calibration, then mark the distances as you go."""
    from . import calibrate as C
    from .tag import Tag
    tags = [t.upper() for t in a.tags]
    if len(tags) != 2:
        sys.exit("calibrate start needs exactly two tags")
    if os.path.exists(a.session) and not a.force:
        sys.exit(f"{a.session} exists: it holds the tags' own settings. Continue it with "
                 f"'proxtool calibrate step {a.session} <distance>', finish it with 'proxtool calibrate "
                 f"finish {a.session}', or start anew with --force (or another --session).")
    os.makedirs(a.out, exist_ok=True)
    session = {"version": C.SESSION_VERSION, "tags": {}, "steps": [], "out": a.out}

    for uid in tags:
        async def prepare():
            async with Tag(uid) as t:
                if await t.legacy():
                    raise SystemExit(f"{uid}: firmware 01.x: update it first (proxtool update)")
                saved = {str(reg): await t.get_cfg(reg) for reg in C.SAVED_REGS}
                if saved.get(str(0x05)) == C.WIDE_OPEN_DB:
                    raise SystemExit(f"{uid}: its proximity threshold is {C.WIDE_OPEN_DB} dB, the calibration value: "
                                     "it is still in an earlier calibration. Finish that session first, or set "
                                     "its own settings back by hand.")
                # Keep what is already on the tag: download it first.
                n = await t.download(lambda recs: append_csv(os.path.join(a.out, uid.replace(":", "") + "-before.csv"), recs))
                for reg, val in ((0x05, C.WIDE_OPEN_DB), (0x06, a.record_s), (0x0B, 0)):
                    if not await t.set_cfg(reg, val):
                        raise RuntimeError(f"{uid}: setting 0x{reg:02X} refused")
                await t.set_time()
                st = await t.stats(0)
                return n, saved, (await t.page()).time - time.time(), st["boot_count"]
        n, saved, off, boots = asyncio.run(prepare())
        session["tags"][uid] = {"saved": saved, "offset": off, "boots": boots}
        _calib_save(a.session, session)     # saved settings on disk before the next tag
        print(f"{uid}: {n} earlier record(s) saved to {a.out}; settings kept for later: {saved}")

    print(f"\nBoth tags now log a record every {a.record_s} s with every beacon counted.")
    print("Put them on the animals (or animal models) the study uses, and keep them still at each distance.")
    if a.plan:
        dists = [float(x) for x in a.plan.split(",")]
        for i, d in enumerate(dists):
            if a.yes:
                real, note = d, ""
                print(f"\nStep {i + 1}/{len(dists)}: {d:g} m")
            else:
                ans = input(f"\nStep {i + 1}/{len(dists)}: place the tags {d:g} m apart, then press Enter "
                            f"(or type the real distance and/or a note, e.g. '3 crossed') > ")
                real, note = C.parse_step_answer(ans, d)
            _calib_time_step(a.session, session, real, note, a.step_s)
    else:
        print("\nType the distance in metres (and a note if you like, e.g. '1.5 crossed') and press Enter")
        print("once the tags are in place. Type the next one when you have moved them (the time in")
        print("between is left out), or press Enter alone to end. Each step should last 2 minutes or more.")
        cur = None
        while True:
            txt = input("distance (m) [note] > ").strip()
            now = time.time()
            if cur is not None:
                _calib_add_step(a.session, session, C.Step(cur, cur_t, now, cur_note))
                print(f"  {cur:g} m: {now - cur_t:.0f} s recorded")
            if not txt:
                break
            first, _, rest = txt.partition(" ")
            try:
                cur, cur_note, cur_t = float(first.replace(",", ".")), rest.strip(), time.time()
            except ValueError:
                print("  a number of metres first, e.g. 1.5")
                cur = None
    print(f"\nMore steps later: proxtool calibrate step {a.session} <distance> [--note ...]")
    print(f"When you are done: proxtool calibrate finish {a.session}")


def cmd_calibrate_step(a) -> None:
    """One more timed step in an existing session (after an interruption, or
    remotely). The tags are not touched: they keep logging as calibration set them."""
    session = _calib_load(a.session)
    if not session.get("tags"):
        sys.exit(f"{a.session}: no tags in this session; run calibrate start first")
    if not a.yes:
        input(f"place the tags {a.distance:g} m apart, then press Enter ")
    _calib_time_step(a.session, session, a.distance, a.note or "", a.step_s)


@reachable
def cmd_calibrate_finish(a) -> None:
    from . import calibrate as C
    from .tag import Tag
    session = _calib_load(a.session)
    out = session["out"]
    steps = C.load_steps(session)
    if not steps:
        sys.exit("no distances were recorded in this session")
    data = {}
    for uid, meta in session["tags"].items():
        path = os.path.join(out, uid.replace(":", "") + "-calibration.csv")

        async def finish():
            async with Tag(uid) as t:
                n = await t.download(lambda recs: append_csv(path, recs))
                for reg, val in meta["saved"].items():
                    await t.set_cfg(int(reg), val)
                back = {reg: await t.get_cfg(int(reg)) for reg in meta["saved"]}
                return n, back
        n, back = asyncio.run(finish())
        bad = {r: v for r, v in back.items() if v != meta["saved"][r]}
        print(f"{uid}: {n} record(s) -> {path}; "
              + ("its own settings are restored" if not bad else f"SETTINGS NOT RESTORED: {bad} vs {meta['saved']}"))
        data[uid] = (read_csv(path) if os.path.exists(path) else [], meta["offset"])

    if a.between_steps:
        steps = C.extend_to_next(steps, time.time())
        print("using every record between the step marks (--between-steps)")
    rows = C.analyse(data, steps)
    print()
    print(C.table_text(rows))
    table = os.path.join(out, "calibration-table.csv")
    with open(table, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["distance_m", "direction", "records", "median_db", "p10_db", "p90_db", "min_db", "max_db"])
        for r in rows:
            w.writerow([r.distance_m, r.direction, r.n] + ["" if v is None else round(v, 1) for v in
                        (r.median_db, r.p10_db, r.p90_db, r.min_db, r.max_db)])
    print(f"\ntable -> {table}")
    warn = C.warnings(rows)
    if warn:
        print("\nCHECK BEFORE USING THESE NUMBERS:")
        for w_ in warn:
            print("  " + w_)
    print()
    for c in sorted({st.distance_m for st in steps}):
        sg = C.suggest(rows, c)
        if sg:
            far = ", ".join(f"{d:g} m: {v * 100:.0f} %" for d, v in sg["farther_counted_close"].items()) or "none measured"
            print(f"contact = {c:g} m or closer -> proximity threshold about {sg['threshold_db']} dB "
                  f"(farther distances still counted close: {far})")
            for w_ in C.threshold_warnings(sg):
                print("  WARNING: " + w_)
    print("\nPath loss = the peer's announced TX power minus the received signal, averaged per record;"
          " 'A hears B' is what tag A logged of tag B. Orientation changes it as much as distance does:"
          " calibrate with the tags worn as in the study. Set the chosen value on every tag of the study:"
          " proxtool setcfg <tag> proximity_threshold_db <dB>")


# ---- bench ---------------------------------------------------------------------

def _find_sim(seconds: float):
    from . import ble
    sims = []
    for _ in range(3):                      # the Windows scanner sometimes hears nothing at first
        seen = asyncio.run(ble.scan(seconds))
        sims = [(b, wall) for b, _, wall in seen.values() if b.is_sim]
        if sims:
            break
    if not sims:
        sys.exit("no peer simulator (PRS beacon) heard: is it powered and in range?")
    b, wall = sims[0]
    if b.flags != scenario.VERSION or b.count != scenario.PERIOD_S:
        sys.exit(f"simulator scenario v{b.flags} / period {b.count} does not match proxtool "
                 f"v{scenario.VERSION} / {scenario.PERIOD_S}: rebuild one of them")
    return b, wall


def _sim_obs(b: P.Beacon, wall: float) -> list:
    """[wall, uptime s, boot count, late %] from a v2 status beacon."""
    return [wall, b.time, b.battery_pct, b.tx_power]


async def _read_tag(t) -> list:
    """[wall, tag clock, boot count, uptime s], read back to back."""
    st = await t.stats(0)
    tag_time = (await t.page()).time
    return [time.time(), tag_time, st["boot_count"], st["uptime_s"]]


@reachable
def cmd_bench_start(a) -> None:
    from . import ble
    sim, wall = _find_sim(a.seconds)
    session = {"version": 2, "sim_uid": sim.uid, "sim_obs": [_sim_obs(sim, wall)],
               "started": time.time(), "tags": {}}
    for addr in a.tags:
        async def run():
            async with ble.Tag(addr) as t:
                cfg = dict(P.DEFAULT_BENCH_CONFIG)
                cfg[0x0B] = a.rssi_split
                if a.rssi_split:
                    cfg[0x0C] = a.split_hold        # firmware 02.01.00 and later
                for reg, val in cfg.items():
                    if not await t.set_cfg(reg, val):
                        raise RuntimeError(f"SETCFG 0x{reg:02X}={val} refused"
                                           + (" (level-change hold needs firmware 02.01.00)" if reg == 0x0C else ""))
                if a.clear:
                    page = await t.page()
                    if page.pending:
                        await t.command(P.CMD_LOGACK, struct.pack("<IH", page.head_seq, page.pending))
                tt = await t.set_time()
                obs = await _read_tag(t)
                return tt, obs, await t.get_cfg(0x0A), await t.get_cfg(0x06)
        tt, obs, gap, cap = asyncio.run(run())
        session["tags"][addr.upper()] = {"set_time": obs[0], "start_boots": obs[2], "clock_obs": [obs],
                                         "silence_gap_s": gap, "max_encounter_s": cap,
                                         "rssi_split_db": a.rssi_split, "split_hold_s": a.split_hold}
        print(f"{addr}: clock set {iso(tt)} UTC, boot {obs[2]}, silence gap {gap} s, max length {cap} s"
              + (f", level split {a.rssi_split} dB / {a.split_hold} s" if a.rssi_split else ""))
    with open(a.session, "w") as f:
        json.dump(session, f, indent=1)
    print(f"simulator {sim.uid}: uptime {sim.time} s (scenario t={sim.time % scenario.PERIOD_S}), "
          f"boot {sim.battery_pct}, late {sim.tx_power} %; session -> {a.session}")
    print(f"Leave the tags next to the simulator. A full scenario loop takes {scenario.PERIOD_S // 60} min;"
          f" then run: proxtool bench check {a.session}  (add --every 3600 to keep checking)")


def _bench_check_once(a, session: dict) -> bool:
    if session.get("version") != 2:
        sys.exit("session file from proxtool before bench v2: start a new session")
    if not a.offline:
        sim, wall = _find_sim(a.seconds)
        session["sim_obs"].append(_sim_obs(sim, wall))
    sim_obs = [verify.SimObs(*o) for o in session["sim_obs"]]
    late = max(o.late_pct for o in sim_obs)
    ok_all = True
    for addr, meta in session["tags"].items():
        path = csv_path(a.out, addr)
        if not a.offline:
            from . import ble

            async def run():
                async with ble.Tag(addr) as t:
                    os.makedirs(a.out, exist_ok=True)
                    await t.download(lambda recs: append_csv(path, recs))
                    return await _read_tag(t)
            meta["clock_obs"].append(asyncio.run(run()))
            meta["checked"] = time.time()
        recs = read_csv(path) if os.path.exists(path) else []
        tag_obs = [verify.TagObs(*o) for o in meta["clock_obs"]]
        window = (meta["set_time"], meta.get("checked", time.time()))
        rep = verify.check_run(recs, session["sim_uid"], sim_obs, tag_obs, meta["start_boots"], window,
                               silence_gap_s=meta["silence_gap_s"], max_encounter_s=meta["max_encounter_s"],
                               rssi_split_db=meta.get("rssi_split_db", 0), split_hold_s=meta.get("split_hold_s", 10))
        if late > 5:
            rep.notes.append(f"simulator sent up to {late} % of adverts late: it was overloaded, "
                             "misses may be the simulator's")
        print(f"== {iso(int(time.time()))} tag {addr} ({path}), {len(recs)} records")
        print(rep.summary())
        for m in rep.missing:
            print(f"  MISSING peer {m.expected.peer:2} at {iso(int(m.wall_start))} for {m.expected.duration} s")
        for r in rep.unexpected:
            print(f"  UNEXPECTED {r.describe()} at {iso(r.start)}")
        for r in rep.far_logged:
            print(f"  FAR PEER LOGGED {r.describe()} at {iso(r.start)}")
        for r in rep.markers:
            print(f"  marker seq {r.seq}: {r.describe()} at {iso(r.start)}")
        ok_all &= rep.passed
    with open(a.session, "w") as f:
        json.dump(session, f, indent=1)
    sys.stdout.flush()
    return ok_all


def cmd_bench_check(a) -> None:
    with open(a.session) as f:
        session = json.load(f)
    while True:
        try:
            ok = _bench_check_once(a, session)
        except SystemExit as e:             # simulator not heard, ...: retry later in --every mode
            if not a.every:
                raise
            print(f"{iso(int(time.time()))} check skipped: {e}", flush=True)
            ok = False
        except Exception as e:
            if not a.every:
                raise
            print(f"{iso(int(time.time()))} check failed: {type(e).__name__}: {e}", flush=True)
            ok = False
        if not a.every or a.offline:
            sys.exit(0 if ok else 1)
        time.sleep(a.every)


def cmd_pair_check(a) -> None:
    """Two real tags near each other: each must log the other, at about the same time."""
    ra, rb = read_csv(a.csv_a), read_csv(a.csv_b)
    ua, ub = a.uid_a.upper(), a.uid_b.upper()
    ab = [r for r in ra if r.peer == ub]
    ba = [r for r in rb if r.peer == ua]
    print(f"{ua} logged {len(ab)} encounters with {ub}; {ub} logged {len(ba)} with {ua}")
    unmatched = 0
    for r in ab:
        best = min(ba, key=lambda s: abs(s.start - r.start), default=None)
        if best is None or abs(best.start - r.start) > a.tol or abs(best.duration - r.duration) > 2 * a.tol:
            unmatched += 1
            print(f"  no counterpart: {iso(r.start)} {r.duration} s")
    print("RESULT: " + ("PASS" if ab and not unmatched and len(ab) == len(ba) else "CHECK"))


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog="proxtool", description="ProxTit BLE tags: scan, configure, download, bench test")
    ap.add_argument("--version", action="version", version=version_text())
    ap.add_argument("--via", default=os.environ.get("PROXTOOL_VIA", "ble"), metavar="RADIO",
                    help="how to reach tags: 'ble' (this computer's Bluetooth, default) or 'ncp[:PORT]' "
                         "(USB adapter with Silicon Labs NCP firmware, e.g. a Thunderboard); env PROXTOOL_VIA")
    ap.add_argument("--legacy-local-time", action="store_true",
                    help="tags with firmware 01.02.x: set their clock to this computer's local time, as the "
                         "earlier NCP downloader did (default: UTC, like firmware 02.00)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("gui", help="open the window (download, clock, settings)")
    s.set_defaults(fn=lambda a: __import__("proxtool.gui", fromlist=["main"]).main())

    s = sub.add_parser("scan", help="list tags and simulators in range")
    s.add_argument("-t", "--seconds", type=float, default=8)
    s.set_defaults(fn=cmd_scan)

    s = sub.add_parser("monitor", help="print every beacon heard")
    s.add_argument("address", nargs="?")
    s.add_argument("-t", "--seconds", type=float, default=3600)
    s.set_defaults(fn=cmd_monitor)

    for name, fn, hlp in (("info", cmd_info, "firmware, clock, config, log and stats"),
                          ("settime", cmd_settime, "set the tag clock from this PC (UTC)"),
                          ("getcfg", cmd_getcfg, "read all config registers")):
        s = sub.add_parser(name, help=hlp)
        s.add_argument("address")
        s.set_defaults(fn=fn)

    s = sub.add_parser("setcfg", help="write one config register (name or number)")
    s.add_argument("address")
    s.add_argument("register", help="e.g. silence_gap_s or 0x0A")
    s.add_argument("value", type=lambda v: int(v, 0))
    s.add_argument("--yes", action="store_true", help="confirm switching a tag Off (prox_mode 0; firmware before 02.03.00)")
    s.set_defaults(fn=cmd_setcfg)

    s = sub.add_parser("download", help="download the log to <out>/<address>.csv and remove it from the tag")
    s.add_argument("address")
    s.add_argument("-o", "--out", default="downloads")
    s.add_argument("--no-ack", action="store_true", help="read one batch, leave everything on the tag")
    s.set_defaults(fn=cmd_download)

    s = sub.add_parser("gateway", help="keep collecting: download and clock every tag that comes in range")
    s.add_argument("-o", "--out", default="downloads")
    s.add_argument("-t", "--seconds", type=float, default=5, help="scan time per round")
    s.add_argument("--revisit", type=float, default=60, help="seconds before the same tag is visited again")
    s.set_defaults(fn=cmd_gateway)

    s = sub.add_parser("update", help="update the tag firmware from a .gbl file (needs --yes)")
    s.add_argument("address")
    s.add_argument("file", help="firmware update file (.gbl)")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(fn=cmd_update)

    s = sub.add_parser("upgrade", help="download one tag, update its firmware, set the clock, check (needs --yes)")
    s.add_argument("address")
    s.add_argument("file", help="firmware update file (.gbl)")
    s.add_argument("-o", "--out", default="downloads", help="folder for the before-upgrade CSV")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(fn=cmd_upgrade)

    s = sub.add_parser("release", help="pulse the drop-off output (needs --yes)")
    s.add_argument("address")
    s.add_argument("ms", type=int)
    s.add_argument("--yes", action="store_true")
    s.set_defaults(fn=cmd_release)

    c = sub.add_parser("calibrate", help="measure path loss between two tags at known distances "
                       "(to choose the proximity threshold)").add_subparsers(dest="ccmd", required=True)
    s = c.add_parser("start", help="set two tags up, then mark each distance as you place them")
    s.add_argument("tags", nargs=2, help="the two tag addresses")
    s.add_argument("-s", "--session", default="calibration_session.json")
    s.add_argument("-o", "--out", default="calibration")
    s.add_argument("--record-s", type=int, default=10, help="record length while calibrating (s)")
    s.add_argument("--plan", help="distances in metres, e.g. 0.5,1,2,4,8: prompts each step and times it")
    s.add_argument("--step-s", type=float, default=150, help="time per distance with --plan (s)")
    s.add_argument("--yes", action="store_true", help="with --plan: no prompts, the steps follow one another")
    s.add_argument("--force", action="store_true", help="replace an existing session file")
    s.set_defaults(fn=cmd_calibrate_start)
    s = c.add_parser("step", help="time one more distance in an existing session (resume, or remote use)")
    s.add_argument("session")
    s.add_argument("distance", type=float, help="the real distance (m)")
    s.add_argument("--note", help="orientation, height, surface ...")
    s.add_argument("--step-s", type=float, default=150, help="time at this distance (s)")
    s.add_argument("--yes", action="store_true", help="start timing at once, no prompt")
    s.set_defaults(fn=cmd_calibrate_step)
    s = c.add_parser("finish", help="download both tags, restore their settings, print the table")
    s.add_argument("session", nargs="?", default="calibration_session.json")
    s.add_argument("--between-steps", action="store_true",
                   help="use every record between the step marks, not only the timed part")
    s.set_defaults(fn=cmd_calibrate_finish)

    b = sub.add_parser("bench", help="bench test against the peer simulator").add_subparsers(dest="bcmd", required=True)
    s = b.add_parser("start", help="find the simulator, configure and clock the tags, write a session file")
    s.add_argument("tags", nargs="+", help="tag addresses")
    s.add_argument("-s", "--session", default="bench_session.json")
    s.add_argument("-t", "--seconds", type=float, default=6)
    s.add_argument("--clear", action="store_true", help="drop what is in the tags' logs first")
    s.add_argument("--rssi-split", type=int, default=0, metavar="DB",
                   help="test the level-change split: reg 0x0B (dB, default 0 = off)")
    s.add_argument("--split-hold", type=int, default=10, metavar="S",
                   help="with --rssi-split: reg 0x0C, how long a change must hold (s)")
    s.set_defaults(fn=cmd_bench_start)
    s = b.add_parser("check", help="download the tags and compare with the scenario")
    s.add_argument("session", nargs="?", default="bench_session.json")
    s.add_argument("-o", "--out", default="downloads")
    s.add_argument("-t", "--seconds", type=float, default=6)
    s.add_argument("--offline", action="store_true", help="use the CSVs already downloaded")
    s.add_argument("--every", type=float, default=0, metavar="S",
                   help="repeat every S seconds (keeps the tags' logs drained and catches restarts)")
    s.set_defaults(fn=cmd_bench_check)

    s = sub.add_parser("pair-check", help="two real tags: compare their logs of each other")
    s.add_argument("csv_a")
    s.add_argument("uid_a")
    s.add_argument("csv_b")
    s.add_argument("uid_b")
    s.add_argument("--tol", type=float, default=10)
    s.set_defaults(fn=cmd_pair_check)

    args = ap.parse_args(argv)
    from . import link as L
    L.configure(args.via)
    L.OPTIONS["legacy_local_time"] = args.legacy_local_time
    try:
        args.fn(args)
    except Exception as e:      # bleak errors: radio off, tag out of range, ...
        if type(e).__name__.startswith("Bleak"):
            sys.exit(f"Bluetooth: {e.args[0] if e.args else e}")
        raise


if __name__ == "__main__":
    main()
