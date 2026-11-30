"""Stops at a public station on the way home from work (Visit origin WORK)."""
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace

from ev_charging.driver import DriverProfile, Location
from ev_charging.itinerary import Itinerary, Visit
from ev_charging.strategies import AlwaysCharge, Greedy
from tests.helpers import SIMPLE_DRIVER
from tests.test_commute import DC_FAST, L2_LOT, MON, NO_WORK, cfg, run


class TestWayHomeVisit(unittest.TestCase):
    def setUp(self):
        # SIMPLE_DRIVER: work 9:00-17:00, 15 mi / 30 min each way. The stop adds 2 min / 0.2 mi.
        st = SimpleNamespace(detour=timedelta(minutes=10), detour_miles=3.0)
        self.it = Itinerary(SIMPLE_DRIVER)
        leave = MON.replace(hour=17)
        self.v = Visit(st, leave, 10.0, leave + timedelta(hours=1), leave + timedelta(minutes=45),
                       origin=Location.WORK, out_time=timedelta(minutes=1), out_miles=0.1,
                       back_time=timedelta(minutes=31), back_miles=15.1,
                       routine_time=timedelta(minutes=30))
        self.it.visits.append(self.v)

    def test_pieces_replace_the_evening_commute(self):
        at = lambda h, m: self.it.location_at(MON.replace(hour=h, minute=m))
        self.assertEqual([at(16, 59), at(17, 0), at(17, 20), at(17, 50), at(18, 20)],
                         [Location.WORK, Location.DRIVING, Location.PUBLIC, Location.DRIVING, Location.HOME])
        self.assertEqual(self.v.back, MON.replace(hour=18, minute=16))
        # the day's driving: morning commute + the way home with the stop
        self.assertAlmostEqual(self.it.driving_miles(MON, MON + timedelta(days=1)), 15 + 0.1 + 15.1)

    def test_time_counts_only_the_extra(self):
        # out 1 min + stay 44 min + back 31 min - the 30 min commute it had anyway
        self.assertAlmostEqual(self.v.duration_hours, 46 / 60)
        self.assertAlmostEqual(self.it.visit_hours(MON, MON + timedelta(days=1)), 46 / 60)
        # the routine's arrival (what booking plans against) is unchanged
        self.assertEqual(self.it.arrive_home(MON.date()), MON.replace(hour=17, minute=30))


class TestWayHomeInSimulation(unittest.TestCase):
    def _visits(self, strategy, driver, days=3, soc=0.3, home="none"):
        c = cfg(days=days, work=NO_WORK, public=(L2_LOT, DC_FAST))
        seen = []
        sim, r = None, None
        from ev_charging.commute import CommuteSimulation
        orig = CommuteSimulation._book_visit

        def book(self_, ev, name, kwh, now):
            ok = orig(self_, ev, name, kwh, now)
            if ok:
                seen.append(self_.itinerary[ev.ev_id].visits[-1])
            return ok
        CommuteSimulation._book_visit = book
        try:
            sim, r = run(c, [(home, driver)], strategy, soc=soc)
        finally:
            CommuteSimulation._book_visit = orig
        return r.ev_results[0], seen

    def test_always_charge_stops_on_the_way_home(self):
        e, visits = self._visits(AlwaysCharge, DriverProfile())
        self.assertGreaterEqual(e.way_home_visits, 1)
        v = next(v for v in visits if v.origin is Location.WORK)
        self.assertEqual(v.leave.time(), DriverProfile().work_end)
        self.assertFalse(e.missed_goal)

    def test_greedy_stops_on_the_way_home(self):
        e, visits = self._visits(Greedy, SIMPLE_DRIVER)
        self.assertGreaterEqual(e.way_home_visits, 1)
        self.assertLessEqual(e.way_home_visits, e.public_visits)
        v = next(v for v in visits if v.origin is Location.WORK)
        self.assertEqual(v.station.name, "public-l2")          # cheaper, and there's time
        self.assertEqual(v.routine_time, timedelta(minutes=SIMPLE_DRIVER.commute_minutes))
        self.assertFalse(e.missed_goal)

    def test_no_stop_with_a_home_charger(self):
        e, _ = self._visits(Greedy, SIMPLE_DRIVER, days=2, soc=0.5, home="L2")
        self.assertEqual(e.way_home_visits, 0)


