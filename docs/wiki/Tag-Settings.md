# Tag Settings

Select one or more tags and press **Settings...**. With several tags selected,
the dialog shows the first tag's settings and **Save writes them to every
selected tag**, which is the easy way to give a whole study identical settings.
Only changed values are written; the log shows what each tag accepted (the tag
may round, e.g. the TX power to a step its radio supports).

![The settings dialog](images/settings.png)

*The settings dialog, two tags selected.*

| Setting | Default | Range | What it does |
|---|---|---|---|
| Mode | Logger | Logger (firmware 02.03.00 and later); Logger, Off (earlier) | On a Vesper the tag sleeps while the Vesper is not logging. **Off** exists only for firmware before 02.03.00: the tag sleeps and stops logging; to connect again, reconnect its battery (or reset it): it stays connectable for 30 s (firmware 02.02.01 or later; earlier firmware cannot be woken once Off). From 02.03.00 the tag is always a logger and Off cannot be set. |
| Proximity threshold | 85 dB | 0–200 dB | A peer is close when the path loss (its TX power minus the received signal) is below this. Higher counts peers further away as close. |
| Silence time | 30 s | 2–65,535 s | No beacon from a peer for this long ends the encounter. **A per-study choice**, see below. |
| Maximum encounter length | 900 s | 1–65,535 s | A longer encounter is stored as back-to-back records of this length. |
| TX power | −1.0 dBm | −50.0 to +6.0 dBm | Beacon power. Higher: this tag is heard further away by every other tag. |
| *Radio schedule* (tick "Show radio schedule settings") | | | |
| Beacon interval | 100 ms | 100–40,000 ms | Time between beacons. |
| Beacon duration | 1 (×100 ms) | 0–100 | Advert burst per beacon; at least the interval = advertise continuously (default). |
| Scan interval / window | 1,000 / 35 ms | | The tag listens for *window* ms of every *interval* ms. |
| Level-change split | 0 (off) | 0–60 dB | A lasting change in path loss of more than this starts a new record. See below. |
| Level-change hold | 10 s | 2–600 s | How long the change must last (firmware 02.01.00). |

**Use the same settings on every tag of a study**, so encounters are seen the
same way from both sides.

The radio schedule decides battery life and how quickly a tag notices its
neighbours. Listening costs the most battery, so the defaults send often and
listen little. Change them only for a reason, and measure battery life before
deploying other values.

## Choosing the proximity threshold

"Close" is decided beacon by beacon from the **path loss**: the TX power the peer
announces in its beacon minus the signal strength the tag received. A beacon whose
path loss is below the threshold counts as close; any other is ignored. How many
dB correspond to how many metres depends on the animals, where the tags sit on
them and the surroundings, so measure it with the tags of the study:

```
proxtool calibrate start C0:FF:EE:00:10:01 C0:FF:EE:00:10:02 --plan 0.5,1,2,4,8
proxtool calibrate finish
```

1. `start` saves each tag's settings, keeps any records already on it, and sets
   both to count every beacon and log a record every 10 s.
2. Put the tags on the animals (or animal models, e.g. 1 L water bottles) and
   place them at each distance; with `--plan` proxtool asks for each step and
   times it (150 s each). Without it, type each distance when the tags are in
   place and Enter alone to end. Time spent moving the tags is left out.
3. `finish` downloads both tags, restores their settings, and prints for every
   distance and direction (A hears B, B hears A) the median, 10th and 90th
   percentile and range of the path loss, plus a suggested threshold for each
   contact distance and how often farther distances would still count as close.
   The table is also saved as `calibration/calibration-table.csv`.

Then set the chosen value on every tag of the study: **Settings... → Proximity
threshold**, or `proxtool setcfg <tag> proximity_threshold_db 70`. Expect a spread
of 5–10 dB between records at the same distance; the two directions can differ too
(antenna orientation, body shading).

## Choosing the silence time

A tag does not hear a close peer continuously: with the default settings about
0.3 times a second (bench, line of sight), less on animals (body shading) and in
dense groups. So two kinds of error are possible:

- **False split:** the tag misses every beacon from a peer for longer than the
  silence time although the animals stayed together, and one encounter is stored
  as two.
- **False merge:** the animals really separate, but for less than the silence time
  plus a few seconds of detection delay, and two encounters are stored as one.

Expected false splits during continuous contact between two tags:

| Silence time | Peer heard 0.3 times/s (bench) | 0.15 times/s (heavy shading) |
|---|---|---|
| 15 s | about 13 per hour | about 57 per hour |
| 20 s | about 3 per hour | about 27 per hour |
| 30 s (default) | 1 per about 6 hours | about 6 per hour |
| 45 s | 1 per about 19 days | 1 per about 1.6 hours |
| 60 s | negligible | 1 per about 15 hours |
| 90 s | negligible | 1 per about 8 weeks |

- **Splits can be joined during the analysis, merges cannot be undone.** Two
  records of the same pair that are closer together than your bout criterion can
  be merged afterwards. When unsure, choose the shorter silence time.
- Animals that rest in contact for long periods (shared roosts, dens, nests): 60
  to 120 s avoids splits and loses nothing the question needs.
- Brief, frequent contacts (groups that split and rejoin while foraging): 15 to
  30 s, and merge in the analysis.
- Large animals, or tags often on the far side of the body: use the
  heavy-shading column.
- Each encounter edge is late by a detection delay, on average about 3 s at the
  start and 3 s at the end with the default settings.
- A pilot helps: two tags on animals or animal models together for an hour, then
  count the splits.

## Changes of distance within an encounter

A record holds one mean signal level. To see animals move closer or apart during a
contact, switch on the **level-change split** (firmware 02.01.00; judged on the average
from 02.02.00): when the average path loss moves more than *split* dB from the record's
average and stays there for *hold* seconds, the record ends there and a new one starts
where the change began, with its own average. Single beacons that jump back do not
cancel a real change. For example 65 dB, then
50 dB for 2 minutes: two records, back to back, 65 and 50 dB.

- Choose *split* from a calibration: about the difference between the median path
  losses of two distances you want told apart (e.g. 1 m and 3 m). Below about
  8 dB the normal spread of the signal causes splits on its own.
- Changes shorter than *hold* (default 10 s; a tag hears a peer about 3 times in
  that time) are posture or body shading and stay in the record's average. A change
  only just bigger than *split* needs some more beacons (about 20 s at 3 dB above). A
  longer hold gives fewer, steadier levels; a shorter one catches brief approaches.
- The records of one contact touch: the next starts where the change began. In the
  analysis, records of the same pair less than the silence time apart are one
  encounter; their levels show how its distance changed.
- With the split off (default) each record is the whole encounter (or a piece of
  the maximum length).
