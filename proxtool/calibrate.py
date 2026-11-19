# Copyright 2026 A.S.D - Alexander Schwartz Developments
# SPDX-License-Identifier: Apache-2.0
"""Proximity threshold calibration: path loss between two tags at known distances.

The laptop cannot measure what one tag hears from another, so the tags are the
instrument. For the calibration both tags are set to
  - proximity threshold 200 dB: every beacon counts, whatever the distance;
  - maximum encounter length RECORD_S (10 s): one record every ~10 s, each with
    the mean RSSI of the beacons it heard;
  - RSSI split off,
and their own settings are restored at the end. The person places the tags at
each distance and marks it; afterwards both logs are downloaded and every record
that lies inside a step (minus TRIM_S at each end, while the tags are moved) gives
one path-loss sample: the peer's announced TX power minus the record's mean RSSI.

Pure functions here (analysis, threshold suggestion) are unit-tested; the radio
part is in cli.py.
"""
from __future__ import annotations

import statistics
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from .protocol import Record

RECORD_S = 10                   # record length during calibration
TRIM_S = 10                     # ignored at each end of a step (tags being moved)
WIDE_OPEN_DB = 200              # threshold during calibration: every beacon counts
SAVED_REGS = (0x05, 0x06, 0x0A, 0x0B)   # threshold, max length, silence time, RSSI split


@dataclass
class Step:
    distance_m: float
    start: float                # wall time (s) the tags were in place
    end: float                  # wall time (s) the step ended
    note: str = ""              # orientation, height, surface ... (free text)


SESSION_VERSION = 2             # v2: steps are objects with a note; v1 steps were [d, start, end]


def load_steps(session: dict) -> List[Step]:
    """The steps of a session file, version 1 ([d, start, end]) or 2 (objects)."""
    out = []
    for s in session.get("steps", []):
        if isinstance(s, dict):
            out.append(Step(float(s["distance_m"]), float(s["start"]), float(s["end"]), s.get("note", "")))
        else:
            out.append(Step(float(s[0]), float(s[1]), float(s[2])))
    return out


def step_json(st: Step) -> dict:
    return {"distance_m": st.distance_m, "start": st.start, "end": st.end, "note": st.note}


def parse_step_answer(text: str, planned: float) -> Tuple[float, str]:
    """The operator's answer at a step prompt: empty = the planned distance;
    "3" = a different real distance; "3 crossed, 1 m high" = distance and note;
    "crossed" = the planned distance with a note."""
    text = text.strip()
    if not text:
        return planned, ""
    first, _, rest = text.partition(" ")
    try:
        return float(first.replace(",", ".")), rest.strip()
    except ValueError:
        return planned, text


def extend_to_next(steps: Sequence[Step], last_end: Optional[float] = None) -> List[Step]:
    """Each step's window stretched to the next step's start (the last one to
    `last_end`, if given): uses every record between the step marks, not only
    the timed part."""
    s = sorted(steps, key=lambda x: x.start)
    out = []
    for i, st in enumerate(s):
        end = s[i + 1].start if i + 1 < len(s) else (last_end if last_end is not None else st.end)
        out.append(Step(st.distance_m, st.start, max(st.end, end), st.note))
    return out


@dataclass
class Row:
    distance_m: float
    direction: str              # "A hears B"
    n: int
    median_db: Optional[float]
    p10_db: Optional[float]
    p90_db: Optional[float]
    min_db: Optional[float]
    max_db: Optional[float]
    values: Tuple[float, ...] = ()


def _pct(v: Sequence[float], p: float) -> float:
    s = sorted(v)
    if len(s) == 1:
        return s[0]
    k = (len(s) - 1) * p / 100.0
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def samples(records: Sequence[Record], peer: str, step: Step, tag_offset: float = 0.0,
            trim_s: float = TRIM_S) -> List[float]:
    """Path losses (dB) of the records `peer` gave the tag inside `step`.
    tag_offset = tag clock - wall clock."""
    a, b = step.start + trim_s, step.end - trim_s
    out = []
    for r in records:
        if r.marker or r.peer.upper() != peer.upper():
            continue
        s = r.start - tag_offset
        if s >= a and s + r.duration <= b:
            out.append(float(r.tx_power - r.rssi))
    return out


