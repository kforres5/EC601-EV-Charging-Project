"""Strategy interface. The independent MARL agents, the centralized controller and
greedy each implement it; the simulations never special-case them.

Two simulations use strategies:
  - Simulation (one hub) calls decide(): charge this step or wait.
  - CommuteSimulation (home + work + public) calls wants_charger() when the car
    is at work without a charger, charge_limit_kwh() every step it is plugged in
    at home or work, public_visit() while the car is at home (go to a public
    station now?), and release_charger() while it holds a work charger (unplug
    now?). The first two default to decide(), so a decide()-only strategy works
    in both simulations; public_visit() and release_charger() default to never.
    It also calls begin_step() for every car at the start of each step, before
    anything moves: a strategy that makes one decision per car per step (the
    MARL agents, strategies/marl.py) decides there. Default: nothing.
"""
from __future__ import annotations

import math
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from ..sites import Site


@dataclass(frozen=True)
class ChargeContext:
    """What a driver can see when deciding, in CommuteSimulation."""
    now: datetime
    step: timedelta
    site: Optional["Site"]  # the site the car is at (home charger, work hub, public station)
    price: float            # $/kWh the driver pays there this step
    is_on_peak: bool
    view: Any = None        # PlanningView (commute.py): schedule, prices ahead, work limits


class Strategy(ABC):
    name = "strategy"

    @abstractmethod
    def decide(self, ev, now: datetime, price: float, is_on_peak: bool) -> bool:
        """True = charge during this timestep, False = wait."""

    def begin_step(self, ev, view) -> None:
        """Start of a CommuteSimulation step, before any car moves, unplugs or
        charges. `view` is the car's PlanningView. Default: nothing to do."""

    def wants_charger(self, ev, ctx: ChargeContext) -> bool:
        """At work without a charger: plug in now if one is free?"""
        return not ev.is_done and self.decide(ev, ctx.now, ctx.price, ctx.is_on_peak)

    def charge_limit_kwh(self, ev, ctx: ChargeContext) -> float:
        """Plugged in: most battery-side kWh to add this step (0 = wait, inf = as
        much as the charger and car allow, up to the car's required_soc)."""
        return math.inf if self.decide(ev, ctx.now, ctx.price, ctx.is_on_peak) else 0.0

    def public_visit(self, ev, view) -> Optional[tuple[str, float]]:
        """At home, or about to head home from work or a trip (view.heading_home_now:
        a stop on the way home): go to a public station now? Return (station name, battery-side kWh
        to add) or None. `view` is a PlanningView (commute.py)."""
        return None

    def release_charger(self, ev, ctx: ChargeContext) -> bool:
        """Holding a work charger: unplug now and free it for someone else? The car
        then parks for the rest of the day, like the move-your-car rule. Default:
        never (cars stay until the move-your-car rule or the daily limit moves them)."""
        return False


class AlwaysCharge(Strategy):
    """Uncontrolled charging: plug in whenever possible and charge at full power
    until required_soc. Public charging: if home charging before the next trip
    can't cover the next 24 hours of driving plus the buffer, go to the fastest
    station that fits (DC fast first) and fill up to required_soc, from home or
    on the way home from work or a trip, whichever comes first."""
    name = "always-charge"

    def decide(self, ev, now, price, is_on_peak) -> bool:
        return True

    def public_visit(self, ev, view):
        if not view.public_stations:
            return None
        now = view.now
        have = ev.soc * ev.battery_kwh
        if view.home is not None:   # home charging it will get before leaving again
            have += view.power_kw(view.home) * view.home_hours_ahead()
        need = view.drive_kwh(now, view.lookahead_from + timedelta(hours=24)) + view.buffer_kwh
        if have >= need:
            return None
        fastest = sorted(view.public_stations, key=lambda st: -view.power_kw(st))
        for st in fastest:
            if view.visit_window(st) is not None:
                return st.name, max(0.0, view.cap_kwh - ev.soc * ev.battery_kwh)
        return None
