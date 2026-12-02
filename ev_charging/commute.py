"""CommuteSimulation: commuting drivers who can charge at home, at work, and at
public charging stations.

Every EV has a driver (driver.py) who lives this weekday schedule:

    home --(commute)--> work [work hours] --(commute)--> home

plus, optionally, errands and weekend trips from NHTS (errands.py; parked away
from home, no charging). The driver can add trips to public stations
(itinerary.py), from home or as a stop on the way home from work or a trip:

    home --(detour)--> public station [charge] --(detour)--> home
    work / errand --> public station [charge] --> home   (the extra driving is small)

Sites (sites.py):
  - Home: each driver's own charger: Level 2 (7.2 kW), Level 1 (1.4 kW) or none.
    The car is plugged in whenever it is home. The household pays the
    residential supply price + Rate 7 delivery (pass-through).
  - Work: one hub with M shared chargers, first come, first served. Drivers pay
    a flat price (default $0.25/kWh). The hub pays its own utility bill
    (small C&I supply + Rate 27: delivery, demand and customer charges).
    Rules at work:
      * daily limit: at most cfg.work.daily_limit_hours plugged in per day
      * move your car: once a car stops charging, it must be unplugged within
        cfg.work.move_window_minutes
      Either rule moves the car to a regular spot; it can't plug back in that day.
  - Public stations (cfg.public): Level 2 and DC fast, first come, first served.
    Drivers pay the posted price (dataset/charger_prices_summary.csv); each
    station pays its own utility bill (Rate 27 for L2, Rate EV-L for DC fast).
    A visit is booked by the driver's strategy while the car is at home, or in
    the last step at work before the driver leaves (a stop on the way home). It
    must start within cfg.public_visit_hours and end back home before the
    driver's next departure. The car charges at full power until it has added
    the visit's target, or until it must leave (max dwell, or time to get home).

Charge goal (assumption A8): keep enough charge for the driving ahead plus a
buffer, i.e. never let the battery drop below cfg.soc_buffer. Metrics count
trips that end below the buffer, hours spent below it, and energy the battery
didn't have (shortfall).

Strategies decide when and where to charge (strategies/base.py): AlwaysCharge
plugs in whenever it can and tops up at a public station when it can't cover
tomorrow; Greedy (strategies/greedy.py) buys the cheapest slots it needs. A
strategy only sees what a real driver could: its own SOC and schedule, posted
prices (via PlanningView), and its own work limits.

Step order (15 minutes by default):
  (start) every strategy's begin_step() is called once per car (MARL agents decide here)
  0. cars at a public station leave once done; cars at home may head out to one
     (also: finished days' public station fixed costs are split among that day's users)
  1. cars whose driver left a site unplug
  2. work rules: a strategy may release its work charger (release_charger);
     move-your-car and the daily limit move cars off work chargers
  3. cars at home plug into their own charger; cars at work ask their strategy
     whether to plug in; cars at a station plug in; no charger free = wait
  4. plugged-in cars charge (strategy picks how much; at a station, the visit's target);
     sites with a grid cap (p_max_kw) share power proportionally
  5. driving drains the battery; trip and buffer metrics update
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import Optional

from .clock import SimClock
from .config import CommuteConfig, HOME_CHARGER_TYPES
from .driver import Location
from .ev import EV
from .itinerary import Itinerary, Visit
from .recorder import EVSnapshot, EVState, TimelineRecorder, StepRecord
from .sites import HomeSiteFactory, Site, build_public_site, build_work_site
from .strategies.base import AlwaysCharge, ChargeContext, Strategy
from .tariffs import MonthlyBill

_EPS = 1e-9


# ------------------------------------------------------------------ results
@dataclass
class CommuteEVResult:
    ev_id: str
    home_charger: str               # "L2", "L1" or "none"
    strategy: str
    start_soc: float
    final_soc: float
    min_soc: float
    home_kwh: float                 # drawn from the grid at home
    work_kwh: float                 # drawn from the grid at work
    home_cost: float
    work_cost: float
    on_peak_kwh: float
    off_peak_kwh: float
    miles_driven: float
    energy_driven_kwh: float
    shortfall_kwh: float            # driving energy the battery didn't have
    trips: int
    trips_below_buffer: int         # trips that ended with SOC under the buffer (missed goal)
    hours_below_buffer: float
    work_waiting_hours: float       # at work, wanted a charger, none free
    work_plugged_hours: float
    moves: int                      # moved off a work charger by the move-your-car rule
    limit_moves: int                # moved off a work charger by the daily limit
    releases: int = 0               # unplugged at work by its own strategy (release_charger)
    public_kwh: float = 0.0
    public_cost: float = 0.0
    public_visits: int = 0
    way_home_visits: int = 0        # of which: stops on the way home (from work or a trip)
    public_hours: float = 0.0       # time spent on public visits, detours included
    public_waiting_hours: float = 0.0
    public_kwh_by_kind: dict = field(default_factory=dict)   # {"L2": .., "DCFC": ..}
    value_of_time: float = 0.0      # $/hour, this driver's (or the fleet's), for time_cost

    @property
    def time_cost(self) -> float:
        """The driver's time on public charging trips, in dollars (A7)."""
        return self.public_hours * self.value_of_time
    public_fixed_cost: float = 0.0  # this driver's share of public stations' network + maintenance
    home_fixed_cost: float = 0.0    # network + maintenance fee for the home L2 charger

    @property
    def energy_kwh(self) -> float:
        return self.home_kwh + self.work_kwh + self.public_kwh

    @property
    def energy_cost(self) -> float:
        return self.home_cost + self.work_cost + self.public_cost

    @property
    def cost(self) -> float:
        return self.energy_cost + self.home_fixed_cost + self.public_fixed_cost

    @property
    def fixed_cost(self) -> float:
        """Network + maintenance fees: the home L2 charger's daily fee and this
        driver's share of public stations' daily fees. Not part of $/kWh."""
        return self.home_fixed_cost + self.public_fixed_cost

    @property
    def avg_price_per_kwh(self) -> float:
        """$/kWh of energy only; fixed fees are excluded."""
        return self.energy_cost / self.energy_kwh if self.energy_kwh else 0.0

    @property
    def missed_goal(self) -> bool:
        return self.trips_below_buffer > 0 or self.shortfall_kwh > _EPS


