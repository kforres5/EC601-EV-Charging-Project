"""Season hold-out split, cycling through training weeks, and the queue observation."""
import unittest
from datetime import datetime, timedelta

from ev_charging.commute import CommuteSimulation, PlanningView
from ev_charging.config import CommuteConfig, WorkHubConfig
from ev_charging.driver import DriverProfile
from ev_charging.ev import EV
from ev_charging.marl.env import ChargingEnv, Scenario
from ev_charging.marl.observation import OBS_NAMES, Observer
from ev_charging.strategies import AlwaysCharge
from tests.helpers import SIMPLE_DRIVER

MON = datetime(2025, 7, 7)


class TestSeasonSplit(unittest.TestCase):
    def test_test_months_are_held_out(self):
        import run_greedy as rg
        import train_marl as tm
        a = tm.build_parser().parse_args(
            "--test-months 2025-01,2025-07,2026-01,2026-04,2026-07,2026-10 --test-weeks 0".split())
        a.start, a.days = a.train_from, a.episode_days
        sc, tests = tm.build_scenarios(a, rg.drivers_for(a, rg.build_config(a)))
        held = {(2025, 1), (2025, 7), (2026, 1), (2026, 4), (2026, 7), (2026, 10)}
        days = lambda m: {((m + timedelta(days=i)).year, (m + timedelta(days=i)).month) for i in range(7)}
        self.assertEqual(len(tests), 18)                      # 3 whole weeks in each held-out month
        self.assertTrue(all(days(m) <= held for m in tests))
        self.assertTrue(all(not days(m) & held for m in sc.starts))
        self.assertEqual({(m.year, m.month) for m in tests}, held)
        self.assertGreater(len(sc.starts), 70)


class TestCycleWeeks(unittest.TestCase):
    def _env(self, starts):
        c = CommuteConfig(start=MON, end=MON + timedelta(days=1), price_csv=None, include_delivery=False,
                          work=WorkHubConfig(), public=())
        return ChargingEnv(Scenario(c, [(SIMPLE_DRIVER, "L2")], starts, episode_days=1, cycle_starts=True))

    def test_every_week_before_a_repeat(self):
        starts = [MON + timedelta(days=7 * i) for i in range(5)]
        env = self._env(starts)
        seen = []
        for i in range(10):
            env.reset(seed=3 if i == 0 else None)
            seen.append(env.start)
        self.assertEqual(sorted(seen[:5]), starts)
        self.assertEqual(sorted(seen[5:]), starts)

    def test_resumed_training_keeps_the_order(self):
        starts = [MON + timedelta(days=7 * i) for i in range(5)]
        whole, part = self._env(starts), self._env(starts)
        order = []
        for _ in range(8):
            whole.reset()
            order.append(whole.start)
        part.episode_index = 3          # a run resumed after 3 episodes
        resumed = []
        for _ in range(5):
            part.reset()
            resumed.append(part.start)
        self.assertEqual(resumed, order[3:])


class TestQueueObservation(unittest.TestCase):
    def test_queue_visible_only_with_the_option_and_at_work(self):
        c = CommuteConfig(start=MON, end=MON + timedelta(days=1), price_csv=None, include_delivery=False,
                          work=WorkHubConfig(num_chargers=1), public=())
        sim = CommuteSimulation(c, record=False)
        evs = [EV.from_vehicle(f"ev-{i}", c.vehicle, soc=0.4, required_soc=0.8, driver=SIMPLE_DRIVER,
                               strategy=AlwaysCharge()) for i in range(1, 4)]
        for ev in evs:
            sim.add_driver(ev, "none")
        while sim.clock.now < MON.replace(hour=10):
            sim._step()
            sim.clock.advance()
        view = PlanningView(sim, evs[0])
        waiting = view.cars_waiting(sim.work)
        self.assertGreaterEqual(waiting, 1)                   # one charger, three cars that want it
        i = OBS_NAMES.index("work_queue")
        self.assertEqual(Observer().observe(evs[0], view).vector[i], 0.0)
        self.assertAlmostEqual(Observer(show_queue=True).observe(evs[0], view).vector[i], min(1.0, waiting / 4))
        sim.clock._now = MON.replace(hour=20)                 # at home: can't see the lot
        self.assertEqual(PlanningView(sim, evs[0]).cars_waiting(sim.work), 0)


if __name__ == "__main__":
    unittest.main()
