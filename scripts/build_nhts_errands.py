"""Build dataset/derived/nhts_errand_days.csv: what the car does besides commuting, from the
2022 NHTS (one travel day per person).

One row per NHTS person-day, in three pools:
  weekday_evening  weekday commuters (drove home -> work, like nhts_commuters.csv): the car
                   trips they made from home after getting back from work. Times are minutes
                   after they got home, so they fit any driver's schedule.
  saturday, sunday working drivers on a Saturday / Sunday: every car trip from home that day.
                   Times are minutes after midnight.
Days with no such trips are kept (most weekday evenings have none), so sampling a row gives
the real share of days with and without errands.

A "tour" is everything from leaving home to getting back, made entirely as a car driver
(a tour with any walk, transit or passenger leg leaves the car at home and is dropped).
Each tour: start (minutes, see above), length (minutes away from home), driving minutes,
miles. Tours that end after midnight, exceed 150 miles, or have trips at implausible speeds
are dropped. Weight: NHTS person weight (WTPERFIN).

    python scripts/build_nhts_errands.py
"""
from __future__ import annotations

import csv
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ev_charging.paths import NHTS_DIR, NHTS_ERRANDS_CSV  # noqa: E402

HOME = {1, 2}                  # WHYFROM / WHYTO: 1 = regular home activities, 2 = work from home
WORK_AWAY = 3                  # work at a non-home location
CAR_DRIVER = 1                 # TRIPMODE: private vehicle, as the driver
SUNDAY, SATURDAY = 1, 7        # TRAVDAY: 1 = Sunday ... 7 = Saturday
WEEKDAYS = {2, 3, 4, 5, 6}


def minutes(hhmm: str) -> int:
    v = int(hhmm)
    return (v // 100) * 60 + v % 100


def tours(trips: list[dict], after: int = 0) -> list[tuple[int, int, int, float]] | None:
    """Car tours from home starting at or after minute `after`: (start, length, drive, miles).
    None if the day's data is unusable."""
    out, cur = [], None
    for r in trips:
        s, e = minutes(r["STRTTIME"]), minutes(r["ENDTIME"])
        if e < s:
            return out          # crosses midnight: stop here
        frm, to = int(r["WHYFROM"]), int(r["WHYTO"])
        if cur is None:
            if frm not in HOME or s < after:
                continue
            cur = {"start": s, "drive": 0, "miles": 0.0, "car": True}
        mi, mn = float(r["TRPMILES"]), float(r["TRVLCMIN"])
        if mi < 0 or mn <= 0:
            cur["car"] = False
        elif int(r["TRIPMODE"]) != CAR_DRIVER or not 1 <= mi / (mn / 60) <= 80:
            cur["car"] = False
        cur["drive"] += mn
        cur["miles"] += max(mi, 0.0)
        if to in HOME:
            if cur["car"] and cur["miles"] <= 150 and cur["drive"] >= 1:
                length = max(e - cur["start"], round(cur["drive"]))
                if cur["start"] + length < 24 * 60:
                    out.append((cur["start"] - after, length, round(cur["drive"]), round(cur["miles"], 2)))
            cur = None
    return out


def build(nhts_dir: Path = NHTS_DIR, out_csv: Path = NHTS_ERRANDS_CSV) -> dict[str, int]:
    people = {}
    with open(nhts_dir / "person.csv", newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            if int(r["WORKER"]) == 1 and int(r["DRIVER"]) == 1:
                people[(r["HOUSEID"], r["PERSONID"])] = r
    trips = defaultdict(list)
    with open(nhts_dir / "trip.csv", newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            key = (r["HOUSEID"], r["PERSONID"])
            if key in people:
                trips[key].append(r)
    rows, counts = [], defaultdict(int)
    for key, p in people.items():
        day = int(p["TRAVDAY"])
        ts = sorted(trips.get(key, []), key=lambda r: minutes(r["STRTTIME"]))
        if day in (SATURDAY, SUNDAY):
            kind, found = ("saturday" if day == SATURDAY else "sunday"), tours(ts)
        elif day in WEEKDAYS:
            to_work = next((i for i, r in enumerate(ts) if int(r["WHYFROM"]) in HOME
                            and int(r["WHYTO"]) == WORK_AWAY and int(r["TRIPMODE"]) == CAR_DRIVER), None)
            if to_work is None:
                continue
            back = next((r for r in ts[to_work + 1:] if int(r["WHYTO"]) in HOME), None)
            if back is None or minutes(back["ENDTIME"]) < minutes(back["STRTTIME"]):
                continue
            kind, found = "weekday_evening", tours(ts, after=minutes(back["ENDTIME"]))
        else:
            continue
        if found is None:
            continue
        counts[kind] += 1
        rows.append({"day_type": kind, "houseid": key[0], "personid": key[1],
                     "census_division": p["CENSUS_D"], "weight": p["WTPERFIN"],
                     "tours": "|".join(f"{a}/{b}/{c}/{d}" for a, b, c, d in found)})
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with open(out_csv, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    return dict(counts)


if __name__ == "__main__":
    print(f"wrote {build()} person-days to {NHTS_ERRANDS_CSV}")