@dataclass
class StationResult:
    """One public station over the run."""
    name: str
    kind: str
    price: float
    revenue: float
    energy_kwh: float
    peak_kw: float
    bills: list[MonthlyBill]
    fixed_cost: float = 0.0
    fee_revenue: float = 0.0
    num_chargers: int = 0
    charger_kw: float = 0.0
    hours: float = 0.0              # length of the run
    plugged_hours: float = 0.0      # charger-hours occupied
    capped_hours: float = 0.0       # hours demand exceeded p_max_kw
    curtailed_kwh: float = 0.0

    @property
    def utilization(self) -> float:
        """Share of charger-hours with a car plugged in."""
        denom = self.num_chargers * self.hours
        return self.plugged_hours / denom if denom else 0.0

    @property
    def energy_utilization(self) -> float:
        """Energy delivered vs. nameplate (chargers x kW x hours)."""
        cap = self.num_chargers * self.charger_kw * self.hours
        return self.energy_kwh / cap if cap else 0.0

    @property
    def margin(self) -> float:
        return self.revenue + self.fee_revenue - self.site_cost

    @property
    def site_cost(self) -> float:
        return sum(b.total for b in self.bills) + self.fixed_cost


@dataclass
class CommuteResult:
    ev_results: list[CommuteEVResult]
    config: CommuteConfig
    steps_run: int
    ended_at: datetime
    timeline: list[StepRecord] = field(default_factory=list)
    work_bills: list[MonthlyBill] = field(default_factory=list)
    peak_home_kw: float = 0.0       # all home chargers together
    peak_work_kw: float = 0.0
    peak_home_at: Optional[datetime] = None
    strategy: str = ""
    stations: list[StationResult] = field(default_factory=list)
    notes: str = ""                 # e.g. the central controller's solver summary
    work_capped_hours: float = 0.0      # hours the work hub's demand exceeded p_max_kw
    work_curtailed_kwh: float = 0.0     # energy it couldn't deliver because of the cap
    work_fixed_cost: float = 0.0        # network + maintenance over the run

    @property
    def work_capped_share(self) -> float:
        hours = self.steps_run * self.config.step_minutes / 60
        return self.work_capped_hours / hours if hours else 0.0

    @property
    def total_cost(self) -> float:
        """What all drivers paid: energy + fixed fees (home L2 charger, public station share)."""
        return sum(r.cost for r in self.ev_results)

    @property
    def energy_cost(self) -> float:
        """What all drivers paid for energy alone. Strategies are compared on
        energy_cost / energy_kwh: the fixed fees don't depend on when or where they charge."""
        return sum(r.energy_cost for r in self.ev_results)

    @property
    def energy_kwh(self) -> float:
        return sum(r.energy_kwh for r in self.ev_results)

    @property
    def price_per_kwh(self) -> float:
        """Energy $/kWh over all drivers (fixed fees excluded)."""
        kwh = self.energy_kwh
        return self.energy_cost / kwh if kwh else 0.0

    @property
    def time_cost(self) -> float:
        """All drivers' time on public charging trips, in dollars (value of time, A7)."""
        return sum(r.time_cost for r in self.ev_results)

    @property
    def site_bills_total(self) -> float:
        """Utility bills of the work hub and every public station."""
        return self.work_site_cost + sum(st.site_cost for st in self.stations)

    @property
    def work_revenue(self) -> float:
        return sum(r.work_cost for r in self.ev_results)

    @property
    def work_site_cost(self) -> float:
        return sum(b.total for b in self.work_bills) + self.work_fixed_cost

    @property
    def work_margin(self) -> float:
        """Work hub: fees collected minus its utility bill and fixed cost."""
        return self.work_revenue - self.work_site_cost

@dataclass
class _Draw:
    ev: EV
    site: Site
    visit: Optional[Visit]
    ctx: ChargeContext
    stored: float            # battery-side kWh this car would add this step


