"""Independent MARL agents: observation, actions, reward, environment, learners."""
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from ev_charging.commute import CommuteSimulation, PlanningView
from ev_charging.config import CommuteConfig, WorkHubConfig, default_public_stations
from ev_charging.ev import EV
from ev_charging.marl.env import ChargingEnv, Scenario, mondays
from ev_charging.marl.lints import LinTSAgent
from ev_charging.marl.observation import (ACTION_NAMES, CHARGE, DC_FILL, L2_FILL, L2_TOPUP, N_ACTIONS,
                                          OBS_NAMES, OBS_SIZE, WAIT, Observer)
from ev_charging.marl.reward import RewardConfig, StepOutcome, reward, reward_parts
from ev_charging.marl.training import (load_checkpoint, make_learners, marl_strategy, run_episode,
                                       save_checkpoint, simulate, summarize, train)
from ev_charging.strategies import AlwaysCharge
from ev_charging.strategies.marl import MARLStrategy
from tests.helpers import SIMPLE_DRIVER

try:
    import sb3_contrib  # noqa: F401
    HAVE_SB3 = True
except ImportError:
    HAVE_SB3 = False

MON = datetime(2025, 7, 7)


def cfg(days=1, **kw) -> CommuteConfig:
    """Flat TOU prices (on-peak 0.35, off-peak 0.15), no delivery, no public stations."""
    return CommuteConfig(start=MON, end=MON + timedelta(days=days), price_csv=None,
                         include_delivery=False, work=kw.pop("work", WorkHubConfig()),
                         public=kw.pop("public", ()), **kw)


def scenario(homes=("L2",), days=1, **kw) -> Scenario:
    return Scenario(cfg(days, **kw), [(SIMPLE_DRIVER, h) for h in homes], [MON], episode_days=days)


def observe_at(home="L2", hour=0.0, soc=0.3, **kw):
    """One driver's observation `hour` hours after Monday 00:00 (nothing has run yet)."""
    sim = CommuteSimulation(cfg(2, **kw), record=False)
    ev = EV.from_vehicle("ev-1", sim.cfg.vehicle, soc=soc, required_soc=0.8, driver=SIMPLE_DRIVER,
                         strategy=AlwaysCharge())
    sim.add_driver(ev, home)
    sim.clock._now = MON + timedelta(hours=hour)
    return Observer().observe(ev, PlanningView(sim, ev)), ev


class Scripted:
    """A fixed rule standing in for a trained agent."""
    kind, credit = "scripted", "action"

    def __init__(self, rule):
        self.rule = rule

    def act(self, obs, mask, explore=False):
        return self.rule(dict(zip(OBS_NAMES, obs)), mask)


def off_peak_only(o, mask):
    return CHARGE if mask[CHARGE] and not o["on_peak"] else WAIT


