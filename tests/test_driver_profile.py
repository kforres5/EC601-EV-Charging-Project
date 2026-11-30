"""DriverProfile's value of time (assumption A7) and how the simulation uses it."""
import math
from datetime import datetime, time, timedelta

import pytest

from ev_charging.commute import CommuteSimulation, PlanningView
from ev_charging.config import CommuteConfig, WorkHubConfig, default_public_stations
from ev_charging.driver import DriverProfile
from ev_charging.ev import EV
from ev_charging.strategies import Greedy
from tests.helpers import SIMPLE_DRIVER

MON = datetime(2025, 7, 7)


def cfg(**kw) -> CommuteConfig:
    """Flat prices, no delivery, no work chargers, both public stations."""
    return CommuteConfig(start=MON, end=MON + timedelta(days=1), price_csv=None, include_delivery=False,
                         work=WorkHubConfig(num_chargers=0), public=default_public_stations(), **kw)


def sim_with(driver: DriverProfile, c: CommuteConfig, soc=0.3, strategy=None) -> CommuteSimulation:
    sim = CommuteSimulation(c, record=False)
    sim.add_driver(EV.from_vehicle("ev-1", c.vehicle, soc=soc, required_soc=0.8, driver=driver,
                                   strategy=strategy or Greedy()), "none")
    return sim


def test_default_is_the_fleet_value():
    assert DriverProfile().value_of_time_per_hour is None


@pytest.mark.parametrize("bad", [-1.0, math.inf, math.nan])
def test_bad_value_of_time_rejected(bad):
    with pytest.raises(ValueError):
        DriverProfile(value_of_time_per_hour=bad)


def test_time_cost():
    d = DriverProfile(value_of_time_per_hour=20.0)
    assert d.time_cost(1.5) == pytest.approx(30.0)
    assert DriverProfile().time_cost(2.0) == 0.0          # None counts as 0 on its own
    with pytest.raises(ValueError):
        d.time_cost(-1.0)


def test_own_value_beats_the_fleet_value():
    own = DriverProfile(work_start=time(9), work_end=time(17), commute_miles=15.0, commute_minutes=30,
                        value_of_time_per_hour=30.0)
    sim = sim_with(own, cfg(value_of_time=10.0))
    assert PlanningView(sim, sim.evs[0]).value_of_time == 30.0
    sim = sim_with(SIMPLE_DRIVER, cfg(value_of_time=10.0))           # no value of its own
    assert PlanningView(sim, sim.evs[0]).value_of_time == 10.0
    assert sim.itinerary["ev-1"].driver.value_of_time_per_hour == 10.0
    assert sim.evs[0].driver.value_of_time_per_hour is None        # the EV's own profile is untouched


def test_greedy_uses_the_drivers_own_value():
    """Time free: the cheaper Level 2 lot. The driver's time worth $19.40/h: DC fast."""
    def kinds(driver):
        sim = sim_with(driver, cfg())
        e = sim.run().ev_results[0]
        assert not e.missed_goal
        return set(e.public_kwh_by_kind), e
    assert kinds(SIMPLE_DRIVER)[0] == {"L2"}
    busy = DriverProfile(work_start=time(9), work_end=time(17), commute_miles=15.0, commute_minutes=30,
                         value_of_time_per_hour=19.4)
    used, e = kinds(busy)
    assert used == {"DCFC"}
    assert e.time_cost == pytest.approx(e.public_hours * 19.4)
