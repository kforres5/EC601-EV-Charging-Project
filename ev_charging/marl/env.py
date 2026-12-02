"""ChargingEnv: CommuteSimulation as a multi-agent environment.

The interface follows PettingZoo's parallel API (no extra dependency):

    env = ChargingEnv(scenario)
    obs, infos = env.reset(seed=0)
    while env.agents:
        actions = {agent: policy(obs[agent], infos[agent]["action_mask"]) for agent in env.agents}
        obs, rewards, terminations, truncations, infos = env.step(actions)
    result = env.result()            # the usual CommuteResult

  - agents: one per car ("ev-1", "ev-2", ...), all acting at the same time
  - obs[agent]: that driver's own observation (observation.py), public info only
  - infos[agent]["action_mask"]: which of the 6 actions are possible right now
  - rewards[agent]: that driver's own reward (reward.py)
  - one step = one 15-minute simulation step
  - an episode is `episode_days` long and ends by time (truncation, not
    termination: the drivers' lives go on), so learners may bootstrap at the end

Each reset builds a fresh CommuteSimulation: same drivers and sites, a start
date drawn from the scenario's list (training or test weeks), and a random
starting state of charge per car.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Optional, Sequence

import numpy as np

from ..commute import CommuteResult, CommuteSimulation, PlanningView
from ..config import CommuteConfig
from ..driver import DriverProfile
from ..ev import EV
from ..strategies.marl import MARLStrategy
from .observation import N_ACTIONS, OBS_SIZE, WAIT, Observation, Observer
from .reward import RewardConfig, StepOutcome, reward_parts


def mondays(first: datetime, last: datetime) -> list[datetime]:
    """Every Monday 00:00 from `first` to `last` (inclusive)."""
    d = datetime(first.year, first.month, first.day)
    d += timedelta(days=(7 - d.weekday()) % 7)
    out = []
    while d <= last:
        out.append(d)
        d += timedelta(days=7)
    return out


@dataclass
class Scenario:
    """Who drives and where they can charge. `cfg` gives the sites, prices and
    rules; its start and end are replaced for every episode."""
    cfg: CommuteConfig
    drivers: Sequence[tuple[DriverProfile, str]]       # (schedule, home charger type) per car
    starts: Sequence[datetime]                          # episode start dates to draw from
    episode_days: int = 7
    cycle_starts: bool = False      # True: go through every start date (shuffled) before repeating;
                                    # the order depends only on ChargingEnv.cycle_seed and the episode
                                    # number, so training resumed from a checkpoint carries on the same order
    target_soc: float = 0.8
    soc_range: tuple[float, float] = (0.3, 0.8)         # starting SOC drawn from this range

    def __post_init__(self) -> None:
        if not self.drivers:
            raise ValueError("a scenario needs at least one driver")
        if not self.starts:
            raise ValueError("a scenario needs at least one start date")
        lo, hi = self.soc_range
        if not 0 <= lo <= hi <= 1:
            raise ValueError("soc_range must be (low, high) within 0..1")

    @property
    def agent_ids(self) -> list[str]:
        return [f"ev-{i}" for i in range(1, len(self.drivers) + 1)]


class ChargingEnv:
    def __init__(self, scenario: Scenario, reward: Optional[RewardConfig] = None,
                 observer: Optional[Observer] = None, record: bool = False) -> None:
        self.scenario = scenario
        self.reward_cfg = reward or RewardConfig()
        self.observer = observer or Observer()
        self.record = record
        self.possible_agents = scenario.agent_ids
        self.agents: list[str] = []
        self.observation_size = OBS_SIZE
        self.num_actions = N_ACTIONS
        self._rng = random.Random()
        self.cycle_seed = 0             # cycle_starts: which shuffled order
        self.episode_index = 0          # cycle_starts: episodes drawn so far (set it when resuming)
        self.sim: Optional[CommuteSimulation] = None
        self._obs: dict[str, Observation] = {}
        self._strategy: Optional[MARLStrategy] = None

    # ------------------------------------------------------------ reset
    def reset(self, seed: Optional[int] = None, start: Optional[datetime] = None,
              soc: Optional[float] = None):
        """Start a new episode. `seed` makes the draws repeatable; `start` and `soc`
        pin the start date and every car's starting SOC (used for evaluation)."""
        if seed is not None:
            self._rng = random.Random(seed)
        sc = self.scenario
        if start is not None:
            begin = start
        elif sc.cycle_starts:
            n = len(sc.starts)
            k = self.episode_index
            deck = list(sc.starts)
            random.Random(self.cycle_seed * 100_003 + k // n).shuffle(deck)
            begin = deck[k % n]
            self.episode_index += 1
        else:
            begin = self._rng.choice(list(sc.starts))
        cfg = replace(sc.cfg, start=begin, end=begin + timedelta(days=sc.episode_days))
        self.sim = CommuteSimulation(cfg, record=self.record)
        self._strategy = MARLStrategy(observer=self.observer)
        for agent, (profile, home) in zip(self.possible_agents, sc.drivers):
            start_soc = soc if soc is not None else self._rng.uniform(*sc.soc_range)
            self.sim.add_driver(EV.from_vehicle(agent, cfg.vehicle, soc=min(start_soc, sc.target_soc),
                                                required_soc=sc.target_soc, driver=profile,
                                                strategy=self._strategy), home)
        self.agents = list(self.possible_agents)
        self.start = begin
        self._observe()
        return self._vectors(), self._infos()

    # ------------------------------------------------------------ step
    def step(self, actions: dict):
        """Apply one action per agent and run one simulation step."""
        if self.sim is None or not self.agents:
            raise RuntimeError("call reset() first (the episode is over)")
        sim, cfg = self.sim, self.reward_cfg
        step_h = sim.clock.step_hours
        eff = sim.cfg.charging_efficiency
        # energy money only: fixed fees (home charger, station share) don't depend on the actions
        paid_so_far = lambda ev: ev.cost - sim.fixed_paid(ev.ev_id)
        before = {ev.ev_id: (paid_so_far(ev), ev.energy_drawn_kwh, ev.shortfall_kwh) for ev in sim.evs}
        old = self._obs
        self._strategy.set_step({a: int(actions.get(a, WAIT)) for a in self.agents}, old)
        sim.step()
        self._observe()

        rewards, parts = {}, {}
        for ev in sim.evs:
            a = ev.ev_id
            cost0, drawn0, short0 = before[a]
            grid = ev.energy_drawn_kwh - drawn0
            outcome = StepOutcome(
                paid=paid_so_far(ev) - cost0, grid_kwh=grid, stored_kwh=grid * eff,
                trip_hours=step_h if old[a].on_visit or self._obs[a].on_visit else 0.0,
                below_buffer_kwh=self._obs[a].below_buffer_kwh,
                shortfall_kwh=ev.shortfall_kwh - short0,
                gap_before_kwh=old[a].gap_kwh, ref_price=old[a].ref_price, step_hours=step_h,
                value_of_time=old[a].value_of_time)
            parts[a] = reward_parts(outcome, cfg)
            rewards[a] = float(sum(parts[a].values()))
        done = sim.clock.done
        infos = self._infos()
        for a in self.agents:
            infos[a]["reward_parts"] = parts[a]
        obs = self._vectors()
        terminations = {a: False for a in self.agents}
        truncations = {a: done for a in self.agents}
        if done:
            self.agents = []
        return obs, rewards, terminations, truncations, infos

    def result(self) -> CommuteResult:
        """The simulation's own results for the episode (call after the last step)."""
        return self.sim.finish()

    # ------------------------------------------------------------ helpers
    def _observe(self) -> None:
        sim = self.sim
        self._obs = {ev.ev_id: self.observer.observe(ev, PlanningView(sim, ev)) for ev in sim.evs}

    def _vectors(self) -> dict[str, np.ndarray]:
        return {a: self._obs[a].vector for a in self.possible_agents}

    def _infos(self) -> dict[str, dict]:
        return {a: {"action_mask": self._obs[a].mask, "on_visit": self._obs[a].on_visit,
                    "has_choice": self._obs[a].has_choice} for a in self.possible_agents}
