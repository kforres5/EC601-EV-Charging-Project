"""Itinerary: hours on public charging visits and what that time is worth."""
from datetime import datetime, timedelta

import pytest

from ev_charging.config import CommuteConfig, PublicStationConfig
from ev_charging.driver import DriverProfile
from ev_charging.itinerary import Itinerary, Visit
from ev_charging.sites import build_public_site
from tests.helpers import SIMPLE_DRIVER

MON = datetime(2025, 7, 7)
STATION = build_public_site(CommuteConfig(start=MON, end=MON + timedelta(days=1), price_csv=None),
                            PublicStationConfig(detour_minutes=15))


def visit(leave_hour: float, stay_hours: float) -> Visit:
    leave = MON + timedelta(hours=leave_hour)
    depart = leave + STATION.detour + timedelta(hours=stay_hours)
    return Visit(station=STATION, leave=leave, target_kwh=10.0, latest_depart=depart, planned_depart=depart)


def test_duration_includes_both_detours():
    v = visit(18, 2.0)
    assert v.duration_hours == pytest.approx(2.5)
    v.depart = v.arrive + timedelta(hours=1)       # left the station early
    assert v.duration_hours == pytest.approx(1.5)


def test_visit_hours_inside_a_window():
    itin = Itinerary(SIMPLE_DRIVER)
    itin.visits += [visit(18, 2.0), visit(24 + 19, 1.0)]       # Mon 18:00-20:30, Tue 19:00-20:30
    assert itin.visit_hours(MON, MON + timedelta(days=2)) == pytest.approx(4.0)
    assert itin.visit_hours(MON, MON + timedelta(hours=19)) == pytest.approx(1.0)   # cut at 19:00
    assert itin.visit_hours(MON, MON + timedelta(hours=12)) == 0.0


def test_visit_time_cost():
    itin = Itinerary(DriverProfile(value_of_time_per_hour=20.0))
    itin.visits.append(visit(18, 2.0))
    assert itin.visit_time_cost(MON, MON + timedelta(days=1)) == pytest.approx(50.0)
    assert Itinerary(SIMPLE_DRIVER).visit_time_cost(MON, MON + timedelta(days=1)) == 0.0
