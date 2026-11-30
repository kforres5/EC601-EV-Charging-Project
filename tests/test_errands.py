"""Errands and weekend trips from NHTS 2022 (errands.py, DriverProfile.errands)."""
import unittest
from datetime import date, datetime, timedelta

from ev_charging.driver import DriverProfile, Location
from ev_charging.errands import ErrandModel, ErrandPool, errand_models, load_errand_pool
from tests.helpers import SIMPLE_DRIVER

SAT = date(2025, 7, 12)
MON = date(2025, 7, 7)


def fixed_pool(saturday=(), sunday=(), evening=()) -> ErrandPool:
    """A pool with exactly one day per type, so every draw is known."""
    days = {"weekday_evening": (tuple(evening),), "saturday": (tuple(saturday),),
            "sunday": (tuple(sunday),)}
    return ErrandPool(days=days, cum_weights={k: [1.0] for k in days})


class TestErrandPool(unittest.TestCase):
    def test_real_pool_has_every_day_type(self):
        us, ne = load_errand_pool(), load_errand_pool("new-england")
        self.assertGreater(len(us), len(ne) > 0)
        for pool in (us, ne):
            self.assertTrue(all(pool.days[k] for k in ("weekday_evening", "saturday", "sunday")))
        # most weekday evenings have no car trips, about half of weekend days have some
        rng_share = lambda k: sum(1 for d in us.days[k] if d) / len(us.days[k])
        self.assertLess(rng_share("weekday_evening"), 0.3)
        self.assertGreater(rng_share("saturday"), 0.3)

    def test_draws_repeatable_and_differ_by_driver(self):
        a, b = errand_models(2, seed=7), errand_models(2, seed=7)
        self.assertEqual([m.seed for m in a], [m.seed for m in b])
        days = [SAT + timedelta(days=7 * i) for i in range(20)]
        self.assertEqual([a[0].tours_on(d, False) for d in days], [b[0].tours_on(d, False) for d in days])
        self.assertNotEqual([a[0].tours_on(d, False) for d in days], [a[1].tours_on(d, False) for d in days])


class TestErrandDays(unittest.TestCase):
    def test_saturday_trip(self):
        # leave 10:00, away 90 min, 30 min driving, 12 miles
        p = DriverProfile(errands=ErrandModel(fixed_pool(saturday=[(600, 90, 30, 12.0)]), 0))
        at = lambda h, m: p.location_at(datetime.combine(SAT, datetime.min.time()) + timedelta(hours=h, minutes=m))
        self.assertEqual([at(9, 59), at(10, 5), at(10, 30), at(11, 20), at(11, 40)],
                         [Location.HOME, Location.DRIVING, Location.ERRAND, Location.DRIVING, Location.HOME])
        self.assertAlmostEqual(p.daily_miles(SAT), 12.0)
        start = datetime.combine(SAT, datetime.min.time())
        self.assertAlmostEqual(p.driving_miles(start, start + timedelta(days=1)), 12.0)
        self.assertAlmostEqual(p.fraction_at(Location.ERRAND, start, start + timedelta(days=1)), 1 / 24)

    def test_weekday_evening_starts_after_getting_home(self):
        # SIMPLE_DRIVER is home at 17:30; the tour leaves 60 min later
        p = DriverProfile(**{**SIMPLE_DRIVER.__dict__, "errands":
                             ErrandModel(fixed_pool(evening=[(60, 60, 20, 8.0)]), 0)})
        t = datetime.combine(MON, datetime.min.time())
        self.assertIs(p.location_at(t + timedelta(hours=18)), Location.HOME)
        self.assertIs(p.location_at(t + timedelta(hours=18, minutes=35)), Location.DRIVING)
        self.assertIs(p.location_at(t + timedelta(hours=19)), Location.ERRAND)
        self.assertIs(p.location_at(t + timedelta(hours=19, minutes=25)), Location.DRIVING)
        self.assertAlmostEqual(p.daily_miles(MON), 2 * SIMPLE_DRIVER.commute_miles + 8.0)

    def test_tours_that_do_not_fit_are_skipped(self):
        # starts before the driver is home from work, or runs past midnight
        p = DriverProfile(**{**SIMPLE_DRIVER.__dict__, "errands":
                             ErrandModel(fixed_pool(evening=[(-60, 30, 10, 3.0)], saturday=[(1400, 90, 20, 5.0)]), 0)})
        self.assertAlmostEqual(p.daily_miles(MON), 2 * SIMPLE_DRIVER.commute_miles)
        self.assertAlmostEqual(p.daily_miles(SAT), 0.0)

    def test_no_errands_is_the_old_routine(self):
        self.assertEqual(DriverProfile().daily_miles(SAT), 0.0)
        segs = DriverProfile().segments(MON)
        self.assertEqual([loc for *_, loc in segs],
                         [Location.HOME, Location.DRIVING, Location.WORK, Location.DRIVING, Location.HOME])


class TestErrandsInSimulation(unittest.TestCase):
    def test_car_away_on_errand_cannot_charge_at_home(self):
        from ev_charging.commute import CommuteSimulation
        from ev_charging.config import CommuteConfig, WorkHubConfig
        from ev_charging.ev import EV
        from ev_charging.strategies import AlwaysCharge
        sat = datetime.combine(SAT, datetime.min.time())
        p = DriverProfile(errands=ErrandModel(fixed_pool(saturday=[(600, 240, 30, 12.0)]), 0))
        c = CommuteConfig(start=sat, end=sat + timedelta(days=1), price_csv=None, include_delivery=False,
                          work=WorkHubConfig(num_chargers=0), public=())
        sim = CommuteSimulation(c, record=True)
        sim.add_driver(EV.from_vehicle("ev-1", c.vehicle, soc=0.3, required_soc=0.8, driver=p,
                                       strategy=AlwaysCharge()), "L1")
        r = sim.run()
        away = [x for x in r.timeline if sat + timedelta(hours=10, minutes=30) <= x.time < sat + timedelta(hours=13)]
        self.assertTrue(away)
        self.assertTrue(all(x.load_kw_at("home") == 0 for x in away))
        self.assertEqual({x.snapshot("ev-1").location for x in away}, {"errand"})
        self.assertAlmostEqual(r.ev_results[0].miles_driven, 12.0, places=6)


class TestErrandCheckpoint(unittest.TestCase):
    def test_profile_round_trip_keeps_errands(self):
        from ev_charging.marl.training import _profile, _profile_dict
        m = errand_models(1, seed=3, region="new-england")[0]
        p = DriverProfile(errands=m)
        q = _profile(_profile_dict(p))
        self.assertEqual(q.errands.seed, m.seed)
        self.assertEqual(q.errands.pool.region, "new-england")
        days = [SAT + timedelta(days=i) for i in range(14)]
        self.assertEqual([p.daily_miles(d) for d in days], [q.daily_miles(d) for d in days])
        self.assertIsNone(_profile(_profile_dict(DriverProfile())).errands)


if __name__ == "__main__":
    unittest.main()