# ------------------------------------------------------------ what a driver sees
class PlanningView:
    """Read-only window on the simulation for one driver's strategy."""

    def __init__(self, sim: "CommuteSimulation", ev: EV) -> None:
        self._sim = sim
        self.ev = ev
        self.now = sim.clock.now
        self.step = sim.clock.step
        self.step_hours = sim.clock.step_hours
        self.efficiency = sim.cfg.charging_efficiency
        self.itinerary: Itinerary = sim.itinerary[ev.ev_id]
        # $/hour of this driver's time on public trips: their own, else the fleet's (A7)
        self.value_of_time = self.itinerary.driver.value_of_time_per_hour
        self.buffer_kwh = sim.cfg.soc_buffer * ev.battery_kwh
        self.cap_kwh = ev.required_soc * ev.battery_kwh
        self.home: Optional[Site] = sim.homes.get(ev.ev_id)
        self.work: Site = sim.work
        self.public_stations: list[Site] = list(sim.public.values())

    # -- the car's own situation right now (what its driver can see)
    @property
    def location(self) -> Location:
        return self.itinerary.location_at(self.now)

    @property
    def heading_home_now(self) -> bool:
        """At work or on an errand / trip, and the driver heads home before the next
        step: the moment a strategy can book a stop on the way home."""
        return self._sim._heading_home(self.ev, self.now) is not None

    @property
    def leaving_work_now(self) -> bool:
        """Same as heading_home_now (kept for older code): from work or from a trip."""
        return self.heading_home_now

    def visit_trip(self, station: Site) -> tuple[float, float]:
        """(hours, miles) a visit to `station` booked now adds to the driver's
        routine, not counting the stay: from home, the detour both ways; on the way
        home from work or a trip, the extra over driving straight home."""
        if self.heading_home_now:
            return station.way_home_detour.total_seconds() / 3600, station.way_home_detour_miles
        return 2 * station.detour.total_seconds() / 3600, 2 * station.detour_miles

    @property
    def lookahead_from(self) -> datetime:
        """Where a public-charging look-ahead ("the next 24 hours") starts: now at
        home; when the driver gets home if it is heading home now (from work or a
        trip). So a stop on the way home is booked for the same need a visit from
        home would be, a little earlier, instead of waiting until the car is home."""
        trip = self._sim._heading_home(self.ev, self.now)
        return self.now if trip is None else trip["home"]

    def home_hours_ahead(self) -> float:
        """Hours the car will be at home from now (or from getting home, if it is
        heading home now) until the routine next takes it away."""
        itin, now = self.itinerary, self.now
        if self.location is Location.HOME:
            return (itin.next_home_departure(now) - now).total_seconds() / 3600
        trip = self._sim._heading_home(self.ev, now)
        if trip is None:
            return 0.0
        home = trip["home"]
        return (itin.next_home_departure(home) - home).total_seconds() / 3600

    @property
    def plugged_site(self) -> Optional[Site]:
        """The site this car is plugged into, if any."""
        return self._sim._plugged.get(self.ev.ev_id)

    @property
    def is_waiting(self) -> bool:
        """At work or a station, wanted a charger last step and none was free."""
        return self.ev.ev_id in self._sim._waiting

    def cars_waiting(self, site: Site) -> int:
        """Other cars waiting for a charger at `site`, if this driver can see them:
        the work hub while the car is there (the driver is standing in the lot). Else 0."""
        if site is not self.work or self.location is not Location.WORK:
            return 0
        sim = self._sim
        return sum(1 for i in sim._waiting if i != self.ev.ev_id
                   and sim.itinerary[i].location_at(self.now) is Location.WORK)

    def free_chargers(self, site: Site) -> Optional[int]:
        """Free chargers at `site`, if this driver can see them: the work hub
        while the car is there (the driver is standing in the lot), and public
        stations at any time (station apps show live availability). Else None."""
        if site is self.work and self.location is not Location.WORK:
            return None
        if site.owner is not None and site.owner != self.ev.ev_id:
            return None
        return site.station.num_available

    def site_for(self, location: Location, t: Optional[datetime] = None) -> Optional[Site]:
        if location is Location.HOME:
            return self.home
        if location is Location.WORK and self.work.station.num_chargers:
            return self.work
        if location is Location.PUBLIC:
            v = self.itinerary.active_visit(t or self.now)
            return v.station if v else None
        return None

    def power_kw(self, site: Site) -> float:
        """Battery-side kW this car gets on the site's charger (DC: the car's peak)."""
        v = self.ev.vehicle
        car = (v.max_ac_kw if site.kind == "AC" else v.max_dc_kw) if v else math.inf
        return min(site.charger_kw, car) * self.efficiency

    def work_hours_left(self, day: date) -> float:
        """Hours this car may still be plugged in at work on `day`."""
        sim = self._sim
        if day == self.now.date() and self.ev.ev_id in sim._parked:
            return 0.0      # already moved off a work charger today
        limit = self.work.daily_limit
        if limit is None:
            return math.inf
        used = sim._work_plugged_day[self.ev.ev_id].get(day, 0.0) if day == self.now.date() else 0.0
        return max(0.0, limit.total_seconds() / 3600 - used)

    def visit_window(self, station: Site) -> Optional[tuple[datetime, datetime]]:
        """(plug-in time, latest_depart) if the driver can head to `station` now
        (from home, or on the way home from work or a trip), else None (somewhere else,
        outside visit hours, or no time before the next trip)."""
        plan = self._sim._visit_plan(self.ev, station, self.now)
        return None if plan is None else (plan["plug"], plan["latest"])

    def drive_kwh(self, start: datetime, end: datetime) -> float:
        return self.itinerary.driving_miles(start, end) * self.ev.kwh_per_mile

    def known_until(self) -> date:
        """Last day with posted prices: on-peak prices are set the day before."""
        return self.now.date() + timedelta(days=1)

    def price_forecast(self, site: Site, t: datetime, utility: bool = False) -> float:
        """Driver price at t, as known now. Flat prices and off-peak prices (set
        monthly) are known ahead; on-peak prices past tomorrow are guessed as the
        latest posted on-peak price. utility=True gives what the site itself pays
        per kWh (supply + delivery) under the same rule, instead of the driver price."""
        price = site.utility.price_at if utility else site.driver_price
        try:
            if (site.flat_price is not None and not utility) or t.date() <= self.known_until():
                return price(t)
            if not site.is_on_peak(t):
                return price(t)
            d = self.known_until()
            for _ in range(7):
                ref = datetime.combine(d, time(site_peak_hour(site)))
                if site.is_on_peak(ref):
                    return price(ref)
                d -= timedelta(days=1)
            return price(t)
        except KeyError:     # past the end of the price data
            return price(self.now)