class TestObservation(unittest.TestCase):
    def test_shape_and_names(self):
        ob, _ = observe_at()
        self.assertEqual(len(set(OBS_NAMES)), OBS_SIZE)
        self.assertEqual(ob.vector.shape, (OBS_SIZE,))
        self.assertEqual(ob.mask.shape, (N_ACTIONS,))
        self.assertEqual(len(ACTION_NAMES), N_ACTIONS)
        self.assertTrue(np.isfinite(ob.vector).all())

    def test_home_charger_allows_charging(self):
        ob, ev = observe_at("L2", hour=0)
        self.assertEqual(list(np.flatnonzero(ob.mask)), [WAIT, CHARGE])
        o = ob.named()
        self.assertEqual(o["at_home"], 1.0)
        self.assertAlmostEqual(o["soc"], 0.3)
        self.assertAlmostEqual(o["home_kw"], 1.0)
        # flat prices: home off-peak 0.15 is the cheapest regular price (work fee is 0.25)
        self.assertAlmostEqual(ob.ref_price, 0.15)
        # goal = buffer + next 24 h of driving (2 x 15 mi) - what's in the battery
        need = 2 * 15 * ev.kwh_per_mile
        self.assertAlmostEqual(ob.gap_kwh, max(0.0, 0.2 * ev.battery_kwh + need - 0.3 * ev.battery_kwh))

    def test_no_home_charger_no_public_means_no_choice(self):
        ob, _ = observe_at("none", hour=0)
        self.assertEqual(list(np.flatnonzero(ob.mask)), [WAIT])
        self.assertFalse(ob.has_choice)
        self.assertAlmostEqual(ob.ref_price, 0.25)      # the work fee

    def test_work_and_driving(self):
        at_work, _ = observe_at("none", hour=10)
        self.assertEqual(list(np.flatnonzero(at_work.mask)), [WAIT, CHARGE])
        self.assertEqual(at_work.named()["at_work"], 1.0)
        driving, _ = observe_at("L2", hour=8.75)        # SIMPLE_DRIVER leaves at 8:30
        self.assertEqual(list(np.flatnonzero(driving.mask)), [WAIT])
        no_chargers, _ = observe_at("none", hour=10, work=WorkHubConfig(num_chargers=0))
        self.assertEqual(list(np.flatnonzero(no_chargers.mask)), [WAIT])

    def test_public_trips_only_in_visiting_hours(self):
        night, _ = observe_at("none", hour=2, public=default_public_stations())
        self.assertEqual(list(np.flatnonzero(night.mask)), [WAIT])
        evening, _ = observe_at("none", hour=19, public=default_public_stations())
        self.assertTrue(evening.mask[L2_FILL] and evening.mask[DC_FILL] and evening.mask[L2_TOPUP])
        name, kwh = evening.visits[L2_TOPUP]
        self.assertEqual(name, "public-l2")
        self.assertLess(kwh, evening.visits[L2_FILL][1])

    def test_full_battery_has_nothing_to_decide(self):
        ob, _ = observe_at("L2", hour=0, soc=0.8, public=default_public_stations())
        self.assertFalse(ob.has_choice)


class TestReward(unittest.TestCase):
    def outcome(self, **kw):
        base = dict(paid=0.0, grid_kwh=0.0, stored_kwh=0.0, trip_hours=0.0, below_buffer_kwh=0.0,
                    shortfall_kwh=0.0, gap_before_kwh=0.0, ref_price=0.15, step_hours=0.25)
        base.update(kw)
        return StepOutcome(**base)

    def test_cheap_charging_earns_the_margin(self):
        o = self.outcome(paid=1.8 * 0.15, grid_kwh=1.8, stored_kwh=1.8)
        self.assertAlmostEqual(reward(o, RewardConfig()), 0.02 * 1.8)

    def test_dear_charging_costs_the_difference(self):
        o = self.outcome(paid=1.8 * 0.35, grid_kwh=1.8, stored_kwh=1.8)
        self.assertAlmostEqual(reward(o, RewardConfig()), (0.15 + 0.02 - 0.35) * 1.8)

    def test_goal_credit_only_for_the_missing_energy(self):
        o = self.outcome(paid=1.8 * 0.35, grid_kwh=1.8, stored_kwh=1.8, gap_before_kwh=1.0)
        parts = reward_parts(o, RewardConfig(goal_credit=0.5))
        self.assertAlmostEqual(parts["goal_credit"], 0.5)

    def test_penalties_and_time(self):
        o = self.outcome(below_buffer_kwh=4.0, shortfall_kwh=2.0, trip_hours=0.25)
        parts = reward_parts(o, RewardConfig(value_of_time=20, buffer_penalty=1.0, shortfall_penalty=5.0))
        self.assertAlmostEqual(parts["buffer"], -4.0 * 0.25)
        self.assertAlmostEqual(parts["shortfall"], -10.0)
        self.assertAlmostEqual(parts["time"], -5.0)

    def test_value_of_time_comes_from_the_scenario(self):
        sc = scenario(("none",), days=1, public=default_public_stations(),
                      work=WorkHubConfig(num_chargers=0), value_of_time=20.0)
        env = ChargingEnv(sc)
        self.assertIsNone(env.reward_cfg.value_of_time)          # each driver's own (here: the fleet's)
        _, infos = env.reset(start=MON, soc=0.25)
        for _ in range(4 * 19):                       # wait until 19:00
            _, _, _, _, infos = env.step({"ev-1": WAIT})
        _, _, _, _, infos = env.step({"ev-1": DC_FILL})
        self.assertAlmostEqual(infos["ev-1"]["reward_parts"]["time"], -20.0 * 0.25)

    def test_trip_cost_includes_time(self):
        free, _ = observe_at("none", hour=19, public=default_public_stations())
        timed, _ = observe_at("none", hour=19, public=default_public_stations(), value_of_time=20.0)
        self.assertGreater(timed.named()["l2_fill_overpay"], free.named()["l2_fill_overpay"])
        # the slow station costs more time than the fast one
        gap = lambda o, k: o.named()[f"{k}_fill_overpay"]
        self.assertGreater(gap(timed, "l2") - gap(free, "l2"), gap(timed, "dc") - gap(free, "dc"))

    def test_plain_money_reward(self):
        o = self.outcome(paid=0.27, grid_kwh=1.8, stored_kwh=1.8)
        self.assertAlmostEqual(reward(o, RewardConfig(energy_margin=None, goal_credit=0.0)), -0.27)


