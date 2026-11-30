"""Errands and weekend trips: what a driver's car does besides commuting (NHTS 2022).

dataset/derived/nhts_errand_days.csv (scripts/build_nhts_errands.py) holds real NHTS
person-days in three pools:
  - weekday_evening: commuters' car trips from home after they got back from work
    (start = minutes after getting home)
  - saturday, sunday: working drivers' car trips that day (start = minutes after midnight)
Each day is a list of tours: (start, minutes away, driving minutes, miles).

An ErrandModel gives one driver their own random draw for every date: on a work day, an
evening from the weekday_evening pool; on a Sunday, a Sunday; on any other day off, a
Saturday. Days are weighted by the NHTS person weights, and the draw depends only on the
driver's seed and the date, so a run is repeatable and every driver differs. Most weekday
evenings (about 9 in 10) have no car trips; about half of weekend days have some.

DriverProfile (driver.py) turns each tour into driving there (half the driving time and
miles), parking away from home (Location.ERRAND, no charger), and driving back.
"""
from __future__ import annotations

import bisect
import csv
import itertools
import random
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Optional

from .paths import NHTS_ERRANDS_CSV

DAY_TYPES = ("weekday_evening", "saturday", "sunday")
NEW_ENGLAND = "1"

Tour = tuple[int, int, int, float]          # (start minute, minutes away, driving minutes, miles)


@dataclass(frozen=True, eq=False)
class ErrandPool:
    """NHTS person-days per day type: tours and cumulative weights for weighted draws."""
    days: dict                               # day type -> tuple[tuple[Tour, ...], ...]
    cum_weights: dict                        # day type -> list[float]
    region: Optional[str] = None

    def draw(self, day_type: str, rng: random.Random) -> tuple[Tour, ...]:
        cw = self.cum_weights[day_type]
        return self.days[day_type][bisect.bisect_left(cw, rng.random() * cw[-1])]

    def __len__(self) -> int:
        return sum(len(v) for v in self.days.values())


@lru_cache(maxsize=4)
def load_errand_pool(region: Optional[str] = None, path: Path | str = NHTS_ERRANDS_CSV) -> ErrandPool:
    """region=None: every US person-day; "new-england": NHTS census division 1 only."""
    days = {k: [] for k in DAY_TYPES}
    weights = {k: [] for k in DAY_TYPES}
    with open(path, newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            if region == "new-england" and r["census_division"].lstrip("0") != NEW_ENGLAND:
                continue
            tours = tuple(tuple(t(x) for t, x in zip((int, int, int, float), part.split("/")))
                          for part in r["tours"].split("|") if part)
            days[r["day_type"]].append(tours)
            weights[r["day_type"]].append(float(r["weight"]))
    if not all(days.values()):
        raise ValueError(f"{path}: no person-days for some day types (region={region!r})")
    return ErrandPool(days={k: tuple(v) for k, v in days.items()},
                      cum_weights={k: list(itertools.accumulate(weights[k])) for k in DAY_TYPES},
                      region=region)


@dataclass(frozen=True, eq=False)
class ErrandModel:
    """One driver's errands: a seed plus the pool to draw from. Compared and hashed by
    identity, so DriverProfiles holding one stay cheap to hash."""
    pool: ErrandPool
    seed: int
    _cache: dict = field(default_factory=dict, repr=False)

    def tours_on(self, d: date, works: bool) -> tuple[Tour, ...]:
        """This driver's tours on date d (cached; the same for every call)."""
        got = self._cache.get(d)
        if got is None:
            if works:
                kind = "weekday_evening"
            else:
                kind = "sunday" if d.weekday() == 6 else "saturday"
            rng = random.Random(self.seed * 1_000_003 + d.toordinal())
            got = self.pool.draw(kind, rng)
            if len(self._cache) > 5000:
                self._cache.clear()
            self._cache[d] = got
        return got


def errand_models(n: int, seed: int = 0, region: Optional[str] = None) -> list[ErrandModel]:
    """n independent errand models (one per driver), repeatable from `seed`."""
    pool = load_errand_pool(region)
    rng = random.Random(seed)
    return [ErrandModel(pool, rng.randrange(2 ** 31)) for _ in range(n)]
