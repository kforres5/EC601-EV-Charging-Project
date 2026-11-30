"""MARLStrategy: each car is driven by its own learning agent.

One MARLStrategy is shared by every car in a run (like the other strategies),
but it holds one agent per car, and each agent decides alone from its own
observation (marl/observation.py: the car's PlanningView turned into numbers).
No agent sees another driver's data, and no agent shares what it learned.

Once per step, before anything moves (begin_step), each car's agent picks one
action; the simulation's usual questions are then answered from it:
  - wants_charger():    action is CHARGE (at work)
  - charge_limit_kwh(): full power if the action is CHARGE, else 0
  - public_visit():     a station trip if the action is one (station, kWh)
  - release_charger():  on a work charger with the battery at its maximum: unplug
                        now, so the charger is free for the next driver
A car that stops charging on a work charger before it is full is moved by the
move-your-car rule, like any other car.

Two ways to use it:
  - deployed (run_greedy.py --strategy marl): MARLStrategy(agents), where
    agents[ev_id].act(observation, mask, explore=False) picks the action
  - training: the environment (marl/env.py) hands in each step's actions with
    set_step(), so the learners stay outside the simulation
"""
from __future__ import annotations

import math
from typing import Optional

from ..marl.observation import CHARGE, WAIT, Observation, Observer
from .base import ChargeContext, Strategy


class MARLStrategy(Strategy):
    name = "marl"

    def __init__(self, agents: Optional[dict] = None, observer: Optional[Observer] = None,
                 explore: bool = False, name: Optional[str] = None) -> None:
        self.agents = agents or {}
        self.observer = observer or Observer()
        self.explore = explore
        if name:
            self.name = name
        self._handed: Optional[tuple[dict, dict]] = None   # (actions, observations) from the environment
        self._now: dict[str, tuple] = {}                   # ev_id -> (time, action, Observation)
        self.action_counts = [0] * 6

    # ------------------------------------------------------------ training
    def set_step(self, actions: dict, observations: dict) -> None:
        """The environment's actions for the step about to run, with the
        observations they were chosen from (so they aren't built twice)."""
        self._handed = (actions, observations)

    # ------------------------------------------------------------ Strategy API
    def begin_step(self, ev, view) -> None:
        if self._handed is not None:
            actions, observations = self._handed
            ob = observations[ev.ev_id]
            action = int(actions.get(ev.ev_id, WAIT))
        else:
            ob = self.observer.observe(ev, view)
            agent = self.agents.get(ev.ev_id)
            if agent is None:
                raise KeyError(f"MARLStrategy has no agent for {ev.ev_id!r}")
            action = int(agent.act(ob.vector, ob.mask, explore=self.explore)) if ob.has_choice else WAIT
        if not ob.mask[action]:
            action = WAIT            # not possible right now
        self._now[ev.ev_id] = (view.now, action, ob)
        self.action_counts[action] += 1

    def _action(self, ev, now) -> tuple[int, Optional[Observation]]:
        rec = self._now.get(ev.ev_id)
        return (rec[1], rec[2]) if rec is not None and rec[0] == now else (WAIT, None)

    def decide(self, ev, now, price, is_on_peak) -> bool:
        raise TypeError("MARLStrategy decides across home, work and public; "
                        "use it with CommuteSimulation")

    def wants_charger(self, ev, ctx: ChargeContext) -> bool:
        return self._action(ev, ctx.now)[0] == CHARGE

    def charge_limit_kwh(self, ev, ctx: ChargeContext) -> float:
        return math.inf if self._action(ev, ctx.now)[0] == CHARGE else 0.0

    def public_visit(self, ev, view):
        action, ob = self._action(ev, view.now)
        return ob.visits.get(action) if ob is not None else None

    def release_charger(self, ev, ctx: ChargeContext) -> bool:
        return ev.is_done            # full: free the work charger for someone else