class FleetView:
    """Full-information view for a centralized controller (central_controller.py):
    every car's state, schedule and work-charging use, and every site's chargers.
    Prices still follow the posted, day-ahead rule (`price_forecast`, same as
    PlanningView), so the controller can't see future prices any driver couldn't.
    Decentralized strategies never get this view; they get a PlanningView."""

    def __init__(self, sim: "CommuteSimulation") -> None:
        self._sim = sim

    # -- time and settings
    @property
    def now(self) -> datetime:
        return self._sim.clock.now

    @property
    def step(self) -> timedelta:
        return self._sim.clock.step

    @property
    def step_hours(self) -> float:
        return self._sim.clock.step_hours

    @property
    def cfg(self) -> CommuteConfig:
        return self._sim.cfg

    # -- cars and sites
    @property
    def evs(self) -> list[EV]:
        return list(self._sim.evs)

    @property
    def work(self) -> Site:
        return self._sim.work

    @property
    def public_stations(self) -> list[Site]:
        return list(self._sim.public.values())

    def view(self, ev: EV) -> PlanningView:
        """The car's own PlanningView (home charger, power, prices, work limits)."""
        return PlanningView(self._sim, ev)

    def itinerary(self, ev: EV) -> Itinerary:
        return self._sim.itinerary[ev.ev_id]

    def way_home_stop(self, ev: EV, station: Site, t: datetime) -> Optional[dict]:
        """How a stop at `station` on the way home would go if booked at step t (the
        last step at work or on a trip), as CommuteSimulation would book it: leave,
        plug-in time, latest departure, driving back. None if the car isn't heading
        home from work or a trip at t, or the stop doesn't fit."""
        if self._sim._heading_home(ev, t) is None:
            return None
        return self._sim._visit_plan(ev, station, t, booked_check=False)

    def plugged_at(self, ev: EV) -> Optional[Site]:
        return self._sim._plugged.get(ev.ev_id)

    def can_use_work_today(self, ev: EV) -> bool:
        """False once the car has been moved off a work charger today."""
        return ev.ev_id not in self._sim._parked

    def worked_today(self, ev: EV) -> bool:
        """True if the car has already had a work-charging session today."""
        today = self.now.date()
        return (self._sim._work_plugged_day[ev.ev_id].get(today, 0.0) > 0
                or ev.ev_id in self._sim._parked)


def site_peak_hour(site: Site) -> int:
    peak = getattr(site.supply, "peak", None)
    return peak.reference_hour if peak is not None else 12


