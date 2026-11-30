"""Public charging around Boston: where the stations are, and how far a driver goes to reach one.

Station data: the U.S. Department of Energy's Alternative Fuels Data Center (AFDC) station
locator, all public, open electric stations in Massachusetts within 20 miles of downtown Boston,
grouped into sites (ports within ~100 m of each other count as one site). Saved as
dataset/derived/boston_public_chargers.csv (Nov 30, 2026: 1,205 sites, 5,723 Level 2 ports and
742 DC fast ports). --fetch downloads it again (needs internet; DEMO_KEY works for a few calls,
or get a free key at developer.nlr.gov).

Detours (what PublicStationConfig uses), from 3,000 sampled drivers:
  - homes: spread around Boston's neighborhoods, weighted by 2020 census population
  - work: Boston-area job centers, weighted by rough share of jobs
  - from home: distance to the nearest site with that kind of charger
  - on the way home from work: extra distance of going work -> station -> home instead of
    work -> home, through the best station of that kind; at least MIN_STOP_MILES (pulling in
    and out of a lot)
  - straight-line miles x ROAD_FACTOR = road miles; minutes at the door-to-door speed of short
    car trips in New England (NHTS 2022: trips of 0.2-3 miles, weighted median)

    python scripts/build_boston_stations.py            # print the detours
    python scripts/build_boston_stations.py --fetch    # download the station data again first
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import random
import statistics
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ev_charging.paths import BOSTON_CHARGERS_CSV, NHTS_DIR  # noqa: E402

DOWNTOWN = (42.3601, -71.0589)
RADIUS_MILES = 20
ROAD_FACTOR = 1.3          # road distance / straight-line distance (typical US urban circuity: 1.2-1.4)
MIN_STOP_MILES = 0.2       # extra driving for any stop on the way (into a lot and back out)
SAMPLES = 3000
SEED = 12345

# Boston neighborhoods: (name, latitude, longitude, 2020 population in thousands, spread in miles).
# Centers are approximate; homes are spread uniformly in a disc of that radius.
NEIGHBORHOODS = [
    ("Allston", 42.3539, -71.1337, 23, .5), ("Back Bay", 42.3503, -71.0810, 18, .4),
    ("Beacon Hill", 42.3588, -71.0707, 10, .3), ("Brighton", 42.3464, -71.1627, 52, .8),
    ("Charlestown", 42.3782, -71.0602, 19, .5), ("Downtown", 42.3550, -71.0600, 18, .4),
    ("Dorchester", 42.3016, -71.0676, 126, 1.2), ("East Boston", 42.3702, -71.0389, 46, .8),
    ("Fenway", 42.3429, -71.1003, 37, .5), ("Hyde Park", 42.2565, -71.1241, 38, 1.0),
    ("Jamaica Plain", 42.3097, -71.1151, 41, .8), ("Mattapan", 42.2771, -71.0914, 26, .6),
    ("Mission Hill", 42.3296, -71.1062, 17, .3), ("North End", 42.3647, -71.0542, 9, .2),
    ("Roslindale", 42.2832, -71.1270, 30, .6), ("Roxbury", 42.3152, -71.0914, 54, .8),
    ("South Boston", 42.3381, -71.0476, 37, .7), ("South End", 42.3388, -71.0765, 32, .5),
    ("West Roxbury", 42.2798, -71.1627, 34, .9),
]
# Job centers: (name, latitude, longitude, share of commuters). Rough shares, PLACEHOLDER.
JOB_CENTERS = [
    ("Downtown / Financial District", 42.3560, -71.0560, .30), ("Back Bay", 42.3490, -71.0790, .15),
    ("Seaport", 42.3490, -71.0420, .10), ("Longwood Medical Area", 42.3380, -71.1050, .10),
    ("Cambridge (Kendall)", 42.3625, -71.0860, .15), ("Route 128 (Waltham)", 42.3880, -71.2400, .10),
    ("Burlington", 42.4850, -71.2000, .05), ("Quincy", 42.2510, -71.0020, .05),
]
AFDC_URL = ("https://developer.nlr.gov/api/alt-fuel-stations/v1.json?api_key={key}"
            "&fuel_type=ELEC&state=MA&access=public&status=E&limit=all")


def miles(a, b) -> float:
    """Straight-line (great-circle) miles between two (latitude, longitude) points."""
    la1, lo1, la2, lo2 = map(math.radians, (*a, *b))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 3958.8 * math.asin(math.sqrt(h))


def fetch(key: str, out: Path = BOSTON_CHARGERS_CSV) -> int:
    with urllib.request.urlopen(AFDC_URL.format(key=key), timeout=120) as r:
        stations = json.load(r)["fuel_stations"]
    sites: dict[tuple, dict] = {}
    for s in stations:
        if not s.get("latitude") or miles(DOWNTOWN, (s["latitude"], s["longitude"])) > RADIUS_MILES:
            continue
        k = (round(s["latitude"], 3), round(s["longitude"], 3))
        o = sites.setdefault(k, {"lat": 0.0, "lon": 0.0, "n": 0, "l2": 0, "dc": 0, "city": s.get("city") or ""})
        o["lat"] += s["latitude"]; o["lon"] += s["longitude"]; o["n"] += 1
        o["l2"] += s.get("ev_level2_evse_num") or 0
        o["dc"] += s.get("ev_dc_fast_num") or 0
    rows = sorted(((o["lat"] / o["n"], o["lon"] / o["n"], o["l2"], o["dc"], o["city"]) for o in sites.values()))
    with open(out, "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["latitude", "longitude", "level2_ports", "dc_fast_ports", "city"])
        w.writerows([(f"{a:.4f}", f"{b:.4f}", c, d, e) for a, b, c, d, e in rows])
    return len(rows)


def load_sites(path: Path = BOSTON_CHARGERS_CSV) -> list[dict]:
    with open(path, newline="", encoding="utf-8-sig") as f:
        return [{"pos": (float(r["latitude"]), float(r["longitude"])), "l2": int(r["level2_ports"]),
                 "dc": int(r["dc_fast_ports"]), "city": r["city"]} for r in csv.DictReader(f)]


def local_speed_mph(trip_csv: Path = NHTS_DIR / "trip.csv") -> float:
    """Weighted median door-to-door speed of short car trips (0.2-3 mi, driver) in New England."""
    pts = []
    with open(trip_csv, newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            if int(r["TRIPMODE"]) != 1 or int(r["CENSUS_D"]) != 1:
                continue
            mi, mn = float(r["TRPMILES"]), float(r["TRVLCMIN"])
            if 0.2 <= mi <= 3 and mn > 0 and 2 <= mi / (mn / 60) <= 60:
                pts.append((mi / (mn / 60), float(r["WTTRDFIN"])))
    pts.sort()
    half, run = sum(w for _, w in pts) / 2, 0.0
    for v, w in pts:
        run += w
        if run >= half:
            return v
    return pts[-1][0]


def detours(sites: list[dict], samples: int = SAMPLES, seed: int = SEED) -> dict:
    """Straight-line miles: home -> nearest station, and the extra for a stop on the way home."""
    rng = random.Random(seed)
    kinds = {"L2": [s["pos"] for s in sites if s["l2"]], "DCFC": [s["pos"] for s in sites if s["dc"]]}

    def place(choices, w_index, r_index=None):
        c = rng.choices(choices, weights=[x[w_index] for x in choices])[0]
        r = c[r_index] if r_index is not None else 0.3
        a, rr = rng.uniform(0, 2 * math.pi), r * math.sqrt(rng.random())
        return (c[1] + rr * math.cos(a) / 69.0, c[2] + rr * math.sin(a) / (69.0 * math.cos(math.radians(c[1]))))

    out = {k: {"from_home": [], "way_home": []} for k in kinds}
    for _ in range(samples):
        home, work = place(NEIGHBORHOODS, 3, 4), place(JOB_CENTERS, 3)
        direct = miles(work, home)
        for k, pts in kinds.items():
            out[k]["from_home"].append(min(miles(home, p) for p in pts))
            out[k]["way_home"].append(min(miles(work, p) + miles(p, home) for p in pts) - direct)
    return out


def summary(sites: list[dict], speed_mph: float) -> dict:
    """The values PublicStationConfig uses, per kind: one-way detour from home and the extra
    for a stop on the way home (road miles and minutes), plus the median ports per site."""
    d = detours(sites)
    res = {"speed_mph": round(speed_mph, 1)}
    for k, v in d.items():
        home = statistics.median(v["from_home"]) * ROAD_FACTOR
        way = max(MIN_STOP_MILES, statistics.median(v["way_home"]) * ROAD_FACTOR)
        ports = [s["l2" if k == "L2" else "dc"] for s in sites if s["l2" if k == "L2" else "dc"]]
        res[k] = {"sites": len(ports), "ports": sum(ports), "median_ports_per_site": statistics.median(ports),
                  "detour_miles": round(home, 2), "detour_minutes": max(1, round(home / speed_mph * 60)),
                  "way_home_extra_miles": round(way, 2),
                  "way_home_extra_minutes": max(1, round(way / speed_mph * 60))}
    return res


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fetch", action="store_true", help="download the AFDC station data again first")
    ap.add_argument("--api-key", default="DEMO_KEY")
    a = ap.parse_args()
    if a.fetch:
        print(f"wrote {fetch(a.api_key)} sites to {BOSTON_CHARGERS_CSV}")
    res = summary(load_sites(), local_speed_mph())
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