def analyse(tags: Dict[str, Tuple[Sequence[Record], float]], steps: Sequence[Step],
            trim_s: float = TRIM_S) -> List[Row]:
    """tags: {uid: (records, tag_offset)} for the two tags. One row per step and
    direction ("A hears B" = records tag A logged of tag B)."""
    uids = list(tags)
    rows = []
    for st in steps:
        for me in uids:
            for other in uids:
                if other == me:
                    continue
                recs, off = tags[me]
                v = samples(recs, other, st, off, trim_s)
                direction = f"{me} hears {other}" + (f" [{st.note}]" if st.note else "")
                rows.append(Row(st.distance_m, direction, len(v),
                                statistics.median(v) if v else None,
                                _pct(v, 10) if v else None, _pct(v, 90) if v else None,
                                min(v) if v else None, max(v) if v else None, tuple(v)))
    return rows


def suggest(rows: Sequence[Row], contact_m: float) -> Optional[dict]:
    """A threshold that counts as close nearly every record at or within
    `contact_m` (above the 90th percentile of their losses), and how much of each
    farther distance would still count as close at that threshold."""
    near = [r for r in rows if r.distance_m <= contact_m and r.n]
    if not near:
        return None
    thr = int(max(r.p90_db for r in near)) + 1
    farther: Dict[float, List[float]] = {}
    for r in rows:
        if r.distance_m > contact_m and r.n:
            farther.setdefault(r.distance_m, []).extend(r.values)
    return {"threshold_db": thr, "contact_m": contact_m,
            "farther_counted_close": {d: sum(1 for x in v if x < thr) / len(v) for d, v in sorted(farther.items())}}


def warnings(rows: Sequence[Row], spread_db: float = 6.0) -> List[str]:
    """What the operator should look at before trusting the table:
    - a farther distance with a lower median path loss than a nearer one
      (a null, a reflection or a turned tag; bench 2026-11-19: 2 m read 79 dB,
      3 m 73-74 dB);
    - a direction whose p10-p90 spread is wide;
    - a step heard in one direction only, or not at all."""
    out = []
    by_d: Dict[float, List[float]] = {}
    for r in rows:
        if r.n:
            by_d.setdefault(r.distance_m, []).append(r.median_db)
    meds = sorted((d, statistics.median(v)) for d, v in by_d.items())
    for (d1, m1), (d2, m2) in zip(meds, meds[1:]):
        if m2 < m1:
            out.append(f"NOT MONOTONIC: {d2:g} m reads {m2:.1f} dB, less than {d1:g} m ({m1:.1f} dB). "
                       f"Repeat {d1:g} m and {d2:g} m at another spot before using them.")
    for r in rows:
        if r.n and r.p90_db - r.p10_db > spread_db:
            out.append(f"WIDE SPREAD: {r.distance_m:g} m, {r.direction}: p10-p90 {r.p10_db:.1f}-{r.p90_db:.1f} dB.")
        if r.n == 0:
            out.append(f"NO RECORDS: {r.distance_m:g} m, {r.direction}.")
    return out


def threshold_warnings(sg: dict, limit: float = 0.5) -> List[str]:
    """A suggested threshold that counts much of a farther distance as close
    does not separate the two distances."""
    return [f"threshold {sg['threshold_db']} dB counts {frac * 100:.0f} % of {d:g} m as close: "
            f"{sg['contact_m']:g} m and {d:g} m are not told apart"
            for d, frac in sg["farther_counted_close"].items() if frac >= limit]


def table_text(rows: Sequence[Row]) -> str:
    f = lambda v: "   -" if v is None else f"{v:5.1f}"
    lines = [f"{'distance':>8}  {'direction':<40} {'n':>3}  {'median':>6} {'p10':>5} {'p90':>5} {'spread':>6} {'min':>5} {'max':>5}  (path loss, dB)"]
    for r in rows:
        spread = None if r.p10_db is None else r.p90_db - r.p10_db
        lines.append(f"{r.distance_m:>7.2f}m  {r.direction:<40} {r.n:>3}  {f(r.median_db):>6} {f(r.p10_db)} {f(r.p90_db)} {f(spread):>6} {f(r.min_db)} {f(r.max_db)}")
    return "\n".join(lines)