# ------------------------------------------------------------------ simulation
class CommuteSimulation:
    def __init__(self, cfg: CommuteConfig, record: bool = True) -> None:
        self.cfg = cfg
        self.clock = SimClock(cfg.start, cfg.end, cfg.step_minutes)
        self.work = build_work_site(cfg)
        self.public: dict[str, Site] = {p.name: build_public_site(cfg, p) for p in cfg.public}
        self._home_factory = HomeSiteFactory(cfg)
        self.homes: dict[str, Site] = {}
        self.home_type: dict[str, str] = {}
        self.itinerary: dict[str, Itinerary] = {}
        self.evs: list[EV] = []
        self.default_strategy: Strategy = AlwaysCharge()
        self.recorder: Optional[TimelineRecorder] = TimelineRecorder() if record else None

        self._plugged: dict[str, Site] = {}            # ev_id -> site it's plugged into
        self._parked: set[str] = set()                 # moved off a work charger today
        self._idle_since: dict[str, datetime] = {}     # plugged in at work, stopped charging at
        self._waiting: set[str] = set()                # at work or a station, no charger free
        self._work_plugged_day: dict[str, dict[date, float]] = defaultdict(dict)
        self._stats: dict[str, dict[str, float]] = {}
        self._peak_home = (0.0, None)
        self._peak_work = 0.0
        self._station_kwh = defaultdict(float)
        self._station_revenue = defaultdict(float)
        self._station_peak = defaultdict(float)
        self.steps_run = 0
        self._days_seen: set[date] = set()             # calendar days the run touched (daily fees)
        self._station_users: dict[tuple[str, date], set[str]] = defaultdict(set)   # (station, day) -> ev_ids that charged
        self._fee_revenue = defaultdict(float)                                     # station -> per-user fees collected
        self._fixed_billed: dict[str, date] = {}       # ev_id -> last day its home-charger fee was billed
        self._capped_hours = defaultdict(float)        # site -> hours its requested draw exceeded p_max_kw
        self._curtailed_kwh = defaultdict(float)       # site -> grid-side kWh not delivered because of the cap
        self._station_plugged_hours = defaultdict(float)   # station -> charger-hours occupied

    # ------------------------------------------------------------ setup
    def add_driver(self, ev: EV, home_charger: str = "L2") -> None:
        if ev.driver is None:
            raise ValueError("CommuteSimulation needs EVs with a driver")
        if home_charger not in HOME_CHARGER_TYPES:
            raise ValueError(f"home_charger must be one of {HOME_CHARGER_TYPES}")
        if any(e.ev_id == ev.ev_id for e in self.evs):
            raise ValueError(f"duplicate ev_id {ev.ev_id!r}")
        if ev.strategy is None:
            ev.strategy = self.default_strategy
        site = self._home_factory.make(ev.ev_id, home_charger)
        if site is not None:
            self.homes[ev.ev_id] = site
        self.home_type[ev.ev_id] = home_charger
        driver = ev.driver
        if driver.value_of_time_per_hour is None:      # no value of its own: the fleet's (A7)
            driver = replace(driver, value_of_time_per_hour=self.cfg.value_of_time)
        self.itinerary[ev.ev_id] = Itinerary(driver)
        self.evs.append(ev)
        self._stats[ev.ev_id] = defaultdict(float, min_soc=ev.soc)

    def fleet_view(self) -> FleetView:
        """Full information, for a centralized controller only (see FleetView)."""
        return FleetView(self)

    def run(self) -> CommuteResult:
        while not self.clock.done:
            self.step()
        return self.finish()

    def step(self) -> None:
        """Run one timestep and move the clock on. run() = step() until the end,
        then finish(); the RL environment (marl/env.py) calls them itself."""
        self._step()
        self.clock.advance()
        self.steps_run += 1

    def finish(self) -> CommuteResult:
        """Results so far (call once, after the last step)."""
        self._settle_public_fees()
        self._record(self.clock.now, {}, closing=True)
        return self._collect(self.steps_run)

    # ------------------------------------------------------------ helpers
    def _ctx(self, ev: EV, site: Optional[Site], now: datetime) -> ChargeContext:
        return ChargeContext(now=now, step=self.clock.step, site=site,
                             price=site.driver_price(now) if site else 0.0,
                             is_on_peak=(site or self.work).is_on_peak(now),
                             view=PlanningView(self, ev))

    def _loc(self, ev: EV, t: datetime) -> Location:
        return self.itinerary[ev.ev_id].location_at(t)

    def _unplug(self, ev: EV) -> None:
        site = self._plugged.pop(ev.ev_id, None)
        if site is not None:
            site.station.unplug(ev)
        self._idle_since.pop(ev.ev_id, None)

    def _heading_home(self, ev: EV, now: datetime) -> Optional[dict]:
        """If the car is at work or parked on an errand / trip now and the routine
        drives it home before the next step (now < leave <= now + step):
        {"origin": WORK or ERRAND, "leave", "rest": driving time home, "rest_miles",
        "home": when it would get home}. Else None."""
        itin = self.itinerary[ev.ev_id]
        loc = itin.location_at(now)
        if loc not in (Location.WORK, Location.ERRAND):
            return None
        pieces = itin.driver.pieces(now.date())
        for i, (s, e, where, _) in enumerate(pieces):
            if s <= now < e:
                if where is not loc or not now < e <= now + self.clock.step or i + 1 >= len(pieces):
                    return None
                ds, de, dloc, dmiles = pieces[i + 1]
                if dloc is not Location.DRIVING:
                    return None
                return {"origin": loc, "leave": e, "rest": de - ds, "rest_miles": dmiles, "home": de}
        return None

    def _visit_window(self, ev: EV, station: Site, now: datetime):
        plan = self._visit_plan(ev, station, now)
        return None if plan is None else (plan["plug"], plan["latest"])

    def _visit_plan(self, ev: EV, station: Site, now: datetime, booked_check: bool = True) -> Optional[dict]:
        """How a visit to `station` booked now would go: from home if the car is home,
        a stop on the way home if it heads home from work or a trip this step. None if
        it can't. booked_check=False skips the "no other visit booked" test (the
        central controller uses it to plan ahead)."""
        itin = self.itinerary[ev.ev_id]
        a, b = self.cfg.public_visit_hours
        if booked_check and (itin.active_visit(now) is not None or any(v.leave >= now for v in itin.visits)):
            return None
        loc = itin.location_at(now)
        if loc is Location.HOME:
            leave, origin = now, Location.HOME
            out, out_mi = station.detour, station.detour_miles
            back, back_mi = station.detour, station.detour_miles
            routine = timedelta(0)
            next_out = itin.next_home_departure(now)
        else:
            trip = self._heading_home(ev, now)
            if trip is None:
                return None
            origin, leave = trip["origin"], trip["leave"]
            half, half_mi = station.way_home_detour / 2, station.way_home_detour_miles / 2
            out, out_mi = half, half_mi
            back, back_mi = trip["rest"] + half, trip["rest_miles"] + half_mi
            routine = trip["rest"]
            next_out = itin.next_home_departure(trip["home"])
        if not a <= leave.hour < b:
            return None
        plug = self._plug_time(leave + out)
        latest = self._floor_step(min(plug + station.max_dwell, next_out - back))
        if latest - plug < self.clock.step:
            return None
        return {"origin": origin, "leave": leave, "plug": plug, "latest": latest, "out_time": out,
                "out_miles": out_mi, "back_time": back, "back_miles": back_mi, "routine": routine}

    def _floor_step(self, t: datetime) -> datetime:
        steps = (t - self.cfg.start) // self.clock.step
        return self.cfg.start + steps * self.clock.step

    def _plug_time(self, t: datetime) -> datetime:
        """First step start at or after t: when a car arriving at t can plug in."""
        floor = self._floor_step(t)
        return floor if floor == t else floor + self.clock.step

    def _book_visit(self, ev: EV, station_name: str, target_kwh: float, now: datetime) -> bool:
        station = self.public.get(station_name)
        if station is None or target_kwh <= _EPS:
            return False
        plan = self._visit_plan(ev, station, now)
        if plan is None:
            return False
        plug, latest = plan["plug"], plan["latest"]
        view = PlanningView(self, ev)
        steps = math.ceil(target_kwh / max(view.power_kw(station) * self.clock.step_hours, _EPS) - 1e-9)
        planned = min(latest, plug + max(1, steps) * self.clock.step)
        self.itinerary[ev.ev_id].visits.append(Visit(
            station, plan["leave"], target_kwh, latest, planned, origin=plan["origin"],
            out_time=plan["out_time"], out_miles=plan["out_miles"], back_time=plan["back_time"],
            back_miles=plan["back_miles"], routine_time=plan["routine"]))
        self._stats[ev.ev_id]["public_visits"] += 1
        if plan["origin"] is not Location.HOME:
            self._stats[ev.ev_id]["way_home_visits"] += 1
        return True

    # ------------------------------------------------------------ one step
    def _step(self) -> None:
        now = self.clock.now
        step_end = now + self.clock.step
        step_h = self.clock.step_hours
        today = now.date()
        self._days_seen.add(today)
        self._settle_public_fees(before=today)
        
        # daily home-charger fee (network + maintenance), once per calendar day
        for ev in self.evs:
            home = self.homes.get(ev.ev_id)
            if home is not None and home.fixed_cost_per_day > 0 and self._fixed_billed.get(ev.ev_id) != today:
                self._fixed_billed[ev.ev_id] = today
                ev.cost += home.fixed_cost_per_day
                self._stats[ev.ev_id]["home_fixed_cost"] += home.fixed_cost_per_day

        # start: strategies that decide once per step (MARL agents) decide now
        for ev in self.evs:
            if type(ev.strategy).begin_step is not Strategy.begin_step:
                ev.strategy.begin_step(ev, PlanningView(self, ev))

        # 0. public visits: leave the station when done; maybe head out to one
        for ev in self.evs:
            itin = self.itinerary[ev.ev_id]
            visit = itin.active_visit(now)
            if visit is not None and visit.depart is None and visit.arrive <= now:
                if visit.charged_kwh >= visit.target_kwh - 1e-6 or ev.is_done or now >= visit.latest_depart:
                    visit.depart = now
                    self._stats[ev.ev_id]["public_hours"] += visit.duration_hours
                elif now >= visit.planned_depart:
                    visit.planned_depart = min(visit.latest_depart, now + self.clock.step)
            elif visit is None and self.public and (itin.location_at(now) is Location.HOME
                                                    or self._heading_home(ev, now) is not None):
                req = ev.strategy.public_visit(ev, PlanningView(self, ev))
                if req is not None:
                    self._book_visit(ev, req[0], req[1], now)
            if now.hour == 0 and now.minute == 0:
                itin.prune(now - timedelta(days=1))

        # 1. leaving a site
        for ev in self.evs:
            loc = self._loc(ev, now)
            site = self._plugged.get(ev.ev_id)
            if site is not None and site.location is not loc:
                self._unplug(ev)
            if loc is not Location.WORK:
                self._parked.discard(ev.ev_id)
            if loc not in (Location.WORK, Location.PUBLIC):
                self._waiting.discard(ev.ev_id)

        # 2. work rules
        w = self.work
        for ev in self.evs:
            if self._plugged.get(ev.ev_id) is not w:
                continue
            idle = self._idle_since.get(ev.ev_id)
            used = self._work_plugged_day[ev.ev_id].get(today, 0.0)
            if ev.strategy.release_charger(ev, self._ctx(ev, w, now)):
                self._unplug(ev)
                self._parked.add(ev.ev_id)
                self._stats[ev.ev_id]["releases"] += 1
            elif w.move_window is not None and idle is not None and now >= idle + w.move_window:
                self._unplug(ev)
                self._parked.add(ev.ev_id)
                self._stats[ev.ev_id]["moves"] += 1
            elif w.daily_limit is not None and used >= w.daily_limit.total_seconds() / 3600 - _EPS:
                self._unplug(ev)
                self._parked.add(ev.ev_id)
                self._stats[ev.ev_id]["limit_moves"] += 1

        # 3. plug in
        for ev in self.evs:
            if ev.ev_id in self._plugged:
                continue
            loc = self._loc(ev, now)
            if loc is Location.HOME and ev.ev_id in self.homes:
                home = self.homes[ev.ev_id]
                home.station.plug_in(ev)
                self._plugged[ev.ev_id] = home
            elif loc is Location.PUBLIC:
                station = self.itinerary[ev.ev_id].active_visit(now).station
                if station.station.plug_in(ev) is not None:
                    self._plugged[ev.ev_id] = station
                    self._waiting.discard(ev.ev_id)
                else:
                    self._waiting.add(ev.ev_id)
            elif (loc is Location.WORK and w.station.num_chargers
                  and ev.ev_id not in self._parked and self._work_hours_left(ev, today) > _EPS):
                if ev.strategy.wants_charger(ev, self._ctx(ev, w, now)):
                    if w.station.plug_in(ev) is not None:
                        self._plugged[ev.ev_id] = w
                        self._waiting.discard(ev.ev_id)
                    else:
                        self._waiting.add(ev.ev_id)
                else:
                    self._waiting.discard(ev.ev_id)

        # 4. charge (sites with a grid cap, p_max_kw, share power proportionally)
        before = {ev.ev_id: (ev.soc, ev.cost) for ev in self.evs}
        eff = self.cfg.charging_efficiency

        # 4a. what each plugged-in car would take this step
        draws: list[_Draw] = []
        for ev in self.evs:
            site = self._plugged.get(ev.ev_id)
            if site is None:
                continue
            itin = self.itinerary[ev.ev_id]
            hours = step_h * itin.fraction_at(site.location, now, step_end)
            visit = itin.active_visit(now) if site.location is Location.PUBLIC else None
            if site is w:
                hours = min(hours, self._work_hours_left(ev, today))   # daily limit
                self._work_plugged_day[ev.ev_id][today] = (
                    self._work_plugged_day[ev.ev_id].get(today, 0.0) + hours)
                self._stats[ev.ev_id]["work_plugged_hours"] += hours
            ctx = self._ctx(ev, site, now)
            if ev.is_done:
                limit = 0.0
            elif visit is not None:
                limit = max(0.0, visit.target_kwh - visit.charged_kwh)
            else:
                limit = ev.strategy.charge_limit_kwh(ev, ctx)
            stored = min(ev.charge_capacity_kwh(site.charger_kw, site.kind, hours, eff), limit)
            draws.append(_Draw(ev, site, visit, ctx, stored))

        # 4b. sites over their grid cap share power
        self._apply_grid_caps(draws, step_h)

        # 4c. deliver the energy
        drawn: dict[str, float] = {}
        home_kw = work_kw = 0.0
        station_kw = defaultdict(float)
        for d in draws:
            ev, site, visit, ctx, stored = d.ev, d.site, d.visit, d.ctx, d.stored
            if stored <= _EPS:
                if site is w:
                    self._idle_since.setdefault(ev.ev_id, now)
                continue
            self._idle_since.pop(ev.ev_id, None)
            kwh = stored / eff
            ev.add_energy(stored)
            ev.energy_drawn_kwh += kwh
            ev.cost += kwh * ctx.price
            drawn[ev.ev_id] = kwh
            s = self._stats[ev.ev_id]
            s["on_peak_kwh" if ctx.is_on_peak else "off_peak_kwh"] += kwh
            if site is w:
                where = "work"
                work_kw += kwh / step_h
            elif visit is not None:
                where = "public"
                self._station_users[(site.name, today)].add(ev.ev_id)
                visit.charged_kwh += stored
                s[f"public_kwh_{site.public_kind}"] += kwh
                station_kw[site.name] += kwh / step_h
                self._station_revenue[site.name] += kwh * ctx.price
            else:
                where = "home"
                home_kw += kwh / step_h
            s[f"{where}_kwh"] += kwh
            s[f"{where}_cost"] += kwh * ctx.price
        # Work and public meters see every step, even with no load, so each bill's
        # prorated customer charge covers the whole run. Home bills aren't modelled:
        # the household pays them anyway; EV cost at home = kWh x pass-through price.
        w.meter.record(now, self.clock.step, work_kw * step_h, w.is_on_peak(now),
                       w.supply.price_at(now))
        for name, st in self.public.items():
            kw = station_kw.get(name, 0.0)
            st.meter.record(now, self.clock.step, kw * step_h, st.is_on_peak(now), st.supply.price_at(now))
            self._station_kwh[name] += kw * step_h
            self._station_peak[name] = max(self._station_peak[name], kw)
            self._station_plugged_hours[name] += len(st.station.active_sessions()) * step_h
        if home_kw > self._peak_home[0]:
            self._peak_home = (home_kw, now)
        self._peak_work = max(self._peak_work, work_kw)

        # recorder snapshot uses the state during the step, before driving
        if self.recorder is not None:
            self._record(now, drawn, before)

        # 5. drive
        buffer = self.cfg.soc_buffer
        for ev in self.evs:
            s = self._stats[ev.ev_id]
            itin = self.itinerary[ev.ev_id]
            if ev.soc < buffer - _EPS:
                s["hours_below_buffer"] += step_h
            if ev.ev_id in self._waiting:
                key = "public_waiting_hours" if self._loc(ev, now) is Location.PUBLIC else "work_waiting_hours"
                s[key] += step_h
            miles = itin.driving_miles(now, step_end)
            if miles > 0:
                ev.drive(miles)
                if itin.location_at(step_end) is not Location.DRIVING:   # trip ended
                    s["trips"] += 1
                    if ev.soc < buffer - _EPS:
                        s["trips_below_buffer"] += 1
            s["min_soc"] = min(s["min_soc"], ev.soc)

    def fixed_paid(self, ev_id: str) -> float:
        """Fixed fees (home charger, public station share) charged to this car so far."""
        s = self._stats[ev_id]
        return s["home_fixed_cost"] + s["public_fixed_cost"]

    def _work_hours_left(self, ev: EV, day: date) -> float:
        return PlanningView(self, ev).work_hours_left(day)

    def _apply_grid_caps(self, draws: list[_Draw], step_h: float) -> None:
        """Scale down the cars at any site whose total grid draw exceeds p_max_kw."""
        eff = self.cfg.charging_efficiency
        by_site: dict[str, list[_Draw]] = defaultdict(list)
        for d in draws:
            if d.site.p_max_kw is not None:
                by_site[d.site.name].append(d)
        for group in by_site.values():
            site = group[0].site
            requests = {d.ev.ev_id: d.stored / eff / step_h for d in group}   # grid-side kW
            total = sum(requests.values())
            granted = site.allocate_power(requests)
            if total > site.p_max_kw + _EPS:
                self._capped_hours[site.name] += step_h
                self._curtailed_kwh[site.name] += (total - site.p_max_kw) * step_h
            for d in group:
                asked = requests[d.ev.ev_id]
                if asked > _EPS:
                    d.stored *= granted[d.ev.ev_id] / asked

    def _settle_public_fees(self, before: Optional[date] = None) -> None:
        """Split each finished day's station fixed cost equally among that day's users.
        before=None settles everything (end of run)."""
        ev_by_id = {e.ev_id: e for e in self.evs}
        for key in sorted(k for k in self._station_users if before is None or k[1] < before):
            users = self._station_users.pop(key)
            fee = self.public[key[0]].fixed_cost_per_day
            if fee <= 0 or not users:
                continue
            share = fee / len(users)
            for ev_id in sorted(users):
                ev_by_id[ev_id].cost += share
                self._stats[ev_id]["public_fixed_cost"] += share
            self._fee_revenue[key[0]] += fee

    # ------------------------------------------------------------ recording
    def _state(self, ev: EV, now: datetime, drawn: dict[str, float]) -> EVState:
        loc = self._loc(ev, now)
        if ev.ev_id in drawn:
            return EVState.CHARGING
        if ev.ev_id in self._plugged:
            return EVState.IDLE
        if loc is Location.DRIVING:
            return EVState.DRIVING
        if loc in (Location.WORK, Location.PUBLIC, Location.ERRAND):
            return EVState.WAITING if ev.ev_id in self._waiting else EVState.PARKED
        return EVState.AWAY

    def _record(self, now: datetime, drawn: dict[str, float],
                before: Optional[dict[str, tuple[float, float]]] = None,
                closing: bool = False) -> None:
        """Snapshot of every car. SOC and cost are taken at the start of the step
        (`before`), like Simulation; the closing row has the final values."""
        if self.recorder is None or not self.evs:
            return
        step_h = self.clock.step_hours
        snaps = []
        for ev in self.evs:
            site = self._plugged.get(ev.ev_id)
            soc, cost = before[ev.ev_id] if before else (ev.soc, ev.cost)
            shared = site is not None and site.owner is None and not closing
            loc = self._loc(ev, now)
            where = site.name if site is not None else None
            if loc is Location.WORK:
                where = self.work.name
            elif loc is Location.PUBLIC:
                visit = self.itinerary[ev.ev_id].active_visit(now)
                where = visit.station.name if visit else where
            snaps.append(EVSnapshot(
                ev_id=ev.ev_id, state=self._state(ev, now, drawn),
                charger_id=site.station.charger_of(ev).charger_id if shared else None,
                soc=soc, power_kw=drawn.get(ev.ev_id, 0.0) / step_h, cost=cost,
                location=loc.value, site=where,
            ))
        try:
            prices = {"home": self._home_factory.utility.price_at(now),
                      "work": self.work.driver_price(now)}
            prices.update({name: st.driver_price(now) for name, st in self.public.items()})
            on_peak = self.work.is_on_peak(now)
            supply, utility = self.work.supply.price_at(now), self.work.utility.price_at(now)
        except KeyError:            # closing row past the end of the price data
            last = self.recorder.records[-1]
            prices, on_peak = dict(last.prices), last.on_peak
            supply, utility = last.supply_price, last.utility_price
        self.recorder.record(now, prices["work"], on_peak, snaps, supply, utility, prices=prices)

    # ------------------------------------------------------------ results
    def _collect(self, steps: int) -> CommuteResult:
        results = []
        for ev in self.evs:
            s = self._stats[ev.ev_id]
            results.append(CommuteEVResult(
                ev_id=ev.ev_id, home_charger=self.home_type[ev.ev_id],
                strategy=getattr(ev.strategy, "name", type(ev.strategy).__name__),
                start_soc=ev.start_soc, final_soc=ev.soc, min_soc=s["min_soc"],
                home_kwh=s["home_kwh"], work_kwh=s["work_kwh"],
                home_cost=s["home_cost"], work_cost=s["work_cost"],
                on_peak_kwh=s["on_peak_kwh"], off_peak_kwh=s["off_peak_kwh"],
                miles_driven=ev.miles_driven, energy_driven_kwh=ev.energy_driven_kwh,
                shortfall_kwh=ev.shortfall_kwh, trips=int(s["trips"]),
                trips_below_buffer=int(s["trips_below_buffer"]),
                hours_below_buffer=s["hours_below_buffer"],
                work_waiting_hours=s["work_waiting_hours"],
                work_plugged_hours=s["work_plugged_hours"],
                moves=int(s["moves"]), limit_moves=int(s["limit_moves"]),
                releases=int(s["releases"]),
                public_kwh=s["public_kwh"], public_cost=s["public_cost"],
                public_visits=int(s["public_visits"]), public_hours=s["public_hours"],
                way_home_visits=int(s["way_home_visits"]),
                public_waiting_hours=s["public_waiting_hours"],
                public_kwh_by_kind={k: s[f"public_kwh_{k}"] for k in ("L2", "DCFC")
                                    if s[f"public_kwh_{k}"] > 0},
                value_of_time=self.itinerary[ev.ev_id].driver.value_of_time_per_hour,
                public_fixed_cost=s["public_fixed_cost"],
                home_fixed_cost=s["home_fixed_cost"],
            ))
        names = sorted({r.strategy for r in results})
        prorate = self.cfg.prorate_fixed_charges
        hours = steps * self.clock.step_hours
        stations = [StationResult(name=n, kind=st.public_kind, price=st.flat_price,
                                  revenue=self._station_revenue[n], energy_kwh=self._station_kwh[n],
                                  peak_kw=self._station_peak[n], bills=st.meter.bills(st.rate, prorate),
                                  fixed_cost=st.fixed_cost_per_day * len(self._days_seen),
                                  fee_revenue=self._fee_revenue[n],
                                  num_chargers=st.station.num_chargers, charger_kw=st.charger_kw,
                                  hours=hours, plugged_hours=self._station_plugged_hours[n],
                                  capped_hours=self._capped_hours[n],
                                  curtailed_kwh=self._curtailed_kwh[n])
                    for n, st in self.public.items()]
        return CommuteResult(
            ev_results=results, config=self.cfg, steps_run=steps, ended_at=self.clock.now,
            timeline=list(self.recorder.records) if self.recorder else [],
            work_bills=self.work.meter.bills(self.work.rate, prorate),
            peak_home_kw=self._peak_home[0], peak_home_at=self._peak_home[1],
            peak_work_kw=self._peak_work, strategy=" + ".join(names), stations=stations,
            work_capped_hours=self._capped_hours["work"],
            work_curtailed_kwh=self._curtailed_kwh["work"],
            work_fixed_cost=self.work.fixed_cost_per_day * len(self._days_seen),
        )
        
