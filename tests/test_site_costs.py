"""Fixed fees (network + maintenance), grid caps, price modes and peak windows."""
from datetime import date, datetime, timedelta

import pytest

from ev_charging.commute import CommuteSimulation
from ev_charging.config import (CommuteConfig, HomeChargingConfig, PeakWindow, PublicStationConfig,
                                WorkHubConfig, standard_holidays)
from ev_charging.ev import EV
from ev_charging.pricing import EversourcePriceSchedule, FixedBlockPriceSchedule
from ev_charging.sites import build_work_site
from ev_charging.strategies import AlwaysCharge
from ev_charging.paths import EVERSOURCE_CSV
from tests.helpers import SIMPLE_DRIVER

MON = datetime(2025, 7, 7)
L2_FEE_PER_DAY = 850.0 / 365


def cfg(days=2, **kw) -> CommuteConfig:
    kw.setdefault("work", WorkHubConfig(num_chargers=0))
    kw.setdefault("public", ())
    return CommuteConfig(start=MON, end=MON + timedelta(days=days), price_csv=None,
                         include_delivery=False, **kw)


def run(c, homes, soc=0.3):
    sim = CommuteSimulation(c, record=False)
    for i, home in enumerate(homes, 1):
        sim.add_driver(EV.from_vehicle(f"ev-{i}", c.vehicle, soc=soc, required_soc=0.8,
                                       driver=SIMPLE_DRIVER, strategy=AlwaysCharge()), home)
    return sim.run()


def test_home_l2_fee_once_a_day():
    r = run(cfg(days=3), ["L2", "L1"])
    l2, l1 = r.ev_results
    assert l2.home_fixed_cost == pytest.approx(3 * L2_FEE_PER_DAY)
    assert l1.home_fixed_cost == 0.0
    assert l2.cost == pytest.approx(l2.energy_cost + l2.fixed_cost)
    assert l2.avg_price_per_kwh == pytest.approx(l2.energy_cost / l2.energy_kwh)   # fees left out
    assert r.total_cost == pytest.approx(r.energy_cost + 3 * L2_FEE_PER_DAY)
    assert r.price_per_kwh == pytest.approx(r.energy_cost / r.energy_kwh)


def test_public_station_fee_is_split_among_the_days_users():
    lot = PublicStationConfig(name="lot", num_chargers=2)
    fee = 2 * 850.0 / 365
    r = run(cfg(days=2, public=(lot,)), ["none", "none"], soc=0.25)
    st = r.stations[0]
    shares = [e.public_fixed_cost for e in r.ev_results]
    assert all(e.public_kwh > 0 for e in r.ev_results)
    assert sum(shares) == pytest.approx(st.fee_revenue)
    assert st.fee_revenue > 0 and (st.fee_revenue / fee) == pytest.approx(round(st.fee_revenue / fee))
    assert st.fixed_cost == pytest.approx(2 * fee)                  # the station owes it every day
    assert st.margin == pytest.approx(st.revenue + st.fee_revenue - st.site_cost)
    assert 0 < st.utilization <= 1


def test_work_grid_cap_shares_power():
    capped = WorkHubConfig(num_chargers=3, p_max_kw=7.2, daily_limit_hours=None, driver_price_per_kwh=0.05)
    r = run(cfg(days=1, work=capped), ["none", "none", "none"], soc=0.3)
    assert r.peak_work_kw <= 7.2 + 1e-6
    assert r.work_capped_hours > 0 and r.work_curtailed_kwh > 0
    free = run(cfg(days=1, work=WorkHubConfig(num_chargers=3, daily_limit_hours=None,
                                               driver_price_per_kwh=0.05)), ["none"] * 3, soc=0.3)
    assert free.peak_work_kw > 7.2


def test_allocate_power_is_proportional():
    site = build_work_site(cfg(work=WorkHubConfig(num_chargers=3, p_max_kw=10.0)))
    assert site.allocate_power({"a": 4.0, "b": 4.0}) == {"a": 4.0, "b": 4.0}
    got = site.allocate_power({"a": 10.0, "b": 5.0})
    assert got["a"] == pytest.approx(20 / 3) and got["b"] == pytest.approx(10 / 3)
    assert site.fixed_cost_per_day == pytest.approx(3 * 850.0 / 365)


def test_fixed_tou_holds_prices_for_six_months():
    base = EversourcePriceSchedule(EVERSOURCE_CSV, "residential", PeakWindow())
    fixed = FixedBlockPriceSchedule(base)
    assert fixed.rates_for(date(2025, 2, 3)) == fixed.rates_for(date(2025, 5, 20))
    assert fixed.rates_for(date(2025, 2, 3)) != fixed.rates_for(date(2025, 8, 4))
    with pytest.raises(ValueError):
        FixedBlockPriceSchedule(base, months=5)
    with pytest.raises(ValueError):
        HomeChargingConfig(price_mode="hourly")


def test_peak_overrides_and_holidays():
    late = PeakWindow(start_hour=16, end_hour=21)
    c = cfg(peak_overrides=(("large_commercial", late),))
    assert c.peak_for("large_commercial") == late
    assert c.peak_for("residential") == c.peak
    days = standard_holidays([2026, 2022])
    assert date(2026, 11, 26) in days                       # Thanksgiving
    assert date(2026, 5, 25) in days                        # Memorial Day
    assert date(2022, 12, 26) in days                       # Christmas on a Sunday -> Monday
    with_holidays = PeakWindow(holidays=days)
    assert not with_holidays.is_on_peak(datetime(2026, 11, 26, 14))
    assert PeakWindow().is_on_peak(datetime(2026, 11, 26, 14))


def test_region_sets_the_no_home_share():
    assert HomeChargingConfig().no_home_share == 0.10
    with pytest.raises(ValueError):
        HomeChargingConfig(region="mars")