class TestEnv(unittest.TestCase):
    def test_reset_step_api(self):
        env = ChargingEnv(scenario(("L2", "none")))
        obs, infos = env.reset(seed=1)
        self.assertEqual(env.agents, ["ev-1", "ev-2"])
        self.assertEqual(set(obs), {"ev-1", "ev-2"})
        self.assertEqual(obs["ev-1"].shape, (OBS_SIZE,))
        self.assertEqual(infos["ev-1"]["action_mask"].shape, (N_ACTIONS,))
        steps = 0
        while env.agents:
            obs, rewards, terminations, truncations, infos = env.step({a: WAIT for a in env.agents})
            steps += 1
            self.assertEqual(set(rewards), {"ev-1", "ev-2"})
            self.assertFalse(any(terminations.values()))
        self.assertEqual(steps, 96)
        self.assertTrue(all(truncations.values()))
        self.assertEqual(env.result().steps_run, 96)
        with self.assertRaises(RuntimeError):
            env.step({})

    def test_seed_repeats_the_episode(self):
        sc = Scenario(cfg(1), [(SIMPLE_DRIVER, "L2")] * 2, [MON, MON + timedelta(days=7)], episode_days=1)
        env = ChargingEnv(sc)
        first, _ = env.reset(seed=5)
        start = env.start
        again, _ = env.reset(seed=5)
        self.assertEqual(env.start, start)
        for a in first:
            np.testing.assert_array_equal(first[a], again[a])

    def test_charge_and_wait(self):
        env = ChargingEnv(scenario(("L2",)))
        env.reset(start=MON, soc=0.3)
        ev = env.sim.evs[0]
        _, rewards, _, _, infos = env.step({"ev-1": WAIT})
        self.assertEqual(ev.soc, 0.3)
        self.assertEqual(rewards["ev-1"], 0.0)
        _, rewards, _, _, infos = env.step({"ev-1": CHARGE})
        kwh = 7.2 * 0.25
        self.assertAlmostEqual(ev.soc, 0.3 + kwh / ev.battery_kwh)
        parts = infos["ev-1"]["reward_parts"]
        self.assertAlmostEqual(parts["money"], -kwh * 0.15)            # off-peak at midnight
        self.assertAlmostEqual(parts["energy_value"], kwh * (0.15 + 0.02))
        self.assertAlmostEqual(rewards["ev-1"], sum(parts.values()))

    def test_impossible_action_is_ignored(self):
        env = ChargingEnv(scenario(("none",)))
        env.reset(start=MON, soc=0.3)
        env.step({"ev-1": CHARGE})          # no home charger, no public stations
        self.assertEqual(env.sim.evs[0].soc, 0.3)

    def test_public_trip(self):
        env = ChargingEnv(scenario(("none",), days=2, public=default_public_stations(),
                                   work=WorkHubConfig(num_chargers=0)))
        _, infos = env.reset(start=MON, soc=0.25)
        went = False
        while env.agents:
            mask = infos["ev-1"]["action_mask"]
            go = bool(mask[L2_FILL]) and not went
            went = went or go
            _, _, _, _, infos = env.step({"ev-1": L2_FILL if go else WAIT})
        e = env.result().ev_results[0]
        self.assertEqual(e.public_visits, 1)
        self.assertGreater(e.public_kwh, 0)
        self.assertEqual(set(e.public_kwh_by_kind), {"L2"})

    def test_below_buffer_is_penalized(self):
        env = ChargingEnv(scenario(("none",), work=WorkHubConfig(num_chargers=0)))
        env.reset(start=MON, soc=0.1)
        _, rewards, _, _, infos = env.step({"ev-1": WAIT})
        below = (0.2 - 0.1) * env.sim.evs[0].battery_kwh
        self.assertAlmostEqual(infos["ev-1"]["reward_parts"]["buffer"], -below * 0.25)
        self.assertLess(rewards["ev-1"], 0)


