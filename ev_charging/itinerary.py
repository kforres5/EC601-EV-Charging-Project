"""A driver's day plus any detours to public charging stations.

DriverProfile (driver.py) is the routine (commute, errands). An Itinerary adds
Visits on top of it, of two kinds:

  from home (origin HOME): while the car is at home, drive to a station, charge,
  drive back:
    home --(detour)--> station [arrive .. depart] --(detour)--> home

  on the way home from work or a trip (origin WORK or ERRAND): leaving work (or an
  errand / weekend trip), stop at a station near the route, charge, then drive the
  rest of the way home:
    work --(half the extra)--> station [arrive .. depart] --(drive home + half the extra)--> home
  The station's way_home_detour is the *extra* time over driving straight home.

Either way the driver has to be back home before the routine next takes the car
away (CommuteSimulation checks this when it books the visit). A from-home visit
replaces home time; a way-home visit replaces the drive home and delays getting
home. Visit pieces override the routine's pieces while the visit lasts.

The car leaves the station once it has added visit.target_kwh, or at
visit.latest_depart, whichever comes first. Until it leaves, the itinerary
assumes it stays until `planned_depart` (an estimate the simulation extends
while the car is still charging or waiting).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Iterator, Optional

from .driver import DriverProfile, Location

if TYPE_CHECKING:
    from .sites import Site

_LOOKAHEAD_DAYS = 8


@dataclass
class Visit:
    station: "Site"
    leave: datetime                 # leaves home (or work, for a way-home stop)
    target_kwh: float               # battery-side kWh to add at the station
    latest_depart: datetime         # must leave the station by this time
    planned_depart: datetime        # current estimate of when it leaves the station
    depart: Optional[datetime] = None   # set when it actually leaves
    charged_kwh: float = 0.0
    waited_hours: float = 0.0
    origin: Location = Location.HOME    # HOME: a trip from home; WORK / ERRAND: a stop on the way home
    # Driving before and after the stay. None -> from home: the station's detour both ways.
    out_time: Optional[timedelta] = None
    out_miles: Optional[float] = None
    back_time: Optional[timedelta] = None
    back_miles: Optional[float] = None
    routine_time: timedelta = timedelta(0)   # driving the routine had anyway (way home: the commute)

    def __post_init__(self) -> None:
        if self.out_time is None:
            self.out_time = self.station.detour
        if self.out_miles is None:
            self.out_miles = self.station.detour_miles
        if self.back_time is None:
            self.back_time = self.station.detour
        if self.back_miles is None:
            self.back_miles = self.station.detour_miles

    @property
    def arrive(self) -> datetime:
        return self.leave + self.out_time

    @property
    def end_of_stay(self) -> datetime:
        return self.depart if self.depart is not None else self.planned_depart

    @property
    def back(self) -> datetime:
        """Back home."""
        return self.end_of_stay + self.back_time

    @property
    def duration_hours(self) -> float:
        """Hours this visit adds to the driver's day: out, the stay and back, minus
        driving the routine had anyway (a way-home stop: the commute). Uses
        planned_depart until the car actually leaves the station."""
        return (self.back - self.leave - self.routine_time).total_seconds() / 3600

    def pieces(self) -> list[tuple[datetime, datetime, Location, float]]:
        """(start, end, location, miles) for the trip out, the stay and the trip back."""
        return [(self.leave, self.arrive, Location.DRIVING, self.out_miles),
                (self.arrive, self.end_of_stay, Location.PUBLIC, 0.0),
                (self.end_of_stay, self.back, Location.DRIVING, self.back_miles)]


class Itinerary:
    def __init__(self, driver: DriverProfile) -> None:
        self.driver = driver
        self.visits: list[Visit] = []

    # -------------------------------------------------------------- pieces
    def _base(self, start: datetime, end: datetime) -> Iterator[tuple[datetime, datetime, Location, float]]:
        """The routine's pieces touching [start, end), with miles per piece."""
        d = start.date()
        while datetime.combine(d, time()) < end:
            for s, e, loc, miles in self.driver.pieces(d):
                if e > start and s < end:
                    yield s, e, loc, miles
            d += timedelta(days=1)

    def pieces(self, start: datetime, end: datetime) -> Iterator[tuple[datetime, datetime, Location, float, float]]:
        """(start, end, location, miles, full_seconds) for everything touching
        [start, end). `miles` belongs to the whole piece, which lasts full_seconds
        (pieces may be clipped)."""
        for piece in self._all_pieces(start, end):
            if piece[1] > start and piece[0] < end:
                yield piece

    def _all_pieces(self, start: datetime, end: datetime):
        """The routine's pieces with every visit laid over them: while a visit lasts
        (leave .. back), its pieces replace the routine's. Clipped routine pieces keep
        their full length, so their miles are prorated."""
        visits = sorted((v for v in self.visits if v.back > start and v.leave < end), key=lambda v: v.leave)
        if not visits:
            for s, e, loc, miles in self._base(start, end):
                yield s, e, loc, miles, (e - s).total_seconds()
            return
        lo = min(start, visits[0].leave)
        hi = max(end, visits[-1].back)
        base = list(self._base(lo, hi))
        out = []
        for s, e, loc, miles in base:
            full = (e - s).total_seconds()
            cursor = s
            for v in visits:
                if v.back <= cursor or v.leave >= e:
                    continue
                if v.leave > cursor:
                    out.append((cursor, v.leave, loc, miles, full))
                cursor = max(cursor, min(v.back, e))
            if cursor < e:
                out.append((cursor, e, loc, miles, full))
        for v in visits:
            for p in v.pieces():
                if p[1] > p[0]:
                    out.append((*p, (p[1] - p[0]).total_seconds()))
        out.sort(key=lambda p: p[0])
        yield from out

    # -------------------------------------------------------------- queries
    def location_at(self, t: datetime) -> Location:
        for s, e, loc, _, _ in self.pieces(t, t + timedelta(seconds=1)):
            if s <= t < e:
                return loc
        return self.driver.location_at(t)

    def fraction_at(self, location: Location, start: datetime, end: datetime) -> float:
        total = (end - start).total_seconds()
        if total <= 0:
            return 0.0
        inside = sum((min(e, end) - max(s, start)).total_seconds()
                     for s, e, loc, _, _ in self.pieces(start, end) if loc is location)
        return max(0.0, inside) / total

    def driving_miles(self, start: datetime, end: datetime) -> float:
        out = 0.0
        for s, e, loc, miles, full in self.pieces(start, end):
            if loc is Location.DRIVING and full > 0:
                out += miles * (min(e, end) - max(s, start)).total_seconds() / full
        return out

    def active_visit(self, t: datetime) -> Optional[Visit]:
        """The visit the car is on at t (driving there, at the station, or driving back)."""
        return next((v for v in self.visits if v.leave <= t < v.back), None)

    def visit_hours(self, start: datetime, end: datetime) -> float:
        """Hours of [start, end) spent on public-station visits (detours included)."""
        total = 0.0
        for v in self.visits:
            lo, hi = max(v.leave, start), min(v.back - v.routine_time, end)
            if hi > lo:
                total += (hi - lo).total_seconds() / 3600
        return total

    def visit_time_cost(self, start: datetime, end: datetime) -> float:
        """Dollar value of the time spent on visits in [start, end)."""
        return self.driver.time_cost(self.visit_hours(start, end))

    def arrive_home(self, d: date) -> Optional[datetime]:
        """When the routine's evening commute gets home on day d (None on days off)."""
        return self.driver.arrive_home(d)

    def next_home_departure(self, t: datetime) -> datetime:
        """When the routine next takes the car away from home, after t."""
        horizon = t + timedelta(days=_LOOKAHEAD_DAYS)
        for s, e, loc, _ in self._base(t, horizon):
            if loc is not Location.HOME and s >= t:
                return s
        return horizon

    def prune(self, before: datetime) -> None:
        """Forget visits that ended before `before` (keeps lookups fast)."""
        self.visits = [v for v in self.visits if v.back >= before]

    def works_on(self, d: date) -> bool:
        return self.driver.works_on(d)
