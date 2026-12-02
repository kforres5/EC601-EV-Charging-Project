"""What one driver's agent sees, and what it can do.

Observation: a fixed list of numbers built only from the car's own PlanningView
(commute.py): its battery, where it is, its schedule, its own chargers, posted
prices (on-peak one day ahead) and what a driver can see about chargers (free
work chargers while standing in the lot; public stations' live availability,
as station apps show). Nothing about other drivers. See OBS_NAMES.

Actions (one per car per 15-minute step):
    0 WAIT        do nothing (at work: don't use a charger)
    1 CHARGE      at home: charge at full power this step
                  at work: use a work charger (plug in, or queue if none is free)
    2 L2_TOPUP    drive to the public Level 2 lot now and add a top-up
    3 L2_FILL     drive to the public Level 2 lot now and fill to the max SOC
    4 DC_TOPUP    same, at the DC fast station
    5 DC_FILL
"Where" is the site, "when" is the step the agent picks, "how much" is how many
steps it charges (home, work) or the top-up / fill choice (public).
A top-up is the driving ahead for `topup_hours` (48 h) + whatever is missing
below the buffer + the trip to the station and back, at least `min_visit_kwh`.

The action mask says which actions are possible right now (e.g. CHARGE needs a
charger where the car is; a station trip needs the car at home, inside visiting
hours, with time to get back before the next commute).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

import numpy as np

from ..driver import Location

WAIT, CHARGE, L2_TOPUP, L2_FILL, DC_TOPUP, DC_FILL = range(6)
ACTION_NAMES = ("wait", "charge", "l2-topup", "l2-fill", "dc-topup", "dc-fill")
N_ACTIONS = len(ACTION_NAMES)
_KINDS = (("L2", "l2", L2_TOPUP, L2_FILL), ("DCFC", "dc", DC_TOPUP, DC_FILL))

OBS_NAMES = (
    # battery and the driving ahead (kWh values are divided by KWH_SCALE)
    "soc", "above_buffer", "room", "below_buffer", "need_24h", "need_48h", "goal_gap",
    # where the car is and what it has
    "at_home", "at_work", "driving", "at_public",
    "home_kw", "holding_work_charger", "waiting", "work_hours_left", "work_charger_free",
    "work_queue",      # other cars waiting for a work charger (only with Observer.show_queue)
    # time and schedule
    "time_sin", "time_cos", "works_today", "works_tomorrow", "hours_to_leave",
    # prices ($/kWh values are divided by PRICE_SCALE)
    "on_peak", "price_here", "home_price", "home_min_24h", "work_price", "ref_price",
    # charging here, this step
    "can_add", "price_gap_here", "overpay_step", "goal_fix", "buffer_fix", "cheaper_later", "urgency",
    # public stations: can go now, price, kWh and extra cost of a top-up / fill (extra dollars over the
    # reference price, plus the driver's time for the trip), kWh of the goal gap it fixes
    "l2_ok", "l2_price", "l2_top_kwh", "l2_fill_kwh", "l2_top_overpay", "l2_fill_overpay",
    "l2_top_fix", "l2_fill_fix",
    "dc_ok", "dc_price", "dc_top_kwh", "dc_fill_kwh", "dc_top_overpay", "dc_fill_overpay",
    "dc_top_fix", "dc_fill_fix",
)
OBS_SIZE = len(OBS_NAMES)
KWH_SCALE = 20.0        # kWh features: 20 kWh -> 1.0
PRICE_SCALE = 0.5       # price features: $0.50/kWh -> 1.0
MONEY_SCALE = 5.0       # dollar features: $5 -> 1.0
QUEUE_SCALE = 4.0       # work_queue: 4 cars waiting -> 1.0


@dataclass
class Observation:
    vector: np.ndarray                  # OBS_SIZE floats, in OBS_NAMES order
    mask: np.ndarray                    # N_ACTIONS bools: which actions are possible
    gap_kwh: float                      # kWh short of the goal: buffer + next 24 h of driving
    below_buffer_kwh: float
    ref_price: float                    # cheapest price this driver can regularly get, $/kWh
    on_visit: bool                      # on a public charging trip right now
    value_of_time: float = 0.0          # this driver's $/hour on public trips (A7)
    visits: dict = field(default_factory=dict)    # action -> (station name, kWh to add)

    def named(self) -> dict[str, float]:
        return dict(zip(OBS_NAMES, (float(x) for x in self.vector)))

    @property
    def has_choice(self) -> bool:
        return int(self.mask.sum()) > 1


@dataclass
class Observer:
    """Builds a driver's Observation from its PlanningView. Settings are saved
    with trained agents, so they see the same numbers when deployed."""
    goal_hours: float = 24.0        # charge goal looks this far ahead (A8: next day's driving)
    topup_hours: float = 48.0       # a public top-up covers this much driving
    min_visit_kwh: float = 5.0      # smallest public charging trip worth making
    show_queue: bool = False        # see how many other cars wait for a work charger (ablation)

    def __post_init__(self) -> None:
        self._prices: dict = {}     # (price schedule, flat price, time) -> next 24 hourly prices

    # ------------------------------------------------------------ prices
    def _ahead(self, view, site) -> list[float]:
        """The site's driver price for each of the next 24 hours, as posted now
        (PlanningView.price_forecast). Shared by every car on the same schedule."""
        key = (id(site.utility), site.flat_price, view.now)
        got = self._prices.get(key)
        if got is None:
            if len(self._prices) > 64:
                self._prices.clear()
            got = [view.price_forecast(site, view.now + timedelta(hours=h)) for h in range(24)]
            self._prices[key] = got
        return got

    def reference_price(self, view) -> float:
        """Cheapest price this driver can regularly get: the lowest home price in
        the next 24 hours (if they have a home charger) or the work price (if work
        has chargers); with neither, the cheapest public station."""
        options = []
        if view.home is not None:
            options.append(min(self._ahead(view, view.home)))
        if view.work.station.num_chargers:
            options.append(min(self._ahead(view, view.work)))
        if not options:
            options = [st.flat_price for st in view.public_stations]
        return min(options) if options else 0.0

    # ------------------------------------------------------------ observation
    def observe(self, ev, view) -> Observation:
        now, itin, step_h = view.now, view.itinerary, view.step_hours
        batt = ev.battery_kwh
        e = ev.soc * batt
        room = max(0.0, view.cap_kwh - e)
        below = max(0.0, view.buffer_kwh - e)
        need24 = view.drive_kwh(now, now + timedelta(hours=self.goal_hours))
        need48 = view.drive_kwh(now, now + timedelta(hours=self.topup_hours))
        gap = max(0.0, view.buffer_kwh + need24 - e)
        loc = itin.location_at(now)
        home, work = view.home, view.work
        work_has = work.station.num_chargers > 0
        ref = self.reference_price(view)
        visit = itin.active_visit(now)
        f = dict.fromkeys(OBS_NAMES, 0.0)
        mask = np.zeros(N_ACTIONS, dtype=bool)
        mask[WAIT] = True

        f.update(soc=ev.soc, above_buffer=(e - view.buffer_kwh) / batt, room=room / batt,
                 below_buffer=below / KWH_SCALE, need_24h=need24 / KWH_SCALE,
                 need_48h=need48 / KWH_SCALE / 2, goal_gap=gap / KWH_SCALE,
                 at_home=float(loc is Location.HOME), at_work=float(loc is Location.WORK),
                 driving=float(loc is Location.DRIVING), at_public=float(loc is Location.PUBLIC),
                 home_kw=(view.power_kw(home) / 7.2 if home is not None else 0.0),
                 waiting=float(view.is_waiting), ref_price=ref / PRICE_SCALE)
        hour = now.hour + now.minute / 60
        f.update(time_sin=math.sin(2 * math.pi * hour / 24), time_cos=math.cos(2 * math.pi * hour / 24),
                 works_today=float(itin.works_on(now.date())),
                 works_tomorrow=float(itin.works_on(now.date() + timedelta(days=1))))

        # prices
        if home is not None:
            ahead = self._ahead(view, home)
            f.update(home_price=ahead[0] / PRICE_SCALE, home_min_24h=min(ahead) / PRICE_SCALE)
        if work_has:
            f["work_price"] = self._ahead(view, work)[0] / PRICE_SCALE
        f["on_peak"] = float((home or work).is_on_peak(now))

        # work charger state
        holding = view.plugged_site is work
        hours_left = view.work_hours_left(now.date()) if work_has else 0.0
        limit = work.daily_limit.total_seconds() / 3600 if work.daily_limit is not None else None
        f.update(holding_work_charger=float(holding),
                 work_hours_left=(min(1.0, hours_left / limit) if limit else float(hours_left > 0)))
        free = view.free_chargers(work) if work_has else None
        f["work_charger_free"] = float(bool(free))
        if self.show_queue and loc is Location.WORK and work_has:
            f["work_queue"] = min(1.0, view.cars_waiting(work) / QUEUE_SCALE)

        # the charger where the car is now
        here = power = None
        leave_h = 0.0
        if loc is Location.HOME:
            leave_h = (itin.next_home_departure(now) - now).total_seconds() / 3600
            if home is not None:
                here, power = home, view.power_kw(home)
        elif loc is Location.WORK:
            leave_h = (datetime.combine(now.date(), itin.driver.work_end) - now).total_seconds() / 3600
            if work_has and hours_left > 1e-9:
                here, power = work, view.power_kw(work)
        f["hours_to_leave"] = min(3.0, max(0.0, leave_h) / 24)
        if here is not None and not ev.is_done:
            mask[CHARGE] = True
            prices = self._ahead(view, here)
            price = prices[0]
            reachable = holding or here is not work or bool(free)
            can = min(power * step_h, room) if reachable else 0.0
            stay = max(1, min(24, math.ceil(leave_h))) if leave_h > 0 else 1
            f.update(price_here=price / PRICE_SCALE, can_add=can / 2.0,
                     price_gap_here=(price - ref) / PRICE_SCALE,
                     overpay_step=(price - ref) * can / view.efficiency,
                     goal_fix=min(can, gap) / 2.0, buffer_fix=min(can, below) / 2.0,
                     cheaper_later=(price - min(prices[:stay])) / PRICE_SCALE,
                     urgency=min(1.0, gap / max(power * max(leave_h, step_h), 1e-9)))

        # public stations (from home, or a stop on the way home from work or a trip; inside
        # visiting hours, with time to get back)
        visits: dict = {}
        from_here = loc is Location.HOME or view.heading_home_now
        if from_here and visit is None and view.public_stations and room > 1e-9:
            for kind, tag, a_top, a_fill in _KINDS:
                stations = [st for st in view.public_stations if st.public_kind == kind]
                if not stations:
                    continue
                st = min(stations, key=lambda s: s.flat_price)
                f[f"{tag}_price"] = st.flat_price / PRICE_SCALE
                window = view.visit_window(st)
                if window is None:
                    continue
                arrive, latest = window
                trip_h, trip_miles = view.visit_trip(st)
                one_way = trip_miles * ev.kwh_per_mile / 2
                deliverable = view.power_kw(st) * (latest - arrive).total_seconds() / 3600
                fill = min(room + one_way, deliverable)
                top = min(fill, max(self.min_visit_kwh, need48 + below + 2 * one_way))
                if fill < self.min_visit_kwh:
                    continue
                extra = (st.flat_price - ref) / view.efficiency
                def trip_cost(kwh):     # extra dollars over the reference price + the driver's time
                    hours = trip_h + kwh / max(view.power_kw(st), 1e-9)
                    return extra * kwh + view.value_of_time * hours

                f.update({f"{tag}_ok": 1.0, f"{tag}_fill_kwh": fill / KWH_SCALE,
                          f"{tag}_fill_overpay": trip_cost(fill) / MONEY_SCALE,
                          f"{tag}_fill_fix": min(fill, gap + 2 * one_way) / KWH_SCALE})
                mask[a_fill] = True
                visits[a_fill] = (st.name, fill)
                if top < fill - 0.5:
                    f.update({f"{tag}_top_kwh": top / KWH_SCALE,
                              f"{tag}_top_overpay": trip_cost(top) / MONEY_SCALE,
                              f"{tag}_top_fix": min(top, gap + 2 * one_way) / KWH_SCALE})
                    mask[a_top] = True
                    visits[a_top] = (st.name, top)
        else:
            for kind, tag, _, _ in _KINDS:
                stations = [st for st in view.public_stations if st.public_kind == kind]
                if stations:
                    f[f"{tag}_price"] = min(st.flat_price for st in stations) / PRICE_SCALE

        return Observation(vector=np.fromiter(f.values(), dtype=np.float32, count=OBS_SIZE),
                           mask=mask, gap_kwh=gap, below_buffer_kwh=below, ref_price=ref,
                           on_visit=visit is not None, visits=visits,
                           value_of_time=view.value_of_time)