class TestStrategy(unittest.TestCase):
    def test_scripted_agent_avoids_on_peak(self):
        sc = scenario(("L2", "L2"), days=2)
        agents = {a: Scripted(off_peak_only) for a in sc.agent_ids}
        r = simulate(sc, lambda sim: MARLStrategy(agents=agents), MON, soc=0.3)
        for e in r.ev_results:
            self.assertEqual(e.on_peak_kwh, 0)
            self.assertGreater(e.home_kwh, 0)
            self.assertEqual(e.strategy, "marl")

    def test_environment_and_deployed_strategy_agree(self):
        sc = scenario(("L2", "L1", "none"), days=2, public=default_public_stations())
        agents = {a: Scripted(off_peak_only) for a in sc.agent_ids}
        env = ChargingEnv(sc)
        in_env, _ = run_episode(env, agents, train=False, start=MON, soc=0.3)
        deployed = simulate(sc, lambda sim: MARLStrategy(agents=agents), MON, soc=0.3)
        self.assertGreater(in_env.total_cost, 0)
        self.assertAlmostEqual(in_env.total_cost, deployed.total_cost)
        for a, b in zip(in_env.ev_results, deployed.ev_results):
            self.assertAlmostEqual(a.final_soc, b.final_soc)

    def test_full_car_frees_its_work_charger(self):
        sc = scenario(("none",), days=1, work=WorkHubConfig(daily_limit_hours=None))
        agents = {"ev-1": Scripted(lambda o, mask: CHARGE if mask[CHARGE] else WAIT)}
        r = simulate(sc, lambda sim: MARLStrategy(agents=agents), MON, soc=0.7)
        e = r.ev_results[0]
        self.assertAlmostEqual(e.final_soc, 0.8 - 2 * 15 * 0.34 / 91 / 2, places=2)   # filled, then drove home
        self.assertEqual(e.releases, 1)
        self.assertEqual(e.moves, 0)                 # left before the move-your-car rule had to act

    def test_needs_commute_simulation_and_an_agent(self):
        with self.assertRaises(TypeError):
            MARLStrategy().decide(None, MON, 0.1, False)
        sc = scenario(("L2",))
        with self.assertRaises(KeyError):
            simulate(sc, lambda sim: MARLStrategy(agents={}), MON, soc=0.3)

    def test_step_and_finish_match_run(self):
        def build():
            sim = CommuteSimulation(cfg(1), record=False)
            sim.add_driver(EV.from_vehicle("ev-1", sim.cfg.vehicle, soc=0.3, required_soc=0.8,
                                           driver=SIMPLE_DRIVER, strategy=AlwaysCharge()), "L2")
            return sim
        whole = build().run()
        sim = build()
        while not sim.clock.done:
            sim.step()
        self.assertAlmostEqual(sim.finish().total_cost, whole.total_cost)