class TestWayHomeView(unittest.TestCase):
    def test_trip_and_window_only_in_the_last_step_at_work(self):
        from ev_charging.commute import CommuteSimulation, PlanningView
        from ev_charging.ev import EV
        c = cfg(days=1, work=NO_WORK, public=(L2_LOT,))
        sim = CommuteSimulation(c)
        ev = EV.from_vehicle("ev-1", c.vehicle, soc=0.5, required_soc=0.8, driver=SIMPLE_DRIVER,
                             strategy=Greedy())
        sim.add_driver(ev, "none")
        st = sim.public["public-l2"]
        def view(h, m):
            sim.clock._now = MON.replace(hour=h, minute=m)
            return PlanningView(sim, ev)
        self.assertFalse(view(16, 30).leaving_work_now)
        self.assertIsNone(view(16, 30).visit_window(st))       # at work, not leaving yet
        last = view(16, 45)
        self.assertTrue(last.leaving_work_now)
        hours, miles = last.visit_trip(st)
        self.assertAlmostEqual(miles, st.way_home_detour_miles)
        self.assertAlmostEqual(hours, st.way_home_detour.total_seconds() / 3600)
        plug, latest = last.visit_window(st)
        self.assertEqual(plug, MON.replace(hour=17, minute=15))
        self.assertEqual(last.lookahead_from, MON.replace(hour=17, minute=30))
        # from home the trip is the detour both ways
        home = view(20, 0)
        self.assertAlmostEqual(home.visit_trip(st)[1], 2 * st.detour_miles)

    def test_central_asks_only_on_the_way_home_by_default(self):
        from ev_charging.strategies.centralized import CentralizedStrategy
        s = CentralizedStrategy(controller=SimpleNamespace(home_visits=False))
        at_home = SimpleNamespace(location=Location.HOME, heading_home_now=False)
        self.assertIsNone(s.public_visit(None, at_home))
        at_work = SimpleNamespace(location=Location.WORK, heading_home_now=False)
        self.assertIsNone(s.public_visit(None, at_work))


class TestStopOnTheWayHomeFromATrip(unittest.TestCase):
    """A Saturday trip: leave 10:00, 4 h away, 30 min driving, 12 miles."""
    SAT = datetime(2025, 7, 12)

    def _run(self, strategy_factory, central=False):
        from ev_charging.commute import CommuteSimulation
        from ev_charging.config import CommuteConfig
        from ev_charging.ev import EV
        from ev_charging.errands import ErrandModel
        from tests.test_errands import fixed_pool
        p = DriverProfile(errands=ErrandModel(fixed_pool(saturday=[(600, 240, 30, 12.0)]), 0))
        # start while the car is parked on the trip, nearly at the buffer
        start = self.SAT.replace(hour=10, minute=30)
        c = CommuteConfig(start=start, end=start + timedelta(days=1), price_csv=None,
                          include_delivery=False, work=NO_WORK, public=(L2_LOT, DC_FAST))
        sim = CommuteSimulation(c)
        if central:
            from ev_charging.central_controller import CentralController
            from ev_charging.strategies.centralized import CentralizedStrategy
            strategy = CentralizedStrategy(CentralController(sim.fleet_view(), horizon_hours=48, time_limit=30))
        else:
            strategy = strategy_factory()
        ev = EV.from_vehicle("ev-1", c.vehicle, soc=0.22, required_soc=0.8, driver=p, strategy=strategy)
        sim.add_driver(ev, "none")
        booked = []
        orig = sim._book_visit

        def book(ev_, name, kwh, now):
            ok = orig(ev_, name, kwh, now)
            if ok:
                booked.append(sim.itinerary["ev-1"].visits[-1])
            return ok
        sim._book_visit = book
        return sim, ev, sim.run(), booked

    def test_view_while_parked_on_the_trip(self):
        from ev_charging.commute import CommuteSimulation, PlanningView
        sim, ev, _, _ = self._run(Greedy)
        sim.itinerary["ev-1"].visits.clear()
        sim.clock._now = self.SAT.replace(hour=13, minute=30)     # leaves at 13:45, home 14:00
        view = PlanningView(sim, ev)
        self.assertIs(view.location, Location.ERRAND)
        self.assertTrue(view.heading_home_now)
        self.assertEqual(view.lookahead_from, self.SAT.replace(hour=14))
        sim.clock._now = self.SAT.replace(hour=13, minute=15)
        self.assertFalse(PlanningView(sim, ev).heading_home_now)

    def test_strategies_stop_on_the_way_home_from_the_trip(self):
        for factory, central in ((AlwaysCharge, False), (Greedy, False), (None, True)):
            _, _, r, booked = self._run(factory, central)
            e = r.ev_results[0]
            name = "central" if central else factory.__name__
            self.assertTrue(any(v.origin is Location.ERRAND for v in booked), name)
            v = next(v for v in booked if v.origin is Location.ERRAND)
            self.assertEqual(v.leave, self.SAT.replace(hour=13, minute=45), name)
            self.assertEqual(v.routine_time, timedelta(minutes=15), name)   # half the trip's driving
            self.assertFalse(e.missed_goal, name)

if __name__ == "__main__":
    unittest.main()
