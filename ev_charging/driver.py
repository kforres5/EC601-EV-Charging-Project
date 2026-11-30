"""Driver model: where a driver (and so their EV) is at any moment, and how much
energy their driving uses.

Every driver follows one weekday schedule:

    home --(commute)--> work [work_start .. work_end] --(commute)--> home

The morning commute ends exactly at work_start and the evening commute starts
exactly at work_end. Without errands, the car stays home the rest of the time
(and all day on days off). With an ErrandModel (errands.py, NHTS 2022), the
driver also makes real NHTS car trips from home: some weekday evenings and about
half of weekend days, each a different random draw:

    home --(drive)--> errand [parked, no charger] --(drive)--> home

The driver profile only knows miles and times; each EV turns miles into energy
with its own kwh_per_mile (see ev.py), spread evenly over each trip.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from enum import Enum
from functools import lru_cache
from typing import TYPE_CHECKING, Optional

import math

if TYPE_CHECKING:
    from .errands import ErrandModel


class Location(str, Enum):
    HOME = "home"
    WORK = "work"
    DRIVING = "driving"
    PUBLIC = "public"       # at a public charging station (CommuteSimulation detours)
    ERRAND = "errand"       # parked away from home on an errand or weekend trip (no charger)


@dataclass(frozen=True)
class DriverProfile:
    """Defaults are weighted medians of weekday drive-alone commuters in the
    2022 NHTS (see scripts/build_nhts_commuters.py and ev_charging/nhts.py,
    which can also sample real commuters' schedules)."""
    work_start: time = time(7, 45)       # arrive at work
    work_end: time = time(16, 30)        # leave work
    commute_miles: float = 10.5          # one way
    commute_minutes: int = 25            # one way
    work_days: tuple[int, ...] = (0, 1, 2, 3, 4)   # Mon=0 .. Sun=6
    # What one hour of this driver's time is worth, $/hour (assumption A7): the time
    # spent on public charging trips. None = the fleet's value, CommuteConfig.value_of_time
    # (default 0, time is free); CommuteSimulation fills it in when the driver is added.
    value_of_time_per_hour: Optional[float] = None
    # Errands and weekend trips (errands.py); None = the car stays home outside the commute.
    errands: Optional["ErrandModel"] = None

    def __post_init__(self) -> None:
        if self.work_start >= self.work_end:
            raise ValueError("work_start must be before work_end")
        if self.commute_minutes <= 0:
            raise ValueError("commute_minutes must be positive")
        if self.commute_miles < 0:
            raise ValueError("commute_miles must be >= 0")
        if not set(self.work_days) <= set(range(7)):
            raise ValueError("work_days must be weekday numbers 0 (Mon) to 6 (Sun)")
        # keep both commutes inside the same calendar day
        day = date(2000, 1, 3)
        leave = datetime.combine(day, self.work_start) - self._commute
        back = datetime.combine(day, self.work_end) + self._commute
        if leave.date() != day or back > datetime.combine(day, time()) + timedelta(days=1):
            raise ValueError("commutes must start and end on the same day")
        v = self.value_of_time_per_hour
        if v is not None and not (math.isfinite(v) and v >= 0):
            raise ValueError("value_of_time_per_hour must be a finite number >= 0 (or None)")

    # ------------------------------------------------------------- basics
    @property
    def _commute(self) -> timedelta:
        return timedelta(minutes=self.commute_minutes)

    @property
    def trip_miles(self) -> float:
        """Distance of one one-way commute."""
        return self.commute_miles

    def works_on(self, d: date) -> bool:
        return d.weekday() in self.work_days

    def daily_miles(self, d: date) -> float:
        return sum(p[3] for p in self.pieces(d))

    def time_cost(self, hours: float) -> float:
        """Dollar value of `hours` of this driver's time (None counts as 0 here)."""
        if hours < 0:
            raise ValueError("hours must be >= 0")
        return (self.value_of_time_per_hour or 0.0) * hours

    # ----------------------------------------------------------- schedule
    def arrive_home(self, d: date) -> Optional[datetime]:
        """When the evening commute gets home on a work day (None on days off)."""
        if not self.works_on(d):
            return None
        return datetime.combine(d, self.work_end) + self._commute

    def pieces(self, d: date) -> tuple[tuple[datetime, datetime, Location, float], ...]:
        """The whole day d as consecutive (start, end, location, miles) pieces."""
        return _day_pieces(self, d)

    def segments(self, d: date) -> list[tuple[datetime, datetime, Location]]:
        """The whole day d as consecutive (start, end, location) pieces."""
        return [(s, e, loc) for s, e, loc, _ in self.pieces(d)]

    def location_at(self, t: datetime) -> Location:
        for start, end, loc, _ in self.pieces(t.date()):
            if start <= t < end:
                return loc
        return Location.HOME   # unreachable; pieces cover the whole day

    def _overlaps(self, start: datetime, end: datetime):
        """Yield (seconds of overlap, location) for every piece touching [start, end)."""
        d = start.date()
        while datetime.combine(d, time()) < end:
            for s, e, loc, miles in self.pieces(d):
                overlap = (min(e, end) - max(s, start)).total_seconds()
                if overlap > 0:
                    yield overlap, loc, (e - s).total_seconds(), miles
            d += timedelta(days=1)

    def fraction_at(self, location: Location, start: datetime, end: datetime) -> float:
        """Share of the interval [start, end) spent at `location` (0..1)."""
        total = (end - start).total_seconds()
        if total <= 0:
            return 0.0
        return sum(o for o, loc, _, _ in self._overlaps(start, end) if loc is location) / total

    def driving_miles(self, start: datetime, end: datetime) -> float:
        """Miles driven during [start, end)."""
        return sum(miles * o / length
                   for o, loc, length, miles in self._overlaps(start, end)
                   if loc is Location.DRIVING and length > 0)


@lru_cache(maxsize=50_000)
def _day_pieces(p: DriverProfile, d: date) -> tuple[tuple[datetime, datetime, Location, float], ...]:
    midnight = datetime.combine(d, time())
    next_midnight = midnight + timedelta(days=1)
    works = p.works_on(d)
    if works:
        arrive_work = datetime.combine(d, p.work_start)
        leave_work = datetime.combine(d, p.work_end)
        leave_home = arrive_work - p._commute
        arrive_home = leave_work + p._commute
        out = [(midnight, leave_home, Location.HOME, 0.0),
               (leave_home, arrive_work, Location.DRIVING, p.commute_miles),
               (arrive_work, leave_work, Location.WORK, 0.0),
               (leave_work, arrive_home, Location.DRIVING, p.commute_miles)]
        free_from, anchor = arrive_home, arrive_home
    else:
        out, free_from, anchor = [], midnight, midnight
    if p.errands is not None:
        for start_min, away_min, drive_min, miles in p.errands.tours_on(d, works):
            s = anchor + timedelta(minutes=start_min)
            e = s + timedelta(minutes=max(away_min, drive_min))
            if s < free_from or e > next_midnight or drive_min <= 0:
                continue                      # doesn't fit this driver's day
            half = timedelta(minutes=drive_min / 2)
            out += [(free_from, s, Location.HOME, 0.0),
                    (s, s + half, Location.DRIVING, miles / 2),
                    (s + half, e - half, Location.ERRAND, 0.0),
                    (e - half, e, Location.DRIVING, miles / 2)]
            free_from = e
    out.append((free_from, next_midnight, Location.HOME, 0.0))
    return tuple(x for x in out if x[1] > x[0])