class TestLinTS(unittest.TestCase):
    def test_learns_which_action_pays(self):
        agent = LinTSAgent(2, 2, seed=0, explore_scale=1.0)       # rewards here are +-1
        rng = np.random.default_rng(1)
        mask = np.array([True, True])
        for _ in range(300):
            x = rng.random(2)
            a = agent.act(x, mask)
            agent.learn((1.0 if x[0] > 0.5 else -1.0) if a == 1 else 0.0)   # action 1 pays when x[0] is high
        self.assertEqual(agent.act(np.array([0.9, 0.5]), mask, explore=False), 1)
        self.assertEqual(agent.act(np.array([0.1, 0.5]), mask, explore=False), 0)

    def test_respects_the_mask(self):
        agent = LinTSAgent(2, 3, seed=0)
        for _ in range(20):
            self.assertEqual(agent.act(np.zeros(2), np.array([False, False, True])), 2)

    def test_training_moves_charging_off_peak(self):
        sc = Scenario(cfg(7), [(SIMPLE_DRIVER, "L2")] * 2, [MON, MON + timedelta(days=7)], episode_days=7)
        learners = make_learners("lints", sc.agent_ids, seed=0)
        self.assertEqual(train(ChargingEnv(sc), learners, days=28, seed=0), 4)
        trained = summarize([simulate(sc, lambda sim: marl_strategy(learners), MON, soc=0.4)])
        always = summarize([simulate(sc, lambda sim: AlwaysCharge(), MON, soc=0.4)])
        self.assertGreater(always["on_peak_share"], 0.2)
        self.assertLess(trained["on_peak_share"], 0.02)
        self.assertLess(trained["per_kwh"], always["per_kwh"])
        self.assertEqual(trained["missed"], 0)

    def test_checkpoint_round_trip(self):
        sc = scenario(("L2", "none"), days=1)
        learners = make_learners("lints", sc.agent_ids, seed=0)
        train(ChargingEnv(sc), learners, days=2, seed=0)
        with tempfile.TemporaryDirectory() as tmp:
            folder = save_checkpoint(Path(tmp) / "checkpoint", learners, sc, Observer(), RewardConfig(),
                                     trained_days=2)
            loaded, meta = load_checkpoint(folder)
            self.assertEqual(meta["learner"], "lints")
            self.assertEqual(meta["trained_days"], 2)
            self.assertEqual([h for _, h in meta["drivers"]], ["L2", "none"])
            self.assertEqual(meta["drivers"][0][0], SIMPLE_DRIVER)
            np.testing.assert_allclose(loaded["ev-1"].weights, learners["ev-1"].weights)
            a = simulate(sc, lambda sim: marl_strategy(learners), MON, soc=0.3)
            b = simulate(sc, lambda sim: marl_strategy(loaded, meta["observer"]), MON, soc=0.3)
            self.assertAlmostEqual(a.total_cost, b.total_cost)
            with self.assertRaises(FileNotFoundError):
                load_checkpoint(Path(tmp) / "nothing-here")


@unittest.skipUnless(HAVE_SB3, "stable-baselines3 / sb3-contrib not installed")
class TestPPO(unittest.TestCase):
    def test_updates_and_respects_the_mask(self):
        from ev_charging.marl.ppo import PPOAgent
        agent = PPOAgent(3, 4, seed=0, n_steps=16, batch_size=8, n_epochs=2)
        mask = np.array([True, False, True, False])
        obs = np.zeros(3, dtype=np.float32)
        for i in range(40):
            a = agent.act(obs, mask)
            self.assertIn(a, (0, 2))
            agent.learn(1.0 if a == 2 else 0.0, obs, mask, done=(i % 10 == 9))
        self.assertEqual(agent.updates, 2)
        self.assertEqual(agent.decisions, 40)
        self.assertIn(agent.act(obs, mask, explore=False), (0, 2))

    def test_trains_in_the_environment_and_reloads(self):
        sc = scenario(("L2", "none"), days=2)
        learners = make_learners("ppo", sc.agent_ids, seed=0, n_steps=32, batch_size=16, n_epochs=2)
        train(ChargingEnv(sc), learners, days=4, seed=0)
        self.assertGreater(learners["ev-1"].decisions, 32)
        self.assertGreaterEqual(learners["ev-1"].updates, 1)
        with tempfile.TemporaryDirectory() as tmp:
            folder = save_checkpoint(Path(tmp) / "checkpoint", learners, sc, Observer(), RewardConfig())
            loaded, meta = load_checkpoint(folder)
            self.assertEqual(meta["learner"], "ppo")
            a = simulate(sc, lambda sim: marl_strategy(learners), MON, soc=0.3)
            b = simulate(sc, lambda sim: marl_strategy(loaded, meta["observer"]), MON, soc=0.3)
            self.assertAlmostEqual(a.total_cost, b.total_cost)
            self.assertEqual(b.strategy, "marl-ppo")


class TestRunner(unittest.TestCase):
    def test_run_greedy_knows_marl(self):
        import run_greedy
        self.assertEqual(run_greedy.strategy_names("greedy,marl"), ["greedy", "marl"])
        a = run_greedy.build_parser().parse_args(["--strategy", "marl"])
        with self.assertRaises(SystemExit):
            run_greedy.load_marl(a)

    def test_mondays(self):
        days = mondays(datetime(2026, 7, 1), datetime(2026, 7, 31))
        self.assertEqual([d.day for d in days], [6, 13, 20, 27])


if __name__ == "__main__":
    unittest.main()
